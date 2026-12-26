"""Generic, zero-LLM planning-doc index generator/refresher (R40).

Scans a workspace with static analysis only, writes/maintains the three
``docs/planning`` Markdown documents inside explicit ``AG_AUTO`` fences, and
never touches human-authored text outside those fences.  No project-specific
names or paths are hardcoded.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Iterable, Mapping

try:
    from daemon.path_policy import is_secret_path
except ImportError:  # pragma: no cover - copied alone; the checks below still apply
    def is_secret_path(rel_path: str) -> bool:
        return False

try:  # pragma: no cover - fallback keeps the module usable when copied alone
    from daemon.proc_utils import hidden_subprocess_kwargs
except Exception:  # pragma: no cover
    def hidden_subprocess_kwargs() -> dict[str, Any]:
        import subprocess as _sp

        if os.name != "nt":
            return {}
        kwargs: dict[str, Any] = {}
        flag = int(getattr(_sp, "CREATE_NO_WINDOW", 0) or 0)
        if flag:
            kwargs["creationflags"] = flag
        startupinfo = _sp.STARTUPINFO()
        startupinfo.dwFlags |= _sp.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = getattr(_sp, "SW_HIDE", 0)
        kwargs["startupinfo"] = startupinfo
        return kwargs

try:  # pragma: no cover - fallback keeps the CLI usable when copied alone
    from daemon.redactor import redact_secrets as _redact_secrets
except Exception:  # pragma: no cover
    _TOKEN_RE = re.compile(
        r"(?i)(api[_-]?key|token|secret|password|authorization)\s*[:=]\s*[^\s\"',;]+"
    )

    def _redact_secrets(text: str) -> str:
        return _TOKEN_RE.sub(lambda m: f"{m.group(1)}=[REDACTED]", text)


PROJECT_BRIEF_REL = "docs/planning/00_PROJECT_BRIEF.md"
CURRENT_PHASE_REL = "docs/planning/01_CURRENT_PHASE.md"
FILE_INDEX_REL = "docs/planning/02_FILE_INDEX.md"
PLANNING_DOCS = (PROJECT_BRIEF_REL, CURRENT_PHASE_REL, FILE_INDEX_REL)

SCHEMA_VERSION = "v1"
MAX_DOC_BYTES = 60_000
MAX_FILES = 250
MAX_SYMBOLS = 14
PLACEHOLDER_ROLE = "[待补充作用]"
SUMMARY_LIMIT = 60
AUTO_BLOCK_BUDGET = 52_000

_EXCLUDE_DIRS = {
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    "dist",
    "build",
    "out",
    "target",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
    ".gradle",
    ".idea",
    "coverage",
    ".next",
    ".nuxt",
    ".cache",
}
_EXCLUDE_SUFFIXES = {
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".jks",
    ".keystore",
    ".sqlite",
    ".sqlite3",
    ".db",
    ".pyc",
    ".pyo",
    ".class",
    ".o",
    ".a",
    ".dll",
    ".exe",
    ".so",
    ".dylib",
    ".zip",
    ".tar",
    ".gz",
    ".7z",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".ico",
    ".pdf",
    ".woff",
    ".woff2",
    ".ttf",
    ".mp3",
    ".mp4",
}
_LOCK_NAMES = {
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "poetry.lock",
    "cargo.lock",
    "go.sum",
    "composer.lock",
    "gemfile.lock",
}
_TEXT_EXTS = {
    ".py",
    ".pyi",
    ".js",
    ".jsx",
    ".ts",
    ".tsx",
    ".mjs",
    ".cjs",
    ".kt",
    ".kts",
    ".java",
    ".go",
    ".rs",
    ".sql",
    ".ps1",
    ".sh",
    ".bash",
    ".md",
    ".rst",
    ".json",
    ".yaml",
    ".yml",
    ".toml",
    ".ini",
    ".cfg",
    ".xml",
    ".html",
    ".css",
    ".scss",
    ".vue",
    ".svelte",
}
_STACK_MARKERS: tuple[tuple[str, str], ...] = (
    ("pyproject.toml", "Python"),
    ("requirements.txt", "Python"),
    ("setup.py", "Python"),
    ("package.json", "Node/JavaScript"),
    ("tsconfig.json", "TypeScript"),
    ("go.mod", "Go"),
    ("Cargo.toml", "Rust"),
    ("pom.xml", "Java/Maven"),
    ("build.gradle", "Gradle"),
    ("build.gradle.kts", "Gradle"),
    ("settings.gradle", "Gradle"),
    ("settings.gradle.kts", "Gradle"),
    ("AndroidManifest.xml", "Android"),
    ("CMakeLists.txt", "CMake/C++"),
    ("Dockerfile", "Docker"),
    ("docker-compose.yml", "Docker Compose"),
    ("compose.yml", "Docker Compose"),
    ("*.csproj", "C#/.NET"),
)
_ROUTE_METHODS = {"get", "post", "put", "delete", "patch", "route", "websocket"}


class PlanningIndexError(RuntimeError):
    def __init__(
        self,
        code: str,
        message: str = "",
        *,
        status_code: int = 400,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.status_code = status_code
        self.details = details or {}


def _redact(text: Any) -> str:
    try:
        return str(_redact_secrets(str(text or "")))
    except Exception:
        return str(text or "")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_text(text: str) -> str:
    return _sha256_bytes(text.encode("utf-8"))


def _clip(text: Any, limit: int = SUMMARY_LIMIT) -> str:
    cleaned = re.sub(r"\s+", " ", _redact(text)).strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 1)].rstrip() + "…"


def _posix_rel(path: Path, root: Path) -> str:
    return path.relative_to(root).as_posix()


def _resolve_root(workspace_root: Path | str | None) -> Path:
    if workspace_root is None or not str(workspace_root).strip():
        raise PlanningIndexError("INVALID_WORKSPACE", "workspace_root is required")
    candidate = Path(str(workspace_root)).expanduser()
    if not candidate.exists() or not candidate.is_dir():
        raise PlanningIndexError(
            "WORKSPACE_NOT_FOUND", f"workspace does not exist or is not a directory: {candidate}"
        )
    real = os.path.realpath(str(candidate))
    if not os.path.isdir(real):
        raise PlanningIndexError("WORKSPACE_NOT_FOUND", "workspace path is not a directory")
    return Path(real)


def _is_sensitive_file(rel: str) -> bool:
    name = rel.rsplit("/", 1)[-1].lower()
    if is_secret_path(rel) or name.startswith(".env") or ".env." in name:
        return True
    if any(token in name for token in ("secret", "credential", "password", "apikey", "api_key")):
        return True
    if ".sqlite" in name:
        return True
    suffix = Path(name).suffix.lower()
    if suffix in _EXCLUDE_SUFFIXES:
        return True
    if name.endswith((".sqlite-wal", ".sqlite-shm", ".sqlite-journal")):
        return True
    return False


def _is_excluded_rel(rel: str) -> bool:
    parts = rel.split("/")
    if any(part in _EXCLUDE_DIRS for part in parts[:-1]):
        return True
    if parts[-1].lower() in _LOCK_NAMES:
        return True
    return _is_sensitive_file(rel)


def _path_within_root(candidate: Path, root_real: Path) -> bool:
    try:
        real = os.path.realpath(str(candidate))
    except OSError:
        return False
    root_s = str(root_real)
    return real == root_s or real.startswith(root_s + os.sep)


def _git_ls_files(root: Path) -> list[str] | None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
            capture_output=True,
            timeout=6,
            check=False,
            **hidden_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    raw = proc.stdout.decode("utf-8", errors="replace")
    return [item for item in raw.split("\0") if item]


def _walk_files(root: Path) -> list[str]:
    found: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in _EXCLUDE_DIRS)
        base = Path(dirpath)
        for name in sorted(filenames):
            found.append(_posix_rel(base / name, root))
    return found


def _is_binary_file(path: Path) -> bool:
    try:
        with open(path, "rb") as fh:
            head = fh.read(4096)
    except OSError:
        return True
    return b"\x00" in head


def _priority(rel: str) -> tuple[int, str]:
    parts = rel.split("/")
    top = parts[0].lower() if len(parts) > 1 else ""
    ext = Path(rel).suffix.lower()
    name = parts[-1].lower()
    score = 50
    if len(parts) == 1:
        score = 5
    elif top in {"src", "daemon", "app", "lib", "scripts", "plugins", "hooks", "mcp_bridge", "browser_bridge"}:
        score = 10
    elif top in {"docs", "config", "deploy", "infra"}:
        score = 20
    elif top in {"tests", "test", "__tests__", "spec"}:
        score = 30
    elif top in {"assets", "static", "public", "images", "fixtures", "data", "locales", "sample", "samples"}:
        score = 70
    if ext in {".py", ".js", ".jsx", ".ts", ".tsx", ".kt", ".java", ".go", ".rs", ".md"}:
        score -= 3
    if name in {"readme.md", "package.json", "pyproject.toml", "requirements.txt", "dockerfile"}:
        score -= 10
    return (score, rel)


def scan_workspace_files(
    workspace_root: Path | str,
    *,
    max_files: int = MAX_FILES,
    extract: bool = False,
) -> dict[str, Any]:
    """List safe workspace files and optionally extract static metadata."""
    root = _resolve_root(workspace_root)
    root_real = Path(os.path.realpath(str(root)))
    skipped = {
        "skipped_sensitive": 0,
        "skipped_symlinks": 0,
        "skipped_binary": 0,
        "skipped_missing": 0,
    }
    git_paths = _git_ls_files(root)
    candidates = git_paths if git_paths is not None else _walk_files(root)
    safe_rels: list[str] = []
    seen: set[str] = set()
    for raw_rel in candidates:
        rel = raw_rel.replace("\\", "/")
        if rel.startswith("./"):
            rel = rel[2:]
        if not rel or rel in seen:
            continue
        seen.add(rel)
        if rel in PLANNING_DOCS:
            continue
        if _is_excluded_rel(rel):
            skipped["skipped_sensitive"] += 1
            continue
        full = root / Path(rel)
        if not _path_within_root(full, root_real):
            skipped["skipped_symlinks"] += 1
            continue
        if not full.exists():
            skipped["skipped_missing"] += 1
            continue
        if not full.is_file():
            continue
        if _is_binary_file(full):
            skipped["skipped_binary"] += 1
            continue
        safe_rels.append(rel)

    safe_rels = sorted(set(safe_rels), key=_priority)
    truncated_dirs: dict[str, int] = {}
    if max_files > 0 and len(safe_rels) > max_files:
        kept = safe_rels[:max_files]
        for rel in safe_rels[max_files:]:
            key = rel.split("/", 1)[0] if "/" in rel else "(root)"
            truncated_dirs[key] = truncated_dirs.get(key, 0) + 1
        safe_rels = kept

    fingerprint = "sha256:" + _sha256_text("\n".join(sorted(safe_rels)))
    files: list[dict[str, Any]] = []
    for rel in safe_rels:
        full = root / Path(rel)
        try:
            size = full.stat().st_size
        except OSError:
            continue
        row: dict[str, Any] = {
            "rel_path": rel,
            "size_bytes": int(size),
            "module": _module_group(rel),
        }
        if extract:
            row.update(_extract_file_meta(full, rel))
        files.append(row)
    return {
        "workspace_root": str(root),
        "files": files,
        "file_paths": [row["rel_path"] for row in files],
        "fingerprint": fingerprint,
        "truncated_dirs": truncated_dirs,
        **skipped,
    }


def _module_group(rel: str) -> str:
    parts = rel.split("/")
    if len(parts) == 1:
        return "根目录"
    top = parts[0]
    if rel.startswith("docs/planning/"):
        return "规划文档"
    if top.lower() in {"test", "tests", "__tests__", "spec"}:
        return "测试"
    return top


def _read_text(path: Path, limit: int = 200_000) -> str:
    try:
        with open(path, "rb") as fh:
            data = fh.read(limit)
    except OSError:
        return ""
    if b"\x00" in data[:4096]:
        return ""
    return data.decode("utf-8", errors="replace")


def _read_exact_text(path: Path) -> str:
    """Read UTF-8 text without newline translation so manual bytes stay intact."""
    with open(path, "r", encoding="utf-8", newline="") as fh:
        return fh.read()


def _first_comment_summary(text: str, ext: str) -> str:
    lines = text.splitlines()
    if ext == ".md":
        for line in lines[:40]:
            stripped = line.strip()
            if stripped.startswith("#"):
                return _clip(stripped.lstrip("#").strip(), 80)
        return ""
    for line in lines[:40]:
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("#!"):
            continue
        if stripped.startswith(('"""', "'''")):
            inner = stripped.strip("\"'").strip()
            if inner:
                return _clip(inner, 80)
            continue
        if stripped.startswith(("#", "//", "/*", "*", "--", ";")):
            candidate = re.sub(r"^[#/*\-\s;]+", "", stripped).strip()
            candidate = re.sub(r"\*/\s*$", "", candidate).strip()
            if candidate and not candidate.startswith(("COPYRIGHT", "Copyright", "SPDX")):
                return _clip(candidate, 80)
        break
    return ""


def _py_meta(text: str) -> tuple[str, list[str]]:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return _first_comment_summary(text, ".py"), []
    summary = _clip(ast.get_docstring(tree) or "", 80) or _first_comment_summary(text, ".py")
    symbols: list[str] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            route = None
            for dec in node.decorator_list:
                if isinstance(dec, ast.Call):
                    target = dec.func
                    name = (
                        target.attr
                        if isinstance(target, ast.Attribute)
                        else target.id
                        if isinstance(target, ast.Name)
                        else ""
                    )
                    if name in _ROUTE_METHODS and dec.args:
                        first = dec.args[0]
                        if isinstance(first, ast.Constant) and isinstance(first.value, str):
                            route = f"{name.upper()} {first.value}" if name != "route" else first.value
                            break
            symbols.append(route or node.name)
        elif isinstance(node, ast.ClassDef):
            symbols.append(node.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name) and target.id.isupper() and len(target.id) > 2:
                    symbols.append(target.id)
        if len(symbols) >= MAX_SYMBOLS:
            break
    return summary, _dedupe_symbols(symbols)


_JS_EXPORT_RE = re.compile(
    r"^\s*export\s+(?:default\s+)?(?:async\s+)?(?:function|class|const|let|var)\s+([A-Za-z_$][\w$]*)",
    re.MULTILINE,
)
_JS_ROUTE_RE = re.compile(
    r"(?:app|router|server)\.(get|post|put|delete|patch)\(\s*['\"]([^'\"]+)['\"]",
    re.IGNORECASE,
)
_JAVA_TYPE_RE = re.compile(
    r"^\s*(?:public|private|protected|internal|open|abstract|data|sealed|final|\s)*"
    r"(?:class|interface|object|enum\s+class|trait)\s+([A-Za-z_]\w*)",
    re.MULTILINE,
)
_JAVA_FUN_RE = re.compile(
    r"^\s*(?:public|private|protected|internal|override|suspend|\s)*fun\s+([A-Za-z_]\w*)",
    re.MULTILINE,
)
_GO_RUST_RE = re.compile(
    r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:fn|func|struct|type|interface|trait|enum)\s+([A-Za-z_]\w*)",
    re.MULTILINE,
)
_SQL_TABLE_RE = re.compile(r"(?i)\bCREATE\s+(?:TABLE|VIEW)\s+(?:IF\s+NOT\s+EXISTS\s+)?([A-Za-z_][\w.]*)")


def _dedupe_symbols(items: Iterable[str], limit: int = MAX_SYMBOLS) -> list[str]:
    out: list[str] = []
    for item in items:
        cleaned = re.sub(r"\s+", " ", _redact(item)).strip()
        if not cleaned or cleaned in out:
            continue
        out.append(cleaned)
        if len(out) >= limit:
            break
    return out


def _extract_symbols(text: str, ext: str) -> list[str]:
    if ext == ".py":
        summary, symbols = _py_meta(text)
        return symbols
    if ext in {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".vue", ".svelte"}:
        symbols = [m.group(1) for m in _JS_EXPORT_RE.finditer(text)]
        for m in _JS_ROUTE_RE.finditer(text):
            symbols.append(f"{m.group(1).upper()} {m.group(2)}")
        return _dedupe_symbols(symbols)
    if ext in {".kt", ".kts", ".java"}:
        symbols = [m.group(1) for m in _JAVA_TYPE_RE.finditer(text)]
        symbols.extend(m.group(1) for m in list(_JAVA_FUN_RE.finditer(text))[:6])
        return _dedupe_symbols(symbols)
    if ext in {".go", ".rs"}:
        return _dedupe_symbols(m.group(1) for m in _GO_RUST_RE.finditer(text))
    if ext == ".sql":
        return _dedupe_symbols(m.group(1) for m in _SQL_TABLE_RE.finditer(text))
    if ext == ".md":
        headings = []
        for line in text.splitlines()[:80]:
            m = re.match(r"^#{1,3}\s+(.+?)\s*$", line)
            if m:
                headings.append(m.group(1).strip())
        return _dedupe_symbols(headings, 6)
    return []


def _extract_file_meta(full: Path, rel: str) -> dict[str, Any]:
    ext = Path(rel).suffix.lower()
    text = _read_text(full)
    if ext == ".py":
        summary, symbols = _py_meta(text)
    else:
        summary = _first_comment_summary(text, ext)
        symbols = _extract_symbols(text, ext)
    summary = summary or PLACEHOLDER_ROLE
    if ext == ".json" and summary == PLACEHOLDER_ROLE:
        try:
            data = json.loads(text[:200_000])
            if isinstance(data, dict):
                bits = [str(data.get("name") or "").strip(), str(data.get("description") or "").strip()]
                joined = " — ".join(bit for bit in bits if bit)
                if joined:
                    summary = _clip(joined, 80)
        except Exception:
            pass
    symbol_text = _clip(", ".join(symbols), 220) if symbols else "—"
    return {
        "summary": summary,
        "role": summary,
        "symbols": symbol_text,
        "exports": symbols,
    }


def _parse_table_roles(text: str) -> dict[str, str]:
    roles: dict[str, str] = {}
    if not text:
        return roles
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("|"):
            continue
        cells = [c.strip() for c in stripped.strip("|").split("|")]
        if len(cells) < 2:
            continue
        raw_path = cells[0].strip().strip("`").strip()
        if not raw_path or raw_path in {"准确相对路径", "---"} or set(raw_path) <= {"-", ":", " "}:
            continue
        role = cells[1].strip()
        if role and role not in {"基本作用（1句话）", "---"}:
            roles.setdefault(raw_path.replace("\\", "/"), role)
    return roles


def _parse_table_paths(text: str) -> set[str]:
    return set(_parse_table_roles(text).keys())


def _extract_block(text: str, section: str) -> tuple[str | None, str | None]:
    pattern = re.compile(
        rf'<!--\s*AG_AUTO:START\s+section="{re.escape(section)}"[^>]*-->'
        rf"(.*?)"
        rf'<!--\s*AG_AUTO:END\s+section="{re.escape(section)}"\s*-->',
        re.DOTALL,
    )
    match = pattern.search(text or "")
    if not match:
        return None, None
    fp_match = re.search(r'fingerprint="([^"]+)"', match.group(0))
    return match.group(1), fp_match.group(1) if fp_match else None


def _replace_or_append_block(text: str | None, section: str, inner: str, fingerprint: str) -> str:
    block = (
        f'<!-- AG_AUTO:START section="{section}" schema="{SCHEMA_VERSION}" '
        f'fingerprint="{fingerprint}" -->\n'
        f"{inner.rstrip()}\n"
        f'<!-- AG_AUTO:END section="{section}" -->'
    )
    if text:
        pattern = re.compile(
            rf'<!--\s*AG_AUTO:START\s+section="{re.escape(section)}"[^>]*-->.*?'
            rf'<!--\s*AG_AUTO:END\s+section="{re.escape(section)}"\s*-->',
            re.DOTALL,
        )
        if pattern.search(text):
            return pattern.sub(lambda _m: block, text, count=1)
    if text:
        if text.endswith("\n\n") or text.endswith("\r\n\r\n"):
            sep = ""
        elif text.endswith("\n"):
            sep = "\n"
        else:
            sep = "\n\n"
        return text + sep + "## 自动维护区（AG_AUTO）\n\n" + block + "\n"
    return block + "\n"


def _has_block(text: str, section: str) -> bool:
    return _extract_block(text, section)[0] is not None


def _strip_block(text: str, section: str) -> str:
    pattern = re.compile(
        rf'<!--\s*AG_AUTO:START\s+section="{re.escape(section)}"[^>]*-->.*?'
        rf'<!--\s*AG_AUTO:END\s+section="{re.escape(section)}"\s*-->',
        re.DOTALL,
    )
    return pattern.sub("", text or "")


def _detect_stacks(root: Path, rel_paths: Iterable[str]) -> dict[str, Any]:
    rels = list(rel_paths)
    lower_map = {r.lower(): r for r in rels}
    stacks: list[str] = []
    entries: list[str] = []
    for marker, label in _STACK_MARKERS:
        if marker.startswith("*"):
            suffix = marker[1:].lower()
            matches = [r for r in rels if r.lower().endswith(suffix)]
            if matches:
                stacks.append(label)
                entries.extend(matches[:3])
        elif marker.lower() in lower_map:
            stacks.append(label)
            entries.append(lower_map[marker.lower()])
    # Also infer stacks from extensions present.
    exts = {Path(r).suffix.lower() for r in rels}
    if ".py" in exts and "Python" not in stacks:
        stacks.append("Python")
    if (".js" in exts or ".jsx" in exts) and "Node/JavaScript" not in stacks:
        stacks.append("Node/JavaScript")
    if (".kt" in exts or ".java" in exts) and "JVM" not in stacks:
        stacks.append("JVM")
    if ".go" in exts and "Go" not in stacks:
        stacks.append("Go")
    if ".rs" in exts and "Rust" not in stacks:
        stacks.append("Rust")
    if ".sql" in exts and "SQL" not in stacks:
        stacks.append("SQL")
    # package.json entry points (static, bounded)
    pkg_rel = lower_map.get("package.json")
    if pkg_rel:
        try:
            pkg = json.loads(_read_text(root / pkg_rel, 100_000))
            if isinstance(pkg, dict):
                if isinstance(pkg.get("main"), str):
                    entries.append(str(pkg["main"]))
                bin_obj = pkg.get("bin")
                if isinstance(bin_obj, str):
                    entries.append(bin_obj)
                elif isinstance(bin_obj, dict):
                    entries.extend(str(v) for v in list(bin_obj.values())[:5])
        except Exception:
            pass
    for name in ("main.py", "app.py", "cli.py", "server.py", "index.js", "index.ts", "main.go", "src/main.rs"):
        if name in lower_map:
            entries.append(lower_map[name])
    return {
        "detected_stacks": sorted(set(stacks)),
        "entry_points": _dedupe_symbols(entries, 20),
    }


def _render_brief_auto(scan: Mapping[str, Any]) -> str:
    stacks = scan.get("detected_stacks") or []
    entries = scan.get("entry_points") or []
    lines = [
        "- 生成方式：静态扫描（无 LLM，scripts/sync_planning_docs.py）",
        f"- 安全文件数：{len(scan.get('files') or [])}",
        f"- 文件集合指纹：`{scan.get('fingerprint')}`",
        f"- 识别技术栈：{', '.join(stacks) if stacks else '未识别'}",
        f"- 入口候选：{', '.join(f'`{e}`' for e in entries) if entries else '无'}",
    ]
    if scan.get("truncated_dirs"):
        compact = ", ".join(f"{k}:{v}" for k, v in sorted(scan["truncated_dirs"].items()))
        lines.append(f"- 预算折叠目录：{compact}")
    return "\n".join(lines)


def _render_phase_auto(scan: Mapping[str, Any]) -> str:
    counts: dict[str, int] = {}
    for row in scan.get("files") or []:
        mod = str(row.get("module") or "根目录")
        counts[mod] = counts.get(mod, 0) + 1
    top = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:12]
    return "\n".join(
        [
            "- 更新方式：静态扫描（AG_AUTO 围栏自动维护，无 LLM）",
            f"- 当前文件集合指纹：`{scan.get('fingerprint')}`",
            f"- 模块分布：{', '.join(f'{k}={v}' for k, v in top) if top else '无'}",
            "- 说明：本区由 `scripts/sync_planning_docs.py` 自动维护，阶段目标与人工决策写在围栏外。",
        ]
    )


def _render_index_auto(
    scan: Mapping[str, Any],
    preserved_roles: Mapping[str, str],
    *,
    budget: int = AUTO_BLOCK_BUDGET,
) -> tuple[str, dict[str, Any]]:
    rows: list[str] = [
        f"> 自动扫描（静态分析，无 LLM） · 指纹：`{scan.get('fingerprint')}` · "
        "不含凭据/二进制/越界符号链接。",
        "",
        "| 准确相对路径 | 基本作用（1句话） | 核心导出符号/路由 | 所属模块 |",
        "| --- | --- | --- | --- |",
    ]
    preserved_count = 0
    unannotated: list[str] = []
    omitted = 0
    size_used = sum(len(r.encode("utf-8")) + 1 for r in rows)
    files = list(scan.get("files") or [])
    for idx, row in enumerate(files):
        rel = str(row["rel_path"])
        old_role = (preserved_roles.get(rel) or "").strip()
        if old_role and old_role != PLACEHOLDER_ROLE:
            role = old_role
            preserved_count += 1
        else:
            role = str(row.get("role") or PLACEHOLDER_ROLE)
            if role == PLACEHOLDER_ROLE:
                unannotated.append(rel)
        line = (
            f"| `{rel}` | {_clip(role, 160)} | {_clip(row.get('symbols') or '—', 220)} "
            f"| {_clip(row.get('module') or '根目录', 60)} |"
        )
        line_bytes = len(line.encode("utf-8")) + 1
        remaining = len(files) - idx
        if size_used + line_bytes > max(1024, budget) and idx > 0:
            omitted = remaining
            break
        rows.append(line)
        size_used += line_bytes
    if omitted:
        rows.append("")
        rows.append(f"> 已按 60KB 预算折叠 {omitted} 个低优先级文件；可扩大预算或移除非必要目录后重试。")
    if scan.get("truncated_dirs"):
        compact = ", ".join(f"{k}:{v}" for k, v in sorted(scan["truncated_dirs"].items()))
        rows.append(f"> 超出单文件数上限而折叠的目录：{compact}")
    return "\n".join(rows), {
        "preserved_manual_roles": preserved_count,
        "unannotated_new_files": unannotated,
    }


def _brief_template(scan: Mapping[str, Any]) -> str:
    inner = _render_brief_auto(scan)
    return (
        "# 00 项目简介（PROJECT BRIEF）\n\n"
        "> 本文件由 `sync_planning_docs.py` 初始化；请人工补充项目定位、关键约束与安全红线。\n\n"
        "## 项目定位（人工维护）\n\n"
        "[待人工补充：用 1–3 句话说明项目目标、边界与不可违背的红线。]\n\n"
        "## 自动维护区（AG_AUTO）\n\n"
        f'<!-- AG_AUTO:START section="project_brief" schema="{SCHEMA_VERSION}" '
        f'fingerprint="{scan.get("fingerprint")}" -->\n{inner}\n'
        '<!-- AG_AUTO:END section="project_brief" -->\n'
    )


def _phase_template(scan: Mapping[str, Any]) -> str:
    inner = _render_phase_auto(scan)
    return (
        "# 01 当前阶段（CURRENT PHASE）\n\n"
        "> 本文件由 `sync_planning_docs.py` 初始化；阶段目标、决策与验收由人工维护。\n\n"
        "## 当前阶段目标（人工维护）\n\n"
        "[待人工补充：当前目标、范围、验收标准与下一步。]\n\n"
        "## 自动维护区（AG_AUTO）\n\n"
        f'<!-- AG_AUTO:START section="current_phase" schema="{SCHEMA_VERSION}" '
        f'fingerprint="{scan.get("fingerprint")}" -->\n{inner}\n'
        '<!-- AG_AUTO:END section="current_phase" -->\n'
    )


def _index_template(scan: Mapping[str, Any], inner: str) -> str:
    return (
        "# 02 文件索引（FILE INDEX）\n\n"
        "> 路径均为工作区相对路径；自动扫描区由 `scripts/sync_planning_docs.py` 维护，围栏外人工注释保持不变。\n\n"
        "## 自动维护文件索引（AG_AUTO）\n\n"
        f'<!-- AG_AUTO:START section="file_index" schema="{SCHEMA_VERSION}" '
        f'fingerprint="{scan.get("fingerprint")}" -->\n{inner}\n'
        '<!-- AG_AUTO:END section="file_index" -->\n'
    )


_DOC_SECTIONS = (
    (PROJECT_BRIEF_REL, "project_brief"),
    (CURRENT_PHASE_REL, "current_phase"),
    (FILE_INDEX_REL, "file_index"),
)


def _evaluate_freshness(
    root: Path,
    scan: Mapping[str, Any],
    missing: Iterable[str] | None = None,
) -> dict[str, Any]:
    missing_set = set(missing or [])
    current_fp = scan.get("fingerprint")
    stale_docs: list[str] = []
    block_fps: dict[str, str | None] = {}
    for rel, section in _DOC_SECTIONS:
        if rel in missing_set or not (root / Path(rel)).is_file():
            missing_set.add(rel)
            block_fps[section] = None
            stale_docs.append(rel)
            continue
        text = _read_text(root / Path(rel), 300_000)
        _, fp = _extract_block(text, section)
        block_fps[section] = fp
        if fp != current_fp:
            stale_docs.append(rel)
    ordered_missing = [rel for rel in PLANNING_DOCS if rel in missing_set]
    return {
        "stale": bool(stale_docs),
        "missing_docs": ordered_missing,
        "stale_docs": stale_docs,
        "block_fingerprints": block_fps,
    }


def planning_freshness(workspace_root: Path | str) -> dict[str, Any]:
    """Read-only freshness check used by get_project_context / advisor_status."""
    started = None
    try:  # keep this helper strictly fail-open and cheap
        import time

        started = time.perf_counter()
        root = _resolve_root(workspace_root)
        scan = scan_workspace_files(root, extract=False)
        missing = [rel for rel in PLANNING_DOCS if not (root / Path(rel)).is_file()]
        ev = _evaluate_freshness(root, scan, missing)
        out: dict[str, Any] = {
            "stale": ev["stale"],
            "missing_docs": ev["missing_docs"],
            "stale_docs": ev["stale_docs"],
            "index_fingerprint": ev["block_fingerprints"].get("file_index"),
            "current_fingerprint": scan["fingerprint"],
        }
        if started is not None:
            out["elapsed_ms"] = int((time.perf_counter() - started) * 1000)
        return out
    except Exception as exc:
        return {
            "stale": True,
            "missing_docs": [],
            "stale_docs": [],
            "index_fingerprint": None,
            "current_fingerprint": None,
            "error": _clip(str(exc), 160),
        }


def _atomic_write(path: Path, content: str, *, expected_sha256: str | None = None) -> str:
    """Atomically write UTF-8 text; reject concurrent edits with 409."""
    path.parent.mkdir(parents=True, exist_ok=True)
    before_sha = _sha256_text(_read_exact_text(path)) if path.is_file() else None
    if expected_sha256 is not None and str(expected_sha256).strip():
        exp_raw = str(expected_sha256).strip().lower()
        exp = exp_raw if exp_raw.startswith("sha256:") else f"sha256:{exp_raw}"
        actual = f"sha256:{before_sha}" if before_sha else ""
        if exp != actual:
            raise PlanningIndexError(
                "PLANNING_DOC_CONFLICT",
                "planning doc changed before write",
                status_code=409,
                details={
                    "path": path.name,
                    "expected_sha256": exp,
                    "current_sha256": before_sha,
                },
            )
    if len(content.encode("utf-8")) > MAX_DOC_BYTES:
        raise PlanningIndexError(
            "PLANNING_DOC_TOO_LARGE",
            f"generated planning doc exceeds {MAX_DOC_BYTES} bytes",
            status_code=413,
        )
    tmp_path: Path | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
        tmp_path = Path(tmp_name)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        current_sha = _sha256_text(_read_exact_text(path)) if path.is_file() else None
        if current_sha != before_sha:
            raise PlanningIndexError(
                "PLANNING_DOC_CONFLICT",
                "planning doc changed concurrently",
                status_code=409,
                details={"path": path.name, "current_sha256": current_sha},
            )
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
    return _sha256_text(content)


def _doc_state(root: Path, rel: str) -> dict[str, Any]:
    path = root / Path(rel)
    if not path.is_file():
        return {"rel_path": rel, "exists": False, "sha256": None, "size_bytes": 0}
    try:
        raw = _read_exact_text(path)
    except OSError:
        raw = ""
    return {
        "rel_path": rel,
        "exists": True,
        "sha256": _sha256_text(raw),
        "size_bytes": len(raw.encode("utf-8")),
    }


def sync_planning_docs(
    workspace_root: Path | str,
    *,
    mode: str = "check",
    expected_sha256: str | None = None,
) -> dict[str, Any]:
    """Run check / init / refresh for a workspace and return a JSON-safe dict."""
    mode = str(mode or "check").strip().lower()
    if mode not in {"check", "init", "refresh"}:
        raise PlanningIndexError(
            "INVALID_REQUEST", "mode must be one of: check, init, refresh", status_code=400
        )
    root = _resolve_root(workspace_root)
    scan = scan_workspace_files(root, extract=True)
    stack_info = _detect_stacks(root, scan["file_paths"])
    scan.update(stack_info)

    before_docs = {rel: _doc_state(root, rel) for rel in PLANNING_DOCS}
    missing_before = [rel for rel, state in before_docs.items() if not state["exists"]]
    before_index_text = (
        _read_exact_text(root / Path(FILE_INDEX_REL))
        if before_docs[FILE_INDEX_REL]["exists"]
        else ""
    )
    before_freshness = _evaluate_freshness(root, scan, missing_before)
    before_index_fp = before_freshness["block_fingerprints"].get("file_index")
    stale_before = before_freshness["stale"]

    result: dict[str, Any] = {
        "ok": True,
        "mode": mode,
        "workspace_fingerprint": scan["fingerprint"],
        "fingerprint": scan["fingerprint"],
        "current_fingerprint": scan["fingerprint"],
        "index_fingerprint": before_index_fp,
        "stale": stale_before,
        "missing_docs": missing_before,
        "stale_docs": before_freshness["stale_docs"],
        "updated": [],
        "preserved_manual_roles": 0,
        "unannotated_new_files": [],
        "removed_paths": [],
        "detected_stacks": scan["detected_stacks"],
        "entry_points": scan["entry_points"],
        "truncated_dirs": scan["truncated_dirs"],
        "skipped_sensitive": scan["skipped_sensitive"],
        "skipped_symlinks": scan["skipped_symlinks"],
        "skipped_binary": scan["skipped_binary"],
        "file_count": len(scan["files"]),
    }
    if mode == "check":
        result["docs"] = before_docs
        return result

    updated: list[str] = []
    index_path = root / Path(FILE_INDEX_REL)
    old_roles = _parse_table_roles(before_index_text)
    old_paths = _parse_table_paths(before_index_text)
    new_paths = set(scan["file_paths"])
    removed = sorted(p for p in old_paths if p and p not in new_paths and not p.startswith("docs/planning/"))

    # 02_FILE_INDEX.md: always created if missing; refreshed via AG_AUTO fence.
    if not before_docs[FILE_INDEX_REL]["exists"]:
        inner, stats = _render_index_auto(scan, old_roles)
        content = _redact(_index_template(scan, inner))
        _atomic_write(index_path, content)
        updated.append(FILE_INDEX_REL)
        preserved = stats["preserved_manual_roles"]
        unannotated = stats["unannotated_new_files"]
    elif mode == "refresh":
        manual_text = _strip_block(before_index_text, "file_index")
        manual_bytes = len(manual_text.encode("utf-8"))
        auto_budget = max(4096, MAX_DOC_BYTES - manual_bytes - 1024)
        inner, stats = _render_index_auto(scan, old_roles, budget=auto_budget)
        new_text = _replace_or_append_block(
            before_index_text, "file_index", _redact(inner), str(scan["fingerprint"])
        )
        lock_expected = (
            expected_sha256.strip()
            if isinstance(expected_sha256, str) and expected_sha256.strip()
            else f"sha256:{before_docs[FILE_INDEX_REL]['sha256']}"
        )
        _atomic_write(index_path, new_text, expected_sha256=lock_expected)
        if new_text != before_index_text:
            updated.append(FILE_INDEX_REL)
        preserved = stats["preserved_manual_roles"]
        unannotated = stats["unannotated_new_files"]
    else:  # init on existing index: never overwrite
        preserved = len(old_roles)
        unannotated = [row["rel_path"] for row in scan["files"] if row.get("role") == PLACEHOLDER_ROLE]

    # 00_PROJECT_BRIEF.md / 01_CURRENT_PHASE.md: create when missing;
    # refresh only existing AG_AUTO fences to keep all human text byte-identical.
    for rel, render_fn, template_fn, section in (
        (PROJECT_BRIEF_REL, _render_brief_auto, _brief_template, "project_brief"),
        (CURRENT_PHASE_REL, _render_phase_auto, _phase_template, "current_phase"),
    ):
        path = root / Path(rel)
        state = before_docs[rel]
        if not state["exists"]:
            content = _redact(template_fn(scan))
            _atomic_write(path, content)
            updated.append(rel)
            continue
        if mode != "refresh":
            continue
        existing = _read_exact_text(path)
        new_text = _replace_or_append_block(
            existing, section, _redact(render_fn(scan)), str(scan["fingerprint"])
        )
        if new_text != existing:
            _atomic_write(path, new_text, expected_sha256=f"sha256:{state['sha256']}")
            updated.append(rel)

    after_docs = {rel: _doc_state(root, rel) for rel in PLANNING_DOCS}
    after_missing = [rel for rel, state in after_docs.items() if not state["exists"]]
    after_result = planning_freshness(root)
    result.update(
        {
            "updated": updated,
            "preserved_manual_roles": preserved,
            "unannotated_new_files": unannotated,
            "removed_paths": removed,
            "docs": after_docs,
            "missing_docs": after_missing,
            "stale_docs": after_result.get("stale_docs", []),
            "index_fingerprint": after_result.get("index_fingerprint"),
            "stale": bool(after_result.get("stale")),
        }
    )
    return result
