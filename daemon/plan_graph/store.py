"""R29 plan graph state store: atomic single-writer state + replayable history."""

from __future__ import annotations

import copy
import json
import os
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from daemon.plan_graph.validator import (
    detect_cycle_edges,
    normalize_nodes,
    normalize_patch_ops,
    sanitize_node,
    validate_patch,
)

CURRENT_SCHEMA_VERSION = 1
SCHEMA_VERSION = CURRENT_SCHEMA_VERSION

_PATH_LOCKS: dict[str, threading.RLock] = {}
_PATH_LOCKS_GUARD = threading.Lock()


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _lock_for(path: str) -> threading.RLock:
    key = os.path.normcase(os.path.abspath(path))
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PATH_LOCKS[key] = lock
        return lock


def default_plan_graph_root(root_dir: str | None = None) -> Path:
    raw = str(root_dir or os.environ.get("AG_PLAN_GRAPH_ROOT") or "").strip()
    if raw:
        expanded = os.path.expandvars(os.path.expanduser(raw))
        return Path(expanded)
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        return Path(local_app_data) / "AgAdvisor" / "plan_graphs"
    return Path.home() / ".ag-advisor" / "plan_graphs"


def default_state(loop_run_id: str) -> dict[str, Any]:
    return {
        "schema_version": CURRENT_SCHEMA_VERSION,
        "loop_run_id": str(loop_run_id or ""),
        "nodes": [],
        "meta": {},
        "updated_at": _utc_now(),
    }


def migrate_state(raw: Any, *, loop_run_id: str = "") -> dict[str, Any]:
    """Migrate legacy/partial state blobs to current schema_version without crashing."""

    base = default_state(loop_run_id)
    if raw is None:
        return base
    if isinstance(raw, (list, tuple)):
        raw = {"nodes": list(raw)}
    if not isinstance(raw, Mapping):
        return base
    out = copy.deepcopy(dict(raw))
    version = out.get("schema_version")
    try:
        version_int = int(version) if version is not None else 0
    except Exception:
        version_int = 0
    # Sequential migrations are trivial today; kept as explicit hook for future versions.
    if version_int < 1:
        nodes = out.get("nodes")
        if not isinstance(nodes, list):
            nodes = []
        # Legacy entries may use {id, ...} or {core:{...}} shapes.
        fixed: list[dict[str, Any]] = []
        for item in nodes:
            if not isinstance(item, Mapping):
                continue
            candidate = dict(item)
            if "node_id" not in candidate and "id" in candidate:
                candidate["node_id"] = candidate.pop("id")
            fixed.append(candidate)
        out["nodes"] = normalize_nodes(fixed)
        out["schema_version"] = 1
        version_int = 1
    else:
        out["nodes"] = normalize_nodes(out.get("nodes") or [])
    if version_int < CURRENT_SCHEMA_VERSION:
        out["schema_version"] = CURRENT_SCHEMA_VERSION
    if not isinstance(out.get("meta"), Mapping):
        out["meta"] = {}
    else:
        out["meta"] = copy.deepcopy(dict(out["meta"]))
    out["loop_run_id"] = str(out.get("loop_run_id") or loop_run_id or "")
    out["nodes"] = sorted(
        out.get("nodes") or [],
        key=lambda n: str((n or {}).get("node_id") or ""),
    )
    out.setdefault("updated_at", _utc_now())
    return out


def _extract_state_nodes(state: Mapping[str, Any]) -> list[dict[str, Any]]:
    return normalize_nodes(state.get("nodes") or [])


def _build_history_ops(accepted: Sequence[Mapping[str, Any]], old_nodes: Sequence[Mapping[str, Any]], new_nodes: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    old_by_id = {str(n.get("node_id")): n for n in old_nodes}
    new_by_id = {str(n.get("node_id")): n for n in new_nodes}
    ops: list[dict[str, Any]] = []
    for item in accepted:
        op = str(item.get("op") or "")
        nid = str(item.get("node_id") or "")
        if op == "delete":
            ops.append({"op": "delete", "node_id": nid})
        elif op == "create":
            node = new_by_id.get(nid)
            if node is not None:
                payload = {k: v for k, v in node.items() if k != "core"}
                ops.append({"op": "create", **payload})
        elif op == "update":
            node = new_by_id.get(nid) or old_by_id.get(nid)
            if node is not None:
                payload = {k: v for k, v in node.items() if k != "core"}
                ops.append({"op": "update", **payload})
    return ops


class PlanGraphStore:
    """Single-writer serialized store for one loop_run's plan graph."""

    def __init__(
        self,
        root_dir: str | os.PathLike[str] | None = None,
        loop_run_id: str | None = None,
        *,
        run_id: str | None = None,
        state_path: str | os.PathLike[str] | None = None,
        history_path: str | os.PathLike[str] | None = None,
    ) -> None:
        self.loop_run_id = str(loop_run_id or run_id or "").strip()
        if state_path is not None:
            self.state_path = Path(state_path)
            self.loop_dir = self.state_path.parent
            if not self.loop_run_id:
                self.loop_run_id = self.loop_dir.name
        else:
            root = Path(root_dir) if root_dir else default_plan_graph_root()
            self.loop_dir = root / (self.loop_run_id or "default")
            self.state_path = self.loop_dir / "plan_state.json"
        self.history_path = (
            Path(history_path) if history_path is not None else self.loop_dir / "plan_history.jsonl"
        )
        self._lock = _lock_for(str(self.state_path))
        self._last_seq: int | None = None

    # Aliases used by different call styles.
    @property
    def path(self) -> Path:
        return self.state_path

    def _ensure_dir(self) -> None:
        self.loop_dir.mkdir(parents=True, exist_ok=True)

    def load_state(self) -> dict[str, Any]:
        with self._lock:
            raw: Any = None
            if self.state_path.exists():
                try:
                    raw = json.loads(self.state_path.read_text(encoding="utf-8"))
                except Exception:
                    # Corrupt state file: fail-open with backup so main flow never breaks.
                    try:
                        backup = self.state_path.with_suffix(self.state_path.suffix + ".corrupt")
                        if not backup.exists():
                            backup.write_bytes(self.state_path.read_bytes())
                    except Exception:
                        pass
                    raw = None
            return migrate_state(raw, loop_run_id=self.loop_run_id)

    def load(self) -> dict[str, Any]:
        return self.load_state()

    def save_state(self, state: Mapping[str, Any]) -> dict[str, Any]:
        """Atomic write via tempfile in same directory + os.replace."""

        with self._lock:
            self._ensure_dir()
            normalized = migrate_state(state, loop_run_id=self.loop_run_id)
            normalized["updated_at"] = _utc_now()
            payload = json.dumps(normalized, ensure_ascii=False, sort_keys=True, indent=2)
            tmp_path = ""
            try:
                fd, tmp_path = tempfile.mkstemp(
                    prefix="plan_state.", suffix=".tmp", dir=str(self.loop_dir)
                )
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                    fh.write(payload)
                    fh.flush()
                    try:
                        os.fsync(fh.fileno())
                    except OSError:
                        pass
                os.replace(tmp_path, self.state_path)
                tmp_path = ""
            finally:
                if tmp_path:
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass
            return normalized

    def save(self, state: Mapping[str, Any]) -> dict[str, Any]:
        return self.save_state(state)

    # ------------------------------------------------------------------
    # History
    # ------------------------------------------------------------------
    def read_history(self, limit: int | None = None) -> list[dict[str, Any]]:
        with self._lock:
            entries: list[dict[str, Any]] = []
            if not self.history_path.exists():
                return entries
            try:
                with open(self.history_path, "r", encoding="utf-8") as fh:
                    for line in fh:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            obj = json.loads(line)
                        except Exception:
                            continue
                        if isinstance(obj, Mapping):
                            entries.append(dict(obj))
            except OSError:
                return []
            if limit is not None and limit >= 0:
                entries = entries[-int(limit):] if int(limit) > 0 else []
            return entries

    def _append_history(
        self,
        *,
        actor: str,
        stage: str,
        delta: Mapping[str, Any],
        reason: str,
        ts: str | None = None,
    ) -> dict[str, Any]:
        self._ensure_dir()
        entries = self.read_history()
        last_seq = 0
        if entries:
            try:
                last_seq = max(int(e.get("seq") or 0) for e in entries)
            except Exception:
                last_seq = len(entries)
        seq = max(last_seq, self._last_seq or 0) + 1
        entry = {
            "seq": seq,
            "ts": ts or _utc_now(),
            "actor": str(actor or "ai"),
            "stage": str(stage or ""),
            "delta": copy.deepcopy(dict(delta)),
            "reason": str(reason or "")[:1000],
        }
        line = json.dumps(entry, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
        with open(self.history_path, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(line)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        self._last_seq = seq
        return entry

    # ------------------------------------------------------------------
    # Patch / merge
    # ------------------------------------------------------------------
    def apply_patch(
        self,
        patch: Any,
        *,
        actor: str = "ai",
        stage: str = "",
        reason: str = "",
        allow_partial: bool = True,
        ts: str | None = None,
    ) -> dict[str, Any]:
        """Validate patch, merge by node_id, persist atomically, append history."""

        with self._lock:
            state = self.load_state()
            old_nodes = _extract_state_nodes(state)
            validation = validate_patch(state, patch)
            accepted = list(validation.get("accepted") or [])
            rejected = list(validation.get("rejected") or [])
            if not accepted:
                return {
                    "ok": bool(validation.get("ok")) and not rejected and normalize_patch_ops(patch) == [],
                    "applied": [],
                    "accepted": [],
                    "rejected": rejected,
                    "warnings": list(validation.get("warnings") or []),
                    "suggestions": dict(validation.get("suggestions") or {}),
                    "errors": list(validation.get("errors") or []),
                    "cycle_edges": validation.get("cycle_edges") or [],
                    "state": state,
                    "history_seq": self._history_last_seq(),
                    "nodes": old_nodes,
                }
            new_nodes = list(validation.get("nodes") or [])
            new_state = copy.deepcopy(state)
            new_state["schema_version"] = CURRENT_SCHEMA_VERSION
            new_state["nodes"] = new_nodes
            new_state.setdefault("meta", {})
            saved = self.save_state(new_state)
            history_ops = _build_history_ops(accepted, old_nodes, new_nodes)
            entry = self._append_history(
                actor=actor,
                stage=stage,
                delta={"ops": history_ops},
                reason=reason,
                ts=ts,
            )
            return {
                "ok": bool(validation.get("ok")),
                "applied": accepted,
                "accepted": accepted,
                "rejected": rejected,
                "warnings": list(validation.get("warnings") or []),
                "suggestions": dict(validation.get("suggestions") or {}),
                "errors": list(validation.get("errors") or []),
                "cycle_edges": validation.get("cycle_edges") or [],
                "state": saved,
                "nodes": new_nodes,
                "history_seq": entry["seq"],
                "history_entry": entry,
            }

    def patch(self, patch: Any, **kwargs: Any) -> dict[str, Any]:
        return self.apply_patch(patch, **kwargs)

    def update(self, patch: Any, **kwargs: Any) -> dict[str, Any]:
        return self.apply_patch(patch, **kwargs)

    def seed_nodes(
        self,
        nodes: Sequence[Mapping[str, Any]],
        *,
        actor: str = "seed",
        stage: str = "seed",
        reason: str = "seed nodes",
        replace: bool = False,
        preserve_method: bool = True,
    ) -> dict[str, Any]:
        """Deterministically seed/upsert nodes, preserving AI-filled methods by default."""

        with self._lock:
            state = self.load_state()
            existing_map = {str(n.get("node_id")): n for n in _extract_state_nodes(state)}
            ops: list[dict[str, Any]] = []
            for raw in nodes or []:
                if not isinstance(raw, Mapping):
                    continue
                nid = str(raw.get("node_id") or raw.get("id") or "").strip()
                if not nid:
                    continue
                item = dict(raw)
                item.pop("id", None)
                item["node_id"] = nid
                item.pop("op", None)
                if nid in existing_map and not replace:
                    old = existing_map[nid]
                    old_method = str(old.get("method") or "").strip()
                    new_method = str(item.get("method") or "").strip()
                    if preserve_method and old_method:
                        item["method"] = old_method
                    # Preserve existing detail if incoming has none and method not overflowing.
                    old_meta = old.get("meta") if isinstance(old.get("meta"), Mapping) else {}
                    new_meta = item.get("meta") if isinstance(item.get("meta"), Mapping) else {}
                    merged_meta = dict(old_meta)
                    merged_meta.update({str(k): v for k, v in new_meta.items() if v is not None})
                    if old_method and len(old_method) <= 80 and merged_meta.get("detail") and not new_method:
                        item["method"] = old_method
                    item["meta"] = merged_meta
                    # Keep non-empty title/group if incoming blank.
                    if not item.get("title"):
                        item["title"] = old.get("title") or nid
                    if not item.get("group"):
                        item["group"] = old.get("group") or "general"
                    item["op"] = "update"
                else:
                    item["op"] = "create"
                ops.append(item)
            if replace and state.get("nodes"):
                # Delete existing nodes not in new seed so deterministic regeneration matches.
                incoming_ids = {str(raw.get("node_id") or raw.get("id") or "") for raw in nodes or [] if isinstance(raw, Mapping)}
                for old_id in sorted(existing_map):
                    if old_id not in incoming_ids:
                        ops.insert(0, {"op": "delete", "node_id": old_id})
            # If replace, existing IDs should be updated (not create-rejected), handled above only if nid in existing_map.
            if replace:
                # Force create/update correctly after potential deletes: updates still work because validation starts from existing;
                # delete ops only target IDs not in incoming.
                pass
            if not ops:
                return {
                    "ok": True,
                    "applied": [],
                    "rejected": [],
                    "state": state,
                    "history_seq": self._history_last_seq(),
                    "seeded": 0,
                }
            result = self.apply_patch(
                {"ops": ops}, actor=actor, stage=stage, reason=reason
            )
            result["seeded"] = len(result.get("applied") or [])
            return result

    def clear(self, *, actor: str = "system", reason: str = "clear") -> dict[str, Any]:
        state = self.load_state()
        ops = [{"op": "delete", "node_id": str(n.get("node_id"))} for n in state.get("nodes") or []]
        if not ops:
            return {"ok": True, "applied": [], "state": state}
        return self.apply_patch({"ops": ops}, actor=actor, reason=reason)

    def reset_replay(self, entries: Sequence[Mapping[str, Any]] | None = None) -> dict[str, Any]:
        """Rebuild state purely from history entries and persist it."""

        rebuilt = replay_history(
            entries if entries is not None else self.read_history(),
            loop_run_id=self.loop_run_id,
        )
        return self.save_state(rebuilt)

    def _history_last_seq(self) -> int:
        entries = self.read_history()
        if not entries:
            return 0
        try:
            return max(int(e.get("seq") or 0) for e in entries)
        except Exception:
            return len(entries)

    # Convenience proxies
    def replay_history(self, entries: Sequence[Mapping[str, Any]] | None = None) -> dict[str, Any]:
        return replay_history(
            entries if entries is not None else self.read_history(),
            loop_run_id=self.loop_run_id,
        )

    def detect_cycles(self) -> list[list[str]]:
        state = self.load_state()
        return [[u, v] for u, v in detect_cycle_edges(state.get("nodes") or [])]


def _apply_history_entry(nodes_by_id: dict[str, dict[str, Any]], entry: Mapping[str, Any]) -> None:
    delta = entry.get("delta") if isinstance(entry.get("delta"), Mapping) else {}
    ops = delta.get("ops") if isinstance(delta, Mapping) else None
    if not isinstance(ops, list):
        # Legacy formats: allow entry itself to be a patch.
        ops = normalize_patch_ops(delta if delta else entry)
    for raw_op in ops:
        if not isinstance(raw_op, Mapping):
            continue
        op = str(raw_op.get("op") or "update").strip().lower()
        nid = str(raw_op.get("node_id") or raw_op.get("id") or "").strip()
        if not nid:
            continue
        if op in ("delete", "remove", "rm"):
            nodes_by_id.pop(nid, None)
            continue
        # Strip history control keys so they never leak into open meta fields.
        clean_op = {k: v for k, v in raw_op.items() if k not in ("op", "id")}
        if nid in nodes_by_id and op in ("update", "modify", "set", "patch"):
            merged = sanitize_node(clean_op, existing=nodes_by_id[nid])
        else:
            # Replay is rebuild-only; treat any non-delete entry for a missing ID as create.
            if nid in nodes_by_id and op == "create":
                merged = sanitize_node(clean_op, existing=nodes_by_id[nid])
            else:
                probe = dict(clean_op)
                probe["node_id"] = nid
                merged = sanitize_node(probe)
        merged.pop("_sanitize_warnings", None)
        merged["node_id"] = nid
        merged["core"]["node_id"] = nid
        nodes_by_id[nid] = merged


def replay_history(
    entries: Sequence[Mapping[str, Any]],
    *,
    loop_run_id: str = "",
) -> dict[str, Any]:
    """Deterministically rebuild plan state from append-only history entries."""

    nodes_by_id: dict[str, dict[str, Any]] = {}
    last_seq = 0
    last_ts = None
    for entry in entries or []:
        if not isinstance(entry, Mapping):
            continue
        try:
            last_seq = max(last_seq, int(entry.get("seq") or 0))
        except Exception:
            pass
        last_ts = entry.get("ts") or last_ts
        try:
            _apply_history_entry(nodes_by_id, entry)
        except Exception:
            continue
    state = default_state(loop_run_id)
    state["nodes"] = sorted(nodes_by_id.values(), key=lambda n: str(n.get("node_id") or ""))
    if last_ts:
        state["updated_at"] = str(last_ts)
    state["meta"] = {"replayed": True, "history_seq": last_seq, "node_count": len(state["nodes"])}
    return state


# Module-level helpers for function-style callers/tests.
def load_state(path_or_loop: str | os.PathLike[str] | None = None, *, root_dir: str | None = None) -> dict[str, Any]:
    if path_or_loop is not None and str(path_or_loop).endswith(".json"):
        return PlanGraphStore(state_path=path_or_loop).load_state()
    return PlanGraphStore(root_dir=root_dir, loop_run_id=str(path_or_loop or "")).load_state()


def save_state(state: Mapping[str, Any], path_or_loop: str | os.PathLike[str] | None = None, *, root_dir: str | None = None) -> dict[str, Any]:
    if path_or_loop is not None and str(path_or_loop).endswith(".json"):
        return PlanGraphStore(state_path=path_or_loop).save_state(state)
    return PlanGraphStore(root_dir=root_dir, loop_run_id=str(path_or_loop or state.get("loop_run_id") or "")).save_state(state)


def apply_patch(
    loop_run_id: str,
    patch: Any,
    *,
    root_dir: str | None = None,
    actor: str = "ai",
    stage: str = "",
    reason: str = "",
) -> dict[str, Any]:
    return PlanGraphStore(root_dir=root_dir, loop_run_id=loop_run_id).apply_patch(
        patch, actor=actor, stage=stage, reason=reason
    )


__all__ = [
    "CURRENT_SCHEMA_VERSION",
    "SCHEMA_VERSION",
    "PlanGraphStore",
    "default_plan_graph_root",
    "default_state",
    "migrate_state",
    "replay_history",
    "load_state",
    "save_state",
    "apply_patch",
]
