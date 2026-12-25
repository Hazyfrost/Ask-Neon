"""Session binding, Gemini URL mapping and deterministic six-field Fork handoff."""

from __future__ import annotations

import hashlib
import json
import os
from typing import Any, Mapping
from urllib.parse import urlsplit

from pydantic import ValidationError

from daemon.config import AdvisorConfig, compute_workspace_id
from daemon.contracts import (
    FORK_SNAPSHOT_FIELDS,
    ForkSnapshotPayload,
    ForkSourceType,
    LogType,
    ReviewState,
)
from daemon.db import Database, DuplicateRecordError, RecordNotFoundError, utc_now_iso
from daemon.redactor import redact_secrets
from daemon.snapshot_manager import SnapshotManager


class ForkError(RuntimeError):
    """Base class for fork/session binding errors."""


class InvalidGeminiUrlError(ValueError):
    """Raised when a Gemini chat URL does not meet the allowlist rules."""


class InvalidForkPayloadError(ValueError):
    """Raised when a six-field fork snapshot payload is invalid."""

    def __init__(self, message: str, *, code: str = "INVALID_FORK_PAYLOAD") -> None:
        super().__init__(message)
        self.code = code


def validate_gemini_chat_url(url: str) -> str:
    """Only allow https://gemini.google.com/... URLs."""

    if not isinstance(url, str):
        raise InvalidGeminiUrlError("gemini_chat_url must be a string")
    candidate = url.strip()
    if not candidate or len(candidate) > 2048:
        raise InvalidGeminiUrlError("gemini_chat_url is empty or too long")
    if any(ch.isspace() or ord(ch) < 32 for ch in candidate):
        raise InvalidGeminiUrlError("gemini_chat_url contains whitespace or control characters")
    try:
        parsed = urlsplit(candidate)
    except ValueError as exc:
        raise InvalidGeminiUrlError(f"invalid gemini_chat_url: {exc}") from exc
    if parsed.scheme.lower() != "https":
        raise InvalidGeminiUrlError("gemini_chat_url must use https")
    if parsed.username is not None or parsed.password is not None:
        raise InvalidGeminiUrlError("gemini_chat_url must not contain credentials")
    if parsed.port is not None:
        raise InvalidGeminiUrlError("gemini_chat_url must not specify a port")
    if (parsed.hostname or "").lower() != "gemini.google.com":
        raise InvalidGeminiUrlError("gemini_chat_url host must be gemini.google.com")
    if not parsed.path or not parsed.path.startswith("/"):
        raise InvalidGeminiUrlError("gemini_chat_url must include a path such as /app/...")
    return candidate


def _canonical_json(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _parse_json_object(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw:
        try:
            value = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        return value if isinstance(value, dict) else {}
    return {}


def _cap_text(value: str, limit: int = 8000) -> str:
    if len(value) <= limit:
        return value
    return value[: limit - 16] + "\n[TRUNCATED]"


class ForkEngine:
    """Manage 1:1 AG<->advisor sessions and fork snapshot inheritance."""

    def __init__(
        self,
        db: Database,
        snapshot_manager: SnapshotManager | None = None,
        config: AdvisorConfig | None = None,
    ) -> None:
        self.db = db
        self.snapshot_manager = snapshot_manager
        self.config = config or (snapshot_manager.config if snapshot_manager is not None else None)

    # ------------------------------------------------------------------
    # Session binding
    # ------------------------------------------------------------------

    def _resolve_workspace(self, workspace_path: str | os.PathLike[str]) -> tuple[str, str]:
        if self.config is not None:
            root = self.config.ensure_allowed_workspace(workspace_path)
            resolved = str(root)
        else:
            raw = str(workspace_path).strip()
            if not raw:
                raise ValueError("workspace_path must be non-empty")
            resolved = os.path.realpath(os.path.abspath(os.path.expanduser(raw)))
        workspace_id = compute_workspace_id(resolved)
        return resolved, workspace_id

    def ensure_session(
        self,
        workspace_path: str | os.PathLike[str],
        ag_session_id: str,
        *,
        title: str | None = None,
        parent_ag_session_id: str | None = None,
        fork_snapshot_id: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(ag_session_id, str) or not ag_session_id.strip():
            raise ValueError("ag_session_id must be a non-empty string")
        if "\x00" in ag_session_id:
            raise ValueError("ag_session_id contains a NUL byte")
        ag_id = ag_session_id.strip()
        resolved, workspace_id = self._resolve_workspace(workspace_path)

        existing = self.db.get_session_by_ag(ag_id)
        if existing is not None:
            if existing["workspace_id"] != workspace_id:
                raise ForkError(
                    f"ag_session_id {ag_id} is already bound to another workspace"
                )
            return existing

        advisor_session_id = "adv_" + hashlib.sha256(
            f"{workspace_id}|{ag_id}".encode("utf-8")
        ).hexdigest()[:16]
        return self.db.create_session(
            advisor_session_id=advisor_session_id,
            ag_session_id=ag_id,
            workspace_id=workspace_id,
            workspace_path=resolved,
            title=title.strip() if isinstance(title, str) and title.strip() else "未命名会话",
            parent_ag_session_id=parent_ag_session_id,
            fork_snapshot_id=fork_snapshot_id,
            auto_submit_mode=getattr(self.config, "auto_submit_mode", "safe_auto"),
        )

    def get_session_by_ag(self, ag_session_id: str) -> dict[str, Any] | None:
        if not isinstance(ag_session_id, str) or not ag_session_id.strip():
            raise ValueError("ag_session_id must be a non-empty string")
        return self.db.get_session_by_ag(ag_session_id.strip())

    def get_session(self, advisor_session_id: str) -> dict[str, Any] | None:
        return self.db.get_session(advisor_session_id)

    def bind_gemini_chat_url(
        self,
        ag_session_id: str,
        gemini_chat_url: str,
        *,
        expected_version: int | None = None,
    ) -> dict[str, Any]:
        url = validate_gemini_chat_url(gemini_chat_url)
        session = self.get_session_by_ag(ag_session_id)
        if session is None:
            raise RecordNotFoundError(f"session not found for ag_session_id={ag_session_id}")
        version = int(session["version"]) if expected_version is None else expected_version
        return self.db.update_session_fields(
            session["advisor_session_id"],
            expected_version=version,
            gemini_chat_url=url,
        )

    def update_session_fields(
        self,
        advisor_session_id: str,
        *,
        expected_version: int,
        **fields: Any,
    ) -> dict[str, Any]:
        return self.db.update_session_fields(
            advisor_session_id,
            expected_version=expected_version,
            **fields,
        )

    def archive_session(
        self,
        ag_session_id: str,
        *,
        expected_version: int | None = None,
    ) -> dict[str, Any]:
        session = self.get_session_by_ag(ag_session_id)
        if session is None:
            raise RecordNotFoundError(f"session not found for ag_session_id={ag_session_id}")
        return self.db.archive_session(
            session["advisor_session_id"],
            expected_version=expected_version,
        )

    # ------------------------------------------------------------------
    # Fork snapshots
    # ------------------------------------------------------------------

    @staticmethod
    def _normalize_and_validate_payload(payload: Any) -> dict[str, Any]:
        if not isinstance(payload, Mapping):
            raise InvalidForkPayloadError(
                "fork snapshot payload must be a JSON object", code="INVALID_PAYLOAD"
            )
        keys = set(payload.keys())
        required = set(FORK_SNAPSHOT_FIELDS)
        missing = sorted(required - keys)
        if missing:
            raise InvalidForkPayloadError(
                f"fork snapshot missing required field(s): {', '.join(missing)}",
                code="MISSING_FIELD",
            )
        extra = sorted(keys - required)
        if extra:
            raise InvalidForkPayloadError(
                f"fork snapshot has unknown field(s): {', '.join(extra)}",
                code="UNKNOWN_FIELD",
            )
        try:
            model = ForkSnapshotPayload.model_validate(dict(payload))
        except ValidationError as exc:
            raise InvalidForkPayloadError(
                f"invalid fork snapshot payload: {exc}", code="INVALID_FIELD_TYPE"
            ) from exc
        normalized = model.model_dump()
        has_content = False
        for field_name in FORK_SNAPSHOT_FIELDS:
            value = normalized[field_name]
            if isinstance(value, str):
                cleaned = redact_secrets(value)
                normalized[field_name] = cleaned
                if cleaned.strip():
                    has_content = True
            else:
                cleaned_list = [redact_secrets(item) for item in value]
                normalized[field_name] = cleaned_list
                if any(item.strip() for item in cleaned_list):
                    has_content = True
        if not has_content:
            raise InvalidForkPayloadError(
                "fork snapshot payload must not be entirely empty", code="EMPTY_PAYLOAD"
            )
        return normalized

    @staticmethod
    def _enrich_snapshot(row: dict[str, Any]) -> dict[str, Any]:
        payload = _parse_json_object(row.get("inherited_payload_json"))
        if not payload or set(payload.keys()) != set(FORK_SNAPSHOT_FIELDS):
            payload = {field_name: payload.get(field_name, "") for field_name in FORK_SNAPSHOT_FIELDS}
        enriched = dict(row)
        enriched["payload"] = payload
        return enriched

    def save_fork_snapshot(
        self,
        workspace_path: str | os.PathLike[str],
        source_ag_session_id: str,
        payload: Mapping[str, Any],
        *,
        target_ag_session_id: str | None = None,
        snapshot_id: str | None = None,
    ) -> dict[str, Any]:
        source = self.ensure_session(workspace_path, source_ag_session_id)
        normalized = self._normalize_and_validate_payload(payload)
        sid = (
            snapshot_id.strip()
            if isinstance(snapshot_id, str) and snapshot_id.strip()
            else f"fork_{os.urandom(8).hex()}"
        )
        row = self.db.save_fork_snapshot(
            snapshot_id=sid,
            workspace_id=source["workspace_id"],
            source_ag_session_id=source["ag_session_id"],
            inherited_payload_json=_canonical_json(normalized),
            source_type=ForkSourceType.GEMINI_CURATED,
            target_ag_session_id=target_ag_session_id,
        )
        return self._enrich_snapshot(row)

    # ------------------------------------------------------------------
    # Deterministic local fallback
    # ------------------------------------------------------------------

    def _build_fallback_payload(
        self,
        session: Mapping[str, Any],
        handoff_goal: str | None = None,
    ) -> dict[str, str]:
        workspace_id = str(session["workspace_id"])
        tasks = self.db.list_tasks(advisor_session_id=str(session["advisor_session_id"]), limit=2000)
        tasks_sorted = sorted(
            tasks,
            key=lambda item: (
                str(item["created_at"]),
                int(item["step_seq"]),
                str(item["task_id"]),
            ),
        )
        memories = self.db.list_memories(workspace_id, active_only=True)
        memories_sorted = sorted(
            memories,
            key=lambda item: (
                str(item["category"]),
                str(item["title"]),
                str(item["mem_id"]),
            ),
        )
        file_logs = self.db.list_logs(
            workspace_id=workspace_id,
            log_type=LogType.FILE_READ,
            limit=2000,
        )
        logs_sorted = sorted(file_logs, key=lambda item: int(item["log_id"]))

        # 1. original_goal
        goal_lines = [f"会话标题: {session['title']}"]
        latest_task = tasks_sorted[-1] if tasks_sorted else None
        if latest_task is not None:
            task_stage = str(latest_task["stage"])
            task_intent = str(latest_task["intent"] or latest_task["question"] or task_stage)
            goal_lines.append(
                f"最近任务意图（step {latest_task['step_seq']} / {task_stage}）: {task_intent}"
            )
        else:
            goal_lines.append("（暂无任务意图记录）")
        if isinstance(handoff_goal, str) and handoff_goal.strip():
            goal_lines.append(f"交接目标: {handoff_goal.strip()}")
        original_goal = "\n".join(goal_lines)

        # 2. completed_work
        completed_lines: list[str] = []
        for task in tasks_sorted:
            if task["review_state"] != ReviewState.READY.value:
                continue
            verdict_doc = _parse_json_object(task.get("verdict_json"))
            summary = verdict_doc.get("summary_one_line")
            summary_text = summary if isinstance(summary, str) and summary.strip() else "（无摘要）"
            completed_lines.append(
                f"- [step {task['step_seq']} | {task['stage']} | {task['verdict']}] {summary_text.strip()}"
            )
        completed_work = (
            "\n".join(completed_lines) if completed_lines else "暂无已完成且经顾问审阅的任务。"
        )

        # 3. key_decisions_and_rejected
        decision_lines: list[str] = []
        for mem in memories_sorted:
            if mem["category"] not in ("decision", "pitfall"):
                continue
            decision_lines.append(
                f"- [{mem['category']}] {mem['title']}: {mem['content']}"
            )
        for task in tasks_sorted:
            verdict_doc = _parse_json_object(task.get("verdict_json"))
            verdict = task.get("verdict")
            if verdict not in ("WARN", "BLOCK"):
                continue
            advice = verdict_doc.get("advice_for_ag")
            advice_text = advice.strip() if isinstance(advice, str) and advice.strip() else "（无建议文本）"
            decision_lines.append(
                f"- [顾问 {verdict} | step {task['step_seq']} | {task['stage']}] {advice_text}"
            )
        key_decisions = (
            "\n".join(decision_lines)
            if decision_lines
            else "暂无已记录的长期决策或已否决方案。"
        )

        # 4. important_files
        files: set[str] = set()
        for log in logs_sorted:
            detail = _parse_json_object(log.get("detail_json"))
            for key in ("path", "file", "relative_path"):
                value = detail.get(key)
                if isinstance(value, str) and value.strip():
                    files.add(redact_secrets(value.strip()))
        for task in tasks_sorted:
            manifest = _parse_json_object(task.get("input_manifest_json"))
            entries = manifest.get("entries")
            if isinstance(entries, list):
                for item in entries:
                    if isinstance(item, Mapping):
                        path = item.get("path")
                        if isinstance(path, str) and path.strip():
                            files.add(redact_secrets(path.strip()))
        if files:
            important_files = "\n".join(f"- {path}" for path in sorted(files))
        else:
            important_files = "暂无已记录的关键文件。"

        # 5. open_issues
        issue_lines: list[str] = []
        for task in tasks_sorted:
            state = task["review_state"]
            if state in (ReviewState.STALE.value, ReviewState.ERROR.value):
                issue_lines.append(
                    f"- [任务 {state} | step {task['step_seq']} | {task['stage']}] "
                    f"{task['error_msg'] or '无错误详情'}"
                )
            elif state in (
                ReviewState.PENDING_TRIGGER.value,
                ReviewState.GEMINI_READING.value,
            ):
                issue_lines.append(
                    f"- [待审阅 {state} | step {task['step_seq']} | {task['stage']}] task_id={task['task_id']}"
                )
            if state == ReviewState.READY.value and task.get("verdict") in ("WARN", "BLOCK"):
                verdict_doc = _parse_json_object(task.get("verdict_json"))
                issues = verdict_doc.get("issues")
                if isinstance(issues, list) and issues:
                    for issue in issues:
                        if not isinstance(issue, Mapping):
                            continue
                        severity = issue.get("severity", "medium")
                        file_value = issue.get("file", "") or "（全局）"
                        line_value = issue.get("line")
                        location = (
                            f"{file_value}:{line_value}"
                            if line_value is not None
                            else str(file_value)
                        )
                        message = str(issue.get("message", "")).strip()
                        issue_lines.append(
                            f"- [{severity}] {location} {message} (step {task['step_seq']})"
                        )
                else:
                    summary = verdict_doc.get("summary_one_line", "")
                    issue_lines.append(
                        f"- [顾问 {task['verdict']} | step {task['step_seq']}] {summary}"
                    )
        open_issues = "\n".join(issue_lines) if issue_lines else "暂无未决问题。"

        # 6. prior_advice_and_resolution
        advice_lines: list[str] = []
        for task in tasks_sorted:
            verdict_doc = _parse_json_object(task.get("verdict_json"))
            if not verdict_doc:
                continue
            advice = verdict_doc.get("advice_for_ag")
            summary = verdict_doc.get("summary_one_line")
            body = (
                advice.strip()
                if isinstance(advice, str) and advice.strip()
                else (summary.strip() if isinstance(summary, str) and summary.strip() else "")
            )
            if not body:
                continue
            advice_lines.append(
                f"- [step {task['step_seq']} | {task['stage']} | {task.get('verdict')}] {body}"
            )
        prior_advice = (
            "\n".join(advice_lines) if advice_lines else "暂无历史顾问建议。"
        )

        return {
            "original_goal": _cap_text(redact_secrets(original_goal)),
            "completed_work": _cap_text(redact_secrets(completed_work)),
            "key_decisions_and_rejected": _cap_text(redact_secrets(key_decisions)),
            "important_files": _cap_text(redact_secrets(important_files)),
            "open_issues": _cap_text(redact_secrets(open_issues)),
            "prior_advice_and_resolution": _cap_text(redact_secrets(prior_advice)),
        }

    def _find_latest_persisted_snapshot(
        self,
        workspace_id: str,
        *,
        source_type: ForkSourceType | str | None = None,
        sessions: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        """Find the newest persisted snapshot for a workspace via public DB APIs."""

        session_rows = (
            sessions
            if sessions is not None
            else self.db.list_sessions(workspace_id=workspace_id, include_archived=True)
        )
        best: dict[str, Any] | None = None
        best_key = ("", "")
        for session in session_rows:
            ag_id = session.get("ag_session_id")
            if not isinstance(ag_id, str) or not ag_id.strip():
                continue
            row = self.db.get_latest_fork_snapshot(
                workspace_id=workspace_id,
                source_ag_session_id=ag_id,
                source_type=source_type,
            )
            if row is None:
                continue
            key = (str(row.get("created_at") or ""), str(row.get("snapshot_id") or ""))
            if best is None or key > best_key:
                best = row
                best_key = key
        return best

    def get_latest_curated_snapshot_for_workspace(
        self, workspace_id: str
    ) -> dict[str, Any] | None:
        """Return newest curated snapshot by workspace_id without needing path access."""

        if not isinstance(workspace_id, str) or not workspace_id.strip():
            return None
        row = self._find_latest_persisted_snapshot(
            workspace_id.strip(), source_type=ForkSourceType.GEMINI_CURATED
        )
        return self._enrich_snapshot(row) if row is not None else None

    def get_latest_curated_snapshot_for_session(
        self,
        workspace_id: str,
        source_ag_session_id: str,
        *,
        created_after: str | None = None,
    ) -> dict[str, Any] | None:
        """Return the newest curated snapshot scoped to one AG session.

        Seal-cloud-chat uses this to reject a snapshot that belongs to a
        different session in the same workspace, and to reject snapshots older
        than the session's current work (``created_after``).
        """

        if not isinstance(workspace_id, str) or not workspace_id.strip():
            return None
        if not isinstance(source_ag_session_id, str) or not source_ag_session_id.strip():
            return None
        row = self.db.get_latest_fork_snapshot(
            workspace_id=workspace_id.strip(),
            source_ag_session_id=source_ag_session_id.strip(),
            source_type=ForkSourceType.GEMINI_CURATED,
        )
        if row is None:
            return None
        if isinstance(created_after, str) and created_after.strip():
            row_created = str(row.get("created_at") or "")
            if row_created and row_created < created_after.strip():
                return None
        return self._enrich_snapshot(row)

    def get_latest_curated_snapshot(
        self, workspace_path: str | os.PathLike[str]
    ) -> dict[str, Any] | None:
        """Return the newest persisted Gemini-curated snapshot for a workspace."""

        _, workspace_id = self._resolve_workspace(workspace_path)
        return self.get_latest_curated_snapshot_for_workspace(workspace_id)

    def _build_workspace_fallback_payload(
        self,
        workspace_id: str,
        sessions: list[dict[str, Any]],
        handoff_goal: str | None = None,
    ) -> tuple[dict[str, str], str]:
        """Deterministic cross-session fallback: recent memories + 3 verdicts + WARN/BLOCK."""

        memories = self.db.list_memories(workspace_id, active_only=True)
        memories_sorted = sorted(
            memories,
            key=lambda item: (
                str(item.get("updated_at") or ""),
                str(item.get("created_at") or ""),
                str(item.get("mem_id") or ""),
            ),
            reverse=True,
        )
        tasks = self.db.list_tasks(workspace_id=workspace_id, limit=2000)
        tasks_sorted = sorted(
            tasks,
            key=lambda item: (
                str(item.get("created_at") or ""),
                int(item.get("step_seq") or 0),
                str(item.get("task_id") or ""),
            ),
            reverse=True,
        )
        verdict_tasks = [
            task for task in tasks_sorted if task.get("verdict") in ("PASS", "WARN", "BLOCK")
        ]
        recent_verdicts = verdict_tasks[:3]
        unresolved_warn_block = [
            task
            for task in tasks_sorted
            if task.get("review_state") == ReviewState.READY.value
            and task.get("verdict") in ("WARN", "BLOCK")
        ]

        # 1. original_goal
        goal_lines = ["工作区冷启动确定性兜底快照（尚无已保存的 fork_snapshots）。"]
        if memories_sorted:
            goal_lines.append(f"关联近期项目备忘录: {len(memories_sorted)} 条")
        if recent_verdicts:
            latest_task = recent_verdicts[0]
            task_intent = str(
                latest_task.get("intent") or latest_task.get("question") or latest_task.get("stage") or ""
            )
            goal_lines.append(
                f"最近任务意图（task {latest_task['task_id']}）: {task_intent}"
            )
        elif tasks_sorted:
            latest_task = tasks_sorted[0]
            task_intent = str(
                latest_task.get("intent") or latest_task.get("question") or latest_task.get("stage") or ""
            )
            goal_lines.append(f"最近任务意图（task {latest_task['task_id']}）: {task_intent}")
        if isinstance(handoff_goal, str) and handoff_goal.strip():
            goal_lines.append(f"交接目标: {handoff_goal.strip()}")
        original_goal = "\n".join(goal_lines)

        # 2. completed_work (recent 3 task verdicts across workspace)
        completed_lines: list[str] = []
        for task in recent_verdicts:
            verdict_doc = _parse_json_object(task.get("verdict_json"))
            summary = verdict_doc.get("summary_one_line")
            summary_text = summary.strip() if isinstance(summary, str) and summary.strip() else "（无摘要）"
            completed_lines.append(
                f"- [最近裁决 | task {task['task_id']} | step {task['step_seq']} | "
                f"{task.get('stage')} | {task.get('verdict')}] {summary_text}"
            )
        completed_work = (
            "\n".join(completed_lines) if completed_lines else "暂无已记录的任务裁决。"
        )

        # 3. key_decisions_and_rejected (recent active project_memory)
        decision_lines: list[str] = []
        for mem in memories_sorted[:30]:
            decision_lines.append(
                f"- [近期记忆 | {mem.get('category')}] {mem.get('title')}: {mem.get('content')}"
            )
        key_decisions = (
            "\n".join(decision_lines) if decision_lines else "暂无已记录的 project_memory。"
        )

        # 4. important_files from relevant task manifests
        files: set[str] = set()
        relevant_tasks: list[dict[str, Any]] = list(recent_verdicts)
        seen_task_ids = {str(task.get("task_id")) for task in relevant_tasks}
        for task in unresolved_warn_block:
            task_id = str(task.get("task_id"))
            if task_id not in seen_task_ids:
                relevant_tasks.append(task)
                seen_task_ids.add(task_id)
        for task in relevant_tasks:
            manifest = _parse_json_object(task.get("input_manifest_json"))
            entries = manifest.get("entries")
            if isinstance(entries, list):
                for item in entries:
                    if isinstance(item, Mapping):
                        path = item.get("path")
                        if isinstance(path, str) and path.strip():
                            files.add(redact_secrets(path.strip()))
        important_files = (
            "\n".join(f"- {path}" for path in sorted(files))
            if files
            else "暂无已记录的关键文件。"
        )

        # 5. open_issues (unresolved WARN/BLOCK verdicts)
        issue_lines: list[str] = []
        for task in unresolved_warn_block:
            verdict_doc = _parse_json_object(task.get("verdict_json"))
            issues = verdict_doc.get("issues")
            if isinstance(issues, list) and issues:
                for issue in issues:
                    if not isinstance(issue, Mapping):
                        continue
                    severity = issue.get("severity", "medium")
                    file_value = issue.get("file", "") or "（全局）"
                    line_value = issue.get("line")
                    location = (
                        f"{file_value}:{line_value}" if line_value is not None else str(file_value)
                    )
                    message = str(issue.get("message", "")).strip()
                    issue_lines.append(
                        f"- [{task.get('verdict')}/{severity}] {location} {message} "
                        f"(task {task.get('task_id')} | step {task.get('step_seq')})"
                    )
            else:
                summary = verdict_doc.get("summary_one_line", "")
                summary_text = (
                    summary.strip() if isinstance(summary, str) and summary.strip() else "（无摘要）"
                )
                issue_lines.append(
                    f"- [顾问 {task.get('verdict')} | task {task.get('task_id')} | "
                    f"step {task.get('step_seq')}] {summary_text}"
                )
        open_issues = "\n".join(issue_lines) if issue_lines else "暂无未决 WARN/BLOCK 问题。"

        # 6. prior_advice_and_resolution (recent 3 verdicts + unresolved WARN/BLOCK)
        advice_lines: list[str] = []
        for task in relevant_tasks:
            verdict_doc = _parse_json_object(task.get("verdict_json"))
            if not verdict_doc:
                continue
            advice = verdict_doc.get("advice_for_ag")
            summary = verdict_doc.get("summary_one_line")
            body = (
                advice.strip()
                if isinstance(advice, str) and advice.strip()
                else (summary.strip() if isinstance(summary, str) and summary.strip() else "")
            )
            if not body:
                continue
            advice_lines.append(
                f"- [task {task.get('task_id')} | step {task.get('step_seq')} | "
                f"{task.get('stage')} | {task.get('verdict')}] {body}"
            )
        prior_advice = (
            "\n".join(advice_lines) if advice_lines else "暂无历史顾问建议。"
        )

        payload = {
            "original_goal": _cap_text(redact_secrets(original_goal)),
            "completed_work": _cap_text(redact_secrets(completed_work)),
            "key_decisions_and_rejected": _cap_text(redact_secrets(key_decisions)),
            "important_files": _cap_text(redact_secrets(important_files)),
            "open_issues": _cap_text(redact_secrets(open_issues)),
            "prior_advice_and_resolution": _cap_text(redact_secrets(prior_advice)),
        }
        timestamps = [
            str(mem.get("updated_at") or mem.get("created_at") or "")
            for mem in memories_sorted
        ] + [str(task.get("created_at") or task.get("updated_at") or "") for task in tasks_sorted]
        created_at = max((ts for ts in timestamps if ts), default="1970-01-01T00:00:00.000Z")
        return payload, created_at

    def get_fork_snapshot(
        self,
        workspace_path: str | os.PathLike[str],
        source_ag_session_id: str | None = None,
        *,
        handoff_goal: str | None = None,
    ) -> dict[str, Any]:
        resolved, workspace_id = self._resolve_workspace(workspace_path)
        is_latest = source_ag_session_id is None or (
            isinstance(source_ag_session_id, str)
            and (
                not source_ag_session_id.strip()
                or source_ag_session_id.strip().lower() == "latest"
            )
        )
        if is_latest:
            sessions = self.db.list_sessions(workspace_id=workspace_id, include_archived=True)
            latest_row = self._find_latest_persisted_snapshot(
                workspace_id, sessions=sessions
            )
            if latest_row is not None:
                return self._enrich_snapshot(latest_row)
            fallback_payload, fallback_created_at = self._build_workspace_fallback_payload(
                workspace_id, sessions, handoff_goal
            )
            canonical = _canonical_json(fallback_payload)
            digest = hashlib.sha256(
                f"{workspace_id}|workspace-latest|{canonical}".encode("utf-8")
            ).hexdigest()[:16]
            fallback_id = f"fork_fb_{digest}"
            existing = self.db.get_fork_snapshot(fallback_id)
            if existing is not None:
                return self._enrich_snapshot(existing)
            source_id = "latest"
            for candidate in sessions:
                ag_id = candidate.get("ag_session_id")
                if isinstance(ag_id, str) and ag_id.strip():
                    source_id = ag_id
                    break
            row = {
                "snapshot_id": fallback_id,
                "workspace_id": workspace_id,
                "source_ag_session_id": source_id,
                "target_ag_session_id": None,
                "inherited_payload_json": canonical,
                "source_type": ForkSourceType.LOCAL_FALLBACK.value,
                "created_at": fallback_created_at,
            }
            return self._enrich_snapshot(row)

        if not isinstance(source_ag_session_id, str) or not source_ag_session_id.strip():
            raise ValueError("source_ag_session_id must be a non-empty string or latest")
        source_id = source_ag_session_id.strip()
        session = self.db.get_session_by_ag(source_id)
        if session is None:
            raise RecordNotFoundError(
                f"session not found for ag_session_id={source_id}"
            )
        if session["workspace_id"] != workspace_id:
            raise ForkError(
                f"session {source_id} does not belong to workspace {resolved}"
            )

        latest_curated = self.db.get_latest_fork_snapshot(
            workspace_id=workspace_id,
            source_ag_session_id=source_id,
            source_type=ForkSourceType.GEMINI_CURATED,
        )
        if latest_curated is not None:
            return self._enrich_snapshot(latest_curated)

        fallback_payload = self._build_fallback_payload(session, handoff_goal)
        canonical = _canonical_json(fallback_payload)
        digest = hashlib.sha256(
            f"{workspace_id}|{source_id}|{canonical}".encode("utf-8")
        ).hexdigest()[:16]
        fallback_id = f"fork_fb_{digest}"
        existing = self.db.get_fork_snapshot(fallback_id)
        if existing is not None:
            return self._enrich_snapshot(existing)
        try:
            row = self.db.save_fork_snapshot(
                snapshot_id=fallback_id,
                workspace_id=workspace_id,
                source_ag_session_id=source_id,
                inherited_payload_json=canonical,
                source_type=ForkSourceType.LOCAL_FALLBACK,
                target_ag_session_id=None,
            )
        except DuplicateRecordError:
            row = self.db.get_fork_snapshot(fallback_id)
            if row is None:
                raise
        return self._enrich_snapshot(row)

    def resolve_source_ag_session_id(
        self,
        workspace_path: str | os.PathLike[str],
        source_ag_session_id: str = "",
        *,
        target_ag_session_id: str = "",
        source_title: str = "",
    ) -> str:
        raw_src = str(source_ag_session_id or "").strip()
        title_q = str(source_title or "").strip()
        if raw_src and raw_src.lower() not in ("auto", "latest"):
            return raw_src
        root = (
            self.config.ensure_allowed_workspace(workspace_path)
            if self.config is not None
            else workspace_path
        )
        workspace_id = compute_workspace_id(root)
        candidates = [
            s
            for s in self.db.list_sessions(workspace_id=workspace_id, include_archived=False)
            if s.get("ag_session_id") and s.get("ag_session_id") != target_ag_session_id
        ]
        if title_q:
            q_lower = title_q.lower()
            exact = [s for s in candidates if str(s.get("title") or "").strip().lower() == q_lower]
            matched = exact or [
                s for s in candidates if q_lower in str(s.get("title") or "").strip().lower()
            ]
            if not matched:
                raise ForkError(f"no source session matching title {title_q!r} in workspace")
            bound = [s for s in matched if (s.get("gemini_chat_url") or "").strip()]
            chosen = bound[0] if bound else matched[0]
            return str(chosen["ag_session_id"])

        bound = [s for s in candidates if (s.get("gemini_chat_url") or "").strip()]
        if bound:
            return str(bound[0]["ag_session_id"])
        if candidates:
            return str(candidates[0]["ag_session_id"])
        raise ForkError("no previous session found in workspace for auto handover")

    def fork_session(
        self,
        workspace_path: str | os.PathLike[str],
        source_ag_session_id: str = "",
        target_ag_session_id: str = "",
        *,
        handoff_goal: str = "",
        migrate_chat: bool = False,
        inherit_collab_mode: bool = True,
        source_title: str = "",
    ) -> dict[str, Any]:
        resolved_source_ag = self.resolve_source_ag_session_id(
            workspace_path,
            source_ag_session_id,
            target_ag_session_id=target_ag_session_id,
            source_title=source_title,
        )
        if resolved_source_ag == target_ag_session_id:
            raise ForkError("source_ag_session_id and target_ag_session_id must differ")
        source = self.ensure_session(workspace_path, resolved_source_ag)
        target = self.ensure_session(
            workspace_path,
            target_ag_session_id,
            parent_ag_session_id=resolved_source_ag,
        )
        snapshot = self.get_fork_snapshot(
            workspace_path,
            resolved_source_ag,
            handoff_goal=handoff_goal,
        )
        source_chat_url = (source.get("gemini_chat_url") or "").strip() or None
        target_chat_url = (target.get("gemini_chat_url") or "").strip() or None
        chat_migrated = False
        migrated_chat_url: str | None = None
        updated_source = source
        target_updates: dict[str, Any] = {
            "parent_ag_session_id": resolved_source_ag,
            "fork_snapshot_id": snapshot["snapshot_id"],
        }

        if migrate_chat and source_chat_url:
            if target_chat_url and target_chat_url != source_chat_url:
                raise ForkError(
                    "target session is already bound to a different Gemini chat; cannot migrate_chat"
                )
            source_updates: dict[str, Any] = {
                "gemini_chat_url": None,
                "archived_at": source.get("archived_at") or utc_now_iso(),
            }
            if source.get("active_loop_id") and not target.get("active_loop_id"):
                source_updates["active_loop_id"] = None
                target_updates["active_loop_id"] = source["active_loop_id"]
            updated_source = self.db.update_session_fields(
                source["advisor_session_id"],
                expected_version=int(source["version"]),
                **source_updates,
            )
            target_updates["gemini_chat_url"] = source_chat_url
            if source.get("preferred_model") and not target.get("preferred_model"):
                target_updates["preferred_model"] = source["preferred_model"]
            if source.get("preferred_thinking") and not target.get("preferred_thinking"):
                target_updates["preferred_thinking"] = source["preferred_thinking"]
            chat_migrated = True
            migrated_chat_url = source_chat_url

        inherited_collab_mode: str | None = None
        if (
            inherit_collab_mode
            and source.get("collab_mode") == "deep"
            and (target.get("collab_mode") or "daily") == "daily"
        ):
            target_updates["collab_mode"] = "deep"
            inherited_collab_mode = "deep"

        updated_target = self.db.update_session_fields(
            target["advisor_session_id"],
            expected_version=int(target["version"]),
            **target_updates,
        )
        bound = self.db.bind_fork_snapshot_target(
            snapshot["snapshot_id"], target_ag_session_id
        )
        return {
            "fork_snapshot_id": bound["snapshot_id"],
            "snapshot": self._enrich_snapshot(bound),
            "source_session": updated_source,
            "target_session": updated_target,
            "chat_migrated": chat_migrated,
            "migrated_chat_url": migrated_chat_url,
            "inherited_collab_mode": inherited_collab_mode,
        }
