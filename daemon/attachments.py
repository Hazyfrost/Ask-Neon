"""Attachment validation, base64 chunk reassembly and text redaction for R7.1.

Inline attachments travel Overlay -> Daemon -> Bridge -> Content over WebSocket +
chrome.tabs messaging. To stay responsive on large payloads the browser splits
base64 strings into <= 2MB frames (chunk_index / chunk_total). Daemon reassembles,
validates whitelist + size (<= 4MB inline) and redacts text-like uploads before
forwarding the single complete payload to the bridge.
"""

from __future__ import annotations

import base64
import binascii
import re
import time
from typing import Any

from daemon.redactor import redact_secrets

MAX_INLINE_UPLOAD_BYTES = 4 * 1024 * 1024  # DataTransfer/WS 代理上传硬上限（>4MB 请打开网页窗口手动拖入/粘贴）
MAX_CHUNK_BASE64_CHARS = 2_100_000
MAX_UPLOAD_CHUNKS = 32
MAX_PENDING_UPLOADS = 16
UPLOAD_BUFFER_TTL_SECONDS = 300.0

IMAGE_MIMES = frozenset(
    {
        "image/png",
        "image/jpeg",
        "image/webp",
        "image/gif",
        "image/bmp",
    }
)
TEXT_MIMES = frozenset(
    {
        "text/plain",
        "text/markdown",
        "text/csv",
        "text/xml",
        "application/json",
        "application/xml",
    }
)
DOCUMENT_MIMES = frozenset(
    {
        "application/pdf",
        "application/msword",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    }
)
ALLOWED_MIMES = IMAGE_MIMES | TEXT_MIMES | DOCUMENT_MIMES
_ALLOWED_MIME_ALIASES = {"image/jpg": "image/jpeg"}
_EXTENSION_MIME = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "webp": "image/webp",
    "gif": "image/gif",
    "bmp": "image/bmp",
    "pdf": "application/pdf",
    "txt": "text/plain",
    "md": "text/markdown",
    "markdown": "text/markdown",
    "csv": "text/csv",
    "json": "application/json",
    "xml": "text/xml",
    "doc": "application/msword",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}
_UPLOAD_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")
_TEXT_EXTENSIONS = frozenset({"txt", "md", "markdown", "csv", "json", "xml", "log"})
_TEXT_COMPAT_MIMES = frozenset({"text/plain", "text/markdown", "text/csv"})
_XML_COMPAT_MIMES = frozenset({"text/xml", "application/xml"})
_UNSAFE_UPLOAD_EXTENSIONS = frozenset(
    {
        "exe", "dll", "bat", "cmd", "com", "msi", "ps1", "vbs", "vbe", "js", "jse",
        "wsf", "wsh", "scr", "pif", "jar", "lnk", "reg", "hta", "cpl", "sh", "bash",
    }
)


class AttachmentError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def sanitize_filename(name: Any, default: str = "attachment.bin") -> str:
    raw = str(name or "").replace("\\", "/").split("/")[-1]
    raw = re.sub(r"[\x00-\x1f\x7f]+", "", raw).strip().strip(".")
    raw = re.sub(r"\s+", " ", raw)[:180]
    return raw or default


def normalize_mime(mime: Any, filename: str) -> str:
    raw = str(mime or "").strip().lower().split(";")[0]
    raw = _ALLOWED_MIME_ALIASES.get(raw, raw)
    if not raw or raw == "application/octet-stream":
        ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        return _EXTENSION_MIME.get(ext, raw or "application/octet-stream")
    return raw


def _mime_matches_extension(ext_mime: str, declared_mime: str) -> bool:
    if declared_mime == ext_mime:
        return True
    if ext_mime in _TEXT_COMPAT_MIMES and declared_mime in _TEXT_COMPAT_MIMES:
        return True
    if ext_mime in _XML_COMPAT_MIMES and declared_mime in _XML_COMPAT_MIMES:
        return True
    return False


def validate_attachment_meta(
    name: Any,
    mime: Any,
    size_bytes: Any,
    *,
    max_bytes: int = MAX_INLINE_UPLOAD_BYTES,
) -> tuple[str, str, int]:
    clean_name = sanitize_filename(name)
    clean_mime = normalize_mime(mime, clean_name)
    if clean_mime not in ALLOWED_MIMES:
        raise AttachmentError(
            "UNSUPPORTED_MEDIA_TYPE",
            f"不支持的附件类型：{clean_mime or 'unknown'}（可打开网页窗口直接拖入）",
        )
    ext = clean_name.rsplit(".", 1)[-1].lower() if "." in clean_name else ""
    if ext in _UNSAFE_UPLOAD_EXTENSIONS:
        raise AttachmentError(
            "UNSUPPORTED_MEDIA_TYPE",
            f"不支持的附件扩展名：.{ext}（可打开网页窗口直接拖入）",
        )
    ext_mime = _EXTENSION_MIME.get(ext)
    if ext_mime is not None:
        if not _mime_matches_extension(ext_mime, clean_mime):
            raise AttachmentError(
                "UNSUPPORTED_MEDIA_TYPE",
                f"附件扩展名与声明类型不一致：.{ext} / {clean_mime}（可打开网页窗口直接拖入）",
            )
        clean_mime = ext_mime
    try:
        declared_size = int(size_bytes)
    except (TypeError, ValueError):
        declared_size = -1
    if declared_size <= 0:
        raise AttachmentError("INVALID_UPLOAD_SIZE", "附件大小无效")
    if declared_size > max_bytes:
        raise AttachmentError(
            "UPLOAD_TOO_LARGE",
            "附件超过 4MB 代理上传上限，请点击「打开网页窗口」直接拖入或粘贴",
        )
    return clean_name, clean_mime, declared_size


def _normalize_upload_id(raw: Any) -> str:
    upload_id = str(raw or "").strip()
    if not upload_id or not _UPLOAD_ID_RE.match(upload_id):
        raise AttachmentError("INVALID_UPLOAD_ID", "附件 upload_id 无效")
    return upload_id


def _prune_upload_buffers(buffers: dict[str, dict[str, Any]], now: float) -> None:
    expired = [
        key
        for key, item in buffers.items()
        if now - float(item.get("updated_at") or 0.0) > UPLOAD_BUFFER_TTL_SECONDS
    ]
    for key in expired:
        buffers.pop(key, None)
    while len(buffers) >= MAX_PENDING_UPLOADS:
        oldest_key = min(
            buffers,
            key=lambda key: float(buffers[key].get("updated_at") or 0.0),
        )
        buffers.pop(oldest_key, None)


def _redact_text_payload(raw: bytes, mime: str, filename: str) -> tuple[bytes, bool]:
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    is_text = mime in TEXT_MIMES or ext in _TEXT_EXTENSIONS
    if not is_text:
        return raw, False
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise AttachmentError("INVALID_TEXT_ENCODING", "文本附件不是有效的 UTF-8 编码") from exc
    redacted = redact_secrets(text)
    return redacted.encode("utf-8"), redacted != text


def append_upload_chunk(
    buffers: dict[str, dict[str, Any]],
    *,
    session_id: str,
    upload_id: Any,
    name: Any,
    mime: Any,
    size_bytes: Any,
    chunk_index: Any,
    chunk_total: Any,
    data_b64: Any,
    file_manifest: Any = None,
    now: float | None = None,
) -> tuple[bool, dict[str, Any] | None]:
    """Validate and buffer one base64 chunk.

    Returns ``(False, None)`` until the final chunk arrives, then ``(True, payload)``
    with a redacted single-frame payload ready to forward to the bridge.
    """
    ts = time.time() if now is None else float(now)
    _prune_upload_buffers(buffers, ts)
    clean_sid = str(session_id or "").strip()
    if not clean_sid:
        raise AttachmentError("SESSION_ID_REQUIRED", "缺少 advisor_session_id")
    clean_upload_id = _normalize_upload_id(upload_id)
    clean_name, clean_mime, declared_size = validate_attachment_meta(name, mime, size_bytes)
    try:
        total = int(chunk_total)
        index = int(chunk_index)
    except (TypeError, ValueError) as exc:
        raise AttachmentError("INVALID_CHUNK_META", "附件分片参数无效") from exc
    if total < 1 or total > MAX_UPLOAD_CHUNKS or index < 0 or index >= total:
        raise AttachmentError("INVALID_CHUNK_META", "附件分片索引无效")
    if not isinstance(data_b64, str) or not data_b64:
        raise AttachmentError("INVALID_UPLOAD_DATA", "缺少附件数据")
    if len(data_b64) > MAX_CHUNK_BASE64_CHARS:
        raise AttachmentError("UPLOAD_CHUNK_TOO_LARGE", "附件分片超过 2MB 上限")
    key = f"{clean_sid}:{clean_upload_id}"
    entry = buffers.get(key)
    if entry is None:
        entry = {
            "session_id": clean_sid,
            "upload_id": clean_upload_id,
            "name": clean_name,
            "mime": clean_mime,
            "size_bytes": declared_size,
            "chunk_total": total,
            "chunks": {},
            "created_at": ts,
            "updated_at": ts,
        }
        if file_manifest is not None:
            entry["file_manifest"] = file_manifest
        buffers[key] = entry
    else:
        if (
            entry.get("name") != clean_name
            or entry.get("mime") != clean_mime
            or entry.get("size_bytes") != declared_size
            or entry.get("chunk_total") != total
        ):
            buffers.pop(key, None)
            raise AttachmentError("UPLOAD_META_MISMATCH", "附件分片元数据不一致")
        if file_manifest is not None and "file_manifest" not in entry:
            entry["file_manifest"] = file_manifest
        entry["updated_at"] = ts
    chunks: dict[int, str] = entry["chunks"]
    chunks[index] = data_b64
    if len(chunks) < total:
        return False, None
    joined = "".join(chunks[i] for i in range(total))
    try:
        raw = base64.b64decode(joined, validate=True)
    except (binascii.Error, ValueError) as exc:
        buffers.pop(key, None)
        raise AttachmentError("INVALID_BASE64", "附件数据编码无效") from exc
    buffers.pop(key, None)
    if len(raw) <= 0:
        raise AttachmentError("INVALID_UPLOAD_DATA", "附件内容为空")
    if len(raw) > MAX_INLINE_UPLOAD_BYTES:
        raise AttachmentError(
            "UPLOAD_TOO_LARGE",
            "附件超过 4MB 代理上传上限，请点击「打开网页窗口」直接拖入或粘贴",
        )
    if len(raw) != declared_size:
        raise AttachmentError("INVALID_UPLOAD_SIZE", "附件实际大小与声明不一致")
    redacted_raw, redacted_flag = _redact_text_payload(raw, clean_mime, clean_name)
    assembled: dict[str, Any] = {
        "upload_id": clean_upload_id,
        "name": clean_name,
        "mime": clean_mime,
        "size_bytes": len(redacted_raw),
        "original_size_bytes": declared_size,
        "data_b64": base64.b64encode(redacted_raw).decode("ascii"),
        "chunk_index": 0,
        "chunk_total": 1,
        "redacted": redacted_flag,
    }
    if entry.get("file_manifest") is not None:
        assembled["file_manifest"] = entry["file_manifest"]
    return True, assembled
