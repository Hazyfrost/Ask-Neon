"""Pure low-risk Mode A semi-auto policy evaluation for R15 M3.

The policy is intentionally side-effect free: it only inspects explicit facts
and returns an allow/deny decision plus a check trace.  Orchestrators and local
HTTP/UI valves remain responsible for user confirmation and for refusing to
let remote callers override policy configuration.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

from daemon.loop_verifier import is_high_risk_file, is_protected_path, is_sensitive_path

AUTO_POLICY_MODES = ("manual", "auto_low_risk_a")


@dataclass(frozen=True)
class AutoPolicyDecision:
    allow: bool
    reason_code: str
    checks: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "allow": self.allow,
            "reason_code": self.reason_code,
            "checks": [dict(item) for item in self.checks],
        }


def _verify_cmd_id(item: Any) -> str:
    if isinstance(item, Mapping):
        return str(item.get("cmd_id") or "").strip()
    if isinstance(item, str):
        return item.strip()
    return ""


def evaluate_auto_order(
    *,
    enabled: bool,
    kill_switch: bool = False,
    mode: str = "A",
    risk_level: str = "low",
    allowed_files: Sequence[str] = (),
    declared_files: int | None = None,
    declared_lines: int | None = None,
    max_files: int = 3,
    max_lines: int = 80,
    verify_cmds: Sequence[Any] = (),
    builtin_verify_ids: Sequence[str] | set[str] = (),
    auto_consecutive_count: int = 0,
    max_consecutive: int = 2,
    is_recovery: bool = False,
    is_expansion: bool = False,
) -> AutoPolicyDecision:
    """Evaluate whether a staged order may be auto-approved for low-risk Mode A.

    Any failed check denies auto-approval; the caller must fall back to the
    normal ORDER_PENDING_CONFIRM path and never skip user confirmation,
    Diff Gate, or PHASE_ACCEPTED.
    """

    checks: list[dict[str, Any]] = []

    def add(name: str, passed: bool, reason_code: str, detail: str = "") -> None:
        checks.append(
            {
                "check": name,
                "passed": bool(passed),
                "reason_code": None if passed else reason_code,
                "detail": detail,
            }
        )

    add("policy_enabled", bool(enabled), "AUTO_POLICY_DISABLED", "auto_low_risk_a must be enabled locally")
    add("kill_switch_clear", not bool(kill_switch), "WRITE_PAUSED", "Kill Switch is active")
    add(
        "not_recovery_or_expansion",
        not (is_recovery or is_expansion),
        "AUTO_POLICY_DENIED_RECOVERY" if is_recovery else "AUTO_POLICY_DENIED_EXPANSION",
        "recovery orders and privilege expansion require explicit user confirmation",
    )
    add(
        "mode_a_only",
        str(mode or "").upper() == "A",
        "AUTO_POLICY_DENIED_MODE",
        "semi-auto policy never auto-approves Mode B",
    )
    add(
        "risk_low_only",
        str(risk_level or "").strip().lower() == "low",
        "AUTO_POLICY_DENIED_RISK",
        "only low-risk phases may use semi-auto approval",
    )

    files = [str(p).strip() for p in (allowed_files or []) if str(p).strip()]
    protected = [p for p in files if is_protected_path(p)]
    add(
        "no_protected_paths",
        bool(files) and not protected,
        "AUTO_POLICY_DENIED_PROTECTED_PATH",
        f"protected or empty allowed_files: {protected[:5]}",
    )

    effective_files = int(declared_files) if declared_files is not None else len(files)
    effective_lines = int(declared_lines) if declared_lines is not None else 0
    budget_ok = (
        len(files) <= int(max_files)
        and effective_files <= int(max_files)
        and effective_lines <= int(max_lines)
        and effective_lines >= 0
    )
    add(
        "change_budget",
        budget_ok,
        "AUTO_POLICY_BUDGET_EXCEEDED",
        f"files={len(files)}/{max_files}, declared_files={effective_files}, lines={effective_lines}/{max_lines}",
    )

    builtin_set = {str(x).strip() for x in (builtin_verify_ids or []) if str(x).strip()}
    cmd_ids = [_verify_cmd_id(c) for c in (verify_cmds or [])]
    verify_ok = all(cid and cid in builtin_set for cid in cmd_ids)
    add(
        "builtin_verify_cmds_only",
        verify_ok,
        "AUTO_POLICY_DENIED_VERIFY_CMD",
        f"verify_cmds={cmd_ids}",
    )

    streak_ok = int(max_consecutive) > 0 and int(auto_consecutive_count) < int(max_consecutive)
    add(
        "consecutive_limit",
        streak_ok,
        "AUTO_POLICY_STREAK_LIMIT",
        f"consecutive={auto_consecutive_count}/{max_consecutive}",
    )

    failed = next((c for c in checks if not c["passed"]), None)
    if failed is None:
        return AutoPolicyDecision(True, "AUTO_ELIGIBLE", tuple(checks))
    return AutoPolicyDecision(False, str(failed["reason_code"]), tuple(checks))


@dataclass(frozen=True)
class BatchReadinessDecision:
    ready: bool
    reason_code: str
    changed_files: tuple[str, ...] = ()
    source_files: tuple[str, ...] = ()
    test_files: tuple[str, ...] = ()
    high_risk_files: tuple[str, ...] = ()
    diff_lines: int = 0
    max_files: int = 6
    max_lines: int = 250
    high_risk_immediate: bool = False
    forced_threshold: bool = False
    waiting_for: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ready": bool(self.ready),
            "reason_code": self.reason_code,
            "changed_files": list(self.changed_files),
            "source_files": list(self.source_files),
            "test_files": list(self.test_files),
            "high_risk_files": list(self.high_risk_files),
            "diff_lines": int(self.diff_lines),
            "max_files": int(self.max_files),
            "max_lines": int(self.max_lines),
            "high_risk_immediate": bool(self.high_risk_immediate),
            "forced_threshold": bool(self.forced_threshold),
            "waiting_for": list(self.waiting_for),
        }


CODE_SUFFIXES = frozenset(
    {
        ".py",
        ".pyi",
        ".js",
        ".jsx",
        ".mjs",
        ".cjs",
        ".ts",
        ".tsx",
        ".go",
        ".rs",
        ".java",
        ".kt",
        ".kts",
        ".c",
        ".cc",
        ".cpp",
        ".h",
        ".hpp",
        ".cs",
        ".rb",
        ".php",
        ".swift",
        ".sh",
        ".ps1",
    }
)
SECURITY_MARKERS = (
    "security",
    "auth",
    "credential",
    "secret",
    "token",
    "permission",
    "policy",
    "whitelist",
    "allowlist",
    "sandbox",
    "redactor",
    "kill_switch",
)


def _is_test_file(path: str) -> bool:
    norm = path.replace("\\", "/").lower()
    name = Path(norm).name
    if norm.startswith("tests/") or "/tests/" in norm or norm.startswith("test/") or "/test/" in norm:
        return True
    if name.startswith("test_") or name.endswith("_test.py") or name.endswith("_test.js") or name.endswith("_test.mjs"):
        return True
    return ".test." in name or ".spec." in name


def _is_high_risk_or_security(path: str) -> bool:
    norm = path.replace("\\", "/").lstrip("./")
    lower = norm.lower()
    try:
        if is_sensitive_path(norm) or is_high_risk_file(norm):
            return True
    except Exception:
        pass
    if lower.startswith("daemon/migrations/") or "/migrations/" in lower or lower.endswith(".sql"):
        return True
    name = Path(lower).name
    if any(marker in lower or marker in name for marker in SECURITY_MARKERS):
        return True
    return False


def evaluate_batch_readiness(
    phase: Mapping[str, Any] | None,
    changed_files: Sequence[str] | None,
    diff_lines: int = 0,
    *,
    max_files: int = 6,
    max_lines: int = 250,
) -> BatchReadinessDecision:
    """Decide whether a semantic batch is ready for one LLM review round."""

    files: list[str] = []
    seen: set[str] = set()
    for raw in changed_files or []:
        norm = str(raw or "").replace("\\", "/").strip().lstrip("./")
        if norm and norm not in seen:
            seen.add(norm)
            files.append(norm)
    try:
        lines_value = max(0, int(diff_lines or 0))
    except Exception:
        lines_value = 0
    phase_map = dict(phase or {}) if isinstance(phase, Mapping) else {}
    high_risk = tuple(path for path in files if _is_high_risk_or_security(path))
    test_files = tuple(path for path in files if _is_test_file(path))
    source_files = tuple(
        path
        for path in files
        if path not in test_files and Path(path).suffix.lower() in CODE_SUFFIXES
    )
    common = {
        "changed_files": tuple(files),
        "source_files": source_files,
        "test_files": test_files,
        "high_risk_files": high_risk,
        "diff_lines": lines_value,
        "max_files": int(max_files),
        "max_lines": int(max_lines),
    }

    if high_risk:
        return BatchReadinessDecision(
            True, "BATCH_HIGH_RISK_IMMEDIATE", high_risk_immediate=True, **common
        )
    if len(files) >= int(max_files) or lines_value >= int(max_lines):
        return BatchReadinessDecision(
            True, "BATCH_FORCE_THRESHOLD", forced_threshold=True, **common
        )
    if not files:
        return BatchReadinessDecision(False, "BATCH_EMPTY", waiting_for=("changed_files",), **common)
    if not source_files:
        reason = "BATCH_TEST_ONLY_READY" if test_files else "BATCH_NON_CODE_READY"
        return BatchReadinessDecision(True, reason, **common)
    if test_files:
        return BatchReadinessDecision(True, "BATCH_SEMANTIC_READY", **common)

    waived = bool(
        phase_map.get("tests_not_applicable")
        or phase_map.get("allow_without_tests")
        or phase_map.get("docs_only")
        or str(phase_map.get("batch_policy") or "").lower() in ("no_tests", "tests_waived")
    )
    if waived:
        return BatchReadinessDecision(True, "BATCH_TESTS_WAIVED", **common)
    return BatchReadinessDecision(
        False,
        "BATCH_WAITING_TESTS",
        waiting_for=("related_test_files",),
        **common,
    )
