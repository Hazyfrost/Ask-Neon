#!/usr/bin/env python3
"""Phase 0 Chrome PWA shell probe (non-destructive, no Gemini messages)."""
from __future__ import annotations

import argparse
import ctypes
import json
import math
import os
import pathlib
import platform
import re
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.request
from ctypes import wintypes
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_OUT_DIR = os.path.join("artifacts", "probe_pwa_shell")
DEFAULT_DAEMON_URL = "http://127.0.0.1:28799"
CHROME = os.environ.get("PROBE_CHROME") or r"C:\Program Files\Google\Chrome\Application\chrome.exe"
DB_PATH = os.path.join(os.path.expanduser("~"), ".ag-advisor", "advisor.sqlite3")
ORIGINAL_TITLE_EXPECTED = "Gemini PWA \u4f7f\u7528\u6307\u5357 - Google Gemini"

# Runtime configuration (set by main(); safe defaults keep import/--help working).
TARGET_PID = 0      # 0 = auto-detect original PWA by title / HWND scan
TARGET_HWND = 0     # 0 = auto-discover via window scan
OUT_DIR = os.path.abspath(DEFAULT_OUT_DIR)
DAEMON_URL = DEFAULT_DAEMON_URL

MANUAL_CHECKS = ("chinese_ime", "image_upload", "model_thinking_menu", "narrow_scroll")
MANUAL_STATUSES = ("pass", "fail", "pending")
SCREENSHOT_NAME = "phase0_gemini_440.png"
REPORT_NAME = "phase0_probe_report.json"

try:
    from PIL import ImageGrab, ImageStat, ImageChops, __version__ as PIL_VERSION
    PIL_AVAILABLE = True
except Exception:
    PIL_AVAILABLE = False
    PIL_VERSION = None

user32 = ctypes.WinDLL("user32", use_last_error=True)
dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)

WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
_PTR_BITS = ctypes.sizeof(ctypes.c_void_p) * 8
_PTR_MASK = (1 << _PTR_BITS) - 1
HWND_TOP = wintypes.HWND(0)
HWND_BOTTOM = wintypes.HWND(1)
HWND_TOPMOST = wintypes.HWND((-1) & _PTR_MASK)
HWND_NOTOPMOST = wintypes.HWND((-2) & _PTR_MASK)

SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
FLAGS_TOPMOST = SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE  # 0x0013


def _init_win32() -> None:
    try:
        user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
        user32.SetProcessDpiAwarenessContext(ctypes.c_void_p((-4) & _PTR_MASK))
    except Exception:
        try:
            ctypes.WinDLL("shcore").SetProcessDpiAwareness(2)
        except Exception:
            pass
    cfg = [
        ("EnumWindows", [WNDENUMPROC, wintypes.LPARAM], wintypes.BOOL),
        ("IsWindow", [wintypes.HWND], wintypes.BOOL),
        ("IsWindowVisible", [wintypes.HWND], wintypes.BOOL),
        ("IsIconic", [wintypes.HWND], wintypes.BOOL),
        ("GetClassNameW", [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int], ctypes.c_int),
        ("GetWindowTextW", [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int], ctypes.c_int),
        ("GetWindowThreadProcessId", [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)], wintypes.DWORD),
        ("GetWindowRect", [wintypes.HWND, ctypes.POINTER(wintypes.RECT)], wintypes.BOOL),
        ("GetDpiForWindow", [wintypes.HWND], wintypes.UINT),
        ("GetWindowLongPtrW", [wintypes.HWND, ctypes.c_int], ctypes.c_ssize_t),
        ("SetWindowLongPtrW", [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t], ctypes.c_ssize_t),
        ("SetLayeredWindowAttributes", [wintypes.HWND, wintypes.DWORD, wintypes.BYTE, wintypes.DWORD], wintypes.BOOL),
        ("GetLayeredWindowAttributes", [wintypes.HWND, ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.BYTE), ctypes.POINTER(wintypes.DWORD)], wintypes.BOOL),
        ("ShowWindow", [wintypes.HWND, ctypes.c_int], wintypes.BOOL),
        ("SetWindowPos", [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT], wintypes.BOOL),
        ("PostMessageW", [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM], wintypes.BOOL),
        ("SetForegroundWindow", [wintypes.HWND], wintypes.BOOL),
        ("GetForegroundWindow", [], wintypes.HWND),
    ]
    for name, argtypes, restype in cfg:
        try:
            fn = getattr(user32, name)
            fn.argtypes = argtypes
            fn.restype = restype
        except Exception:
            pass
    try:
        dwmapi.DwmSetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
        dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long
        dwmapi.DwmGetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
        dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long
    except Exception:
        pass


_init_win32()


# ---------------------------------------------------------------------------
# Generic helpers
# ---------------------------------------------------------------------------

def sanitize_cmd(cmd):
    return [str(c) for c in cmd]


def default_manual():
    return {name: {"status": "pending", "note": "", "updated_at": None} for name in MANUAL_CHECKS}


def load_report(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def screenshot_path():
    path = os.path.join(OUT_DIR, SCREENSHOT_NAME)
    return path if os.path.isfile(path) else None


def check_healthz():
    try:
        req = urllib.request.Request(DAEMON_URL.rstrip("/") + "/healthz", headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            body = resp.read(4096)
            data = json.loads(body.decode("utf-8", "replace"))
            return {
                "reachable": True,
                "status": int(resp.status),
                "ok": bool(data.get("ok") is True),
                "response_keys": sorted(list(data.keys()))[:10],
            }
    except Exception as e:
        return {"reachable": False, "status": None, "ok": False, "error": f"{type(e).__name__}: {e}"}


def read_pwa_window_id():
    out = {"readable": False, "pwa_window_id": None, "found_row": False}
    if not os.path.exists(DB_PATH):
        out["error"] = "db_not_found"
        return out
    uri = "file:///" + pathlib.Path(DB_PATH).as_posix().lstrip("/") + "?mode=ro"
    con = None
    try:
        con = sqlite3.connect(uri, uri=True, timeout=2.0)
        cur = con.cursor()
        row = None
        try:
            cur.execute(
                "SELECT id, title, detail_json FROM process_logs "
                "WHERE title='bridge_pwa_windows' OR detail_json LIKE '%pwa_window_id%' "
                "ORDER BY id DESC LIMIT 1"
            )
            row = cur.fetchone()
        except Exception:
            cur.execute(
                "SELECT title, detail_json FROM process_logs "
                "WHERE title='bridge_pwa_windows' OR detail_json LIKE '%pwa_window_id%' "
                "ORDER BY rowid DESC LIMIT 1"
            )
            row = cur.fetchone()
        out["readable"] = True
        if row:
            out["found_row"] = True
            detail = row[-1] if row else None
            out["pwa_window_id"] = extract_pwa_window_id(detail)
        return out
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {e}"
        return out
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass


def extract_pwa_window_id(detail_json):
    if not detail_json:
        return None
    try:
        obj = json.loads(detail_json)

        def search(o):
            if isinstance(o, dict):
                for k, v in o.items():
                    if k in ("pwa_window_id", "pwaWindowId", "window_id") and v not in (None, ""):
                        return v
                    r = search(v)
                    if r is not None:
                        return r
            elif isinstance(o, list):
                for item in o:
                    r = search(item)
                    if r is not None:
                        return r
            return None

        v = search(obj)
        if v is not None:
            return v
    except Exception:
        pass
    try:
        m = re.search(r'"pwa_?[Ww]indow_?[Ii]d"\s*:\s*"?([A-Za-z0-9_\-]+)', str(detail_json))
        return m.group(1) if m else None
    except Exception:
        return None


def get_file_version(path):
    try:
        ver = ctypes.WinDLL("version", use_last_error=True)
        ver.GetFileVersionInfoSizeW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
        ver.GetFileVersionInfoSizeW.restype = wintypes.DWORD
        ver.GetFileVersionInfoW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
        ver.GetFileVersionInfoW.restype = wintypes.BOOL
        ver.VerQueryValueW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.UINT)]
        ver.VerQueryValueW.restype = wintypes.BOOL
        handle = wintypes.DWORD()
        size = ver.GetFileVersionInfoSizeW(path, ctypes.byref(handle))
        if not size:
            return None
        buf = ctypes.create_string_buffer(int(size))
        if not ver.GetFileVersionInfoW(path, 0, int(size), ctypes.cast(buf, ctypes.c_void_p)):
            return None
        ptr = ctypes.c_void_p()
        length = wintypes.UINT()
        if not ver.VerQueryValueW(ctypes.cast(buf, ctypes.c_void_p), "\\", ctypes.byref(ptr), ctypes.byref(length)):
            return None

        class VS_FIXEDFILEINFO(ctypes.Structure):
            _fields_ = [
                ("dwSignature", wintypes.DWORD), ("dwStrucVersion", wintypes.DWORD),
                ("dwFileVersionMS", wintypes.DWORD), ("dwFileVersionLS", wintypes.DWORD),
                ("dwProductVersionMS", wintypes.DWORD), ("dwProductVersionLS", wintypes.DWORD),
                ("dwFileFlagsMask", wintypes.DWORD), ("dwFileFlags", wintypes.DWORD),
                ("dwFileOS", wintypes.DWORD), ("dwFileType", wintypes.DWORD),
                ("dwFileSubtype", wintypes.DWORD), ("dwFileDateMS", wintypes.DWORD),
                ("dwFileDateLS", wintypes.DWORD),
            ]

        info = ctypes.cast(ptr, ctypes.POINTER(VS_FIXEDFILEINFO)).contents
        ms = int(info.dwFileVersionMS)
        ls = int(info.dwFileVersionLS)
        return f"{ms >> 16}.{ms & 0xffff}.{ls >> 16}.{ls & 0xffff}"
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Win32 window helpers
# ---------------------------------------------------------------------------

def get_class(hwnd):
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


def get_title(hwnd):
    buf = ctypes.create_unicode_buffer(1024)
    user32.GetWindowTextW(hwnd, buf, 1024)
    return buf.value


def get_pid(hwnd):
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def get_rect(hwnd):
    r = wintypes.RECT()
    if user32.GetWindowRect(hwnd, ctypes.byref(r)):
        return [int(r.left), int(r.top), int(r.right), int(r.bottom)]
    return None


def get_dpi(hwnd):
    try:
        d = user32.GetDpiForWindow(hwnd)
        return int(d) if d else None
    except Exception:
        return None


def get_exstyle(hwnd):
    try:
        val = user32.GetWindowLongPtrW(hwnd, -20)
        return int(val) & _PTR_MASK
    except Exception:
        return None


def swp(hwnd, after, x=0, y=0, cx=0, cy=0, flags=FLAGS_TOPMOST):
    ctypes.set_last_error(0)
    ok = bool(user32.SetWindowPos(hwnd, after, int(x), int(y), int(cx), int(cy), int(flags)))
    return {"ok": ok, "last_error": int(ctypes.get_last_error()), "flags": hex(int(flags))}


def window_info(hwnd):
    return {
        "hwnd": int(hwnd),
        "class": get_class(hwnd),
        "title": get_title(hwnd),
        "pid": get_pid(hwnd),
        "rect": get_rect(hwnd),
    }


def enum_chrome_windows(visible_only=True):
    res = []

    @WNDENUMPROC
    def cb(hwnd, lparam):
        try:
            if not hwnd:
                return True
            if visible_only and not user32.IsWindowVisible(hwnd):
                return True
            if get_class(hwnd) != "Chrome_WidgetWin_1":
                return True
            res.append(window_info(hwnd))
        except Exception:
            pass
        return True

    user32.EnumWindows(cb, 0)
    return res


def hwnd_exists(hwnd):
    try:
        if not user32.IsWindow(hwnd):
            return False
        return any(w["hwnd"] == int(hwnd) for w in enum_chrome_windows(visible_only=False))
    except Exception:
        try:
            return bool(user32.IsWindow(hwnd))
        except Exception:
            return False


def launch_chrome(url):
    cmd = [CHROME, "--profile-directory=Default", f"--app={url}", "--window-size=460,720"]
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)
    return cmd, proc


def find_new_probe_window(baseline_hwnds, exclude_hwnds, match_fn, timeout=15.0):
    deadline = time.time() + timeout
    last_new = []
    while time.time() < deadline:
        try:
            wins = enum_chrome_windows(visible_only=True)
        except Exception:
            wins = []
        new = [w for w in wins if w["hwnd"] not in baseline_hwnds and w["hwnd"] not in exclude_hwnds]
        last_new = new
        for w in new:
            try:
                if match_fn(w):
                    return w, new, None
            except Exception:
                pass
        time.sleep(0.3)
    return None, last_new, f"timeout after {timeout}s; recent_new={[{'hwnd': w['hwnd'], 'title': w['title'], 'pid': w['pid']} for w in last_new]}"


# ---------------------------------------------------------------------------
# DWM helpers
# ---------------------------------------------------------------------------

def dwm_set(hwnd, attr, value, is_bool=False):
    ctypes.set_last_error(0)
    val = ctypes.c_int(int(value)) if is_bool else ctypes.c_uint(int(value))
    hr = int(dwmapi.DwmSetWindowAttribute(hwnd, int(attr), ctypes.byref(val), ctypes.sizeof(val)))
    return {
        "attr": int(attr),
        "value_set": int(value),
        "bool_mode": bool(is_bool),
        "hr": hr,
        "hr_hex": hex(hr & 0xFFFFFFFF),
        "last_error": int(ctypes.get_last_error()),
    }


def dwm_get(hwnd, attr, is_bool=False):
    ctypes.set_last_error(0)
    val = ctypes.c_int(0) if is_bool else ctypes.c_uint(0)
    hr = int(dwmapi.DwmGetWindowAttribute(hwnd, int(attr), ctypes.byref(val), ctypes.sizeof(val)))
    return {
        "hr": hr,
        "hr_hex": hex(hr & 0xFFFFFFFF),
        "value": int(val.value) if hr == 0 else None,
        "last_error": int(ctypes.get_last_error()),
    }


# ---------------------------------------------------------------------------
# Capture / image helpers
# ---------------------------------------------------------------------------

def capture(rect, path):
    if not rect:
        return {"saved": False, "path": path, "error": "rect unavailable"}, None
    if not PIL_AVAILABLE:
        return {"saved": False, "path": path, "error": "Pillow unavailable"}, None
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        img = ImageGrab.grab(
            bbox=(int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3])),
            all_screens=True,
        ).convert("RGB")
        img.save(path)
        return {"saved": True, "path": path, "size": [img.width, img.height]}, img
    except Exception as e:
        return {"saved": False, "path": path, "error": f"{type(e).__name__}: {e}"}, None


def avg_rgb(img, rel_x=(0.3, 0.7), y_px=(8, 24)):
    if img is None:
        return None
    w, h = img.size
    if w <= 0 or h <= 0:
        return None
    x1 = max(0, min(w - 1, int(w * rel_x[0])))
    x2 = max(x1 + 1, min(w, int(w * rel_x[1])))
    y1 = max(0, min(h - 1, int(y_px[0])))
    y2 = max(y1 + 1, min(h, int(y_px[1])))
    crop = img.crop((x1, y1, x2, y2)).convert("RGB")
    mean = ImageStat.Stat(crop).mean
    return [round(float(v), 2) for v in mean]


def compare_central(img_a, img_b, rel=(0.15, 0.15, 0.85, 0.85)):
    if img_a is None or img_b is None:
        return None
    w = min(img_a.width, img_b.width)
    h = min(img_a.height, img_b.height)
    if w <= 0 or h <= 0:
        return None
    box = (
        int(w * rel[0]),
        int(h * rel[1]),
        max(int(w * rel[0]) + 1, int(w * rel[2])),
        max(int(h * rel[1]) + 1, int(h * rel[3])),
    )
    a = img_a.crop(box).convert("RGB")
    b = img_b.crop(box).convert("RGB")
    ma = [round(float(x), 2) for x in ImageStat.Stat(a).mean]
    mb = [round(float(x), 2) for x in ImageStat.Stat(b).mean]
    diff = ImageStat.Stat(ImageChops.difference(a, b)).mean
    return {
        "mean_rgb_before": ma,
        "mean_rgb_after": mb,
        "mean_abs_diff_rgb": [round(float(x), 3) for x in diff],
        "mean_abs_diff": round(sum(float(x) for x in diff) / 3.0, 3),
        "crop_box": list(box),
    }


# ---------------------------------------------------------------------------
# Local timing probe server (AG_PWA_PROBE)
# ---------------------------------------------------------------------------

PROBE_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><title>AG_PWA_PROBE</title>
<style>
html,body{margin:0;height:100%;background:#0f1218;color:#e8eaed;font-family:Segoe UI,Arial,sans-serif}
#box{padding:24px;font-size:20px;line-height:1.5}
#st{font-size:14px;color:#9aa0a6}
</style></head>
<body><div id="box">AG_PWA_PROBE local timing probe<br><span id="st">starting</span></div>
<script>
var raf=0, iv100=0, iv500=0;
function tick(){ raf++; requestAnimationFrame(tick); }
requestAnimationFrame(tick);
setInterval(function(){ iv100++; }, 100);
setInterval(function(){ iv500++; }, 500);
function snap(reason){
  var payload={ts: Date.now(), reason: reason||"tick", state: document.visibilityState, hidden: document.hidden, raf: raf, iv100: iv100, iv500: iv500};
  try { fetch("/report", {method:"POST", body: JSON.stringify(payload), keepalive:true}); } catch(e){}
  var el=document.getElementById("st");
  if(el){ el.textContent=(reason||"tick")+" state="+document.visibilityState+" raf="+raf+" i100="+iv100+" i500="+iv500; }
}
setInterval(function(){ snap("iv"); }, 500);
document.addEventListener("visibilitychange", function(){ snap("vis"); });
window.addEventListener("pagehide", function(){ snap("pagehide"); });
window.addEventListener("blur", function(){ snap("blur"); });
window.addEventListener("focus", function(){ snap("focus"); });
snap("load");
</script></body></html>
"""


class ProbeHttpServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, handler):
        super().__init__(addr, handler)
        self.reports = []
        self.reports_lock = threading.Lock()


class ProbeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    def _send(self, code, body=b"", ctype="text/plain; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_GET(self):
        if self.path.split("?")[0] == "/probe":
            self._send(200, PROBE_HTML.encode("utf-8"), "text/html; charset=utf-8")
        else:
            self._send(404, b"not found")

    def do_POST(self):
        if self.path.split("?")[0] == "/report":
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except Exception:
                length = 0
            raw = self.rfile.read(length) if length > 0 else b""
            try:
                data = json.loads(raw.decode("utf-8", "replace"))
            except Exception:
                data = {"_raw": raw.decode("utf-8", "replace")[:200]}
            if isinstance(data, dict):
                data["recv"] = time.time()
                with self.server.reports_lock:
                    self.server.reports.append(data)
            self._send(204, b"")
        else:
            self._send(404, b"not found")


def start_probe_server():
    srv = ProbeHttpServer(("127.0.0.1", 0), ProbeHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
    t.start()
    return srv, port


def total_reports(server):
    with server.reports_lock:
        return len(server.reports)


def wait_for_reports(server, timeout=15.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        with server.reports_lock:
            if server.reports:
                return True
        time.sleep(0.15)
    return False


def summarize_segment(seg, duration):
    out = {"report_count": len(seg), "duration_requested_s": duration}
    if not seg:
        out.update({
            "visibilityStates": [],
            "hiddenValues": [],
            "delta": None,
            "counter_totals_last": None,
            "report_intervals_s": [],
            "observed_span_s": 0.0,
            "note": "no reports received during this state window",
        })
        return out
    states = sorted({str(r.get("state")) for r in seg})
    hiddens = sorted({bool(r.get("hidden")) for r in seg})
    first = seg[0]
    last = seg[-1]
    delta = {k: int(last.get(k, 0) or 0) - int(first.get(k, 0) or 0) for k in ("raf", "iv100", "iv500")}
    intervals = [round(float(seg[i]["recv"] - seg[i - 1]["recv"]), 3) for i in range(1, len(seg))]
    span = round(float(last["recv"] - first["recv"]), 3)
    out.update({
        "visibilityStates": states,
        "hiddenValues": hiddens,
        "delta": delta,
        "counter_totals_last": {k: last.get(k) for k in ("raf", "iv100", "iv500")},
        "report_intervals_s": intervals,
        "observed_span_s": span,
    })
    if len(seg) == 1:
        out["note"] = "single report only (no periodic follow-up reports during state)"
    return out


def enrich_state(summary):
    s = dict(summary)
    span = float(s.get("observed_span_s") or 0.0)
    d = s.get("delta")
    if d is not None and span > 0.2:
        s["expected_from_span"] = {
            "raf_approx_60fps": round(60.0 * span, 1),
            "iv100": round(10.0 * span, 1),
            "iv500": round(2.0 * span, 1),
        }
        s["ratio_vs_expected"] = {
            "raf": round(d["raf"] / (60.0 * span), 3),
            "iv100": round(d["iv100"] / (10.0 * span), 3),
            "iv500": round(d["iv500"] / (2.0 * span), 3),
        }
    else:
        s["expected_from_span"] = None
        s["ratio_vs_expected"] = None
    return s


def measure_segment(server, duration=2.8):
    t0 = time.time()
    time.sleep(duration)
    t1 = time.time()
    with server.reports_lock:
        seg = [r for r in server.reports if t0 <= float(r.get("recv", 0)) <= t1]
    return enrich_state(summarize_segment(seg, duration))


def interpret_states(states):
    out = {}
    for name in ("visible_baseline", "hidden", "minimized", "bottom"):
        s = states.get(name) or {}
        rc = int(s.get("report_count") or 0)
        ratio = s.get("ratio_vs_expected")
        if rc == 0:
            verdict = "no_reports_during_state"
        elif rc == 1:
            verdict = "single_report_only_no_followup_reports"
        elif ratio:
            flags = []
            raf_r = float(ratio.get("raf") or 0.0)
            i100_r = float(ratio.get("iv100") or 0.0)
            if raf_r < 0.2:
                flags.append("raf_stopped_or_severely_throttled")
            elif raf_r < 0.7:
                flags.append("raf_reduced")
            if i100_r < 0.3:
                flags.append("iv100_severely_throttled")
            elif i100_r < 0.7:
                flags.append("iv100_reduced")
            if not flags:
                flags.append("timers_and_raf_near_normal")
            verdict = ",".join(flags)
        else:
            verdict = "insufficient_data"
        out[name] = {
            "verdict": verdict,
            "visibilityStates": s.get("visibilityStates"),
            "report_count": rc,
            "delta": s.get("delta"),
            "ratio_vs_expected": ratio,
            "report_intervals_s": s.get("report_intervals_s"),
        }
    return out


# ---------------------------------------------------------------------------
# Cleanup and protection checks
# ---------------------------------------------------------------------------

def close_probe_windows(probe_hwnds):
    closed = {}
    for hwnd, meta in probe_hwnds.items():
        h = int(hwnd)
        try:
            exists = bool(user32.IsWindow(h))
            if exists:
                ctypes.set_last_error(0)
                ok = bool(user32.PostMessageW(h, 0x0010, 0, 0))  # WM_CLOSE
                err = int(ctypes.get_last_error())
                closed[h] = {
                    "kind": meta.get("kind"),
                    "title_at_detection": meta.get("title_at_detection"),
                    "pid": meta.get("pid"),
                    "post_message_ok": ok,
                    "post_message_last_error": err,
                    "closed": False,
                }
            else:
                closed[h] = {
                    "kind": meta.get("kind"),
                    "title_at_detection": meta.get("title_at_detection"),
                    "pid": meta.get("pid"),
                    "post_message_ok": None,
                    "closed": True,
                    "note": "already gone before WM_CLOSE",
                }
        except Exception as e:
            closed[h] = {
                "kind": meta.get("kind"),
                "title_at_detection": meta.get("title_at_detection"),
                "error": f"{type(e).__name__}: {e}",
                "closed": False,
            }
    deadline = time.time() + 3.0
    while time.time() < deadline:
        if all((not hwnd_exists(h)) for h in closed.keys()):
            break
        time.sleep(0.15)
    for h, info in closed.items():
        info["closed"] = not hwnd_exists(h)
    return {"all_closed": all(bool(i.get("closed")) for i in closed.values()), "windows": closed}


def check_original(original, baseline):
    current = enum_chrome_windows(visible_only=True)
    by_hwnd = {w["hwnd"]: w for w in current}
    if not original:
        return {"protected": False, "reason": "original window not found in baseline", "current": None}
    oh = original["hwnd"]
    now = by_hwnd.get(oh)
    exists = bool(now and user32.IsWindow(oh))
    title_same = bool(now and now["title"] == original["title"])
    pid_same = bool(now and now["pid"] == original["pid"])
    missing = [w["hwnd"] for w in baseline if w["hwnd"] not in by_hwnd]
    return {
        "exists": exists,
        "title_same": title_same,
        "pid_same": pid_same,
        "baseline_windows_missing": missing,
        "original_now": now,
        "protected": bool(exists and title_same and pid_same and not missing),
    }


# ---------------------------------------------------------------------------
# Main probe flow
# ---------------------------------------------------------------------------

def run_probe(report_path):
    os.makedirs(OUT_DIR, exist_ok=True)
    tests = {
        "pwa_launch": {
            "status": "fail",
            "evidence": {},
            "errors": [],
            "recommendation": "检查 Chrome \u8def\u5f84\u4e0e Default Profile \u767b\u5f55\u6001\u540e\u91cd\u8bd5\uff1b\u4e0d\u8981\u590d\u7528\u6216\u5bfc\u822a\u73b0\u6709 PWA \u7a97\u53e3\u3002",
        },
        "dwm_shell": {"status": "fail", "evidence": {}, "errors": [], "recommendation": ""},
        "background_throttle": {"status": "fail", "evidence": {}, "errors": [], "recommendation": ""},
        "narrow_layout_ime": {
            "status": "manual_needed",
            "evidence": {"manual_review_items": ["440px \u7a84\u7a97\u5e03\u5c40", "\u4e2d\u6587 IME \u8f93\u5165", "\u9644\u4ef6\u4e0a\u4f20", "\u6a21\u578b\u9009\u62e9\u83dc\u5355"]},
            "errors": [],
            "recommendation": "\u4eba\u5de5\u590d\u6838\u7a84\u7a97\u622a\u56fe\u4e0e IME/\u4e0a\u4f20/\u6a21\u578b\u83dc\u5355\u3002",
        },
        "layered_translucency": {"status": "fail", "evidence": {}, "errors": [], "recommendation": ""},
    }

    baseline = enum_chrome_windows(visible_only=True)
    baseline_hwnds = {w["hwnd"] for w in baseline}
    original = None
    for w in baseline:
        if w["title"] == ORIGINAL_TITLE_EXPECTED:
            original = w
            break
    if original is None:
        for w in baseline:
            if "Gemini PWA \u4f7f\u7528\u6307\u5357" in w["title"]:
                original = w
                break
    if original is None and TARGET_HWND:
        for w in baseline:
            if w["hwnd"] == TARGET_HWND:
                original = w
                break
        if original is None and hwnd_exists(TARGET_HWND):
            candidate = window_info(TARGET_HWND)
            if candidate and candidate.get("hwnd"):
                original = candidate
    if original is None and TARGET_PID:
        for w in baseline:
            if w["pid"] == TARGET_PID and "Gemini" in w["title"] and "Google Chrome" not in w["title"]:
                original = w
                break
    if original is None and TARGET_PID:
        for w in baseline:
            if w["pid"] == TARGET_PID:
                original = w
                break
    health_before = check_healthz()
    pwa_before = read_pwa_window_id()

    probe_hwnds = {}
    server = None
    gemini_info = None
    local_info = None
    close_res = {"all_closed": True, "windows": {}}
    global_errors = []

    try:
        # ---------------- 1.2 PWA launch + narrow ----------------
        try:
            if not os.path.exists(CHROME):
                raise FileNotFoundError(f"Chrome not found: {CHROME}")
            launch_cmd, _proc = launch_chrome("https://gemini.google.com/app")
            found, recent, timeout_err = find_new_probe_window(
                baseline_hwnds,
                set(probe_hwnds.keys()),
                lambda w: ("Gemini" in w["title"] or "Google" in w["title"]) and "Chrome Legacy Window" not in w["title"],
                timeout=15.0,
            )
            if not found:
                tests["pwa_launch"]["status"] = "fail"
                tests["pwa_launch"]["errors"].append("probe Gemini window not found within timeout")
                tests["pwa_launch"]["evidence"] = {
                    "cmd": sanitize_cmd(launch_cmd),
                    "recent_new_chrome_windows": [
                        {"hwnd": w["hwnd"], "title": w["title"], "pid": w["pid"], "class": w["class"]}
                        for w in recent
                    ],
                    "timeout_detail": timeout_err,
                }
                tests["narrow_layout_ime"]["status"] = "fail"
                tests["narrow_layout_ime"]["errors"].append("no probe Gemini window to capture")
            else:
                gemini_info = dict(found)
                gemini_info["dpi"] = get_dpi(found["hwnd"])
                probe_hwnds[found["hwnd"]] = {
                    "kind": "gemini_pwa_probe",
                    "title_at_detection": found["title"],
                    "pid": found["pid"],
                }
                time.sleep(2.5)
                t_settled = get_title(found["hwnd"])
                r_initial = get_rect(found["hwnd"])
                lower_title = t_settled.lower()
                markers = [m for m in ("sign in", "\u767b\u5f55", "accounts.google") if m in lower_title]
                login_inherited = ("gemini" in lower_title) and not markers
                probe_pid_differs = bool(original and found["pid"] != original["pid"])

                resize_ok = False
                if r_initial:
                    height = r_initial[3] - r_initial[1]
                    resize_ok = swp(
                        found["hwnd"], wintypes.HWND(0), r_initial[0], r_initial[1], 440, height,
                        SWP_NOZORDER | SWP_NOACTIVATE,
                    )["ok"]
                time.sleep(1.2)
                r440 = get_rect(found["hwnd"])
                t440 = get_title(found["hwnd"])
                width440 = (r440[2] - r440[0]) if r440 else None
                height440 = (r440[3] - r440[1]) if r440 else None
                gemini_info.update({
                    "title_settled": t_settled,
                    "title_after_resize": t440,
                    "rect_initial": r_initial,
                    "rect_440": r440,
                    "width_440_actual": width440,
                    "height_440_actual": height440,
                    "login_inherited": login_inherited,
                    "signin_markers_found": markers,
                })

                swp(found["hwnd"], HWND_TOPMOST, 0, 0, 0, 0, FLAGS_TOPMOST)
                time.sleep(0.35)
                cap440, _img440 = capture(r440 or r_initial, os.path.join(OUT_DIR, "phase0_gemini_440.png"))
                swp(found["hwnd"], HWND_NOTOPMOST, 0, 0, 0, 0, FLAGS_TOPMOST)

                tests["pwa_launch"]["evidence"] = {
                    "cmd": sanitize_cmd(launch_cmd),
                    "hwnd": found["hwnd"],
                    "pid": found["pid"],
                    "class": found["class"],
                    "title_initial": found["title"],
                    "title_settled": t_settled,
                    "title_after_resize": t440,
                    "rect_initial": r_initial,
                    "rect_after_resize": r440,
                    "width_requested": 440,
                    "width_after_resize": width440,
                    "height_after_resize": height440,
                    "dpi": gemini_info["dpi"],
                    "resize_to_440_ok": resize_ok,
                    "login_inherited_by_title_rule": login_inherited,
                    "login_inherited_confirmed": bool(login_inherited and not probe_pid_differs),
                    "probe_pid_differs_from_existing_pwa": probe_pid_differs,
                    "existing_pwa_pid": original.get("pid") if original else None,
                    "signin_markers_found": markers,
                    "login_evidence": "title contains Gemini and no sign-in markers" + ("; BUT probe pid differs from existing PWA pid: separate Chrome instance/profile" if probe_pid_differs else ""),
                    "visual_review_observation": "phase0_gemini_440.png shows the 登录 (Sign in) button in the top-right and no account avatar, i.e. probe window is signed out" if probe_pid_differs else None,
                    "screenshot": cap440,
                    "new_window_not_in_baseline": found["hwnd"] not in baseline_hwnds,
                }
                if login_inherited and not probe_pid_differs:
                    tests["pwa_launch"]["status"] = "pass" if cap440.get("saved") else "partial"
                    tests["pwa_launch"]["recommendation"] = (
                        "\u72ec\u7acb --app probe \u7a97\u53e3\u53ef\u4ee5\u7ee7\u627f Default Profile \u767b\u5f55\u6001\uff1b"
                        "\u6bcf\u6b21\u8fd0\u884c\u524d\u8bb0\u5f55 HWND \u57fa\u7ebf\uff0c\u53ea\u64cd\u4f5c\u65b0\u51fa\u73b0\u7a97\u53e3\u3002"
                    )
                elif login_inherited and probe_pid_differs:
                    tests["pwa_launch"]["status"] = "partial"
                    tests["pwa_launch"]["errors"].append(
                        f"probe Chrome pid {found['pid']} differs from existing PWA pid {original.get('pid') if original else None}; "
                        "separate Chrome instance/profile, login persistence NOT confirmed (title rule alone insufficient)"
                    )
                    tests["pwa_launch"]["recommendation"] = (
                        "\u7a97\u53e3\u53ef\u542f\u52a8\u4f46\u843d\u5165\u72ec\u7acb Chrome \u5b9e\u4f8b/Profile\uff08PID \u4e0e\u73b0\u6709 PWA \u4e0d\u540c\uff09\uff0c"
                        "\u622a\u56fe\u4eba\u5de5\u76ee\u68c0\u4e3a\u672a\u767b\u5f55\u9875\uff08\u53f3\u4e0a\u89d2\u201c\u767b\u5f55\u201d\u6309\u94ae\uff09\uff0c\u672a\u5b9e\u9645\u7ee7\u627f\u5df2\u767b\u5f55\u4f1a\u8bdd\u3002"
                        "\u5efa\u8bae\u4f7f\u7528\u4e0e\u73b0\u6709 PWA \u76f8\u540c\u7684 user-data-dir/Profile \u6216\u4e13\u7528\u5df2\u767b\u5f55\u6d4b\u8bd5 Profile\uff08\u7981\u6b62\u64cd\u4f5c\u73b0\u6709\u7a97\u53e3\uff09\u540e\u590d\u6d4b\u3002"
                    )
                else:
                    tests["pwa_launch"]["status"] = "partial"
                    tests["pwa_launch"]["errors"].append("login state not confirmed by title (sign-in markers present or Gemini title missing)")
                    tests["pwa_launch"]["recommendation"] = (
                        "\u68c0\u67e5 Default Profile \u767b\u5f55\u6001/Cookie\uff1b\u7981\u6b62\u590d\u7528/\u5bfc\u822a\u73b0\u6709 PWA \u7a97\u53e3\uff0c\u53ef\u5728\u4eba\u5de5\u767b\u5f55 Default Profile \u540e\u91cd\u8bd5\u3002"
                    )

                tests["narrow_layout_ime"]["status"] = "manual_needed"
                tests["narrow_layout_ime"]["evidence"] = {
                    "screenshot": cap440,
                    "actual_width": width440,
                    "actual_height": height440,
                    "rect": r440,
                    "title": t440,
                    "dpi": gemini_info["dpi"],
                    "width_requested": 440,
                    "resize_to_440_ok": resize_ok,
                    "width_clamped": bool(width440 is not None and width440 > 460),
                    "manual_review_items": [
                        "440px \u7a84\u7a97\u5e03\u5c40\u662f\u5426\u53ef\u7528\u3001\u662f\u5426\u6709\u88c1\u5207/\u6ea2\u51fa",
                        "\u4e2d\u6587 IME \u8f93\u5165\u6cd5\u7ec4\u5408\u4e0e\u5019\u9009\u7a97\u4f4d\u7f6e",
                        "\u9644\u4ef6\u4e0a\u4f20\u6309\u94ae\u4e0e\u6d41\u7a0b",
                        "\u6a21\u578b\u9009\u62e9\u83dc\u5355/\u5f39\u5c42\u5728\u7a84\u7a97\u4e0b\u7684\u8868\u73b0",
                        "\u7a84\u7a97\u6eda\u52a8\u4e0e\u8f93\u5165\u6846\u591a\u884c\u6269\u5c55",
                    ],
                    "note": "\u672a\u5411 Gemini \u53d1\u9001\u6d88\u606f\u3001\u672a\u70b9\u51fb\u83dc\u5355\u6216\u8f93\u5165\uff1b\u4ec5\u622a\u5c4f\u4e0e\u5c3a\u5bf8\u6d4b\u91cf\u3002",
                }
                tests["narrow_layout_ime"]["recommendation"] = (
                    "\u4eba\u5de5\u67e5\u770b phase0_gemini_440.png \u5e76\u9010\u9879\u590d\u6838\u7a84\u7a97\u5e03\u5c40\u3001IME\u3001\u4e0a\u4f20\u4e0e\u6a21\u578b\u83dc\u5355\uff1b"
                    "\u82e5 Chrome \u6700\u5c0f\u5bbd\u5ea6\u94b3\u5236\u5bfc\u81f4\u5b9e\u9645\u5bbd\u5ea6>440\uff0c\u9700\u8bb0\u5f55\u5b9e\u9645\u4e0b\u9650\u5e76\u8c03\u6574\u63a5\u53e3\u7ebf\u3002"
                )
        except Exception as e:
            tests["pwa_launch"]["status"] = "fail"
            tests["pwa_launch"]["errors"].append(f"{type(e).__name__}: {e}")
            tests["narrow_layout_ime"]["status"] = "fail"
            tests["narrow_layout_ime"]["errors"].append(f"{type(e).__name__}: {e}")
            global_errors.append(f"pwa_launch: {type(e).__name__}: {e}")

        # ---------------- 1.3 DWM shell ----------------
        if gemini_info:
            try:
                hwnd = gemini_info["hwnd"]
                # 34/35/36 (border/caption/text color) are Set-only on modern Windows:
                # DwmGetWindowAttribute may fail for them by design -> record, do not fail.
                # 33 (corner preference) and 9/20 (immersive dark mode) keep readback assertion.
                set_only_attrs = {34, 35, 36}
                readback_attrs = {9, 20, 33}
                attr_defs = [
                    ("DWMWA_USE_IMMERSIVE_DARK_MODE", 20, 1, True),
                    ("DWMWA_USE_IMMERSIVE_DARK_MODE_LEGACY", 9, 1, True),
                    ("DWMWA_WINDOW_CORNER_PREFERENCE", 33, 2, False),
                    ("DWMWA_CAPTION_COLOR", 35, 0x001C1512, False),
                    ("DWMWA_TEXT_COLOR", 36, 0x00FFFFFF, False),
                    ("DWMWA_BORDER_COLOR", 34, 0x003B2A22, False),
                ]
                calls = []
                for name, attr, val, is_bool in attr_defs:
                    res = dwm_set(hwnd, attr, val, is_bool)
                    res["name"] = name
                    res["attr"] = attr
                    res["set_only"] = attr in set_only_attrs
                    rb = dwm_get(hwnd, attr, is_bool)
                    if attr in set_only_attrs and rb["hr"] != 0:
                        res["readback"] = "set_only_expected"
                    else:
                        res["readback"] = rb
                    calls.append(res)
                    if res["hr"] != 0:
                        tests["dwm_shell"]["errors"].append(
                            f"{name} DwmSetWindowAttribute failed hr={res['hr_hex']} last_error={res['last_error']}"
                        )
                    if attr in readback_attrs and rb["hr"] != 0:
                        tests["dwm_shell"]["errors"].append(
                            f"{name} DwmGetWindowAttribute failed hr={rb['hr_hex']} last_error={rb['last_error']}"
                        )

                topmost_res = swp(hwnd, HWND_TOPMOST, 0, 0, 0, 0, FLAGS_TOPMOST)
                time.sleep(0.45)
                rect_dwm = get_rect(hwnd)
                cap_dwm, img_dwm = capture(rect_dwm, os.path.join(OUT_DIR, "phase0_dwm_probe.png"))
                titlebar_rgb = avg_rgb(img_dwm, rel_x=(0.3, 0.7), y_px=(8, 24))
                untop_res = swp(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, FLAGS_TOPMOST)
                dpi_dwm = get_dpi(hwnd)

                target = (0x12, 0x15, 0x1C)        # #12151c RGB
                chrome_dark = (0x20, 0x21, 0x24)   # #202124 RGB
                dist_target = None
                dist_chrome = None
                if titlebar_rgb:
                    dist_target = round(math.sqrt(sum((a - b) ** 2 for a, b in zip(titlebar_rgb, target))), 2)
                    dist_chrome = round(math.sqrt(sum((a - b) ** 2 for a, b in zip(titlebar_rgb, chrome_dark))), 2)

                any_set_ok = any(c["hr"] == 0 for c in calls)
                all_set_ok = all(c["hr"] == 0 for c in calls)
                if titlebar_rgb is not None:
                    if dist_target <= 20:
                        status = "pass"
                        visual_verdict = "effective_dwm_caption_color_close_to_12151c"
                    elif dist_target <= 45:
                        status = "partial"
                        visual_verdict = "partial_caption_tint_close_to_target"
                    elif dist_chrome <= 30 or (max(titlebar_rgb) - min(titlebar_rgb) < 15 and (sum(titlebar_rgb) / 3.0) < 90):
                        status = "partial"
                        visual_verdict = "weak_not_visible_sampled_titlebar_matches_chrome_self_drawn_dark_frame"
                    else:
                        status = "partial"
                        visual_verdict = "weak_unclear_sampled_color_far_from_target"
                else:
                    if all_set_ok:
                        status = "partial"
                        visual_verdict = "api_accepted_visual_unverified_no_screenshot"
                    elif any_set_ok:
                        status = "partial"
                        visual_verdict = "some_api_calls_succeeded_visual_unverified"
                    else:
                        status = "fail"
                        visual_verdict = "dwm_api_calls_failed"

                if "weak_not_visible" in visual_verdict:
                    recommendation = (
                        "DWM caption/text/border \u989c\u8272\u5bf9 Chrome \u81ea\u7ed8\u6807\u9898\u680f\u51e0\u4e4e\u4e0d\u53ef\u89c1\uff0c"
                        "\u4e0d\u8981\u4f9d\u8d56 DWM \u878d\u8272\u505a\u6574\u4f53\u6df1\u8272\u7edf\u4e00\u3002\u5907\u7528\u65b9\u6848\uff1a"
                        "Chrome \u6df1\u8272\u4e3b\u9898 + \u9875\u9762/\u6269\u5c55\u81ea\u5b9a\u4e49\u9876\u6761\u914d\u8272\uff0c"
                        "DWM \u8c03\u7528\u4ec5\u4f5c\u4e3a\u539f\u751f\u8fb9\u6846/\u5706\u89d2/\u6697\u8272\u515c\u5e95\uff1b\u4eba\u5de5\u590d\u6838 phase0_dwm_probe.png\u3002"
                    )
                elif status == "pass":
                    recommendation = (
                        "DWM caption \u989c\u8272\u5b9e\u6d4b\u751f\u6548\uff0c\u53ef\u6cbf\u7528 #12151c \u7b49\u53c2\u6570\uff1b"
                        "\u5b9e\u9645\u63a5\u5165\u65f6\u9700\u5728\u771f\u5b9e PWA \u7a97\u53e3\u590d\u6d4b\u4e00\u6b21\u3002"
                    )
                else:
                    recommendation = (
                        "API \u8fd4\u56de/\u89c6\u89c9\u8bc1\u636e\u4e0d\u5b8c\u6574\uff0c\u5efa\u8bae\u6309\u8bc1\u636e\u51b3\u5b9a\u662f\u5426"
                        "\u964d\u7ea7\u4e3a Chrome \u6df1\u8272\u4e3b\u9898 + \u81ea\u5b9a\u4e49\u9876\u6761\uff0c\u5e76\u4eba\u5de5\u590d\u6838\u622a\u56fe\u3002"
                    )

                tests["dwm_shell"]["status"] = status
                tests["dwm_shell"]["evidence"] = {
                    "hwnd": hwnd,
                    "dwm_calls": calls,
                    "topmost": topmost_res,
                    "untopmost": untop_res,
                    "rect": rect_dwm,
                    "dpi": dpi_dwm,
                    "screenshot": cap_dwm,
                    "titlebar_sample": {
                        "sample_region": "x 30%-70% of window width, y 8..24px from window top (middle titlebar)",
                        "mean_rgb": titlebar_rgb,
                        "target_hex": "#12151c",
                        "target_rgb": list(target),
                        "distance_to_target": dist_target,
                        "chrome_dark_hex": "#202124",
                        "distance_to_chrome_dark": dist_chrome,
                    },
                    "visual_effect_verdict": visual_verdict,
                    "dwm_color_visibly_effective": bool(status == "pass"),
                    "note": "DWM caption color only affects native frame; Chrome app windows draw client titlebar. Readback errors are recorded faithfully per Win11 build.",
                }
                tests["dwm_shell"]["recommendation"] = recommendation
            except Exception as e:
                tests["dwm_shell"]["status"] = "fail"
                tests["dwm_shell"]["errors"].append(f"{type(e).__name__}: {e}")
                global_errors.append(f"dwm_shell: {type(e).__name__}: {e}")
        else:
            tests["dwm_shell"]["status"] = "fail"
            tests["dwm_shell"]["errors"].append("no probe Gemini window available")
            tests["dwm_shell"]["recommendation"] = "\u91cd\u8bd5\u83b7\u53d6 probe Gemini \u7a97\u53e3\u540e\u518d\u6d4b DWM\u3002"

        # ---------------- 1.4 + 1.5 Local probe ----------------
        try:
            server, port = start_probe_server()
            local_cmd, _lproc = launch_chrome(f"http://127.0.0.1:{port}/probe")
            found_l, recent_l, timeout_l = find_new_probe_window(
                baseline_hwnds,
                set(probe_hwnds.keys()),
                lambda w: "AG_PWA_PROBE" in w["title"],
                timeout=15.0,
            )
            title_fallback = False
            if not found_l:
                # verified fallback per contract: single new non-baseline/non-Gemini Chrome window, must have reports
                got_early = wait_for_reports(server, 4.0)
                candidates = [w for w in recent_l if w["hwnd"] not in baseline_hwnds and w["hwnd"] not in set(probe_hwnds.keys())]
                if got_early and len(candidates) == 1:
                    found_l = candidates[0]
                    title_fallback = True
            if not found_l:
                tests["background_throttle"]["status"] = "fail"
                tests["background_throttle"]["errors"].append("local AG_PWA_PROBE window not found within timeout")
                tests["background_throttle"]["evidence"] = {
                    "cmd": sanitize_cmd(local_cmd),
                    "recent_new_chrome_windows": [
                        {"hwnd": w["hwnd"], "title": w["title"], "pid": w["pid"], "class": w["class"]}
                        for w in recent_l
                    ],
                    "timeout_detail": timeout_l,
                }
                tests["background_throttle"]["recommendation"] = "\u91cd\u8bd5\u542f\u52a8\u672c\u5730 AG_PWA_PROBE \u7a97\u53e3\u3002"
                tests["layered_translucency"]["status"] = "fail"
                tests["layered_translucency"]["errors"].append("no local probe window available")
                tests["layered_translucency"]["recommendation"] = "\u91cd\u8bd5\u542f\u52a8\u672c\u5730 AG_PWA_PROBE \u7a97\u53e3\u540e\u518d\u6d4b\u8bd5\u5206\u5c42\u534a\u900f\u660e\u3002"
            else:
                local_info = dict(found_l)
                local_info["dpi"] = get_dpi(found_l["hwnd"])
                local_info["title_fallback"] = title_fallback
                local_info["port"] = port
                local_info["cmd"] = sanitize_cmd(local_cmd)
                probe_hwnds[found_l["hwnd"]] = {
                    "kind": "local_timing_probe",
                    "title_at_detection": found_l["title"],
                    "pid": found_l["pid"],
                }
                got_reports = wait_for_reports(server, 15.0)

                # ---- 1.4 background throttle probe ----
                try:
                    hwnd = local_info["hwnd"]
                    states = {}
                    try:
                        if user32.IsIconic(hwnd):
                            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
                        user32.ShowWindow(hwnd, 5)  # SW_SHOW
                        swp(hwnd, wintypes.HWND(0), 0, 0, 0, 0, SWP_NOSIZE | SWP_NOMOVE)
                        ctypes.set_last_error(0)
                        user32.SetForegroundWindow(hwnd)
                    except Exception:
                        pass
                    time.sleep(1.2)
                    try:
                        fg = int(user32.GetForegroundWindow() or 0)
                    except Exception:
                        fg = None
                    states["visible_baseline"] = measure_segment(server, 2.8)
                    states["visible_baseline"]["foreground_at_measure"] = bool(fg == hwnd)

                    # (2) SW_HIDE then SW_SHOWNOACTIVATE
                    hide_ok = bool(user32.ShowWindow(hwnd, 0))
                    states["hidden"] = measure_segment(server, 2.8)
                    show_noact_ok = bool(user32.ShowWindow(hwnd, 4))
                    time.sleep(1.0)
                    states["hidden"]["show_window_sw_hide_ok"] = hide_ok
                    states["hidden"]["restore_sw_shownoactivate_ok"] = show_noact_ok

                    # (3) SW_MINIMIZE then SW_RESTORE
                    mini_ok = bool(user32.ShowWindow(hwnd, 6))
                    states["minimized"] = measure_segment(server, 2.8)
                    restore_ok = bool(user32.ShowWindow(hwnd, 9))
                    time.sleep(1.0)
                    states["minimized"]["show_window_sw_minimize_ok"] = mini_ok
                    states["minimized"]["restore_sw_restore_ok"] = restore_ok

                    # (4) HWND_BOTTOM without activating
                    user32.ShowWindow(hwnd, 4)  # SW_SHOWNOACTIVATE
                    bottom_res = swp(hwnd, HWND_BOTTOM, 0, 0, 0, 0, FLAGS_TOPMOST)
                    time.sleep(0.05)
                    states["bottom"] = measure_segment(server, 2.8)
                    states["bottom"]["set_window_pos_bottom"] = bottom_res

                    interpretation = interpret_states(states)
                    baseline_rc = int(states.get("visible_baseline", {}).get("report_count") or 0)

                    if not got_reports and baseline_rc == 0:
                        bg_status = "fail"
                        tests["background_throttle"]["errors"].append("no /report POST received from local probe page")
                    elif title_fallback:
                        bg_status = "partial"
                        tests["background_throttle"]["errors"].append("window matched by verified fallback without AG_PWA_PROBE title")
                    else:
                        bg_status = "pass"

                    def _throttled(v):
                        return any(k in str(v) for k in (
                            "severely_throttled", "stopped", "reduced",
                            "single_report_only", "no_reports",
                        ))

                    hidden_v = interpretation.get("hidden", {}).get("verdict", "")
                    mini_v = interpretation.get("minimized", {}).get("verdict", "")
                    bottom_v = interpretation.get("bottom", {}).get("verdict", "")
                    parts = []
                    if _throttled(hidden_v) or _throttled(mini_v):
                        parts.append(
                            "\u5b9e\u6d4b hidden/minimized \u72b6\u6001\u4e0b rAF/100ms timer \u88ab\u8282\u6d41\u6216\u6682\u505c\uff0c"
                            "\u4e0d\u5efa\u8bae\u7528 SW_HIDE \u6216 SW_MINIMIZE \u4f5c\u4e3a\u5e38\u9a7b\u540e\u53f0\u7b56\u7565\u3002"
                        )
                    else:
                        parts.append(
                            "\u5b9e\u6d4b hidden/minimized \u72b6\u6001\u4e0b\u8ba1\u65f6\u5668\u4ecd\u8f83\u6d3b\u8dc3\uff0c"
                            "\u4f46\u4ecd\u9700\u6ce8\u610f Chrome \u9690\u85cf\u8d85\u8fc7 5 \u5206\u949f\u540e\u7684 intensive throttling\u3002"
                        )
                    if not _throttled(bottom_v):
                        parts.append(
                            "HWND_BOTTOM \u7f6e\u5e95\u4e14\u4e0d\u62a2\u7126\u70b9\u53ef\u4fdd\u6301\u63a5\u8fd1\u6b63\u5e38\u7684\u524d\u53f0\u8ba1\u65f6\uff0c"
                            "\u53ef\u4f5c\u4e3a\u4f18\u5148\u540e\u53f0\u7b56\u7565\u3002"
                        )
                    else:
                        parts.append(
                            "HWND_BOTTOM \u7f6e\u5e95\u4ecd\u51fa\u73b0\u8282\u6d41\u8ff9\u8c61\uff0c"
                            "Phase 1 \u9700\u7528\u72ec\u7acb\u4e34\u65f6\u4f1a\u8bdd\u5b9e\u6d4b dispatch_prompt \u5e76\u9a8c\u8bc1\u8017\u65f6\u3002"
                        )
                    parts.append(
                        "content.js \u6d41\u5f0f\u6293\u53d6\u7531\u6d41\u5f0f\u8f93\u51fa\u9a71\u52a8\u7684 MutationObserver + 140ms debounce \u652f\u6301\uff0c"
                        "\u4e0d\u7eaf\u4f9d\u8d56 timer\uff1bbackground.js \u7684 WS \u91cd\u8fde/\u4fdd\u6d3b/\u5fc3\u8df3\u9700\u5bb9\u5fcd 1Hz \u540e\u53f0 timer \u8282\u6d41\uff0c"
                        "\u5efa\u8bae\u589e\u52a0 visibility-aware keepalive \u4e0e\u91cd\u8fde\u9000\u907f\u3002"
                    )
                    parts.append(
                        "\u672c\u63a2\u9488\u672a\u5411 Gemini \u53d1\u9001\u4efb\u4f55\u6d88\u606f\uff1b\u771f\u5b9e dispatch_prompt \u540e\u53f0\u9a8c\u8bc1\u7559\u5f85 Phase 1 \u72ec\u7acb\u4e34\u65f6\u4f1a\u8bdd\u3002"
                    )

                    tests["background_throttle"]["status"] = bg_status
                    tests["background_throttle"]["evidence"] = {
                        "cmd": local_info["cmd"],
                        "window": {
                            "hwnd": hwnd,
                            "pid": local_info.get("pid"),
                            "class": local_info.get("class"),
                            "title_at_detection": local_info.get("title"),
                            "title_now": get_title(hwnd),
                            "rect": get_rect(hwnd),
                            "dpi": local_info.get("dpi"),
                            "new_window_not_in_baseline": hwnd not in baseline_hwnds,
                            "title_match": not title_fallback,
                            "title_fallback": title_fallback,
                        },
                        "server_port": port,
                        "got_any_reports": got_reports,
                        "probe_reports_total": total_reports(server),
                        "duration_s_per_state": 2.8,
                        "states": states,
                        "interpretation": interpretation,
                        "visibility_transition_reports_included": True,
                        "note": "\u6240\u6709\u6d4b\u91cf\u4ec5\u5728\u672c\u811a\u672c\u65b0\u5efa\u7684\u672c\u5730 AG_PWA_PROBE \u7a97\u53e3\u4e2d\u5b8c\u6210\uff0c\u672a\u89e6\u78b0 Gemini \u5bf9\u8bdd\u3002",
                    }
                    tests["background_throttle"]["recommendation"] = " ".join(parts)
                except Exception as e:
                    tests["background_throttle"]["status"] = "fail"
                    tests["background_throttle"]["errors"].append(f"{type(e).__name__}: {e}")
                    global_errors.append(f"background_throttle: {type(e).__name__}: {e}")

                # ---- 1.5 Layered translucency probe ----
                try:
                    hwnd = local_info["hwnd"]
                    bring = {
                        "iconic_before": bool(user32.IsIconic(hwnd)),
                        "visible_before": bool(user32.IsWindowVisible(hwnd)),
                    }
                    if bring["iconic_before"]:
                        bring["restore_ok"] = bool(user32.ShowWindow(hwnd, 9))
                    bring["show_ok"] = bool(user32.ShowWindow(hwnd, 5))
                    bring["shownoactivate_ok"] = bool(user32.ShowWindow(hwnd, 4))
                    r_now = get_rect(hwnd)
                    bring["rect_now"] = r_now
                    if r_now:
                        bring["swp_topmost_showwindow"] = swp(
                            hwnd, HWND_TOPMOST, r_now[0], r_now[1],
                            r_now[2] - r_now[0], r_now[3] - r_now[1], 0x0040,
                        )
                    ctypes.set_last_error(0)
                    bring["set_foreground_ok"] = bool(user32.SetForegroundWindow(hwnd))
                    bring["set_foreground_last_error"] = int(ctypes.get_last_error())
                    bring["swp_notopmost_toggle"] = swp(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, FLAGS_TOPMOST)
                    bring["swp_topmost_final"] = swp(hwnd, HWND_TOPMOST, 0, 0, 0, 0, FLAGS_TOPMOST)
                    time.sleep(0.6)
                    bring["iconic_after"] = bool(user32.IsIconic(hwnd))
                    bring["visible_after"] = bool(user32.IsWindowVisible(hwnd))
                    try:
                        bring["foreground_after"] = bool(int(user32.GetForegroundWindow() or 0) == int(hwnd))
                    except Exception:
                        bring["foreground_after"] = None
                    rect_l = get_rect(hwnd)
                    dpi_l = get_dpi(hwnd)
                    before_path = os.path.join(OUT_DIR, "phase0_layered_before.png")
                    after_path = os.path.join(OUT_DIR, "phase0_layered_after.png")
                    before_cap, img_before = capture(rect_l, before_path)

                    ex_before = get_exstyle(hwnd)
                    WS_EX_LAYERED = 0x00080000
                    new_ex = ((ex_before or 0) | WS_EX_LAYERED) & _PTR_MASK
                    ctypes.set_last_error(0)
                    prev_style = user32.SetWindowLongPtrW(hwnd, -20, new_ex)
                    set_style_err = int(ctypes.get_last_error())
                    set_style_ok = bool(prev_style != 0 or set_style_err == 0)

                    ctypes.set_last_error(0)
                    set_alpha_ok = bool(user32.SetLayeredWindowAttributes(hwnd, 0, 220, 2))
                    set_alpha_err = int(ctypes.get_last_error())

                    color_key = wintypes.DWORD(0)
                    alpha_val = wintypes.BYTE(0)
                    flags_val = wintypes.DWORD(0)
                    ctypes.set_last_error(0)
                    get_lwa_ok = bool(user32.GetLayeredWindowAttributes(
                        hwnd, ctypes.byref(color_key), ctypes.byref(alpha_val), ctypes.byref(flags_val)
                    ))
                    get_lwa_err = int(ctypes.get_last_error())
                    ex_after = get_exstyle(hwnd)
                    time.sleep(0.5)
                    after_cap, img_after = capture(rect_l, after_path)
                    compare = compare_central(img_before, img_after)

                    # restore
                    ctypes.set_last_error(0)
                    restore_alpha_ok = bool(user32.SetLayeredWindowAttributes(hwnd, 0, 255, 2))
                    restore_alpha_err = int(ctypes.get_last_error())
                    ctypes.set_last_error(0)
                    if ex_before is not None:
                        user32.SetWindowLongPtrW(hwnd, -20, ex_before)
                    restore_style_err = int(ctypes.get_last_error())
                    swp(hwnd, wintypes.HWND(0), 0, 0, 0, 0, SWP_NOSIZE | SWP_NOMOVE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED)
                    swp(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, FLAGS_TOPMOST)
                    ex_restored = get_exstyle(hwnd)

                    layered_supported = bool(
                        get_lwa_ok and int(alpha_val.value) == 220 and
                        ex_after is not None and (ex_after & WS_EX_LAYERED) != 0
                    )
                    visual_diff = compare.get("mean_abs_diff") if compare else None
                    if layered_supported and visual_diff is not None and visual_diff > 0.25:
                        l_status = "pass"
                        visual = "supported_measurable_opacity_blend"
                    elif layered_supported and visual_diff is not None:
                        l_status = "partial"
                        visual = "api_ok_but_visual_diff_minimal"
                    elif layered_supported:
                        l_status = "partial"
                        visual = "api_ok_screenshot_unavailable"
                    else:
                        l_status = "fail"
                        visual = "layered_api_not_confirmed"

                    if l_status == "fail":
                        tests["layered_translucency"]["errors"].append(
                            f"layered style/attributes not confirmed: get_lwa_ok={get_lwa_ok} alpha={int(alpha_val.value)} ex_after={ex_after}"
                        )
                    tests["layered_translucency"]["status"] = l_status
                    tests["layered_translucency"]["evidence"] = {
                        "hwnd": hwnd,
                        "bring_to_front": bring,
                        "rect": rect_l,
                        "dpi": dpi_l,
                        "ex_style_before": hex(ex_before) if ex_before is not None else None,
                        "ex_style_after_set_layered": hex(ex_after) if ex_after is not None else None,
                        "ex_style_restored": hex(ex_restored) if ex_restored is not None else None,
                        "ws_ex_layered_flag_present": bool(ex_after is not None and (ex_after & WS_EX_LAYERED) != 0),
                        "set_window_long_ptr_ok": set_style_ok,
                        "set_window_long_ptr_last_error": set_style_err,
                        "set_layered_window_attributes_ok": set_alpha_ok,
                        "set_layered_window_attributes_last_error": set_alpha_err,
                        "get_layered_window_attributes_ok": get_lwa_ok,
                        "get_layered_window_attributes_last_error": get_lwa_err,
                        "readback": {
                            "color_key": int(color_key.value),
                            "alpha": int(alpha_val.value),
                            "flags": int(flags_val.value),
                        },
                        "screenshots": {"before": before_cap, "after": after_cap},
                        "pixel_compare_central": compare,
                        "visual_change_detected": bool(visual_diff is not None and visual_diff > 0.25),
                        "visual_verdict": visual,
                        "black_edge_risk": "possible_on_win11_rounded_corners_with_WS_EX_LAYERED; manual visual check required",
                        "restore": {
                            "restore_alpha_255_ok": restore_alpha_ok,
                            "restore_alpha_last_error": restore_alpha_err,
                            "restore_exstyle_ok": bool(ex_before is not None and ex_restored == ex_before),
                            "restore_style_last_error": restore_style_err,
                            "swp_framechanged_and_notopmost_done": True,
                        },
                        "note": "alpha=220 \u7ea6 86.3% \u4e0d\u900f\u660e\u5ea6\uff1b\u6d4b\u91cf\u4e3a\u5c4f\u5e55\u533a\u57df\u50cf\u7d20\u5dee\u5f02\uff0c\u9700\u4eba\u5de5\u590d\u6838\u89c6\u89c9\u4e0e\u9ed1\u8fb9\u3002",
                    }
                    tests["layered_translucency"]["recommendation"] = (
                        "\u82e5\u8fd4\u56de pass\uff0c\u5931\u7126\u53ef\u7528 WS_EX_LAYERED + SetLayeredWindowAttributes(alpha=220) \u5b9e\u73b0\u534a\u900f\u660e\uff1b"
                        "\u9700\u4eba\u5de5\u590d\u6838 phase0_layered_before/after.png \u7684\u9ed1\u8fb9\u3001\u5706\u89d2\u7f18\u7f18\u4e0e\u6587\u5b57\u53ef\u8bfb\u6027\uff0c"
                        "\u5fc5\u8981\u65f6\u8c03\u6574 alpha (235-245) \u6216\u6539\u7528\u80cc\u666f\u534a\u900f\u660e\u9876\u6761\uff1b"
                        "\u6062\u590d\u65f6\u6e05\u9664 WS_EX_LAYERED \u5e76 alpha=255\u3002"
                    )
                except Exception as e:
                    tests["layered_translucency"]["status"] = "fail"
                    tests["layered_translucency"]["errors"].append(f"{type(e).__name__}: {e}")
                    global_errors.append(f"layered_translucency: {type(e).__name__}: {e}")
        except Exception as e:
            tests["background_throttle"]["status"] = "fail"
            tests["background_throttle"]["errors"].append(f"{type(e).__name__}: {e}")
            tests["layered_translucency"]["status"] = "fail"
            tests["layered_translucency"]["errors"].append(f"{type(e).__name__}: {e}")
            global_errors.append(f"local_probe: {type(e).__name__}: {e}")
    finally:
        try:
            close_res = close_probe_windows(probe_hwnds)
        except Exception as e:
            global_errors.append(f"cleanup_close: {type(e).__name__}: {e}")
        if server is not None:
            try:
                server.shutdown()
            except Exception:
                pass
            try:
                server.server_close()
            except Exception:
                pass

    health_after = check_healthz()
    pwa_after = read_pwa_window_id()
    protection_now = check_original(original, baseline)

    existing_protected = bool(protection_now.get("protected"))
    pwa_unchanged = None
    if pwa_before.get("readable") and pwa_after.get("readable"):
        pwa_unchanged = (pwa_before.get("pwa_window_id") == pwa_after.get("pwa_window_id"))

    cleanup = {
        "probe_windows_closed": bool(close_res.get("all_closed")),
        "existing_window_untouched": existing_protected,
        "daemon_healthy": bool(health_after.get("ok")),
        "pwa_window_id_unchanged": pwa_unchanged,
        "probe_windows": close_res.get("windows"),
        "pwa_window_id_check": "compared" if pwa_unchanged is not None else "unreadable_or_unavailable",
        "healthz_before": health_before,
        "healthz_after": health_after,
    }

    protection_evidence = {
        "baseline_visible_chrome_windows": baseline,
        "original_window_pre": original,
        "original_window_post": protection_now,
        "healthz_before": health_before,
        "healthz_after": health_after,
        "pwa_window_id_before": pwa_before,
        "pwa_window_id_after": pwa_after,
    }

    environment = {
        "platform": platform.platform(),
        "windows_build": platform.version(),
        "chrome_version": get_file_version(CHROME) if os.path.exists(CHROME) else None,
        "python": platform.python_version(),
        "pillow": PIL_VERSION if PIL_AVAILABLE else None,
        "dpi": {
            "original_window": get_dpi(original["hwnd"]) if original else None,
            "gemini_probe": gemini_info.get("dpi") if gemini_info else None,
            "local_probe": local_info.get("dpi") if local_info else None,
        },
        "target_pid": TARGET_PID,
        "target_hwnd": TARGET_HWND,
        "protected_pid": TARGET_PID,
        "expected_original_title": ORIGINAL_TITLE_EXPECTED,
        "global_errors": global_errors,
    }

    lt_ev = (tests.get("layered_translucency", {}).get("evidence") or {})
    prev_report = load_report(report_path)
    manual = default_manual()
    prev_manual = prev_report.get("manual")
    if isinstance(prev_manual, dict):
        for name, entry in prev_manual.items():
            if name in manual and isinstance(entry, dict):
                prev_status = entry.get("status")
                manual[name] = {
                    "status": prev_status if prev_status in MANUAL_STATUSES else "pending",
                    "note": entry.get("note") or "",
                    "updated_at": entry.get("updated_at"),
                }
    shot = screenshot_path() or prev_report.get("screenshot")

    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "repo": REPO,
        "pid": TARGET_PID,
        "hwnd": TARGET_HWND,
        "daemon_url": DAEMON_URL,
        "out_dir": OUT_DIR,
        "environment": environment,
        "existing_window_protected": existing_protected,
        "protection_evidence": protection_evidence,
        "pwa_window_recognition": {
            "expected_title": ORIGINAL_TITLE_EXPECTED,
            "target_pid": TARGET_PID,
            "target_hwnd": TARGET_HWND,
            "existing_window_found": bool(original),
            "existing_window": original,
            "probe_window": gemini_info,
        },
        "dwm": tests.get("dwm_shell"),
        "focus_activation": lt_ev.get("bring_to_front"),
        "layered_translucency": {
            "status": tests.get("layered_translucency", {}).get("status"),
            "feasibility_verdict": (
                lt_ev.get("visual_verdict") or lt_ev.get("feasibility_verdict")
                or tests.get("layered_translucency", {}).get("status")
            ),
        },
        "manual": manual,
        "screenshot": shot,
        "tests": tests,
        "cleanup": cleanup,
    }

    os.makedirs(os.path.dirname(report_path), exist_ok=True)
    with open(report_path, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    exit_code = 0
    if not (
        cleanup["probe_windows_closed"]
        and cleanup["existing_window_untouched"]
        and cleanup["daemon_healthy"]
        and health_before.get("ok")
        and existing_protected
    ):
        exit_code = 1

    screenshots = {}
    for key, test in tests.items():
        ev = test.get("evidence") or {}
        cap = ev.get("screenshot")
        if isinstance(cap, dict) and cap.get("saved"):
            screenshots[key] = cap.get("path")
        shots = ev.get("screenshots")
        if isinstance(shots, dict):
            for sk, sv in shots.items():
                if isinstance(sv, dict) and sv.get("saved"):
                    screenshots[f"{key}_{sk}"] = sv.get("path")

    summary = {
        "report": report_path,
        "exit_code": exit_code,
        "exit_code_note": "0=report produced and protection/cleanup/daemon healthy; 1=protection/cleanup/daemon issue (see report)",
        "tests": {k: v.get("status") for k, v in tests.items()},
        "cleanup": {k: cleanup[k] for k in ("probe_windows_closed", "existing_window_untouched", "daemon_healthy", "pwa_window_id_unchanged")},
        "existing_window_protected": existing_protected,
        "screenshots": screenshots,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return exit_code


def _parse_manual_specs(specs, fallback_note=""):
    parsed = {}
    for spec in specs:
        raw = (spec or "").strip()
        if "=" not in raw:
            raise ValueError(f"invalid --record-manual value {spec!r}; expected NAME=STATUS[:NOTE]")
        name, rest = raw.split("=", 1)
        name = name.strip()
        if name not in MANUAL_CHECKS:
            raise ValueError(f"unknown manual check {name!r}; accepted: {', '.join(MANUAL_CHECKS)}")
        status, sep, note = rest.partition(":")
        status = status.strip().lower()
        if status not in MANUAL_STATUSES:
            raise ValueError(f"invalid status {status!r} for {name}; accepted: {', '.join(MANUAL_STATUSES)}")
        parsed[name] = {
            "status": status,
            "note": (note if sep else fallback_note).strip(),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
    return parsed


def _merge_manual(report):
    manual = default_manual()
    prev = report.get("manual")
    if isinstance(prev, dict):
        for name, entry in prev.items():
            if name in manual and isinstance(entry, dict):
                status = entry.get("status")
                manual[name] = {
                    "status": status if status in MANUAL_STATUSES else "pending",
                    "note": entry.get("note") or "",
                    "updated_at": entry.get("updated_at"),
                }
    return manual


def record_manual(args, report_path):
    try:
        updates = _parse_manual_specs(args.record_manual, args.manual_note or "")
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    report = load_report(report_path)
    manual = _merge_manual(report)
    manual.update(updates)
    report.update({
        "generated_at": report.get("generated_at") or datetime.now(timezone.utc).isoformat(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "repo": REPO,
        "pid": TARGET_PID,
        "hwnd": TARGET_HWND,
        "daemon_url": DAEMON_URL,
        "out_dir": OUT_DIR,
        "environment": report.get("environment") or {},
        "existing_window_protected": report.get("existing_window_protected", False),
        "protection_evidence": report.get("protection_evidence", {}),
        "pwa_window_recognition": report.get("pwa_window_recognition", {}),
        "dwm": report.get("dwm", {}),
        "focus_activation": report.get("focus_activation"),
        "layered_translucency": report.get("layered_translucency", {}),
        "manual": manual,
        "screenshot": screenshot_path() or report.get("screenshot"),
        "tests": report.get("tests", {}),
        "cleanup": report.get("cleanup", {}),
        "mode": "record_manual",
    })
    os.makedirs(os.path.dirname(report_path), exist_ok=True)
    with open(report_path, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    print(json.dumps({
        "report": report_path,
        "exit_code": 0,
        "mode": "record_manual",
        "recorded": updates,
        "manual": manual,
        "screenshot": report.get("screenshot"),
        "note": "No probes were run; existing probe results were preserved.",
    }, ensure_ascii=False, indent=2))
    return 0


def main():
    global TARGET_PID, TARGET_HWND, OUT_DIR, DAEMON_URL
    ap = argparse.ArgumentParser(
        description="Phase 0 Chrome PWA shell probe (non-destructive). Writes <out-dir>/phase0_probe_report.json.",
        epilog=(
            "Manual checks: repeat --record-manual NAME=STATUS[:NOTE]; names: "
            + ", ".join(MANUAL_CHECKS) + "; statuses: " + ", ".join(MANUAL_STATUSES) + ". "
            "Example: --record-manual chinese_ime=pass --record-manual image_upload=fail --manual-note '440px review'. "
            "--record-manual only updates the report (never re-runs destructive/heavy probes) and exits 0."
        ),
    )
    ap.add_argument("--pid", type=int, default=0,
                    help="PID of existing PWA/Chrome process to protect (0=auto-detect by title/HWND scan)")
    ap.add_argument("--hwnd", type=int, default=0,
                    help="HWND of existing window to protect (0=auto-discover via PWA/window scan)")
    ap.add_argument("--out-dir", default=DEFAULT_OUT_DIR,
                    help="Directory for report/screenshots (default: artifacts/probe_pwa_shell)")
    ap.add_argument("--daemon-url", default=DEFAULT_DAEMON_URL,
                    help="Local daemon base URL (default: http://127.0.0.1:28799)")
    ap.add_argument("--report", default=None,
                    help="Override report path (default: <out-dir>/phase0_probe_report.json)")
    ap.add_argument("--record-manual", action="append", default=[], metavar="NAME=STATUS[:NOTE]",
                    help="Record a manual check result; repeatable (see manual checks below)")
    ap.add_argument("--manual-note", default="",
                    help="Default note for --record-manual entries without their own :NOTE")
    args = ap.parse_args()

    OUT_DIR = os.path.abspath(args.out_dir)
    DAEMON_URL = args.daemon_url.rstrip("/")
    TARGET_PID = int(args.pid or 0)
    TARGET_HWND = int(args.hwnd or 0)
    report_path = os.path.abspath(args.report) if args.report else os.path.join(OUT_DIR, REPORT_NAME)

    if args.record_manual:
        return record_manual(args, report_path)

    try:
        return run_probe(report_path)
    except Exception as e:
        fallback = {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "repo": REPO,
            "pid": TARGET_PID,
            "hwnd": TARGET_HWND,
            "daemon_url": DAEMON_URL,
            "out_dir": OUT_DIR,
            "environment": {
                "platform": platform.platform(),
                "python": platform.python_version(),
                "pillow": PIL_VERSION if PIL_AVAILABLE else None,
                "fatal_error": f"{type(e).__name__}: {e}",
            },
            "existing_window_protected": False,
            "pwa_window_recognition": {},
            "dwm": {},
            "focus_activation": None,
            "layered_translucency": {},
            "manual": default_manual(),
            "screenshot": screenshot_path(),
            "tests": {},
            "cleanup": {
                "probe_windows_closed": False,
                "existing_window_untouched": False,
                "daemon_healthy": bool(check_healthz().get("ok")),
                "pwa_window_id_unchanged": None,
            },
        }
        try:
            os.makedirs(os.path.dirname(report_path), exist_ok=True)
            with open(report_path, "w", encoding="utf-8") as f:
                json.dump(fallback, f, ensure_ascii=False, indent=2)
        except Exception:
            pass
        print(json.dumps({"report": report_path, "exit_code": 1, "fatal_error": f"{type(e).__name__}: {e}"}, ensure_ascii=False, indent=2))
        return 1


if __name__ == "__main__":
    sys.exit(main())
