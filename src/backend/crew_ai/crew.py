from crewai import Crew, Process
from src.backend.crew_ai.agents import RobotAgents
from pydantic import ValidationError
from src.backend.crew_ai.tasks import RobotTasks, PlanOutput, _extract_json_by_key
from src.backend.crew_ai.element_identification import identify_elements, extract_plan_url
from src.backend.crew_ai.llm_output_cleaner import LLMOutputCleaner
from src.backend.crew_ai.callbacks import get_crew_callbacks
from src.backend.core.url_utils import trim_address
from src.backend.core.workflow_metrics import WorkflowMetrics, count_tokens
from src.backend.crew_ai.llm_provider_routing import resolve_model_string
from datetime import datetime
from typing import Any, NamedTuple
from urllib.parse import urlsplit
import json
import os
import re
import time
import logging
import threading

logger = logging.getLogger(__name__)


class RunCrewResult(NamedTuple):
    """What run_crew() returns.

    A NamedTuple rather than a plain tuple so callers can read fields by name
    while every existing positional access keeps working. Members 0-4 are in
    their original order for exactly that reason; the additions are appended
    rather than inserted (change_waits, not_found, secret_fields, option_cells, plan_steps, page_counts, page_error, idle_enters,
    dialogs and write_again are more appended members).

    shared_llm sits last despite being the more useful handle: llm_monitor is
    index 4 in released code and in test assertions, and reordering to put the
    wrapper there would silently change what index 4 means.
    """

    output: Any                    # assembler CrewOutput
    crew: Any                      # the ASSEMBLER crew (delivered code + usage)
    optimization_metrics: Any      # None whenever OPTIMIZATION_ENABLED=False
    hint_metadata: Any
    llm_monitor: Any               # agents.llm._monitor — authoritative call count
    stage_metrics: dict            # {"planner": {...}, "assembler": {...}}
    shared_llm: Any                # the CleanedLLMWrapper itself, for get_workflow_usage()
    guardrail_attempts: dict       # the main crew's RobotTasks counter (assembly_output); live, write_again adds to it
    change_waits: tuple = ()       # F1: ({"read_locator", "action_locator"}, ...) — kept beside the steps
    not_found: tuple = ()          # elements without a working locator, with the cause — kept beside the steps
    secret_fields: tuple = ()      # #166: ((locator, NAME or None), ...) per plan typing step — kept beside the steps
    option_cells: tuple = ()       # Task 6: recorded dropdown option locators (Robot-escaped) the assembled test must hold
    plan_steps: tuple = ()         # the plan's steps with their locators, as the assembler got them, and the page's words
                                   # of a message (page_words) it did not get — for the rewrites and the gate's plan check
    page_counts: tuple = ()        # counts whose number the page does not show — kept beside the steps (_page_counts)
    page_error: int | None = None  # 404, 410 or 5xx when the test's first page answered that — kept beside the steps
    idle_enters: tuple = ()        # the fields in which the plan's Enter changed nothing on the page (own_steps.py)
    dialogs: tuple = ()            # questions of the page the plan does not answer — kept beside the steps (_unanswered_dialogs)
    write_again: Any = None        # () -> the assembler's TaskOutput: the same call as the first writing, for the gate

# CrewAI log file path and rotation settings
CREWAI_LOG_FILE = "logs/crewai.log.txt"  # CrewAI appends .txt to paths not ending in .json/.txt
CREWAI_LOG_MAX_BYTES = 50 * 1024 * 1024  # 50MB per file
CREWAI_LOG_BACKUP_COUNT = 9              # 9 backups = 450MB max

_log_rotation_lock = threading.Lock()


def _rotate_crewai_log():
    """Rotate crewai.log.txt if it exceeds the size limit.

    Thread-safe: guarded by _log_rotation_lock to prevent race conditions
    when multiple workflows trigger rotation simultaneously.

    CrewAI's output_log_file appends .txt to any path not ending in .json or .txt,
    so "logs/crewai.log" becomes "logs/crewai.log.txt". CREWAI_LOG_FILE reflects
    the actual filename CrewAI creates. We handle rotation manually before each
    crew.kickoff() call since CrewAI's FileHandler has no rotation support.

    Rotation scheme: crewai.log.txt -> crewai.log.txt.1 -> ... -> crewai.log.txt.9
    """
    try:
        with _log_rotation_lock:
            if not os.path.exists(CREWAI_LOG_FILE):
                return

            file_size = os.path.getsize(CREWAI_LOG_FILE)
            if file_size < CREWAI_LOG_MAX_BYTES:
                return

            logger.info(
                f"📂 Rotating {CREWAI_LOG_FILE} ({file_size / (1024*1024):.1f}MB exceeds "
                f"{CREWAI_LOG_MAX_BYTES / (1024*1024):.0f}MB limit)"
            )

            # Shift existing backups: .8 -> .9, .7 -> .8, ... , .1 -> .2
            for i in range(CREWAI_LOG_BACKUP_COUNT - 1, 0, -1):
                src = f"{CREWAI_LOG_FILE}.{i}"
                dst = f"{CREWAI_LOG_FILE}.{i + 1}"
                if os.path.exists(src):
                    if os.path.exists(dst):
                        os.remove(dst)
                    os.rename(src, dst)

            # Current log -> .1
            backup_path = f"{CREWAI_LOG_FILE}.1"
            if os.path.exists(backup_path):
                os.remove(backup_path)
            os.rename(CREWAI_LOG_FILE, backup_path)
            logger.info(f"📂 Rotated {CREWAI_LOG_FILE} -> {backup_path}")
    except OSError as e:
        logger.warning(f"📂 Log rotation skipped due to OS error: {e}")


# TLDs accepted as the final label of a bare hostname. Curated rather than
# exhaustive: accepting any TLD-shaped ending would mint domains out of
# filenames ("test.py" — .py is Paraguay's TLD).
_ALLOWED_TLDS = frozenset({
    "com", "in", "org", "net", "co", "io", "ai", "app", "dev", "tech",
    "uk", "us", "au", "ca", "de", "fr", "eu", "jp",
})

_FULL_URL_RE = re.compile(r'https?://[^\s]+', re.IGNORECASE)
_HOSTNAME_RE = re.compile(r'\b(?:[a-zA-Z0-9-]+\.)+[a-zA-Z]{2,}\b')


def extract_url_from_query(query: str) -> str | None:
    """
    Extract a URL from the user query, if one is actually present.

    Full URLs with protocol are returned as written. Bare dotted hostnames
    (example.com, portal.mycompany.co.uk) are returned as https://<hostname>
    when their final label is a known TLD; the whole hostname is captured so
    multi-label domains are never truncated to an earlier label.

    Returns None when the query names no URL. Never guesses: the result
    feeds metrics and the learning store's domain keys, where a fabricated
    domain poisons persistent state while None only means generic (unscoped)
    hints for this one run.
    """
    match = _FULL_URL_RE.search(query)
    if match:
        url = trim_address(match.group(0))
        logger.info(f"Extracted full URL from query: {url}")
        return url

    for candidate in _HOSTNAME_RE.finditer(query):
        hostname = candidate.group(0).lower()
        if hostname.rsplit('.', 1)[-1] in _ALLOWED_TLDS:
            url = f"https://{hostname}"
            logger.info(
                f"Extracted domain from query and constructed URL: {url}")
            return url

    logger.info("No URL in query; proceeding without domain scoping")
    return None


NO_SITE_MESSAGE = (
    'Your request names no website, so there is nowhere to search. Add the site to your request, '
    'for example: "Open https://en.wikipedia.org and search for robot framework tutorials".'
)

# A search-engine home host; the captured group is the word a query uses to ask for that engine.
_ENGINE_HOME_RE = re.compile(
    r"(?:www\.)?(?:(google)\.[a-z]{2,3}(?:\.[a-z]{2})?|(bing|duckduckgo)\.com|(?:search\.)?(yahoo)\.com)")
# Only an engine's front or results page counts; www.google.com/gmail/ or /maps is an app page, not a search page.
_ENGINE_PAGE_PATHS = frozenset({"", "/search", "/html"})


class NoSiteNamedError(Exception):
    """The request names no website (#225); its message is NO_SITE_MESSAGE."""


def names_no_site(plan_steps: list[dict], query: str) -> bool:
    """True when neither the request nor the plan names a site to open (#225).

    A site-less search sent to a search engine gets a CAPTCHA in a headless
    browser, so the run would fail silently. A plan URL
    still counts as "no site" when it is an engine front page or results page the user never named
    ("Open Google and search ..." names one; mail.google.com is not a home).
    """
    if extract_url_from_query(query) is not None:
        return False
    plan_url = extract_plan_url(plan_steps)  # without the query: the plan alone
    if plan_url is None:
        return True
    # The browser service completes a missing scheme, so "www.google.com" is a home too.
    try:
        parts = urlsplit(plan_url if "://" in plan_url else "//" + plan_url)
        host = parts.hostname or ""
    except ValueError:  # e.g. "http://[x": an unparsable URL is not an engine home
        return False
    match = _ENGINE_HOME_RE.fullmatch(host)
    if match is None or parts.path.rstrip("/").lower() not in _ENGINE_PAGE_PATHS:
        return False
    engine_word = next(group for group in match.groups() if group)
    return re.search(rf"\b{engine_word}\b", query, re.IGNORECASE) is None


def _validated_plan_steps(raw_steps: list) -> list:
    """Re-validate fallback-path steps through PlanOutput.

    The pydantic path is already validated by CrewAI's converter; the
    json_dict/raw fallbacks hand back dicts exactly as the LLM emitted them —
    key drift (a hallucinated 'locator', a missing 'keyword', a numeric
    'value') must fail HERE, before the browser call is paid for, not
    mid-merge after it. Same outcome as a planner task failure.
    """
    try:
        return list(PlanOutput(steps=raw_steps).steps)
    except ValidationError as e:
        raise ValueError(f"Planner output failed validation: {e}") from e


def _extract_plan_steps(task_output) -> list:
    """Extract the planned steps from the planner task's output.

    Prefers the already-validated pydantic model (the normal path — CrewAI's
    converter ran during kickoff), then json_dict, then the same raw-JSON
    extraction the guardrails use. Raises when nothing parses or validates:
    with no plan there is nothing to identify or assemble, so failing the
    workflow here is correct (same outcome as a planner task failure).
    """
    pydantic_output = getattr(task_output, "pydantic", None)
    steps = getattr(pydantic_output, "steps", None)
    if steps is not None:
        return list(steps)

    json_dict = getattr(task_output, "json_dict", None)
    if isinstance(json_dict, dict) and isinstance(json_dict.get("steps"), list):
        return _validated_plan_steps(json_dict["steps"])

    raw = getattr(task_output, "raw", "") or ""
    extracted = _extract_json_by_key(raw, "steps", "PlanOutput")
    if extracted:
        parsed_steps = json.loads(extracted).get("steps")
        if isinstance(parsed_steps, list):
            return _validated_plan_steps(parsed_steps)

    raise ValueError("Planner output contained no parsable steps")


def _raise_salvage_give_up(llm) -> None:
    """Raise the provider error that ended this stage's salvage call, if one did.

    crewai 1.15 swallows the Converter's give-up and keeps the agent's raw answer
    (crewai/utilities/converter.py ~421-431), so the stage's own "no output" error
    would hide a timeout or a 503 behind a parse message. The wrapper still holds
    the original litellm exception, with its W5 retry report, when its last call was
    such a salvage (`_salvage_give_up`); raising that same object lets
    workflow_service give the plain provider sentence.
    """
    give_up = getattr(llm, "_salvage_give_up", None)
    if give_up is not None:
        raise give_up[1]


def run_crew(query: str, model_provider: str, model_name: str, workflow_id: str = "", progress_queue=None, org_id: str | None = None):
    """
    Initializes and runs the CrewAI crew to generate Robot Framework test code.

    Args:
        query: User's natural language test description
        model_provider: "local", "gemini", "vertex" or "openrouter"
        model_name: Model identifier
        workflow_id: Unique workflow identifier for metrics tracking

    Architecture Note:
    - Popup handling is done contextually by BrowserUse agents, not as a separate step.
    - Library context comes from settings.ROBOT_LIBRARY (browser-only since Task 11/E8).
    - Optimization system (pattern learning, ChromaDB) can be enabled via OPTIMIZATION_ENABLED config.
    """
    # Load library context based on configuration
    from src.backend.core.config import settings
    from src.backend.crew_ai.library_context import (
        assembler_base_context,
        get_library_context,
    )

    logger.info(f"🔧 Loading library context for: {settings.ROBOT_LIBRARY}")
    library_context = get_library_context(settings.ROBOT_LIBRARY)
    logger.info(
        f"✅ Loaded {library_context.library_name} context with dynamic keywords")

    # Initialize metrics for optimization tracking
    optimization_metrics = None
    query_url = None
    if settings.OPTIMIZATION_ENABLED:
        # Extracted ONCE and reused by the hint lookups below: the metrics
        # row's domain and the domain-scoped hints must agree, and a second
        # call is pure overhead (regex re-scan + a duplicate log line).
        query_url = extract_url_from_query(query)
        # Create a temporary metrics object for tracking optimization metrics
        # This will be merged with the main workflow metrics later
        optimization_metrics = WorkflowMetrics(
            workflow_id=workflow_id or "temp",
            timestamp=datetime.now(),
            url=query_url,
            total_llm_calls=0,
            total_cost=0.0,
            execution_time=0.0
        )
    
    # Initialize optimization system if enabled
    smart_provider = None
    baseline_context_tokens = 0
    optimized_context_tokens = 0
    
    # Build the LiteLLM-routable model string for token counting.
    # Must match what get_llm() produces so LiteLLM looks up the right
    # entry in its model cost database (gemini/ vs vertex_ai/ have separate pricing).
    # Delegates to resolve_model_string() so any new provider added to
    # PROVIDER_PREFIXES is picked up here automatically.
    token_model = resolve_model_string(model_provider, model_name)
    
    hint_metadata = {}
    feedback_loop = None

    if settings.OPTIMIZATION_ENABLED:
        try:
            logger.info("🚀 Optimization system enabled - initializing components")
            from src.backend.crew_ai.optimization import (
                get_keyword_vector_store,
                QueryPatternMatcher,
                SmartKeywordProvider,
                ContextPruner,
                reconcile_selection_traces,
            )

            # Get learning execution_memory from FeedbackLoop singleton
            # Must be initialized BEFORE QueryPatternMatcher and SmartKeywordProvider
            learning_em = None
            try:
                from src.backend.crew_ai.optimization.learning_registry import (
                    get_feedback_loop,
                )
                feedback_loop = get_feedback_loop()
                if feedback_loop is not None:
                    learning_em = feedback_loop.execution_memory
                    logger.info("✅ Learning execution_memory obtained from FeedbackLoop singleton")
                else:
                    logger.warning("⚠️ FeedbackLoop unavailable — learning hints will be disabled")
            except Exception as e:
                logger.warning(f"⚠️ Learning DB init failed: {e}")
                logger.warning("   Learning hints will be disabled")

            # Initialize the pgvector keyword store and pattern matcher.
            # FeedbackLoop.__init__() already created its own KeywordVectorStore
            # and QueryPatternMatcher internally. Reuse those instances when
            # available to avoid opening a second store and loading the fastembed
            # ONNX model a second time.
            _fl_pattern_learner = (
                getattr(feedback_loop, "pattern_learner", None)
                if feedback_loop is not None else None
            )
            _fl_chroma_store = (
                getattr(_fl_pattern_learner, "chroma_store", None)
                if _fl_pattern_learner is not None else None
            )

            if _fl_chroma_store is not None:
                vector_store = _fl_chroma_store
                pattern_matcher = _fl_pattern_learner
                logger.info(
                    "✅ Reusing FeedbackLoop's ChromaDB client and pattern matcher "
                    "(avoids double ONNX model load)"
                )
            else:
                # Shared process-wide store (NOT a per-workflow instance: each
                # KeywordVectorStore owns a connection pool, and per-run pools
                # were never closed — leaking connections until Postgres hit
                # max_connections and took auth down with it).
                vector_store = get_keyword_vector_store()
                pattern_matcher = QueryPatternMatcher(
                    chroma_store=vector_store
                )

            # Ensure keyword collection is ready (auto-rebuild if version mismatch).
            # Called regardless of whether we reused FeedbackLoop's store — the
            # FeedbackLoop never calls ensure_collection_ready itself.
            vector_store.ensure_collection_ready(library_context.library_name)
            
            # Initialize context pruner if enabled
            context_pruner = None
            if settings.OPTIMIZATION_CONTEXT_PRUNING_ENABLED:
                try:
                    logger.info("🔍 Initializing context pruner...")
                    context_pruner = ContextPruner()
                    logger.info("✅ Context pruner initialized")
                except Exception as e:
                    logger.warning(f"⚠️ Failed to initialize context pruner: {e}")
                    logger.warning("   Context pruning will be disabled")

            # Initialize smart keyword provider with metrics + learning DB
            smart_provider = SmartKeywordProvider(
                library_context=library_context,
                pattern_matcher=pattern_matcher,
                vector_store=vector_store,
                context_pruner=context_pruner,
                pruning_enabled=settings.OPTIMIZATION_CONTEXT_PRUNING_ENABLED,
                pruning_threshold=settings.OPTIMIZATION_CONTEXT_PRUNING_THRESHOLD,
                metrics=optimization_metrics,
                execution_memory=learning_em,
                nl_engine=feedback_loop.nl_engine if feedback_loop is not None else None,
                org_id=org_id,
            )
            
            # Baseline = the text the assembler gets without learned context
            # (owner, 2026-10-16).
            baseline_context = assembler_base_context(library_context)
            baseline_context_tokens = count_tokens(baseline_context, token_model)
            
            # Optimized context for the assembler; hints for BOTH agents.
            # URL extracted once, passed to all agents for domain-scoped hints.
            # The planner call is hints_only: its agent ships static minimal
            # context by design (RobotAgents has no planner context slot), so
            # building Tier-1/2 context for it was dead weight — a vector
            # search + keyword-doc fetches per run for a string nothing read,
            # plus a phantom "Planner=N tokens" context-size log.
            logger.info("🎯 Generating optimized contexts...")
            planner_result = smart_provider.get_agent_context(
                query, "planner", url=query_url, hints_only=True)
            assembler_result = smart_provider.get_agent_context(
                query, "assembler", url=query_url)

            assembler_context = assembler_result.context

            # Capture hint metadata for FeedbackLoop integration
            # count = injected (budget-capped), available = found before cap
            # nl_injected_ids = union of NL hint IDs across all agents;
            # any hint that reached any agent could have shaped the output.
            all_nl_ids = sorted(
                set(planner_result.nl_injected_ids)
                | set(assembler_result.nl_injected_ids)
            )
            hint_metadata = {
                "agents": {
                    "planner":   {"count": planner_result.hints_count,   "available": planner_result.hints_available,   "sources": planner_result.hint_sources},
                    "assembler": {"count": assembler_result.hints_count, "available": assembler_result.hints_available, "sources": assembler_result.hint_sources},
                },
                "nl_injected_ids": all_nl_ids,
            }
            # R7 holdout flag for this workflow. smart_provider.was_holdout is
            # True only when the coin came up AND hints were actually
            # available to suppress; re-confirming total available > 0 keeps
            # a coin flip on a hint-less (Cat A) workflow out of Cat C.
            total_hints_available = sum(
                r["available"] for r in hint_metadata["agents"].values()
            )
            hint_metadata["was_holdout"] = (
                smart_provider.was_holdout and total_hints_available > 0
            )
            total_hints = sum(r["count"] for r in hint_metadata["agents"].values())
            if total_hints > 0:
                logger.info(f"📚 Learning hints injected: {hint_metadata}")

            # N3 (F2c): fold the per-agent NL selection traces into one record
            # keyed by hint_id, injected-wins against the SAME union attribution
            # credits (all_nl_ids). Observability only — never mutates all_nl_ids.
            # Attached AFTER the log above so the per-candidate trace can't bloat
            # it; the helper is fully defensive (None on any error).
            hint_metadata["selection_trace"] = reconcile_selection_traces(
                [planner_result.selection_trace,
                 assembler_result.selection_trace],
                all_nl_ids,
            )

            # Build hint_context for task-level injection
            hint_context = {}
            if planner_result.hint_text:
                hint_context["planner"] = planner_result.hint_text
            if assembler_result.hint_text:
                hint_context["assembler"] = assembler_result.hint_text

            # Calculate total optimized tokens (assembler only — the planner
            # ships no optimized context, so there is nothing to count)
            assembler_tokens = count_tokens(assembler_context, token_model)
            optimized_context_tokens = assembler_tokens  # For backward compatibility metric

            logger.info(f"📊 Context size: Assembler={assembler_tokens} tokens")
            
            # Track context reduction (using assembler as reference)
            if optimization_metrics:
                optimization_metrics.track_context_reduction(
                    baseline=baseline_context_tokens,
                    optimized=optimized_context_tokens
                )
                pct = optimization_metrics.context_reduction['reduction_percentage']
                direction = "reduction" if pct >= 0 else "increase"
                logger.info(
                    f"📊 Context change (assembler): {baseline_context_tokens} -> {optimized_context_tokens} tokens "
                    f"({abs(pct):.1f}% {direction})"
                )
            
            logger.info("✅ Optimization system initialized successfully for ALL agents")
            if feedback_loop is not None:
                feedback_loop._optimization_init_ok = True
            
        except Exception as e:
            logger.error(f"❌ Failed to initialize optimization system: {e}")
            logger.warning("⚠️ Falling back to baseline behavior (base library text, no learned context)")
            assembler_context = None
            smart_provider = None
            optimization_metrics = None
            hint_context = {}
            hint_metadata = {}    # prevent corrupted-shape leakage downstream
            if feedback_loop is not None:
                feedback_loop._optimization_init_failures += 1
                feedback_loop._optimization_init_ok = False
    else:
        logger.info("ℹ️ Optimization system disabled (OPTIMIZATION_ENABLED=False)")
        assembler_context = None
        hint_context = {}

    # Initialize agents and tasks with library context and workflow_id
    agents = RobotAgents(
        model_provider,
        model_name,
        library_context,
        assembler_context=assembler_context,
    )
    tasks = RobotTasks(library_context, hint_context=hint_context)

    # Label every LiteLLM call with this run so its llm_traces row is
    # attributable — and, crucially, so bench detach_run can delete it
    # (DELETE ... WHERE workflow_id = %s cannot match NULL). Both wrappers:
    # they share _monitor and _token_usage but not additional_params.
    agents.llm.set_workflow_id(workflow_id)
    agents.planner_llm.set_workflow_id(workflow_id)

    # Task 16 pipeline: two single-task kickoffs around a deterministic Python
    # stage — Planner (LLM) → element_identification (plain Python + ONE
    # batch_browser_automation call) → Assembler (LLM). The element-identifier
    # LLM agent was deleted: its whole job (which steps need locators, the URL,
    # element specs, the batch call, copying the locator contract onto steps)
    # was mechanical rule-following, now code. The CrewAI LLM validator agent
    # was removed earlier in favour of the deterministic `robot --dryrun` gate
    # (see src/backend/services/dryrun_service.py). Delivered code comes from
    # the assembler crew's tasks[-1].
    step_planner_agent = agents.step_planner_agent()

    plan_steps = tasks.plan_steps_task(step_planner_agent, query)

    # Register real-time progress event routing (no-op when progress_queue is
    # None). The assembler task is registered later (register_task) — it can
    # only be built after the element stage, since its description embeds the
    # merged steps. Stage indices stay 0/1/2: index 1 is the python stage,
    # which pushes its own events via push_stage_progress.
    if progress_queue is not None:
        from src.backend.crew_ai.progress_events import (
            register_workflow,
            register_task,
            unregister_workflow,
            push_stage_progress,
        )
        register_workflow(workflow_id, progress_queue, {str(plan_steps.id): 0})

    # Rotate crewai.log if it exceeds size limit (before creating the Crews)
    _rotate_crewai_log()

    # step_callback is always None on crewai 1.15: the Flow AgentExecutor fires
    # it only from its tool-calling branches and both our agents are tool-less.
    # crewai_steps.log carries [TASK DONE] entries; per-LLM-call latency lives
    # in llm_traces.duration_ms.
    step_callback, task_callback = get_crew_callbacks(llm=agents.llm)

    def _make_crew(agent, task):
        return Crew(
            agents=[agent],
            tasks=[task],
            process=Process.sequential,
            verbose=settings.CREWAI_VERBOSE,
            output_log_file=CREWAI_LOG_FILE,
            step_callback=step_callback,
            task_callback=task_callback,
            embedder=None,  # Disable automatic knowledge/embedding system
        )

    planner_crew = _make_crew(step_planner_agent, plan_steps)

    logger.info("🚀 Starting CrewAI workflow execution...")
    logger.info("🔄 2-agent pipeline (planner → deterministic element stage → assembler)")
    logger.info(
        f"📊 LLM Output Cleaner Status: {agents.llm._monitor.get_stats()}")

    try:
        try:
            planner_crew.kickoff()
            try:
                plan_step_dicts = _extract_plan_steps(plan_steps.output)
            except ValueError:
                _raise_salvage_give_up(agents.planner_llm)
                raise
            if names_no_site(plan_step_dicts, query):
                logger.info("🛑 Request names no website; stopping before element identification (#225)")
                raise NoSiteNamedError(NO_SITE_MESSAGE)

            # ── Deterministic element stage (Task 16) ──
            # ONE batch tool call, full contract merged onto the steps; tool
            # error or found:false degrade to the Assembler's placeholder
            # path inside identify_elements — it never raises for those.
            on_progress = None
            if progress_queue is not None:
                on_progress = (lambda progress, message:
                               push_stage_progress(workflow_id, message, progress))
            stage_started = time.time()
            identification = identify_elements(
                plan_step_dicts, query, on_progress=on_progress)
            logger.info(
                "⏱️ Deterministic element stage finished in %.1fs — %s",
                time.time() - stage_started, identification["summary"],
            )

            steps_json = json.dumps({"steps": identification["steps"]})

            def write_test():
                """One writing of the test from this plan and these elements: (its CrewOutput, its crew).

                Called here, and once more by the dryrun gate when no repair could mend the test (write_again).
                A new agent, task and crew each time (crewai keeps an answer and a retry count on them), on the
                run's own LLM wrapper, so its calls and tokens stay in the workflow's one count.
                """
                code_assembler_agent = agents.code_assembler_agent()
                assemble_code = tasks.assemble_code_task(code_assembler_agent, steps_json)
                if progress_queue is not None:
                    register_task(workflow_id, str(assemble_code.id), 2)  # does nothing once the workflow is unregistered

                assembler_crew = _make_crew(code_assembler_agent, assemble_code)
                # Name the stage the next task callback belongs to, and restart its
                # clock: the deterministic element stage above ran between the two
                # kickoffs and is not the assembler's time. Declared here rather
                # than inferred from the agent's role — this is the only place that
                # knows which kickoff is about to run.
                task_callback.mark_stage("assembler")
                try:
                    result = assembler_crew.kickoff()
                except Exception:
                    task_callback.record_stage()  # no task callback fires, but the time and the tokens are spent
                    raise
                # No validated AssemblyOutput: the guardrail hands every export a {"code": ...}
                # object, so its code is not a string and extract_and_normalize_robot_code will
                # refuse it. A provider give-up behind that is the reason to report.
                if assemble_code.output.pydantic is None:
                    _raise_salvage_give_up(agents.llm)
                return result, assembler_crew

            result, assembler_crew = write_test()

            logger.info("✅ CrewAI workflow completed successfully")
            logger.info("🏁 Crew execution finished")
            # agents.llm._monitor is the authoritative call count: incremented once per
            # CleanedLLMWrapper.call() invocation, scoped to this workflow only.
            # (The planner has its own wrapper instance since Task 22, but it
            # aliases agents.llm's _monitor AND _token_usage — see
            # RobotAgents.__init__ — so the monitor and the assembler crew's
            # calculate_usage_metrics(), which reads the shared accumulator once
            # for its single agent, cover both stages together.)
            logger.info(f"📊 Final LLM Stats: {agents.llm._monitor.get_stats()}")

            # NOTE: Pattern learning is NOT done here!
            # Learning should only happen AFTER test execution succeeds (test_status == "passed")
            # This ensures we only learn from validated, working code.
            # The learning is triggered in workflow_service.py after Docker execution completes successfully.

            # Return optimization metrics separately (Crew object doesn't allow dynamic attributes)
            if optimization_metrics:
                logger.info("📊 Optimization metrics collected")

            # Progress intentionally caps at 80 here (TaskCompleted for the Code
            # Assembler — the last crew task — maps to 80 in progress_events.py).
            # The terminal 100% is NO LONGER pushed here: it now belongs to the
            # deterministic dryrun gate in workflow_service.run_agentic_workflow,
            # which runs AFTER this returns. Pushing 100% here would hide the
            # progress bar (frontend hides at >=100%) while the gate is still
            # verifying/repairing. See dryrun_service.validate_and_repair (prog-2).

            # The ASSEMBLER crew is returned: workflow_service reads delivered
            # code from its tasks[-1].output and usage metrics from it (the
            # shared _token_usage accumulator covers both kickoffs).
            return RunCrewResult(
                result, assembler_crew, optimization_metrics, hint_metadata,
                agents.llm._monitor, task_callback.stage_metrics, agents.llm,
                tasks.guardrail_attempts,
                tuple(identification.get("change_waits") or ()),
                tuple(identification.get("not_found") or ()),
                tuple(identification.get("secret_fields") or ()),
                tuple(identification.get("option_cells") or ()),
                tuple(identification.get("plan_steps") or identification.get("steps") or ()),
                tuple(identification.get("page_counts") or ()),
                identification.get("page_error"),
                tuple(identification.get("idle_enters") or ()),
                tuple(identification.get("dialogs") or ()),
                lambda: write_test()[1].tasks[-1].output,
            )

        except NoSiteNamedError:  # a user-input stop, already logged at INFO: not a workflow failure
            raise
        except Exception as e:
            error_msg = str(e)

            # Check if this is a formatting error that slipped through
            if LLMOutputCleaner.is_formatting_error(error_msg):
                logger.error("❌ LLM formatting error detected despite cleaning!")
                logger.error(f"   Error: {error_msg[:200]}...")
                logger.error(
                    f"   This indicates the cleaning logic needs improvement")
                agents.llm._monitor.log_formatting_error(was_recovered=False)
            else:
                logger.error(f"❌ CrewAI workflow failed: {error_msg[:200]}...")

            logger.info(
                f"📊 LLM Stats at failure: {agents.llm._monitor.get_stats()}")
            raise

    finally:
        if progress_queue is not None:
            unregister_workflow(workflow_id)
