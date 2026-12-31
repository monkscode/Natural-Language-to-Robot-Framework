"""An element on a page our click opened in a new tab: from browser-service's `tab` marks to the finished test.

browser-service is a stand-in here (its answer is given); its own side is tests/test_agent/test_live_new_tab.py there.
"""

import json
import logging
from unittest.mock import MagicMock, patch

import pytest

from src.backend.crew_ai.element_identification import build_elements, identify_elements, step_needs_locator
from src.backend.crew_ai.library_context import BrowserLibraryContext
from src.backend.crew_ai.plan_check import dropped_steps, only_adds, plan_misses
from src.backend.crew_ai.robot_code_normalizer import insert_change_waits, remove_tab_switches
from src.backend.crew_ai.tasks import RobotTasks
from src.backend.services.dryrun_service import extract_and_normalize_robot_code
from tests.test_crew_ai.test_element_identification import CLOSE, OPEN, _mapping_entry, _step

NEW = "${tab_1}=    Switch Page    NEW"
BACK = "${tab_2}=    Switch Page    ${tab_1}"
CLICK, READ = _step("Click", "Annual report link"), _step("Get Text", "report title", "2026")
END = _step("Get Text", "last line")


def written(*steps, tabs):
    """The merged steps, each as its line, its locator or its keyword, and the whole answer. `tabs`: per element
    (tab, the element that opened it), or None for one that was not found."""
    def run_tool(elements, url, user_query):
        assert len(elements) == len(tabs)
        return {"status": "success", "locator_mapping": {
            e["id"]: {"found": False} if at is None else _mapping_entry(
                f"id={e['id']}", tab=at[0], **({"tab_opened_by": at[1]} if at[1] else {}))
            for e, at in zip(elements, tabs)}}
    out = identify_elements([dict(step) for step in (OPEN, *steps, CLOSE)], "read the report", run_tool=run_tool)
    lines = [step.get("line") or step.get("locator") or step["keyword"] for step in out["steps"]]
    return lines[1:-1], out


# ---------------------------------------------------------------------------
# Where the line stands
# ---------------------------------------------------------------------------

def test_the_test_goes_to_the_new_tab_right_after_the_click():
    lines, out = written(CLICK, READ, tabs=[(1, None), (2, "elem_1")])
    assert lines == ["id=elem_1", NEW, "id=elem_2"]
    assert out["summary"] == {"total_elements": 2, "found": 2, "not_found": 0} and out["not_found"] == []


def test_steps_without_an_element_run_in_the_new_tab():
    wait = _step("Sleep", value="1s")
    assert written(CLICK, wait, READ, tabs=[(1, None), (2, "elem_1")])[0] == ["id=elem_1", NEW, "Sleep", "id=elem_2"]


def test_back_to_the_first_tab_and_again_to_the_second():
    lines, _ = written(CLICK, READ, END, _step("Click", "More button"),
                       tabs=[(1, None), (2, "elem_1"), (1, None), (2, "elem_1")])
    assert lines == ["id=elem_1", NEW, "id=elem_2", BACK, "id=elem_3",
                     "${tab_1}=    Switch Page    ${tab_2}", "id=elem_4"]


def test_a_login_window_that_closes_itself():
    lines, _ = written(_step("Click", "Sign in button"), _step("Fill Text", "user name", "ann"), _step("Click", "Log in button"),
                       END, tabs=[(1, None), (2, "elem_1"), (2, "elem_1"), (1, None)])
    assert lines == ["id=elem_1", NEW, "id=elem_2", "id=elem_3", BACK, "id=elem_4"]


def test_a_tab_opened_from_the_new_tab():
    lines, _ = written(CLICK, _step("Click", "Details link"), READ, tabs=[(1, None), (2, "elem_1"), (3, "elem_2")])
    assert lines == ["id=elem_1", NEW, "id=elem_2", "${tab_2}=    Switch Page    NEW", "id=elem_3"]


def test_an_element_of_the_first_tab_used_again_after_going_back_is_used_there():
    lines, _ = written(END, CLICK, READ, _step("Go Back"), END, tabs=[(1, None), (1, None), (2, "elem_2")])
    assert lines == ["id=elem_1", "id=elem_2", NEW, "id=elem_3", "Go Back", BACK, "id=elem_1"]


BOX, LOGO = _step("Fill Text", "search box", "shoes"), _step("Get Text", "logo", "Acme")


@pytest.mark.parametrize("steps, tabs", [
    ((LOGO, CLICK, READ, LOGO), [(1, None), (1, None), (2, "elem_2")]),
    ((BOX, CLICK, READ, BOX, _step("Click", "search button")), [(1, None), (1, None), (2, "elem_2"), (2, "elem_2")]),
], ids=["a check of the first tab only", "typed on one tab, clicked on the other"])
def test_an_element_used_before_and_after_the_tab_changed_is_no_sure_way_back(steps, tabs):
    """One description is one element is one tab: is the first one meant, or the same one on the new tab? Said in amber."""
    lines, out = written(*steps, tabs=tabs)
    assert not [line for line in lines if "Switch Page" in line]
    assert [entry["description"] for entry in out["not_found"]][:1] == ["report title"]


# ---------------------------------------------------------------------------
# Nothing is written
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("tabs", [
    [(1, None), (1, None)],                       # an advert, a download, a tab only looked into: the agent stayed
    [(1, None), None],
    [(None, None), (None, None)],                 # an older browser-service names no tab
])
def test_one_tab_is_as_before(tabs):
    lines, out = written(CLICK, READ, tabs=tabs)
    assert not [line for line in lines if "Switch Page" in line]
    assert out["summary"]["found"] == sum(tab is not None for tab in tabs)


LOOP = {"loop_type": "FOR", "loop_source": "report links"}


@pytest.mark.parametrize("steps, tabs", [
    ((CLICK, READ), [(1, None), (2, None)]),                                       # two at once, or the agent's own
    (({**CLICK, **LOOP}, READ), [(1, None), (2, "elem_1")]),
    (({**CLICK, "loop_type": "REPEAT"}, READ), [(1, None), (2, "elem_1")]),
    (({**CLICK, "condition_type": "IF", "condition_value": "$a"}, READ), [(1, None), (2, "elem_1")]),
    ((_step("Press Keys", "Annual report link", "Enter"), READ), [(1, None), (2, "elem_1")]),  # the test clicks nothing
    ((CLICK, _step("Sleep", value="1s"), CLICK, READ), [(1, None), (2, "elem_1")]),          # which of the two clicks?
    ((CLICK, _step("Fill Text", "search box", "a"), READ), [(1, None), (1, None), (2, "elem_1")]),  # not right after it
    ((CLICK, READ, _step("New Page", value="https://b.test/"), END), [(1, None), (2, "elem_1"), (1, None)]),
    ((CLICK, {**READ, **LOOP}, {**END, **LOOP}), [(1, None), (2, "elem_1"), (1, None)]),  # the way back is inside a loop
])
def test_a_tab_the_test_cannot_reach_surely_is_not_found_as_before(steps, tabs, caplog):
    with caplog.at_level(logging.WARNING):
        lines, out = written(*steps, tabs=tabs)
    assert not [line for line in lines if "Switch Page" in line]
    away = {f"elem_{at}" for at, (tab, _) in enumerate(tabs, start=1) if tab != 1}
    assert not [line for line in lines if line.removeprefix("id=") in away]
    assert len(out["not_found"]) == len(away) and out["summary"]["not_found"] == len(away)
    assert "(signal: tab-not-reached)" in caplog.text


def test_a_plan_that_switches_itself_is_left_alone():
    lines, out = written(CLICK, _step("Switch Page", value="NEW"), READ, tabs=[(1, None), (2, "elem_1")])
    assert lines == ["id=elem_1", "Switch Page", "id=elem_2"] and out["summary"]["found"] == 2


def _own(value, **more):
    return _step("Switch Page", value=value, step_description="Switch back to the first page", **more)


def _values(*steps, tabs):
    """What the plan's own Switch Page steps say in the end: their line, or their value."""
    return [step.get("line") or step.get("value") for step in written(*steps, tabs=tabs)[1]["steps"] if step["keyword"] == "Switch Page"]


FILL = _step("Fill Text", "text box", "I am back")


@pytest.mark.parametrize("value", ["FIRST", "MAIN", "0", "CURRENT", "current", None])
def test_a_step_back_from_a_tab_the_test_never_went_to_stays_where_it_is(value):
    """A real plan of 30 Dec 2026: Browser knows no `FIRST`, and a click that opens a tab leaves the test on the first one."""
    assert _values(CLICK, _own(value), FILL, tabs=[(1, None), (1, None)]) == ["CURRENT"]


@pytest.mark.parametrize("value", ["FIRST", "CURRENT"])
def test_a_step_back_from_the_new_tab_goes_to_the_tab_it_came_from(value):
    plan = (CLICK, _step("Switch Page", value="NEW"), READ, _own(value), FILL)
    assert _values(*plan, tabs=[(1, None), (2, "elem_1"), (1, None)]) == [NEW, BACK]


def test_a_way_back_before_and_after_the_new_tab():
    go = _step("Switch Page", value="NEW")
    plan = (CLICK, _own("FIRST"), FILL, _step("Click", "other link"), go, READ)
    assert _values(*plan, tabs=[(1, None), (1, None), (1, None), (2, "elem_3")]) == ["CURRENT", "NEW"]
    assert _values(*plan, _own("FIRST"), END, tabs=[(1, None), (1, None), (1, None), (2, "elem_3"), (1, None)]) == ["CURRENT", NEW, BACK]


def test_a_step_back_with_an_element_used_before_and_one_not_found():
    assert _values(BOX, CLICK, _own("FIRST"), BOX, READ, FILL, tabs=[(1, None), (1, None), None, (1, None)]) == ["CURRENT"]


def test_an_element_seen_before_the_switch_does_not_say_where_the_test_is():
    """The heading stands on both pages: its mark is the one of the first look, and `CURRENT` is the new tab."""
    go = _step("Switch Page", value="NEW")
    plan, tabs = (BOX, CLICK, go, READ, _own("CURRENT"), BOX), [(1, None), (1, None), (2, "elem_2")]
    assert _values(*plan, tabs=tabs) == ["NEW", "CURRENT"]
    assert _values(*plan, FILL, tabs=[*tabs, (1, None)]) == [NEW, BACK]                          # looked at after the switch
    assert _values(*plan, FILL, tabs=[*tabs, None]) == ["NEW", "CURRENT"]                      # and not found
    assert _values(*plan[:-1], READ, FILL, tabs=[*tabs, (1, None)]) == ["NEW", "CURRENT"]      # one of the new tab beside it


@pytest.mark.parametrize("steps, tabs", [
    ((BOX, CLICK, _own("LAST"), BOX), [(1, None), (1, None)]),                               # only an element used before
    ((CLICK, _own("LAST"), READ), [(1, None), (2, "elem_1")]),                               # it means the new tab
    ((CLICK, _step("Switch Page", value="NEW"), READ, _own("CURRENT"), END), [(1, None), (2, "elem_1"), (2, "elem_1")]),
    ((CLICK, _own("FIRST"), _step("Get Title", value="Reports")), [(1, None)]),               # nothing says where it is
    ((CLICK, _own("FIRST"), FILL), [(1, None), None]),
    ((CLICK, _own("page=7ac15782"), FILL), [(1, None), (1, None)]),
    ((CLICK, _own("${first}"), FILL), [(1, None), (1, None)]),
    ((CLICK, _own("FIRST", loop_type="FOR"), FILL), [(1, None), (1, None)]),
    ((CLICK, _step("New Page", value="https://b.test"), _own("FIRST"), FILL), [(1, None), (1, None)]),  # the page before
    ((_step("New Page", value="https://b.test"), CLICK, _own("FIRST"), FILL), [(1, None), (1, None)]),
    ((CLICK, _own("FIRST"), _own("CURRENT"), FILL), [(1, None), (1, None)]),                 # no element between
    ((CLICK, _step("Switch Page", value="NEW"), READ, _own("FIRST"), FILL, _step("Click", "other link"), _step("Switch Page", value="NEW"), END),
     [(1, None), (2, "elem_1"), (1, None), (1, None), (3, "elem_4")]),                       # two new tabs
    ((CLICK, _step("Switch Context", value="NEW"), _own("FIRST"), FILL), [(1, None), (1, None)]),
    ((CLICK, _step("Switch Page", value="NEW"), _step("Click", "other link"), _step("Switch Page", value="NEW"), READ, _own("FIRST"), FILL),
     [(1, None), (2, "elem_1"), (3, "elem_2"), (1, None)]),                                   # which of two?
    # the box was looked up on the first tab, before the new one was there: the title says that LAST is the new tab
    ((BOX, CLICK, _own("LAST"), BOX, READ), [(1, None), (1, None), (2, "elem_2")]),
    ((CLICK, _own("LAST"), FILL, READ), [(1, None), (1, None), ([2], "elem_1")]),
])
def test_any_other_switch_of_the_plan_stays(steps, tabs):
    said = [step.get("value") for step in steps if step["keyword"] == "Switch Page"]
    assert _values(*steps, tabs=tabs) == said


@pytest.mark.parametrize("tab", ["2", True, {}, [2]])
def test_a_tab_mark_that_is_no_number_costs_nothing(tab):
    lines, out = written(CLICK, READ, tabs=[(1, None), (tab, "elem_1")])
    assert lines == ["id=elem_1", "id=elem_2"] and out["summary"]["found"] == 2


def test_a_switch_step_names_no_element():
    assert not step_needs_locator(_step("Switch Page", "the new tab"))
    # as before: the browser AI is told nothing after a step nobody performs
    elements, _ = build_elements([OPEN, CLICK, _step("Switch Page", value="NEW"), _step("Press Keys", value="Enter")])
    assert "then" not in elements[0]


# ---------------------------------------------------------------------------
# The assembler gets the line and one rule for it, only then
# ---------------------------------------------------------------------------

def _prompt(steps):
    tasks = RobotTasks(library_context=BrowserLibraryContext())
    with patch("src.backend.crew_ai.tasks.Task") as task:
        tasks.assemble_code_task(agent=MagicMock(), identified_steps_json=json.dumps({"steps": steps}))
    return task.call_args.kwargs["description"]


def test_the_rule_is_sent_only_with_a_line():
    rule = BrowserLibraryContext().new_tab_rules
    with_line, plain = (_prompt(written(CLICK, READ, tabs=[(1, None), tab])[1]["steps"]) for tab in ((2, "elem_1"), (1, None)))
    assert rule in with_line and json.dumps(NEW) in with_line
    assert "Switch Page" not in plain


# ---------------------------------------------------------------------------
# The written test
# ---------------------------------------------------------------------------

def _file(*lines):
    return ("*** Settings ***\nLibrary    Browser    timeout=30s\n\n*** Test Cases ***\nT\n    New Browser    chromium    headless=True\n"
            "    New Context    viewport={'width': 1920, 'height': 1080}\n    New Page    https://example.com\n"
            + "".join(f"    {line}\n" for line in lines) + "    Close Browser\n")


TEXT, CHECK, LAST = "${title}=    Get Text    id=elem_2", "Should Match Regexp    ${title}    2026", "Get Text    id=elem_3    ==    Bye"
WHOLE = ("Click    id=elem_1", NEW, TEXT, CHECK, BACK, LAST)


def plan():
    said = {"step_description": "Verify the title shows 2026"}
    steps = written(CLICK, {**READ, **said}, {**END, "value": "Bye"}, tabs=[(1, None), (2, "elem_1"), (1, None)])[1]["steps"]
    assert [step["line"] for step in steps if "line" in step] == [NEW, BACK]
    return steps


def test_a_whole_test_lacks_nothing_and_the_chain_keeps_the_lines():
    code = _file(*WHOLE)
    assert plan_misses(code, plan()) == []
    out = extract_and_normalize_robot_code(MagicMock(pydantic=MagicMock(code=code)), (), plan())
    assert f"    {NEW}\n" in out and f"    {BACK}\n" in out


@pytest.mark.parametrize("lost", [NEW, BACK])
def test_a_lost_line_is_said_and_the_repair_may_add_it(lost):
    before = _file(*(line for line in WHOLE if line != lost))
    misses = [miss for miss in plan_misses(before, plan()) if miss.kind == "lost tab line"]
    assert len(misses) == 1 and lost in misses[0].text
    assert only_adds(before, _file(*WHOLE), plan())


def test_a_line_lost_from_there_back_and_there_again_may_be_added():
    """The third line sets `${tab_1}` a second time."""
    again = "${tab_1}=    Switch Page    ${tab_2}"
    steps = written(CLICK, {**READ, "value": ""}, END, _step("Click", "More button"),
                    tabs=[(1, None), (2, "elem_1"), (1, None), (2, "elem_1")])[1]["steps"]
    whole = ("Click    id=elem_1", NEW, "Get Text    id=elem_2", BACK, "Get Text    id=elem_3", again, "Click    id=elem_4")
    for lost in (NEW, BACK, again):
        before = _file(*(line for line in whole if line != lost))
        assert "lost tab line" in [miss.kind for miss in plan_misses(before, steps)]
        assert only_adds(before, _file(*whole), steps), lost
        assert not only_adds(before, _file(*whole).replace(lost, lost.replace("${tab_", "${other_", 1)), steps)


def test_a_lost_line_is_added_once():
    before = _file(*(line for line in WHOLE if line != NEW))
    whole = _file(*WHOLE)
    assert only_adds(before, whole, plan())
    assert not only_adds(before, whole.replace(NEW, f"{NEW}\n    {NEW}"), plan())
    # two lost lines of the same words may both come back
    twice = [*plan(), next(step for step in plan() if step.get("line") == NEW)]
    assert only_adds(before, whole.replace(NEW, f"{NEW}\n    {NEW}"), twice)
    assert not only_adds(before, whole.replace(NEW, f"{NEW}\n    {NEW}\n    {NEW}"), twice)


def test_a_repair_adds_no_other_switch():
    whole = _file(*WHOLE)
    assert not only_adds(whole, whole.replace(LAST, f"{BACK}\n    {LAST}"), plan())
    assert not only_adds(whole, whole.replace(LAST, f"Switch Page    NEW\n    {LAST}"), plan())
    one_tab = [step for step in plan() if "line" not in step]
    lost = _file(*(line for line in WHOLE if "Switch Page" not in line))
    assert not only_adds(lost, _file(*WHOLE), one_tab)  # nobody planned it


def test_the_line_is_no_read_that_hides_a_dropped_step():
    dropped = _file(*(line for line in WHOLE if line != LAST))
    assert [step["locator"] for step in dropped_steps(dropped, plan())] == ["id=elem_3"]


def test_a_change_wait_beside_a_switch():
    """A click and a read on the new tab, then back: moving between tabs changes no page, so the wait stays."""
    code = _file("Click    id=elem_1", NEW, "Click    id=more", "${sum}=    Get Text    id=sum", BACK, "Get Text    id=elem_3")
    out = insert_change_waits(code, [{"read_locator": "id=sum", "action_locator": "id=more"}])
    lines = [line.strip() for line in out.splitlines()]
    assert lines[lines.index(NEW) + 1] == "${read_before_1}=    Run Keyword And Ignore Error    Get Text    id=sum"
    assert "Wait Until Keyword Succeeds" in lines[lines.index("${sum}=    Get Text    id=sum") - 1]


def test_learning_does_not_see_the_lines():
    code = _file(*WHOLE)
    assert remove_tab_switches(code) == _file(*(line for line in WHOLE if "Switch Page" not in line))
    assert remove_tab_switches(code.replace("\n", "\r\n")) == remove_tab_switches(code).replace("\n", "\r\n")
    own = _file("Click    id=a", "Switch Page    NEW", "${previous}=    Switch Page    NEW")  # not ours
    assert remove_tab_switches(own) == own and remove_tab_switches("") == ""


def test_the_opening_link_was_not_found_so_the_new_tab_is_not_reached():
    """The browser AI clicked it by itself: the test stays on its first tab, and the title is said in amber too."""
    lines, out = written(CLICK, READ, END, tabs=[None, (2, None), (1, None)])
    assert not any("Switch Page" in line for line in lines) and "id=elem_2" not in lines and lines[-1] == "id=elem_3"
    assert [entry["description"] for entry in out["not_found"]] == ["Annual report link", "report title"]


@pytest.mark.parametrize("name", ["${tab_1}=", "${tab_1} =", "${tab_1}"])
def test_learning_drops_the_line_however_its_name_is_written(name):
    assert remove_tab_switches(f"    Click    id=a\n    {name}    Switch Page    NEW\n    Log    x\n") == (
        "    Click    id=a\n    Log    x\n")
