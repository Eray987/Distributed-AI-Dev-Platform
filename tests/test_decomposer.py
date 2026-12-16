"""Decomposer tests. conftest.py sets LLM_MOCK=1, so no model is called."""

import json
import uuid

import pytest

from dap.master.core import decomposer
from dap.shared.enums import SPRINT1_TASK_TYPES, TaskType
from dap.shared.schemas import LLMResponse, TaskCreate

REQUIREMENT = "A library app where members borrow and return books."


def _answer(text: str) -> LLMResponse:
    return LLMResponse(text=text, prompt_tokens=0, completion_tokens=0, duration_ms=0)


def _assert_valid(tasks: list[TaskCreate]) -> None:
    assert all(isinstance(t, TaskCreate) for t in tasks)
    assert {t.type for t in tasks} == set(SPRINT1_TASK_TYPES)
    ids = {t.id for t in tasks}
    assert len(ids) == len(tasks)
    for t in tasks:
        uuid.UUID(t.id, version=4)
        assert set(t.depends_on) <= ids
        assert t.id not in t.depends_on


def test_mock_answer_becomes_cards_with_uuid_dependencies():
    tasks = decomposer.decompose(REQUIREMENT)
    _assert_valid(tasks)
    assert len(tasks) == 7
    by_title = {t.title: t for t in tasks}
    assert by_title["Database: CRUD and business-rule functions"].depends_on == [
        by_title["Database: schema, tables and sample data"].id]
    assert by_title["Backend: CRUD routes for every record"].depends_on == [
        by_title["Database: CRUD and business-rule functions"].id]
    assert by_title["Frontend: layout, dashboard and record sections"].depends_on == [
        by_title["Backend: CRUD routes for every record"].id]
    assert sorted(by_title["Write tests"].depends_on) == sorted([
        by_title["Backend: action routes, validation and stats"].id])
    assert all(t.target_files for t in tasks)


def test_code_fences_around_json_are_accepted(monkeypatch):
    text = "```json\n" + json.dumps({"tasks": decomposer.FALLBACK_TASKS}) + "\n```"
    monkeypatch.setattr(decomposer, "chat", lambda *a, **k: _answer(text))
    _assert_valid(decomposer.decompose(REQUIREMENT))


def test_broken_answer_is_retried_once(monkeypatch):
    answers = iter(["not json", json.dumps({"tasks": decomposer.FALLBACK_TASKS})])
    calls = []

    def fake_chat(messages, **kwargs):
        calls.append(messages)
        return _answer(next(answers))

    monkeypatch.setattr(decomposer, "chat", fake_chat)
    _assert_valid(decomposer.decompose(REQUIREMENT))
    assert len(calls) == 2


@pytest.mark.parametrize("bad", [
    "not json",
    json.dumps({"subtasks": decomposer.FALLBACK_TASKS}),               # old field name
    json.dumps({"tasks": [dict(t, type="analysis") if i == 0 else t     # non-Sprint 1 type
                          for i, t in enumerate(decomposer.FALLBACK_TASKS)]}),
    json.dumps({"tasks": decomposer.FALLBACK_TASKS[:3]}),             # "testing" missing
])
def test_unusable_answers_fall_back_to_template(monkeypatch, bad):
    monkeypatch.setattr(decomposer, "chat", lambda *a, **k: _answer(bad))
    tasks = decomposer.decompose(REQUIREMENT)
    _assert_valid(tasks)
    text = " ".join(t.title + " " + t.description for t in tasks)
    assert all(t["title"] in text for t in decomposer.FALLBACK_TASKS)


def test_unknown_dependency_keys_are_dropped(monkeypatch):
    data = {"tasks": [dict(t, depends_on=t["depends_on"] + ["T99", t["key"]])
                      for t in decomposer.FALLBACK_TASKS]}
    monkeypatch.setattr(decomposer, "chat", lambda *a, **k: _answer(json.dumps(data)))
    _assert_valid(decomposer.decompose(REQUIREMENT))


def test_unreachable_model_raises_runtime_error(monkeypatch):
    def down(*args, **kwargs):
        raise RuntimeError("LLM did not answer")

    monkeypatch.setattr(decomposer, "chat", down)
    with pytest.raises(RuntimeError):
        decomposer.decompose(REQUIREMENT)


def test_two_tasks_of_one_type_are_refused(monkeypatch):
    doubled = decomposer.FALLBACK_TASKS + [dict(decomposer.FALLBACK_TASKS[1], key="T5")]
    calls = []

    def fake_chat(messages, **kwargs):
        calls.append(messages)
        return _answer(json.dumps({"tasks": doubled}))

    monkeypatch.setattr(decomposer, "chat", fake_chat)
    tasks = decomposer.decompose(REQUIREMENT)
    assert len(calls) == 2  # retried once, then the fixed template
    assert "more than one task of type backend" in calls[1][-1]["content"]
    text = " ".join(t.title + " " + t.description for t in tasks)
    assert all(t["title"] in text for t in decomposer.FALLBACK_TASKS)


def test_cards_form_a_file_scoped_dag(monkeypatch):
    reversed_tasks = [dict(t, depends_on=[]) for t in reversed(decomposer.FALLBACK_TASKS)]
    reversed_tasks[0]["title"] = "Library tests"  # the testing area, written first
    monkeypatch.setattr(decomposer, "chat",
                        lambda *a, **k: _answer(json.dumps({"tasks": reversed_tasks})))
    tasks = decomposer.decompose(REQUIREMENT)
    assert [t.type.value for t in tasks] == [
        "database", "database", "backend", "backend", "frontend", "frontend", "testing"]
    by_title = {t.title: t for t in tasks}
    one = lambda title: by_title[title].id
    assert by_title["Database: schema, tables and sample data"].depends_on == []
    assert by_title["Database: CRUD and business-rule functions"].depends_on == [
        one("Database: schema, tables and sample data")]
    assert by_title["Backend: CRUD routes for every record"].depends_on == [
        one("Database: CRUD and business-rule functions")]
    assert by_title["Backend: action routes, validation and stats"].depends_on == [
        one("Backend: CRUD routes for every record")]
    assert by_title["Frontend: layout, dashboard and record sections"].depends_on == [
        one("Backend: CRUD routes for every record")]
    assert sorted(by_title["Frontend: forms, actions and error handling"].depends_on) == sorted([
        one("Frontend: layout, dashboard and record sections"),
        one("Backend: action routes, validation and stats")])
    assert by_title["Library tests"].depends_on == [
        one("Backend: action routes, validation and stats")]


def test_every_description_names_all_records(monkeypatch):
    # Round 3e: a small model gave each task a different record; the list keeps them together.
    text = json.dumps({"records": ["team_members", "projects", "tasks"],
                       "tasks": decomposer.FALLBACK_TASKS})
    monkeypatch.setattr(decomposer, "chat", lambda *a, **k: _answer(text))
    tasks = decomposer.decompose(REQUIREMENT)
    for task in tasks:
        assert "\nRecords: team_members, projects, tasks. This task covers all of them." \
            in task.description


def test_descriptions_stay_as_they_are_without_records(monkeypatch):
    text = json.dumps({"tasks": decomposer.FALLBACK_TASKS})
    monkeypatch.setattr(decomposer, "chat", lambda *a, **k: _answer(text))
    # The reflection brief is mocked too: the LLM mock carries "records" on purpose
    # (contract section 8, the mock flow exercises the Records line), so the
    # fallback descriptions stay free of it only when the brief has none.
    monkeypatch.setattr("dap.master.core.plan.reflect",
                        lambda text: {"goal": text.strip(), "records": [], "rules": []})
    tasks = decomposer.decompose(REQUIREMENT)
    assert "Records:" not in " ".join(t.description for t in tasks)


def test_the_visual_style_rides_on_the_frontend_tasks(monkeypatch):
    monkeypatch.setattr(decomposer, "chat", lambda *a, **k: _answer(
        json.dumps({"tasks": decomposer.FALLBACK_TASKS})))
    frontends = [t for t in decomposer.decompose(REQUIREMENT, "midnight")
                 if t.type == TaskType.FRONTEND]
    assert frontends and all('data-theme="midnight"' in t.description for t in frontends)
    default = [t for t in decomposer.decompose(REQUIREMENT) if t.type == TaskType.FRONTEND]
    assert all("data-theme" not in t.description for t in default)


def test_feature_instructions_land_on_the_last_card_of_each_file(monkeypatch):
    monkeypatch.setattr(decomposer, "chat", lambda *a, **k: _answer(
        json.dumps({"tasks": decomposer.FALLBACK_TASKS})))
    tasks = decomposer.decompose(REQUIREMENT, features=["auth", "csv_export"])
    backends = [t for t in tasks if t.type == TaskType.BACKEND]
    assert "include_router(auth.router)" not in backends[0].description
    assert "include_router(auth.router)" in backends[1].description
    assert "csv_response" in backends[1].description
    # The database cards do not import the auth module: it starts in main.py.
    assert all("init_auth" not in t.description for t in tasks if t.type == TaskType.DATABASE)
