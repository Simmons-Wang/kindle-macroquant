#!/usr/bin/env python3
"""Render data/dashboard.json into a 600x800 16-level grayscale PNG for a Kindle (8th gen, 167 ppi).

Layout: header · regime/alert banner · previous-session review · date-grouped event table
        (Date | Time GMT/EST | Category | Event / Catalyst | Consensus / Notes) · levels strip · footer.

Usage: python3 render/render.py [--data data/dashboard.json] [--out out]
Writes out/dashboard.png, out/dashboard.html and out/meta.txt.
Auto-shrinks the type scale until everything fits on one screen; exits 2 if it cannot.
Uses Playwright when installed, and falls back to local Chromium/Chrome via CDP otherwise.
"""
import argparse
import base64
import datetime as dt
import html
import json
import os
import pathlib
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.request
from zoneinfo import ZoneInfo

from PIL import Image

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None

W, H = 600, 800
FOOTER_H = 14            # bottom strip left for the Kindle's own battery / fetch-time overlay
LDN = ZoneInfo("Europe/London")
NY = ZoneInfo("America/New_York")

# Publishing schedule (London time) — keep in sync with the Gemini scheduled tasks.
#   Mon–Fri: full AM 06:06, LIVE every 2h 08:36–22:36, full PM 21:36 (Mon–Thu).
#   Sat: none.  Sun: full PM 21:36.
def runs_for(day):
    """List of (hh, mm) run start times (London) on a given date."""
    wd = day.weekday()
    if wd <= 4:
        runs = [(6, 6)] + [(h, 36) for h in range(8, 23, 2)]
        if wd <= 3:
            runs.append((21, 36))
    elif wd == 6:
        runs = [(21, 36)]
    else:
        runs = []
    return sorted(runs)


FETCH_LAG_MIN = 25       # Kindle wakes this long after a scheduled run starts (buffer for approx trigger + Actions render)


# Monochrome stand-ins for the colour dots: shape + label
CATS = {
    "CB":   ("■", "Central Bank"),
    "ECO":  ("○", "Economic"),
    "EARN": ("◐", "Earnings"),
    "RISK": ("▲", "Systemic Risk"),
}


def esc(s):
    return html.escape(str(s), quote=False)


CSS = """
:root{--s:1}
*{box-sizing:border-box;margin:0;padding:0}
html,body{width:600px;height:800px;background:#fff;color:#000;overflow:hidden}
body{font-family:'DejaVu Sans Condensed','DejaVu Sans',sans-serif;font-size:calc(10.6px*var(--s));
  line-height:1.2;-webkit-font-smoothing:antialiased}
#root{padding:0 6px}
.hdr{background:#000;color:#fff;margin:0 -6px;padding:4px 6px 3px;display:flex;justify-content:space-between;align-items:baseline}
.hdr .t{font-family:'DejaVu Sans',sans-serif;font-weight:700;font-size:14.5px;letter-spacing:.6px;white-space:nowrap}
.hdr .r{font-weight:700;font-size:10.6px;white-space:nowrap}
.ban{padding:calc(3px*var(--s)) 0 calc(3px*var(--s));border-bottom:2px solid #000}
.ban .rg{font-size:calc(10.2px*var(--s))}
.ban .al{margin-top:2px;font-weight:700;border:2px solid #000;padding:1px 4px}
table.bd{border-collapse:collapse;width:100%;table-layout:fixed;margin-top:1px}
.bd th{text-align:left;font-weight:400;font-size:calc(9.2px*var(--s));color:#000;padding:calc(3px*var(--s)) 3px 2px;
  border-bottom:1.5px solid #000;white-space:nowrap}
.bd td{padding:calc(2.6px*var(--s)) 3px;vertical-align:top;border-bottom:1px solid #8a8a8a}
.bd tr.g0 td{border-top:1.5px solid #000}
.bd td.dt{font-weight:700;border-bottom:1.5px solid #000}
.bd td.dt .tg{display:block;font-weight:400;font-size:calc(9.2px*var(--s))}
.bd td.tm{font-variant-numeric:tabular-nums}
.bd td.tm b{display:block}
.bd td.tm span{font-size:calc(9.2px*var(--s))}
.bd td.ct i{font-style:normal;font-family:'DejaVu Sans',sans-serif;margin-right:2px}
.bd td.ev{font-weight:700}
.bd tr.h td.ev{text-decoration:underline;text-decoration-thickness:1.5px;text-underline-offset:2px}
.bd tr.h td.ev:after{content:' ★';font-family:'DejaVu Sans',sans-serif}
.bd td.nt{font-size:calc(10.2px*var(--s))}
.sl{margin-top:calc(5px*var(--s));display:flex;align-items:center;gap:6px;font-weight:700;
  font-size:calc(9.2px*var(--s));letter-spacing:.5px}
.sl span{background:#000;color:#fff;padding:1px 5px}
.rv td.ev i{font-style:normal;font-family:'DejaVu Sans',sans-serif;font-weight:400;margin-right:3px}
.rv td.ac{font-size:calc(10.2px*var(--s))}
.lv{margin-top:calc(4px*var(--s));border-top:2px solid #000;padding-top:2px}
.lv div{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;font-size:calc(10px*var(--s))}
.lv b{display:inline-block;width:calc(40px*var(--s))}
.foot{position:absolute;left:6px;bottom:0;height:14px;font-size:8px;line-height:14px;width:400px;white-space:nowrap;overflow:hidden}
"""


def tz_labels(session_date):
    """('GMT','EST') or ('BST','EDT') etc. for the session date."""
    noon = dt.datetime(session_date.year, session_date.month, session_date.day, 12, tzinfo=dt.timezone.utc)
    return noon.astimezone(LDN).tzname(), noon.astimezone(NY).tzname()


def parse_session(s):
    try:
        return dt.datetime.strptime(s.title(), "%a %d %b %Y").date()
    except ValueError:
        return dt.date.today()


def build_html(d):
    s = d["summary"]
    gen = dt.datetime.fromisoformat(d["generated_utc"].replace("Z", "+00:00")).astimezone(LDN)
    gen_s = gen.strftime("%a %H:%M ") + gen.tzname()
    lz, nz = tz_labels(parse_session(d["session"]))

    rows = [f'<colgroup><col style="width:12.5%"><col style="width:11%"><col style="width:14%">'
            f'<col style="width:28.5%"><col></colgroup>',
            f'<tr><th>Date</th><th>{lz} / {nz}</th><th>Category</th><th>Event / Catalyst</th>'
            f'<th>Consensus / Notes</th></tr>']
    for g in d["board"]:
        n = len(g["rows"])
        tag = f'<span class="tg">({esc(g["tag"])})</span>' if g.get("tag") else ""
        for i, r in enumerate(g["rows"]):
            cls = ["g0"] if i == 0 else []
            if r.get("imp") == "H":
                cls.append("h")
            sym, label = CATS.get(r["cat"].upper(), ("·", r["cat"]))
            date_s = esc(g["date"]).replace(", ", ",<br>").replace(" ", "&nbsp;")
            date_td = f'<td class="dt" rowspan="{n}">{date_s}{tag}</td>' if i == 0 else ""
            ny = f'<span>{esc(r["ny"])}</span>' if r.get("ny") else ""
            rows.append(
                f'<tr class="{" ".join(cls)}">{date_td}'
                f'<td class="tm"><b>{esc(r["ldn"])}</b>{ny}</td>'
                f'<td class="ct"><i>{sym}</i>{esc(label)}</td>'
                f'<td class="ev">{esc(r["event"])}</td>'
                f'<td class="nt">{esc(r.get("notes", ""))}</td></tr>')

    review = ""
    rv = d.get("review") or {}
    if rv.get("rows"):
        has_when = any(r.get("when") for r in rv["rows"])
        if has_when:
            rr = ['<colgroup><col style="width:11%"><col style="width:24%"><col style="width:27%"><col></colgroup>',
                  '<tr><th>When</th><th>Event</th><th>Actual vs Consensus</th><th>Market Impact</th></tr>']
        else:
            rr = ['<colgroup><col style="width:27%"><col style="width:30%"><col></colgroup>',
                  '<tr><th>Event</th><th>Actual vs Consensus</th><th>Market Impact</th></tr>']
        for r in rv["rows"]:
            sym = CATS.get(r.get("cat", "").upper(), ("·", ""))[0]
            cls = ' class="h"' if r.get("imp") == "H" else ""
            when = f'<td class="tm"><b>{esc(r.get("when", ""))}</b></td>' if has_when else ""
            rr.append(f'<tr{cls}>{when}<td class="ev"><i>{sym}</i>{esc(r["event"])}</td>'
                      f'<td class="ac">{esc(r.get("result", ""))}</td>'
                      f'<td class="nt">{esc(r.get("impact", ""))}</td></tr>')
        review = (f'<div class="sl"><span>REVIEW · {esc(rv.get("date", "PREVIOUS SESSION")).upper()}</span>'
                  f'event → market impact</div><table class="bd rv">{"".join(rr)}</table>')

    lv = "".join(f'<div><b>{esc(x["k"])}</b>{esc(x["v"])}</div>' for x in d.get("levels", []))

    return f"""<!doctype html><html><head><meta charset="utf-8"><style>{CSS}</style></head><body>
<div id="root">
 <div class="hdr"><span class="t">MACROQUANT INTELLIGENCE</span>
  <span class="r">{esc(d['session'])} · {esc(d.get('edition',''))} · {esc(gen_s)}</span></div>
 <div class="ban"><div class="rg">{esc(s['regime'])}</div><div class="al">▲ {esc(s['alert'])}</div></div>
 {review}
 <div class="sl"><span>CALENDAR · THIS WEEK + NEXT</span>times {lz} / {nz}</div>
 <table class="bd">{''.join(rows)}</table>
 <div class="lv">{lv}</div>
</div>
<div class="foot">■ CB ○ Econ ◐ Earn ▲ Risk · ★ high impact · n/v = not verified · sources in repo</div>
</body></html>"""


def next_fetch_epoch(now_utc):
    """Start of the next scheduled run after now (London) + FETCH_LAG_MIN, as a UTC epoch."""
    now_l = now_utc.astimezone(LDN)
    for add in range(0, 8):
        day = (now_l + dt.timedelta(days=add)).date()
        for hh, mm in runs_for(day):
            start = dt.datetime(day.year, day.month, day.day, hh, mm, tzinfo=LDN)
            if start > now_l:  # the NEXT run, never the run that is publishing right now
                return int((start + dt.timedelta(minutes=FETCH_LAG_MIN)).timestamp())
    return int((now_utc + dt.timedelta(hours=12)).timestamp())


def _render_playwright(doc, png_tmp):
    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page(viewport={"width": W, "height": H}, device_scale_factor=1)
        pg.set_content(doc, wait_until="load")
        s, fitted, h = 1.32, False, 0  # grow type when there is room, shrink until it fits
        while s >= 0.80:
            pg.evaluate(f"document.documentElement.style.setProperty('--s','{s:.2f}')")
            h = pg.evaluate("document.getElementById('root').scrollHeight")
            if h <= H - FOOTER_H:
                fitted = True
                break
            s -= 0.02
        pg.screenshot(path=str(png_tmp), clip={"x": 0, "y": 0, "width": W, "height": H})
        b.close()
    return s, h, fitted


def _render_cdp(doc, png_tmp):
    """Zero-dependency headless Chromium renderer via Chrome DevTools Protocol."""
    chrome = shutil.which("chromium") or shutil.which("google-chrome") or shutil.which("chromium-browser")
    if not chrome:
        raise RuntimeError("Neither playwright nor chromium/google-chrome is available")
    with socket.socket() as sock_probe:
        sock_probe.bind(("127.0.0.1", 0))
        port = sock_probe.getsockname()[1]
    tmpdir = tempfile.mkdtemp(prefix="mq_chrome_")
    html_path = os.path.join(tmpdir, "dashboard.html")
    pathlib.Path(html_path).write_text(doc, encoding="utf-8")
    proc = subprocess.Popen(
        [chrome, "--headless=new", "--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage",
         f"--remote-debugging-port={port}", f"--user-data-dir={tmpdir}/profile",
         f"--window-size={W},{H}", "--hide-scrollbars", f"file://{html_path}"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        ws_url = None
        for _ in range(50):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/json", timeout=1) as r:
                    for t in json.loads(r.read().decode()):
                        if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                            ws_url = t["webSocketDebuggerUrl"]
                            break
                if ws_url:
                    break
            except Exception:
                time.sleep(0.1)
        if not ws_url:
            raise RuntimeError("Chromium CDP endpoint did not start")

        host_port, path = ws_url.replace("ws://", "").split("/", 1)
        host, p_str = host_port.split(":")
        sock = socket.create_connection((host, int(p_str)), timeout=20)
        key = base64.b64encode(os.urandom(16)).decode()
        sock.sendall((
            f"GET /{path} HTTP/1.1\r\nHost: {host_port}\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        ).encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            buf += sock.recv(4096)
        rem = buf.split(b"\r\n\r\n", 1)[1]

        def recv_exact(n):
            nonlocal rem
            while len(rem) < n:
                chunk = sock.recv(65536)
                if not chunk:
                    raise EOFError("WebSocket closed")
                rem += chunk
            out_b, rem = rem[:n], rem[n:]
            return out_b

        def ws_send(obj):
            data = json.dumps(obj).encode()
            mask = os.urandom(4)
            hdr = bytearray([0x81])
            n = len(data)
            if n < 126:
                hdr.append(0x80 | n)
            elif n < 65536:
                hdr.append(0x80 | 126)
                hdr += struct.pack("!H", n)
            else:
                hdr.append(0x80 | 127)
                hdr += struct.pack("!Q", n)
            hdr += mask
            sock.sendall(bytes(hdr) + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

        def ws_recv():
            chunks = []
            while True:
                b1, b2 = recv_exact(2)
                fin = bool(b1 & 0x80)
                opcode = b1 & 0x0F
                n = b2 & 0x7F
                if n == 126:
                    n = struct.unpack("!H", recv_exact(2))[0]
                elif n == 127:
                    n = struct.unpack("!Q", recv_exact(8))[0]
                payload = recv_exact(n)
                if opcode in (0x01, 0x00):
                    chunks.append(payload)
                    if fin:
                        return json.loads(b"".join(chunks).decode())
                elif opcode == 0x08:
                    raise EOFError("WebSocket closed by Chromium")

        mid = 0
        def cdp(method, params=None):
            nonlocal mid
            mid += 1
            ws_send({"id": mid, "method": method, "params": params or {}})
            while True:
                msg = ws_recv()
                if msg.get("id") == mid:
                    if "error" in msg:
                        raise RuntimeError(f"CDP error: {msg['error']}")
                    return msg.get("result", {})

        cdp("Emulation.setDeviceMetricsOverride", {"width": W, "height": H, "deviceScaleFactor": 1, "mobile": False})
        for _ in range(30):
            st = cdp("Runtime.evaluate", {"expression": "document.readyState", "returnByValue": True})
            if st.get("result", {}).get("value") == "complete":
                break
            time.sleep(0.05)

        s, fitted, h = 1.32, False, 0
        while s >= 0.80:
            cdp("Runtime.evaluate", {"expression": f"document.documentElement.style.setProperty('--s','{s:.2f}')"})
            res = cdp("Runtime.evaluate", {"expression": "document.getElementById('root').scrollHeight", "returnByValue": True})
            h = int(res["result"]["value"])
            if h <= H - FOOTER_H:
                fitted = True
                break
            s -= 0.02

        shot = cdp("Page.captureScreenshot", {"format": "png", "clip": {"x": 0, "y": 0, "width": W, "height": H, "scale": 1}})
        pathlib.Path(png_tmp).write_bytes(base64.b64decode(shot["data"]))
        sock.close()
        return s, h, fitted
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except Exception:
            proc.kill()
        shutil.rmtree(tmpdir, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default="data/dashboard.json")
    ap.add_argument("--out", default="out")
    ap.add_argument("--no-history", action="store_true", help="do not snapshot into data/history (tests)")
    a = ap.parse_args()
    d = json.loads(pathlib.Path(a.data).read_text(encoding="utf-8"))
    out = pathlib.Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    doc = build_html(d)
    (out / "dashboard.html").write_text(doc, encoding="utf-8")

    png_tmp = out / "_raw.png"
    if sync_playwright is not None:
        s, h, fitted = _render_playwright(doc, png_tmp)
    else:
        s, h, fitted = _render_cdp(doc, png_tmp)

    img = Image.open(png_tmp).convert("L")
    img = img.point(lambda v: min(255, round(v / 17) * 17))  # 16 grey levels, no dithering
    img = img.rotate(180)  # rotated 180° for upside-down Kindle orientation
    img.save(out / "dashboard.png", optimize=True)
    png_tmp.unlink()

    now = dt.datetime.now(dt.timezone.utc)
    (out / "meta.txt").write_text(
        f"GENERATED_EPOCH={int(now.timestamp())}\nNEXT_FETCH_EPOCH={next_fetch_epoch(now)}\n"
        f"LDN_OFFSET_S={int(now.astimezone(LDN).utcoffset().total_seconds())}\n"
        f"SESSION={d['session']}\nEDITION={d.get('edition','')}\nSCALE={s:.2f}\n", encoding="ascii", errors="replace")
    print(f"scale={s:.2f} content_h={h} fitted={fitted}")
    if not fitted:
        print("ERROR: content does not fit on one screen even at 0.80 scale — shorten text.", file=sys.stderr)
        sys.exit(2)
    if not a.no_history:  # append this edition to the SQLite history (data/history); never block publishing
        try:
            sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
            import history
            snap = history.save(d)
            stats = history.build()
            print(f"history: {'snapshot ' + snap.name if snap else 'unchanged'}; db {stats}")
        except Exception as e:  # noqa: BLE001
            print(f"WARNING: history update failed: {e}", file=sys.stderr)


if __name__ == "__main__":
    main()
