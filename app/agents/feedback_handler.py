# app/agents/feedback_handler.py
"""
Feedback Handler for Agent Mode.

Manages different types of feedback:
1. VALIDATOR_FEEDBACK — from AI Validator (can be analyzed and optionally rejected by Orchestrator)
2. USER_FEEDBACK — from user (MUST be acted upon, cannot be rejected without justification)
3. TEST_ERRORS — from test execution (requires root cause analysis)

This separation is CRITICAL for proper agent behavior:
- Validator feedback: Orchestrator can analyze and decide to override
- User feedback: Orchestrator MUST address, can only reject after providing justification to user
- Test errors: Orchestrator must analyze logs and continue debugging
"""

from __future__ import annotations
import logging
from dataclasses import dataclass, field
from enum import Enum
from datetime import datetime


@dataclass
class JavaSyntaxErrorFeedback:
    """
    Feedback for Java syntax errors that could not be auto-fixed.
    
    Indicates that the generated Java code has syntax errors that
    the auto-fix system could not resolve, and the code must be
    regenerated with correct syntax.
    """
    file_path: str
    errors: List[str]
    error_lines: List[Optional[int]]
    was_fix_attempted: bool = True
    
    def to_prompt_format(self) -> str:
        """Format for inclusion in Orchestrator prompt."""
        parts = []
        parts.append("🔴 JAVA SYNTAX ERROR — AUTO-FIX FAILED (Source: Tree-sitter)")
        parts.append("=" * 60)
        parts.append(f"File: {self.file_path}")
        parts.append("Status: Auto-correction was attempted and ROLLED BACK (unfixable errors remain)")
        parts.append("")
        parts.append("Errors detected by Tree-sitter:")
        
        for error, line in zip(self.errors, self.error_lines):
            if line is not None:
                parts.append(f"  • Line {line}: {error}")
            else:
                parts.append(f"  • {error}")
        
        parts.append("")
        parts.append("REQUIRED ACTION:")
        parts.append("Your Java code has SYNTAX ERRORS that cannot be auto-fixed.")
        parts.append("You MUST regenerate the Java code with correct syntax.")
        parts.append("Common Java syntax issues: missing semicolons, unmatched braces, incorrect method signatures.")
        parts.append("Do NOT just rearrange the same code — write syntactically correct Java.")
        parts.append("=" * 60)
        
        return "\n".join(parts)
    
    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary."""
        return {
            "source": "java_syntax_error",
            "file_path": self.file_path,
            "errors": self.errors,
            "error_lines": self.error_lines,
            "was_fix_attempted": self.was_fix_attempted,
        }

from typing import List, Dict, Any, Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from app.services.runtime_tester import RuntimeTestSummary, TestResult

logger = logging.getLogger(__name__)


class FeedbackSource(Enum):
    """Source of feedback — determines how Orchestrator must handle it."""
    VALIDATOR = "validator"      # From AI Validator — can be overridden
    USER = "user"                # From user — MUST be addressed
    TEST_ERROR = "test_error"    # From test execution — requires debugging
    SYNTAX_ERROR = "syntax"      # From syntax checker — must be fixed
    TEST_RUN = "test_run"        # NEW: From run_project_tests tool
    VALIDATION_ERROR = "validation"   # NEW: From ChangeValidator (technical errors)


class StagingErrorType(Enum):
    """Classification of staging errors with AI-friendly descriptions and solutions."""
    # Target not found errors
    CLASS_NOT_FOUND = "class_not_found"
    METHOD_NOT_FOUND = "method_not_found"
    FUNCTION_NOT_FOUND = "function_not_found"
    INSERT_PATTERN_NOT_FOUND = "insert_pattern_not_found"
    REPLACE_PATTERN_NOT_FOUND = "replace_pattern_not_found"
    INSERT_AFTER_TARGET_NOT_FOUND = "insert_after_target_not_found"
    INSERT_BEFORE_TARGET_NOT_FOUND = "insert_before_target_not_found"

    # Missing required parameters
    MISSING_TARGET_CLASS = "missing_target_class"
    MISSING_TARGET_METHOD = "missing_target_method"
    MISSING_TARGET_FUNCTION = "missing_target_function"
    INVALID_TARGET_SELECTION = "invalid_target_selection"

    # Mode/parser errors
    INVALID_MODE = "invalid_mode"
    PARSER_UNAVAILABLE = "parser_unavailable"
    
    # Validation errors
    SYNTAX_VALIDATION_FAILED = "syntax_validation_failed"
    PRE_EXISTING_CORRUPTION = "pre_existing_corruption"
    
    # Structural integrity errors (e.g. unintended code deletion)
    INTEGRITY_FAILURE = "integrity_failure"
    
    # === NEW: AI repair cascade errors ===
    AI_CASCADE_FAILED = "ai_cascade_failed"
    STRUCTURAL_APPLY_FAILED = "structural_apply_failed"
    
    # === NEW: System/infrastructure errors ===
    STAGING_SYSTEM_ERROR = "staging_system_error"
    SYSTEM_ERROR = "system_error"

    INVALID_CODE_FORMAT = "invalid_code_format"
    # Ambiguous pattern — matched more than one location
    AMBIGUOUS_REPLACE_PATTERN = "ambiguous_replace_pattern"
    
    # Ambiguous method target — uniquely not found within class, but multiple exist globally
    AMBIGUOUS_TARGET_METHOD = "ambiguous_target_method"

    # Generic fallback
    UNKNOWN = "unknown"

# советы по ошибкам стенджинга
def get_staging_error_guidance(error_type: StagingErrorType) -> dict:
    """Returns AI-friendly description and solution algorithm for each staging error type.

    Canonical Python-mode vocabulary used throughout this guidance is limited to
    ``REPLACE_FILE``, ``REPLACE_METHOD``, ``INSERT_INTO_CLASS``,
    ``PY REPLACE CLASS/FUNCTION``, ``PY PATCH IN METHOD/FUNCTION``,
    ``PY REPLACE IN METHOD/FUNCTION``, ``PY_REPLACE_EXISTING`` and
    ``PY_INSERT_NEW``. Frozen non-Python ``DIFF_*`` names remain unchanged and
    may still be referenced in the non-Python guidance. Metadata field names
    such as ``REPLACE_PATTERN``, ``REPLACE_PATTERN_LINE``, ``TARGET_CLASS``,
    ``TARGET_METHOD``, ``TARGET_FUNCTION``, ``INSERT_AFTER``,
    ``INSERT_BEFORE``, ``INSERT_AFTER_TARGET``, ``INSERT_BEFORE_TARGET``,
    ``ANCHOR_PATTERN`` and ``MODE`` are fields, not modes, and must remain
    verbatim wherever they appear.
    """
    guidance_map = {
        StagingErrorType.CLASS_NOT_FOUND: {
            "description": "The class specified in TARGET_CLASS does not exist in the file.",
            "cause": "Typo in class name, wrong file, or class was renamed/removed.",
            "solution": "1. Use read_file to verify the exact class name. 2. Check for typos (case-sensitive). 3. If the class does not exist, use PY_INSERT_NEW to add a new Python class. 4. To replace a whole class, use PY REPLACE CLASS/FUNCTION with TARGET_CLASS. 5. For interior changes, use PY REPLACE IN METHOD/FUNCTION. 6. If the class is in a different file, update the FILE path.",
            "mode_hint": "Use PY_INSERT_NEW for a genuinely new class; use PY REPLACE CLASS/FUNCTION with TARGET_CLASS for a whole-class replacement; use PY REPLACE IN METHOD/FUNCTION for interior changes.",
        },
        StagingErrorType.METHOD_NOT_FOUND: {
            "description": "The method specified in TARGET_METHOD does not exist in the target class.",
            "cause": "Typo in method name, method is in different class, or method doesn't exist yet.",
            "solution": "1. Verify method name spelling (case-sensitive). 2. Check if method is in the correct class. 3. If method doesn't exist, use INSERT_INTO_CLASS to add it. 4. If method is a standalone function, use PY REPLACE CLASS/FUNCTION with TARGET_FUNCTION.",
                "mode_hint": "Use INSERT_INTO_CLASS to add a new method, or PY REPLACE CLASS/FUNCTION with TARGET_FUNCTION if it is not in a class",
        },
        StagingErrorType.FUNCTION_NOT_FOUND: {
            "description": "The function specified in TARGET_FUNCTION does not exist at module level.",
            "cause": "Typo in function name, function is inside a class (method), or function doesn't exist.",
            "solution": "1. Verify function name spelling. 2. Check if function is actually a method inside a class. 3. If it's a method, use PY REPLACE IN METHOD/FUNCTION with TARGET_CLASS and TARGET_METHOD. 4. If the function doesn't exist, use PY_INSERT_NEW.",
                "mode_hint": "Use PY REPLACE IN METHOD/FUNCTION if the target is inside a class",
        },
        StagingErrorType.INSERT_PATTERN_NOT_FOUND: {
            "description": "The pattern specified in INSERT_AFTER or INSERT_BEFORE was not found in the target.",
            "cause": "Pattern text doesn't match exactly, or target code structure changed.",
            "solution": "1. Read the current file content. 2. Copy the exact, complete anchor line byte-for-byte (never a truncated header, never a block-opening line unless you intend to insert inside it). 3. Ensure the anchor is unique within the target scope. 4. For Python interior insertion use PY PATCH IN METHOD/FUNCTION; for non-Python use DIFF_INSERT_TARGET with INSERT_AFTER_TARGET.",
            "mode_hint": "Use DIFF_INSERT_TARGET to insert relative to methods/classes by name",
        },
        StagingErrorType.INSERT_AFTER_TARGET_NOT_FOUND: {
            "description": "The target entity (method, class, or function) specified in INSERT_AFTER_TARGET was not found.",
            "cause": "Typo in target name, or the entity does not exist in this file.",
            "solution": "1. Verify the exact name of the method/class you want to insert after. 2. Use read_file to check the file structure. 3. Ensure the target name is correctly spelled.",
            "mode_hint": "Use INSERT_AFTER_TARGET: <name>",
        },
        StagingErrorType.INSERT_BEFORE_TARGET_NOT_FOUND: {
            "description": "The target entity (method, class, or function) specified in INSERT_BEFORE_TARGET was not found.",
            "cause": "Typo in target name, or the entity does not exist in this file.",
            "solution": "1. Verify the exact name of the method/class you want to insert before. 2. Use read_file to check the file structure. 3. Ensure the target name is correctly spelled.",
            "mode_hint": "Use INSERT_BEFORE_TARGET: <name>",
        },
        StagingErrorType.MISSING_TARGET_CLASS: {
            "description": "MODE requires TARGET_CLASS but it was not provided.",
            "cause": "Instruction specified REPLACE_METHOD or INSERT_INTO_CLASS without TARGET_CLASS.",
            "solution": "1. Add TARGET_CLASS parameter with the class name. 2. If modifying a standalone function, use PY REPLACE CLASS/FUNCTION with TARGET_FUNCTION instead. 3. Verify the class exists in the file.",
                "mode_hint": "Add TARGET_CLASS or switch to PY REPLACE CLASS/FUNCTION with TARGET_FUNCTION",
        },
        StagingErrorType.MISSING_TARGET_METHOD: {
            "description": "MODE requires TARGET_METHOD but it was not provided.",
            "cause": "Instruction specified REPLACE_METHOD without TARGET_METHOD.",
            "solution": "1. Add TARGET_METHOD parameter with the method name. 2. Verify the method exists in the target class.",
            "mode_hint": "Add TARGET_METHOD parameter",
        },
        StagingErrorType.MISSING_TARGET_FUNCTION: {
            "description": "MODE requires TARGET_FUNCTION but it was not provided.",
            "cause": "Instruction specified PY REPLACE CLASS/FUNCTION without TARGET_FUNCTION.",
            "solution": "1. Add TARGET_FUNCTION parameter with the function name. 2. Verify the function exists at module level.",
            "mode_hint": "Add TARGET_FUNCTION parameter for PY REPLACE CLASS/FUNCTION",
        },
        
        StagingErrorType.INVALID_TARGET_SELECTION: {
            "description": "PY REPLACE CLASS/FUNCTION requires exactly one of TARGET_CLASS or TARGET_FUNCTION.",
            "cause": "Both targets were provided, or neither was provided.",
            "solution": "1. To replace a whole class: keep only TARGET_CLASS. 2. To replace a whole module-level function: keep only TARGET_FUNCTION. 3. To replace both, emit two separate CODE_BLOCKs.",
            "mode_hint": "Exactly one of TARGET_CLASS / TARGET_FUNCTION per PY REPLACE CLASS/FUNCTION block.",
        },

        StagingErrorType.INVALID_MODE: {
            "description": "The specified MODE is not recognized.",
            "cause": "Typo in mode name or using unsupported mode.",
            "solution": (
                "1. Use one of the valid supported modes: "
                "REPLACE_FILE, REPLACE_METHOD, INSERT_INTO_CLASS, "
                "PY REPLACE CLASS/FUNCTION, PY PATCH IN METHOD/FUNCTION, "
                "PY REPLACE IN METHOD/FUNCTION, PY_REPLACE_EXISTING, PY_INSERT_NEW, "
                "DIFF_INSERT, DIFF_REPLACE, DIFF_REPLACE_TARGET, DIFF_INSERT_TARGET. "
                "2. Check spelling and case. "
                "3. Pick the MOST TARGETED approach that matches the intent (replacing an entire entity, making a localized change inside it, or adding a new entity) — do NOT default to REPLACE_FILE just because the previous mode was invalid. "
                "4. REPLACE_FILE should be chosen ONLY when no targeted approach can express the required change, and the REPLACE_FILE precautions MUST be followed."
            ),
            "mode_hint": (
                "Valid modes: REPLACE_FILE, REPLACE_METHOD, INSERT_INTO_CLASS, "
                "PY REPLACE CLASS/FUNCTION, PY PATCH IN METHOD/FUNCTION, "
                "PY REPLACE IN METHOD/FUNCTION, PY_REPLACE_EXISTING, PY_INSERT_NEW, "
                "DIFF_INSERT, DIFF_REPLACE, DIFF_REPLACE_TARGET, DIFF_INSERT_TARGET. "
                "Use the most targeted valid approach (replace entire entity, local change, or add new). "
                "REPLACE_FILE is the LAST RESORT only."
            ),
        },
        
        StagingErrorType.PARSER_UNAVAILABLE: {
            "description": "The code parser is not available to analyze the file structure.",
            "cause": "Tree-sitter parser failed to initialize.",
            "solution": "1. Use REPLACE_FILE mode to replace entire file content. 2. This is a system issue, not instruction issue.",
            "mode_hint": "Use REPLACE_FILE as fallback",
        },
        StagingErrorType.PRE_EXISTING_CORRUPTION: {
            "description": "The file was ALREADY syntactically broken (containing ERROR or MISSING nodes) before any changes were applied.",
            "cause": "Manual file corruption, previous failed staging, or incorrect merge.",
            "solution": "1. Use read_file to examine the file and identify pre-existing syntax errors. 2. Fix the file FIRST by rewriting the broken part using REPLACE_FILE mode. 3. Ensure the file passes basic syntax check before attempting atomic method/class replacements.",
            "mode_hint": "MANDATORY: Use REPLACE_FILE to overwrite the entire broken file. CRITICAL: You MUST preserve ALL existing working code, variables, and logic — only fix the broken syntax.",
        },
        StagingErrorType.SYNTAX_VALIDATION_FAILED: {
            "description": "The applied code change breaks the file's syntax structure, making classes/methods unparseable.",
            "cause": "Common causes: 1) Wrong indentation level (Python is indent-sensitive). 2) Incomplete code block (missing closing brackets, quotes, or colons). 3) Previous code block in the same file already broke syntax, causing cascading failures. 4) Code was inserted at wrong position breaking existing structure.",
            "solution": (
                "1. CHECK INDENTATION: Ensure code uses correct indentation (4 spaces for Python). Method bodies must be indented relative to class. "
                "2. CHECK COMPLETENESS: Verify all brackets (), [],  are balanced. Check all strings are properly closed. "
                "3. CHECK PREVIOUS BLOCKS: If multiple blocks target same file, earlier block may have broken syntax. Fix that block first. "
                "4. USE read_file TOOL: Read the current file content to see exact structure before modification. "
                "5. TARGETED FIX FIRST: Try the most surgical approach that fits. Prefer replacing the entire target entity (the whole method, function, or class) OR making a localized replacement inside it, using the EXACT same target. Re-emit only the corrected code block with fixed indentation/brackets — do NOT touch anything outside the target. "
                "6. ONLY IF TARGETED FIX FAILS: fall back to REPLACE_FILE (see REPLACE_FILE precautions below)."
            ),
            "mode_hint": "Check indentation (4 spaces), ensure code is complete. Prefer replacing the entire entity or making a localized change inside it. REPLACE_FILE is the LAST RESORT only.",
        },        
        StagingErrorType.INTEGRITY_FAILURE: {
            "description": "Critical code loss detected: The modification removed existing classes/methods that were not targets of the change.",
            "cause": "The generated code block was incomplete or incorrectly overwrote large sections of the file instead of targeted elements.",
            "solution": "1. Verify your code block includes all necessary context. 2. If using REPLACE_FILE, ensure you provided the FULL file content. 3. If using REPLACE_METHOD, ensure you are only replacing that specific method, and context around it is preserved. 4. Use read_file to check exactly what elements exist in the file.",
            "mode_hint": "Ensure your code block is complete and target-specific.",
        },
        
        StagingErrorType.INVALID_CODE_FORMAT: {
            "description": "The CODE_BLOCK payload is malformed: metadata leaked into the code fence, or a new-function block does not start with 'def'/'async def'.",
            "cause": "FILE/MODE/TARGET_* fields were placed inside the ```python fence, an extra opening fence precedes the metadata, or the code is not a complete function definition.",
            "solution": (
                "1. Move FILE/MODE/TARGET_*/REPLACE_PATTERN fields OUTSIDE the code fence, before it. "
                "2. Use exactly one ```python fence per block and close it with a bare ```. "
                "3. For a standalone function, start the code with 'def name():' or 'async def name():'. "
                "4. For a new method use INSERT_INTO_CLASS; for other new Python code use PY_INSERT_NEW. "
                "5. LAST RESORT ONLY — REPLACE_FILE, following its precautions."
            ),
            "mode_hint": "Fix the CODE_BLOCK grammar: metadata before the fence, one ```python fence, bare closing ```. REPLACE_FILE is the LAST RESORT only.",
        },        
        
        StagingErrorType.REPLACE_PATTERN_NOT_FOUND: {
            "description": "The pattern specified in REPLACE_PATTERN was not found in the target file (or within the specified TARGET_METHOD/CLASS scope).",
            "cause": "The pattern text does not match any code lines in the search scope. This often happens due to whitespace mismatches or because the pattern includes too many lines.",
            "solution": (
                "1. Ensure the REPLACE_PATTERN exactly matches 1-2 lines from the file (ignoring indentation). "
                "2. Do not include large blocks in REPLACE_PATTERN. "
                "3. If a target scope (method/class) was provided, verify the pattern exists inside that specific scope. "
                "4. TARGETED ALTERNATIVES (prefer these): instruct to replace the ENTIRE target entity (the whole method or function) — this locates the entity structurally by name and does NOT need a textual pattern. "
                "5. LAST RESORT ONLY — REPLACE_FILE: if every targeted approach has been tried and failed, you may use REPLACE_FILE. In that case you MUST follow the REPLACE_FILE precautions."
            ),
            "mode_hint": "Use PY_REPLACE_EXISTING with a shorter (1-2 lines) and more accurate REPLACE_PATTERN, or PY REPLACE CLASS/FUNCTION to replace the entire target entity. REPLACE_FILE is the LAST RESORT only. NOTE: for Python modes, a wrong REPLACE_PATTERN_LINE is a soft hint — the engine performs an ordinary unique scoped search before failing.",
        },        
        
        StagingErrorType.AMBIGUOUS_REPLACE_PATTERN: {
            "description": "The REPLACE_PATTERN or INSERT anchor matched more than one location in the file.",
            "cause": "The pattern text is too short or non-unique — it appears identically two or more times in the file.",
            "solution": (
                "1. Use read_file to find all occurrences of the pattern. "
                "2. Make the pattern longer and more specific so it matches exactly ONE location. "
                "3. Include surrounding context lines in the pattern (e.g., the preceding or following line) to make it unique. "
                "4. TARGETED ALTERNATIVE (preferred): instruct to replace the ENTIRE target entity (the whole method or function) — structural targeting is inherently unique and avoids pattern ambiguity. "
                "5. LAST RESORT ONLY — REPLACE_FILE: only if every targeted approach above has been tried and failed. Follow REPLACE_FILE precautions if used."
            ),
            "mode_hint": "Use a longer, context-specific replace_pattern that uniquely identifies one location, OR instruct to replace the entire target entity. REPLACE_FILE is the LAST RESORT only.",
        },        
        StagingErrorType.AI_CASCADE_FAILED: {
            "description": "AI syntax repair cascade (Model A → Model B) failed to produce structurally valid code.",
            "cause": "Both the primary AI model and the fallback AI model generated code that did not pass tree-sitter structural validation after application.",
            "solution": (
                "1. Review the SPECIFIC ERROR MESSAGE above for details on what the AI models produced. "
                "2. TARGETED FIX FIRST: re-emit ONLY the failing code block with corrected syntax/structure, using the SAME target as before. Common issues to fix: missing brackets, wrong indentation, incomplete blocks, mismatched quotes. Do NOT widen the change scope. "
                "3. If a localized fix still fails, try replacing the ENTIRE entity (e.g., the whole method or function) for the SAME target. "
                "4. LAST RESORT ONLY — REPLACE_FILE: only after every targeted approach has been exhausted. If you choose REPLACE_FILE you MUST follow the REPLACE_FILE precautions to avoid deleting unrelated code."
            ),
            "mode_hint": "Try a targeted block rewrite first (replace the entire method/function). REPLACE_FILE is the LAST RESORT and requires preserving ALL existing code.",
        },        
        StagingErrorType.STRUCTURAL_APPLY_FAILED: {
            "description": "AI-validated fix could not be applied to the file structure.",
            "cause": "The AI fixer produced code that passed validation in isolation, but when applied to the actual file, the structural modification failed (e.g. insertion point no longer exists, or file changed between validation and application).",
            "solution": "1. Use read_file to check the current file structure. 2. Verify the target (class/method/function) still exists. 3. Provide a revised instruction with correct targets. 4. Consider using REPLACE_FILE or REPLACE_METHOD instead of surgical insertion.",
            "mode_hint": "Use REPLACE_METHOD or REPLACE_FILE for more reliable application",
        },
        StagingErrorType.STAGING_SYSTEM_ERROR: {
            "description": "A system-level error occurred during staging (parser unavailable, infrastructure failure).",
            "cause": "The tree-sitter parser or another system component was not available or crashed during the staging process.",
            "solution": "1. This is a SYSTEM error, not an instruction error. 2. Try using REPLACE_FILE mode which does not require structural parsing. 3. If the problem persists, report the system error. 4. Do NOT change your instruction logic — only switch to REPLACE_FILE mode.",
            "mode_hint": "Use REPLACE_FILE as fallback (bypasses structural parsing)",
        },
        StagingErrorType.SYSTEM_ERROR: {
            "description": "An unexpected system exception occurred during code staging.",
            "cause": "An unhandled exception (e.g. file I/O error, parser crash, memory issue) occurred while applying the code block.",
            "solution": "1. Review the SPECIFIC ERROR MESSAGE above for the exception details. 2. If the error is transient, retry the same instruction. 3. If the error persists, simplify the code block or use REPLACE_FILE mode. 4. Check if the target file is accessible and not locked.",
            "mode_hint": "Simplify the code block or use REPLACE_FILE",
        },
        StagingErrorType.UNKNOWN: {
            "description": "An unexpected staging error occurred.",
            "cause": "Unknown cause.",
            "solution": "1. Read the error message carefully. 2. Verify file path exists. 3. Check that code syntax is valid. 4. Try a simpler modification mode.",
            "mode_hint": "Fix the specific cause from the error message; keep the same targeted mode. REPLACE_FILE is the LAST RESORT only.",
        },
    }
    
    # Additive canonical-vocabulary overlays applied to the freshly-built
    # local guidance_map immediately before its return. These close the
    # reported Info gap where PY PATCH IN METHOD/FUNCTION was absent from all
    # mode_hint/solution text.
    guidance_map[StagingErrorType.INSERT_PATTERN_NOT_FOUND]["mode_hint"] = (
        "For non-Python targets, use DIFF_INSERT_TARGET to insert relative to "
        "methods/classes by name. For Python interior insertion, use "
        "PY PATCH IN METHOD/FUNCTION with TARGET_METHOD or TARGET_FUNCTION. "
        "Provide an exact, unique INSERT_AFTER or INSERT_BEFORE anchor copied "
        "byte-for-byte from <existing_code> — never a truncated header and "
        "never a line that opens an indented block."
    )
    guidance_map[StagingErrorType.MISSING_TARGET_METHOD]["mode_hint"] = (
        "Add the TARGET_METHOD parameter. For Python interior insertion, use "
        "PY PATCH IN METHOD/FUNCTION with TARGET_METHOD or TARGET_FUNCTION. "
        "Verify the method exists in the target class."
    )
    return guidance_map.get(error_type, guidance_map[StagingErrorType.UNKNOWN])


def _render_diff_staging_guidance(guidance: dict) -> dict:
    """Render frozen non-Python DIFF_* staging feedback from Python-facing guidance.

    The ONLY language-neutral rendering boundary for frozen non-Python
    ``DIFF_*`` staging feedback. Takes the dict returned by
    ``get_staging_error_guidance(error_type)``, applies ordered literal
    substitutions on the four text fields (``description``, ``cause``,
    ``solution``, ``mode_hint``) so Python-only canonical mode names become
    the frozen DIFF_* names, and removes the Python soft-hint NOTE sentence
    entirely.

    The input dict is never mutated; a new dict is returned. All other keys
    (if present) are copied through unchanged. Non-string values are copied
    through untouched. ``REPLACE_FILE`` is language-neutral and is never
    substituted. ``REPLACE_PATTERN`` / ``REPLACE_PATTERN_LINE`` and other
    metadata field names are preserved. Does not raise for ``None``, missing
    keys or non-string values.
    """
    import re as _re

    if not isinstance(guidance, dict):
        return {}

    _note_pattern = _re.compile(
        r"\s*NOTE:\s*for Python modes,\s*a wrong REPLACE_PATTERN_LINE is a soft hint"
        r"\s*[—–\-]\s*the engine performs an ordinary unique scoped search before failing\.?",
        _re.IGNORECASE,
    )

    _substitutions = (
        ("PY REPLACE CLASS/FUNCTION", "DIFF_REPLACE_TARGET"),
        ("PY REPLACE IN METHOD/FUNCTION", "DIFF_REPLACE"),
        ("PY PATCH IN METHOD/FUNCTION", "DIFF_INSERT"),
        ("PY_REPLACE_EXISTING", "DIFF_REPLACE"),
        ("PY_INSERT_NEW", "DIFF_INSERT"),
        ("INSERT_INTO_CLASS", "DIFF_INSERT_TARGET"),
        ("REPLACE_METHOD", "DIFF_REPLACE_TARGET"),
        ("REPLACE_CLASS", "DIFF_REPLACE_TARGET"),
        ("REPLACE_FUNCTION", "DIFF_REPLACE_TARGET"),
        ("new Python function", "new function"),
        ("new Python code", "new code"),
        ("new Python class", "new target entity"),
        ("Python modes", "DIFF modes"),
    )

    _text_fields = ("description", "cause", "solution", "mode_hint")

    result: dict = {}
    for key, value in guidance.items():
        if key in _text_fields and isinstance(value, str):
            text = value
            try:
                text = _note_pattern.sub("", text)
            except Exception:
                pass
            for old, new in _substitutions:
                try:
                    text = text.replace(old, new)
                except Exception:
                    continue
            result[key] = text
        else:
            result[key] = value
    return result


def _normalize_staging_error_type(error_type: Any) -> "StagingErrorType":
    """
    Robustly convert a string or StagingErrorType to a valid StagingErrorType enum.
    
    Handles multiple input forms:
    - StagingErrorType enum instance (passed through)
    - Lowercase value string (e.g. "class_not_found") — direct value lookup
    - Uppercase name string (e.g. "CLASS_NOT_FOUND") — name lookup
    - Mixed-case string — case-insensitive search
    
    This prevents the bug where error_type strings passed as NAME form
    (uppercase) fail StagingErrorType(value) lookup and fall back to UNKNOWN.
    """
    if error_type is None:
        return StagingErrorType.UNKNOWN
    
    if isinstance(error_type, StagingErrorType):
        return error_type
    
    if not isinstance(error_type, str):
        return StagingErrorType.UNKNOWN
    
    s = error_type.strip()
    if not s:
        return StagingErrorType.UNKNOWN
    
    # Strategy 1: Direct value lookup (e.g. "class_not_found")
    try:
        return StagingErrorType(s)
    except ValueError:
        pass
    
    # Strategy 2: Uppercase NAME lookup (e.g. "CLASS_NOT_FOUND")
    upper = s.upper()
    for member in StagingErrorType:
        if member.name == upper:
            return member
    
    # Strategy 3: Case-insensitive value lookup
    lower = s.lower()
    for member in StagingErrorType:
        if member.value == lower:
            return member
    
    # Strategy 4: Case-insensitive name lookup (extra safety)
    for member in StagingErrorType:
        if member.name.lower() == lower:
            return member
    
    logger.warning(
        f"_normalize_staging_error_type: could not map '{error_type}' to any "
        f"StagingErrorType, falling back to UNKNOWN"
    )
    return StagingErrorType.UNKNOWN


class FeedbackPriority(Enum):
    """Priority level for feedback processing."""
    CRITICAL = "critical"        # Must fix immediately (syntax errors, crashes)
    HIGH = "high"                # User feedback — must address
    MEDIUM = "medium"            # Validator feedback — analyze and decide
    LOW = "low"                  # Suggestions — optional


class UserAction(Enum):
    """Actions user can take when Validator rejects code."""
    CANCEL_REQUEST = "cancel"           # Cancel the entire request
    OVERRIDE_VALIDATOR = "override"     # Reject validator's critique, proceed to tests
    REPLACE_CRITIQUE = "replace"        # Replace validator critique with user's own
    ACCEPT_CRITIQUE = "accept"          # Accept validator critique as-is


@dataclass
class FeedbackItem:
    """
    Single feedback item with source tracking.
    
    Attributes:
        source: Who provided this feedback (validator, user, test)
        priority: How urgently it must be addressed
        message: The feedback content
        context: Additional context (code snippet, file path, etc.)
        timestamp: When feedback was received
        requires_response: Whether Orchestrator must explain its decision
    """
    source: FeedbackSource
    priority: FeedbackPriority
    message: str
    context: Dict[str, Any] = field(default_factory=dict)
    timestamp: datetime = field(default_factory=datetime.now)
    requires_response: bool = False  # True for user feedback
    
    def to_dict(self) -> Dict[str, Any]:
        return {
            "source": self.source.value,
            "priority": self.priority.value,
            "message": self.message,
            "context": self.context,
            "timestamp": self.timestamp.isoformat(),
            "requires_response": self.requires_response,
        }


@dataclass
class ValidatorFeedback:
    """
    Structured feedback from AI Validator.
    
    Passed as SEPARATE parameter to Orchestrator.
    Orchestrator can analyze and decide to accept or override.
    """
    approved: bool
    confidence: float
    verdict: str
    critical_issues: List[str]
    model_used: str
    
    # Orchestrator's response to this feedback
    orchestrator_accepted: Optional[bool] = None
    orchestrator_reasoning: Optional[str] = None
    
    def to_prompt_format(self) -> str:
        """Format for inclusion in Orchestrator prompt as SEPARATE section."""
        parts = []
        parts.append("=" * 60)
        parts.append("⚠️ AI VALIDATOR FEEDBACK (Source: VALIDATOR)")
        parts.append("=" * 60)
        parts.append(f"Status: {'✅ APPROVED' if self.approved else '❌ REJECTED'}")
        parts.append(f"Confidence: {self.confidence:.0%}")
        parts.append(f"Verdict: {self.verdict}")
        
        if self.critical_issues:
            parts.append("\nCritical Issues:")
            for i, issue in enumerate(self.critical_issues, 1):
                parts.append(f"  {i}. {issue}")
        
        parts.append("")
        parts.append("YOUR OPTIONS:")
        parts.append("1. ACCEPT critique → Revise your instruction")
        parts.append("2. OVERRIDE critique → Provide reasoning why validator is wrong")
        parts.append("=" * 60)
        
        return "\n".join(parts)


@dataclass
class UserFeedback:
    """
    Feedback from user — MUST be addressed.
    
    Orchestrator cannot ignore this. Must either:
    1. Act on it immediately
    2. Explain why it disagrees (but still attempt the user's request)
    """
    message: str
    replaces_validator: bool = False  # True if user replaced validator's critique
    original_validator_feedback: Optional[ValidatorFeedback] = None
    
    def to_prompt_format(self) -> str:
        """Format for inclusion in Orchestrator prompt as SEPARATE section."""
        parts = []
        parts.append("=" * 60)
        parts.append("🔴 USER FEEDBACK (Source: USER — MANDATORY)")
        parts.append("=" * 60)
        parts.append(f"Message: {self.message}")
        
        if self.replaces_validator:
            parts.append("")
            parts.append("⚠️ This feedback REPLACES the AI Validator's critique.")
            parts.append("User has chosen to override the validator with their own assessment.")
        
        parts.append("")
        parts.append("REQUIRED ACTION:")
        parts.append("You MUST address this feedback. Even if you disagree,")
        parts.append("you must attempt the user's request and explain your concerns.")
        parts.append("=" * 60)
        
        return "\n".join(parts)


@dataclass
class TestErrorFeedback:
    """
    Feedback from test execution — requires debugging.
    
    Contains error logs and context for Orchestrator to analyze.
    """
    test_type: str  # "syntax", "import", "unit", "integration"
    error_message: str
    traceback: Optional[str] = None
    file_path: Optional[str] = None
    failed_code: Optional[str] = None
    
    def to_prompt_format(self) -> str:
        """Format for inclusion in Orchestrator prompt."""
        parts = []
        parts.append("=" * 60)
        parts.append(f"🔴 TEST ERROR (Type: {self.test_type.upper()})")
        parts.append("=" * 60)
        
        if self.file_path:
            parts.append(f"File: {self.file_path}")
        
        parts.append(f"\nError: {self.error_message}")
        
        if self.traceback:
            parts.append(f"\nTraceback:\n```\n{self.traceback}\n```")
        
        if self.failed_code:
            parts.append(f"\nFailed Code:\n```\n{self.failed_code}\n```")
        
        parts.append("")
        parts.append("REQUIRED ACTION:")
        parts.append("1. Analyze the error and identify ROOT CAUSE")
        parts.append("2. Check if similar issues exist elsewhere")
        parts.append("3. Generate revised instruction to fix ALL related issues")
        parts.append("=" * 60)
        
        return "\n".join(parts)

@dataclass
class StagingErrorFeedback:
    """
    Staging errors: Code is valid python, but targets (files/classes/methods) are missing.
    
    UPDATED: Now includes specific error message, validation errors, and AI fix context
    so the Orchestrator receives FULL details instead of just generic guidance.
    """
    file_path: str
    mode: str
    error: str  # The SPECIFIC error message from FileModifier
    error_type: StagingErrorType = StagingErrorType.UNKNOWN
    target_class: Optional[str] = None
    target_method: Optional[str] = None
    target_function: Optional[str] = None
    insert_pattern: Optional[str] = None
    # === NEW: Additional context fields ===
    insert_after: Optional[str] = None
    insert_before: Optional[str] = None
    replace_pattern: Optional[str] = None
    replace_pattern_line: Optional[int] = None
    replace_pattern_line_end: Optional[int] = None
    full_code: Optional[str] = None  # The code that failed to stage
    ai_fixed_code: Optional[str] = None  # AI-proposed fix that also failed
    validation_errors: List[Any] = field(default_factory=list)  # Structural validation error details
    
    def to_prompt_format(self) -> str:
        guidance = get_staging_error_guidance(self.error_type)
        _is_diff_feedback = _staging_feedback_is_diff_family(self.mode, self.file_path)
        if _is_diff_feedback:
            guidance = _render_diff_staging_guidance(guidance)
        parts = []
        
        # Header
        parts.append("❌ STAGING ERROR: " + self.error_type.value.upper().replace('_', ' '))
        parts.append("=" * 60)
        
        # File and mode info
        parts.append(f"File: {self.file_path}")
        parts.append(f"Mode: {self.mode}")
        
        # Target information
        if self.target_class:
            parts.append(f"Target Class: {self.target_class}")
        if self.target_method:
            parts.append(f"Target Method: {self.target_method}")
        if self.target_function:
            parts.append(f"Target Function: {self.target_function}")
        if self.insert_pattern:
            parts.append(f"Insert Pattern: {self.insert_pattern}")
        if self.replace_pattern:
            parts.append(f"Replace Pattern: {self.replace_pattern}")
        if self.replace_pattern_line:
            if self.replace_pattern_line_end:
                parts.append(f"Replace Pattern Line Hint: {self.replace_pattern_line}-{self.replace_pattern_line_end}")
            else:
                parts.append(f"Replace Pattern Line Hint: {self.replace_pattern_line}")        

        if self.insert_after:
            parts.append(f"Insert After Anchor: {self.insert_after}")
        if self.insert_before:
            parts.append(f"Insert Before Anchor: {self.insert_before}")
        
        parts.append("")        
        
        
        # === CRITICAL: Show the SPECIFIC error message ===
        parts.append("🔴 SPECIFIC ERROR MESSAGE:")
        parts.append(f"  {self.error}")
        parts.append("")
        
        # === NEW: Show validation errors if available ===
        if self.validation_errors:
            parts.append("🔴 STRUCTURAL VALIDATION ERRORS:")
            for ve in self.validation_errors[:10]:
                parts.append(f"  • {ve}")
            if len(self.validation_errors) > 10:
                parts.append(f"  ... and {len(self.validation_errors) - 10} more errors")
            parts.append("")
        
        # === NEW: Show AI fix attempt context if available ===
        if self.ai_fixed_code:
            parts.append("⚠️ AI SYNTAX FIXER ATTEMPTED BUT FAILED:")
            parts.append(f"  The AI cascade (Model A → Model B) was invoked to fix this block")
            parts.append(f"  but the resulting code also failed structural validation.")
            ai_preview = self.ai_fixed_code[:300]
            if len(self.ai_fixed_code) > 300:
                ai_preview += "..."
            parts.append(f"  AI-proposed code preview:")
            parts.append(f"  ```")
            for line in ai_preview.split('\n')[:10]:
                parts.append(f"  {line}")
            parts.append(f"  ```")
            parts.append("")
        
        
        # What went wrong
        parts.append("WHAT WENT WRONG:")
        parts.append(f"  {guidance['description']}")
        parts.append("")
        
        # Why this happens
        parts.append("WHY THIS HAPPENS:")
        parts.append(f"  {guidance['cause']}")
        parts.append("")
        
        # How to fix
        parts.append("HOW TO FIX:")
        solution_lines = guidance['solution'].split('. ')
        for step in solution_lines:
            step = step.strip()
            if step:
                parts.append(f"  {step}.")
        parts.append("")
        
        # Mode hint
        if guidance.get('mode_hint'):
            parts.append(f"💡 HINT: {guidance['mode_hint']}")
            parts.append("")
        
        # MODE CHECK: New section for mode verification — conditional per mode.
        if _is_diff_feedback:
            parts.append("MODE CHECK:")
            parts.append(
                "Non-Python DIFF_* staging treats explicit line hints "
                "(REPLACE_PATTERN_LINE / REPLACE_PATTERN_LINE_END) as "
                "authoritative and in-scope. The 'Outside-scope fallback "
                "skipped' behavior is unchanged: an explicit hint that misses "
                "the in-scope pattern refuses the change without silently "
                "editing another function."
            )
        else:
            parts.append("MODE CHECK:")
            parts.append(
                "Python blocks MUST use one of the canonical PY-prefixed names "
                "(PY_REPLACE_EXISTING, PY_INSERT_NEW, PY PATCH IN METHOD/FUNCTION, "
                "PY REPLACE IN METHOD/FUNCTION, PY REPLACE CLASS/FUNCTION) or the "
                "frozen REPLACE_FILE / REPLACE_METHOD / INSERT_INTO_CLASS."
            )
            parts.append(
                "Line hints (REPLACE_PATTERN_LINE / REPLACE_PATTERN_LINE_END) are "
                "NON-authoritative soft hints: if the pinned line does not match, "
                "the engine performs an ordinary unique scoped search before failing."
            )
        parts.append("")
        
        # === НОВЫЙ БЛОК: SCOPE CONSTRAINT ===
        parts.append("🎯 SCOPE CONSTRAINT (MANDATORY):")
        parts.append("  This is a STAGING ERROR — a delivery failure, not a logic failure.")
        parts.append("  Your analysis MUST be limited strictly to the files and targets")
        parts.append("  explicitly listed in the STAGING ERROR blocks above.")
        parts.append("")
        parts.append("  Rule of thumb:")
        parts.append("  • Look ONLY at the file(s) named in this error's header.")
        parts.append("  • Fix ONLY the specific target (class/method/function/pattern)")
        parts.append("    that failed to stage.")
        parts.append("  • Do NOT read other files 'for context' unless they directly")
        parts.append("    define the failing target's parent.")
        parts.append("  • Do NOT re-analyze the user's original request.")
        parts.append("  • Do NOT question whether the feature is needed.")
        parts.append("  • Do NOT expand the scope beyond the failed target.")
        parts.append("")
        parts.append("  Your output must contain a revised instruction for THIS target ONLY.")
        parts.append("")        
        
        # REQUIRED ACTION
        parts.append("REQUIRED ACTION:")
        parts.append("1. Analyze the cause of the failure below.")
        parts.append("2. If this was a partial success, look at 'SUCCESSFULLY STAGED FILES' section.")
        parts.append("3. Provide a REVISED instruction ONLY for the failed blocks or needed changes.")
        parts.append("This error does NOT count against your iteration limit.")
        parts.append("=" * 60)
        
        return "\n".join(parts)

# ============================================================================
# NEW: TEST RUN FEEDBACK (from run_project_tests tool)
# ============================================================================

@dataclass
class FailedTest:
    """Single failed test details."""
    type: str  # "fail" or "error"
    name: str  # "tests.test_auth.TestAuth.test_login"
    traceback: str


@dataclass
class TestRunFeedback:
    """
    NEW: Structured feedback from run_project_tests tool.
    
    This is DIFFERENT from TestErrorFeedback:
    - TestErrorFeedback: Generic errors (import, syntax, runtime)
    - TestRunFeedback: Structured unittest results with pass/fail counts
    
    Orchestrator sees this as a distinct feedback type and understands
    it came from the run_project_tests tool, not from validation errors.
    """
    test_file: str
    test_target: str  # Class/method name or "entire file"
    success: bool
    tests_run: int
    tests_passed: int
    tests_failed: int
    tests_errors: int
    execution_time_ms: float
    failed_tests: List[FailedTest]
    raw_output: str  # Truncated unittest output
    system_error: Optional[str] = None  # Timeout, import error, etc.
    
    def to_prompt_format(self) -> str:
        """
        Format for Orchestrator prompt.
        
        Uses distinct header so Orchestrator knows this is from run_project_tests.
        """
        parts = []
        parts.append("=" * 60)
        
        if self.success:
            parts.append("✅ TEST RUN RESULT (Source: run_project_tests tool)")
        else:
            parts.append("❌ TEST RUN RESULT (Source: run_project_tests tool)")
        
        parts.append("=" * 60)
        parts.append(f"Test File: {self.test_file}")
        parts.append(f"Target: {self.test_target}")
        parts.append(f"Status: {'PASSED' if self.success else 'FAILED'}")
        parts.append("")
        parts.append("Summary:")
        parts.append(f"  • Tests run: {self.tests_run}")
        parts.append(f"  • Passed: {self.tests_passed}")
        parts.append(f"  • Failed: {self.tests_failed}")
        parts.append(f"  • Errors: {self.tests_errors}")
        parts.append(f"  • Time: {self.execution_time_ms:.0f}ms")
        
        if self.system_error:
            parts.append("")
            parts.append(f"⚠️ System Error: {self.system_error}")
        
        if self.failed_tests:
            parts.append("")
            parts.append("Failed Tests:")
            for i, ft in enumerate(self.failed_tests, 1):
                parts.append(f"\n  {i}. [{ft.type.upper()}] {ft.name}")
                # Indent traceback
                tb_lines = ft.traceback.split('\n')
                for line in tb_lines[:10]:  # Limit traceback lines
                    parts.append(f"     {line}")
                if len(tb_lines) > 10:
                    parts.append(f"     ... [{len(tb_lines) - 10} more lines]")
        
        if not self.success:
            parts.append("")
            parts.append("REQUIRED ACTION:")
            parts.append("1. Analyze each failed test")
            parts.append("2. Identify the root cause in YOUR generated code")
            parts.append("3. Revise instruction to fix the issues")
            parts.append("4. Consider running tests again after fix")
        
        parts.append("=" * 60)
        
        return "\n".join(parts)
    
    def to_dict(self) -> Dict[str, Any]:
        return {
            "source": "test_run",
            "test_file": self.test_file,
            "test_target": self.test_target,
            "success": self.success,
            "tests_run": self.tests_run,
            "tests_passed": self.tests_passed,
            "tests_failed": self.tests_failed,
            "tests_errors": self.tests_errors,
            "execution_time_ms": self.execution_time_ms,
            "failed_tests": [
                {"type": ft.type, "name": ft.name, "traceback": ft.traceback[:200]}
                for ft in self.failed_tests
            ],
            "system_error": self.system_error,
        }


# ============================================================================
# NEW: VALIDATION ERROR FEEDBACK (from ChangeValidator)
# ============================================================================

@dataclass
class ValidationErrorFeedback:
    """
    Feedback from technical validation (syntax, imports, types, integration).
    
    This is DIFFERENT from AI Validator:
    - AI Validator: semantic check "does code solve the problem?"
    - ValidationErrorFeedback: technical check "does code compile/import correctly?"
    
    Orchestrator receives this and decides:
    1. Fix the issues (generate new code)
    2. Explain why issues are acceptable (legacy code, type stubs missing, etc.)
    3. Request user decision
    """
    validation_level: str  # "syntax", "imports", "types", "integration", "runtime", "tests"
    error_count: int
    warning_count: int
    issues: List[Dict[str, Any]]  # List of ValidationIssue.to_dict()
    affected_files: List[str]
    is_blocking: bool = False  # True only for syntax errors
    
    def to_prompt_format(self) -> str:
        """Format for Orchestrator prompt."""
        parts = []
        parts.append("=" * 60)
    
        if self.is_blocking:
            parts.append(f"🔴 BLOCKING VALIDATION ERRORS (Level: {self.validation_level.upper()})")
        else:
            parts.append(f"⚠️ VALIDATION ISSUES (Level: {self.validation_level.upper()})")
    
        parts.append("=" * 60)
        parts.append(f"Errors: {self.error_count} | Warnings: {self.warning_count}")
        parts.append(f"Affected files: {', '.join(self.affected_files)}")
        parts.append("")
    
        # Determine if all issues share the same language
        all_languages = set()
        for issue in self.issues:
            language = issue.get("language")
            if language:
                all_languages.add(language)
    
        # If all issues share the same language, add it to header
        if len(all_languages) == 1:
            language = list(all_languages)[0]
            parts[-3] = f"🔴 BLOCKING VALIDATION ERRORS (Level: {self.validation_level.upper()} | Language: {language.capitalize()})" if self.is_blocking else f"⚠️ VALIDATION ISSUES (Level: {self.validation_level.upper()} | Language: {language.capitalize()})"
    
        # Group issues by file
        issues_by_file: Dict[str, List[Dict]] = {}
        for issue in self.issues:
            file_path = issue.get("file_path", "<unknown>")
            if file_path not in issues_by_file:
                issues_by_file[file_path] = []
            issues_by_file[file_path].append(issue)
    
        for file_path, file_issues in issues_by_file.items():
            parts.append(f"📄 {file_path}:")
            for issue in file_issues[:5]:  # Max 5 issues per file
                severity = issue.get("severity", "error")
                line = issue.get("line", "?")
                message = issue.get("message", "Unknown error")
                language = issue.get("language")
                icon = "❌" if severity == "error" else "⚠️"
            
                # Include language in error line if present
                if language:
                    parts.append(f"  {icon} [{language}] Line {line}: {message[:100]}")
                else:
                    parts.append(f"  {icon} Line {line}: {message[:100]}")
            if len(file_issues) > 5:
                parts.append(f"  ... and {len(file_issues) - 5} more issues")
            parts.append("")
    
        parts.append("YOUR OPTIONS:")
        if self.is_blocking:
            parts.append("1. MUST FIX these errors - code cannot run with syntax errors")
        else:
            parts.append("1. FIX → Revise your code to address these issues")
            parts.append("2. EXPLAIN → If issues are in existing code or acceptable, explain why")
            parts.append("3. IGNORE → Mark as known issues (for type hints, legacy code)")
    
        parts.append("=" * 60)
    
        return "\n".join(parts)
    
    def to_dict(self) -> Dict[str, Any]:
        return {
            "source": "validation_error",
            "validation_level": self.validation_level,
            "error_count": self.error_count,
            "warning_count": self.warning_count,
            "issues": self.issues,
            "affected_files": self.affected_files,
            "is_blocking": self.is_blocking,
        }


@dataclass
class RuntimeTestFeedback:
    """
    Feedback from RuntimeTester — comprehensive runtime validation results.
    
    This captures:
    - Which files were tested and how
    - Which were skipped and why
    - Detailed error information for failures
    
    Used to give Orchestrator clear picture of what was/wasn't validated.
    """
    total_files: int
    passed: int
    failed: int
    skipped: int
    timeouts: int
    errors: int
    
    # Detailed results by category
    passed_files: List[Dict[str, Any]] = field(default_factory=list)
    failed_files: List[Dict[str, Any]] = field(default_factory=list)
    skipped_files: List[Dict[str, Any]] = field(default_factory=list)
    
    # Project analysis info
    project_size: str = "unknown"  # "small" | "medium" | "large"
    detected_frameworks: List[str] = field(default_factory=list)
    total_timeout_used: int = 0
    
    def to_prompt_format(self) -> str:
        """Format for Orchestrator prompt."""
        parts = []
        parts.append("=" * 60)
        
        if self.failed == 0 and self.errors == 0 and self.timeouts == 0:
            parts.append("✅ RUNTIME VALIDATION RESULTS")
        else:
            parts.append("❌ RUNTIME VALIDATION RESULTS")
        
        parts.append("=" * 60)
        parts.append("")
        parts.append("**Summary:**")
        parts.append(f"  • Total files: {self.total_files}")
        parts.append(f"  • Passed: {self.passed}")
        parts.append(f"  • Failed: {self.failed}")
        parts.append(f"  • Skipped: {self.skipped}")
        parts.append(f"  • Timeouts: {self.timeouts}")
        parts.append(f"  • Errors: {self.errors}")
        
        if self.detected_frameworks:
            parts.append(f"  • Frameworks detected: {', '.join(self.detected_frameworks)}")
        
        parts.append(f"  • Project size: {self.project_size}")
        parts.append("")
        
        # Failed files (most important)
        if self.failed_files:
            parts.append("**❌ FAILED FILES (must fix):**")
            for f in self.failed_files[:10]:
                parts.append(f"  • `{f['file_path']}` ({f.get('app_type', 'unknown')})")
                parts.append(f"    Error: {f.get('message', 'Unknown error')}")
                if f.get('suggestion'):
                    parts.append(f"    💡 {f['suggestion']}")
            if len(self.failed_files) > 10:
                parts.append(f"  ... and {len(self.failed_files) - 10} more")
            parts.append("")
        
        # Skipped files (informational)
        if self.skipped_files:
            parts.append("**⚠️ SKIPPED FILES (not tested):**")
            for f in self.skipped_files[:5]:
                parts.append(f"  • `{f['file_path']}` ({f.get('app_type', 'unknown')})")
                parts.append(f"    Reason: {f.get('message', 'Skipped')}")
            if len(self.skipped_files) > 5:
                parts.append(f"  ... and {len(self.skipped_files) - 5} more")
            parts.append("")
        
        # Passed files (brief)
        if self.passed_files:
            parts.append(f"**✅ PASSED FILES ({len(self.passed_files)}):**")
            for f in self.passed_files[:5]:
                parts.append(f"  • `{f['file_path']}` ({f.get('app_type', 'unknown')})")
            if len(self.passed_files) > 5:
                parts.append(f"  ... and {len(self.passed_files) - 5} more")
            parts.append("")
        
        if self.failed > 0 or self.errors > 0 or self.timeouts > 0:
            parts.append("**REQUIRED ACTION:**")
            parts.append("1. Fix the failing files — they have runtime errors")
            parts.append("2. Check timeout files for infinite loops")
            parts.append("3. Skipped files were not tested — manual testing may be needed")
        else:
            parts.append("**STATUS:** All testable files passed runtime validation.")
            if self.skipped > 0:
                parts.append(f"Note: {self.skipped} file(s) were skipped (web apps, missing deps, etc.)")
        
        parts.append("=" * 60)
        
        return "\n".join(parts)
    
    def to_dict(self) -> Dict[str, Any]:
        return {
            "source": "runtime_test",
            "total_files": self.total_files,
            "passed": self.passed,
            "failed": self.failed,
            "skipped": self.skipped,
            "timeouts": self.timeouts,
            "errors": self.errors,
            "passed_files": self.passed_files,
            "failed_files": self.failed_files,
            "skipped_files": self.skipped_files,
            "project_size": self.project_size,
            "detected_frameworks": self.detected_frameworks,
        }


def create_runtime_test_feedback(summary_dict: Dict[str, Any]) -> Optional[RuntimeTestFeedback]:
    """
    Create RuntimeTestFeedback from RuntimeTestSummary.to_dict().
    
    Args:
        summary_dict: Dict from RuntimeTestSummary.to_dict()
        
    Returns:
        RuntimeTestFeedback or None if no results
    """
    if not summary_dict or summary_dict.get("total_files", 0) == 0:
        return None
    
    results = summary_dict.get("results", [])
    
    passed_files = [r for r in results if r.get("status") == "passed"]
    failed_files = [r for r in results if r.get("status") in ("failed", "error")]
    skipped_files = [r for r in results if r.get("status") == "skipped"]
    timeout_files = [r for r in results if r.get("status") == "timeout"]
    
    # Add timeout files to failed for simplicity
    failed_files.extend(timeout_files)
    
    analysis = summary_dict.get("analysis", {})
    
    return RuntimeTestFeedback(
        total_files=summary_dict.get("total_files", 0),
        passed=summary_dict.get("passed", 0),
        failed=summary_dict.get("failed", 0),
        skipped=summary_dict.get("skipped", 0),
        timeouts=summary_dict.get("timeouts", 0),
        errors=summary_dict.get("errors", 0),
        passed_files=passed_files,
        failed_files=failed_files,
        skipped_files=skipped_files,
        project_size=analysis.get("size_category", "unknown"),
        detected_frameworks=list(analysis.get("detected_frameworks", {}).keys()),
        total_timeout_used=analysis.get("total_timeout_seconds", 0),
    )


def create_validation_error_feedback(
    validation_result: Dict[str, Any],
    level: str = "all",
) -> Optional[ValidationErrorFeedback]:
    """
    Create ValidationErrorFeedback from ChangeValidator result.
    
    Args:
        validation_result: Dict from ValidationResult.to_dict()
        level: Filter by level ("syntax", "imports", "types", etc.) or "all"
    
    Returns:
        ValidationErrorFeedback or None if no issues
    """
    issues = validation_result.get("issues", [])
    
    if level != "all":
        issues = [i for i in issues if i.get("level") == level]
    
    if not issues:
        return None
    
    errors = [i for i in issues if i.get("severity") == "error"]
    warnings = [i for i in issues if i.get("severity") == "warning"]
    affected_files = list(set(i.get("file_path", "") for i in issues if i.get("file_path")))
    
    # Syntax errors are blocking
    is_blocking = any(i.get("level") == "syntax" and i.get("severity") == "error" for i in issues)
    
    return ValidationErrorFeedback(
        validation_level=level if level != "all" else "mixed",
        error_count=len(errors),
        warning_count=len(warnings),
        issues=issues,
        affected_files=affected_files,
        is_blocking=is_blocking,
    )


def create_test_run_feedback_from_xml(xml_result: str, test_file: str) -> Optional[TestRunFeedback]:
    """
    Create TestRunFeedback from run_project_tests XML output.
    
    Args:
        xml_result: XML string from run_project_tests tool
        test_file: Original test file path
    
    Returns:
        TestRunFeedback or None if parsing fails
    """
    from app.tools.run_project_tests import parse_test_result_xml
    
    result = parse_test_result_xml(xml_result)
    if not result:
        return None
    
    # Convert to FailedTest objects
    failed_tests = [
        FailedTest(
            type=ft.get("type", "fail"),
            name=ft.get("name", "unknown"),
            traceback=ft.get("traceback", ""),
        )
        for ft in result.failed_tests
    ]
    
    # Extract test_target from XML
    import re
    target_match = re.search(r'<test_target>([^<]+)</test_target>', xml_result)
    test_target = target_match.group(1) if target_match else "unknown"
    
    return TestRunFeedback(
        test_file=test_file,
        test_target=test_target,
        success=result.success,
        tests_run=result.tests_run,
        tests_passed=result.tests_passed,
        tests_failed=result.tests_failed,
        tests_errors=result.tests_errors,
        execution_time_ms=result.execution_time_ms,
        failed_tests=failed_tests,
        raw_output=result.test_output,
        system_error=result.error_message,
    )

@dataclass 
class OrchestratorFeedbackResponse:
    """
    Orchestrator's response to feedback.
    
    Used to track how Orchestrator handled each feedback item.
    """
    feedback_source: FeedbackSource
    accepted: bool
    reasoning: str
    action_taken: str  # "revised_instruction", "override", "escalate_to_user"
    revised_instruction: Optional[str] = None


class FeedbackHandler:
    """
    Centralized handler for all feedback types.
    
    Responsibilities:
    1. Categorize incoming feedback by source
    2. Format feedback for Orchestrator prompt (as SEPARATE sections)
    3. Track Orchestrator's responses to feedback
    4. Enforce rules (user feedback cannot be ignored)
    """
    
    def __init__(self):
        self.pending_feedback: List[FeedbackItem] = []
        self.processed_feedback: List[tuple[FeedbackItem, OrchestratorFeedbackResponse]] = []
        self._validator_feedback: Optional[ValidatorFeedback] = None
        self._user_feedback: Optional[UserFeedback] = None
        self._test_errors: List[TestErrorFeedback] = []
        self._test_run_results: List[TestRunFeedback] = []  # NEW
        self._validation_errors: Optional[ValidationErrorFeedback] = None  # NEW
        self._runtime_test_feedback: Optional[RuntimeTestFeedback] = None  # NEW
        self._staging_errors: List[StagingErrorFeedback] = []
        self._java_syntax_errors: List[JavaSyntaxErrorFeedback] = []

        self._js_syntax_errors: List[JavaSyntaxErrorFeedback] = []
        self._ts_syntax_errors: List[JavaSyntaxErrorFeedback] = []
        self._go_syntax_errors: List[JavaSyntaxErrorFeedback] = []
        self._successfully_staged_files: List[str] = []


    
    def add_validator_feedback(self, feedback: ValidatorFeedback) -> None:
        """Add feedback from AI Validator."""
        self._validator_feedback = feedback
        logger.info(f"FeedbackHandler: Added validator feedback (approved={feedback.approved})")
    
    def add_user_feedback(self, message: str, replaces_validator: bool = False) -> None:
        """
        Add feedback from user.
        
        Args:
            message: User's feedback message
            replaces_validator: True if user is replacing validator's critique
        """
        self._user_feedback = UserFeedback(
            message=message,
            replaces_validator=replaces_validator,
            original_validator_feedback=self._validator_feedback if replaces_validator else None,
        )
        logger.info(f"FeedbackHandler: Added user feedback (replaces_validator={replaces_validator})")
    
    
    def add_test_error(
        self,
        test_type: str,
        error_message: str,
        traceback: Optional[str] = None,
        file_path: Optional[str] = None,
        failed_code: Optional[str] = None,
    ) -> None:
        """Add test error feedback (from validation, not from run_project_tests)."""
        self._test_errors.append(TestErrorFeedback(
            test_type=test_type,
            error_message=error_message,
            traceback=traceback,
            file_path=file_path,
            failed_code=failed_code,
        ))
        logger.info(f"FeedbackHandler: Added test error ({test_type})")
    
    def add_test_run_result(self, result: TestRunFeedback) -> None:
        """
        NEW: Add test run result from run_project_tests tool.
        
        This is tracked separately from test_errors to give Orchestrator
        clear distinction between validation errors and unittest results.
        """
        self._test_run_results.append(result)
        logger.info(
            f"FeedbackHandler: Added test run result "
            f"(file={result.test_file}, success={result.success}, "
            f"passed={result.tests_passed}/{result.tests_run})"
        )
    
    
    def add_test_run_result_from_xml(self, xml_result: str, test_file: str) -> Optional[TestRunFeedback]:
        """
        NEW: Convenience method to add test run result from XML.
        
        Args:
            xml_result: XML string from run_project_tests
            test_file: Test file path
        
        Returns:
            Created TestRunFeedback or None if parsing failed
        """
        feedback = create_test_run_feedback_from_xml(xml_result, test_file)
        if feedback:
            self.add_test_run_result(feedback)
        return feedback
    
    
    def add_staging_error(
        self,
        file_path: str,
        mode: str,
        error: str,
        error_type: StagingErrorType = StagingErrorType.UNKNOWN,
        target_class: Optional[str] = None,
        target_method: Optional[str] = None,
        target_function: Optional[str] = None,
        insert_pattern: Optional[str] = None,
        # === NEW: Additional context parameters ===
        insert_after: Optional[str] = None,
        insert_before: Optional[str] = None,
        replace_pattern: Optional[str] = None,
        replace_pattern_line: Optional[int] = None,
        replace_pattern_line_end: Optional[int] = None,
        full_code: Optional[str] = None,
        ai_fixed_code: Optional[str] = None,
        validation_errors: Optional[List[Any]] = None,
    ) -> None:
        """Add feedback about staging failure.
        
        UPDATED: Now accepts and stores full context (targets, validation errors,
        AI fix attempts) so the Orchestrator receives complete error details
        instead of just a generic error type.
        """
        # Robustly normalize error_type using the helper function
        error_type = _normalize_staging_error_type(error_type)
            
        self._staging_errors.append(StagingErrorFeedback(
            file_path=file_path,
            mode=mode,
            error=error,
            error_type=error_type,
            target_class=target_class,
            target_method=target_method,
            target_function=target_function,
            insert_pattern=insert_pattern,
            insert_after=insert_after,
            insert_before=insert_before,
            replace_pattern=replace_pattern,
            replace_pattern_line=replace_pattern_line,
            replace_pattern_line_end=replace_pattern_line_end,
            full_code=full_code,
            ai_fixed_code=ai_fixed_code,
            validation_errors=validation_errors or [],
        ))
        logger.info(
            f"FeedbackHandler: Added staging error for {file_path} "
            f"(type={error_type.value}, error={error[:100]}...)"
        )
        
    def add_java_syntax_error(
        self,
        file_path: str,
        errors: List[str],
        error_lines: List[Optional[int]],
        was_fix_attempted: bool = True,
    ) -> None:
        """
        Add Java syntax error feedback.

        Args:
            file_path: Path to Java file with errors
            errors: List of error messages
            error_lines: List of line numbers (may contain None)
            was_fix_attempted: Whether auto-fix was attempted
        """
        self._java_syntax_errors.append(JavaSyntaxErrorFeedback(
            file_path=file_path,
            errors=errors,
            error_lines=error_lines,
            was_fix_attempted=was_fix_attempted,
        ))
        logger.info(f"FeedbackHandler: Added Java syntax error for {file_path} ({len(errors)} errors)")

    def add_js_syntax_error(
        self,
        file_path: str,
        errors: List[str],
        error_lines: List[Optional[int]],
        was_fix_attempted: bool = True,
    ) -> None:
        """Add JavaScript syntax error feedback."""
        self._js_syntax_errors.append(JavaSyntaxErrorFeedback(
            file_path=file_path,
            errors=errors,
            error_lines=error_lines,
            was_fix_attempted=was_fix_attempted,
        ))
        logger.info(f"FeedbackHandler: Added JS syntax error for {file_path} ({len(errors)} errors)")

    def add_ts_syntax_error(
        self,
        file_path: str,
        errors: List[str],
        error_lines: List[Optional[int]],
        was_fix_attempted: bool = True,
    ) -> None:
        """Add TypeScript syntax error feedback."""
        self._ts_syntax_errors.append(JavaSyntaxErrorFeedback(
            file_path=file_path,
            errors=errors,
            error_lines=error_lines,
            was_fix_attempted=was_fix_attempted,
        ))
        logger.info(f"FeedbackHandler: Added TS syntax error for {file_path} ({len(errors)} errors)")

    def add_go_syntax_error(
        self,
        file_path: str,
        errors: List[str],
        error_lines: List[Optional[int]],
        was_fix_attempted: bool = True,
    ) -> None:
        """Add Go syntax error feedback."""
        self._go_syntax_errors.append(JavaSyntaxErrorFeedback(
            file_path=file_path,
            errors=errors,
            error_lines=error_lines,
            was_fix_attempted=was_fix_attempted,
        ))
        logger.info(f"FeedbackHandler: Added Go syntax error for {file_path} ({len(errors)} errors)")


    def add_successfully_staged_file(self, file_path: str) -> None:
        """NEW: Record a file that was successfully updated in VFS during partial staging."""
        if file_path not in self._successfully_staged_files:
            self._successfully_staged_files.append(file_path)
            logger.info(f"FeedbackHandler: Marked {file_path} as SUCCESSFULLY STAGED")

    
    def get_feedback_for_orchestrator(self) -> Dict[str, str]:
        """
        Get ALL feedback formatted for Orchestrator prompt.
    
        Returns dict with SEPARATE keys for each feedback type.
        """
        result = {
            "validator_feedback": "",
            "user_feedback": "",
            "test_errors": "",
            "test_run_results": "",
            "validation_errors": "",
            "runtime_test_feedback": "",  # NEW
            "java_syntax_errors": "",
        }
    
        if self._validator_feedback and not self._validator_feedback.approved:
            result["validator_feedback"] = self._validator_feedback.to_prompt_format()
    
        if self._user_feedback:
            result["user_feedback"] = self._user_feedback.to_prompt_format()
    
        if self._test_errors:
            error_parts = []
            for error in self._test_errors:
                error_parts.append(error.to_prompt_format())
            result["test_errors"] = "\n\n".join(error_parts)
    
        if self._test_run_results:
            run_parts = []
            for run_result in self._test_run_results:
                run_parts.append(run_result.to_prompt_format())
            result["test_run_results"] = "\n\n".join(run_parts)
    
        if self._validation_errors:
            result["validation_errors"] = self._validation_errors.to_prompt_format()
    
        # NEW: Add runtime test feedback
        if self._runtime_test_feedback:
            result["runtime_test_feedback"] = self._runtime_test_feedback.to_prompt_format()
    
        if self._staging_errors:
            parts = [e.to_prompt_format() for e in self._staging_errors]
            result["staging_errors"] = "\n\n".join(parts)
    
        # NEW: Add Java syntax errors
        if self._java_syntax_errors:
            parts = [e.to_prompt_format() for e in self._java_syntax_errors]
            result["java_syntax_errors"] = "\n\n".join(parts)

        if self._js_syntax_errors:
            parts = [e.to_prompt_format().replace("JAVA", "JS") for e in self._js_syntax_errors]
            result["js_syntax_errors"] = "\n\n".join(parts)

        if self._ts_syntax_errors:
            parts = [e.to_prompt_format().replace("JAVA", "TS") for e in self._ts_syntax_errors]
            result["ts_syntax_errors"] = "\n\n".join(parts)

        if self._go_syntax_errors:
            parts = [e.to_prompt_format().replace("JAVA", "GO") for e in self._go_syntax_errors]
            result["go_syntax_errors"] = "\n\n".join(parts)

        # NEW: Successfully staged files report (Point 5 of the plan)
        if self._successfully_staged_files:
            parts = [
                "✅ SUCCESSFULLY STAGED FILES",
                "=" * 60,
                "The following files were successfully updated in VFS and contain the requested changes:",
            ]
            for f in self._successfully_staged_files:
                parts.append(f"  • {f}")
            parts.append("\nNOTE: Do NOT regenerate code for these files unless you need further modifications.")
            parts.append("=" * 60)
            result["staged_files_info"] = "\n".join(parts)
        
        return result
        
    
    
    def has_mandatory_feedback(self) -> bool:
        """Check if there's feedback that MUST be addressed (user or test errors)."""
        return self._user_feedback is not None or len(self._test_errors) > 0
    
    def has_any_feedback(self) -> bool:
        """Check if there's any pending feedback."""
        has_validator = self._validator_feedback is not None and not self._validator_feedback.approved
        return has_validator or self.has_mandatory_feedback()
    
    
    
    def clear_feedback(self) -> None:
        """Clear all pending feedback after processing."""
        self._validator_feedback = None
        self._user_feedback = None
        self._test_errors = []
        self._test_run_results = []
        self._validation_errors = None      # NEW: was missing
        self._runtime_test_feedback = None  # NEW
        self._staging_errors = []
        self._java_syntax_errors = []

        self._js_syntax_errors = []
        self._ts_syntax_errors = []
        self._go_syntax_errors = []
        self._successfully_staged_files = []

        logger.info("FeedbackHandler: Cleared all feedback")
    
    
    
    def record_orchestrator_response(
        self,
        source: FeedbackSource,
        accepted: bool,
        reasoning: str,
        action_taken: str,
        revised_instruction: Optional[str] = None,
    ) -> None:
        """Record how Orchestrator responded to feedback."""
        response = OrchestratorFeedbackResponse(
            feedback_source=source,
            accepted=accepted,
            reasoning=reasoning,
            action_taken=action_taken,
            revised_instruction=revised_instruction,
        )
        
        # Update validator feedback if applicable
        if source == FeedbackSource.VALIDATOR and self._validator_feedback:
            self._validator_feedback.orchestrator_accepted = accepted
            self._validator_feedback.orchestrator_reasoning = reasoning
        
        logger.info(f"FeedbackHandler: Recorded response for {source.value} (accepted={accepted})")

    def add_validation_errors(self, validation_result: Dict[str, Any]) -> None:
        """
        NEW: Add validation errors from ChangeValidator.
        
        Args:
            validation_result: Dict from ValidationResult.to_dict()
        """
        feedback = create_validation_error_feedback(validation_result)
        if feedback:
            self._validation_errors = feedback
            logger.info(
                f"FeedbackHandler: Added validation errors "
                f"(errors={feedback.error_count}, warnings={feedback.warning_count})"
            )
        else:
            self._validation_errors = None


    def add_runtime_test_feedback(self, summary_dict: Dict[str, Any]) -> None:
        """
        NEW: Add runtime test feedback from RuntimeTestSummary.
        
        Args:
            summary_dict: Dict from RuntimeTestSummary.to_dict() or ValidationResult.runtime_test_summary
        """
        feedback = create_runtime_test_feedback(summary_dict)
        if feedback:
            self._runtime_test_feedback = feedback
            logger.info(
                f"FeedbackHandler: Added runtime test feedback "
                f"(passed={feedback.passed}, failed={feedback.failed}, skipped={feedback.skipped})"
            )
        else:
            self._runtime_test_feedback = None


def handle_user_validation_action(
    action: UserAction,
    validator_feedback: ValidatorFeedback,
    user_message: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Process user's action on validator rejection.
    
    Args:
        action: What user chose to do
        validator_feedback: The validator's original feedback
        user_message: User's custom message (for REPLACE_CRITIQUE action)
    
    Returns:
        Dict with processed feedback ready for Orchestrator
    """
    handler = FeedbackHandler()
    
    if action == UserAction.CANCEL_REQUEST:
        return {
            "cancelled": True,
            "reason": "User cancelled the request after validator rejection",
        }
    
    elif action == UserAction.OVERRIDE_VALIDATOR:
        # User rejects validator's critique — code goes to tests
        return {
            "cancelled": False,
            "proceed_to_tests": True,
            "validator_overridden": True,
            "validator_feedback": validator_feedback.to_prompt_format(),
        }
    
    elif action == UserAction.REPLACE_CRITIQUE:
        # User provides their own critique (treated as validator feedback)
        handler.add_validator_feedback(ValidatorFeedback(
            approved=False,
            confidence=1.0,  # User is always confident
            verdict=user_message or "User provided custom critique",
            critical_issues=[user_message] if user_message else [],
            model_used="user",
        ))
        return {
            "cancelled": False,
            "proceed_to_tests": False,
            "feedback": handler.get_feedback_for_orchestrator(),
            "feedback_source": "user_as_validator",
        }
    
    elif action == UserAction.ACCEPT_CRITIQUE:
        # User accepts validator critique — send to Orchestrator unchanged
        handler.add_validator_feedback(validator_feedback)
        return {
            "cancelled": False,
            "proceed_to_tests": False,
            "feedback": handler.get_feedback_for_orchestrator(),
            "feedback_source": "validator",
        }
    
    return {"cancelled": False, "error": "Unknown action"}


def _staging_feedback_is_diff_family(mode: Optional[str], file_path: Optional[str]) -> bool:
    """Decide which language family the ACTUALLY APPLIED staging contour belongs to.

    Returns ``True`` when:
      • the mode is one of the four frozen DIFF names AND the file family is not
        ``"python"`` (language-neutral guidance),
      • OR the mode is a known Python-family name AND the file family is
        ``"non_python"`` (the reported ``.go`` + Python-mode defect).

    Returns ``False`` for:
      • a DIFF mode on a Python file (so ``.py`` + ``DIFF_REPLACE`` receives the
        Python soft-hint guidance after the Task-3 correction),
      • a Python mode on a Python file,
      • `None` / empty / unknown extensions.

    The mode is normalized with ``normalize_python_mode_name`` via a guarded
    lazy import so typo/fused variants (``PYREPLACE_EXISTING``,
    ``PYREPLACEEXISTING``, ``PY REPLACE EXISTING``, ``PY_PATCH_IN_METHOD/FUNCTION``,
    …) are canonicalized before classification. On any import failure the plain
    uppercased value is used and the analogue lookup degrades to an empty
    result; this function never raises.
    """
    _diff_modes = {
        "DIFF_INSERT",
        "DIFF_REPLACE",
        "DIFF_REPLACE_TARGET",
        "DIFF_INSERT_TARGET",
    }
    _python_modes = {
        "REPLACE_METHOD",
        "INSERT_INTO_CLASS",
        "PY REPLACE CLASS/FUNCTION",
        "PY PATCH IN METHOD/FUNCTION",
        "PY REPLACE IN METHOD/FUNCTION",
        "PY_REPLACE_EXISTING",
        "PY_INSERT_NEW",
    }
    try:
        mode_u = (mode or "").strip().upper() if isinstance(mode, str) else ""
    except Exception:
        mode_u = ""

    _normalize = None
    _resolve_analogue = None
    try:
        from app.services.file_modifier import (
            normalize_python_mode_name as _normalize,
            resolve_python_mode_diff_analogue as _resolve_analogue,
        )
    except (ImportError, Exception):
        _normalize = None
        _resolve_analogue = None

    if _normalize is not None and mode_u:
        try:
            mode_u = _normalize(mode_u)
        except Exception:
            pass

    try:
        if isinstance(file_path, str) and "." in file_path:
            _suffix = file_path.rsplit(".", 1)[-1].lower()
        else:
            _suffix = ""
        if not _suffix:
            family = "unknown"
        elif _suffix in ("py", "pyi"):
            family = "python"
        else:
            family = "non_python"
    except Exception:
        family = "unknown"

    if family == "unknown":
        return False

    if family == "non_python":
        if mode_u in _python_modes:
            return True
        if _resolve_analogue is not None and mode_u:
            try:
                if _resolve_analogue(mode_u):
                    return True
            except Exception:
                pass

    if mode_u in _diff_modes and family != "python":
        return True
    if mode_u in _python_modes and family == "non_python":
        return True
    return False

