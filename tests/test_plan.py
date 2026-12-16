"""The reflection brief: bounded, normalized, never raises."""

from dap.master.core import plan


def test_a_brief_is_normalized_and_bounded():
    brief = plan.normalize_brief({
        "goal": "  Manage   a tool crib ",
        "records": [{"name": "Team Members!", "fields": ["id", "id", "email"]},
                    "tools", {"name": "team_members", "fields": []}],
        "rules": [f"rule {i}" for i in range(20)],
        "actions": ["borrow"],
        "assumptions": ["one currency"],
    })
    assert brief["goal"] == "Manage a tool crib"
    assert [record["name"] for record in brief["records"]] == ["team_members", "tools"]
    assert brief["records"][0]["fields"] == ["id", "email"]
    assert len(brief["rules"]) == 12
    assert brief["actions"] == ["borrow"]


def test_a_broken_brief_becomes_empty_instead_of_failing():
    assert plan.normalize_brief("not a brief") == plan.EMPTY_BRIEF
    assert plan.normalize_brief(None) == plan.EMPTY_BRIEF
    assert plan.normalize_brief({"records": "tools"})["records"] == []


def test_the_brief_text_and_records_are_compact():
    brief = plan.normalize_brief({"goal": "A library", "records": [{"name": "books", "fields": ["title"]}],
                                  "rules": ["a book cannot be lent twice"]})
    text = plan.brief_text(brief)
    assert "Goal: A library" in text
    assert "books (title)" in text
    assert "Rules: a book cannot be lent twice" in text
    assert plan.records_of(brief) == ["books"]


def test_computed_values_and_stats_keys_are_kept_and_given_to_the_cards_that_use_them():
    # Trials of 8 December: s["average"] that no row had, stats keys and stat ids each
    # agent named differently. The planner now fixes these names once.
    from dap.shared.enums import TaskType
    from dap.shared.schemas import TaskCreate

    brief = plan.normalize_brief({
        "records": [{"name": "students", "fields": ["full_name", "midterm", "final"]}],
        "rules": ["final >= 45 to pass"],
        "computed": ["average = 0.4 * midterm + 0.6 * final"],
        "stats": ["Total Students: every student", "class_average", "class_average: again", ""],
    })
    assert brief["computed"] == ["average = 0.4 * midterm + 0.6 * final"]
    assert brief["stats"] == ["total_students: every student", "class_average"]
    assert plan.stat_keys(brief) == ["total_students", "class_average"]
    assert "Stats: total_students: every student; class_average" in plan.brief_text(brief)
    assert plan.normalize_brief({})["computed"] == plan.normalize_brief({})["stats"] == []

    base = [TaskCreate(id=kind.value, title=kind.value, description="d", type=kind)
            for kind in (TaskType.DATABASE, TaskType.BACKEND, TaskType.FRONTEND,
                         TaskType.TESTING)]
    cards = {card.title: card.description for card in plan.expand(base, brief)}
    schema = cards["Database: schema, tables and sample data"]
    logic = cards["Database: CRUD and business-rule functions"]
    page = cards["Frontend: layout, dashboard and record sections"]
    assert "never table columns" in schema and "average = 0.4" in schema
    assert "exactly these keys: total_students: every student; class_average." in logic
    assert "GET /api/stats answers exactly these keys" in cards[
        "Backend: action routes, validation and stats"]
    assert '<span id="stat-<key>">): total_students, class_average.' in page
    assert "final >= 45" not in page  # the rules stay off the page card
    assert "average = 0.4" not in cards["Backend: CRUD routes for every record"]
    tests = cards["testing"]
    assert "final >= 45" in tests and "total_students" in tests and "average = 0.4" in tests

def test_the_records_line_comes_from_the_brief_when_the_area_descriptions_lack_it():
    # Trial 11 of 9 December: the fallback cards had no "Records: ..." line.
    from dap.shared.enums import TaskType
    from dap.shared.schemas import TaskCreate

    brief = plan.normalize_brief({"records": [{"name": "work_orders"}, {"name": "technicians"}]})
    base = [TaskCreate(id=kind.value, title=kind.value, description="d", type=kind)
            for kind in (TaskType.DATABASE, TaskType.BACKEND, TaskType.FRONTEND,
                         TaskType.TESTING)]
    for card in plan.expand(base, brief):
        assert card.description.count("This task covers all of them") == 1
        assert "Records: work_orders, technicians." in card.description
    covered = [task.model_copy(update={"description": "d\nRecords: a, b. This task covers "
                                                      "all of them."}) for task in base]
    for card in plan.expand(covered, brief):
        assert card.description.count("This task covers all of them") == 1