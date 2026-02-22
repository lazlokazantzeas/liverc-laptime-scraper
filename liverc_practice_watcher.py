import csv
import json
import os
import random
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlencode, urljoin

import requests
from bs4 import BeautifulSoup


@dataclass
class SessionSummary:
    session_id: int
    date: str  # YYYY-MM-DD
    driver_name: str
    class_name: Optional[str]
    transponder: Optional[str]
    start_iso: Optional[str]  # YYYY-MM-DD HH:MM:SS (if present on list page)
    source_url: str


@dataclass
class SessionDetails:
    session_id: int
    date: str
    driver_name: str
    class_name: str
    transponder: str
    start_time: Optional[str]  # e.g., 1:38:18pm
    end_time: Optional[str]
    length: Optional[str]
    num_laps: Optional[int]
    fastest_lap: Optional[float]
    avg_lap: Optional[float]
    laps: List[Tuple[int, Optional[float], int]]  # (lap_number, lap_time_seconds, is_invalid)


SESSION_ID_RE = re.compile(r"[?&]id=(\d+)")
CLASS_TRANSPONDER_RE = re.compile(r"^(?P<class>.+?)\s*\((?P<transponder>\d+)\)\s*$")
ISO_DT_RE = re.compile(r"^\s*\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\s*$")

# Example line: "Lap 13: 20.363" OR "Lap 13: 1:20.363*" (invalid)
LAP_LINE_RE = re.compile(r"\bLap\s+(\d+):\s*([0-9:.]+)\s*(\*)?\b", re.IGNORECASE)


def load_config(path: str) -> Dict:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def ensure_db(conn: sqlite3.Connection) -> None:
    conn.execute("""
    CREATE TABLE IF NOT EXISTS sessions (
      session_id     INTEGER PRIMARY KEY,
      date           TEXT NOT NULL,
      driver_name    TEXT NOT NULL,
      transponder    TEXT,
      class_name     TEXT,
      start_iso      TEXT,      -- from day list page (YYYY-MM-DD HH:MM:SS)
      start_time     TEXT,      -- from details page (e.g. 1:38:18pm)
      end_time       TEXT,
      length         TEXT,
      num_laps       INTEGER,
      fastest_lap    REAL,
      avg_lap        REAL,
      source_url     TEXT NOT NULL,
      first_seen_at  TEXT NOT NULL,
      downloaded_at  TEXT,
      exported_at    TEXT
    );
    """)

    conn.execute("""
    CREATE TABLE IF NOT EXISTS laps (
      session_id     INTEGER NOT NULL,
      lap_number     INTEGER NOT NULL,
      lap_time       REAL,
      is_invalid     INTEGER NOT NULL DEFAULT 0,
      PRIMARY KEY (session_id, lap_number),
      FOREIGN KEY (session_id) REFERENCES sessions(session_id)
    );
    """)
    conn.commit()

    # Migration: add start_iso if someone created the DB before this column existed
    cols = [r[1] for r in conn.execute("PRAGMA table_info(sessions);").fetchall()]
    if "start_iso" not in cols:
        conn.execute("ALTER TABLE sessions ADD COLUMN start_iso TEXT;")
        conn.commit()


def parse_time_to_seconds(s: str) -> Optional[float]:
    s = (s or "").strip()
    if not s:
        return None
    try:
        if ":" not in s:
            return float(s)
        parts = s.split(":")
        if len(parts) == 2:
            m = int(parts[0])
            sec = float(parts[1])
            return m * 60.0 + sec
        if len(parts) == 3:
            h = int(parts[0])
            m = int(parts[1])
            sec = float(parts[2])
            return h * 3600.0 + m * 60.0 + sec
    except ValueError:
        return None
    return None


def make_session_list_url(base_url: str, day: str) -> str:
    return f"{base_url}?{urlencode({'p': 'session_list', 'd': day})}"


def make_view_session_url(base_url: str, session_id: int) -> str:
    return f"{base_url}?{urlencode({'p': 'view_session', 'id': session_id})}"


def http_get(session: requests.Session, url: str) -> str:
    r = session.get(url, timeout=20)
    r.raise_for_status()
    return r.text


def extract_session_id_from_href(href: str) -> Optional[int]:
    m = SESSION_ID_RE.search(href or "")
    if not m:
        return None
    try:
        return int(m.group(1))
    except ValueError:
        return None


def _get_main_session_anchors(soup: BeautifulSoup) -> List:
    """
    Returns only the view_session anchors in the MAIN session list,
    i.e. everything BEFORE the 'Practice Stats' section (which precedes leaderboard).
    This avoids picking up leaderboard links like '9.147'.
    """
    stats_marker = soup.find(string=re.compile(r"^\s*Practice Stats\b", re.IGNORECASE))
    if stats_marker:
        anchors = list(stats_marker.find_all_previous("a", href=True))
        anchors.reverse()  # restore document order
    else:
        anchors = soup.find_all("a", href=True)

    main = []
    for a in anchors:
        href = a.get("href", "")
        if "p=view_session" in href and "id=" in href:
            main.append(a)

    # de-dupe while preserving order by session_id
    seen = set()
    out = []
    for a in main:
        sid = extract_session_id_from_href(a.get("href", ""))
        if sid is None or sid in seen:
            continue
        seen.add(sid)
        out.append(a)
    return out


def _collect_following_text(a_tag, max_strings: int = 40) -> List[str]:
    """
    Collect visible strings AFTER this session link until the next session link.
    This is more reliable than guessing parent containers.
    """
    out = []
    for node in a_tag.next_elements:
        # stop at the next session link
        if getattr(node, "name", None) == "a":
            href = node.get("href", "")
            if node is not a_tag and "p=view_session" in href and "id=" in href:
                break
        if isinstance(node, str):
            s = node.strip()
            if s:
                out.append(s)
                if len(out) >= max_strings:
                    break
    return out


def parse_day_sessions(html: str, day: str, base_url: str) -> List[SessionSummary]:
    soup = BeautifulSoup(html, "lxml")
    anchors = _get_main_session_anchors(soup)

    out: List[SessionSummary] = []
    for a in anchors:
        href = a.get("href", "")
        sid = extract_session_id_from_href(href)
        if sid is None:
            continue

        driver_name = a.get_text(strip=True)
        source_url = urljoin(base_url, href)

        following = _collect_following_text(a)

        class_name = None
        transponder = None
        start_iso = None

        for t in following:
            m = CLASS_TRANSPONDER_RE.match(t)
            if m:
                class_name = m.group("class").strip()
                transponder = m.group("transponder").strip()
                break

        # Search for an ISO datetime in the nearby text
        for t in following:
            if ISO_DT_RE.match(t):
                start_iso = t.strip()
                break

        out.append(SessionSummary(
            session_id=sid,
            date=day,
            driver_name=driver_name or "",
            class_name=class_name,
            transponder=transponder,
            start_iso=start_iso,
            source_url=source_url,
        ))

    return out


def parse_session_detail(html: str, session_id: int, day: str) -> SessionDetails:
    soup = BeautifulSoup(html, "lxml")
    text = "\n".join(soup.stripped_strings)

    def pick(pattern: str) -> Optional[str]:
        m = re.search(pattern, text, flags=re.IGNORECASE)
        return m.group(1).strip() if m else None

    driver_name = pick(r"\bDriver\s+([^\n]+)") or ""
    class_name = pick(r"\bClass\s+([^\n]+)") or ""
    transponder = pick(r"\bTransponder\s+(\d+)") or ""
    start_time = pick(r"\bStart:\s*([^\n]+)")
    end_time = pick(r"\bEnd:\s*([^\n]+)")
    length = pick(r"\bLength of Session:\s*([^\n]+)")
    num_laps_s = pick(r"\bNum Laps\s+(\d+)")
    fastest_s = pick(r"\bFastest Lap\s+([0-9.]+)")
    avg_s = pick(r"\bAverages\s+Avg:\s*([0-9.]+)")

    num_laps = int(num_laps_s) if num_laps_s and num_laps_s.isdigit() else None
    fastest_lap = float(fastest_s) if fastest_s else None
    avg_lap = float(avg_s) if avg_s else None

    laps: List[Tuple[int, Optional[float], int]] = []
    for m in LAP_LINE_RE.finditer(text):
        lap_no = int(m.group(1))
        t_raw = m.group(2)
        invalid = 1 if (m.group(3) == "*") else 0
        laps.append((lap_no, parse_time_to_seconds(t_raw), invalid))

    laps.sort(key=lambda x: x[0])

    return SessionDetails(
        session_id=session_id,
        date=day,
        driver_name=driver_name,
        class_name=class_name,
        transponder=transponder,
        start_time=start_time,
        end_time=end_time,
        length=length,
        num_laps=num_laps,
        fastest_lap=fastest_lap,
        avg_lap=avg_lap,
        laps=laps,
    )


def upsert_session_summary(conn: sqlite3.Connection, s: SessionSummary) -> None:
    now = datetime.utcnow().isoformat()
    conn.execute("""
    INSERT INTO sessions (session_id, date, driver_name, transponder, class_name, start_iso, source_url, first_seen_at)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT(session_id) DO UPDATE SET
      driver_name=excluded.driver_name,
      transponder=COALESCE(excluded.transponder, sessions.transponder),
      class_name=COALESCE(excluded.class_name, sessions.class_name),
      start_iso=COALESCE(excluded.start_iso, sessions.start_iso),
      source_url=excluded.source_url
    """, (s.session_id, s.date, s.driver_name, s.transponder, s.class_name, s.start_iso, s.source_url, now))
    conn.commit()


def store_session_details(conn: sqlite3.Connection, d: SessionDetails, source_url: str) -> None:
    now = datetime.utcnow().isoformat()
    conn.execute("""
    UPDATE sessions
    SET driver_name=?,
        transponder=?,
        class_name=?,
        start_time=?,
        end_time=?,
        length=?,
        num_laps=?,
        fastest_lap=?,
        avg_lap=?,
        downloaded_at=?,
        source_url=?
    WHERE session_id=?
    """, (
        d.driver_name, d.transponder, d.class_name, d.start_time, d.end_time, d.length,
        d.num_laps, d.fastest_lap, d.avg_lap, now, source_url, d.session_id
    ))

    for lap_no, lap_time, invalid in d.laps:
        conn.execute("""
        INSERT INTO laps (session_id, lap_number, lap_time, is_invalid)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(session_id, lap_number) DO UPDATE SET
          lap_time=excluded.lap_time,
          is_invalid=excluded.is_invalid
        """, (d.session_id, lap_no, lap_time, invalid))

    conn.commit()


def normalize_driver_filename(name: str) -> str:
    # "Dimitri Condax" -> "Dimitri_Condax"
    name = (name or "").strip()
    name = re.sub(r"\s+", "_", name)
    name = re.sub(r"[^A-Za-z0-9._-]+", "", name)
    return name or "Unknown_Driver"


def _start_sort_key(start_time: Optional[str], start_iso: Optional[str], session_id: int) -> Tuple[int, int, int, int]:
    """
    Returns a sortable key.
    Priority:
      1) start_time like '1:38:18pm'
      2) start_iso like '2026-02-19 09:23:23'
      3) session_id
    """
    if start_time:
        m = re.match(r"^\s*(\d{1,2}):(\d{2}):(\d{2})(am|pm)\s*$", start_time.strip(), re.IGNORECASE)
        if m:
            hh = int(m.group(1))
            mm = int(m.group(2))
            ss = int(m.group(3))
            ap = m.group(4).lower()
            if ap == "pm" and hh != 12:
                hh += 12
            if ap == "am" and hh == 12:
                hh = 0
            return (0, hh, mm, ss)

    if start_iso:
        m = re.match(r"^\s*\d{4}-\d{2}-\d{2}\s+(\d{2}):(\d{2}):(\d{2})\s*$", start_iso.strip())
        if m:
            hh = int(m.group(1))
            mm = int(m.group(2))
            ss = int(m.group(3))
            return (1, hh, mm, ss)

    return (2, 99, 99, session_id)


def practice_run_number(conn: sqlite3.Connection, session_id: int) -> int:
    """
    Computes the 1-based run index for the session's (date, transponder),
    ordered by start_time then start_iso then session_id.
    Only considers sessions that have downloaded_at set (i.e., we've processed details).
    """
    cur = conn.execute("SELECT date, transponder FROM sessions WHERE session_id=?", (session_id,))
    row = cur.fetchone()
    if not row:
        return 1

    day, transponder = row
    if not transponder:
        return 1

    cur = conn.execute("""
      SELECT session_id, start_time, start_iso
      FROM sessions
      WHERE date=? AND transponder=? AND downloaded_at IS NOT NULL
    """, (day, transponder))
    rows = cur.fetchall()

    items = []
    for sid, start_time, start_iso in rows:
        items.append((int(sid), _start_sort_key(start_time, start_iso, int(sid))))

    items.sort(key=lambda x: (x[1][0], x[1][1], x[1][2], x[1][3], x[0]))

    for idx, (sid, _) in enumerate(items, start=1):
        if sid == int(session_id):
            return idx
    return 1


def export_session_csv(conn: sqlite3.Connection, session_id: int, output_dir: str) -> str:
    cur = conn.execute("""
      SELECT session_id, date, driver_name, transponder, class_name, start_time, end_time
      FROM sessions WHERE session_id=?
    """, (session_id,))
    row = cur.fetchone()
    if not row:
        raise RuntimeError(f"session {session_id} not found in DB")

    (sid, day, driver_name, transponder, class_name, start_time, end_time) = row
    day_dir = os.path.join(output_dir, day)
    os.makedirs(day_dir, exist_ok=True)

    run_no = practice_run_number(conn, sid)
    driver_file = normalize_driver_filename(driver_name)
    fname = f"{driver_file}_Practice_Run_{run_no}.csv"
    path = os.path.join(day_dir, fname)

    cur2 = conn.execute("""
      SELECT lap_number, lap_time, is_invalid FROM laps
      WHERE session_id=? ORDER BY lap_number
    """, (sid,))

    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow([
            "session_id", "date", "driver_name", "transponder", "class_name",
            "start_time", "end_time", "lap_number", "lap_time_seconds", "is_invalid"
        ])
        for lap_number, lap_time, is_invalid in cur2:
            w.writerow([sid, day, driver_name, transponder, class_name, start_time, end_time,
                        lap_number, lap_time, is_invalid])

    conn.execute("UPDATE sessions SET exported_at=? WHERE session_id=?", (datetime.utcnow().isoformat(), sid))
    conn.commit()
    return path


def run_once(day: str, cfg: Dict) -> int:
    base_url = cfg["base_url"]
    target_transponder = str(cfg["transponder"])
    output_dir = cfg["output_dir"]
    sqlite_path = cfg["sqlite_path"]

    req = requests.Session()
    req.headers["User-Agent"] = cfg.get("user_agent", "RCPracticeWatcher/0.3")

    conn = sqlite3.connect(sqlite_path)
    try:
        ensure_db(conn)

        list_url = make_session_list_url(base_url, day)
        html = http_get(req, list_url)

        sessions = parse_day_sessions(html, day=day, base_url=base_url)
        for s in sessions:
            upsert_session_summary(conn, s)

        # Robust approach: fetch details for any session that we haven't processed yet for that day,
        # then decide if it matches our transponder.
        cur = conn.execute("""
          SELECT session_id FROM sessions
          WHERE date=? AND downloaded_at IS NULL
          ORDER BY session_id
        """, (day,))
        pending = [int(r[0]) for r in cur.fetchall()]

        exported = 0
        for sid in pending:
            view_url = make_view_session_url(base_url, sid)
            detail_html = http_get(req, view_url)
            details = parse_session_detail(detail_html, session_id=sid, day=day)

            # Store details (this marks downloaded_at)
            store_session_details(conn, details, source_url=view_url)

            if details.transponder != target_transponder:
                continue

            out_path = export_session_csv(conn, sid, output_dir=output_dir)
            print(f"Exported: {out_path}")
            exported += 1

        print(f"Done. New sessions exported: {exported}")
        return 0
    finally:
        conn.close()


def main():
    import argparse

    ap = argparse.ArgumentParser(description="Watch LiveRC practice sessions and export lap times.")
    ap.add_argument("--config", default="config.json", help="Path to config.json")
    ap.add_argument("--day", required=True, help="Day to watch, YYYY-MM-DD")
    ap.add_argument("--once", action="store_true", help="Run once and exit (good for testing/backfill)")
    args = ap.parse_args()

    cfg = load_config(args.config)

    if args.once:
        raise SystemExit(run_once(args.day, cfg))

    poll_seconds = int(cfg.get("poll_seconds", 300))
    while True:
        try:
            run_once(args.day, cfg)
        except Exception as e:
            print(f"[error] {e}")

        jitter = random.uniform(-0.1, 0.1) * poll_seconds
        time.sleep(max(30, poll_seconds + jitter))


if __name__ == "__main__":
    main()
