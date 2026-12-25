"""R21 input-layer context slimming helpers (pure, deterministic).

Implements:
- mixed CJK/ASCII token estimation
- diff filtering/degradation for review payloads
- AST/regex repository map skeletons
- structured log truncation for non-zero verification failures
"""

from __future__ import annotations

import ast
import hashlib
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

LOCKFILE_NAMES = frozenset(
    {
        "package-lock.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "poetry.lock",
        "uv.lock",
        "pipfile.lock",
        "cargo.lock",
        "go.sum",
        "composer.lock",
        "gemfile.lock",
        "bun.lockb",
        "bun.lock",
    }
)
LOCKFILE_SUFFIXES = (".lock", ".min.js", ".min.css", ".map", ".snap")
GENERATED_SUFFIXES = (".pyc", ".pyo", ".class", ".dll", ".so", ".dylib", ".exe", ".whl", ".zip", ".png", ".jpg", ".jpeg", ".gif", ".pdf")
GENERATED_MARKERS = (
    "/dist/",
    "/build/",
    "/node_modules/",
    "/__pycache__/",
    "/.next/",
    "/coverage/",
    "/vendor/",
    "generated/",
    "_pb2.py",
    ".pb.go",
)
PYTHON_SUFFIXES = (".py", ".pyi")
CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af]")
HUNK_RE = re.compile(r"^@@\s+-(\d+)(?:,(\d+))?\s+\+(\d+)(?:,(\d+))?\s+@@")


def estimate_tokens_mixed(text: str) -> int:
    """Conservative mixed-script token estimate: ceil(cjk + other / 3.5)."""

    raw = "" if text is None else str(text)
    if not raw:
        return 0
    cjk = len(CJK_RE.findall(raw))
    other = max(0, len(raw) - cjk)
    return int(math.ceil(cjk * 1.0 + other / 3.5))


@dataclass
class SlimDiffResult:
    diff: str
    filtered_files: list[dict[str, str]] = field(default_factory=list)
    kept_files: list[str] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)
    truncated: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "diff": self.diff,
            "filtered_files": [dict(item) for item in self.filtered_files],
            "kept_files": list(self.kept_files),
            "stats": dict(self.stats),
            "truncated": bool(self.truncated),
        }


def _norm_path(path: str) -> str:
    text = str(path or "").replace("\\", "/").strip()
    while text.startswith("./"):
        text = text[2:]
    return text


def _path_from_diff_header(line: str) -> str:
    # diff --git a/foo.py b/foo.py
    match = re.match(r"^diff --git\s+a/(.+?)\s+b/(.+)$", line.strip())
    if match:
        return _norm_path(match.group(2))
    if line.startswith("+++ ") or line.startswith("--- "):
        raw = line[4:].strip().split("\t")[0].strip()
        if raw.startswith("a/") or raw.startswith("b/"):
            raw = raw[2:]
        return _norm_path(raw)
    return ""


def _split_diff_sections(raw_diff: str) -> list[dict[str, Any]]:
    text = "" if raw_diff is None else str(raw_diff)
    if not text.strip():
        return []
    lines = text.splitlines(keepends=True)
    sections: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    saw_git_header = any(line.startswith("diff --git ") for line in lines)
    if not saw_git_header and any(line.startswith("--- ") for line in lines):
        current = {"path": "", "lines": []}
        sections.append(current)
    for line in lines:
        if line.startswith("diff --git "):
            current = {"path": _path_from_diff_header(line), "lines": [line]}
            sections.append(current)
            continue
        if current is None:
            current = {"path": "", "lines": []}
            sections.append(current)
        else:
            if not current.get("path") and (line.startswith("+++ ") or line.startswith("--- ")):
                candidate = _path_from_diff_header(line)
                if candidate and candidate != "/dev/null":
                    current["path"] = candidate
        current["lines"].append(line)
    return sections


def _is_lockfile(path: str) -> bool:
    name = Path(path).name.lower()
    if name in LOCKFILE_NAMES:
        return True
    return any(name.endswith(suffix) for suffix in LOCKFILE_SUFFIXES)


def _is_generated(path: str) -> bool:
    norm = "/" + _norm_path(path).lower()
    name = Path(norm).name
    if any(name.endswith(suffix) for suffix in GENERATED_SUFFIXES):
        return True
    return any(marker in norm for marker in GENERATED_MARKERS)


def _is_binary_section(lines: Sequence[str]) -> bool:
    for line in lines:
        if "Binary files " in line and " differ" in line:
            return True
        if line.startswith("GIT binary patch"):
            return True
        if "\x00" in line:
            return True
    return False


def _is_python_path(path: str) -> bool:
    return Path(path).suffix.lower() in PYTHON_SUFFIXES


def _is_pure_whitespace_change(lines: Sequence[str], path: str) -> bool:
    if _is_python_path(path):
        return False
    minus: list[str] = []
    plus: list[str] = []
    for line in lines:
        if line.startswith("+++") or line.startswith("---"):
            continue
        if line.startswith("-"):
            minus.append(re.sub(r"\s+", "", line[1:]))
        elif line.startswith("+"):
            plus.append(re.sub(r"\s+", "", line[1:]))
    if not minus and not plus:
        return False
    return sorted(minus) == sorted(plus)


def _section_line_counts(lines: Sequence[str]) -> tuple[int, int]:
    added = 0
    removed = 0
    for line in lines:
        if line.startswith("+++") or line.startswith("---"):
            continue
        if line.startswith("+") and not line.startswith("+++"):
            added += 1
        elif line.startswith("-") and not line.startswith("---"):
            removed += 1
    return added, removed


def filter_and_trim_diff(raw_diff: str, max_chars: int = 8000) -> SlimDiffResult:
    """Filter noisy diff sections and degrade oversize diffs to stat + file list."""

    raw = "" if raw_diff is None else str(raw_diff)
    sections = _split_diff_sections(raw)
    kept_sections: list[str] = []
    filtered: list[dict[str, str]] = []
    kept_files: list[str] = []
    total_added = 0
    total_removed = 0

    for section in sections:
        path = _norm_path(str(section.get("path") or ""))
        lines = list(section.get("lines") or [])
        if not lines:
            continue
        reason = ""
        if path and _is_lockfile(path):
            reason = "lockfile"
        elif _is_binary_section(lines):
            reason = "binary"
        elif path and _is_generated(path):
            reason = "generated"
        elif _is_pure_whitespace_change(lines, path):
            reason = "whitespace_only"
        if reason:
            filtered.append({"path": path or "<unknown>", "reason": reason})
            continue
        added, removed = _section_line_counts(lines)
        total_added += added
        total_removed += removed
        if path and path not in kept_files:
            kept_files.append(path)
        kept_sections.append("".join(lines))

    filtered_diff = "".join(kept_sections)
    truncated = False
    degraded = False
    if max_chars > 0 and len(filtered_diff) > max_chars:
        truncated = True
        degraded = True
        stat_lines = ["diff_stat: truncated_to_stat"]
        for file_path in kept_files:
            section_lines: list[str] = []
            for section in sections:
                if _norm_path(str(section.get("path") or "")) == file_path:
                    section_lines.extend(section.get("lines") or [])
            added, removed = _section_line_counts(section_lines)
            stat_lines.append(f"- {file_path}: +{added}/-{removed}")
        stat_lines.append("files:")
        for file_path in kept_files:
            stat_lines.append(f"- {file_path}")
        candidate = "\n".join(stat_lines) + "\n"
        if len(candidate) > max_chars:
            candidate = candidate[: max(0, max_chars - 1)].rstrip() + "…"
        filtered_diff = candidate

    stats = {
        "raw_chars": len(raw),
        "raw_estimated_tokens": estimate_tokens_mixed(raw),
        "kept_chars": len(filtered_diff),
        "kept_estimated_tokens": estimate_tokens_mixed(filtered_diff),
        "added_lines": total_added,
        "removed_lines": total_removed,
        "filtered_count": len(filtered),
        "kept_count": len(kept_files),
        "truncated": truncated,
        "degraded_to_stat": degraded,
        "max_chars": int(max_chars),
    }
    return SlimDiffResult(
        diff=filtered_diff,
        filtered_files=filtered,
        kept_files=kept_files,
        stats=stats,
        truncated=truncated,
    )


@dataclass
class FileSkeleton:
    path: str
    extractor: str
    skeleton: str
    cache_hit: bool = False
    error: str = ""
    byte_size: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "extractor": self.extractor,
            "skeleton": self.skeleton,
            "cache_hit": bool(self.cache_hit),
            "error": self.error,
            "byte_size": int(self.byte_size),
        }


def _decorator_name(node: ast.AST) -> str:
    try:
        return ast.unparse(node)
    except Exception:
        return node.__class__.__name__


def _format_py_arg(arg: ast.arg, default: ast.AST | None = None) -> str:
    text = arg.arg
    if arg.annotation is not None:
        try:
            text += f": {ast.unparse(arg.annotation)}"
        except Exception:
            pass
    if default is not None:
        try:
            text += f" = {ast.unparse(default)}"
        except Exception:
            text += " = ..."
    return text


def _format_py_signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    args = node.args
    parts: list[str] = []
    pos = list(args.posonlyargs) + list(args.args)
    defaults = list(args.defaults)
    default_offset = len(pos) - len(defaults)
    for idx, arg in enumerate(pos):
        default = defaults[idx - default_offset] if idx >= default_offset else None
        parts.append(_format_py_arg(arg, default))
        if args.posonlyargs and idx == len(args.posonlyargs) - 1:
            parts.append("/")
    if args.vararg is not None:
        parts.append("*" + _format_py_arg(args.vararg))
    elif args.kwonlyargs:
        parts.append("*")
    for arg, default in zip(args.kwonlyargs, args.kw_defaults):
        parts.append(_format_py_arg(arg, default))
    if args.kwarg is not None:
        parts.append("**" + _format_py_arg(args.kwarg))
    ret = ""
    if node.returns is not None:
        try:
            ret = f" -> {ast.unparse(node.returns)}"
        except Exception:
            ret = " -> ..."
    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    return f"{prefix} {node.name}({', '.join(parts)}){ret}: ..."


def _py_skeleton(source: str) -> str:
    tree = ast.parse(source)
    out: list[str] = []
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            try:
                line = ast.unparse(node)
            except Exception:
                continue
            if len(out) < 40:
                out.append(line)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                out.append(f"@{_decorator_name(dec)}")
            out.append(_format_py_signature(node))
        elif isinstance(node, ast.ClassDef):
            for dec in node.decorator_list:
                out.append(f"@{_decorator_name(dec)}")
            bases = ", ".join(_decorator_name(b) for b in node.bases)
            header = f"class {node.name}({bases}):" if bases else f"class {node.name}:"
            out.append(header)
            if not node.body:
                out.append("    ...")
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    for dec in child.decorator_list:
                        out.append(f"    @{_decorator_name(dec).replace(chr(10), ' ')}")
                    out.append("    " + _format_py_signature(child))
                elif isinstance(child, ast.AnnAssign) and isinstance(child.target, ast.Name):
                    try:
                        ann = ast.unparse(child.annotation)
                    except Exception:
                        ann = "..."
                    out.append(f"    {child.target.id}: {ann}")
        elif isinstance(node, ast.Assign):
            targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
            if targets and len(out) < 60:
                out.append(f"{', '.join(targets)} = ...")
    return "\n".join(out).strip() or "# empty module"


def _py_regex_fallback(source: str) -> str:
    lines: list[str] = []
    for raw in source.splitlines():
        stripped = raw.strip()
        if re.match(r"^(async\s+def|def|class)\s+", stripped) or stripped.startswith("@"):
            lines.append(stripped.rstrip("{:") + (": ..." if stripped.endswith(":") else ""))
    return "\n".join(lines[:80]) or "# unparsable python module"


def _js_ts_skeleton(source: str) -> str:
    out: list[str] = []
    patterns = (
        re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+[\w$]+"),
        re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:abstract\s+)?class\s+[\w$]+"),
        re.compile(r"^\s*(?:export\s+)?(?:interface|type|enum)\s+[\w$]+"),
        re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+[\w$]+\s*=\s*(?:async\s*)?\("),
        re.compile(r"^\s*(?:public|private|protected|static|async|\s)+[\w$]+\s*\([^;]*\)\s*(?::[^{]+)?\{"),
    )
    for raw in source.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("//"):
            continue
        if any(p.search(raw) for p in patterns):
            line = re.sub(r"\{.*$", "{ ...", stripped)
            if len(line) > 220:
                line = line[:220] + "…"
            out.append(line)
        if len(out) >= 120:
            break
    return "\n".join(out).strip() or "// no skeleton signatures"


def _sql_skeleton(source: str) -> str:
    out: list[str] = []
    for raw in source.splitlines():
        stripped = raw.strip()
        if re.match(
            r"^(CREATE|ALTER|DROP|INSERT|UPDATE|DELETE|PRAGMA|--\s*R\d+|--\s*@)",
            stripped,
            flags=re.IGNORECASE,
        ):
            out.append(stripped[:240])
        if len(out) >= 100:
            break
    return "\n".join(out).strip() or "-- no sql skeleton"


def _text_skeleton(source: str) -> str:
    out: list[str] = []
    for raw in source.splitlines():
        stripped = raw.strip()
        if not stripped:
            continue
        out.append(stripped[:200])
        if len(out) >= 20:
            break
    return "\n".join(out)


def _extract_skeleton(path: Path) -> tuple[str, str]:
    try:
        source = path.read_text(encoding="utf-8", errors="replace")
    except Exception as exc:
        return "unreadable", f"# unreadable: {exc}"
    suffix = path.suffix.lower()
    if suffix in PYTHON_SUFFIXES:
        try:
            return "python_ast", _py_skeleton(source)
        except Exception:
            return "python_regex_fallback", _py_regex_fallback(source)
    if suffix in (".js", ".jsx", ".mjs", ".cjs"):
        return "js_regex", _js_ts_skeleton(source)
    if suffix in (".ts", ".tsx"):
        return "ts_regex", _js_ts_skeleton(source)
    if suffix == ".sql":
        return "sql_regex", _sql_skeleton(source)
    return "text_head", _text_skeleton(source)


def _cache_key_for(rel_path: str, stat_sig: str) -> str:
    raw = f"{rel_path}|{stat_sig}".encode("utf-8", errors="replace")
    return hashlib.sha256(raw).hexdigest()


def build_repo_map(
    ws_root: Path,
    rel_paths: Sequence[str],
    cache_get: Callable[[str], Any] | None = None,
    cache_put: Callable[..., Any] | None = None,
) -> list[FileSkeleton]:
    """Build skeleton skeletons for requested repo paths with optional cache hooks."""

    root = Path(ws_root).expanduser().resolve()
    out: list[FileSkeleton] = []
    for raw_rel in rel_paths or []:
        raw_norm = str(raw_rel or "").replace("\\", "/").strip()
        if not raw_norm:
            continue
        if Path(raw_norm).is_absolute() or any(part == ".." for part in raw_norm.split("/")):
            out.append(
                FileSkeleton(
                    path=raw_norm,
                    extractor="blocked",
                    skeleton=f"# {raw_norm}: outside workspace",
                    error="PATH_OUTSIDE_WORKSPACE",
                )
            )
            continue
        rel = _norm_path(raw_norm)
        if not rel:
            continue
        candidate = (root / rel).resolve()
        try:
            candidate.relative_to(root)
        except Exception:
            out.append(FileSkeleton(path=rel, extractor="blocked", skeleton=f"# {rel}: outside workspace", error="PATH_OUTSIDE_WORKSPACE"))
            continue
        if not candidate.is_file():
            out.append(FileSkeleton(path=rel, extractor="missing", skeleton=f"# {rel}: not found", error="FILE_NOT_FOUND"))
            continue
        try:
            st = candidate.stat()
            stat_sig = f"{candidate.suffix.lower()}|{st.st_size}|{st.st_mtime_ns}"
        except Exception:
            stat_sig = f"{candidate.suffix.lower()}|0|0"
        key = _cache_key_for(rel, stat_sig)
        if callable(cache_get):
            try:
                cached = cache_get(key)
                if isinstance(cached, Mapping):
                    text = cached.get("skeleton_text") or cached.get("skeleton") or ""
                    extractor = str(cached.get("extractor") or "cache")
                else:
                    text = str(cached or "")
                    extractor = "cache"
                if text:
                    out.append(
                        FileSkeleton(
                            path=rel,
                            extractor=extractor,
                            skeleton=text,
                            cache_hit=True,
                            byte_size=int(st.st_size) if "st" in locals() else 0,
                        )
                    )
                    continue
            except Exception:
                pass
        extractor, skeleton = _extract_skeleton(candidate)
        size = int(st.st_size) if "st" in locals() else 0
        if callable(cache_put) and extractor not in ("unreadable",):
            try:
                cache_put(key, extractor, skeleton)
            except TypeError:
                try:
                    cache_put(key, {"extractor": extractor, "skeleton_text": skeleton})
                except Exception:
                    pass
            except Exception:
                pass
        out.append(
            FileSkeleton(
                path=rel,
                extractor=extractor,
                skeleton=skeleton,
                cache_hit=False,
                byte_size=size,
            )
        )
    return out


_ASSERTION_HINT_RE = re.compile(
    r"(AssertionError|Expected|Actual|assert\s+|Traceback|E\s+assert|^\s*[+-]\s*\d+\s*=|FAILED\s+|ERROR\s+)",
    flags=re.IGNORECASE,
)
_FAILED_TEST_RE = re.compile(
    r"(?:FAILED|ERROR)\s+([^\s]+(?:::[^\s]+)?)|(?:^|\s)not ok\s+\d+\s*-\s*([^\n]+)|✖\s*([^\n]+)"
)
_FRAME_RE = re.compile(r'File\s+"([^"]+)",\s+line\s+(\d+)|^\s*at\s+([^\s(]+)\s*\(([^)]+)\)|([\w./\\-]+\.(?:py|js|ts|mjs)):(\d+)')


def _is_noisy_frame(frame: str) -> bool:
    lower = frame.lower().replace("\\", "/")
    return any(
        marker in lower
        for marker in (
            "site-packages/pytest",
            "site-packages/_pytest",
            "node_modules/",
            "/usr/lib/python",
            "runtime/",
            "unittest/case.py",
            "pluggy/",
            "iniconfig/",
        )
    )


def truncate_structured_log(raw_log: str, exit_code: int, max_chars: int = 1800) -> dict[str, Any]:
    """Return a structured, bounded summary for verification logs."""

    raw = "" if raw_log is None else str(raw_log)
    try:
        code = int(exit_code)
    except Exception:
        code = 1
    if code == 0:
        return {
            "exit_code": 0,
            "passed": True,
            "failed_tests": [],
            "assertion_excerpt": "",
            "stack_frames": [],
            "excerpt": "exit 0",
            "raw_chars": len(raw),
            "truncated": False,
            "estimated_tokens": 1,
        }

    lines = raw.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    failed_tests: list[str] = []
    seen_tests: set[str] = set()
    for idx, line in enumerate(lines):
        for match in _FAILED_TEST_RE.finditer(line):
            value = next((g.strip() for g in match.groups() if g and g.strip()), "")
            if value and value not in seen_tests:
                seen_tests.add(value)
                failed_tests.append(value[:200])
        if line.strip().startswith("FAILED ") and " - " in line and len(failed_tests) < 30:
            candidate = line.strip()[7:].split(" - ", 1)[0].strip()
            if candidate and candidate not in seen_tests:
                seen_tests.add(candidate)
                failed_tests.append(candidate[:200])
        if len(failed_tests) >= 30:
            break

    assertion_lines: list[str] = []
    for idx, line in enumerate(lines):
        if _ASSERTION_HINT_RE.search(line):
            start = max(0, idx - 1)
            end = min(len(lines), idx + 3)
            for candidate in lines[start:end]:
                stripped = candidate.rstrip()
                if stripped and stripped not in assertion_lines:
                    assertion_lines.append(stripped[:300])
            if len(assertion_lines) >= 24:
                break
    assertion_excerpt = "\n".join(assertion_lines[:24])
    if len(assertion_excerpt) > 900:
        assertion_excerpt = assertion_excerpt[:899] + "…"

    business_frames: list[str] = []
    all_frames: list[str] = []
    for line in lines:
        if _FRAME_RE.search(line):
            clipped = line.strip()[:300]
            if clipped not in all_frames:
                all_frames.append(clipped)
            if not _is_noisy_frame(line) and clipped not in business_frames:
                business_frames.append(clipped)
            if len(business_frames) >= 5:
                break
    frames = business_frames[:5] or all_frames[-5:]

    blocks: list[str] = [f"exit_code={code}"]
    if failed_tests:
        blocks.append("failed_tests:\n" + "\n".join(f"- {item}" for item in failed_tests[:15]))
    if assertion_excerpt:
        blocks.append("assertion:\n" + assertion_excerpt)
    if frames:
        blocks.append("frames:\n" + "\n".join(f"- {frame}" for frame in frames))
    if len(blocks) == 1:
        tail = "\n".join(line.rstrip() for line in lines[-25:] if line.strip())
        blocks.append(tail[: max(200, max_chars - 80)])
    excerpt = "\n".join(blocks)
    truncated = len(excerpt) > max_chars
    if truncated:
        excerpt = excerpt[: max(0, max_chars - 1)].rstrip() + "…"
    return {
        "exit_code": code,
        "passed": False,
        "failed_tests": failed_tests[:30],
        "assertion_excerpt": assertion_excerpt,
        "stack_frames": frames,
        "excerpt": excerpt,
        "raw_chars": len(raw),
        "truncated": truncated,
        "estimated_tokens": estimate_tokens_mixed(excerpt),
    }
