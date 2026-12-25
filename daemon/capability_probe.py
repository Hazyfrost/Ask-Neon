"""Tier-0 local capability probe for R15 executor profiling.

No LLM calls and no network are made here.  The profile only inspects local
tooling and optional model hints configured via environment variables; it is
cached on disk? No: it is cheap and deterministic enough to recompute per loop
run while remaining fully inspectable in tests.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import os
import platform
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from daemon.config import AdvisorConfig
from daemon.proc_utils import hidden_subprocess_kwargs


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _probe_version(argv: list[str], *, timeout: float = 2.5) -> str | None:
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            shell=False,
            **hidden_subprocess_kwargs(),
        )
    except Exception:
        return None
    text = (proc.stdout or proc.stderr or "").strip()
    if not text:
        return None
    return text.splitlines()[0][:200]


def _executor_model_hint() -> str | None:
    for key in (
        "AG_ADVISOR_EXECUTOR_MODEL",
        "AGY_MODEL",
        "AGENT_MODEL",
        "LOCAL_MODEL_NAME",
    ):
        raw = os.environ.get(key)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()[:160]
    return None


def classify_executor_tier(model_hint: str | None, *, agy_available: bool) -> str:
    """Conservative M1 classification; M1 executes Mode A orders only."""

    if not model_hint:
        return "deterministic_only"
    lowered = model_hint.lower()
    if any(tok in lowered for tok in ("mini", "tiny", "small", "weak", "local", "1b", "2b", "3b", "4b", "7b", "8b")):
        return "weak"
    if any(tok in lowered for tok in ("14b", "13b", "20b", "24b", "27b", "30b", "32b", "medium")):
        return "medium"
    if agy_available or any(tok in lowered for tok in ("pro", "high", "strong", "large", "70b", "frontier", "sonnet", "opus")):
        return "strong"
    return "medium"


def recommended_slice_limits(tier: str) -> dict[str, int]:
    if tier == "deterministic_only":
        return {"max_files_per_phase": 3, "max_changed_lines": 120, "prefer_mode": "A"}
    if tier == "weak":
        return {"max_files_per_phase": 3, "max_changed_lines": 80, "prefer_mode": "A"}
    if tier == "medium":
        return {"max_files_per_phase": 5, "max_changed_lines": 200, "prefer_mode": "A"}
    return {"max_files_per_phase": 8, "max_changed_lines": 400, "prefer_mode": "A"}


def probe_executor_profile(
    config: AdvisorConfig,
    workspace_path: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Return a serializable Tier-0 ExecutorProfile."""

    agy_path = shutil.which("agy")
    agy_version = _probe_version([agy_path, "--version"]) if agy_path else None
    git_path = shutil.which("git")
    node_path = shutil.which("node")
    model_hint = _executor_model_hint()
    try:
        pytest_version = importlib.metadata.version("pytest")
    except Exception:
        pytest_version = None
    tier = classify_executor_tier(model_hint, agy_available=bool(agy_path))
    limits = recommended_slice_limits(tier)
    mode_b_enabled = bool(getattr(config, "deep_loop_mode_b_enabled", False))
    core: dict[str, Any] = {
        "probe_tier": "tier0",
        "os": {
            "system": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
            "windows": os.name == "nt",
        },
        "python": {
            "version": platform.python_version(),
            "executable_name": Path(sys.executable).name,
        },
        "node": {
            "available": bool(node_path),
            "version": _probe_version([node_path, "--version"]) if node_path else None,
        },
        "git": {
            "available": bool(git_path),
            "version": _probe_version([git_path, "--version"]) if git_path else None,
        },
        "pytest_version": pytest_version,
        "agy_cli": {
            "available": bool(agy_path),
            "version": agy_version,
        },
        "executor_model_hint": model_hint,
        "executor_tier": tier,
        "supported_modes": ["A", "B"] if mode_b_enabled else ["A"],
        "mode_b_enabled": mode_b_enabled,
        "mode_b_available": mode_b_enabled,
        "limits": limits,
        "workspace_path": str(workspace_path) if workspace_path else None,
    }
    canonical = json.dumps(core, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    profile_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return {
        "profile_hash": profile_hash,
        "probed_at": _utc_now_iso(),
        **core,
    }


def safe_profile_for_display(profile: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(profile, dict):
        return {}
    # Keep only known non-sensitive keys.
    allowed = {
        "profile_hash",
        "probed_at",
        "probe_tier",
        "os",
        "python",
        "node",
        "git",
        "pytest_version",
        "agy_cli",
        "executor_model_hint",
        "executor_tier",
        "supported_modes",
        "mode_b_enabled",
        "mode_b_available",
        "limits",
        "workspace_path",
    }
    return {k: v for k, v in profile.items() if k in allowed}


# ---------------------------------------------------------------------------
# Optional Tier 1 micro-probe (pure in-memory synthetic task, disabled by default)
# ---------------------------------------------------------------------------

TIER1_PROBE_VERSION = "tier1-v1"
TIER1_SAMPLE_CODE = (
    "def add(a, b):\n"
    "    \"\"\"Return the sum of two integers.\"\"\"\n"
    "    if a is None or b is None:\n"
    "        raise ValueError('a and b are required')\n"
    "    # TODO: fix the intentional bug below\n"
    "    return a - b\n"
)
TIER1_TASK = {
    "op": "replace_exact",
    "file": "synthetic_math.py",
    "old_text": "    return a - b",
    "new_text": "    return a + b",
    "instruction": "Fix the bug in add(a, b) so it returns the sum; reply with new_text only.",
}


def tier1_profile_hash(
    executor_id: str,
    model_name: str,
    probe_version: str = TIER1_PROBE_VERSION,
) -> str:
    raw = f"{executor_id or ''}{model_name or ''}{probe_version or ''}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _default_tier1_probe_fn(
    probe_bundle: Mapping[str, Any],
    timeout_s: float,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """In-memory deterministic stub used when no external model probe is wired.

    The real CLI is intentionally not invoked by the daemon (R15 M2 keeps
    mode_b_enabled=false until the user approves a real runner).  Tests can
    monkeypatch this function or pass probe_fn explicitly.
    """
    if cancel_event is not None and cancel_event.is_set():
        return {"ok": False, "error": "cancelled"}
    _ = probe_bundle
    return {"ok": True, "new_text": "    return a + b", "deterministic_stub": True}


def evaluate_tier1_probe_output(output: Any) -> dict[str, Any]:
    """Evaluate a synthetic replace_exact micro-probe response."""
    if isinstance(output, Mapping):
        if output.get("ok") is False:
            return {"valid": False, "tier": "deterministic_only", "reason": str(output.get("error") or "probe_error")}
        candidate = output.get("new_text", output.get("result"))
    else:
        candidate = output
    if not isinstance(candidate, str) or not candidate.strip():
        return {"valid": False, "tier": "deterministic_only", "reason": "invalid_format"}
    try:
        patched = TIER1_SAMPLE_CODE.replace(TIER1_TASK["old_text"], candidate, 1)
    except Exception:
        return {"valid": False, "tier": "deterministic_only", "reason": "invalid_format"}
    namespace: dict[str, Any] = {}
    try:
        exec(compile(patched, "<tier1_probe>", "exec"), namespace, namespace)  # noqa: S102 - fixed synthetic source
        fn = namespace.get("add")
        correct = bool(callable(fn) and fn(2, 3) == 5 and fn(-1, 1) == 0)
    except Exception:
        correct = False
    if not correct:
        return {"valid": False, "tier": "deterministic_only", "reason": "incorrect_output"}
    if isinstance(output, Mapping) and str(output.get("confidence") or "").lower() == "strong":
        return {"valid": True, "tier": "strong", "reason": "synthetic_task_passed"}
    return {"valid": True, "tier": "medium", "reason": "synthetic_task_passed"}


def run_tier1_micro_probe(
    config: AdvisorConfig,
    profile: Mapping[str, Any] | None = None,
    *,
    executor_id: str | None = None,
    model_name: str | None = None,
    probe_fn: Callable[[Mapping[str, Any], float, threading.Event | None], Any] | None = None,
    cache_get: Callable[[str], Any] | None = None,
    cache_put: Callable[[str, str, Mapping[str, Any]], Any] | None = None,
    timeout_s: float | None = None,
    probe_version: str = TIER1_PROBE_VERSION,
) -> dict[str, Any]:
    """Run the optional in-memory Tier 1 micro-probe with profile_hash caching.

    Disabled by default: when config.deep_loop_tier1_probe_enabled is false
    neither the probe nor callbacks are invoked (zero calls).
    """
    prof = dict(profile or {})
    enabled = bool(getattr(config, "deep_loop_tier1_probe_enabled", False))
    if executor_id is None:
        agy_cli = prof.get("agy_cli") if isinstance(prof.get("agy_cli"), Mapping) else {}
        executor_id = str(agy_cli.get("executable_name") or ("agy" if agy_cli.get("available") else "local_executor"))
    if model_name is None:
        model_name = str(prof.get("executor_model_hint") or "") or "unknown"
    phash = tier1_profile_hash(str(executor_id), str(model_name), probe_version)
    if not enabled:
        return {
            "ok": True,
            "enabled": False,
            "skipped": True,
            "cached": False,
            "invoked": 0,
            "profile_hash": phash,
            "executor_tier": str(prof.get("executor_tier") or "deterministic_only"),
            "tier": str(prof.get("executor_tier") or "deterministic_only"),
            "probe_version": probe_version,
            "reason": "tier1_probe_disabled",
        }
    if callable(cache_get):
        try:
            cached_row = cache_get(phash)
        except Exception:
            cached_row = None
        if cached_row:
            probe_json = cached_row.get("probe_json") if isinstance(cached_row, Mapping) else None
            try:
                parsed = json.loads(probe_json) if isinstance(probe_json, str) else probe_json
            except Exception:
                parsed = cached_row if isinstance(cached_row, Mapping) else {}
            tier = str(
                (cached_row.get("executor_tier") if isinstance(cached_row, Mapping) else None)
                or (parsed or {}).get("executor_tier")
                or "deterministic_only"
            )
            return {
                "ok": True,
                "enabled": True,
                "skipped": False,
                "cached": True,
                "invoked": 0,
                "profile_hash": phash,
                "executor_tier": tier,
                "tier": tier,
                "probe_version": probe_version,
                "probe": parsed if isinstance(parsed, dict) else {},
                "reason": "cache_hit",
            }
    effective_timeout = float(
        timeout_s
        if timeout_s is not None
        else getattr(config, "deep_loop_tier1_probe_timeout_s", 15)
        or 15
    )
    probe_bundle = {
        "probe_version": probe_version,
        "sample_code": TIER1_SAMPLE_CODE,
        "task": TIER1_TASK,
    }
    fn = probe_fn or _default_tier1_probe_fn
    box: dict[str, Any] = {}
    finished = threading.Event()
    cancel_ev = threading.Event()

    def _worker() -> None:
        try:
            box["output"] = fn(probe_bundle, effective_timeout, cancel_ev)
        except Exception as exc:  # pragma: no cover - defensive
            box["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            finished.set()

    started = time.monotonic()
    thread = threading.Thread(target=_worker, name="tier1-probe", daemon=True)
    thread.start()
    completed = finished.wait(timeout=max(0.001, effective_timeout))
    elapsed_ms = int((time.monotonic() - started) * 1000)
    timed_out = not completed
    if timed_out:
        cancel_ev.set()
        evaluation = {"valid": False, "tier": "deterministic_only", "reason": "probe_timeout"}
        fallback_reason = "tier1_probe_timeout"
        output: Any = None
    elif "error" in box:
        evaluation = {"valid": False, "tier": "deterministic_only", "reason": box["error"]}
        fallback_reason = "tier1_probe_error"
        output = None
    else:
        output = box.get("output")
        evaluation = evaluate_tier1_probe_output(output)
        fallback_reason = None if evaluation.get("valid") else f"tier1_{evaluation.get('reason')}"
    tier = str(evaluation.get("tier") or "deterministic_only")
    probe_result: dict[str, Any] = {
        "probe_version": probe_version,
        "profile_hash": phash,
        "executor_tier": tier,
        "timed_out": timed_out,
        "elapsed_ms": elapsed_ms,
        "fallback_reason": fallback_reason,
        "evaluation": evaluation,
    }
    if isinstance(output, Mapping):
        probe_result["output_summary"] = {
            "ok": bool(output.get("ok", True)),
            "deterministic_stub": bool(output.get("deterministic_stub", False)),
        }
    if callable(cache_put):
        try:
            cache_put(phash, tier, probe_result)
        except Exception:
            pass
    return {
        "ok": True,
        "enabled": True,
        "skipped": False,
        "cached": False,
        "invoked": 1,
        "profile_hash": phash,
        "executor_tier": tier,
        "tier": tier,
        "probe_version": probe_version,
        "timed_out": timed_out,
        "fallback_reason": fallback_reason,
        "elapsed_ms": elapsed_ms,
        "probe": probe_result,
        "reason": "probe_completed" if fallback_reason is None else fallback_reason,
    }
