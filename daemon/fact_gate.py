"""Reality-check and mandatory fact-correction gate.

Gemini Web plans must pass a read-only local reality check before Antigravity
implements anything.  When a factual error is found, the gate records a
structured 《事实纠错单》 (claim / evidence / impact / expected_fix), returns it
to the bound Gemini chat, and blocks implementation writes for the affected
workspace/session until Gemini explicitly confirms the correction and submits
a revised conflict-free plan.
"""

from __future__ import annotations

import json
import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from daemon.config import compute_workspace_id
from daemon.redactor import redact_secrets, redact_value

FACT_GATE_META_INDEX = "fact_gate_index"
FACT_GATE_META_PREFIX = "fact_gate:"
FACT_GATE_ACTIVE_PREFIX = "fact_gate_active:"
MAX_CORRECTION_ITEMS = 50
MAX_ITEM_FIELD_CHARS = 4000
MAX_SUMMARY_CHARS = 4000
MAX_CONFIRMATION_CHARS = 4000
MAX_INDEX_IDS = 200


class FactGateError(RuntimeError):
    def __init__(
        self,
        code: str,
        message: str = "",
        *,
        status_code: int = 400,
        **details: Any,
    ) -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.status_code = int(status_code)
        self.details = dict(details)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "ok": False,
            "error": self.code,
            "error_code": self.code,
            "message": self.message,
            "status_code": self.status_code,
        }
        if self.details:
            out.update(redact_value(self.details))
        return out


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _clean_text(value: Any, *, field: str, max_chars: int, required: bool = True) -> str:
    if value is None:
        text = ""
    elif isinstance(value, str):
        text = value.strip()
    else:
        raise FactGateError("INVALID_CORRECTION_ITEM", f"{field} must be a string")
    if required and not text:
        raise FactGateError("INVALID_CORRECTION_ITEM", f"{field} is required")
    if len(text) > max_chars:
        text = text[:max_chars]
    return redact_secrets(text)


def normalize_correction_items(items: Any) -> list[dict[str, str]]:
    """Validate and redact the structured 《事实纠错单》 items.

    Each item must contain the four exact non-empty string fields:
    ``claim``, ``evidence``, ``impact`` and ``expected_fix``.
    """

    if not isinstance(items, (list, tuple)) or not items:
        raise FactGateError(
            "INVALID_CORRECTION_ITEMS",
            "at least one structured fact-correction item is required",
        )
    if len(items) > MAX_CORRECTION_ITEMS:
        raise FactGateError(
            "TOO_MANY_CORRECTION_ITEMS",
            f"fact-correction items exceed {MAX_CORRECTION_ITEMS}",
        )
    normalized: list[dict[str, str]] = []
    required_fields = ("claim", "evidence", "impact", "expected_fix")
    for idx, raw in enumerate(items):
        if not isinstance(raw, Mapping):
            raise FactGateError(
                "INVALID_CORRECTION_ITEM",
                f"items[{idx}] must be an object",
            )
        unknown = sorted(str(k) for k in raw.keys() if str(k) not in required_fields)
        if unknown:
            raise FactGateError(
                "INVALID_CORRECTION_ITEM",
                f"items[{idx}] has unexpected fields: {', '.join(unknown)}",
                unexpected_fields=unknown,
                index=idx,
            )
        item = {
            field: _clean_text(
                raw.get(field),
                field=f"items[{idx}].{field}",
                max_chars=MAX_ITEM_FIELD_CHARS,
                required=True,
            )
            for field in required_fields
        }
        normalized.append(item)
    return normalized


def format_correction_report(gate: Mapping[str, Any]) -> str:
    """Render the mandatory structured Chinese 《事实纠错单》 text."""

    gate_id = str(gate.get("gate_id") or "")
    workspace_id = str(gate.get("workspace_id") or "")
    task_id = gate.get("task_id")
    summary = str(gate.get("summary") or "").strip()
    items = gate.get("items") if isinstance(gate.get("items"), list) else []
    lines: list[str] = [
        "【强制事实纠错单】",
        f"纠错单号：{gate_id}",
        f"工作区：{workspace_id}",
    ]
    if task_id:
        lines.append(f"关联任务：{task_id}")
    if summary:
        lines.append(f"摘要：{summary}")
    lines.append(
        "处理结论：当前方案存在与本地仓内事实不符的内容，已硬阻断实现与审批操作；"
        "在 Gemini 明确确认纠错并提交修订后的无冲突方案前，不会执行任何实现指令。"
    )
    lines.append("")
    for idx, item in enumerate(items, start=1):
        if not isinstance(item, Mapping):
            continue
        lines.extend(
            [
                f"## 纠错项 {idx}",
                f"- claim（原方案声称）：{item.get('claim', '')}",
                f"- evidence（本地证据：相对路径+行号+导出/行为）：{item.get('evidence', '')}",
                f"- impact（如果不纠正的后果）：{item.get('impact', '')}",
                f"- expected_fix（要求如何修订方案）：{item.get('expected_fix', '')}",
                "",
            ]
        )
    lines.extend(
        [
            "## 必须完成的下一步",
            "1. 逐条核对上述本地证据；不得凭猜测反驳或绕过。",
            "2. 将已确认的纠错结论写回本对话（并在需要时更新 docs/planning/ 规划文档）。",
            "3. 输出修订后的方案，明确声明该方案与本地既有实现、接口和红线无事实冲突。",
            "4. 只有完成确认后，本地强制阻断才会解除。",
        ]
    )
    return "\n".join(lines).strip() + "\n"


def build_fact_correction_prompt(gate: Mapping[str, Any]) -> str:
    report = str(gate.get("report_text") or format_correction_report(gate))
    task_id = gate.get("task_id") or ""
    suffix = f"（关联任务 {task_id}）" if task_id else ""
    return (
        "/ag-advisor @antigravity-gemini-advisor-remote 【事实纠错与方案修订要求】"
        f"{suffix}本地只读审计发现你上一版方案存在与仓库事实不符的内容，"
        "实现已被硬阻断。请先阅读下面的结构化《事实纠错单》，核对证据后明确确认纠错，"
        "并给出修订后的无冲突方案；不要直接下发实现指令，也不要忽略任何纠错项。\n\n"
        f"{report}\n"
        "请回复：1) 逐条确认事实纠错；2) 修订后的方案与影响范围；"
        "3) 明确声明“修订方案确认纠错，与本地既有实现无事实冲突”。"
    )


class FactGateService:
    """SQLite-backed (daemon_meta only) fact-correction gate service."""

    def __init__(self, daemon: Any) -> None:
        self.daemon = daemon
        self._lock = threading.RLock()
        self._memory_gates: dict[str, dict[str, Any]] = {}
        self._memory_active: dict[str, str] = {}
        self._memory_ids: list[str] = []

    # ------------------------------------------------------------------
    # Persistence helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _active_key(workspace_id: str, advisor_session_id: str | None) -> str:
        sid = (advisor_session_id or "").strip() or "default"
        return f"{FACT_GATE_ACTIVE_PREFIX}{workspace_id}:{sid}"

    def _meta_get(self, key: str) -> str | None:
        db = getattr(self.daemon, "db", None)
        if db is not None and hasattr(db, "get_daemon_meta"):
            try:
                return db.get_daemon_meta(key)
            except Exception:
                pass
        return None

    def _meta_set(self, key: str, value: Any) -> None:
        db = getattr(self.daemon, "db", None)
        if db is not None and hasattr(db, "set_daemon_meta"):
            try:
                db.set_daemon_meta(key, value)
                return
            except Exception:
                pass

    def _load_json(self, key: str, default: Any) -> Any:
        raw = self._meta_get(key)
        if raw is None:
            if key.startswith(FACT_GATE_META_PREFIX):
                gate_id = key[len(FACT_GATE_META_PREFIX) :]
                return self._memory_gates.get(gate_id, default)
            if key.startswith(FACT_GATE_ACTIVE_PREFIX):
                # Memory fallback stores only the raw suffix after prefix too.
                gid = self._memory_active.get(key)
                if gid:
                    return gid
            if key == FACT_GATE_META_INDEX:
                return list(self._memory_ids) if self._memory_ids else default
            return default
        try:
            return json.loads(raw)
        except Exception:
            if key.startswith(FACT_GATE_META_PREFIX):
                return self._memory_gates.get(key[len(FACT_GATE_META_PREFIX) :], default)
            return default

    def _save_gate(self, gate: dict[str, Any]) -> None:
        gate_id = str(gate["gate_id"])
        self._memory_gates[gate_id] = dict(gate)
        self._meta_set(
            f"{FACT_GATE_META_PREFIX}{gate_id}",
            json.dumps(redact_value(gate), ensure_ascii=False, separators=(",", ":")),
        )
        ids = self._load_ids()
        if gate_id not in ids:
            ids.append(gate_id)
            if len(ids) > MAX_INDEX_IDS:
                ids = ids[-MAX_INDEX_IDS:]
            self._memory_ids = list(ids)
            self._meta_set(FACT_GATE_META_INDEX, json.dumps(ids))
        # Keep memory copy as last known record.
        self._memory_gates[gate_id] = dict(gate)

    def _load_ids(self) -> list[str]:
        raw = self._meta_get(FACT_GATE_META_INDEX)
        if raw is None:
            return list(self._memory_ids)
        try:
            data = json.loads(raw)
            if isinstance(data, list):
                return [str(x) for x in data if isinstance(x, str)]
        except Exception:
            pass
        return list(self._memory_ids)

    def _load_gate(self, gate_id: str) -> dict[str, Any] | None:
        if not gate_id:
            return None
        gate = self._load_json(f"{FACT_GATE_META_PREFIX}{gate_id}", None)
        if isinstance(gate, dict):
            self._memory_gates[gate_id] = dict(gate)
            return dict(gate)
        return None

    def _active_gate_id(self, workspace_id: str, advisor_session_id: str | None) -> str | None:
        key = self._active_key(workspace_id, advisor_session_id)
        raw = self._meta_get(key)
        if raw is None:
            if key in self._memory_active:
                return self._memory_active[key] or None
            return None
        try:
            value = json.loads(raw)
            if isinstance(value, str):
                return value or None
            if isinstance(value, dict):
                return str(value.get("gate_id") or "") or None
        except Exception:
            return raw.strip() or None
        return None

    def _set_active_gate_id(self, workspace_id: str, advisor_session_id: str | None, gate_id: str) -> None:
        key = self._active_key(workspace_id, advisor_session_id)
        self._memory_active[key] = gate_id
        self._meta_set(key, json.dumps(gate_id))

    def _iter_workspace_gates(self, workspace_id: str) -> list[dict[str, Any]]:
        gates: list[dict[str, Any]] = []
        for gate_id in reversed(self._load_ids()):
            gate = self._load_gate(gate_id)
            if gate and str(gate.get("workspace_id") or "") == str(workspace_id):
                gates.append(gate)
        return gates

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def get_blocking_gate(
        self, workspace_id: str, advisor_session_id: str | None = None
    ) -> dict[str, Any] | None:
        if not workspace_id:
            return None
        with self._lock:
            candidates: list[str | None] = []
            sid = (advisor_session_id or "").strip() or None
            if sid:
                candidates.append(sid)
            # Workspace-wide default (opened without a session) blocks every session.
            candidates.append(None)
            for candidate_sid in candidates:
                gid = self._active_gate_id(workspace_id, candidate_sid)
                gate = self._load_gate(gid) if gid else None
                if gate and str(gate.get("status") or "") == "BLOCKED":
                    return gate
            if sid is None:
                # Without a specific session, any still-BLOCKED gate in this workspace blocks.
                for gate in self._iter_workspace_gates(workspace_id):
                    if str(gate.get("status") or "") == "BLOCKED":
                        return gate
            return None

    def is_blocked(self, workspace_id: str, advisor_session_id: str | None = None) -> bool:
        return self.get_blocking_gate(workspace_id, advisor_session_id) is not None

    def open_correction(
        self,
        *,
        workspace_path: str = "",
        workspace_id: str = "",
        advisor_session_id: str | None = None,
        ag_session_id: str | None = None,
        task_id: str | None = None,
        items: Any = None,
        summary: str = "",
        dispatch: bool = True,
    ) -> dict[str, Any]:
        ws_id = (workspace_id or "").strip()
        if not ws_id and workspace_path:
            ws_id = compute_workspace_id(workspace_path)
        if not ws_id:
            raise FactGateError("WORKSPACE_REQUIRED", "workspace_path or workspace_id is required")
        normalized_items = normalize_correction_items(items)
        sid = (advisor_session_id or "").strip() or None
        ag_sid = (ag_session_id or "").strip() or None
        clean_task_id = (task_id or "").strip() or None
        clean_summary = _clean_text(
            summary,
            field="summary",
            max_chars=MAX_SUMMARY_CHARS,
            required=False,
        )
        now = _utc_now_iso()
        with self._lock:
            existing_id = self._active_gate_id(ws_id, sid)
            existing = self._load_gate(existing_id) if existing_id else None
            if existing and str(existing.get("status") or "") == "BLOCKED":
                gate = existing
                gate["revision"] = int(gate.get("revision") or 1) + 1
                gate["items"] = normalized_items
                gate["summary"] = clean_summary
                if ag_sid:
                    gate["ag_session_id"] = ag_sid
                if clean_task_id:
                    gate["task_id"] = clean_task_id
                gate["updated_at"] = now
            else:
                gate_id = f"fg_{uuid.uuid4().hex[:12]}"
                gate = {
                    "gate_id": gate_id,
                    "workspace_id": ws_id,
                    "workspace_path": workspace_path or None,
                    "advisor_session_id": sid,
                    "ag_session_id": ag_sid,
                    "task_id": clean_task_id,
                    "status": "BLOCKED",
                    "blocked": True,
                    "revision": 1,
                    "items": normalized_items,
                    "summary": clean_summary,
                    "created_at": now,
                    "updated_at": now,
                    "cleared_at": None,
                    "confirmation_text": "",
                    "revised_plan_summary": "",
                }
            gate["report_text"] = format_correction_report(gate)
            gate["prompt_text"] = build_fact_correction_prompt(gate)
            self._save_gate(gate)
            self._set_active_gate_id(ws_id, sid, str(gate["gate_id"]))

        event_payload = {
            "action": "opened",
            "gate_id": gate["gate_id"],
            "status": "BLOCKED",
            "blocked": True,
            "workspace_id": ws_id,
            "advisor_session_id": sid,
            "task_id": clean_task_id,
            "item_count": len(normalized_items),
            "revision": gate.get("revision"),
            "items": normalized_items,
            "summary": clean_summary,
        }
        self._safe_emit(event_payload)
        self._safe_log(
            ws_id,
            "fact_correction opened",
            {
                "gate_id": gate["gate_id"],
                "item_count": len(normalized_items),
                "revision": gate.get("revision"),
                "advisor_session_id": sid,
                "task_id": clean_task_id,
            },
            advisor_session_id=sid,
            task_id=clean_task_id,
        )
        dispatch_result: dict[str, Any] | None = None
        if dispatch:
            dispatch_result = self._dispatch_correction(gate)
            try:
                gate["dispatch_result"] = redact_value(dispatch_result)
                self._save_gate(gate)
            except Exception:
                pass
        out = self._gate_status_payload(gate)
        out["dispatch_result"] = dispatch_result
        return out

    def confirm_correction(
        self,
        *,
        workspace_id: str = "",
        workspace_path: str = "",
        gate_id: str | None = None,
        advisor_session_id: str | None = None,
        no_factual_conflict: bool = False,
        confirmation_text: str = "",
        revised_plan_summary: str = "",
    ) -> dict[str, Any]:
        ws_id = (workspace_id or "").strip()
        if not ws_id and workspace_path:
            ws_id = compute_workspace_id(workspace_path)
        if not ws_id:
            raise FactGateError("WORKSPACE_REQUIRED", "workspace_path or workspace_id is required")
        sid = (advisor_session_id or "").strip() or None
        with self._lock:
            gate: dict[str, Any] | None = None
            if gate_id:
                gate = self._load_gate(gate_id)
                if gate is None:
                    raise FactGateError("GATE_NOT_FOUND", f"fact correction gate not found: {gate_id}", status_code=404)
                if str(gate.get("workspace_id") or "") != ws_id:
                    raise FactGateError(
                        "GATE_WORKSPACE_MISMATCH",
                        "gate_id belongs to a different workspace",
                        status_code=409,
                    )
                gate_sid = gate.get("advisor_session_id")
                if sid and gate_sid and str(gate_sid) != sid:
                    raise FactGateError(
                        "GATE_SESSION_MISMATCH",
                        "gate_id belongs to a different advisor session",
                        status_code=409,
                    )
            else:
                active_id = self._active_gate_id(ws_id, sid)
                gate = self._load_gate(active_id) if active_id else None
                if gate is None and sid is not None:
                    # Fall back to workspace-wide active gate if one exists.
                    active_id = self._active_gate_id(ws_id, None)
                    gate = self._load_gate(active_id) if active_id else None
                if gate is None:
                    # Last resort: most recent blocked gate for workspace.
                    blocked = self.get_blocking_gate(ws_id, sid)
                    gate = blocked
            if gate is None:
                raise FactGateError("NO_ACTIVE_GATE", "no active fact correction gate", status_code=404)
            if str(gate.get("status") or "") != "BLOCKED":
                return self._gate_status_payload(gate)

        if no_factual_conflict is not True:
            out = self._gate_status_payload(gate)
            out.update(
                {
                    "ok": False,
                    "error": "FACT_CONFLICT_UNRESOLVED",
                    "error_code": "FACT_CONFLICT_UNRESOLVED",
                    "message": (
                        "Gemini must explicitly confirm the factual correction and submit a revised "
                        "no-conflict plan (no_factual_conflict=true) before the block can clear."
                    ),
                }
            )
            return out
        text = _clean_text(
            confirmation_text,
            field="confirmation_text",
            max_chars=MAX_CONFIRMATION_CHARS,
            required=False,
        )
        revised = _clean_text(
            revised_plan_summary,
            field="revised_plan_summary",
            max_chars=MAX_CONFIRMATION_CHARS,
            required=False,
        )
        if not text or not revised:
            out = self._gate_status_payload(gate)
            out.update(
                {
                    "ok": False,
                    "error": "CONFIRMATION_REQUIRED",
                    "error_code": "CONFIRMATION_REQUIRED",
                    "message": (
                        "confirmation_text and revised_plan_summary are required to clear the fact "
                        "correction gate"
                    ),
                }
            )
            return out
        now = _utc_now_iso()
        with self._lock:
            gate = self._load_gate(str(gate["gate_id"])) or gate
            gate["status"] = "CLEARED"
            gate["blocked"] = False
            gate["cleared_at"] = now
            gate["updated_at"] = now
            gate["confirmation_text"] = text
            gate["revised_plan_summary"] = revised
            self._save_gate(gate)
        self._safe_emit(
            {
                "action": "cleared",
                "gate_id": gate["gate_id"],
                "status": "CLEARED",
                "blocked": False,
                "workspace_id": ws_id,
                "advisor_session_id": gate.get("advisor_session_id"),
                "task_id": gate.get("task_id"),
                "item_count": len(gate.get("items") or []),
                "revised_plan_summary": revised,
            }
        )
        self._safe_log(
            ws_id,
            "fact_correction cleared",
            {
                "gate_id": gate["gate_id"],
                "advisor_session_id": gate.get("advisor_session_id"),
                "task_id": gate.get("task_id"),
            },
            advisor_session_id=gate.get("advisor_session_id"),
            task_id=gate.get("task_id"),
        )
        out = self._gate_status_payload(gate)
        out["ok"] = True
        out["blocked"] = False
        return out

    def status(
        self,
        *,
        workspace_id: str = "",
        workspace_path: str = "",
        advisor_session_id: str | None = None,
        gate_id: str | None = None,
    ) -> dict[str, Any]:
        ws_id = (workspace_id or "").strip()
        if not ws_id and workspace_path:
            ws_id = compute_workspace_id(workspace_path)
        if not ws_id:
            raise FactGateError("WORKSPACE_REQUIRED", "workspace_path or workspace_id is required")
        sid = (advisor_session_id or "").strip() or None
        with self._lock:
            gate: dict[str, Any] | None = None
            if gate_id:
                gate = self._load_gate(gate_id)
                if gate is None:
                    raise FactGateError("GATE_NOT_FOUND", f"fact correction gate not found: {gate_id}", status_code=404)
                if str(gate.get("workspace_id") or "") != ws_id:
                    raise FactGateError(
                        "GATE_WORKSPACE_MISMATCH",
                        "gate_id belongs to a different workspace",
                        status_code=409,
                    )
            else:
                gate = self.get_blocking_gate(ws_id, sid)
                if gate is None:
                    # Report latest known gate if any, but blocked=False.
                    for candidate in self._iter_workspace_gates(ws_id):
                        if sid is None or candidate.get("advisor_session_id") in (sid, None):
                            gate = candidate
                            break
        if gate is None:
            return {
                "ok": True,
                "blocked": False,
                "status": "CLEARED",
                "workspace_id": ws_id,
                "advisor_session_id": sid,
                "gate_id": None,
                "gate": None,
                "items": [],
                "report_text": "",
                "prompt_text": "",
            }
        return self._gate_status_payload(gate)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------
    def _gate_status_payload(self, gate: Mapping[str, Any]) -> dict[str, Any]:
        status = str(gate.get("status") or "BLOCKED")
        blocked = status == "BLOCKED"
        out: dict[str, Any] = {
            "ok": True,
            "blocked": blocked,
            "status": status,
            "gate_id": gate.get("gate_id"),
            "workspace_id": gate.get("workspace_id"),
            "advisor_session_id": gate.get("advisor_session_id"),
            "ag_session_id": gate.get("ag_session_id"),
            "task_id": gate.get("task_id"),
            "summary": gate.get("summary") or "",
            "items": list(gate.get("items") or []),
            "report_text": gate.get("report_text") or "",
            "prompt_text": gate.get("prompt_text") or "",
            "revision": gate.get("revision") or 1,
            "created_at": gate.get("created_at"),
            "updated_at": gate.get("updated_at"),
            "cleared_at": gate.get("cleared_at"),
            "confirmation_text": gate.get("confirmation_text") or "",
            "revised_plan_summary": gate.get("revised_plan_summary") or "",
        }
        if gate.get("dispatch_result") is not None:
            out["dispatch_result"] = gate.get("dispatch_result")
        out["gate"] = dict(out)
        return redact_value(out)

    def _dispatch_correction(self, gate: Mapping[str, Any]) -> dict[str, Any]:
        dispatcher = getattr(self.daemon, "dispatch_fact_correction_prompt", None)
        if not callable(dispatcher):
            return {
                "ok": False,
                "dispatched": False,
                "error_code": "DISPATCH_UNAVAILABLE",
                "message": "daemon does not provide a fact-correction dispatch helper",
            }
        try:
            result = dispatcher(gate)
            if isinstance(result, Mapping):
                out = dict(result)
                out.setdefault("dispatched", bool(out.get("ok")))
                return redact_value(out)
            return {"ok": bool(result), "dispatched": bool(result)}
        except Exception as exc:  # pragma: no cover - defensive integration boundary
            return {
                "ok": False,
                "dispatched": False,
                "error_code": "DISPATCH_FAILED",
                "message": redact_secrets(str(exc))[:400],
            }

    def _safe_emit(self, payload: Mapping[str, Any]) -> None:
        emitter = getattr(self.daemon, "emit_event", None)
        if not callable(emitter):
            return
        try:
            emitter(
                "fact_correction",
                dict(payload),
                workspace_id=payload.get("workspace_id"),
                advisor_session_id=payload.get("advisor_session_id"),
            )
        except Exception:
            pass

    def _safe_log(
        self,
        workspace_id: str,
        title: str,
        detail: Mapping[str, Any],
        *,
        advisor_session_id: str | None = None,
        task_id: str | None = None,
    ) -> None:
        logger = getattr(self.daemon, "log", None)
        if not callable(logger):
            return
        try:
            logger(
                workspace_id,
                "auth_event",
                title,
                dict(detail),
                advisor_session_id=advisor_session_id,
                task_id=task_id,
            )
        except Exception:
            # task_id may reference an ad-hoc/external task not present in the DB; the audit
            # log must still be recorded without violating the FK constraint.
            if task_id is not None:
                try:
                    logger(
                        workspace_id,
                        "auth_event",
                        title,
                        dict(detail),
                        advisor_session_id=advisor_session_id,
                        task_id=None,
                    )
                except Exception:
                    pass
