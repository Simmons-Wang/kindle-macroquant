#!/usr/bin/env python3
"""MacroQuant history store (SQLite).

Every published dashboard is kept as one JSON snapshot file (conflict-free, text) under
data/history/snapshots/YYYY/MM/<generated_utc>.json, and data/history/macroquant.db is rebuilt
deterministically from those files. render.py calls save() + build() after every successful render.

  python3 render/history.py save        # snapshot the current data/dashboard.json
  python3 render/history.py build       # rebuild data/history/macroquant.db from the snapshot files
  python3 render/history.py backfill    # one-off: snapshots from git history (needs a full clone)

Tables (see data/history/README.md): snapshots, review_rows, calendar_rows, levels_text, level_points,
events (one row per realised event, latest published version), schedule (one row per scheduled event).
"""
import argparse
import datetime as dt
import hashlib
import json
import os
import pathlib
import re
import sqlite3
import subprocess
import sys
from zoneinfo import ZoneInfo

ROOT = pathlib.Path(__file__).resolve().parent.parent
HIST = ROOT / "data" / "history"
SNAP = HIST / "snapshots"
DB = HIST / "macroquant.db"
LDN = ZoneInfo("Europe/London")
SCHEMA_VERSION = 2
CLAUDE_LAST_UTC = "2026-12-16T10:37:00Z"   # last edition published by the Claude pipeline; Gemini after this

MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
WD = {w: i for i, w in enumerate(["mon", "tue", "wed", "thu", "fri", "sat", "sun"])}


# ------------------------------------------------------------------ snapshots
def gen_dt(d):
    return dt.datetime.fromisoformat(d["generated_utc"].replace("Z", "+00:00")).astimezone(dt.timezone.utc)


def producer(d):
    """Which pipeline wrote snapshot d: an explicit 'producer' wins; Gemini editions carry
    'source_log' and are the only ones after the cutover; everything else is Claude."""
    p = d.get("producer") or (d.get("_meta") or {}).get("producer")
    if p:
        return str(p).lower()
    if "source_log" in d or gen_dt(d) > gen_dt({"generated_utc": CLAUDE_LAST_UTC}):
        return "gemini"
    return "claude"


def content_hash(d):
    x = {k: v for k, v in d.items() if k not in ("generated_utc", "_meta")}
    return hashlib.sha1(json.dumps(x, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def snap_path(d):
    g = gen_dt(d)
    return SNAP / f"{g:%Y}" / f"{g:%m}" / f"{g:%Y-%m-%dT%H-%M-%SZ}.json"


def all_snapshots():
    return sorted(SNAP.rglob("*.json"))


def save(d, meta=None):
    """Write a snapshot for dashboard dict d. Skips it if the content equals the latest snapshot."""
    p = snap_path(d)
    files = all_snapshots()
    last = files[-1] if files else None
    if last is not None and last != p:
        try:
            if content_hash(json.loads(last.read_text(encoding="utf-8"))) == content_hash(d):
                return None
        except (ValueError, OSError):
            pass
    p.parent.mkdir(parents=True, exist_ok=True)
    out = dict(d)
    if meta:
        out["_meta"] = meta
    p.write_text(json.dumps(out, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return p


# ------------------------------------------------------------------ dates
def parse_session(s):
    m = re.search(r"(\d{1,2})\s+([A-Za-z]{3})[A-Za-z]*\s+(\d{4})", s or "")
    if m and m[2].lower() in MONTHS:
        return dt.date(int(m[3]), MONTHS[m[2].lower()], int(m[1]))
    return None


def _nearest(day, months_years, ref):
    best = None
    for y, mo in months_years:
        try:
            c = dt.date(y, mo, day)
        except ValueError:
            continue
        if best is None or abs((c - ref).days) < abs((best - ref).days):
            best = c
    return best


def near_date(day, mon, ref):
    return _nearest(day, [(ref.year + k, mon) for k in (-1, 0, 1)], ref)


def parse_label_date(label, ref):
    """'Fri, Nov 13' | 'Fri 13 Nov · as of ..' | 'FRI 06 · NEXT SESSION' -> the date nearest ref."""
    if not label:
        return None
    t = label.lower()
    for m in re.finditer(r"\b([a-z]{3})[a-z]*\.?\s+(\d{1,2})\b", t):        # 'nov 13'
        if m[1] in MONTHS:
            return near_date(int(m[2]), MONTHS[m[1]], ref)
    for m in re.finditer(r"\b(\d{1,2})\s+([a-z]{3})", t):                   # '13 nov'
        if m[2] in MONTHS:
            return near_date(int(m[1]), MONTHS[m[2]], ref)
    m = re.match(r"\s*(mon|tue|wed|thu|fri|sat|sun)\w*\s+(\d{1,2})\b", t)   # 'fri 06' (no month)
    if m:
        cands = []
        for k in (-1, 0, 1):
            mo = ref.month + k
            y = ref.year + (mo - 1) // 12
            cands.append((y, (mo - 1) % 12 + 1))
        return _nearest(int(m[2]), cands, ref)
    m = re.match(r"\s*(mon|tue|wed|thu|fri|sat|sun)", t)                    # bare weekday
    if m:
        return weekday_on_or_before(WD[m[1]], ref)
    return None


def weekday_on_or_before(wd, base):
    return base - dt.timedelta(days=(base.weekday() - wd) % 7)


def review_event_date(when, base, ref=None):
    """Reviewed events have already happened, so a weekday resolves to the latest such day on or
    before the snapshot's own London date (ref), not the review label's date: a 'Tue 15–Wed 16'
    label has base Tue 15, and 'Wed 07:00' must be Wed 16, not the Wednesday before."""
    t = (when or "").lower()
    m = re.search(r"\b(mon|tue|wed|thu|fri|sat|sun)", t)
    if m:
        return weekday_on_or_before(WD[m[1]], ref or base), "weekday"
    return base, "review_date"


def event_key(name):
    return re.sub(r"[^a-z0-9]+", " ", (name or "").lower()).strip()


# ------------------------------------------------------------------ level parsing (best effort, conservative)
FX = {"EUR/USD": "EURUSD", "GBP/USD": "GBPUSD", "USD/JPY": "USDJPY", "AUD/USD": "AUDUSD",
      "USD/CAD": "USDCAD", "NZD/USD": "NZDUSD", "USD/CNH": "USDCNH", "USD/CHF": "USDCHF"}
RANGES = {"EURUSD": (0.8, 1.6), "GBPUSD": (1.0, 1.8), "USDJPY": (90, 200), "AUDUSD": (0.45, 0.95),
          "USDCAD": (1.1, 1.6), "NZDUSD": (0.4, 0.85), "USDCNH": (6, 8), "USDCHF": (0.6, 1.2),
          "DXY": (80, 125), "VIX": (9, 90), "VIX3M": (9, 90), "SKEW": (100, 200), "MOVE": (40, 250),
          "WTI": (25, 200), "BRENT": (25, 200), "GOLD": (1000, 10000)}
TENOR = {"2y": "2Y", "5y": "5Y", "10y": "10Y", "30y": "30Y"}
MKT = [(re.compile(r"\b(ust|us|treasur\w*)\b", re.I), "UST"), (re.compile(r"\bgilts?\b", re.I), "GILT"),
       (re.compile(r"\bbunds?\b", re.I), "BUND"), (re.compile(r"\bjgbs?\b", re.I), "JGB")]
AS_OF = re.compile(r"\s*\(([^)]{1,30})\)")


AS_OF_OK = re.compile(r"\d{1,2}:\d{2}|\bclose\b|\bcl\b|\b(mon|tue|wed|thu|fri|sat|sun)|open|early|asia|o/n|\bam\b|\bpm\b|"
                      r"gmt|ldn|fix|settle|fut", re.I)


def _as_of(text, end):
    m = AS_OF.match(text, end)
    return m[1].strip() if m and AS_OF_OK.search(m[1]) and not re.search(r"bp|%", m[1]) else None


def _ok(inst, v):
    lo, hi = RANGES.get(inst, (None, None))
    return lo is None or lo <= v <= hi


def parse_levels(k, text):
    """Yield (instrument, value, unit, approx, as_of_label, raw) from one free-text levels row."""
    out = []
    # a number that is not part of a range (1.0955-85, 104.65-105.31) or a % change; never a prefix of a longer number
    num = r"(~)?\s*(\d[\d,]*(?:\.\d+)?)(?![\d.,])(?!-\.?\d)(?!–\d)(?!\s*%)"
    for name, inst in FX.items():
        for m in re.finditer(re.escape(name) + r"\s*[:=]?\s*" + num, text):
            v = float(m[2].replace(",", ""))
            if _ok(inst, v):
                out.append((inst, v, None, int(bool(m[1])), _as_of(text, m.end()), m[0]))
    for m in re.finditer(r"\b(DXY|VIX3M|VIX|SKEW|MOVE)\b\s*[:=]?\s*" + num, text):
        inst = m[1].upper()
        v = float(m[3].replace(",", ""))
        if _ok(inst, v):
            out.append((inst, v, None, int(bool(m[2])), _as_of(text, m.end()), m[0]))
    for m in re.finditer(r"\b(WTI|Brent|Gold)\b[^$\d·|,;]{0,10}\$?\s*" + num, text, re.I):
        inst = m[1].upper()
        v = float(m[3].replace(",", ""))
        if _ok(inst, v):
            out.append((inst, v, "USD", int(bool(m[2])), _as_of(text, m.end()), m[0]))
    if k.upper() == "RATES":
        ctx = None
        pat = re.compile(r"(?P<pre>\b(?:UST|US|Treasur\w*|gilts?|Bunds?|JGBs?)\b\s*)?"
                         r"(?P<inst>2s10s|10Y\s+real|real\s+10Y|2Y|5Y|10Y|30Y)\b(?!\s+TIPS\s+auct)"
                         r"\s*[:=]?\s*(?P<ap>~)?\s*(?P<v>[+-]?\d+(?:\.\d+)?)(?![\d.])(?!-\.?\d)(?!–\d)\s*(?P<u>%|bp)?", re.I)
        pos = 0
        for m in pat.finditer(text):
            seg = text[pos:m.start()] + (m["pre"] or "")
            for rx, name in MKT:                       # latest market word seen so far sets the context
                for _ in rx.finditer(seg):
                    ctx = name
            pos = m.end()
            if ctx is None:
                continue
            inst_raw = m["inst"].lower().replace(" ", "")
            v = float(m["v"])
            if inst_raw == "2s10s":
                if ctx != "UST" or not (-200 <= v <= 300):
                    continue
                inst, unit = "UST2S10S", "bp"
            elif "real" in inst_raw:
                if ctx != "UST" or not (-3 <= v <= 5):
                    continue
                inst, unit = "UST10Y_REAL", "%"
            else:
                if m["u"] == "bp" or not (0 < v < 12):
                    continue
                inst, unit = ctx + TENOR[inst_raw], "%"
            out.append((inst, v, unit, int(bool(m["ap"])), _as_of(text, m.end()), m[0].strip()))
    return out


# ------------------------------------------------------------------ build
DDL = """
PRAGMA page_size=4096;
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE snapshots(
  snapshot_id INTEGER PRIMARY KEY, generated_utc TEXT NOT NULL UNIQUE, generated_ldn TEXT,
  session TEXT, session_date TEXT, edition TEXT, regime TEXT, alert TEXT,
  review_label TEXT, review_base_date TEXT, sources TEXT, source_commit TEXT, file TEXT, producer TEXT);
CREATE TABLE review_rows(
  snapshot_id INTEGER NOT NULL REFERENCES snapshots, pos INTEGER NOT NULL,
  event_date TEXT, date_method TEXT, when_label TEXT, cat TEXT, imp TEXT,
  event TEXT, event_key TEXT, result TEXT, impact TEXT, PRIMARY KEY(snapshot_id, pos));
CREATE TABLE calendar_rows(
  snapshot_id INTEGER NOT NULL REFERENCES snapshots, pos INTEGER NOT NULL,
  date_label TEXT, event_date TEXT, tag TEXT, time_ldn TEXT, time_ny TEXT, cat TEXT, imp TEXT,
  event TEXT, event_key TEXT, notes TEXT, PRIMARY KEY(snapshot_id, pos));
CREATE TABLE levels_text(
  snapshot_id INTEGER NOT NULL REFERENCES snapshots, k TEXT NOT NULL, v TEXT, PRIMARY KEY(snapshot_id, k));
CREATE TABLE level_points(
  snapshot_id INTEGER NOT NULL REFERENCES snapshots, generated_utc TEXT, instrument TEXT, value REAL,
  unit TEXT, approx INTEGER, as_of_label TEXT, source TEXT, raw TEXT);
CREATE TABLE events(
  event_date TEXT NOT NULL, event_key TEXT NOT NULL, when_label TEXT, cat TEXT, imp TEXT, event TEXT,
  result TEXT, impact TEXT, first_seen_utc TEXT, last_seen_utc TEXT, n_versions INTEGER,
  PRIMARY KEY(event_date, event_key));
CREATE TABLE schedule(
  event_date TEXT NOT NULL, event_key TEXT NOT NULL, time_ldn TEXT, time_ny TEXT, cat TEXT, imp TEXT,
  event TEXT, notes TEXT, first_listed_utc TEXT, last_listed_utc TEXT, n_listings INTEGER,
  PRIMARY KEY(event_date, event_key));
CREATE INDEX ix_review_date ON review_rows(event_date);
CREATE INDEX ix_cal_date ON calendar_rows(event_date);
CREATE INDEX ix_lp_inst ON level_points(instrument, generated_utc);
CREATE VIEW v_level_daily AS
  SELECT instrument, substr(s.generated_ldn, 1, 10) AS day_ldn, value AS last_value, unit, lp.generated_utc
  FROM level_points lp JOIN snapshots s USING(snapshot_id)
  WHERE lp.generated_utc = (SELECT max(l2.generated_utc) FROM level_points l2 JOIN snapshots s2 USING(snapshot_id)
                            WHERE l2.instrument = lp.instrument
                              AND substr(s2.generated_ldn, 1, 10) = substr(s.generated_ldn, 1, 10));
CREATE VIEW v_events_by_cat AS
  SELECT cat, count(*) AS n, min(event_date) AS first_date, max(event_date) AS last_date FROM events GROUP BY cat;
"""


def _rows(d):
    """Normalise both dashboard schemas (v0 'agenda' and current 'board') into calendar groups."""
    if d.get("board"):
        for g in d["board"]:
            yield g.get("date"), g.get("tag"), g.get("rows", [])
    elif d.get("agenda"):
        for g in d["agenda"]:
            yield g.get("day"), None, [
                {"ldn": r.get("ldn"), "ny": r.get("ny"), "cat": r.get("cat"), "imp": r.get("imp"),
                 "event": r.get("text"), "notes": r.get("val")} for r in g.get("items", [])]


def build(db_path=DB, verbose=False):
    files = all_snapshots()
    tmp = pathlib.Path(str(db_path) + ".tmp")
    if tmp.exists():
        tmp.unlink()
    con = sqlite3.connect(tmp)
    con.executescript(DDL)
    events, sched = {}, {}
    prev_by = {}      # producer -> {event_key: (date, method)} of that producer's previous review
    n_rev = n_cal = n_lp = 0
    for sid, f in enumerate(files, 1):
        d = json.loads(f.read_text(encoding="utf-8"))
        g = gen_dt(d)
        g_ldn = g.astimezone(LDN)
        ref = g_ldn.date()
        sess = parse_session(d.get("session")) or ref
        rv = d.get("review") or {}
        base = parse_label_date(rv.get("date"), ref) or ref
        meta = d.get("_meta") or {}
        guts = d.get("generated_utc")
        prod = producer(d)
        prev_dates = prev_by.get(prod, prev_by.get(None, {}))   # first edition of a producer: any previous
        con.execute("INSERT INTO snapshots VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
            sid, guts, g_ldn.isoformat(timespec="seconds"), d.get("session"), sess.isoformat(), d.get("edition"),
            (d.get("summary") or {}).get("regime"), (d.get("summary") or {}).get("alert"),
            rv.get("date"), base.isoformat() if rv else None, d.get("sources"), meta.get("source_commit"),
            str(f.relative_to(HIST)), prod))
        cur_dates = {}
        for pos, r in enumerate(rv.get("rows", [])):
            key = event_key(r.get("event"))
            if key in prev_dates:       # same row carried over from the previous edition: keep its date
                ed, how = prev_dates[key][0], "carried"
            else:
                ed, how = review_event_date(r.get("when"), base, ref)
            cur_dates[key] = (ed, how)
            con.execute("INSERT INTO review_rows VALUES (?,?,?,?,?,?,?,?,?,?,?)", (
                sid, pos, ed.isoformat(), how, r.get("when"), r.get("cat"), r.get("imp"),
                r.get("event"), key, r.get("result"), r.get("impact")))
            n_rev += 1
            e = events.get((ed.isoformat(), key))
            rec = dict(when=r.get("when"), cat=r.get("cat"), imp=r.get("imp"), event=r.get("event"),
                       result=r.get("result"), impact=r.get("impact"))
            if e is None:
                events[(ed.isoformat(), key)] = dict(rec, first=guts, last=guts, n=1)
            else:
                e.update(rec, last=guts, n=e["n"] + 1)
        if rv:
            prev_by[prod] = prev_by[None] = cur_dates
        pos = 0
        for label, tag, rows in _rows(d):
            ed = parse_label_date(label, sess)
            for r in rows:
                key = event_key(r.get("event"))
                eds = ed.isoformat() if ed else None
                con.execute("INSERT INTO calendar_rows VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (
                    sid, pos, label, eds, tag, r.get("ldn"), r.get("ny"), r.get("cat"), r.get("imp"),
                    r.get("event"), key, r.get("notes")))
                pos += 1
                n_cal += 1
                if eds:
                    s_ = sched.get((eds, key))
                    rec = dict(ldn=r.get("ldn"), ny=r.get("ny"), cat=r.get("cat"), imp=r.get("imp"),
                               event=r.get("event"), notes=r.get("notes"))
                    if s_ is None:
                        sched[(eds, key)] = dict(rec, first=guts, last=guts, n=1)
                    else:
                        s_.update(rec, last=guts, n=s_["n"] + 1)
        for x in d.get("levels", []):
            con.execute("INSERT OR REPLACE INTO levels_text VALUES (?,?,?)", (sid, x.get("k"), x.get("v")))
        structured = d.get("levels_data") or []
        if structured:
            for x in structured:
                try:
                    v = float(x.get("v"))
                except (TypeError, ValueError):
                    continue
                con.execute("INSERT INTO level_points VALUES (?,?,?,?,?,?,?,?,?)", (
                    sid, guts, str(x.get("k", "")).upper(), v, x.get("u"), 0, x.get("as_of"), "structured", None))
                n_lp += 1
        else:
            for x in d.get("levels", []):
                for inst, v, unit, approx, as_of, raw in parse_levels(x.get("k", ""), x.get("v") or ""):
                    con.execute("INSERT INTO level_points VALUES (?,?,?,?,?,?,?,?,?)", (
                        sid, guts, inst, v, unit, approx, as_of, "parsed", raw))
                    n_lp += 1
    for (ed, key), e in sorted(events.items()):
        con.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?)", (
            ed, key, e["when"], e["cat"], e["imp"], e["event"], e["result"], e["impact"], e["first"], e["last"], e["n"]))
    for (ed, key), s_ in sorted(sched.items()):
        con.execute("INSERT INTO schedule VALUES (?,?,?,?,?,?,?,?,?,?,?)", (
            ed, key, s_["ldn"], s_["ny"], s_["cat"], s_["imp"], s_["event"], s_["notes"], s_["first"], s_["last"], s_["n"]))
    last_gen = json.loads(files[-1].read_text(encoding="utf-8"))["generated_utc"] if files else None
    con.executemany("INSERT INTO meta VALUES (?,?)", [
        ("schema_version", str(SCHEMA_VERSION)), ("snapshots", str(len(files))), ("last_generated_utc", last_gen)])
    con.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
    con.commit()
    con.close()
    os.replace(tmp, db_path)
    stats = dict(snapshots=len(files), review_rows=n_rev, calendar_rows=n_cal, level_points=n_lp,
                 events=len(events), schedule=len(sched))
    if verbose:
        print("history db:", stats)
    return stats


def backfill():
    revs = subprocess.run(["git", "-C", str(ROOT), "log", "--reverse", "--format=%H %cI", "--", "data/dashboard.json"],
                          capture_output=True, text=True, check=True).stdout.split("\n")
    n = 0
    for line in revs:
        if not line.strip():
            continue
        h, t = line.split()
        raw = subprocess.run(["git", "-C", str(ROOT), "show", f"{h}:data/dashboard.json"],
                             capture_output=True, text=True).stdout
        try:
            d = json.loads(raw)
        except ValueError:
            continue
        if save(d, meta={"source_commit": h, "committed_utc": t}):
            n += 1
    print(f"backfill: wrote {n} snapshots from {len([r for r in revs if r.strip()])} commits")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["save", "build", "backfill"])
    ap.add_argument("--data", default=str(ROOT / "data" / "dashboard.json"))
    a = ap.parse_args()
    if a.cmd == "save":
        p = save(json.loads(pathlib.Path(a.data).read_text(encoding="utf-8")))
        print("snapshot:", p or "unchanged, skipped")
    elif a.cmd == "build":
        build(verbose=True)
    else:
        backfill()
        build(verbose=True)


if __name__ == "__main__":
    sys.exit(main())
