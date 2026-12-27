"""
Unit tests for the no-site stop in src.backend.crew_ai.crew (issue #225).

A request that names no website used to be sent to google.com by the planner;
Google answered with a CAPTCHA and the test failed silently. run_crew now
stops right after the planner, before identify_elements, with NO_SITE_MESSAGE.

Covers:
  - names_no_site() on the owner's 12 cases (query, plan, expected), plus a
    scheme-less engine home the planner can emit ("www.google.com"); engine
    paths other than the front/results pages (/gmail, /maps) do not stop
  - run_crew raises NoSiteNamedError with the exact message and never calls
    identify_elements or the assembler

Depends on: src.backend.crew_ai.crew, tests.test_crew_ai.test_crew_run helpers.
"""

import logging
from contextlib import ExitStack
from unittest.mock import MagicMock, patch

import pytest

from src.backend.crew_ai.crew import NO_SITE_MESSAGE, NoSiteNamedError, names_no_site
from tests.test_crew_ai.test_crew_run import _make_agents_mock, _make_tasks_mock

_SEARCH_QUERY = "Search for robot framework tutorials and get the title of the first result"


def _plan(url: str | None = None, keyword: str = "New Page") -> list[dict]:
    """A search plan; the navigation step is left out when url is None."""
    steps = [] if url is None else [{"keyword": keyword, "value": url}]
    return steps + [
        {"keyword": "Fill Text", "element_description": "search box", "value": "shoes"},
        {"keyword": "Get Text", "element_description": "first result title"},
    ]


@pytest.mark.parametrize("query, plan, expected", [
    pytest.param(_SEARCH_QUERY, _plan("https://www.google.com"), True, id="01-google-default"),
    pytest.param(_SEARCH_QUERY, _plan(), True, id="02-no-navigation"),
    pytest.param(_SEARCH_QUERY, [], True, id="03-empty-plan"),
    pytest.param("Go to Wikipedia and search for Agentic AI",
                 _plan("https://www.wikipedia.org"), False, id="04-named-site-no-dot"),
    pytest.param("Open flipkart and search for shoes and then get the first product name",
                 _plan("https://www.flipkart.com"), False, id="05-flipkart"),
    pytest.param("Open Google and search for robot framework",
                 _plan("https://www.google.com"), False, id="06-google-asked-for"),
    pytest.param("Open https://the-internet.herokuapp.com/login and log in",
                 _plan(), False, id="07-url-in-query"),
    pytest.param("Search Gmail for invoices",
                 _plan("https://mail.google.com"), False, id="08-google-subdomain-not-home"),
    pytest.param("Search for shoes", _plan("https://www.google.co.in"), True, id="09-google-country-tld"),
    pytest.param("Search for shoes", _plan("https://duckduckgo.com"), True, id="10a-duckduckgo-unasked"),
    pytest.param("Search DuckDuckGo for shoes",
                 _plan("https://duckduckgo.com"), False, id="10b-duckduckgo-asked-for"),
    pytest.param("Search for shoes", _plan("https://www.bing.com/", keyword="Go To"), True, id="11-bing-go-to"),
    pytest.param("The quick brown fox jumps over the lazy dog",
                 _plan("https://www.google.com"), True, id="12-non-search-prose"),
    pytest.param("Search for shoes", _plan("www.google.com"), True, id="13-scheme-less-engine-home"),
    pytest.param("Search for shoes", _plan("http://[google.com"), False, id="14-unparsable-plan-url"),
    pytest.param("Open Gmail and search for invoices",
                 _plan("https://www.google.com/gmail/"), False, id="15-google-gmail-path-not-engine-page"),
    pytest.param("Find coffee shops near me on the map",
                 _plan("https://www.google.com/maps"), False, id="16-google-maps-path-not-engine-page"),
    pytest.param("Find coffee shops near me on the map",
                 _plan("www.google.com/maps"), False, id="17-scheme-less-maps-path"),
    pytest.param(_SEARCH_QUERY, _plan("https://www.google.com/search?q=robot+framework+tutorials"), True,
                 id="18-google-results-page"),
    pytest.param(_SEARCH_QUERY, _plan("https://www.google.com/search/"), True,
                 id="19-google-results-trailing-slash"),
    pytest.param(_SEARCH_QUERY, _plan("https://www.google.com/"), True, id="20-google-front-page-slash"),
    pytest.param(_SEARCH_QUERY, _plan("https://www.bing.com/search?q=x"), True, id="21-bing-results-page"),
    pytest.param(_SEARCH_QUERY, _plan("https://duckduckgo.com/html/?q=x"), True, id="22-duckduckgo-html-page"),
    pytest.param(_SEARCH_QUERY, _plan("https://search.yahoo.com/search?p=x"), True, id="23-yahoo-results-page"),
])
def test_names_no_site(query, plan, expected):
    assert names_no_site(plan, query) is expected


def _run_no_site_crew():
    """run_crew on a no-site query with a google plan; returns (error, identify, tasks, Crew) mocks."""
    agents_mock = _make_agents_mock()
    tasks_mock, plan_task, _ = _make_tasks_mock()
    plan_task.output.pydantic.steps = _plan("https://www.google.com")
    mock_settings = MagicMock()
    mock_settings.OPTIMIZATION_ENABLED = False
    mock_settings.ROBOT_LIBRARY = "browser"
    mock_settings.MAX_AGENT_ITERATIONS = 3

    with ExitStack() as stack:
        mock_crew_cls = stack.enter_context(patch("src.backend.crew_ai.crew.Crew"))
        stack.enter_context(patch("src.backend.crew_ai.crew.RobotAgents", return_value=agents_mock))
        stack.enter_context(patch("src.backend.crew_ai.crew.RobotTasks", return_value=tasks_mock))
        mock_identify = stack.enter_context(patch("src.backend.crew_ai.crew.identify_elements"))
        stack.enter_context(patch("src.backend.crew_ai.crew.get_crew_callbacks",
                                  return_value=(MagicMock(), MagicMock())))
        stack.enter_context(patch("src.backend.crew_ai.crew._rotate_crewai_log"))
        stack.enter_context(patch("src.backend.crew_ai.library_context.get_library_context",
                                  return_value=MagicMock(library_name="Browser")))
        stack.enter_context(patch("src.backend.core.config.settings", mock_settings))

        from src.backend.crew_ai.crew import run_crew
        with pytest.raises(NoSiteNamedError) as raised:
            run_crew(_SEARCH_QUERY, "gemini", "gemini-2.5-flash")

    return raised.value, mock_identify, tasks_mock, mock_crew_cls


def test_run_crew_stops_before_element_identification():
    error, mock_identify, tasks_mock, mock_crew_cls = _run_no_site_crew()

    assert str(error) == (
        'Your request names no website, so there is nowhere to search. Add the site to your request, '
        'for example: "Open https://en.wikipedia.org and search for robot framework tutorials".'
    )
    assert NO_SITE_MESSAGE == str(error)
    mock_identify.assert_not_called()
    tasks_mock.assemble_code_task.assert_not_called()
    assert mock_crew_cls.return_value.kickoff.call_count == 1  # the planner only


def test_the_no_site_stop_logs_no_error(caplog):
    """A user-input stop is not a workflow failure: no ERROR line from the crew module."""
    with caplog.at_level(logging.INFO, logger="src.backend.crew_ai.crew"):
        _run_no_site_crew()

    crew_records = [r for r in caplog.records if r.name == "src.backend.crew_ai.crew"]
    assert any("names no website" in r.getMessage() for r in crew_records)  # control: capture works
    assert [r.getMessage() for r in crew_records if r.levelno >= logging.ERROR] == []
