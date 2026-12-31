"""The app window: `ai-team ui`.

A small web server on 127.0.0.1 and a page in the user's browser, so the same
interface works on Windows, macOS and Linux. Standard library only.

Access: every /api request must carry the key created at start. The key is in
the fragment of the address (#key=...), which browsers never send to a server,
so opening the page without it shows nothing. Requests with a foreign Host or
Origin header are refused (DNS rebinding, other web sites).
"""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import webbrowser
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs, unquote, urlsplit

from . import __version__, workspace
from .adapters import Adapter, default_adapters
from .config import TeamConfig, data_dir, load_config
from .orchestrator import Orchestrator
from .plan import Plan
from .router import Router
from .store import Store
from .watch import FINISHED, _event_line

DEFAULT_PORT = 8787
MAX_BODY = 1_000_000
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/icon.png": ("icon.png", "image/png"),
}


class ApiError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


class Job:
    """The run this process is working on, in a thread of its own."""

    def __init__(self, request: str, project: str | None, write: bool = False):
        self.request = request
        self.project = project
        self.write = write
        self.log: deque[str] = deque(maxlen=200)
        self.error = ""
        self.awaiting_plan = False
        self.done = False
        self.stopping = False
        self.orch: Orchestrator | None = None
        self.thread: threading.Thread | None = None
        self._decided = threading.Event()
        self._approved = False
        self._lock = threading.Lock()

    @property
    def run_id(self) -> str | None:
        return self.orch.run_id if self.orch else None

    def attach(self, orch: Orchestrator) -> None:
        with self._lock:
            self.orch = orch
            stopping = self.stopping
        if stopping:  # stopped while the team was still being checked
            orch.request_stop()

    def wait_for_decision(self, plan: Plan) -> bool:
        self.awaiting_plan = True
        self._decided.wait()
        self.awaiting_plan = False
        return self._approved

    def decide(self, approved: bool) -> None:
        with self._lock:
            if not self.awaiting_plan or self._decided.is_set():
                raise ApiError("No plan is waiting for a decision.", 409)
            self._approved = approved
            self._decided.set()

    def stop(self) -> None:
        with self._lock:
            self.stopping = True
            orch = self.orch
        if orch is not None:
            orch.request_stop()
        self._decided.set()

    def public(self) -> dict:
        return {"run_id": self.run_id, "request": self.request, "awaiting_plan": self.awaiting_plan,
                "done": self.done, "stopping": self.stopping, "error": self.error, "log": list(self.log)}


class App:
    """What the page can see and do. Knows nothing about HTTP."""

    def __init__(self, config_path: Path | None = None, store: Store | None = None,
                 adapters: dict[str, Adapter] | None = None,
                 load: Callable[[Path | None], TeamConfig] = load_config):
        self.config_path = config_path
        self.load = load
        self.config = load(config_path)
        self.adapters = adapters if adapters is not None else default_adapters()
        self.store = store or Store(data_dir())
        self.job: Job | None = None
        self.question: Job | None = None  # a question to the leader; may run beside a job
        self.quit = threading.Event()
        self._lock = threading.Lock()
        self._team: list[dict] = []
        self._team_error = ""
        self._scanning = False

    # --- team -------------------------------------------------------------------
    def refresh_team(self) -> None:
        """Checking the CLIs and their quota takes seconds, so it runs in the background."""
        with self._lock:
            if self._scanning:
                return
            self._scanning = True
        threading.Thread(target=self._scan, daemon=True).start()

    def _scan(self) -> None:
        try:
            self._set_team(Router(self.load(self.config_path), self.adapters))
            self._team_error = ""
        except Exception as e:
            self._team_error = str(e)
        finally:
            self._scanning = False

    def _set_team(self, router: Router) -> None:
        self._team = [{"id": s.worker.id, "label": s.worker.label, "available": s.available, "reason": s.reason,
                       "quota": s.quota_percent, "leader": s.worker.id == router.config.leader}
                      for s in router.states.values()]

    # --- reading ----------------------------------------------------------------
    def state(self) -> dict:
        runs = self.store.list_runs(100)
        job = self.job
        return {
            "version": __version__,
            "runs": [{k: r[k] for k in ("id", "request", "project", "status", "created_at", "finished_at")}
                     for r in runs],
            "projects": list(dict.fromkeys(r["project"] for r in runs if r["project"]))[:10],
            "notes": [dict(m) for m in self.store.memos("draft")],
            "changes": [self._change(c) for c in self.store.changes("proposed")],
            "team": self._team, "team_error": self._team_error, "scanning": self._scanning,
            "job": job.public() if job else None,
            "question": self.question.public() if self.question else None,
        }

    @staticmethod
    def _change(c) -> dict:
        return {**{k: c[k] for k in ("id", "run_id", "task_id", "worker", "project", "stat", "status")},
                "files": json.loads(c["files"])}

    def _get_run(self, run_id: str):
        run = self.store.get_run(run_id)
        if run is None:
            raise ApiError("Run not found.", 404)
        return run

    def run(self, run_id: str) -> dict:
        r = self._get_run(run_id)
        try:
            plan = json.loads(r["plan_json"] or "{}")
        except ValueError:
            plan = {}
        planned = {t.get("id"): t for t in plan.get("tasks", [])}
        tasks = []
        for t in self.store.tasks(run_id):
            p = planned.get(t["id"], {})
            tasks.append({**{k: t[k] for k in ("id", "title", "role", "capability", "status", "attempt", "error",
                                               "started_at", "finished_at")},
                          "worker": t["worker"] or p.get("worker"), "has_output": bool(t["output_path"]),
                          "depends_on": p.get("depends_on", []), "rationale": p.get("rationale", ""),
                          "instructions": p.get("instructions", ""), "writes": bool(p.get("writes"))})
        events = [{"at": e["at"], "text": line} for e in self.store.events(run_id) if (line := _event_line(e))]
        active = [j.run_id for j in (self.job, self.question) if j and not j.done]
        asked = self.question and not self.question.done and self.question.run_id == run_id
        return {
            **{k: r[k] for k in ("id", "request", "project", "status", "created_at", "finished_at")},
            "finished": r["status"] in FINISHED,
            "ours": run_id in active,
            "messages": [dict(m) for m in self.store.messages(run_id)], "answering": bool(asked),
            "summary": plan.get("summary", ""), "tasks": tasks, "events": events[-100:],
            "notes": [dict(m) for m in self.store.memos(run=run_id)],
            "changes": [self._change(c) for c in self.store.changes(run=run_id)],
            "report": self._read(r["report_path"]) if r["report_path"] else "",
        }

    @staticmethod
    def _read(path: str) -> str:
        try:
            return Path(path).read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            return f"The file cannot be read: {e}"

    def output(self, run_id: str, task_id: str) -> dict:
        self._get_run(run_id)
        for t in self.store.tasks(run_id):
            if t["id"] == task_id and t["output_path"]:
                return {"text": self._read(t["output_path"])}
        raise ApiError("This task has no output.", 404)

    def diff(self, change_id: int) -> dict:
        c = self.store.get_change(change_id)
        if c is None:
            raise ApiError("Change not found.", 404)
        path = Path(c["patch_path"])
        # the user must see exactly what 'apply' would accept
        if not path.is_file() or workspace.sha256_file(path) != c["sha256"]:
            raise ApiError("The patch file is missing or was changed after it was recorded.", 409)
        return {**self._change(c), "diff": path.read_text(encoding="utf-8", errors="replace")}

    @staticmethod
    def folders(path: str) -> dict:
        """Folder picker: a browser cannot tell a page the path of a folder on disk."""
        here = Path(path).expanduser() if path else Path.home()
        if not here.is_absolute() or not here.is_dir():
            raise ApiError(f"Folder not found: {path}", 404)
        here = here.resolve()
        names = []
        try:
            with os.scandir(here) as entries:
                for e in entries:
                    try:
                        if e.is_dir() and not e.name.startswith((".", "$")):
                            names.append(e.name)
                    except OSError:
                        continue
        except OSError as e:
            raise ApiError(f"This folder cannot be opened: {e.strerror}", 403) from None
        folders = [{"name": n, "path": str(here / n)} for n in sorted(names, key=str.casefold)]
        parent = str(here.parent) if here.parent != here else None
        if parent is None and os.name == "nt":  # at a drive root: offer the other drives
            folders += [{"name": f"{d}:\\", "path": f"{d}:\\"} for d in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
                        if f"{d}:\\" != str(here) and os.path.isdir(f"{d}:\\")]
        return {"path": str(here), "parent": parent, "folders": folders, "git": workspace.is_git_repo(here)}

    # --- acting -----------------------------------------------------------------
    @staticmethod
    def _folder(project: str) -> str | None:
        project = project.strip()
        if not project:
            return None
        p = Path(project).expanduser()
        if not p.is_absolute() or not p.is_dir():
            raise ApiError(f"Project folder not found: {project}")
        return str(p.resolve())

    def start(self, request: str, project: str, write: bool) -> None:
        request = request.strip()
        if not request:
            raise ApiError("Describe the job first.")
        project = self._folder(project)
        if write and not (project and workspace.is_git_repo(project)):
            raise ApiError("Code changes need a project folder that is the root of a git repository.")
        with self._lock:
            # one at a time: stopping kills every agent process this program started
            if self.job and not self.job.done:
                raise ApiError("The team is already working on a job.", 409)
            job = self.job = Job(request, project, write)
            job.thread = threading.Thread(target=self._work, args=(job,), daemon=True)
            job.thread.start()

    def _work(self, job: Job) -> None:
        try:
            job.log.append("Checking the team…")
            orch = Orchestrator(self.load(self.config_path), self.adapters, self.store,
                                notify=job.log.append, allow_writes=job.write)
            self._set_team(orch.router)
            job.attach(orch)
            orch.run(job.request, job.project, job.wait_for_decision)
        except KeyboardInterrupt:
            job.log.append("Stopped.")
        except Exception as e:
            job.error = str(e) or type(e).__name__
        finally:
            job.done = True

    def ask(self, question: str, project: str, run_id: str | None, act: bool = False) -> None:
        question = question.strip()
        if not question:
            raise ApiError("Write a question first.")
        if run_id is not None:
            self._get_run(run_id)
            folder = None  # the leader reads the run's own project
        else:
            folder = self._folder(project)
        with self._lock:
            if self.question and not self.question.done:
                raise ApiError("The leader is still answering your last question.", 409)
            if self.job and self.job.stopping and not self.job.done:
                raise ApiError("The job is still stopping. Try again in a moment.", 409)
            q = self.question = Job(question, folder)
            q.thread = threading.Thread(target=self._answer, args=(q, run_id, act), daemon=True)
            q.thread.start()

    def _answer(self, q: Job, run_id: str | None, act: bool) -> None:
        try:
            config = self.load(self.config_path)
            # no quota query: it takes seconds, and a leader without quota falls back to the next one
            orch = Orchestrator(config, self.adapters, self.store, Router(config, self.adapters, query_quota=False),
                                notify=q.log.append)
            q.attach(orch)
            orch.ask(q.request, q.project, run_id, act)
        except KeyboardInterrupt:
            pass
        except Exception as e:
            q.error = str(e) or type(e).__name__
        finally:
            q.done = True

    def _running(self) -> Job:
        job = self.job
        if job is None or job.done:
            raise ApiError("No job is running.", 409)
        return job

    def decide_plan(self, run_id: str, approved: bool) -> None:
        job = self._running()
        if job.run_id != run_id:
            raise ApiError("This plan belongs to another run.", 409)
        job.decide(approved)

    def stop(self) -> None:
        """Stopping kills every agent process of this program, so a job and a question stop together."""
        active = [j for j in (self.job, self.question) if j and not j.done]
        if not active:
            raise ApiError("Nothing is running.", 409)
        for j in active:
            j.stop()

    def decide_note(self, note_id: int, status: str) -> None:
        if status not in ("approved", "rejected"):
            raise ApiError("Unknown decision.")
        if not self.store.set_memo_status(note_id, status):
            raise ApiError("Note not found.", 404)

    def decide_change(self, change_id: int, action: str) -> str:
        if action == "apply":
            try:
                return workspace.apply_change(self.store, change_id)
            except workspace.WorkspaceError as e:
                raise ApiError(str(e), 409) from None
        if action != "reject":
            raise ApiError("Unknown decision.")
        if not workspace.reject_change(self.store, change_id):
            raise ApiError("This change was already decided or does not exist.", 409)
        return f"Change #{change_id} rejected."

    def close(self) -> None:
        active = [j for j in (self.job, self.question) if j and not j.done]
        for j in active:
            j.stop()
        for j in active:
            j.thread.join(timeout=20)
        if not any(j.thread.is_alive() for j in active):  # never close the database under a thread that is still writing
            self.store.close()


class Server(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows this option would let two programs listen on the same port
    allow_reuse_address = os.name != "nt"

    def __init__(self, app: App, port: int = 0, key: str | None = None):
        super().__init__(("127.0.0.1", port), Handler)
        self.app = app
        self.key = key or secrets.token_urlsafe(24)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}/#key={self.key}"


class Handler(BaseHTTPRequestHandler):
    server: Server
    timeout = 30

    def log_message(self, format: str, *args) -> None:
        pass

    def _send(self, body: bytes, kind: str, status: int = 200) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
                         "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, data: dict, status: int = 200) -> None:
        self._send(json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8", status)

    def _allowed(self) -> bool:
        """Only this computer's own page. The port may differ (SSH tunnel), the host name may not."""
        host = self.headers.get("Host", "")
        if not re.fullmatch(r"(127\.0\.0\.1|localhost)(:\d+)?", host, re.IGNORECASE):
            return False
        origin = self.headers.get("Origin")
        return origin is None or origin.lower() == f"http://{host.lower()}"

    def _handle(self, method: str) -> None:
        try:
            if not self._allowed():
                raise ApiError("Request refused.", 403)
            url = urlsplit(self.path)
            if method == "GET" and url.path in STATIC:
                name, kind = STATIC[url.path]
                return self._send(resources.files("ai_team").joinpath("ui", name).read_bytes(), kind)
            if not url.path.startswith("/api/"):
                raise ApiError("Not found.", 404)
            if not secrets.compare_digest(self.headers.get("X-AI-Team-Key", "").encode(), self.server.key.encode()):
                raise ApiError("Missing or wrong key. Open the address that ai-team printed.", 401)
            parts = [unquote(p) for p in url.path[len("/api/"):].split("/")]
            if method == "GET":
                self._json(self._get(parts, parse_qs(url.query)))
            else:
                self._json(self._post(parts, self._body()))
        except ApiError as e:
            self._json({"error": str(e)}, e.status)
        except (ConnectionError, TimeoutError):
            self.close_connection = True
        except Exception as e:
            self._json({"error": f"{type(e).__name__}: {e}"}, 500)

    def _body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ApiError("Invalid request.") from None
        if not 0 <= length <= MAX_BODY:
            raise ApiError("The request is too large.", 413)
        try:
            data = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            raise ApiError("Invalid request.") from None
        if not isinstance(data, dict):
            raise ApiError("Invalid request.")
        return data

    def _get(self, parts: list[str], query: dict) -> dict:
        app = self.server.app
        match parts:
            case ["state"]:
                return app.state()
            case ["folders"]:
                return app.folders(query.get("path", [""])[0])
            case ["runs", run_id]:
                return app.run(run_id)
            case ["runs", run_id, "outputs", task_id]:
                return app.output(run_id, task_id)
            case ["changes", cid] if cid.isdecimal():
                return app.diff(int(cid))
        raise ApiError("Not found.", 404)

    def _post(self, parts: list[str], body: dict) -> dict:
        app, message = self.server.app, ""
        match parts:
            case ["jobs"]:
                app.start(str(body.get("request") or ""), str(body.get("project") or ""), body.get("write") is True)
            case ["questions"]:
                run_id = body.get("run_id")
                app.ask(str(body.get("question") or ""), str(body.get("project") or ""),
                        None if run_id is None else str(run_id), body.get("act") is True)
            case ["plan"]:
                app.decide_plan(str(body.get("run_id")), body.get("approve") is True)
            case ["stop"]:
                app.stop()
            case ["team"]:
                app.refresh_team()
            case ["notes", nid] if nid.isdecimal():
                app.decide_note(int(nid), str(body.get("status")))
            case ["changes", cid] if cid.isdecimal():
                message = app.decide_change(int(cid), str(body.get("action")))
            case ["quit"]:
                app.quit.set()
            case _:
                raise ApiError("Not found.", 404)
        return {"ok": True, "message": message}

    def do_GET(self) -> None:
        self._handle("GET")

    def do_POST(self) -> None:
        self._handle("POST")


# --- window -----------------------------------------------------------------------
def find_app_browser(platform: str = sys.platform, which: Callable[[str], str | None] = shutil.which,
                     exists: Callable[[str], bool] = os.path.isfile, env=os.environ) -> str | None:
    """A Chromium-based browser can show a page as a window of its own (--app)."""
    if platform == "win32":
        roots = [env.get(v) for v in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")]
        tails = [r"Google\Chrome\Application\chrome.exe", r"Microsoft\Edge\Application\msedge.exe",
                 r"BraveSoftware\Brave-Browser\Application\brave.exe"]
        paths = [f"{root}\\{tail}" for tail in tails for root in roots if root]
    elif platform == "darwin":
        names = ["Google Chrome", "Microsoft Edge", "Brave Browser", "Chromium"]
        paths = [f"{base}/Applications/{n}.app/Contents/MacOS/{n}" for n in names for base in ("", env.get("HOME", ""))]
    else:
        paths = []
        for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "microsoft-edge",
                     "brave-browser"):
            if found := which(name):
                return found
    return next((p for p in paths if exists(p)), None)


def open_app_window(url: str) -> None:
    browser = find_app_browser()
    if browser:
        try:
            subprocess.Popen([browser, f"--app={url}", "--window-size=1280,840"], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return
        except OSError:
            pass
    webbrowser.open(url)


def make_server(app: App, port: int | None) -> Server:
    if port is not None:
        return Server(app, port)
    try:
        return Server(app, DEFAULT_PORT)
    except OSError:  # in use, for example by another ai-team window
        return Server(app, 0)


def serve(config_path: Path | None = None, port: int | None = None, open_window: bool = True) -> int:
    app = App(config_path)
    try:
        server = make_server(app, port)
    except (OSError, OverflowError) as e:
        print(f"Port {port} cannot be used: {e}", file=sys.stderr)
        app.store.close()
        return 1
    threading.Thread(target=server.serve_forever, daemon=True).start()
    app.refresh_team()
    print(f"ai-team {__version__} is open at:\n  {server.url}\nThe address contains your key; do not share it. "
          "Ctrl+C closes ai-team.")
    if open_window:
        open_app_window(server.url)
    try:
        while not app.quit.wait(0.5):  # short waits so Ctrl+C is caught on Windows
            pass
    except KeyboardInterrupt:
        pass
    print("Closing…")
    server.shutdown()
    server.server_close()
    app.close()
    return 0
