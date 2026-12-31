"""
Unit tests for src.backend.services.dryrun_service — the deterministic
robot --dryrun gate that replaced the CrewAI LLM validator agent.

Per project rules: run from repo root; unittest.mock.patch (not monkeypatch);
never write to robot_tests/ — use tmp_path. Docker + the Crew are mocked.

Covered (§5):
  - _parse_dryrun_output_xml — the 3-signal failure rule (exit / stat-fail / <errors>)
  - run_dryrun_in_container — writes only to {run_id}/dryrun/, names the container
    robot-test-dryrun-{run_id}, force-removes a stale container, infra failure on
    missing output.xml
  - validate_and_repair — graceful degrade (Docker down → unverified, no raise),
    repair loop bounded by MAX_DRYRUN_FIXES, empty/whitespace skip (no container),
    no-progress short-circuit, soft delivery on failure, repair-usage accumulation,
    and that learning is NEVER touched
  - extract_and_normalize_robot_code — parity with the strategies/normalization it
    was refactored out of
"""

import json
import logging
import os
import xml.etree.ElementTree as ET
from types import SimpleNamespace
from unittest.mock import patch, MagicMock

import pytest

import src.backend.services.dryrun_service as ds
from src.backend.crew_ai.robot_code_normalizer import insert_change_waits
from src.backend.services import dryrun_service

# bench/runs/a909c8eb-74bb-4088-b9ec-bee0c4bae0ca/artifacts/test.robot (q06 r2, baseline): a row loop over
# `Get Elements` whose check runs zero times when nothing matches.
Q06_CODE = """*** Settings ***
Library    Browser    timeout=30s
Library    BuiltIn
Library    Collections

*** Variables ***
${browser}    chromium
${headless}    True
${url}    https://demoqa.com/webtables
${search_box_locator}    id=searchBox
${table_rows_locator}    tbody tr

*** Test Cases ***
Verify Web Table Search
    [Documentation]    Navigate to DemoQA webtables, search for Cierra, and verify rows
    New Browser    ${browser}    headless=${headless}
    New Context    viewport={'width': 1920, 'height': 1080}
    New Page    ${url}
    Fill Text    ${search_box_locator}    Cierra
    @{elements}=    Get Elements    ${table_rows_locator}
    FOR    ${element}    IN    @{elements}
        ${text}=    Get Text    ${element}
        Exit For Loop If    len($text.strip()) == 0
        Should Contain    ${text}    Cierra
    END
    Close Browser"""


# ---------------------------------------------------------------------------
# output.xml fixtures (mirror the S1 spike structures)
# ---------------------------------------------------------------------------

_CLEAN_XML = (
    '<robot><suite name="S"><test name="T"><status status="PASS"/></test>'
    '<status status="PASS"/></suite>'
    '<statistics><total><stat pass="1" fail="0">All Tests</stat></total></statistics>'
    '<errors/></robot>'
)

_UNKNOWN_KW_XML = (
    '<robot><suite name="S"><test name="T">'
    '<kw name="Cilck"><msg level="FAIL">No keyword with name \'Cilck\' found. '
    'Did you mean: Browser.Click</msg><status status="FAIL"/></kw>'
    '<status status="FAIL"/></test><status status="FAIL"/></suite>'
    '<statistics><total><stat pass="0" fail="1">All Tests</stat></total></statistics>'
    '<errors/></robot>'
)

_BAD_IMPORT_XML = (  # exit 0, fail 0 — error ONLY in <errors>
    '<robot><suite name="S"><test name="T"><status status="PASS"/></test>'
    '<status status="PASS"/></suite>'
    '<statistics><total><stat pass="1" fail="0">All Tests</stat></total></statistics>'
    '<errors><msg level="ERROR">Importing library \'Bowser\' failed: ModuleNotFoundError</msg>'
    '</errors></robot>'
)


def _write_xml(tmp_path, content) -> str:
    p = tmp_path / "output.xml"
    p.write_text(content, encoding="utf-8")
    return str(p)


# ---------------------------------------------------------------------------
# _parse_dryrun_output_xml — the 3-signal failure rule
# ---------------------------------------------------------------------------

class TestParseDryrunOutputXml:
    def test_clean_passes(self, tmp_path):
        passed, errors = ds._parse_dryrun_output_xml(_write_xml(tmp_path, _CLEAN_XML), 0)
        assert passed is True
        assert errors == ""

    def test_unknown_keyword_fails_with_suggestion(self, tmp_path):
        passed, errors = ds._parse_dryrun_output_xml(_write_xml(tmp_path, _UNKNOWN_KW_XML), 1)
        assert passed is False
        assert "Did you mean: Browser.Click" in errors

    def test_bad_import_fails_even_with_exit_zero(self, tmp_path):
        # The critical case: exit 0 AND fail 0, error ONLY in <errors>.
        passed, errors = ds._parse_dryrun_output_xml(_write_xml(tmp_path, _BAD_IMPORT_XML), 0)
        assert passed is False
        assert "Importing library 'Bowser' failed" in errors

    def test_nonzero_exit_fails_even_when_xml_looks_clean(self, tmp_path):
        passed, _ = ds._parse_dryrun_output_xml(_write_xml(tmp_path, _CLEAN_XML), 1)
        assert passed is False

    def test_unreadable_xml_raises(self, tmp_path):
        p = tmp_path / "output.xml"
        p.write_text("<robot><not-closed", encoding="utf-8")
        with pytest.raises(RuntimeError):
            ds._parse_dryrun_output_xml(str(p), 0)


# ---------------------------------------------------------------------------
# run_dryrun_in_container — file isolation, container name, cleanup, infra failure
# ---------------------------------------------------------------------------

class TestRunDryrunInContainer:
    def _client(self):
        client = MagicMock()
        # stale-container lookup: simulate "not found"
        import docker
        client.containers.get.side_effect = docker.errors.NotFound("nope")
        container = MagicMock()
        container.id = "cid"
        container.wait.return_value = {"StatusCode": 0}
        client.containers.run.return_value = container
        client.api.logs.return_value = b"dryrun stdout"
        return client, container

    def test_writes_only_to_dryrun_subdir_and_names_container(self, tmp_path):
        client, container = self._client()
        run_id = "11111111-1111-1111-1111-111111111111"

        from src.backend.core.artifact_store import LocalArtifactStore
        with patch.object(ds, "get_artifact_store", return_value=LocalArtifactStore(tmp_path)), \
             patch.object(ds, "resolve_host_robot_tests_dir", return_value=str(tmp_path)), \
             patch.object(ds, "normalize_docker_mount_source", side_effect=lambda p: p):
            # The container "produces" output.xml under {run_id}/dryrun/
            def _fake_run(**cfg):
                xml_dir = os.path.join(str(tmp_path), run_id, "dryrun")
                os.makedirs(xml_dir, exist_ok=True)
                with open(os.path.join(xml_dir, "output.xml"), "w", encoding="utf-8") as f:
                    f.write(_CLEAN_XML)
                return container
            client.containers.run.side_effect = _fake_run

            result = ds.run_dryrun_in_container(client, run_id, "*** Settings ***\nLibrary    Browser\n")

        assert result["passed"] is True
        # test file + output.xml live under {run_id}/dryrun/ ONLY — never {run_id}/output.xml
        assert os.path.exists(os.path.join(str(tmp_path), run_id, "dryrun", "dryrun.robot"))
        assert not os.path.exists(os.path.join(str(tmp_path), run_id, "output.xml"))
        # container named robot-test-dryrun-{run_id}
        cfg = client.containers.run.call_args.kwargs
        assert cfg["name"] == f"robot-test-dryrun-{run_id}"
        # container removed (cleanup)
        container.remove.assert_called()

    def test_stale_container_force_removed(self, tmp_path):
        client, container = self._client()
        stale = MagicMock()
        client.containers.get.side_effect = None
        client.containers.get.return_value = stale
        run_id = "22222222-2222-2222-2222-222222222222"

        from src.backend.core.artifact_store import LocalArtifactStore
        with patch.object(ds, "get_artifact_store", return_value=LocalArtifactStore(tmp_path)), \
             patch.object(ds, "resolve_host_robot_tests_dir", return_value=str(tmp_path)), \
             patch.object(ds, "normalize_docker_mount_source", side_effect=lambda p: p):
            def _fake_run(**cfg):
                xml_dir = os.path.join(str(tmp_path), run_id, "dryrun")
                os.makedirs(xml_dir, exist_ok=True)
                open(os.path.join(xml_dir, "output.xml"), "w", encoding="utf-8").write(_CLEAN_XML)
                return container
            client.containers.run.side_effect = _fake_run

            ds.run_dryrun_in_container(client, run_id, "code")

        stale.remove.assert_called_once_with(force=True)

    def test_a_linked_output_xml_is_refused_and_a_linked_test_file_is_not_written_through(self, tmp_path, plant_link):
        client, container = self._client()
        run_id = "44444444-4444-4444-4444-444444444444"
        outside = tmp_path / "outside.xml"
        outside.write_text(_UNKNOWN_KW_XML, encoding="utf-8")
        dryrun_dir = tmp_path / run_id / "dryrun"
        dryrun_dir.mkdir(parents=True)
        plant_link(dryrun_dir / "dryrun.robot", outside)

        def _fake_run(**cfg):
            plant_link(dryrun_dir / "output.xml", outside)
            return container
        client.containers.run.side_effect = _fake_run

        from src.backend.core.artifact_store import LocalArtifactStore
        with patch.object(ds, "get_artifact_store", return_value=LocalArtifactStore(tmp_path)), \
             patch.object(ds, "resolve_host_robot_tests_dir", return_value=str(tmp_path)), \
             patch.object(ds, "normalize_docker_mount_source", side_effect=lambda p: p):
            with pytest.raises(RuntimeError, match="not a plain file") as err:
                ds.run_dryrun_in_container(client, run_id, "code")
        assert "Cilck" not in str(err.value)
        assert outside.read_text(encoding="utf-8") == _UNKNOWN_KW_XML
        assert (dryrun_dir / "dryrun.robot").read_text(encoding="utf-8") == "code"

    def test_missing_output_xml_raises_infra_failure(self, tmp_path):
        client, container = self._client()
        run_id = "33333333-3333-3333-3333-333333333333"
        # container.run does NOT create output.xml → infra failure
        from src.backend.core.artifact_store import LocalArtifactStore
        with patch.object(ds, "get_artifact_store", return_value=LocalArtifactStore(tmp_path)), \
             patch.object(ds, "resolve_host_robot_tests_dir", return_value=str(tmp_path)), \
             patch.object(ds, "normalize_docker_mount_source", side_effect=lambda p: p):
            with pytest.raises(RuntimeError, match="no output.xml"):
                ds.run_dryrun_in_container(client, run_id, "code")
        # container still cleaned up despite the raise
        container.remove.assert_called()


# ---------------------------------------------------------------------------
# validate_and_repair — orchestration, soft gate, graceful degrade, learning
# ---------------------------------------------------------------------------

class TestValidateAndRepair:
    def _settings(self, enabled=True, max_fixes=2):
        s = MagicMock()
        s.DRYRUN_ENABLED = enabled
        s.MAX_DRYRUN_FIXES = max_fixes
        s.DRYRUN_TIMEOUT = 120
        return s

    def test_disabled_skips_without_container(self):
        with patch.object(ds, "settings", self._settings(enabled=False)), \
             patch("src.backend.services.dryrun_service.runner_exec_client") as mock_rc:
            out = ds.validate_and_repair("rid", "*** Settings ***\n", "gemini", "m", None)
        assert out["dryrun_status"] == "skipped"
        assert out["code"] == "*** Settings ***\n"
        assert out["repair_usage"] == {}
        mock_rc.ensure_image.assert_not_called()  # §8.4 — no executor hop for a skip

    def test_assembled_checkpoint_pushed_at_gate_entry(self):
        """The 80% '✅ Test code assembled' checkpoint is pushed when the gate
        starts. The event-bus TaskCompletedEvent for the assembler is lost to a
        handler race (CrewAI bus runs sync handlers in a ThreadPoolExecutor),
        so the gate — which by definition runs after the crew returned — is the
        deterministic place to emit it."""
        from queue import Queue

        q = Queue()
        with patch.object(ds, "settings", self._settings()), \
             patch("src.backend.services.dryrun_service.runner_exec_client") as mock_rc:
            mock_rc.ensure_image.return_value = {"status": "ready"}
            mock_rc.dryrun.return_value = {"passed": True, "errors": "", "exit_code": 0}
            ds.validate_and_repair("rid", "code", "gemini", "m", q)

        first = q.get(timeout=1)
        assert first["progress"] == 80
        assert "Test code assembled" in first["message"]
        second = q.get(timeout=1)
        assert "Preparing verification environment" in second["message"]

    def test_assembled_checkpoint_pushed_even_when_gate_skipped(self):
        """DRYRUN_ENABLED=false still means the assembler finished — the 80%
        checkpoint must not depend on the gate actually running."""
        from queue import Queue, Empty

        q = Queue()
        with patch.object(ds, "settings", self._settings(enabled=False)), \
             patch("src.backend.services.dryrun_service.runner_exec_client"):
            out = ds.validate_and_repair("rid", "*** Settings ***\n", "gemini", "m", q)

        assert out["dryrun_status"] == "skipped"
        first = q.get(timeout=1)
        assert first["progress"] == 80
        assert "Test code assembled" in first["message"]
        with pytest.raises(Empty):
            q.get(timeout=0.1)

    @pytest.mark.parametrize("code", ["", "   \n\t  "])
    def test_empty_code_skips_without_container(self, code):
        with patch.object(ds, "settings", self._settings()), \
             patch("src.backend.services.dryrun_service.runner_exec_client") as mock_rc:
            out = ds.validate_and_repair("rid", code, "gemini", "m", None)
        assert out["dryrun_status"] == "skipped"
        mock_rc.ensure_image.assert_not_called()

    def test_docker_unavailable_degrades_to_unverified(self):
        # learn-6: ensure_image raises RunnerExecUnavailable → unverified, no raise.
        with patch.object(ds, "settings", self._settings()), \
             patch("src.backend.services.dryrun_service.runner_exec_client") as mock_rc:
            mock_rc.ensure_image.side_effect = ds.RunnerExecUnavailable("no executor")
            out = ds.validate_and_repair("rid", "*** Settings ***\nLibrary  Browser\n", "gemini", "m", None)
        assert out["dryrun_status"] == "unverified"
        assert out["code"] == "*** Settings ***\nLibrary  Browser\n"  # unchanged
        assert out["repair_usage"] == {}

    def test_passed_first_try_no_repair(self):
        with patch.object(ds, "settings", self._settings()), \
             patch("src.backend.services.dryrun_service.runner_exec_client") as mock_rc, \
             patch.object(ds, "repair_robot_code") as mock_repair:
            mock_rc.ensure_image.return_value = {"status": "ready"}
            mock_rc.dryrun.return_value = {"passed": True, "errors": "", "exit_code": 0}
            out = ds.validate_and_repair("rid", "code", "gemini", "m", None)
        assert out["dryrun_status"] == "passed"
        assert mock_rc.dryrun.call_count == 1
        mock_repair.assert_not_called()

    def test_repair_loop_bounded_by_max_fixes(self):
        # dryrun fails N+1 times → exactly N repair kickoffs → failed.
        with patch.object(ds, "settings", self._settings(max_fixes=2)), \
             patch("src.backend.services.dryrun_service.runner_exec_client") as mock_rc, \
             patch.object(ds, "repair_robot_code",
                          side_effect=lambda rid, code, errs, *a, **k: (MagicMock(), {"llm_calls": 1, "cost": 0.001}, {})) as mock_repair, \
             patch.object(ds, "extract_and_normalize_robot_code",
                          side_effect=lambda out, *_fields, _c=[0]: f"code-v{(_c.__setitem__(0, _c[0]+1) or _c[0])}"):
            mock_rc.ensure_image.return_value = {"status": "ready"}
            mock_rc.dryrun.return_value = {"passed": False, "errors": "bad kw", "exit_code": 1}
            out = ds.validate_and_repair("rid", "code-v0", "gemini", "m", None)
        assert out["dryrun_status"] == "failed"
        assert mock_rc.dryrun.call_count == 3        # MAX_DRYRUN_FIXES + 1
        assert mock_repair.call_count == 2     # exactly MAX_DRYRUN_FIXES
        assert out["dryrun_errors"] == "bad kw"
        # repair usage accumulated across both attempts
        assert out["repair_usage"]["llm_calls"] == 2
        assert abs(out["repair_usage"]["cost"] - 0.002) < 1e-9

    def test_repair_then_pass(self):
        # fail once, repair, then pass on the 2nd dryrun.
        results = [
            {"passed": False, "errors": "bad kw", "exit_code": 1},
            {"passed": True, "errors": "", "exit_code": 0},
        ]
        with patch.object(ds, "settings", self._settings(max_fixes=2)), \
             patch("src.backend.services.dryrun_service.runner_exec_client") as mock_rc, \
             patch.object(ds, "repair_robot_code",
                          return_value=(MagicMock(), {"llm_calls": 1, "cost": 0.001}, {})), \
             patch.object(ds, "extract_and_normalize_robot_code", return_value="fixed code"):
            mock_rc.ensure_image.return_value = {"status": "ready"}
            mock_rc.dryrun.side_effect = results
            out = ds.validate_and_repair("rid", "broken code", "gemini", "m", None)
        assert out["dryrun_status"] == "passed"
        assert out["code"] == "fixed code"
        assert mock_rc.dryrun.call_count == 2

    def test_no_progress_short_circuit(self):
        # §8.6: repair returns byte-identical code → loop breaks early.
        with patch.object(ds, "settings", self._settings(max_fixes=3)), \
             patch("src.backend.services.dryrun_service.runner_exec_client") as mock_rc, \
             patch.object(ds, "repair_robot_code",
                          return_value=(MagicMock(), {"llm_calls": 1, "cost": 0.001}, {})) as mock_repair, \
             patch.object(ds, "extract_and_normalize_robot_code", return_value="same code"):
            mock_rc.ensure_image.return_value = {"status": "ready"}
            mock_rc.dryrun.return_value = {"passed": False, "errors": "bad kw", "exit_code": 1}
            out = ds.validate_and_repair("rid", "same code", "gemini", "m", None)
        assert out["dryrun_status"] == "failed"
        # 1 dryrun, then repair produced identical code → break before re-dryrunning.
        assert mock_rc.dryrun.call_count == 1
        assert mock_repair.call_count == 1

    def test_repair_exception_is_isolated(self):
        # §8.3: a repair crash degrades to failed with the current code, never raises.
        with patch.object(ds, "settings", self._settings(max_fixes=2)), \
             patch("src.backend.services.dryrun_service.runner_exec_client") as mock_rc, \
             patch.object(ds, "repair_robot_code", side_effect=RuntimeError("LLM down")):
            mock_rc.ensure_image.return_value = {"status": "ready"}
            mock_rc.dryrun.return_value = {"passed": False, "errors": "bad kw", "exit_code": 1}
            out = ds.validate_and_repair("rid", "code", "gemini", "m", None)
        assert out["dryrun_status"] == "failed"
        assert out["code"] == "code"  # unchanged — repair never produced new code
        assert "message" not in out  # an unrecognised crash gets no provider sentence

    def test_rate_limited_repair_says_rate_limited(self):
        # A 429 in the repair call is the provider's, not the test's: the gate's
        # message carries the same sentence a 429 elsewhere in the run would get.
        import litellm
        from src.backend.core.provider_errors import friendly_setup_error
        err = litellm.RateLimitError(message='VertexAIException - {"error": {"code": 429}}',
                                     llm_provider="vertex_ai", model="gemini-3.8-flash")
        with patch.object(ds, "settings", self._settings(max_fixes=2)), \
             patch("src.backend.services.dryrun_service.runner_exec_client") as mock_rc, \
             patch.object(ds, "repair_robot_code", side_effect=err):
            mock_rc.ensure_image.return_value = {"status": "ready"}
            mock_rc.dryrun.return_value = {"passed": False, "errors": "bad kw", "exit_code": 1}
            out = ds.validate_and_repair("rid", "code", "vertex", "m", None)
        assert out["dryrun_status"] == "failed"
        assert out["code"] == "code"
        assert out["dryrun_errors"] == "bad kw"
        expected = friendly_setup_error(err, "vertex")
        assert expected and "429" in expected  # the rule matched: a real sentence, not None
        assert out["message"] == expected

    def test_a_repair_whose_answer_was_cut_is_no_refusal_of_the_provider(self):
        from src.backend.crew_ai.provider_retry import cut_answer_error
        with patch.object(ds, "settings", self._settings(max_fixes=2)), \
             patch("src.backend.services.dryrun_service.runner_exec_client") as mock_rc, \
             patch.object(ds, "repair_robot_code", side_effect=cut_answer_error("m")) as repair:
            mock_rc.ensure_image.return_value = {"status": "ready"}
            mock_rc.dryrun.return_value = {"passed": False, "errors": "bad kw", "exit_code": 1}
            out = ds.validate_and_repair("rid", "code", "vertex", "m", None)
        assert repair.call_count == 1
        assert (out["dryrun_status"], out["code"], out["dryrun_errors"]) == ("failed", "code", "bad kw")
        assert "message" not in out

    def test_dryrun_infra_error_midloop_degrades_to_unverified(self):
        with patch.object(ds, "settings", self._settings()), \
             patch("src.backend.services.dryrun_service.runner_exec_client") as mock_rc:
            mock_rc.ensure_image.return_value = {"status": "ready"}
            mock_rc.dryrun.side_effect = RuntimeError("no output.xml")
            out = ds.validate_and_repair("rid", "code", "gemini", "m", None)
        assert out["dryrun_status"] == "unverified"

    def test_learning_system_never_touched(self):
        # learn-5: the gate must never call into the learning system.
        with patch.object(ds, "settings", self._settings()), \
             patch("src.backend.services.dryrun_service.runner_exec_client") as mock_rc, \
             patch("src.backend.crew_ai.optimization.learning_registry.get_feedback_loop") as mock_fl:
            mock_rc.ensure_image.return_value = {"status": "ready"}
            mock_rc.dryrun.return_value = {"passed": True, "errors": "", "exit_code": 0}
            ds.validate_and_repair("rid", "code", "gemini", "m", None)
        mock_fl.assert_not_called()

    def test_progress_pushes_are_guarded_for_none_queue(self):
        # progress_queue=None must not raise (guarded direct put).
        with patch.object(ds, "settings", self._settings(max_fixes=1)), \
             patch("src.backend.services.dryrun_service.runner_exec_client") as mock_rc:
            mock_rc.ensure_image.return_value = {"status": "ready"}
            mock_rc.dryrun.return_value = {"passed": True, "errors": "", "exit_code": 0}
            out = ds.validate_and_repair("rid", "code", "gemini", "m", None)
        assert out["dryrun_status"] == "passed"

    def test_progress_pushed_onto_queue_when_provided(self):
        from queue import Queue
        q = Queue()
        with patch.object(ds, "settings", self._settings(max_fixes=1)), \
             patch("src.backend.services.dryrun_service.runner_exec_client") as mock_rc:
            mock_rc.ensure_image.return_value = {"status": "ready"}
            mock_rc.dryrun.return_value = {"passed": True, "errors": "", "exit_code": 0}
            ds.validate_and_repair("rid", "code", "gemini", "m", q)
        msgs = []
        while not q.empty():
            msgs.append(q.get_nowait())
        # at least the "Verifying generated test..." push (progress 88)
        assert any(m.get("progress") == 88 for m in msgs)


class TestWrittenOnceMore:
    """A test no repair could mend is written once more by the assembler, and by nothing else; no repair after it."""

    _FAIL = {"passed": False, "errors": "bad kw", "exit_code": 1}
    _PASS = {"passed": True, "errors": "", "exit_code": 0}
    # _CW_HEAD lacks this step; with _LINE it has it.
    _PLAN = ({"keyword": "Fill Text", "step_description": "Type the name", "value": "Ann", "locator": "id=name", "found": True},)
    _LINE = "    Fill Text    id=name    Ann\n"

    def _gate(self, dryruns, repair=None, again="new test", max_fixes=2, queue=None, code="v0", **kwargs):
        """Repair n gives `v<n>` unless `repair` says otherwise; `again` is what the new writing gives, or raises."""
        n = iter(range(1, 99))
        written = MagicMock(side_effect=[again])
        settings = MagicMock(DRYRUN_ENABLED=True, MAX_DRYRUN_FIXES=max_fixes, DRYRUN_TIMEOUT=120)
        with patch.object(ds, "settings", settings), \
             patch("src.backend.services.dryrun_service.runner_exec_client") as mock_rc, \
             patch.object(ds, "repair_robot_code",
                          side_effect=repair or (lambda *a, **k: (f"v{next(n)}", {"llm_calls": 1, "cost": 0.001}, {}))) as repaired, \
             patch.object(ds, "extract_and_normalize_robot_code", side_effect=lambda output, *_fields: output):
            mock_rc.ensure_image.return_value = {"status": "ready"}
            mock_rc.dryrun.side_effect = dryruns
            out = ds.validate_and_repair("rid", code, "vertex", "m", queue, write_again=written, **kwargs)
        assert mock_rc.dryrun.call_count == out["dryrun_attempts"]
        self.checked = [call.args[1] for call in mock_rc.dryrun.call_args_list]
        return out, written, repaired

    def test_both_repairs_failed_and_the_new_writing_passes(self):
        out, written, repaired = self._gate([self._FAIL] * 3 + [self._PASS])
        assert (out["dryrun_status"], out["code"]) == ("passed", "new test")
        assert self.checked == ["v0", "v1", "v2", "new test"]
        assert (written.call_count, repaired.call_count, out["dryrun_repairs"]) == (1, 2, 2)
        assert "dryrun_errors" not in out

    def test_no_repair_after_the_new_writing(self):
        out, written, repaired = self._gate([self._FAIL] * 3 + [{**self._FAIL, "errors": "another kw"}])
        assert (out["dryrun_status"], out["dryrun_errors"]) == ("failed", "another kw")
        assert (written.call_count, repaired.call_count) == (1, 2)
        assert "message" not in out

    @pytest.mark.parametrize("repair", [
        lambda *a, **k: ("v0", {}, {}), lambda *a, **k: ("  \n", {}, {}), RuntimeError("our bug")],
        ids=["changed nothing", "came back empty", "crashed"])
    def test_a_repair_that_stops_the_loop_leads_to_the_new_writing(self, repair):
        out, written, repaired = self._gate([self._FAIL, self._PASS], repair=repair)
        assert (out["dryrun_status"], out["code"]) == ("passed", "new test")
        assert (written.call_count, repaired.call_count) == (1, 1)

    def test_a_cut_repair_leads_to_the_new_writing(self):
        from src.backend.crew_ai.provider_retry import cut_answer_error
        out, written, _ = self._gate([self._FAIL, self._PASS], repair=cut_answer_error("m"))
        assert (out["dryrun_status"], written.call_count) == ("passed", 1)

    @staticmethod
    def _refusals():
        import litellm
        return [litellm.RateLimitError(message='VertexAIException - {"error": {"code": 429}}', llm_provider="vertex_ai", model="m"),
                litellm.ServiceUnavailableError(message="503", llm_provider="vertex_ai", model="m"),
                litellm.Timeout(message="timed out", llm_provider="vertex_ai", model="m"),
                RuntimeError("This API method requires billing to be enabled")]

    @pytest.mark.parametrize("which", range(4), ids=["429", "503", "timeout", "billing"])
    def test_a_refusal_is_said_and_asks_the_provider_nothing_more(self, which):
        from src.backend.core.provider_errors import friendly_provider_error, friendly_setup_error
        refusal = self._refusals()[which]
        sentence = friendly_setup_error(refusal, "vertex") or friendly_provider_error(refusal)
        assert sentence
        out, written, _ = self._gate([self._FAIL], repair=refusal)
        assert (out["dryrun_status"], out["message"], written.call_count) == ("failed", sentence, 0)
        out, written, _ = self._gate([self._FAIL] * 3, again=refusal)
        assert (out["dryrun_status"], out["message"], written.call_count) == ("failed", sentence, 1)

    @pytest.mark.parametrize("again", ["", " \n", RuntimeError("our bug"), ValueError("Assembler output contained no code")])
    def test_a_new_writing_without_a_test_is_no_test(self, again):
        """An empty file never reaches the runner: it writes no output.xml, which would read as `unverified`."""
        out, written, _ = self._gate([self._FAIL] * 3, again=again)
        assert (out["dryrun_status"], out["dryrun_errors"], written.call_count) == ("failed", "bad kw", 1)
        assert "message" not in out

    def test_a_cut_new_writing_gets_no_provider_sentence(self):
        from src.backend.crew_ai.provider_retry import cut_answer_error
        out, _, _ = self._gate([self._FAIL] * 3, again=cut_answer_error("m"))
        assert out["dryrun_status"] == "failed" and "message" not in out

    def test_a_new_writing_the_runner_cannot_check_is_handed_over_unverified(self):
        out, _, _ = self._gate([self._FAIL] * 3 + [RuntimeError("no output.xml")])
        assert (out["dryrun_status"], out["code"]) == ("unverified", "new test")

    @pytest.mark.parametrize("again", ["v0", "v1", "v2"])
    def test_a_new_writing_that_repeats_a_refused_test_is_not_checked_again(self, again):
        """A second check could only change the verdict by failing itself: `unverified` hands the refused test over."""
        out, written, _ = self._gate([self._FAIL] * 3 + [RuntimeError("no output.xml")], again=again)
        assert (out["dryrun_status"], out["dryrun_errors"], written.call_count) == ("failed", "bad kw", 1)
        out, _, _ = self._gate([self._OURS] * 3 + [RuntimeError("no output.xml")], again=again)
        assert (out["dryrun_status"], out["dryrun_attempts"]) == ("passed", 3)

    def test_a_repair_that_goes_back_to_a_refused_test_is_not_checked_again(self):
        repair = [("v1", {}, {}), ("v0", {}, {})]
        out, _, _ = self._gate([self._FAIL, self._FAIL, self._PASS], repair)
        assert (out["dryrun_status"], out["code"]) == ("passed", "new test")
        assert self.checked == ["v0", "v1", "new test"]

    @pytest.mark.parametrize("dryruns, status", [([_PASS], "passed"), ([_FAIL, _PASS], "passed"),
                                                 ([RuntimeError("no output.xml")], "unverified"),
                                                 ([_FAIL, RuntimeError("no output.xml")], "unverified")])
    def test_no_new_writing_when_a_test_can_be_handed_over(self, dryruns, status):
        out, written, _ = self._gate(dryruns)
        assert out["dryrun_status"] == status
        written.assert_not_called()

    def test_no_new_writing_when_an_earlier_test_passed(self):
        repair = [(_CW_HEAD + self._LINE + f"    Log    {n}\n", {}, {}) for n in range(2)]
        out, written, _ = self._gate([self._PASS, self._FAIL, self._FAIL], repair, code=_CW_HEAD, plan_steps=self._PLAN)
        assert (out["dryrun_status"], out["code"], out["dryrun_attempts"]) == ("passed", _CW_HEAD, 3)
        written.assert_not_called()

    def test_without_repairs_it_is_still_written_once_more(self):
        out, written, repaired = self._gate([self._FAIL, self._PASS], max_fixes=0)
        assert (out["dryrun_status"], written.call_count, repaired.call_count) == ("passed", 1, 0)

    def test_the_new_writing_goes_through_the_chain_the_waits_and_the_option_check(self):
        inserted = _cw_inserted(_CW_BASE)
        assert inserted != _CW_BASE
        with patch.object(ds, "warn_missing_option_locators") as warned:
            out, _, _ = self._gate([self._FAIL, self._PASS], again=_CW_BASE, max_fixes=0, change_waits=_CW_WAITS,
                                   option_cells=("css=li",))
        assert out["code"] == inserted == self.checked[-1]
        warned.assert_called_once_with(inserted, ("css=li",))

    def test_the_bar_holds_and_the_bench_counts_no_repair(self):
        from queue import Queue
        queue = Queue()
        self._gate([self._FAIL] * 4, queue=queue)
        events = [queue.get_nowait() for _ in range(queue.qsize())]
        bar = [e["progress"] for e in events if "progress" in e]
        assert bar == sorted(bar) and bar[-1] == 92
        new = [e["message"] for e in events].index("✍️ Writing the test again...")
        assert all("progress" not in e for e in events[new:])
        assert sum("🔧 Fixing test code..." in e["message"] for e in events) == 2

    def test_the_log_names_the_run_and_masks_the_errors(self, caplog):
        with caplog.at_level(logging.WARNING):
            self._gate([{**self._FAIL, "errors": "No keyword 'Fill Text id=pw password=hunter2' found"}, self._PASS], max_fixes=0)
        (line,) = [m for m in caplog.messages if "(signal: test-written-again)" in m]
        assert "run_id=rid" in line and "No keyword" in line and "hunter2" not in line

    # Robot itself passes (exit 0), only our own rule on <errors> objects.
    _OURS = {"passed": False, "errors": "Setting variable 'html > body' failed", "exit_code": 0}

    def test_our_own_objection_is_repaired_and_written_again_then_the_test_is_handed_over(self):
        out, written, repaired = self._gate([self._OURS] * 4)
        assert (out["dryrun_status"], out["code"]) == ("passed", "new test")
        assert (written.call_count, repaired.call_count) == (1, 2)
        assert repaired.call_args_list[0].args[2] == self._OURS["errors"]
        assert "message" not in out and "dryrun_errors" not in out

    @pytest.mark.parametrize("dryruns, delivered", [
        ([_OURS, _FAIL, _FAIL, _FAIL], "v0"), ([_FAIL, _OURS, _FAIL, _FAIL], "v1"), ([_FAIL, _FAIL, _FAIL, _OURS], "new test"),
        ([_OURS, _PASS], "v1"), ([_OURS, _OURS, _OURS, _PASS], "new test")])
    def test_the_best_test_is_handed_over_never_one_robot_fails(self, dryruns, delivered):
        out, _, _ = self._gate(dryruns)
        assert (out["dryrun_status"], out["code"]) == ("passed", delivered)

    def test_of_two_tests_we_object_to_the_one_that_lacks_less_of_the_plan_is_handed_over(self):
        whole = _CW_HEAD + self._LINE
        assert not ds.plan_misses(whole, self._PLAN) and ds.plan_misses(_CW_HEAD, self._PLAN)
        for first, again in ((whole, _CW_HEAD), (_CW_HEAD, whole)):
            out, _, _ = self._gate([self._OURS] * 2, code=first, again=again, max_fixes=0, plan_steps=self._PLAN)
            assert (out["dryrun_status"], out["code"]) == ("passed", whole)

    def test_a_test_without_an_objection_goes_before_one_with(self):
        repair = [(_CW_HEAD + self._LINE + f"    Log    {n}\n", {}, {}) for n in range(2)]
        out, written, _ = self._gate([self._PASS, self._OURS, self._OURS], repair, code=_CW_HEAD, plan_steps=self._PLAN)
        assert (out["dryrun_status"], out["code"], out["dryrun_attempts"]) == ("passed", _CW_HEAD, 3)
        written.assert_not_called()

    def test_a_refusal_or_a_dead_runner_does_not_cost_the_user_the_test_robot_passed(self):
        refusal, dead = self._refusals()[0], RuntimeError("no output.xml")
        for dryruns, kwargs, delivered, asked in (
                ([self._OURS], {"repair": refusal}, "v0", 0), ([self._OURS] * 3, {"again": refusal}, "v2", 1),
                ([self._OURS] * 3, {"again": ""}, "v2", 1), ([self._OURS, dead], {}, "v0", 0), ([self._OURS] * 3 + [dead], {}, "v2", 1)):
            out, written, _ = self._gate(dryruns, **kwargs)
            assert (out["dryrun_status"], out["code"], written.call_count) == ("passed", delivered, asked)
            assert "message" not in out

    def test_without_robots_own_word_the_test_is_withheld(self):
        silent = {"passed": False, "errors": "bad kw"}  # an answer without an exit code
        assert self._gate([silent] * 4)[0]["dryrun_status"] == "failed"

    def test_the_log_names_the_run_we_were_overruled_in_and_masks_the_errors(self, caplog):
        errors = "Error in file: 'Fill Text id=pw password=hunter2'"
        with caplog.at_level(logging.WARNING):
            self._gate([{**self._OURS, "errors": errors}] * 2, max_fixes=0)
            self._gate([self._FAIL] * 2, max_fixes=0)
        (line,) = [m for m in caplog.messages if "(signal: own-rule-overruled)" in m]
        assert "run_id=rid" in line and "Error in file" in line and "hunter2" not in line

    @pytest.mark.parametrize("dryruns", [[RuntimeError("no output.xml")], [_FAIL] * 3 + [RuntimeError("no output.xml")], None])
    def test_why_a_test_was_not_checked_is_said_in_our_log_only(self, caplog, dryruns):
        with caplog.at_level(logging.WARNING):
            if dryruns:
                out, _, _ = self._gate(dryruns)
            else:
                with patch("src.backend.services.dryrun_service.runner_exec_client") as mock_rc:
                    mock_rc.ensure_image.side_effect = ds.RunnerExecUnavailable("no output.xml")
                    out = ds.validate_and_repair("rid", "v0", "gemini", "m", None)
        assert out["dryrun_status"] == "unverified" and "message" not in out
        assert [m for m in caplog.messages if "run_id=rid" in m and "delivering unverified" in m and "no output.xml" in m]


class TestGateCounters:
    """The gate returns its own counters instead of leaving them to be scraped.

    Before this, the only record of a repair round was the SSE progress string
    "🔧 Fixing test code..." — bench/bench_lib.py counts occurrences of it to
    compute dryrun_repairs, which makes a quality gate depend on a UI message.
    """

    def _settings(self, enabled=True, max_fixes=2):
        s = MagicMock()
        s.DRYRUN_ENABLED = enabled
        s.MAX_DRYRUN_FIXES = max_fixes
        s.DRYRUN_TIMEOUT = 120
        return s

    def _repair(self, guardrails=None):
        """A repair_robot_code stand-in returning the full 3-tuple."""
        return lambda rid, code, errs, *a, **k: (
            MagicMock(), {"llm_calls": 1, "cost": 0.001},
            guardrails if guardrails is not None else {"repair_output": 1},
        )

    def test_skipped_reports_zero_attempts(self):
        with patch.object(ds, "settings", self._settings(enabled=False)), \
             patch("src.backend.services.dryrun_service.runner_exec_client"):
            out = ds.validate_and_repair("rid", "code", "gemini", "m", None)
        assert out["dryrun_status"] == "skipped"
        assert out["dryrun_attempts"] == 0
        assert out["dryrun_repairs"] == 0
        assert out["guardrail_attempts"] == {}

    def test_unverified_before_any_dryrun_reports_zero_attempts(self):
        with patch.object(ds, "settings", self._settings()), \
             patch("src.backend.services.dryrun_service.runner_exec_client") as mock_rc:
            mock_rc.ensure_image.side_effect = ds.RunnerExecUnavailable("no executor")
            out = ds.validate_and_repair("rid", "code", "gemini", "m", None)
        assert out["dryrun_status"] == "unverified"
        assert out["dryrun_attempts"] == 0
        assert out["dryrun_repairs"] == 0

    def test_passed_first_try_counts_one_attempt_no_repair(self):
        with patch.object(ds, "settings", self._settings()), \
             patch("src.backend.services.dryrun_service.runner_exec_client") as mock_rc:
            mock_rc.ensure_image.return_value = {"status": "ready"}
            mock_rc.dryrun.return_value = {"passed": True, "errors": "", "exit_code": 0}
            out = ds.validate_and_repair("rid", "code", "gemini", "m", None)
        assert out["dryrun_status"] == "passed"
        assert out["dryrun_attempts"] == 1
        assert out["dryrun_repairs"] == 0

    def test_failed_counts_every_attempt_and_repair(self):
        with patch.object(ds, "settings", self._settings(max_fixes=2)), \
             patch("src.backend.services.dryrun_service.runner_exec_client") as mock_rc, \
             patch.object(ds, "repair_robot_code", side_effect=self._repair()), \
             patch.object(ds, "extract_and_normalize_robot_code",
                          side_effect=lambda out, *_fields, _c=[0]: f"code-v{(_c.__setitem__(0, _c[0]+1) or _c[0])}"):
            mock_rc.ensure_image.return_value = {"status": "ready"}
            mock_rc.dryrun.return_value = {"passed": False, "errors": "bad kw", "exit_code": 1}
            out = ds.validate_and_repair("rid", "code-v0", "gemini", "m", None)
        assert out["dryrun_status"] == "failed"
        assert out["dryrun_attempts"] == 3   # MAX_DRYRUN_FIXES + 1
        assert out["dryrun_repairs"] == 2

    def test_attempt_that_raises_is_still_counted(self):
        """An attempt that times out was still attempted. Counting after the
        call would report 0 for a run that spawned a container and waited."""
        with patch.object(ds, "settings", self._settings()), \
             patch("src.backend.services.dryrun_service.runner_exec_client") as mock_rc:
            mock_rc.ensure_image.return_value = {"status": "ready"}
            mock_rc.dryrun.side_effect = RuntimeError("timed out")
            out = ds.validate_and_repair("rid", "code", "gemini", "m", None)
        assert out["dryrun_status"] == "unverified"
        assert out["dryrun_attempts"] == 1

    def test_repair_that_raises_is_still_counted(self):
        with patch.object(ds, "settings", self._settings(max_fixes=2)), \
             patch("src.backend.services.dryrun_service.runner_exec_client") as mock_rc, \
             patch.object(ds, "repair_robot_code", side_effect=RuntimeError("LLM down")):
            mock_rc.ensure_image.return_value = {"status": "ready"}
            mock_rc.dryrun.return_value = {"passed": False, "errors": "bad kw", "exit_code": 1}
            out = ds.validate_and_repair("rid", "code", "gemini", "m", None)
        assert out["dryrun_status"] == "failed"
        assert out["dryrun_repairs"] == 1

    def test_guardrail_attempts_come_back_from_the_repair_crew(self):
        """The repair mini-crew builds its own RobotTasks, so its guardrail
        counter is unreachable except through this return value."""
        with patch.object(ds, "settings", self._settings(max_fixes=2)), \
             patch("src.backend.services.dryrun_service.runner_exec_client") as mock_rc, \
             patch.object(ds, "repair_robot_code",
                          side_effect=self._repair(guardrails={"repair_output": 2})), \
             patch.object(ds, "extract_and_normalize_robot_code",
                          side_effect=lambda out, *_fields, _c=[0]: f"code-v{(_c.__setitem__(0, _c[0]+1) or _c[0])}"):
            mock_rc.ensure_image.return_value = {"status": "ready"}
            mock_rc.dryrun.return_value = {"passed": False, "errors": "bad kw", "exit_code": 1}
            out = ds.validate_and_repair("rid", "code-v0", "gemini", "m", None)
        # Two repair rounds, each reporting 2 → summed across rounds.
        assert out["guardrail_attempts"] == {"repair_output": 4}

    def test_repair_duration_present_only_when_a_repair_ran(self):
        """Angle D: workflow_service composes crew_stage_metrics['repair'] from
        repair_usage plus this duration."""
        with patch.object(ds, "settings", self._settings()), \
             patch("src.backend.services.dryrun_service.runner_exec_client") as mock_rc:
            mock_rc.ensure_image.return_value = {"status": "ready"}
            mock_rc.dryrun.return_value = {"passed": True, "errors": "", "exit_code": 0}
            passed = ds.validate_and_repair("rid", "code", "gemini", "m", None)
        assert passed["repair_duration_s"] == 0.0

        with patch.object(ds, "settings", self._settings(max_fixes=1)), \
             patch("src.backend.services.dryrun_service.runner_exec_client") as mock_rc, \
             patch.object(ds, "repair_robot_code", side_effect=self._repair()), \
             patch.object(ds, "extract_and_normalize_robot_code", return_value="fixed"):
            mock_rc.ensure_image.return_value = {"status": "ready"}
            mock_rc.dryrun.return_value = {"passed": False, "errors": "bad", "exit_code": 1}
            repaired = ds.validate_and_repair("rid", "code", "gemini", "m", None)
        assert repaired["repair_duration_s"] >= 0.0
        assert repaired["repair_usage"]["llm_calls"] == 1


# ---------------------------------------------------------------------------
# extract_and_normalize_robot_code — parity with the inlined pipeline
# ---------------------------------------------------------------------------

class TestExtractAndNormalize:
    def _task_output(self, *, pydantic=None, json_dict=None, raw=None):
        out = MagicMock()
        out.pydantic = MagicMock(code=pydantic) if pydantic is not None else None
        out.json_dict = json_dict
        out.raw = raw
        return out

    def test_pydantic_strategy(self):
        code = "*** Settings ***\nLibrary    Browser\n*** Test Cases ***\nT\n    Log    hi"
        assert "*** Settings ***" in ds.extract_and_normalize_robot_code(self._task_output(pydantic=code))

    def test_json_dict_strategy(self):
        code = "*** Settings ***\nLibrary    Browser\n*** Test Cases ***\nT\n    Log    hi"
        out = ds.extract_and_normalize_robot_code(self._task_output(json_dict={"code": code}))
        assert out.startswith("*** Settings ***")

    def test_raw_json_strategy(self):
        import json
        code = "*** Settings ***\nLibrary    Browser\n*** Test Cases ***\nT\n    Log    hi"
        out = ds.extract_and_normalize_robot_code(self._task_output(raw=json.dumps({"code": code})))
        assert out.startswith("*** Settings ***")

    def test_raw_legacy_strategy(self):
        code = "*** Settings ***\nLibrary    Browser\n*** Test Cases ***\nT\n    Log    hi"
        assert ds.extract_and_normalize_robot_code(self._task_output(raw=code)).startswith("*** Settings ***")

    def test_escaped_newlines_normalised(self):
        raw = "*** Settings ***\\nLibrary    Browser\\n\\n*** Test Cases ***\\nT\\n    Log  hi"
        out = ds.extract_and_normalize_robot_code(self._task_output(raw=raw))
        assert "\n" in out and "\\n" not in out

    def test_escaped_code_with_a_trailing_real_newline_is_normalised(self):
        """Edge whitespace is not structure: one escaped line plus a final real
        newline still has no executable test until the `\\n` are converted."""
        raw = "*** Settings ***\\nLibrary    Browser\\n*** Test Cases ***\\nT\\n    Log    hi\n"
        out = ds.extract_and_normalize_robot_code(self._task_output(raw=raw))
        assert "\\n" not in out and out.count("\n") >= 4

    def test_escaped_code_with_a_leading_real_newline_is_normalised(self):
        raw = "\n*** Settings ***\\nLibrary    Browser\\n*** Test Cases ***\\nT\\n    Log    hi"
        out = ds.extract_and_normalize_robot_code(self._task_output(raw=raw))
        assert "\\n" not in out and out.count("\n") >= 4

    def test_robot_newline_escape_in_a_multiline_code_is_kept(self):
        """a930d718: `SEPARATOR=\\n` in a normal multi-line test is a Robot escape;
        turning it into a real line break made `robot --dryrun` fail."""
        raw = ("*** Settings ***\nLibrary    Browser\n\n*** Test Cases ***\nT\n"
               "    ${t}=    Catenate    SEPARATOR=\\n    a    b\n"
               "    Log    ${t}")
        out = ds.extract_and_normalize_robot_code(self._task_output(raw=raw))
        assert "SEPARATOR=\\n    a    b" in out
        assert out.count("\n") == raw.count("\n")

    def test_robot_tab_escape_in_a_multiline_code_is_kept(self):
        raw = ("*** Settings ***\nLibrary    Browser\n\n*** Test Cases ***\nT\n"
               "    Log    a\\tb")
        out = ds.extract_and_normalize_robot_code(self._task_output(raw=raw))
        assert "a\\tb" in out and "\t" not in out
        assert out.count("\n") == raw.count("\n")

    def test_redundant_css_prefix_is_stripped_by_the_pipeline(self):
        """The strip is only worth anything if it is actually wired in here.

        `css=id=searchBox` is not valid CSS — Playwright rejects it with
        `Unexpected token "=" while parsing css selector` — and the dryrun gate
        cannot catch it, because dryrun checks keyword names and arity without
        resolving selectors. Without this test, deleting the
        strip_redundant_css_prefix call from the pipeline leaves the whole
        suite green.
        """
        raw = ("*** Settings ***\nLibrary    Browser\n\n*** Test Cases ***\nT\n"
               "    Click    css=id=searchBox\n"
               "    Fill Text    css=xpath=//input[@name='q']    shoes")
        out = ds.extract_and_normalize_robot_code(self._task_output(raw=raw))
        assert "css=id=searchBox" not in out
        assert "id=searchBox" in out
        assert "css=xpath=" not in out
        assert "xpath=//input[@name='q']" in out

    def test_genuine_css_selectors_survive_the_pipeline(self):
        """The strip must not touch real CSS: an attribute selector contains
        `=` but does not start with a strategy name followed by `=`."""
        raw = ("*** Settings ***\nLibrary    Browser\n\n*** Test Cases ***\nT\n"
               "    Click    css=#searchBox\n"
               "    Click    css=input[id=foo]\n"
               "    Click    css=[data-x=y]")
        out = ds.extract_and_normalize_robot_code(self._task_output(raw=raw))
        assert "css=#searchBox" in out
        assert "css=input[id=foo]" in out
        assert "css=[data-x=y]" in out

    _TYPED_READ = ("*** Settings ***\nLibrary    Browser\n\n*** Test Cases ***\nT\n"
                   "    Fill Text    id=pw    {value}\n"
                   "    ${{typed}}=    Get Attribute    id=pw    value\n"
                   "    Should Be Equal    ${{typed}}    x")

    def test_secret_placeholder_is_not_read_back_through_get_property(self):
        """#131: the typed-value rewrite runs before the secret rewrite, so it must refuse a `{{NAME}}` file."""
        raw = self._TYPED_READ.format(value="{{PW}}")
        out = ds.extract_and_normalize_robot_code(self._task_output(raw=raw))
        assert "Fill Secret    id=pw    %NLRF_SECRET_PW" in out
        assert "Get Property" not in out

    def test_literal_typed_value_is_still_read_through_get_property(self):
        raw = self._TYPED_READ.format(value="hunter2")
        out = ds.extract_and_normalize_robot_code(self._task_output(raw=raw))
        assert "Get Property" in out
        assert "Fill Secret" not in out

    def test_multiple_settings_blocks_uses_last(self):
        raw = ("*** Settings ***\nLibrary    OldLib\n\n"
               "*** Settings ***\nLibrary    Browser\n\n*** Test Cases ***\nT\n    Log    hi\n")
        out = ds.extract_and_normalize_robot_code(self._task_output(raw=raw))
        assert out.count("*** Settings ***") == 1
        assert "OldLib" not in out

    def test_prefix_stripped(self):
        raw = "Here is the code:\n\n*** Settings ***\nLibrary    Browser\n*** Test Cases ***\nT\n    Log    hi"
        out = ds.extract_and_normalize_robot_code(self._task_output(raw=raw))
        assert out.startswith("***")

    def test_trailing_json_artifact_stripped(self):
        raw = "*** Settings ***\nLibrary    Browser\n*** Test Cases ***\nT\n    Log    hi" + '"}'
        out = ds.extract_and_normalize_robot_code(self._task_output(raw=raw))
        assert not out.endswith('"}')

    def test_browser_timeout_injected(self):
        raw = "*** Settings ***\nLibrary    Browser\n*** Test Cases ***\nT\n    Log    hi"
        out = ds.extract_and_normalize_robot_code(self._task_output(raw=raw))
        assert "Library    Browser    timeout=30s" in out

    def test_browser_timeout_survives_a_repair_round_trip(self):
        """This function runs on BOTH the generation path and the dryrun repair
        path, so a repair pass must not strip or double the injected timeout."""
        raw = "*** Settings ***\nLibrary    Browser\n*** Test Cases ***\nT\n    Log    hi"
        first = ds.extract_and_normalize_robot_code(self._task_output(raw=raw))
        second = ds.extract_and_normalize_robot_code(self._task_output(raw=first))
        assert second == first
        assert second.count("timeout=") == 1

    def test_visibility_check_rewritten_by_the_pipeline(self):
        """The rewrite is only worth anything if it is actually wired in here.

        Without this test, deleting the rewrite call from the pipeline leaves
        the whole suite green. The bare `#heading` also proves the `css=`
        prefixing still applies to the rewritten line.
        """
        raw = ("*** Settings ***\nLibrary    Browser\n\n*** Test Cases ***\nT\n"
               "    Click    #login\n"
               "    Get Element States    #heading    contains    visible")
        out = ds.extract_and_normalize_robot_code(self._task_output(raw=raw))
        assert "    Wait For Elements State    css=#heading    visible" in out
        assert "Get Element States" not in out

    def test_visibility_check_rewrite_survives_a_repair_round_trip(self):
        """This function runs on BOTH the generation path and the dryrun repair
        path; a repair pass re-running cleanup on its own output must leave
        the rewritten line exactly as it was."""
        raw = ("*** Settings ***\nLibrary    Browser\n\n*** Test Cases ***\nT\n"
               "    Get Element States    ${h}    not contains    visible")
        first = ds.extract_and_normalize_robot_code(self._task_output(raw=raw))
        second = ds.extract_and_normalize_robot_code(self._task_output(raw=first))
        assert "    Wait For Elements State    ${h}    hidden" in first
        assert second == first

    def test_visibility_check_on_the_last_line_survives_a_leaked_json_brace(self):
        """The model sometimes leaks `"}` after the code; the pipeline strips it.
        The rewrite must see the stripped line, or the last-line check — where
        a "verify X is visible" step usually sits — ships unchanged."""
        raw = ("*** Settings ***\nLibrary    Browser\n\n*** Test Cases ***\nT\n"
               "    Click    id=go\n"
               '    Get Element States    ${h}    contains    visible"}')
        out = ds.extract_and_normalize_robot_code(self._task_output(raw=raw))
        assert out.endswith("\n    Wait For Elements State    ${h}    visible")

    # The q08 file as the assembler writes it (bench run 0ee28976-9924-4385-90ae-6a7259235cb2),
    # with the read locator left BARE so the pipeline's css= prefixing runs first.
    _Q08_RAW = ("*** Settings ***\nLibrary    Browser\nLibrary    BuiltIn\nLibrary    Collections\n\n"
                "*** Variables ***\n${browser}    chromium\n${headless}    True\n"
                "${url}    https://the-internet.herokuapp.com/dropdown\n"
                "${dropdown_locator}    id=dropdown\n\n"
                "*** Test Cases ***\nGenerated Test\n"
                "    [Documentation]    Auto-generated test case\n"
                "    New Browser    ${browser}    headless=${headless}\n"
                "    New Context    viewport={'width': 1920, 'height': 1080}\n"
                "    New Page    ${url}\n"
                "    Select Options By    ${dropdown_locator}    label    Option 2\n"
                "    ${selected_option}=    Get Text    #dropdown\n"
                "    Should Contain    ${selected_option}    Option 2\n"
                "    Close Browser")

    def test_select_text_read_rewritten_by_the_pipeline(self):
        """The rewrite is only worth anything if it is actually wired in here.

        Without this test, deleting the rewrite call from the pipeline leaves the
        whole suite green. The bare `#dropdown` also proves the rewrite sees the
        line AFTER normalize_robot_code made it `css=#dropdown`, which is what lets
        it match the select's `id=dropdown`.
        """
        out = ds.extract_and_normalize_robot_code(self._task_output(raw=self._Q08_RAW))
        assert "    ${selected_option}=    Get Selected Options    css=#dropdown    label\n" in out
        assert "Get Text" not in out

    def test_select_text_read_rewrite_survives_a_repair_round_trip(self):
        first = ds.extract_and_normalize_robot_code(self._task_output(raw=self._Q08_RAW))
        second = ds.extract_and_normalize_robot_code(self._task_output(raw=first))
        assert "Get Selected Options" in first
        assert second == first

    def test_select_text_read_on_the_last_line_survives_a_leaked_json_brace(self):
        raw = (self._Q08_RAW.replace(
            "    ${selected_option}=    Get Text    #dropdown\n    Should Contain    ${selected_option}    Option 2\n"
            "    Close Browser", "    Get Text    #dropdown    contains    Option 2") + '"}')
        out = ds.extract_and_normalize_robot_code(self._task_output(raw=raw))
        assert out.endswith("\n    Get Selected Options    css=#dropdown    label    contains    Option 2")

    def test_typed_value_read_rewritten_by_the_pipeline(self):
        """Bench run 8adaa3c8-ab51-4f78-8f69-38f161ba8360's shape: typed, then the
        value ATTRIBUTE read back ('' — the run failed). Wired in, and stable
        across a repair round."""
        raw = ("*** Settings ***\nLibrary    Browser\n\n*** Variables ***\n"
               "${customer_city_locator}    id=customer.address.city\n\n"
               "*** Test Cases ***\nT\n"
               "    Fill Text    ${customer_city_locator}    NewYork\n"
               "    ${city_value}=    Get Attribute    ${customer_city_locator}    value\n"
               "    Should Be True    '${city_value}' == 'NewYork'")
        first = ds.extract_and_normalize_robot_code(self._task_output(raw=raw))
        second = ds.extract_and_normalize_robot_code(self._task_output(raw=first))
        assert "    ${city_value}=    Get Property    ${customer_city_locator}    value\n" in first
        assert second == first

    def test_text_check_rewritten_by_the_pipeline_after_the_select_rewrite(self):
        """An AssemblyOutput holding q08's select check AND a plain text check: the select read becomes
        Get Selected Options and its Should Contain stays (a list, not text); the text check becomes a
        whole-word, any-letter-case Should Match Regexp. Wired in, and stable across a repair round."""
        code = self._Q08_RAW.replace(
            "    New Page    ${url}\n",
            "    New Page    ${url}\n"
            "    ${heading}=    Get Text    css=h3\n"
            "    Should Contain    ${heading}    Dropdown List    ignore_case=True\n",
        ).replace("    Should Contain    ${selected_option}    Option 2\n",
                  "    Should Contain    ${selected_option}    Option 2    ignore_case=True\n")
        first = ds.extract_and_normalize_robot_code(self._task_output(pydantic=code))
        second = ds.extract_and_normalize_robot_code(self._task_output(pydantic=first))
        assert "    ${selected_option}=    Get Selected Options    css=#dropdown    label\n" in first
        assert "    Should Contain    ${selected_option}    Option 2    ignore_case=True\n" in first
        assert ("    Should Match Regexp    ${heading}    (?i)(?<![0-9a-z_])Dropdown[^\\\\S\\\\r\\\\n]+List(?![0-9a-z_])    "
                "msg='${heading}' does not contain 'Dropdown List' (whole words, any letter case)    "
                "values=False\n") in first
        assert "Should Contain    ${heading}" not in first
        assert second == first

    def test_a_select_check_in_another_spelling_stays_for_the_pass_checker(self):
        """q08 with the select as `css=select#dropdown` and its read as `id=dropdown`: the select rewrite does
        not see one element, and the text-check rewrite must leave the cannot-fail check as the Should Contain
        the History drawer's checker reads. Wired in: the check line stays and the suggestion is still made."""
        from src.backend.core.pass_quality import pass_suggestions
        code = ("*** Settings ***\nLibrary    Browser    timeout=30s\n\n"
                "*** Variables ***\n${dropdown_trigger}    css=select#dropdown\n"
                "${dropdown_verification}    id=dropdown\n\n"
                "*** Test Cases ***\nGenerated Test\n"
                "    New Browser    chromium    headless=True\n"
                "    New Page    https://the-internet.herokuapp.com/dropdown\n"
                "    Select Options By    ${dropdown_trigger}    label    Option 2\n"
                "    ${selected_option}=    Get Text    ${dropdown_verification}\n"
                "    Should Contain    ${selected_option}    Option 2    ignore_case=True\n"
                "    Close Browser\n")
        query = ("Go to https://the-internet.herokuapp.com/dropdown, select Option 2 from the dropdown, "
                 "and verify Option 2 is selected")
        out = ds.extract_and_normalize_robot_code(self._task_output(pydantic=code))
        assert "    Should Contain    ${selected_option}    Option 2    ignore_case=True\n" in out
        assert "Should Match Regexp" not in out
        assert pass_suggestions(out, query) == [
            "The check reads the whole dropdown's text, which lists every option. "
            "Consider checking the selected option instead."]

    # The read rewrites and the text-check rewrite are optional and skip-only: one that raises must cost only its
    # own rewrite, never the paid-for generation. The rest of cleanup (the other rewrites, the Browser timeout) still runs.
    _N1_RAW = ("*** Settings ***\nLibrary    Browser\n\n*** Variables ***\n"
               "${customer_city_locator}    id=customer.address.city\n\n"
               "*** Test Cases ***\nT\n"
               "    Fill Text    ${customer_city_locator}    NewYork\n"
               "    ${city_value}=    Get Attribute    ${customer_city_locator}    value\n"
               "    Should Be True    '${city_value}' == 'NewYork'")

    @pytest.mark.parametrize("failing, raw, still_rewritten", [
        ("rewrite_select_text_reads", _N1_RAW,
         "    ${city_value}=    Get Property    ${customer_city_locator}    value\n"),
        ("rewrite_typed_value_reads", _Q08_RAW,
         "    ${selected_option}=    Get Selected Options    css=#dropdown    label\n"),
        ("rewrite_text_checks_whole_word", _Q08_RAW,
         "    ${selected_option}=    Get Selected Options    css=#dropdown    label\n"),
        ("rewrite_empty_loop_checks", _Q08_RAW,
         "    ${selected_option}=    Get Selected Options    css=#dropdown    label\n"),
        ("rewrite_should_be_true_messages", _Q08_RAW,
         "    ${selected_option}=    Get Selected Options    css=#dropdown    label\n"),
        ("rewrite_row_click_loops", _Q08_RAW,
         "    ${selected_option}=    Get Selected Options    css=#dropdown    label\n"),
        ("rewrite_keyword_names", _Q08_RAW,
         "    ${selected_option}=    Get Selected Options    css=#dropdown    label\n"),
        ("rewrite_check_expressions", _Q08_RAW,
         "    ${selected_option}=    Get Selected Options    css=#dropdown    label\n"),
        ("rewrite_opening", _Q08_RAW,
         "    ${selected_option}=    Get Selected Options    css=#dropdown    label\n"),
        ("rewrite_secret_fills", _Q08_RAW,
         "    ${selected_option}=    Get Selected Options    css=#dropdown    label\n"),
        ("add_value_waits", _Q08_RAW,
         "    ${selected_option}=    Get Selected Options    css=#dropdown    label\n"),
        ("read_short_numbers", _Q08_RAW,
         "    ${selected_option}=    Get Selected Options    css=#dropdown    label\n"),
        ("make_upload_file", _Q08_RAW,
         "    ${selected_option}=    Get Selected Options    css=#dropdown    label\n"),
        ("rewrite_dialog_lines", _Q08_RAW,
         "    ${selected_option}=    Get Selected Options    css=#dropdown    label\n"),
        ("check_unread_texts", _Q08_RAW,
         "    ${selected_option}=    Get Selected Options    css=#dropdown    label\n"),
        ("drop_one_element_reads", _Q08_RAW,
         "    ${selected_option}=    Get Selected Options    css=#dropdown    label\n"),
    ], ids=["select read rewrite raises", "typed value rewrite raises", "text check rewrite raises",
            "empty loop rewrite raises", "should-be-true message rewrite raises", "row click rewrite raises",
            "keyword name rewrite raises", "check expression rewrite raises", "opening rewrite raises", "secret fill rewrite raises",
            "value wait raises", "short number reader raises", "upload file raises", "dialog line rewrite raises",
            "unread text check raises", "one-element read rewrite raises"])
    def test_a_read_rewrite_that_raises_leaves_the_code_to_the_rest_of_cleanup(
            self, caplog, failing, raw, still_rewritten):
        with (patch.object(ds, failing, side_effect=RuntimeError("unexpected")),
              caplog.at_level(logging.WARNING, logger="src.backend.services.dryrun_service")):
            out = ds.extract_and_normalize_robot_code(self._task_output(raw=raw))
        assert "Library    Browser    timeout=30s" in out
        assert still_rewritten in out
        warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert [r.getMessage() for r in warnings] == [
            f"{failing} failed; code left unchanged by it (non-blocking)"]
        assert warnings[0].exc_info is not None

    def test_a_row_loop_gets_the_empty_guard_on_every_round(self):
        guard = ("    Should Not Be Empty    ${elements}    "
                 "msg=No matching element was found, so nothing was checked\n")
        out = ds.extract_and_normalize_robot_code(self._task_output(pydantic=Q06_CODE))
        assert out.count(guard) == 1
        assert "    @{elements}=    Get Elements    ${table_rows_locator}\n" + guard in out
        assert "Library    Browser    timeout=30s" in out
        # a repair round passes the same cleanup again and must change nothing
        assert ds.extract_and_normalize_robot_code(self._task_output(pydantic=out)) == out

    _SECRET_RAW = ("*** Settings ***\nLibrary    Browser\n\n*** Test Cases ***\nT\n"
                   "    Fill Text    id=user-name    standard_user\n"
                   "    Fill Text    id=password    {{SAUCE_PASSWORD}}")

    def test_a_typed_placeholder_becomes_a_secret_fill_on_every_round(self):
        out = ds.extract_and_normalize_robot_code(self._task_output(raw=self._SECRET_RAW))
        assert "    Fill Secret    id=password    %NLRF_SECRET_SAUCE_PASSWORD" in out
        assert "{{" not in out
        assert "    Fill Text    id=user-name    standard_user\n" in out
        assert ds.extract_and_normalize_robot_code(self._task_output(pydantic=out)) == out

    def test_a_failed_should_be_true_check_shows_the_value_it_checked_on_every_round(self):
        raw = ("*** Settings ***\nLibrary    Browser\n\n*** Test Cases ***\nT\n"
               "    ${delivery_text}=    Get Text    id=delivery\n"
               "    Should Be True    'undefined' not in $delivery_text")
        out = ds.extract_and_normalize_robot_code(self._task_output(raw=raw))
        assert ("    Should Be True    'undefined' not in $delivery_text    "
                "msg=''undefined' not in $delivery_text' should be true. delivery_text: ${delivery_text}") in out
        assert ds.extract_and_normalize_robot_code(self._task_output(pydantic=out)) == out

    def test_a_row_click_loop_fails_when_no_row_was_clicked_on_every_round(self):
        raw = ("*** Settings ***\nLibrary    Browser\n\n*** Test Cases ***\nT\n"
               "    New Page    https://example.com/\n"
               "    @{rows}=    Get Elements    css=tbody tr\n"
               "    FOR    ${row}    IN    @{rows}\n"
               "        ${text}=    Get Text    ${row}\n"
               '        IF    "1000000001" in $text\n'
               "            Click    ${row} >> css=a[href*='edit']\n"
               "            BREAK\n"
               "        END\n"
               "    END\n"
               "    Close Browser")
        out = ds.extract_and_normalize_robot_code(self._task_output(raw=raw))
        assert ("    ${nlrf_row_clicked}=    Set Variable    ${False}\n"
                "    FOR    ${row}    IN    @{rows}\n") in out
        assert ("            Click    ${row} >> css=a[href*='edit']\n"
                "            ${nlrf_row_clicked}=    Set Variable    ${True}\n"
                "            BREAK\n") in out
        # one message only: the Should Be True message rewrite leaves a line that already has one
        assert ("    END\n    END\n"
                "    Should Be True    $nlrf_row_clicked    msg=No row matched, so the requested click never ran\n"
                "    Close Browser") in out
        assert "Library    Browser    timeout=30s" in out
        # a repair round passes the same cleanup again and must change nothing
        assert ds.extract_and_normalize_robot_code(self._task_output(pydantic=out)) == out

    def test_a_message_the_plan_checks_without_words_must_not_be_empty_on_every_round(self):
        raw = ("*** Settings ***\nLibrary    Browser\n\n*** Test Cases ***\nT\n    New Page    https://example.com\n"
               "    Click    id=go\n    ${message}=    Get Text    id=flash\n    Click    id=out")
        plan = ({"keyword": "Get Text", "step_description": "Check the success message", "found": True, "locator": "id=flash"},)
        out = ds.extract_and_normalize_robot_code(self._task_output(raw=raw), (), plan)
        assert "    Get Text    id=flash    !=    ${EMPTY}\n    ${message}=    Get Text    id=flash\n    Should Not Be Empty    ${message}" in out
        assert ds.extract_and_normalize_robot_code(self._task_output(pydantic=out), (), plan) == out
        assert "Should Not Be Empty" not in ds.extract_and_normalize_robot_code(self._task_output(raw=raw))

    def test_a_read_of_one_result_becomes_a_wait_for_the_loop_on_every_round(self):
        """Run 45f42d29-dc57-4531-9da5-f7d085653dc0 (28 Dec 2026): red with a strict mode violation on 4 results."""
        loop = ("    ${found}=    Set Variable    ${False}\n    FOR    ${element}    IN    @{elements}\n"
                "        ${text}=    Get Text    ${element}\n        Continue For Loop If    len($text.strip()) == 0\n"
                "        ${status}=    Run Keyword And Return Status    Should Contain    ${text}    Combination Pliers    ignore_case=True\n"
                "        IF    ${status}\n            ${found}=    Set Variable    ${True}\n            BREAK\n        END\n    END\n"
                "    Should Be True    ${found}")
        raw = ("*** Settings ***\nLibrary    Browser\n\n*** Variables ***\n${names}    .name\n\n*** Test Cases ***\nT\n"
               "    New Page    https://example.com\n    Click    id=go\n"
               '    Get Text    ${names}    validate    "Combination Pliers" in value\n    @{elements}=    Get Elements    ${names}\n') + loop
        plan = ({"keyword": "Get Text", "step_description": "Check that Combination Pliers is in the results", "found": True,
                 "value": "Combination Pliers", "element_type": "collection", "locator": ".name"},)
        out = ds.extract_and_normalize_robot_code(self._task_output(raw=raw), (), plan)
        wait = ("    Run Keyword And Ignore Error    Wait Until Keyword Succeeds    30s    250ms    Get Element Count    "
                '${names} >> css=:scope:has-text("Combination Pliers")    >    0\n')
        assert out.endswith("    Click    id=go\n" + wait + "    @{elements}=    Get Elements    ${names}\n" + loop)
        assert ds.plan_misses(out, plan) == []
        assert ds.extract_and_normalize_robot_code(self._task_output(pydantic=out), (), plan) == out
        handed = ds.remove_row_click_guard(out)  # what the repair model gets; its answer has the wait again
        assert wait not in handed and "validate" not in handed
        assert ds.extract_and_normalize_robot_code(self._task_output(pydantic=handed), (), plan) == out

    def test_the_secret_rewrite_runs_last_in_the_chain(self):
        calls = []

        def spy(name):
            return lambda code, *plan: calls.append(name) or code

        names = ("rewrite_keyword_names", "make_upload_file", "rewrite_select_text_reads", "rewrite_typed_value_reads", "rewrite_text_checks_whole_word",
                 "read_loop_texts", "rewrite_check_expressions", "read_short_numbers", "rewrite_empty_loop_checks", "drop_one_element_reads",
                 "rewrite_should_be_true_messages", "rewrite_row_click_loops", "rewrite_opening", "rewrite_dialog_lines", "check_unread_texts",
                 "add_value_waits", "rewrite_secret_fills")
        with patch.multiple(ds, **{n: spy(n) for n in names}):
            ds.extract_and_normalize_robot_code(self._task_output(raw=self._SECRET_RAW))
        assert calls == list(names)

    def test_a_closing_markdown_fence_and_the_words_after_it_are_cut(self):
        code = "*** Settings ***\nLibrary    Browser    timeout=30s\n*** Test Cases ***\nT\n    Log    hi"
        out = ds.extract_and_normalize_robot_code(self._task_output(raw="```robot\n" + code + "\n```\nThis test logs."))
        assert out == code

    @pytest.mark.parametrize("between, as_json", [
        ("```\nThen the check:\n```robot\n", False),
        ("```\n", False),
        ("```\nThe check:\n", False),
        ("```\nThen the check:\n```robot\n", True),
    ], ids=["a second block", "a stray fence", "a block closed early", "a second block inside the JSON"])
    def test_a_check_after_a_fence_is_never_cut(self, between, as_json):
        code = ("*** Settings ***\nLibrary    Browser\n*** Test Cases ***\nT\n    New Page    https://x.test\n"
                "    ${x}=    Get Text    id=a\n" + between + "    Should Contain    ${x}    Saved\n```\n")
        out = ds.extract_and_normalize_robot_code(self._task_output(raw=json.dumps({"code": code}) if as_json else code))
        assert "    ${x}=    Get Text    id=a\n```" in out  # the fence stays too, so the file fails and is repaired
        assert "    Should Contain    ${x}    Saved" in out

    @pytest.mark.parametrize("after", [
        "Then add this line:\nShould Contain    ${x}    Saved",
        "Then add:\n- Should Contain    ${x}    Saved",
        "Then add `Should Contain    ${x}    Saved` to it.",
        "~~~\nShould Contain    ${x}    Saved\n~~~",
        "| Should Contain | ${x} | Saved |",
    ], ids=["at column 0", "a list item", "inside a sentence", "another fence", "pipes"])
    def test_a_check_after_a_fence_that_is_not_indented_is_never_cut(self, after):
        code = ("*** Settings ***\nLibrary    Browser\n*** Test Cases ***\nT\n    New Page    https://x.test\n"
                "    ${x}=    Get Text    id=a\n```\n" + after)
        out = ds.extract_and_normalize_robot_code(self._task_output(raw=code))
        assert "\n```\n" in out and "Saved" in out

    def test_a_second_section_after_a_fence_is_never_cut(self):
        raw = "*** Settings ***\nLibrary    Browser\n```\n```robot\n*** Test Cases ***\nT\n    Log    hi\n```"
        assert "    Log    hi" in ds.extract_and_normalize_robot_code(self._task_output(raw=raw))

    @pytest.mark.parametrize("after", ["```", "```  \nHope this helps.\n\nIt logs.", "``` That is the test.\n", '```"}',
                                       "```\n- It opens the page.\n- It logs hi."])
    def test_a_fence_with_only_words_after_it_is_cut(self, after):
        code = "*** Settings ***\nLibrary    Browser    timeout=30s\n*** Test Cases ***\nT\n    Log    hi"
        assert ds.extract_and_normalize_robot_code(self._task_output(raw=code + "\n" + after)) == code

    def test_an_answer_without_a_section_is_not_emptied_by_the_fence_cut(self):
        assert ds.extract_and_normalize_robot_code(self._task_output(raw="```robot\nLog    hi\n```")).startswith("```")

    def test_a_selenium_suite_becomes_a_browser_suite_on_every_round(self):
        raw = ("*** Settings ***\nLibrary    SeleniumLibrary\n*** Test Cases ***\nT\n"
               "    Open Browser    https://x.test    chrome\n    Click Element    id=go")
        out = ds.extract_and_normalize_robot_code(self._task_output(raw=raw))
        assert out == ("*** Settings ***\nLibrary    Browser    timeout=30s\n*** Test Cases ***\nT\n"
                       "    New Browser    chromium    headless=True\n"
                       "    New Context    viewport={'width': 1920, 'height': 1080}\n"
                       "    New Page    https://x.test\n    Click    id=go")
        assert ds.extract_and_normalize_robot_code(self._task_output(pydantic=out)) == out


# ---------------------------------------------------------------------------
# F1 change-wait — the two never-failing lines on every repair round, and
# surviving the shared cleanup pipeline
# ---------------------------------------------------------------------------

_CW_HEAD = (
    "*** Settings ***\n"
    "Library    Browser    timeout=30s\n"
    "Library    BuiltIn\n"
    "\n"
    "*** Variables ***\n"
    "${url}    https://example.com\n"
    "${btn_locator}    id=go\n"
    "${total_locator}    css=#total\n"
    "${banner}    id=banner\n"
    "\n"
    "*** Test Cases ***\n"
    "Generated Test\n"
    "    New Browser    chromium    headless=True\n"
    "    New Context    viewport={'width': 1920, 'height': 1080}\n"
    "    New Page    ${url}\n"
    "    Click    ${btn_locator}\n"
    "    ${total}=    Get Text    ${total_locator}\n"
)
_CW_BASE = _CW_HEAD + "    Log    ${total}\n    Close Browser\n"
_CW_WAITS = ({"read_locator": "css=#total", "action_locator": "id=go"},)
_CW_BEFORE = ("    ${total_locator_before}=    Run Keyword And Ignore Error    "
              "Get Text    ${total_locator}")
_CW_WAIT = ("    Run Keyword And Ignore Error    Wait Until Keyword Succeeds    30s    250ms"
            "    Get Text    ${total_locator}    !=    ${total_locator_before}[1]")


def _cw_inserted(code: str) -> str:
    from src.backend.crew_ai.robot_code_normalizer import insert_change_waits
    return insert_change_waits(code, _CW_WAITS)


class TestChangeWaitsOnRepair:
    """validate_and_repair puts the pair into every repaired test it re-checks and returns."""

    def _settings(self, max_fixes=2):
        s = MagicMock()
        s.DRYRUN_ENABLED = True
        s.MAX_DRYRUN_FIXES = max_fixes
        s.DRYRUN_TIMEOUT = 120
        return s

    def _gate(self, robot_code, repaired, **kwargs):
        """One failed dryrun, one repair that extracts to `repaired`, then a pass."""
        with patch.object(ds, "settings", self._settings()), \
             patch("src.backend.services.dryrun_service.runner_exec_client") as mock_rc, \
             patch.object(ds, "repair_robot_code",
                          return_value=(MagicMock(), {"llm_calls": 1, "cost": 0.001}, {})), \
             patch.object(ds, "extract_and_normalize_robot_code", return_value=repaired):
            mock_rc.ensure_image.return_value = {"status": "ready"}
            mock_rc.dryrun.side_effect = [
                {"passed": False, "errors": "bad kw", "exit_code": 1},
                {"passed": True, "errors": "", "exit_code": 0},
            ]
            out = ds.validate_and_repair("rid", robot_code, "gemini", "m", None, **kwargs)
        return out, mock_rc

    def test_a_repair_without_the_pair_gets_it_before_the_gate_re_checks_it(self):
        inserted = _cw_inserted(_CW_BASE)
        assert inserted != _CW_BASE  # control: the pair really is placed in this file
        out, mock_rc = self._gate(inserted.replace("Click", "Cilck"), _CW_BASE,
                                  change_waits=_CW_WAITS)
        assert out["dryrun_status"] == "passed"
        assert out["code"] == inserted
        assert out["code"].count(_CW_BEFORE) == 1
        assert out["code"].count(_CW_WAIT) == 1
        # the dryrun re-ran on the text WITH the pair, not on the bare repair
        assert mock_rc.dryrun.call_args_list[1].args[1] == inserted

    def test_a_repair_that_already_holds_the_pair_still_has_it_exactly_once(self):
        inserted = _cw_inserted(_CW_BASE)
        out, mock_rc = self._gate(inserted.replace("Click", "Cilck"), inserted,
                                  change_waits=_CW_WAITS)
        assert out["code"] == inserted
        assert out["code"].count(_CW_BEFORE) == 1
        assert out["code"].count(_CW_WAIT) == 1
        assert mock_rc.dryrun.call_args_list[1].args[1] == inserted

    def test_no_change_waits_leaves_the_repaired_code_exactly_as_extracted(self):
        for kwargs in ({}, {"change_waits": None}, {"change_waits": ()}):
            out, mock_rc = self._gate(_CW_BASE.replace("Click", "Cilck"), _CW_BASE, **kwargs)
            assert out["code"] == _CW_BASE, kwargs
            assert mock_rc.dryrun.call_args_list[1].args[1] == _CW_BASE, kwargs

    def test_a_repair_that_only_lacks_the_pair_is_no_progress(self):
        """The no-change check compares what the gate would re-check, so a repair
        that differs from the current code only by the missing pair stops the loop
        instead of burning a container run on identical text."""
        inserted = _cw_inserted(_CW_BASE)
        with patch.object(ds, "settings", self._settings(max_fixes=3)), \
             patch("src.backend.services.dryrun_service.runner_exec_client") as mock_rc, \
             patch.object(ds, "repair_robot_code",
                          return_value=(MagicMock(), {"llm_calls": 1, "cost": 0.001}, {})), \
             patch.object(ds, "extract_and_normalize_robot_code", return_value=_CW_BASE):
            mock_rc.ensure_image.return_value = {"status": "ready"}
            mock_rc.dryrun.return_value = {"passed": False, "errors": "bad kw", "exit_code": 1}
            out = ds.validate_and_repair("rid", inserted, "gemini", "m", None,
                                         change_waits=_CW_WAITS)
        assert out["dryrun_status"] == "failed"
        assert mock_rc.dryrun.call_count == 1
        assert out["code"] == inserted


class TestRecordedChoiceSelectAllSurvivesTheChain:
    """A typed recorded dropdown choice: the select-all key line survives the shared cleanup and the change-wait
    insert unchanged and in place, and the insert decides exactly what it decided without that line."""

    _HEAD = (
        "*** Settings ***\nLibrary    Browser\n\n"
        "*** Variables ***\n"
        "${ship_locator}    css=#ship\n"
        '${option_locator}    role=option[name="Germany"]\n'
        "${summary_locator}    id=summary\n\n"
        "*** Test Cases ***\nGenerated Test\n"
        "    New Browser    chromium    headless=True\n"
        "    New Page    https://example.com\n"
        "    Click    ${ship_locator}\n"
    )
    _KEY = "    Keyboard Key    press    ControlOrMeta+A\n"
    _TYPE = "    Keyboard Input    insertText    Germany\n"
    _TAIL = "    Click    ${option_locator}\n    ${summary}=    Get Text    ${summary_locator}\n    Close Browser\n"
    # bs marks the read as changed by the choose step, whose locator is the opener
    _WAITS = ({"read_locator": "id=summary", "action_locator": "css=#ship"},)
    _REFUSED = "(signal: change-wait-refused)"

    def _chain(self, raw, caplog):
        from src.backend.crew_ai.robot_code_normalizer import insert_change_waits
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            normalized = ds.extract_and_normalize_robot_code(MagicMock(pydantic=None, json_dict=None, raw=raw))
            final = insert_change_waits(normalized, self._WAITS)
        return normalized, final, sum(self._REFUSED in r.getMessage() for r in caplog.records)

    def test_the_key_line_survives_in_place_and_the_insert_outcome_is_unchanged(self, caplog):
        normalized, final, refused = self._chain(self._HEAD + self._KEY + self._TYPE + self._TAIL, caplog)
        in_order = "    Click    ${ship_locator}\n" + self._KEY + self._TYPE + "    Click    ${option_locator}\n"
        assert in_order in normalized and in_order in final
        assert final == normalized and refused == 1  # no pair, the file is refused
        # without the key line (the code before it existed): the same refusal, the same file minus that line
        before_normalized, before_final, before_refused = self._chain(self._HEAD + self._TYPE + self._TAIL, caplog)
        assert before_final == before_normalized and before_refused == 1
        assert final.replace(self._KEY, "", 1) == before_final

    def test_control_an_untyped_choice_does_get_the_pair(self, caplog):
        normalized, final, refused = self._chain(self._HEAD + self._TAIL, caplog)
        assert final != normalized and refused == 0
        assert "    ${summary_locator_before}=    Run Keyword And Ignore Error    Get Text    ${summary_locator}" in final


class TestOptionCellsOnRepair:
    """Task 6: a repaired test that lost a recorded option locator logs one WARNING; the code is untouched."""

    _CELL = 'role=option[name="Germany"]'
    _MSG = "recorded dropdown option locator missing from the assembled test: " + _CELL

    def _gate(self, repaired, **kwargs):
        s = MagicMock()
        s.DRYRUN_ENABLED = True
        s.MAX_DRYRUN_FIXES = 2
        s.DRYRUN_TIMEOUT = 120
        with patch.object(ds, "settings", s), \
             patch("src.backend.services.dryrun_service.runner_exec_client") as mock_rc, \
             patch.object(ds, "repair_robot_code",
                          return_value=(MagicMock(), {"llm_calls": 1, "cost": 0.001}, {})), \
             patch.object(ds, "extract_and_normalize_robot_code", return_value=repaired):
            mock_rc.ensure_image.return_value = {"status": "ready"}
            mock_rc.dryrun.side_effect = [
                {"passed": False, "errors": "bad kw", "exit_code": 1},
                {"passed": True, "errors": "", "exit_code": 0},
            ]
            return ds.validate_and_repair("rid", _CW_BASE.replace("Click", "Cilck"),
                                          "gemini", "m", None, **kwargs)

    def test_a_repair_that_lost_the_cell_logs_one_warning_and_returns_the_same_code(self, caplog):
        with caplog.at_level("WARNING"):
            out = self._gate(_CW_BASE, option_cells=(self._CELL,))
        assert [r.getMessage() for r in caplog.records].count(self._MSG) == 1
        assert out["code"] == _CW_BASE
        # control: no cells, no line, same code
        caplog.clear()
        with caplog.at_level("WARNING"):
            plain = self._gate(_CW_BASE)
        assert self._MSG not in [r.getMessage() for r in caplog.records]
        assert plain["code"] == out["code"]

    def test_a_repair_that_kept_the_cell_logs_nothing(self, caplog):
        kept = _CW_BASE + "    Click    " + self._CELL + "\n"  # a comment would not count (Task 4)
        with caplog.at_level("WARNING"):
            self._gate(kept, option_cells=(self._CELL,))
        assert self._MSG not in [r.getMessage() for r in caplog.records]


class TestRepairLlmIsHandedTheTestWithoutThePair:
    """The repair LLM never sees the two inserted lines; the gate still checks the code WITH them."""

    def _settings(self, max_fixes=2):
        s = MagicMock()
        s.DRYRUN_ENABLED = True
        s.MAX_DRYRUN_FIXES = max_fixes
        s.DRYRUN_TIMEOUT = 120
        return s

    def _gate(self, robot_code, repaired, dryruns, max_fixes=2, **kwargs):
        with patch.object(ds, "settings", self._settings(max_fixes)), \
             patch("src.backend.services.dryrun_service.runner_exec_client") as mock_rc, \
             patch.object(ds, "repair_robot_code",
                          return_value=(MagicMock(), {"llm_calls": 1, "cost": 0.001}, {})) as mock_repair, \
             patch.object(ds, "extract_and_normalize_robot_code", return_value=repaired):
            mock_rc.ensure_image.return_value = {"status": "ready"}
            mock_rc.dryrun.side_effect = dryruns
            out = ds.validate_and_repair("rid", robot_code, "gemini", "m", None, **kwargs)
        return out, mock_rc, mock_repair

    _FAIL = {"passed": False, "errors": "bad kw", "exit_code": 1}
    _PASS = {"passed": True, "errors": "", "exit_code": 0}

    def test_the_repair_gets_the_code_without_the_pair_and_the_dryrun_got_it_with(self):
        inserted = _cw_inserted(_CW_BASE)
        assert inserted != _CW_BASE  # control: there is a pair to hide
        repaired = _CW_BASE.replace("Log    ${total}", "Log    total=${total}")  # a proven step, edited
        out, mock_rc, mock_repair = self._gate(
            inserted, repaired, [self._FAIL, self._PASS], change_waits=_CW_WAITS)
        assert mock_rc.dryrun.call_args_list[0].args[1] == inserted
        assert mock_repair.call_args.args[1] == _CW_BASE
        assert _CW_BEFORE not in mock_repair.call_args.args[1]
        assert _CW_WAIT not in mock_repair.call_args.args[1]
        # the repaired code comes back with the pair, and that is what the gate re-checked and returned
        assert out["code"] == _cw_inserted(repaired)
        assert out["code"].count(_CW_BEFORE) == 1 and out["code"].count(_CW_WAIT) == 1
        assert mock_rc.dryrun.call_args_list[1].args[1] == out["code"]
        assert out["dryrun_status"] == "passed"

    def test_a_repair_that_returns_exactly_the_hidden_text_is_no_progress(self):
        inserted = _cw_inserted(_CW_BASE)
        out, mock_rc, mock_repair = self._gate(
            inserted, _CW_BASE, [self._FAIL, self._FAIL, self._FAIL], max_fixes=3, change_waits=_CW_WAITS)
        assert mock_repair.call_args.args[1] == _CW_BASE
        assert mock_repair.call_count == 1
        assert mock_rc.dryrun.call_count == 1          # re-inserted, equal to `code`: stopped before a re-check
        assert out["dryrun_status"] == "failed"
        assert out["code"] == inserted

    def test_without_change_waits_the_repair_is_handed_the_code_exactly_as_it_is(self):
        # No marks means no pair of ours: whatever lines the code holds are not ours to hide.
        inserted = _cw_inserted(_CW_BASE)
        for kwargs in ({}, {"change_waits": None}, {"change_waits": ()}):
            _, _, mock_repair = self._gate(inserted, _CW_BASE, [self._FAIL, self._PASS], **kwargs)
            assert mock_repair.call_args.args[1] == inserted, kwargs

    def test_code_without_a_pair_is_handed_over_unchanged(self):
        _, _, mock_repair = self._gate(
            _CW_BASE, _CW_BASE.replace("Log    ${total}", "Log    total=${total}"), [self._FAIL, self._PASS],
            change_waits=_CW_WAITS)
        assert mock_repair.call_args.args[1] == _CW_BASE

    def test_every_repair_round_hides_the_pair_again(self):
        inserted = _cw_inserted(_CW_BASE)
        first = _CW_BASE.replace("Log    ${total}", "Log    total=${total}")
        with patch.object(ds, "settings", self._settings(3)), \
             patch("src.backend.services.dryrun_service.runner_exec_client") as mock_rc, \
             patch.object(ds, "repair_robot_code",
                          return_value=(MagicMock(), {"llm_calls": 1, "cost": 0.001}, {})) as mock_repair, \
             patch.object(ds, "extract_and_normalize_robot_code",
                          side_effect=[first, first.replace("total=", "value=")]):
            mock_rc.ensure_image.return_value = {"status": "ready"}
            mock_rc.dryrun.side_effect = [self._FAIL, self._FAIL, self._PASS]
            out = ds.validate_and_repair("rid", inserted, "gemini", "m", None, change_waits=_CW_WAITS)
        assert [c.args[1] for c in mock_repair.call_args_list] == [_CW_BASE, first]
        assert all(c.args[1].count("Wait Until Keyword Succeeds") == 0 for c in mock_repair.call_args_list)
        assert out["code"].count(_CW_WAIT) == 1


class TestRepairLlmIsHandedTheTestWithoutTheRowClickGuard:
    """#222: the repair LLM never sees the three row-click guard lines (always, with or without change waits); the
    chain puts them back on the repaired code, and that is what the gate re-checks."""

    _BARE = ("*** Settings ***\nLibrary    Browser    timeout=30s\n\n*** Test Cases ***\nT\n"
             "    New Browser    chromium    headless=True\n"
             "    New Context    viewport={'width': 1920, 'height': 1080}\n"
             "    New Page    https://example.com/records\n"
             "    @{rows}=    Get Elements    css=tbody tr\n"
             "    FOR    ${row}    IN    @{rows}\n"
             "        ${text}=    Get Text    ${row}\n"
             '        IF    "1000000001" in $text\n'
             "            Click    ${row} >> css=a.edit\n"
             "            BREAK\n"
             "        END\n"
             "    END\n"
             "    Close Browser")
    _FAIL = {"passed": False, "errors": "bad kw", "exit_code": 1}
    _PASS = {"passed": True, "errors": "", "exit_code": 0}

    def test_the_repair_gets_the_code_without_the_guard_and_the_repaired_code_comes_back_guarded(self):
        from src.backend.crew_ai.robot_code_normalizer import rewrite_row_click_loops

        guarded = rewrite_row_click_loops(self._BARE)
        assert guarded != self._BARE  # control: there is a guard to hide
        repaired_raw = self._BARE.replace("    Close Browser", "    Log    repaired\n    Close Browser")
        settings = MagicMock(DRYRUN_ENABLED=True, MAX_DRYRUN_FIXES=2, DRYRUN_TIMEOUT=120)
        task_output = MagicMock(pydantic=None, json_dict=None, raw=repaired_raw)
        with patch.object(ds, "settings", settings), \
             patch("src.backend.services.dryrun_service.runner_exec_client") as mock_rc, \
             patch.object(ds, "repair_robot_code",
                          return_value=(task_output, {"llm_calls": 1, "cost": 0.001}, {})) as mock_repair:
            mock_rc.ensure_image.return_value = {"status": "ready"}
            mock_rc.dryrun.side_effect = [self._FAIL, self._PASS]
            out = ds.validate_and_repair("rid", guarded, "gemini", "m", None)
        assert mock_rc.dryrun.call_args_list[0].args[1] == guarded
        assert mock_repair.call_args.args[1] == self._BARE
        assert out["code"] == rewrite_row_click_loops(repaired_raw)
        assert out["code"].count("Should Be True    $nlrf_row_clicked") == 1
        assert mock_rc.dryrun.call_args_list[1].args[1] == out["code"]
        assert out["dryrun_status"] == "passed"


    def test_the_repair_gets_the_code_without_the_value_waits_too(self):
        """A wait is the framework's line (add_value_waits): the repair LLM would copy or "fix" it."""
        from src.backend.crew_ai.robot_code_normalizer import add_value_waits

        bare = self._BARE.split("    @{rows}=")[0] + (
            "    ${n}=    Get Element Count    css=tr\n    Should Be True    $n == 2    msg=two rows\n    Close Browser")
        waiting = add_value_waits(bare)
        assert waiting != bare
        settings = MagicMock(DRYRUN_ENABLED=True, MAX_DRYRUN_FIXES=1, DRYRUN_TIMEOUT=120)
        task_output = MagicMock(pydantic=None, json_dict=None, raw=bare.replace("css=tr", "css=li"))
        with patch.object(ds, "settings", settings), \
             patch("src.backend.services.dryrun_service.runner_exec_client") as mock_rc, \
             patch.object(ds, "repair_robot_code", return_value=(task_output, {}, {})) as mock_repair:
            mock_rc.ensure_image.return_value = {"status": "ready"}
            mock_rc.dryrun.side_effect = [self._FAIL, self._PASS]
            out = ds.validate_and_repair("rid", waiting, "gemini", "m", None)
        assert mock_repair.call_args.args[1] == bare
        assert out["code"] == add_value_waits(bare.replace("css=tr", "css=li"))


class TestWhatThePlanAskedForIsAskedOnce:
    """The plan check in the gate: one repair for what the test lacks, inside the same budget, never a worse test."""

    _FAIL = {"passed": False, "errors": "bad kw", "exit_code": 1}
    _PASS = {"passed": True, "errors": "", "exit_code": 0}
    _PLAN = ({"keyword": "Click", "step_description": "Buy it", "value": None, "locator": "id=buy", "found": True},
             {"keyword": "Get Text", "step_description": "Check the message", "value": "Hunter2 placed",
              "locator": "id=msg", "found": True})
    _CLICK = "    Click    id=buy\n"
    _READ = "    ${m}=    Get Text    id=msg\n"
    _CHECK = "    Should Contain    ${m}    Hunter2 placed\n"
    _NO_CHECK = _CW_HEAD.split("    Click")[0] + _CLICK + _READ
    _FULL = _NO_CHECK + _CHECK

    def _gate(self, code, repaired, dryruns, max_fixes=2, queue=None, enabled=True, **kwargs):
        settings = MagicMock(DRYRUN_ENABLED=enabled, MAX_DRYRUN_FIXES=max_fixes, DRYRUN_TIMEOUT=120)
        with patch.object(ds, "settings", settings), \
             patch("src.backend.services.dryrun_service.runner_exec_client") as mock_rc, \
             patch.object(ds, "repair_robot_code",
                          return_value=(SimpleNamespace(raw=""), {"llm_calls": 1, "cost": 0.001}, {})) as repair, \
             patch.object(ds, "extract_and_normalize_robot_code", side_effect=repaired):
            mock_rc.ensure_image.return_value = {"status": "ready"}
            mock_rc.dryrun.side_effect = dryruns
            kwargs.setdefault("plan_steps", self._PLAN)
            out = ds.validate_and_repair("rid", code, "gemini", "m", queue, **kwargs)
        assert mock_rc.dryrun.call_count == out["dryrun_attempts"]
        return out, repair

    def test_a_test_that_holds_the_plan_costs_no_repair(self):
        out, repair = self._gate(self._FULL, [], [self._PASS])
        assert (out["dryrun_status"], out["code"], out["dryrun_repairs"]) == ("passed", self._FULL, 0)
        repair.assert_not_called()

    def test_two_checks_of_one_description_have_an_element_each(self):
        """build_elements: two checks with different texts are two elements; a writer may still make both on one."""
        plan = tuple({"keyword": "Get Text", "element_description": "upload result area", "step_description": f"Verify it shows {text}",
                      "value": text, "locator": locator, "found": True}
                     for text, locator in (("File Uploaded!", "id=head"), ("Apache-2.0", "id=name")))
        first = self._NO_CHECK.replace(self._CLICK + self._READ, "") + (
            "    ${a}=    Get Text    id=head\n    Should Contain    ${a}    File Uploaded!\n")
        own = first + "    ${b}=    Get Text    id=name\n    Should Contain    ${b}    Apache-2.0\n"
        on_one = first + "    Should Contain    ${a}    Apache-2.0\n"
        for right in (own, on_one):
            out, repair = self._gate(right, [], [self._PASS], plan_steps=plan)
            assert (out["code"], repair.call_count) == (right, 0)
        out, repair = self._gate(first, [own], [self._PASS, self._PASS], plan_steps=plan)
        assert (out["dryrun_status"], out["code"], repair.call_count) == ("passed", own, 1)
        (asked,) = repair.call_args.kwargs["missing"]
        assert "Apache-2.0" in asked and "shows File Uploaded!\"" in asked  # what to add, and right after which step

    def test_a_missing_check_goes_to_one_repair_and_counts_as_one(self, caplog):
        from queue import Queue
        queue = Queue()
        with caplog.at_level(logging.INFO):
            out, repair = self._gate(self._NO_CHECK, [self._FULL], [self._PASS, self._PASS], queue=queue)
        assert (out["dryrun_status"], out["code"], out["dryrun_repairs"]) == ("passed", self._FULL, 1)
        assert repair.call_args.args[1:3] == (self._NO_CHECK, "")
        (asked,) = repair.call_args.kwargs["missing"]
        assert "Check the message" in asked and "Hunter2 placed" in asked
        events = [queue.get_nowait()["message"] for _ in range(queue.qsize())]
        assert events.count("🔧 Fixing test code...") == 1  # the bench counts repairs by this line
        assert "(signal: plan-check-repair)" in caplog.text and "plan-check-unresolved" not in caplog.text
        assert "Hunter2" not in "".join(record.getMessage() for record in caplog.records)

    def test_the_first_repair_of_a_failed_dryrun_asks_for_both(self):
        broken = self._NO_CHECK.replace("Click", "Cilck")
        out, repair = self._gate(broken, [self._FULL], [self._FAIL, self._PASS])
        assert (out["dryrun_status"], out["code"], out["dryrun_repairs"]) == ("passed", self._FULL, 1)
        assert repair.call_args.args[2] == "bad kw"
        assert len(repair.call_args.kwargs["missing"]) == 1  # the check; `Cilck    id=buy` is the dryrun's to name

    def test_the_plan_is_asked_for_once_only(self, caplog):
        """The repair that fixed the dryrun was already asked: what it left out is delivered as before, with a log line."""
        with caplog.at_level(logging.WARNING):
            out, repair = self._gate(self._NO_CHECK.replace("Get Text", "Gte Text"), [self._NO_CHECK], [self._FAIL, self._PASS])
        assert (out["dryrun_status"], out["code"], repair.call_count) == ("passed", self._NO_CHECK, 1)
        assert "rid delivered with 1 missing check (signal: plan-check-unresolved)" in caplog.text

    def test_the_second_repair_is_not_asked_again(self):
        out, repair = self._gate(self._NO_CHECK.replace("Click", "Cilck"),
                                 [self._NO_CHECK.replace("Click", "Clikc"), self._FULL], [self._FAIL, self._FAIL, self._PASS])
        assert out["code"] == self._FULL and repair.call_count == 2
        assert "missing" in repair.call_args_list[0].kwargs and "missing" not in repair.call_args_list[1].kwargs

    @pytest.mark.parametrize("worse", ["", _NO_CHECK, _NO_CHECK.replace(_CLICK, ""), _NO_CHECK + "    Log    ${m}\n"],
                             ids=["empty", "same", "a step lost", "nothing added"])
    def test_a_repair_that_does_not_help_leaves_the_test_that_passed(self, worse, caplog):
        with caplog.at_level(logging.WARNING):
            out, repair = self._gate(self._NO_CHECK, [worse], [self._PASS, self._PASS])
        assert (out["dryrun_status"], out["code"], repair.call_count) == ("passed", self._NO_CHECK, 1)
        assert "(signal: plan-check-unresolved)" in caplog.text

    def test_a_repair_that_breaks_the_test_leaves_the_test_that_passed(self):
        broken = [self._FULL.replace(end, "") for end in ("    Hunter2 placed", "    ${m}    Hunter2 placed")]
        out, repair = self._gate(self._NO_CHECK, broken, [self._PASS, self._FAIL, self._FAIL])
        assert (out["dryrun_status"], out["code"], repair.call_count) == ("passed", self._NO_CHECK, 2)
        assert "dryrun_errors" not in out and "message" not in out

    def test_a_repair_call_that_fails_leaves_the_test_that_passed(self):
        out, _ = self._gate(self._NO_CHECK, RuntimeError("no answer"), [self._PASS])
        assert (out["dryrun_status"], out["code"], out["dryrun_repairs"]) == ("passed", self._NO_CHECK, 1)
        assert "message" not in out

    def test_a_dryrun_that_dies_after_the_repair_leaves_the_test_that_passed(self):
        out, _ = self._gate(self._NO_CHECK, [self._FULL], [self._PASS, RuntimeError("no output.xml")])
        assert (out["dryrun_status"], out["code"]) == ("passed", self._NO_CHECK)

    @pytest.mark.parametrize("max_fixes", [0, 1, 2, 5])
    def test_never_more_repairs_than_the_dryrun_budget(self, max_fixes):
        codes = [self._NO_CHECK + f"    Log    {i}\n" for i in range(9)]
        out, repair = self._gate(self._NO_CHECK, codes, [self._FAIL] * 9, max_fixes=max_fixes)
        assert repair.call_count == max_fixes and out["dryrun_status"] == "failed"
        out, repair = self._gate(self._NO_CHECK, codes, [self._PASS] + [self._FAIL] * 9, max_fixes=max_fixes)
        assert repair.call_count == max_fixes and (out["dryrun_status"], out["code"]) == ("passed", self._NO_CHECK)

    def test_a_gate_that_does_not_run_only_logs(self, caplog):
        with caplog.at_level(logging.WARNING):
            out, repair = self._gate(self._NO_CHECK, [], [], enabled=False)
        assert (out["dryrun_status"], out["code"]) == ("skipped", self._NO_CHECK)
        repair.assert_not_called()
        assert "(signal: plan-check-unresolved)" in caplog.text

    _HOLLOW = _NO_CHECK.replace(_READ, "    ${total}=    Get Text    id=msg\n")
    _READS = ({**_PLAN[0]}, {**_PLAN[1], "value": None, "step_description": "Get the total"})

    @pytest.mark.parametrize("answer, delivered", [
        (_HOLLOW + "    Should Be True    ${total} == 30\n", _HOLLOW + "    Should Be True    ${total} == 30\n"),
        (_HOLLOW + "    Log    ${total}\n", _HOLLOW), (_HOLLOW, _HOLLOW),
        (_HOLLOW.replace(_CLICK, "") + "    Should Be True    ${total} == 30\n", _HOLLOW)],
        ids=["the check", "no check again", "the same", "a step lost"])
    def test_a_test_that_compares_nothing_costs_the_one_repair(self, answer, delivered, caplog):
        with caplog.at_level(logging.INFO):
            out, repair = self._gate(self._HOLLOW, [answer], [self._PASS, self._PASS], plan_steps=self._READS,
                                     user_query="Buy it and check that the total is 30")
        assert (out["dryrun_status"], out["code"], repair.call_count) == ("passed", delivered, 1)
        (asked,) = repair.call_args.kwargs["missing"]
        assert "check that the total is 30" in asked and "total is 30" not in caplog.text
        assert ("(signal: plan-check-unresolved)" in caplog.text) is (delivered == self._HOLLOW)

    def test_a_request_that_only_reads_costs_none(self):
        out, repair = self._gate(self._HOLLOW, [], [self._PASS], plan_steps=self._READS, user_query="Buy it and get the total")
        assert (out["code"], repair.call_count) == (self._HOLLOW, 0)

    @pytest.mark.parametrize("steps", [(), None])
    def test_without_a_plan_the_gate_is_as_before(self, steps, caplog):
        with caplog.at_level(logging.INFO):
            out, repair = self._gate(self._NO_CHECK, [], [self._PASS], plan_steps=steps)
        assert (out["dryrun_status"], out["code"]) == ("passed", self._NO_CHECK)
        repair.assert_not_called()
        assert "plan-check" not in caplog.text

    def test_the_inserted_change_wait_pair_is_no_use_of_a_locator(self):
        plan = ({"keyword": "Click", "step_description": "Go", "value": None, "locator": "id=go", "found": True},
                {"keyword": "Get Text", "step_description": "Read the total", "value": None, "locator": "css=#total", "found": True})
        inserted = _cw_inserted(_CW_BASE)
        assert inserted != _CW_BASE
        read = next(line for line in inserted.split("\n") if line.startswith("    ${total}="))
        out, repair = self._gate(inserted.replace(read + "\n", ""), [_CW_BASE], [self._PASS, self._PASS],
                                 plan_steps=plan, change_waits=_CW_WAITS)
        assert repair.call_count == 1 and out["code"] == inserted


class TestAPlanRepairMayOnlyAdd:
    """A test that passed the dryrun gives way only to one that still holds its every line. The real chain runs on both,
    and `answer` edits the code the repair LLM is really handed."""

    _PASS = {"passed": True, "errors": "", "exit_code": 0}
    _HEAD = ("*** Settings ***\nLibrary    Browser\n\n*** Variables ***\n${loc}    id=msg\n\n"
             "*** Test Cases ***\nT\n    New Page    https://x.test\n")
    _BODY = ("    Wait For Elements State    id=z    visible\n    Click    id=buy\n    ${m}=    Get Text    ${loc}\n"
             "    Click    id=buy")
    _CHECK = "\n    Should Contain    ${m}    Order placed    ignore_case=True"

    def _gate(self, written, answer, plan=None, change_waits=None):
        """(the test that passed first, what the gate returned)."""
        def output(code):
            return SimpleNamespace(pydantic=SimpleNamespace(code=code))

        first = insert_change_waits(ds.extract_and_normalize_robot_code(output(written)), change_waits)
        with patch.object(ds, "settings", MagicMock(DRYRUN_ENABLED=True, MAX_DRYRUN_FIXES=2, DRYRUN_TIMEOUT=120)), \
             patch("src.backend.services.dryrun_service.runner_exec_client") as mock_rc, \
             patch.object(ds, "repair_robot_code",
                          side_effect=lambda run_id, handed, *args, **kwargs: (output(answer(handed)), {}, {})) as repair:
            mock_rc.dryrun.return_value = self._PASS
            out = ds.validate_and_repair("rid", first, "gemini", "m", None, change_waits=change_waits, plan_steps=plan or (
                self._step("Get Text", "Order placed", "id=msg"),))
        assert repair.call_count == 1 and out["dryrun_status"] == "passed"
        return first, out

    @staticmethod
    def _step(keyword, value, locator):
        return {"keyword": keyword, "step_description": f"Check: {keyword}", "value": value, "locator": locator, "found": True}

    @pytest.mark.parametrize("written, answer", [
        (_BODY, lambda code: code + TestAPlanRepairMayOnlyAdd._CHECK),
        (_BODY, lambda code: code.replace("${loc}\n", "${loc}" + TestAPlanRepairMayOnlyAdd._CHECK + "\n")),
        (_BODY, lambda code: code.replace("id=msg\n", "id=msg\n${want}    Order placed\n") + "\n    Should Contain    ${m}    ${want}"),
        (_BODY, lambda code: code + TestAPlanRepairMayOnlyAdd._CHECK + "\n    ${n}=    Get Regexp Matches    ${m}    [0-9]+"),
        (_BODY + "\n    # WARNING: positional\n", lambda code: code.replace("\n    # WARNING: positional", "").replace(
            "id=z    visible", "id=z  visible    # shown") + TestAPlanRepairMayOnlyAdd._CHECK),
        (_BODY + "\n    ${n}=    Get Text    id=n\n    Should Match Regexp    ${n}    \\\\d+ items",
         lambda code: code.replace("\\\\d+", "\\d+") + TestAPlanRepairMayOnlyAdd._CHECK),
        ("    Fill Text    id=pw    {{SHOP_PW}}\n" + _BODY, lambda code: code + TestAPlanRepairMayOnlyAdd._CHECK),
        (_BODY + "\n    Should Contain    ${mm}    Order placed    ignore_case=True", lambda code: code.replace("${mm}", "${m}")),
        (_BODY + "\n    Should Not Contain    ${mm}    undefined" + _CHECK, lambda code: code.replace("${mm}", "${m}")),
    ], ids=["the check", "the check in its place", "a row and the check", "a library import by the chain", "comments and spaces",
            "a lost backslash the chain puts back", "beside a secret", "the name nothing sets",
            "the name nothing sets, in a check outside the plan"])
    def test_a_repair_that_only_adds_is_taken(self, written, answer, caplog):
        with caplog.at_level(logging.INFO):
            first, out = self._gate(self._HEAD + written, answer)
        assert out["code"] != first and out["dryrun_attempts"] == 2
        assert "plan-check-repair-refused" not in caplog.text and "plan-check-unresolved" not in caplog.text

    @pytest.mark.parametrize("written, answer", [
        (_BODY, lambda code: code.replace("id=msg", "id=other") + TestAPlanRepairMayOnlyAdd._CHECK),
        (_BODY, lambda code: code.replace("Click    id=buy", "Click    id=buy-now") + TestAPlanRepairMayOnlyAdd._CHECK),
        (_BODY, lambda code: code.replace("    Wait For Elements State    id=z    visible\n", "") + TestAPlanRepairMayOnlyAdd._CHECK),
        (_BODY, lambda code: code.replace("    Wait", "    # Wait") + TestAPlanRepairMayOnlyAdd._CHECK),
        (_BODY, lambda code: code.replace("id=z    visible\n    Click    id=buy\n", "id=z    visible\n").replace(
            "    Wait", "    Click    id=buy\n    Wait") + TestAPlanRepairMayOnlyAdd._CHECK),
        (_BODY, lambda code: code.removesuffix("\n    Click    id=buy") + TestAPlanRepairMayOnlyAdd._CHECK),
        (_BODY, lambda code: code.replace("    Wait", "    IF    1 == 2\n        Wait").replace("visible\n", "visible\n    END\n")
         + TestAPlanRepairMayOnlyAdd._CHECK),
        (_BODY, lambda code: code + TestAPlanRepairMayOnlyAdd._CHECK + "\n\n"
         + code.replace("    Wait For Elements State    id=z    visible\n", "") + TestAPlanRepairMayOnlyAdd._CHECK),
        (_BODY + "\n    Should Not Contain    ${mm}    undefined" + _CHECK,
         lambda code: code.replace("\n    Should Not Contain    ${mm}    undefined    ignore_case=True", "").replace(
             "\n    Should Not Contain    ${mm}    undefined", "")),
    ], ids=["a locator row", "a locator in a step", "another check dropped", "another check commented out", "the order",
            "a repeated line dropped", "a check put behind a condition", "a second copy without a check",
            "the check of the name nothing sets dropped"])
    def test_a_repair_that_changes_more_leaves_the_first_test(self, written, answer, caplog):
        with caplog.at_level(logging.INFO):
            first, out = self._gate(self._HEAD + written, answer)
        assert (out["code"], out["dryrun_repairs"], out["dryrun_attempts"]) == (first, 1, 1)  # no second container for it
        (line,) = [r.getMessage() for r in caplog.records if "plan-check-repair-refused" in r.getMessage()]
        assert ("is gone or changed: " in line) is not ("may not be added: " in line)
        assert "placed" not in line and "buy" not in line and "msg" not in line

    def test_the_line_that_refused_it_holds_no_password(self, caplog):
        written = self._HEAD + "    Fill Text    id=pw    hunter2\n" + self._BODY
        with caplog.at_level(logging.INFO):
            self._gate(written, lambda code: code.replace("hunter2", "hunter3") + self._CHECK)
        (line,) = [r.getMessage() for r in caplog.records if "plan-check-repair-refused" in r.getMessage()]
        assert "is gone or changed: fill text" in line and "hunter" not in line

    @pytest.mark.parametrize("planned, taken", [(1, False), (2, True)])
    def test_a_repair_that_also_doubles_a_click_leaves_the_first_test(self, planned, taken, caplog):
        """The check it was asked for is there, and so is a second order the plan has no step for."""
        written = self._HEAD + "    Click    id=buy\n    ${m}=    Get Text    ${loc}"
        plan = (*(self._step("Click", None, "id=buy"),) * planned, self._step("Get Text", "Order placed", "id=msg"))
        with caplog.at_level(logging.INFO):
            first, out = self._gate(written, lambda code: code.replace(
                "    Click    id=buy\n", "    Click    id=buy\n" * 2) + self._CHECK, plan=plan)
        assert (out["code"] != first) is taken
        assert ("plan-check-repair-refused" in caplog.text) is not taken

    def test_a_check_that_makes_the_chain_change_the_read_above_it_is_taken(self):
        written = self._HEAD + "    Select Options By    id=s    label    Red\n    ${m}=    Get Text    id=s"
        first, out = self._gate(written, lambda code: code + "\n    Should Contain    ${m}    Red",
                                plan=(self._step("Get Text", "Red", "id=s"),))
        assert "Get Text    id=s" in first and "Get Selected Options    id=s    label" in out["code"]

    def test_a_typing_step_that_makes_the_chain_change_the_read_below_it_is_taken(self):
        first, out = self._gate(self._HEAD + "    ${m}=    Get Attribute    id=q    value",
                                lambda code: code.replace("    ${m}=", "    Fill Text    id=q    Two\n    ${m}="),
                                plan=(self._step("Fill Text", "Two", "id=q"),))
        assert "Get Attribute    id=q    value" in first and "Get Property    id=q    value" in out["code"]

    @pytest.mark.parametrize("step, added, pair", [
        (("Get Text", "5", "css=#total"), "    Should Contain    ${total}    5\n", True),
        (("Get Element Count", "3", "css=.row"), "    Get Element Count    css=.row    ==    3\n", False),
    ], ids=["the pair again", "no pair in the repaired test"])
    def test_the_change_wait_pair_is_no_line_of_the_test(self, step, added, pair):
        first, out = self._gate(_CW_BASE, lambda code: code.replace("    Log    ${total}\n", added + "    Log    ${total}\n"),
                                plan=(self._step(*step),), change_waits=_CW_WAITS)
        assert _CW_BEFORE in first and _CW_WAIT in first
        assert out["code"] != first and (_CW_BEFORE in out["code"]) is (_CW_WAIT in out["code"]) is pair

    def test_the_row_click_guard_is_no_line_of_the_test(self):
        written = TestRepairLlmIsHandedTheTestWithoutTheRowClickGuard._BARE
        first, out = self._gate(written, lambda code: code.replace(
            "    Close Browser", "    ${m}=    Get Text    id=msg\n    Should Contain    ${m}    Saved\n    Close Browser"),
            plan=(self._step("Get Text", "Saved", "id=msg"),))
        assert "$nlrf_row_clicked" in first and "$nlrf_row_clicked" in out["code"] and out["code"] != first


_SF_CODE = (
    "*** Settings ***\nLibrary    Browser\n\n"
    "*** Variables ***\n${pw}    guess\n\n"
    "*** Test Cases ***\nLogin\n"
    "    New Page    https://x.test\n"
    "    Fill Text    id=password    ${pw}\n"
    "    Close Browser\n"
)
_SF_FIELDS = (("id=password", "PW"),)
_SF_LINE = "    Fill Secret    id=password    %NLRF_SECRET_PW\n"


class TestSecretFieldsReachEveryExtraction:
    """#166: the plan's secret fields rewrite the generated test and every repaired one."""

    @staticmethod
    def _task_output(raw):
        out = MagicMock()
        out.pydantic = None
        out.json_dict = None
        out.raw = raw
        return out

    def test_the_extraction_types_the_field_as_the_secret(self):
        out = ds.extract_and_normalize_robot_code(self._task_output(_SF_CODE), _SF_FIELDS)
        assert _SF_LINE in out
        assert "guess" not in out

    def test_without_fields_the_extraction_is_today(self):
        out = ds.extract_and_normalize_robot_code(self._task_output(_SF_CODE))
        assert "    Fill Text    id=password    ${pw}\n" in out
        assert "guess" in out
        assert ds.extract_and_normalize_robot_code(self._task_output(_SF_CODE), ()) == out

    def _gate(self, repaired_raw, **kwargs):
        s = MagicMock(DRYRUN_ENABLED=True, MAX_DRYRUN_FIXES=2, DRYRUN_TIMEOUT=120)
        with patch.object(ds, "settings", s), \
             patch("src.backend.services.dryrun_service.runner_exec_client") as mock_rc, \
             patch.object(ds, "repair_robot_code",
                          return_value=(self._task_output(repaired_raw), {"llm_calls": 1, "cost": 0.001}, {})):
            mock_rc.ensure_image.return_value = {"status": "ready"}
            mock_rc.dryrun.side_effect = [{"passed": False, "errors": "bad kw", "exit_code": 1},
                                          {"passed": True, "errors": "", "exit_code": 0}]
            return ds.validate_and_repair("rid", "broken", "gemini", "m", None, **kwargs)

    def test_a_repair_that_guesses_the_value_again_is_linked_again(self):
        out = self._gate(_SF_CODE, secret_fields=_SF_FIELDS)
        assert out["dryrun_status"] == "passed"
        assert _SF_LINE in out["code"]
        assert "guess" not in out["code"]

    def test_a_repair_without_fields_is_extracted_as_today(self):
        for kwargs in ({}, {"secret_fields": ()}):
            out = self._gate(_SF_CODE, **kwargs)
            assert "guess" in out["code"], kwargs

    def test_a_repair_that_types_a_name_nothing_sets_gets_the_plans_text(self):
        plan = ({"keyword": "Fill Text", "step_description": "Type it", "value": "letmein", "locator": "id=password", "found": True},)
        repaired = _SF_CODE.replace("Fill Text", "Fill Secret").replace("${pw}\n", "$password\n")
        assert "    Fill Text    id=password    letmein\n" in self._gate(repaired, plan_steps=plan)["code"]
        assert "    Fill Secret    id=password    $password\n" in self._gate(repaired)["code"]  # control: no plan


class TestChangeWaitsSurviveTheCleanup:
    """A repair round normalizes code that already holds the pair."""

    def _task_output(self, raw):
        out = MagicMock()
        out.pydantic = None
        out.json_dict = None
        out.raw = raw
        return out

    def test_the_pair_comes_through_extract_and_normalize_byte_identical(self):
        inserted = _cw_inserted(_CW_BASE)
        assert inserted != _CW_BASE  # control: there is a pair to survive
        out = ds.extract_and_normalize_robot_code(self._task_output(inserted))
        assert out == inserted.rstrip("\n")  # the pipeline's own end-of-file trim, nothing else
        assert out.count(_CW_BEFORE + "\n") == 1
        assert out.count(_CW_WAIT + "\n") == 1

    def test_the_other_rewrites_still_fire_beside_the_pair(self):
        banner = "    Get Element States    ${banner}    contains    visible\n"
        # the banner check sits BEFORE the first action line: after it, a Get other than Get Text refuses the file
        click = "    Click    ${btn_locator}\n"
        base = _CW_HEAD.replace(click, banner + click) + "    Close Browser\n"
        with_pair = _cw_inserted(base)
        assert with_pair != base  # control: the pair is placed in this file too
        out_with = ds.extract_and_normalize_robot_code(self._task_output(with_pair))
        out_without = ds.extract_and_normalize_robot_code(self._task_output(base))
        wait_banner = "    Wait For Elements State    ${banner}    visible\n"
        # control: the visibility rewrite fires in BOTH files
        assert wait_banner in out_without and "Get Element States" not in out_without
        assert wait_banner in out_with and "Get Element States" not in out_with
        # the pair is there once, and the same file without it differs by exactly those two lines
        assert out_with.count(_CW_BEFORE + "\n") == 1
        assert out_with.count(_CW_WAIT + "\n") == 1
        assert (out_with.replace(_CW_BEFORE + "\n", "").replace(_CW_WAIT + "\n", "")
                == out_without)


# ---------------------------------------------------------------------------
# run_dryrun_in_container — security hardening (Phase 4)
# ---------------------------------------------------------------------------

class _Captured(Exception):
    pass


def test_dryrun_container_is_hardened(tmp_path):
    captured = {}
    client = MagicMock()

    def _capture(**kw):
        captured.update(kw)
        raise _Captured()
    client.containers.run.side_effect = _capture

    # run_dryrun_in_container writes the dryrun file via the artifact store BEFORE
    # containers.run — point it at tmp_path so the write is harmless.
    store = MagicMock()
    store.run_dir.return_value = tmp_path

    with patch.object(ds, "get_artifact_store", return_value=store), \
         patch.object(ds, "resolve_host_robot_tests_dir", return_value=str(tmp_path)), \
         patch.object(ds, "normalize_docker_mount_source", side_effect=lambda p: p), \
         patch.object(ds, "_force_remove_stale_container"):
        try:
            ds.run_dryrun_in_container(client, "r1", "*** Test Cases ***\n")
        except _Captured:
            pass

    assert captured["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in captured["security_opt"]
    assert captured["network_mode"] == "none"
    assert captured["mem_limit"] == "512m"
    assert captured["pids_limit"] == 128


# ---------------------------------------------------------------------------
# validate_and_repair — executor-hop contract (Task 8)
# ---------------------------------------------------------------------------

def test_validate_and_repair_unverified_when_executor_down(monkeypatch):
    monkeypatch.setattr(dryrun_service.settings, "DRYRUN_ENABLED", True)
    with patch("src.backend.services.dryrun_service.runner_exec_client") as rc:
        rc.ensure_image.side_effect = dryrun_service.RunnerExecUnavailable("down")
        out = dryrun_service.validate_and_repair(
            "abc123", "*** Test Cases ***\nT\n    Log    x\n",
            "gemini", "gemini-2.5-flash", progress_queue=None)
    assert out["dryrun_status"] == "unverified"
    assert out["code"].strip().startswith("*** Test Cases ***")


def test_validate_and_repair_passes_via_client(monkeypatch):
    monkeypatch.setattr(dryrun_service.settings, "DRYRUN_ENABLED", True)
    with patch("src.backend.services.dryrun_service.runner_exec_client") as rc:
        rc.ensure_image.return_value = {"status": "ready"}
        rc.dryrun.return_value = {"passed": True}
        out = dryrun_service.validate_and_repair(
            "abc123", "*** Test Cases ***\nT\n    Log    x\n",
            "gemini", "gemini-2.5-flash", progress_queue=None)
    assert out["dryrun_status"] == "passed"
    rc.dryrun.assert_called_once()


def test_dryrun_container_mounts_only_the_runs_dryrun_directory(tmp_path):
    """Same tenant boundary as run_test_in_container: the gate container gets
    the run's dryrun/ directory and nothing else, at the in-container path the
    robot --dryrun command already uses."""
    captured = {}
    client = MagicMock()

    def _capture(**kw):
        captured.update(kw)
        raise _Captured()
    client.containers.run.side_effect = _capture

    store = MagicMock()
    store.run_dir.return_value = tmp_path / "r1"

    with patch.object(ds, "get_artifact_store", return_value=store), \
         patch.object(ds, "resolve_host_robot_tests_dir", return_value=str(tmp_path)), \
         patch.object(ds, "normalize_docker_mount_source", side_effect=lambda p: p), \
         patch.object(ds, "_force_remove_stale_container"):
        try:
            ds.run_dryrun_in_container(client, "r1", "*** Test Cases ***\n")
        except _Captured:
            pass

    assert captured["volumes"] == {
        os.path.join(str(tmp_path), "r1", "dryrun"): {
            "bind": "/app/robot_tests/r1/dryrun", "mode": "rw"},
    }
    assert captured["command"] == [
        "robot", "--dryrun",
        "--outputdir", "/app/robot_tests/r1/dryrun",
        "/app/robot_tests/r1/dryrun/dryrun.robot",
    ]
    # The mount is only correct if the file the command names is inside it.
    # Asserting the config dict alone passes even when the two paths disagree.
    mount_source = next(iter(captured["volumes"]))
    assert os.path.exists(os.path.join(mount_source, "dryrun.robot"))


class TestRepairLlmIsHandedThePlaceholderNotTheEnvName:
    """The repair LLM sees `{{NAME}}`; the gate checks, and the run returns, the `%NLRF_SECRET_NAME` form."""

    _FAIL = {"passed": False, "errors": "bad kw", "exit_code": 1}
    _PASS = {"passed": True, "errors": "", "exit_code": 0}
    _PLACEHOLDER = ("*** Settings ***\nLibrary    Browser\n\n*** Test Cases ***\nT\n"
                    "    Fill Text    id=password    {{SAUCE_PASSWORD}}\n    Close Browser\n")
    _SECRET = _PLACEHOLDER.replace("Fill Text    id=password    {{SAUCE_PASSWORD}}",
                                   "Fill Secret    id=password    %NLRF_SECRET_SAUCE_PASSWORD")

    def _run(self, code, repaired, dryruns):
        s = MagicMock()
        s.DRYRUN_ENABLED = True
        s.MAX_DRYRUN_FIXES = 2
        s.DRYRUN_TIMEOUT = 120
        with patch.object(ds, "settings", s), \
             patch("src.backend.services.dryrun_service.runner_exec_client") as mock_rc, \
             patch.object(ds, "repair_robot_code",
                          return_value=(MagicMock(), {"llm_calls": 1, "cost": 0.001}, {})) as mock_repair, \
             patch.object(ds, "extract_and_normalize_robot_code", return_value=repaired):
            mock_rc.ensure_image.return_value = {"status": "ready"}
            mock_rc.dryrun.side_effect = dryruns
            out = ds.validate_and_repair("rid", code, "gemini", "m", None)
        return out, mock_rc, mock_repair

    def test_the_repair_gets_the_placeholder_and_the_dryrun_the_env_name(self):
        out, mock_rc, mock_repair = self._run(self._SECRET, self._SECRET + "\n", [self._FAIL, self._PASS])
        assert mock_rc.dryrun.call_args_list[0].args[1] == self._SECRET
        assert mock_repair.call_args.args[1] == self._PLACEHOLDER
        assert "%NLRF_SECRET_" not in mock_repair.call_args.args[1]
        assert out["dryrun_status"] == "passed"

    def test_code_without_an_env_name_is_handed_over_unchanged(self):
        _, _, mock_repair = self._run(self._PLACEHOLDER, self._PLACEHOLDER + "\n", [self._FAIL, self._PASS])
        assert mock_repair.call_args.args[1] == self._PLACEHOLDER


def _dryrun_container_config(tmp_path, robot_code):
    captured = {}
    client = MagicMock()

    def _capture(**kw):
        captured.update(kw)
        raise _Captured()
    client.containers.run.side_effect = _capture
    store = MagicMock()
    store.run_dir.return_value = tmp_path / "r1"
    with patch.object(ds, "get_artifact_store", return_value=store), \
         patch.object(ds, "resolve_host_robot_tests_dir", return_value=str(tmp_path)), \
         patch.object(ds, "normalize_docker_mount_source", side_effect=lambda p: p), \
         patch.object(ds, "_force_remove_stale_container"):
        try:
            ds.run_dryrun_in_container(client, "r1", robot_code)
        except _Captured:
            pass
    return captured


def test_dryrun_container_gets_a_placeholder_env_for_each_secret_the_code_names(tmp_path):
    """Robot resolves %{NAME} in a *** Variables *** row at suite start; the dryrun never reads the store."""
    code = ("*** Variables ***\n${u}    %{NLRF_SECRET_PW}\n*** Test Cases ***\nT\n"
            "    Fill Secret    id=p    %NLRF_SECRET_TOKEN\n    Log    %{NLRF_SECRET_PW}\n")
    cfg = _dryrun_container_config(tmp_path, code)
    assert cfg["environment"] == {
        "NLRF_SECRET_PW": ds._DRYRUN_SECRET_PLACEHOLDER,
        "NLRF_SECRET_TOKEN": ds._DRYRUN_SECRET_PLACEHOLDER,
    }
    assert ds._DRYRUN_SECRET_PLACEHOLDER.startswith("nlrf-dryrun-")


def test_dryrun_container_has_no_environment_key_when_the_code_names_no_secret(tmp_path):
    cfg = _dryrun_container_config(tmp_path, "*** Test Cases ***\nT\n    Log    x\n")
    assert "environment" not in cfg
