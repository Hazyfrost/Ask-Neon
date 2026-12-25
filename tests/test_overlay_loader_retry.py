from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
LOADER = PROJECT_ROOT / "daemon" / "static" / "overlay" / "loader.js"


def test_overlay_loader_has_bounded_retry_constants() -> None:
    source = LOADER.read_text(encoding="utf-8")
    assert "var MAX_LOAD_ATTEMPTS = 5;" in source
    assert "if (attempt >= MAX_LOAD_ATTEMPTS)" in source
    assert "__AG_ADVISOR_OVERLAY_LOAD_FAILED__" in source


@pytest.mark.skipif(shutil.which("node") is None, reason="node runtime required")
def test_overlay_loader_stops_after_five_failed_attempts() -> None:
    harness = r"""
const fs = require('fs');
const vm = require('vm');
const loaderPath = process.argv[1];
const code = fs.readFileSync(loaderPath, 'utf8');
const timers = [];
const scripts = [];
let now = 1_700_000_000_000;
const windowObj = { location: { href: 'file:///app/index.html' } };
const documentObj = {
  currentScript: { src: 'http://127.0.0.1:28799/overlay/loader.js?v=1' },
  readyState: 'complete',
  documentElement: {},
  head: { appendChild(node) { scripts.push(node); } },
  createElement() {
    return { id: '', src: '', async: false, dataset: {}, remove() {} };
  },
};
const sandbox = {
  window: windowObj,
  document: documentObj,
  URL,
  Date: { now: () => now },
  setTimeout(fn, ms) { timers.push({ fn, ms }); return timers.length; },
};
vm.createContext(sandbox);
vm.runInContext(code, sandbox);
let guard = 0;
while (timers.length > 0) {
  if (guard++ > 30) throw new Error('retry loop did not terminate');
  const timer = timers.shift();
  const before = scripts.length;
  timer.fn();
  if (scripts.length > before) {
    const script = scripts[scripts.length - 1];
    if (typeof script.onerror === 'function') script.onerror();
  }
}
console.log(JSON.stringify({
  attempts: scripts.length,
  failed: windowObj.__AG_ADVISOR_OVERLAY_LOAD_FAILED__ === true,
  remainingTimers: timers.length,
}));
"""
    proc = subprocess.run(
        ["node", "-e", harness, str(LOADER)],
        capture_output=True,
        text=True,
        timeout=10,
        cwd=str(PROJECT_ROOT),
    )
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout.strip())
    assert result == {"attempts": 5, "failed": True, "remainingTimers": 0}
