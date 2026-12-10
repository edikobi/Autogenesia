# app/agents/agent_pipeline.py
"""
Agent Pipeline - Central coordinator for Agent Mode.

Orchestrates the complete flow:
1. Orchestrator analyzes request and generates instruction
2. Code Generator creates code based on instruction
3. Change Validator validates syntax, imports, types, integration
4. AI Validator checks if code addresses the request
5. User confirms changes
6. Changes are applied via VFS + BackupManager

Key principles:
- NO changes to real files until user confirms
- All validation happens on VirtualFileSystem
- Feedback loop for rejected code
- Full history and audit trail
"""

from __future__ import annotations

import asyncio
import logging
import uuid
import os
import threading
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Optional, List, Dict, Any, Callable, TYPE_CHECKING, Union, Set, Tuple
import pycodestyle
from app.services.tree_sitter_parser import MultiLanguageParser, FaultTolerantParser
from config.settings import cfg
from app.services.syntax_fixer_agent import attempt_ai_syntax_fix, extract_surrounding_context

# Core services
from app.services.virtual_fs import VirtualFileSystem, ChangeType, CommitResult, PendingChange
from app.services.backup_manager import BackupManager
from app.services.change_validator import ChangeValidator, ValidationResult, ValidationLevel

# Agents
from app.agents.orchestrator import orchestrate_agent, OrchestratorResult
from app.agents.code_generator import generate_code_agent_mode, CodeGeneratorResult
from app.agents.validator import AIValidator, AIValidationResult, AIValidationRequest
from app.agents.pre_filter import pre_filter_chunks, PreFilterResult
from app.agents.tester import TesterAgent, TesterReport
from app.utils.tester_translator import translate_tester_report

# Feedback system
from app.agents.feedback_handler import (
    FeedbackHandler,
    FeedbackSource,
    ValidatorFeedback,
    TestRunFeedback,
    StagingErrorType,
)
from app.agents.feedback_loop import (
    FeedbackLoopState,
    FeedbackAction,
    create_feedback_loop,
)

from app.services.file_modifier import FileModifier, ParsedCodeBlock, ModifyResult

# History
from app.history.manager import HistoryManager


from app.tools.dependency_manager import DependencyManager
from app.agents.feedback_prompt_loader import reset_feedback_loader

# Utils
# (больше не использую) from app.utils.compact_index import get_compact_index_for_orchestrator
from app.utils.token_counter import TokenCounter
from app.services.project_map_builder import get_project_map_for_prompt

# Validation logging
from app.utils.validation_logger import get_validation_logger, log_validation_error

from app.services.change_validator import ChangeValidator, ValidationResult, ValidationLevel, IssueSeverity
if TYPE_CHECKING:
    from app.history.storage import Thread
    from app.services.change_validator import ValidationIssue

logger = logging.getLogger(__name__)


def _load_compact_index_md(project_dir: str) -> str:
    """
    Загружает compact_index.md для Orchestrator.
    
    Это компактная карта проекта (~3-5k токенов), а не полный JSON индекс.
    
    Args:
        project_dir: Путь к директории проекта
        
    Returns:
        Содержимое compact_index.md или fallback-сообщение
    """
    compact_md_path = Path(project_dir) / ".ai-agent" / "compact_index.md"
    
    if compact_md_path.exists():
        try:
            content = compact_md_path.read_text(encoding="utf-8")
            logger.info(f"Loaded compact_index.md ({len(content)} chars, ~{len(content)//4} tokens)")
            return content
        except Exception as e:
            logger.warning(f"Failed to read compact_index.md: {e}")
    
    # Fallback — файл не найден
    logger.warning(f"compact_index.md not found at {compact_md_path}")
    return "[Project index not available. Please run indexing first.]"

class ValidationToolchainError(Exception):
    """Raised when BOTH the primary (pyright) and fallback (ruff) Python structural validators are unavailable, crash, time out, or return unreadable output. This is a hard, user-facing failure: the validation toolchain itself is non-functional, so the pipeline cannot guarantee code integrity and must stop with a clear message instead of silently looping."""
    pass

# ============================================================================
# ENUMS & DATA STRUCTURES
# ============================================================================

class PipelineMode(Enum):
    """Pipeline execution mode"""
    AGENT = "agent"           # Full autonomous mode with file modifications
    ASK = "ask"               # Analysis only, no modifications
    NEW_PROJECT = "new_project"  # Create new project


@dataclass
class OrchestratorFeedbackDecision:
    """Result of Orchestrator's decision on validator feedback"""
    decision: str  # "ACCEPT" or "OVERRIDE"
    reasoning: str
    new_instruction: Optional[str] = None  # Only if ACCEPT
    new_analysis: Optional[str] = None
    
    

class PipelineStatus(Enum):
    """Current pipeline status"""
    IDLE = "idle"
    ANALYZING = "analyzing"
    GENERATING = "generating"
    VALIDATING = "validating"
    AWAITING_CONFIRMATION = "awaiting_confirmation"
    APPLYING = "applying"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass
class PendingDeletion:
    """Deletion to be applied after tests pass."""
    target_name: str
    target_type: str  # METHOD | FUNCTION | CLASS
    file_path: str
    parent_class: Optional[str] = None
    reason: str = ""


def extract_deletions_from_instruction(instruction: str) -> tuple[str, List[PendingDeletion]]:
    """
    Extract DELETE sections from Orchestrator instruction.
    
    Supports two formats:
    
    1. Element deletion (method/function/class):
       ```
       #### DELETE: `element_name`
       **Type:** METHOD | FUNCTION | CLASS
       **In class:** `ClassName` (optional, for methods)
       **File:** `path/to/file.py`
       **Reason:** Why this should be removed
       ```
    
    2. Whole file deletion:
       ```
       ### FILE: `DELETE: path/to/file.py`
       **Reason:** Why this file should be removed
       ```
    
    Args:
        instruction: Full Orchestrator instruction text
        
    Returns:
        Tuple of:
        - Clean instruction with DELETE blocks removed
        - List of PendingDeletion objects
    """
    import re
    
    deletions: List[PendingDeletion] = []
    
    # === PATTERN 1: Element deletion (method/function/class) ===
    element_delete_pattern = re.compile(
        r'####\s*DELETE:\s*`([^`]+)`\s*\n'
        r'\*\*Type:\*\*\s*(METHOD|FUNCTION|CLASS)\s*\n'
        r'(?:\*\*In\s+class:\*\*\s*`([^`]+)`\s*\n)?'
        r'\*\*File:\*\*\s*`([^`]+)`\s*\n'
        r'\*\*Reason:\*\*\s*(.+?)(?=\n####|\n###|\n##|\n---|\Z)',
        re.DOTALL | re.IGNORECASE
    )
    
    for match in element_delete_pattern.finditer(instruction):
        deletions.append(PendingDeletion(
            target_name=match.group(1).strip(),
            target_type=match.group(2).upper(),
            parent_class=match.group(3).strip() if match.group(3) else None,
            file_path=match.group(4).strip(),
            reason=match.group(5).strip(),
        ))
    
    # === PATTERN 2: Whole file deletion ===
    # Format: ### FILE: `DELETE: path/to/file.py`
    file_delete_pattern = re.compile(
        r'###\s*FILE:\s*`DELETE:\s*([^`]+)`\s*\n'
        r'\*\*Reason:\*\*\s*(.+?)(?=\n###|\n##|\n---|\Z)',
        re.DOTALL | re.IGNORECASE
    )
    
    for match in file_delete_pattern.finditer(instruction):
        file_path = match.group(1).strip()
        reason = match.group(2).strip()
        
        deletions.append(PendingDeletion(
            target_name=file_path,  # For files, target_name is the path
            target_type="FILE",
            parent_class=None,
            file_path=file_path,
            reason=reason,
        ))
    
    # === CLEAN INSTRUCTION ===
    # Remove all DELETE blocks from instruction
    clean_instruction = element_delete_pattern.sub('', instruction)
    clean_instruction = file_delete_pattern.sub('', clean_instruction)
    
    # Remove "## Deletions Required" section header if present
    clean_instruction = re.sub(
        r'---\s*\n##\s*Deletions?\s+Required\s*\n*',
        '',
        clean_instruction,
        flags=re.IGNORECASE
    )
    
    # Clean up excessive newlines
    clean_instruction = re.sub(r'\n{3,}', '\n\n', clean_instruction)
    
    return clean_instruction.strip(), deletions


def parse_response_type(response: str) -> tuple[str, Optional[str]]:
    """
    Parse RESPONSE_TYPE from Orchestrator response.
    
    FIXED: More robust detection - check for ANY code generation indicators.
    Reduced false positives for DIRECT_ANSWER.
    
    Returns:
        Tuple of (response_type, direct_answer_content)
        response_type: "DIRECT_ANSWER" | "CODE_INSTRUCTION"
        direct_answer_content: Content if DIRECT_ANSWER, else None
    """
    import re
    
    if not response or not response.strip():
        return "DIRECT_ANSWER", ""
    
    # === 1. Check for explicit RESPONSE_TYPE marker (highest priority) ===
    type_match = re.search(
        r'\*\*RESPONSE_TYPE:\*\*\s*(DIRECT_ANSWER|CODE_INSTRUCTION)',
        response,
        re.IGNORECASE
    )
    
    if type_match:
        response_type = type_match.group(1).upper()
        
        if response_type == "DIRECT_ANSWER":
            # Extract ## Answer section
            answer_match = re.search(
                r'##\s*(?:Answer|Ответ)\s*\n(.*?)(?=\n##|\Z)',
                response,
                re.DOTALL | re.IGNORECASE
            )
            answer_content = answer_match.group(1).strip() if answer_match else response
            return "DIRECT_ANSWER", answer_content
        else:
            return "CODE_INSTRUCTION", None
    
    # === 2. Check for instruction section headers ===
    instruction_header_patterns = [
        # English
        r'##\s*Instruction\s+for\s+Code\s+Generator',
        r'##\s*Instruction[:\s]',
        r'##\s*Code\s+Changes',
        r'##\s*Implementation\s',
        r'##\s*Changes?\s+Required',
        r'##\s*Modifications?\s',
        
        # Russian
        r'##\s*Инструкция\s+для\s+Code\s+Generator',
        r'##\s*Инструкция\s+для\s+генератора',
        r'##\s*Инструкция[:\s]',
        r'##\s*Изменения\s+кода',
        r'##\s*Необходимые\s+изменения',
    ]
    
    for pattern in instruction_header_patterns:
        if re.search(pattern, response, re.IGNORECASE):
            return "CODE_INSTRUCTION", None
    
    # === 3. Check for CODE_BLOCK markers ===
    code_block_patterns = [
        r'###\s*CODE_BLOCK',
        r'```python\s*\n(?:#\s*)?FILE:',
        r'```python\s*\nFILE:',
    ]
    
    for pattern in code_block_patterns:
        if re.search(pattern, response, re.IGNORECASE):
            return "CODE_INSTRUCTION", None
    
    # === 4. Check for code generation directives ===
    directive_patterns = [
        (r'FILE:\s*[`"]?[\w/\\.-]+\.py[`"]?', 'FILE'),
        (r'MODE:\s*(REPLACE_|INSERT_|APPEND_|PATCH_|CREATE_|MODIFY_|PY_|PY\s|PY[A-Z])', 'MODE'),
        (r'TARGET_CLASS:\s*[`"]?\w+[`"]?', 'TARGET_CLASS'),
        (r'TARGET_METHOD:\s*[`"]?\w+[`"]?', 'TARGET_METHOD'),
        (r'TARGET_FUNCTION:\s*[`"]?\w+[`"]?', 'TARGET_FUNCTION'),
        (r'\*\*SCOPE:\*\*', 'SCOPE'),
        (r'\*\*Task:\*\*', 'Task'),
        (r'\*\*File:\*\*', 'File'),
        (r'\*\*Changes:\*\*', 'Changes'),
    ]
    
    directive_count = 0
    found_directives = []
    for pattern, name in directive_patterns:
        if re.search(pattern, response, re.IGNORECASE):
            directive_count += 1
            found_directives.append(name)
    
    # If 2+ directives found, definitely code instruction
    if directive_count >= 2:
        logger.debug(f"parse_response_type: CODE_INSTRUCTION via directives: {found_directives}")
        return "CODE_INSTRUCTION", None
    
    # === 5. Check for substantial Python code ===
    code_blocks = re.findall(r'```python\s*\n(.+?)```', response, re.DOTALL)
    if code_blocks:
        # Count actual code lines (not comments, not empty)
        total_code_lines = 0
        for block in code_blocks:
            for line in block.strip().split('\n'):
                stripped = line.strip()
                if stripped and not stripped.startswith('#'):
                    total_code_lines += 1
        
        # More than 5 actual code lines
        if total_code_lines > 5:
            logger.debug(f"parse_response_type: CODE_INSTRUCTION via code blocks ({total_code_lines} lines)")
            return "CODE_INSTRUCTION", None
    
    # === 6. Check for action keywords in context ===
    action_patterns = [
        r'(?:add|create|modify|update|change|implement|write|insert|replace|delete|remove)\s+(?:a\s+)?(?:method|function|class|file)',
        r'(?:добавить|создать|изменить|обновить|реализовать|написать|вставить|заменить|удалить)\s+(?:метод|функцию|класс|файл)',
    ]
    
    for pattern in action_patterns:
        if re.search(pattern, response, re.IGNORECASE):
            # Only if combined with code or file reference
            if '```python' in response or re.search(r'`[^`]+\.py`', response):
                return "CODE_INSTRUCTION", None
    
    # === 7. Check for explicit "no code needed" indicators ===
    no_code_patterns = [
        r'no\s+code\s+changes?\s+(?:are\s+)?(?:needed|required|necessary)',
        r'не\s+требуется\s+(?:никаких\s+)?изменени',
        r'код\s+менять\s+не\s+нужно',
        r'изменения\s+кода\s+не\s+требуются',
        r'this\s+is\s+(?:just\s+)?(?:a\s+)?(?:question|clarification)',
        r'это\s+(?:просто\s+)?вопрос',
        r'\*\*RESPONSE_TYPE:\*\*\s*DIRECT_ANSWER',  # Even without full match above
    ]
    
    for pattern in no_code_patterns:
        if re.search(pattern, response, re.IGNORECASE):
            logger.debug(f"parse_response_type: DIRECT_ANSWER via explicit indicator")
            return "DIRECT_ANSWER", response
    
    # === 8. Check response structure ===
    has_analysis = bool(re.search(r'##\s*(?:Analysis|Анализ)', response, re.IGNORECASE))
    has_answer = bool(re.search(r'##\s*(?:Answer|Ответ)', response, re.IGNORECASE))
    
    # If has ## Analysis but no ## Answer, and response is long with code references
    if has_analysis and not has_answer:
        # Check for any file references
        has_file_ref = bool(re.search(r'`[^`]+\.py`', response))
        # Check for def/class in response
        has_code_def = bool(re.search(r'\b(?:def|class|async\s+def)\s+\w+', response))
        
        if has_file_ref or has_code_def:
            logger.debug("parse_response_type: CODE_INSTRUCTION via structure (analysis + file refs)")
            return "CODE_INSTRUCTION", None
    
    # === 9. Final check: Does it have ## Answer section? ===
    if has_answer:
        answer_match = re.search(
            r'##\s*(?:Answer|Ответ)\s*\n(.*?)(?=\n##|\Z)',
            response,
            re.DOTALL | re.IGNORECASE
        )
        if answer_match:
            return "DIRECT_ANSWER", answer_match.group(1).strip()
    
    # === 10. Default: Assume CODE_INSTRUCTION if response is substantial ===
    # This is a change from previous behavior - we now default to CODE_INSTRUCTION
    # if the response is long enough and doesn't explicitly say "no code needed"
    if len(response) > 500:
        logger.debug("parse_response_type: Defaulting to CODE_INSTRUCTION (long response without explicit DIRECT_ANSWER)")
        return "CODE_INSTRUCTION", None
    
    # Short response without clear indicators - treat as direct answer
    return "DIRECT_ANSWER", response



@dataclass
class PendingChange:
    """A pending change awaiting user confirmation"""
    file_path: str
    code_block: ParsedCodeBlock
    modify_result: ModifyResult
    validation_passed: bool
    ai_validation_passed: bool


@dataclass
class PipelineResult:
    """Result of pipeline execution"""
    success: bool
    status: PipelineStatus
    
    # Analysis
    analysis: str = ""
    instruction: str = ""
    
    # Generated code
    code_blocks: List[ParsedCodeBlock] = field(default_factory=list)
    
    # Validation
    validation_result: Optional[Dict[str, Any]] = None
    ai_validation_result: Optional[Dict[str, Any]] = None
    
    # NEW: Orchestrator's decision on validator feedback
    orchestrator_decision: Optional['OrchestratorFeedbackDecision'] = None
    
    # Pending changes (before user confirmation)
    pending_changes: List[PendingChange] = field(default_factory=list)
    diffs: Dict[str, str] = field(default_factory=dict)
    
    # Applied changes (after confirmation)
    applied_files: List[str] = field(default_factory=list)
    
    # Feedback loop info
    feedback_iterations: int = 0
    
    # Errors
    errors: List[str] = field(default_factory=list)
    
    # Timing
    duration_ms: float = 0.0
    
    
    def to_dict(self) -> Dict[str, Any]:
        return {
            "success": self.success,
            "status": self.status.value,
            "analysis": self.analysis,
            "instruction": self.instruction,
            "code_blocks_count": len(self.code_blocks),
            "pending_changes_count": len(self.pending_changes),
            "applied_files": self.applied_files,
            "feedback_iterations": self.feedback_iterations,
            "errors": self.errors,
            "duration_ms": self.duration_ms,
        }



@dataclass
class ApplyResult:
    """Result of applying changes"""
    success: bool
    applied_files: List[str]
    created_files: List[str]
    errors: List[str]
    backup_session_id: Optional[str] = None


# ============================================================================
# CALLBACKS TYPE
# ============================================================================

# Callback types for UI updates
OnThinkingCallback = Callable[[str], None]
OnToolCallCallback = Callable[[str, Dict, str, bool], None]
OnValidationCallback = Callable[[Dict[str, Any]], None]
OnStatusCallback = Callable[[PipelineStatus, str], None]

OnStageCallback = Callable[[str, str, Optional[Dict[str, Any]]], None]

OnUserDecisionCallback = Callable[[str, Dict[str, Any]], str]


def _count_skipped_reasons(runtime_summary: Optional[Dict[str, Any]]) -> Dict[str, int]:
    """
    Count reasons for skipped runtime files.
    
    Args:
        runtime_summary: Runtime test summary dict from RuntimeTestSummary.to_dict()
        
    Returns:
        Dict mapping reason -> count
    """
    if not runtime_summary:
        return {}
    
    reasons: Dict[str, int] = {}
    for r in runtime_summary.get("results", []):
        if r.get("status") == "skipped":
            msg = r.get("message", "Unknown")
            # Simplify/categorize reason
            msg_lower = msg.lower()
            if "web app" in msg_lower or "flask" in msg_lower or "fastapi" in msg_lower or "django" in msg_lower:
                reason = "Web приложения (Flask/FastAPI/Django)"
            elif "gui" in msg_lower or "pygame" in msg_lower or "tkinter" in msg_lower or "pyqt" in msg_lower:
                reason = "GUI приложения (headless)"
            elif "insufficient time" in msg_lower or "time budget" in msg_lower:
                reason = "Недостаточно времени"
            elif "no test" in msg_lower:
                reason = "Нет тестов для типа"
            elif "postgres" in msg_lower:
                reason = "PostgreSQL (нет test URL)"
            else:
                # Truncate long reasons
                reason = msg[:40] + "..." if len(msg) > 40 else msg
            
            reasons[reason] = reasons.get(reason, 0) + 1
    
    return reasons




# ============================================================================
# MAIN PIPELINE CLASS
# ============================================================================

class AgentPipeline:
    """
    Central coordinator for Agent Mode.
    
    Manages the complete lifecycle:
    - Request analysis via Orchestrator
    - Code generation via Code Generator
    - Multi-level validation (syntax, imports, types, AI)
    - User confirmation before applying
    - Backup and apply via VFS
    
    Example:
        pipeline = AgentPipeline(
            project_dir="/path/to/project",
            history_manager=history_manager,
            thread_id="thread-123",
        )
        
        result = await pipeline.process_request(
            user_request="Add login method to AuthService",
            history=[...],
            mode=PipelineMode.AGENT,
        )
        
        if result.pending_changes:
            # Show diff to user
            print(result.diffs)
            
            # If user confirms
            apply_result = await pipeline.apply_pending_changes()
    """
# Pyright rules that represent CRITICAL structural problems. Diagnostics
    # whose `rule` is NOT in this set are treated as non-critical type-inference
    # noise and are dropped, mirroring pyrightconfig.json's "none" overrides.
    # This is a defense layer: when an explicit file path or CLI quirk causes
    # pyright to ignore diagnosticSeverityOverrides, this allowlist still
    # guarantees only critical errors fail staging validation.
    _CRITICAL_PYRIGHT_RULES = {
        "reportUndefinedVariable",
        "reportUnusedClass",
        "reportUnusedFunction",
        "reportUnusedVariable",
        "reportAttributeAccessIssue",
        "reportSelfClsParameterName",
        "reportAssertAlwaysTrue",
        "reportSyntaxError",
    }
    
    
    # Configuration
    MAX_FEEDBACK_ITERATIONS = 10
    MAX_VALIDATION_RETRIES = 10
    
    def __init__(
        self,
        project_dir: Optional[str] = None,
        history_manager: Optional[HistoryManager] = None,
        thread_id: Optional[str] = None,
        project_index: Optional[Dict[str, Any]] = None,
        enable_type_checking: bool = False,
        generator_model: Optional[str] = None,  # NEW: модель генератора
    ):
        """
        Initialize Agent Pipeline.
        
        Args:
            project_dir: Path to project root
            history_manager: HistoryManager for saving history
            thread_id: Current thread ID
            project_index: Pre-loaded project index (optional)
            enable_type_checking: Enable mypy type checking
            generator_model: Model to use for code generation (optional)
        """
        self.project_dir = project_dir or "."
        self.history_manager = history_manager
        self.thread_id = thread_id
        self.project_index = project_index or {}
        
        self._enable_type_checking = enable_type_checking
        
        # [NEW] Модель оркестратора (если None — используется роутер)
        self._orchestrator_model: Optional[str] = None
        # [NEW] Per-role provider для оркестратора (если None — fallback к selected_agent_provider)
        self._orchestrator_provider: Optional[str] = None
        
        # [NEW] Модель генератора
        self._generator_model: Optional[str] = generator_model
        # [NEW] Per-role provider для генератора (если None — fallback к selected_agent_provider)
        self._generator_provider: Optional[str] = None
        
        # Initialize services
        self.vfs = VirtualFileSystem(self.project_dir)
        self.backup_manager = BackupManager(self.project_dir)
        self.ai_validator = AIValidator()
        self.token_counter = TokenCounter()
        self.dependency_manager = DependencyManager(Path(self.project_dir))
        
        # Initialize parsers (Mandatory)
        try:
            self.ts_parser = FaultTolerantParser()
            logger.info("FaultTolerantParser (Python) initialized successfully")
        except Exception as e:
            logger.error(f"Failed to initialize FaultTolerantParser: {e}")
            print(f"❌ [SYSTEM] Critical Error: Failed to initialize FaultTolerantParser (Python): {e}")
            self.ts_parser = None
            
        try:
            self.ml_parser = MultiLanguageParser()
            logger.info("MultiLanguageParser initialized successfully")
        except Exception as e:
            logger.error(f"Failed to initialize MultiLanguageParser: {e}")
            print(f"❌ [SYSTEM] Critical Error: Failed to initialize MultiLanguageParser: {e}")
            self.ml_parser = None
        
        # Ensure formatting tools are available in project venv
        try:
            formatting_result = self.dependency_manager.ensure_formatting_tools()
            installed_tools = [t for t, success in formatting_result.items() if success]
            if installed_tools:
                logger.info(f"Formatting tools available in project venv: {installed_tools}")
        except Exception as e:
            logger.warning(f"Could not ensure formatting tools: {e}")
        
        # Store the project python path for later use
        self._project_python_path = self.dependency_manager._python_path
        
        # Initialize FileModifier with project python path for auto-formatting
        self.file_modifier = FileModifier(project_python_path=self._project_python_path)
        
        # State
        self.status = PipelineStatus.IDLE
        self.feedback_loop: Optional[FeedbackLoopState] = None
        self.current_session_id: Optional[str] = None
        
        # Pending changes (awaiting user confirmation)
        self._pending_changes: List[PendingChange] = []
        self._pending_deletions: List[PendingDeletion] = []
        self._pending_user_request: str = ""
        self._pending_orchestrator_instruction: str = ""
        self._current_generated_code: str = ""

        self._tester_report: Optional['TesterReport'] = None

        self._tester_agent: Optional['TesterAgent'] = None
        
        self._last_pyright_warnings: List[str] = []
        
        # Callbacks
        self._on_thinking: Optional[OnThinkingCallback] = None
        self._on_tool_call: Optional[OnToolCallCallback] = None
        self._on_validation: Optional[OnValidationCallback] = None
        self._on_status: Optional[OnStatusCallback] = None
        self._on_token: Optional[Callable[[str], None]] = None
        
        self._on_stage: Optional[Callable] = None
        self._on_user_decision: Optional[Callable] = None
        
        logger.info(f"AgentPipeline initialized: project_dir={self.project_dir}, generator_model={generator_model}")
        
        try:
            ruff_bg_thread = threading.Thread(
                target=self._ensure_ruff_in_background,
                daemon=True,
                name="ruff-bg-install",
            )
            ruff_bg_thread.start()
            logger.debug("[ruff] Background ruff availability check started")
        except Exception as e:
            logger.warning(f"[ruff] Could not start background ruff check thread (non-fatal): {e}")
        
       
        
    def _ensure_ruff_in_background(self) -> None:
        """Checks ruff availability in the project venv and installs it if missing.
        Runs in a background thread — does NOT block the pipeline.
        Called once at AgentPipeline startup.
        """
        import subprocess
        try:
            python_exe = self.dependency_manager._python_path
            
            # Check if ruff is already available
            ruff_available = False
            try:
                check_result = subprocess.run(
                    [python_exe, "-m", "ruff", "--version"],
                    capture_output=True,
                    text=True,
                    encoding='utf-8',
                    errors='replace',
                    timeout=10,
                )
                if check_result.returncode == 0:
                    logger.debug("[ruff] ruff already available in project venv (background check)")
                    ruff_available = True
            except subprocess.TimeoutExpired:
                logger.warning("[ruff] ruff version check timed out in background, attempting install anyway")
            
            if not ruff_available:
                logger.info("[ruff] ruff not found in project venv, installing in background...")
                install_results = self.dependency_manager.ensure_formatting_tools(["ruff"])
                if install_results.get("ruff"):
                    logger.info("[ruff] ruff installed successfully in background")
                else:
                    logger.warning("[ruff] ruff background install failed (non-fatal)")
        
        except Exception as e:
            logger.warning(f"[ruff] Background ruff check/install error (non-fatal): {e}")
        
        
    # ========================================================================
    # MAIN ENTRY POINT
    # ========================================================================
    
    def set_orchestrator_model(self, model: Optional[str]):
        """
        Set the orchestrator model to use.
        
        If model is None, the router will automatically select a model.
        If model is set, the router is bypassed.
        
        Args:
            model: Model identifier (e.g., cfg.MODEL_SONNET_4_5) or None for auto-routing
        """
        self._orchestrator_model = model
        if model:
            logger.info(f"AgentPipeline: orchestrator model set to {cfg.get_model_display_name(model)}")
        else:
            logger.info("AgentPipeline: orchestrator model set to auto (router)")    
   
   
    def set_generator_model(self, model: Optional[str]):
        """
        Set the generator model to use.
        
        If model is None, the default from config will be used.
        
        Args:
            model: Model identifier (e.g., cfg.MODEL_GLM_4_7) or None for default
        """
        self._generator_model = model
        if model:
            logger.info(f"AgentPipeline: generator model set to {cfg.get_model_display_name(model)}")
        else:
            logger.info("AgentPipeline: generator model set to default (from config)")    

    def set_orchestrator_provider(self, provider: Optional[str]):
        """
        Set the per-role provider for the orchestrator.
        
        When the orchestrator uses a fixed model (router disabled), this provider
        is passed as preferred_provider when calling the orchestrator LLM. When
        the router is enabled, the router determines the provider itself and this
        value is not used.
        
        Args:
            provider: Provider name (e.g., "opencode_go") or None to fall back to
                      cfg.get_selected_agent_provider().
        """
        self._orchestrator_provider = provider
        if provider:
            logger.info(f"AgentPipeline: orchestrator provider set to {provider}")

    def set_generator_provider(self, provider: Optional[str]):
        """
        Set the per-role provider for the code generator.
        
        This provider is passed as preferred_provider when calling the code
        generator LLM, overriding cfg.get_selected_agent_provider().
        
        Args:
            provider: Provider name (e.g., "opencode_go") or None to fall back to
                      cfg.get_selected_agent_provider().
        """
        self._generator_provider = provider
        if provider:
            logger.info(f"AgentPipeline: generator provider set to {provider}")
    
    async def process_request(
            self,
            user_request: str,
            history: List[Dict[str, str]],
            mode: PipelineMode = PipelineMode.AGENT,
            on_thinking: Optional[OnThinkingCallback] = None,
            on_tool_call: Optional[OnToolCallCallback] = None,
            on_validation: Optional[OnValidationCallback] = None,
            on_status: Optional[OnStatusCallback] = None,
            on_stage: Optional[OnStageCallback] = None,
            on_user_decision: Optional[OnUserDecisionCallback] = None,
                on_token: Optional[Callable[[str], None]] = None,
                    prefilter_advice: str = "",
                    *,
                        _preserve_vfs: bool = False,
                        _direct_answer_retry_depth: int = 0,
                        ) -> PipelineResult:
            """
            Process a user request through the complete pipeline with feedback loops.
        
            Flow:
            1. Orchestrator analyzes → generates instruction
            2. Code Generator writes code
            3. Technical Validation (syntax, imports, integration)
            - On error → feedback to Orchestrator → loop from step 1
            4. AI Validator checks semantic correctness
            - On rejection → Orchestrator decides (accept/override)
            - If Orchestrator accepts → loop from step 1
            - If Orchestrator overrides → user decides
            5. Tests + Runtime run in VFS
            - On error → feedback to Orchestrator → loop from step 1
            6. User confirmation → apply to real files
        
            History is preserved across all iterations!
            """
            import time
            from app.utils.pipeline_trace_logger import PipelineTraceLogger
        
            start_time = time.time()
        
            # Store callbacks
            self._on_thinking = on_thinking
            self._on_tool_call = on_tool_call
            self._on_validation = on_validation
            self._on_status = on_status
            self._on_stage = on_stage
            self._on_user_decision = on_user_decision
            self._on_token = on_token
            self._prefilter_advice = prefilter_advice
        
            # Initialize result
            result = PipelineResult(
                success=False,
                status=PipelineStatus.ANALYZING,
            )
        
            # Generate session ID
            self.current_session_id = f"session-{uuid.uuid4().hex[:12]}"
        
            # Initialize validation logger
            vlog = get_validation_logger(self.current_session_id)
            vlog.log_stage("INIT", f"Pipeline started for request: {user_request[:100]}...", {
                "mode": mode.value,
                "project_dir": self.project_dir,
                "orchestrator_model": self._orchestrator_model or "auto (router)",
            })
        
            # === Initialize trace logger ===
            trace = PipelineTraceLogger(
                user_request=user_request,
                project_dir=self.project_dir or ".",
                model=self._orchestrator_model or "router",
            )
        
            # Initialize feedback loop
            self.feedback_loop = create_feedback_loop(
                session_id=self.current_session_id,
                user_request=user_request,
                max_validator_retries=self.MAX_VALIDATION_RETRIES,
                max_orchestrator_revisions=self.MAX_FEEDBACK_ITERATIONS,
            )
        
            # Clear state
            self._pending_changes = []
            self._pending_user_request = user_request
            self._current_generated_code = ""  # Track generated code for feedback
            if not _preserve_vfs:
                self.vfs.discard_all()
                self.vfs.reset_version_history()
        
            # Reset feedback loader for new session
            # Reset feedback loader for new session
            reset_feedback_loader()
        
            # Working history - accumulates feedback across iterations
            working_history = history.copy()
        
            try:
                # If ASK mode, just run orchestrator once and return
                if mode == PipelineMode.ASK:
                    self._update_status(PipelineStatus.ANALYZING, "Analyzing request...")
                    orchestrator_result = await self._run_orchestrator(
                        user_request=user_request,
                        history=working_history,
                        orchestrator_model=self._orchestrator_model,
                    )
                    result.analysis = orchestrator_result.analysis
                    result.instruction = orchestrator_result.instruction
                    result.success = True
                    result.status = PipelineStatus.COMPLETED
                    result.duration_ms = (time.time() - start_time) * 1000
                    trace.complete(success=True, status="completed_ask_mode", duration_ms=result.duration_ms)
                    return result
            
                # ================================================================
                # MAIN LOOP - runs until success or max iterations
                # ================================================================
            
                iteration = 0
                while iteration < self.MAX_FEEDBACK_ITERATIONS:
                    iteration += 1
                    self._notify_stage("ITERATION", f"Итерация {iteration}/{self.MAX_FEEDBACK_ITERATIONS}", {
                        "iteration": iteration,
                    })
                
                    # NOTE: VFS is NOT cleared between iterations!
                    # Both Orchestrator and Code Generator see the same staged files.
                    # This allows Code Generator to fix the exact code that Orchestrator analyzed.
                    # VFS is only cleared at session start (line 765: vfs.discard_all())
                    self._pending_deletions = []
                    self._current_generated_code = ""  # Clear previous generated code
                    # ==============================================================
                    # STEP 1: ORCHESTRATOR
                    # ==============================================================
                    self._update_status(PipelineStatus.ANALYZING, f"Analyzing request (iteration {iteration})...")
                    self._notify_stage("ORCHESTRATOR", "Анализ запроса...", {"iteration": iteration})
                
                    try:
                        orchestrator_result = await self._run_orchestrator(
                            user_request=user_request,
                            history=working_history,
                            orchestrator_model=self._orchestrator_model,
                        )
                        vlog.log_orchestrator(user_request, self._orchestrator_model or "auto", orchestrator_result)
                    
                        # === Trace: log tool calls ===
                        for tc in orchestrator_result.tool_calls:
                            target = tc.arguments.get("file_path") or tc.arguments.get("query") or tc.arguments.get("chunk_name") or ""
                            trace.add_tool_call(tc.name, str(target)[:200], tc.success)
                    
                    except Exception as e:
                        vlog.log_error("ORCHESTRATOR", e, {"user_request": user_request[:200]})
                        trace.set_error(f"Orchestrator error: {e}")
                        raise
                
                    result.analysis = orchestrator_result.analysis
                    result.instruction = orchestrator_result.instruction
                    self._pending_orchestrator_instruction = orchestrator_result.instruction
                
                    # === CHECK FOR DIRECT_ANSWER (no code generation needed) ===
                    response_type, direct_answer = parse_response_type(orchestrator_result.raw_response)
                
                    # === SAFETY CHECK: If orchestrator has instruction, override DIRECT_ANSWER ===
                
                    if response_type == "DIRECT_ANSWER" and orchestrator_result.instruction and orchestrator_result.instruction.strip():
                        logger.warning(
                            f"parse_response_type returned DIRECT_ANSWER but orchestrator has instruction "
                            f"({len(orchestrator_result.instruction)} chars). Overriding to CODE_INSTRUCTION."
                        )
                        response_type = "CODE_INSTRUCTION"
                        direct_answer = None
                
                    if response_type == "DIRECT_ANSWER":
                        if response_type == "DIRECT_ANSWER":
                            if iteration > 1:
                                logger.warning(
                                    f"Iteration {iteration}: Orchestrator returned DIRECT_ANSWER after code generation started. "
                                    f"This is likely an error. Requesting proper instruction."
                                )
                                # Формируем feedback для повторного запроса
                                error_feedback = (
                                    "[ERROR] Your response did not contain a proper instruction.\n\n"
                                    "We are in the middle of a code generation cycle (iteration > 1).\n"
                                    "You MUST provide a `## Instruction for Code Generator` section.\n\n"
                                    "If you believe no code changes are needed, explicitly state:\n"
                                    "**RESPONSE_TYPE:** DIRECT_ANSWER\n"
                                    "## Answer\n"
                                    "[Your explanation why no code is needed]\n\n"
                                    "Otherwise, provide the instruction for fixing the previous issues."
                                )
                            
                                working_history.append({
                                    "role": "user",
                                    "content": error_feedback,
                                })
                            
                                # Записываем в trace
                                trace.set_error(f"Iteration {iteration}: Empty instruction (DIRECT_ANSWER fallback)")
                            
                                # Продолжаем цикл — следующая итерация
                                continue
                        
                            # Первая итерация — действительно direct_answer
                            logger.info("Orchestrator provided DIRECT_ANSWER — skipping code generation")
                            self._notify_stage("DIRECT_ANSWER", "Оркестратор отвечает напрямую (без генерации кода)", {
                                "answer_preview": direct_answer[:200] if direct_answer else "",
                            })

                            # === Agent-mode DIRECT_ANSWER confirmation ===
                            _needs_confirmation = (
                                mode == PipelineMode.AGENT
                                and iteration == 1
                                and not (orchestrator_result.instruction or "").strip()
                                and self._on_user_decision is not None
                                and _direct_answer_retry_depth < 2
                            )
                            if _needs_confirmation:
                                _da_reply = await self._on_user_decision(
                                    "direct_answer_confirmation",
                                    {
                                        "analysis": direct_answer or orchestrator_result.analysis,
                                        "raw_response": orchestrator_result.raw_response,
                                        "mode": "agent",
                                    },
                                )
                                _normalized_reply = (_da_reply or "").strip()
                                if _normalized_reply and _normalized_reply.lower() not in ("accept", "proceed"):
                                    import xml.sax.saxutils as _sax
                                    _escaped_user = _sax.escape(_normalized_reply)
                                    _system_injection = (
                                        "<system_direct_answer_retry>\n"
                                        "This injection applies ONLY because the Orchestrator "
                                        "previously chose DIRECT_ANSWER without a code instruction. "
                                        "The following user message is a NEW request. The normal "
                                        "pipeline restarts from its first iteration. The previous "
                                        "direct answer is not final. The Orchestrator system prompt "
                                        "must not be modified.\n"
                                        "</system_direct_answer_retry>"
                                    )
                                    _user_block = (
                                        f'<user_message author="user">{_escaped_user}</user_message>'
                                    )
                                    working_history.append(
                                        {"role": "system", "content": _system_injection}
                                    )
                                    working_history.append(
                                        {"role": "user", "content": _user_block}
                                    )
                                    return await self.process_request(
                                        user_request=user_request,
                                        history=working_history,
                                        mode=mode,
                                        on_thinking=on_thinking,
                                        on_tool_call=on_tool_call,
                                        on_validation=on_validation,
                                        on_status=on_status,
                                        on_stage=on_stage,
                                        on_user_decision=on_user_decision,
                                        on_token=on_token,
                                        prefilter_advice=prefilter_advice,
                                        _preserve_vfs=True,
                                        _direct_answer_retry_depth=_direct_answer_retry_depth + 1,
                                    )

                            # Return successful result with direct answer
                            result.success = True
                            result.status = PipelineStatus.COMPLETED
                            result.analysis = direct_answer or orchestrator_result.analysis
                            result.instruction = ""  # No instruction for code generator
                            result.duration_ms = (time.time() - start_time) * 1000
                        
                            trace.complete(success=True, status="direct_answer", duration_ms=result.duration_ms)
                            vlog.log_complete(True, result.duration_ms)
                            return result
            
                        # === EXTRACT DELETIONS FROM INSTRUCTION ===
                        if orchestrator_result.instruction:
                            clean_instruction, new_deletions = extract_deletions_from_instruction(
                                orchestrator_result.instruction
                            )
                            if new_deletions:
                                self._pending_deletions.extend(new_deletions)
                                logger.info(f"Extracted {len(new_deletions)} pending deletions")

                                # === APPLY DELETIONS EARLY (in VFS, before Code Generator) ===
                                # Comment out targets NOW so the Code Generator sees already-commented code.
                                early_deletion_results = await self._apply_pending_deletions()

                                # Build per-target trace details WITH iteration number (additive trace info)
                                deletion_trace = [
                                    {
                                        "target": r.get("target"),
                                        "type": r.get("type"),
                                        "file": r.get("file"),
                                        "parent_class": r.get("parent_class"),
                                        "reason": r.get("reason"),
                                        "success": r.get("success"),
                                        "error": r.get("error"),
                                        "iteration": iteration,
                                    }
                                    for r in early_deletion_results
                                ]

                                # Record into the orchestrator trace object (separate, additive entry)
                                try:
                                    if hasattr(trace, "add_event"):
                                        trace.add_event(
                                            "deletions",
                                            {"iteration": iteration, "deletions": deletion_trace},
                                        )
                                    elif hasattr(trace, "metadata") and isinstance(getattr(trace, "metadata"), dict):
                                        trace.metadata.setdefault("deletions", []).extend(deletion_trace)
                                except Exception as _trace_err:
                                    logger.debug(f"Could not record deletions to trace: {_trace_err}")

                                # Notify frontend: KEEP existing 'deletions' key, ADD iteration + detailed list
                                self._notify_stage(
                                    "DELETIONS",
                                    f"Закомментировано {len(new_deletions)} целей в VFS (итерация {iteration})",
                                    {
                                        "deletions": [
                                            {"target": d.target_name, "file": d.file_path}
                                            for d in new_deletions
                                        ],
                                        "iteration": iteration,
                                        "applied_early": True,
                                        "results": deletion_trace,
                                    },
                                )
                            # Use clean instruction (without DELETE blocks) for code generator
                            result.instruction = clean_instruction
                            self._pending_orchestrator_instruction = clean_instruction                
                
                    # === Trace: log instruction ===
                    trace.set_instruction(orchestrator_result.instruction or "[No instruction]")
                
                    # Report only the LAST thinking block, non-blocking
                    last_thinking = None
                    for tc in orchestrator_result.tool_calls:
                        if tc.thinking:
                            last_thinking = tc.thinking
                    if last_thinking and self._on_thinking:
                        threading.Thread(
                            target=self._on_thinking,
                            args=(last_thinking,),
                            daemon=True,
                            name="thinking-display",
                        ).start()                
                
                    if orchestrator_result.instruction:
                        self._notify_stage("INSTRUCTION", "Инструкция для Code Generator", {
                            "instruction": orchestrator_result.instruction[:500],
                        })
                
                    # Check if instruction is empty
                    if not orchestrator_result.instruction.strip():
                        result.errors.append("Orchestrator did not generate an instruction")
                        result.status = PipelineStatus.FAILED
                        result.duration_ms = (time.time() - start_time) * 1000
                        trace.set_error("Orchestrator did not generate an instruction")
                        return result
                
                    # ==============================================================
                    # STEP 2: CODE GENERATOR
                    # ==============================================================
                    self._update_status(PipelineStatus.GENERATING, "Generating code...")
                    self._notify_stage("CODE_GEN", "Генерация кода...", None)
                
                    try:
                        code_blocks, raw_response = await self._run_code_generator(
                            instruction=orchestrator_result.instruction,
                            target_file=orchestrator_result.target_file,
                            target_files=orchestrator_result.target_files,
                        )
                        vlog.log_code_generation(orchestrator_result.instruction, code_blocks)
                    
                        # === Trace: log generated code ===
                        for block in code_blocks:
                            trace.add_generated_code(block.file_path, block.mode, block.code)
                    
                        # Store generated code for feedback context
                        self._current_generated_code = self._format_generated_code_for_context(code_blocks)
                        
                    except Exception as e:
                        vlog.log_error("CODE_GENERATOR", e)
                        trace.set_error(f"Code Generator error: {e}")
                        raise
                
                    if not code_blocks:
                        # Code Generator не сгенерировал код
                        # Проверяем, требовала ли инструкция генерацию кода
                        instruction_needs_code = self._instruction_requires_code(
                            self._pending_orchestrator_instruction
                        )
                        staged_files = self.vfs.get_staged_files()

                        if instruction_needs_code:
                            # Инструкция требовала код, но Генератор его не дал — отправляем feedback Оркестратору
                            logger.warning(
                                f"Iteration {iteration}: Instruction required code generation but "
                                f"Generator returned no blocks. Sending feedback to Orchestrator."
                            )
                            self._notify_stage(
                                "CODE_GEN",
                                "⚠️ Генератор не вернул код, хотя инструкция этого требовала",
                                {"instruction_preview": self._pending_orchestrator_instruction[:200]},
                            )
                            working_history.append({
                                "role": "user",
                                "content": (
                                    "[ERROR] Code Generator returned no code blocks.\n\n"
                                    "Your instruction contained code generation markers "
                                    "(**SCOPE:**, ### FILE:, #### ACTION:) but the Generator "
                                    "did not produce any parseable code.\n\n"
                                    "Please verify your instruction format and reissue it. "
                                    "Ensure the instruction is clear and complete."
                                ),
                            })
                            trace.set_error(
                                f"Iteration {iteration}: Generator returned no code despite instruction requiring it"
                            )
                            self.feedback_loop.record_orchestrator_revision(
                                reason="Generator returned no code despite instruction requiring it",
                                previous_instruction=self._pending_orchestrator_instruction or "",
                                new_instruction="[pending - next iteration]",
                            )
                            continue

                        elif staged_files:
                            # Инструкция не требует кода, но в VFS есть файлы от предыдущих итераций
                            logger.info(
                                f"Code Generator did not produce new code, but VFS has {len(staged_files)} staged files. "
                                f"Continuing with validation."
                            )
                            self._notify_stage("CODE_GEN",
                                f"⚠️ Генератор не создал новый код, но в VFS есть {len(staged_files)} файл(ов) — продолжаем валидацию",
                                {"staged_files": staged_files}
                            )
                            # code_blocks остаётся пустым, но мы продолжаем
                            result.code_blocks = []
                        else:
                            # Инструкция не требует кода, VFS пуст — нормальный DIRECT_ANSWER без изменений
                            logger.info("Code Generator did not produce code and VFS is empty. No changes to validate.")
                            self._notify_stage("CODE_GEN",
                                "ℹ️ Генератор не создал код (возможно, изменения не требуются)",
                                None
                            )

                            # Возвращаем успешный результат без изменений
                            result.success = True
                            result.status = PipelineStatus.COMPLETED
                            result.code_blocks = []
                            result.pending_changes = []
                            result.duration_ms = (time.time() - start_time) * 1000

                            self._notify_stage("COMPLETE", "✅ Завершено без изменений кода", {
                                "files": [],
                                "iterations": iteration,
                                "duration_ms": result.duration_ms,
                                "no_code_generated": True,
                            })

                            trace.complete(success=True, status="completed_no_code", duration_ms=result.duration_ms)
                            vlog.log_complete(True, result.duration_ms)
                            return result
                    else:
                        result.code_blocks = code_blocks

                        self._notify_stage("CODE_GEN", f"Сгенерировано {len(code_blocks)} блок(ов) кода", {
                            "files": [b.file_path for b in code_blocks],
                        })
                
                    # ==============================================================
                    # STEP 3: APPLY TO VFS (WITH STAGING CORRECTION LOOP)
                    # ==============================================================
                    staging_attempt = 0
                    MAX_STAGING_ATTEMPTS = 3
                    apply_errors_data = []
                
                    while staging_attempt < MAX_STAGING_ATTEMPTS:
                        apply_errors_data = await self._stage_code_blocks(code_blocks)
                    
                        if not apply_errors_data:
                            # Success!
                            break
                    
                        staging_attempt += 1
                    
                        # Log staging errors to trace immediately (for every attempt)
                        for err_item in apply_errors_data:
                            trace.add_staging_error(
                                file_path=err_item.get("file_path", ""),
                                mode=err_item.get("mode", ""),
                                error=err_item.get("error", ""),
                                error_type=str(err_item.get("error_type")) if err_item.get("error_type") else None,
                                target_class=err_item.get("target_class"),
                                target_method=err_item.get("target_method"),
                                target_function=err_item.get("target_function"),
                                code_preview=err_item.get("code_preview"),
                            )
                        
                            # Dump full report to separate file
                            trace.dump_staging_error_report(err_item)
                    
                        # 1. Log and notify
                        self._notify_stage("STAGING", f"❌ Ошибки стейджинга (попытка {staging_attempt}/{MAX_STAGING_ATTEMPTS})", {
                            "errors": apply_errors_data,  # Pass full error objects with targets/code
                            "error_count": len(apply_errors_data),
                        })
                    
                        # If we reached max attempts, stop trying and let main loop handle it
                        if staging_attempt >= MAX_STAGING_ATTEMPTS:
                            break
                        
                        # 2. Add to FeedbackHandler
                        self._add_staging_errors_to_feedback(apply_errors_data)
                                            
                        # 3. Get formatted feedback
                        feedback_dump = self.feedback_loop.get_feedback_for_orchestrator()
                        staging_text = feedback_dump.get("staging_errors", "")
                        self.feedback_loop.feedback_handler.clear_feedback()
                    
                        # 4. Update history and request fix
                        working_history.append({
                            "role": "user",
                            "content": f"[STAGING ERRORS - REVISE TARGETS]\n{staging_text}\n\nPlease revise your instruction to fix these targeting errors. Do not change logic, just fix the targets."
                        })
                    
                        self._notify_stage("ORCHESTRATOR", "Оркестратор исправляет ошибки стейджинга...", None)
                    
                        try:
                            # Run Orchestrator for fix
                            orchestrator_result = await self._run_orchestrator(
                                user_request=user_request,
                                history=working_history,
                                orchestrator_model=self._orchestrator_model,
                            )
                        
                            # Update pending instruction
                            self._pending_orchestrator_instruction = orchestrator_result.instruction
                        
                            # Add response to history
                            working_history.append({
                                "role": "assistant",
                                "content": orchestrator_result.raw_response
                            })
                        
                            if not orchestrator_result.instruction.strip():
                                logger.warning("Orchestrator returned empty instruction during staging fix")
                                break
                            
                            # 5. Generate new code
                            self._notify_stage("CODE_GEN", "Генерация исправленного кода...", None)
                            code_blocks, raw_response = await self._run_code_generator(
                                instruction=orchestrator_result.instruction,
                                target_file=orchestrator_result.target_file,
                                target_files=orchestrator_result.target_files,
                            )
                        
                            # Continue loop to stage new blocks
                        
                        except Exception as e:
                            logger.error(f"Error in staging correction loop: {e}")
                            break

                    if apply_errors_data:
                        # 1. Логируем в консоль/уведомления
                        error_msgs = [f"{e['file_path']}: {e['error']}" for e in apply_errors_data]
                        result.errors.extend(error_msgs)
                    
                        self._notify_stage("STAGING", f"❌ Не удалось исправить ошибки стейджинга: {len(apply_errors_data)}", {
                            "errors": apply_errors_data,  # Pass full error objects with targets/code
                        })
                    
                        # 2. Добавляем в FeedbackHandler (для следующей большой итерации)
                        self._add_staging_errors_to_feedback(apply_errors_data)
                                                
                        # Dump full report to separate file
                        trace.dump_staging_error_report(err_item)
                    
                        # 3. Логируем в трейс
                        for err_item in apply_errors_data:
                            trace.add_staging_error(
                                file_path=err_item.get("file_path", ""),
                                mode=err_item.get("mode", ""),
                                error=err_item.get("error", ""),
                                error_type=str(err_item.get("error_type")) if err_item.get("error_type") else None,
                                target_class=err_item.get("target_class"),
                                target_method=err_item.get("target_method"),
                                target_function=err_item.get("target_function"),
                                code_preview=err_item.get("code_preview"),
                            )
                    
                        # 4. Формируем сообщение для истории
                        feedback_dump = self.feedback_loop.get_feedback_for_orchestrator()
                        staging_text = feedback_dump.get("staging_errors", "")
                    
                        working_history.append({
                            "role": "user",
                            "content": f"[CRITICAL ERRORS - STAGING FAILED]\n\n{staging_text}\n\nPlease revise your instruction.",
                        })
                    
                        # 5. Записываем ревизию и идем на следующий круг (основной цикл)
                        self.feedback_loop.record_orchestrator_revision(
                            reason=f"Staging failed after {staging_attempt} attempts: {len(apply_errors_data)} errors",
                            previous_instruction=self._pending_orchestrator_instruction or "",
                            new_instruction="[pending - next iteration]",
                        )
                    
                        # Очищаем перед следующим циклом
                        self.feedback_loop.feedback_handler.clear_feedback()
                    
                        continue
                
                    # ==============================================================
                    # STEP 3.5: PRE-INSTALL REQUIREMENTS.TXT DEPENDENCIES
                    # ==============================================================
                    try:
                        req_install_result = self.dependency_manager.install_from_requirements()
                        if req_install_result.successful > 0:
                            self._notify_stage(
                                "DEPENDENCY",
                                f"✅ Установлено {req_install_result.successful} пакетов из requirements.txt",
                                {
                                    "source": "requirements.txt",
                                    "installed": req_install_result.successful,
                                    "failed": req_install_result.failed,
                                    "skipped": req_install_result.skipped,
                                }
                            )
                            logger.info(f"Pre-installed {req_install_result.successful} packages from requirements.txt")
                        elif req_install_result.failed > 0:
                            self._notify_stage(
                                "DEPENDENCY",
                                f"⚠️ Не удалось установить {req_install_result.failed} пакетов из requirements.txt",
                                {"failed": req_install_result.failed}
                            )
                    except Exception as e:
                        logger.warning(f"Failed to pre-install from requirements.txt: {e}")
                
                    # ==============================================================
                    # STEP 4: TECHNICAL VALIDATION (without tests/runtime)
                    # ==============================================================
                    self._update_status(PipelineStatus.VALIDATING, "Validating code...")
                    self._notify_stage("VALIDATION", "Техническая проверка кода...", {
                        "levels": ["syntax", "imports", "integration"]
                    })
                
                    try:
                        validation_result = await self._run_validation(include_tests=False)
                        vlog.log_validation("TECHNICAL", validation_result)
                    
                        # === Trace: log technical validation ===
                        trace.set_tech_validation(
                            success=validation_result.success,
                            errors=validation_result.error_count,
                            summary="; ".join(str(i) for i in validation_result.issues[:3]),
                        )
                    
                        if validation_result.auto_format_stats:
                            stats_data = validation_result.auto_format_stats
                            counts = stats_data.get("stats", {})
                            tools = stats_data.get("tools", {})
                            fixed_list = stats_data.get("fixed_files", [])
                            failed_list = stats_data.get("failed_files", [])
                        
                            # Determine message
                            missing_tools = [t for t, avail in tools.items() if not avail]
                        
                            if counts.get("fixed", 0) > 0:
                                msg = f"Auto-formatted {counts['fixed']} file(s)"
                                success_flag = True
                            elif counts.get("failed", 0) > 0:
                                msg = f"Failed to fix {counts['failed']} file(s)"
                                if missing_tools:
                                    msg += f" (Missing tools: {', '.join(missing_tools)})"
                                else:
                                    msg += " (Tools ran but failed)"
                                success_flag = False
                            elif counts.get("with_errors", 0) == 0:
                                msg = "No syntax errors found (Validation OK)"
                                success_flag = True
                            else:
                                msg = "Auto-formatting skipped"
                                success_flag = False
                            
                            trace.set_auto_format_status(
                                ran=True,
                                success=success_flag,
                                message=msg,
                                fixes=[f"{f['file']}: {f['fixes']}" for f in fixed_list],
                                tools=tools
                            )
                    
                    except Exception as e:
                        vlog.log_error("VALIDATION", e)
                        trace.set_error(f"Validation error: {e}")
                        raise
                
                    result.validation_result = validation_result.to_dict()
                
                    if self._on_validation:
                        self._on_validation(validation_result.to_dict())
                
                    self._notify_stage("VALIDATION", "Результаты технической валидации", {
                        "success": validation_result.success,
                        "error_count": validation_result.error_count,
                        "warning_count": validation_result.warning_count,
                    })
                
                    # ============================================================
                    # STEP 4.1: Auto-install missing dependencies (after ANY error)
                    # ============================================================
                    if validation_result.error_count > 0:
                        self._notify_stage(
                            "DEPENDENCY", 
                            "Сканирование проекта на недостающие зависимости...", 
                            None
                        )
                    
                        try:
                            # Scan ALL project files and install missing dependencies
                            install_result = self.dependency_manager.scan_and_install_all_dependencies()
                        
                            if install_result and install_result.successful > 0:
                                self._notify_stage(
                                    "DEPENDENCY", 
                                    f"✅ Установлено {install_result.successful} пакетов", 
                                    {"installed": install_result.successful, "failed": install_result.failed}
                                )
                                # Re-validate after installation
                                validation_result = await self._run_validation(include_tests=False)
                                if self._on_validation:
                                    self._on_validation(validation_result.to_dict())
                                result.validation_result = validation_result.to_dict()
                            
                                # Update notification with new results
                                self._notify_stage("VALIDATION", "Результаты после установки зависимостей", {
                                    "success": validation_result.success,
                                    "error_count": validation_result.error_count,
                                    "warning_count": validation_result.warning_count,
                                })
                            elif install_result and install_result.failed > 0:
                                self._notify_stage(
                                    "DEPENDENCY", 
                                    f"⚠️ Не удалось установить {install_result.failed} пакетов", 
                                    {"failed": install_result.failed}
                                )
                        except Exception as e:
                            logger.error(f"Dependency scan failed: {e}")
                
                    # ==============================================================
                    # STEP 4.5: CHECK FOR BLOCKING ERRORS
                    # ==============================================================
                    if validation_result.error_count > 0:
                        blocking_errors = [
                            issue for issue in validation_result.issues
                            if issue.severity == IssueSeverity.ERROR
                            and issue.level in (
                                ValidationLevel.SYNTAX, 
                                ValidationLevel.IMPORTS,
                                ValidationLevel.INTEGRATION,
                            )
                        ]
                    
                        if blocking_errors:
                            self._notify_stage(
                                "VALIDATION", 
                                f"❌ {len(blocking_errors)} критических ошибок обнаружено", 
                                {
                                    "blocking": True,
                                    "error_count": len(blocking_errors),
                                    "errors": [
                                        {
                                            "file": e.file_path, 
                                            "line": e.line, 
                                            "message": e.message, 
                                            "level": e.level.value if hasattr(e.level, 'value') else str(e.level)
                                        } 
                                        for e in blocking_errors[:10]
                                    ],
                                }
                            )
                        
                            # Include generated code in feedback

                            # === NEW: Route Java syntax errors through dedicated feedback channel ===
                            java_syntax_issues = [
                            issue for issue in blocking_errors
                            if getattr(issue, 'code', None) == "java_syntax_error"
                            and getattr(issue, 'language', None) == "java"
                            ]

                            if java_syntax_issues:
                                # Group by file_path
                                from collections import defaultdict
                                issues_by_file = defaultdict(list)
                                for issue in java_syntax_issues:
                                    issues_by_file[issue.file_path].append(issue)

                                    # Route each file's errors through dedicated channel
                                    for file_path, file_issues in issues_by_file.items():
                                        self.feedback_loop.add_java_syntax_error(
                                        file_path=file_path,
                                        errors=[i.message for i in file_issues],
                                        error_lines=[i.line for i in file_issues],
                                        )

                                        logger.info(f"[PIPELINE] Routing {len(java_syntax_issues)} Java syntax errors through dedicated feedback channel")

# === Route JS syntax errors through dedicated feedback channel ===
                            js_syntax_issues = [
                                issue for issue in blocking_errors
                                if getattr(issue, 'code', None) == "javascript_syntax_error"
                                and getattr(issue, 'language', None) == "javascript"
                            ]
                            if js_syntax_issues:
                                from collections import defaultdict
                                js_issues_by_file = defaultdict(list)
                                for issue in js_syntax_issues:
                                    js_issues_by_file[issue.file_path].append(issue)
                                for file_path, file_issues in js_issues_by_file.items():
                                    self.feedback_loop.add_js_syntax_error(
                                        file_path=file_path,
                                        errors=[i.message for i in file_issues],
                                        error_lines=[i.line for i in file_issues],
                                    )
                                logger.info(f"[PIPELINE] Routing {len(js_syntax_issues)} JS syntax errors through dedicated feedback channel")

                            # === Route TS syntax errors through dedicated feedback channel ===
                            ts_syntax_issues = [
                                issue for issue in blocking_errors
                                if getattr(issue, 'code', None) == "typescript_syntax_error"
                                and getattr(issue, 'language', None) == "typescript"
                            ]
                            if ts_syntax_issues:
                                from collections import defaultdict
                                ts_issues_by_file = defaultdict(list)
                                for issue in ts_syntax_issues:
                                    ts_issues_by_file[issue.file_path].append(issue)
                                for file_path, file_issues in ts_issues_by_file.items():
                                    self.feedback_loop.add_ts_syntax_error(
                                        file_path=file_path,
                                        errors=[i.message for i in file_issues],
                                        error_lines=[i.line for i in file_issues],
                                    )
                                logger.info(f"[PIPELINE] Routing {len(ts_syntax_issues)} TS syntax errors through dedicated feedback channel")

                            # === Route Go syntax errors through dedicated feedback channel ===
                            go_syntax_issues = [
                                issue for issue in blocking_errors
                                if getattr(issue, 'code', None) == "go_syntax_error"
                                and getattr(issue, 'language', None) == "go"
                            ]
                            if go_syntax_issues:
                                from collections import defaultdict
                                go_issues_by_file = defaultdict(list)
                                for issue in go_syntax_issues:
                                    go_issues_by_file[issue.file_path].append(issue)
                                for file_path, file_issues in go_issues_by_file.items():
                                    self.feedback_loop.add_go_syntax_error(
                                        file_path=file_path,
                                        errors=[i.message for i in file_issues],
                                        error_lines=[i.line for i in file_issues],
                                    )
                                logger.info(f"[PIPELINE] Routing {len(go_syntax_issues)} Go syntax errors through dedicated feedback channel")
                            
                        # === Route TSX syntax errors through dedicated feedback channel ===
                        tsx_syntax_issues = [
                            issue for issue in blocking_errors
                            if getattr(issue, 'code', None) == "tsx_syntax_error"
                            and getattr(issue, 'language', None) == "tsx"
                        ]
                        if tsx_syntax_issues:
                            from collections import defaultdict
                            tsx_issues_by_file = defaultdict(list)
                            for issue in tsx_syntax_issues:
                                tsx_issues_by_file[issue.file_path].append(issue)
                            for file_path, file_issues in tsx_issues_by_file.items():
                                self.feedback_loop.add_ts_syntax_error(
                                    file_path=file_path,
                                    errors=[i.message for i in file_issues],
                                    error_lines=[i.line for i in file_issues],
                                )
                            logger.info(f"[PIPELINE] Routing {len(tsx_syntax_issues)} TSX syntax errors through dedicated feedback channel")                            
                            
                            feedback_msg = self._format_errors_for_orchestrator(blocking_errors, code_blocks)
                        
                            working_history.append({
                                "role": "user",
                                "content": feedback_msg,
                            })
                        
                            # Записываем в feedback loop
                            self.feedback_loop.add_validation_errors(validation_result.to_dict())
                            self.feedback_loop.record_orchestrator_revision(
                                reason=f"Validation failed: {len(blocking_errors)} blocking errors",
                                previous_instruction=self._pending_orchestrator_instruction or "",
                                new_instruction="[pending - next iteration]",
                            )
                        
                            logger.warning(
                                f"Iteration {iteration}: Validation failed with {len(blocking_errors)} errors, "
                                f"returning to Orchestrator"
                            )
                        
                            # Возврат к Оркестратору — следующая итерация цикла
                            continue
                
                    # ==============================================================
                    # STEP 5: AI VALIDATION
                    # ==============================================================
                    self._notify_stage("AI_VALIDATION", "AI Validator проверяет соответствие задаче...", None)
                
                    try:
                        ai_result = await self._run_ai_validation(
                            user_request=user_request,
                            instruction=orchestrator_result.instruction,
                            code_blocks=code_blocks,
                        )
                        vlog.log_ai_validation(ai_result)
                    
                        # === Trace: log AI validation ===
                        trace.set_ai_validation(
                            approved=ai_result.approved,
                            confidence=ai_result.confidence,
                            verdict=ai_result.verdict,
                            issues=ai_result.critical_issues,
                        )
                    
                    except Exception as e:
                        vlog.log_error("AI_VALIDATION", e)
                        trace.set_error(f"AI Validation error: {e}")
                        raise
                
                    result.ai_validation_result = ai_result.to_dict()
                
                    self._notify_stage("AI_VALIDATION",
                        "✅ ОДОБРЕНО" if ai_result.approved else "❌ ОТКЛОНЕНО",
                        {
                            "approved": ai_result.approved,
                            "confidence": ai_result.confidence,
                            "verdict": ai_result.verdict,
                            "critical_issues": ai_result.critical_issues,
                        }
                    )
                
                    # ==============================================================
                    # STEP 5.5: ORCHESTRATOR DECISION (if AI rejected)
                    # ==============================================================
                
                    # === ПРОВЕРКА НА PARSE ERROR ===
                    if ai_result.parse_error:
                        logger.warning(
                            f"AI Validator had parse error: {ai_result.parse_error}. "
                            f"Skipping orchestrator decision, proceeding to tests."
                        )
                        self._notify_stage(
                            "AI_VALIDATION", 
                            "⚠️ Валидатор не смог сформировать ответ — переходим к тестам",
                            {
                                "parse_error": ai_result.parse_error,
                                "raw_response_preview": ai_result.raw_response[:200] if ai_result.raw_response else "",
                            }
                        )
                
                    elif not ai_result.approved:
                        logger.info("AI Validator rejected code, asking Orchestrator for decision")
                        self._notify_stage("FEEDBACK", "Отправка критики AI Validator Оркестратору...", None)
                    
                        # Orchestrator decides: ACCEPT (revise) or OVERRIDE (disagree)
                        try:
                            orchestrator_decision = await self._get_orchestrator_decision_on_ai_feedback(
                                ai_result=ai_result,
                                code_blocks=code_blocks,
                                working_history=working_history,
                            )
                        except Exception as e:
                            logger.error(f"Orchestrator decision error: {e}")
                            orchestrator_decision = OrchestratorFeedbackDecision(
                                decision="OVERRIDE",
                                reasoning=f"Error getting decision: {e}. Proceeding to tests.",
                            )
                    
                        result.orchestrator_decision = orchestrator_decision
                    
                        # === Trace: log orchestrator decision ===
                        trace.set_orchestrator_decision(
                            orchestrator_decision.decision,
                            orchestrator_decision.reasoning,
                        )
                    
                        self._notify_stage("ORCHESTRATOR_DECISION",
                            f"Решение Оркестратора: {orchestrator_decision.decision}",
                            {
                                "decision": orchestrator_decision.decision,
                                "reasoning": orchestrator_decision.reasoning,
                            }
                        )
                    
                        # === ACCEPT: Оркестратор СОГЛАСЕН с валидатором ===
                        if orchestrator_decision.decision == "ACCEPT":
                            logger.info("Orchestrator accepts AI Validator feedback, looping back")
                        
                            # Include generated code in feedback
                            feedback_msg = self._format_ai_validator_feedback(ai_result, code_blocks)
                            working_history.append({
                                "role": "user",
                                "content": feedback_msg,
                            })
                        
                            self.feedback_loop.add_validator_feedback(
                                approved=ai_result.approved,
                                confidence=ai_result.confidence,
                                verdict=ai_result.verdict,
                                critical_issues=ai_result.critical_issues,
                                model_used=ai_result.model_used,
                            )
                        
                            # Continue to next iteration
                            continue
                    
                        # === OVERRIDE: Оркестратор НЕ СОГЛАСЕН с валидатором ===
                        elif orchestrator_decision.decision == "OVERRIDE":
                            logger.info("Orchestrator wants to override AI Validator")
                        
                            if self._on_user_decision:
                                user_choice = await self._on_user_decision(
                                    "orchestrator_override",
                                    {
                                        "ai_result": ai_result.to_dict(),
                                        "orchestrator_reasoning": orchestrator_decision.reasoning,
                                        "code_blocks": [{"file": b.file_path, "mode": b.mode} for b in code_blocks],
                                    }
                                )
                            
                                logger.info(f"User decision on override: {user_choice}")
                            
                                if user_choice == "cancel":
                                    await self.discard_pending_changes()
                                    result.status = PipelineStatus.CANCELLED
                                    result.errors.append("User cancelled request")
                                    result.duration_ms = (time.time() - start_time) * 1000
                                    trace.complete(success=False, status="cancelled_by_user", duration_ms=result.duration_ms)
                                    return result
                            
                                elif user_choice == "force_fix":
                                    # Include generated code in feedback
                                    feedback_msg = self._format_ai_validator_feedback(ai_result, code_blocks)
                                    working_history.append({
                                        "role": "user",
                                        "content": f"[USER OVERRIDE - MUST FIX]\n{feedback_msg}",
                                    })
                                    continue
                            
                                elif user_choice == "proceed":
                                    logger.info("User trusts Orchestrator, proceeding to tests")
                                    self.feedback_loop.validator_overrides_count += 1
                            
                                else:
                                    logger.warning(f"Unknown user choice: {user_choice}, proceeding to tests")
                                    self.feedback_loop.validator_overrides_count += 1
                        
                            else:
                                logger.info("No user decision callback, auto-proceeding to tests")
                                self.feedback_loop.validator_overrides_count += 1
                    
                        else:
                            logger.warning(f"Unknown orchestrator decision: {orchestrator_decision.decision}, proceeding to tests")
                            self.feedback_loop.validator_overrides_count += 1
                   
                        
                    # ==============================================================
                    # STEP 6: TESTS + RUNTIME
                    # ==============================================================
                    self._update_status(PipelineStatus.VALIDATING, "Running tests...")
                    self._notify_stage("TESTS", "Запуск тестов и runtime проверок...", None)
                
                    try:
                        validation_with_tests = await self._run_validation(include_tests=True)
                        vlog.log_validation("WITH_TESTS", validation_with_tests)
                    
                        # === NEW: Trace runtime results ===
                        runtime_skipped = getattr(validation_with_tests, 'runtime_files_skipped', 0)
                        # Calculate skipped if not available
                        if runtime_skipped == 0 and validation_with_tests.runtime_test_summary:
                            results_list = validation_with_tests.runtime_test_summary.get("results", [])
                            runtime_skipped = sum(1 for r in results_list if r.get("status") == "skipped")
                    
                        trace.set_runtime_results(
                            files_checked=validation_with_tests.runtime_files_checked,
                            files_passed=validation_with_tests.runtime_files_passed,
                            files_failed=validation_with_tests.runtime_files_failed,
                            files_skipped=runtime_skipped,
                            summary=validation_with_tests.runtime_test_summary,  # Передаём dict, не str!
                        )
                    
                    
                    except Exception as e:
                        vlog.log_error("TESTS", e)
                        trace.set_error(f"Tests error: {e}")
                        raise
                
                    result.validation_result = validation_with_tests.to_dict()
                
                    if self._on_validation:
                        self._on_validation(validation_with_tests.to_dict())
                
                    # === NEW: Notify RUNTIME results separately ===
                    runtime_skipped = getattr(validation_with_tests, 'runtime_files_skipped', 0)
                    if runtime_skipped == 0 and validation_with_tests.runtime_test_summary:
                        results_list = validation_with_tests.runtime_test_summary.get("results", [])
                        runtime_skipped = sum(1 for r in results_list if r.get("status") == "skipped")
                
                    # Build failures list for display
                    runtime_failures = []
                    if validation_with_tests.runtime_test_summary:
                        for r in validation_with_tests.runtime_test_summary.get("results", []):
                            if r.get("status") in ("failed", "error", "timeout"):
                                runtime_failures.append({
                                    "file_path": r.get("file_path", "?"),
                                    "message": r.get("message", "")[:100],
                                    "status": r.get("status"),
                                })
                
                    self._notify_stage("RUNTIME", "Результаты runtime тестирования", {
                        "files_checked": validation_with_tests.runtime_files_checked,
                        "files_passed": validation_with_tests.runtime_files_passed,
                        "files_failed": validation_with_tests.runtime_files_failed,
                        "files_skipped": runtime_skipped,
                        "success": validation_with_tests.runtime_files_failed == 0,
                        "failures": runtime_failures[:5],
                        "skipped_reasons": _count_skipped_reasons(validation_with_tests.runtime_test_summary),
                    })
                
                    # ==============================================================
                    # STEP 6.5: CHECK TEST AND RUNTIME RESULTS
                    # ==============================================================
                    test_errors = [
                        i for i in validation_with_tests.issues 
                        if i.level == ValidationLevel.TESTS and i.severity == IssueSeverity.ERROR
                    ]
                    runtime_errors = [
                        i for i in validation_with_tests.issues 
                        if i.level == ValidationLevel.RUNTIME and i.severity == IssueSeverity.ERROR
                    ]
                
                    all_blocking_errors = test_errors + runtime_errors
                
                    # === Trace: log test results ===
                    trace.set_tests(
                        passed=len(all_blocking_errors) == 0,
                        output=f"Tests run: {validation_with_tests.tests_run}, passed: {validation_with_tests.tests_passed}, failed: {validation_with_tests.tests_failed}. Runtime: {validation_with_tests.runtime_files_passed}/{validation_with_tests.runtime_files_checked} passed",
                        failed=[i.message for i in all_blocking_errors],
                    )
                
                    tests_expected_but_not_run = (
                        validation_with_tests.tests_run == 0 
                        and len(getattr(validation_with_tests, 'test_files_found', [])) > 0
                    )
                
                    if all_blocking_errors or tests_expected_but_not_run:
                        error_details = []
                    
                        if test_errors:
                            error_details.append(f"{len(test_errors)} test failures")
                        if runtime_errors:
                            error_details.append(f"{len(runtime_errors)} runtime errors")
                        if tests_expected_but_not_run:
                            error_details.append("tests found but not executed")
                    
                        self._notify_stage(
                            "TESTS", 
                            f"❌ Ошибки: {', '.join(error_details)}", 
                            {
                                "success": False,
                                "test_failures": len(test_errors),
                                "runtime_errors": len(runtime_errors),
                                "tests_run": validation_with_tests.tests_run,
                                "tests_passed": validation_with_tests.tests_passed,
                                "tests_failed": validation_with_tests.tests_failed,
                                "test_files_found": len(getattr(validation_with_tests, 'test_files_found', [])),
                                "runtime_files_checked": validation_with_tests.runtime_files_checked,
                                "runtime_files_passed": validation_with_tests.runtime_files_passed,
                                "runtime_files_failed": validation_with_tests.runtime_files_failed,
                                "runtime_failures": runtime_failures[:5],
                            }
                        )
                    
                        # Include generated code in test feedback
                        feedback_msg = self._format_test_errors_for_orchestrator(
                            test_errors=test_errors,
                            runtime_errors=runtime_errors,
                            validation_result=validation_with_tests,
                            code_blocks=code_blocks,
                        )
                    
                        working_history.append({
                            "role": "user",
                            "content": feedback_msg,
                        })
                    
                        self.feedback_loop.add_test_failures({
                            "test_errors": [e.to_dict() for e in test_errors],
                            "runtime_errors": [e.to_dict() for e in runtime_errors],
                            "tests_run": validation_with_tests.tests_run,
                            "tests_passed": validation_with_tests.tests_passed,
                            "tests_failed": validation_with_tests.tests_failed,
                            "runtime_checked": validation_with_tests.runtime_files_checked,
                            "runtime_passed": validation_with_tests.runtime_files_passed,
                            "runtime_failed": validation_with_tests.runtime_files_failed,
                        })
                    
                        self.feedback_loop.record_orchestrator_revision(
                            reason=f"Tests/Runtime failed: {len(test_errors)} test errors, {len(runtime_errors)} runtime errors",
                            previous_instruction=self._pending_orchestrator_instruction,
                            new_instruction="[pending - next iteration]",
                        )
                    
                        logger.warning(
                            f"Iteration {iteration}: Tests/Runtime failed, returning to Orchestrator. "
                            f"Test errors: {len(test_errors)}, Runtime errors: {len(runtime_errors)}"
                        )
                    
                        continue
                
                    # === SUCCESS — тесты прошли ===
                    self._notify_stage(
                        "TESTS", 
                        f"✅ Тесты пройдены", 
                        {
                            "success": True,
                            "tests_run": validation_with_tests.tests_run,
                            "tests_passed": validation_with_tests.tests_passed,
                            "tests_failed": validation_with_tests.tests_failed,
                            "test_files_found": len(getattr(validation_with_tests, 'test_files_found', [])),
                            "runtime_files_checked": validation_with_tests.runtime_files_checked,
                            "runtime_files_passed": validation_with_tests.runtime_files_passed,
                            "runtime_files_failed": validation_with_tests.runtime_files_failed,
                            "runtime_files_skipped": runtime_skipped,
                        }
                    )
                
                    logger.info(
                        f"Iteration {iteration}: All tests passed "
                        f"(pytest: {validation_with_tests.tests_passed}/{validation_with_tests.tests_run}, "
                        f"runtime: {validation_with_tests.runtime_files_passed}/{validation_with_tests.runtime_files_checked})"
                    )
                
                    # ==============================================================
                    # STEP 7: SUCCESS - PREPARE FOR USER CONFIRMATION
                    # ==============================================================
                    self._update_status(PipelineStatus.AWAITING_CONFIRMATION, "Ready for your review")
                
                    self._pending_changes = await self._build_pending_changes(
                        code_blocks=result.code_blocks,
                        validation_passed=validation_with_tests.success,
                        ai_validation_passed=ai_result.approved if ai_result else True,
                    )
                
                    result.pending_changes = self._pending_changes
                    result.diffs = self.vfs.get_all_diffs()
                
                # === DELETIONS ALREADY APPLIED EARLY (in VFS, before Code Generator) ===
                # Deletions/commenting are now performed right after extraction, so nothing
                # to do here. We only surface results that were already staged into the VFS.
                    if "__deletions__" not in result.diffs:
                        result.diffs["__deletions__"] = []
                              
                                        
                    result.success = True
                    result.feedback_iterations = iteration
                
                    # Build runtime summary for COMPLETE stage
                    runtime_summary_for_complete = {
                        "checked": validation_with_tests.runtime_files_checked,
                        "passed": validation_with_tests.runtime_files_passed,
                        "failed": validation_with_tests.runtime_files_failed,
                        "skipped": runtime_skipped,
                    }
                
                    tests_summary_for_complete = {
                        "run": validation_with_tests.tests_run,
                        "passed": validation_with_tests.tests_passed,
                        "failed": validation_with_tests.tests_failed,
                    }
                
                    self._notify_stage("COMPLETE", f"✅ Готово! {len(self._pending_changes)} файл(ов) к изменению", {
                        "files": [c.file_path for c in self._pending_changes],
                        "iterations": iteration,
                        "duration_ms": (time.time() - start_time) * 1000,
                        "runtime_summary": runtime_summary_for_complete,
                        "tests_summary": tests_summary_for_complete,
                    })
                
                    result.duration_ms = (time.time() - start_time) * 1000
                    vlog.log_complete(result.success, result.duration_ms)
                
                    trace.complete(success=True, status="completed", duration_ms=result.duration_ms)
                
                    return result
            
                # ==============================================================
                # MAX ITERATIONS REACHED (outside while loop)
                # ==============================================================
                result.status = PipelineStatus.FAILED
                result.errors.append(f"Max iterations ({self.MAX_FEEDBACK_ITERATIONS}) reached without success")
                result.duration_ms = (time.time() - start_time) * 1000
                vlog.log_complete(False, result.duration_ms)
            
                # === LIMIT-RECOVERY HOOK (max iterations reached) ===
                # Deterministic: never raises, never calls an LLM.
                if "get_emergency_manager" not in locals():
                    try:
                        from app.services.emergency_recovery import get_emergency_manager
                        _limit_resolution = await get_emergency_manager().handle_limit_reached(
                            limit_type="iterations",
                            current_value=self.MAX_FEEDBACK_ITERATIONS,
                            max_value=self.MAX_FEEDBACK_ITERATIONS,
                            agent_role="pipeline",
                            messages=working_history,
                            vfs=self.vfs,
                            history=history,
                            thread_id=self.thread_id,
                            history_manager=self.history_manager,
                            project_dir=self.project_dir,
                        )
                        if _limit_resolution is not None and getattr(_limit_resolution, "action", "") == "extra_quota":
                            _extra_iter = getattr(_limit_resolution, "extra_iterations", 0) or 5
                            self.MAX_FEEDBACK_ITERATIONS += _extra_iter
                            if self.feedback_loop is not None:
                                try:
                                    self.feedback_loop.max_orchestrator_revisions = (
                                        getattr(self.feedback_loop, "max_orchestrator_revisions", 0)
                                        + _extra_iter
                                    )
                                    self.feedback_loop.max_validator_retries = (
                                        getattr(self.feedback_loop, "max_validator_retries", 0)
                                        + _extra_iter
                                    )
                                except Exception:
                                    pass
                            return await self.process_request(
                                user_request=user_request,
                                history=working_history,
                                mode=mode,
                                on_thinking=on_thinking,
                                on_tool_call=on_tool_call,
                                on_validation=on_validation,
                                on_status=on_status,
                                on_stage=on_stage,
                                on_user_decision=on_user_decision,
                                on_token=on_token,
                                prefilter_advice=prefilter_advice,
                                _preserve_vfs=True,
                            )
                    except Exception as _emergency_err:
                        logger.warning(f"process_request limit hook failed: {_emergency_err}")
                trace.set_error(f"Max iterations ({self.MAX_FEEDBACK_ITERATIONS}) reached")
                trace.complete(success=False, status="max_iterations", duration_ms=result.duration_ms)
            
                return result
            
            except Exception as e:

                # === EMERGENCY RECOVERY HOOK (top-level except) ===
                # Deterministic recovery: never raises, never calls an LLM.
                if "get_emergency_manager" not in locals():
                    try:
                        from app.services.emergency_recovery import get_emergency_manager
                        _emergency_resolution = await get_emergency_manager().handle_exception(
                            e,
                            messages=working_history,
                            vfs=self.vfs,
                            agent_role="pipeline",
                            instruction=getattr(self, "_pending_orchestrator_instruction", "") or "",
                            prefilter_advice=prefilter_advice,
                            history=history,
                            thread_id=self.thread_id,
                            history_manager=self.history_manager,
                            project_dir=self.project_dir,
                        )
                        if _emergency_resolution is not None:
                            _em_action = getattr(_emergency_resolution, "action", "")
                            _em_orch_model = getattr(_emergency_resolution, "orchestrator_model", None)
                            _em_orch_provider = getattr(_emergency_resolution, "orchestrator_provider", None)
                            _em_gen_model = getattr(_emergency_resolution, "generator_model", None)
                            _em_gen_provider = getattr(_emergency_resolution, "generator_provider", None)
                            if _em_orch_model:
                                self.set_orchestrator_model(_em_orch_model)
                            if _em_orch_provider:
                                self.set_orchestrator_provider(_em_orch_provider)
                            if _em_gen_model:
                                self.set_generator_model(_em_gen_model)
                            if _em_gen_provider:
                                self.set_generator_provider(_em_gen_provider)
                            if _em_action == "continue":
                                return await self.process_request(
                                    user_request=user_request,
                                    history=working_history,
                                    mode=mode,
                                    on_thinking=on_thinking,
                                    on_tool_call=on_tool_call,
                                    on_validation=on_validation,
                                    on_status=on_status,
                                    on_stage=on_stage,
                                    on_user_decision=on_user_decision,
                                    on_token=on_token,
                                    prefilter_advice=prefilter_advice,
                                    _preserve_vfs=True,
                                )
                            if _em_action == "end_session":
                                result.status = PipelineStatus.FAILED
                                self._clear_vfs_on_terminal_failure()
                                return result
                    except Exception as _emergency_err:
                        logger.warning(f"process_request emergency hook failed: {_emergency_err}")
                self._clear_vfs_on_terminal_failure()
                logger.error(f"Pipeline error: {e}", exc_info=True)
                vlog.log_error("PIPELINE", e)
                result.errors.append(str(e))
                result.status = PipelineStatus.FAILED
                result.duration_ms = (time.time() - start_time) * 1000
            
                trace.set_error(f"Pipeline error: {e}")
                trace.complete(success=False, status="error", duration_ms=result.duration_ms)
            
            return result
        
    async def _validation_loop(
        self,
        user_request: str,
        history: List[Dict[str, str]],
        initial_instruction: str,
        target_file: Optional[str] = None,
        target_files: Optional[List[str]] = None,
        vlog: Any = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Unified validation loop that handles all error types.
        
        Loop continues until:
        - All validations pass (success)
        - Max iterations reached (failure)
        - User cancels (failure)
        
        Returns:
            Dict with code_blocks, validation_result, ai_validation_result, orchestrator_decision
            or None if failed
        """
        current_instruction = initial_instruction
        iteration = 0
        max_iterations = self.MAX_FEEDBACK_ITERATIONS + self.MAX_VALIDATION_RETRIES
        
        while iteration < max_iterations:
            iteration += 1
            
            self._notify_stage("LOOP", f"Итерация {iteration}/{max_iterations}", {"iteration": iteration})
            
            # ============================================================
            # STEP A: Generate code
            # ============================================================
            self._update_status(PipelineStatus.GENERATING, f"Generating code (iteration {iteration})...")
            self._notify_stage("CODE_GEN", f"Генерация кода (итерация {iteration})...", None)
            
            try:
                code_blocks, raw_response = await self._run_code_generator(
                    instruction=current_instruction,
                    target_file=target_file,
                    target_files=target_files,
                )
                if vlog:
                    vlog.log_code_generation(current_instruction, code_blocks)
            except Exception as e:
                if vlog:
                    vlog.log_error("CODE_GENERATOR", e)
                self._notify_stage("CODE_GEN", f"❌ Ошибка: {e}", None)
                return None
            
            if not code_blocks:
                self._notify_stage("CODE_GEN", "❌ Code Generator не вернул код", None)
                # Try to get orchestrator to fix
                if self.feedback_loop.can_revise_instruction():
                    current_instruction = await self._request_instruction_fix(
                        user_request=user_request,
                        history=history,
                        error="Code Generator did not produce any code blocks",
                    )
                    continue
                return None
            
            self._notify_stage("CODE_GEN", f"✅ Сгенерировано {len(code_blocks)} блок(ов)", {
                "files": [b.file_path for b in code_blocks],
            })
            
            # ============================================================
            # STEP B: Stage to VFS
            # ============================================================
            # self.vfs.discard_all()  # [Cumulative Staging] Preserve successes across iterations
            apply_errors_data = await self._stage_code_blocks(code_blocks)
            
            if apply_errors_data:
                self._notify_stage("STAGING", f"⚠️ Ошибки стейджинга: {len(apply_errors_data)}", None)
                
                # Добавляем в хендлер
                self._add_staging_errors_to_feedback(apply_errors_data)                
                
                # Запрашиваем исправление (аналогично валидации)
                if self.feedback_loop.can_revise_instruction():
                    feedback_dump = self.feedback_loop.get_feedback_for_orchestrator()
                    staging_text = feedback_dump.get("staging_errors", "Staging failed")
                    staged_info = feedback_dump.get("staged_files_info", "")
                    
                    error_report = f"Staging errors:\n{staging_text}"
                    if staged_info:
                        error_report += f"\n\n{staged_info}"

                    current_instruction = await self._request_instruction_fix(
                        user_request=user_request,
                        history=history,
                        error=error_report,
                        feedback=feedback_dump
                    )
                    # Очищаем
                    self.feedback_loop.feedback_handler.clear_feedback()
                    continue
                else:
                    return None            
            
            
            # ============================================================
            # STEP C: Technical Validation (syntax, imports, integration)
            # ============================================================
            self._update_status(PipelineStatus.VALIDATING, "Validating code...")
            self._notify_stage("VALIDATION", "Техническая валидация...", None)
            
            try:
                validation_result = await self._run_validation(include_tests=False)
                if vlog:
                    vlog.log_validation("TECHNICAL", validation_result)
            except Exception as e:
                if vlog:
                    vlog.log_error("VALIDATION", e)
                self._notify_stage("VALIDATION", f"❌ Ошибка: {e}", None)
                return None
            
            if self._on_validation:
                self._on_validation(validation_result.to_dict())
            
            self._notify_stage("VALIDATION", 
                "✅ Валидация пройдена" if validation_result.success else f"⚠️ Ошибок: {validation_result.error_count}",
                {"success": validation_result.success, "error_count": validation_result.error_count}
            )
            
            # ============================================================
            # STEP C.1: Auto-install missing dependencies
            # ============================================================
            if not validation_result.success:
                import_issues = [
                    issue for issue in validation_result.issues
                    if issue.level == ValidationLevel.IMPORTS
                    and "not found" in issue.message.lower()
                ]
                
                if import_issues:
                    self._notify_stage(
                        "DEPENDENCY", 
                        f"Обнаружено {len(import_issues)} проблем с импортами. Сканирование проекта...", 
                        None
                    )
                    
                    try:
                        # Scan ALL project files and install missing dependencies
                        install_result = self.dependency_manager.scan_and_install_all_dependencies()
                        
                        if install_result and install_result.successful > 0:
                            self._notify_stage(
                                "DEPENDENCY", 
                                f"✅ Установлено {install_result.successful} пакетов", 
                                {"installed": install_result.successful, "failed": install_result.failed}
                            )
                            # Re-validate after installation
                            validation_result = await self._run_validation(include_tests=False)
                            if self._on_validation:
                                self._on_validation(validation_result.to_dict())
                        elif install_result and install_result.failed > 0:
                            self._notify_stage(
                                "DEPENDENCY", 
                                f"⚠️ Не удалось установить {install_result.failed} пакетов", 
                                {"failed": install_result.failed}
                            )
                    except Exception as e:
                        logger.error(f"Dependency scan and install failed: {e}")
            
            # ============================================================
            # STEP C.2: Handle blocking validation errors
            # ============================================================
            syntax_errors = [
                issue for issue in validation_result.issues
                if issue.level == ValidationLevel.SYNTAX and issue.severity == IssueSeverity.ERROR
            ]
            
            if syntax_errors:
                self._notify_stage("VALIDATION", f"❌ {len(syntax_errors)} критических ошибок синтаксиса", None)
                
                if not self.feedback_loop.can_revise_instruction():
                    self._notify_stage("LOOP", "❌ Достигнут лимит попыток", None)
                    return None
                
                # Send errors to Orchestrator
                self.feedback_loop.add_validation_errors(validation_result.to_dict())
                current_instruction = await self._request_instruction_fix(
                    user_request=user_request,
                    history=history,
                    error=f"Syntax errors:\n" + "\n".join(e.message for e in syntax_errors[:5]),
                    feedback=self.feedback_loop.get_feedback_for_orchestrator(),
                )
                continue  # Retry from code generation
            
            # ============================================================
            # STEP D: AI Validation
            # ============================================================
            self._notify_stage("AI_VALIDATION", "AI Validator проверяет соответствие задаче...", None)
            
            try:
                ai_result = await self._run_ai_validation(
                    user_request=user_request,
                    instruction=current_instruction,
                    code_blocks=code_blocks,
                )
                if vlog:
                    vlog.log_ai_validation(ai_result)
            except Exception as e:
                if vlog:
                    vlog.log_error("AI_VALIDATION", e)
                self._notify_stage("AI_VALIDATION", f"⚠️ Ошибка AI Validator: {e}", None)
                # Continue without AI validation
                ai_result = None
            
            orchestrator_decision = None
            
            if ai_result:
                self._notify_stage("AI_VALIDATION", 
                    "✅ ОДОБРЕНО" if ai_result.approved else "❌ ОТКЛОНЕНО",
                    {"approved": ai_result.approved, "confidence": ai_result.confidence, "verdict": ai_result.verdict}
                )
                
                # === ПРОВЕРКА НА PARSE ERROR ===
                # Если валидатор не смог распарсить ответ — это технический сбой, не реальное отклонение
                if ai_result.parse_error:
                    logger.warning(
                        f"AI Validator had parse error: {ai_result.parse_error}. "
                        f"Skipping orchestrator decision, proceeding to tests."
                    )
                    self._notify_stage(
                        "AI_VALIDATION", 
                        "⚠️ Валидатор не смог сформировать ответ — переходим к тестам",
                        {
                            "parse_error": ai_result.parse_error,
                            "raw_response_preview": ai_result.raw_response[:200] if ai_result.raw_response else "",
                        }
                    )
                    # Пропускаем блок с Orchestrator decision, сразу идём к тестам
                    # ai_result.approved уже True из fallback
                
                elif not ai_result.approved:
                    # ============================================================
                    # STEP D.1: Handle AI rejection
                    # ============================================================
                    if not self.feedback_loop.can_revise_instruction():
                        self._notify_stage("LOOP", "❌ Достигнут лимит попыток", None)
                        # Return what we have - user will decide
                        return {
                            "code_blocks": code_blocks,
                            "validation_result": validation_result,
                            "ai_validation_result": ai_result,
                            "orchestrator_decision": None,
                        }
                    
                    # Add validator feedback
                    self.feedback_loop.add_validator_feedback(
                        approved=ai_result.approved,
                        confidence=ai_result.confidence,
                        verdict=ai_result.verdict,
                        critical_issues=ai_result.critical_issues,
                        model_used=ai_result.model_used,
                    )
                    
                    # Ask Orchestrator to decide
                    self._notify_stage("ORCHESTRATOR", 
                        f"Оркестратор анализирует критику (итерация {self.feedback_loop.orchestrator_revisions + 1})...", 
                        None
                    )
                    
                    decision_result = await self._get_orchestrator_decision(
                        user_request=user_request,
                        history=history,
                        ai_result=ai_result,
                    )
                    
                    orchestrator_decision = decision_result
                    
                    self._notify_stage("ORCHESTRATOR_DECISION", 
                        f"Решение: {orchestrator_decision.decision}",
                        {"decision": orchestrator_decision.decision, "reasoning": orchestrator_decision.reasoning}
                    )
                    
                    if orchestrator_decision.decision == "OVERRIDE":
                        # Orchestrator disagrees - proceed to tests
                        self._notify_stage("ORCHESTRATOR_DECISION", 
                            "Оркестратор НЕ согласен с валидатором — переходим к тестам", 
                            None
                        )
                        self.feedback_loop.validator_overrides_count += 1
                    else:
                        # ACCEPT - revise and retry
                        self._notify_stage("ORCHESTRATOR_DECISION", 
                            "Оркестратор согласен — генерируем исправленный код", 
                            None
                        )
                        
                        if orchestrator_decision.new_instruction:
                            current_instruction = orchestrator_decision.new_instruction
                        else:
                            current_instruction = await self._request_instruction_fix(
                                user_request=user_request,
                                history=history,
                                error=f"AI Validator rejected: {ai_result.verdict}",
                                feedback=self.feedback_loop.get_feedback_for_orchestrator(),
                            )
                        
                        self.feedback_loop.record_orchestrator_revision(
                            reason=f"AI Validator rejected: {ai_result.verdict}",
                            previous_instruction=self._pending_orchestrator_instruction,
                            new_instruction=current_instruction,
                        )
                        self._pending_orchestrator_instruction = current_instruction
                        
                        # Show new instruction
                        self._notify_stage("INSTRUCTION", 
                            f"Новая инструкция (итерация {self.feedback_loop.orchestrator_revisions})", 
                            {"instruction": current_instruction[:500]}
                        )
                        
                        continue  # Retry from code generation
            
            # ============================================================
            # STEP E: Run tests
            # ============================================================
            self._notify_stage("TESTS", "Запуск тестов проекта...", None)
            
            try:
                validation_with_tests = await self._run_validation(include_tests=True)
                if vlog:
                    vlog.log_validation("WITH_TESTS", validation_with_tests)
            except Exception as e:
                if vlog:
                    vlog.log_error("TESTS", e)
                self._notify_stage("TESTS", f"⚠️ Ошибка тестов: {e}", None)
                validation_with_tests = validation_result  # Use previous result
            
            if self._on_validation:
                self._on_validation(validation_with_tests.to_dict())
            
            test_issues = [i for i in validation_with_tests.issues if i.level == ValidationLevel.TESTS]
            
            if test_issues:
                self._notify_stage("TESTS", f"❌ {len(test_issues)} тестов провалено", {
                    "failed_tests": [i.message for i in test_issues[:5]],
                })
                
                # Check if we can retry
                if not self.feedback_loop.can_revise_instruction():
                    self._notify_stage("LOOP", "❌ Достигнут лимит попыток", None)
                    # Return with failed tests - user will decide
                    return {
                        "code_blocks": code_blocks,
                        "validation_result": validation_with_tests,
                        "ai_validation_result": ai_result,
                        "orchestrator_decision": orchestrator_decision,
                    }
                
                # Send test errors to Orchestrator
                test_error_messages = [i.message for i in test_issues[:5]]
                current_instruction = await self._request_instruction_fix(
                    user_request=user_request,
                    history=history,
                    error=f"Tests failed:\n" + "\n".join(test_error_messages),
                )
                
                self.feedback_loop.record_orchestrator_revision(
                    reason=f"Tests failed: {len(test_issues)} failures",
                    previous_instruction=self._pending_orchestrator_instruction,
                    new_instruction=current_instruction,
                )
                self._pending_orchestrator_instruction = current_instruction
                
                continue  # Retry from code generation
            else:
                self._notify_stage("TESTS", "✅ Все тесты прошли", None)
            
            # ============================================================
            # SUCCESS: All validations passed
            # ============================================================
            self._notify_stage("LOOP", f"✅ Все проверки пройдены (итерация {iteration})", None)
            
            return {
                "code_blocks": code_blocks,
                "validation_result": validation_with_tests,
                "ai_validation_result": ai_result,
                "orchestrator_decision": orchestrator_decision,
            }
        
        # Max iterations reached

        # === LIMIT-RECOVERY HOOK (_validation_loop max iterations) ===
        # Deterministic: never raises, never calls an LLM.
        if "get_emergency_manager" not in locals():
            try:
                from app.services.emergency_recovery import get_emergency_manager
                _val_limit_resolution = await get_emergency_manager().handle_limit_reached(
                    limit_type="iterations",
                    current_value=max_iterations,
                    max_value=max_iterations,
                    agent_role="pipeline",
                    messages=None,
                    vfs=self.vfs,
                    history=history,
                    thread_id=self.thread_id,
                    history_manager=self.history_manager,
                    project_dir=self.project_dir,
                )
                if _val_limit_resolution is not None and getattr(_val_limit_resolution, "action", "") == "extra_quota":
                    _val_extra = getattr(_val_limit_resolution, "extra_iterations", 0) or 5
                    max_iterations += _val_extra
                    self.MAX_FEEDBACK_ITERATIONS += _val_extra
                    if self.feedback_loop is not None:
                        try:
                            self.feedback_loop.max_orchestrator_revisions = (
                                getattr(self.feedback_loop, "max_orchestrator_revisions", 0)
                                + _val_extra
                            )
                            self.feedback_loop.max_validator_retries = (
                                getattr(self.feedback_loop, "max_validator_retries", 0)
                                + _val_extra
                            )
                        except Exception:
                            pass
                    return await self._validation_loop(
                        user_request=user_request,
                        history=history,
                        initial_instruction=current_instruction,
                        target_file=target_file,
                        target_files=target_files,
                        vlog=vlog,
                    )
                elif _val_limit_resolution is not None and getattr(_val_limit_resolution, "action", "") == "end_session":
                    try:
                        from app.services.emergency_recovery import save_emergency_snapshot
                        save_emergency_snapshot(
                            messages=None,
                            history=history,
                            vfs=self.vfs,
                            thread_id=self.thread_id,
                            history_manager=self.history_manager,
                            project_dir=self.project_dir,
                        )
                    except Exception as _snap_err:
                        logger.debug(f"_validation_loop end_session snapshot failed: {_snap_err}")
                    self._clear_vfs_on_terminal_failure()
            except Exception as _emergency_err:
                logger.warning(f"_validation_loop emergency hook failed: {_emergency_err}")
        self._notify_stage("LOOP", f"❌ Достигнут лимит итераций ({max_iterations})", None)
        return None

    async def run_feedback_cycle(
            self,
            user_feedback: str,
            history: List[Dict[str, str]],
            tester_report: Optional[str] = None,
            on_user_decision: Optional[OnUserDecisionCallback] = None,
        ) -> PipelineResult:
        """
        Run a feedback cycle based on user critique.
        
        UPDATED: Now continues the main pipeline loop instead of running
        a separate validation loop. This ensures:
        - VFS is NOT cleared (staged files preserved)
        - Iteration counters are NOT reset
        - Same staging correction loop (3 attempts) is used
        - Full validation pipeline (technical, AI, tests) is applied
        
        Args:
            user_feedback: User's critique/feedback
            history: Conversation history
            
        Returns:
            PipelineResult with new pending_changes or errors
        """
        import time
        from app.utils.pipeline_trace_logger import PipelineTraceLogger
        
        start_time = time.time()
        
        logger.info(f"run_feedback_cycle: Starting cycle with user feedback (preserving VFS)")
        
        # Initialize validation logger
        vlog = get_validation_logger(self.current_session_id or "feedback-cycle")
        vlog.log_stage("USER_FEEDBACK", f"User feedback cycle started: {user_feedback[:100]}...", None)

        # === Initialize trace logger for this rework cycle ===
        trace = PipelineTraceLogger(
            user_request=f"[USER FEEDBACK / REWORK] {user_feedback}",
            project_dir=str(self.vfs.project_root),
            model=self._orchestrator_model or "auto",
        )
        # Preserve metadata of previous pending changes keyed by file_path
        blocks_by_file: Dict[str, ParsedCodeBlock] = {
            pc.file_path: pc.code_block
            for pc in (self._pending_changes or [])
            if getattr(pc, "code_block", None) is not None
        }
        trace_accumulated = False
        
        # === CRITICAL: Use existing feedback_loop, do NOT create new one ===
        if self.feedback_loop:
            self.feedback_loop.add_user_feedback(user_feedback, replaces_validator=True)
            logger.info(f"run_feedback_cycle: Using existing feedback_loop (revisions: {self.feedback_loop.orchestrator_revisions})")
        else:
            # Fallback: create new feedback loop only if none exists
            logger.warning("run_feedback_cycle: No existing feedback_loop, creating new one")
            self.feedback_loop = create_feedback_loop(
                session_id=self.current_session_id or f"feedback-{uuid.uuid4().hex[:8]}",
                user_request=self._pending_user_request,
                max_validator_retries=self.MAX_VALIDATION_RETRIES,
                max_orchestrator_revisions=self.MAX_FEEDBACK_ITERATIONS,
            )
            self.feedback_loop.add_user_feedback(user_feedback, replaces_validator=True)
        
# === CRITICAL: Reset iteration limits for each user feedback cycle ===
        # Each user feedback gets a fresh set of iterations
        self.feedback_loop.reset_iteration_limits()
        logger.info("run_feedback_cycle: Iteration limits reset for new feedback cycle")
        # === CRITICAL: Do NOT clear VFS — preserve staged files from previous iterations ===
        # self.vfs.discard_all()  # REMOVED
        # self._pending_changes = []  # REMOVED
        
        # Build enhanced history with user feedback
        working_history = history.copy()

        if tester_report:
            working_history.insert(0, {
                "role": "user",
                "content": (
                    f"[TESTER REPORT - MANDATORY FOR REVIEW]\n\n"
                    f"{tester_report}\n\n"
                    "⚠️ This report is from an independent testing agent. "
                    "Address ALL issues found before making other changes."
                )
            })
        working_history.append({
            "role": "user",
            "content": f"""[USER FEEDBACK - MANDATORY]

{user_feedback}

⚠️ This is direct feedback from the user. You MUST address it.
Even if you disagree, attempt the user's request and explain your concerns.

Please analyze this feedback and provide a revised instruction.""",
        })
        
        # Initialize result
        result = PipelineResult(
            success=False,
            status=PipelineStatus.ANALYZING,
        )
        
        try:
            # === MAIN LOOP — same as process_request ===
            iteration = 0
            max_iterations = self.MAX_FEEDBACK_ITERATIONS
            
            while iteration < max_iterations:
                iteration += 1
                trace.start_iteration(iteration)
                
# (can_revise_instruction check removed — iteration < max_iterations is the sole limiter)
                # if not self.feedback_loop.can_revise_instruction():
                #     logger.warning(f"run_feedback_cycle: Max revisions reached")
                #     result.status = PipelineStatus.FAILED
                #     result.errors.append("Max revision iterations reached")
                #     result.duration_ms = (time.time() - start_time) * 1000
                #     return result
                if not self.feedback_loop.can_revise_instruction():
                    logger.warning(f"run_feedback_cycle: Max revisions reached")
                    result.status = PipelineStatus.FAILED
                    result.errors.append("Max revision iterations reached")
                    result.duration_ms = (time.time() - start_time) * 1000
                    return result
                
                self._notify_stage("ITERATION", f"Итерация обратной связи {iteration}/{max_iterations}", {
                    "iteration": iteration,
                    "total_revisions": self.feedback_loop.orchestrator_revisions,
                })
                
                # ==============================================================
                # STEP 1: ORCHESTRATOR
                # ==============================================================
                self._update_status(PipelineStatus.ANALYZING, f"Processing user feedback (iteration {iteration})...")
                self._notify_stage("ORCHESTRATOR", "Оркестратор анализирует вашу критику...", None)
                
                try:
                    orchestrator_result = await self._run_orchestrator(
                        user_request=self._pending_user_request,
                        history=working_history,
                        orchestrator_model=self._orchestrator_model,
                    )
                    vlog.log_orchestrator(self._pending_user_request, self._orchestrator_model or "auto", orchestrator_result)
                    
                    # === Trace: log tool calls ===
                    for tc in orchestrator_result.tool_calls:
                        _tc_target = (
                            tc.arguments.get("file_path")
                            or tc.arguments.get("query")
                            or tc.arguments.get("chunk_name")
                            or ""
                        )
                        trace.add_tool_call(tc.name, str(_tc_target)[:200], tc.success)
                except Exception as e:
                    vlog.log_error("ORCHESTRATOR", e)
                    result.errors.append(f"Orchestrator error: {e}")
                    result.status = PipelineStatus.FAILED
                    result.duration_ms = (time.time() - start_time) * 1000
                    return result
                
                result.analysis = orchestrator_result.analysis
                result.instruction = orchestrator_result.instruction
                self._pending_orchestrator_instruction = orchestrator_result.instruction
                
                # === Trace: log instruction ===
                trace.set_instruction(orchestrator_result.instruction or "[No instruction]")
                
                # Check for empty instruction
                if not orchestrator_result.instruction.strip():
                    logger.warning("run_feedback_cycle: Orchestrator returned empty instruction")
                    working_history.append({
                        "role": "user",
                        "content": "[ERROR] Your response did not contain a proper instruction. Please provide a `## Instruction for Code Generator` section.",
                    })
                    continue
                
                # Record revision
                self.feedback_loop.record_orchestrator_revision(
                    reason=f"User feedback: {user_feedback[:100]}...",
                    previous_instruction=self._pending_orchestrator_instruction or "",
                    new_instruction=orchestrator_result.instruction,
                )
                
                self._notify_stage("INSTRUCTION", "Новая инструкция от Оркестратора", {
                    "instruction": orchestrator_result.instruction[:500],
                })
                
                # ==============================================================
                # STEP 2: CODE GENERATOR
                # ==============================================================
                self._update_status(PipelineStatus.GENERATING, "Generating code...")
                self._notify_stage("CODE_GEN", "Генерация кода...", None)
                
                try:
                    code_blocks, raw_response = await self._run_code_generator(
                        instruction=orchestrator_result.instruction,
                        target_file=orchestrator_result.target_file,
                        target_files=orchestrator_result.target_files,
                    )
                    vlog.log_code_generation(orchestrator_result.instruction, code_blocks)
                    
                    # === Trace: log generated code + update blocks_by_file ===
                    for _b in code_blocks:
                        trace.add_generated_code(_b.file_path, _b.mode, _b.code or "")
                        blocks_by_file[_b.file_path] = _b
                    
                    self._current_generated_code = self._format_generated_code_for_context(code_blocks)
                except Exception as e:
                    vlog.log_error("CODE_GENERATOR", e)
                    result.errors.append(f"Code Generator error: {e}")
                    result.status = PipelineStatus.FAILED
                    result.duration_ms = (time.time() - start_time) * 1000
                    return result
                
                if not code_blocks:
                    staged_files = self.vfs.get_staged_files()
                    if staged_files:
                        logger.info(f"Code Generator did not produce new code, but VFS has {len(staged_files)} staged files")
                        result.code_blocks = []
                    else:
                        logger.warning("Code Generator did not produce code and VFS is empty")
                        working_history.append({
                            "role": "user",
                            "content": "[ERROR] Code Generator did not produce any code. Please provide a valid instruction.",
                        })
                        continue
                else:
                    result.code_blocks = code_blocks
                    self._notify_stage("CODE_GEN", f"Сгенерировано {len(code_blocks)} блок(ов) кода", {
                        "files": [b.file_path for b in code_blocks],
                    })
                
                # ==============================================================
                # STEP 3: STAGING CORRECTION LOOP (3 attempts)
                # ==============================================================
                staging_attempt = 0
                MAX_STAGING_ATTEMPTS = 3
                apply_errors_data = []
                
                while staging_attempt < MAX_STAGING_ATTEMPTS:
                    apply_errors_data = await self._stage_code_blocks(code_blocks)
                    
                    if not apply_errors_data:
                        break
                    
                    staging_attempt += 1
                    
                    self._notify_stage("STAGING", f"❌ Ошибки стейджинга (попытка {staging_attempt}/{MAX_STAGING_ATTEMPTS})", {
                        "errors": apply_errors_data,
                        "error_count": len(apply_errors_data),
                    })
                    
                    # === Trace: staging errors (immediately persisted) ===
                    for err_item in apply_errors_data:
                        trace.add_staging_error(
                            file_path=err_item.get("file_path", ""),
                            mode=err_item.get("mode", ""),
                            error=err_item.get("error", ""),
                            error_type=str(err_item.get("error_type")) if err_item.get("error_type") else None,
                            target_class=err_item.get("target_class"),
                            target_method=err_item.get("target_method"),
                            target_function=err_item.get("target_function"),
                            code_preview=err_item.get("full_code"),
                        )
                        trace.dump_staging_error_report(err_item)
                    
                    if staging_attempt >= MAX_STAGING_ATTEMPTS:
                        break
                    
                    # Add staging errors to feedback
                    self._add_staging_errors_to_feedback(apply_errors_data)                
                    
                    
                    feedback_dump = self.feedback_loop.get_feedback_for_orchestrator()
                    staging_text = feedback_dump.get("staging_errors", "")
                    self.feedback_loop.feedback_handler.clear_feedback()
                    
                    working_history.append({
                        "role": "user",
                        "content": f"[STAGING ERRORS - REVISE TARGETS]\n{staging_text}\n\nPlease revise your instruction to fix these targeting errors."
                    })
                    
                    self._notify_stage("ORCHESTRATOR", "Оркестратор исправляет ошибки стейджинга...", None)
                    
                    try:
                        # Run Orchestrator for fix
                        orchestrator_result = await self._run_orchestrator(
                            user_request=self._pending_user_request,
                            history=working_history,
                            orchestrator_model=self._orchestrator_model,
                        )
                        
                        # Update pending instruction
                        self._pending_orchestrator_instruction = orchestrator_result.instruction
                        
                        # === Trace: log tool calls + instruction ===
                        for tc in orchestrator_result.tool_calls:
                            _tc_target = (
                                tc.arguments.get("file_path")
                                or tc.arguments.get("query")
                                or tc.arguments.get("chunk_name")
                                or ""
                            )
                            trace.add_tool_call(tc.name, str(_tc_target)[:200], tc.success)
                        trace.set_instruction(orchestrator_result.instruction or "[No instruction]")
                        
                        # Add response to history
                        working_history.append({
                            "role": "assistant",
                            "content": orchestrator_result.raw_response
                        })
                        
                        if not orchestrator_result.instruction.strip():
                            logger.warning("Orchestrator returned empty instruction during staging fix")
                            break
                            
                        # 5. Generate new code
                        self._notify_stage("CODE_GEN", "Генерация исправленного кода...", None)
                        code_blocks, raw_response = await self._run_code_generator(
                            instruction=orchestrator_result.instruction,
                            target_file=orchestrator_result.target_file,
                            target_files=orchestrator_result.target_files,
                        )
                        
                        # === Trace: log generated code + update blocks_by_file ===
                        for _b in code_blocks:
                            trace.add_generated_code(_b.file_path, _b.mode, _b.code or "")
                            blocks_by_file[_b.file_path] = _b
                        
                        # Continue loop to stage new blocks
                        
                    except Exception as e:
                        logger.error(f"Error in staging correction loop: {e}")
                        break

                if apply_errors_data:
                    # 1. Логируем в консоль/уведомления
                    error_msgs = [f"{e['file_path']}: {e['error']}" for e in apply_errors_data]
                    result.errors.extend(error_msgs)
                    
                    self._notify_stage("STAGING", f"❌ Не удалось исправить ошибки стейджинга: {len(apply_errors_data)}", {
                        "errors": apply_errors_data,
                    })
                    
                    # 2. Добавляем в FeedbackHandler (для следующей большой итерации)
                    self._add_staging_errors_to_feedback(apply_errors_data)                
                    
                    # 3. Формируем сообщение для истории
                    feedback_dump = self.feedback_loop.get_feedback_for_orchestrator()
                    staging_text = feedback_dump.get("staging_errors", "")
                    
                    working_history.append({
                        "role": "user",
                        "content": f"[CRITICAL ERRORS - STAGING FAILED]\n\n{staging_text}\n\nPlease revise your instruction.",
                    })
                    
                    # 4. Записываем ревизию и идем на следующий круг (основной цикл)
                    self.feedback_loop.record_orchestrator_revision(
                        reason=f"Staging failed after {staging_attempt} attempts: {len(apply_errors_data)} errors",
                        previous_instruction=self._pending_orchestrator_instruction or "",
                        new_instruction="[pending - next iteration]",
                    )
                    
                    # Очищаем перед следующим циклом
                    self.feedback_loop.feedback_handler.clear_feedback()
                    
                    continue
                
                # ==============================================================
                # STEP 3.5: PRE-INSTALL REQUIREMENTS.TXT DEPENDENCIES
                # ==============================================================
                try:
                    req_install_result = self.dependency_manager.install_from_requirements()
                    if req_install_result.successful > 0:
                        self._notify_stage(
                            "DEPENDENCY",
                            f"✅ Установлено {req_install_result.successful} пакетов из requirements.txt",
                            {
                                "source": "requirements.txt",
                                "installed": req_install_result.successful,
                                "failed": req_install_result.failed,
                                "skipped": req_install_result.skipped,
                            }
                        )
                        logger.info(f"Pre-installed {req_install_result.successful} packages from requirements.txt")
                    elif req_install_result.failed > 0:
                        self._notify_stage(
                            "DEPENDENCY",
                            f"⚠️ Не удалось установить {req_install_result.failed} пакетов из requirements.txt",
                            {"failed": req_install_result.failed}
                        )
                except Exception as e:
                    logger.warning(f"Failed to pre-install from requirements.txt: {e}")
                
                # ==============================================================
                # STEP 4: TECHNICAL VALIDATION (without tests/runtime)
                # ==============================================================
                self._update_status(PipelineStatus.VALIDATING, "Validating code...")
                self._notify_stage("VALIDATION", "Техническая проверка кода...", {
                    "levels": ["syntax", "imports", "integration"]
                })
                
                try:
                    validation_result = await self._run_validation(include_tests=False)
                    vlog.log_validation("TECHNICAL", validation_result)
                    
                    # === Trace: technical validation ===
                    # ValidationResult.summary is a bound method (not a string
                    # property) — calling set_tech_validation with it stores
                    # the "<bound method …>" repr in the trace. Resolve the
                    # value defensively before passing it downstream: falsy →
                    # ""; callable → call it (exception → "" and debug log);
                    # finally str(...) or "".
                    _raw_tech_summary = getattr(validation_result, "summary", "") or ""
                    if callable(_raw_tech_summary):
                        try:
                            _raw_tech_summary = _raw_tech_summary()
                        except Exception as _tech_summary_err:
                            logger.debug(
                                f"run_feedback_cycle: callable summary failed: "
                                f"{_tech_summary_err}"
                            )
                            _raw_tech_summary = ""
                    _tech_summary_str = (
                        str(_raw_tech_summary) if _raw_tech_summary else ""
                    )
                    trace.set_tech_validation(
                        success=validation_result.success,
                        errors=validation_result.error_count,
                        summary=_tech_summary_str,
                    )
                except Exception as e:
                    vlog.log_error("VALIDATION", e)
                    result.errors.append(f"Validation error: {e}")
                    result.status = PipelineStatus.FAILED
                    result.duration_ms = (time.time() - start_time) * 1000
                    return result
                
                result.validation_result = validation_result.to_dict()
                
                if self._on_validation:
                    self._on_validation(validation_result.to_dict())
                
                self._notify_stage("VALIDATION", "Результаты технической валидации", {
                    "success": validation_result.success,
                    "error_count": validation_result.error_count,
                    "warning_count": validation_result.warning_count,
                })
                
                # ==============================================================
                # STEP 4.5: CHECK FOR BLOCKING ERRORS
                # ==============================================================
                if validation_result.error_count > 0:
                    blocking_errors = [
                        issue for issue in validation_result.issues
                        if issue.severity == IssueSeverity.ERROR
                        and issue.level in (
                            ValidationLevel.SYNTAX, 
                            ValidationLevel.IMPORTS,
                            ValidationLevel.INTEGRATION,
                        )
                    ]
                    
                    if blocking_errors:
                        self._notify_stage(
                            "VALIDATION", 
                            f"❌ {len(blocking_errors)} критических ошибок обнаружено", 
                            {
                                "blocking": True,
                                "error_count": len(blocking_errors),
                                "errors": [
                                    {
                                        "file": e.file_path, 
                                        "line": e.line, 
                                        "message": e.message, 
                                        "level": e.level.value if hasattr(e.level, 'value') else str(e.level)
                                    } 
                                    for e in blocking_errors[:10]
                                ],
                            }
                        )
                        
                        # Include generated code in feedback

                        # === NEW: Route Java syntax errors through dedicated feedback channel ===
                        java_syntax_issues = [
                        issue for issue in blocking_errors
                        if getattr(issue, 'code', None) == "java_syntax_error"
                        and getattr(issue, 'language', None) == "java"
                        ]

                        if java_syntax_issues:
                            # Group by file_path
                            from collections import defaultdict
                            issues_by_file = defaultdict(list)
                            for issue in java_syntax_issues:
                                issues_by_file[issue.file_path].append(issue)

                                # Route each file's errors through dedicated channel
                                for file_path, file_issues in issues_by_file.items():
                                    self.feedback_loop.add_java_syntax_error(
                                    file_path=file_path,
                                    errors=[i.message for i in file_issues],
                                    error_lines=[i.line for i in file_issues],
                                    )

                                    logger.info(f"[PIPELINE] Routing {len(java_syntax_issues)} Java syntax errors through dedicated feedback channel")

# === Route JS syntax errors through dedicated feedback channel ===
                        js_syntax_issues = [
                            issue for issue in blocking_errors
                            if getattr(issue, 'code', None) == "javascript_syntax_error"
                            and getattr(issue, 'language', None) == "javascript"
                        ]
                        if js_syntax_issues:
                            from collections import defaultdict
                            js_issues_by_file = defaultdict(list)
                            for issue in js_syntax_issues:
                                js_issues_by_file[issue.file_path].append(issue)
                            for file_path, file_issues in js_issues_by_file.items():
                                self.feedback_loop.add_js_syntax_error(
                                    file_path=file_path,
                                    errors=[i.message for i in file_issues],
                                    error_lines=[i.line for i in file_issues],
                                )
                            logger.info(f"[PIPELINE] Routing {len(js_syntax_issues)} JS syntax errors through dedicated feedback channel")

                        # === Route TS syntax errors through dedicated feedback channel ===
                        ts_syntax_issues = [
                            issue for issue in blocking_errors
                            if getattr(issue, 'code', None) == "typescript_syntax_error"
                            and getattr(issue, 'language', None) == "typescript"
                        ]
                        if ts_syntax_issues:
                            from collections import defaultdict
                            ts_issues_by_file = defaultdict(list)
                            for issue in ts_syntax_issues:
                                ts_issues_by_file[issue.file_path].append(issue)
                            for file_path, file_issues in ts_issues_by_file.items():
                                self.feedback_loop.add_ts_syntax_error(
                                    file_path=file_path,
                                    errors=[i.message for i in file_issues],
                                    error_lines=[i.line for i in file_issues],
                                )
                            logger.info(f"[PIPELINE] Routing {len(ts_syntax_issues)} TS syntax errors through dedicated feedback channel")

                        # === Route Go syntax errors through dedicated feedback channel ===
                        go_syntax_issues = [
                            issue for issue in blocking_errors
                            if getattr(issue, 'code', None) == "go_syntax_error"
                            and getattr(issue, 'language', None) == "go"
                        ]
                        if go_syntax_issues:
                            from collections import defaultdict
                            go_issues_by_file = defaultdict(list)
                            for issue in go_syntax_issues:
                                go_issues_by_file[issue.file_path].append(issue)
                            for file_path, file_issues in go_issues_by_file.items():
                                self.feedback_loop.add_go_syntax_error(
                                    file_path=file_path,
                                    errors=[i.message for i in file_issues],
                                    error_lines=[i.line for i in file_issues],
                                )
                            logger.info(f"[PIPELINE] Routing {len(go_syntax_issues)} Go syntax errors through dedicated feedback channel")
                        
                        
                        # === Route TSX syntax errors through dedicated feedback channel ===
                        tsx_syntax_issues = [
                            issue for issue in blocking_errors
                            if getattr(issue, 'code', None) == "tsx_syntax_error"
                            and getattr(issue, 'language', None) == "tsx"
                        ]
                        if tsx_syntax_issues:
                            from collections import defaultdict
                            tsx_issues_by_file = defaultdict(list)
                            for issue in tsx_syntax_issues:
                                tsx_issues_by_file[issue.file_path].append(issue)
                            for file_path, file_issues in tsx_issues_by_file.items():
                                self.feedback_loop.add_ts_syntax_error(
                                    file_path=file_path,
                                    errors=[i.message for i in file_issues],
                                    error_lines=[i.line for i in file_issues],
                                )
                            logger.info(f"[PIPELINE] Routing {len(tsx_syntax_issues)} TSX syntax errors through dedicated feedback channel")                            
                        
                        
                        feedback_msg = self._format_errors_for_orchestrator(blocking_errors, code_blocks)
                        
                        working_history.append({
                            "role": "user",
                            "content": feedback_msg,
                        })
                        
                        # Записываем в feedback loop
                        self.feedback_loop.add_validation_errors(validation_result.to_dict())
                        self.feedback_loop.record_orchestrator_revision(
                            reason=f"Validation failed: {len(blocking_errors)} blocking errors",
                            previous_instruction=self._pending_orchestrator_instruction or "",
                            new_instruction="[pending - next iteration]",
                        )
                        
                        logger.warning(
                            f"Iteration {iteration}: Validation failed with {len(blocking_errors)} errors, "
                            f"returning to Orchestrator"
                        )
                        
                        # Возврат к Оркестратору — следующая итерация цикла
                        continue
                
                # ==============================================================
                # STEP 5: AI VALIDATION
                # ==============================================================
                self._notify_stage("AI_VALIDATION", "AI Validator проверяет соответствие задаче...", None)
                
                try:
                    ai_result = await self._run_ai_validation(
                        user_request=self._pending_user_request,
                        instruction=orchestrator_result.instruction,
                        code_blocks=code_blocks,
                    )
                    vlog.log_ai_validation(ai_result)
                    
                    # === Trace: AI validation ===
                    trace.set_ai_validation(
                        approved=ai_result.approved,
                        confidence=ai_result.confidence,
                        verdict=ai_result.verdict,
                        issues=ai_result.critical_issues,
                    )
                except Exception as e:
                    vlog.log_error("AI_VALIDATION", e)
                    result.errors.append(f"AI Validation error: {e}")
                    result.status = PipelineStatus.FAILED
                    result.duration_ms = (time.time() - start_time) * 1000
                    return result
                
                result.ai_validation_result = ai_result.to_dict()
                
                self._notify_stage("AI_VALIDATION",
                    "✅ ОДОБРЕНО" if ai_result.approved else "❌ ОТКЛОНЕНО",
                    {
                        "approved": ai_result.approved,
                        "confidence": ai_result.confidence,
                        "verdict": ai_result.verdict,
                        "critical_issues": ai_result.critical_issues,
                    }
                )
                
                # ==============================================================
                # ==============================================================
                # STEP 5.5: ORCHESTRATOR DECISION (if AI rejected)
                # ==============================================================
                
                # === ПРОВЕРКА НА PARSE ERROR ===
                if ai_result.parse_error:
                    logger.warning(
                        f"AI Validator had parse error: {ai_result.parse_error}. "
                        f"Skipping orchestrator decision, proceeding to tests."
                    )
                    self._notify_stage(
                        "AI_VALIDATION", 
                        "⚠️ Валидатор не смог сформировать ответ — переходим к тестам",
                        {
                            "parse_error": ai_result.parse_error,
                            "raw_response_preview": ai_result.raw_response[:200] if ai_result.raw_response else "",
                        }
                    )
                
                elif not ai_result.approved:
                    logger.info("AI Validator rejected code, asking Orchestrator for decision")
                    self._notify_stage("FEEDBACK", "Отправка критики AI Validator Оркестратору...", None)
                    
                    # Orchestrator decides: ACCEPT (revise) or OVERRIDE (disagree)
                    try:
                        orchestrator_decision = await self._get_orchestrator_decision_on_ai_feedback(
                            ai_result=ai_result,
                            code_blocks=code_blocks,
                            working_history=working_history,
                        )
                    except Exception as e:
                        logger.error(f"Orchestrator decision error: {e}")
                        orchestrator_decision = OrchestratorFeedbackDecision(
                            decision="OVERRIDE",
                            reasoning=f"Error getting decision: {e}. Proceeding to tests.",
                        )
                    
                    result.orchestrator_decision = orchestrator_decision
                    
                    # === Trace: orchestrator decision ===
                    trace.set_orchestrator_decision(
                        orchestrator_decision.decision,
                        orchestrator_decision.reasoning,
                    )
                    
                    self._notify_stage("ORCHESTRATOR_DECISION",
                        f"Решение Оркестратора: {orchestrator_decision.decision}",
                        {
                            "decision": orchestrator_decision.decision,
                            "reasoning": orchestrator_decision.reasoning,
                        }
                    )
                    
                    # === ACCEPT: Оркестратор СОГЛАСЕН с валидатором ===
                    if orchestrator_decision.decision == "ACCEPT":
                        logger.info("Orchestrator accepts AI Validator feedback, looping back")
                        
                        # Include generated code in feedback
                        feedback_msg = self._format_ai_validator_feedback(ai_result, code_blocks)
                        working_history.append({
                            "role": "user",
                            "content": feedback_msg,
                        })
                        
                        self.feedback_loop.add_validator_feedback(
                            approved=ai_result.approved,
                            confidence=ai_result.confidence,
                            verdict=ai_result.verdict,
                            critical_issues=ai_result.critical_issues,
                            model_used=ai_result.model_used,
                        )
                        
                        # Continue to next iteration
                        continue
                    
                    # === OVERRIDE: Оркестратор НЕ СОГЛАСЕН с валидатором ===
                    elif orchestrator_decision.decision == "OVERRIDE":
                        logger.info("Orchestrator wants to override AI Validator")
                        # ══════════════════════════════════════════════════════════
                        # FIX: Добавлен callback к пользователю (как в process_request)
                        # ══════════════════════════════════════════════════════════
                        if self._on_user_decision:
                            user_choice = await self._on_user_decision(
                                "orchestrator_override",
                                {
                                    "ai_result": ai_result.to_dict(),
                                    "orchestrator_reasoning": orchestrator_decision.reasoning,
                                    "code_blocks": [
                                        {"file": b.file_path, "mode": b.mode}
                                        for b in code_blocks
                                    ],
                                }
                            )
                            logger.info(f"User decision on override (feedback_cycle): {user_choice}")

                            if user_choice == "cancel":
                                await self.discard_pending_changes()
                                result.status = PipelineStatus.CANCELLED
                                result.errors.append("User cancelled request after orchestrator override")
                                result.duration_ms = (time.time() - start_time) * 1000
                                return result

                            elif user_choice == "force_fix":
                                # Пользователь считает критику обоснованной — заставляем исправить
                                feedback_msg = self._format_ai_validator_feedback(ai_result, code_blocks)
                                working_history.append({
                                    "role": "user",
                                    "content": f"[USER OVERRIDE - MUST FIX]\n{feedback_msg}",
                                })
                                continue  # ← Возврат к Оркестратору

                            elif user_choice == "proceed":
                                logger.info("User trusts Orchestrator override, proceeding to tests")
                                self.feedback_loop.validator_overrides_count += 1

                            else:
                                logger.warning(f"Unknown user choice: {user_choice}, proceeding to tests")
                                self.feedback_loop.validator_overrides_count += 1
                        else:
                            logger.info("No user decision callback in feedback_cycle, auto-proceeding")
                            self.feedback_loop.validator_overrides_count += 1
                        # ══════════════════════════════════════════════════════════
                    
                    else:
                        logger.warning(
                            f"Unknown orchestrator decision: {orchestrator_decision.decision}, "
                            f"proceeding to tests"
                        )
                        self.feedback_loop.validator_overrides_count += 1
                
                # ==============================================================
                # STEP 6: TESTS + RUNTIME
                # ==============================================================
                self._update_status(PipelineStatus.VALIDATING, "Running tests...")
                self._notify_stage("TESTS", "Запуск тестов и runtime проверок...", None)
                
                try:
                    validation_with_tests = await self._run_validation(include_tests=True)
                    vlog.log_validation("WITH_TESTS", validation_with_tests)
                    
                    # === Trace: runtime results + tests ===
                    _trace_runtime_skipped = getattr(validation_with_tests, 'runtime_files_skipped', 0)
                    if _trace_runtime_skipped == 0 and validation_with_tests.runtime_test_summary:
                        _results_list = validation_with_tests.runtime_test_summary.get("results", [])
                        _trace_runtime_skipped = sum(1 for r in _results_list if r.get("status") == "skipped")
                    
                    trace.set_runtime_results(
                        files_checked=validation_with_tests.runtime_files_checked,
                        files_passed=validation_with_tests.runtime_files_passed,
                        files_failed=validation_with_tests.runtime_files_failed,
                        files_skipped=_trace_runtime_skipped,
                        summary=validation_with_tests.runtime_test_summary,
                    )
                    _trace_test_errors = [
                        i for i in validation_with_tests.issues
                        if i.level == ValidationLevel.TESTS and i.severity == IssueSeverity.ERROR
                    ]
                    trace.set_tests(
                        passed=(
                            (validation_with_tests.tests_failed == 0 and validation_with_tests.tests_run > 0)
                            or (validation_with_tests.tests_run == 0 and validation_with_tests.runtime_files_failed == 0)
                        ),
                        output=(
                            f"pytest: {validation_with_tests.tests_passed}/{validation_with_tests.tests_run}, "
                            f"runtime: {validation_with_tests.runtime_files_passed}/{validation_with_tests.runtime_files_checked}"
                        ),
                        failed=[i.message for i in _trace_test_errors][:10] if _trace_test_errors else [],
                    )
                except Exception as e:
                    vlog.log_error("TESTS", e)
                    result.errors.append(f"Tests error: {e}")
                    result.status = PipelineStatus.FAILED
                    result.duration_ms = (time.time() - start_time) * 1000
                    return result
                
                result.validation_result = validation_with_tests.to_dict()
                
                if self._on_validation:
                    self._on_validation(validation_with_tests.to_dict())
                
                # === NEW: Notify RUNTIME results separately ===
                runtime_skipped = getattr(validation_with_tests, 'runtime_files_skipped', 0)
                if runtime_skipped == 0 and validation_with_tests.runtime_test_summary:
                    results_list = validation_with_tests.runtime_test_summary.get("results", [])
                    runtime_skipped = sum(1 for r in results_list if r.get("status") == "skipped")
                
                # Build failures list for display
                runtime_failures = []
                if validation_with_tests.runtime_test_summary:
                    for r in validation_with_tests.runtime_test_summary.get("results", []):
                        if r.get("status") in ("failed", "error", "timeout"):
                            runtime_failures.append({
                                "file_path": r.get("file_path", "?"),
                                "message": r.get("message", "")[:100],
                                "status": r.get("status"),
                            })
                
                self._notify_stage("RUNTIME", "Результаты runtime тестирования", {
                    "files_checked": validation_with_tests.runtime_files_checked,
                    "files_passed": validation_with_tests.runtime_files_passed,
                    "files_failed": validation_with_tests.runtime_files_failed,
                    "files_skipped": runtime_skipped,
                    "success": validation_with_tests.runtime_files_failed == 0,
                    "failures": runtime_failures[:5],
                    "skipped_reasons": _count_skipped_reasons(validation_with_tests.runtime_test_summary),
                })
                
                # ==============================================================
                # STEP 6.5: CHECK TEST AND RUNTIME RESULTS
                # ==============================================================
                test_errors = [
                    i for i in validation_with_tests.issues 
                    if i.level == ValidationLevel.TESTS and i.severity == IssueSeverity.ERROR
                ]
                runtime_errors = [
                    i for i in validation_with_tests.issues 
                    if i.level == ValidationLevel.RUNTIME and i.severity == IssueSeverity.ERROR
                ]
                
                all_blocking_errors = test_errors + runtime_errors
                
                tests_expected_but_not_run = (
                    validation_with_tests.tests_run == 0 
                    and len(getattr(validation_with_tests, 'test_files_found', [])) > 0
                )
                
                if all_blocking_errors or tests_expected_but_not_run:
                    error_details = []
                    
                    if test_errors:
                        error_details.append(f"{len(test_errors)} test failures")
                    if runtime_errors:
                        error_details.append(f"{len(runtime_errors)} runtime errors")
                    if tests_expected_but_not_run:
                        error_details.append("tests found but not executed")
                    
                    self._notify_stage(
                        "TESTS", 
                        f"❌ Ошибки: {', '.join(error_details)}", 
                        {
                            "success": False,
                            "test_failures": len(test_errors),
                            "runtime_errors": len(runtime_errors),
                            "tests_run": validation_with_tests.tests_run,
                            "tests_passed": validation_with_tests.tests_passed,
                            "tests_failed": validation_with_tests.tests_failed,
                            "test_files_found": len(getattr(validation_with_tests, 'test_files_found', [])),
                            "runtime_files_checked": validation_with_tests.runtime_files_checked,
                            "runtime_files_passed": validation_with_tests.runtime_files_passed,
                            "runtime_files_failed": validation_with_tests.runtime_files_failed,
                            "runtime_failures": runtime_failures[:5],
                        }
                    )
                    
                    # Include generated code in test feedback
                    feedback_msg = self._format_test_errors_for_orchestrator(
                        test_errors=test_errors,
                        runtime_errors=runtime_errors,
                        validation_result=validation_with_tests,
                        code_blocks=code_blocks,
                    )
                    
                    working_history.append({
                        "role": "user",
                        "content": feedback_msg,
                    })
                    
                    self.feedback_loop.add_test_failures({
                        "test_errors": [e.to_dict() for e in test_errors],
                        "runtime_errors": [e.to_dict() for e in runtime_errors],
                        "tests_run": validation_with_tests.tests_run,
                        "tests_passed": validation_with_tests.tests_passed,
                        "tests_failed": validation_with_tests.tests_failed,
                        "runtime_checked": validation_with_tests.runtime_files_checked,
                        "runtime_passed": validation_with_tests.runtime_files_passed,
                        "runtime_failed": validation_with_tests.runtime_files_failed,
                    })
                    
                    self.feedback_loop.record_orchestrator_revision(
                        reason=f"Tests/Runtime failed: {len(test_errors)} test errors, {len(runtime_errors)} runtime errors",
                        previous_instruction=self._pending_orchestrator_instruction,
                        new_instruction="[pending - next iteration]",
                    )
                    
                    logger.warning(
                        f"Iteration {iteration}: Tests/Runtime failed, returning to Orchestrator. "
                        f"Test errors: {len(test_errors)}, Runtime errors: {len(runtime_errors)}"
                    )
                    
                    continue
                
                # === SUCCESS — тесты прошли ===
                self._notify_stage(
                    "TESTS", 
                    f"✅ Тесты пройдены", 
                    {
                        "success": True,
                        "tests_run": validation_with_tests.tests_run,
                        "tests_passed": validation_with_tests.tests_passed,
                        "tests_failed": validation_with_tests.tests_failed,
                        "test_files_found": len(getattr(validation_with_tests, 'test_files_found', [])),
                        "runtime_files_checked": validation_with_tests.runtime_files_checked,
                        "runtime_files_passed": validation_with_tests.runtime_files_passed,
                        "runtime_files_failed": validation_with_tests.runtime_files_failed,
                        "runtime_files_skipped": runtime_skipped,
                    }
                )
                
                logger.info(
                    f"Iteration {iteration}: All tests passed "
                    f"(pytest: {validation_with_tests.tests_passed}/{validation_with_tests.tests_run}, "
                    f"runtime: {validation_with_tests.runtime_files_passed}/{validation_with_tests.runtime_files_checked})"
                )
                
                # ==============================================================
                # STEP 7: SUCCESS - PREPARE FOR USER CONFIRMATION
                # ==============================================================
                self._update_status(PipelineStatus.AWAITING_CONFIRMATION, "Ready for your review")
                
                self._pending_changes = await self._build_pending_changes(
                    code_blocks=result.code_blocks,
                    validation_passed=validation_with_tests.success,
                    ai_validation_passed=ai_result.approved if ai_result else True,
                )
                
                result.pending_changes = self._pending_changes
                result.diffs = self.vfs.get_all_diffs()
                
                # === Accumulation from VFS (source of truth) ===
                self._accumulate_result_from_vfs(
                    result,
                    blocks_by_file,
                    validation_with_tests.success,
                    ai_result.approved if ai_result else True,
                )
                trace_accumulated = True
                
                result.success = True
                result.feedback_iterations = iteration
                
                # Build runtime summary for COMPLETE stage
                runtime_summary_for_complete = {
                    "checked": validation_with_tests.runtime_files_checked,
                    "passed": validation_with_tests.runtime_files_passed,
                    "failed": validation_with_tests.runtime_files_failed,
                    "skipped": runtime_skipped,
                }
                
                tests_summary_for_complete = {
                    "run": validation_with_tests.tests_run,
                    "passed": validation_with_tests.tests_passed,
                    "failed": validation_with_tests.tests_failed,
                }
                
                self._notify_stage("COMPLETE", f"✅ Готово! {len(self._pending_changes)} файл(ов) к изменению", {
                    "files": [c.file_path for c in self._pending_changes],
                    "iterations": iteration,
                    "duration_ms": (time.time() - start_time) * 1000,
                    "runtime_summary": runtime_summary_for_complete,
                    "tests_summary": tests_summary_for_complete,
                })
                
                result.duration_ms = (time.time() - start_time) * 1000
                vlog.log_complete(result.success, result.duration_ms)
                
                return result
            
            # ==============================================================
            # MAX ITERATIONS REACHED (outside while loop)
            # ==============================================================
            result.status = PipelineStatus.FAILED

            # === LIMIT-RECOVERY HOOK (run_feedback_cycle max iterations) ===
            # Deterministic: never raises, never calls an LLM.
            if "get_emergency_manager" not in locals():
                try:
                    from app.services.emergency_recovery import get_emergency_manager
                    _fb_limit_resolution = await get_emergency_manager().handle_limit_reached(
                        limit_type="iterations",
                        current_value=self.MAX_FEEDBACK_ITERATIONS,
                        max_value=self.MAX_FEEDBACK_ITERATIONS,
                        agent_role="pipeline",
                        messages=working_history,
                        vfs=self.vfs,
                        history=history,
                        thread_id=self.thread_id,
                        history_manager=self.history_manager,
                        project_dir=self.project_dir,
                    )
                    if _fb_limit_resolution is not None and getattr(_fb_limit_resolution, "action", "") == "extra_quota":
                        _fb_extra = getattr(_fb_limit_resolution, "extra_iterations", 0) or 5
                        self.MAX_FEEDBACK_ITERATIONS += _fb_extra
                        if self.feedback_loop is not None:
                            try:
                                self.feedback_loop.max_orchestrator_revisions = (
                                    getattr(self.feedback_loop, "max_orchestrator_revisions", 0)
                                    + _fb_extra
                                )
                                self.feedback_loop.max_validator_retries = (
                                    getattr(self.feedback_loop, "max_validator_retries", 0)
                                    + _fb_extra
                                )
                            except Exception:
                                pass
                        return await self.run_feedback_cycle(
                            user_feedback=user_feedback,
                            history=working_history,
                            on_user_decision=on_user_decision,
                        )
                    elif _fb_limit_resolution is not None and getattr(_fb_limit_resolution, "action", "") == "end_session":
                        try:
                            from app.services.emergency_recovery import save_emergency_snapshot
                            save_emergency_snapshot(
                                messages=working_history,
                                history=history,
                                vfs=self.vfs,
                                thread_id=self.thread_id,
                                history_manager=self.history_manager,
                                project_dir=self.project_dir,
                            )
                        except Exception as _snap_err:
                            logger.debug(f"run_feedback_cycle end_session snapshot failed: {_snap_err}")
                        self._clear_vfs_on_terminal_failure()
                except Exception as _emergency_err:
                    logger.warning(f"run_feedback_cycle emergency hook failed: {_emergency_err}")
            result.errors.append(f"Max iterations ({self.MAX_FEEDBACK_ITERATIONS}) reached without success")
            result.duration_ms = (time.time() - start_time) * 1000
            vlog.log_complete(False, result.duration_ms)
            
            return result
        finally:
            # === Trace finalization: always close the trace at most once ===
            try:
                duration_ms = (time.time() - start_time) * 1000
                
                if not trace_accumulated:
                    # Existing staged changes must not vanish from result/TUI on failure
                    self._accumulate_result_from_vfs(result, blocks_by_file, False, False)
                
                # Single-shot error annotation before complete (never overwrite existing)
                if not result.success:
                    current_error = getattr(trace.trace, "error_message", "")
                    if not current_error and result.errors:
                        trace.set_error("; ".join(str(e) for e in result.errors[:5]))
                
                trace.complete(
                    success=bool(result.success),
                    status=str(getattr(result.status, "value", result.status)),
                    duration_ms=duration_ms,
                )
            except Exception as _trace_cleanup_err:
                logger.warning(f"run_feedback_cycle: trace cleanup failed: {_trace_cleanup_err}")


    async def _request_instruction_fix(
        self,
        user_request: str,
        history: List[Dict[str, str]],
        error: str,
        feedback: Optional[Dict[str, str]] = None,
    ) -> str:
        """
        Request Orchestrator to fix instruction based on error.
        
        Returns:
            New instruction
        """
        enhanced_history = history.copy()
        
        # Add error as feedback
        feedback_text = f"[ERROR - MUST FIX]\n\n{error}"
        
        if feedback:
            if feedback.get("validator_feedback"):
                feedback_text += f"\n\n[VALIDATOR FEEDBACK]\n{feedback['validator_feedback']}"
            if feedback.get("validation_errors"):
                feedback_text += f"\n\n[VALIDATION ERRORS]\n{feedback['validation_errors']}"
        
        enhanced_history.append({
            "role": "user",
            "content": feedback_text + "\n\nPlease provide a revised instruction to fix these issues.",
        })
        
        # Re-run orchestrator
        orchestrator_result = await self._run_orchestrator(
            user_request=user_request,
            history=enhanced_history,
            orchestrator_model=self._orchestrator_model,
        )
        
        return orchestrator_result.instruction

    async def _get_orchestrator_decision(
        self,
        user_request: str,
        history: List[Dict[str, str]],
        ai_result: 'AIValidationResult',
    ) -> OrchestratorFeedbackDecision:
        """
        Ask Orchestrator to decide on AI Validator feedback.
        
        Returns:
            OrchestratorFeedbackDecision with ACCEPT or OVERRIDE
        """
        feedback = self.feedback_loop.get_feedback_for_orchestrator()
        
        enhanced_history = history.copy()
        enhanced_history.append({
            "role": "user",
            "content": f"""[VALIDATOR FEEDBACK]

{feedback.get('validator_feedback', ai_result.verdict)}

Please analyze this feedback and decide:
1. If you AGREE with the validator's critique → respond with **My decision:** ACCEPT and provide revised instruction
2. If you DISAGREE with the validator → respond with **My decision:** OVERRIDE and explain why the code is actually correct

Remember: You can override the validator if you believe the critique is incorrect.""",
        })
        
        orchestrator_result = await self._run_orchestrator(
            user_request=user_request,
            history=enhanced_history,
            orchestrator_model=self._orchestrator_model,
        )
        
        return self._parse_orchestrator_feedback_decision(orchestrator_result.raw_response)    
    
    
    def _notify_stage(self, stage: str, message: str, details: Optional[Dict[str, Any]] = None):
        """NEW: Notify about pipeline stage."""
        logger.info(f"[PIPELINE:{stage}] {message}")
        if self._on_stage:
            try:
                self._on_stage(stage, message, details)
            except Exception as e:
                logger.warning(f"Stage callback error: {e}")
    
    def _dict_to_validation_result(self, data: Dict[str, Any]) -> ValidationResult:
        """Convert dict to ValidationResult."""
        from app.services.change_validator import ValidationResult, ValidationLevel
        
        result = ValidationResult(
            success=data.get("success", False),
            checked_files=data.get("checked_files", []),
        )
        result.levels_passed = [ValidationLevel(l) for l in data.get("levels_passed", [])]
        result.levels_failed = [ValidationLevel(l) for l in data.get("levels_failed", [])]
        return result
                        
    # ========================================================================
    # APPLY / DISCARD
    # ========================================================================
    
    async def apply_pending_changes(self) -> ApplyResult:
        """
        Apply all pending changes to real files.
        
        This is called AFTER user confirmation.
        Creates backup before applying and records full change history.
        
        Returns:
            ApplyResult with success status and file lists
        """
        logger.info(f"apply_pending_changes: starting, pending_changes={len(self._pending_changes)}")
        logger.info(f"apply_pending_changes: VFS has_pending={self.vfs.has_pending_changes()}, staged={self.vfs.get_staged_files()}")
        
        # Проверяем наличие изменений
        if not self._pending_changes and not self.vfs.has_pending_changes():
            logger.warning("apply_pending_changes: No pending changes!")
            return ApplyResult(
                success=False,
                applied_files=[],
                created_files=[],
                errors=["No pending changes to apply"],
            )
        
        self._update_status(PipelineStatus.APPLYING, "Applying changes...")
        
        # === СОХРАНЯЕМ ОРИГИНАЛЬНОЕ СОДЕРЖИМОЕ ДО COMMIT ===
        # Это важно, потому что после commit_all файлы уже изменены
        original_contents: Dict[str, Optional[str]] = {}
        for change in self._pending_changes:
            original_contents[change.file_path] = self.vfs.read_file_original(change.file_path)
        
        # === СОЗДАЁМ СЕССИЮ БЭКАПА С ОПИСАНИЕМ ===
        backup_session_id = None
        if self.backup_manager:
            files_to_change = [c.file_path for c in self._pending_changes]
            description = f"Agent Mode: {len(files_to_change)} files"
            if self._pending_user_request:
                request_preview = self._pending_user_request[:50].replace('\n', ' ')
                description = f"{request_preview}... ({len(files_to_change)} files)"
            
            session = self.backup_manager.start_session(description=description)
            backup_session_id = session.session_id
            logger.info(f"apply_pending_changes: Started backup session {backup_session_id}")
        
        try:
            logger.info(f"apply_pending_changes: Calling vfs.commit_all")
            
            # Commit VFS changes with backup
            commit_result = await self.vfs.commit_all(
                backup_manager=self.backup_manager,
                history_manager=None,  # Мы сами запишем в историю с полными данными
                thread_id=self.thread_id,
                session_id=self.current_session_id,
            )
            
            logger.info(
                f"apply_pending_changes: VFS commit result: "
                f"success={commit_result.success}, "
                f"applied={commit_result.applied_files}, "
                f"created={commit_result.created_files}, "
                f"backups={list(commit_result.backups.keys())}, "
                f"errors={commit_result.errors}"
            )
            
            if commit_result.success:
                self._update_status(PipelineStatus.COMPLETED, "Changes applied!")
                
                applied_files = list(commit_result.applied_files)
                created_files = list(commit_result.created_files)
                
                # === RECONCILIATION: Восстановление не-Python файлов для UI ===
                # VFS может не сообщать о не-Python файлах в applied_files/created_files,
                # хотя физически они уже записаны на диск. Сверяем списки.
                reported = set(applied_files) | set(created_files)
                for change in self._pending_changes:
                    fp = change.file_path
                    if fp in reported:
                        continue
                    
                    # Проверяем, действительно ли файл записан на диск
                    disk_path = Path(self.project_dir) / fp
                    if not disk_path.exists():
                        continue
                        
                    # Определяем тип: новый файл или модификация
                    is_new = original_contents.get(fp) is None
                    if is_new:
                        created_files.append(fp)
                    else:
                        applied_files.append(fp)
                        
                    logger.info(f"Reconciled missing file in report: {fp} (created={is_new})")
                # === END RECONCILIATION ===                
                
                
                # === ЗАПИСЬ В ИСТОРИЮ С ПОЛНЫМИ ДАННЫМИ ===
                change_record_ids = []
                if self.history_manager and self.thread_id:
                    for change in self._pending_changes:
                        try:
                            # Получаем оригинальное содержимое (сохранили до commit)
                            original = original_contents.get(change.file_path)
                            
                            # Получаем путь к бэкапу
                            backup_path = commit_result.backups.get(change.file_path)
                            
                            # Определяем тип изменения
                            if hasattr(change.code_block, 'mode'):
                                change_type = change.code_block.mode.lower()
                                # Нормализуем тип для БД
                                if change_type in ('replace_file', 'create_file'):
                                    change_type = 'create' if original is None else 'modify'
                                elif change_type not in ('create', 'modify', 'delete'):
                                    change_type = 'modify'
                            else:
                                change_type = 'create' if original is None else 'modify'
                            
                            # Получаем новое содержимое
                            new_content = ""
                            if hasattr(change.code_block, 'code'):
                                new_content = change.code_block.code
                            
                            # Получаем статистику строк
                            lines_added = 0
                            lines_removed = 0
                            if change.modify_result:
                                lines_added = getattr(change.modify_result, 'lines_added', 0)
                                lines_removed = getattr(change.modify_result, 'lines_removed', 0)
                            
                            change_record = await self.history_manager.record_file_change(
                                thread_id=self.thread_id,
                                session_id=self.current_session_id or backup_session_id or "unknown",
                                file_path=change.file_path,
                                change_type=change_type,
                                original_content=original,
                                new_content=new_content,
                                backup_path=backup_path,
                                lines_added=lines_added,
                                lines_removed=lines_removed,
                                validation_passed=change.validation_passed,
                                metadata={
                                    "mode": change.code_block.mode if hasattr(change.code_block, 'mode') else None,
                                    "ai_validation_passed": change.ai_validation_passed,
                                    "user_request": self._pending_user_request[:200] if self._pending_user_request else None,
                                }
                            )
                            change_record_ids.append(change_record.id)
                            logger.debug(f"Recorded change: {change.file_path} -> {change_record.id}")
                            
                        except Exception as e:
                            logger.warning(f"Failed to record change in history for {change.file_path}: {e}")
                    
                    # Отмечаем все изменения как применённые
                    if change_record_ids:
                        await self.history_manager.mark_changes_applied(
                            change_record_ids, 
                            user_confirmed=True
                        )
                        logger.info(f"Marked {len(change_record_ids)} changes as applied")
                
                # Очищаем pending changes
                self._pending_changes = []
                
                logger.info(
                    f"apply_pending_changes: SUCCESS - "
                    f"applied {len(applied_files)}, created {len(created_files)}, "
                    f"recorded {len(change_record_ids)} changes in history"
                )
                
                return ApplyResult(
                    success=True,
                    applied_files=applied_files,
                    created_files=created_files,
                    errors=[],
                    backup_session_id=backup_session_id,
                )
            
            
            else:
                logger.error(f"apply_pending_changes: VFS commit FAILED: {commit_result.errors}")
                return ApplyResult(
                    success=False,
                    applied_files=[],
                    created_files=[],
                    errors=commit_result.errors,
                )
                
        except Exception as e:
            logger.error(f"apply_pending_changes: Exception: {e}", exc_info=True)
            return ApplyResult(
                success=False,
                applied_files=[],
                created_files=[],
                errors=[str(e)],
            )
        
        finally:
            # === ГАРАНТИРОВАННО ЗАВЕРШАЕМ СЕССИЮ БЭКАПА ===
            if self.backup_manager:
                session = self.backup_manager.end_session()
                if session:
                    logger.info(
                        f"apply_pending_changes: Ended backup session {session.session_id} "
                        f"with {len(session.backups)} backups"
                    )
          
          
                                    
    async def discard_pending_changes(self):
        """Discard all pending changes without applying"""
        self.vfs.discard_all()
        self._pending_changes = []
        self._update_status(PipelineStatus.CANCELLED, "Changes discarded")
        logger.info("Pending changes discarded")

    def _clear_vfs_on_terminal_failure(self) -> None:
        """Best-effort discard of the staged VFS tree on terminal failure.

        Clears ``self.vfs.discard_all()`` and empties ``self._pending_changes``
        then logs the action. Never raises into the caller.

        Critical constraints:
        - MUST NOT call ``self.vfs.reset_version_history()`` (version
          history is a separate contract verified by
          ``tests/test_session_file_versions.py``).
        - MUST NOT delete snapshot files.
        - MUST NOT clear or mutate ``working_history``, ``history``,
          ``self._pending_user_request``, ``self._pending_orchestrator_instruction``,
          ``self.thread_id``, ``self.history_manager`` or ``self.current_session_id``.

        Context/messages survive because they are persisted earlier by
        ``save_emergency_snapshot()`` (inside ``handle_exception``) and by
        ``HistoryManager``.
        """
        try:
            try:
                self.vfs.discard_all()
            except Exception as discard_err:
                logger.warning(
                    f"_clear_vfs_on_terminal_failure: vfs.discard_all failed: {discard_err}"
                )
            try:
                self._pending_changes = []
            except Exception:
                pass
            logger.info(
                "_clear_vfs_on_terminal_failure: VFS staged tree discarded and "
                "pending changes cleared"
            )
        except Exception as exc:
            logger.warning(f"_clear_vfs_on_terminal_failure failed: {exc}")

    async def run_tester(
            self,
            user_additional_input: str = "",
            tester_model: Optional[str] = None,
            tester_provider: Optional[str] = None,
            on_tool_call: Optional[Callable[[str, Dict[str, Any], str, bool], None]] = None,
            on_token: Optional[Callable[[str], None]] = None,
        ) -> Optional['TesterReport']:
            """
            Run the TesterAgent to independently verify the staged code changes.

            Creates a TesterAgent with read-only VFS access, runs it, stores the
            report, and returns it. The tester checks requirements compliance,
            compiles/runs code, and produces a structured verdict.

            Args:
                user_additional_input: Additional testing instructions from the user.
                tester_model: LLM model to use for testing (None = orchestrator model).
                tester_provider: Per-role provider for the tester (None = orchestrator provider).
                on_tool_call: Optional callback for real-time tool call streaming.

            Returns:
                TesterReport with original and translated reports, or None on error.
            """
            try:
                model = tester_model or self._orchestrator_model
                provider = tester_provider if tester_provider is not None else self._orchestrator_provider
                orchestrator_plan = getattr(self, '_prefilter_advice', '') or ''

                agent = TesterAgent(
                    project_dir=self.project_dir,
                    vfs=self.vfs,
                    project_index=self.project_index,
                    user_request=self._pending_user_request,
                    orchestrator_plan=orchestrator_plan,
                    tester_model=model,
                    tester_provider=provider,
                    user_additional_input=user_additional_input,
                    project_python_path=self._project_python_path,
                    on_tool_call=on_tool_call,
                    on_token=(on_token if on_token is not None else self._on_token),
                )

                self._tester_agent = agent

                # === Monkey-patch: перехватываем execute без изменения исходного класса ===
                from app.tools.tester_tool_executor import TesterToolExecutor
                _original_execute = TesterToolExecutor.execute

                def _streaming_execute(executor_self, tool_name, arguments):
                    result = _original_execute(executor_self, tool_name, arguments)
                    if on_tool_call:
                        success = not result.startswith("<!-- ERROR")
                        try:
                            on_tool_call(tool_name, arguments, result[:200], success)
                        except Exception:
                            pass
                    return result

                TesterToolExecutor.execute = _streaming_execute
                # =========================================================================

                try:
                    report = await agent.run()
                    self._tester_report = report
                    return report
                finally:
                    # Возвращаем оригинальный метод, чтобы не ломать ask_followup
                    TesterToolExecutor.execute = _original_execute


            except Exception as e:
                logger.error(f"run_tester failed: {e}", exc_info=True)
                return TesterReport(
                    original_report="",
                    translated_report="",
                    success=False,
                    error=str(e),
                )

    async def ask_tester_followup(self, user_question: str) -> Optional[dict]:
        """Forward a follow-up question to the TesterAgent.

        Args:
            user_question: The user's follow-up question text.

        Returns:
            Dict with response data from TesterAgent.ask_followup, or None if unavailable.
        """
        if self._tester_agent is None:
            return None
        try:
            result = await self._tester_agent.ask_followup(user_question)
            
            # === СИНХРОНИЗАЦИЯ СОСТОЯНИЯ ===
            # Если Тестировщик сгенерировал новый отчет в ходе ответа на уточнение,
            # обновляем внутреннее состояние pipeline, чтобы Оркестратор получил
            # именно этот новый отчет, а не устаревший первичный.
            if result and result.get("is_new_report") and result.get("new_report"):
                if self._tester_report:
                    self._tester_report.original_report = result["new_report"]
                    # Переводим новый отчет, чтобы translated_report также был актуален
                    try:
                        self._tester_report.translated_report = await translate_tester_report(result["new_report"])
                    except Exception as trans_err:
                        logger.warning(f"Failed to translate follow-up tester report: {trans_err}")
                        self._tester_report.translated_report = result["new_report"] # Fallback к оригиналу
            
            return result
        except Exception as e:
            logger.error(f"ask_tester_followup failed: {e}", exc_info=True)
            return None

    def cleanup_tester(self) -> None:
        """Clean up the TesterAgent resources and release references."""
        if self._tester_agent is not None:
            self._tester_agent.cleanup()
            self._tester_agent = None
    
    # ========================================================================
    # INTERNAL: ORCHESTRATOR
    # ========================================================================
    
    async def _run_orchestrator(
        self,
        user_request: str,
        history: List[Dict[str, str]],
        orchestrator_model: Optional[str] = None,
    ) -> OrchestratorResult:
        """
        Run Orchestrator to analyze request and generate instruction.
        
        Args:
            user_request: User's request text
            history: Conversation history
            orchestrator_model: Pre-selected model (если None, используется роутер)
        """
        from app.agents.router import route_request
        
        # Определяем модель: либо переданную, либо через роутер
        orchestrator_provider: Optional[str] = None
        if orchestrator_model:
            model = orchestrator_model
            # Per-role provider for fixed model (overrides selected_agent_provider)
            orchestrator_provider = self._orchestrator_provider
            logger.info(f"Pipeline: Using pre-selected model {cfg.get_model_display_name(model)} "
                        f"(provider: {orchestrator_provider})")
        else:
            routing = await route_request(user_request, self.project_index)
            model = routing.orchestrator_model
            orchestrator_provider = routing.orchestrator_provider
            logger.info(f"Pipeline: Router selected {cfg.get_model_display_name(model)} "
                    f"(complexity: {routing.complexity_level}, provider: {orchestrator_provider})")
        
        # Effective preferred provider: per-role (fixed model) or router's choice.
        # Falls back to selected_agent_provider only when neither is set (intermediate agents).
        effective_provider = orchestrator_provider or cfg.get_selected_agent_provider()
        
        # === ИСПРАВЛЕНИЕ: Загружаем compact_index.md вместо генерации JSON ===
        compact_index = _load_compact_index_md(self.project_dir)
        
        # Project map
        project_map = get_project_map_for_prompt(self.project_dir)
        
        # DEBUG: логируем размеры контекста
        compact_tokens = len(compact_index) // 4
        map_tokens = len(project_map) // 4
        logger.info(f"Context sizes: compact_index={compact_tokens} tokens, project_map={map_tokens} tokens")
        
        # [FIXED] Синхронный tool executor с callback-уведомлениями
        def tool_executor_with_callbacks(name: str, args: Dict) -> str:
            """
            Синхронный executor для инструментов.
            orchestrate_agent вызывает его синхронно, поэтому async здесь не нужен.
            
            UPDATED: Passes VFS to executor so read_file returns staged content.
            """
            from app.tools.tool_executor import ToolExecutor
            executor = ToolExecutor(
                project_dir=self.project_dir, 
                index=self.project_index,
                virtual_fs=self.vfs,  # NEW: Pass VFS for staged file access
            )
            result = executor.execute(name, args)
            
            # Уведомляем callback о вызове инструмента
            success = not result.startswith("<!-- ERROR")
            if self._on_tool_call:
                self._on_tool_call(name, args, result[:500], success)
            
            return result
        
        prefilter_advice = getattr(self, '_prefilter_advice', '') or ''
        
        # Run orchestrator
        result = await orchestrate_agent(
            user_query=user_request,
            selected_chunks=[],
            compact_index=compact_index,
            history=history,
            orchestrator_model=model,
            project_dir=self.project_dir,
            index=self.project_index,
            project_map=project_map,
            tool_executor=tool_executor_with_callbacks,
                prefilter_advice=prefilter_advice,
                preferred_provider=effective_provider,
                on_token=self._on_token,
            )
        
        # Report only the LAST thinking block, non-blocking.
        # Ранее: цикл по ВСЕМ tool_calls, каждый вызов on_thinking
        # блокировал на 20-54 сек (перевод). Теперь: только последний
        # блок, в фоновом потоке — пайплайн не ждёт.
        last_thinking = None
        for tc in result.tool_calls:
            if tc.thinking:
                last_thinking = tc.thinking
        if last_thinking and self._on_thinking:
            threading.Thread(
                target=self._on_thinking,
                args=(last_thinking,),
                daemon=True,
                name="thinking-display",
            ).start()

        return result    
    
    
    # ========================================================================
    # INTERNAL: CODE GENERATOR
    # ========================================================================
    
    async def _run_code_generator(
            self,
            instruction: str,
            target_file: Optional[str] = None,
            target_files: Optional[List[str]] = None,
        ) -> tuple[List[ParsedCodeBlock], str]:
            """
            Run Code Generator to produce code blocks with retry logic.
        
            If no blocks are found but the instruction requires code, 
            attempts a retry with a format reminder.
            """
            file_contents: Dict[str, str] = {}
        
            # Build list of files to read
            files_to_read: List[str] = []
        
            # 1. From explicit target_files
            if target_files:
                files_to_read.extend(target_files)
        
            # 2. From single target_file
            if target_file and target_file not in files_to_read:
                files_to_read.append(target_file)
        
            # 3. Extract additional files from instruction text
            extracted = self._extract_files_from_instruction(instruction)
            for f in extracted:
                if f not in files_to_read:
                    files_to_read.append(f)
        
            # 4. Add all staged files from VFS
            staged_files = self.vfs.get_staged_files()
            for staged_file in staged_files:
                if staged_file not in files_to_read:
                    files_to_read.append(staged_file)
        
            # Read all files
            for file_path in files_to_read:
                content = self.vfs.read_file(file_path)
                if content:
                    file_contents[file_path] = content
        
            logger.info(f"Code Generator: {len(file_contents)} file(s) in context: {list(file_contents.keys())}")
        
            # Initial call
            blocks, raw_response = await generate_code_agent_mode(
                            instruction=instruction,
                            file_contents=file_contents,
                            model=self._generator_model,
                            preferred_provider=self._generator_provider or cfg.get_selected_agent_provider(),
                            on_token=self._on_token,
                        )
        
            # NEW LOGIC: Retry if blocks are empty but instruction requires code
            if not blocks:
                if self._instruction_requires_code(instruction):
                    if raw_response:
                        logger.warning(f"Code Generator returned no blocks but instruction requires code. Raw response length: {len(raw_response)}. Attempting retry...")
                    
                        format_reminder = (
                            "[FORMAT REMINDER]\n\n"
                            "Your previous response was received but did not contain any CODE_BLOCK sections that could be parsed.\n\n"
                            "REQUIRED FORMAT (mandatory):\n"
                            "Each code change MUST be wrapped in exactly this structure:\n"
                            "```python\n"
                            "FILE: path/to/file.py\n"
                            "MODE: REPLACE_FILE | REPLACE_METHOD | INSERT_INTO_CLASS | PY REPLACE CLASS/FUNCTION | PY PATCH IN METHOD/FUNCTION | PY REPLACE IN METHOD/FUNCTION | PY_REPLACE_EXISTING | PY_INSERT_NEW\n"
                            "TARGET_CLASS: ClassName  (if applicable)\n"
                            "TARGET_METHOD: method_name  (if applicable)\n"
                            "[your code here]\n"
                            "```\n\n"
                            "Please rewrite your response using ONLY the CODE_BLOCK format above.\n"
                            "Do NOT include explanations outside the code blocks."
                        )
                    
                        retry_instruction = instruction + "\n\n" + format_reminder
                        blocks, raw_response = await generate_code_agent_mode(
                                                    instruction=retry_instruction,
                                                    file_contents=file_contents,
                                                    model=self._generator_model,
                                                    preferred_provider=self._generator_provider or cfg.get_selected_agent_provider(),
                                                    on_token=self._on_token,
                                                )
                    
                        if not blocks:
                            logger.error(f"Code Generator retry also returned no blocks. Instruction: {instruction[:100]}")
                    else:
                        # raw_response is empty - Generator crashed
                        print(f"\n[CODE GENERATOR ERROR] Generator failed to respond for instruction targeting: {instruction[:200]!r}...")
                        print(f"[CODE GENERATOR ERROR] This may indicate an API error, timeout, or model crash.")
                        print(f"[CODE GENERATOR ERROR] Check logs for details. Instruction preview: {instruction[:100]}")
                        return [], ""

            logger.info(f"Code Generator: produced {len(blocks)} code block(s) for files: {[b.file_path for b in blocks]}")
            return blocks, raw_response



    def _extract_files_from_instruction(self, instruction: str) -> List[str]:
        """
        Extract file paths mentioned in instruction for all supported languages.
    
        Parses patterns like:
        - FILE: path/to/file.py
        - `path/to/file.ts`
        - modify path/to/file.java
    
        Supported extensions: .py, .js, .jsx, .mjs, .ts, .tsx, .java, .go
        """
        import re
    
        files: List[str] = []
        seen: set = set()
    
        # Non-capturing group for supported file extensions
        ext = r'(?:\.py|\.js|\.jsx|\.mjs|\.ts|\.tsx|\.java|\.go)'
    
        patterns = [
            # Pattern 1: FILE: directive
            fr'FILE:\s*[`"]?([^`"\n\s]+{ext})[`"]?',
            # Pattern 2: backtick-quoted paths
            fr'`([^`\n]+{ext})`',
            # Pattern 3: action verbs before path (supports dots in directory names)
            fr'(?:modify|create|update|edit|change|in|to)\s+[`"]?([a-zA-Z0-9_/\\.-]+{ext})[`"]?',
        ]
    
        for pattern in patterns:
            for match in re.finditer(pattern, instruction, re.IGNORECASE):
                path = match.group(1).strip()
                if path not in seen:
                    seen.add(path)
                    files.append(path)
    
        return files

    def _instruction_requires_code(self, instruction: str) -> bool:
        """
        Check if the Orchestrator instruction implies code generation.
        """
        import re
        if not instruction:
            return False
            
        patterns = [
            r'\*\*SCOPE:\*\*',
            r'###\s*FILE:\s*`',
            r'####\s*ACTION:',
            r'### FILE:',
            r'\*\*Operation:\*\*',
        ]
        
        try:
            for pattern in patterns:
                if re.search(pattern, instruction):
                    return True
            return False
        except Exception as e:
            logger.warning(f"Error in _instruction_requires_code: {e}")
            return True

    def _ensure_parsers_ready(self, file_path: str) -> bool:
        """
        Check if the required parser for the file is available.
        Returns True if ready, False otherwise.
        """
        _, ext = os.path.splitext(file_path)
        ext = ext.lower()
        if ext == '.py':
            return self.ts_parser is not None
        elif ext in {'.java', '.js', '.jsx', '.ts', '.tsx', '.go', '.c', '.cpp', '.cs'}:
            return self.ml_parser is not None
        return True

    async def _stage_code_blocks(self, code_blocks: List[ParsedCodeBlock]) -> List[Dict[str, Any]]:
        """
        Stage code blocks using 3-pass validation with Atomic Rollback and Pre-check.
        """
        final_errors = []
        structural_queue = []
        dependency_queue = []
        broken_contents: dict = {}  # {block_idx: broken_file_content} — only for non-Python DIFF failures

        syntax_failure_origins: dict = {}  # {block_idx: (orig_error_type, orig_message)} — Python syntax failures deferred to Pass 2
        
        from app.services.virtual_fs import ChangeType
        from app.services.file_modifier import classify_staging_error

        _lang_map = {
                    '.py': 'python', '.java': 'java', '.js': 'javascript', '.jsx': 'jsx',
                    '.ts': 'typescript', '.tsx': 'tsx', '.go': 'go',
                    '.c': 'c', '.cpp': 'cpp', '.cs': 'c_sharp'
                }

        # --- PHASE 0: Pre-check file integrity ---
        logger.info(f"Phase 0: Checking integrity of {len(code_blocks)} target files")
        pre_corrupted_files: Dict[str, List[str]] = {}  # Map path -> list of error details
        unique_paths = {b.file_path for b in code_blocks}
        for path in unique_paths:
            content = self.vfs.read_file(path)
            if not content: continue
            
            is_pre_broken = False
            error_details = []
            
            if not self._ensure_parsers_ready(path):
                continue

            _, ext = os.path.splitext(path)
            lang_name = _lang_map.get(ext.lower(), 'unknown') if ext.lower() != '.py' else 'python'
            parser_obj = self.ts_parser if (ext.lower() == '.py') else self.ml_parser
            
            try:
                is_pre_broken, _, error_details = self._check_tree_structure_broken(
                    parser_obj, content, language=lang_name, file_path=path
                )
            except ValidationToolchainError:
                # Validation toolchain (pyright + ruff) is non-functional — propagate
                # so the specific error reaches the user instead of becoming a generic
                # "syntax error" that loops the pipeline.
                raise
            except Exception as e:
                logger.error(f"Phase 0 Validation crash for {path}: {e}")
                is_pre_broken = True
                error_details = [f"System error during integrity check: {str(e)}"]
            
            
            
            if is_pre_broken:
                msg = f"Phase 0: File {path} already corrupted. Details: {error_details}"
                logger.warning(msg)
                print(f"❌ [STAGING-PHASE-0] {msg}") # Output to terminal as per user instruction
                pre_corrupted_files[path] = error_details

        # --- PASS 1: Discovery ---
        logger.info(f"Starting Pass 1 (Discovery) for {len(code_blocks)} blocks")
        modified_files: set[str] = set()
        
        for block_idx, block in enumerate(code_blocks):
            try:
                # 1. State Capture
                current_change = self.vfs.get_change(block.file_path)
                backup_content = self.vfs.read_file(block.file_path)
                existing_content = backup_content or ""

                # 2. Phase 0 Guard: Hard-block corrupted files except for full REPLACE_FILE
                if block.file_path in pre_corrupted_files and block.mode != "REPLACE_FILE":
                    details = "; ".join(pre_corrupted_files[block.file_path])
                    logger.error(f"Phase 0 Guard: Block {block_idx+1} rejected due to pre-existing corruption in {block.file_path}. Details: {details}")
                    msg = f"File {block.file_path} is already broken (pre-existing corruption). Details: {details}. Fix its structure manually or use REPLACE_FILE mode."
                    msg += " MANDATORY: Use MODE: REPLACE_FILE to overwrite the entire file. Surgical edits CANNOT work on a broken file."
                    final_errors.append(self._format_staging_error(block, "PRE_EXISTING_CORRUPTION", msg, backup_content))
                    continue

                # 3. Parser readiness
                if not self._ensure_parsers_ready(block.file_path):
                    final_errors.append(self._format_staging_error(block, "STAGING_SYSTEM_ERROR", "Parser unavailable", backup_content))
                    continue

                # 4. Pre-process
                if block.code and '\t' in block.code:
                    block.code = block.code.replace('\t', '    ')

                print(f"📝 [DEBUG-CODE] Файл: {block.file_path} | Длина кода ИИ: {len(block.code or '')} символов")                
               
                # 5. Application attempt
                result = self.file_modifier.apply_code_block(existing_content, block)
                
                
                if result.success and result.new_content is not None:
                    final_content = result.new_content
                    
                    # === ОТЛАДКА 1: Проверка FileModifier ===
                    is_identical = (final_content.strip() == existing_content.strip())
                    print(f"🔍 [TRACE-STAGE] Файл: {block.file_path} | Режим: {block.mode}")
                    print(f"   Старый код: {len(existing_content)} символов")
                    print(f"   Новый код:  {len(final_content)} символов")
                    print(f"   Изменения есть: {not is_identical}")
                    if is_identical and block.mode == "REPLACE_FILE":
                        print(f"❌ [TRACE-STAGE] ВНИМАНИЕ! FileModifier вернул success, но код идентичен старому!")
                    # ==========================================

                    _, ext = os.path.splitext(block.file_path)                
                if result.success and result.new_content is not None:
                    # 6. Integrity validation [V18.20]
                    final_content = result.new_content
                    _, ext = os.path.splitext(block.file_path)
                    ext = ext.lower()
                    # [PLAN_SQL_EXCLUSION] Only validate if it's one of OUR languages
                    is_code_file = ext in self.file_modifier.SUPPORTED_CODE_EXTENSIONS
                    is_python = (ext == '.py')

                    is_broken = False
                    error_type = "NONE"
                    error_details = []

                    if is_code_file:
                        lang_name = _lang_map.get(ext, 'unknown') if not is_python else 'python'
                        parser_obj = self.ts_parser if is_python else self.ml_parser
                        
                        try:
                            # [V18.20] Only checks for SYNTAX_ERROR now
                            is_broken, error_type, error_details = self._check_tree_structure_broken(
                                parser_obj, final_content, block, language=lang_name,
                                file_path=block.file_path, baseline_content=existing_content
                            )
                        except Exception as e:
                            logger.error(f"Validation crashed: {e}")
                            is_broken = True
                            error_type = "SYSTEM_ERROR"
                            error_details = [f"Validation exception: {str(e)}"]

                    # 7. Classification and Routing [V18.20]
                    if is_broken:
                        # [ATOMIC-ROLLBACK] Revert VFS to backup immediately
                        self.vfs.stage_change(block.file_path, backup_content, current_change.change_type if current_change else ChangeType.MODIFY)
                        
                        # [V18.20] Any breakage after successful FileModifier application is a structural/syntax regression.
                        # These are routed to Pass 2 (AI Fixer).
                        structural_queue.append((block_idx, block, error_details))
                        print(f"🔧 [STAGING-P1] Block {block_idx+1} tree corruption ({error_type}). Rolling back and deferring to Pass 2 (AI Fixer)...")
                    else:
                        # [DEEP-INTEGRITY-OK] Commit change to VFS
                        change_type = ChangeType.CREATE if not backup_content else ChangeType.MODIFY
                        self.vfs.stage_change(block.file_path, final_content, change_type)
                        modified_files.add(block.file_path)
                        # [Point 5] Record success in feedback handler
                        self.feedback_loop.feedback_handler.add_successfully_staged_file(block.file_path)
                        print(f"✅ [STAGING-P1] Block {block_idx+1}/{len(code_blocks)} staged successfully: {block.file_path}")

                else:
                    # Application error
                    self.vfs.stage_change(block.file_path, backup_content, current_change.change_type if current_change else ChangeType.MODIFY)
                    err_type_obj = classify_staging_error(result.message, block.mode)
                    err_type = err_type_obj.value
                    is_python = block.file_path.endswith('.py')
                    
                    if err_type == "syntax_validation_failed" and is_python:
                        # Python syntax failures are ALSO deferred to Pass 2 (AI Fixer).
                        # Record the ORIGINAL classification so the terminal branch can
                        # restore the correct error type when double-fix fails.
                        raw_errors_str = result.message.split("Errors: ")[-1]
                        error_details = [e.strip() for e in raw_errors_str.split("; ") if e.strip()]
                        if not error_details:
                            error_details = [result.message]
                        if getattr(result, 'broken_content', None):
                            broken_contents[block_idx] = result.broken_content
                        syntax_failure_origins[block_idx] = ("SYNTAX_VALIDATION_FAILED", result.message)
                        structural_queue.append((block_idx, block, error_details))
                        print(f"🔧 [STAGING-P1] Block {block_idx+1} Python syntax validation failure. Rolling back and deferring to Pass 2 (AI Fixer)...")
                        continue
                    if err_type in ["class_not_found", "method_not_found", "function_not_found", "insert_pattern_not_found", "replace_pattern_not_found", "ambiguous_replace_pattern"]:
                        dependency_queue.append((block_idx, block, backup_content, current_change, result.message))                    
                    elif err_type == "syntax_validation_failed" and not is_python:
                        # ПЕРЕХВАТ: отправляем проваленный diff в Pass 2 (AI Fixer) ТОЛЬКО для не-Python!
                        # Parse concrete error lines from the message (strip the preamble)
                        raw_errors_str = result.message.split("Errors: ")[-1]
                        error_details = [e.strip() for e in raw_errors_str.split("; ") if e.strip()]
                        if not error_details:
                            error_details = [result.message]
                        # Store broken_content (merged file that failed validation) for AI fixer context
                        if getattr(result, 'broken_content', None):
                            broken_contents[block_idx] = result.broken_content
                        structural_queue.append((block_idx, block, error_details))
                        print(f"🔧 [STAGING-P1] Block {block_idx+1} DIFF tree corruption. Rolling back and deferring to Pass 2 (AI Fixer)...")
                    else:
                        final_errors.append(self._format_staging_error(block, err_type, result.message, backup_content))

            except Exception as e:
                logger.error(f"Pass 1 exception: {e}")
                try: self.vfs.stage_change(block.file_path, backup_content, current_change.change_type if current_change else ChangeType.MODIFY)
                except: pass
                final_errors.append(self._format_staging_error(block, "SYSTEM_ERROR", str(e), backup_content))

        # --- PASS 1 Results & Snapshots ---
        last_good_states: Dict[str, str] = {}
        for fp in modified_files:
            last_good_states[fp] = self.vfs.read_file(fp) or ""
        
        # --- PASS 2: Structural Repairs ---
        any_fixes_succeeded = False
        if structural_queue:
            logger.info(f"Starting Pass 2 (System Cascade) for {len(structural_queue)} deferred blocks")
            print(f"\n🔧 [STAGING] Starting Pass 2: System-controlled cascade A->B for {len(structural_queue)} blocks...")
            import copy
            
            # Model references
            from config.settings import cfg
            MODEL_A = cfg.MODEL_QWEN3_Coder_Next
            MODEL_B = cfg.MODEL_NORMAL

            for queue_item in structural_queue:
                block_idx, block, error_details = queue_item
                # [Partial Staging] Capture current state as backup for this specific fix attempt
                current_vfs_content = self.vfs.read_file(block.file_path) or ""
                if block.file_path not in last_good_states:
                    last_good_states[block.file_path] = current_vfs_content

                _, ext = os.path.splitext(block.file_path)
                is_python = (ext == '.py')
                lang_name = _lang_map.get(ext.lower(), 'unknown') if not is_python else 'python'
                
                
                parser_obj = self.ts_parser if is_python else self.ml_parser
                

                # 1. CREATE SNAPSHOT (state before THIS fix attempt)
                snapshot_content = current_vfs_content
                logger.info(f"Pass 2: Snapshot saved for {block.file_path} before cascade.")
                
                fixed_snippet = None
                attempt_model = None

                # 2. ATTEMPT A (Primary Model)
                print(f"🤖 [PASS 2-A] Attempting fix with Model A...")
                fixed_snippet = await self._attempt_ai_structure_fix(
                    block=block, existing_content=current_vfs_content,
                    error_details=error_details, language=lang_name,
                    ts_parser=parser_obj, target_model=MODEL_A,
                    broken_content=broken_contents.get(block_idx, None),
                )

                if fixed_snippet and fixed_snippet != block.code:
                    print(f"\n🤖 [DEBUG] Model A proposed code:\n{fixed_snippet}\n" + "-"*40)
                    temp_block = copy.copy(block)
                    temp_block.code = fixed_snippet
                    temp_res = self.file_modifier.apply_code_block(current_vfs_content, temp_block)
                    if temp_res.success and temp_res.new_content:
                        is_broken, _, _ = self._check_tree_structure_broken(parser_obj, temp_res.new_content, block, language=lang_name, file_path=block.file_path, baseline_content=current_vfs_content)
                        if not is_broken:
                            attempt_model = "A"
                            print(f"✅ [PASS 2-A] Model A validated.")
                        else:
                            print(f"⚠️ [PASS 2-A] Model A failed structural validation after application.")
                            fixed_snippet = None
                    else:
                        print(f"⚠️ [PASS 2-A] Model A failed to apply: {temp_res.message}")
                        fixed_snippet = None
                
                last_attempted_snippet = fixed_snippet or None

                # 3. IF A FAILED -> IMMEDIATE ROLLBACK & ATTEMPT B
                if fixed_snippet is None:
                    print(f"⚠️ [PASS 2-A] Model A failed. Rolling back to snapshot...")
                    self.vfs.stage_change(block.file_path, snapshot_content)
                    
                    print(f"🤖 [PASS 2-B] Attempting fix with Fallback Model B...")
                    fixed_snippet = await self._attempt_ai_structure_fix(
                        block=block, existing_content=snapshot_content,
                        error_details=error_details, language=lang_name,
                        ts_parser=parser_obj, target_model=MODEL_B,
                        broken_content=broken_contents.get(block_idx, None),
                    )

                    if fixed_snippet and fixed_snippet != block.code:
                        print(f"\n🤖 [DEBUG] Model B (Fallback) proposed code:\n{fixed_snippet}\n" + "-"*40)
                        temp_block = copy.copy(block)
                        temp_block.code = fixed_snippet
                        temp_res = self.file_modifier.apply_code_block(snapshot_content, temp_block)
                        if temp_res.success and temp_res.new_content:
                            is_broken, _, _ = self._check_tree_structure_broken(parser_obj, temp_res.new_content, block, language=lang_name, file_path=block.file_path, baseline_content=snapshot_content)
                            if not is_broken:
                                attempt_model = "B"
                                print(f"✅ [PASS 2-B] Model B validated.")
                            else:
                                print(f"⚠️ [PASS 2-B] Model B failed structural validation after application.")
                                fixed_snippet = None
                        else:
                            print(f"⚠️ [PASS 2-B] Model B failed to apply: {temp_res.message}")
                            fixed_snippet = None
                    
                    if fixed_snippet:
                        last_attempted_snippet = fixed_snippet

                    # 4. TERMINAL ROLLBACK TO LAST GOOD STATE IF B FAILS

                    if block_idx in syntax_failure_origins and fixed_snippet is None:
                        _origin_error_type, _origin_message = syntax_failure_origins[block_idx]
                        print(f"❌ [PASS 2-ORIGIN] Python-origin block {block_idx+1} failed both models. Terminal rollback with recorded {_origin_error_type}.")
                        self.vfs.stage_change(block.file_path, last_good_states.get(block.file_path, snapshot_content))
                        final_errors.append(self._format_staging_error(
                            block, _origin_error_type,
                            _origin_message + "\n\nBoth Model A and Model B failed structural validation.",
                            last_good_states.get(block.file_path, snapshot_content),
                            ai_fixed_code=last_attempted_snippet,
                            validation_errors=error_details
                        ))
                        continue
                    if fixed_snippet is None:
                        print(f"❌ [PASS 2-B] Model B failed. Rolling back to last stable version of {block.file_path}")
                        self.vfs.stage_change(block.file_path, last_good_states.get(block.file_path, snapshot_content))
                        final_errors.append(self._format_staging_error(
                            block, "AI_CASCADE_FAILED", 
                            "Both Model A and Model B failed structural validation.", 
                            last_good_states.get(block.file_path, snapshot_content),
                            ai_fixed_code=last_attempted_snippet,
                            validation_errors=error_details
                        ))
                        continue

                # 5. COMMIT SUCCESSFUL FIX & UPDATE LAST GOOD STATE
                if fixed_snippet and attempt_model:
                    repaired_block = copy.copy(block)
                    repaired_block.code = fixed_snippet
                    repair_apply_result = self.file_modifier.apply_code_block(snapshot_content, repaired_block)

                    if repair_apply_result.success and repair_apply_result.new_content:
                        final_vfs_content = repair_apply_result.new_content
                        is_broken_final, _, details_final = self._check_tree_structure_broken(
                            parser_obj, final_vfs_content, block, language=lang_name,
                            file_path=block.file_path, baseline_content=snapshot_content
                        )
                        
                        if not is_broken_final:
                            self.vfs.stage_change(block.file_path, final_vfs_content)
                            last_good_states[block.file_path] = final_vfs_content  # Update stable version
                            print(f"🔧 [STAGING-P2] Block {block_idx+1} REPAIRED and VALIDATED via {attempt_model}: {block.file_path}")
                            any_fixes_succeeded = True
                            modified_files.add(block.file_path)
                            # [Point 5] Record success in feedback handler
                            self.feedback_loop.feedback_handler.add_successfully_staged_file(block.file_path)
                        else:
                            print(f"❌ [STAGING-P2] Block {block_idx+1} AI fix ({attempt_model}) produced INVALID structure. Rolling back to stable.")
                            self.vfs.stage_change(block.file_path, last_good_states.get(block.file_path, snapshot_content))
                            final_errors.append(self._format_staging_error(
                                block, "SYNTAX_VALIDATION_FAILED", 
                                f"AI repair ({attempt_model}) resulted in broken structure during final application: {'; '.join(details_final)}", 
                                last_good_states.get(block.file_path, snapshot_content),
                                validation_errors=details_final
                            ))
                    else:
                        self.vfs.stage_change(block.file_path, last_good_states.get(block.file_path, snapshot_content))
                        final_errors.append(self._format_staging_error(block, "STRUCTURAL_APPLY_FAILED", "Failed to apply validated fix.", last_good_states.get(block.file_path, snapshot_content)))

        # --- PASS 3: Dependency Retry ---
        if dependency_queue:
            logger.info(f"Starting Pass 3 (Dependency Retry) for {len(dependency_queue)} deferred blocks")
            for block_idx, block, backup_content, current_change, first_err_msg in dependency_queue:
                if not any_fixes_succeeded:
                    logger.warning(f"Pass 3: Skipping retry for Block {block_idx+1} (no new successful fixes in Pass 2)")
                    final_errors.append(self._format_staging_error(block, classify_staging_error(first_err_msg, block.mode).value, first_err_msg, last_good_states.get(block.file_path, backup_content)))
                    continue

                logger.info(f"Pass 3: Retrying Block {block_idx+1} in {block.file_path} after Pass 2 fixes")
                try:
                    current_content = self.vfs.read_file(block.file_path) or ""
                    result = self.file_modifier.apply_code_block(current_content, block)
                    
                    if result.success and result.new_content is not None:
                        is_broken = False
                        if block.file_path.endswith('.py') and self.ts_parser:
                            is_broken, _, _ = self._check_tree_structure_broken(self.ts_parser, result.new_content, block, file_path=block.file_path, baseline_content=current_content)
                        elif self.ml_parser and self.ml_parser.is_supported(block.file_path):
                            _, ext = os.path.splitext(block.file_path)
                            lang_name = _lang_map.get(ext.lower(), 'unknown') if ext.lower() != '.py' else 'python'
                            is_val, _ = self.ml_parser.validate_syntax(result.new_content, lang_name)
                            is_broken = not is_val
                        
                        if not is_broken:
                            change_type = ChangeType.MODIFY if current_content else ChangeType.CREATE
                            self.vfs.stage_change(block.file_path, result.new_content, change_type)
                            last_good_states[block.file_path] = result.new_content
                            logger.info(f"Pass 3: Block {block_idx+1} staged successfully on retry.")
                            print(f"🔄 [STAGING-P3] Block {block_idx+1}/{len(code_blocks)} staged on retry: {block.file_path}")
                            modified_files.add(block.file_path)
                            # [Point 5] Record success in feedback handler
                            self.feedback_loop.feedback_handler.add_successfully_staged_file(block.file_path)
                        else:
                            self.vfs.stage_change(block.file_path, last_good_states.get(block.file_path, current_content))
                            final_errors.append(self._format_staging_error(block, "SYNTAX_VALIDATION_FAILED", "Structural break persists after dependency resolution", last_good_states.get(block.file_path, current_content)))
                    else:
                        final_errors.append(self._format_staging_error(block, classify_staging_error(result.message, block.mode).value, result.message, last_good_states.get(block.file_path, current_content)))
                except Exception as e:
                    logger.error(f"Pass 3: Exception during retry of block {block_idx+1}: {e}")
                    final_errors.append(self._format_staging_error(block, "SYSTEM_ERROR", str(e), last_good_states.get(block.file_path, "")))

        # [PARTIAL STAGING] Final report without global rollback (Point 3 & 5 of the plan)
        if final_errors and modified_files:
            print(f"⚠️ [STAGING] Partial success: {len(modified_files)} files staged, but {len(final_errors)} blocks failed. Keeping successful changes.")
            logger.warning(f"Partial staging: {len(final_errors)} errors remaining, but {len(modified_files)} files modified.")
        
        return final_errors

    def _format_staging_error(
        self, 
        block: 'ParsedCodeBlock', 
        error_type: str, 
        message: str, 
        backup_content: Optional[str], 
        ai_fixed_code: Optional[str] = None,
        ai_attempts: Optional[List[Dict[str, Any]]] = None,
        validation_errors: Optional[List[Any]] = None
    ) -> Dict[str, Any]:
        """Helper to format error according to the contract."""
        return {
            "type": error_type,
            "file_path": block.file_path,
            "mode": block.mode,
            "error": message,
            "full_code": block.code or "",
            "error_type": error_type,
            "target_class": getattr(block, 'target_class', None),
            "target_method": getattr(block, 'target_method', None),
            "target_function": getattr(block, 'target_function', None),
            "insert_after": getattr(block, 'insert_after', None),
            "insert_before": getattr(block, 'insert_before', None),
            "replace_pattern": getattr(block, 'replace_pattern', None),
            "replace_pattern_line": getattr(block, 'replace_pattern_line', None),  # ⭐ НОВОЕ
            "replace_pattern_line_end": getattr(block, 'replace_pattern_line_end', None),
            "ai_fixed_code": ai_fixed_code,
            "ai_attempts": ai_attempts or [],
            "validation_errors": validation_errors or [],
            "backup_content": backup_content,
        }

    def _add_staging_errors_to_feedback(self, apply_errors_data: List[Dict[str, Any]]) -> None:
        """
        Pass staging errors to FeedbackHandler with FULL context.
        
        This ensures the Orchestrator receives:
        - Correct error_type (not UNKNOWN)
        - Specific error message
        - Target information (class/method/function)
        - Validation errors
        - AI fix attempt context
        """
        for err_item in apply_errors_data:
            self.feedback_loop.feedback_handler.add_staging_error(
                file_path=err_item["file_path"],
                mode=err_item["mode"],
                error=err_item["error"],
                error_type=err_item.get("error_type"),
                target_class=err_item.get("target_class"),
                target_method=err_item.get("target_method"),
                target_function=err_item.get("target_function"),
                insert_after=err_item.get("insert_after"),
                insert_before=err_item.get("insert_before"),
                replace_pattern=err_item.get("replace_pattern"),

                replace_pattern_line=err_item.get("replace_pattern_line"),
                replace_pattern_line_end=err_item.get("replace_pattern_line_end"),
                full_code=err_item.get("full_code"),
                ai_fixed_code=err_item.get("ai_fixed_code"),
                validation_errors=err_item.get("validation_errors"),
            )

    def _extract_broken_snapshot_robust(self, block: ParsedCodeBlock, content: str) -> Optional[str]:
        """Helper to extract context around the block for the AI fixer."""
        try:
            lines = content.splitlines()
            if not lines: return None
            
            # Simple heuristic: find the insertion point
            ins_line = -1
            if block.insert_after and block.insert_after in content:
                for i, l in enumerate(lines):
                    if block.insert_after in l:
                        ins_line = i; break
            elif block.code:
                first = block.code.splitlines()[0].strip()
                if first:
                    for i, l in enumerate(lines):
                        if first in l:
                            ins_line = i; break
            
            if ins_line >= 0:
                start = max(0, ins_line - 20)
                end = min(len(lines), ins_line + 30)
                return "\n".join(lines[start:end])
        except:
            pass
        return None


    def _add_line_numbers(self, code: str, start_line: int = 1) -> str:
        """Helper to add line numbers to code blocks for better AI debugging."""
        if not code:
            return ""
        lines = code.splitlines()
        return "\n".join(f"{i+start_line:4d}: {line}" for i, line in enumerate(lines))

    
    
    async def _attempt_ai_structure_fix(
        self,
        block: 'ParsedCodeBlock',
        existing_content: str,
        error_details: list,
        language: str,
        ts_parser,
        target_model: Optional[str] = None,
        broken_content: Optional[str] = None,
    ) -> Optional[str]:
        """
        Pure function: extracts context and calls the syntax fixer.
        NO loops, NO validation, NO VFS application.
        Returns only the proposed fixed code snippet.
        """
        try:
            from app.services.syntax_fixer_agent import _call_syntax_fixer, extract_surrounding_context
            from pathlib import Path as _Path

            # Determine insertion line
            insertion_line = None
            content_lines = existing_content.splitlines()
            is_python = language.lower() == 'python'

            # FIRST: valid existing line hint (replace_pattern_line, honoring range)
            _hint_start = getattr(block, 'replace_pattern_line', None)
            _hint_end = getattr(block, 'replace_pattern_line_end', None)
            if _hint_start is not None and isinstance(_hint_start, int) and 1 <= _hint_start <= len(content_lines):
                if (_hint_end is not None and isinstance(_hint_end, int)
                        and _hint_end >= _hint_start and _hint_end <= len(content_lines)):
                    insertion_line = _hint_end - 1
                else:
                    insertion_line = _hint_start - 1

            # Fallback: textual search (FIRST NON-EMPTY pattern line only)
            if insertion_line is None:
                if block.insert_after is not None:
                    first_line = next((l.strip() for l in block.insert_after.splitlines() if l.strip()), None)
                    if first_line:
                        for i, line in enumerate(content_lines):
                            if first_line in line:
                                insertion_line = i + 1
                                break
                elif block.insert_before is not None:
                    first_line = next((l.strip() for l in block.insert_before.splitlines() if l.strip()), None)
                    if first_line:
                        for i, line in enumerate(content_lines):
                            if first_line in line:
                                insertion_line = i
                                break
                elif getattr(block, 'replace_pattern', None) is not None:
                    first_line = next((l.strip() for l in block.replace_pattern.splitlines() if l.strip()), None)
                    if first_line:
                        for i, line in enumerate(content_lines):
                            if first_line in line:
                                insertion_line = i
                                break
                elif getattr(block, 'code', None) is not None:
                    if not is_python:
                        first_line = next((l.strip() for l in block.code.splitlines() if l.strip()), None)
                        if first_line:
                            for i, line in enumerate(content_lines):
                                if first_line in line:
                                    insertion_line = i
                                    break

            # ----------------------------------------------------------------
            # CONTEXT BUILDING: non-Python gets broken_content-based context
            # ----------------------------------------------------------------
            if not is_python:
                # Use broken_content (merged file that failed) if available; else fall back to clean file
                base_content = broken_content if broken_content else existing_content
                base_lines = base_content.splitlines()
                surrounding_context = None

                # Priority 1: extract full target element (method/function/class) from broken file
                target_name = block.target_method or block.target_function or block.target_class
                target_type = "method" if block.target_method else ("class" if block.target_class else "function")
                if target_name and self.ml_parser:
                    try:
                        element = self.ml_parser.find_element(
                            base_content, language, target_name, element_type=target_type
                        )
                        if element:
                            surrounding_context = element.get('content', '')
                    except Exception:
                        surrounding_context = None

                # Priority 2: whole file if ≤ 15k tokens (~60k chars), else 500 lines around replace_pattern
                if not surrounding_context:
                    if len(base_content) <= 60000:
                        surrounding_context = base_content
                    else:
                        # Find replace_pattern line in broken content
                        anchor_line = insertion_line  # already computed above from existing_content
                        if anchor_line is None:
                            if getattr(block, 'replace_pattern', None):
                                first_line = next((l.strip() for l in block.replace_pattern.splitlines() if l.strip()), None)
                                if first_line:
                                    for i, line in enumerate(base_lines):
                                        if first_line in line:
                                            anchor_line = i
                                            break
                        if anchor_line is None:
                            anchor_line = len(base_lines) // 2
                        start = max(0, anchor_line - 500)
                        end = min(len(base_lines), anchor_line + 500)
                        surrounding_context = '\n'.join(base_lines[start:end])

                error_details_str = '; '.join(str(e) for e in error_details) if isinstance(error_details, list) else str(error_details)
                context_info = {
                    "mode": block.mode,
                    "target_name": target_name or "unknown",
                    "error_details": error_details_str,
                    "surrounding_context": surrounding_context or "",
                    "original_code": block.code,
                }
                return await _call_syntax_fixer(block.code, language, context_info, target_model=target_model)

            # ----------------------------------------------------------------
            # Python path — unchanged, uses extract_surrounding_context as before
            # ----------------------------------------------------------------
            context_result = extract_surrounding_context(
                file_content=existing_content,
                target_class=block.target_class,
                target_method=block.target_method,
                target_function=block.target_function,
                language=language,
                mode=block.mode,
                insertion_line=insertion_line,
            )
            surrounding_context = context_result.get("surrounding_context", "")

            # Build neutral context info
            error_details_str = '; '.join(str(e) for e in error_details) if isinstance(error_details, list) else str(error_details)
            context_info = {
                "mode": block.mode,
                "target_name": block.target_method or block.target_function or block.target_class or "unknown",
                "error_details": error_details_str,
                "surrounding_context": self._add_line_numbers(surrounding_context, insertion_line - 50 if insertion_line is not None else 1) if surrounding_context else "",
                "original_code": block.code,
            }

            # Call fixer (handles cascade or direct model call)
            return await _call_syntax_fixer(block.code, language, context_info, target_model=target_model)

        except Exception as e:
            logger.error(f"Error in _attempt_ai_structure_fix for {block.file_path}: {e}", exc_info=True)
            return None    
    
    def _check_tree_structure_broken(
        self,
        parser: Union['FaultTolerantParser', 'MultiLanguageParser'],
        content: str,
        block: Optional['ParsedCodeBlock'] = None,
        language: str = 'python',
        file_path: Optional[str] = None,
        baseline_content: Optional[str] = None,
    ) -> Tuple[bool, str, List[str]]:
        """
        Validates structural integrity with optional differential baseline filtering.

        For Python: runs pyright (PRIMARY) WITH FULL PROJECT CONTEXT by
        materializing the VFS (whole project + staged changes) into a temp
        directory, placing the checked `content` at its real relative path
        (`file_path`), and invoking `pyright --project <temp_root>`. This lets
        pyright resolve all `app.*` imports and apply `pyrightconfig.json`
        (which already restricts diagnostics to critical structural errors).
        Falls back to pycodestyle if pyright is unavailable.

        When `baseline_content` is provided and differs from `content`:
        - Runs pyright on baseline to build a signature set
        - Filters current diagnostics to exclude those already in baseline
        - Implements differential per-CODE-BLOCK validation

        For non-Python: uses Tree-sitter ERROR/MISSING nodes.

        Returns: (is_broken, error_type, details)
        """
        import os
        import json
        import shutil
        import tempfile
        import subprocess
        import re
        error_details = []
        is_python = (language.lower() == 'python')

        if is_python:
            # === TIER 1: СТРОГИЙ КОНТРОЛЬ СИНТАКСИСА (ast.parse) ===
            # Прогоняем итоговый контент через ast.parse ДО Pyright.
            # Pyright может "проглотить" поломанные отступы (fault tolerance),
            # ast.parse жестко ловит SyntaxError и IndentationError.
            try:
                import ast
                ast.parse(content)
            except SyntaxError as e:
                err_line = e.lineno if e.lineno else 0
                err_col = e.offset if e.offset else 0
                err_msg = e.msg if e.msg else "Invalid syntax"
                # Формат ошибки строго соответствует контракту Pyright:
                error_details.append(f"Line {err_line}:{err_col} - syntax: {err_msg}")
                logger.warning(f"ast.parse strictly caught syntax error: {err_msg} (line {err_line})")
                # Возвращаем ошибку немедленно, не запуская Pyright
                return True, "SYNTAX_ERROR", error_details

            temp_root = None
            try:
                # 1. Materialize the FULL project...            try:
                # 1. Materialize the FULL project (with VFS staged changes) so
                #    pyright sees every sibling module -> no false reportMissingImports.
                temp_root = self._materialize_vfs_for_pyright()

                # 2. Determine the target file's location inside the materialized tree.
                #    If file_path is known, overwrite that exact file with `content`
                #    (the version actually being validated). Otherwise create a temp
                #    module at the project root.
                if file_path:
                    rel_path = file_path.replace('\\', '/')
                    target_file = os.path.join(temp_root, *rel_path.split('/'))
                else:
                    target_file = os.path.join(temp_root, "__pyright_check__.py")

                os.makedirs(os.path.dirname(target_file), exist_ok=True)
                with open(target_file, 'w', encoding='utf-8') as f:
                    f.write(content)

                # 3. Resolve config presence in the materialized root.
                config_path = os.path.join(temp_root, "pyrightconfig.json")
                has_project_config = os.path.exists(config_path)

                try:
                    # PRIMARY path: pyright with full project context.
                    # When has_project_config is True, do NOT append the explicit file path.
                    # Instead, run `pyright --project <temp_root>` over the whole tree.
                    # This honors diagnosticSeverityOverrides in pyrightconfig.json.
                    # Results are filtered to the target file afterward.
                    # When has_project_config is False, append the explicit file path
                    # so a single-file check still runs.
                    pyright_cmd = ["pyright", "--outputjson"]
                    if has_project_config:
                        pyright_cmd += ["--project", temp_root]
                        # Do NOT append target_file when project config is present.
                        # Running over the whole project honors diagnosticSeverityOverrides.
                    else:
                        # No project config: append explicit file for single-file analysis.
                        pyright_cmd.append(target_file)

                    result = subprocess.run(
                        pyright_cmd,
                        capture_output=True,
                        text=True,
                        encoding='utf-8',
                        errors='replace',
                        cwd=temp_root,
                        timeout=120
                    )
                    data = json.loads(self._sanitize_pyright_json(result.stdout))

                    # Normalize the target path for matching diagnostics to our file.
                    norm_target = os.path.normcase(os.path.abspath(target_file))

                    # === HELPER: Normalize message by stripping line/column numbers ===
                    def _normalize_msg(rule: str, message: str) -> str:
                        """Strip line/column numbers and variable-specific digits for signature matching."""
                        normalized = re.sub(r'\d+', '#', message).strip()
                        return f"{rule}::{normalized}"

                    # === HELPER: Collect critical diagnostics from pyright output ===
                    def _collect_diags(data_obj: Dict) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
                        """Extract critical and warning diagnostics from pyright JSON output."""
                        critical_diags = []
                        warning_diags = []
                        
                        for diag in data_obj.get("generalDiagnostics", []):
                            severity = diag.get("severity", "")
                            
                            # Only keep diagnostics for the file we are validating
                            diag_file = diag.get("file") or diag.get("uri") or ""
                            if diag_file:
                                norm_diag = os.path.normcase(os.path.abspath(diag_file))
                                if norm_diag != norm_target:
                                    continue

                            rule = diag.get("rule")
                            message = diag.get("message", "")
                            start = diag.get("range", {}).get("start", {})
                            line_1based = start.get("line", 0) + 1
                            col_1based = start.get("character", 0) + 1
                            formatted = f"Line {line_1based}:{col_1based} - {rule or 'syntax'}: {message}"
                            
                            diag_dict = {
                                "rule": rule,
                                "message": message,
                                "formatted": formatted,
                                "sig": _normalize_msg(rule or "syntax", message),
                            }
                            
                            # CRITICAL classification: error with no rule OR reportSyntaxError
                            if severity == "error" and (rule is None or rule == "reportSyntaxError"):
                                critical_diags.append(diag_dict)
                            # WARNING classification: everything else with error/warning severity
                            elif severity in ("error", "warning"):
                                warning_diags.append(diag_dict)
                        
                        return critical_diags, warning_diags

                    # === COLLECT CURRENT DIAGNOSTICS ===
                    current_critical, current_warnings = _collect_diags(data)

                    # === BUILD BASELINE SIGNATURE SET (if baseline_content provided) ===
                    baseline_sigs: Set[str] = set()
                    if baseline_content is not None and baseline_content != content:
                        try:
                            # Save current content
                            new_content_saved = content
                            
                            # Write baseline to target file
                            with open(target_file, 'w', encoding='utf-8') as f:
                                f.write(baseline_content)
                            
                            # Re-run pyright on baseline
                            result_b = subprocess.run(
                                pyright_cmd,
                                capture_output=True,
                                text=True,
                                encoding='utf-8',
                                errors='replace',
                                cwd=temp_root,
                                timeout=120
                            )
                            baseline_data = json.loads(self._sanitize_pyright_json(result_b.stdout))
                            
                            # Collect baseline critical diagnostics and build signature set
                            base_critical, _base_warn = _collect_diags(baseline_data)
                            for d in base_critical:
                                baseline_sigs.add(d["sig"])
                            
                            # Restore new content
                            with open(target_file, 'w', encoding='utf-8') as f:
                                f.write(new_content_saved)
                            
                            logger.info(f"Baseline filtering: {len(baseline_sigs)} baseline signatures, {len(current_critical)} current critical diagnostics")
                            
                        except (FileNotFoundError, subprocess.TimeoutExpired, json.JSONDecodeError) as e:
                            logger.warning(f"Baseline run failed, proceeding without filtering: {e}")
                            baseline_sigs = set()

                    # === APPEND ONLY NON-BASELINE CRITICAL DIAGNOSTICS ===
                    for d in current_critical:
                        if d["sig"] not in baseline_sigs:
                            error_details.append(d["formatted"])
                    
                    # === STORE WARNINGS SEPARATELY (non-blocking) ===
                    warning_formatted = [w["formatted"] for w in current_warnings]
                    self._last_pyright_warnings = warning_formatted
                    if warning_formatted:
                        logger.info(f"Pyright non-blocking warnings ({len(warning_formatted)}): {warning_formatted[:10]}")

                except (FileNotFoundError, subprocess.TimeoutExpired) as e:
                    # FALLBACK path: ruff (pyright unavailable).
                    logger.warning(f"pyright unavailable, falling back to Ruff (E9): {e}")
                    pyright_failure_reason = str(e)
                    _details_before_ruff = len(error_details)
                    self._check_with_ruff_fallback(target_file, error_details)
                    # Detect whether ruff ITSELF failed: _check_with_ruff_fallback appends a
                    # sentinel starting with "System evaluation error (ruff" only when ruff is
                    # unavailable / timed out / crashed. Real syntax findings never start with
                    # that prefix. If pyright failed AND ruff also failed -> hard toolchain error.
                    _ruff_new_entries = error_details[_details_before_ruff:]
                    _ruff_failed = any(
                        entry.startswith("System evaluation error (ruff")
                        for entry in _ruff_new_entries
                    )
                    if _ruff_failed:
                        raise ValidationToolchainError(
                            "Both pyright and ruff failed to produce readable output. "
                            f"pyright error: {pyright_failure_reason}. "
                            f"ruff error: {'; '.join(_ruff_new_entries)}. "
                            "Validation toolchain is non-functional — cannot verify code integrity."
                        )


                        
                except json.JSONDecodeError as e:
                    # pyright output was not valid JSON (even after sanitization) - fallback to ruff
                    logger.warning(f"pyright output was not valid JSON, falling back to Ruff (E9): {e}")
                    pyright_failure_reason = str(e)
                    _details_before_ruff = len(error_details)
                    self._check_with_ruff_fallback(target_file, error_details)
                    _ruff_new_entries = error_details[_details_before_ruff:]
                    _ruff_failed = any(
                        entry.startswith("System evaluation error (ruff")
                        for entry in _ruff_new_entries
                    )
                    if _ruff_failed:
                        raise ValidationToolchainError(
                            "Both pyright and ruff failed to produce readable output. "
                            f"pyright JSON error: {pyright_failure_reason}. "
                            f"ruff error: {'; '.join(_ruff_new_entries)}. "
                            "Validation toolchain is non-functional — cannot verify code integrity."
                        )


            except ValidationToolchainError:
                # Hard toolchain failure (both pyright AND ruff dead): must propagate
                # to the caller and ultimately to the user. Do NOT downgrade to a
                # generic syntax/error string. The finally block below still cleans up.
                raise
            
            except Exception as e:
                logger.error(f"Error during Python integrity check: {e}")
                error_details.append(f"System evaluation error (pyright/ruff): {str(e)}")
            finally:
    # [PERSISTENT CACHE] Do NOT delete temp_root — it is the stable
    # .pyright_vfs_cache directory that pyright uses for caching.
    # Deleting it after every run would destroy the cache and negate
    # the incremental materialization speedup.
                        pass
        
        
        else:
            # 2. Non-Python: Tree-sitter ERROR and MISSING nodes
            # parser.validate_syntax already checks for ERROR nodes
            is_valid, ts_errors = parser.validate_syntax(content, language)

            # [PLAN COMPLIANCE] Also explicitly get missing nodes via the new method
            missing_nodes = parser.get_missing_nodes(content, language)

            if not is_valid or missing_nodes:
                # Combine distinct errors
                all_errors = list(set(ts_errors + missing_nodes))

                # [TSX FIX] Baseline filtering for non-Python files:
                # Exclude tree-sitter errors that already existed in the baseline
                # content. This prevents false-positive staging errors for .tsx
                # files (and other non-Python files) that have pre-existing
                # tree-sitter warnings/errors in the original code.
                if baseline_content is not None and baseline_content != content:
                    try:
                        _, baseline_ts_errors = parser.validate_syntax(baseline_content, language)
                        baseline_missing = parser.get_missing_nodes(baseline_content, language)
                        baseline_error_strs = set(str(e) for e in (baseline_ts_errors + baseline_missing))
                        all_errors = [e for e in all_errors if str(e) not in baseline_error_strs]
                        logger.debug(
                            f"Non-Python baseline filtering for {language}: "
                            f"{len(all_errors)} errors after filtering "
                            f"(baseline had {len(baseline_error_strs)} errors)"
                        )
                    except Exception as e:
                        logger.debug(f"Non-Python baseline filtering failed for {language}: {e}")

                error_details.extend([str(e) for e in all_errors[:5]])


        if error_details:
            # Deduplicate errors
            seen = set()
            unique_errors = []
            for e in error_details:
                if e not in seen:
                    unique_errors.append(e)
                    seen.add(e)
            return True, "SYNTAX_ERROR", unique_errors

        return False, "NONE", []
    
    @staticmethod
    def _sanitize_pyright_json(raw_text: str) -> str:
        """Sanitize raw pyright (or ruff) stdout before json.loads(). Strips surrounding whitespace and a leading UTF-8 BOM, then extracts the embedded JSON object so CLI banners/warnings around it do not corrupt parsing. Returns a string intended to be fed directly to json.loads(); when no recoverable JSON object is present it returns the cleaned text as-is (or empty string), so the caller's existing json.JSONDecodeError fallback still fires."""
        if not raw_text:
            return ""
        text = raw_text.strip()
        if text.startswith('\ufeff'):
            text = text[1:]
            text = text.strip()
        if not text:
            return ""
        if text.startswith('{') and text.endswith('}'):
            return text
        first = text.find('{')
        last = text.rfind('}')
        if first != -1 and last != -1 and last > first:
            return text[first:last + 1]
        return text
    
    
    def _check_with_ruff_fallback(self, tmp_path: str, error_details: List[str]) -> None:
        """
        Fallback structural check using Ruff (E9 rules only: syntax/compilation-breaking errors — E901, E902, E999).
        Invoked ONLY when pyright is unavailable or returns unparseable output.
        `--select E9` enables exclusively the E9 prefix (all other rules strictly disabled);
        `--isolated` ignores any project ruff config so the selection can't be overridden.
        Appends critical syntax violations to error_details in place; mutates the list and returns None.
        """
        import subprocess
        import json

        try:
            result = subprocess.run(
                ["ruff", "check", "--select", "E9", "--output-format", "json", "--isolated", tmp_path],
                capture_output=True,
                text=True,
                encoding='utf-8',
                errors='replace',
                timeout=60
            )

            if not result.stdout or not result.stdout.strip():
                return

            diagnostics = json.loads(result.stdout)

            for diag in diagnostics:
                code = diag.get("code", "E999")
                message = diag.get("message", "Unknown error")
                location = diag.get("location", {})
                row = location.get("row", "?")
                column = location.get("column", "?")
                error_details.append(f"Line {row}:{column} - {code}: {message}")

        except FileNotFoundError as e:
            logger.error(f"ruff binary not found: {e}")
            error_details.append(f"System evaluation error (ruff unavailable): {str(e)}")
            return
        except subprocess.TimeoutExpired as e:
            logger.warning(f"ruff check timed out: {e}")
            error_details.append("System evaluation error (ruff timeout)")
            return
        except json.JSONDecodeError as e:
            logger.warning(f"ruff output was unparseable: {e}")
            return
        except Exception as e:
            logger.error(f"Error during ruff fallback check: {e}")
            error_details.append(f"System evaluation error (ruff fallback): {str(e)}")

    
    def _materialize_vfs_for_pyright(self) -> str:
        """
        Materialize the entire VFS (whole project + staged changes) into a
        STABLE PERSISTENT directory so pyright can resolve all ``app.*``
        imports, apply ``pyrightconfig.json``, and REUSE its internal cache
        across calls (pyright caches by project root path).

        The materialized tree mirrors the real project layout:
        - Real (unmodified) files are COPIED INCREMENTALLY: only when the
            destination is missing or the source has a different size or newer
            mtime. This avoids redundant I/O on large projects.
        - Staged (modified / new) files are ALWAYS written with VFS content
            so pyright always sees the latest staged version.
        - Deleted files are omitted.
        - Stale files in the cache dir that no longer exist in the real tree
            and are not staged are REMOVED to prevent ghost module resolution.

        The persistent directory is ``<project_root>/.pyright_vfs_cache``.
        It is excluded in ``pyrightconfig.json`` (``exclude`` + ``ignore``)
        so pyright itself never analyses it as a source tree.

        [CRITICAL] Real COPIES (not symlinks) are used because pyright resolves
        imports via the REAL path of a file. Symlinks back to the original tree
        break the import graph rooted at temp_root → false reportMissingImports
        cascading into reportAttributeAccessIssue / reportReturnType on valid code.

        Additionally, ``pyrightconfig.json`` is explicitly written into the
        materialized root (VFS-staged override honored) so pyright --project
        always finds the config.

        Returns:
            Absolute path to the persistent cache directory.

        The caller must NOT delete this directory — it is intentionally persistent.
        """
        import os
        import shutil
        from pathlib import Path

        project_root = Path(self.project_dir).resolve()
        temp_root = os.path.join(str(project_root), ".pyright_vfs_cache")
        os.makedirs(temp_root, exist_ok=True)

        # Track which relative paths are expected (real + staged) so we can
        # remove stale entries that no longer exist.
        expected_relpaths: set = set()

        # --- 1. Walk the real project tree, copy incrementally ---
        for dirpath, dirnames, filenames in os.walk(str(project_root)):
            # Skip common non-source directories AND our own cache dir
            dirnames[:] = [
                d for d in dirnames
                if d != ".pyright_vfs_cache"
                and not d.startswith((".", "__pycache__", "node_modules", "venv", ".venv"))
            ]

            rel_dir = os.path.relpath(dirpath, str(project_root))
            target_dir = os.path.join(temp_root, rel_dir) if rel_dir != "." else temp_root
            os.makedirs(target_dir, exist_ok=True)

            for fn in filenames:
                src = os.path.join(dirpath, fn)
                dst = os.path.join(target_dir, fn)

                # Build the VFS-relative path (forward-slash, no leading slash).
                vfs_rel = os.path.join(rel_dir, fn).replace("\\", "/")
                if vfs_rel.startswith("/"):
                    vfs_rel = vfs_rel[1:]
                if rel_dir == ".":
                    vfs_rel = fn

                expected_relpaths.add(vfs_rel)

                # --- 2. Overwrite with VFS staged content if present ---
                staged = self.vfs.read_file(vfs_rel)
                if staged is not None:
                    # Staged file (modified or new) – always write to reflect latest changes.
                    try:
                        with open(dst, "w", encoding="utf-8") as f:
                            f.write(staged)
                    except (OSError, IOError):
                        pass
                else:
                    # Unmodified file – COPY INCREMENTALLY.
                    # Only copy if destination is missing or source is newer/different size.
                    # [CRITICAL] Use real copies, not symlinks — see docstring.
                    try:
                        src_stat = os.stat(src)
                        if (not os.path.exists(dst)
                                or os.path.getsize(dst) != src_stat.st_size
                                or os.path.getmtime(src) > os.path.getmtime(dst)):
                            shutil.copy2(src, dst)
                    except (OSError, shutil.SameFileError):
                        # Best effort: skip unreadable/duplicate files.
                        pass

        # --- 3. Also materialise any VFS-only (new) files that live outside
        #         the real project tree (edge case – should not normally happen
        #         for pyright analysis, but be safe).
        staged_files = self.vfs.get_staged_files()
        for sf in staged_files:
            sf_norm = sf.replace("\\", "/")
            expected_relpaths.add(sf_norm)
            target = os.path.join(temp_root, sf_norm)
            if not os.path.exists(target):
                content = self.vfs.read_file(sf)
                if content is not None:
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                    try:
                        with open(target, "w", encoding="utf-8") as f:
                            f.write(content)
                    except (OSError, IOError):
                        pass

        # --- 4. Remove stale files from the cache that no longer exist in the
        #         real tree and are not staged, to prevent ghost module resolution.
        expected_relpaths.add("pyrightconfig.json")
        try:
            for walk_dir, walk_subdirs, walk_files in os.walk(temp_root, topdown=True):
                # Never recurse into or clean subdirs that are OS/tool metadata
                walk_subdirs[:] = [
                    d for d in walk_subdirs
                    if not d.startswith((".", "__pycache__"))
                ]
                for wf in walk_files:
                    full = os.path.join(walk_dir, wf)
                    rel = os.path.relpath(full, temp_root).replace("\\", "/")
                    if rel not in expected_relpaths:
                        try:
                            os.remove(full)
                        except OSError:
                            pass
        except Exception:
            # Stale-file cleanup is best-effort; never abort materialization.
            pass

        # --- 5. [EXPLICIT] Ensure pyrightconfig.json is present at the
        #         materialized root, independent of the os.walk path above.
        #         This guarantees pyright --project <temp_root> always finds
        #         the config. VFS-staged content takes priority (consistent
        #         with the rest of the materializer's override semantics);
        #         otherwise we copy the real on-disk config.
        config_rel = "pyrightconfig.json"
        config_dst = os.path.join(temp_root, config_rel)
        try:
            staged_config = self.vfs.read_file(config_rel)
            if staged_config is not None:
                with open(config_dst, "w", encoding="utf-8") as f:
                    f.write(staged_config)
            else:
                real_config = os.path.join(str(project_root), config_rel)
                if os.path.exists(real_config):
                    shutil.copy2(real_config, config_dst)
                # If neither exists in VFS nor on disk, skip silently —
                # pyright will run with its built-in defaults.
        except (OSError, IOError) as e:
            # Best effort: log and continue; pyright can still run with defaults.
            logger.warning(f"Could not materialize pyrightconfig.json: {e}")

        return temp_root
    
    
    # ========================================================================
    # INTERNAL: VALIDATION
    # ========================================================================
    
    async def _run_validation(
        self, 
        include_tests: bool = False,
        test_timeout_sec: int = 60,
        auto_install_deps: bool = True,
    ) -> ValidationResult:
        """
        Run multi-level validation on VFS.
        
        Args:
            include_tests: If True, also run related project tests
            test_timeout_sec: Timeout for test execution
            auto_install_deps: If True, automatically install missing dependencies
            
        Returns:
            ValidationResult with all check results
        """
        from app.services.change_validator import ValidatorConfig
        
        # Build list of validation levels
        levels = [
            ValidationLevel.SYNTAX,
            ValidationLevel.IMPORTS,
        ]
        
        # NEW: Добавляем TYPES только если включено
        if self._enable_type_checking:
            levels.append(ValidationLevel.TYPES)
        
        levels.append(ValidationLevel.INTEGRATION)
        
        if include_tests:
            levels.extend([
                ValidationLevel.RUNTIME,
                ValidationLevel.TESTS,
            ])
        
        config = ValidatorConfig(
            enabled_levels=levels,
            run_related_tests=include_tests,
            test_timeout_sec=test_timeout_sec,
        )
        
        validator = ChangeValidator(vfs=self.vfs, config=config)
        
        # Pass project python path to syntax checker for proper tool resolution
        if hasattr(self, '_project_python_path') and self._project_python_path:
            validator.syntax_checker.set_project_python_path(self._project_python_path)
        
        # Run validation
        if include_tests:
            result = await validator.validate_full()
        else:
            result = await validator.validate_before_commit()
        
        return result
    
    
    async def _run_ai_validation(
        self,
        user_request: str,
        instruction: str,
        code_blocks: List[ParsedCodeBlock],
    ) -> AIValidationResult:
        """
        Run AI Validator to check if code addresses the request.
        
        Supports multiple files by reading final staged versions from VFS.
        AI Validator sees the actual final state of the files after all modifications.
        """
        if not code_blocks:
            # Edge case: no code blocks
            return await self.ai_validator.validate(
                user_request=user_request,
                orchestrator_instruction=instruction,
                original_content="",
                proposed_code="[No code generated]",
                file_path="",
            )
        
        # Mapping for markdown language blocks
        _lang_map = {
            '.py': 'python', '.java': 'java', '.js': 'javascript', '.jsx': 'jsx',
            '.ts': 'typescript', '.tsx': 'tsx', '.go': 'go',
            '.c': 'c', '.cpp': 'cpp', '.cs': 'c_sharp', '.sql': 'sql',
            '.sh': 'bash', '.yml': 'yaml', '.yaml': 'yaml', '.json': 'json'
        }

        def get_lang_tag(path: str) -> str:
            ext = os.path.splitext(path)[1].lower()
            return _lang_map.get(ext, 'text')

        # Deduplicate paths while preserving order
        unique_paths = list(dict.fromkeys(block.file_path for block in code_blocks))

        # === 1. Prepare Proposed Code (FINAL STAGED CONTENT FROM VFS) ===
        proposed_parts = []
        for path in unique_paths:
            vfs_content = self.vfs.read_file(path) or "[No content in VFS]"
            lang = get_lang_tag(path)
            proposed_parts.append(
                f"### FILE: {path}\n"
                f"```{lang}\n{vfs_content}\n```"
            )
        combined_proposed = "\n\n".join(proposed_parts)
        
        # === 2. Prepare Original Content (DISK CONTENT) ===
        original_parts = []
        for path in unique_paths:
            # Get original content from disk (before session)
            original = self.vfs.read_file_original(path)
            lang = get_lang_tag(path)
            
            if original:
                # File existed on disk before this session
                original_parts.append(
                    f"### FILE: {path}\n"
                    f"```{lang}\n{original}\n```"
                )
            else:
                # Truly new file (no disk content)
                original_parts.append(
                    f"### FILE: {path}\n"
                    f"[NEW FILE - no original content on disk]"
                )
        combined_original = "\n\n".join(original_parts)
        
        # === 3. Build file_path as summary ===
        if len(unique_paths) == 1:
            file_path_str = unique_paths[0]
        else:
            file_path_str = f"{len(unique_paths)} files: " + ", ".join(
                unique_paths[:3]
            )
            if len(unique_paths) > 3:
                file_path_str += f" ... and {len(unique_paths) - 3} more"
        
        # === 4. Run validation ===
        result = await self.ai_validator.validate(
            user_request=user_request,
            orchestrator_instruction=instruction,
            original_content=combined_original,
            proposed_code=combined_proposed,
            file_path=file_path_str,
        )
        
        return result
    
    
    async def _get_orchestrator_decision_on_ai_feedback(
        self,
        ai_result: AIValidationResult,
        code_blocks: List[ParsedCodeBlock],
        working_history: List[Dict[str, str]],
    ) -> OrchestratorFeedbackDecision:
        """
        Ask Orchestrator to decide on AI Validator rejection.
        """
        # Build code preview
        code_preview_parts = []
        for b in code_blocks[:3]:  # Limit to 3 blocks
            code_preview_parts.append(f"**File:** `{b.file_path}`")
            code_preview_parts.append(f"```python\n{b.code[:400]}{'...' if len(b.code) > 400 else ''}\n```")
        code_preview = "\n".join(code_preview_parts)
        
        # Build issues list
        issues_list = "\n".join(f"- {issue}" for issue in ai_result.critical_issues)
        
        critique_prompt = f"""[AI VALIDATOR REJECTED YOUR CODE]

    The AI Validator has rejected the code you instructed to generate.

    **Verdict:** {ai_result.verdict}
    **Confidence:** {ai_result.confidence:.0%}

    **Critical Issues:**
    {issues_list}

    **Your Generated Code:**
    {code_preview}

    ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
    🔴 MANDATORY RESPONSE FORMAT — FOLLOW EXACTLY
    ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

    Output clean plain text. Do not use JSON, code blocks, or any wrappers. Strictly preserve the requested headers.    
    
    Your response MUST begin with this exact line:

    **My decision:** ACCEPT

    OR

    **My decision:** OVERRIDE

    Then immediately follow with:

    **Reasoning:** [1-3 sentences explaining your decision]

    ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

    IF YOU CHOOSE **ACCEPT**:
    - You agree the validator found real issues
    - You MUST provide a revised instruction section: ## Instruction for Code Generator
    - Include complete details for Code Generator to fix the issues

    IF YOU CHOOSE **OVERRIDE**:
    - You believe the validator is WRONG
    - Explain WHY with references to specific code lines
    - Example: "Line 5 shows re.finditer is called, so 're' IS available via class import"
    - User will decide whether to proceed to tests

    ⚠️ The system REQUIRES the exact format "**My decision:** ACCEPT" or "**My decision:** OVERRIDE"
    Failure to include this marker will cause the system to default to OVERRIDE."""

        # Add to history
        decision_history = working_history.copy()
        decision_history.append({
            "role": "user",
            "content": critique_prompt,
        })
        
        # Call Orchestrator
        orchestrator_result = await self._run_orchestrator(
            user_request=self._pending_user_request,
            history=decision_history,
            orchestrator_model=self._orchestrator_model,
        )
        
        # Parse decision from response
        decision = self._parse_orchestrator_feedback_decision(orchestrator_result.raw_response)
        
        return decision    
    
    
    
    
    def _format_validation_feedback(
        self,
        validation_result: ValidationResult,
        code_blocks: List[ParsedCodeBlock],
    ) -> str:
        """
        Format technical validation errors as feedback for Orchestrator.
        """
        parts = []
        parts.append("[TECHNICAL VALIDATION FAILED - YOUR CODE HAS ERRORS]")
        parts.append("")
        parts.append(f"Errors: {validation_result.error_count} | Warnings: {validation_result.warning_count}")
        parts.append("")
        parts.append("Issues found:")
        
        for issue in validation_result.issues[:10]:  # Limit to 10
            severity = "❌ ERROR" if issue.severity == IssueSeverity.ERROR else "⚠️ WARNING"
            parts.append(f"  {severity} [{issue.level.value}] {issue.file_path}:{issue.line}")
            parts.append(f"    {issue.message}")
        
        if len(validation_result.issues) > 10:
            parts.append(f"  ... and {len(validation_result.issues) - 10} more issues")
        
        parts.append("")
        parts.append("Your generated code:")
        for block in code_blocks:
            parts.append(f"```python")
            parts.append(f"# {block.file_path}")
            parts.append(block.code[:1000])
            if len(block.code) > 1000:
                parts.append("... [truncated]")
            parts.append("```")
        
        parts.append("")
        parts.append("Please analyze these errors and provide a REVISED instruction that fixes them.")
        parts.append("Focus on the root cause, not just the symptoms.")
        
        return "\n".join(parts)    
    
    
    def _format_errors_for_orchestrator(
        self, 
        errors: List['ValidationIssue'], 
        code_blocks: List['ParsedCodeBlock']
    ) -> str:
        """
        Format errors and generated code for Orchestrator feedback.
        
        Includes:
        - File ownership markers (YOUR FILE vs existing)
        - Generated code with line numbers for analysis
        - Clear action items
        
        Args:
            errors: List of validation issues
            code_blocks: Code blocks that were generated
            
        Returns:
            Formatted feedback string for Orchestrator
        """
        from collections import defaultdict
        
        # Build set of files we created
        our_files = {b.file_path for b in code_blocks}
        
        parts = []
        parts.append("## ❌ Validation Errors Detected")
        parts.append("")
        parts.append("The generated code has errors that must be fixed.")
        parts.append("")
        
        # === OWNERSHIP CONTEXT ===
        parts.append("### 📋 Context")
        parts.append("")
        parts.append(f"**Files generated this iteration:** {len(code_blocks)}")
        for b in code_blocks:
            parts.append(f"  • `{b.file_path}`")
        parts.append("")
        parts.append("**Responsibility:**")
        parts.append("• If error is in YOUR file → fix it or DELETE it")
        parts.append("• If error shows truncation (EOF, unterminated) → SPLIT the file into smaller pieces")
        parts.append("")
        
        # === ERRORS BY FILE ===
        errors_by_file: Dict[str, List] = defaultdict(list)
        for err in errors:
            errors_by_file[err.file_path].append(err)
        
        parts.append("### 🔴 Errors Found")
        parts.append("")
        
        for file_path, file_errors in errors_by_file.items():
            # Determine ownership
            is_our_file = file_path in our_files
            if is_our_file:
                ownership_marker = "🔴 YOUR FILE — you must fix or delete"
            else:
                ownership_marker = "📁 Pre-existing file"
            
            parts.append(f"**`{file_path}`** ({ownership_marker})")
            parts.append("")
            
            for err in file_errors[:5]:
                # Format location
                loc = f"line {err.line}" if err.line else "unknown location"
                
                # Format level
                level_str = err.level.value if hasattr(err.level, 'value') else str(err.level)
                
                # Include language in label if available
                language = getattr(err, 'language', None)
                if language:
                    label = f"[{level_str} | {language}]"
                else:
                    label = f"[{level_str}]"
                
                parts.append(f"  • **{label}** {loc}")
                parts.append(f"    {err.message}")
                
                # Add suggestion if available
                if hasattr(err, 'suggestion') and err.suggestion:
                    parts.append(f"    💡 Suggestion: {err.suggestion}")
            
            if len(file_errors) > 5:
                parts.append(f"  • ... and {len(file_errors) - 5} more errors in this file")
            
            parts.append("")
        
        # === GENERATED CODE FOR ANALYSIS ===
        if code_blocks:
            parts.append("─" * 50)
            parts.append("### 📝 Your Generated Code")
            parts.append("")
            parts.append("Review this to identify what went wrong:")
            parts.append("")
            
            for block in code_blocks:
                # Format mode
                mode_str = block.mode if isinstance(block.mode, str) else str(block.mode)
                
                parts.append(f"**`{block.file_path}`** (MODE: `{mode_str}`)")
                
                # Add targets if present
                targets = []
                if block.target_class:
                    targets.append(f"TARGET_CLASS: `{block.target_class}`")
                if block.target_method:
                    targets.append(f"TARGET_METHOD: `{block.target_method}`")
                if block.target_function:
                    targets.append(f"TARGET_FUNCTION: `{block.target_function}`")
                
                if targets:
                    parts.append("  " + ", ".join(targets))
                
                # Add code with line numbers
                code_lines = block.code.split('\n')
                max_lines_to_show = 50
                
                numbered_lines = []
                for i, line in enumerate(code_lines[:max_lines_to_show], 1):
                    numbered_lines.append(f"{i:3d} │ {line}")
                
                code_preview = '\n'.join(numbered_lines)
                
                if len(code_lines) > max_lines_to_show:
                    code_preview += f"\n    │ ... ({len(code_lines) - max_lines_to_show} more lines)"
                
                parts.append(f"```")
                parts.append(code_preview)
                parts.append(f"```")
                parts.append("")
        
        # === ACTION ITEMS ===
        parts.append("─" * 50)
        parts.append("### ✅ Required Actions")
        parts.append("")
        parts.append("1. **Locate the error** — find it in the generated code above")
        parts.append("2. **Identify root cause** — what in your instruction caused this?")
        parts.append("3. **Write corrected instruction** — fix the underlying issue")
        parts.append("")
        parts.append("If file was truncated (unterminated string, unexpected EOF):")
        parts.append("  • DELETE the broken file")
        parts.append("  • SPLIT into smaller files")
        parts.append("  • Regenerate with less content per file")
        parts.append("")

        # === NEW FILES CONTEXT ===
        error_locations = {err.file_path: [err.line] for err in errors if err.line}
        new_files_context = self._format_new_files_context(error_locations, max_tokens=50000)
        if new_files_context:
            parts.append("─" * 50)
            parts.append(new_files_context)
        
        return "\n".join(parts)


    def _format_test_errors_for_orchestrator(
        self,
        test_errors: List['ValidationIssue'],
        runtime_errors: List['ValidationIssue'],
        validation_result: 'ValidationResult',
        code_blocks: List['ParsedCodeBlock']
    ) -> str:
        """
        Format test/runtime errors for Orchestrator.
        
        UPDATED: Includes full error details and generated code with line numbers.
        """
        from collections import defaultdict
        parts = ["## ❌ Test/Runtime Validation Failed\n"]
        
        # Statistics
        parts.append(f"**Tests Run:** {validation_result.tests_run}")
        parts.append(f"**Tests Passed:** {validation_result.tests_passed}")
        parts.append(f"**Tests Failed:** {validation_result.tests_failed}")
        parts.append(f"**Runtime Files Checked:** {validation_result.runtime_files_checked}")
        parts.append(f"**Runtime Files Passed:** {validation_result.runtime_files_passed}")
        parts.append(f"**Runtime Files Failed:** {validation_result.runtime_files_failed}")
        parts.append("")
        
        # === ИСПРАВЛЕНИЕ: Извлекаем детали из runtime_test_summary ===
        runtime_details: Dict[str, str] = {}
        if validation_result.runtime_test_summary:
            for r in validation_result.runtime_test_summary.get("results", []):
                if r.get("status") in ("failed", "error", "timeout") and r.get("details"):
                    runtime_details[r.get("file_path", "")] = r.get("details", "")
        
        if test_errors:
            parts.append(f"### Test Failures ({len(test_errors)}):")
            for err in test_errors[:10]:
                loc = f" (line {err.line})" if err.line else ""
                parts.append(f"\n**File:** `{err.file_path}`{loc}")
                parts.append(f"**Error:** {err.message[:300]}")
                
                # Если message содержит traceback, он уже там
                # Иначе пытаемся найти в runtime_details
                if "Traceback" not in err.message and err.file_path in runtime_details:
                    details = runtime_details[err.file_path]
                    parts.append(f"**Traceback:**")
                    parts.append("```")
                    for line in details.split('\n')[-15:]:  # Последние 15 строк
                        parts.append(line)
                    parts.append("```")
            
            if len(test_errors) > 10:
                parts.append(f"\n... and {len(test_errors) - 10} more test errors")
            parts.append("")
        
        if runtime_errors:
            parts.append(f"### Runtime Errors ({len(runtime_errors)}):")
            for err in runtime_errors[:10]:
                loc = f" (line {err.line})" if err.line else ""
                parts.append(f"\n**File:** `{err.file_path}`{loc}")
                
                # Проверяем, содержит ли message уже traceback
                if "Traceback" in err.message or "Details:" in err.message:
                    # Message уже содержит детали — выводим как есть
                    parts.append(f"**Error with details:**")
                    parts.append("```")
                    # Ограничиваем вывод
                    msg_lines = err.message.split('\n')
                    for line in msg_lines[:20]:
                        parts.append(line)
                    if len(msg_lines) > 20:
                        parts.append(f"... ({len(msg_lines) - 20} more lines)")
                    parts.append("```")
                else:
                    # Короткое сообщение — ищем детали в runtime_details
                    parts.append(f"**Error:** {err.message}")
                    if err.file_path in runtime_details:
                        details = runtime_details[err.file_path]
                        parts.append(f"**Full traceback:**")
                        parts.append("```")
                        for line in details.split('\n')[-15:]:
                            parts.append(line)
                        parts.append("```")
            
            if len(runtime_errors) > 10:
                parts.append(f"\n... and {len(runtime_errors) - 10} more runtime errors")
            parts.append("")
        
        # Add generated code with line numbers
        if code_blocks:
            parts.append("─" * 50)
            parts.append("### Generated Code (analyze for test failures):")
            parts.append("")
            
            for block in code_blocks:
                parts.append(f"**`{block.file_path}`** (MODE: {block.mode})")
                if block.target_class:
                    parts.append(f"TARGET_CLASS: `{block.target_class}`")
                if block.target_method:
                    parts.append(f"TARGET_METHOD: `{block.target_method}`")
                
                code_lines = block.code.split('\n')[:40]
                numbered_lines = [f"{i:3d} | {line}" for i, line in enumerate(code_lines, 1)]
                code_preview = '\n'.join(numbered_lines)
                
                if len(block.code.split('\n')) > 40:
                    code_preview += "\n... (truncated)"
                
                parts.append(f"```python\n{code_preview}\n```")
                parts.append("")
        
        parts.append("─" * 50)
        parts.append("### Your Task:")
        parts.append("1. **Match errors to generated code** — which lines cause failures")
        parts.append("2. **Understand what the error means** — read the traceback carefully")
        parts.append("3. **Write corrected instruction** — fix the root cause, not symptoms")

        # === NEW FILES CONTEXT ===
        all_errors = test_errors + runtime_errors
        error_locations = defaultdict(list)
        for err in all_errors:
            if err.line:
                error_locations[err.file_path].append(err.line)
        
        new_files_context = self._format_new_files_context(dict(error_locations), max_tokens=50000)
        if new_files_context:
            parts.append("─" * 50)
            parts.append(new_files_context)
        
        return "\n".join(parts)
    
    
    def _format_ai_validator_feedback(
        self,
        ai_result: AIValidationResult,
        code_blocks: List[ParsedCodeBlock],
    ) -> str:
        """
        Format AI Validator rejection as feedback for Orchestrator.
        
        UPDATED: Includes generated code with line numbers.
        """
        parts = []
        parts.append("## ⚠️ AI VALIDATOR REJECTED CODE")
        parts.append("")
        parts.append(f"**Verdict:** {ai_result.verdict}")
        parts.append(f"**Confidence:** {ai_result.confidence:.0%}")
        parts.append("")
        parts.append("**Critical Issues:**")
        for issue in ai_result.critical_issues:
            parts.append(f"  - {issue}")
        
        # Add generated code with line numbers
        parts.append("")
        parts.append("─" * 50)
        parts.append("### Your Generated Code:")
        parts.append("")
        parts.append("Review this to verify or refute the validator's claims:")
        parts.append("")
        
        for block in code_blocks:
            parts.append(f"**`{block.file_path}`** (MODE: {block.mode})")
            if block.target_class:
                parts.append(f"TARGET_CLASS: `{block.target_class}`")
            if block.target_method:
                parts.append(f"TARGET_METHOD: `{block.target_method}`")
            
            code_lines = block.code.split('\n')[:50]
            numbered_lines = [f"{i:3d} | {line}" for i, line in enumerate(code_lines, 1)]
            code_preview = '\n'.join(numbered_lines)
            
            if len(block.code.split('\n')) > 50:
                code_preview += "\n... (truncated)"
            
            parts.append(f"```python\n{code_preview}\n```")
        
        parts.append("")
        parts.append("─" * 50)
        parts.append("### Your Decision:")
        parts.append("")
        parts.append("**If validator is CORRECT:**")
        parts.append("  - Write **My decision:** ACCEPT")
        parts.append("  - Provide revised instruction")
        parts.append("")
        parts.append("**If validator is WRONG:**")
        parts.append("  - Write **My decision:** OVERRIDE")
        parts.append("  - Reference specific lines in code as evidence")
        parts.append("  - Example: 'Validator claims X missing. Line 5 shows X exists.'")
        
        return "\n".join(parts)
    
        
    def _format_test_feedback(
        self,
        test_issues: List[Any],
        code_blocks: List[ParsedCodeBlock],
    ) -> str:
        """
        Format test failures as feedback for Orchestrator.
        """
        parts = []
        parts.append("[TESTS FAILED - YOUR CODE BREAKS EXISTING FUNCTIONALITY]")
        parts.append("")
        parts.append(f"Failed tests: {len(test_issues)}")
        parts.append("")
        parts.append("Test failures:")
        
        for issue in test_issues[:5]:  # Limit to 5
            parts.append(f"  ❌ {issue.file_path}")
            parts.append(f"    {issue.message}")
            if issue.details:
                parts.append(f"    Details: {issue.details[:200]}")
        
        if len(test_issues) > 5:
            parts.append(f"  ... and {len(test_issues) - 5} more failures")
        
        parts.append("")
        parts.append("Your generated code:")
        for block in code_blocks:
            parts.append(f"```python")
            parts.append(f"# {block.file_path}")
            parts.append(block.code[:1000])
            if len(block.code) > 1000:
                parts.append("... [truncated]")
            parts.append("```")
        
        parts.append("")
        parts.append("Please analyze the test failures and provide a REVISED instruction.")
        parts.append("Your code must pass ALL existing tests while implementing the requested changes.")
        
        return "\n".join(parts)    
    
    # ========================================================================
    # INTERNAL: PROJECT TESTS
    # ========================================================================
    
    def _parse_orchestrator_feedback_decision(self, response: str) -> OrchestratorFeedbackDecision:
        """
        Parse Orchestrator's response when handling validator feedback.
        
        Supports both English and Russian responses.
        """
        import re
        
        decision = "OVERRIDE"
        reasoning = "No explicit decision found in response — proceeding to tests"
        new_instruction = None
        new_analysis = None
        
        logger.info(f"Parsing orchestrator decision, response length: {len(response)}")
        
        #  явное логирование пустого ответа 
        if not response or not response.strip():
            logger.error(
                "⚠️ Orchestrator returned EMPTY response to validator critique. "
                "Likely cause: Orchestrator made tool calls (read_file, search_code) "
                "but did not produce a final text answer. "
                "Defaulting to OVERRIDE — user will NOT see this unless callback is present."
            )
        
        
        # === Parse decision (English + Russian) ===
        decision_patterns = [
            (r'\*\*My decision:\*\*\s*(ACCEPT|OVERRIDE)', 'My decision'),
            (r'\*\*Мое решение:\*\*\s*(ACCEPT|OVERRIDE)', 'Мое решение'),
            (r'\*\*Моё решение:\*\*\s*(ACCEPT|OVERRIDE)', 'Моё решение'),
            (r'\*\*Decision:\*\*\s*(ACCEPT|OVERRIDE)', 'Decision'),
            (r'\*\*Решение:\*\*\s*(ACCEPT|OVERRIDE)', 'Решение'),
            (r'My decision:\s*(ACCEPT|OVERRIDE)', 'My decision (no bold)'),
            (r'Мое решение:\s*(ACCEPT|OVERRIDE)', 'Мое решение (no bold)'),
            (r'Моё решение:\s*(ACCEPT|OVERRIDE)', 'Моё решение (no bold)'),
            (r'(?:My\s+decision|Decision)\s*(?:is|:)\s*\*{0,2}(ACCEPT|OVERRIDE)\*{0,2}', 'Decision is'),
            (r'(?:Мо[её]\s+решение|Решение)\s*[:\-—]\s*\*{0,2}(ACCEPT|OVERRIDE)\*{0,2}', 'Русское решение'),
            (r'\b(ACCEPT|OVERRIDE)\b\s+(?:the\s+)?(?:validator|feedback|critique)', 'ACCEPT/OVERRIDE verb'),
            (r'(?:принимаю|согласен)\s+(?:критику|с\s+валидатором).*?\b(ACCEPT)\b', 'Принимаю критику'),
        ]
        
        decision_found = False
        for pattern, name in decision_patterns:
            match = re.search(pattern, response, re.IGNORECASE)
            if match:
                decision = match.group(1).upper()
                decision_found = True
                logger.info(f"Found decision '{decision}' via pattern '{name}'")
                break
        
        if not decision_found:
            logger.warning(f"No decision pattern matched in response: {response[:300]}...")
        
        # === Parse reasoning (English + Russian) ===
        # ИСПРАВЛЕНО: Более жадный паттерн, захватываем до ## или конца
        reasoning_patterns = [
            r'\*\*Reasoning:\*\*\s*(.+?)(?=\n##[^#]|\n\*\*[A-ZА-Я]|\Z)',
            r'\*\*Обоснование:\*\*\s*(.+?)(?=\n##[^#]|\n\*\*[A-ZА-Я]|\Z)',
            r'Reasoning:\s*(.+?)(?=\n##[^#]|\n\*\*[A-ZА-Я]|\Z)',
            r'Обоснование:\s*(.+?)(?=\n##[^#]|\n\*\*[A-ZА-Я]|\Z)',
        ]
        
        for pattern in reasoning_patterns:
            match = re.search(pattern, response, re.DOTALL | re.IGNORECASE)
            if match:
                reasoning = match.group(1).strip()
                # Убираем лишние переносы строк
                reasoning = re.sub(r'\n{3,}', '\n\n', reasoning)
                logger.info(f"Found reasoning: {reasoning[:100]}...")
                break
        
        # === Fallback: если reasoning пуст но decision найден ===
        if decision_found and (not reasoning or reasoning == "No explicit decision found in response — proceeding to tests"):
            # Пробуем взять текст между decision и следующей секцией
            decision_pos = response.lower().find(decision.lower())
            if decision_pos != -1:
                after_decision = response[decision_pos + len(decision):]
                # Ищем первый абзац после решения
                paragraph_match = re.search(r'\n\n(.+?)(?=\n\n|\n##|\Z)', after_decision, re.DOTALL)
                if paragraph_match:
                    fallback_reasoning = paragraph_match.group(1).strip()
                    if len(fallback_reasoning) > 20:
                        reasoning = fallback_reasoning
                        logger.info(f"Using fallback reasoning: {reasoning[:100]}...")
        
        # === Check for implicit ACCEPT indicators ===
        if not decision_found:
            accept_indicators = [
                r'(?:i |я )?agree with',
                r'the validator is correct',
                r'валидатор прав',
                r'согласен с (валидатором|критикой)',
                r'need to fix',
                r'нужно исправить',
                r'should be revised',
                r'следует исправить',
                r'принимаю критику',
                r'accept.{0,20}feedback',
            ]
            
            for pattern in accept_indicators:
                if re.search(pattern, response, re.IGNORECASE):
                    # Check if there's a new instruction
                    instruction_match = re.search(
                        r'##\s*(?:Instruction|Инструкция)[^\n]*\n(.*?)(?=\n##\s*(?!#)|$)',
                        response,
                        re.DOTALL | re.IGNORECASE
                    )
                    if instruction_match and len(instruction_match.group(1).strip()) > 50:
                        decision = "ACCEPT"
                        if not reasoning or reasoning.startswith("No explicit"):
                            reasoning = f"Implicit agreement detected: '{pattern}'"
                        logger.info(f"Detected implicit ACCEPT via indicator: {pattern}")
                        break
        
        # === Parse analysis ===
        analysis_match = re.search(
            r'##\s*(?:Analysis|Анализ)\s*\n(.*?)(?=\n##\s*(?:Instruction|Инструкция)|$)',
            response,
            re.DOTALL | re.IGNORECASE
        )
        if analysis_match:
            new_analysis = analysis_match.group(1).strip()
        
        # === Parse instruction (only if ACCEPT) ===
        if decision == "ACCEPT":
            instruction_match = re.search(
                r'##\s*(?:Instruction|Инструкция)[^\n]*\n(.*?)(?=\n##\s*(?!#)|$)',
                response,
                re.DOTALL | re.IGNORECASE
            )
            if instruction_match:
                new_instruction = instruction_match.group(1).strip()
            
            # If ACCEPT but no valid instruction — change to OVERRIDE
            if not new_instruction or len(new_instruction) < 20:
                logger.warning(
                    "Orchestrator said ACCEPT but provided no valid instruction. "
                    "Changing to OVERRIDE to proceed to tests."
                )
                decision = "OVERRIDE"
                reasoning = "ACCEPT without valid instruction — proceeding to tests"
                new_instruction = None
        
        logger.info(f"Final parsed decision: {decision}, reasoning length: {len(reasoning)}")
        
        return OrchestratorFeedbackDecision(
            decision=decision,
            reasoning=reasoning,
            new_instruction=new_instruction,
            new_analysis=new_analysis,
        )       
       
    # ========================================================================
    # USER FEEDBACK HANDLING
    # ========================================================================
    
    async def handle_user_feedback(
        self,
        action: str,
        user_message: Optional[str] = None,
        history: Optional[List[Dict[str, str]]] = None,
        on_user_decision: Optional[OnUserDecisionCallback] = None,
    ) -> Optional[PipelineResult]:
        """
        Handle user feedback on AI Validator rejection.
        
        This is called from UI when user responds to validator rejection.
        
        Args:
            action: One of "accept", "override", "replace", "cancel"
            user_message: User's custom message (for "replace" action)
            history: Conversation history (needed for re-run)
            
        Returns:
            New PipelineResult if action requires re-processing, None otherwise
        """
        from app.agents.feedback_handler import UserAction
        
        if not self.feedback_loop:
            logger.warning("No active feedback loop")
            return None
        
        if action == "cancel":
            await self.discard_pending_changes()
            return PipelineResult(
                success=False,
                status=PipelineStatus.CANCELLED,
                errors=["User cancelled request"],
            )
        
        elif action == "override":
            # User rejects validator critique - proceed to tests
            logger.info("User overrode validator - proceeding to tests")
            self.feedback_loop.user_overrides_count += 1
            
            # Run validation with tests
            validation_with_tests = await self._run_validation(include_tests=True)
            
            if validation_with_tests.success:
                return PipelineResult(
                    success=True,
                    status=PipelineStatus.AWAITING_CONFIRMATION,
                    pending_changes=self._pending_changes,
                    diffs=self.vfs.get_all_diffs(),
                    validation_result=validation_with_tests.to_dict(),
                )
            else:
                # Tests or other validation failed
                test_issues = [
                    issue for issue in validation_with_tests.issues 
                    if issue.level == ValidationLevel.TESTS
                ]
                
                if test_issues:
                    return PipelineResult(
                        success=False,
                        status=PipelineStatus.FAILED,
                        validation_result=validation_with_tests.to_dict(),
                        errors=[f"Tests failed: {issue.message}" for issue in test_issues],
                    )
                else:
                    return PipelineResult(
                        success=False,
                        status=PipelineStatus.FAILED,
                        validation_result=validation_with_tests.to_dict(),
                        errors=["Validation failed"],
                    )        
        
        elif action == "accept":
            # User accepts the validator's critique — delegate to run_feedback_cycle
            logger.info("User accepted AI Validator critique, delegating to run_feedback_cycle")
            
            # Retrieve validator feedback text
            feedback_data = self.feedback_loop.get_feedback_for_orchestrator()
            validator_text = feedback_data.get("validator_feedback", "")
            
            if validator_text:
                user_feedback_text = f"[VALIDATOR FEEDBACK - ACCEPTED BY USER]\n{validator_text}"
            else:
                user_feedback_text = "Please fix the issues found by the AI Validator."
            
            return await self.run_feedback_cycle(
                user_feedback=user_feedback_text,
                history=history or [],
                on_user_decision=on_user_decision,
            )
        elif action == "replace" and user_message:
            # User provides custom critique — delegate to run_feedback_cycle
            logger.info("User replacing validator critique with custom feedback")
            
            # Delegate to run_feedback_cycle — preserves VFS, full validation, reset limits
            return await self.run_feedback_cycle(
                user_feedback=user_message,
                history=history or [],
                on_user_decision=on_user_decision,
            )
        
        return None
    
    
    
    # ========================================================================
    # INTERNAL: FEEDBACK LOOP
    # ========================================================================
    
    async def _handle_ai_rejection(
        self,
        ai_result: AIValidationResult,
        user_request: str,
        history: List[Dict[str, str]],
    ) -> tuple[Optional[PipelineResult], Optional[OrchestratorFeedbackDecision]]:
        """
        Handle AI Validator rejection with feedback loop.
        
        Sends feedback to Orchestrator for revision.
        Orchestrator can ACCEPT (revise) or OVERRIDE (disagree with validator).
        
        Returns:
            Tuple of (PipelineResult if new code generated, OrchestratorFeedbackDecision)
        """
        if not self.feedback_loop.can_revise_instruction():
            logger.warning("Feedback loop: max revisions reached")
            self._notify_stage("FEEDBACK", "❌ Достигнут лимит попыток исправления", None)
            return None, None
        
        # Add validator feedback to loop state
        self.feedback_loop.add_validator_feedback(
            approved=ai_result.approved,
            confidence=ai_result.confidence,
            verdict=ai_result.verdict,
            critical_issues=ai_result.critical_issues,
            model_used=ai_result.model_used,
        )
        
        # Get formatted feedback for orchestrator
        feedback = self.feedback_loop.get_feedback_for_orchestrator()
        
        # Build enhanced history with feedback
        enhanced_history = history.copy()
        
        if feedback.get("validator_feedback"):
            enhanced_history.append({
                "role": "user",
                "content": f"""[VALIDATOR FEEDBACK]

{feedback['validator_feedback']}

Please analyze this feedback and decide:
1. If you AGREE with the validator's critique → respond with **My decision:** ACCEPT and provide revised instruction
2. If you DISAGREE with the validator → respond with **My decision:** OVERRIDE and explain why the code is actually correct

Remember: You can override the validator if you believe the critique is incorrect or based on misunderstanding.""",
            })
        
        # === NOTIFY: Orchestrator analyzing feedback ===
        self._notify_stage("ORCHESTRATOR", 
            f"Оркестратор анализирует критику валидатора (итерация {self.feedback_loop.orchestrator_revisions + 1})...", 
            {"iteration": self.feedback_loop.orchestrator_revisions + 1}
        )
        
        # Re-run orchestrator with feedback
        logger.info("Feedback loop: requesting orchestrator decision on validator feedback")
        
        orchestrator_result = await self._run_orchestrator(
            user_request=user_request,
            history=enhanced_history,
            orchestrator_model=self._orchestrator_model,
        )
        
        # Parse Orchestrator's decision
        decision = self._parse_orchestrator_feedback_decision(orchestrator_result.raw_response)
        
        logger.info(f"Orchestrator decision: {decision.decision} - {decision.reasoning[:100]}...")
        
        # === NOTIFY: Orchestrator's decision ===
        self._notify_stage("ORCHESTRATOR_DECISION", 
            f"Решение Оркестратора: {decision.decision}", 
            {"decision": decision.decision, "reasoning": decision.reasoning}
        )
        
        # If OVERRIDE - Orchestrator disagrees with validator
        if decision.decision == "OVERRIDE":
            logger.info("Orchestrator overrode validator - proceeding to tests")
            self._notify_stage("ORCHESTRATOR_DECISION", 
                "Оркестратор НЕ согласен с валидатором — код считается корректным", 
                None
            )
            # Don't generate new code, return None for result but with decision
            return None, decision
        
        # If ACCEPT - generate new code based on revised instruction
        self._notify_stage("ORCHESTRATOR_DECISION", 
            "Оркестратор СОГЛАСЕН с валидатором — генерируем исправленный код", 
            None
        )
        
        # Clear VFS for new attempt
        self.vfs.discard_all()
        
        # Record revision
        self.feedback_loop.record_orchestrator_revision(
            reason=f"AI Validator rejected: {ai_result.verdict}",
            previous_instruction=self._pending_orchestrator_instruction,
            new_instruction=orchestrator_result.instruction,
        )
        
        # === NOTIFY: New instruction ===
        if orchestrator_result.instruction:
            self._notify_stage("INSTRUCTION", 
                f"Новая инструкция для Code Generator (итерация {self.feedback_loop.orchestrator_revisions})", 
                {"instruction": orchestrator_result.instruction[:500] + "..." if len(orchestrator_result.instruction) > 500 else orchestrator_result.instruction}
            )
        
        # === NOTIFY: Code generation ===
        self._notify_stage("CODE_GEN", "Генерация исправленного кода...", None)
        
        # Generate new code
        code_blocks, _ = await self._run_code_generator(
            instruction=orchestrator_result.instruction,
            target_file=orchestrator_result.target_file,
            target_files=getattr(orchestrator_result, 'target_files', []),  # NEW
        )
        
        if not code_blocks:
            self._notify_stage("CODE_GEN", "❌ Code Generator не вернул код", None)
            return None, decision
        
        self._notify_stage("CODE_GEN", 
            f"✅ Сгенерировано {len(code_blocks)} блок(ов) кода", 
            {"files": [b.file_path for b in code_blocks]}
        )
        
        # Stage and validate again
        await self._stage_code_blocks(code_blocks)
        
        # === NOTIFY: Validation ===
        self._notify_stage("VALIDATION", "Валидация исправленного кода...", None)
        
        validation_result = await self._run_validation(include_tests=False)
        
        self._notify_stage("VALIDATION", 
            "✅ Валидация пройдена" if validation_result.success else f"⚠️ Ошибок: {validation_result.error_count}", 
            {"success": validation_result.success, "error_count": validation_result.error_count}
        )
        
        # === NOTIFY: AI Validation of new code ===
        self._notify_stage("AI_VALIDATION", "AI Validator проверяет исправленный код...", None)
        
        new_ai_result = await self._run_ai_validation(
            user_request=user_request,
            instruction=orchestrator_result.instruction,
            code_blocks=code_blocks,
        )
        
        self._notify_stage("AI_VALIDATION", 
            "✅ AI Validator одобрил" if new_ai_result.approved else "⚠️ AI Validator снова отклонил", 
            {"approved": new_ai_result.approved, "confidence": new_ai_result.confidence}
        )
        
        # === NOTIFY: Tests ===
        self._notify_stage("TESTS", "Запуск тестов...", None)
        
        validation_with_tests = await self._run_validation(include_tests=True)
        
        test_issues = [i for i in validation_with_tests.issues if i.level == ValidationLevel.TESTS]
        if test_issues:
            self._notify_stage("TESTS", f"❌ {len(test_issues)} тестов провалено", None)
        else:
            self._notify_stage("TESTS", "✅ Все тесты прошли", None)
        
        # Build pending changes
        self._pending_changes = await self._build_pending_changes(
            code_blocks=code_blocks,
            validation_passed=validation_with_tests.success,
            ai_validation_passed=new_ai_result.approved,
        )
        
        self._pending_orchestrator_instruction = orchestrator_result.instruction
        
        # Determine success
        success = (
            (validation_with_tests.success or validation_with_tests.error_count == 0) and
            (new_ai_result.approved or len(test_issues) == 0)
        )
        
        return PipelineResult(
            success=success,
            status=PipelineStatus.AWAITING_CONFIRMATION if success else PipelineStatus.FAILED,
            analysis=orchestrator_result.analysis,
            instruction=orchestrator_result.instruction,
            code_blocks=code_blocks,
            validation_result=validation_with_tests.to_dict(),
            ai_validation_result=new_ai_result.to_dict(),
            pending_changes=self._pending_changes,
            diffs=self.vfs.get_all_diffs(),
            feedback_iterations=self.feedback_loop.orchestrator_revisions,
        ), decision
            
    async def _handle_validation_errors(
        self,
        validation_result: ValidationResult,
        user_request: str,
        history: List[Dict[str, str]],
    ) -> Optional[PipelineResult]:
        """
        Handle validation errors by sending them to Orchestrator for fix.
        
        Only called for BLOCKING errors (syntax).
        Non-blocking errors are passed as feedback but don't stop pipeline.
        
        Args:
            validation_result: Result with validation errors
            user_request: Original user request
            history: Conversation history
            
        Returns:
            PipelineResult with fixed code or None if fix failed
        """
        from app.agents.feedback_handler import create_validation_error_feedback
        
        if not self.feedback_loop.can_revise_instruction():
            logger.warning("Cannot fix validation errors: max revisions reached")
            return None
        
        # Format errors for Orchestrator
        feedback = create_validation_error_feedback(validation_result.to_dict())
        if not feedback:
            return None
        
        # Build enhanced history with errors
        enhanced_history = history.copy()
        enhanced_history.append({
            "role": "user",
            "content": f"""[VALIDATION ERRORS - MUST FIX]

{feedback.to_prompt_format()}

Your generated code has validation errors that MUST be fixed.
Please analyze the errors and provide a revised instruction that fixes them.

Focus on:
1. Syntax errors (missing colons, brackets, indentation)
2. Import errors (wrong module names, missing packages)
3. Type errors (if enabled)

Provide a corrected version of your instruction.""",
        })
        
        logger.info("Requesting Orchestrator to fix validation errors...")
        
        # Re-run orchestrator with errors
        orchestrator_result = await self._run_orchestrator(
            user_request=user_request,
            history=enhanced_history,
            orchestrator_model=self._orchestrator_model,
        )
        
        # Clear VFS and generate new code
        self.vfs.discard_all()
        
        self.feedback_loop.record_orchestrator_revision(
            reason=f"Fixing {validation_result.error_count} validation errors",
            previous_instruction=self._pending_orchestrator_instruction,
            new_instruction=orchestrator_result.instruction,
        )
        
        code_blocks, _ = await self._run_code_generator(
            instruction=orchestrator_result.instruction,
            target_file=orchestrator_result.target_file,
            target_files=getattr(orchestrator_result, 'target_files', []),  # NEW
        )
        
        if code_blocks:
            await self._stage_code_blocks(code_blocks)
            
            # Re-validate
            new_validation = await self._run_validation(include_tests=False)
            
            return PipelineResult(
                success=new_validation.success or new_validation.error_count == 0,
                status=PipelineStatus.VALIDATING,
                instruction=orchestrator_result.instruction,
                code_blocks=code_blocks,
                validation_result=new_validation.to_dict(),
            )
        
        return None
    
    
    
    
    async def _handle_validation_errors_with_feedback(
        self,
        validation_result: ValidationResult,
        user_request: str,
        history: List[Dict[str, str]],
    ) -> Optional[PipelineResult]:
        """
        Handle validation errors with stage notifications.
        
        Similar to _handle_validation_errors but with progress feedback.
        """
        from app.agents.feedback_handler import create_validation_error_feedback
        
        if not self.feedback_loop.can_revise_instruction():
            self._notify_stage("FEEDBACK", "❌ Достигнут лимит попыток исправления", None)
            return None
        
        feedback = create_validation_error_feedback(validation_result.to_dict())
        if not feedback:
            return None
        
        self._notify_stage("FEEDBACK", 
            f"Отправка {validation_result.error_count} ошибок Оркестратору (попытка {self.feedback_loop.orchestrator_revisions + 1}/{self.feedback_loop.max_orchestrator_revisions})", 
            None
        )
        
        enhanced_history = history.copy()
        enhanced_history.append({
            "role": "user",
            "content": f"""[VALIDATION ERRORS - MUST FIX]

{feedback.to_prompt_format()}

Your generated code has validation errors that MUST be fixed.
Please analyze the errors and provide a revised instruction.""",
        })
        
        self._notify_stage("ORCHESTRATOR", "Оркестратор анализирует ошибки...", {
            "iteration": self.feedback_loop.orchestrator_revisions + 1,
        })
        
        orchestrator_result = await self._run_orchestrator(
            user_request=user_request,
            history=enhanced_history,
            orchestrator_model=self._orchestrator_model,
        )
        
        self.vfs.discard_all()
        
        self.feedback_loop.record_orchestrator_revision(
            reason=f"Fixing {validation_result.error_count} validation errors",
            previous_instruction=self._pending_orchestrator_instruction,
            new_instruction=orchestrator_result.instruction,
        )
        
        # Notify about new instruction
        if orchestrator_result.instruction:
            self._notify_stage("INSTRUCTION", "Новая инструкция для Code Generator", {
                "instruction": orchestrator_result.instruction,
                "iteration": self.feedback_loop.orchestrator_revisions,
            })
        
        self._notify_stage("CODE_GEN", "Генерация исправленного кода...", None)
        
        code_blocks, _ = await self._run_code_generator(
            instruction=orchestrator_result.instruction,
            target_file=orchestrator_result.target_file,
            target_files=getattr(orchestrator_result, 'target_files', []),  # NEW
        )
        
        if code_blocks:
            await self._stage_code_blocks(code_blocks)
            
            self._notify_stage("VALIDATION", "Повторная валидация...", None)
            new_validation = await self._run_validation(include_tests=False)
            
            # Notify validation result
            self._notify_stage("VALIDATION", 
                "✅ Ошибки исправлены" if new_validation.success else f"⚠️ Осталось {new_validation.error_count} ошибок",
                {"success": new_validation.success}
            )
            
            return PipelineResult(
                success=new_validation.success or new_validation.error_count == 0,
                status=PipelineStatus.VALIDATING,
                instruction=orchestrator_result.instruction,
                code_blocks=code_blocks,
                validation_result=new_validation.to_dict(),
            )
        
        return None    
    # ========================================================================
    # INTERNAL: HELPERS
    # ========================================================================
    
    async def _build_pending_changes(
        self,
        code_blocks: List[ParsedCodeBlock],
        validation_passed: bool,
        ai_validation_passed: bool,
    ) -> List[PendingChange]:
        """Build list of pending changes for user review.
        
        Uses VFS staged content as the source of truth, since code blocks
        have already been applied to VFS during _stage_code_blocks.
        """
        pending = []
        
        for block in code_blocks:
            # Get the staged content from VFS (this is what will be committed)
            staged_content = self.vfs.read_file(block.file_path)
            
            # Get original content for comparison
            original_content = self.vfs.read_file_original(block.file_path) or ""
            
            if staged_content is not None:
                # VFS has staged content - use it directly
                result = ModifyResult(
                    success=True,
                    new_content=staged_content,
                    message=f"Staged content from VFS ({block.mode})",
                    changes_made=[f"Applied {block.mode} on {block.file_path}"],
                )
            else:
                # Fallback: apply code block to original content
                # This shouldn't normally happen if _stage_code_blocks succeeded
                if block.code is None:
                    logger.error(f"_build_pending_changes: block.code is None for {block.file_path}")
                    result = ModifyResult(
                        success=False,
                        new_content="",
                        message="Error: block.code is None",
                        changes_made=[]
                    )
                else:
                    try:
                        result = self.file_modifier.apply_code_block(original_content, block)
                        logger.warning(
                            f"_build_pending_changes: No staged content for {block.file_path}, "
                            f"falling back to apply_code_block (success={result.success})"
                        )
                    except Exception as e:
                        logger.error(f"Failed to apply code block for {block.file_path}: {e}")
                        result = ModifyResult(
                            success=False,
                            new_content="",
                            message=f"Error: {e}",
                            changes_made=[]
                        )            
            
            pending.append(PendingChange(
                file_path=block.file_path,
                code_block=block,
                modify_result=result,
                validation_passed=validation_passed,
                ai_validation_passed=ai_validation_passed,
            ))
        
        logger.info(f"_build_pending_changes: Built {len(pending)} pending changes")
        return pending

    def _accumulate_result_from_vfs(
        self,
        result: PipelineResult,
        blocks_by_file: Dict[str, ParsedCodeBlock],
        validation_passed: bool,
        ai_validation_passed: bool,
    ) -> None:
        """
        Accumulate the final set of pending changes from VFS state.

        VFS is the source of truth, NOT the most recent generation. Every
        staged file in VFS — including files staged in previous iterations or
        reworks — is collected into the pipeline result, so the user sees the
        full set of changes without losing anything from earlier iterations.

        The representative code block is taken from ``blocks_by_file`` when
        available; for files staged without a known representative block a
        minimal ``ParsedCodeBlock`` is synthesized for UI/history purposes —
        it is NEVER re-submitted to FileModifier.

        Staged deletions are surfaced with an empty resulting content.

        Any failure inside this method is caught and logged — it never breaks
        the pipeline result.
        """
        try:
            staged_files = self.vfs.get_staged_files()
            pending: List[PendingChange] = []

            for path in staged_files:
                change = self.vfs.get_change(path)
                if change is None:
                    continue
                if not change.has_changes:
                    continue

                # Representative code block: prefer the latest known generation
                rep_block = blocks_by_file.get(path)
                if rep_block is None:
                    try:
                        mode_value = (
                            change.change_type.value.upper()
                            if hasattr(change.change_type, "value")
                            else str(change.change_type).upper()
                        )
                    except Exception:
                        mode_value = "REPLACE_FILE"
                    new_code = change.new_content if change.new_content is not None else ""
                    rep_block = ParsedCodeBlock(
                        file_path=path,
                        mode=mode_value,
                        code=new_code,
                    )

                # Build ModifyResult directly from VFS state
                if change.is_deletion:
                    modify_result = ModifyResult(
                        success=True,
                        new_content="",
                        message="Accumulated from VFS (staged deletion)",
                        changes_made=[f"Staged deletion of {path}"],
                    )
                else:
                    new_content = change.new_content if change.new_content is not None else ""
                    modify_result = ModifyResult(
                        success=True,
                        new_content=new_content,
                        message="Accumulated from VFS (staged)",
                        changes_made=[f"Staged file content for {path}"],
                    )

                pending.append(PendingChange(
                    file_path=path,
                    code_block=rep_block,
                    modify_result=modify_result,
                    validation_passed=validation_passed,
                    ai_validation_passed=ai_validation_passed,
                ))

            result.code_blocks = [p.code_block for p in pending]
            result.pending_changes = pending
            self._pending_changes = pending
            result.diffs = self.vfs.get_all_diffs()

            logger.info(
                f"_accumulate_result_from_vfs: accumulated {len(pending)} changes "
                f"from VFS (staged={len(staged_files)})"
            )
        except Exception as e:
            logger.warning(f"_accumulate_result_from_vfs failed: {e}", exc_info=True)
    
    
    
    def _update_status(self, status: PipelineStatus, message: str = ""):
        """Update pipeline status and notify callback"""
        self.status = status
        logger.info(f"Pipeline status: {status.value} - {message}")
        
        if self._on_status:
            self._on_status(status, message)
    
    # ========================================================================
    # PROPERTIES
    # ========================================================================
    
    @property
    def has_pending_changes(self) -> bool:
        """Check if there are pending changes awaiting confirmation"""
        return len(self._pending_changes) > 0
    
    @property
    def pending_files(self) -> List[str]:
        """Get list of files with pending changes"""
        return [c.file_path for c in self._pending_changes]
    
    
    async def _apply_pending_deletions(self) -> List[Dict[str, Any]]:
        """
        Apply pending deletions by either deleting files or commenting out code.

        For FILE deletions: stages file for removal.
        For METHOD/FUNCTION/CLASS deletions: comments out the code in the VFS.

        Returns:
            List of dicts with deletion results.
        """
        results: List[Dict[str, Any]] = []

        for deletion in self._pending_deletions:
            try:
                # Choose deletion method based on type
                if deletion.target_type == "FILE":
                    result = await self._delete_file(deletion)
                else:
                    # METHOD, FUNCTION, CLASS -> comment out
                    result = await self._comment_out_code(deletion)

                results.append({
                    "target": deletion.target_name,
                    "type": deletion.target_type,
                    "file": deletion.file_path,
                    "parent_class": deletion.parent_class,
                    "reason": deletion.reason,
                    "success": result.get("success", False),
                    "error": result.get("error"),
                    "note": result.get("note"),
                })

                if result.get("success"):
                    if deletion.target_type == "FILE":
                        logger.info(f"Staged deletion of file: {deletion.file_path}")
                    else:
                        logger.info(
                            f"Commented out {deletion.target_type} '{deletion.target_name}' "
                            f"in {deletion.file_path}"
                        )
                else:
                    logger.warning(
                        f"Failed to delete '{deletion.target_name}': {result.get('error')}"
                    )

            except Exception as e:
                logger.error(f"Error applying deletion '{deletion.target_name}': {e}")
                results.append({
                    "target": deletion.target_name,
                    "type": deletion.target_type,
                    "file": deletion.file_path,
                    "parent_class": deletion.parent_class,
                    "reason": deletion.reason,
                    "success": False,
                    "error": str(e),
                })

        # Clear pending deletions after processing
        self._pending_deletions = []

        return results
    
    
    async def _delete_file(self, deletion: PendingDeletion) -> Dict[str, Any]:
        """
        Stage a whole file for deletion.
        
        The file will be removed when changes are committed.
        
        Args:
            deletion: PendingDeletion with target_type="FILE"
            
        Returns:
            Dict with 'success' and optionally 'error' or 'note'
        """
        from app.services.virtual_fs import ChangeType
        
        file_path = deletion.file_path
        
        # Check if file exists in VFS or on disk
        exists_in_vfs = self.vfs.file_exists(file_path)
        exists_on_disk = Path(self.project_dir, file_path).exists()
        
        if not exists_in_vfs and not exists_on_disk:
            logger.info(f"File {file_path} already doesn't exist, skipping deletion")
            return {
                "success": True, 
                "note": "File already doesn't exist"
            }
        
        # Stage deletion in VFS
        try:
            self.vfs.stage_change(file_path, "", ChangeType.DELETE)
            logger.info(f"Staged file deletion: {file_path}")
            return {"success": True}
        except Exception as e:
            logger.error(f"Failed to stage deletion of {file_path}: {e}")
            return {
                "success": False,
                "error": str(e)
            }    
    
    async def _comment_out_code(self, deletion: PendingDeletion) -> Dict[str, Any]:
        """
        Comment out a method/function/class in a file (staged into the VFS).

        Strategy:
          - Python (.py): use the `ast` module for a precise, bounded line span;
            fall back to FaultTolerantParser (Tree-sitter) on SyntaxError or miss.
          - Java/JS/TS/Go: use MultiLanguageParser (Tree-sitter) directly.

        Each target line is shifted right and the language comment prefix is inserted;
        the element end-line is clamped to file length so code BELOW is never removed.
        """
        import ast
        import os

        source = self.vfs.read_file(deletion.file_path)
        if source is None:
            return {"success": False, "error": f"File not found: {deletion.file_path}"}

        ext = os.path.splitext(deletion.file_path)[1].lower()
        comment_prefix_map = {
            ".py": "#",
            ".java": "//", ".js": "//", ".jsx": "//", ".mjs": "//",
            ".ts": "//", ".tsx": "//", ".go": "//",
        }
        ts_lang_map = {
                    '.java': 'java',
                    '.js': 'javascript', '.jsx': 'jsx', '.mjs': 'javascript',
                    '.ts': 'typescript', '.tsx': 'tsx',
                    '.go': 'go',
                }
        prefix = comment_prefix_map.get(ext)
        if prefix is None:
            return {"success": False, "error": f"Unsupported extension: {ext}"}

        element_type = {
            "METHOD": "method",
            "FUNCTION": "function",
            "CLASS": "class",
        }.get(deletion.target_type, "all")

        lines = source.splitlines(keepends=True)
        total_lines = len(lines)
        if total_lines == 0:
            return {"success": False, "error": "File is empty"}

        start_line0: Optional[int] = None
        end_line_excl: Optional[int] = None

        # ============ Branch A: Python (ast first, Tree-sitter fallback) ============
        if ext == ".py":
            target_node = None
            try:
                tree = ast.parse(source)
                if deletion.target_type == "METHOD" and deletion.parent_class:
                    for node in ast.walk(tree):
                        if isinstance(node, ast.ClassDef) and node.name == deletion.parent_class:
                            for item in node.body:
                                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                                        and item.name == deletion.target_name:
                                    target_node = item
                                    break
                            break
                elif deletion.target_type == "FUNCTION":
                    for node in ast.iter_child_nodes(tree):
                        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                                and node.name == deletion.target_name:
                            target_node = node
                            break
                elif deletion.target_type == "CLASS":
                    for node in ast.iter_child_nodes(tree):
                        if isinstance(node, ast.ClassDef) and node.name == deletion.target_name:
                            target_node = node
                            break

                if target_node is not None:
                    start_line0 = target_node.lineno - 1
                    end_line_excl = target_node.end_lineno
            except SyntaxError:
                logger.info(
                    f"Python ast.parse failed for {deletion.file_path}, "
                    f"falling back to FaultTolerantParser"
                )
                target_node = None

            # Tree-sitter fallback
            if start_line0 is None and self.ts_parser:
                try:
                    element = self.ts_parser.find_element(
                        source,
                        "python",
                        deletion.target_name,
                        element_type=element_type,
                    )
                    if element:
                        start_line0 = element["start_line"] - 1
                        end_line_excl = element["end_line"]
                except Exception as e:
                    logger.warning(
                        f"FaultTolerantParser.find_element failed for "
                        f"{deletion.target_name} in {deletion.file_path}: {e}"
                    )

        # ============ Branch B: Non-Python (Java/JS/TS/Go via MultiLanguageParser) ====
        else:
            ts_lang = ts_lang_map.get(ext)
            if ts_lang is None:
                return {"success": False, "error": f"No tree-sitter language for {ext}"}
            if self.ml_parser:
                try:
                    element = self.ml_parser.find_element(
                        source,
                        ts_lang,
                        deletion.target_name,
                        element_type=element_type,
                        parent_name=deletion.parent_class if deletion.target_type == "METHOD" else None,
                    )
                    if element:
                        start_line0 = element["start_line"] - 1
                        end_line_excl = element["end_line"]
                except Exception as e:
                    logger.warning(
                        f"MultiLanguageParser.find_element failed for "
                        f"{deletion.target_name} in {deletion.file_path}: {e}"
                    )

        if start_line0 is None or end_line_excl is None:
            return {
                "success": False,
                "error": f"{deletion.target_type} '{deletion.target_name}' "
                        f"not found in {deletion.file_path}",
            }

        # CRITICAL CLAMP — prevents removing code below the element
        start_line0 = max(0, start_line0)
        end_line_excl = min(end_line_excl, total_lines)
        if start_line0 >= end_line_excl:
            return {"success": False, "error": "Invalid element range"}

        # === HARDENED: Verify target line actually contains element keyword ===
        # This defensive check ensures we're commenting the right thing
        target_line = lines[start_line0].strip() if start_line0 < len(lines) else ""
        element_keywords = {
            "METHOD": ("def ", "async def "),
            "FUNCTION": ("def ", "async def "),
            "CLASS": ("class ",),
        }
        keywords = element_keywords.get(deletion.target_type, ())
        
        # Only warn if keywords are present but target name not found
        # (some edge cases like decorators might not have the name on first line)
        has_keyword = any(kw in target_line for kw in keywords)
        has_target_name = deletion.target_name in target_line
        
        if has_keyword and not has_target_name:
            logger.warning(
                f"Target line for {deletion.target_name} may not contain the element name. "
                f"Line: {target_line[:80]}"
            )

        # Comment out the lines
        commented_lines = []
        for i in range(start_line0, end_line_excl):
            line = lines[i]
            if line.strip():
                # Preserve indentation, add comment prefix
                stripped = line.lstrip()
                indent = line[:len(line) - len(stripped)]
                commented_lines.append(f"{indent}{prefix} {stripped}")
            else:
                # Keep empty lines as-is
                commented_lines.append(line)

        # Ensure trailing newline is preserved
        new_lines = lines[:start_line0] + commented_lines + lines[end_line_excl:]
        new_source = "".join(new_lines)
        
        # Handle missing trailing newline
        if new_source and not new_source.endswith('\n'):
            new_source += '\n'

        from app.services.virtual_fs import ChangeType
        try:
            self.vfs.stage_change(deletion.file_path, new_source, ChangeType.MODIFY)
            logger.info(
                f"Commented out {deletion.target_type} '{deletion.target_name}' "
                f"in {deletion.file_path} (lines {start_line0 + 1}-{end_line_excl})"
            )
            return {
                "success": True,
                "note": f"Commented out {end_line_excl - start_line0} lines"
            }
        except Exception as e:
            logger.error(
                f"Failed to stage commented-out code in {deletion.file_path}: {e}"
            )
            return {"success": False, "error": str(e)}
    
    
    def _format_generated_code_for_context(self, code_blocks: List[ParsedCodeBlock]) -> str:
        """
        Format generated code for Orchestrator context.
        
        This is shown to Orchestrator when there's an error so it can see 
        exactly what Code Generator produced from its instruction.
        
        Args:
            code_blocks: List of generated code blocks
            
        Returns:
            Formatted string for inclusion in feedback
        """
        if not code_blocks:
            return ""
        
        parts = [
            "## 📝 Generated Code (from your instruction):",
            "Review this to understand what Code Generator produced:\n"
        ]
        
        for i, block in enumerate(code_blocks, 1):
            mode_str = block.mode if isinstance(block.mode, str) else str(block.mode)
            parts.append(f"### Block {i}: `{block.file_path}`")
            parts.append(f"**MODE:** `{mode_str}`")
            
            if block.target_class:
                parts.append(f"**TARGET_CLASS:** `{block.target_class}`")
            if block.target_method:
                parts.append(f"**TARGET_METHOD:** `{block.target_method}`")
            if block.target_function:
                parts.append(f"**TARGET_FUNCTION:** `{block.target_function}`")
            if block.insert_after:
                parts.append(f"**INSERT_AFTER:** `{block.insert_after}`")
            if block.insert_before:
                parts.append(f"**INSERT_BEFORE:** `{block.insert_before}`")
            
            # Truncate very long code
            code_preview = block.code
            code_lines = code_preview.split('\n')
            if len(code_lines) > 60:
                code_preview = '\n'.join(code_lines[:60])
                code_preview += f"\n\n... [{len(code_lines) - 60} more lines truncated]"
            
            parts.append(f"```python\n{code_preview}\n```")
            parts.append("")
        
        return "\n".join(parts)    
    
    
    def _format_new_files_context(
        self, 
        error_locations: Optional[Dict[str, List[int]]] = None, 
        max_tokens: int = 50000
    ) -> str:
        """
        Format content of ALL staged files (new and modified) for Orchestrator feedback.
        
        Shows files that were created or modified during this session so Orchestrator
        can see exactly what Code Generator produced and fix errors.
        
        Args:
            error_locations: Dict of {file_path: [line_numbers]} for highlighting
            max_tokens: Maximum tokens to include
            
        Returns:
            Formatted string with file contents, or empty string if no staged files
        """
        # Get all staged files content with token limit
        staged_content = self.vfs.get_all_staged_content_with_token_limit(max_tokens, error_locations)
        
        if not staged_content:
            logger.debug("_format_new_files_context: No staged files to include")
            return ""

        # Categorize files as NEW or MODIFIED
        new_files = set()
        modified_files = set()
        for file_path in staged_content.keys():
            change = self.vfs.get_change(file_path)
            if change and change.original_content is None:
                new_files.add(file_path)
            else:
                modified_files.add(file_path)

        parts = [
            "## 📁 Staged Files (preserved from previous iterations):",
            "",
            f"**New files:** {len(new_files)} | **Modified files:** {len(modified_files)}",
            "",
            "These files contain your generated code. Review them to identify errors.",
            "",
        ]
        
        for file_path, content in staged_content.items():
            # Determine file status
            if file_path in new_files:
                status = "🆕 NEW"
            else:
                status = "📝 MODIFIED"
            
            parts.append(f"### `{file_path}` ({status})")
            
            # Check if content was truncated
            if "... [lines" in content or "[truncated" in content:
                parts.append("⚠️ *File truncated due to size. Showing error context only.*")
            
            # Detect language for syntax highlighting
            if file_path.endswith('.py'):
                lang = "python"
            elif file_path.endswith(('.js', '.ts')):
                lang = "javascript"
            elif file_path.endswith('.json'):
                lang = "json"
            else:
                lang = ""
            
            parts.append(f"```{lang}")
            parts.append(content)
            parts.append("```")
            parts.append("")
        
        parts.append("---")
        parts.append("")
        parts.append("**Important:** These files exist in VFS and will be validated.")
        parts.append("You must either:")
        parts.append("1. **Fix errors** in these files by providing corrected instruction")
        parts.append("2. **Delete the file** if it's not needed (use DELETE operation)")
        parts.append("")
        
        logger.info(f"_format_new_files_context: Included {len(staged_content)} staged files in feedback")
        
        return "\n".join(parts)
    
    
    def get_stats(self) -> Dict[str, Any]:
        """Get pipeline statistics"""
        return {
            "status": self.status.value,
            "pending_changes": len(self._pending_changes),
            "feedback_iterations": self.feedback_loop.orchestrator_revisions if self.feedback_loop else 0,
            "ai_validator_stats": self.ai_validator.stats,
        }
        
        