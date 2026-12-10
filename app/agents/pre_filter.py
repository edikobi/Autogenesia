# app/agents/pre_filter.py
"""
Pre-filter Agent - Selects top N most relevant AST chunks for analysis.

UPDATED LOGIC:
- Loads ACTUAL CODE for each chunk from semantic index
- Sends code to DeepSeek for analysis (not just metadata)
- DeepSeek sees real code and selects best 5 chunks
- Applies 75k token limit (whole chunks only, no splitting)
- At least 1 chunk must reach Orchestrator

Supports both regular and compressed semantic indexes.
"""

from __future__ import annotations
import json
import logging
import re
import sys
import time
import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import List, Dict, Any, Optional, Callable
from enum import Enum
from app.tools.tool_definitions import ORCHESTRATOR_TOOLS
from app.tools.tool_executor import ToolExecutor, parse_tool_call
from app.tools.dependency_manager import list_installed_packages_tool
from app.llm.api_client import call_llm_with_tools, call_llm
from app.agents.plan_state import PLAN_MARKER, PLAN_DIFF_MARKER  # noqa: F401
# from app.agents.plan_state import PLAN_MARKER, PLAN_DIFF_MARKER
from app.llm.prompt_templates import (
    _build_prefilter_analysis_system_prompt_normal,
    _build_prefilter_analysis_system_prompt_advanced,
    _build_prefilter_analysis_user_prompt,
    _build_prefilter_planning_system_prompt
)


from config.settings import cfg
from app.services.project_map_builder import get_project_map_for_prompt
from app.utils.token_counter import TokenCounter

_NEW_PLAN_SESSION_OVERRIDE = """NEW PLAN SESSION — FINAL OUTPUT POLICY

This policy applies when force_new_plan=True. It OVERRIDES any older or generic wording that only says "always enclose the plan in ###Plan##### markers" by clarifying that this new-session mode requires exactly one COMPLETE full-rewrite block.

REQUIRED OUTPUT FOR THIS MODE:
- Produce a FULL REWRITE only.
- The full rewrite MUST use a COMPLETE ###Plan##### ... ###Plan##### marker pair (both the opening and the closing marker must be present).
- Diff-only responses (a line-numbered unified diff instead of a full plan) MUST NOT be produced in this mode and will be rejected.
- Do NOT rely on, quote, or reference any previous physical plan, any previous session plan, or any numbered previous-plan section. None of these are provided in this mode; the new plan must stand on its own.

PHYSICAL PLAN LIFECYCLE (unchanged):
- Prompt construction does NOT delete, reset, or touch the existing physical plan file (.ai-agent/current_plan.md).
- The physical old plan is replaced ONLY when plan_state.commit_plan(...) successfully commits a new valid plan.
- If your response is invalid (diff-only, empty, or unreadable), no partial write occurs and the previous canonical plan stays exactly as it was.

CONSISTENCY WITH FINAL USER INSTRUCTION:
- In this mode the final user instruction about ###Plan##### markers is CONSISTENT WITH this policy (it is NOT overridden by it): exactly one COMPLETE ###Plan##### ... ###Plan##### pair is required. Diff-only output is rejected.

OUTPUT REQUIREMENT:
- Exactly one complete full-rewrite block:

###Plan#####
<complete, self-contained new plan — no line-number prefixes, no diff markers>
###Plan#####

- The plan body MUST NOT contain the markers themselves, 'NNNN|' line-number prefixes, or '@@' hunk headers.
"""

_PLAN_REVISION_CONTRACT_OVERRIDE = """PLAN REVISION CONTRACT — FINAL RESPONSE POLICY

THIS SECTION EXPLICITLY OVERRIDES EARLIER OR GENERIC FINAL WORDING THAT DEMANDS ONLY ###Plan##### MARKERS.
When a previous canonical plan version exists, your FINAL response must be EXACTLY ONE valid output according to this revision contract:

OPTION A — FULL REWRITE (always allowed):
###Plan#####
<complete, self-contained revised plan — no line-number prefixes, no diff markers>
###Plan#####

OPTION B — DIFF-ONLY revision (optional):
###PlanDiff#####
--- vN
+++ vN+1
@@ -1,4 +1,5 @@
 first context line
 second context line
 
-literally removed line
+added line
+another added line
###PlanDiff#####

IF BOTH a valid full ###Plan##### block and a valid ###PlanDiff##### block are present, the FULL REWRITE WINS.

NEUTRALISATION OF EARLIER MARKERS-ONLY WORDING:
- In this revision mode, the earlier base-prompt wording «You must ENCLOSE your plan with the marker ###Plan##### … This is MANDATORY» applies ONLY to OPTION A (full rewrite). OPTION B (a diff-only ###PlanDiff##### response) is explicitly permitted and contains no ###Plan##### markers.
- The final user instruction «Enclose it within ###Plan##### markers» is likewise superseded for OPTION B: a diff-only ###PlanDiff##### response is permitted.

DIFF SYNTAX (must match app/agents/plan_diff_contract.json):
- Optional '--- vN' / '+++ vN+1' lines are allowed ONLY before the first hunk or between completed hunks when the next significant line is an '@@' header.
- Hunk headers use: @@ -start,count +new_start,new_count @@
- Body prefixes MUST start at column 0: a single leading space for context, '-' for removal, '+' for addition.
- The ONLY allowed leading space in a body line is the single context prefix.
- No visual indentation in examples.
- No 'NNNN|' line-number prefixes in diff body lines.
- No raw 'NNNN|' prefixes, markers, or '@@' lines are to be forwarded downstream.

DOWNSTREAM BEHAVIOUR (unchanged):
- app/agents/plan_state.parse_plan_response remains the canonical parser (it resolves either a full rewrite or a diff).
- Downstream consumers receive the LATEST canonical plan body only — never raw diff blocks (no markers, no '@@' headers, no 'NNNN|' prefixes).
- Invalid diff responses produce NO partial write; the previous canonical plan stays intact.
- The canonical plan is physically replaced only after a successful commit_plan(...) call.

CORRECTED DIFF SYNTAX (HIGHEST PRECEDENCE):
- Visually indented examples in earlier sections are illustrative only and MUST NOT be reproduced literally.
- Final diff prefixes MUST be at column 0: ' ' (context), '-' (removal), '+' (addition); '@@' hunk headers and '--- vN' / '+++ vN+1' lines are also at column 0.
- Each hunk header '@@ -start,old_count +new_start,new_count @@' MUST reflect the ACTUAL body-line counts: old_count equals the number of context+removal body lines, new_count equals the number of context+addition body lines.
- Context lines MUST be copied from the numbered previous plan WITHOUT the 'NNNN|' numbered prefix, byte-for-byte.
- If BOTH a full rewrite and a diff are present, the FULL REWRITE still wins.
- The canonical file changes only after a successful commit_plan; no partial writes for invalid responses.
"""

logger = logging.getLogger(__name__)


def _find_prefilter_project_python(project_dir: str) -> Optional[str]:
    """Return Python from a venv inside project_dir only."""
    project_path = Path(project_dir).resolve()
    venv_names = ("venv", ".venv", "env", ".env")
    
    for name in venv_names:
        venv_dir = project_path / name
        if not (venv_dir.is_dir() and (venv_dir / "pyvenv.cfg").exists()):
            continue
        
        python_path = (
            venv_dir / "Scripts" / "python.exe"
            if sys.platform == "win32"
            else venv_dir / "bin" / "python"
        )
        if python_path.exists():
            return str(python_path)
    
    return None


def _prefilter_missing_project_python_xml(project_dir: str) -> str:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<installed_packages>
  <language name="python">
    <!-- Local Python environment not found inside project directory. -->
    <environment_found>false</environment_found>
    <project_dir>{project_dir}</project_dir>
    <message>Pre-filter intentionally does not inspect global Python packages.</message>
  </language>
</installed_packages>"""


def _extract_language_block(xml: str, language: str) -> str:
    pattern = rf'\s*<language name="{re.escape(language)}">[\s\S]*?</language>'
    match = re.search(pattern, xml)
    return match.group(0).strip() if match else f'<language name="{language}"></language>'


def _execute_prefilter_list_installed_packages(
    project_dir: str,
    arguments: Dict[str, Any],
) -> str:
    """
    Private pre-filter-only package listing.
    
    Python packages are listed only from a venv physically inside project_dir.
    No VIRTUAL_ENV or sys.executable fallback is used here, so pre-filter cannot
    mistake the agent/global environment for the target project environment.
    """
    language = arguments.get("language")
    lang_lower = language.lower() if isinstance(language, str) else None
    if lang_lower == "typescript":
        lang_lower = "javascript"
    
    project_python = _find_prefilter_project_python(project_dir)
    
    if lang_lower == "python":
        if project_python is None:
            return _prefilter_missing_project_python_xml(project_dir)
        return list_installed_packages_tool(
            project_dir=project_dir,
            language="python",
            python_path=project_python,
        )
    
    if lang_lower:
        return list_installed_packages_tool(
            project_dir=project_dir,
            language=lang_lower,
            python_path=project_python,
        )
    
    if project_python is not None:
        return list_installed_packages_tool(
            project_dir=project_dir,
            language=None,
            python_path=project_python,
        )
    
    xml_lines = ['<?xml version="1.0" encoding="UTF-8"?>', '<installed_packages>']
    xml_lines.append('  <language name="python">')
    xml_lines.append('    <!-- Local Python environment not found inside project directory. -->')
    xml_lines.append('    <environment_found>false</environment_found>')
    xml_lines.append(f'    <project_dir>{project_dir}</project_dir>')
    xml_lines.append('    <message>Pre-filter intentionally does not inspect global Python packages.</message>')
    xml_lines.append('  </language>')
    
    for extra_lang in ("javascript", "go", "java"):
        extra_xml = list_installed_packages_tool(
            project_dir=project_dir,
            language=extra_lang,
            python_path=None,
        )
        xml_lines.append("  " + _extract_language_block(extra_xml, extra_lang).replace("\n", "\n  "))
    
    xml_lines.append('</installed_packages>')
    return "\n".join(xml_lines)


def _execute_prefilter_tool(
    tool_executor: ToolExecutor,
    func_name: str,
    func_args: Dict[str, Any],
) -> str:
    if func_name == "list_installed_packages":
        return _execute_prefilter_list_installed_packages(
            project_dir=tool_executor.project_dir,
            arguments=func_args,
        )
    
    return tool_executor.execute(func_name, func_args)


class PreFilterMode(Enum):
    """Режимы работы Pre-filter агента"""
    NORMAL = "normal"      # Обычный режим - только анализ на основе имеющихся данных
    ADVANCED = "advanced"  # Продвинутый режим - с доступом к инструментам

@dataclass
class PreFilterAdvice:
    """Результат анализа запроса Pre-filter агентом"""
    clarified_query: str
    possible_cause: str
    recommended_actions: List[str]
    files_to_check: List[str]
    additional_context: str
    tool_calls_made: int
    raw_response: str
    # [NEW] Дополнительные поля для расширенной диагностики
    full_response: str = ""
    model_used: str = ""

def _get_prefilter_analysis_system_prompt(mode: PreFilterMode, is_planning: bool = False) -> str:
    """Get system prompt for Pre-filter analysis based on mode."""
    if is_planning and mode == PreFilterMode.ADVANCED:
        return _build_prefilter_planning_system_prompt()
    if mode == PreFilterMode.ADVANCED:
        return _build_prefilter_analysis_system_prompt_advanced()
    return _build_prefilter_analysis_system_prompt_normal()

def _get_prefilter_analysis_user_prompt(
    user_query: str,
    project_map: str,
    compact_index: str
) -> str:
    """Format user prompt for Pre-filter analysis with provided context."""
    template = _build_prefilter_analysis_user_prompt()
    return template.format(
        user_query=user_query,
        project_map=project_map or "[No project map available]",
        compact_index=compact_index or "[No compact index available]"
    )

def _parse_prefilter_advice(raw_response: str) -> PreFilterAdvice:
    """Parse Pre-filter response into PreFilterAdvice structure."""
    # Default values
    clarified_query = ""
    possible_cause = ""
    recommended_actions = []
    files_to_check = []
    additional_context = ""
    
    if not raw_response:
        return PreFilterAdvice(
            clarified_query=clarified_query,
            possible_cause=possible_cause,
            recommended_actions=recommended_actions,
            files_to_check=files_to_check,
            additional_context=additional_context,
            tool_calls_made=0,
            raw_response="",
        )
    
    lines = raw_response.strip().split('\n')
    current_section = None
    
    for line in lines:
        line_stripped = line.strip()
        
        # Detect section headers
        if line_stripped.startswith('CLARIFIED_QUERY:'):
            current_section = 'clarified_query'
            clarified_query = line_stripped.replace('CLARIFIED_QUERY:', '').strip()
        elif line_stripped.startswith('POSSIBLE_CAUSE:'):
            current_section = 'possible_cause'
            possible_cause = line_stripped.replace('POSSIBLE_CAUSE:', '').strip()
        elif line_stripped.startswith('RECOMMENDED_ACTIONS:'):
            current_section = 'recommended_actions'
        elif line_stripped.startswith('FILES_TO_CHECK:'):
            current_section = 'files_to_check'
        elif line_stripped.startswith('ADDITIONAL_CONTEXT:'):
            current_section = 'additional_context'
            additional_context = line_stripped.replace('ADDITIONAL_CONTEXT:', '').strip()
        elif line_stripped.startswith('- '):
            # List item
            item = line_stripped[2:].strip()
            if current_section == 'recommended_actions':
                recommended_actions.append(item)
            elif current_section == 'files_to_check':
                files_to_check.append(item)
        elif current_section == 'additional_context' and line_stripped:
            # Continue additional context
            if additional_context:
                additional_context += ' ' + line_stripped
            else:
                additional_context = line_stripped
    
    return PreFilterAdvice(
        clarified_query=clarified_query,
        possible_cause=possible_cause,
        recommended_actions=recommended_actions,
        files_to_check=files_to_check,
        additional_context=additional_context,
        tool_calls_made=0,
        raw_response=raw_response,
    )



async def analyze_query(
    user_query: str,
    project_map: str,
    compact_index: str,
    project_dir: str,
    index: Dict[str, Any],
    mode: PreFilterMode = PreFilterMode.NORMAL,
    model: str = None,
    is_planning: bool = False,
    is_new_project: bool = False,
    force_new_plan: bool = False,
    on_tool_call: Optional[Callable[[str, Dict[str, Any], str, bool], None]] = None,
        preferred_provider: Optional[str] = None,
        on_token: Optional[Callable[[str], None]] = None,
    ) -> PreFilterAdvice:
    """Анализирует запрос пользователя и готовит рекомендации для Оркестратора.

    Args:
        user_query: Исходный запрос пользователя
        project_map: Карта проекта с описаниями файлов
        compact_index: Компактный индекс проекта
        project_dir: Путь к директории проекта
        index: Полный семантический индекс
        mode: Режим работы (NORMAL или ADVANCED)
        model: Модель для использования (если None, используется из конфига)
        is_planning: Planning mode (advanced + agent).
        is_new_project: New-project flag.
        force_new_plan: True → previous physical plan is NOT used as revision
            context, effective prompt requires a complete ``###Plan#####`` full
            rewrite, and a successful response still commits as the next
            monotonic version in the project's existing history.
        on_tool_call: Tool-call streaming callback.
        preferred_provider: Per-role provider chosen together with the model
            (overrides cfg.get_selected_agent_provider()). Used only when model
            is explicitly provided; otherwise the dynamic selection's provider is used.
        on_token: Token streaming callback.

    Returns:
        PreFilterAdvice с анализом и рекомендациями
    """
    start_time = time.time()
    
    try:
        # Получить модель если не указана
        if model is None:
            from config.intermediate_agent_models import get_orchestrator_model_for_agent
            model, _, model_provider = get_orchestrator_model_for_agent(
                cfg.get_available_providers(),
                preferred_provider=cfg.get_selected_agent_provider(),
            )
        else:
            # Per-role provider chosen by the user together with the model.
            model_provider = preferred_provider
        
        logger.info(f"[PRE-FILTER] analyze_query called: mode={mode.value}, model={model}")
        
        # Load versioned plan context (planning mode only) — ALWAYS build a
        # resolution context carrying previous_plan / previous_version /
        # next_version, even when there is no previous plan yet.
        _plan_ctx: Optional[Dict[str, Any]] = None
        _plan_state_mod = None
        if is_planning and mode == PreFilterMode.ADVANCED and project_dir:
            try:
                from app.agents import plan_state as _ps_bootstrap
                _plan_state_mod = _ps_bootstrap
                _existing = _ps_bootstrap.load_or_init(project_dir)
                _current_v = _existing.get_current()
                _current_version = int(getattr(_existing, "current_version", 0) or 0)
                _next_v = _existing.next_version_number()
                if force_new_plan:
                    _prev_plan = ""
                    _prev_version = _current_version
                else:
                    if _current_v is not None and _current_v.content.strip():
                        _prev_plan = _current_v.content
                        _prev_version = _current_v.version
                    else:
                        _prev_plan = ""
                        _prev_version = _current_version
                _plan_ctx = {
                    "previous_plan": _prev_plan,
                    "previous_version": _prev_version,
                    "next_version": _next_v,
                }
                logger.info(
                    f"[PRE-FILTER] Plan context: force_new_plan={force_new_plan}, "
                    f"prev=v{_prev_version}, next=v{_next_v}"
                )
            except Exception as _plc_err:
                logger.debug(f"[PRE-FILTER] plan context load failed: {_plc_err}")
                _plan_ctx = None
                _plan_state_mod = None

        # Сформировать системный промпт
        system_prompt = _get_prefilter_analysis_system_prompt(mode, is_planning)

        # [FIX] Форматируем системный промпт, если он содержит плейсхолдеры
        try:
            system_prompt = system_prompt.format(compact_index=compact_index)
        except (KeyError, IndexError):
            # Если формат не удался или плейсхолдера нет - оставляем как есть
            pass

        # Neutralise the base "PLAN REVISION CONTRACT" section for force_new_plan
        # ONLY — the base prompt still teaches OPTION A/OPTION B diff-only
        # revisions, which directly contradicts the NEW PLAN SESSION override.
        # This is a pure string operation on the local `system_prompt`, done
        # AFTER `.format(...)` (brace safety) and BEFORE the override is
        # appended. It removes ONLY the delimited "🔁 PLAN REVISION CONTRACT"
        # section (heading + body, up to but not including the next section's
        # separator line); every other base-prompt section is preserved
        # verbatim. Revision mode (`force_new_plan=False`) is unaffected
        # because the condition below is False there. Absence of the heading
        # is a safe no-op.
        if is_planning and mode == PreFilterMode.ADVANCED and force_new_plan:
            try:
                _pr_head = "🔁 PLAN REVISION CONTRACT"
                if _pr_head in system_prompt:
                    _pr_lines = system_prompt.split("\n")
                    _pr_head_idx = None
                    for _i, _ln in enumerate(_pr_lines):
                        if _pr_head in _ln:
                            _pr_head_idx = _i
                            break
                    if _pr_head_idx is not None:
                        _pr_start = None
                        for _j in range(_pr_head_idx - 1, -1, -1):
                            if _pr_lines[_j].strip().startswith("━"):
                                _pr_start = _j
                                break
                        _pr_hdr_sep = None
                        for _j in range(_pr_head_idx + 1, len(_pr_lines)):
                            if _pr_lines[_j].strip().startswith("━"):
                                _pr_hdr_sep = _j
                                break
                        _pr_end_sep = None
                        if _pr_hdr_sep is not None:
                            for _j in range(_pr_hdr_sep + 1, len(_pr_lines)):
                                if _pr_lines[_j].strip().startswith("━"):
                                    _pr_end_sep = _j
                                    break
                        if _pr_start is not None and _pr_end_sep is not None:
                            system_prompt = "\n".join(
                                _pr_lines[:_pr_start] + _pr_lines[_pr_end_sep:]
                            )
                            logger.debug(
                                "[PRE-FILTER] Neutralised base PLAN REVISION "
                                "CONTRACT section for force_new_plan=True"
                            )
            except Exception as _pr_err:
                logger.debug(
                    f"[PRE-FILTER] plan-revision neutralisation skipped: {_pr_err}"
                )
        # Append plan-revision section (only when a previous plan version exists
        # and force_new_plan is False).
        if _plan_ctx is not None and not force_new_plan and _plan_ctx.get("previous_plan"):
            try:
                from app.llm.prompt_templates import _build_plan_revision_section
                _revision_section = _build_plan_revision_section(
                    previous_plan=_plan_ctx["previous_plan"],
                    previous_version=int(_plan_ctx["previous_version"]),
                    next_version=int(_plan_ctx["next_version"]),
                )
                if _revision_section:
                    system_prompt = system_prompt + "\n\n" + _revision_section
                    logger.info(
                        f"[PRE-FILTER] Appended plan revision section "
                        f"(v{_plan_ctx['previous_version']} → v{_plan_ctx['next_version']})"
                    )
            except Exception as _rev_err:
                logger.debug(f"[PRE-FILTER] plan revision section append failed: {_rev_err}")

        # Append plan-contract override — appended AFTER `.format(...)` so brace
        # placeholders in the override text cannot break the format chain.
        if is_planning and mode == PreFilterMode.ADVANCED:
            if force_new_plan:
                system_prompt = system_prompt + "\n\n" + _NEW_PLAN_SESSION_OVERRIDE
            elif _plan_ctx is not None and _plan_ctx.get("previous_plan"):
                system_prompt = system_prompt + "\n\n" + _PLAN_REVISION_CONTRACT_OVERRIDE
                # Highest-precedence correction appended after the main override.
                system_prompt = system_prompt + "\n\n" + _PLAN_REVISION_CORRECTION
        
        # Сформировать user промпт
        user_prompt = _get_prefilter_analysis_user_prompt(
            user_query=user_query,
            project_map=project_map,
            compact_index=compact_index
        )
        
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        
        logger.info(f"[PRE-FILTER] Sending request to LLM: model={model}, system_prompt_len={len(system_prompt)}, user_prompt_len={len(user_prompt)}")
        
        tool_calls_made = 0
        raw_response = ""
        
        if mode == PreFilterMode.NORMAL:
            # Обычный режим - без инструментов
            raw_response = await call_llm(
                            model=model,
                            messages=messages,
                            temperature=0,
                            max_tokens=30000,
                            preferred_provider=model_provider,
                            on_delta=on_token,
                        )
            
            elapsed = time.time() - start_time
            logger.info(f"[PRE-FILTER] LLM response received in {elapsed:.1f}s, length={len(raw_response)} chars")
            
            advice = _parse_prefilter_advice(raw_response)
            advice.tool_calls_made = 0
            advice.raw_response = raw_response
            return advice
        
        elif mode == PreFilterMode.ADVANCED:
            tool_executor = ToolExecutor(project_dir=project_dir, index=index)
            
            if is_planning:
                # Режим планирования: используем run_planning_loop.
                # Derive a policy string from the already-computed plan context so
                # the final user message never conflicts with the active contract.
                _policy_prev_plan = ""
                if _plan_ctx is not None:
                    _policy_prev_plan = str(_plan_ctx.get("previous_plan", "") or "")
                if force_new_plan or not _policy_prev_plan.strip():
                    _final_response_policy = (
                        "You MUST return exactly one COMPLETE full-rewrite plan "
                        "enclosed in a matching ###Plan##### ... ###Plan##### pair "
                        "(both opening and closing markers required). Diff-only output "
                        "is rejected in this mode."
                    )
                else:
                    _final_response_policy = (
                        "Return exactly one valid output according to the PLAN "
                        "REVISION CONTRACT: OPTION A full rewrite in ###Plan##### "
                        "markers or OPTION B a diff-only ###PlanDiff##### block. "
                        "OPTION B rules: prefixes strictly at column 0 "
                        "(single leading space for context, '-' for removal, '+' for addition); "
                        "hunk counts must equal the actual number of context/removal "
                        "(old_count) and context/addition (new_count) body lines; "
                        "context lines copied from the numbered previous plan "
                        "WITHOUT the 'NNNN|' numbered prefix."
                    )
                final_response, tool_calls_made, final_model = await run_planning_loop(
                                    messages=messages,
                                    model=model,
                                    tool_executor=tool_executor,
                                    max_tool_calls=100,
                                    on_tool_call=on_tool_call,
                                    preferred_provider=model_provider,
                                    on_token=on_token,
                                    final_response_policy=_final_response_policy,
                                )
                elapsed = time.time() - start_time
                logger.info(f"[PRE-FILTER] Planning mode completed in {elapsed:.1f}s, tool_calls={tool_calls_made}, model={final_model}")

                # Single authoritative resolution — parse_plan_response is the
                # canonical source (never extract_plan). When there is no plan
                # context at all, resolve using neutral defaults so a pure
                # full-rewrite response is still accepted while a diff-only
                # response is rejected as missing_plan.
                from app.agents import plan_state as _ps_resolve
                _context = _plan_ctx or {
                    "previous_plan": "",
                    "previous_version": 0,
                    "next_version": 1,
                }
                _prev_plan = _context.get("previous_plan", "") or ""
                _prev_version = int(_context.get("previous_version", 0) or 0)
                _next_version = int(_context.get("next_version", 1) or 1)

                plan = ""
                _first_error_text = ""
                try:
                    _result = _ps_resolve.parse_plan_response(
                        response=final_response,
                        previous_plan=_prev_plan,
                        previous_version=_prev_version,
                        next_version=_next_version,
                    )
                    if getattr(_result, "success", False):
                        plan = _result.content or ""
                    else:
                        _resolution_error = getattr(_result, "error", None)
                        _first_error_text = str(_resolution_error or "")
                        logger.warning(
                            f"[PRE-FILTER] Plan resolution failed: {_resolution_error}"
                        )
                        plan = ""
                except Exception as _parse_err:
                    logger.warning(
                        f"[PRE-FILTER] parse_plan_response raised: {_parse_err}"
                    )
                    # Safe fallback ONLY when the raw response has no diff-like
                    # artifacts (no PLAN_DIFF_MARKER, no column-0 '@@', no NNNN|).
                    _raw = final_response or ""
                    try:
                        _has_diff_artifacts = bool(
                            _ps_resolve.PLAN_DIFF_MARKER in _raw
                            or re.search(r"^@@", _raw, re.MULTILINE)
                            or re.search(r"\d{4}\|", _raw)
                        )
                    except Exception:
                        _has_diff_artifacts = True
                    if not _has_diff_artifacts:
                        try:
                            plan = extract_plan(_raw)
                        except Exception:
                            plan = ""
                    else:
                        plan = ""

                if (
                    not plan and _first_error_text
                    and ("unreadable_diff" in _first_error_text or "invalid_range" in _first_error_text)
                    and _prev_plan and PLAN_DIFF_MARKER in (final_response or "")
                ):
                    _salvaged = _salvage_plan_diff_response(final_response, _prev_plan)
                    if _salvaged:
                        logger.warning(
                            f"[PRE-FILTER] Diff normalization applied (first error: {_first_error_text}); "
                            f"re-resolving plan"
                        )
                        try:
                            _retry = _ps_resolve.parse_plan_response(
                                response=_salvaged, previous_plan=_prev_plan,
                                previous_version=_prev_version, next_version=_next_version,
                            )
                            if getattr(_retry, "success", False):
                                plan = _retry.content or ""
                        except Exception as _retry_err:
                            logger.warning(f"[PRE-FILTER] Salvage retry raised: {_retry_err}")
                advice = PreFilterAdvice(
                    clarified_query=user_query,
                    possible_cause="[Planning Mode]",
                    recommended_actions=[],
                    files_to_check=[],
                    additional_context="[Planning Mode]",
                    tool_calls_made=tool_calls_made,
                    raw_response=plan, 
                    full_response=final_response,
                    model_used=final_model
                )
                # Versioned plan persistence (canonical current_plan.md + archive + history).
                try:
                    if project_dir and plan:
                        if _plan_state_mod is None:
                            from app.agents import plan_state as _ps_fallback
                            _plan_state_mod = _ps_fallback
                        if force_new_plan:
                            _summary = "New plan session"
                        elif _plan_ctx and int(_plan_ctx.get("previous_version", 0) or 0) > 0:
                            _summary = f"Revision from v{_plan_ctx['previous_version']}"
                        else:
                            _summary = "Initial plan"
                        _new_state = _plan_state_mod.commit_plan(
                            project_dir, plan, summary=_summary
                        )
                        _cur_new = _new_state.get_current()
                        if _cur_new is not None:
                            logger.info(
                                f"[PRE-FILTER] Plan committed as v{_cur_new.version} "
                                f"→ .ai-agent/current_plan.md"
                            )
                except Exception as _plan_save_err:
                    # Persistence failures are hard: narrowed so PlanStateError propagates.
                    try:
                        from app.agents.plan_state import PlanStateError as _PlanStateError
                        _is_hard_failure = isinstance(_plan_save_err, _PlanStateError)
                    except Exception:
                        _is_hard_failure = False
                    if _is_hard_failure:
                        logger.error(
                            f"[PRE-FILTER] plan state save failed (hard failure): "
                            f"{_plan_save_err}",
                            exc_info=True,
                        )
                        raise
                    logger.warning(
                        f"[PRE-FILTER] plan state save failed: {_plan_save_err}"
                    )
                return advice
            else:
                # Обычный продвинутый режим
                final_response, tool_calls_made, final_model = await _run_advanced_prefilter(
                                    messages=messages,
                                    model=model,
                                    tool_executor=tool_executor,
                                    max_tool_calls=10,
                                    on_tool_call=on_tool_call,
                                    preferred_provider=model_provider,
                                    on_token=on_token,
                                )
                
                elapsed = time.time() - start_time
                logger.info(f"[PRE-FILTER] Advanced mode completed in {elapsed:.1f}s, tool_calls={tool_calls_made}, model={final_model}")
                
                advice = _parse_prefilter_advice(final_response)
                advice.tool_calls_made = tool_calls_made
                advice.raw_response = final_response
                advice.full_response = final_response
                advice.model_used = final_model
                return advice
        
        else:
            # Неизвестный режим
            logger.warning(f"[PRE-FILTER] Unknown mode: {mode}")
            return PreFilterAdvice(
                clarified_query=user_query,
                possible_cause="",
                recommended_actions=[],
                files_to_check=[],
                additional_context="",
                tool_calls_made=0,
                raw_response="",
            )
    
    except Exception as e:
        elapsed = time.time() - start_time
        error_type = type(e).__name__
        error_msg = str(e)
        
        # Подробное логирование в файл
        logger.error(
            f"[PRE-FILTER] analyze_query FAILED after {elapsed:.1f}s: "
            f"{error_type}: {error_msg}",
            exc_info=True
        )
        
        # КРИТИЧЕСКОЕ ИСПРАВЛЕНИЕ: выводим ошибку в консоль, чтобы пользователь видел причину
        # Ранее ошибка проглатывалась молча и пользователь не понимал, почему Pre-filter не работает
        print(f"\n⚠️  [PRE-FILTER ERROR] {error_type}: {error_msg}")
        print(f"    Model: {model}, Mode: {mode.value if hasattr(mode, 'value') else mode}, Elapsed: {elapsed:.1f}s")
        
        return PreFilterAdvice(
            clarified_query=user_query,
            possible_cause="",
            recommended_actions=[],
            files_to_check=[],
            additional_context="",
            tool_calls_made=0,
            raw_response="",
        )


async def _run_advanced_prefilter(
    messages: List[Dict[str, str]],
    model: str,
    tool_executor: ToolExecutor,
    max_tool_calls: int = 10,
    on_tool_call: Optional[Callable[[str, Dict[str, Any], str, bool], None]] = None,
        on_token: Optional[Callable[[str], None]] = None,
        preferred_provider: Optional[str] = None,
    ) -> tuple:
    """Запускает продвинутый режим Pre-filter с доступом к инструментам.

    Args:
        messages: Начальные сообщения (system + user)
        model: Модель для использования
        tool_executor: Экземпляр ToolExecutor
        max_tool_calls: Максимальное количество вызовов инструментов

    Returns:
        Tuple[str, int]: (финальный ответ, количество вызовов инструментов)
    """
    tool_calls_count = 0
    active_model = model
    active_provider = preferred_provider
    
    try:
        # Получить доступные инструменты (исключить run_project_tests)
        available_tools = [
            tool for tool in ORCHESTRATOR_TOOLS
            if tool.get("function", {}).get("name") != "run_project_tests"
        ]

        # MCP tools: appended after project tools, kept fully separate
        try:
            from app.mcp.definitions import get_mcp_tool_definitions
            available_tools.extend(get_mcp_tool_definitions(role="orchestrator"))
        except Exception:
            pass
        
        while tool_calls_count < max_tool_calls:
            # Вызвать LLM с инструментами
            try:
                response = await call_llm_with_tools(
                                model=active_model,
                                messages=messages,
                                tools=available_tools,
                                temperature=0,
                                max_tokens=55000,
                                preferred_provider=active_provider,
                                on_delta=on_token,
                            )
            except Exception as llm_exc:
                try:
                    from app.services.emergency_recovery import (
                        get_emergency_manager,
                        get_inflight_model_swap,
                    )
                    resolution = await get_emergency_manager().handle_exception(
                        llm_exc,
                        messages=messages,
                        agent_role="pre_filter",
                    )
                    action = getattr(resolution, "action", "propagate")
                    if action == "continue":
                        _pf_swap = get_inflight_model_swap(resolution)
                        if _pf_swap is not None:
                            active_model = _pf_swap["model"] or active_model
                            active_provider = _pf_swap["provider"]
                            logger.info(
                                f"[PRE-FILTER] in-flight model swap → "
                                f"model={active_model}, provider={active_provider}"
                            )
                        continue
                    if action == "end_session":
                        return "", tool_calls_count, active_model
                except Exception as emergency_err:
                    logger.warning(f"prefilter emergency hook failed: {emergency_err}")
                raise
            
            content = response.get("content", "")
            tool_calls = response.get("tool_calls", [])
            
            # Если нет вызовов инструментов - вернуть ответ
            if not tool_calls:
                return content, tool_calls_count, active_model
            
            # Собираем assistant tool_calls и результаты для правильного формата сообщений
            assistant_tool_calls = []
            tool_results = []
            
            for tc in tool_calls:
                if tool_calls_count >= max_tool_calls:
                    break
                
                # Используем parse_tool_call для корректного извлечения данных
                func_name, func_args, tc_id = parse_tool_call(tc)
                
                try:
                    # ToolExecutor.execute() — СИНХРОННЫЙ метод
                    result = await asyncio.to_thread(_execute_prefilter_tool, tool_executor, func_name, func_args)
                    tool_calls_count += 1
                    success = True
                except Exception as e:
                    logger.error(f"Tool execution error in pre-filter: {e}", exc_info=True)
                    result = f"Tool execution failed: {str(e)}"
                    tool_calls_count += 1
                    success = False
                
                # [STREAMING] Вызов коллбэка для визуализации в реальном времени
                if on_tool_call:
                    try:
                        on_tool_call(func_name, func_args, result, success)
                    except Exception as e:
                        logger.warning(f"Error in pre-filter streaming callback: {e}")
                
                assistant_tool_calls.append(tc)
                tool_results.append({
                    "tool_call_id": tc_id,
                    "name": func_name,
                    "content": result,
                })
            
            # Добавляем assistant message с tool_calls
            messages.append({
                "role": "assistant",
                "content": content,
                "tool_calls": assistant_tool_calls,
            })
            
            # Добавляем результаты инструментов
            for tr in tool_results:
                messages.append({
                    "role": "tool",
                    "tool_call_id": tr["tool_call_id"],
                    "name": tr["name"],
                    "content": tr["content"],
                })
            
            if tool_calls_count >= max_tool_calls:
                break
        
        # Если цикл завершился без финального ответа — запрашиваем его
        messages.append({
            "role": "user",
            "content": "Please provide your final assessment now based on all the information you have gathered. Use the required output format with CLARIFIED_QUERY, POSSIBLE_CAUSE, RECOMMENDED_ACTIONS, FILES_TO_CHECK, and ADDITIONAL_CONTEXT sections.",
        })
        
        # === LIMIT-RECOVERY HOOK (tool-call exhaustion) ===
        if tool_calls_count >= max_tool_calls:
            try:
                from app.services.emergency_recovery import get_emergency_manager
                resolution = await get_emergency_manager().handle_limit_reached(
                    limit_type="tool_calls",
                    current_value=tool_calls_count,
                    max_value=max_tool_calls,
                    agent_role="pre_filter",
                    messages=messages,
                    vfs=getattr(tool_executor, "virtual_fs", None),
                )
                _pf_limit_action = getattr(resolution, "action", "")
                if _pf_limit_action == "end_session":
                    return "", tool_calls_count, active_model
                if _pf_limit_action == "extra_quota":
                    _pf_extra = getattr(resolution, "extra_tool_calls", 0) or 10
                    max_tool_calls += _pf_extra
                    logger.info(
                        f"[PRE-FILTER] extra quota granted (+{_pf_extra} tool calls, "
                        f"new bound={max_tool_calls})"
                    )
            except Exception as _pf_limit_err:
                logger.warning(f"pre-filter limit hook failed: {_pf_limit_err}")
        final_model = active_model
        final_provider = active_provider
        final_response = await call_llm(
            model=final_model,
            messages=messages,
            temperature=0,
            max_tokens=55000,
            preferred_provider=final_provider,
            on_delta=on_token,
        )

        return final_response, tool_calls_count, active_model
    
    except Exception as e:
        error_type = type(e).__name__
        error_msg = str(e)
        logger.error(f"[PRE-FILTER] Advanced pre-filter error: {error_type}: {error_msg}", exc_info=True)
        
        # КРИТИЧЕСКОЕ ИСПРАВЛЕНИЕ: выводим ошибку в консоль
        print(f"\n⚠️  [PRE-FILTER ADVANCED ERROR] {error_type}: {error_msg}")
        
        return "", tool_calls_count, active_model


def extract_plan(response: str) -> str:
    """Извлекает план из ответа LLM по маркерам ###Plan##### с fallback-логикой."""
    start_marker = "###Plan#####"
    end_marker = "###Plan#####"
    
    start_idx = response.find(start_marker)
    if start_idx == -1:
        # Fallback 1: Если нет маркера, весь ответ считается планом
        plan_text = response.strip()
    else:
        start_idx += len(start_marker)
        end_idx = response.find(end_marker, start_idx)
        
        if end_idx == -1:
            # Fallback 2: Если есть начальный маркер, но нет конечного
            plan_text = response[start_idx:].strip()
        else:
            plan_text = response[start_idx:end_idx].strip()
        
    return plan_text


async def run_planning_loop(
    messages: List[Dict[str, str]],
    model: str,
    tool_executor: ToolExecutor,
    max_tool_calls: int = 50,
    on_tool_call: Optional[Callable[[str, Dict[str, Any], str, bool], None]] = None,
        preferred_provider: Optional[str] = None,
        on_token: Optional[Callable[[str], None]] = None,
        final_response_policy: str = "",
    ) -> tuple:
    """Запускает продвинутый цикл планирования с graceful degradation.

    Provider-aware model selection is used; no hardcoded fallback models.
    The outer try/except provides graceful degradation (returns empty string +
    tool count + model) if any exception occurs.
    """
    tool_calls_count = 0
    current_model = model
    active_provider = preferred_provider
    retry_count = 0

    try:
        available_tools = [
            tool for tool in ORCHESTRATOR_TOOLS
            if tool.get("function", {}).get("name") != "run_project_tests"
        ]

        # MCP tools: appended after project tools, kept fully separate
        try:
            from app.mcp.definitions import get_mcp_tool_definitions
            available_tools.extend(get_mcp_tool_definitions(role="orchestrator"))
        except Exception:
            pass

        while tool_calls_count < max_tool_calls:
            try:
                response = await call_llm_with_tools(
                                model=current_model,
                                messages=messages,
                                tools=available_tools,
                                temperature=0,
                                max_tokens=55000,
                                preferred_provider=active_provider,
                                on_delta=on_token,
                            )
            except Exception as llm_exc:
                try:
                    from app.services.emergency_recovery import (
                        get_emergency_manager,
                        get_inflight_model_swap,
                    )
                    resolution = await get_emergency_manager().handle_exception(
                        llm_exc,
                        messages=messages,
                        agent_role="pre_filter",
                    )
                    action = getattr(resolution, "action", "propagate")
                    if action == "continue":
                        _planning_swap = get_inflight_model_swap(resolution)
                        if _planning_swap is not None:
                            current_model = _planning_swap["model"] or current_model
                            active_provider = _planning_swap["provider"]
                            logger.info(
                                f"[PLANNING] in-flight model swap → "
                                f"model={current_model}, provider={active_provider}"
                            )
                        continue
                    if action == "end_session":
                        return "", tool_calls_count, current_model
                except Exception as emergency_err:
                    logger.warning(f"planning emergency hook failed: {emergency_err}")
                raise

            content = response.get("content", "")
            tool_calls = response.get("tool_calls", [])

            if not tool_calls:
                if not content.strip() and retry_count == 0:
                    logger.warning("[PRE-FILTER] Empty response. Retrying...")
                    retry_count += 1
                    continue
                elif not content.strip():
                    return ("Plan generation failed due to empty response.", tool_calls_count, current_model)

                return (content, tool_calls_count, current_model)

            assistant_tool_calls = []
            tool_results = []

            for tc in tool_calls:
                if tool_calls_count >= max_tool_calls:
                    break

                func_name, func_args, tc_id = parse_tool_call(tc)

                try:
                    result = await asyncio.to_thread(_execute_prefilter_tool, tool_executor, func_name, func_args)
                    tool_calls_count += 1
                    success = True
                except Exception as e:
                    logger.error(f"Tool execution error in pre-filter: {e}", exc_info=True)
                    result = f"Tool execution failed: {str(e)}"
                    tool_calls_count += 1
                    success = False

                # [STREAMING] Вызов коллбэка для визуализации в реальном времени
                if on_tool_call:
                    try:
                        on_tool_call(func_name, func_args, result, success)
                    except Exception as e:
                        logger.warning(f"Error in pre-filter streaming callback: {e}")

                assistant_tool_calls.append(tc)
                tool_results.append({
                    "tool_call_id": tc_id,
                    "name": func_name,
                    "content": result,
                })

            messages.append({
                "role": "assistant",
                "content": content,
                "tool_calls": assistant_tool_calls,
            })

            for tr in tool_results:
                messages.append({
                    "role": "tool",
                    "tool_call_id": tr["tool_call_id"],
                    "name": tr["name"],
                    "content": tr["content"],
                })

        _default_final_sentence = (
            "Please provide your final implementation plan now based on the gathered information. "
            "Enclose it within ###Plan##### markers."
        )
        if final_response_policy:
            _final_user_content = (
                "Please provide your final implementation plan now based on the gathered information. "
                + final_response_policy
            )
        else:
            _final_user_content = _default_final_sentence
        messages.append({
            "role": "user",
            "content": _final_user_content,
        })

        # === LIMIT-RECOVERY HOOK (tool-call exhaustion) ===
        if tool_calls_count >= max_tool_calls:
            try:
                from app.services.emergency_recovery import get_emergency_manager
                resolution = await get_emergency_manager().handle_limit_reached(
                    limit_type="tool_calls",
                    current_value=tool_calls_count,
                    max_value=max_tool_calls,
                    agent_role="pre_filter",
                    messages=messages,
                    vfs=getattr(tool_executor, "virtual_fs", None),
                )
                _planning_limit_action = getattr(resolution, "action", "")
                if _planning_limit_action == "end_session":
                    return "", tool_calls_count, current_model
                if _planning_limit_action == "extra_quota":
                    _planning_extra = getattr(resolution, "extra_tool_calls", 0) or 10
                    max_tool_calls += _planning_extra
                    logger.info(
                        f"[PLANNING] extra quota granted (+{_planning_extra} tool calls, "
                        f"new bound={max_tool_calls})"
                    )
            except Exception as _planning_limit_err:
                logger.warning(f"planning limit hook failed: {_planning_limit_err}")
        final_response = await call_llm(
            model=current_model,
            messages=messages,
            temperature=0,
            max_tokens=55000,
            preferred_provider=active_provider,
            on_delta=on_token,
        )

        return (final_response, tool_calls_count, current_model)
        # return (final_response, tool_calls_count, current_model)

    except Exception as e:
        error_type = type(e).__name__
        error_msg = str(e)
        # GRACEFUL DEGRADATION: Не выбрасываем исключение, просто логируем и продолжаем без плана
        logger.error(f"[PRE-FILTER] Planning loop failed: {error_type}: {error_msg}. Proceeding WITHOUT PLAN.")
        print(f"\n⚠️  [PRE-FILTER] Не удалось сформировать план (ошибка: {error_msg}). Работа продолжается в обычном режиме.")
        return ("", tool_calls_count, current_model)


# ============================================================================
# DATA STRUCTURES
# ============================================================================

@dataclass
class SelectedChunk:
    """A single selected chunk with metadata"""
    chunk_id: str
    file_path: str
    chunk_type: str
    name: str
    relevance_score: float
    reason: str
    tokens: int
    code: str = ""
    start_line: int = 0
    end_line: int = 0


@dataclass
class PreFilterResult:
    """Result of pre-filtering operation"""
    selected_chunks: List[SelectedChunk]
    total_tokens: int
    pruned: bool
    pruned_count: int
    original_count: int


# ============================================================================
# MAIN FUNCTION
# ============================================================================

async def pre_filter_chunks(
    user_query: str,
    index: Dict[str, Any],
    project_dir: str,
    # [NEW] Добавляем параметр для определения модели оркестратора
    orchestrator_model: str = None,
    # [NEW] Per-role provider chosen together with the pre-filter model.
    # Forwarded to _call_prefilter_llm → get_orchestrator_model_for_agent.
    # None falls back to cfg.get_selected_agent_provider() (background default).
    preferred_provider: Optional[str] = None,
        on_token: Optional[Callable[[str], None]] = None,
    ) -> PreFilterResult:
    """
    Selects top N most relevant AST chunks from project index.
    
    NEW ALGORITHM:
    1. Load ALL chunks with their CODE from semantic index
    2. Build context with actual code for LLM
    3. Apply token limit BEFORE sending to LLM (max varies by model)
    4. Send chunks WITH CODE to DeepSeek
    5. DeepSeek returns N most relevant chunk_ids
    6. Return selected chunks with code for Orchestrator
    
    UPDATED: Model-specific token limits to account for tokenization differences:
    - Claude Opus 4.5: Conservative tokenization (~1.3-1.4x tiktoken)
    - DeepSeek Reasoner: Small context (64k) + conservative tokenization
    - Gemini 3.0 Pro: Huge context (1M), extended limits
    - Others: Standard limits
    
    Args:
        user_query: User's question
        index: Full or compressed project index
        project_dir: Path to project root
        orchestrator_model: Target model (affects token limits)
        preferred_provider: Per-role provider for the pre-filter LLM. When the
            model is selected dynamically (orchestrator_model=None), this provider
            is preferred; None falls back to cfg.get_selected_agent_provider().
        
    Returns:
        PreFilterResult with selected chunks (including code)
    """
    
    # =========================================================================
    # DEBUG LOGGING — диагностика почему лимиты могут не применяться
    # =========================================================================
    logger.info(f"[PRE_FILTER] orchestrator_model received: '{orchestrator_model}'")
    logger.debug(f"[PRE_FILTER] cfg.MODEL_OPUS_4_5 = '{cfg.MODEL_OPUS_4_5}'")
    logger.debug(f"[PRE_FILTER] cfg.MODEL_DEEPSEEK_REASONER = '{cfg.MODEL_DEEPSEEK_REASONER}'")
    logger.debug(f"[PRE_FILTER] cfg.MODEL_GEMINI_3_PRO = '{cfg.MODEL_GEMINI_3_PRO}'")
    
    # =========================================================================
    # ДИНАМИЧЕСКИЕ ЛИМИТЫ В ЗАВИСИМОСТИ ОТ МОДЕЛИ ОРКЕСТРАТОРА
    # =========================================================================
    # 
    # Проблема: Токенизатор tiktoken (OpenAI cl100k_base) даёт заниженные 
    # оценки для моделей других провайдеров:
    # - Claude (Anthropic) — коэффициент ~1.3-1.4x
    # - DeepSeek — коэффициент ~1.4-1.5x
    # 
    # Кроме того, DeepSeek Reasoner имеет всего 64k контекст, из которых
    # значительная часть уходит на reasoning_content.
    # 
    # Поэтому для этих моделей мы УЖЕСТОЧАЕМ лимиты на пре-фильтре,
    # чтобы оставить место для:
    # - Системного промпта (~5-10k)
    # - Tool calls результатов (~20-40k)
    # - Ответа модели / reasoning (~10-20k)
    # =========================================================================
    
    # Модели с УЖЕСТОЧЁННЫМИ лимитами (маленький контекст или дорогие)
    # Comparison is prefix-agnostic via cfg.is_model()
    
    # Helper function для более надёжного сравнения моделей
    def _is_strict_limit_model(model: str) -> bool:
        """Check if model requires strict token limits using fuzzy matching."""
        if not model:
            return False
        
        # Точное совпадение (prefix-agnostic)
        if cfg.is_model(model, cfg.MODEL_OPUS_4_5, cfg.MODEL_DEEPSEEK_REASONER):
            return True
        
        # Fuzzy matching по подстрокам (на случай разных форматов ID)
        model_lower = model.lower()
        
        # Claude Opus 4.5 / Opus 4
        if "opus" in model_lower and ("4.5" in model_lower or "4-" in model_lower or "claude" in model_lower):
            return True
        
        # DeepSeek Reasoner
        if "deepseek" in model_lower and "reasoner" in model_lower:
            return True
        
        return False
    
    def _is_gemini_3_pro(model: str) -> bool:
        """Check if model is Gemini 3.0 Pro using fuzzy matching."""
        if not model:
            return False
        
        # Точное совпадение (prefix-agnostic)
        if cfg.is_model(model, cfg.MODEL_GEMINI_3_PRO):
            return True
        
        # Fuzzy matching
        model_lower = model.lower()
        if "gemini" in model_lower and ("3.0" in model_lower or "3-" in model_lower) and "pro" in model_lower:
            return True
        
        return False
    
    # Определяем лимиты
    if _is_gemini_3_pro(orchestrator_model):
        # =====================================================================
        # Gemini 3.0 Pro — огромное окно ~1M токенов
        # Можно позволить много контекста
        # =====================================================================
        max_chunks = 15
        max_tokens = 150000
        logger.info(
            f"[PRE_FILTER] Using EXTENDED limits for Gemini 3.0 Pro "
            f"({max_chunks} chunks, {max_tokens:,} tokens)"
        )
    
    elif _is_strict_limit_model(orchestrator_model):
        # =====================================================================
        # Claude Opus 4.5 и DeepSeek Reasoner — УЖЕСТОЧЁННЫЕ лимиты
        # 
        # Расчёт для DeepSeek Reasoner (64k контекст):
        #   - Системный промпт: ~5k
        #   - Резерв на reasoning_content: ~15-20k (может быть огромным!)
        #   - Резерв на tool_calls результаты: ~10k
        #   - Итого доступно для чанков: ~30k tiktoken ≈ 20-22k реальных
        # 
        # Расчёт для Claude Opus 4.5 (200k контекст, но дорогой):
        #   - Экономим токены из-за высокой стоимости
        #   - Консервативная токенизация: 30k tiktoken ≈ 40k реальных
        # =====================================================================
        max_chunks = 2   # Только 2 самых релевантных чанка
        max_tokens = 30000  # 30k tiktoken — безопасный лимит
        
        model_name = cfg.get_model_display_name(orchestrator_model) if orchestrator_model else "Unknown"
        logger.info(
            f"[PRE_FILTER] Using STRICT limits for {model_name} "
            f"({max_chunks} chunks, {max_tokens:,} tokens)"
        )
    
    else:
        # =====================================================================
        # Стандартные лимиты для остальных моделей:
        # - GPT-5.1 Codex Max (128k контекст)
        # - Claude Sonnet 4.5 (200k контекст)
        # - DeepSeek Chat (64k, но без reasoning overhead)
        # - и др.
        # =====================================================================
        max_chunks = cfg.PRE_FILTER_MAX_CHUNKS  # 5
        max_tokens = cfg.PRE_FILTER_MAX_TOKENS  # 75000
        logger.info(
            f"[PRE_FILTER] Using STANDARD limits "
            f"({max_chunks} chunks, {max_tokens:,} tokens)"
        )
    
    # =========================================================================
    # ОСНОВНАЯ ЛОГИКА (без изменений)
    # =========================================================================
    
    # Validate inputs
    if not user_query or not user_query.strip():
        logger.warning("Pre-filter: empty user query")
        return _empty_result()
    
    if not index:
        logger.warning("Pre-filter: empty index provided")
        return _empty_result()
    
    # Detect index format
    is_compressed = index.get("compressed", False)
    logger.info(f"Pre-filter: using {'compressed' if is_compressed else 'regular'} index")
    
    # STEP 1: Load ALL chunks with CODE
    all_chunks = _load_all_chunks_with_code(index, project_dir)
    
    if not all_chunks:
        logger.warning("Pre-filter: no chunks loaded from index")
        return _empty_result()
    
    logger.info(f"Pre-filter: loaded {len(all_chunks)} chunks with code")
    
    # STEP 2: Build chunks list WITH CODE for LLM
    # Apply token budget for LLM input
    chunks_for_llm, total_input_tokens = _build_chunks_for_llm(
        all_chunks, 
        max_input_tokens=max_tokens
    )
    
    logger.info(
        f"Pre-filter: prepared {len(chunks_for_llm)} chunks "
        f"({total_input_tokens} tokens) for LLM analysis"
    )
    
    # STEP 3: Get project map for additional context
    project_map_str = get_project_map_for_prompt(project_dir)
    
    # STEP 4: Call LLM with actual code
    selected_ids = await _call_prefilter_llm(
            user_query=user_query,
            chunks_with_code=chunks_for_llm,
            project_map_str=project_map_str,
            max_chunks=max_chunks,
            preferred_provider=preferred_provider,
            on_token=on_token,
        )
    
    # STEP 5: If LLM selection failed, use fallback
    if not selected_ids:
        logger.warning("Pre-filter: LLM selection failed, using fallback")
        selected_ids = _fallback_selection(chunks_for_llm, max_chunks)
    
    # STEP 6: Get selected chunks with code
    selected_chunks = _get_selected_chunks(
        selected_ids=selected_ids,
        all_chunks=chunks_for_llm,
    )
    
    # Calculate totals
    total_tokens = sum(chunk.tokens for chunk in selected_chunks)
    original_count = len(selected_chunks)
    
    logger.info(f"Pre-filter: selected {len(selected_chunks)} chunks, {total_tokens} tokens")
    
    # STEP 7: Apply token limit for OUTPUT (prune if needed)
    selected_chunks, pruned, pruned_count = _apply_token_limit(
        chunks=selected_chunks,
        max_tokens=max_tokens,
    )
    
    # STEP 8: Auto-include README.md if exists
    readme_path = Path(project_dir) / "README.md"
    # Проверяем, нет ли его уже в списке (чтобы не дублировать)
    readme_already_selected = any(c.file_path == "README.md" for c in selected_chunks)
    
    if readme_path.exists() and not readme_already_selected:
        readme_content = _read_file_safe(readme_path)
        if readme_content:
            token_counter = TokenCounter()
            readme_tokens = token_counter.count(readme_content)
            
            # Для strict моделей — ограничиваем README до 5k токенов
            if _is_strict_limit_model(orchestrator_model) and readme_tokens > 5000:
                # Обрезаем README для экономии токенов
                readme_lines = readme_content.splitlines()
                truncated_lines = []
                current_tokens = 0
                for line in readme_lines:
                    line_tokens = token_counter.count(line)
                    if current_tokens + line_tokens > 5000:
                        truncated_lines.append("\n... [README truncated due to token limit] ...")
                        break
                    truncated_lines.append(line)
                    current_tokens += line_tokens
                readme_content = "\n".join(truncated_lines)
                readme_tokens = token_counter.count(readme_content)
                logger.info(f"Pre-filter: README.md truncated to {readme_tokens} tokens for strict model")
            
            readme_chunk = SelectedChunk(
                chunk_id="README.md",
                file_path="README.md",
                chunk_type="documentation",
                name="Project Documentation",
                relevance_score=1.01,  # Ставим выше 1.0, чтобы он был самым первым
                reason="Project README (Auto-included)",
                tokens=readme_tokens,
                code=readme_content,
                start_line=1,
                end_line=len(readme_content.splitlines())
            )
            # Вставляем в начало списка
            selected_chunks.insert(0, readme_chunk)
            logger.info(f"Pre-filter: Auto-included README.md ({readme_tokens} tokens)")
    
    return PreFilterResult(
        selected_chunks=selected_chunks,
        total_tokens=sum(c.tokens for c in selected_chunks),
        pruned=pruned,
        pruned_count=pruned_count,
        original_count=original_count,
    )
    
    
# ============================================================================
# CHUNK LOADING (NEW - loads code from index/files)
# ============================================================================

def _load_all_chunks_with_code(
    index: Dict[str, Any],
    project_dir: str,
) -> List[SelectedChunk]:
    """
    Load ALL chunks with their actual code.
    
    Reads code from:
    1. Semantic index (if code is stored there)
    2. Original files (using line numbers from index)
    """
    chunks = []
    token_counter = TokenCounter()
    
    is_compressed = index.get("compressed", False)
    
    if is_compressed:
        chunks = _load_from_compressed_index(index, project_dir, token_counter)
    else:
        chunks = _load_from_regular_index(index, project_dir, token_counter)
    
    return chunks


def _load_from_regular_index(
    index: Dict[str, Any],
    project_dir: str,
    token_counter: TokenCounter,
) -> List[SelectedChunk]:
    """Load chunks from regular (non-compressed) semantic index"""
    chunks = []
    
    for file_path, file_data in index.get("files", {}).items():
        full_path = Path(project_dir) / file_path
        
        # Read file content once
        file_content = _read_file_safe(full_path)
        if file_content is None:
            continue
        
        file_lines = file_content.splitlines()
        
        # Load classes
        for cls in file_data.get("classes", []):
            chunk = _extract_chunk_from_lines(
                file_path=file_path,
                name=cls.get("name", ""),
                chunk_type="class",
                lines_str=cls.get("lines", ""),
                file_lines=file_lines,
                token_counter=token_counter,
                description=cls.get("description", ""),
            )
            if chunk:
                chunks.append(chunk)
        
        # Load functions
        for func in file_data.get("functions", []):
            chunk = _extract_chunk_from_lines(
                file_path=file_path,
                name=func.get("name", ""),
                chunk_type="function",
                lines_str=func.get("lines", ""),
                file_lines=file_lines,
                token_counter=token_counter,
                description=func.get("description", ""),
            )
            if chunk:
                chunks.append(chunk)
    
    return chunks


def _load_from_compressed_index(
    index: Dict[str, Any],
    project_dir: str,
    token_counter: TokenCounter,
) -> List[SelectedChunk]:
    """Load chunks from compressed semantic index"""
    chunks = []
    
    # Cache for file contents
    file_cache: Dict[str, List[str]] = {}
    
    def get_file_lines(file_path: str) -> Optional[List[str]]:
        if file_path not in file_cache:
            full_path = Path(project_dir) / file_path
            content = _read_file_safe(full_path)
            if content is None:
                file_cache[file_path] = None
            else:
                file_cache[file_path] = content.splitlines()
        return file_cache[file_path]
    
    # Load classes
    for cls in index.get("classes", []):
        file_path = cls.get("file", "")
        file_lines = get_file_lines(file_path)
        if file_lines is None:
            continue
        
        chunk = _extract_chunk_from_lines(
            file_path=file_path,
            name=cls.get("name", ""),
            chunk_type="class",
            lines_str=cls.get("lines", ""),
            file_lines=file_lines,
            token_counter=token_counter,
            description=cls.get("description", ""),
        )
        if chunk:
            chunks.append(chunk)
    
    # Load functions
    for func in index.get("functions", []):
        file_path = func.get("file", "")
        file_lines = get_file_lines(file_path)
        if file_lines is None:
            continue
        
        chunk = _extract_chunk_from_lines(
            file_path=file_path,
            name=func.get("name", ""),
            chunk_type="function",
            lines_str=func.get("lines", ""),
            file_lines=file_lines,
            token_counter=token_counter,
            description=func.get("description", ""),
        )
        if chunk:
            chunks.append(chunk)
    
    return chunks


def _extract_chunk_from_lines(
    file_path: str,
    name: str,
    chunk_type: str,
    lines_str: str,
    file_lines: List[str],
    token_counter: TokenCounter,
    description: str = "",
) -> Optional[SelectedChunk]:
    """Extract chunk code using line numbers"""
    if not lines_str or "-" not in lines_str:
        return None
    
    try:
        start_line, end_line = map(int, lines_str.split("-"))
    except ValueError:
        return None
    
    # Extract code (1-indexed to 0-indexed)
    code_lines = file_lines[start_line - 1 : end_line]
    code = "\n".join(code_lines)
    
    if not code.strip():
        return None
    
    tokens = token_counter.count(code)
    
    return SelectedChunk(
        chunk_id=f"{file_path}:{name}",
        file_path=file_path,
        chunk_type=chunk_type,
        name=name,
        relevance_score=0.0,  # Will be set by LLM
        reason=description,  # Use description as initial reason
        tokens=tokens,
        code=code,
        start_line=start_line,
        end_line=end_line,
    )


def _read_file_safe(path: Path) -> Optional[str]:
    """Safely read file with encoding fallback"""
    if not path.exists():
        return None
    
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        try:
            return path.read_text(encoding="latin-1")
        except Exception:
            return None
    except Exception:
        return None


# ============================================================================
# BUILD CHUNKS FOR LLM (with token budget)
# ============================================================================

def _build_chunks_for_llm(
    all_chunks: List[SelectedChunk],
    max_input_tokens: int,
) -> tuple[List[SelectedChunk], int]:
    """
    Build list of chunks to send to LLM.
    
    Applies token budget - includes as many chunks as possible
    while staying under max_input_tokens limit.
    
    Returns: (chunks_list, total_tokens)
    """
    # Reserve tokens for system prompt, user query, etc.
    RESERVED_TOKENS = 5000
    available_tokens = max_input_tokens - RESERVED_TOKENS
    
    selected = []
    total_tokens = 0
    
    # Sort by tokens (smaller first) to include more chunks
    sorted_chunks = sorted(all_chunks, key=lambda c: c.tokens)
    
    for chunk in sorted_chunks:
        # Check if adding this chunk exceeds budget
        chunk_overhead = 100  # XML tags, metadata
        chunk_total = chunk.tokens + chunk_overhead
        
        if total_tokens + chunk_total <= available_tokens:
            selected.append(chunk)
            total_tokens += chunk_total
        else:
            # If we have at least some chunks, stop adding
            if selected:
                logger.info(
                    f"Pre-filter: token budget reached, "
                    f"including {len(selected)}/{len(all_chunks)} chunks"
                )
                break
    
    # If no chunks fit, take at least the smallest one
    if not selected and all_chunks:
        smallest = min(all_chunks, key=lambda c: c.tokens)
        selected.append(smallest)
        total_tokens = smallest.tokens
        logger.warning(
            f"Pre-filter: forced inclusion of smallest chunk "
            f"({smallest.tokens} tokens)"
        )
    
    return selected, total_tokens


# ============================================================================
# LLM INTERACTION (UPDATED - sends code)
# ============================================================================

async def _call_prefilter_llm(
    user_query: str,
    chunks_with_code: List[SelectedChunk],
    project_map_str: str,
    max_chunks: int,
    # [NEW] Per-role provider chosen together with the pre-filter model.
    # None falls back to cfg.get_selected_agent_provider() (background default).
    preferred_provider: Optional[str] = None,
        on_token: Optional[Callable[[str], None]] = None,
    ) -> List[Dict]:
    """
    Call Pre-filter LLM with actual code.
    
    NEW: Sends full code of each chunk, not just metadata.
    """
    # Build chunks list WITH CODE
    chunks_list_str = _format_chunks_with_code(chunks_with_code)
    
    # Build messages
    messages = [
        {
            "role": "system",
            "content": _get_prefilter_system_prompt(max_chunks)
        },
        {
            "role": "user",
            "content": _get_prefilter_user_prompt(
                user_query=user_query,
                project_map=project_map_str,
                chunks_list=chunks_list_str,
                max_chunks=max_chunks,
            )
        },
    ]
    
    from config.intermediate_agent_models import get_orchestrator_model_for_agent
    model, _, model_provider = get_orchestrator_model_for_agent(
        cfg.get_available_providers(),
        preferred_provider=preferred_provider or cfg.get_selected_agent_provider(),
    )
    
    try:
        response = await call_llm(
                    model=model,
                    messages=messages,
                    temperature=0,
                    max_tokens=55000,
                    preferred_provider=model_provider,
                    on_delta=on_token,
                )
        
        if not response or not response.strip():
            logger.warning("Pre-filter: empty LLM response")
            return []
        
        return _parse_prefilter_response(response, max_chunks)
        
    except Exception as e:
        logger.error(f"Pre-filter LLM error: {e}", exc_info=True)
        return []


def _format_chunks_with_code(chunks: List[SelectedChunk]) -> str:
    """
    Format chunks WITH their actual code for LLM.
    
    Format:
    === CHUNK 1 ===
    ID: path/to/file.py:ClassName
    Type: class
    File: path/to/file.py
    Lines: 10-50
    Tokens: 200
    
    CODE:
    ```python
    class ClassName:
        def method(self):
            ...
    ```
    
    === CHUNK 2 ===
    ...
    """
    parts = []
    
    for i, chunk in enumerate(chunks, 1):
        part = f"""=== CHUNK {i} ===
ID: {chunk.chunk_id}
Type: {chunk.chunk_type}
File: {chunk.file_path}
Lines: {chunk.start_line}-{chunk.end_line}
Tokens: {chunk.tokens}

CODE:
{chunk.code}

"""
        parts.append(part)
    
    return "\n".join(parts)


def _get_prefilter_system_prompt(max_chunks: int) -> str:
    """System prompt for Pre-filter LLM"""
    return f"""You are a code analysis expert. Your task is to select the {max_chunks} most relevant code chunks for answering a user's question.

You will receive:
1. A user query about the codebase
2. A project map (file descriptions)
3. A list of code chunks WITH THEIR ACTUAL CODE

IMPORTANT: You can see the ACTUAL CODE of each chunk. Analyze the code carefully to determine relevance.

Your response must be a JSON object with this structure:
{{
    "selected_chunks": [
        {{
            "chunk_id": "path/to/file.py:ClassName",
            "relevance_score": 0.95,
            "reason": "Contains the main login logic that user asked about"
        }},
        ...
    ]
}}

Selection criteria:
1. Direct relevance to user's question (most important)
2. Contains code that answers or relates to the query
3. Dependencies that are needed to understand the main code
4. Utility functions used by relevant code

Return EXACTLY {max_chunks} chunks (or fewer if there aren't enough relevant ones).
Order by relevance_score (highest first).
Scores should be between 0.0 and 1.0.
IMPORTANT: Write the "reason" field in Russian language."""

def _get_prefilter_user_prompt(
    user_query: str,
    project_map: str,
    chunks_list: str,
    max_chunks: int,
) -> str:
    """User prompt for Pre-filter LLM"""
    return f"""USER QUERY:
{user_query}

PROJECT MAP:
{project_map if project_map else "[No project map available]"}

CODE CHUNKS TO ANALYZE:
{chunks_list}

Select the {max_chunks} most relevant chunks and return as JSON.
Remember: You can see the actual code - use it to make informed decisions!"""


# ============================================================================
# RESPONSE PARSING (unchanged)
# ============================================================================

def _parse_prefilter_response(response: str, max_chunks: int) -> List[Dict]:
    """Parse Pre-filter LLM response."""
    # Try to extract JSON
    json_str = _extract_json_from_response(response)
    
    if not json_str:
        logger.warning("Pre-filter: could not extract JSON from response")
        return _try_regex_extraction(response, max_chunks)
    
    try:
        json_str = _clean_json_string(json_str)
        result = json.loads(json_str)
        chunks = result.get("selected_chunks", [])
        
        if not chunks:
            logger.warning("Pre-filter: no 'selected_chunks' in parsed JSON")
            return _try_regex_extraction(response, max_chunks)
        
        return _normalize_chunks(chunks, max_chunks)
        
    except json.JSONDecodeError as e:
        logger.warning(f"Pre-filter JSON decode error: {e}")
        return _try_regex_extraction(response, max_chunks)


def _extract_json_from_response(response: str) -> Optional[str]:
    """Extract JSON object from LLM response"""
    # Strategy 1: JSON in markdown code block
    code_block_match = re.search(r'```(?:json)?\s*([\s\S]*?)\s*```', response)
    if code_block_match:
        content = code_block_match.group(1).strip()
        if content.startswith('{'):
            return content
    
    # Strategy 2: Brace matching
    start_idx = response.find('{')
    if start_idx != -1:
        json_str = _extract_by_brace_matching(response, start_idx)
        if json_str and '"selected_chunks"' in json_str:
            return json_str
    
    return None


def _extract_by_brace_matching(text: str, start_idx: int) -> Optional[str]:
    """Extract JSON by counting matching braces"""
    brace_count = 0
    in_string = False
    escape_next = False
    
    for i, char in enumerate(text[start_idx:], start=start_idx):
        if escape_next:
            escape_next = False
            continue
        
        if char == '\\' and in_string:
            escape_next = True
            continue
        
        if char == '"' and not escape_next:
            in_string = not in_string
            continue
        
        if in_string:
            continue
        
        if char == '{':
            brace_count += 1
        elif char == '}':
            brace_count -= 1
            if brace_count == 0:
                return text[start_idx:i + 1]
    
    return None


def _clean_json_string(json_str: str) -> str:
    """Clean common JSON issues"""
    json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
    json_str = json_str.lstrip('\ufeff\u200b')
    return json_str.strip()


def _normalize_chunks(chunks: List[Dict], max_chunks: int) -> List[Dict]:
    """Normalize chunk data structure"""
    normalized = []
    
    for chunk in chunks[:max_chunks * 2]:
        chunk_id = (
            chunk.get("chunk_id") or
            chunk.get("id") or
            chunk.get("chunk")
        )
        
        if not chunk_id or ":" not in str(chunk_id):
            continue
        
        try:
            score = float(chunk.get("relevance_score", 0.5))
            score = max(0.0, min(1.0, score))
        except (ValueError, TypeError):
            score = 0.5
        
        reason = str(chunk.get("reason", ""))[:200]
        
        normalized.append({
            "chunk_id": str(chunk_id),
            "relevance_score": score,
            "reason": reason,
        })
        
        if len(normalized) >= max_chunks:
            break
    
    normalized.sort(key=lambda x: x["relevance_score"], reverse=True)
    return normalized


def _try_regex_extraction(response: str, max_chunks: int) -> List[Dict]:
    """Fallback regex extraction"""
    pattern = r'"chunk_id"\s*:\s*"([^"]+)"[^}]*?"relevance_score"\s*:\s*([\d.]+)[^}]*?"reason"\s*:\s*"([^"]*)"'
    matches = re.findall(pattern, response, re.DOTALL)
    
    if matches:
        return [
            {
                "chunk_id": m[0],
                "relevance_score": float(m[1]),
                "reason": m[2],
            }
            for m in matches[:max_chunks]
        ]
    
    return []


# ============================================================================
# SELECTION HELPERS
# ============================================================================

def _get_selected_chunks(
    selected_ids: List[Dict],
    all_chunks: List[SelectedChunk],
) -> List[SelectedChunk]:
    """Get selected chunks by IDs, preserving LLM scores"""
    # Build lookup map
    chunks_map = {c.chunk_id: c for c in all_chunks}
    
    result = []
    for selection in selected_ids:
        chunk_id = selection.get("chunk_id", "")
        chunk = chunks_map.get(chunk_id)
        
        if chunk:
            # Update with LLM's assessment
            chunk.relevance_score = selection.get("relevance_score", 0.5)
            chunk.reason = selection.get("reason", chunk.reason)
            result.append(chunk)
    
    # Sort by relevance
    result.sort(key=lambda c: c.relevance_score, reverse=True)
    
    return result


def _apply_token_limit(
    chunks: List[SelectedChunk],
    max_tokens: int,
) -> tuple[List[SelectedChunk], bool, int]:
    """Apply token limit by pruning lowest relevance chunks (whole chunks only)"""
    total_tokens = sum(chunk.tokens for chunk in chunks)
    pruned = False
    pruned_count = 0
    
    # Remove lowest relevance chunks until under limit
    while total_tokens > max_tokens and len(chunks) > 1:
        removed = chunks.pop()  # Remove lowest relevance
        total_tokens -= removed.tokens
        pruned_count += 1
        pruned = True
        
        logger.info(
            f"Pre-filter: pruned chunk {removed.chunk_id} "
            f"({removed.tokens} tokens), total now: {total_tokens}"
        )
    
    if pruned:
        logger.warning(
            f"Pre-filter: pruned {pruned_count} chunks due to token limit. "
            f"Remaining: {len(chunks)}"
        )
    
    return chunks, pruned, pruned_count


def _fallback_selection(
    chunks: List[SelectedChunk],
    max_chunks: int,
) -> List[Dict]:
    """Fallback: select first N chunks if LLM fails"""
    return [
        {
            "chunk_id": c.chunk_id,
            "relevance_score": 0.5,
            "reason": "Fallback selection",
        }
        for c in chunks[:max_chunks]
    ]


def _empty_result() -> PreFilterResult:
    """Return empty result"""
    return PreFilterResult(
        selected_chunks=[],
        total_tokens=0,
        pruned=False,
        pruned_count=0,
        original_count=0,
    )



_PLAN_REVISION_CORRECTION = """CORRECTED DIFF SYNTAX (HIGHEST PRECEDENCE)

THIS CORRECTED EXAMPLE OVERRIDES ANY EARLIER INDENTED DIFF EXAMPLE.

THREE RULES:
1. Prefixes MUST be at column 0: one space = context, '-' = removal, '+' = addition, '@@' = hunk header. Optional '--- vN' / '+++ vN+1' lines also at column 0.
2. Hunk counts MUST equal the actual body-line counts: old_count = number of context+removal body lines; new_count = number of context+addition body lines.
3. Context lines MUST be copied from the numbered previous plan WITHOUT the 'NNNN|' numbered prefix, byte-for-byte.

MINIMAL COLUMN-0 EXAMPLE (with an explicitly literal single-space empty context line):

###PlanDiff#####
--- vN
+++ vN+1
@@ -1,4 +1,5 @@
 first context line
 second context line
 
-replaced line one
+replacement line one
+added line two
###PlanDiff#####

Body-line counts: old_count=4 (three context lines including the empty single-space line + one removal); new_count=5 (three context lines + two additions). Prefixes are at column 0.
"""



def _salvage_plan_diff_response(response: str, previous_plan: str) -> Optional[str]:
    """Salvage a plan diff response that copied the older indented example.

    Safety net for AI responses that already copied the older indented example
    format. Does NOT modify plan_state.py.

    Preconditions: ``previous_plan`` non-empty; ``response`` contains a complete
    ``PLAN_DIFF_MARKER`` pair; the extracted body contains at least one ``@@``
    hunk header.

    Normalization: only inside the first complete diff block, for each line with
    >= 2 leading space characters, strips the visual indentation and re-emits the
    line with its canonical column-0 prefix (``" "`` for context payload, ``-``,
    ``+``, ``@@``, ``--- vN``, ``+++ vN+1`` kept as-is). Lines already in canonical
    form (exactly one leading space + context text, or a line consisting of exactly
    one space) are preserved byte-for-byte. Text outside the diff block is
    preserved. A ``'NNNN|'`` prefix in body text is never repaired/removed.

    Recounting: for each hunk, deterministically rewrites the header counts from
    the actual body lines (old = context+removal; new = context+addition) while
    preserving ``old_start`` and ``new_start``.

    Returns the normalized full response string, or ``None`` when the body cannot
    be recognized OR when no de-indentation/count change was actually needed
    (identity → ``None``). Never raises.
    """
    try:
        if not isinstance(previous_plan, str) or not previous_plan.strip():
            return None
        if not isinstance(response, str):
            return None

        marker = PLAN_DIFF_MARKER if isinstance(PLAN_DIFF_MARKER, str) else "###PlanDiff#####"
        first = response.find(marker)
        if first == -1:
            return None
        body_start = first + len(marker)
        close = response.find(marker, body_start)
        if close == -1:
            return None

        raw_body = response[body_start:close]
        raw_body_lstripped = raw_body.lstrip("\r\n")
        if "@@" not in raw_body_lstripped:
            return None

        normalized = raw_body_lstripped.replace("\r\n", "\n").replace("\r", "\n")
        lines = normalized.split("\n")
        if lines and lines[-1] == "" and normalized.endswith("\n"):
            lines = lines[:-1]

        _hunk_re = re.compile(r"^@@\s+-(\d+),(\d+)\s+\+(\d+),(\d+)\s+@@\s*$")

        def _canonicalize(line: str) -> str:
            """Reduce a >=2-leading-space line to canonical column-0 form."""
            stripped = line.rstrip("\r\n")
            leading = len(stripped) - len(stripped.lstrip(" "))
            if leading < 2:
                return stripped
            payload = stripped[leading:]
            if payload.startswith("@@"):
                return payload
            if payload.startswith("--- v") or payload.startswith("+++ v"):
                return payload
            if payload.startswith("-"):
                return payload
            if payload.startswith("+"):
                return payload
            if payload.startswith(" "):
                return payload
            return " " + payload

        new_lines: List[str] = []
        any_change = False
        for line in lines:
            if line == "":
                new_lines.append("")
                continue
            leading = len(line) - len(line.lstrip(" "))
            if leading >= 2:
                any_change = True
                new_lines.append(_canonicalize(line))
            else:
                new_lines.append(line)

        recounted = list(new_lines)
        i = 0
        n = len(recounted)
        while i < n:
            m = _hunk_re.match(recounted[i])
            if not m:
                i += 1
                continue
            old_start = int(m.group(1))
            new_start = int(m.group(3))
            original_counts = (int(m.group(2)), int(m.group(4)))
            j = i + 1
            old_count = 0
            new_count = 0
            while j < n:
                l = recounted[j]
                if l.startswith("@@"):
                    break
                if l.startswith("--- v"):
                    break
                if l.startswith("+++ v"):
                    break
                if l == "":
                    j += 1
                    continue
                first_ch = l[:1]
                if first_ch == " ":
                    old_count += 1
                    new_count += 1
                elif first_ch == "-":
                    old_count += 1
                elif first_ch == "+":
                    new_count += 1
                else:
                    break
                j += 1
            if (old_count, new_count) != original_counts:
                any_change = True
            recounted[i] = f"@@ -{old_start},{old_count} +{new_start},{new_count} @@"
            i = j

        if not any_change:
            return None

        new_body = "\n".join(recounted)
        return f"{response[:body_start]}\n{new_body}\n{response[close:]}"
    except Exception as _salvage_err:
        logger.debug(f"_salvage_plan_diff_response failed: {_salvage_err}")
        return None
