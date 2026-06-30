"""Core logic for the tmux time tracker: storage, replay, ticket resolution.

Events are logged per tmux session. Each session may have a Jira ticket
assigned (one ticket -> many sessions). Ticket assignments are written by the
`working-on-ticket` skill via the `assign` command, and every logged event is
stamped with the session's ticket at the moment it occurs.
"""

from __future__ import annotations

import json
import re
import subprocess
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

DATA_DIR = Path.home() / ".local/share/time-tracker"
LOG_FILE = DATA_DIR / "events.jsonl"
ASSIGN_FILE = DATA_DIR / "session-tickets.json"
PROJECTS_DIR = Path.home() / ".claude/projects"

JIRA_BASE = "https://technosylva.atlassian.net/browse"


# ── time helpers ─────────────────────────────────────────────────────────────

def now() -> datetime:
    return datetime.now(timezone.utc)


def local_tz():
    return datetime.now().astimezone().tzinfo


def parse_ts(ts_str: str) -> datetime:
    return datetime.fromisoformat(ts_str)


def fmt(seconds: float) -> str:
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    if h > 0:
        return f"{h}h {m:02d}m"
    if m > 0:
        return f"{m}m {s:02d}s"
    return f"{s}s"


def window(period: str):
    """Return (start, end, label) for a period keyword or YYYY-MM-DD date."""
    tz = local_tz()
    n = datetime.now(tz)
    if period == "today":
        start = n.replace(hour=0, minute=0, second=0, microsecond=0)
        return start, start + timedelta(days=1), "Today"
    if period == "yesterday":
        start = (n - timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        return start, start + timedelta(days=1), "Yesterday"
    if period == "week":
        start = (n - timedelta(days=n.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
        return start, n + timedelta(days=1), f"This week ({start.strftime('%a %b %d')} – today)"
    start = datetime.strptime(period, "%Y-%m-%d").replace(tzinfo=tz)
    return start, start + timedelta(days=1), start.strftime("%A %b %d")


def is_period(token: str) -> bool:
    if token in ("today", "yesterday", "week"):
        return True
    try:
        datetime.strptime(token, "%Y-%m-%d")
        return True
    except ValueError:
        return False


# ── tmux ─────────────────────────────────────────────────────────────────────

def current_tmux_session() -> Optional[str]:
    try:
        out = subprocess.run(
            ["tmux", "display-message", "-p", "#S"],
            capture_output=True, text=True, timeout=2,
        )
        return out.stdout.strip() or None
    except (subprocess.SubprocessError, FileNotFoundError):
        return None


# ── ticket assignments ───────────────────────────────────────────────────────

def load_assignments() -> dict:
    if not ASSIGN_FILE.exists():
        return {}
    try:
        return json.loads(ASSIGN_FILE.read_text())
    except (json.JSONDecodeError, OSError):
        return {}


def save_assignments(data: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = ASSIGN_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.replace(ASSIGN_FILE)


def ticket_for(session: str, assignments: Optional[dict] = None) -> Optional[str]:
    if assignments is None:
        assignments = load_assignments()
    rec = assignments.get(session)
    return rec.get("ticket") if rec else None


def lookup_ticket_details(ticket_key: str) -> dict:
    """Find the working-on-ticket `ticket-current.md` matching the key and parse
    its fields. The skill is the source of truth for ticket metadata."""
    if not PROJECTS_DIR.exists():
        return {}
    for md in PROJECTS_DIR.glob("*/memory/ticket-current.md"):
        try:
            text = md.read_text()
        except OSError:
            continue
        m = re.search(r"^Ticket:\s*(.+)$", text, re.MULTILINE)
        if not m or m.group(1).strip() != ticket_key:
            continue
        fields = {"source": str(md)}
        for field in ("Summary", "Status", "URL"):
            fm = re.search(rf"^{field}:\s*(.+)$", text, re.MULTILINE)
            if fm:
                fields[field.lower()] = fm.group(1).strip()
        return fields
    return {}


def assign_ticket(ticket: str, session: str) -> dict:
    """Record a forward-looking session -> ticket assignment, enriched from the
    skill's ticket-current.md. Returns the stored record."""
    assignments = load_assignments()
    details = lookup_ticket_details(ticket)
    rec = {
        "ticket": ticket,
        "summary": details.get("summary"),
        "status": details.get("status"),
        "url": details.get("url") or f"{JIRA_BASE}/{ticket}",
        "assigned_at": now().isoformat(),
    }
    assignments[session] = rec
    save_assignments(assignments)
    return rec


def unassign_ticket(session: str) -> Optional[dict]:
    assignments = load_assignments()
    removed = assignments.pop(session, None)
    if removed is not None:
        save_assignments(assignments)
    return removed


# ── event log ────────────────────────────────────────────────────────────────

def log_event(action: str, session: str) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    event = {
        "ts": now().isoformat(),
        "action": action,
        "session": session,
        "ticket": ticket_for(session),
    }
    with open(LOG_FILE, "a") as f:
        f.write(json.dumps(event) + "\n")


def load_events(since: Optional[datetime] = None) -> list:
    if not LOG_FILE.exists():
        return []
    events = []
    with open(LOG_FILE) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                e = json.loads(line)
                ts = parse_ts(e["ts"])
                if since is None or ts >= since:
                    events.append({
                        "ts": ts,
                        "action": e["action"],
                        "session": e["session"],
                        "ticket": e.get("ticket"),
                    })
            except (json.JSONDecodeError, KeyError, ValueError):
                continue
    return sorted(events, key=lambda e: e["ts"])


def replay(events: list, until: Optional[datetime] = None):
    """Replay the event stream into (by_session, by_ticket) duration maps.

    A span's ticket is whatever its focus/attach event recorded, so relabelling
    a session later never silently rewrites already-attributed time.
    """
    if until is None:
        until = now()

    by_session = defaultdict(float)
    by_ticket = defaultdict(float)
    active = None  # (session, ticket, since)

    def close(end):
        nonlocal active
        if active:
            session, ticket, since = active
            secs = (end - since).total_seconds()
            by_session[session] += secs
            by_ticket[ticket if ticket else "(no ticket)"] += secs
        active = None

    for e in events:
        if e["action"] in ("focus", "attach"):
            close(e["ts"])
            active = (e["session"], e["ticket"], e["ts"])
        elif e["action"] == "detach":
            close(e["ts"])

    close(until)
    return dict(by_session), dict(by_ticket)


def current_session(events: list) -> Optional[str]:
    for e in reversed(events):
        if e["action"] in ("focus", "attach"):
            return e["session"]
        if e["action"] == "detach":
            return None
    return None


def backup_log() -> Path:
    """Copy events.jsonl to a timestamped backup, returning its path."""
    backup = LOG_FILE.with_name(f"events.jsonl.bak-{now().strftime('%Y%m%dT%H%M%S')}")
    backup.write_text(LOG_FILE.read_text())
    return backup


def rewrite_events(transform) -> int:
    """Rewrite events.jsonl applying transform(dict)->dict|None to each parsed
    event. Returns the number of events the transform changed. Unparseable lines
    are preserved verbatim. A backup is written first."""
    if not LOG_FILE.exists():
        return 0
    lines = LOG_FILE.read_text().splitlines()
    out, changed = [], 0
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            out.append(line)
            continue
        new = transform(dict(e))
        if new is not None and new != e:
            changed += 1
            out.append(json.dumps(new))
        else:
            out.append(json.dumps(e))
    backup_log()
    LOG_FILE.write_text("\n".join(out) + "\n")
    return changed
