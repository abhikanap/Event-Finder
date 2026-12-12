"""Real-browser check of the Event Finder app in headless Chrome.

    .venv/bin/python scripts/ui_check.py [--out runs/ui_check] [--keep-db]
    .venv/bin/python scripts/ui_check.py --has-chrome      # exit 0 if Chrome/Chromium is found, else 1

Starts its own `streamlit run app.py` on a free port with a temp database and runs dir, opens every page in headless
Chrome, saves a full-page screenshot to runs/ui_check/<page>.png and fails (exit 1) on any Streamlit exception box,
uncaught JS exception or console error. It stops only the Streamlit and Chrome processes it started (by PID).

No extra dependency: it speaks the Chrome DevTools Protocol over `websockets`, which Streamlit already installs.
Set CHROME=/path/to/chrome to choose the browser.
"""
from __future__ import annotations

import base64
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from websockets.sync.client import connect

ROOT = Path(__file__).resolve().parents[1]
PAGES = ["discover", "agent", "favorites", "assistant", "people", "meetups", "profile", "observability"]
VIEWPORT = (1440, 1000)
CHROME_CANDIDATES = [
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome",
]


def find_chrome():
    for candidate in [os.getenv("CHROME", "")] + CHROME_CANDIDATES:
        if candidate and (Path(candidate).is_file() or shutil.which(candidate)):
            return shutil.which(candidate) or candidate
    return None


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_http(url, seconds):
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as r:
                return r.read()
        except Exception:
            time.sleep(0.3)
    raise TimeoutError(url)


class CDP:
    """Minimal synchronous DevTools client: send() waits for its reply and buffers events."""

    def __init__(self, ws):
        self.ws = ws
        self.next_id = 0
        self.events = []

    def send(self, method, **params):
        self.next_id += 1
        self.ws.send(json.dumps({"id": self.next_id, "method": method, "params": params}))
        while True:
            msg = json.loads(self.ws.recv(timeout=60))
            if msg.get("id") == self.next_id:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error']}")
                return msg.get("result", {})
            if "method" in msg:
                self.events.append(msg)

    def js(self, expression):
        return self.send("Runtime.evaluate", expression=expression, returnByValue=True)["result"].get("value")

    def drain(self, seconds):
        deadline = time.time() + seconds
        while time.time() < deadline:
            try:
                msg = json.loads(self.ws.recv(timeout=max(0.05, deadline - time.time())))
            except TimeoutError:
                break
            if "method" in msg:
                self.events.append(msg)


def errors_from(events):
    """Console errors and uncaught exceptions, minus Streamlit's harmless deep-link probes and favicon 404s."""
    found = []
    for e in events:
        m, p = e["method"], e.get("params", {})
        if m == "Runtime.exceptionThrown":
            d = p.get("exceptionDetails", {})
            found.append("exception: " + (d.get("exception", {}).get("description") or d.get("text", ""))[:300])
        elif m == "Runtime.consoleAPICalled" and p.get("type") == "error":
            found.append("console: " + " ".join(str(a.get("value", a.get("description", ""))) for a in p.get("args", []))[:300])
        elif m == "Log.entryAdded" and p.get("entry", {}).get("level") == "error":
            entry = p["entry"]
            url = entry.get("url", "")
            if "favicon" in url or ("/_stcore/" in url and "404" in entry.get("text", "")):
                continue
            found.append(f"log: {entry.get('text', '')[:200]} {url}")
    return found


def wait_for_streamlit(cdp):
    """Wait until the app shell is up and the script run has finished (no running-status widget, no skeletons)."""
    cdp.drain(1.5)
    for _ in range(120):
        state = cdp.js("""(() => ({
            app: !!document.querySelector('[data-testid="stApp"]'),
            running: !!document.querySelector('[data-testid="stStatusWidget"]'),
            skeleton: !!document.querySelector('[data-testid="stSkeleton"]'),
        }))()""") or {}
        if state.get("app") and not state.get("running") and not state.get("skeleton"):
            break
        cdp.drain(0.5)
    cdp.drain(1.5)  # maps and charts paint a little after the run ends


def screenshot(cdp, path):
    """Streamlit scrolls inside its main container, so grow the viewport to the content height before capturing."""
    height = cdp.js("""(() => { const m = document.querySelector('[data-testid="stMain"]') ||
        document.querySelector('section.main') || document.body;
        return Math.max(m.scrollHeight, document.body.scrollHeight); })()""") or VIEWPORT[1]
    height = int(min(max(height, VIEWPORT[1]), 8000))
    cdp.send("Emulation.setDeviceMetricsOverride", width=VIEWPORT[0], height=height, deviceScaleFactor=1, mobile=False)
    cdp.drain(0.8)
    data = cdp.send("Page.captureScreenshot", format="png")["data"]
    Path(path).write_bytes(base64.b64decode(data))
    cdp.send("Emulation.setDeviceMetricsOverride", width=VIEWPORT[0], height=VIEWPORT[1], deviceScaleFactor=1, mobile=False)


def stop(proc, name):
    if proc and proc.poll() is None:
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(5)
        print(f"stopped {name} (pid {proc.pid})")


def visit_pages(cdp, base, out):
    problems, warnings = [], []
    for domain in ("Page", "Runtime", "Log"):
        cdp.send(f"{domain}.enable")
    cdp.send("Emulation.setDeviceMetricsOverride", width=VIEWPORT[0], height=VIEWPORT[1], deviceScaleFactor=1,
             mobile=False)

    for name in PAGES:
        cdp.events.clear()
        t0 = time.time()
        cdp.send("Page.navigate", url=f"{base}/" + ("" if name == "discover" else name))
        wait_for_streamlit(cdp)
        exceptions = cdp.js("""[...document.querySelectorAll('[data-testid="stException"]')]
            .map(e => e.innerText.slice(0, 300))""") or []
        blank = cdp.js("""(() => { const m = document.querySelector('[data-testid="stMainBlockContainer"]') ||
            document.querySelector('[data-testid="stMain"]'); return !m || m.innerText.trim().length < 20; })()""")
        wide = cdp.js("document.documentElement.scrollWidth > window.innerWidth + 2")
        screenshot(cdp, out / f"{name}.png")
        errs = errors_from(cdp.events)
        print(f"{name:<14} {time.time() - t0:5.1f}s  exceptions={len(exceptions)} console_errors={len(errs)}"
              f"{'  BLANK' if blank else ''}{'  horizontal-overflow' if wide else ''}")
        problems += [f"{name}: streamlit exception: {e}" for e in exceptions]
        problems += [f"{name}: {e}" for e in errs]
        if blank:
            problems.append(f"{name}: page content is empty")
        if wide:
            warnings.append(f"{name}: page is wider than the viewport")
        if name == "discover":  # the map sits in a second tab: open it, let deck.gl paint, check for a canvas
            cdp.events.clear()
            clicked = cdp.js("""(() => { const t = [...document.querySelectorAll('[role="tab"]')]
                .find(e => e.innerText.trim() === 'Map'); if (t) t.click(); return !!t; })()""")
            cdp.drain(4)
            canvas = cdp.js("!!document.querySelector('[data-testid=\"stDeckGlJsonChart\"] canvas, canvas')")
            screenshot(cdp, out / "discover-map.png")
            errs = errors_from(cdp.events)
            print(f"{'discover-map':<14}        map_tab={clicked} canvas={canvas} console_errors={len(errs)}")
            problems += [f"discover-map: {e}" for e in errs]
            if not (clicked and canvas):
                problems.append("discover-map: Map tab or map canvas not found")
    return problems, warnings


def main(argv):
    chrome = find_chrome()
    if "--has-chrome" in argv:
        print(chrome or "Chrome/Chromium not found (set CHROME=...)")
        return 0 if chrome else 1
    if not chrome:
        print("SKIP: Chrome/Chromium not found (set CHROME=/path/to/chrome)")
        return 0
    out = Path(argv[argv.index("--out") + 1]) if "--out" in argv else ROOT / "runs" / "ui_check"
    out.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="event-finder-ui-check-"))
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    env = {**os.environ, "EVENT_FINDER_DB": str(tmp / "ui_check.db"), "EVENT_FINDER_RUNS_DIR": str(tmp / "runs"),
           "PYTHONPATH": str(ROOT)}
    env.pop("MLFLOW_TRACKING_URI", None)
    server = browser = None
    problems, warnings = [], []
    try:
        server_log = open(out / "streamlit.log", "w")
        server = subprocess.Popen(
            [sys.executable, "-m", "streamlit", "run", "app.py", "--server.port", str(port), "--server.headless", "true",
             "--server.address", "127.0.0.1", "--browser.gatherUsageStats", "false"],
            cwd=ROOT, env=env, stdout=server_log, stderr=subprocess.STDOUT)
        wait_http(f"{base}/_stcore/health", 60)
        print(f"streamlit pid {server.pid} on {base} (db {env['EVENT_FINDER_DB']})")

        profile = tmp / "chrome-profile"
        browser = subprocess.Popen(
            [chrome, "--headless=new", "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--no-first-run", "--no-default-browser-check",
             "--remote-debugging-port=0", f"--user-data-dir={profile}", f"--window-size={VIEWPORT[0]},{VIEWPORT[1]}",
             "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        port_file = profile / "DevToolsActivePort"
        for _ in range(100):
            if port_file.exists() and port_file.read_text().strip():
                break
            time.sleep(0.2)
        devtools = int(port_file.read_text().split()[0])
        targets = json.loads(wait_http(f"http://127.0.0.1:{devtools}/json/list", 20))
        page_ws = next(t["webSocketDebuggerUrl"] for t in targets if t["type"] == "page")
        with connect(page_ws, max_size=None, open_timeout=20) as ws:
            problems, warnings = visit_pages(CDP(ws), base, out)
    finally:
        stop(browser, "chrome")
        stop(server, "streamlit")
        if "--keep-db" not in argv:
            shutil.rmtree(tmp, ignore_errors=True)
    for w in warnings:
        print("WARN", w)
    for p in problems:
        print("PROBLEM", p)
    print(f"screenshots: {out}")
    print("ui_check: FAIL" if problems else f"ui_check: ok ({len(PAGES)} pages)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
