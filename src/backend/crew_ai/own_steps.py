"""
Steps the browser AI did by itself, put into the plan at their place

"Search for dress" is planned as typing and Enter. On a page where Enter does nothing the browser AI clicks the search
button, and a test that only presses Enter reads the old page. browser-service measures that on the page and answers
with the typed element's `own_step`: a click (with the button's proven locator) or an Enter, and its place:
`instead_of` the plan's Enter, or `before` the element that came with it, when the plan never sent the form.
`idle_enter` says that Enter changed nothing and nobody did anything about it: a line for the user, no change.

browser-service decides whether the page needed the step. Here only the plan is asked: the place must be plain, the
plan must not hold the same click itself, and a request that asks for Enter in so many words keeps it.

An older browser-service sends neither key; an older NLRF drops both (tools/browser_use_tool.py names what it takes).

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
    changes: dict[int, tuple[bool, dict[str, Any]]] = {}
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
        why = ""
        if place is None or step is None:
            why = "its place in the plan is not plain"
        elif own.get("instead_of") and _ENTER_ASKED_RE.search(user_query or ""):
            why = "the request asks for Enter"
            idle.append(field)
        elif step["keyword"] == "Click" and any(
                _normalize_keyword(s.get("keyword")) in _PLAIN_CLICKS and s.get("locator") == step["locator"]
                for s in merged[place[0] + 1:]):
            why = "the plan has this click itself"
        if why:
            logger.info("The browser AI's own step after %s is not added: %s (signal: own-step-not-added)", element_id, why)
            continue
        changes[place[1]] = (bool(own.get("instead_of")), step)
        logger.info("The browser AI's own %s after %s is a step of the test, %s step %d (signal: own-step-added)",
                    own["action"], element_id, "in place of" if own.get("instead_of") else "before", place[1])
    out: list[dict[str, Any]] = []
    for index, step in enumerate(merged):
        replaces, added = changes.get(index, (False, None))
        out += [added] * (added is not None) + [step] * (not replaces)
    return out, list(dict.fromkeys(idle))
