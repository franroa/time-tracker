"""Typer CLI for the tmux time tracker."""

from __future__ import annotations

import json
from datetime import timezone
from typing import Optional

import typer

from . import core

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="tmux session time tracker (ticket-aware).",
)


def _resolve_session(session: Optional[str]) -> str:
    session = session or core.current_tmux_session()
    if not session:
        typer.secho(
            "Could not determine tmux session; pass one explicitly.",
            fg=typer.colors.RED, err=True,
        )
        raise typer.Exit(1)
    return session


def _table(title: str, rows, total: float) -> None:
    typer.echo(title)
    for label, secs in sorted(rows.items(), key=lambda x: -x[1]):
        typer.echo(f"  {label:<42} {core.fmt(secs)}")
    typer.echo(f"  {'─' * 42}")
    typer.echo(f"  {'total':<42} {core.fmt(total)}")


# ── reporting ────────────────────────────────────────────────────────────────

@app.command()
def status() -> None:
    """Today's time per session (with assigned ticket)."""
    start, _, _ = core.window("today")
    events = core.load_events(since=start.astimezone(timezone.utc))
    by_session, _ = core.replay(events)
    if not by_session:
        typer.echo("No tracking data for today yet.")
        return
    current = core.current_session(events)
    assignments = core.load_assignments()
    typer.echo("Today:  (* = ticket inferred, not skill-assigned)")
    total = 0.0
    for session, secs in sorted(by_session.items(), key=lambda x: -x[1]):
        ticket, source = core.resolve_ticket(session, assignments)
        tag = f" [{ticket}{'' if source == 'assigned' else '*'}]" if ticket else ""
        marker = " <" if session == current else ""
        typer.echo(f"  {session:<28}{tag:<14} {core.fmt(secs)}{marker}")
        total += secs
    typer.echo(f"  {'─' * 42}")
    typer.echo(f"  {'total':<42} {core.fmt(total)}")


@app.command()
def report(
    period: str = typer.Argument("today", help="today | yesterday | week | YYYY-MM-DD"),
    by_ticket: bool = typer.Option(False, "--by-ticket", "-t", help="Group by ticket instead of session."),
    json_out: bool = typer.Option(False, "--json", "-j", help="Emit machine-readable JSON (for skills/scripts)."),
) -> None:
    """Time summary for a period, by session (or by ticket)."""
    try:
        start, end, label = core.window(period)
    except ValueError:
        typer.secho("Unknown period. Use: today yesterday week YYYY-MM-DD", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)

    since = start.astimezone(timezone.utc)
    until = min(end.astimezone(timezone.utc), core.now())
    events = [e for e in core.load_events(since=since) if e["ts"] <= until]
    by_session, by_ticket_map = core.replay(events, until=until)

    target = by_ticket_map if by_ticket else by_session

    if json_out:
        entries = [
            {
                "key": key,
                "seconds": round(secs),
                "minutes": round(secs / 60, 1),
                "minutes_15": int(round((secs / 60) / 15) * 15),
            }
            for key, secs in sorted(target.items(), key=lambda x: -x[1])
        ]
        payload = {
            "period": period,
            "label": label,
            "date": start.strftime("%Y-%m-%d"),
            "group": "ticket" if by_ticket else "session",
            "entries": entries,
            "total_seconds": round(sum(target.values())),
            "total_minutes": round(sum(target.values()) / 60, 1),
        }
        typer.echo(json.dumps(payload, indent=2))
        return

    if not target:
        typer.echo(f"No tracking data for {label}.")
        return
    _table(f"{label}" + (" — by ticket:" if by_ticket else ":"), target, sum(target.values()))


@app.command()
def tickets(
    period: str = typer.Argument("week", help="today | yesterday | week | YYYY-MM-DD"),
    json_out: bool = typer.Option(False, "--json", "-j", help="Emit machine-readable JSON."),
) -> None:
    """Time grouped by ticket for a period (default: week)."""
    report(period=period, by_ticket=True, json_out=json_out)


@app.command()
def log(n: int = typer.Argument(20, help="How many recent events to show.")) -> None:
    """Show the last N raw events."""
    for e in core.load_events()[-n:]:
        ts = e["ts"].astimezone()
        tk = e["ticket"] or "-"
        typer.echo(f"{ts.strftime('%Y-%m-%d %H:%M:%S')}  {e['action']:<8}  {tk:<12}  {e['session']}")


# ── ticket assignment ────────────────────────────────────────────────────────

@app.command()
def assign(
    ticket: str = typer.Argument(..., help="Jira ticket key, e.g. P0004-786."),
    session: Optional[str] = typer.Argument(None, help="tmux session (default: current)."),
) -> None:
    """Link a ticket to a session, going forward (skill-driven)."""
    session = _resolve_session(session)
    rec = core.assign_ticket(ticket, session)
    summary = rec.get("summary")
    suffix = f" — {summary}" if summary else " (no ticket-current.md found yet; details fill in later)"
    typer.echo(f"Assigned {ticket} to session '{session}'{suffix}")


@app.command()
def relabel(
    ticket: str = typer.Argument(..., help="Ticket key, or '-' / 'none' to clear."),
    session: Optional[str] = typer.Argument(None, help="tmux session (default: current)."),
    period: Optional[str] = typer.Argument(None, help="Limit to today | yesterday | week | YYYY-MM-DD."),
    forward: bool = typer.Option(False, "--forward", "-f", help="Also set the going-forward assignment."),
) -> None:
    """Retroactively set the ticket on a session's already-logged events."""
    new_ticket = None if ticket in ("-", "none", "null") else ticket
    session = _resolve_session(session)

    lo = hi = None
    label = "all time"
    if period is not None:
        if not core.is_period(period):
            typer.secho("Unknown period. Use: today yesterday week YYYY-MM-DD", fg=typer.colors.RED, err=True)
            raise typer.Exit(1)
        start, end, label = core.window(period)
        lo = start.astimezone(timezone.utc)
        hi = end.astimezone(timezone.utc)

    def transform(e):
        if e.get("session") != session:
            return e
        if lo is not None:
            try:
                ts = core.parse_ts(e["ts"])
            except (KeyError, ValueError):
                return e
            if not (lo <= ts < hi):
                return e
        e["ticket"] = new_ticket
        return e

    changed = core.rewrite_events(transform)
    verb = f"set to {new_ticket}" if new_ticket else "cleared"
    typer.echo(f"Relabelled {changed} event(s) for '{session}' ({label}) — ticket {verb}.")

    if forward:
        if new_ticket:
            core.assign_ticket(new_ticket, session)
            typer.echo(f"Assignment for '{session}' set to {new_ticket} going forward.")
        else:
            core.unassign_ticket(session)
            typer.echo(f"Assignment for '{session}' cleared going forward.")


@app.command()
def unassign(session: Optional[str] = typer.Argument(None, help="tmux session (default: current).")) -> None:
    """Clear a session's forward ticket assignment."""
    session = _resolve_session(session)
    removed = core.unassign_ticket(session)
    if removed:
        typer.echo(f"Unassigned {removed.get('ticket')} from session '{session}'")
    else:
        typer.echo(f"No ticket assigned to session '{session}'")


@app.command()
def ticket(session: Optional[str] = typer.Argument(None, help="tmux session (default: current).")) -> None:
    """Show the ticket assigned to a session."""
    session = _resolve_session(session)
    rec = core.load_assignments().get(session)
    if not rec:
        inferred = core.infer_ticket(session)
        if inferred:
            tk, source = inferred
            typer.echo(f"Session: {session}")
            typer.echo(f"  Ticket : {tk} (inferred from {source}; run `tt assign` to pin)")
        else:
            typer.echo(f"No ticket assigned to session '{session}'")
        return
    typer.echo(f"Session: {session}")
    typer.echo(f"  Ticket : {rec.get('ticket')}")
    if rec.get("summary"):
        typer.echo(f"  Summary: {rec['summary']}")
    if rec.get("status"):
        typer.echo(f"  Status : {rec['status']}")
    if rec.get("url"):
        typer.echo(f"  URL    : {rec['url']}")


@app.command()
def sweep(
    relabel_period: Optional[str] = typer.Option(
        None, "--relabel", "-r",
        help="Also stamp no-ticket events in this period (today | yesterday | week | YYYY-MM-DD) with each session's resolved ticket.",
    ),
) -> None:
    """Resolve a ticket for every live tmux session (assignment or inference)."""
    sessions = core.list_tmux_sessions()
    if not sessions:
        typer.secho("No tmux sessions found (is tmux running?).", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)

    assignments = core.load_assignments()
    resolved = {}
    for session in sorted(sessions):
        tk, source = core.resolve_ticket(session, assignments)
        if tk:
            resolved[session] = tk
            typer.echo(f"  {session:<42} {tk} ({source})")
        else:
            typer.echo(f"  {session:<42} -")

    if relabel_period is None:
        return
    if not core.is_period(relabel_period):
        typer.secho("Unknown period. Use: today yesterday week YYYY-MM-DD", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)
    start, end, label = core.window(relabel_period)
    lo = start.astimezone(timezone.utc)
    hi = end.astimezone(timezone.utc)

    def transform(e):
        if e.get("ticket") is not None or e.get("session") not in resolved:
            return e
        try:
            ts = core.parse_ts(e["ts"])
        except (KeyError, ValueError):
            return e
        if not (lo <= ts < hi):
            return e
        e["ticket"] = resolved[e["session"]]
        return e

    changed = core.rewrite_events(transform)
    typer.echo(f"Relabelled {changed} no-ticket event(s) in {label}.")


# ── plumbing ─────────────────────────────────────────────────────────────────

@app.command(hidden=True)
def event(action: str, session: str) -> None:
    """Log a hook event (called by tmux)."""
    core.log_event(action, session)


@app.command()
def backfill() -> None:
    """Add a `ticket` field (null) to any old events that lack one."""
    def transform(e):
        if "ticket" not in e:
            e["ticket"] = None
        return e

    changed = core.rewrite_events(transform)
    typer.echo(f"Backfilled {changed} event(s) with a ticket field.")


def main() -> None:
    app()


if __name__ == "__main__":
    main()
