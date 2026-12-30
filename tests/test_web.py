from __future__ import annotations

import http.client
import json
import re
import subprocess
import threading
import time
from pathlib import Path

import pytest

from ai_team.adapters import RunResult
from ai_team.web import App, Server, find_app_browser, make_server

from .conftest import FakeAdapter

PLAN = {"summary": "test plan", "tasks": [
    {"id": "one", "title": "First", "role": "dev", "capability": "code", "worker": "a", "depends_on": [],
     "instructions": "do it", "rationale": "best at code"},
    {"id": "two", "title": "Second", "role": "dev", "capability": "code", "worker": "a", "depends_on": ["one"],
     "instructions": "do more"}]}


def _respond(prompt, model, schema):
    if schema is not None:
        return RunResult(True, "{}", PLAN)
    if prompt.startswith("You are the team lead."):
        return RunResult(True, "# Final report")
    return RunResult(True, "output\n\n## MEMO\n- uses SQLite")


class Client:
    def __init__(self, server):
        self.port, self.key = server.server_address[1], server.key

    def raw(self, method, path, body=None, **headers):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            c.request(method, path, body, headers)
            r = c.getresponse()
            return r.status, dict(r.getheaders()), r.read()
        finally:
            c.close()

    def __call__(self, path, body=None, expect=200):
        status, _, data = self.raw("GET" if body is None else "POST", "/api/" + path,
                                   None if body is None else json.dumps(body), **{"X-AI-Team-Key": self.key})
        assert status == expect, data
        return json.loads(data)

    def until(self, condition, timeout=10):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            s = self("state")
            if condition(s):
                return s
            time.sleep(0.02)
        raise AssertionError(f"timed out: {s['job']}")


@pytest.fixture
def make(config, store):
    servers = []

    def build(respond=_respond, **kw):
        adapters = {"x": FakeAdapter("x", respond, **kw), "y": FakeAdapter("y", respond, **kw)}
        server = Server(App(store=store, adapters=adapters, load=lambda path: config))
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        servers.append(server)
        client = Client(server)
        client.app, client.adapters = server.app, adapters
        return client

    yield build
    for s in servers:
        if s.app.job and not s.app.job.done:
            s.app.job.stop()
            s.app.job.thread.join(10)
        s.shutdown()
        s.server_close()


awaiting = lambda s: s["job"]["awaiting_plan"]
done = lambda s: s["job"]["done"]


def test_a_job_waits_for_approval_then_produces_a_report(make):
    api = make()
    api("jobs", {"request": "job"})
    run_id = api.until(awaiting)["job"]["run_id"]
    run = api(f"runs/{run_id}")
    assert [t["status"] for t in run["tasks"]] == ["pending", "pending"]
    assert run["tasks"][0]["rationale"] == "best at code" and run["tasks"][1]["depends_on"] == ["one"]
    api("jobs", {"request": "second"}, expect=409)
    api("plan", {"run_id": "another", "approve": True}, expect=409)
    api("plan", {"run_id": run_id, "approve": True})
    state = api.until(done)
    run = api(f"runs/{run_id}")
    assert run["status"] == "completed" and run["report"] == "# Final report" and not run["ours"]
    assert api(f"runs/{run_id}/outputs/one")["text"].startswith("output")
    api(f"runs/{run_id}/outputs/nope", expect=404)
    note = state["notes"][0]
    api(f"notes/{note['id']}", {"status": "approved"})
    assert note["id"] not in [n["id"] for n in api("state")["notes"]]


def test_a_rejected_plan_runs_nothing(make):
    api = make()
    api("jobs", {"request": "job"})
    run_id = api.until(awaiting)["job"]["run_id"]
    api("plan", {"run_id": run_id, "approve": False})
    api.until(done)
    assert api(f"runs/{run_id}")["status"] == "rejected"
    assert all(c["schema"] is not None for a in api.adapters.values() for c in a.calls)


def test_stop_while_the_plan_waits(make):
    api = make()
    api("jobs", {"request": "job"})
    run_id = api.until(awaiting)["job"]["run_id"]
    api("stop", {})
    api.until(done)
    assert api(f"runs/{run_id}")["status"] == "cancelled"
    api("stop", {}, expect=409)


def test_stop_while_an_agent_works_then_a_new_job_starts(make):
    working, release = threading.Event(), threading.Event()

    def respond(prompt, model, schema):
        if schema is None and "YOUR TASK" in prompt:
            working.set()
            release.wait(10)
        return _respond(prompt, model, schema)

    api = make(respond)
    api("jobs", {"request": "job"})
    run_id = api.until(awaiting)["job"]["run_id"]
    api("plan", {"run_id": run_id, "approve": True})
    assert working.wait(10)
    api("stop", {})
    api.until(done)
    api("jobs", {"request": "next"})  # clears the process-wide stop flag while the old agent still returns
    api.until(awaiting)
    release.set()
    time.sleep(0.3)
    run = api(f"runs/{run_id}")
    assert run["status"] == "cancelled"
    assert [t["status"] for t in run["tasks"]] == ["cancelled", "cancelled"]


def test_leader_failure_is_reported(make):
    api = make(lambda p, m, s: RunResult(False, error="not logged in"))
    api("jobs", {"request": "job"})
    assert "not logged in" in api.until(done)["job"]["error"]


@pytest.mark.parametrize("headers, status", [
    ({}, 401),
    ({"X-AI-Team-Key": "wrong"}, 401),
    ({"Host": "evil.example"}, 403),
    ({"Host": "127.0.0.1.evil.example"}, 403),
    ({"Origin": "http://evil.example"}, 403),
    ({"Origin": "null"}, 403),
])
def test_foreign_requests_are_refused(make, headers, status):
    api = make()
    if status == 403:
        headers = {"X-AI-Team-Key": api.key, **headers}
    assert api.raw("GET", "/api/state", **headers)[0] == status
    assert api.raw("POST", "/api/jobs", "{}", **headers)[0] == status
    assert api.app.job is None


def test_a_tunnel_on_another_port_works(make):
    api = make()
    headers = {"Host": "localhost:9999", "Origin": "http://localhost:9999", "X-AI-Team-Key": api.key}
    assert api.raw("GET", "/api/state", **headers)[0] == 200


def test_page_is_served_without_the_key_in_it(make):
    api = make()
    for path in ("/", "/app.js", "/style.css", "/icon.png"):
        status, headers, body = api.raw("GET", path)
        assert status == 200 and body and api.key.encode() not in body
        assert "script-src 'self'" in headers["Content-Security-Policy"]
    assert api.raw("GET", "/../web.py")[0] == 404


def test_every_element_the_script_uses_exists():
    ui = Path(__file__).parent.parent / "ai_team" / "ui"
    ids = set(re.findall(r'id="(\w+)"', (ui / "index.html").read_text(encoding="utf-8")))
    assert set(re.findall(r'\$\("(\w+)"\)', (ui / "app.js").read_text(encoding="utf-8"))) <= ids


def test_bad_input_is_refused(make, tmp_path):
    api = make()
    api("jobs", {"request": "  "}, expect=400)
    api("jobs", {"request": "x", "project": str(tmp_path / "missing")}, expect=400)
    api("jobs", {"request": "x", "project": str(tmp_path), "write": True}, expect=400)
    api("notes/999", {"status": "approved"}, expect=404)
    api("notes/1", {"status": "draft"}, expect=400)
    api("runs/missing", expect=404)
    api("unknown", expect=404)


def test_folder_picker(make, tmp_path):
    (tmp_path / "Ünal proje").mkdir()
    (tmp_path / ".hidden").mkdir()
    (tmp_path / "file.txt").write_text("x")
    f = make().app.folders(str(tmp_path))
    assert [d["name"] for d in f["folders"] if d["name"] != "data"] == ["Ünal proje"]
    assert f["parent"] == str(tmp_path.resolve().parent) and f["git"] is False


def test_change_is_shown_applied_and_a_tampered_patch_is_refused(make, store, tmp_path):
    from ai_team.workspace import sha256_file
    repo = tmp_path / "repo"
    repo.mkdir()
    git = lambda *a: subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *a],
                                    check=True, capture_output=True)
    git("init", "-q")
    git("config", "core.autocrlf", "false")
    (repo / "a.txt").write_bytes(b"old\n")
    git("add", "."), git("commit", "-qm", "x")
    run_id = store.create_run("job", str(repo))
    patch = tmp_path / "p.patch"
    patch.write_bytes(b"--- a/a.txt\n+++ b/a.txt\n@@ -1 +1 @@\n-old\n+new\n")
    ids = [store.add_change(run_id, "one", "a", str(repo), str(patch), sha256_file(patch), "1 file", ["a.txt"])
           for _ in range(2)]
    api = make()
    assert "+new" in api(f"changes/{ids[0]}")["diff"]
    assert "applied" in api(f"changes/{ids[0]}", {"action": "apply"})["message"]
    assert (repo / "a.txt").read_bytes() == b"new\n"
    patch.write_bytes(b"something else")
    api(f"changes/{ids[1]}", expect=409)
    api(f"changes/{ids[1]}", {"action": "apply"}, expect=409)
    api(f"changes/{ids[1]}", {"action": "reject"})
    assert api("state")["changes"] == []


def test_a_busy_default_port_falls_back_to_a_free_one(make, monkeypatch):
    api = make()
    monkeypatch.setattr("ai_team.web.DEFAULT_PORT", api.port)
    other = make_server(api.app, None)
    try:
        assert other.server_address[1] != api.port
    finally:
        other.server_close()


def test_browser_lookup_on_each_platform():
    none = lambda *_: None
    edge = r"C:\PF86\Microsoft\Edge\Application\msedge.exe"
    assert find_app_browser("win32", none, lambda p: p == edge, {"ProgramFiles(x86)": r"C:\PF86"}) == edge
    chrome = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    assert find_app_browser("darwin", none, lambda p: p == chrome, {"HOME": "/Users/u"}) == chrome
    assert find_app_browser("linux", lambda n: "/usr/bin/chromium" if n == "chromium" else None, none, {}) \
        == "/usr/bin/chromium"
    assert find_app_browser("linux", none, none, {}) is None


def _asking(prompt, model, schema):
    if "THE USER'S QUESTION" in prompt:
        return RunResult(True, "the answer")
    return _respond(prompt, model, schema)


answered = lambda s: s["question"]["done"]


def _questions(api):
    return [c for a in api.adapters.values() for c in a.calls if "THE USER'S QUESTION" in c["prompt"]]


def test_a_question_is_answered_without_a_plan_and_can_be_followed_up(make, tmp_path):
    api = make(_asking)
    api("questions", {"question": "how does it work?", "project": str(tmp_path)})
    run_id = api.until(answered)["question"]["run_id"]
    run = api(f"runs/{run_id}")
    assert run["status"] == "answered" and run["tasks"] == [] and run["messages"][0]["answer"] == "the answer"
    api("questions", {"question": "and then?", "run_id": run_id})
    api.until(answered)
    assert len(api(f"runs/{run_id}")["messages"]) == 2 and len(api("state")["runs"]) == 1
    first, second = _questions(api)
    assert first["read_only"] and first["workdir"] == second["workdir"] == tmp_path.resolve()
    assert "how does it work?" in second["prompt"] and "the answer" in second["prompt"]
    api("questions", {"question": " "}, expect=400)
    api("questions", {"question": "x", "run_id": "missing"}, expect=404)


def test_a_question_about_a_plan_that_waits_for_approval(make):
    api = make(_asking)
    api("jobs", {"request": "job"})
    run_id = api.until(awaiting)["job"]["run_id"]
    api("questions", {"question": "why this model?", "run_id": run_id})
    assert api.until(answered)["job"]["awaiting_plan"]
    assert "best at code" in _questions(api)[0]["prompt"]
    assert api(f"runs/{run_id}")["status"] == "plan_ready"
    api("plan", {"run_id": run_id, "approve": True})
    api.until(done)
    assert api(f"runs/{run_id}")["status"] == "completed"
    api("questions", {"question": "summary?", "run_id": run_id})
    api.until(answered)
    assert "# Final report" in _questions(api)[1]["prompt"]
    assert api(f"runs/{run_id}")["status"] == "completed"


def test_a_failed_and_a_stopped_question_are_recorded(make):
    release = threading.Event()

    def respond(prompt, model, schema):
        if "slow" in prompt:
            release.wait(10)
        return RunResult(False, error="not logged in")

    api = make(respond)
    api("questions", {"question": "q"})
    s = api.until(answered)
    assert "not logged in" in api(f"runs/{s['question']['run_id']}")["messages"][0]["error"]
    api("questions", {"question": "slow"})
    run_id = api.until(lambda s: s["question"]["run_id"])["question"]["run_id"]
    api("questions", {"question": "another"}, expect=409)
    api("stop", {})
    api.until(answered)
    release.set()
    run = api(f"runs/{run_id}")
    assert run["status"] == "cancelled" and run["messages"][0]["error"] == "stopped by user"


def test_the_leader_acts_only_when_allowed_and_never_twice(make, tmp_path):
    api = make(_asking, can_act=True)
    api("questions", {"question": "q", "project": str(tmp_path)})
    run_id = api.until(answered)["question"]["run_id"]
    api("questions", {"question": "save it", "run_id": run_id, "act": True})
    api.until(answered)
    first, second = _questions(api)
    assert first["read_only"] and not first["commands"] and "NOT change" in first["prompt"]
    assert second["commands"] and not second["read_only"] and "allowed you to use the terminal" in second["prompt"]
    assert any("may run commands" in e["text"] for e in api(f"runs/{run_id}")["events"])

    failing = make(lambda p, m, s: RunResult(False, error="crashed half way"), can_act=True)
    failing("questions", {"question": "do it", "act": True})
    assert "crashed" in failing.until(answered)["question"]["error"]
    assert len(_questions(failing)) == 1


def test_a_leader_without_a_terminal_refuses_to_act(make):
    api = make(_asking)
    api("questions", {"question": "do it", "act": True})
    assert "Claude Code" in api.until(answered)["question"]["error"] and _questions(api) == []
