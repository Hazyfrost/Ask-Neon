"""Pure low-risk Mode A semi-auto policy evaluation for R15 M3.

The policy is intentionally side-effect free: it only inspects explicit facts
and returns an allow/deny decision plus a check trace.  Orchestrators and local
HTTP/UI valves remain responsible for user confirmation and for refusing to
let remote callers override policy configuration.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from daemon.loop_verifier import is_protected_path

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
