"""Deterministic `robot --dryrun` validation gate + bounded Assembler repair loop.

Replaces the removed CrewAI LLM validator agent (Q1 root cause: code was declared
"valid" without ever being checked against the Robot Framework engine) with:

  1. run_dryrun_in_container — runs `robot --dryrun` on the generated code in a
     one-shot test-runner container, parses output.xml, and returns pass/fail plus
     the exact RF error text. Raises only on infrastructure failure (caller degrades).
  2. repair_robot_code — a top-level single-agent Assembler mini-crew that fixes
     ONLY the flagged keyword/syntax (conservative; §8.1). Returns the repaired task
     output AND a usage dict so the repair's LLM cost can be folded into the
     dashboard's crewai_* totals (§5 / decision 5).
  3. validate_and_repair — orchestrates the gate + a bounded repair loop, and has the
     assembler write a test no repair could mend ONCE more. A dryrun that cannot run
     (Docker unavailable / any error) → dryrun_status:'unverified' and the code is
     STILL delivered; 'failed' → the caller hands no test over. Only Robot's own 'fail'
     ends there: a test only our rule on <errors> refuses is delivered. It NEVER raises
     to its caller and NEVER touches the learning system.
  4. extract_and_normalize_robot_code — the shared CrewAI-output extraction +
     normalization pipeline used by BOTH the main generation path and the repair
     path, so they normalize identically.

`robot --dryrun` is compile-time only: it catches unknown keywords, wrong argument
counts, syntax/parse errors, and library/resource import failures. It does NOT catch
undefined variables, invalid expressions, wrong locators, or runtime values — real
Docker execution remains the authoritative semantic gate, and the learning system is
fed ONLY by the real run (never by dryrun).

Referenced by: src/backend/services/workflow_service.py (run_agentic_workflow gate)
Depends on: src/backend/services/docker_service (container plumbing + mount resolution),
            src/backend/crew_ai/agents.RobotAgents + tasks.RobotTasks (repair crew),
            src/backend/crew_ai/robot_code_normalizer.normalize_robot_code
            (and insert_change_waits / remove_change_waits for the F1 change-wait lines),
            src/backend/core/workflow_metrics.calculate_crewai_cost (repair cost shape),
            src/backend/core/config.settings (DRYRUN_ENABLED / MAX_DRYRUN_FIXES / DRYRUN_TIMEOUT)
"""

import json
import logging
import os
import re
import time
import xml.etree.ElementTree as ET

import docker
import requests as _requests

from src.backend.auth.secrets import secret_names_in_code
from src.backend.core.config import settings
from src.backend.core.workflow_metrics import calculate_crewai_cost
from src.backend.crew_ai.robot_code_normalizer import (
    add_value_waits,
    bring_drag_into_view,
    check_dialog_message,
    check_download_name,
    check_lost_numbers,
    check_texts_as_shown,
    check_unread_texts,
    click_to_download,
    drop_empty_names,
    drop_made_up_numbers,
    drop_one_element_reads,
    ensure_browser_timeout,
    fit_plan_expressions,
    follow_gone_entries,
    follow_jumps,
    guard_collected_lists,
    insert_change_waits,
    leave_number_boxes,
    link_secret_fields,
    look_for_messages,
    make_upload_file,
    normalize_robot_code,
    read_box_states,
    read_chosen_options,
    read_download_answer,
    read_short_numbers,
    refuse_unfound_checks,
    remove_change_waits,
    remove_row_click_guard,
    restore_secret_placeholders,
    warn_missing_option_locators,
    read_loop_texts,
    rewrite_check_expressions,
    rewrite_dialog_lines,
    rewrite_empty_loop_checks,
    rewrite_keyword_names,
    rewrite_opening,
    rewrite_row_click_loops,
    rewrite_secret_fills,
    rewrite_select_text_reads,
    rewrite_should_be_true_messages,
    rewrite_text_checks_whole_word,
    rewrite_typed_value_reads,
    rewrite_visibility_checks_to_wait,
    strip_redundant_css_prefix,
    try_ticks_again,
    type_planned_texts,
    use_drag_target,
    wait_for_sent_requests,
)
from src.backend.crew_ai.element_identification import (
    awaited_values,
    box_locators,
    checked_without_words,
    chosen_numbers,
    dialog_messages,
    download_names,
    drag_targets,
    example_upload,
    gone_entries,
    jumps,
    messages_to_see,
    numbers_of_the_request,
    text_fields,
    texts_as_shown,
    typed_texts,
    waits_until_gone,
    words_to_demand,
)
from src.backend.crew_ai.plan_check import numbers_to_check, plan_misses, summary, unset_names, what_it_changed
from src.backend.crew_ai.provider_retry import CUT_ANSWER
from src.backend.core.artifact_store import get_artifact_store, make_shared_dir
from src.backend.core.provider_errors import friendly_provider_error, friendly_setup_error
from src.backend.core.secret_redaction import redact_secrets
from src.backend.core.secret_scrub import is_planted
from src.backend.services.docker_service import (
    IMAGE_TAG,
    normalize_docker_mount_source,
    resolve_host_robot_tests_dir,
)
from src.backend.runner_exec import client as runner_exec_client
from src.backend.runner_exec.client import RunnerExecUnavailable

logger = logging.getLogger(__name__)

# Repair usage dict keys mirror calculate_crewai_cost() output so Step 5 can fold
# the repair crew's cost into crewai_metrics with a simple per-key add.
_USAGE_KEYS = ("llm_calls", "cost", "tokens", "prompt_tokens", "completion_tokens")

# Cap the error text fed into the repair prompt so a pathological output.xml can't
# bloat the LLM request. RF dryrun errors are short ("Did you mean: Browser.Click").
_MAX_ERROR_TEXT_CHARS = 4000

# Robot resolves `%{NLRF_SECRET_X}` in a *** Variables *** row at suite start, so the dryrun needs the
# variable set; it never reads the secret store, only this fixed filler.
_DRYRUN_SECRET_PLACEHOLDER = "nlrf-dryrun-placeholder"


# ---------------------------------------------------------------------------
# Shared code extraction + normalization (main path AND repair path)
# ---------------------------------------------------------------------------

def _written_code(task_output) -> str:
    """The code the model wrote: the first half of `extract_and_normalize_robot_code`, up to its first rewrite."""
    # Strategy 1: Pydantic output (output_pydantic=AssemblyOutput)
    if hasattr(task_output, 'pydantic') and task_output.pydantic:
        robot_code = task_output.pydantic.code
        logger.info("✅ Extracted robot code from output.pydantic.code (AssemblyOutput)")
    # Strategy 2: json_dict output
    elif hasattr(task_output, 'json_dict') and task_output.json_dict and 'code' in task_output.json_dict:
        robot_code = task_output.json_dict['code']
        logger.info("✅ Extracted robot code from output.json_dict['code']")
    # Strategy 3: parse raw output as JSON ({"code": "..."}) else use raw as-is
    else:
        raw_output = getattr(task_output, "raw", "") or ""
        # Guard: normalize non-string raw outputs (e.g. dict/list) to JSON string
        if not isinstance(raw_output, str):
            raw_output = json.dumps(raw_output)
        try:
            parsed_json = json.loads(raw_output)
            if isinstance(parsed_json, dict) and 'code' in parsed_json:
                robot_code = parsed_json['code']
                logger.info("✅ Extracted robot code from parsed JSON in raw output")
            else:
                robot_code = raw_output
                logger.info("✅ Using raw output as robot code (legacy format)")
        except (json.JSONDecodeError, TypeError):
            robot_code = raw_output
            logger.info("✅ Using raw output as robot code (not JSON)")

    # {"code": null} (or any non-string) is left when crewai keeps an answer its Converter could not fix.
    if not isinstance(robot_code, str):
        raise ValueError("Assembler output contained no code")

    # Normalize escaped newlines/tabs to actual characters (LLMs emit literal \n),
    # only when the code holds no real newline (edge whitespace does not count): in a
    # multi-line file a `\n` is a Robot escape (`SEPARATOR=\n`) and must stay.
    if '\n' not in robot_code.strip() and ('\\n' in robot_code or '\\t' in robot_code or '\\r' in robot_code):
        robot_code = robot_code.replace('\\r\\n', '\n')  # Windows line endings
        robot_code = robot_code.replace('\\n', '\n')
        robot_code = robot_code.replace('\\t', '\t')
        robot_code = robot_code.replace('\\r', '\r')
        logger.info("✅ Normalized escaped newlines/tabs to actual characters")

    # Prefix bare CSS selectors (#id, .class) with `css=` so RF does not parse them
    # as comments (see robot_code_normalizer for full rationale).
    robot_code = normalize_robot_code(robot_code)

    # Drop a `css=` the assembler stacked onto an already-prefixed locator
    # (`css=id=searchBox`). Never valid CSS, and dryrun cannot catch it.
    robot_code = strip_redundant_css_prefix(robot_code)

    # Step 1: Handle multiple Settings blocks (LLM might output code multiple times)
    settings_matches = list(re.finditer(
        r'\*\*\*\s+Settings\s+\*\*\*', robot_code, re.IGNORECASE))

    if len(settings_matches) > 1:
        logger.info(
            f"✅ Found {len(settings_matches)} Settings blocks, using the last one")
        robot_code = robot_code[settings_matches[-1].start():]
    elif len(settings_matches) == 1:
        robot_code = robot_code[settings_matches[0].start():]
        logger.info("✅ Found Settings block, extracted code from there")
    else:
        logger.warning("⚠️ No *** Settings *** block found in code!")

        variables_match = re.search(
            r'\*\*\*\s+Variables\s+\*\*\*', robot_code, re.IGNORECASE)
        test_cases_match = re.search(
            r'\*\*\*\s+Test\s+Cases\s+\*\*\*', robot_code, re.IGNORECASE)

        if variables_match:
            robot_code = robot_code[variables_match.start():]
            logger.warning(
                "⚠️ Starting from *** Variables *** instead (Settings missing!)")
        elif test_cases_match:
            robot_code = robot_code[test_cases_match.start():]
            logger.warning(
                "⚠️ Starting from *** Test Cases *** instead (Settings and Variables missing!)")
        else:
            logger.error("❌ No Robot Framework sections found in output!")

    # A Markdown fence that closes the file: Robot reads it, and any words after it, as more tests. Only when nothing
    # after it can be test code (a cell separator, an indented or piped line, a section, a second block): cutting that
    # would drop a check, and the test would pass.
    if robot_code.startswith('***'):
        code, *after = re.split(r'^[ \t]*```', robot_code, maxsplit=1, flags=re.MULTILINE)
        if not (after and re.search(r'(?: {2}|\t)\S|\n(?: \S|\||\*\*\*|```)', after[0])):
            robot_code = code

    # Step 2: Final cleanup - drop trailing empty lines
    lines = robot_code.split('\n')
    while lines and not lines[-1].strip():
        lines.pop()
    robot_code = '\n'.join(lines).strip()

    # Step 3: Strip trailing JSON artifacts that may leak from LLM output
    json_trailing_patterns = [
        '"""}',  # the code was written as a Python triple-quoted string
        '"\n}',
        '"}',  # JSON closing brace with quote
    ]
    for pattern in json_trailing_patterns:
        if robot_code.endswith(pattern):
            robot_code = robot_code[:-len(pattern)].strip()
            logger.info(f"✅ Stripped trailing JSON artifact: {pattern}")

    return robot_code


def extract_and_normalize_robot_code(task_output, secret_fields=(), plan_steps=()) -> str:
    """Extract robot code from a CrewAI task output and apply the full
    normalization pipeline.

    Refactored verbatim from the inline block that used to live in
    workflow_service.run_agentic_workflow so both the main generation path and the
    dryrun repair path normalize identically:
      Strategy 1 — output.pydantic.code (AssemblyOutput)
      Strategy 2 — output.json_dict['code']
      Strategy 3 — raw JSON {"code": "..."} → code, else raw output as-is
      a code that is not a string ({"code": null}) raises ValueError, then: escaped-newline/tab fix (only when the code holds no real newline; edge whitespace ignored) → normalize_robot_code → strip_redundant_css_prefix →
            Settings-block trim → closing-fence cut → trailing-empty-line strip → trailing-JSON-artifact strip →
            rewrite_visibility_checks_to_wait → rewrite_keyword_names → link_secret_fields → type_planned_texts → use_drag_target → click_to_download → check_download_name → read_download_answer → make_upload_file → read_box_states → rewrite_select_text_reads → read_chosen_options →
            rewrite_typed_value_reads → check_lost_numbers → rewrite_text_checks_whole_word → read_loop_texts → rewrite_check_expressions → drop_made_up_numbers → read_short_numbers → drop_empty_names → rewrite_empty_loop_checks → guard_collected_lists → drop_one_element_reads → rewrite_should_be_true_messages → fit_plan_expressions → follow_gone_entries → follow_jumps → rewrite_row_click_loops → rewrite_opening → rewrite_dialog_lines → check_dialog_message → refuse_unfound_checks → check_unread_texts → leave_number_boxes → look_for_messages → add_value_waits → check_texts_as_shown → bring_drag_into_view → wait_for_sent_requests → try_ticks_again → rewrite_secret_fills → ensure_browser_timeout.

    `secret_fields` (`RunCrewResult.secret_fields`, #166): the plan's typing steps on found fields; () links
    nothing, so the code comes out exactly as before.
    `plan_steps` (`RunCrewResult.plan_steps`): the plan with its locators, for the rewrites that need it; () skips them.
    """
    robot_code = _written_code(task_output)

    # Rewrite `Get Element States … contains visible` to Wait For Elements State:
    # Get Element States waits only 250ms + a 1s assertion retry, the Browser
    # import's timeout never applies to it (see robot_code_normalizer). Runs
    # after the trailing-JSON strip so a last-line check is not hidden behind a
    # leaked `"}`.
    robot_code = rewrite_visibility_checks_to_wait(robot_code)

    # Two reads that cannot see what the test just did to the element (see
    # robot_code_normalizer): `Get Text` on a <select> the test just set returns
    # every option, so its Should Contain cannot fail (q08), and so is a quantity the page holds in a drop-down; `Get Attribute …
    # value` after typing, or after a click that let a script fill the field, returns the initial value (N1).
    # Then the number behind a checked name gets its own check ("Clark Evans, 18"), in the form the next rule reads.
    # Then a text check on a Get Text read becomes a whole-word, any-letter-case
    # Should Match Regexp — after the select rewrite, which must see the
    # select's Should Contain first. In a loop of tries, which that rule cannot follow, the text is found whatever
    # kind of space the page writes.
    # Then a check's expression or pattern that Robot hands Python as something else is repaired (before the
    # rules below, which read expressions).
    # Then a calculation with a number of the writer's own for a page that has none loses it, and the prompt's number line learns that 12k is no 12.
    # Then a declared name without a value that a check reads loses its row, so the check fails instead of passing on nothing.
    # Then the empty-loop guard: a positive check inside a FOR over a Get Elements
    # list gets one Should Not Be Empty line. It runs after those so that, on generation,
    # the rewrites above see the code exactly as they did before it existed. A list that a loop collects gets the same line.
    # Then a read of one element right above the loop that looks for the same text in all of them goes: on a list it can
    # only stop the test.
    # Same place as the visibility rewrite, for the same reason: every repair
    # round passes through here too. After the empty-loop guard, a `Should Be True` on a bare
    # `$name` gets a `msg=` cell that shows the value it checked (Robot shows none for `$name`).
    # Then an expression of the plan reads the form the page has, an entry that must be gone is known by its words, and a jump on the page by the last piece of its address.
    # Then a FOR whose IF clicks the matching row and breaks gets a flag, so the test fails when no
    # row was clicked (#222); after the message rule so every rule above sees the code as before.
    # Then the first page step of a test without a page becomes New Browser headless, New Context 1920x1080, New Page.
    # Then a test keeps one answer for each dialog, a check that an element which was never found is gone stops the test, and a text the plan checks without naming its words must not be empty;
    # a message must hold the words the page showed, and one the plan names must be seen, not only stand in the page. A number box
    # is left before that look: some pages show their message only then.
    # Then a count, a list, an awaited text or one behind an action that a check compares gets a never-failing wait above its read; last, so it
    # copies the comparison as the rules above left it. Then a planned text is asked for as the page shows it. Then a drag gets both its ends into the window. Then a click waits for what the click before it sent.
    # All of them are optional and skip-only, so one that raises costs only its own rewrite,
    # never the generation.
    # The very last: a typed `{{NAME}}` org secret becomes `Fill Secret … %NLRF_SECRET_NAME`
    # (#131) and every other `{{NAME}}` becomes `%{NLRF_SECRET_NAME}`, after every rewrite
    # above has seen the placeholder form it reads.
    # The very first: SeleniumLibrary names become Browser's, so `Input Password` is a typing step for the next rule.
    # Then the field the plan typed a secret into is typed as that secret,
    # whatever the LLM wrote there (#166), so every later rewrite sees the secret form.
    # Then a field typed from a name nothing sets gets the plan's own text, a file the plan does not name is made by the
    # test, and a box the plan names is read as it stands now. A `Download` of an element becomes a click,
    # its file is compared with the name the request asks for, and the size is read from the file.
    # A drag gets the address of the element to drop on, a dialog's message is compared with the plan's words, and a
    # forced tick is tried again until it takes.
    for name, rewrite in (("rewrite_keyword_names", rewrite_keyword_names),
                          ("link_secret_fields", lambda code: link_secret_fields(code, secret_fields)),
                          ("type_planned_texts",
                           lambda code: type_planned_texts(code, typed_texts(plan_steps), unset_names)),
                          ("use_drag_target", lambda code: use_drag_target(code, drag_targets(plan_steps))),
                          ("click_to_download", lambda code: click_to_download(
                              code, [step["locator"] for step in plan_steps if step.get("found") and step.get("locator")])),
                          ("check_download_name", lambda code: check_download_name(code, download_names(plan_steps))),
                          ("read_download_answer", read_download_answer),
                          ("make_upload_file", lambda code: make_upload_file(code, example_upload(plan_steps))),
                          ("read_box_states", lambda code: read_box_states(code, box_locators(plan_steps))),
                          ("rewrite_select_text_reads", rewrite_select_text_reads),
                          ("read_chosen_options", lambda code: read_chosen_options(code, chosen_numbers(plan_steps))),
                          ("rewrite_typed_value_reads", lambda code: rewrite_typed_value_reads(code, text_fields(plan_steps))),
                          ("check_lost_numbers", lambda code: check_lost_numbers(code, numbers_to_check(code, plan_steps))),
                          ("rewrite_text_checks_whole_word", rewrite_text_checks_whole_word),
                          ("read_loop_texts", read_loop_texts),
                          ("rewrite_check_expressions", rewrite_check_expressions),
                          ("drop_made_up_numbers", lambda code: drop_made_up_numbers(code, numbers_of_the_request(plan_steps))),
                          ("read_short_numbers", read_short_numbers),
                          ("drop_empty_names", drop_empty_names),
                          ("rewrite_empty_loop_checks", rewrite_empty_loop_checks),
                          ("guard_collected_lists", guard_collected_lists),
                          ("drop_one_element_reads", drop_one_element_reads),
                          ("rewrite_should_be_true_messages", rewrite_should_be_true_messages),
                          ("fit_plan_expressions", fit_plan_expressions),
                          ("follow_gone_entries", lambda code: follow_gone_entries(code, gone_entries(plan_steps))),
                          ("follow_jumps", lambda code: follow_jumps(code, jumps(plan_steps))),
                          ("rewrite_row_click_loops", rewrite_row_click_loops),
                          ("rewrite_opening", rewrite_opening),
                          ("rewrite_dialog_lines", rewrite_dialog_lines),
                          ("check_dialog_message", lambda code: check_dialog_message(code, dialog_messages(plan_steps))),
                          ("refuse_unfound_checks", lambda code: refuse_unfound_checks(code, waits_until_gone(plan_steps))),
                          ("check_unread_texts", lambda code: check_unread_texts(
                              code, checked_without_words(plan_steps), words_to_demand(plan_steps))),
                          ("leave_number_boxes", lambda code: leave_number_boxes(code, messages_to_see(plan_steps))),
                          ("look_for_messages", lambda code: look_for_messages(code, messages_to_see(plan_steps))),
                          ("add_value_waits", lambda code: add_value_waits(code, awaited_values(plan_steps))),
                          ("check_texts_as_shown", lambda code: check_texts_as_shown(code, texts_as_shown(plan_steps))),
                          ("bring_drag_into_view", bring_drag_into_view),
                          ("wait_for_sent_requests", wait_for_sent_requests),
                          ("try_ticks_again", try_ticks_again),
                          ("rewrite_secret_fills", rewrite_secret_fills)):
        try:
            robot_code = rewrite(robot_code)
        except Exception:
            logger.warning("%s failed; code left unchanged by it (non-blocking)", name, exc_info=True)

    # Step 4: Raise the Browser Library timeout ceiling off its 10s import default.
    # Runs here, after the Settings block is resolved, so BOTH the generation path
    # and the dryrun repair path get it — a repair pass that skipped this would
    # hand back code with the timeout stripped out again.
    robot_code = ensure_browser_timeout(robot_code)

    return robot_code


# ---------------------------------------------------------------------------
# Dryrun container + output.xml parser
# ---------------------------------------------------------------------------

def _force_remove_stale_container(client, container_name: str) -> None:
    """Force-remove any stale container with this name (mirrors docker_service)."""
    try:
        existing = client.containers.get(container_name)
        logger.warning("🔬 DRYRUN: removing stale container %s", container_name)
        existing.remove(force=True)
    except docker.errors.NotFound:
        pass
    except Exception as e:
        logger.error("🔬 DRYRUN: failed to remove stale container %s: %s", container_name, e)


def _remove_container_obj(container) -> None:
    """Best-effort force-remove of a created container object (NotFound-safe)."""
    if container is None:
        return
    try:
        container.remove(force=True)
    except docker.errors.NotFound:
        pass
    except Exception as e:
        logger.warning("🔬 DRYRUN: container cleanup failed (non-blocking): %s", e)


def _parse_dryrun_output_xml(output_xml_path: str, exit_code: int) -> tuple[bool, str]:
    """Parse a `robot --dryrun` output.xml. Returns (passed, error_text).

    PARSER SPEC (verified empirically — S1 spike, §7): a dryrun is FAILED if ANY of:
      (1) exit_code != 0                       (unknown keyword / wrong arg count → exit 1)
      (2) statistics/total/stat fail > 0       (same per-test failures)
      (3) <errors> contains a <msg level="ERROR">
          ^ REQUIRED: a failed `Library` import does NOT change the exit code or the
            fail count (stays 0 / PASS) — it appears ONLY in <errors>. Exit code and
            statistics alone would miss it. This one is OUR rule, stricter than Robot: it
            starts a repair, but alone it never withholds the test (validate_and_repair).
    Error text is collected from BOTH:
      - every <msg level="FAIL"> / <status status="FAIL"> under failing <kw>/<test>
        nodes (unknown keyword, wrong arg count — includes RF's "Did you mean:
        Browser.Click" suggestion), AND
      - every <msg level="ERROR"> in the <errors> section (import/parse failures).
    Raises RuntimeError if output.xml is unreadable (caller treats as infra → degrade).
    """
    try:
        tree = ET.parse(output_xml_path)
        root = tree.getroot()
    except Exception as e:
        raise RuntimeError(f"could not parse dryrun output.xml: {e}")

    # (2) statistics fail count — reuse docker_service.run_test_in_container pattern
    fail_count = 0
    stat = root.find('.//statistics/total/stat')
    if stat is not None:
        try:
            fail_count = int(stat.get('fail', '0'))
        except (TypeError, ValueError):
            fail_count = 0

    error_msgs: list[str] = []

    # FAIL messages on keyword/test nodes (unknown keyword, wrong arg count, syntax)
    for msg in root.iter('msg'):
        if msg.get('level') == 'FAIL':
            text = (msg.text or '').strip()
            if text:
                error_msgs.append(text)
    for status in root.iter('status'):
        if status.get('status') == 'FAIL':
            text = (status.text or '').strip()
            if text:
                error_msgs.append(text)

    # (3) <errors> section — ERROR-level messages (import/parse failures, exit 0)
    errors_section_has_error = False
    errors_node = root.find('errors')
    if errors_node is None:
        errors_node = root.find('.//errors')
    if errors_node is not None:
        for msg in errors_node.iter('msg'):
            if msg.get('level') == 'ERROR':
                errors_section_has_error = True
                text = (msg.text or '').strip()
                if text:
                    error_msgs.append(text)

    failed = (exit_code != 0) or (fail_count > 0) or errors_section_has_error

    # Dedup preserving order; cap length to keep the repair prompt tight
    seen: set[str] = set()
    unique: list[str] = []
    for m in error_msgs:
        if m not in seen:
            seen.add(m)
            unique.append(m)
    errors_text = "\n".join(unique)
    if len(errors_text) > _MAX_ERROR_TEXT_CHARS:
        errors_text = errors_text[:_MAX_ERROR_TEXT_CHARS] + "\n... (truncated)"

    return (not failed), errors_text


def run_dryrun_in_container(client, run_id: str, robot_code: str) -> dict:
    """Run `robot --dryrun` on robot_code in a one-shot test-runner container.

    Writes the test to robot_tests/{run_id}/dryrun/dryrun.robot and runs
        robot --dryrun --outputdir /app/robot_tests/{run_id}/dryrun <file>
    in container robot-test-dryrun-{run_id}. Artifacts are isolated to the
    {run_id}/dryrun/ subdirectory so they NEVER clobber the real run's
    {run_id}/output.xml that learning + /reports depend on (learn-8). Any stale
    same-named container is force-removed first.

    Returns {"passed": bool, "errors": str, "exit_code": int}.
    Raises RuntimeError ONLY on infrastructure failure (timeout, container never
    produced output.xml, unreadable output.xml) — the caller wraps this for
    graceful degrade to dryrun_status:'unverified'.
    """
    container_name = f"robot-test-dryrun-{run_id}"
    dryrun_filename = "dryrun.robot"
    # Shared mode, same reason as the run directory itself: the runner writes
    # this dryrun output.xml as root WITHOUT CAP_DAC_OVERRIDE (cap_drop ALL), so
    # a default-0755 directory owned by appuser makes the gate fail to produce
    # output.xml at all — which degrades every run to dryrun_status='unverified'
    # instead of raising, so it is silent.
    dryrun_dir_path = get_artifact_store().run_dir(run_id, create=True) / "dryrun"
    make_shared_dir(dryrun_dir_path)
    dryrun_dir = str(dryrun_dir_path)
    dryrun_filepath = os.path.join(dryrun_dir, dryrun_filename)
    output_xml_path = os.path.join(dryrun_dir, "output.xml")

    # Write the test file (FastAPI-container-visible path); never through a link an earlier round left
    if is_planted(dryrun_filepath):
        os.unlink(dryrun_filepath)
    with open(dryrun_filepath, "w", encoding="utf-8") as f:
        f.write(robot_code)
    logger.info("🔬 DRYRUN: wrote test to %s", dryrun_filepath)

    # Clear any stale output.xml so a missing file unambiguously means
    # "the container produced nothing" (infra failure), not "leftover from before".
    if os.path.exists(output_xml_path):
        try:
            os.remove(output_xml_path)
        except OSError as e:
            logger.warning("🔬 DRYRUN: could not remove stale output.xml: %s", e)

    robot_command = [
        "robot", "--dryrun",
        "--outputdir", f"/app/robot_tests/{run_id}/dryrun",
        f"/app/robot_tests/{run_id}/dryrun/{dryrun_filename}",
    ]
    host_robot_tests_dir = resolve_host_robot_tests_dir(client)
    normalized_host_robot_tests_dir = normalize_docker_mount_source(host_robot_tests_dir)
    # This run's dryrun/ directory ONLY — same tenant boundary as
    # docker_service.run_test_in_container, and for the same reason: the code
    # under test is arbitrary user-supplied Robot, so the mount is the limit of
    # what it can read and write. Narrower than the real run's mount because
    # the gate writes nothing outside dryrun/ (that isolation is what keeps it
    # from clobbering the run's own output.xml). make_shared_dir above has
    # already created it, so Docker never auto-creates it as root.
    host_dryrun_dir = os.path.join(normalized_host_robot_tests_dir, run_id, "dryrun")

    container_config = {
        "image": IMAGE_TAG,
        "command": robot_command,
        "volumes": {host_dryrun_dir: {'bind': f'/app/robot_tests/{run_id}/dryrun', 'mode': 'rw'}},
        "working_dir": "/app",
        "detach": True,
        "auto_remove": False,
        "name": container_name,
        "network_mode": "none",
        "mem_limit": "512m",
        "pids_limit": 128,
        # Phase 4 least-privilege (mirror docker_service); dryrun keeps network 'none'.
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
    }

    secret_names = secret_names_in_code(robot_code)
    if secret_names:
        container_config["environment"] = {f"NLRF_SECRET_{name}": _DRYRUN_SECRET_PLACEHOLDER for name in secret_names}

    _force_remove_stale_container(client, container_name)

    container = None
    startup_logs = ""
    try:
        container = client.containers.run(**container_config)
        logger.info("🔬 DRYRUN: started container %s (id=%s)", container_name, container.id)
        try:
            wait_result = container.wait(timeout=settings.DRYRUN_TIMEOUT)
            exit_code = wait_result['StatusCode']
        except _requests.exceptions.ReadTimeout:
            raise RuntimeError(
                f"dryrun container timed out after {settings.DRYRUN_TIMEOUT}s"
            )

        # Capture stdout/stderr for diagnostics via the Docker API (NOT
        # container.logs() — same anti-pattern guard as docker_service).
        try:
            raw_logs = client.api.logs(container.id, stdout=True, stderr=True, tail=200)
            if isinstance(raw_logs, (bytes, bytearray)):
                startup_logs = raw_logs.decode('utf-8', errors='replace').strip()
            else:
                startup_logs = str(raw_logs).strip()
        except Exception as e:
            logger.warning("🔬 DRYRUN: could not capture container logs: %s", e)
    finally:
        _remove_container_obj(container)

    # INFRA vs CODE failure: no output.xml → the container never ran RF → infra
    # failure (mirror run_test_in_container's output.xml-existence check). The
    # caller graceful-degrades to 'unverified' (this is NOT a repair trigger).
    if not os.path.exists(output_xml_path):
        raise RuntimeError(
            "dryrun produced no output.xml — treating as infrastructure failure "
            f"(exit_code={exit_code}). Container stdout/stderr (tail): {startup_logs[:500]}"
        )

    if is_planted(output_xml_path):
        raise RuntimeError("the dryrun's output.xml is not a plain file (a link, for example), so it was not read")

    passed, errors = _parse_dryrun_output_xml(output_xml_path, exit_code)
    logger.info("🔬 DRYRUN: run_id=%s exit=%s passed=%s", run_id, exit_code, passed)
    return {"passed": passed, "errors": errors, "exit_code": exit_code}


# ---------------------------------------------------------------------------
# Repair mini-crew (fresh, top-level — NOT in-crew delegation)
# ---------------------------------------------------------------------------

def _repair_usage_dict(repair_crew, model_name: str) -> dict:
    """Convert a repair crew's usage into the calculate_crewai_cost() shape.

    Returns {"llm_calls","cost","tokens","prompt_tokens","completion_tokens"} so
    Step 5 folds it into crewai_metrics by a simple per-key add. Returns {} on any
    error (cost tracking must never break the gate).
    """
    try:
        usage_obj = repair_crew.calculate_usage_metrics()
        usage_dict = {
            'total_tokens': usage_obj.total_tokens,
            'prompt_tokens': usage_obj.prompt_tokens,
            'completion_tokens': usage_obj.completion_tokens,
            'successful_requests': usage_obj.successful_requests,
            'total_cost': getattr(usage_obj, 'total_cost', None),
        }
        return calculate_crewai_cost(usage_dict, model_name=model_name)
    except Exception as e:
        logger.warning("🔬 DRYRUN: could not compute repair usage (non-blocking): %s", e)
        return {}


def repair_robot_code(run_id, robot_code, dryrun_errors, model_provider,
                      model_name, missing=()) -> tuple:
    """Top-level Assembler repair mini-crew. Returns (task_output, usage_dict).

    `missing`: what the plan asked for and the test lacks, in words for the model (`plan_check.PlanMiss.text`).

    Builds FRESH RobotAgents + RobotTasks (never reuses the main-crew instances —
    §2.4). The single assembler agent has allow_delegation=False; the crew has NO
    step/task callbacks, output_log_file=None, and is NOT registered in
    progress_events — its bus events route nowhere and are safely dropped (§8.5).
    Library context is resolved from settings.ROBOT_LIBRARY so the repair agent
    knows the Browser Library keywords (§8.2). The repaired
    code is read DIRECTLY from crew.tasks[0].output (no in-crew delegation).

    Pure repair step — pushes no progress itself; the caller (validate_and_repair)
    emits the repair-phase progress event before invoking this.
    """
    from crewai import Crew, Process
    from src.backend.crew_ai.agents import RobotAgents
    from src.backend.crew_ai.tasks import RobotTasks
    from src.backend.crew_ai.library_context import get_library_context

    library_context = get_library_context(settings.ROBOT_LIBRARY)

    # FRESH instances — own CleanedLLMWrapper + monitor, so the MAIN crew's
    # calculate_usage_metrics()/llm_monitor never see these repair calls (no
    # double-count; §5). The repair call keeps the code-structure text
    # (code_assembly_context) on both learning paths (owner, 2026-10-16);
    # the main call gets the base text instead.
    agents = RobotAgents(model_provider, model_name, library_context,
                         assembler_context=library_context.code_assembly_context)
    tasks = RobotTasks(library_context)
    # run_id == workflow_id. These calls run after the workflow OTel span has
    # closed, so metadata is the ONLY thing that can attribute them.
    agents.llm.set_workflow_id(run_id)
    agents.planner_llm.set_workflow_id(run_id)
    assembler = agents.code_assembler_agent()
    # Bound the repair agent's internal iterations. Also keeps MAX_AGENT_ITERATIONS
    # a live consumer now that the validator agent (its previous consumer) is gone.
    assembler.max_iter = settings.MAX_AGENT_ITERATIONS
    fix_task = tasks.repair_code_task(assembler, robot_code, dryrun_errors, missing)

    repair_crew = Crew(
        agents=[assembler],
        tasks=[fix_task],
        process=Process.sequential,
        verbose=settings.CREWAI_VERBOSE,
        output_log_file=None,  # §8.5 — keep repair noise out of logs/crewai.log
        embedder=None,
        # No step_callback/task_callback and NOT registered in progress_events:
        # a single-agent sequential crew gets no delegation tools (crewai 1.15.44
        # crew.py:1861 requires len(agents) > 1), and its fix_task.id routes
        # nowhere in progress_events, so its bus events are safely dropped (§8.5).
    )

    repair_crew.kickoff()
    task_output = repair_crew.tasks[0].output
    usage = _repair_usage_dict(repair_crew, model_name)
    # `tasks` is local to this call, so its guardrail counter dies here unless
    # it is returned. The main crew's drain never sees these — this mini-crew
    # builds its own RobotTasks by design (§5, no double-count).
    return task_output, usage, dict(tasks.guardrail_attempts)


# ---------------------------------------------------------------------------
# Orchestration — the gate (generation path only; O2 dropped execute-only)
# ---------------------------------------------------------------------------

def _accumulate_usage(acc: dict, add: dict) -> None:
    """Add per-key repair usage (calculate_crewai_cost shape) into the accumulator."""
    if not add:
        return
    for k in _USAGE_KEYS:
        if k in add:
            acc[k] = acc.get(k, 0) + add[k]


def _push_progress(progress_queue, message: str, progress: int | None = None) -> None:
    """Push a gate progress event directly onto the SSE queue (guarded).

    Direct queue.put — NOT progress_events._push_if_forward — because run_crew has
    already called unregister_workflow() by the time the gate runs, so the event-bus
    routing maps are gone (prog-4). Safe when progress_queue is None.

    When progress is None the event carries no 'progress' key, so the frontend
    progress bar HOLDS at its current value (it only updates when 'progress' is
    present). This keeps the bar monotonic across repair-loop iterations — the
    re-verify after a fix must not move the bar backwards.
    """
    if progress_queue is None:
        return
    try:
        event = {"status": "running", "message": message}
        if progress is not None:
            event["progress"] = progress
        progress_queue.put(event)
    except Exception as e:
        logger.warning("🔬 DRYRUN: progress push failed (non-blocking): %s", e)


def _refusal(exc: Exception, model_provider: str) -> str | None:
    """The user's sentence when the provider refused this call (429, 503, timeout, billing, ...), else None. An answer
    cut at the length limit has a sentence too, but nobody refused it."""
    if CUT_ANSWER in str(exc):
        return None
    return friendly_setup_error(exc, model_provider) or friendly_provider_error(exc)


def validate_and_repair(run_id, robot_code, model_provider, model_name, progress_queue,
                        change_waits=None, secret_fields=(), option_cells=(), plan_steps=(), write_again=None, user_query="") -> dict:
    """Dryrun gate + bounded Assembler repair loop + one new writing (generation path only).

    `write_again` (`RunCrewResult.write_again`): the assembler's own call. When the loop ends without a test that passed,
    and no repair was refused by the provider, it is made ONCE more, from scratch; its test gets the same treatment as a
    repaired one and one dryrun, and no repair. None: no new writing.

    `plan_steps` (`RunCrewResult.plan_steps`): the steps the test was written from. What they ask for and the test
    lacks (`plan_check.plan_misses`) goes to ONE repair, together with the dryrun's errors if there are any, and inside
    the same MAX_DRYRUN_FIXES budget: it adds nothing to the most model calls a generation can cost. A test that passed
    the dryrun is only replaced by one that passes too, lacks less, still holds its every line and takes no action of the
    plan once more than the plan does (`plan_check.what_it_changed`).
    What is still missing at the end is delivered, with one WARNING. `user_query`: the request; when it asks for a check
    and the test makes none at all, that is one more thing the test lacks.

    `option_cells` (`RunCrewResult.option_cells`, Task 6): every repaired test is checked for them
    right after `insert_change_waits`; a lost one logs a WARNING and the code is never changed.

    `secret_fields` (`RunCrewResult.secret_fields`, #166) goes to every repair's extraction, so a repair
    that guesses a secret's value again is typed as the secret again.

    `change_waits` (browser-service's marks, as `RunCrewResult.change_waits`) is applied to every
    repaired test before it is re-checked, so the repair cannot drop the two inserted lines;
    None / empty leaves the repaired code exactly as extracted. The dryrun gate checks the code WITH
    the two lines, but the repair LLM is handed it WITHOUT them (`remove_change_waits`), so it can
    neither edit nor copy them; when no marks exist the code is handed over exactly as it is.

    Returns a dict ALWAYS (never raises — a gate exception must never reach the
    outer workflow handler, which would convert a deliverable result into a hard
    error, before its metrics row is written):
        {"code": <the test to hand over; with "failed" a broken one, never to be handed over>,
         "dryrun_status": "passed" | "failed" | "unverified" | "skipped",
         "dryrun_errors": <str, only when failed>,
         "message": <str, only when failed after the provider refused a repair or the new
                     writing (its setup, rate-limit or no-answer sentence)>,
         "repair_usage": <dict, calculate_crewai_cost shape; {} when no repair ran>,
         "dryrun_attempts": <int, dryruns invoked>,
         "dryrun_repairs": <int, repair rounds invoked>,
         "guardrail_attempts": <dict, summed across repair rounds; {} when none>,
         "repair_duration_s": <float, wall time in repair; 0.0 when none>}

    The four counters are present on EVERY exit. They are the metrics row's only
    record of what the gate did: before this, dryrun_repairs was recovered by
    counting "🔧 Fixing test code..." occurrences in the SSE stream.

    Flow:
      1. DRYRUN_ENABLED off OR empty/whitespace code → skipped (no container; §8.4).
      2. Ensure the test-runner image via the runner-exec hop. Any failure →
         unverified, code unchanged (learn-6 graceful degrade).
      3. Up to MAX_DRYRUN_FIXES+1 dryruns with a repair between each:
           - pass → passed, unless the plan check still has its one repair to ask for.
           - fail with attempts left → conservative repair (fault-isolated; §8.3),
             stop early if repair errors / empties / makes no change (§8.6).
           - any dryrun infra failure → unverified (graceful degrade).
      4. Exhausted without a pass → the assembler writes the test once more, one dryrun:
         pass → passed; cannot run → unverified; else failed (the caller withholds it).
      5. Instead of any 'failed', and of an 'unverified' after a dryrun that did run: a test Robot itself
         passes and only our own rule refuses → passed, with one WARNING. Our rule sees what Robot's dryrun
         passes and the real run may still fail on (a broken Variables row the test uses): hence step 4 first.

    NEVER calls the learning system (learn-5): dryrun pass/fail must not enter the
    learning DB; only the real Docker run feeds learning.
    """
    repair_usage: dict = {}
    # Counted BEFORE each invocation, never after: an attempt that times out or
    # whose container dies was still attempted, and a run that reported 0 for it
    # would look like a run that never verified at all.
    counters = {"dryrun_attempts": 0, "dryrun_repairs": 0}
    guardrail_attempts: dict = {}
    repair_duration_s = 0.0
    answered: dict = {}  # test -> the dryrun's answer to it

    def _misses_of(text) -> list:
        """What the plan asked for and `text` lacks, read without the framework's own change-wait lines."""
        return plan_misses(remove_change_waits(text) if change_waits else text, plan_steps, user_query)

    def _handed(text) -> str:
        """`text` as the repair LLM gets it: WITHOUT the two change-wait lines (it would edit, copy or "fix" them; only
        when marks exist: no marks, no pair of ours), the three row-click guard lines (#222) and the value waits. Typed secrets are
        `{{NAME}}`; a `%{NLRF_SECRET_NAME}` reference elsewhere (check lines, Variables rows, locators) it sees as is.
        Only names, never values (#131). `insert_change_waits` and the chain put all of it back on the repaired test."""
        return restore_secret_placeholders(remove_row_click_guard(remove_change_waits(text) if change_waits else text))

    def _result(**fields) -> dict:
        """Every exit carries the counters — the four outcomes are equally
        interesting and a missing key would read as zero downstream."""
        if fields["dryrun_status"] != "failed" and (misses := _misses_of(fields["code"])):
            logger.warning("🔬 Plan check: run_id=%s delivered with %s (signal: plan-check-unresolved)", run_id, summary(misses))
        return {"repair_usage": repair_usage,
                "guardrail_attempts": guardrail_attempts,
                "repair_duration_s": round(repair_duration_s, 3),
                **counters, **fields}

    def _dryrun(text) -> dict:
        """One dryrun of `text`. Robot's exit code counts its failed tests: with 0 only our own rule can have refused it.
        The same text again gets its answer again: a runner that dies now must not turn a refused test into an unchecked one."""
        if text in answered:
            return answered[text]
        counters["dryrun_attempts"] += 1
        result = answered[text] = runner_exec_client.dryrun(run_id, text)
        if not result["passed"] and result.get("exit_code") == 0:
            overruled.append((text, result["errors"]))
        return result

    def _overruled() -> dict:
        """The test Robot passes and we object to: the one that lacks the least of the plan, the newest of equals."""
        text, errors = min(reversed(overruled), key=lambda test: len(_misses_of(test[0])))
        logger.warning("🔬 DRYRUN: run_id=%s Robot passes the test, only our own rule objects: it is handed over "
                       "(signal: own-rule-overruled): %s", run_id, redact_secrets(errors))
        return _result(code=text, dryrun_status="passed")

    def _finished(task_output) -> str:
        """An answer of the assembler as the finished test: the chain, then the two change-wait lines."""
        text = insert_change_waits(extract_and_normalize_robot_code(task_output, secret_fields, plan_steps), change_waits)
        warn_missing_option_locators(text, option_cells)
        return text

    # The assembler's 80% checkpoint. Its TaskCompletedEvent is lost to the
    # event-bus handler race (see progress_events._on_task_started); the gate
    # runs strictly after the crew returned, so this is the deterministic
    # emission point. Pushed before the skip check — a disabled gate does not
    # change the fact that assembly finished.
    _push_progress(progress_queue, "✅ Test code assembled", 80)

    # §8.4 — skip the gate (and never spawn a container) when disabled or empty.
    if not settings.DRYRUN_ENABLED or not robot_code or not robot_code.strip():
        reason = "DRYRUN_ENABLED=False" if not settings.DRYRUN_ENABLED else "empty code"
        logger.info("🔬 DRYRUN: skipping gate (%s) for run_id=%s", reason, run_id)
        return _result(code=robot_code, dryrun_status="skipped")

    # learn-6 — ensure the runner image via the executor hop. Any failure (incl.
    # executor unreachable) degrades to 'unverified' and STILL delivers the code.
    try:
        _push_progress(progress_queue, "🔬 Preparing verification environment...")
        runner_exec_client.ensure_image()
    except Exception as e:
        logger.warning(
            "🔬 DRYRUN: run_id=%s executor/image unavailable — delivering unverified: %s",
            run_id, e, exc_info=True,
        )
        return _result(code=robot_code, dryrun_status="unverified")

    code = robot_code
    last_result = None
    provider_hint = None
    good = None    # (code, number of plan misses) of a test that passed the dryrun but lacks something the plan asked for
    asked = False  # the plan's misses go to one repair only
    overruled = []  # (code, errors) of each test Robot itself passes and only our own rule refuses
    try:
        for attempt in range(settings.MAX_DRYRUN_FIXES + 1):
            # Advance the bar to 88 on the first verify only; re-verifies after a
            # repair hold the bar (progress=None) so it never moves backwards.
            _push_progress(progress_queue, "🔬 Verifying generated test...",
                           88 if attempt == 0 else None)
            last_result = _dryrun(code)
            misses = _misses_of(code)

            if last_result["passed"]:
                logger.info("🔬 DRYRUN: passed for run_id=%s (attempt %d)", run_id, attempt)
                if good is not None and len(misses) >= good[1]:
                    break  # the repair added nothing: the test that passed before it is delivered
                if not misses or asked or attempt == settings.MAX_DRYRUN_FIXES:
                    return _result(code=code, dryrun_status="passed")
                good = (code, len(misses))

            # Failed, or something is missing — repair only if attempts remain.
            if attempt < settings.MAX_DRYRUN_FIXES:
                missing = {} if asked or not misses else {"missing": [miss.text for miss in misses]}
                if missing:
                    asked = True
                    logger.info("🔬 Plan check: run_id=%s lacks %s — one repair is asked for it (signal: plan-check-repair)",
                                run_id, summary(misses))
                _push_progress(progress_queue, "🔧 Fixing test code...", 92)
                counters["dryrun_repairs"] += 1
                _repair_t0 = time.monotonic()
                try:
                    task_output, attempt_usage, attempt_guardrails = repair_robot_code(
                        run_id, _handed(code),
                        "" if last_result["passed"] else last_result["errors"], model_provider, model_name, **missing,
                    )
                    # Count the repair cost as soon as it is known, before
                    # extraction, so it is not lost if extraction later fails.
                    _accumulate_usage(repair_usage, attempt_usage)
                    for _name, _count in (attempt_guardrails or {}).items():
                        guardrail_attempts[_name] = guardrail_attempts.get(_name, 0) + _count
                    new_code = _finished(task_output)
                except Exception as e:
                    # §8.3 — repair fault isolation: degrade with current code,
                    # never propagate to the outer handler.
                    logger.warning(
                        "🔬 DRYRUN: repair attempt failed — stopping (non-blocking): %s",
                        e, exc_info=True,
                    )
                    # A 429 / 503 / timeout here is the provider's, not the test's:
                    # the same sentence the workflow gives it, carried as the gate's message.
                    provider_hint = _refusal(e, model_provider)
                    break
                finally:
                    # finally, not the success path: a repair that raised still
                    # spent the wall time, and Angle D bills it to the stage.
                    repair_duration_s += time.monotonic() - _repair_t0
                if not new_code or not new_code.strip():
                    logger.warning("🔬 DRYRUN: repair produced empty code — stopping")
                    break
                if new_code == code:
                    # §8.6 — no-progress short-circuit: re-dryrunning identical code
                    # cannot help; save a container spawn + an LLM call.
                    logger.info("🔬 DRYRUN: repair made no change — stopping early (§8.6)")
                    break
                # The finished test is asked first (there the chain has mended what the model copied wrongly), then the
                # model's own answer: a check it adds can make the chain change a line above (a select's `Get Text`).
                if (good is not None and (changed := what_it_changed(_handed(good[0]), _handed(new_code), plan_steps))
                        and what_it_changed(_handed(good[0]), _written_code(task_output), plan_steps)):
                    logger.info("🔬 Plan check: run_id=%s the repair changed more than what was missing — the test that passed "
                                "before it is delivered (signal: plan-check-repair-refused). First difference, a line that %s",
                                run_id, redact_secrets(changed)[:200])
                    break
                code = new_code
    except Exception as e:
        # dryrun hop failure mid-loop (executor unreachable, no output.xml,
        # timeout, unreadable XML) → graceful degrade.
        logger.warning(
            "🔬 DRYRUN: run_id=%s dryrun execution error — delivering %s (non-blocking): %s",
            run_id, "an earlier test Robot passed" if good or overruled else "unverified", e, exc_info=True,
        )
        if good is None:
            return _overruled() if overruled else _result(code=code, dryrun_status="unverified")

    if good is not None:
        return _result(code=good[0], dryrun_status="passed")

    # Loop exhausted (or broke early) without a pass: one new writing, unless the provider just refused a call.
    if write_again is not None and provider_hint is None:
        logger.warning("🔬 DRYRUN: run_id=%s no repair mended the test, it is written once more (signal: test-written-again): %s",
                       run_id, redact_secrets(last_result["errors"]))
        _push_progress(progress_queue, "✍️ Writing the test again...")
        new_code = ""
        try:
            new_code = _finished(write_again())
        except Exception as e:
            logger.warning("🔬 DRYRUN: the new writing failed (non-blocking): %s", e, exc_info=True)
            provider_hint = _refusal(e, model_provider)
        if new_code.strip():  # an empty file makes the runner write no output.xml: it would read as unverified
            code = new_code
            _push_progress(progress_queue, "🔬 Verifying generated test...")
            try:
                last_result = _dryrun(code)
            except Exception as e:
                logger.warning("🔬 DRYRUN: run_id=%s dryrun execution error — delivering %s (non-blocking): %s",
                               run_id, "an earlier test Robot passed" if overruled else "unverified", e, exc_info=True)
                return _overruled() if overruled else _result(code=code, dryrun_status="unverified")
            if last_result["passed"]:
                logger.info("🔬 DRYRUN: passed for run_id=%s (the new writing)", run_id)
                return _result(code=code, dryrun_status="passed")

    if overruled:
        return _overruled()
    return _result(code=code, dryrun_status="failed",
                   dryrun_errors=last_result["errors"] if last_result else "",
                   **({"message": provider_hint} if provider_hint else {}))
