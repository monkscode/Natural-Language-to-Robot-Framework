"""Tests for make_upload_file (robot_code_normalizer) and example_upload (element_identification).

"Upload a small text file" gave a test that uploads `${CURDIR}/test_data.csv`, a file nobody made: red every time. The test
now holds a small file itself. A file the request names, a picture, a PDF stay as they were."""

import re

import pytest

from src.backend.core.pass_quality import check_pass_quality
from src.backend.crew_ai.element_identification import example_upload, identify_elements
from src.backend.crew_ai.plan_check import plan_misses
from src.backend.crew_ai.prompts.components import PromptComponents
from src.backend.crew_ai.robot_code_normalizer import make_upload_file

_ROWS = re.search(r"# TODO.*\n.*test_data\.csv", PromptComponents.FILE_UPLOAD_HANDLING).group()  # what the writer copies
_HEAD = "*** Settings ***\nLibrary    Browser\n\n*** Variables ***\n${url}    https://x.test\n"
_TEST = "\n${field}    id=file\n\n*** Test Cases ***\nT\n    New Page    ${url}\n    Upload File By Selector    ${field}    ${UPLOAD_FILE}\n    Click    id=go"
_MADE = "&{UPLOAD_FILE}    name=test_data.txt    mimeType=text/plain    buffer=Example text"


def _plan(sentence: str = "Upload a small text file", value=None) -> list[dict]:
    return [{"keyword": "Upload File By Selector", "step_description": sentence, "element_description": "file input",
             "value": value, "locator": "id=file", "found": True}]


def _made(sentence: str = "Upload a small text file", value=None, code: str = _HEAD + _ROWS + _TEST) -> str:
    out = make_upload_file(code, example_upload(_plan(sentence, value)))
    assert make_upload_file(out, example_upload(_plan(sentence, value))) == out
    return out


@pytest.mark.parametrize("eol", ["\n", "\r\n"])
def test_the_test_holds_its_own_file(eol):
    code = (_HEAD + _ROWS + _TEST).replace("\n", eol)
    out = _made(code=code)
    assert out.split(eol)[6] == _MADE
    assert out.split(eol)[5].startswith("# A small example file") and "TODO" not in out
    assert out.split(eol)[:5] + out.split(eol)[7:] == code.split(eol)[:5] + code.split(eol)[7:]
    assert plan_misses(out, _plan()) == plan_misses(code, _plan()) == []
    assert check_pass_quality(out, "Upload a file") == check_pass_quality(code, "Upload a file")


def test_the_ending_the_writer_chose_itself():
    """Demo run u01, 28 Dec 2026: the writer took test_data.txt for a text file."""
    code = _HEAD + _ROWS.replace(".csv", ".txt") + _TEST + "\n    ${t}=    Get Text    id=name\n    Should Contain    ${t}    test_data.txt"
    assert _MADE in _made(code=code) and "TODO" not in _made(code=code)
    assert _made("Upload a CSV file", code=code).endswith("Should Contain    ${t}    test_data.csv")


@pytest.mark.parametrize("sentence, cells", [
    ("Upload a file", "name=test_data.txt    mimeType=text/plain    buffer=Example text"),
    ("Upload a CSV file", r"name=test_data.csv    mimeType=text/csv    buffer=id,name\n1,Example"),
    ("Upload any json file", 'name=test_data.json    mimeType=application/json    buffer={"name": "Example"}'),
])
def test_the_kind_the_step_asks_for(sentence, cells):
    assert f"&{{UPLOAD_FILE}}    {cells}\n" in _made(sentence)


@pytest.mark.parametrize("sentence, value", [
    ("Upload a profile picture", None), ("Upload a PDF", None), ("Upload the CV", None), ("Upload an image file", None),
    ("Upload three files", None), ("Upload report.txt", None), ("Upload a text file", "notes.txt"),
    ("Upload a file", "{{CV_FILE}}"), ("Upload a csv or json file", None),
])
def test_a_named_file_and_one_that_is_no_text_stay_the_users(sentence, value):
    assert _made(sentence, value) == _HEAD + _ROWS + _TEST


def test_a_check_of_the_made_up_name_follows_it():
    code = _HEAD + _ROWS + _TEST + "\n    ${t}=    Get Text    id=name\n    Should Contain    ${t}    test_data.csv"
    assert _made(code=code).endswith("Should Contain    ${t}    test_data.txt")


@pytest.mark.parametrize("line", ["    Should Exist    ${UPLOAD_FILE}", "    Log    ${UPLOAD_FILE}"])
def test_a_path_that_is_used_as_a_path_stays(line):
    code = _HEAD + _ROWS + _TEST + "\n" + line
    assert _made(code=code) == code


def test_without_a_plan_or_with_another_file_nothing_changes():
    code = _HEAD + _ROWS + _TEST
    assert example_upload(()) is None and make_upload_file(code, None) == code
    own = code.replace("test_data.csv", "customers.csv")
    assert _made(code=own) == own


def _identified(query: str, name: str, *more: dict, sent: list | None = None) -> dict:
    steps = [{"keyword": "New Page", "step_description": "Open the page", "value": "https://x.test/upload"},
             {"keyword": "Upload File By Selector", "step_description": f"Upload the file '{name}'", "element_description": "file input",
              "value": name}, *more]
    return identify_elements(steps, query, run_tool=lambda elements, *_, **__: (sent if sent is not None else []).extend(elements) or {})["steps"][1]


@pytest.mark.parametrize("name", ["sample.txt", "test.txt", "file.txt", "/tmp/sample.txt"])
def test_a_name_the_request_does_not_say_is_dropped(name):
    """The planner's own invention (28 Dec 2026): the test then makes its file."""
    sent = []
    step = _identified("Go to https://x.test/upload, upload a small text file and check that it says File Uploaded!", name, sent=sent)
    assert not step.get("value") and step["step_description"] == "Upload the file a txt file"
    assert (sent[0]["action"], sent[0]["value"]) == ("upload", name.split("/")[-1])  # the page still gets a file while we look
    assert example_upload([step]) == ("txt", "text/plain", "Example text")


def test_the_kind_of_a_dropped_name_stays():
    assert example_upload([_identified("Upload a table on https://x.test/upload", "sample.csv")])[0] == "csv"


@pytest.mark.parametrize("query, name, more", [
    ("Upload a PDF on https://x.test/upload", "document.pdf", ()),
    ("Upload my CV on https://x.test/upload", "my_cv.pdf", ()),
    ("Upload a profile picture on https://x.test/upload", "photo.jpg", ()),
    ("Upload 'data' on https://x.test/upload", "data.txt", ()),
    ("Upload report.txt on https://x.test/upload", "report.txt", ()),
    ("Upload C:\\docs\\Report.txt on https://x.test/upload", "C:\\docs\\Report.txt", ()),
    ("Upload my customers list on https://x.test/upload", "customers.csv", ()),
    ("Upload the file named test on https://x.test/upload", "test.txt", ()),
    ("Upload {{CV_FILE}} on https://x.test/upload", "{{CV_FILE}}", ()),
    ("Upload a file on https://x.test/upload and check its name", "sample.txt",
     ({"keyword": "Get Text", "step_description": "Check the name", "element_description": "file name", "value": "sample.txt"},)),
])
def test_a_name_of_the_request_stays(query, name, more):
    assert _identified(query, name, *more)["value"] == name
