"""R27 deterministic human-blocker classifier for unattended loop execution.

Pure functions only: no database, no IO, no global state.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

AUTH_OR_CREDENTIAL_MISSING = "AUTH_OR_CREDENTIAL_MISSING"
PRIVILEGE_OR_RISK_ESCALATION = "PRIVILEGE_OR_RISK_ESCALATION"
SCOPE_OR_PLAN_DRIFT = "SCOPE_OR_PLAN_DRIFT"
DESTRUCTIVE_OR_IRREVERSIBLE = "DESTRUCTIVE_OR_IRREVERSIBLE"
AMBIGUITY_OR_CONFLICT = "AMBIGUITY_OR_CONFLICT"
RETRY_BUDGET_EXHAUSTED = "RETRY_BUDGET_EXHAUSTED"
SECURITY_OR_POLICY_BLOCK = "SECURITY_OR_POLICY_BLOCK"
USER_CHECKPOINT_HIT = "USER_CHECKPOINT_HIT"
MAJOR_DECISION_REQUIRED = "MAJOR_DECISION_REQUIRED"

BLOCKER_CLASSES: tuple[str, ...] = (
    AUTH_OR_CREDENTIAL_MISSING,
    PRIVILEGE_OR_RISK_ESCALATION,
    SCOPE_OR_PLAN_DRIFT,
    DESTRUCTIVE_OR_IRREVERSIBLE,
    AMBIGUITY_OR_CONFLICT,
    RETRY_BUDGET_EXHAUSTED,
    SECURITY_OR_POLICY_BLOCK,
    USER_CHECKPOINT_HIT,
    MAJOR_DECISION_REQUIRED,
)

SEVERITY_BY_CLASS: dict[str, str] = {
    AUTH_OR_CREDENTIAL_MISSING: "high",
    PRIVILEGE_OR_RISK_ESCALATION: "high",
    SCOPE_OR_PLAN_DRIFT: "high",
    DESTRUCTIVE_OR_IRREVERSIBLE: "critical",
    AMBIGUITY_OR_CONFLICT: "medium",
    RETRY_BUDGET_EXHAUSTED: "high",
    SECURITY_OR_POLICY_BLOCK: "critical",
    USER_CHECKPOINT_HIT: "info",
    MAJOR_DECISION_REQUIRED: "high",
}

HUMAN_ACTION_HINTS: dict[str, str] = {
    AUTH_OR_CREDENTIAL_MISSING: "请在该会话完成登录或补充凭据后恢复自动执行",
    PRIVILEGE_OR_RISK_ESCALATION: "本次操作需要提升权限或超出风险上限；请本地确认范围后重新授权",
    SCOPE_OR_PLAN_DRIFT: "计划或工作范围已变化；请查看差异并本地重新授权无人值守执行",
    DESTRUCTIVE_OR_IRREVERSIBLE: "涉及删除/冲突/不可逆改动；请人工检查并决定是否继续",
    AMBIGUITY_OR_CONFLICT: "审阅门禁要求需求澄清或业务取舍；请修改方案后重新运行",
    RETRY_BUDGET_EXHAUSTED: "连续失败达到重试上限；请排查失败报告后重试或调整计划",
    SECURITY_OR_POLICY_BLOCK: "安全策略或 Kill Switch 已拦截；请检查安全提示并手动恢复",
    USER_CHECKPOINT_HIT: "已到达你保留的人工确认点；请人工确认后继续",
    MAJOR_DECISION_REQUIRED: "已到达重大决策点（如未来走向/高迁移成本）；请核对选项并本地确认后再继续，系统不会静默代选",
}

CODE_TO_CLASS: dict[str, str] = {
    # Auth / credentials
    "AUTH_REQUIRED": AUTH_OR_CREDENTIAL_MISSING,
    "LOGIN_REQUIRED": AUTH_OR_CREDENTIAL_MISSING,
    "CREDENTIAL_MISSING": AUTH_OR_CREDENTIAL_MISSING,
    "MISSING_CREDENTIALS": AUTH_OR_CREDENTIAL_MISSING,
    "TOKEN_EXPIRED": AUTH_OR_CREDENTIAL_MISSING,
    "UNAUTHORIZED": AUTH_OR_CREDENTIAL_MISSING,
    "API_KEY_MISSING": AUTH_OR_CREDENTIAL_MISSING,
    # Privilege / risk escalation
    "RISK_ESCALATION": PRIVILEGE_OR_RISK_ESCALATION,
    "RISK_CEILING_EXCEEDED": PRIVILEGE_OR_RISK_ESCALATION,
    "PROTECTED_PATH_CHANGED": PRIVILEGE_OR_RISK_ESCALATION,
    "PROTECTED_PATH_BLOCKED": PRIVILEGE_OR_RISK_ESCALATION,
    "PRIVILEGE_REQUIRED": PRIVILEGE_OR_RISK_ESCALATION,
    "VERIFY_CMD_NOT_ALLOWED": PRIVILEGE_OR_RISK_ESCALATION,
    "MODE_B_NOT_AUTHORIZED": PRIVILEGE_OR_RISK_ESCALATION,
    "MODE_B_DISABLED": PRIVILEGE_OR_RISK_ESCALATION,
    "WORKSPACE_STRATEGY_UNSUPPORTED": PRIVILEGE_OR_RISK_ESCALATION,
    # Scope / plan drift
    "SCOPE_OR_PLAN_DRIFT": SCOPE_OR_PLAN_DRIFT,
    "PLAN_HASH_MISMATCH": SCOPE_OR_PLAN_DRIFT,
    "SCOPE_HASH_MISMATCH": SCOPE_OR_PLAN_DRIFT,
    "PLAN_DRIFT": SCOPE_OR_PLAN_DRIFT,
    "SCOPE_DRIFT": SCOPE_OR_PLAN_DRIFT,
    "OUT_OF_SCOPE": SCOPE_OR_PLAN_DRIFT,
    "OUT_OF_SCOPE_CHANGE": SCOPE_OR_PLAN_DRIFT,
    "MODE_B_OUT_OF_SCOPE": SCOPE_OR_PLAN_DRIFT,
    "ABORTED_OUT_OF_SCOPE": SCOPE_OR_PLAN_DRIFT,
    "TARGET_OUTSIDE_SCOPE": SCOPE_OR_PLAN_DRIFT,
    # Destructive / irreversible
    "DESTRUCTIVE_ACTION": DESTRUCTIVE_OR_IRREVERSIBLE,
    "IRREVERSIBLE_ACTION": DESTRUCTIVE_OR_IRREVERSIBLE,
    "MERGE_CONFLICT": DESTRUCTIVE_OR_IRREVERSIBLE,
    "GIT_FORCE_REWRITE": DESTRUCTIVE_OR_IRREVERSIBLE,
    "MODE_B_MAIN_TREE_MUTATED": DESTRUCTIVE_OR_IRREVERSIBLE,
    "DELETE_THRESHOLD_EXCEEDED": DESTRUCTIVE_OR_IRREVERSIBLE,
    # Ambiguity / conflict
    "AMBIGUITY": AMBIGUITY_OR_CONFLICT,
    "REQUIREMENT_CONFLICT": AMBIGUITY_OR_CONFLICT,
    "PLAN_GATE_BLOCKED": AMBIGUITY_OR_CONFLICT,
    "DIFF_GATE_BLOCKED": AMBIGUITY_OR_CONFLICT,
    "PLAN_GATE_NOT_PASSED": AMBIGUITY_OR_CONFLICT,
    "BUSINESS_TRADEOFF": AMBIGUITY_OR_CONFLICT,
    # Retry budget
    "RETRY_BUDGET_EXHAUSTED": RETRY_BUDGET_EXHAUSTED,
    "MAX_RETRIES_EXCEEDED": RETRY_BUDGET_EXHAUSTED,
    "SAME_ERROR_STREAK": RETRY_BUDGET_EXHAUSTED,
    "BUDGET_EXCEEDED": RETRY_BUDGET_EXHAUSTED,
    "MODE_B_TIMEOUT": RETRY_BUDGET_EXHAUSTED,
    "MODE_B_BUDGET_EXCEEDED": RETRY_BUDGET_EXHAUSTED,
    "ESCALATED": RETRY_BUDGET_EXHAUSTED,
    "AUTONOMY_EXPIRED": RETRY_BUDGET_EXHAUSTED,
    "MAX_PHASES_REACHED": RETRY_BUDGET_EXHAUSTED,
    # Security / policy
    "KILL_SWITCH_ACTIVE": SECURITY_OR_POLICY_BLOCK,
    "WRITES_PAUSED": SECURITY_OR_POLICY_BLOCK,
    "SECURITY_POLICY_BLOCK": SECURITY_OR_POLICY_BLOCK,
    "PATH_TRAVERSAL": SECURITY_OR_POLICY_BLOCK,
    "REDACTION_BLOCK": SECURITY_OR_POLICY_BLOCK,
    "SECRET_LEAK": SECURITY_OR_POLICY_BLOCK,
    "POLICY_VIOLATION": SECURITY_OR_POLICY_BLOCK,
    # Checkpoints
    "USER_CHECKPOINT_HIT": USER_CHECKPOINT_HIT,
    "CHECKPOINT_HIT": USER_CHECKPOINT_HIT,
    "CHECKPOINT_REQUIRED": USER_CHECKPOINT_HIT,
    "DECISION_POINT_PENDING": MAJOR_DECISION_REQUIRED,
    "DECISION_POINT_REQUIRED": MAJOR_DECISION_REQUIRED,
    "MAJOR_DECISION_REQUIRED": MAJOR_DECISION_REQUIRED,
}

# Ordered keyword rules: more specific / dangerous classes win.
_KEYWORD_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        SECURITY_OR_POLICY_BLOCK,
        (
            "kill_switch",
            "kill switch",
            "writes_paused",
            "writes paused",
            "path_traversal",
            "path traversal",
            "secret_leak",
            "redaction_block",
            "security_policy",
            "policy_violation",
            "security block",
        ),
    ),
    (
        DESTRUCTIVE_OR_IRREVERSIBLE,
        (
            "merge_conflict",
            "merge conflict",
            "irreversible",
            "destructive",
            "force_push",
            "force push",
            "git reset --hard",
            "drop_table",
            "drop table",
            "mass_delete",
            "overwrite uncommitted",
            "main_tree_mutated",
        ),
    ),
    (
        USER_CHECKPOINT_HIT,
        (
            "user_checkpoint",
            "user checkpoint",
            "keep_checkpoint",
            "keep checkpoint",
            "checkpoint_hit",
            "checkpoint required",
            "high_risk_accept",
            "mode_b_execute",
        ),
    ),
    (
        AUTH_OR_CREDENTIAL_MISSING,
        (
            "auth_required",
            "authentication required",
            "login_required",
            "login expired",
            "login required",
            "credential missing",
            "missing credential",
            "missing_credentials",
            "api_key_missing",
            "token_expired",
            "not logged in",
            "需要登录",
            "缺少凭据",
            "登录失效",
        ),
    ),
    (
        SCOPE_OR_PLAN_DRIFT,
        (
            "scope_or_plan_drift",
            "plan_hash_mismatch",
            "scope_hash_mismatch",
            "plan_drift",
            "scope_drift",
            "plan drift",
            "scope drift",
            "out_of_scope",
            "out of scope",
            "target_outside",
            "outside authorized",
            "allowed_files expansion",
            "roadmap substantive",
            "越权",
            "超出范围",
            "计划变更",
        ),
    ),
    (
        PRIVILEGE_OR_RISK_ESCALATION,
        (
            "privilege",
            "risk_ceiling",
            "risk ceiling",
            "risk_escalation",
            "risk escalation",
            "risk escalation",
            "protected_path",
            "protected path",
            "verify_cmd_not_allowed",
            "non-whitelist verify",
            "system-level operation",
            "admin_required",
            "权限提升",
            "风险升级",
            "受保护路径",
        ),
    ),
    (
        RETRY_BUDGET_EXHAUSTED,
        (
            "retry_budget",
            "retry budget",
            "max_retries",
            "max retries",
            "same_error_streak",
            "same error streak",
            "budget_exhausted",
            "budget exhausted",
            "max_phases",
            "max phases",
            "expired",
            "持续失败",
            "重试预算",
        ),
    ),
    (
        AMBIGUITY_OR_CONFLICT,
        (
            "plan_gate_blocked",
            "diff_gate_blocked",
            "requirement_conflict",
            "requirement ambiguity",
            "ambiguity",
            "ambiguous",
            "contradiction",
            "business tradeoff",
            "needs clarification",
            "需求歧义",
            "需求冲突",
            "取舍",
        ),
    ),
)


@dataclass
class BlockerDecision:
    """Result of classifying an event/run state for human intervention."""

    block: bool = False
    code: str | None = None
    severity: str = "none"
    human_action_hint: str = ""
    recoverable: bool = True
    matched: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    @property
    def blocker_class(self) -> str | None:
        return self.code

    @property
    def reason(self) -> str:
        return self.human_action_hint

    def to_dict(self) -> dict[str, Any]:
        return {
            "block": bool(self.block),
            "code": self.code,
            "blocker_class": self.code,
            "severity": self.severity,
            "human_action_hint": self.human_action_hint,
            "recoverable": bool(self.recoverable),
            "matched": self.matched,
            "details": dict(self.details),
        }


def _collect_text(event: Any, run_state: Any = None) -> tuple[str, dict[str, Any]]:
    parts: list[str] = []
    codes: list[str] = []
    meta: dict[str, Any] = {}
    sources: list[Any] = [event]
    if isinstance(event, Mapping):
        for key in (
            "code",
            "error_code",
            "event_type",
            "type",
            "reason",
            "message",
            "failure_reason",
            "error_sig",
            "trigger",
            "to_state",
            "state",
            "status",
        ):
            val = event.get(key)
            if val is not None:
                s = str(val)
                parts.append(s)
                if key in ("code", "error_code", "event_type", "type", "to_state", "state", "status"):
                    codes.append(s)
        payload = event.get("payload")
        if isinstance(payload, Mapping):
            sources.append(payload)
            for key in (
                "code",
                "error_code",
                "event_type",
                "reason",
                "message",
                "failure_reason",
                "verdict",
                "to_state",
                "state",
                "status",
                "error",
            ):
                val = payload.get(key)
                if val is not None:
                    s = str(val)
                    parts.append(s)
                    if key in ("code", "error_code", "verdict", "to_state", "state", "status"):
                        codes.append(s)
            meta.update({str(k): v for k, v in payload.items() if k != "raw"})
        meta.update({str(k): v for k, v in event.items() if k not in ("payload", "raw")})
        for key in ("forced_blocker_class", "blocker_class", "checkpoint"):
            if event.get(key):
                meta[key] = event.get(key)
    elif event is not None:
        parts.append(str(event))
    if isinstance(run_state, Mapping):
        for key in ("state", "status", "phase_state", "failure_reason", "error_code", "reason", "next_action"):
            val = run_state.get(key)
            if val is not None:
                parts.append(str(val))
        for key in ("blocker_class", "forced_blocker_class", "blocker_code"):
            if run_state.get(key):
                meta[key] = run_state.get(key)
    elif run_state is not None:
        parts.append(str(run_state))
    return " ".join(parts + codes).lower(), meta


def classify_blocker(
    event: Any,
    run_state: Any = None,
    grant: Any = None,
) -> BlockerDecision:
    """Classify whether an event/run state requires human intervention.

    Returns a ``BlockerDecision``. ``block=False`` for benign/wait events.
    """

    try:
        text, meta = _collect_text(event, run_state)
        if grant is not None and isinstance(grant, Mapping):
            checkpoint = grant.get("checkpoint") or grant.get("pending_checkpoint")
            if checkpoint:
                meta.setdefault("checkpoint", checkpoint)
        # Explicit override keys (internal/driver/tests only; never from agent payloads).
        for key in ("forced_blocker_class", "blocker_class", "blocker_code"):
            forced = str(meta.get(key) or "").strip().upper()
            if forced:
                if forced in BLOCKER_CLASSES:
                    return _decision(forced, f"explicit:{forced}", meta)
                if forced in ("NONE", "OK", "FALSE"):
                    return BlockerDecision()
        if str(meta.get("checkpoint") or "").strip():
            cp = str(meta.get("checkpoint")).strip().upper()
            if cp in BLOCKER_CLASSES:
                return _decision(cp, f"checkpoint:{cp}", meta)
            return _decision(USER_CHECKPOINT_HIT, f"checkpoint:{cp}", meta)
        # Normalize codes: exact match first.
        normalized_codes = []
        for raw in list(text.split()) + [str(meta.get("code") or ""), str(meta.get("error_code") or "")]:
            code = raw.strip().strip(":,").upper()
            if code:
                normalized_codes.append(code)
        for code in normalized_codes:
            if code in CODE_TO_CLASS:
                return _decision(CODE_TO_CLASS[code], f"code:{code}", meta)
        # Substring scan of raw text.
        for cls, needles in _KEYWORD_RULES:
            for needle in needles:
                if needle in text:
                    return _decision(cls, f"keyword:{needle}", meta)
        # Escalated phase state without a more specific cause still means retry budget.
        state_val = str(
            (meta.get("to_state") or meta.get("state") or meta.get("status") or "")
        ).strip().upper()
        if state_val in ("ESCALATED", "MODE_B_ABORTED", "INTERRUPTED"):
            return _decision(RETRY_BUDGET_EXHAUSTED, f"state:{state_val}", meta)
        return BlockerDecision()
    except Exception as exc:  # pragma: no cover - classifier is fail-open
        return BlockerDecision(
            block=True,
            code=SECURITY_OR_POLICY_BLOCK,
            severity="high",
            human_action_hint="阻塞分类器异常，已保守暂停等待人工检查",
            recoverable=True,
            matched=f"exception:{type(exc).__name__}",
            details={"error": str(exc)},
        )


def _decision(cls: str, matched: str, meta: Mapping[str, Any]) -> BlockerDecision:
    return BlockerDecision(
        block=True,
        code=cls,
        severity=SEVERITY_BY_CLASS.get(cls, "high"),
        human_action_hint=HUMAN_ACTION_HINTS.get(cls, "需要人工处理"),
        recoverable=cls not in (SECURITY_OR_POLICY_BLOCK,),
        matched=matched,
        details={
            k: v
            for k, v in meta.items()
            if k
            in (
                "phase_id",
                "order_id",
                "report_id",
                "error_code",
                "failure_reason",
                "verdict",
                "checkpoint",
                "task_id",
                "reason",
                "to_state",
            )
            and v is not None
        },
    )


def is_blocker_decision(value: Any) -> bool:
    return bool(getattr(value, "block", False))


def classify(event: Any, run_state: Any = None, grant: Any = None) -> BlockerDecision:
    """Alias for callers that prefer the shorter name."""

    return classify_blocker(event, run_state, grant)
