"""
Unit tests for tools.browser_use_tool.BatchBrowserUseTool.

Focus: the locator_mapping dict-building block (lines 386–404 in _run()) —
the only path that propagates dropdown_framework and select_id from
browser-service results into the LLM-visible locator context.  If these
fields drop here, Tom Select routing fails downstream with no error or
exception — just a silently wrong keyword choice.

All external calls are mocked; no browser-service or network required.
"""

import inspect
import re
from unittest.mock import patch, MagicMock
import pytest
from src.backend.crew_ai import element_identification, own_steps
from tools.browser_use_tool import BatchBrowserUseTool, BrowserUseAPI


# ─── result builders ─────────────────────────────────────────────────────────

def _found(element_id, best_locator, **extra):
    """Build a found element result as browser-service returns it."""
    base = {
        "element_id": element_id,
        "found": True,
        "best_locator": best_locator,
        "all_locators": [best_locator],
        "validation": {},
        "element_info": {},
    }
    base.update(extra)
    return base


def _not_found(element_id, error="Element not found"):
    return {"element_id": element_id, "found": False, "error": error}


def _completed_response(element_results):
    """Build the status payload query_task_status returns on completion."""
    found_count = sum(1 for e in element_results if e.get("found"))
    return {
        "status": "completed",
        "data": {
            "results": {
                "results": element_results,
                "summary": {
                    "total_elements": len(element_results),
                    "successful": found_count,
                    "failed": len(element_results) - found_count,
                    "success_rate": found_count / max(len(element_results), 1),
                    "total_llm_calls": 0,
                    "actual_cost": 0.0,
                    "total_tokens": 0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cached_tokens": 0,
                    "custom_actions_enabled": False,
                    "element_approach_metrics": [],
                },
                "success": True,
                "execution_time": 1.0,
                "session_id": "test-session",
            }
        },
    }


def _mock_post_202():
    m = MagicMock()
    m.status_code = 202
    m.json.return_value = {"task_id": "test-task-1"}
    return m


# ─── fixture ─────────────────────────────────────────────────────────────────

@pytest.fixture
def tool(mock_settings):
    return BatchBrowserUseTool()


def _run_tool(tool, element_results, **results):
    """Drive _run() with mocked HTTP; `results` are more fields of browser-service's answer."""
    elements = [{"id": r["element_id"], "description": "test element"} for r in element_results]
    completed = _completed_response(element_results)
    completed["data"]["results"].update(results)
    with patch.object(BatchBrowserUseTool, "_health_check_with_retry", return_value=True), \
         patch("tools.browser_use_tool.requests.post", return_value=_mock_post_202()), \
         patch.object(BrowserUseAPI, "query_task_status", return_value=completed):
        return tool._run(elements=elements, url="https://example.com")


def _run_mapping(tool, element_results):
    """Drive _run() with mocked HTTP and return only the locator_mapping."""
    return _run_tool(tool, element_results)["locator_mapping"]


def test_the_status_of_the_opened_page_is_passed_on(tool):
    """An older browser-service sends none."""
    found = [_found("elem_1", "id=go")]
    assert _run_tool(tool, found, page_status=404)["page_status"] == 404
    assert _run_tool(tool, found)["page_status"] is None


def test_every_key_the_backend_reads_of_an_answer_is_passed_on(tool):
    """`hover_first` was read by own_steps and dropped here: no test ever got its hover (31 Dec 2026). The keys are taken
    from the code that reads them."""
    source = inspect.getsource(element_identification) + inspect.getsource(own_steps)
    read = set(re.findall(r'\bentry(?:\.get\(|\[)"(\w+)"', source)) | set(element_identification._ADDRESS_KEYS)
    assert {"hover_first", "shown_text", "evidence", "tab"} <= read  # the pattern still finds them
    sent = {**dict.fromkeys(read, "x"), "evidence": "none", "came_back": True, "element_id": "elem_1"}
    mapping = _run_mapping(tool, [{**sent, "found": True}, {**sent, "found": False, "element_id": "elem_2"}])
    assert {key for key in read if all(entry.get(key) != sent[key] for entry in mapping.values())} == {"found"}  # it writes its own


def test_the_dialogs_nobody_answered_are_passed_on(tool):
    """For an element not found too; an older browser-service sends none."""
    mapping = _run_mapping(tool, [_found("elem_1", "id=go", dialogs=["confirm"]),
                                  {"element_id": "elem_2", "found": False, "dialogs": ["prompt"]}, _found("elem_3", "id=a")])
    assert mapping["elem_1"]["dialogs"] == ["confirm"] and mapping["elem_2"]["dialogs"] == ["prompt"]
    assert "dialogs" not in mapping["elem_3"]


# ─── locator_mapping: found entries ──────────────────────────────────────────

class TestLocatorMappingFoundEntries:

    def test_tom_select_fields_forwarded(self, tool):
        """Both dropdown_framework and select_id must reach locator_mapping
        when browser-service returns them on a found element."""
        mapping = _run_mapping(tool, [_found(
            "elem_1", "css=#pricelist_id-ts-control",
            dropdown_framework="tom-select",
            select_id="pricelist_id",
        )])
        assert mapping["elem_1"]["dropdown_framework"] == "tom-select"
        assert mapping["elem_1"]["select_id"] == "pricelist_id"

    def test_select_id_none_forwarded_for_auto_generated_id(self, tool):
        """When select_id is None (auto-generated TomSelect id the browser-service
        skips), None must be in the mapping — not a missing key."""
        mapping = _run_mapping(tool, [_found(
            "elem_1", "xpath=//div[contains(@class,'ts-control')]",
            dropdown_framework="tom-select",
            select_id=None,
        )])
        assert "select_id" in mapping["elem_1"]
        assert mapping["elem_1"]["select_id"] is None

    def test_dropdown_framework_defaults_to_empty_string_when_absent(self, tool):
        """When browser-service omits dropdown_framework (non-TomSelect element)
        the field must default to '' — the contract IdentifiedElement expects."""
        mapping = _run_mapping(tool, [_found("elem_1", "id=country")])
        assert mapping["elem_1"]["dropdown_framework"] == ""

    def test_select_id_defaults_to_none_when_absent(self, tool):
        """When browser-service omits select_id the field must default to None."""
        mapping = _run_mapping(tool, [_found("elem_1", "id=country")])
        assert mapping["elem_1"]["select_id"] is None

    def test_empty_dropdown_framework_forwarded_as_empty_string(self, tool):
        """An explicit empty string from browser-service must pass through
        unchanged — it signals 'framework detected, but not a special one'."""
        mapping = _run_mapping(tool, [_found(
            "elem_1", "id=country",
            dropdown_framework="",
            select_id=None,
        )])
        assert mapping["elem_1"]["dropdown_framework"] == ""

    def test_datepicker_framework_forwarded(self, tool):
        """Task D repair: browser-service returns top-level
        datepicker_framework='flatpickr' but the locator_mapping builder
        never copied it — the identify agent was instructed to extract a
        key that could not exist, so DATE_PICKER_HANDLING never routed to
        the setDate idiom and Fill Text timed out on readonly inputs.
        Same silent-drop shape as the Tom Select fields this file guards."""
        mapping = _run_mapping(tool, [_found(
            "elem_1", "id=customer_cdr_from_date",
            element_type="date-picker",
            datepicker_framework="flatpickr",
        )])
        assert mapping["elem_1"]["datepicker_framework"] == "flatpickr"

    def test_datepicker_framework_defaults_to_empty_string_when_absent(self, tool):
        """Non-datepicker elements omit the key — must default to ''
        (the contract IdentifiedElement expects)."""
        mapping = _run_mapping(tool, [_found("elem_1", "id=username")])
        assert mapping["elem_1"]["datepicker_framework"] == ""

    def test_stability_forwarded(self, tool):
        """Task 16: browser-service returns top-level stability (Task 10's
        field) but the locator_mapping builder never copied it — the same
        silent-drop shape as datepicker_framework (fixed 4ef8379). Without
        this the Assembler can never emit the volatile-locator WARNING."""
        mapping = _run_mapping(tool, [_found(
            "elem_1", "xpath=//div[4]/input",
            stability="volatile",
        )])
        assert mapping["elem_1"]["stability"] == "volatile"

    def test_stability_defaults_to_stable_when_absent(self, tool):
        """Older browser-service responses omit stability — default to
        'stable' (the same default browser-service itself uses in its
        re-ranker) so absent never fires a false volatile warning."""
        mapping = _run_mapping(tool, [_found("elem_1", "id=username")])
        assert mapping["elem_1"]["stability"] == "stable"

    def test_astpp_flags_forwarded(self, tool):
        """Task 16: visibility_filtered / row_anchored / row_anchor_ambiguous
        (ASTPP B/A flags) are emitted top-level by browser-service only when
        True — forward them so the Assembler side can see them."""
        mapping = _run_mapping(tool, [_found(
            "elem_1", "xpath=//tr[td[text()='Cierra']]//a",
            visibility_filtered=True,
            row_anchored=True,
            row_anchor_ambiguous=True,
        )])
        entry = mapping["elem_1"]
        assert entry["visibility_filtered"] is True
        assert entry["row_anchored"] is True
        assert entry["row_anchor_ambiguous"] is True

    def test_astpp_flags_default_to_false_when_absent(self, tool):
        """browser-service omits the flags when False — the mapping must
        carry explicit False, not a missing key."""
        mapping = _run_mapping(tool, [_found("elem_1", "id=username")])
        entry = mapping["elem_1"]
        assert entry["visibility_filtered"] is False
        assert entry["row_anchored"] is False
        assert entry["row_anchor_ambiguous"] is False

    def test_changed_by_action_forwarded(self, tool):
        """F1: browser-service marks a read whose text changed because of an
        earlier action with that action's element id; the mapping carries it."""
        mapping = _run_mapping(tool, [
            _found("elem_1", "a:has-text('Laptops')"),
            _found("elem_2", "css=#t >> nth=0 >> a", changed_by_action="elem_1"),
        ])
        assert mapping["elem_2"]["changed_by_action"] == "elem_1"

    def test_changed_by_action_key_absent_without_a_mark(self, tool):
        """No mark (or an empty one) must leave the key out, not None / ''."""
        mapping = _run_mapping(tool, [
            _found("elem_1", "id=username"),
            _found("elem_2", "id=password", changed_by_action=""),
        ])
        assert "changed_by_action" not in mapping["elem_1"]
        assert "changed_by_action" not in mapping["elem_2"]

    def test_came_back_forwarded(self, tool):
        """F1: browser-service flags a read whose value came back to an earlier
        value; the mapping carries the flag so NLRF can refuse the whole test."""
        mapping = _run_mapping(tool, [
            _found("elem_1", "a:has-text('Laptops')"),
            _found("elem_2", "css=#t >> nth=0 >> a", came_back=True),
        ])
        assert mapping["elem_2"]["came_back"] is True

    def test_came_back_key_absent_without_the_flag(self, tool):
        """No flag (or a false one) must leave the key out."""
        mapping = _run_mapping(tool, [
            _found("elem_1", "id=username"),
            _found("elem_2", "id=password", came_back=False),
        ])
        assert "came_back" not in mapping["elem_1"]
        assert "came_back" not in mapping["elem_2"]

    def test_the_pages_number_is_carried_only_when_sent(self, tool):
        """The page holds another number of elements than the test expects; an older service sends neither key."""
        mapping = _run_mapping(tool, [
            _found("elem_1", "css=li", page_count=55, page_count_sure=True),
            _found("elem_2", "css=a", page_count=1, page_count_sure=False),
            _found("elem_3", "id=password"),
        ])
        got = [{k: v for k, v in mapping[e].items() if k.startswith("page_")} for e in ("elem_1", "elem_2", "elem_3")]
        assert got == [{"page_count": 55, "page_count_sure": True}, {"page_count": 1, "page_count_sure": False}, {}]

    def test_the_browser_ais_own_step_is_carried_only_when_sent(self, tool):
        own = {"action": "click", "instead_of": "press Enter", "best_locator": "id=go"}
        mapping = _run_mapping(tool, [
            _found("elem_1", "id=q", own_step=own), _found("elem_2", "id=q2", idle_enter=True), _found("elem_3", "id=x")])
        got = [{k: v for k, v in mapping[e].items() if k in ("own_step", "idle_enter")} for e in ("elem_1", "elem_2", "elem_3")]
        assert got == [{"own_step": own}, {"idle_enter": True}, {}]

    def test_the_words_of_a_message_are_carried_only_when_sent(self, tool):
        mapping = _run_mapping(tool, [_found("elem_1", "id=flash", page_text="Saved"), _found("elem_2", "id=x")])
        assert mapping["elem_1"]["page_text"] == "Saved" and "page_text" not in mapping["elem_2"]

    def test_the_words_of_a_picked_option_are_carried_only_when_sent(self, tool):
        mapping = _run_mapping(tool, [_found("elem_1", "id=kind", option_label="Set to 75%"), _found("elem_2", "id=x")])
        assert mapping["elem_1"]["option_label"] == "Set to 75%" and "option_label" not in mapping["elem_2"]

    def test_the_shown_text_passes_through_only_when_sent(self, tool):
        mapping = _run_mapping(tool, [_found("elem_1", "id=r2", shown_text="11012", shown_tail="2"), _found("elem_2", "id=x")])
        assert (mapping["elem_1"]["shown_text"], mapping["elem_1"]["shown_tail"]) == ("11012", "2")
        assert not {"shown_text", "shown_tail"} & set(mapping["elem_2"])

    def test_came_back_never_carried_on_a_not_found_entry(self, tool):
        result = _not_found("elem_1")
        result["came_back"] = True
        mapping = _run_mapping(tool, [result])
        assert "came_back" not in mapping["elem_1"]

    def test_evidence_none_forwarded_on_a_not_found_entry(self, tool):
        """bs #72: a call that named no element is refused with evidence 'none';
        the mapping carries it so the Generate page can word it."""
        result = _not_found("elem_1")
        result["evidence"] = "none"
        mapping = _run_mapping(tool, [result])
        assert mapping["elem_1"]["found"] is False
        assert mapping["elem_1"]["evidence"] == "none"

    def test_evidence_key_absent_without_the_marker(self, tool):
        mapping = _run_mapping(tool, [_not_found("elem_1"), _found("elem_2", "id=password")])
        assert "evidence" not in mapping["elem_1"]
        assert "evidence" not in mapping["elem_2"]

    def test_recorded_dropdown_fields_forwarded(self, tool):
        """bs record tier: the recorded option and the check locator ride the entry."""
        mapping = _run_mapping(tool, [_found(
            "elem_1", "css=#dd", option_locator="css=li >> text=Red", option_typed=True,
            read_locator='[id="x"]',
        )])
        entry = mapping["elem_1"]
        assert entry["option_locator"] == "css=li >> text=Red"
        assert entry["option_typed"] is True
        assert entry["read_locator"] == '[id="x"]'

    def test_empty_read_locator_is_carried(self, tool):
        """'' means no locator without the old text was proven; it must not be dropped."""
        mapping = _run_mapping(tool, [_found("elem_1", "css=#dd", read_locator="")])
        assert mapping["elem_1"]["read_locator"] == ""

    def test_read_stability_is_copied_into_the_mapping(self, tool):
        """bs sends read_stability beside a non-empty read_locator; an older bs sends none."""
        mapping = _run_mapping(tool, [
            _found("elem_1", "css=#dd", stability="stable",
                   read_locator="xpath=//div[2]/div[1]/a[1]", read_stability="positional"),
            _found("elem_2", "css=#dd2", read_locator='[id="x"]'),
        ])
        assert mapping["elem_1"]["read_stability"] == "positional"
        assert "read_stability" not in mapping["elem_2"]

    def test_dropdown_keys_absent_without_the_record_tier(self, tool):
        mapping = _run_mapping(tool, [_found("elem_1", "id=username")])
        for key in ("option_locator", "option_typed", "read_locator"):
            assert key not in mapping["elem_1"]

    def test_record_tier_forwarded_on_a_not_found_entry(self, tool):
        result = _not_found("elem_1")
        result["record_tier"] = "option_missing"
        mapping = _run_mapping(tool, [result, _not_found("elem_2")])
        assert mapping["elem_1"]["record_tier"] == "option_missing"
        assert "record_tier" not in mapping["elem_2"]

    def test_found_entry_includes_all_standard_fields(self, tool):
        """A found entry must carry best_locator, all_locators, validation,
        element_info, and found=True alongside the TomSelect fields."""
        mapping = _run_mapping(tool, [_found(
            "elem_1", "id=username",
            all_locators=["id=username", "css=#username"],
            validation={"unique": True},
            element_info={"tagName": "input"},
        )])
        entry = mapping["elem_1"]
        assert entry["best_locator"] == "id=username"
        assert entry["all_locators"] == ["id=username", "css=#username"]
        assert entry["validation"] == {"unique": True}
        assert entry["element_info"] == {"tagName": "input"}
        assert entry["found"] is True


# ─── locator_mapping: not-found entries ──────────────────────────────────────

class TestLocatorMappingNotFoundEntries:

    def test_not_found_entry_has_correct_shape(self, tool):
        """A not-found result must carry found=False and the error string."""
        mapping = _run_mapping(tool, [_not_found("elem_1", "Timeout waiting for element")])
        assert mapping["elem_1"]["found"] is False
        assert "Timeout" in mapping["elem_1"]["error"]

    def test_not_found_entry_excludes_locator_and_tomselect_fields(self, tool):
        """TomSelect fields and locator fields must be absent from not-found
        entries — stale metadata would mislead the Code Assembler."""
        mapping = _run_mapping(tool, [_not_found("elem_1")])
        entry = mapping["elem_1"]
        assert "dropdown_framework" not in entry
        assert "select_id" not in entry
        assert "best_locator" not in entry
        assert "element_info" not in entry

    def test_not_found_error_defaults_when_absent(self, tool):
        """When browser-service omits the error field the default message
        must be used so the LLM always receives a meaningful string."""
        mapping = _run_mapping(tool, [{"element_id": "elem_1", "found": False}])
        assert mapping["elem_1"]["error"] == "Element not found"


class TestNoCallOfTheBrowserAiAnswered:
    """Every model call refused (a wrong key, no credit): bs still answers "completed", each element
    "No locator reported by the agent". Nobody looked at the page, so nothing was "not found" on it."""

    def _mapping(self, tool, results, diagnostics):
        response = _completed_response(results)
        response["data"]["results"]["summary"]["agent_diagnostics"] = diagnostics
        with patch(f"{__name__}._completed_response", return_value=response):
            return _run_mapping(tool, results)

    def test_no_element_is_called_not_found(self, tool, caplog):
        mapping = self._mapping(tool, [_not_found("elem_1", "No locator reported by the agent")],
                                {"llm_calls_actual": 5, "llm_coverage_gap": -5})
        assert mapping == {}
        assert "(signal: browser-ai-no-answer)" in caplog.text

    @pytest.mark.parametrize("results, diagnostics", [
        ([_not_found("elem_1", "No locator reported by the agent")], {"llm_calls_actual": 5, "llm_coverage_gap": -4}),
        ([_not_found("elem_1", "No locator reported by the agent")], {"llm_calls_actual": 5, "llm_coverage_gap": None}),
        ([_not_found("elem_1", "No locator reported by the agent")], {"llm_calls_actual": 0, "llm_coverage_gap": 0}),
        ([_not_found("elem_1", "No locator reported by the agent")], None),
        # the agent answered and searched, its host only sent no usage count
        ([_not_found("elem_1", "No locator reported by the agent"), _not_found("elem_2")], {"llm_calls_actual": 5, "llm_coverage_gap": -5}),
        ([_found("elem_1", "id=a"), _not_found("elem_2", "No locator reported by the agent")], {"llm_calls_actual": 5, "llm_coverage_gap": -5}),
    ], ids=["one answered", "not measured", "no calls", "an older service", "answered without a usage count", "an element was found"])
    def test_anything_else_is_kept_as_it_came(self, tool, results, diagnostics):
        assert set(self._mapping(tool, results, diagnostics)) == {r["element_id"] for r in results}


# ─── locator_mapping: mixed batch ────────────────────────────────────────────

class TestLocatorMappingMixedBatch:

    def test_mixed_batch_all_entries_present(self, tool):
        """Every element_id in the browser-service response must appear as a
        key in locator_mapping regardless of found status."""
        results = [
            _found("elem_1", "css=#pricelist_id-ts-control",
                   dropdown_framework="tom-select", select_id="pricelist_id"),
            _found("elem_2", "id=country", dropdown_framework="", select_id=None),
            _not_found("elem_3"),
        ]
        mapping = _run_mapping(tool, results)
        assert set(mapping.keys()) == {"elem_1", "elem_2", "elem_3"}

    def test_mixed_batch_tom_select_entry(self, tool):
        """TomSelect entry in a mixed batch must have framework and select_id."""
        results = [
            _found("elem_1", "css=#pricelist_id-ts-control",
                   dropdown_framework="tom-select", select_id="pricelist_id"),
            _found("elem_2", "id=country"),
            _not_found("elem_3"),
        ]
        mapping = _run_mapping(tool, results)
        assert mapping["elem_1"]["dropdown_framework"] == "tom-select"
        assert mapping["elem_1"]["select_id"] == "pricelist_id"
        assert mapping["elem_1"]["found"] is True

    def test_mixed_batch_native_entry(self, tool):
        """Native (non-TomSelect) entry in a mixed batch must have '' framework."""
        results = [
            _found("elem_1", "css=#pricelist_id-ts-control",
                   dropdown_framework="tom-select", select_id="pricelist_id"),
            _found("elem_2", "id=country"),
            _not_found("elem_3"),
        ]
        mapping = _run_mapping(tool, results)
        assert mapping["elem_2"]["dropdown_framework"] == ""
        assert mapping["elem_2"]["select_id"] is None
        assert mapping["elem_2"]["found"] is True

    def test_mixed_batch_not_found_entry(self, tool):
        """Not-found entry in a mixed batch must be isolated from found metadata."""
        results = [
            _found("elem_1", "css=#pricelist_id-ts-control",
                   dropdown_framework="tom-select", select_id="pricelist_id"),
            _found("elem_2", "id=country"),
            _not_found("elem_3"),
        ]
        mapping = _run_mapping(tool, results)
        assert mapping["elem_3"]["found"] is False
        assert "dropdown_framework" not in mapping["elem_3"]

    def test_the_tab_marks_pass_through_only_when_sent(self, tool):
        results = [_found("elem_1", "id=a", tab=1), _found("elem_2", "id=b", tab=2, tab_opened_by="elem_1"),
                   _found("elem_3", "id=c")]
        mapping = _run_mapping(tool, results)
        assert mapping["elem_1"]["tab"] == 1 and "tab_opened_by" not in mapping["elem_1"]
        assert (mapping["elem_2"]["tab"], mapping["elem_2"]["tab_opened_by"]) == (2, "elem_1")
        assert "tab" not in mapping["elem_3"]


# ─── identify_s phase instrumentation (2026-07-26 efficiency check) ──────────

class TestPollInstrumentation:
    """The backend owns two of the seven identify_s spans: the submit POST and
    the accumulated poll-grid sleep. It also owns the poll interval, which the
    2026-07-23 baseline showed was wasting ~2.5s of every run.
    """

    def test_resolve_check_interval_defaults_to_one_second(self, monkeypatch):
        """5s grid wasted ~2.5s/run — 28 of 30 bench rows landed on a 5s boundary."""
        from tools.browser_use_tool import _resolve_check_interval
        monkeypatch.delenv("BROWSER_USE_CHECK_INTERVAL", raising=False)
        assert _resolve_check_interval() == 1.0

    def test_resolve_check_interval_accepts_fractional_override(self, monkeypatch):
        """int() would raise ValueError here — the cast must be float()."""
        from tools.browser_use_tool import _resolve_check_interval
        monkeypatch.setenv("BROWSER_USE_CHECK_INTERVAL", "0.5")
        assert _resolve_check_interval() == 0.5

    def test_network_retry_backoff_is_not_accumulated_anywhere(self):
        """Network-retry backoff is error recovery, not grid waste.

        It used to be summed into a _PollClock.network_retry_s field that no
        production code ever read — dead by the repo's own rule. The
        separation now comes from only the grid sleeps incrementing
        poll_wait_s, so nothing needs to hold the retry total."""
        import tools.browser_use_tool as tool

        assert not hasattr(tool, "_PollClock")
        # Attribute use only, not the bare name: a comment or docstring
        # recording why the accumulator was removed must not fail this test.
        source = inspect.getsource(tool)
        assert "self.network_retry_s" not in source
        assert "network_retry_s =" not in source

    def test_merge_phase_timings_combines_service_and_backend_spans(self):
        from tools.browser_use_tool import _merge_phase_timings
        service = {"queue_s": 0.01, "session_setup_s": 3.2, "agent_run_s": 20.76}
        merged = _merge_phase_timings(service, submit_s=0.05, poll_wait_s=4.37)
        assert merged["session_setup_s"] == 3.2
        assert merged["submit_s"] == 0.05
        assert merged["poll_wait_s"] == 4.37

    def test_merge_phase_timings_tolerates_missing_service_payload(self):
        """An un-synced browser-service returns no phase_timings — must not crash."""
        from tools.browser_use_tool import _merge_phase_timings
        assert _merge_phase_timings(None, submit_s=0.05, poll_wait_s=4.37) == {
            "submit_s": 0.05, "poll_wait_s": 4.37,
        }


# ─── #131 Part 2: the secrets map rides beside the steps ─────────────────────

_MADE_UP = "x-made-up-1"


def _posted_payload(tool, elements, **run_kwargs):
    """Drive _run() and return the json= payload of the POST /workflow call."""
    results = [_found("elem_1", "id=pw")]
    with patch.object(BatchBrowserUseTool, "_health_check_with_retry", return_value=True), \
         patch("tools.browser_use_tool.requests.post", return_value=_mock_post_202()) as post, \
         patch.object(BrowserUseAPI, "query_task_status", return_value=_completed_response(results)):
        tool._run(elements=elements, url="https://example.com", **run_kwargs)
    return post.call_args.kwargs["json"]


class TestSecretsMap:

    def test_map_is_sent_beside_the_steps_unchanged(self, tool):
        elements = [{"id": "elem_1", "description": "password", "action": "input", "value": "{{PW}}"}]
        payload = _posted_payload(tool, elements, secrets={"PW": _MADE_UP})
        assert payload["secrets"] == {"PW": _MADE_UP}
        assert payload["elements"] == elements

    @pytest.mark.parametrize("secrets", [None, {}])
    def test_no_map_means_no_secrets_key(self, tool, secrets):
        payload = _posted_payload(tool, [{"id": "elem_1"}], secrets=secrets)
        assert "secrets" not in payload

    def test_no_log_record_holds_the_value(self, tool, caplog):
        with caplog.at_level("DEBUG"):
            _posted_payload(tool, [{"id": "elem_1", "value": "{{PW}}"}], secrets={"PW": _MADE_UP})
        assert caplog.records  # something was captured, so the next line cannot pass vacuously
        assert _MADE_UP not in caplog.text
