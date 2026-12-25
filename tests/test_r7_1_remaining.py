"""R7.1 remaining tests: stop generation, attachment proxy, history sessions."""

from __future__ import annotations

import base64
import threading
from pathlib import Path

import pytest

from daemon.attachments import (
    MAX_CHUNK_BASE64_CHARS,
    MAX_INLINE_UPLOAD_BYTES,
    AttachmentError,
    append_upload_chunk,
    normalize_mime,
    sanitize_filename,
    validate_attachment_meta,
)
from daemon.main import AdvisorDaemon, ApiError

ROOT = Path(__file__).resolve().parent.parent
SID = "sid1"
AG_ID = "ag1"
CHAT_OLD = "https://gemini.google.com/app/oldchat111"
CHAT_OTHER = "https://gemini.google.com/app/otherchat2"
CHAT_NEW = "https://gemini.google.com/app/switchtest123"


class _FakeHub:
    def __init__(self, roles=()):
        self.roles = set(roles)
        self.published: list[tuple[dict, set[str]]] = []

    def has_role(self, role: str) -> bool:
        return role in self.roles

    def publish(self, message: dict, roles=None) -> None:
        self.published.append((dict(message), set(roles or ())))


def _make_overlay_daemon(*, bridge_online=True, active=SID, sessions=None):
    d = object.__new__(AdvisorDaemon)
    d.ws_hub = _FakeHub({"pwa_bridge"} if bridge_online else set())
    d._active_session_id = active
    d._overlay_pending_ag_session_id = None
    if sessions is None:
        sessions = {
            SID: {
                "advisor_session_id": SID,
                "ag_session_id": AG_ID,
                "version": 1,
                "workspace_id": "ws1",
                "gemini_chat_url": CHAT_OLD,
            }
        }
    d._sessions = sessions
    d._resolve_session_ref = lambda ref: d._sessions.get(ref)
    d._overlay_ack = AdvisorDaemon._overlay_ack.__get__(d)
    d._resolve_overlay_session = AdvisorDaemon._resolve_overlay_session.__get__(d)
    d._handle_overlay_command = AdvisorDaemon._handle_overlay_command.__get__(d)
    d._upload_lock = threading.Lock()
    d._pending_uploads = {}
    d.bind_gemini_url = lambda sid, url, **kw: {
        "ok": True,
        "session": {
            **d._sessions.get(sid, {"advisor_session_id": sid}),
            "gemini_chat_url": url,
        },
    }
    return d


def _make_bridge_daemon(sessions=None):
    d = object.__new__(AdvisorDaemon)
    d._sessions = (
        params_sessions
        if (params_sessions := sessions) is not None
        else {SID: {"advisor_session_id": SID, "ag_session_id": AG_ID}}
    )
    d._active_session_id = SID
    d._resolve_session_ref = lambda ref: d._sessions.get(ref)
    d.published_overlay: list[dict] = []
    d._overlay_publish = lambda msg: d.published_overlay.append(dict(msg))
    d._ws_error = lambda code, message, **kw: {
        "type": "ws_error",
        "error": code,
        "message": message,
        **kw,
    }
    d._handle_bridge_command = AdvisorDaemon._handle_bridge_command.__get__(d)
    return d


def _upload_kwargs(**overrides):
    raw = b"abc"
    kw = {
        "session_id": SID,
        "upload_id": "u1",
        "name": "a.txt",
        "mime": "text/plain",
        "size_bytes": len(raw),
        "chunk_index": 0,
        "chunk_total": 1,
        "data_b64": base64.b64encode(raw).decode("ascii"),
        "now": 100.0,
    }
    kw.update(overrides)
    return kw


def test_sanitize_filename_and_mime_normalization():
    assert sanitize_filename("..\\..\\evil\\report.txt") == "report.txt"
    assert sanitize_filename("C:\\tmp\\a\x00b.png") == "ab.png"
    assert sanitize_filename(" ... ") == "attachment.bin"
    assert normalize_mime("image/jpg", "x") == "image/jpeg"
    assert normalize_mime("text/plain; charset=utf-8", "x") == "text/plain"
    assert normalize_mime("", "notes.MD") == "text/markdown"
    assert normalize_mime("application/octet-stream", "pic.PNG") == "image/png"

    assert validate_attachment_meta("..\\notes.md", "", 10) == ("notes.md", "text/markdown", 10)
    assert validate_attachment_meta("a.png", "image/png", "12") == ("a.png", "image/png", 12)

    with pytest.raises(AttachmentError) as exc:
        validate_attachment_meta("evil.exe", "application/x-msdownload", 10)
    assert exc.value.code == "UNSUPPORTED_MEDIA_TYPE"

    with pytest.raises(AttachmentError) as exc:
        validate_attachment_meta("big.txt", "text/plain", MAX_INLINE_UPLOAD_BYTES + 1)
    assert exc.value.code == "UPLOAD_TOO_LARGE"

    for bad_size in (0, -5, "abc", None):
        with pytest.raises(AttachmentError) as exc:
            validate_attachment_meta("a.txt", "text/plain", bad_size)
        assert exc.value.code == "INVALID_UPLOAD_SIZE"


def test_append_upload_chunk_single_image_and_binary_passthrough():
    buffers = {}
    raw = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    done, payload = append_upload_chunk(
        buffers,
        **_upload_kwargs(
            upload_id="img1",
            name="..\\shot.png",
            mime="image/png",
            size_bytes=len(raw),
            data_b64=base64.b64encode(raw).decode("ascii"),
        ),
    )
    assert done is True
    assert payload is not None
    assert payload["upload_id"] == "img1"
    assert payload["name"] == "shot.png"
    assert payload["mime"] == "image/png"
    assert payload["size_bytes"] == len(raw)
    assert payload["original_size_bytes"] == len(raw)
    assert payload["data_b64"] == base64.b64encode(raw).decode("ascii")
    assert payload["redacted"] is False
    assert payload["chunk_index"] == 0 and payload["chunk_total"] == 1
    assert buffers == {}

    # Non-UTF8 binary documents must pass through without redaction decode errors.
    blob = b"\xff\xfe\x00\x01\x80\x81"
    done, payload = append_upload_chunk(
        buffers,
        **_upload_kwargs(
            upload_id="pdf1",
            name="doc.pdf",
            mime="application/pdf",
            size_bytes=len(blob),
            data_b64=base64.b64encode(blob).decode("ascii"),
        ),
    )
    assert done is True and payload is not None
    assert payload["redacted"] is False
    assert base64.b64decode(payload["data_b64"]) == blob


def test_append_upload_chunk_multichunk_text_redaction():
    buffers = {}
    fake_token = "sk-" + "proj-" + ("AbCdEf123456" * 3)
    raw = f"prefix {fake_token} suffix".encode("utf-8")
    b64 = base64.b64encode(raw).decode("ascii")
    cut = len(b64) // 2

    done, payload = append_upload_chunk(
        buffers,
        **_upload_kwargs(
            upload_id="txt1",
            name="notes.txt",
            mime="text/plain",
            size_bytes=len(raw),
            chunk_index=0,
            chunk_total=2,
            data_b64=b64[:cut],
        ),
    )
    assert done is False and payload is None
    assert f"{SID}:txt1" in buffers

    done, payload = append_upload_chunk(
        buffers,
        **_upload_kwargs(
            upload_id="txt1",
            name="notes.txt",
            mime="text/plain",
            size_bytes=len(raw),
            chunk_index=1,
            chunk_total=2,
            data_b64=b64[cut:],
        ),
    )
    assert done is True and payload is not None
    assert payload["redacted"] is True
    assert payload["original_size_bytes"] == len(raw)
    decoded = base64.b64decode(payload["data_b64"])
    assert fake_token.encode("utf-8") not in decoded
    assert b"[REDACTED:OPENAI_API_KEY]" in decoded
    assert payload["size_bytes"] == len(decoded)
    assert buffers == {}


def test_append_upload_chunk_errors_and_pruning():
    buffers = {}
    with pytest.raises(AttachmentError) as exc:
        append_upload_chunk(buffers, **_upload_kwargs(session_id=" "))
    assert exc.value.code == "SESSION_ID_REQUIRED"

    with pytest.raises(AttachmentError) as exc:
        append_upload_chunk(buffers, **_upload_kwargs(upload_id="bad id!"))
    assert exc.value.code == "INVALID_UPLOAD_ID"

    for overrides in (
        {"chunk_total": 0, "chunk_index": 0},
        {"chunk_total": 33, "chunk_index": 0},
        {"chunk_total": 2, "chunk_index": 2},
        {"chunk_total": "x", "chunk_index": 0},
    ):
        with pytest.raises(AttachmentError) as exc:
            append_upload_chunk(buffers, **_upload_kwargs(**overrides))
        assert exc.value.code == "INVALID_CHUNK_META"

    for bad_data in ("", None, 123):
        with pytest.raises(AttachmentError) as exc:
            append_upload_chunk(buffers, **_upload_kwargs(data_b64=bad_data))
        assert exc.value.code == "INVALID_UPLOAD_DATA"

    with pytest.raises(AttachmentError) as exc:
        append_upload_chunk(
            buffers, **_upload_kwargs(data_b64="A" * (MAX_CHUNK_BASE64_CHARS + 1))
        )
    assert exc.value.code == "UPLOAD_CHUNK_TOO_LARGE"

    # Metadata mismatch on a second chunk drops the pending buffer.
    append_upload_chunk(
        buffers,
        **_upload_kwargs(upload_id="m1", chunk_total=2, chunk_index=0, data_b64="YWJj"),
    )
    with pytest.raises(AttachmentError) as exc:
        append_upload_chunk(
            buffers,
            **_upload_kwargs(
                upload_id="m1",
                name="other.txt",
                chunk_total=2,
                chunk_index=1,
                data_b64="ZA==",
            ),
        )
    assert exc.value.code == "UPLOAD_META_MISMATCH"
    assert buffers == {}

    with pytest.raises(AttachmentError) as exc:
        append_upload_chunk(buffers, **_upload_kwargs(upload_id="b1", data_b64="!!!!"))
    assert exc.value.code == "INVALID_BASE64"
    assert buffers == {}

    with pytest.raises(AttachmentError) as exc:
        append_upload_chunk(buffers, **_upload_kwargs(upload_id="s1", size_bytes=4))
    assert exc.value.code == "INVALID_UPLOAD_SIZE"
    assert buffers == {}

    # Declared size <= 4MB but assembled bytes > 4MB must fail safely.
    oversized = b"a" * (MAX_INLINE_UPLOAD_BYTES + 16)
    b64 = base64.b64encode(oversized).decode("ascii")
    chunks = [b64[:2_000_000], b64[2_000_000:4_000_000], b64[4_000_000:]]
    for idx, chunk in enumerate(chunks):
        kwargs = _upload_kwargs(
            upload_id="big1",
            name="big.txt",
            mime="text/plain",
            size_bytes=MAX_INLINE_UPLOAD_BYTES,
            chunk_index=idx,
            chunk_total=len(chunks),
            data_b64=chunk,
        )
        if idx < len(chunks) - 1:
            assert append_upload_chunk(buffers, **kwargs) == (False, None)
        else:
            with pytest.raises(AttachmentError) as exc:
                append_upload_chunk(buffers, **kwargs)
            assert exc.value.code == "UPLOAD_TOO_LARGE"
    assert buffers == {}

    # TTL pruning drops stale partial uploads before buffering a new one.
    append_upload_chunk(
        buffers,
        **_upload_kwargs(upload_id="old", chunk_total=2, chunk_index=0, data_b64="YQ==", now=1000.0),
    )
    assert set(buffers) == {f"{SID}:old"}
    append_upload_chunk(
        buffers,
        **_upload_kwargs(upload_id="new", chunk_total=2, chunk_index=0, data_b64="YQ==", now=1301.0),
    )
    assert set(buffers) == {f"{SID}:new"}


def test_overlay_proxy_stop_generation_states():
    offline = _make_overlay_daemon(bridge_online=False)
    res = offline._handle_overlay_command(
        {"advisor_session_id": SID, "request_id": "r1"}, "proxy_stop_generation"
    )
    assert res["ok"] is False and res["error"] == "BRIDGE_OFFLINE"
    assert res["bridge_connected"] is False
    assert offline.ws_hub.published == []

    missing = _make_overlay_daemon(active=None, sessions={})
    res = missing._handle_overlay_command({}, "proxy_stop_generation")
    assert res["ok"] is False and res["error"] == "SESSION_NOT_FOUND"

    online = _make_overlay_daemon(bridge_online=True)
    res = online._handle_overlay_command(
        {"advisor_session_id": SID, "request_id": "r2", "explicit_user_action": True},
        "proxy_stop_generation",
    )
    assert res["ok"] is True and res["queued"] is True
    assert res["request_id"] == "r2" and res["advisor_session_id"] == SID
    msg, roles = online.ws_hub.published[-1]
    assert roles == {"pwa_bridge"}
    assert msg["type"] == "proxy_stop_generation"
    assert msg["advisor_session_id"] == SID and msg["ag_session_id"] == AG_ID
    assert msg["request_id"] == "r2" and msg["explicit_user_action"] is True


def test_overlay_proxy_upload_attachment_chunking_and_errors():
    online = _make_overlay_daemon(bridge_online=True)
    fake_token = "sk-" + "proj-" + ("ZyXwVu987654" * 2)
    raw = f"hello {fake_token} world".encode("utf-8")
    b64 = base64.b64encode(raw).decode("ascii")
    cut = len(b64) // 2

    res = online._handle_overlay_command(
        {
            "advisor_session_id": SID,
            "upload_id": "u1",
            "name": "notes.txt",
            "mime": "text/plain",
            "size_bytes": len(raw),
            "chunk_index": 0,
            "chunk_total": 2,
            "data_b64": b64[:cut],
        },
        "proxy_upload_attachment",
    )
    assert res["ok"] is True and res["partial"] is True and res["queued"] is False
    assert online.ws_hub.published == []

    res = online._handle_overlay_command(
        {
            "advisor_session_id": SID,
            "upload_id": "u1",
            "name": "notes.txt",
            "mime": "text/plain",
            "size_bytes": len(raw),
            "chunk_index": 1,
            "chunk_total": 2,
            "data_b64": b64[cut:],
        },
        "proxy_upload_attachment",
    )
    assert res["ok"] is True and res["queued"] is True
    assert res["redacted"] is True and res["name"] == "notes.txt"
    msg, roles = online.ws_hub.published[-1]
    assert roles == {"pwa_bridge"}
    assert msg["type"] == "proxy_upload_attachment"
    assert msg["mode"] == "inline"
    assert msg["advisor_session_id"] == SID and msg["ag_session_id"] == AG_ID
    assert msg["upload_id"] == "u1" and msg["redacted"] is True
    decoded = base64.b64decode(msg["data_b64"])
    assert fake_token.encode("utf-8") not in decoded
    assert b"[REDACTED:OPENAI_API_KEY]" in decoded
    assert res["size_bytes"] == msg["size_bytes"] == len(decoded)

    offline = _make_overlay_daemon(bridge_online=False)
    res = offline._handle_overlay_command(
        {
            "advisor_session_id": SID,
            "upload_id": "u2",
            "name": "a.txt",
            "mime": "text/plain",
            "size_bytes": 3,
            "chunk_index": 0,
            "chunk_total": 1,
            "data_b64": "YWJj",
        },
        "proxy_upload_attachment",
    )
    assert res["ok"] is False and res["error"] == "BRIDGE_OFFLINE"

    staged = online._handle_overlay_command(
        {"advisor_session_id": SID, "upload_id": "u3", "mode": "staged"},
        "proxy_upload_attachment",
    )
    assert staged["ok"] is False and staged["error"] == "UPLOAD_DEGRADED"

    bad_mime = online._handle_overlay_command(
        {
            "advisor_session_id": SID,
            "upload_id": "u4",
            "name": "evil.exe",
            "mime": "application/x-msdownload",
            "size_bytes": 3,
            "chunk_index": 0,
            "chunk_total": 1,
            "data_b64": "YWJj",
        },
        "proxy_upload_attachment",
    )
    assert bad_mime["ok"] is False and bad_mime["error"] == "UNSUPPORTED_MEDIA_TYPE"

    missing = _make_overlay_daemon(active=None, sessions={})
    res = missing._handle_overlay_command(
        {"advisor_session_id": "nope", "upload_id": "u5"},
        "proxy_upload_attachment",
    )
    assert res["ok"] is False and res["error"] == "SESSION_NOT_FOUND"


def test_overlay_proxy_sessions_list_and_switch_session():
    offline = _make_overlay_daemon(bridge_online=False)
    res = offline._handle_overlay_command(
        {"advisor_session_id": SID, "request_id": "l1"}, "proxy_sessions_list"
    )
    assert res["ok"] is False and res["error"] == "BRIDGE_OFFLINE"

    online = _make_overlay_daemon(bridge_online=True)
    res = online._handle_overlay_command(
        {"advisor_session_id": SID, "request_id": "l2"}, "proxy_sessions_list"
    )
    assert res["ok"] is True and res["queued"] is True and res["request_id"] == "l2"
    msg, roles = online.ws_hub.published[-1]
    assert roles == {"pwa_bridge"} and msg["type"] == "proxy_sessions_list"
    assert msg["advisor_session_id"] == SID and msg["ag_session_id"] == AG_ID

    missing_url = online._handle_overlay_command(
        {"advisor_session_id": SID}, "proxy_switch_session"
    )
    assert missing_url["ok"] is False and missing_url["error"] == "INVALID_REQUEST"

    bad_url = online._handle_overlay_command(
        {"advisor_session_id": SID, "url": "https://example.com/app/x"},
        "proxy_switch_session",
    )
    assert bad_url["ok"] is False and bad_url["error"] == "INVALID_GEMINI_URL"

    res = offline._handle_overlay_command(
        {"advisor_session_id": SID, "url": CHAT_NEW}, "proxy_switch_session"
    )
    assert res["ok"] is False and res["error"] == "BRIDGE_OFFLINE"

    bind_calls = []

    def _bind(sid, url, **kwargs):
        bind_calls.append((sid, url, kwargs))
        return {"ok": True, "session": {"advisor_session_id": sid, "gemini_chat_url": url}}

    online.bind_gemini_url = _bind
    online.ws_hub.published.clear()
    res = online._handle_overlay_command(
        {"advisor_session_id": SID, "url": CHAT_NEW, "session_id": "gem_abc", "request_id": "s1"},
        "proxy_switch_session",
    )
    assert res["ok"] is True and res["queued"] is True and res["request_id"] == "s1"
    assert bind_calls == [(SID, CHAT_NEW, {"allow_rebind": True})]
    msg, roles = online.ws_hub.published[-1]
    assert roles == {"pwa_bridge"} and msg["type"] == "proxy_switch_session"
    assert msg["url"] == CHAT_NEW and msg["session_id"] == "gem_abc"
    assert msg["explicit_user_action"] is True
    assert msg["advisor_session_id"] == SID and msg["ag_session_id"] == AG_ID

    def _conflict(sid, url, **kwargs):
        raise ApiError(409, "CHAT_ALREADY_BOUND", "already bound elsewhere")

    online.bind_gemini_url = _conflict
    res = online._handle_overlay_command(
        {"advisor_session_id": SID, "url": CHAT_OTHER}, "proxy_switch_session"
    )
    assert res["ok"] is False and res["error"] == "CHAT_ALREADY_BOUND"
    assert "already bound elsewhere" in res["message"]


def test_bind_gemini_url_allow_rebind_and_cross_session_guard():
    class _FakeDB:
        def __init__(self, sessions):
            self.sessions = {s["advisor_session_id"]: dict(s) for s in sessions}

        def get_session(self, sid):
            item = self.sessions.get(sid)
            return dict(item) if item else None

        def list_sessions(self, include_archived=True):
            return [dict(v) for v in self.sessions.values()]

    class _FakeFork:
        def __init__(self):
            self.calls = []

        def bind_gemini_chat_url(self, ag_id, url, expected_version):
            self.calls.append((ag_id, url, expected_version))
            return {
                "advisor_session_id": SID,
                "ag_session_id": ag_id,
                "version": expected_version + 1,
                "gemini_chat_url": url,
            }

    d = object.__new__(AdvisorDaemon)
    d.db = _FakeDB(
        [
            {
                "advisor_session_id": SID,
                "ag_session_id": AG_ID,
                "version": 2,
                "workspace_id": "ws1",
                "gemini_chat_url": CHAT_OLD,
            },
            {
                "advisor_session_id": "sid2",
                "ag_session_id": "ag2",
                "version": 1,
                "workspace_id": "ws1",
                "gemini_chat_url": CHAT_OTHER,
            },
        ]
    )
    d.op_lock = threading.Lock()
    d.fork_engine = _FakeFork()
    d.logs = []
    d.log = lambda *a, **k: d.logs.append((a, k))
    d.bind_gemini_url = AdvisorDaemon.bind_gemini_url.__get__(d)

    with pytest.raises(ApiError) as exc:
        d.bind_gemini_url(SID, CHAT_NEW)
    assert exc.value.code == "CHAT_REBIND_FORBIDDEN"
    assert d.fork_engine.calls == []

    result = d.bind_gemini_url(SID, CHAT_NEW, allow_rebind=True)
    assert result["ok"] is True
    assert result["session"]["gemini_chat_url"] == CHAT_NEW
    assert d.fork_engine.calls == [(AG_ID, CHAT_NEW, 2)]

    with pytest.raises(ApiError) as exc:
        d.bind_gemini_url(SID, CHAT_OTHER, allow_rebind=True)
    assert exc.value.code == "CHAT_ALREADY_BOUND"
    assert len(d.fork_engine.calls) == 1

    bare = d.bind_gemini_url(SID, "https://gemini.google.com/app")
    assert bare["ok"] is True and bare["pending"] is True
    assert len(d.fork_engine.calls) == 1


def test_bridge_proxy_ack_handlers_and_strict_session_validation():
    d = _make_bridge_daemon()

    ack = d._handle_bridge_command(
        {
            "advisor_session_id": SID,
            "request_id": "stop1",
            "ok": True,
            "stopped": True,
            "code": "STOPPED",
            "message": "m" * 400,
            "chat_url": CHAT_OLD,
        },
        "proxy_stop_ack",
    )
    assert ack["type"] == "bridge_ack" and ack["ok"] is True
    assert ack["command"] == "proxy_stop_ack" and ack["request_id"] == "stop1"
    msg = d.published_overlay[-1]
    assert msg["type"] == "proxy_stop_ack"
    assert msg["advisor_session_id"] == SID and msg["ag_session_id"] == AG_ID
    assert msg["request_id"] == "stop1" and msg["stopped"] is True
    assert msg["code"] == "STOPPED" and len(msg["message"]) == 300
    assert msg["chat_url"] == CHAT_OLD and msg["created_at"]

    ack = d._handle_bridge_command(
        {
            "advisor_session_id": SID,
            "upload_id": "u1",
            "name": "a.txt",
            "mime": "text/plain",
            "size_bytes": "123",
            "ok": False,
            "code": "UPLOAD_FAILED",
            "error": "e" * 400,
            "method": "DataTransfer",
            "message": "x" * 400,
            "chat_url": CHAT_OLD,
        },
        "proxy_upload_ack",
    )
    assert ack["type"] == "bridge_ack" and ack["command"] == "proxy_upload_ack"
    assert ack["upload_id"] == "u1"
    msg = d.published_overlay[-1]
    assert msg["type"] == "proxy_upload_ack"
    assert msg["size_bytes"] == 123 and msg["ok"] is False
    assert msg["code"] == "UPLOAD_FAILED" and msg["method"] == "DataTransfer"
    assert len(msg["error"]) == 300 and len(msg["message"]) == 300
    assert msg["ag_session_id"] == AG_ID

    many = [
        {"id": f"id{i}", "url": f"https://gemini.google.com/app/s{i}", "title": f"T{i}"}
        for i in range(45)
    ]
    ack = d._handle_bridge_command(
        {"advisor_session_id": SID, "sessions": many}, "proxy_sessions_list"
    )
    assert ack["command"] == "proxy_sessions_list" and ack["sessions_count"] == 40
    msg = d.published_overlay[-1]
    assert msg["type"] == "proxy_sessions_list"
    assert len(msg["sessions"]) == 40 and msg["sessions"][0]["id"] == "id0"
    assert msg["sessions"][-1]["id"] == "id39"

    ack = d._handle_bridge_command(
        {
            "advisor_session_id": SID,
            "sessions": [
                {
                    "id": "i" * 200,
                    "url": "https://gemini.google.com/app/x",
                    "title": "T" * 300,
                    "active": True,
                    "updated_at": "u" * 120,
                },
                "bad",
                {"url": "   "},
            ],
        },
        "proxy_sessions_list",
    )
    assert ack["sessions_count"] == 1
    msg = d.published_overlay[-1]
    assert len(msg["sessions"]) == 1
    only = msg["sessions"][0]
    assert len(only["id"]) == 120 and only["session_id"] == only["id"]
    assert len(only["title"]) == 160 and len(only["updated_at"]) == 80
    assert only["active"] is True

    ack = d._handle_bridge_command(
        {
            "advisor_session_id": SID,
            "session_id": "g1",
            "url": CHAT_NEW,
            "title": "Chat",
            "active_model": "M",
            "active_thinking": "High",
            "turns": [{"role": "user", "text": f"m{i}"} for i in range(45)],
        },
        "proxy_session_snapshot",
    )
    assert ack["command"] == "proxy_session_snapshot" and ack["turns_count"] == 40
    msg = d.published_overlay[-1]
    assert msg["type"] == "proxy_session_snapshot"
    assert len(msg["turns"]) == 40
    assert msg["turns"][0]["text"] == "m5" and msg["turns"][-1]["text"] == "m44"
    assert msg["url"] == CHAT_NEW and msg["chat_url"] == CHAT_NEW

    ack = d._handle_bridge_command(
        {
            "advisor_session_id": SID,
            "turns": [
                "bad",
                {"role": "user", "kind": "user_input", "text": "hello", "turn_id": "t" * 200},
                {"role": "GEMINI", "text": None, "answer": "a" * 30000},
                {"role": "weird", "text": "x"},
                {"role": "user", "text": "   "},
            ],
        },
        "proxy_session_snapshot",
    )
    assert ack["turns_count"] == 3
    turns = d.published_overlay[-1]["turns"]
    assert turns[0]["role"] == "user" and turns[0]["kind"] == "user_input"
    assert turns[0]["text"] == "hello" and len(turns[0]["turn_id"]) == 120
    assert turns[1]["role"] == "gemini" and turns[1]["kind"] == "answer"
    assert len(turns[1]["text"]) == 24000
    assert turns[2]["role"] == "gemini" and turns[2]["kind"] == "answer"

    d._active_session_id = None
    err = d._handle_bridge_command({"ok": True}, "proxy_stop_ack")
    assert err["type"] == "ws_error" and err["error"] == "SESSION_ID_REQUIRED"

    err = d._handle_bridge_command(
        {"advisor_session_id": "missing", "ok": True}, "proxy_upload_ack"
    )
    assert err["type"] == "ws_error" and err["error"] == "SESSION_NOT_FOUND"


def test_r7_1_browser_bridge_and_overlay_static_contracts():
    content = (ROOT / "browser_bridge" / "content.js").read_text(encoding="utf-8")
    for needle in (
        "triggerStopGeneration",
        "findUploadInput",
        "injectAttachmentFile",
        "decodeBase64ToBytes",
        "canonicalSessionUrl",
        "scrapeSessionList",
        "waitForSnapshotReady",
        "extractFullSessionSnapshot",
        "switchSessionById",
        "ClipboardEvent",
        "DataTransfer",
        "AG_ADVISOR_STOP_GENERATION",
        "AG_ADVISOR_UPLOAD_ATTACHMENT",
        "AG_ADVISOR_GET_SESSIONS",
        "AG_ADVISOR_GET_SESSION_SNAPSHOT",
        "AG_ADVISOR_SWITCH_SESSION",
    ):
        assert needle in content, needle

    background = (ROOT / "browser_bridge" / "background.js").read_text(encoding="utf-8")
    for needle in (
        "proxy_stop_generation",
        "proxy_upload_attachment",
        "proxy_sessions_list",
        "proxy_switch_session",
        "handleStopGeneration",
        "handleUploadAttachment",
        "handleSessionsList",
        "handleSwitchSession",
        "sendProxyStopAck",
        "sendProxyUploadAck",
        "sendProxySessionsList",
        "sendProxySessionSnapshot",
    ):
        assert needle in background, needle

    overlay = (ROOT / "ui" / "overlay" / "src" / "main.jsx").read_text(encoding="utf-8")
    for needle in (
        "proxy_stop_generation",
        "proxy_upload_attachment",
        "proxy_sessions_list",
        "proxy_switch_session",
        "proxy_session_snapshot",
        "snapshotTurnsToMessages",
        "attachment-chip",
        "stop-btn",
        "session-drawer",
    ):
        assert needle in overlay, needle

    bundle = (ROOT / "daemon" / "static" / "overlay" / "bundle.js").read_text(encoding="utf-8")
    assert len(bundle) > 200_000
    for needle in (
        "proxy_stop_generation",
        "proxy_upload_attachment",
        "proxy_sessions_list",
        "proxy_switch_session",
        "proxy_session_snapshot",
        "session-drawer",
        "stop-btn",
        "attachment-chip",
    ):
        assert needle in bundle, needle


def test_r7_1_inject_only_dispatch_forwards_without_polluting_history():
    d = _make_overlay_daemon(bridge_online=True)
    added = []
    gates = []
    dispatched = []
    d._resolve_overlay_session = lambda payload, create_if_missing=True: dict(d._sessions[SID])
    d._overlay_add_message = lambda sid, **kw: added.append((sid, kw))
    d._set_remote_soft_tool_gate = lambda prompt, payload: gates.append((prompt, dict(payload)))
    d._dispatch_prompt_async = lambda **kw: dispatched.append(kw)

    res = d._handle_overlay_command(
        {"advisor_session_id": SID, "text": "[R7.1] inject-only probe", "inject_only": True},
        "user_send_to_gemini",
    )
    assert res["ok"] is True and res["queued"] is True
    assert res["inject_only"] is True and res["mode"] == "user"
    assert len(dispatched) == 1
    kw = dispatched[0]
    assert kw["inject_only"] is True and kw["mode"] == "user"
    assert kw["prompt"] == "[R7.1] inject-only probe"
    assert kw["session"]["advisor_session_id"] == SID
    assert added == [] and gates == []

    d2 = _make_overlay_daemon(bridge_online=True)
    added2 = []
    gates2 = []
    dispatched2 = []
    d2._resolve_overlay_session = lambda payload, create_if_missing=True: dict(d2._sessions[SID])
    d2._overlay_add_message = lambda sid, **kw: added2.append((sid, kw))
    d2._set_remote_soft_tool_gate = lambda prompt, payload: gates2.append((prompt, dict(payload)))
    d2._dispatch_prompt_async = lambda **kw: dispatched2.append(kw)
    res2 = d2._handle_overlay_command(
        {"advisor_session_id": SID, "text": "real submit"}, "user_send_to_gemini"
    )
    assert res2["ok"] is True and res2["inject_only"] is False
    assert len(added2) == 1 and len(gates2) == 1
    assert "inject_only" not in dispatched2[0]


class _FakePerfTracer:
    def __init__(self, enabled=True):
        self.enabled = enabled
        self.records = []

    def record(self, layer, op, **kwargs):
        self.records.append((layer, op, dict(kwargs)))


class _FakeAutoHandoff:
    def __init__(self):
        self.calls = []
        self.result = {"ok": True, "accepted": True, "handoff": {"state": "submitted"}}

    def handle_dispatch_ack(self, payload, sid):
        self.calls.append((dict(payload), sid))
        return dict(self.result)


def test_r7_1_dispatch_ack_trace_and_user_mode_bypass():
    d = _make_bridge_daemon()
    tracer = _FakePerfTracer(enabled=True)
    handoff = _FakeAutoHandoff()
    d.perf_tracer = tracer
    d.auto_handoff = handoff
    user_ack = {
        "type": "dispatch_ack",
        "advisor_session_id": SID,
        "stage": "INJECTED",
        "ok": True,
        "mode": "user",
        "request_id": "req_inject_1",
        "injected_at_ms": 1700000000123,
        "ts_ms": 1700000000456,
        "submitted_confirmed": False,
        "method": "inject_only",
        "chat_url": CHAT_OLD,
    }
    res = d._handle_bridge_command(user_ack, "dispatch_ack")
    assert res["type"] == "bridge_ack" and res["ok"] is True and res["accepted"] is True
    assert handoff.calls == []
    assert len(tracer.records) == 1
    layer, op, rec = tracer.records[0]
    assert (layer, op) == ("ws", "recv")
    assert rec["msg_type"] == "dispatch_ack" and rec["stage"] == "INJECTED"
    assert rec["mode"] == "user" and rec["ok"] is True
    assert rec["ack_ts_ms"] == 1700000000456 and rec["injected_at_ms"] == 1700000000123
    assert rec["submitted_confirmed"] is False
    assert rec["request_id"] == "req_inject_1" and rec["method"] == "inject_only"
    assert rec["payload_bytes"] > 0

    # Handoff/automation acks still go through auto_handoff.
    handoff_ack = {
        "type": "dispatch_ack",
        "advisor_session_id": SID,
        "stage": "SUBMITTED",
        "ok": True,
        "mode": "review",
        "handoff_id": "ho_1",
        "idempotency_key": "idem_1",
        "ts_ms": 1700000000999,
    }
    res2 = d._handle_bridge_command(handoff_ack, "dispatch_ack")
    assert res2["type"] == "bridge_ack" and res2["ok"] is True
    assert len(handoff.calls) == 1
    assert handoff.calls[0][1] == SID
    assert tracer.records[-1][2]["stage"] == "SUBMITTED"
    assert tracer.records[-1][2]["mode"] == "review"

    # Disabled tracer stays silent.
    d.perf_tracer = _FakePerfTracer(enabled=False)
    before = len(tracer.records)
    res3 = d._handle_bridge_command(user_ack, "dispatch_ack")
    assert res3["ok"] is True
    assert len(tracer.records) == before


def test_r7_1_inject_only_source_contracts():
    content = (ROOT / "browser_bridge" / "content.js").read_text(encoding="utf-8")
    assert "clearInputText" in content
    assert "msg.inject_only === true" in content
    assert "mode: msg.mode || null" in content
    stage_pos = content.index('type: "bridge_dispatch_stage"')
    inject_only_pos = content.index("if (msg.inject_only === true)")
    sleep_pos = content.index("await sleep(160)", stage_pos)
    assert stage_pos < inject_only_pos < sleep_pos

    background = (ROOT / "browser_bridge" / "background.js").read_text(encoding="utf-8")
    assert "inject_only: injectOnly" in background
    assert "isUserDispatch && !injectOnly" not in background
    assert "Boolean(idempotencyKey || msg.handoff_id || isUserDispatch)" in background
    assert "if (injectOnly) {" in background
    assert "inject_only: true," in background
    assert 'stage: "INJECTED"' in background
    assert "inject_only: payload.inject_only === true" in background
    assert "appWindowWithTabs" in background

    daemon_src = (ROOT / "daemon" / "main.py").read_text(encoding="utf-8")
    assert "inject_only: bool = False" in daemon_src
    assert 'payload["inject_only"] = True' in daemon_src
    assert 'msg_type="dispatch_ack"' in daemon_src
    assert 'payload.get("inject_only") is True' in daemon_src
    assert "turn_inject_only_timeout_s" in daemon_src

