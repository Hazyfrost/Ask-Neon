from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BG = ROOT / "browser_bridge" / "background.js"


def _src() -> str:
    return BG.read_text(encoding="utf-8")


def test_send_to_content_bounds_tab_messaging_and_injection():
    src = _src()
    assert "function withTimeout(promise, timeoutMs, label)" in src
    assert "Promise.race([Promise.resolve(promise), guard])" in src
    send_start = src.index("async function sendToContent(tabId, message, options)")
    send_end = src.index("async function setContentSession(", send_start)
    send_block = src[send_start:send_end]
    # Every content-script roundtrip must be race-guarded so a frozen/loading
    # tab cannot wedge pwaOpChain forever.
    assert "withTimeout(\n        chrome.tabs.sendMessage(tabId, message)" in send_block
    assert "withTimeout(\n            chrome.scripting.executeScript(" in send_block
    assert "content_message" in send_block
    assert "content_inject" in send_block
    assert "attemptTimeoutMs" in send_block and "totalTimeoutMs" in send_block
    assert "isPromptSend" in send_block
    assert "const deadline = Date.now() + Math.max(1, totalTimeoutMs);" in send_block
    # Bounded overall deadline, not only per-attempt timeout.
    assert "if (Date.now() >= deadline) break;" in send_block


def test_enqueue_pwa_op_has_hard_timeout_and_session_setup_is_short_bounded():
    src = _src()
    start = src.index("function enqueuePwaOp(taskFn, timeoutMs)")
    end = src.index("// ---------------------------------------------------------------------------\n// WebSocket connection", start)
    block = src[start:end]
    assert "withTimeout(pwaOpChain.then(taskFn, taskFn), guardMs, \"pwa_op\")" in block
    assert "PWA_OP_TIMEOUT" in block
    assert "pwaOpChain = next.catch(() => {});" in block

    set_start = src.index("async function setContentSession(")
    set_end = src.index("async function handleDispatch(", set_start)
    set_block = src[set_start:set_end]
    assert "attemptTimeoutMs: 1500" in set_block
    assert "totalTimeoutMs: 4000" in set_block
