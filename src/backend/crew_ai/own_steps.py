"""
Steps the browser AI did by itself, put into the plan at their place

"Search for dress" is planned as typing and Enter. On a page where Enter does nothing the browser AI clicks the search
button, and a test that only presses Enter reads the old page. browser-service measures that on the page and answers
with the typed element's `own_step`: a click (with the button's proven locator) or an Enter, and its place:
`instead_of` the plan's Enter, or `before` the element that came with it, when the plan never sent the form.
`idle_enter` says that Enter changed nothing and nobody did anything about it: a line for the user, no change.

browser-service decides whether the page needed the step. Here only the plan is asked: the place must be plain, the
plan must not hold the same click itself, and a request that asks for Enter in so many words keeps it.

The planner writes Enter behind every "search for X". `mark_unasked_enters` tells browser-service which of them the request
never asked for (owner, 28 Dec 2026): it then clicks the field's button itself, and the click comes back as `own_step`. Or
the page answered the typing already, or the plan clicks that button next: `action: none`, the Enter goes and nothing takes
its place. No button, or no proof that it worked: no `own_step`, the Enter stays.

`hover_first` is no step of the browser AI: the click's element is shown only while the pointer is over this block (a delete
cross in a list), so the test hovers it right above the click (`hovers_before_clicks`).

An older browser-service sends neither key and drops the mark; an older NLRF does not know `none` and keeps the Enter.

Referenced by: src/backend/crew_ai/element_identification.py (identify_elements)
Depends on: src/backend/crew_ai/element_identification.py (how it reads a plan step and builds an identified one)
"""

import logging
import re
from typing import Any

from src.backend.crew_ai.element_identification import (
    _KEY_STEPS,
    _PLAIN_CLICKS,
    _identified_from_entry,
    _is_quiet,
    _keys_of,
    _loop_type,
    _normalize_keyword,
    action_for_keyword,
)

logger = logging.getLogger(__name__)

# The key, not the verb: "press Enter", "press down [Enter]", "send Enter", "with the Enter key", "type dress and Enter";
# not "enter a wrong password", "type a name and enter the code".
_ENTER_ASKED_RE = re.compile(
    r"\b(?:press|hit|push|tap|strike|using|use|with|via|by)(?:s|es|ing|ting|ping)?\s+(?:(?:on|down)\s+)?(?:the\s+)?(?:key\s+)?"
    r"[\"'“‘`<\[(]*(?:enter|return)\b"
    r"|\bsend(?:s|ing)?\s+(?:the\s+)?(?:key\s+)?[\"'“‘`<\[(]*enter\b"
    r"|(?:\band|\bthen|[+&])\s*[\"'“‘`<\[(]*enter[\"'”’`>\])]*\s*(?:[.,;:!?\n]|$)"
    r"|[,(]\s*[\"'“‘`<\[]*enter[\"'”’`>\]]*\s*(?:[,.;)]|$)"  # "shoes (Enter)", "type shoes, Enter, and check"
    r"|\b(?:enter|return)[\"'”’`>\])]*\s+(?:key|button)\b", re.IGNORECASE)


def _plain(step: dict[str, Any]) -> bool:
    return not (_loop_type(step) or step.get("condition_type") or step.get("condition_value"))


def _place(steps: list[dict[str, Any]], ids: dict[int, str], element_id: str, own: dict[str, Any]) -> tuple[int, int] | None:
    """(the typing step, the step to replace or to stand before) in the plan; None when it is not plain."""
    typing = next((i for i, step in enumerate(steps) if ids.get(i) == element_id
                   and action_for_keyword(step.get("keyword")) == "input"), None)
    if typing is None or not _plain(steps[typing]):
        return None
    for at in range(typing + 1, len(steps)):
        step = steps[at]
        if own.get("instead_of"):
            if _normalize_keyword(step.get("keyword")) in _KEY_STEPS:
                return (typing, at) if _keys_of(step.get("value")) == ["Enter"] and _plain(step) else None
        elif ids.get(at) == own.get("before"):
            return (typing, at) if not (step.get("condition_type") or step.get("condition_value")) else None
        if not _is_quiet(_normalize_keyword(step.get("keyword"))) or not _plain(step):
            return None
    return None


def mark_unasked_enters(steps: list[dict[str, Any]], ids: dict[int, str], elements: list[dict[str, Any]], user_query: str) -> None:
    """`enter_unasked` on each typed element whose one plain Enter the request does not name, in place."""
    if not user_query or _ENTER_ASKED_RE.search(user_query):
        return
    for element in elements:
        if element.get("then") == ["press Enter"] and _place(steps, ids, element["id"], {"instead_of": "press Enter"}):
            element["enter_unasked"] = True


def _plan_clicks(steps: list[dict[str, Any]], merged: list[dict[str, Any]], start: int, own: dict[str, Any]) -> str:
    """Does the plan click this button itself from step `start` on: "next" (only a wait before it), "later", or "" (never)?
    In place of an Enter, a click behind another typing sends that one."""
    said = "next"
    for step, found in zip(steps[start:], merged[start:]):
        keyword = _normalize_keyword(step.get("keyword"))
        if own.get("instead_of") and action_for_keyword(keyword) == "input":
            return ""
        if keyword in _PLAIN_CLICKS and found.get("locator") == own.get("best_locator"):
            return said if _plain(step) else "later"
        if step.get("element_description") or not _is_quiet(keyword):
            said = "later"
    return ""


def _step_of(own: dict[str, Any], field: str, typed_entry: dict[str, Any]) -> dict[str, Any] | None:
    """The step as the assembler reads every other one; None for an answer this code does not know."""
    if own.get("action") == "press Enter":
        return _identified_from_entry({
            "step_description": f"Press Enter in the {field} to submit it", "element_description": field,
            "keyword": "Press Keys", "value": "Enter"}, typed_entry)
    if own.get("action") != "click" or not isinstance(own.get("best_locator"), str) or not own["best_locator"].strip():
        return None
    return _identified_from_entry({
        "step_description": f"Click the button beside the {field} to submit it",
        "element_description": f"submit button beside the {field}", "keyword": "Click"}, own)


def add_own_steps(steps: list[dict[str, Any]], ids: dict[int, str], merged: list[dict[str, Any]],
                  locator_mapping: dict[str, dict[str, Any]], user_query: str) -> tuple[list[dict[str, Any]], list[str]]:
    """(`merged` with the browser AI's own steps, the fields in which Enter changed nothing and still stands).

    `steps` is the plan, `ids` its element ids by step index, `merged` the same steps with their locators, one for one.
    The caller guards it: browser-service's answer is external input.
    """
    changes: dict[int, tuple[bool, dict[str, Any] | None]] = {}
    idle: list[str] = []
    for element_id in dict.fromkeys(ids.values()):
        entry = locator_mapping.get(element_id) or {}
        own = entry.get("own_step") if entry.get("found") else None
        field = next(((steps[i].get("element_description") or "").strip() for i in ids if ids[i] == element_id), "")
        if entry.get("found") and entry.get("idle_enter") is True and field:
            idle.append(field)
        if not isinstance(own, dict) or not field:
            continue
        place, step = _place(steps, ids, element_id, own), _step_of(own, field, entry)
        goes = own.get("action") == "none" and own.get("instead_of") == "press Enter"  # nothing takes the Enter's place
        itself = ""
        if place and step and own["action"] == "click":
            itself = _plan_clicks(steps, merged, place[1] + 1 if own.get("instead_of") else place[0] + 1, own)
        why = ""
        if place is None or (step is None and not goes):
            why = "its place in the plan is not plain"
        elif own.get("instead_of") and _ENTER_ASKED_RE.search(user_query or ""):
            why = "the request asks for Enter"
            idle += [field] * (step is not None)
        elif itself == "next" and own.get("instead_of"):
            step = None  # the plan's own click sends it: no second one, and no Enter
        elif itself:
            why = "the plan has this click itself"
        if why:
            logger.info("The browser AI's own step after %s is not added: %s (signal: own-step-not-added)", element_id, why)
            continue
        changes[place[1]] = (bool(own.get("instead_of")), step)
        if step is None:
            logger.info("The Enter after %s is not needed, step %d goes (signal: enter-dropped)", element_id, place[1])
            continue
        logger.info("The browser AI's own %s after %s is a step of the test, %s step %d (signal: own-step-added)",
                    own["action"], element_id, "in place of" if own.get("instead_of") else "before", place[1])
    out: list[dict[str, Any]] = []
    for index, step in enumerate(merged):
        replaces, added = changes.get(index, (False, None))
        out += [added] * (added is not None) + [step] * (not replaces)
    return out, list(dict.fromkeys(idle))


def hovers_before_clicks(steps: list[dict[str, Any]], ids: dict[int, str], merged: list[dict[str, Any]],
                         locator_mapping: dict[str, dict[str, Any]]) -> dict[int, dict[str, Any]]:
    """{id of a merged click step: the `Hover` to put right above it}. The caller guards it, as `add_own_steps`."""
    hovers: dict[int, dict[str, Any]] = {}
    for index, element_id in ids.items():
        entry, step = locator_mapping.get(element_id) or {}, steps[index]
        block = entry.get("hover_first") if entry.get("found") else None
        if not isinstance(block, str) or not block.strip() or _normalize_keyword(step.get("keyword")) not in _PLAIN_CLICKS:
            continue
        if not _plain(step):
            logger.info("%s is shown only under the pointer, no hover inside a loop or a condition (signal: hover-not-added)", element_id)
            continue
        field = (step.get("element_description") or "").strip()
        hovers[id(merged[index])] = _identified_from_entry({
            "step_description": f"Move the pointer over the block that shows the {field}",
            "element_description": f"block around the {field}", "keyword": "Hover"}, {"best_locator": block})
        logger.info("%s is shown only under the pointer: a Hover above its click (signal: hover-added)", element_id)
    return hovers
