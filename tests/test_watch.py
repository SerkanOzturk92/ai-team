from __future__ import annotations

from types import SimpleNamespace

from ai_team.watch import render


def _task(id, worker, **kw):
    return SimpleNamespace(id=id, title=id, role="r", capability="code", worker=worker, **kw)


def test_render_shows_progress_task_states_and_notes(store):
    rid = store.create_run("Review the project", None)
    store.update_run(rid, status="running",
                     plan_json='{"summary": "s", "tasks": [{"id": "a"}, {"id": "b", "depends_on": ["a"]}, {"id": "c"}]}')
    for t in ("a", "b", "c"):
        store.add_task(rid, _task(t, "claude-opus"))
    store.update_task(rid, "a", status="running", attempt=1, started_at="2026-12-07T10:00:00+00:00")
    store.update_task(rid, "c", status="done", attempt=1, started_at="2026-12-07T10:00:00+00:00",
                      finished_at="2026-12-07T10:01:30+00:00")
    store.event(rid, "task_started", task="a", worker="claude-opus", attempt=1)
    store.add_memo("Uses Godot 4.7", "draft", rid, "a", "claude-opus")

    frame = render(store, rid, width=100, colour=False)
    assert "1/3 tasks" in frame and "33%" in frame
    assert "running" in frame
    assert "waiting for a" in frame
    assert "done in 1m 30s" in frame
    assert "▶ a started on claude-opus" in frame
    assert "📝 a: Uses Godot 4.7" in frame
    assert "\033[" not in frame


def test_render_while_planning_and_unknown_run(store):
    rid = store.create_run("job", None)
    assert "planning" in render(store, rid, colour=False)
    assert render(store, "nope", colour=False) == "Run not found."


def test_tasks_left_running_in_a_finished_run_show_as_interrupted(store):
    rid = store.create_run("job", None)
    store.add_task(rid, _task("a", "x"))
    store.update_task(rid, "a", status="running", attempt=1, started_at="2026-12-07T10:00:00+00:00")
    store.update_run(rid, status="cancelled", finished_at="2026-12-07T10:00:30+00:00")
    frame = render(store, rid, colour=False)
    assert "⛔ a" in frame and "interrupted" in frame and "running" not in frame.split("Recent")[0].split("tasks")[-1]
