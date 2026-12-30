"""Live terminal dashboard for a run: `ai-team watch`.

Reads only the database, so it works from any terminal while a run is going.
Standard library only; the screen is redrawn with ANSI escape codes.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import time
from datetime import datetime, timezone

from .store import Store

FINISHED = {"completed", "partial", "failed", "cancelled", "rejected", "answered"}
SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
ICONS = {"done": "✔", "failed": "✖", "skipped": "⏭", "cancelled": "⛔", "interrupted": "⛔", "pending": "·"}

RESET, BOLD, DIM = "\033[0m", "\033[1m", "\033[2m"
GREEN, RED, YELLOW, CYAN, GREY = "\033[32m", "\033[31m", "\033[33m", "\033[36m", "\033[90m"
TASK_COLOURS = {"done": GREEN, "failed": RED, "running": CYAN, "skipped": GREY, "cancelled": RED, "interrupted": RED, "pending": GREY}
RUN_COLOURS = {"completed": GREEN, "answered": GREEN, "failed": RED, "cancelled": RED, "rejected": RED, "partial": YELLOW}


def _secs(iso: str | None, now: datetime) -> int:
    if not iso:
        return 0
    return max(int((now - datetime.fromisoformat(iso)).total_seconds()), 0)


def _dur(seconds: int) -> str:
    m, s = divmod(seconds, 60)
    h, m = divmod(m, 60)
    return f"{h}h {m:02d}m" if h else f"{m}m {s:02d}s" if m else f"{s}s"


def _bar(done: int, total: int, width: int) -> str:
    filled = round(width * done / total) if total else 0
    return "█" * filled + "░" * (width - filled)


def _cut(text: str, n: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[: max(n - 1, 0)] + "…"


def _deps(run) -> dict[str, list[str]]:
    try:
        return {t["id"]: list(t.get("depends_on") or []) for t in json.loads(run["plan_json"] or "{}").get("tasks", [])}
    except (ValueError, TypeError, AttributeError):
        return {}


def _event_line(e) -> str | None:
    try:
        d = json.loads(e["data"])
    except ValueError:
        d = {}
    k = e["kind"]
    if k == "task_started":
        return f"▶ {d.get('task')} started on {d.get('worker')}" + (f" (try {d['attempt']})" if d.get("attempt", 1) > 1 else "")
    if k == "task_finished":
        return f"{'✔' if d.get('ok') else '✖'} {d.get('task')} finished on {d.get('worker')}" + (
            "" if d.get("ok") else f": {d.get('error', '')}")
    if k == "task_skipped":
        return f"⏭ {d.get('task')} skipped (dependency {d.get('because')} failed)"
    if k == "plan":
        return f"🗺 plan ready: {d.get('task_count')} task(s) from {d.get('leader')}"
    if k == "leader_may_act":
        return f"⌨ leader may run commands and change files ({d.get('worker')})"
    if k.startswith("leader_"):
        return f"👑 leader {k[7:]} ({d.get('worker')})" + ("" if d.get("ok", True) else " failed")
    if k == "memo_written":
        return None  # notes are shown in their own section
    if k == "change_proposed":
        return f"📦 change #{d.get('change')} proposed by {d.get('task')}"
    if k == "report":
        return f"📄 report written ({d.get('status')})"
    if k in ("error", "emergency_stop", "cancelled", "plan_rejected", "plan_invalid"):
        return f"⚠ {k.replace('_', ' ')}" + (f": {d.get('message') or d.get('reason') or d.get('error')}"
                                              if any(d.get(x) for x in ("message", "reason", "error")) else "")
    return None


def render(store: Store, run_id: str, width: int = 100, tick: int = 0, colour: bool = True,
           now: datetime | None = None) -> str:
    """One frame of the dashboard as text."""
    now = now or datetime.now(timezone.utc)
    c = (lambda code, s: f"{code}{s}{RESET}") if colour else (lambda code, s: str(s))
    run = store.get_run(run_id)
    if run is None:
        return "Run not found."
    tasks = store.tasks(run_id)
    deps = _deps(run)
    status = {t["id"]: t["status"] for t in tasks}
    finished = run["status"] in FINISHED
    end = datetime.fromisoformat(run["finished_at"]) if run["finished_at"] else now
    width = max(width, 60)

    out = [c(BOLD, "ai-team") + c(DIM, f" · run {run['id']}"),
           _cut(run["request"], width),
           c(RUN_COLOURS.get(run["status"], CYAN), f"● {run['status']}") + c(DIM, f"   elapsed {_dur(_secs(run['created_at'], end))}"),
           ""]

    total = len(tasks)
    closed = sum(t["status"] in ("done", "failed", "skipped", "cancelled") for t in tasks)
    if total:
        bar_w = min(40, width - 25)
        out.append(f"{c(GREEN, _bar(closed, total, bar_w))}  {closed}/{total} tasks  {round(100 * closed / total)}%")
    else:
        out.append(c(DIM, ("planning… " + SPINNER[tick % len(SPINNER)]) if not finished else "no tasks"))
    out.append("")

    id_w = min(max((len(t["id"]) for t in tasks), default=4), 18)
    wk_w = min(max((len(t["worker"] or "-") for t in tasks), default=6), 22)
    for t in tasks:
        st = t["status"]
        if finished and st in ("running", "pending"):
            st = "interrupted"  # the run ended without closing this task
        icon = SPINNER[tick % len(SPINNER)] if st == "running" else ICONS.get(st, "?")
        if st == "running":
            info = f"running {_dur(_secs(t['started_at'], now))}" + (f" · try {t['attempt']}" if t["attempt"] > 1 else "")
        elif st == "pending":
            waiting = [d for d in deps.get(t["id"], []) if status.get(d) not in ("done",)]
            info = f"waiting for {', '.join(waiting)}" if waiting else "queued"
        elif st != "interrupted" and t["started_at"] and t["finished_at"]:
            info = f"{st} in {_dur(_secs(t['started_at'], datetime.fromisoformat(t['finished_at'])))}"
        else:
            info = st
        head = f" {icon} {t['id']:<{id_w}}  {(t['worker'] or '-'):<{wk_w}}  "
        line = head + _cut(info, width - len(head))
        out.append(c(TASK_COLOURS.get(st, ""), line))
        if st in ("failed",) and t["error"]:
            out.append(c(DIM, "     " + _cut(t["error"], width - 5)))

    lines = [x for x in (_event_line(e) for e in store.events(run_id)) if x]
    if lines:
        out += ["", c(BOLD, "Recent")] + [c(DIM, "  " + _cut(x, width - 2)) for x in lines[-5:]]
    notes = store.memos(run=run_id)
    if notes:
        out += ["", c(BOLD, f"Notes ({len(notes)})")]
        out += [c(DIM, "  📝 " + _cut(f"{m['source_task'] or '?'}: {m['content']}", width - 5)) for m in notes[-4:]]
    if run["report_path"]:
        out += ["", f"Report: {run['report_path']}"]
    return "\n".join(out)


def _enable_ansi() -> bool:
    if not sys.stdout.isatty():
        return False
    if os.name == "nt":
        try:
            import ctypes
            k = ctypes.windll.kernel32
            h = k.GetStdHandle(-11)
            mode = ctypes.c_uint32()
            if k.GetConsoleMode(h, ctypes.byref(mode)):
                k.SetConsoleMode(h, mode.value | 0x0004)  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
        except (AttributeError, OSError):
            pass
    return True


def watch(store: Store, run_id: str | None, interval: float = 0.5, once: bool = False) -> int:
    """Redraw the dashboard until the run finishes (or Ctrl+C)."""
    if run_id is None:
        runs = store.list_runs(1)
        if not runs:
            print("No runs yet.")
            return 1
        run_id = runs[0]["id"]
    if store.get_run(run_id) is None:
        print("Run not found.")
        return 1
    ansi = _enable_ansi() and not once
    if not ansi:
        print(render(store, run_id, shutil.get_terminal_size().columns, colour=False))
        return 0
    tick = 0
    sys.stdout.write("\033[?25l")  # hide cursor
    try:
        while True:
            frame = render(store, run_id, shutil.get_terminal_size().columns - 1, tick)
            done = store.get_run(run_id)["status"] in FINISHED
            footer = "" if done else "\n\n" + DIM + "Ctrl+C to close (the run keeps going)" + RESET
            # home, draw each line clearing its tail, then clear what is left below
            sys.stdout.write("\033[H" + frame.replace("\n", "\033[K\n") + footer + "\033[K\033[J")
            sys.stdout.flush()
            if done:
                break
            tick += 1
            time.sleep(interval)
    except KeyboardInterrupt:
        pass
    finally:
        sys.stdout.write("\033[?25h\n")
        sys.stdout.flush()
    return 0
