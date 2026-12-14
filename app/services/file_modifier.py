# app/services/file_modifier.py
"""
File Modifier для Agent Mode.

Отвечает за применение сгенерированного кода к файлам:
- Вставка методов в классы
- Замена существующих методов/функций
- Добавление кода в конец файла
- Создание новых файлов
- Корректная обработка отступов

Интегрируется с VirtualFileSystem для staging изменений.
"""

from __future__ import annotations

import re
import logging
from pathlib import Path
from typing import Optional, List, Dict, Any, Tuple, TYPE_CHECKING
from dataclasses import dataclass, field
from enum import Enum
from app.services.tree_sitter_parser import MultiLanguageParser
import ast
import textwrap
from app.services.syntax_fixer_agent import attempt_ai_syntax_fix, extract_surrounding_context
  

# После строки: from enum import Enum
# Добавить:

# Fault-tolerant parser (lazy import)
_tree_sitter_parser = None

def _get_tree_sitter_parser():
    """Ленивый импорт tree-sitter парсера."""
    global _tree_sitter_parser
    if _tree_sitter_parser is None:
        try:
            from app.services.tree_sitter_parser import FaultTolerantParser
            _tree_sitter_parser = FaultTolerantParser()
        except ImportError:
            _tree_sitter_parser = False  # Маркер что недоступен
    return _tree_sitter_parser if _tree_sitter_parser else None


if TYPE_CHECKING:
    from app.services.virtual_fs import VirtualFileSystem
    from app.agents.feedback_handler import StagingErrorType  



logger = logging.getLogger(__name__)


def classify_staging_error(error_message: str, mode: Optional[str] = None) -> "StagingErrorType":
    """Classifies a staging error message into a StagingErrorType for structured feedback."""
    # Lazy import to avoid circular dependency
    from app.agents.feedback_handler import StagingErrorType
    
    error_lower = error_message.lower()
    
    # 0. AMBIGUOUS PATTERN (Highest priority to prevent wrong replacements)
    if "ambiguous replace_pattern" in error_lower or "occurrences found" in error_lower:
        return StagingErrorType.AMBIGUOUS_REPLACE_PATTERN
    
    # 1. SPECIFIC TARGETING ERRORS (Highest priority)
    # If something is "not found", it's a targeting error, even if it caused structure breakage
    if "ambiguous_target_method" in error_lower:
        return StagingErrorType.AMBIGUOUS_TARGET_METHOD
    if "method" in error_lower and "not found" in error_lower:
        return StagingErrorType.METHOD_NOT_FOUND
    if "function" in error_lower and "not found" in error_lower:
        return StagingErrorType.FUNCTION_NOT_FOUND
    if "class" in error_lower and "not found" in error_lower:
        return StagingErrorType.CLASS_NOT_FOUND
    if ("pattern" in error_lower or "anchor" in error_lower) and "not found" in error_lower:
        _mode_u = normalize_python_mode_name(mode)
        _replace_family = {
            "PY_REPLACE_EXISTING",
            "PY REPLACE IN METHOD/FUNCTION",
            "PY REPLACE CLASS/FUNCTION",
            "REPLACE_GLOBAL",
            "DIFF_REPLACE",
            "REPLACE IN METHOD/FUNCTION",
            "REPLACE CLASS/FUNCTION",
            "REPLACE_IMPORT",
            "REPLACE_IN_CLASS",
            "MODIFY_ATTRIBUTE",
            "MODIFY_GLOBAL",
            "REPLACE_CONSTANT",
        }
        if _mode_u in _replace_family:
            return StagingErrorType.REPLACE_PATTERN_NOT_FOUND
        return StagingErrorType.INSERT_PATTERN_NOT_FOUND
    if "insert_after_target" in error_lower and "not found" in error_lower:
        return StagingErrorType.INSERT_AFTER_TARGET_NOT_FOUND
    if "insert_before_target" in error_lower and "not found" in error_lower:
        return StagingErrorType.INSERT_BEFORE_TARGET_NOT_FOUND
    if "attribute" in error_lower and "not found" in error_lower:
        return StagingErrorType.INSERT_PATTERN_NOT_FOUND

    # 2. INTEGRITY ERRORS (Code loss detection)
    if "integrity" in error_lower or "unintended deletion" in error_lower or "code loss" in error_lower:
        return StagingErrorType.INTEGRITY_FAILURE
    if "disappeared" in error_lower and ("method" in error_lower or "class" in error_lower):
        return StagingErrorType.INTEGRITY_FAILURE

    # 3. SYNTAX/STRUCTURE ERRORS
    if "pre-existing corruption" in error_lower or "file already broken" in error_lower:
        return StagingErrorType.PRE_EXISTING_CORRUPTION
    if "structural errors detected" in error_lower or "structure validation failed" in error_lower:
        return StagingErrorType.SYNTAX_VALIDATION_FAILED
    if "syntax validation failed" in error_lower or "ai fix produced" in error_lower:
        return StagingErrorType.SYNTAX_VALIDATION_FAILED
    if "ai syntax fixer crashed" in error_lower:
        return StagingErrorType.SYNTAX_VALIDATION_FAILED
    # NEW: fixed-engine syntax refusals must not fall through to UNKNOWN.
    if "produced invalid syntax" in error_lower:
        return StagingErrorType.SYNTAX_VALIDATION_FAILED
    if "is still invalid" in error_lower:
        return StagingErrorType.SYNTAX_VALIDATION_FAILED
    if "still invalid — refusing" in error_lower:
        return StagingErrorType.SYNTAX_VALIDATION_FAILED
    
    # 4. MISSING PARAMETERS
    if "target_class" in error_lower and "required" in error_lower:
        return StagingErrorType.MISSING_TARGET_CLASS
    if "target_method" in error_lower and "required" in error_lower:
        return StagingErrorType.MISSING_TARGET_METHOD
    if "target_function" in error_lower and "required" in error_lower:
        return StagingErrorType.MISSING_TARGET_FUNCTION
    if "replace_pattern" in error_lower and "required" in error_lower:
        return StagingErrorType.REPLACE_PATTERN_NOT_FOUND    
    if "requires exactly one of" in error_lower:
        return StagingErrorType.INVALID_TARGET_SELECTION
    
    
    # 5. MISC
    if "unknown mode" in error_lower or "valid modes" in error_lower:
        return StagingErrorType.INVALID_MODE
    if "parser" in error_lower and "not available" in error_lower:
        return StagingErrorType.PARSER_UNAVAILABLE
    if "no operation specified" in error_lower:
        return StagingErrorType.INVALID_CODE_FORMAT
    
    if mode == "ADD_NEW_FUNCTION" or mode == "CREATE_FUNCTION":
        if "must be a function definition" in error_lower:
            return StagingErrorType.INVALID_CODE_FORMAT
    
    # 6. AMBIGUOUS PATTERN
    if "ambiguous" in error_lower and ("replace pattern" in error_lower or "insert anchor" in error_lower):
        return StagingErrorType.AMBIGUOUS_REPLACE_PATTERN
    
    return StagingErrorType.UNKNOWN


# ============================================================================
# ENUMS & DATA STRUCTURES
# ============================================================================

class ModifyMode(Enum):
    """Режимы модификации файла"""
    REPLACE_FILE = "replace_file"       # Заменить весь файл
    INSERT_INTO_CLASS = "insert_class"  # Вставить метод в класс
    INSERT_INTO_FILE = "insert_file"    # Вставить в файл (после импортов)
    APPEND_TO_FILE = "append_file"      # Добавить в конец файла
    REPLACE_METHOD = "replace_method"   # Заменить существующий метод
    REPLACE_FUNCTION = "replace_func"   # Заменить существующую функцию
    REPLACE_CLASS = "replace_class"     # Заменить существующий класс
    INSERT_IMPORT = "insert_import"     # Добавить импорт
    REPLACE_IMPORT = "replace_import"   # Заменить существующий импорт
    PATCH_METHOD = "patch_method"       # Вставить код внутрь существующего метода
    INSERT_IN_CLASS = "insert_in_class"        # Вставить атрибут в тело класса
    REPLACE_IN_CLASS = "replace_in_class"      # Заменить атрибут в теле класса
    REPLACE_IN_METHOD = "replace_in_method"    # Заменить строку внутри метода
    INSERT_IN_FUNCTION = "insert_in_function"  # Вставить код внутрь функции
    REPLACE_IN_FUNCTION = "replace_in_function" # Заменить код внутри функции
    ADD_NEW_FUNCTION = "add_new_function"      # Добавить новую функцию
    REPLACE_GLOBAL = "replace_global"          # Заменить глобальную переменную/константу
    PY_REPLACE_CLASS_FUNCTION = "py_replace_class_function"  # Заменить класс ИЛИ функцию (групповой)
    ADD_NEW_CLASS = "add_new_class"            # Добавить новый класс


@dataclass
class ModifyInstruction:
    """Инструкция для модификации файла"""
    mode: ModifyMode
    code: str
    target_class: Optional[str] = None      # Для INSERT_INTO_CLASS, REPLACE_METHOD
    target_method: Optional[str] = None     # Для REPLACE_METHOD
    target_function: Optional[str] = None   # Для REPLACE_FUNCTION
    target_attribute: Optional[str] = None  # Для замены атрибута в классе
    insert_after: Optional[str] = None      # Вставить после указанного элемента
    insert_before: Optional[str] = None     # Вставить перед указанным элементом
    replace_pattern: Optional[str] = None   # Паттерн для поиска и замены
    replace_pattern_line: Optional[int] = None   # Опциональный номер строки (1-indexed) для REPLACE PATTERN.
    replace_pattern_line_end: Optional[int] = None
    preserve_imports: bool = True           # Сохранять существующие импорты
    auto_format: bool = True                # Автоформатирование отступов
    skip_normalization: bool = False        # Пропустить нормализацию отступов (для auto-correct)




@dataclass
class ModifyResult:
    """Результат модификации"""
    success: bool
    new_content: str
    message: str
    changes_made: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    lines_added: int = 0
    lines_removed: int = 0
    error_type: Optional[Any] = None  # StagingErrorType when validation fails
    broken_content: Optional[str] = None  # The merged result that failed validation (non-Python AI fixer use)
    
    def to_dict(self) -> Dict[str, Any]:
        return {
            "success": self.success,
            "message": self.message,
            "changes_made": self.changes_made,
            "warnings": self.warnings,
            "lines_added": self.lines_added,
            "lines_removed": self.lines_removed,
        }



@dataclass
class ApplyResult:
    """Result of applying a CodeBlock (Agent Mode)"""
    success: bool
    message: str
    file_path: str
    mode: str
    changes_made: List[str]
    error_type: Optional[StagingErrorType] = None
    new_content: Optional[str] = None
    broken_content: Optional[str] = None  # The merged result that failed validation (non-Python AI fixer use)


# ============================================================================
# PARSED CODE BLOCK (from Generator Agent Mode output)
# ============================================================================

@dataclass
class ParsedCodeBlock:
    """
    Распарсенный CODE_BLOCK из ответа Генератора (Agent Mode).
    
    Формат CODE_BLOCK:
        ### CODE_BLOCK
        FILE: path/to/file.py
        MODE: REPLACE_METHOD
        TARGET_CLASS: ClassName
        TARGET_METHOD: method_name
        
        ```python
        def method_name(self):
            ...
        ```
        ### END_CODE_BLOCK
    
    Attributes:
        file_path: Путь к файлу
        mode: Режим модификации (строка, маппится на ModifyMode)
        code: Сгенерированный код
        target_class: Целевой класс (для методов)
        target_method: Целевой метод
        target_function: Целевая функция
        insert_after: Вставить после элемента
        insert_before: Вставить перед элементом
        insert_after_target: Вставить после указанной сущности (метод, класс, функция)
        insert_before_target: Вставить перед указанной сущностью
        replace_pattern: Паттерн для поиска и замены
    """
    def __init__(
        self,
        file_path: str,
        mode: str,
        code: str,
        target_class: Optional[str] = None,
        target_method: Optional[str] = None,
        target_function: Optional[str] = None,
        target_attribute: Optional[str] = None,
        insert_after: Optional[str] = None,
        insert_before: Optional[str] = None,
        insert_after_target: Optional[str] = None,
        insert_before_target: Optional[str] = None,
        replace_pattern: Optional[str] = None,
        replace_pattern_line: Optional[int] = None,   # ⭐ НОВОЕ
        replace_pattern_line_end: Optional[int] = None,
        language: Optional[str] = None,
    ):
        self.file_path = file_path
        self.mode = mode
        self.code = code
        self.target_class = target_class
        self.target_method = target_method
        self.target_function = target_function
        self.target_attribute = target_attribute
        self.insert_after = insert_after
        self.insert_before = insert_before
        self.insert_after_target = insert_after_target
        self.insert_before_target = insert_before_target
        self.replace_pattern = replace_pattern
        self.replace_pattern_line = replace_pattern_line   # ⭐ НОВОЕ
        self.replace_pattern_line_end = replace_pattern_line_end
        self.language = language  # Programming language (python, javascript, typescript, go, java)
    
    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary for serialization."""
        return {
            'file_path': self.file_path,
            'mode': self.mode,
            'code': self.code,
            'target_class': self.target_class,
            'target_method': self.target_method,
            'target_function': self.target_function,
            'target_attribute': self.target_attribute,
            'insert_after': self.insert_after,
            'insert_before': self.insert_before,
            'insert_after_target': self.insert_after_target,
            'insert_before_target': self.insert_before_target,
            'replace_pattern': self.replace_pattern,
            'replace_pattern_line': self.replace_pattern_line,   # ⭐ НОВОЕ
            'replace_pattern_line_end': self.replace_pattern_line_end,
            'language': self.language,
        }

class MultiLangDiffInstruction:
    """Instruction for diff-based code insertion in non-Python languages."""
    
    def __init__(
        self,
        file_path: str,
        language: str,
        code: str,
        target_class: Optional[str] = None,
        target_method: Optional[str] = None,
        target_function: Optional[str] = None,
        insert_after: Optional[str] = None,
        insert_before: Optional[str] = None,
        insert_after_target: Optional[str] = None,
        insert_before_target: Optional[str] = None,
        replace_pattern: Optional[str] = None,
        replace_pattern_line: Optional[int] = None,
        replace_pattern_line_end: Optional[int] = None,
        mode: str = "DIFF_INSERT",
    ):
        """Initialize multi-language diff instruction."""
        self.file_path = file_path
        self.language = language
        self.code = code
        self.target_class = target_class
        self.target_method = target_method
        self.target_function = target_function
        self.insert_after = insert_after
        self.insert_before = insert_before
        self.insert_after_target = insert_after_target
        self.insert_before_target = insert_before_target
        self.replace_pattern = replace_pattern
        self.replace_pattern_line = replace_pattern_line
        self.replace_pattern_line_end = replace_pattern_line_end
        self.mode = mode

# ============================================================================
# MAIN CLASS
# ============================================================================

class FileModifier:
    """
    Модификатор файлов для Agent Mode.
    
    Применяет код к файлам с учётом:
    - Структуры файла (классы, методы, функции)
    - Отступов (определяет автоматически)
    - Существующих импортов
    
    Example:
        >>> modifier = FileModifier()
        >>> 
        >>> # Вставка метода в класс
        >>> result = modifier.apply(
        ...     existing_content=old_code,
        ...     instruction=ModifyInstruction(
        ...         mode=ModifyMode.INSERT_INTO_CLASS,
        ...         code=new_method_code,
        ...         target_class="MyClass",
        ...         insert_after="__init__"
        ...     )
        ... )
        >>> print(result.new_content)
    """
    
    DEFAULT_INDENT = 4
    
    # Temporary storage for inserted code block info (for SyntaxChecker)
    # Format: {"start_line": int, "end_line": int, "code": str, "target_indent": int}
    _last_inserted_block: Optional[Dict[str, Any]] = None

    # ========================================================================
    # MODE MAPPING: CODE_BLOCK MODE → ModifyMode
    # ========================================================================
    
    MODE_MAPPING: Dict[str, ModifyMode] = {
        # Полная замена файла (новый файл или перезапись)
        "REPLACE_FILE": ModifyMode.REPLACE_FILE,
        "CREATE_FILE": ModifyMode.REPLACE_FILE,  # Алиас

        # Вставка в класс
        "INSERT_CLASS": ModifyMode.INSERT_INTO_CLASS,
        "INSERT_INTO_CLASS": ModifyMode.INSERT_INTO_CLASS,  # Алиас (parser token from code_generator)
        "ADD_METHOD": ModifyMode.INSERT_INTO_CLASS,  # Алиас

        # Вставка в файл (после импортов)
        "INSERT_FILE": ModifyMode.INSERT_INTO_FILE,
        "ADD_FUNCTION": ModifyMode.INSERT_INTO_FILE,  # Алиас

        # Добавление в конец файла
        "APPEND_FILE": ModifyMode.APPEND_TO_FILE,
        "APPEND": ModifyMode.APPEND_TO_FILE,  # Алиас

        # Замена существующего метода
        "REPLACE_METHOD": ModifyMode.REPLACE_METHOD,
        "MODIFY_METHOD": ModifyMode.REPLACE_METHOD,  # Алиас

        # Замена существующей функции
        "REPLACE_FUNCTION": ModifyMode.REPLACE_FUNCTION,
        "MODIFY_FUNCTION": ModifyMode.REPLACE_FUNCTION,  # Алиас

        # Замена существующего класса
        "REPLACE_CLASS": ModifyMode.REPLACE_CLASS,
        "MODIFY_CLASS": ModifyMode.REPLACE_CLASS,  # Алиас

        # Добавление импортов
        "INSERT_IMPORT": ModifyMode.INSERT_IMPORT,
        "ADD_IMPORT": ModifyMode.INSERT_IMPORT,  # Алиас

        # Замена импортов
        "REPLACE_IMPORT": ModifyMode.REPLACE_IMPORT,

        # Внутрь метода:
        "PATCH_METHOD": ModifyMode.PATCH_METHOD,
        "INSERT_INTO_METHOD": ModifyMode.PATCH_METHOD,  # Алиас
        "ADD_LINES": ModifyMode.PATCH_METHOD,           # Алиас

        # Работа с телом класса (атрибуты)
        "INSERT_IN_CLASS": ModifyMode.INSERT_IN_CLASS,
        "ADD_ATTRIBUTE": ModifyMode.INSERT_IN_CLASS,  # Алиас
        "REPLACE_IN_CLASS": ModifyMode.REPLACE_IN_CLASS,
        "MODIFY_ATTRIBUTE": ModifyMode.REPLACE_IN_CLASS,  # Алиас

        # Работа внутри методов
        "REPLACE_IN_METHOD": ModifyMode.REPLACE_IN_METHOD,
        "MODIFY_METHOD_LINE": ModifyMode.REPLACE_IN_METHOD,  # Алиас

        # Работа внутри функций
        "INSERT_IN_FUNCTION": ModifyMode.INSERT_IN_FUNCTION,
        "PATCH_FUNCTION": ModifyMode.INSERT_IN_FUNCTION,  # Алиас
        "REPLACE_IN_FUNCTION": ModifyMode.REPLACE_IN_FUNCTION,

        # Новые функции
        "ADD_NEW_FUNCTION": ModifyMode.ADD_NEW_FUNCTION,
        "CREATE_FUNCTION": ModifyMode.ADD_NEW_FUNCTION,  # Алиас

        # Глобальные переменные
        "REPLACE_GLOBAL": ModifyMode.REPLACE_GLOBAL,
        "MODIFY_GLOBAL": ModifyMode.REPLACE_GLOBAL,  # Алиас
        "REPLACE_CONSTANT": ModifyMode.REPLACE_GLOBAL,  # Алиас

        "ADD_NEW_CLASS": ModifyMode.ADD_NEW_CLASS,
        # === Canonical AI-facing Python-only mode names (task 2) ===
        "PY_REPLACE_EXISTING": ModifyMode.REPLACE_GLOBAL,
        "PY_INSERT_NEW": ModifyMode.INSERT_INTO_FILE,
        "PY PATCH IN METHOD/FUNCTION": ModifyMode.PATCH_METHOD,
        "PY REPLACE IN METHOD/FUNCTION": ModifyMode.REPLACE_IN_METHOD,
        "PY REPLACE CLASS/FUNCTION": ModifyMode.PY_REPLACE_CLASS_FUNCTION,
        # Hidden transitional aliases without the PY prefix
        "PATCH IN METHOD/FUNCTION": ModifyMode.PATCH_METHOD,
        "REPLACE IN METHOD/FUNCTION": ModifyMode.REPLACE_IN_METHOD,
        "REPLACE CLASS/FUNCTION": ModifyMode.PY_REPLACE_CLASS_FUNCTION,
    }
    
    # DIFF modes for non-Python languages (handled separately via apply_multilang_diff)
    DIFF_MODES: set = {"DIFF_INSERT", "DIFF_REPLACE", "DIFF_REPLACE_TARGET", "DIFF_INSERT_TARGET"}
    # Canonical AI-facing vocabulary advertised in staging feedback.
    AI_FACING_MODES: Tuple[str, ...] = (
        "REPLACE_FILE",
        "REPLACE_METHOD",
        "INSERT_INTO_CLASS",
        "PY REPLACE CLASS/FUNCTION",
        "PY PATCH IN METHOD/FUNCTION",
        "PY REPLACE IN METHOD/FUNCTION",
        "PY_REPLACE_EXISTING",
        "PY_INSERT_NEW",
        "DIFF_INSERT",
        "DIFF_REPLACE",
        "DIFF_REPLACE_TARGET",
        "DIFF_INSERT_TARGET",
    )
    # Extensions for code files that REQUIRE Tree-sitter/Syntax validation
    SUPPORTED_CODE_EXTENSIONS: frozenset[str] = frozenset({
        '.py', '.java', '.js', '.jsx', '.ts', '.tsx',
        '.cts', '.mts', '.cjs', '.mjs',
        '.go', '.c', '.cpp', '.cs'
    })

    def is_plain_text_file(self, file_path: str) -> bool:
        """Returns True if the file should be treated as plain text (no structural validation)."""
        ext = Path(file_path).suffix.lower()
        return ext not in self.SUPPORTED_CODE_EXTENSIONS

    def __init__(self, default_indent: int = 4, project_python_path: Optional[str] = None):
        """
        Args:
            default_indent: Размер отступа по умолчанию (пробелы)
            project_python_path: Путь к Python интерпретатору проекта (для SyntaxChecker)
        """
        self.default_indent = default_indent
        self.project_python_path = project_python_path
    
    
    def apply(
        self,
        existing_content: str,
        instruction: ModifyInstruction,
    ) -> ModifyResult:
        """
        Применяет инструкцию модификации к содержимому файла.
        
        Args:
            existing_content: Текущее содержимое файла (пустая строка для новых)
            instruction: Инструкция модификации
            
        Returns:
            ModifyResult с новым содержимым
        """
        mode = instruction.mode
        
        try:
            if mode == ModifyMode.REPLACE_FILE:
                result = self._replace_file(existing_content, instruction)
            
            elif mode == ModifyMode.INSERT_INTO_CLASS:
                result = self._insert_into_class(existing_content, instruction)
            
            elif mode == ModifyMode.INSERT_INTO_FILE:
                result = self._insert_into_file(existing_content, instruction)
            
            elif mode == ModifyMode.APPEND_TO_FILE:
                result = self._append_to_file(existing_content, instruction)
            
            elif mode == ModifyMode.REPLACE_METHOD:
                result = self._replace_method(existing_content, instruction)
            
            elif mode == ModifyMode.REPLACE_FUNCTION:
                result = self._replace_function(existing_content, instruction)
            
            elif mode == ModifyMode.REPLACE_CLASS:
                result = self._replace_class(existing_content, instruction)

            elif mode == ModifyMode.PY_REPLACE_CLASS_FUNCTION:
                result = self._replace_class_function(existing_content, instruction)
            
            elif mode == ModifyMode.INSERT_IMPORT:
                result = self._insert_import(existing_content, instruction)
                
            elif mode == ModifyMode.REPLACE_IMPORT:
                result = self._replace_import(existing_content, instruction)
            
            elif mode == ModifyMode.PATCH_METHOD:
                result = self._patch_method(existing_content, instruction)
            
            # ====== НОВЫЕ ОБРАБОТЧИКИ ======
            elif mode == ModifyMode.INSERT_IN_CLASS:
                result = self._insert_in_class(existing_content, instruction)
            
            elif mode == ModifyMode.REPLACE_IN_CLASS:
                result = self._replace_in_class(existing_content, instruction)
            
            elif mode == ModifyMode.REPLACE_IN_METHOD:
                result = self._replace_in_method(existing_content, instruction)
            
            elif mode == ModifyMode.INSERT_IN_FUNCTION:
                result = self._insert_in_function(existing_content, instruction)
            
            elif mode == ModifyMode.REPLACE_IN_FUNCTION:
                result = self._replace_in_function(existing_content, instruction)
            
            elif mode == ModifyMode.ADD_NEW_FUNCTION:
                result = self._add_new_function(existing_content, instruction)
            
            elif mode == ModifyMode.REPLACE_GLOBAL:
                result = self._replace_global(existing_content, instruction)
            
            elif mode == ModifyMode.ADD_NEW_CLASS:
                result = self._add_new_class(existing_content, instruction)
            
            else:
                result = ModifyResult(
                    success=False,
                    new_content=existing_content,
                    message=f"Unknown modify mode: {mode}",
                )
                
            # === AUTO-CORRECTION LOGIC ===
            if not result.success:
                corrected = self._try_auto_correct(existing_content, instruction, result)
                if corrected and corrected.success:
                    corrected.message += " (Auto-corrected)"
                    corrected.changes_made.append(f"Auto-corrected mode from {mode.name}")
                    return corrected
            
            return result
                
        except Exception as e:
            logger.error(f"Modification failed: {e}", exc_info=True)
            return ModifyResult(
                success=False,
                new_content=existing_content,
                message=f"Modification error: {e}",
                warnings=[str(e)],
            )
    
    
    def _try_auto_correct(
        self,
        existing_content: str,
        instruction: ModifyInstruction,
        failed_result: ModifyResult
    ) -> Optional[ModifyResult]:
        """
        Attempts to auto-correct common staging errors (e.g. Function vs Method confusion).
        Only triggers if the original modification failed with a 'not found' or 'required' error.
        
        CRITICAL FIX: When switching modes, we use the ORIGINAL code without any normalization.
        This prevents indentation corruption. SyntaxChecker will fix any issues later.
        
        IMPROVED: Now checks BOTH target_function AND target_method fields to find the actual target,
        since AI often confuses which field to use.
        """
        msg = failed_result.message.lower()
        
        # 1. Allow "not found" (obj missing) AND "required" (field missing) errors
        if "not found" not in msg and "required" not in msg:
            return None

        # Get parser
        ts_parser = _get_tree_sitter_parser()
        if not ts_parser:
            return None

        try:
            parse_result = ts_parser.parse(existing_content)
        except Exception as e:
            logger.warning(f"Auto-correct parse failed: {e}")
            return None

        # Helper to simplify instruction creation
        # CRITICAL: Always use original code WITHOUT normalization to prevent indent corruption
        def create_correction(new_mode: ModifyMode, **kwargs) -> ModifyInstruction:
            return ModifyInstruction(
                mode=new_mode,
                code=instruction.code,
                target_class=kwargs.get('target_class', instruction.target_class),
                target_method=kwargs.get('target_method', instruction.target_method),
                target_function=kwargs.get('target_function', instruction.target_function),
                target_attribute=kwargs.get('target_attribute', instruction.target_attribute),
                insert_after=kwargs.get('insert_after', instruction.insert_after),
                insert_before=kwargs.get('insert_before', instruction.insert_before),
                replace_pattern=kwargs.get('replace_pattern', instruction.replace_pattern),
                replace_pattern_line=kwargs.get('replace_pattern_line', instruction.replace_pattern_line),  # ⭐ НОВОЕ
                replace_pattern_line_end=kwargs.get('replace_pattern_line_end', instruction.replace_pattern_line_end),
                preserve_imports=instruction.preserve_imports,
                auto_format=instruction.auto_format,
                skip_normalization=True
            )

        # Helper to find target name from any available field
        def get_target_name() -> Optional[str]:
            """Get target name from any available field."""
            return instruction.target_function or instruction.target_method or instruction.target_attribute

        # Helper to find if target is a global function
        def find_as_function(name: str) -> bool:
            """Check if name exists as a global function."""
            return parse_result.get_function(name) is not None

        # Helper to find if target is a method (returns class name if unique)
        def find_as_method(name: str) -> Optional[str]:
            """Check if name exists as a method. Returns class name if unique, None otherwise."""
            candidates = []
            for cls in parse_result.classes:
                for method in cls.methods:
                    if method.name == name:
                        candidates.append(cls.name)
            return candidates[0] if len(candidates) == 1 else None

        # === SCENARIO 0: Universal Target Resolution ===
        # AI often uses wrong mode but specifies correct target in some field
        # Try to find the target and switch to correct mode
        target_name = get_target_name()
        
        if target_name:
            # Check if it's a global function
            if find_as_function(target_name):
                # Target is a function - determine correct mode
                if instruction.mode in (ModifyMode.REPLACE_METHOD, ModifyMode.REPLACE_FUNCTION):
                    logger.info(f"Auto-correction: '{target_name}' is a function. Switching to REPLACE_FUNCTION.")
                    new_instruction = create_correction(
                        ModifyMode.REPLACE_FUNCTION,
                        target_function=target_name,
                        target_method=None,
                        target_class=None
                    )
                    return self._replace_function(existing_content, new_instruction)
                
                elif instruction.mode in (ModifyMode.REPLACE_IN_METHOD, ModifyMode.REPLACE_IN_FUNCTION):
                    logger.info(f"Auto-correction: '{target_name}' is a function. Switching to REPLACE_IN_FUNCTION.")
                    new_instruction = create_correction(
                        ModifyMode.REPLACE_IN_FUNCTION,
                        target_function=target_name,
                        target_method=None,
                        target_class=None
                    )
                    return self._replace_in_function(existing_content, new_instruction)
                
                elif instruction.mode in (ModifyMode.PATCH_METHOD, ModifyMode.INSERT_IN_FUNCTION):
                    logger.info(f"Auto-correction: '{target_name}' is a function. Using PATCH_METHOD(class=None).")
                    new_instruction = create_correction(
                        ModifyMode.PATCH_METHOD,
                        target_method=target_name,
                        target_class=None
                    )
                    return self._patch_method(existing_content, new_instruction)
                
                elif instruction.mode == ModifyMode.INSERT_INTO_CLASS:
                    target_class = instruction.target_class
                    target_method = instruction.target_method
                    if target_class and target_method:
                        method_info = parse_result.get_method(target_class, target_method)
                        if method_info:
                            logger.info(f"Auto-correction: '{target_method}' is a method. Switching to INSERT_INTO_CLASS.")
                            new_instruction = create_correction(
                                ModifyMode.INSERT_INTO_CLASS,
                                target_class=target_class,
                                target_method=target_method
                            )
                            return self._insert_into_class(existing_content, new_instruction)
            
            # Check if it's a method
            class_name = find_as_method(target_name)
            if class_name:
                if instruction.mode in (ModifyMode.REPLACE_FUNCTION, ModifyMode.REPLACE_METHOD):
                    logger.info(f"Auto-correction: '{target_name}' is a method in '{class_name}'. Switching to REPLACE_METHOD.")
                    new_instruction = create_correction(
                        ModifyMode.REPLACE_METHOD,
                        target_class=class_name,
                        target_method=target_name,
                        target_function=None
                    )
                    return self._replace_method(existing_content, new_instruction)
                
                elif instruction.mode in (ModifyMode.REPLACE_IN_FUNCTION, ModifyMode.REPLACE_IN_METHOD):
                    logger.info(f"Auto-correction: '{target_name}' is a method in '{class_name}'. Switching to REPLACE_IN_METHOD.")
                    new_instruction = create_correction(
                        ModifyMode.REPLACE_IN_METHOD,
                        target_class=class_name,
                        target_method=target_name,
                        target_function=None
                    )
                    return self._replace_in_method(existing_content, new_instruction)
                
                elif instruction.mode in (ModifyMode.PATCH_METHOD, ModifyMode.INSERT_IN_FUNCTION):
                    logger.info(f"Auto-correction: '{target_name}' is a method in '{class_name}'. Using PATCH_METHOD.")
                    new_instruction = create_correction(
                        ModifyMode.PATCH_METHOD,
                        target_class=class_name,
                        target_method=target_name
                    )
                    return self._patch_method(existing_content, new_instruction)
                
                elif instruction.mode == ModifyMode.INSERT_INTO_FILE:
                    logger.info("Auto-correction: Switching to INSERT_INTO_FILE mode.")
                    new_instruction = create_correction(
                        ModifyMode.INSERT_INTO_FILE,
                        target_function=None,
                        target_method=None,
                        target_class=None
                    )
                    return self._insert_into_file(existing_content, new_instruction)

        # === SCENARIO 3: REPLACE_IN_CLASS -> REPLACE_METHOD ===
        if instruction.mode == ModifyMode.REPLACE_IN_CLASS:
            target_class = instruction.target_class
            target_attribute = instruction.target_attribute
            if target_class and target_attribute:
                method_info = parse_result.get_method(target_class, target_attribute)
                if method_info:
                    logger.info(f"Auto-correction: '{target_attribute}' is a method. Switching to REPLACE_METHOD.")
                    new_instruction = create_correction(
                        ModifyMode.REPLACE_METHOD,
                        target_class=target_class,
                        target_method=target_attribute
                    )
                    return self._replace_method(existing_content, new_instruction)

        return None
    
    
    def apply_to_vfs(
            self,
            vfs: 'VirtualFileSystem',
            file_path: str,
            instruction: ModifyInstruction,
        ) -> ModifyResult:
            """
            Применяет модификацию и стейджит результат в VFS.

            IMPROVED: Validates syntax before staging to prevent cascading failures.
            If applied change breaks file syntax, attempts to fix with autopep8 first.
            Skips Tree-sitter validation for plain-text files.

            Args:
                vfs: VirtualFileSystem instance
                file_path: Путь к файлу
                instruction: Инструкция модификации
    
            Returns:
                ModifyResult
            """
            from app.services.virtual_fs import ChangeType
        
            existing_content = vfs.read_file(file_path) or ""
            result = self.apply(existing_content, instruction)
            file_ext = Path(file_path).suffix.lower()

            # BRANCH A: plain-text files — skip all validation, stage directly
            if self.is_plain_text_file(file_path):
                if result.success:
                    change_type = ChangeType.CREATE if not existing_content else ChangeType.MODIFY
                    vfs.stage_change(file_path, result.new_content, change_type)
                    logger.info(f"Staged plain-text modification to {file_path}")
                return result

            # BRANCH B: non-Python code files (Go/Java/JS/TS) — lightweight validation only
            non_python_extensions = {'.java', '.js', '.jsx', '.cjs', '.mjs', '.ts', '.tsx', '.cts', '.mts', '.go'}
            if file_ext in non_python_extensions:
                if result.success and result.new_content:
                    language_map = {
                        '.java': 'java', '.js': 'javascript', '.jsx': 'jsx',
                        '.cjs': 'javascript', '.mjs': 'javascript',
                        '.ts': 'typescript', '.tsx': 'tsx',
                        '.cts': 'typescript', '.mts': 'typescript',
                        '.go': 'go',
                    }                    
                    language = language_map.get(file_ext)
                    if language:
                        is_valid, errors = self._validate_multilang_syntax(result.new_content, language)
                        if not is_valid:
                            from app.agents.feedback_handler import StagingErrorType
                            logger.warning(f"Syntax validation failed for {file_path}: {errors}")
                            result.success = False
                            result.error_type = StagingErrorType.SYNTAX_VALIDATION_FAILED
                            result.message = (
                                f"Syntax validation failed: applied change breaks file structure. "
                                f"This would cause cascading failures for subsequent blocks. "
                                f"Errors: {'; '.join(errors[:2])}"
                            )
                            result.new_content = existing_content
                            return result
                # Stage if successful
                if result.success:
                    change_type = ChangeType.CREATE if not existing_content else ChangeType.MODIFY
                    vfs.stage_change(file_path, result.new_content, change_type)
                    logger.info(f"Staged modification to {file_path}")
                return result

            # BRANCH C: Python files — full Tree-sitter + autopep8 repair
            if result.success and result.new_content:
                ts_parser = _get_tree_sitter_parser()
                if ts_parser:
                    try:
                        parse_result = ts_parser.parse(result.new_content)
                        if parse_result.has_errors:
                            critical_error = False
                            error_details = []
                            for error in parse_result.errors[:3]:
                                error_str = str(error).lower()
                                if any(kw in error_str for kw in ['class', 'def', 'indent', 'expected']):
                                    critical_error = True
                                    error_details.append(str(error))
                            if instruction.target_class:
                                class_info = parse_result.get_class(instruction.target_class)
                                if class_info is None:
                                    critical_error = True
                                    error_details.append(f"Class '{instruction.target_class}' no longer parseable")
                            if critical_error:
                                logger.info(f"Syntax error detected in {file_path}, attempting autopep8 repair...")
                                repaired_content = None
                                try:
                                    from app.services.syntax_checker import SyntaxChecker
                                    checker = SyntaxChecker(use_black=False, use_autopep8=False,
                                                           project_python_path=self.project_python_path)
                                    fix_result = checker.check_python(result.new_content, auto_fix=True)
                                    if fix_result.was_auto_fixed and fix_result.fixed_content:
                                        fixed_parse = ts_parser.parse(fix_result.fixed_content)
                                        still_critical = False
                                        if fixed_parse.has_errors:
                                            for error in fixed_parse.errors[:3]:
                                                error_str = str(error).lower()
                                                if any(kw in error_str for kw in ['class', 'def', 'indent', 'expected']):
                                                    still_critical = True
                                                    break
                                        if instruction.target_class and not still_critical:
                                            if fixed_parse.get_class(instruction.target_class) is None:
                                                still_critical = True
                                        if not still_critical:
                                            logger.info(f"Autopep8 repair succeeded for {file_path}")
                                            repaired_content = fix_result.fixed_content
                                            result.new_content = repaired_content
                                            result.changes_made.append("Auto-repaired syntax with autopep8")
                                        else:
                                            logger.warning(f"Autopep8 repair did not resolve critical errors in {file_path}")
                                except ImportError:
                                    logger.debug("SyntaxChecker not available for repair attempt")
                                except Exception as e:
                                    logger.warning(f"Autopep8 repair failed: {e}")
                                if repaired_content is None:
                                    from app.agents.feedback_handler import StagingErrorType
                                    logger.warning(f"Syntax validation failed for {file_path}: {error_details}")
                                    result.success = False
                                    result.error_type = StagingErrorType.SYNTAX_VALIDATION_FAILED
                                    result.message = (
                                        f"Syntax validation failed: applied change breaks file structure. "
                                        f"Autopep8 repair was attempted but failed. "
                                        f"This would cause cascading failures for subsequent blocks. "
                                        f"Errors: {'; '.join(error_details[:2])}"
                                    )
                                    result.new_content = existing_content
                                    return result
                    except Exception as e:
                        logger.debug(f"Syntax validation skipped due to parser error: {e}")

            # Final staging for Python files that passed or had non-critical errors
            if result.success:
                change_type = ChangeType.CREATE if not existing_content else ChangeType.MODIFY
                vfs.stage_change(file_path, result.new_content, change_type)
                logger.info(f"Staged modification to {file_path}")
            return result
    
    # ========================================================================
    # CODE_BLOCK APPLICATION (Agent Mode)
    # ========================================================================
    
    def apply_code_block(self, existing_content: str, block: ParsedCodeBlock) -> ApplyResult:
        """
        Apply a single code block to content (VFS-aware).
        Delegates actual modification logic to self.apply() for Python modes,
        or to self.apply_multilang_diff() for DIFF modes (non-Python languages).

        Args:
            existing_content: Current file content from VFS
            block: ParsedCodeBlock with mode and code

        Returns:
            ApplyResult with success status, new_content, and error info
        """
        result = ApplyResult(
            success=False,
            message="",
            file_path=block.file_path,
            mode=block.mode,
            changes_made=[],
            error_type=None,
            new_content=None
        )

        # Resolve cross-language mode correction BEFORE dispatch (idempotent).
        (_effective_mode, _was_corrected, _original_mode) = _resolve_mode_for_language(block)

        # Complete missing required target metadata on wrong-language-correction only.
        block = _block_with_correction_metadata(block)

        if _was_corrected:
            logger.warning(
                f"Mode/language correction: file={block.file_path}, "
                f"requested={_original_mode}, "
                f"family={_detect_mode_language_family(block.file_path)}, "
                f"applied={_effective_mode}"
            )

        # === HANDLE DIFF MODES FOR NON-PYTHON LANGUAGES ===
        if _effective_mode in self.DIFF_MODES:
            # Route to multi-language diff handler

            try:
                # Determine language from block or file extension
                # CRITICAL FIX: Для .tsx и .jsx всегда принудительно используем нужный парсер,
                # игнорируя block.language (ИИ часто шлет LANGUAGE: typescript).
                _ext = Path(block.file_path).suffix.lower()
                if _ext == '.tsx':
                    language = 'tsx'
                elif _ext == '.jsx':
                    language = 'jsx'
                else:
                    language = block.language
                if not language:

                    # Infer from file extension
                    ext = Path(block.file_path).suffix.lower()
                    ext_to_lang = {
                        '.js': 'javascript',
                        '.jsx': 'jsx',
                        '.cjs': 'javascript',
                        '.mjs': 'javascript',
                        '.ts': 'typescript',
                        '.tsx': 'tsx',
                        '.cts': 'typescript',
                        '.mts': 'typescript',
                        '.go': 'go',
                        '.java': 'java',
                    }                    
                    
                    language = ext_to_lang.get(ext)

                if not language:
                    result.message = f"Cannot determine language for DIFF mode. File: {block.file_path}"
                    result.error_type = classify_staging_error(result.message, _effective_mode)
                    return result

                # Create MultiLangDiffInstruction
                diff_instruction = MultiLangDiffInstruction(
                    file_path=block.file_path,
                    language=language,
                    code=block.code,
                    target_class=block.target_class,
                    target_method=block.target_method,
                    target_function=block.target_function,
                    insert_after=block.insert_after,
                    insert_before=block.insert_before,
                    insert_after_target=block.insert_after_target,
                    insert_before_target=block.insert_before_target,
                    replace_pattern=block.replace_pattern,
                    replace_pattern_line=block.replace_pattern_line,
                    replace_pattern_line_end=block.replace_pattern_line_end,
                    mode=_effective_mode,
                )

                # Apply multi-language diff
                modify_result = self.apply_multilang_diff(existing_content, diff_instruction)

                # Map ModifyResult to ApplyResult
                result.success = modify_result.success
                result.message = modify_result.message
                result.changes_made = modify_result.changes_made
                result.new_content = modify_result.new_content
                result.broken_content = modify_result.broken_content  # propagate for non-Python AI fixer

                if not result.success:
                    result.error_type = classify_staging_error(result.message, _effective_mode)
                else:
                    if _was_corrected:
                        try:
                            result.changes_made.append(
                                f"Mode/language correction: {_original_mode} → {_effective_mode}"
                            )
                        except Exception:
                            pass

                return result

            except Exception as e:
                result.message = f"Failed to apply DIFF block: {str(e)}"
                result.error_type = classify_staging_error(result.message, _effective_mode)
                return result

        # === HANDLE STANDARD PYTHON MODES ===
        _mode_key = normalize_python_mode_name(_effective_mode)
        # Validate mode
        if _mode_key not in self.MODE_MAPPING:
            result.message = f"Unknown mode: {block.mode}. Valid modes: {', '.join(self.AI_FACING_MODES)}"
            result.error_type = classify_staging_error(result.message, _effective_mode)
            return result

        try:
            # Map ParsedCodeBlock to ModifyInstruction (grouped-target normalization)
            _norm_method, _norm_class = self._normalized_grouped_targets(block)
            instruction = ModifyInstruction(
                mode=self.MODE_MAPPING[_mode_key],
                code=block.code,
                target_class=_norm_class,
                target_method=_norm_method,
                target_function=block.target_function,
                target_attribute=block.target_attribute,
                insert_after=block.insert_after,
                insert_before=block.insert_before,
                replace_pattern=block.replace_pattern,
                replace_pattern_line=block.replace_pattern_line,
                replace_pattern_line_end=block.replace_pattern_line_end,
                preserve_imports=True,  # Always preserve imports
                auto_format=True        # Always auto-format
            )

            #  Отладочный лог
            logger.info(f"DEBUG REPLACE_PATTERN_LINE: Mode={block.mode}, Hint={block.replace_pattern_line}, Pattern={block.replace_pattern}")

            # Delegate to unified apply logic (includes Tree-sitter & auto-correct)
            modify_result = self.apply(existing_content, instruction)

            # Map ModifyResult to ApplyResult
            result.success = modify_result.success
            result.message = modify_result.message
            result.changes_made = modify_result.changes_made
            result.new_content = modify_result.new_content

            if not result.success:
                # Prefer the engine-provided StagingErrorType (e.g.
                # SYNTAX_VALIDATION_FAILED from the fixed engines) so canonical
                # mode semantics survive in feedback and UNKNOWN is avoided.
                _preset_err = getattr(modify_result, "error_type", None)
                if _preset_err is not None:
                    result.error_type = _preset_err
                else:
                    result.error_type = classify_staging_error(result.message, _effective_mode)
            else:
                if _was_corrected:
                    try:
                        result.changes_made.append(
                            f"Mode/language correction: {_original_mode} → {_effective_mode}"
                        )
                    except Exception:
                        pass

        except Exception as e:
            result.message = f"Failed to apply block: {str(e)}"
            result.error_type = classify_staging_error(result.message, _effective_mode)

        return result

    def _normalized_grouped_targets(self, block: ParsedCodeBlock) -> Tuple[Optional[str], Optional[str]]:
        """Return ``(target_method, target_class)`` normalized for grouped modes.

        For ``PY PATCH IN METHOD/FUNCTION`` and ``PY REPLACE IN METHOD/FUNCTION``
        (and their hidden no-PY aliases), ``target_method`` falls back to
        ``target_function`` so the existing ``_patch_method`` /
        ``_replace_in_method`` handlers can locate the function. All other modes
        return the block fields unchanged. Never raises; trims whitespace;
        comparison is case-insensitive on ``block.mode``.
        """
        try:
            _mode_u = (block.mode or "").strip().upper()

            _mode_u = normalize_python_mode_name(_mode_u)
            _grouped = {
                "PY PATCH IN METHOD/FUNCTION",
                "PY REPLACE IN METHOD/FUNCTION",
                "PATCH IN METHOD/FUNCTION",
                "REPLACE IN METHOD/FUNCTION",
            }
            _method = block.target_method
            _class = block.target_class
            if _mode_u in _grouped:
                _candidate = block.target_method or block.target_function
                _method = _candidate.strip() if isinstance(_candidate, str) else _candidate
                _class = block.target_class.strip() if isinstance(block.target_class, str) else block.target_class
            return (_method, _class)
        except Exception:
            return (block.target_method, block.target_class)

    def _python_scope_target_requested(self, instruction: ModifyInstruction) -> bool:
        """Return True when the instruction names at least one Python target field.

        Read-only, internal scope-boundary indicator. Returns ``True`` when any
        of ``target_class``, ``target_method``, ``target_function`` or
        ``target_attribute`` is a non-empty stripped string, and ``False``
        otherwise. Never raises and does not mutate ``instruction``. This is
        not an external data contract and not a handler dispatcher — it only
        tells callers whether a target was requested so they can enforce
        strict, target-scoped search bounds.
        """
        def _is_named(value: Any) -> bool:
            """True when ``value`` is a non-empty stripped string."""
            try:
                return (
                    isinstance(value, str)
                    and bool(value.strip())
                )
            except Exception:
                return False

        try:
            return bool(
                _is_named(getattr(instruction, "target_class", None))
                or _is_named(getattr(instruction, "target_method", None))
                or _is_named(getattr(instruction, "target_function", None))
                or _is_named(getattr(instruction, "target_attribute", None))
            )
        except Exception:
            return False

    def _resolve_python_search_scope(
        self,
        existing_content: str,
        instruction: ModifyInstruction,
    ) -> Tuple[int, int]:
        """Resolve strict 0-indexed, exclusive search bounds for Python handlers.

        Strict, non-mutating resolver:
        - With NO target field (``target_class``/``target_method``/
          ``target_function``/``target_attribute``), returns the whole-file
          scope ``(0, len(lines))``.
        - With ANY target field present, only the span of that named target
          is allowed. Unresolved, failed, ambiguous, parser-absent or
          parsing-exception cases return the safe empty interval ``(0, 0)``
          so callers produce a staging refusal — the resolver never silently
          widens an unresolved target to whole-file scope.
        - Target fields determine SEARCH BOUNDS only; they never select a
          different insertion/replacement handler.

        Tree-sitter precedence (0-indexed start via ``start_line - 1``,
        exclusive end via ``end_line``):
        - ``target_class`` + (``target_method`` or ``target_function``) →
          that method strictly inside the class.
        - ``target_class`` alone, or ``target_class`` + ``target_attribute``
          → the class span.
        - ``target_function`` without an enclosing class → ``get_function``.
        - ``target_method`` without an enclosing class → module-level
          function name via ``get_function``.
        - ``target_attribute`` alone → the unique module-level or
          class-level ``ast.Assign`` / ``ast.AnnAssign`` span whose target
          name matches; zero or multiple matches return ``(0, 0)``.

        Parser absence with no target request still returns whole-file scope.
        Never mutates content; never propagates exceptions.
        """
        try:
            if existing_content is None:
                existing_content = ""
            lines = existing_content.splitlines()
            _total = len(lines)
        except Exception:
            _total = 0

        def _named(value: Any) -> bool:
            """True when ``value`` is a non-empty stripped string."""
            try:
                return isinstance(value, str) and bool(value.strip())
            except Exception:
                return False

        _has_class = _named(getattr(instruction, "target_class", None))
        _has_method = _named(getattr(instruction, "target_method", None))
        _has_function = _named(getattr(instruction, "target_function", None))
        _has_attr = _named(getattr(instruction, "target_attribute", None))

        _target_requested = _has_class or _has_method or _has_function or _has_attr

        if not _target_requested:
            return (0, _total)

        try:
            parser = _get_tree_sitter_parser()
        except Exception:
            parser = None

        if parser is None:
            return (0, 0)

        target_class = instruction.target_class if _has_class else None
        target_method = instruction.target_method if _has_method else None
        target_function = instruction.target_function if _has_function else None
        target_attribute = instruction.target_attribute if _has_attr else None

        if _has_class:
            target_class = target_class.strip()
        if _has_method:
            target_method = target_method.strip()
        if _has_function:
            target_function = target_function.strip()
        if _has_attr:
            target_attribute = target_attribute.strip()

        try:
            parse_result = parser.parse(existing_content)
        except Exception:
            return (0, 0)

        def _span_of(info: Any) -> Optional[Tuple[int, int]]:
            """Convert a tree-sitter info span into a clamped exclusive interval."""
            try:
                start = int(info.span.start_line) - 1
                end = int(info.span.end_line)
            except Exception:
                return None
            start = max(0, start)
            end = min(_total, end)
            if end <= start:
                return None
            return (start, end)

        try:
            # target_class + target_method / target_function → method inside class.
            if _has_class and (_has_method or _has_function):
                _method_name = target_method if _has_method else target_function
                try:
                    info = parse_result.get_method(target_class, _method_name)
                except Exception:
                    info = None
                if info is not None:
                    span = _span_of(info)
                    if span is not None:
                        return span
                return (0, 0)

            # target_class alone, or target_class + target_attribute → class span.
            if _has_class:
                try:
                    info = parse_result.get_class(target_class)
                except Exception:
                    info = None
                if info is not None:
                    span = _span_of(info)
                    if span is not None:
                        return span
                return (0, 0)

            # target_function without class → module-level function.
            if _has_function:
                try:
                    info = parse_result.get_function(target_function)
                except Exception:
                    info = None
                if info is not None:
                    span = _span_of(info)
                    if span is not None:
                        return span
                return (0, 0)

            # target_method without class → module-level function name.
            if _has_method:
                try:
                    info = parse_result.get_function(target_method)
                except Exception:
                    info = None
                if info is not None:
                    span = _span_of(info)
                    if span is not None:
                        return span
                return (0, 0)

            # target_attribute alone → unique ast.Assign / ast.AnnAssign span.
            if _has_attr:
                _attr_spans: List[Tuple[int, int]] = []
                try:
                    _tree = ast.parse(existing_content)
                    for _node in ast.walk(_tree):
                        if isinstance(_node, ast.Assign):
                            _matches = False
                            for _t in _node.targets:
                                if isinstance(_t, ast.Name) and _t.id == target_attribute:
                                    _matches = True
                                    break
                            if _matches:
                                _s = int(getattr(_node, "lineno", 1)) - 1
                                _e = int(
                                    getattr(
                                        _node,
                                        "end_lineno",
                                        getattr(_node, "lineno", 1),
                                    )
                                )
                                _attr_spans.append((_s, _e))
                        elif isinstance(_node, ast.AnnAssign):
                            if (
                                isinstance(_node.target, ast.Name)
                                and _node.target.id == target_attribute
                            ):
                                _s = int(getattr(_node, "lineno", 1)) - 1
                                _e = int(
                                    getattr(
                                        _node,
                                        "end_lineno",
                                        getattr(_node, "lineno", 1),
                                    )
                                )
                                _attr_spans.append((_s, _e))
                except Exception:
                    return (0, 0)

                if len(_attr_spans) == 1:
                    _s, _e = _attr_spans[0]
                    _s = max(0, _s)
                    _e = min(_total, _e)
                    if _e > _s:
                        return (_s, _e)
                return (0, 0)

            return (0, 0)
        except Exception:
            return (0, 0)

    def _assess_line_hint(
        self,
        lines: List[str],
        pattern: str,
        line_number: Optional[int],
        line_end: Optional[int] = None,
        scope_start: Optional[int] = None,
        scope_end: Optional[int] = None,
    ) -> Tuple[bool, str]:
        """Read-only line-hint verdict helper.

        Wraps ``_try_pattern_at_line`` with the resolved scope and returns
        ``(matched, reason)``. Does not modify the file, does not replace or
        insert, does not bypass validation. On a missed hint it emits ONE
        unified diagnostic log whose message contains exactly
        ``line hint ignored, scoped fallback used``.
        """
        if line_number is None:
            return (False, "no hint")
        try:
            _res = self._try_pattern_at_line(
                lines, pattern, line_number, line_end,
                scope_start=scope_start, scope_end=scope_end,
            )
            if _res is not None:
                return (True, f"hint matched at lines {_res[0] + 1}-{_res[1]}")
            logger.warning(
                "line hint ignored, scoped fallback used "
                f"(hint={line_number})"
            )
            return (False, "line hint ignored, scoped fallback used")
        except Exception as e:
            logger.warning(
                "line hint ignored, scoped fallback used "
                f"(hint={line_number}, error={e})"
            )
            return (False, "line hint ignored, scoped fallback used")
    
    
    
    def apply_code_block_to_vfs(
            self,
            vfs: 'VirtualFileSystem',
            block: ParsedCodeBlock,
        ) -> ModifyResult:
            """
            Применяет CODE_BLOCK и стейджит результат в VFS.

            IMPROVED: Validates syntax before staging to prevent cascading failures.
            If applied change breaks file syntax (classes/methods become unparseable),
            attempts to fix with autopep8 first. If fix fails, calls AI syntax fixer
            (up to 2 attempts). If all fixes fail, the change is rejected.
            Skips Tree-sitter validation for plain-text files.

            Args:
                vfs: VirtualFileSystem instance
                block: Распарсенный CODE_BLOCK
        
            Returns:
                ModifyResult
            """
            from app.services.virtual_fs import ChangeType
            existing_content = vfs.read_file(block.file_path) or ""

            # Resolve cross-language mode correction (idempotent).
            (_effective_mode, _was_corrected, _original_mode) = _resolve_mode_for_language(block)

            # Complete missing required target metadata on wrong-language-correction only.
            block = _block_with_correction_metadata(block)

            if _effective_mode in self.DIFF_MODES:
                if _was_corrected:
                    logger.warning(
                        f"Mode/language correction: file={block.file_path}, "
                        f"requested={_original_mode}, "
                        f"family={_detect_mode_language_family(block.file_path)}, "
                        f"applied={_effective_mode}"
                    )
                # CRITICAL FIX: Для .tsx и .jsx всегда принудительно используем нужный парсер.
                _ext = Path(block.file_path).suffix.lower()
                if _ext == '.tsx':
                    language = 'tsx'
                elif _ext == '.jsx':
                    language = 'jsx'
                else:
                    language = block.language
                if not language:                    
                    
                    ext = Path(block.file_path).suffix.lower()
                    ext_to_lang = {
                        '.js': 'javascript',
                        '.jsx': 'jsx',
                        '.cjs': 'javascript',
                        '.mjs': 'javascript',
                        '.ts': 'typescript',
                        '.tsx': 'tsx',
                        '.cts': 'typescript',
                        '.mts': 'typescript',
                        '.go': 'go',
                        '.java': 'java',
                    }                    
                    
                    language = ext_to_lang.get(ext)
        
                if not language:
                    return ModifyResult(
                        success=False,
                        new_content=existing_content,
                        message=f"Cannot determine language for DIFF mode. File: {block.file_path}",
                    )
        
                diff_instruction = MultiLangDiffInstruction(
                    file_path=block.file_path,
                    language=language,
                    code=block.code,
                    target_class=block.target_class,
                    target_method=block.target_method,
                    target_function=block.target_function,
                    insert_after=block.insert_after,
                        insert_before=block.insert_before,
                        insert_after_target=block.insert_after_target,
                        insert_before_target=block.insert_before_target,
                        replace_pattern=block.replace_pattern,
                        replace_pattern_line=block.replace_pattern_line,  # ⭐ НОВОЕ
                            replace_pattern_line_end=block.replace_pattern_line_end,
                            mode=_effective_mode,
                        )
                
                result = self.apply_multilang_diff(existing_content, diff_instruction)        
        
                if result.success:
                    if _was_corrected:
                        try:
                            _correction_entry = f"Mode/language correction: {_original_mode} → {_effective_mode}"
                            if _correction_entry not in (result.changes_made or []):
                                result.changes_made.append(_correction_entry)
                        except Exception:
                            pass
                    change_type = ChangeType.CREATE if not existing_content else ChangeType.MODIFY
                    vfs.stage_change(block.file_path, result.new_content, change_type)
                    logger.info(f"Staged DIFF modification to {block.file_path}")
                elif "Syntax validation failed" in result.message:
                    # AI syntax fix for non-Python languages in DIFF modes
                    logger.info(f"Syntax validation failed for DIFF mode in {block.file_path}, attempting AI repair...")
                    fixed_result = self._try_ai_syntax_fix_for_block(
                        block=block,
                        existing_content=existing_content,
                        language=language,
                        original_block_code=block.code,
                        error_details=result.message.split("Errors: ")[-1],
                        max_attempts=2,
                        is_python=False,
                    )
                    if fixed_result is not None:
                        change_type = ChangeType.CREATE if not existing_content else ChangeType.MODIFY
                        vfs.stage_change(block.file_path, fixed_result.new_content, change_type)
                        logger.info(f"Staged AI-fixed DIFF modification to {block.file_path}")
                        return fixed_result
        
                return result

            result = self.apply_code_block(existing_content, block)

            file_ext = Path(block.file_path).suffix.lower()
            if self.is_plain_text_file(block.file_path):
                if result.success:
                    change_type = ChangeType.CREATE if not existing_content else ChangeType.MODIFY
                    vfs.stage_change(block.file_path, result.new_content, change_type)
                    logger.info(f"Staged plain-text modification to {block.file_path}")
                return result

            non_python_extensions = {'.java', '.js', '.jsx', '.cjs', '.mjs', '.ts', '.tsx', '.cts', '.mts', '.go'}
            is_non_python_file = file_ext in non_python_extensions

            # Determine language for AI fixer
            language_map = {
                '.java': 'java', '.js': 'javascript', '.jsx': 'jsx',
                '.cjs': 'javascript', '.mjs': 'javascript',
                '.ts': 'typescript', '.tsx': 'tsx',
                '.cts': 'typescript', '.mts': 'typescript',
                '.go': 'go',
            }            
            file_language = block.language or language_map.get(file_ext, 'python')

            # Capture the original block code ONCE — used as original_code in all AI fix attempts
            original_block_code = block.code

            if result.success and result.new_content:
                if is_non_python_file:
                    language = language_map.get(file_ext)
                    if language:
                        is_valid, errors = self._validate_multilang_syntax(result.new_content, language)
                        if not is_valid:
                            from app.agents.feedback_handler import StagingErrorType
                            logger.warning(f"Syntax validation failed for {block.file_path}: {errors}")

                            # === AI SYNTAX FIXER for non-Python languages ===
                            fixed_result = self._try_ai_syntax_fix_for_block(
                                block=block,
                                existing_content=existing_content,
                                language=file_language,
                                original_block_code=original_block_code,
                                error_details='; '.join(errors[:3]),
                                max_attempts=2,
                                is_python=False,
                            )
                            if fixed_result is not None:
                                logger.info(f"AI syntax fix succeeded for {block.file_path}")
                                change_type = ChangeType.CREATE if not existing_content else ChangeType.MODIFY
                                vfs.stage_change(block.file_path, fixed_result.new_content, change_type)
                                logger.info(f"Staged AI-fixed modification to {block.file_path}")
                                return fixed_result

                            # All fixes failed — reject
                            result.success = False
                            result.error_type = StagingErrorType.SYNTAX_VALIDATION_FAILED
                            result.message = (
                                f"Syntax validation failed: applied change breaks file structure. "
                                f"AI syntax fixer also failed after 2 attempts. "
                                f"This would cause cascading failures for subsequent blocks. "
                                f"Errors: {'; '.join(errors[:2])}"
                            )
                            result.new_content = existing_content
                            return result
                else:
                    ts_parser = _get_tree_sitter_parser()
                    if ts_parser:
                        try:
                            parse_result = ts_parser.parse(result.new_content)
                            if parse_result.has_errors:
                                critical_error = False
                                error_details = []
                                for error in parse_result.errors[:3]:
                                    error_str = str(error).lower()
                                    if any(keyword in error_str for keyword in ['class', 'def', 'indent', 'expected']):
                                        critical_error = True
                                        error_details.append(str(error))
                                if block.target_class:
                                    class_info = parse_result.get_class(block.target_class)
                                    if class_info is None:
                                        critical_error = True
                                        error_details.append(f"Class '{block.target_class}' no longer parseable after modification")
                                if critical_error:
                                    logger.info(f"Syntax error detected in {block.file_path}, attempting autopep8 repair...")
                                    repaired_content = None
                                    try:
                                        from app.services.syntax_checker import SyntaxChecker
                                        checker = SyntaxChecker(use_black=False, use_autopep8=False,
                                                               project_python_path=self.project_python_path)
                                        fix_result = checker.check_python(result.new_content, auto_fix=True)
                                        if fix_result.was_auto_fixed and fix_result.fixed_content:
                                            fixed_parse = ts_parser.parse(fix_result.fixed_content)
                                            still_critical = False
                                            if fixed_parse.has_errors:
                                                for error in fixed_parse.errors[:3]:
                                                    error_str = str(error).lower()
                                                    if any(kw in error_str for kw in ['class', 'def', 'indent', 'expected']):
                                                        still_critical = True
                                                        break
                                            if block.target_class and not still_critical:
                                                fixed_class_info = fixed_parse.get_class(block.target_class)
                                                if fixed_class_info is None:
                                                    still_critical = True
                                            if not still_critical:
                                                logger.info(f"Autopep8 repair succeeded for {block.file_path}")
                                                repaired_content = fix_result.fixed_content
                                                result.new_content = repaired_content
                                                result.changes_made.append("Auto-repaired syntax with autopep8")
                                            else:
                                                logger.warning(f"Autopep8 repair did not resolve critical errors in {block.file_path}")
                                    except ImportError:
                                        logger.debug("SyntaxChecker not available for repair attempt")
                                    except Exception as e:
                                        logger.warning(f"Autopep8 repair failed: {e}")

                                    if repaired_content is None:
                                        # === AI SYNTAX FIXER for Python ===
                                        # autopep8 on full file failed; now try AI fixer on the block code itself
                                        from app.agents.feedback_handler import StagingErrorType
                                        logger.info(f"Autopep8 repair failed for {block.file_path}, trying AI syntax fixer...")

                                        fixed_result = self._try_ai_syntax_fix_for_block(
                                            block=block,
                                            existing_content=existing_content,
                                            language=file_language,
                                            original_block_code=original_block_code,
                                            error_details='; '.join(error_details[:3]),
                                            max_attempts=2,
                                            is_python=True,
                                        )
                                        if fixed_result is not None:
                                            logger.info(f"AI syntax fix succeeded for {block.file_path}")
                                            change_type = ChangeType.CREATE if not existing_content else ChangeType.MODIFY
                                            vfs.stage_change(block.file_path, fixed_result.new_content, change_type)
                                            logger.info(f"Staged AI-fixed modification to {block.file_path}")
                                            return fixed_result

                                        # All fixes failed — reject
                                        logger.warning(f"All syntax repair attempts failed for {block.file_path}: {error_details}")
                                        result.success = False
                                        result.error_type = StagingErrorType.SYNTAX_VALIDATION_FAILED
                                        result.message = (
                                            f"Syntax validation failed: applied change breaks file structure. "
                                            f"Autopep8 and AI syntax fixer both failed after all attempts. "
                                            f"This would cause cascading failures for subsequent blocks. "
                                            f"Errors: {'; '.join(error_details[:2])}"
                                        )
                                        result.new_content = existing_content
                                        return result
                        except Exception as e:
                            logger.debug(f"Syntax validation skipped due to parser error: {e}")

            if result.success:
                change_type = ChangeType.CREATE if not existing_content else ChangeType.MODIFY
                vfs.stage_change(block.file_path, result.new_content, change_type)
                logger.info(f"Staged CODE_BLOCK modification to {block.file_path}")
            return result
    
    
    def _try_ai_syntax_fix_for_block(
        self,
        block: ParsedCodeBlock,
        existing_content: str,
        language: str,
        original_block_code: str,
        error_details: str,
        max_attempts: int = 2,
        is_python: bool = True,
    ) -> Optional[ModifyResult]:
        """
        Attempts to fix syntax errors in a code block using AI syntax fixer agent.

        This is called after structural repair (autopep8 for Python) fails.
        Tries up to max_attempts to fix the code block, then returns the fixed result
        or None if all attempts fail.

        IMPORTANT: original_block_code must always be the ORIGINAL block code,
        never the result of a previous attempt — prevents cascading AI errors.

        Args:
            block: ParsedCodeBlock that was applied
            existing_content: Original file content before modification
            language: Programming language (python, javascript, etc.)
            original_block_code: The original code from the block (before any fixes)
            error_details: Description of syntax errors
            max_attempts: Maximum number of AI fix attempts (default 2)
            is_python: Whether this is a Python file (affects validation strategy)

        Returns:
            ModifyResult with fixed content if successful, None if all attempts failed
        """
        try:
            # === STEP 1: Compute insertion_line by searching for anchor patterns ===

            # Reflect any pending wrong-language correction into a completed block.
            block = _block_with_correction_metadata(block)
            insertion_line = None
            content_lines = existing_content.splitlines()
            
            # Search for insert_after anchor
            if block.insert_after is not None:
                for i, line in enumerate(content_lines):
                    if block.insert_after in line:
                        insertion_line = i + 1
                        break
            
            # Search for insert_before anchor
            elif block.insert_before is not None:
                for i, line in enumerate(content_lines):
                    if block.insert_before in line:
                        insertion_line = i
                        break
            
            # Search for replace_pattern anchor
            elif block.replace_pattern is not None:
                for i, line in enumerate(content_lines):
                    if block.replace_pattern in line:
                        insertion_line = i
                        break
            
            # === STEP 2: Call extract_surrounding_context with mode and insertion_line ===
            context_result = extract_surrounding_context(
                file_content=existing_content,
                target_class=block.target_class,
                target_method=block.target_method,
                target_function=block.target_function,
                language=language,
                mode=block.mode,
                insertion_line=insertion_line,
            )
            
            # === STEP 3: Unpack the returned dict ===
            surrounding_context = context_result.get("surrounding_context", "")
            target_indent_value = context_result.get("target_indent", None)
            
            # Attempt AI syntax fix up to max_attempts times.
            # CRITICAL: always pass original_block_code as the code to fix,
            # never the result of a previous attempt — prevents cascading errors.
            for attempt in range(1, max_attempts + 1):
                logger.info(f"AI syntax fix attempt {attempt}/{max_attempts} for {block.file_path}")

                # === STEP 4: Define mode classification sets ===
                INSIDE_MODES = {
                    "PATCH_METHOD", "INSERT_INTO_METHOD", "ADD_LINES", "REPLACE_IN_METHOD",
                    "MODIFY_METHOD_LINE", "INSERT_IN_FUNCTION", "PATCH_FUNCTION",
                    "REPLACE_IN_FUNCTION", "DIFF_INSERT",
                    "PY PATCH IN METHOD/FUNCTION", "PY REPLACE IN METHOD/FUNCTION",
                }
                REPLACE_MODES = {
                    "REPLACE_METHOD", "MODIFY_METHOD", "REPLACE_FUNCTION", "MODIFY_FUNCTION",
                    "DIFF_REPLACE", "DIFF_REPLACE_TARGET",
                    "REPLACE_CLASS",
                    "PY REPLACE CLASS/FUNCTION", "PY_REPLACE_EXISTING",
                }
                INSERT_NEW_MODES = {
                    "INSERT_CLASS", "ADD_METHOD", "ADD_NEW_FUNCTION", "CREATE_FUNCTION",
                    "INSERT_FILE", "ADD_FUNCTION", "APPEND_FILE", "APPEND",
                    "PY_INSERT_NEW",
                }
                
                # === STEP 5: Compute is_method_or_function_insert using mode classification ===
                is_method_or_function_insert = (
                    block.mode.upper() in REPLACE_MODES or
                    block.mode.upper() in INSERT_NEW_MODES
                )

                # Build context_info dict as expected by attempt_ai_syntax_fix
                context_info: Dict[str, Any] = {
                    "mode": block.mode,
                    "target_name": (
                        block.target_method
                        or block.target_function
                        or block.target_class
                        or "unknown"
                    ),
                    "error_details": error_details,
                    "surrounding_context": surrounding_context,
                    "target_indent": target_indent_value,
                    "original_code": original_block_code,
                    "attempt_number": attempt,
                    "is_method_or_function_insert": is_method_or_function_insert,
                }

                # attempt_ai_syntax_fix returns Tuple[Optional[str], bool]
                fixed_code, success = attempt_ai_syntax_fix(
                    original_block_code,
                    language,
                    context_info,
                )

                if not success or not fixed_code:
                    logger.debug(f"AI syntax fixer returned empty/failed on attempt {attempt}")
                    continue

                # === DIFF contour: repair DIFF-effective blocks via the frozen non-Python path ===
                try:
                    _diff_effective_mode, _diff_was_corrected, _diff_original_mode = _resolve_mode_for_language(block)
                except Exception:
                    _diff_effective_mode = ""
                if _diff_effective_mode in _DIFF_MODE_NAMES:
                    try:
                        _diff_lang = language
                        _diff_ext = Path(block.file_path).suffix.lower()
                        if _diff_ext == '.tsx':
                            _diff_lang = 'tsx'
                        elif _diff_ext == '.jsx':
                            _diff_lang = 'jsx'
                        elif not _diff_lang:
                            _diff_ext_map = {
                                '.js': 'javascript',
                                '.jsx': 'jsx',
                                '.cjs': 'javascript',
                                '.mjs': 'javascript',
                                '.ts': 'typescript',
                                '.tsx': 'tsx',
                                '.cts': 'typescript',
                                '.mts': 'typescript',
                                '.go': 'go',
                                '.java': 'java',
                            }
                            
                            _diff_lang = _diff_ext_map.get(_diff_ext)

                        if _diff_lang:
                            _diff_instruction = MultiLangDiffInstruction(
                                file_path=block.file_path,
                                language=_diff_lang,
                                code=fixed_code,
                                target_class=block.target_class,
                                target_method=block.target_method,
                                target_function=block.target_function,
                                insert_after=block.insert_after,
                                insert_before=block.insert_before,
                                insert_after_target=block.insert_after_target,
                                insert_before_target=block.insert_before_target,
                                replace_pattern=block.replace_pattern,
                                replace_pattern_line=block.replace_pattern_line,
                                replace_pattern_line_end=block.replace_pattern_line_end,
                                mode=_diff_effective_mode,
                            )
                            _diff_result = self.apply_multilang_diff(existing_content, _diff_instruction)
                            if (
                                _diff_result is not None
                                and _diff_result.success
                                and _diff_result.new_content
                            ):
                                _diff_valid, _ = self._validate_multilang_syntax(
                                    _diff_result.new_content, _diff_lang
                                )
                                if _diff_valid:
                                    logger.info(
                                        f"AI syntax fix (DIFF contour) validated successfully on attempt {attempt}"
                                    )
                                    _diff_result.changes_made.append(
                                        f"Fixed syntax with AI fixer (attempt {attempt})"
                                    )
                                    return _diff_result
                    except Exception as _diff_err:
                        logger.debug(
                            f"DIFF repair contour failed for {block.file_path}: {_diff_err}"
                        )
                    # Never fall back to a Python ModifyInstruction for a DIFF block.
                    continue
                # Build a ModifyInstruction with the fixed code
                _fixed_norm_method, _fixed_norm_class = self._normalized_grouped_targets(block)
                _fixed_mode_key = (block.mode or "").strip().upper()

                _fixed_mode_key = normalize_python_mode_name(_fixed_mode_key)
                fixed_instruction = ModifyInstruction(
                    mode=self.MODE_MAPPING.get(_fixed_mode_key, ModifyMode.REPLACE_FILE),
                    code=fixed_code,
                    target_class=_fixed_norm_class,
                    target_method=_fixed_norm_method,
                    target_function=block.target_function,
                    target_attribute=block.target_attribute,
                    insert_after=block.insert_after,
                    insert_before=block.insert_before,
                    replace_pattern=block.replace_pattern,
                    replace_pattern_line=block.replace_pattern_line,
                    replace_pattern_line_end=block.replace_pattern_line_end,
                    preserve_imports=True,
                    auto_format=True,
                )

                # Apply the fixed instruction using apply_with_fallback
                fixed_result = self.apply(existing_content, fixed_instruction)

                if fixed_result.success and fixed_result.new_content:
                    # Validate the fixed content with appropriate parser
                    if is_python:
                        ts_parser = _get_tree_sitter_parser()
                        if ts_parser:
                            try:
                                parse_result = ts_parser.parse(fixed_result.new_content)
                                if not parse_result.has_errors:
                                    logger.info(
                                        f"AI syntax fix validated successfully on attempt {attempt}"
                                    )
                                    fixed_result.changes_made.append(
                                        f"Fixed syntax with AI fixer (attempt {attempt})"
                                    )
                                    return fixed_result
                                else:
                                    logger.debug(
                                        f"AI syntax fix still has errors on attempt {attempt}"
                                    )
                            except Exception as e:
                                logger.debug(f"Validation of AI fix failed: {e}")
                        else:
                            # No tree-sitter parser available — accept result as-is
                            logger.info(
                                f"AI syntax fix applied (no tree-sitter validation) on attempt {attempt}"
                            )
                            fixed_result.changes_made.append(
                                f"Fixed syntax with AI fixer (attempt {attempt})"
                            )
                            return fixed_result
                    else:
                        # For non-Python: validate with language-specific validator
                        is_valid, errors = self._validate_multilang_syntax(
                            fixed_result.new_content, language
                        )
                        if is_valid:
                            logger.info(
                                f"AI syntax fix validated successfully on attempt {attempt}"
                            )
                            fixed_result.changes_made.append(
                                f"Fixed syntax with AI fixer (attempt {attempt})"
                            )
                            return fixed_result
                        else:
                            logger.debug(
                                f"AI syntax fix still has errors on attempt {attempt}: {errors}"
                            )
                else:
                    logger.debug(
                        f"AI fix apply failed on attempt {attempt}: {fixed_result.message}"
                    )

            # All attempts exhausted
            logger.warning(
                f"AI syntax fixer exhausted {max_attempts} attempts for {block.file_path}"
            )
            return None

        except ImportError as e:
            logger.debug(f"AI syntax fixer not available: {e}")
            return None
        except Exception as e:
            logger.warning(f"AI syntax fix failed with exception: {e}", exc_info=True)
            return None
    
    
    
    def apply_multilang_diff(self, existing_content: str, instruction: 'MultiLangDiffInstruction') -> ModifyResult:
        """
        Apply multi-language diffs for non-Python files (JS/TS, Go, Java).

        Supports:
        - DIFF_INSERT (insert_after / insert_before with target scope)
        - DIFF_INSERT_TARGET (relative to named entity)
        - DIFF_REPLACE_TARGET (replace named entity entirely)
        - DIFF_REPLACE (replace_pattern within target scope)

        Scope guards:
        - When target_info is found, `_try_pattern_at_line` and
          `_find_unique_anchor` receive (scope_start, scope_end) so hints
          outside the target are ignored.
        - In DIFF_REPLACE, an explicit `replace_pattern_line` that does not
          yield a valid in-scope match triggers an immediate failure —
          outside-scope full-file fallback is skipped to prevent silent
          edits of another function.
        """
        is_code_file = not self.is_plain_text_file(instruction.file_path)

        try:
            # === VALIDATION: Language support (Only for code files) ===
            supported_langs = ['javascript', 'typescript', 'go', 'java', 'tsx', 'jsx']
            if is_code_file and instruction.language not in supported_langs:
                return ModifyResult(
                    success=False,
                    new_content=existing_content,
                    message=f"Unsupported language for structural validation: {instruction.language}. Supported: {', '.join(supported_langs)}"
                )

            # === INITIALIZATION ===
            from app.services.tree_sitter_parser import MultiLanguageParser
            parser = MultiLanguageParser() if is_code_file else None
            source_bytes = existing_content.encode('utf-8')
            lines = existing_content.split('\n')

            # === MODE 1: DIFF_INSERT ===
            if instruction.insert_after or instruction.insert_before:
                target_info = None
                target_name = instruction.target_function or instruction.target_method

                if is_code_file and (instruction.target_function or instruction.target_class or instruction.target_method):
                    target_info = self._find_multilang_target(
                        parser,
                        source_bytes,
                        instruction.language,
                        instruction.target_class,
                        instruction.target_method,
                        instruction.target_function,
                        target_name=target_name
                    )

                    if not target_info and target_name:
                        target_info = self._find_multilang_target(
                            parser,
                            source_bytes,
                            instruction.language,
                            None,
                            None,
                            target_name
                        )
                        if target_info:
                            logger.info(f"DIFF_INSERT: Found function '{target_name}' as fallback target")

                    if target_info and 'error' in target_info:
                        return ModifyResult(
                            success=False,
                            new_content=existing_content,
                            message=f"DIFF_INSERT: AMBIGUOUS_TARGET_METHOD: Method '{target_name}' not found uniquely in context, multiple global matches exist."
                        )

                    if not target_info:
                        return ModifyResult(
                            success=False,
                            new_content=existing_content,
                            message=f"DIFF_INSERT: Target not found: class={instruction.target_class}, method={instruction.target_method}, function={instruction.target_function}"
                        )

                # Compute scope bounds when target is known
                if target_info:
                    _scope_start = target_info['start_line'] - 1
                    _scope_end = target_info['end_line']
                else:
                    _scope_start = 0
                    _scope_end = len(lines)

                insert_line = None

                if instruction.insert_after:
                    _hint_after = None
                    if instruction.replace_pattern_line is not None:
                        _hint_after = self._try_pattern_at_line(
                            lines, instruction.insert_after,
                            instruction.replace_pattern_line,
                            instruction.replace_pattern_line_end,
                            scope_start=_scope_start,
                            scope_end=_scope_end,
                        )
                        # === ADD: ±3 radius fallback for a missed line hint (search-only) ===
                        if _hint_after is None:
                            _hint_after = self._try_pattern_at_line_radius(
                                lines, instruction.insert_after,
                                instruction.replace_pattern_line,
                                instruction.replace_pattern_line_end,
                            )
                            if _hint_after is not None:
                                logger.info(
                                    f"DIFF_INSERT: line hint {instruction.replace_pattern_line} "
                                    f"missed; radius ±3 fallback matched insert_after anchor "
                                    f"at lines {_hint_after[0] + 1}-{_hint_after[1]}"
                                )
                    if _hint_after is not None:                       
                       
                        _hs_a, _he_a = _hint_after
                        result = {
                            'found': True,
                            'unique': True,
                            'line_number': _he_a - 1,
                            'match_end': _he_a,
                            'count': 1,
                        }
                        logger.info(
                            f"DIFF_INSERT: Line hint {instruction.replace_pattern_line} "
                            f"matched for insert_after at lines {_hs_a + 1}-{_he_a}"
                        )
                    else:
                        result = self._find_unique_anchor(
                            lines, instruction.insert_after, _scope_start, _scope_end
                        )
                    if not result['found']:
                        return ModifyResult(
                            success=False,
                            new_content=existing_content,
                            message=f"DIFF_INSERT: Insert anchor not found: '{instruction.insert_after}'"
                        )
                    if not result['unique']:
                        return ModifyResult(
                            success=False,
                            new_content=existing_content,
                            message=f"DIFF_INSERT: Insert anchor is ambiguous (found {result['count']} occurrences): '{instruction.insert_after}'"
                        )
                    insert_line = result['match_end']

                elif instruction.insert_before:
                    _hint_before = None
                    if instruction.replace_pattern_line is not None:
                        _hint_before = self._try_pattern_at_line(
                            lines, instruction.insert_before,
                            instruction.replace_pattern_line,
                            instruction.replace_pattern_line_end,
                            scope_start=_scope_start,
                            scope_end=_scope_end,
                        )
                        # === ADD: ±3 radius fallback for a missed line hint (search-only) ===
                        if _hint_before is None:
                            _hint_before = self._try_pattern_at_line_radius(
                                lines, instruction.insert_before,
                                instruction.replace_pattern_line,
                                instruction.replace_pattern_line_end,
                            )
                            if _hint_before is not None:
                                logger.info(
                                    f"DIFF_INSERT: line hint {instruction.replace_pattern_line} "
                                    f"missed; radius ±3 fallback matched insert_before anchor "
                                    f"at lines {_hint_before[0] + 1}-{_hint_before[1]}"
                                )
                    if _hint_before is not None:                        
                        
                        _hs_b, _he_b = _hint_before
                        result = {
                            'found': True,
                            'unique': True,
                            'line_number': _hs_b,
                            'match_end': _he_b,
                            'count': 1,
                        }
                        logger.info(
                            f"DIFF_INSERT: Line hint {instruction.replace_pattern_line} "
                            f"matched for insert_before at lines {_hs_b + 1}-{_he_b}"
                        )
                    else:
                        result = self._find_unique_anchor(
                            lines, instruction.insert_before, _scope_start, _scope_end
                        )
                    if not result['found']:
                        return ModifyResult(
                            success=False,
                            new_content=existing_content,
                            message=f"DIFF_INSERT: Insert anchor not found: '{instruction.insert_before}'"
                        )
                    if not result['unique']:
                        return ModifyResult(
                            success=False,
                            new_content=existing_content,
                            message=f"DIFF_INSERT: Insert anchor is ambiguous (found {result['count']} occurrences): '{instruction.insert_before}'"
                        )
                    insert_line = result['line_number']

                elif target_info:
                    insert_line = target_info['end_line']
                else:
                    return ModifyResult(
                        success=False,
                        new_content=existing_content,
                        message="DIFF_INSERT: No insertion point specified (no insert_after, insert_before, or target)"
                    )

                indented_lines = instruction.code.split('\n')
                modified_lines = lines[:insert_line] + indented_lines + lines[insert_line:]
                modified_content = '\n'.join(modified_lines)

                if is_code_file:
                    is_valid, errors = self._validate_multilang_syntax(modified_content, instruction.language)
                    if not is_valid:
                        return ModifyResult(
                            success=False,
                            new_content=existing_content,
                            message=f"DIFF_INSERT: Syntax validation failed - code block breaks tree-sitter parsing. Staging cancelled. Errors: {'; '.join(errors[:3])}"
                        )

                return ModifyResult(
                    success=True,
                    new_content=modified_content,
                    message=f"DIFF_INSERT: Inserted code for {instruction.language}",
                    changes_made=[f"Inserted code at line {insert_line + 1}"]
                )

            # === MODE 1.5: DIFF_INSERT_TARGET ===
            elif instruction.mode == "DIFF_INSERT_TARGET":
                target_name = instruction.insert_after_target or instruction.insert_before_target
                if not target_name:
                    return ModifyResult(
                        success=False,
                        new_content=existing_content,
                        message="DIFF_INSERT_TARGET: No target specified (INSERT_AFTER_TARGET or INSERT_BEFORE_TARGET required)"
                    )

                if is_code_file:
                    target_info = self._find_multilang_target(
                        parser,
                        source_bytes,
                        instruction.language,
                        instruction.target_class,
                        instruction.target_method,
                        instruction.target_function,
                        target_name=target_name
                    )
                else:
                    target_info = None

                if target_info and 'error' in target_info:
                    return ModifyResult(
                        success=False,
                        new_content=existing_content,
                        message=f"DIFF_INSERT_TARGET: AMBIGUOUS_TARGET_METHOD: '{target_name}' not found uniquely in context, multiple global matches exist."
                    )

                if not target_info:
                    return ModifyResult(
                        success=False,
                        new_content=existing_content,
                        message=f"DIFF_INSERT_TARGET: Target entity '{target_name}' not found in source file"
                    )

                if instruction.insert_after_target:
                    insert_line = target_info['end_line']
                else:
                    insert_line = target_info['start_line'] - 1

                new_lines = instruction.code.split('\n')
                if new_lines and new_lines[-1].strip() != "":
                    new_lines.append("")

                modified_lines = lines[:insert_line] + new_lines + lines[insert_line:]
                modified_content = '\n'.join(modified_lines)

                if is_code_file:
                    is_valid, errors = self._validate_multilang_syntax(modified_content, instruction.language)
                    if not is_valid:
                        return ModifyResult(
                            success=False,
                            new_content=existing_content,
                            broken_content=modified_content,
                            message=f"DIFF_INSERT_TARGET: Syntax validation failed - code block breaks tree-sitter parsing. Staging cancelled. Errors: {'; '.join(errors[:3])}"
                        )

                return ModifyResult(
                    success=True,
                    new_content=modified_content,
                    message=f"DIFF_INSERT_TARGET: Inserted code relative to '{target_name}' for {instruction.language}",
                    changes_made=[f"Inserted code at line {insert_line + 1}"]
                )

            # === MODE 2: DIFF_REPLACE_TARGET ===
            elif instruction.mode == "DIFF_REPLACE_TARGET":
                if not (instruction.target_function or instruction.target_class or instruction.target_method):
                    return ModifyResult(
                        success=False,
                        new_content=existing_content,
                        message="DIFF_REPLACE_TARGET: Target must be specified (TARGET_FUNCTION, TARGET_METHOD, or TARGET_CLASS)"
                    )

                if is_code_file:
                    target_name = instruction.target_function or instruction.target_method or instruction.target_class
                    target_info = self._find_multilang_target(
                        parser,
                        source_bytes,
                        instruction.language,
                        instruction.target_class,
                        instruction.target_method,
                        instruction.target_function,
                        target_name=target_name
                    )
                else:
                    target_info = None

                if target_info and 'error' in target_info:
                    target_name = instruction.target_function or instruction.target_method or instruction.target_class
                    return ModifyResult(
                        success=False,
                        new_content=existing_content,
                        message=f"DIFF_REPLACE_TARGET: AMBIGUOUS_TARGET_METHOD: '{target_name}' not found uniquely in context, multiple global matches exist."
                    )

                if not target_info:
                    target_name = instruction.target_function or instruction.target_method or instruction.target_class
                    return ModifyResult(
                        success=False,
                        new_content=existing_content,
                        message=f"DIFF_REPLACE_TARGET: Target '{target_name}' not found in source file"
                    )

                start_line = target_info['start_line'] - 1
                end_line = target_info['end_line']

                new_lines = instruction.code.split('\n')
                if new_lines and new_lines[-1].strip() != "":
                    new_lines.append("")

                modified_lines = lines[:start_line] + new_lines + lines[end_line:]
                modified_content = '\n'.join(modified_lines)

                if is_code_file:
                    is_valid, errors = self._validate_multilang_syntax(modified_content, instruction.language)
                    if not is_valid:
                        return ModifyResult(
                            success=False,
                            new_content=existing_content,
                            broken_content=modified_content,
                            message=f"DIFF_REPLACE_TARGET: Syntax validation failed - code block breaks tree-sitter parsing. Staging cancelled. Errors: {'; '.join(errors[:3])}"
                        )

                return ModifyResult(
                    success=True,
                    new_content=modified_content,
                    message=f"DIFF_REPLACE_TARGET: Replaced target block for {instruction.language}",
                    changes_made=[f"Replaced target block from line {start_line + 1} to {end_line}"]
                )

            # === MODE 3: DIFF_REPLACE ===
            elif instruction.replace_pattern:
                search_start = 0
                search_end = len(lines)
                target_name = instruction.target_function or instruction.target_method
                _target_specified = bool(instruction.target_function or instruction.target_class or instruction.target_method)
                _target_info_ok = False

                if is_code_file and _target_specified:
                    target_info = self._find_multilang_target(
                        parser,
                        source_bytes,
                        instruction.language,
                        instruction.target_class,
                        instruction.target_method,
                        instruction.target_function
                    )

                    if target_info and 'error' in target_info:
                        target_name = instruction.target_function or instruction.target_method or instruction.target_class
                        return ModifyResult(
                            success=False,
                            new_content=existing_content,
                            message=f"DIFF_REPLACE: AMBIGUOUS_TARGET_METHOD: '{target_name}' not found uniquely in context, multiple global matches exist."
                        )

                    if target_info:
                        search_start = target_info['start_line'] - 1
                        search_end = target_info['end_line']
                        _target_info_ok = True

                # Line-hint path — scope-guarded
                if instruction.replace_pattern_line is not None:
                    hint_result = self._try_pattern_at_line(
                        lines, instruction.replace_pattern,
                        instruction.replace_pattern_line,
                        instruction.replace_pattern_line_end,
                        scope_start=search_start,
                        scope_end=search_end,
                    )
                    # === ADD: ±3 radius fallback for a missed line hint (search-only) ===
                    if hint_result is None:
                        hint_result = self._try_pattern_at_line_radius(
                            lines, instruction.replace_pattern,
                            instruction.replace_pattern_line,
                            instruction.replace_pattern_line_end,
                        )
                        if hint_result is not None:
                            logger.info(
                                f"DIFF_REPLACE: line hint {instruction.replace_pattern_line} "
                                f"missed; radius ±3 fallback matched pattern "
                                f"at lines {hint_result[0] + 1}-{hint_result[1]}"
                            )
                    if hint_result is not None:                        
                        
                        hint_start, hint_end = hint_result
                        new_lines = instruction.code.split('\n')
                        if new_lines and new_lines[-1].strip() != "":
                            new_lines.append("")
                        modified_lines = lines[:hint_start] + new_lines + lines[hint_end:]
                        modified_content = '\n'.join(modified_lines)
                        if is_code_file:
                            is_valid, errors = self._validate_multilang_syntax(
                                modified_content, instruction.language
                            )
                            if not is_valid:
                                return ModifyResult(
                                    success=False,
                                    new_content=existing_content,
                                    broken_content=modified_content,
                                    message=(
                                        f"DIFF_REPLACE: Syntax validation failed "
                                        f"(line hint {instruction.replace_pattern_line}"
                                        f"{'-' + str(instruction.replace_pattern_line_end) if instruction.replace_pattern_line_end else ''}). "
                                        f"Errors: {'; '.join(errors[:3])}"
                                    )
                                )
                        logger.info(
                            f"DIFF_REPLACE: Line hint {instruction.replace_pattern_line}"
                            f"{'-' + str(instruction.replace_pattern_line_end) if instruction.replace_pattern_line_end else ''} "
                            f"matched, using direct replacement"
                        )
                        return ModifyResult(
                            success=True,
                            new_content=modified_content,
                            message=f"DIFF_REPLACE: Replaced code for {instruction.language} (via line hint)",
                            changes_made=[
                                f"Replaced lines {hint_start + 1} to {hint_end} (via line hint)"
                            ],
                        )

                # Explicit line hint is authoritative: when it fails inside
                # the target scope there is NO anchor/fuzzy/whole-file
                # fallback — fuzzy must never be a successful path with an
                # explicit hint, and the exact in-scope match (if any) has
                # already replaced exactly [hint_start, hint_end).
                if instruction.replace_pattern_line is not None:
                    return ModifyResult(
                        success=False,
                        new_content=existing_content,
                        message=(
                            f"DIFF_REPLACE: line hint {instruction.replace_pattern_line} "
                            f"did not match the exact pattern inside the target scope. "
                            f"Outside-scope fallback skipped."
                        ),
                    )
                # NEW: Scope guard — if target was specified for a code file but
                # NOT found by _find_multilang_target, fail immediately. Prevents
                # silent full-file fallback that would edit a different function.
                if is_code_file and _target_specified and not _target_info_ok:
                    return ModifyResult(
                        success=False,
                        new_content=existing_content,
                        message=f"DIFF_REPLACE: Target '{target_name}' not found in source file",
                    )
                # Scoped search — pass scope to _find_unique_anchor
                result = self._find_unique_anchor(
                    lines, instruction.replace_pattern, search_start, search_end
                )

                if not result['found'] and '\n' in instruction.replace_pattern:
                    result = self._find_fuzzy_anchor(
                        lines, instruction.replace_pattern, search_start, search_end
                    )

                if result['found'] and result['unique']:
                    replace_line = result['line_number']
                    match_end = result['match_end']

                    new_lines = instruction.code.split('\n')
                    if new_lines and new_lines[-1].strip() != "":
                        new_lines.append("")

                    modified_lines = lines[:replace_line] + new_lines + lines[match_end:]
                    modified_content = '\n'.join(modified_lines)

                    if is_code_file:
                        is_valid, errors = self._validate_multilang_syntax(modified_content, instruction.language)
                        if not is_valid:
                            return ModifyResult(
                                success=False,
                                new_content=existing_content,
                                broken_content=modified_content,
                                message=f"DIFF_REPLACE: Syntax validation failed - code block breaks tree-sitter parsing. Staging cancelled. Errors: {'; '.join(errors[:3])}"
                            )

                    fuzzy_warn = ["Pattern matched via fuzzy search (ratio≥0.90)"] if result.get('fuzzy') else []
                    return ModifyResult(
                        success=True,
                        new_content=modified_content,
                        message=f"DIFF_REPLACE: Replaced code for {instruction.language}",
                        changes_made=[f"Replaced lines {replace_line + 1} to {match_end}"],
                        warnings=fuzzy_warn if fuzzy_warn else None
                    )

                # No in-scope match found.
                # If an explicit line hint was provided, skip outside-scope fallback.
                if instruction.replace_pattern_line is not None:
                    return ModifyResult(
                        success=False,
                        new_content=existing_content,
                        message=(
                            f"DIFF_REPLACE: Replace pattern not found inside target scope "
                            f"(line hint {instruction.replace_pattern_line}). "
                            f"Outside-scope fallback skipped."
                        )
                    )

                # Fallback: if target specified but pattern not found in scope, search whole file
                if _target_specified:
                    result = self._find_unique_anchor(lines, instruction.replace_pattern, 0, len(lines))

                    if not result['found'] and '\n' in instruction.replace_pattern:
                        result = self._find_fuzzy_anchor(lines, instruction.replace_pattern, 0, len(lines))

                    if result['found'] and result['unique']:
                        replace_line = result['line_number']
                        match_end = result['match_end']

                        new_lines = instruction.code.split('\n')
                        if new_lines and new_lines[-1].strip() != "":
                            new_lines.append("")

                        modified_lines = lines[:replace_line] + new_lines + lines[match_end:]
                        modified_content = '\n'.join(modified_lines)

                        if is_code_file:
                            is_valid, errors = self._validate_multilang_syntax(modified_content, instruction.language)
                            if not is_valid:
                                return ModifyResult(
                                    success=False,
                                    new_content=existing_content,
                                    broken_content=modified_content,
                                    message=f"DIFF_REPLACE: Syntax validation failed - code block breaks tree-sitter parsing. Staging cancelled. Errors: {'; '.join(errors[:3])}"
                                )

                        fuzzy_warn = ["Pattern matched via fuzzy search (ratio≥0.90)"] if result.get('fuzzy') else []
                        return ModifyResult(
                            success=True,
                            new_content=modified_content,
                            message=f"DIFF_REPLACE: Replaced code for {instruction.language}",
                            changes_made=[f"Replaced lines {replace_line + 1} to {match_end} (outside target scope)"],
                            warnings=["Pattern found outside target scope"] + fuzzy_warn
                        )

                    elif not result['found']:
                        if result.get('fuzzy'):
                            return ModifyResult(
                                success=False,
                                new_content=existing_content,
                                message=f"DIFF_REPLACE: Replace pattern not found (fuzzy threshold 0.90 not reached)"
                            )
                        return ModifyResult(
                            success=False,
                            new_content=existing_content,
                            message=f"DIFF_REPLACE: Replace pattern '{instruction.replace_pattern}' not found"
                        )
                    else:
                        if result.get('fuzzy'):
                            return ModifyResult(
                                success=False,
                                new_content=existing_content,
                                message=f"DIFF_REPLACE: Replace pattern is ambiguous (fuzzy), found {result['count']} matches above 0.90 threshold"
                            )
                        return ModifyResult(
                            success=False,
                            new_content=existing_content,
                            message=f"DIFF_REPLACE: Replace pattern '{instruction.replace_pattern}' is ambiguous, found {result['count']} occurrences"
                        )

                else:
                    if not result['found']:
                        return ModifyResult(
                            success=False,
                            new_content=existing_content,
                            message=f"DIFF_REPLACE: Replace pattern '{instruction.replace_pattern}' not found"
                        )
                    elif not result['unique']:
                        return ModifyResult(
                            success=False,
                            new_content=existing_content,
                            message=f"DIFF_REPLACE: Replace pattern '{instruction.replace_pattern}' is ambiguous, found {result['count']} occurrences"
                        )

            else:
                return ModifyResult(
                    success=False,
                    new_content=existing_content,
                    message=f"{instruction.mode}: No operation specified (no insert_after, insert_before, or replace_pattern)"
                )

        except Exception as e:
            logger.error(f"Error in apply_multilang_diff: {e}", exc_info=True)
            return ModifyResult(
                success=False,
                new_content=existing_content,
                message=f"Unexpected error: {str(e)}"
            )
    
    def _find_multilang_target(
            self,
            parser: 'MultiLanguageParser',
            source_bytes: bytes,
            language: str,
            target_class: Optional[str],
            target_method: Optional[str],
            target_function: Optional[str],
            target_name: Optional[str] = None
        ) -> Optional[Dict[str, Any]]:
            """
            Find a target element (class, method, function) in non-Python code.
            Delegates the AST traversal to MultiLanguageParser.find_target_node.
            """
            # Determine target_type and target_name based on what was provided
            if target_method and target_class:
                t_type = 'method'
                t_name = target_method
            elif target_class:
                t_type = 'class'
                t_name = target_class
            elif target_function:
                t_type = 'function'
                t_name = target_function
            elif target_method:
                t_type = 'method'
                t_name = target_method
            elif target_name:
                t_type = 'all'
                t_name = target_name
            else:
                return None

            parent = target_class if target_method else None

            # Attempt 1: Strict search based on LLM instruction
            result = parser.find_target_node(
                source_bytes=source_bytes,
                language=language,
                target_name=t_name,
                target_type=t_type,
                parent_name=parent
            )

            # Attempt 2: Fallback to 'all' if strict search failed
            if not result and t_type != 'all':
                result = parser.find_target_node(
                    source_bytes=source_bytes,
                    language=language,
                    target_name=t_name,
                    target_type='all',
                    parent_name=parent
                )
                
            # Attempt 3: Fallback for Go/JS/TS: if target class and method provided, 
            # but method not found in class context, try searching by method name globally (as a standalone function).
            if not result and target_class and target_method and language in ('go', 'javascript', 'typescript', 'tsx', 'jsx'):
                result = parser.find_target_node(
                    source_bytes=source_bytes,
                    language=language,
                    target_name=target_method,
                    target_type='function',
                    parent_name=None
                )                
                
            if result:
                if result.get('error'):
                    return result
                    
                return {
                    'node': result['node'],
                    'start_line': result['start_line'],
                    'end_line': result['end_line'],
                    'name': t_name,
                    'kind': t_type
                }

            return None    
    
    def _find_unique_anchor(
        self,
        lines: List[str],
        pattern: str,
        start_line: int = 0,
        end_line: Optional[int] = None
    ) -> Dict[str, Any]:
        """
        Find a unique anchor pattern in lines via the exact matcher.

        PRIMARY is the exact line-sequence comparison
        (``lines[i].strip() == pattern_line.strip()`` with
        ``_normalize_pattern_line`` boundary tolerance); the multiline branch
        is the exact in-order line-sequence matcher through
        ``_count_text_matches_in_scope``. No quote, whitespace-aggressive or
        fuzzy normalisation happens in PRIMARY. ``match_end`` remains
        exclusive after the last matched line. Ambiguity is reported as
        ``found=True, unique=False, line_number=-1, match_end=-1, count=N``.

        Returns:
            Dict with keys: found, unique, line_number, match_end, count.
        """
        if end_line is None:
            end_line = len(lines)

        matches = self._count_text_matches_in_scope(
            lines, pattern or '', start_line, end_line
        )

        if len(matches) == 1:
            s, e = matches[0]
            return {'found': True, 'unique': True, 'line_number': s, 'match_end': e, 'count': 1}
        if len(matches) > 1:
            return {'found': True, 'unique': False, 'line_number': -1, 'match_end': -1, 'count': len(matches)}
        return {'found': False, 'unique': False, 'line_number': -1, 'match_end': -1, 'count': 0}
    
    
    def _find_fuzzy_anchor(
        self,
        lines: List[str],
        pattern: str,
        start_line: int = 0,
        end_line: Optional[int] = None
    ) -> Dict[str, Any]:
        """
        TERTIARY search strategy: fuzzy fallback for SECONDARY (multiline patterns only).

        Activated only when:
          - pattern contains real newlines ('\n') — i.e. SECONDARY was applicable
          - SECONDARY found nothing (count == 0)

        Uses difflib.SequenceMatcher with threshold >= 0.90.
        Returns exactly one match → valid; zero or 2+ → not found / ambiguous.

        Returns same contract as _find_unique_anchor, plus key 'fuzzy': True.
        """
        from difflib import SequenceMatcher

        # Guard: only for multiline patterns (SECONDARY domain)
        if '\n' not in pattern:
            return {'found': False, 'unique': False, 'line_number': -1, 'match_end': -1, 'count': 0, 'fuzzy': True}

        pattern_lines = [line.strip() for line in pattern.split('\n')]
        if len(pattern_lines) < 2:
            return {'found': False, 'unique': False, 'line_number': -1, 'match_end': -1, 'count': 0, 'fuzzy': True}

        if end_line is None:
            end_line = len(lines)

        pattern_joined = '\n'.join(pattern_lines)
        window_size = len(pattern_lines)
        candidates = []  # list of (start_idx, end_idx, ratio)

        for i in range(start_line, min(end_line - window_size + 1, len(lines))):
            window_lines = [lines[i + j].strip() for j in range(window_size)]
            window_joined = '\n'.join(window_lines)
            ratio = SequenceMatcher(None, pattern_joined, window_joined).ratio()
            if ratio >= 0.90:
                candidates.append((i, i + window_size, ratio))

        if len(candidates) == 0:
            return {'found': False, 'unique': False, 'line_number': -1, 'match_end': -1, 'count': 0, 'fuzzy': True}
        elif len(candidates) >= 2:
            return {'found': True, 'unique': False, 'line_number': -1, 'match_end': -1, 'count': len(candidates), 'fuzzy': True}
        else:
            # Exactly one candidate
            start_idx, end_idx, ratio = candidates[0]
            logger.debug(f"Fuzzy anchor match: lines {start_idx+1}-{end_idx}, ratio={ratio:.3f}")
            return {'found': True, 'unique': True, 'line_number': start_idx, 'match_end': end_idx, 'count': 1, 'fuzzy': True}


    def _validate_multilang_syntax(self, content: str, language: str) -> Tuple[bool, List[str]]:
            """
            Validate syntax of non-Python code using tree-sitter.
            Checks for BOTH 'ERROR' nodes (syntax garbage) and 'is_missing' nodes (missing tokens like ';' or '}').
            Returns (is_valid, error_messages).
            """
            try:
                parser = MultiLanguageParser()
                ts_parser, _ = parser._get_parser_for_language(language)
                tree = ts_parser.parse(content.encode('utf-8'))
            
                errors = []
            
                def walk_tree(node):
                    # 1. Проверка явных синтаксических ошибок (ERROR nodes)
                    if node.type == 'ERROR':
                        line_num = node.start_point[0] + 1
                        text_snippet = content[node.start_byte:node.end_byte][:30].strip()
                        errors.append(f"Line {line_num}: Syntax error near '{text_snippet}'")
                        
                    # 2. Проверка пропущенных токенов (is_missing nodes)
                    # Tree-sitter помечает пропущенные ';' или '}' как missing
                    missing_attr = getattr(node, 'is_missing', False)
                    is_miss = missing_attr() if callable(missing_attr) else bool(missing_attr)
                    if is_miss:
                        line_num = node.start_point[0] + 1
                        mapping = {
                            '}': 'closing brace "}"',
                            '{': 'opening brace "{"',
                            ')': 'closing parenthesis ")"',
                            '(': 'opening parenthesis "("',
                            ']': 'closing bracket "]"',
                            '[': 'opening bracket "["',
                            ';': 'semicolon ";"',
                            ':': 'colon ":"',
                        }
                        token_name = str(node.type)
                        display_name = mapping.get(token_name, f"token '{token_name}'")
                        errors.append(f"Line {line_num}: Missing {display_name}")
                
                    for child in node.children:
                        walk_tree(child)
            
                walk_tree(tree.root_node)
            
                return (len(errors) == 0, errors)
        
            except ValueError:
                # Unsupported language - skip validation
                return (True, [])
            except Exception as e:
                logger.debug(f"Error validating syntax: {e}")
                return (True, [])


    def _smart_validate_multilang(self, content: str, language: str) -> bool:
        """
        Fast post-validation for the smart non-Python path.
        Detects both ERROR and MISSING tree-sitter nodes.
        """
        try:
            parser = MultiLanguageParser()
            ts_parser, _ = parser._get_parser_for_language(language)
            tree = ts_parser.parse(content.encode('utf-8'))
            
            has_error = False
            
            def walk_tree(node) -> bool:
                nonlocal has_error
                if has_error:
                    return False
                if node.type == 'ERROR' or getattr(node, 'is_missing', False) is True:
                    has_error = True
                    return False
                for child in node.children:
                    walk_tree(child)
                return not has_error
                
            walk_tree(tree.root_node)
            return not has_error
        except ValueError:
            return True
        except Exception as e:
            logger.debug(f"Smart multilang validation failed with exception: {e}")
            return False

    
    def validate_vfs_state(
        self, 
        vfs: 'VirtualFileSystem', 
        file_path: str
    ) -> Tuple[bool, List[str]]:
        """
        Validates that a file in VFS is still parseable after modifications.
        
        Use this to check VFS state between block applications to detect
        if a previous block broke the file structure.
        
        Args:
            vfs: VirtualFileSystem instance
            file_path: Path to file to validate
            
        Returns:
            Tuple of (is_valid, list_of_error_messages)
        """
        content = vfs.read_file(file_path)
        
        if not content or not content.strip():
            return (True, [])
        
        ts_parser = _get_tree_sitter_parser()
        if not ts_parser:
            return (True, [])
        
        try:
            parse_result = ts_parser.parse(content)
            
            if parse_result.has_errors:
                errors = [str(e) for e in parse_result.errors[:5]]
                return (False, errors)
            
            return (True, [])
            
        except Exception as e:
            logger.debug(f"VFS state validation failed: {e}")
            return (True, [])  # Don't block on parser errors
    
    # ========================================================================
    # MODIFICATION MODES
    # ========================================================================
    
    def _replace_file(
        self,
        existing_content: str,
        instruction: ModifyInstruction
    ) -> ModifyResult:
        """Заменяет весь файл"""
        new_content = instruction.code
        
        old_lines = len(existing_content.splitlines()) if existing_content else 0
        new_lines = len(new_content.splitlines())
    
        return ModifyResult(
            success=True,
            new_content=new_content,
            message="File content replaced",
            changes_made=["Replaced entire file content"],
            lines_added=max(0, new_lines - old_lines),
            lines_removed=max(0, old_lines - new_lines),
        )  
  
    
    def _insert_into_class(
        self,
        existing_content: str,
        instruction: ModifyInstruction
    ) -> ModifyResult:
        """
        Вставляет метод в класс.

        Поддерживает line-hint (replace_pattern_line / _end) — если валиден
        и попадает в область класса, позиция вставки вычисляется по нему.
        Иначе — стандартный поиск по имени метода (insert_after).
        Наконец — fallback в конец класса.
        """
        target_class = instruction.target_class
        code = instruction.code
        insert_after = instruction.insert_after
        insert_before = instruction.insert_before

        if not target_class:
            return ModifyResult(
                success=False,
                new_content=existing_content,
                message="target_class is required for INSERT_INTO_CLASS",
            )

        lines = existing_content.splitlines(keepends=True)

        ts_parser = _get_tree_sitter_parser()
        if ts_parser is None:
            return ModifyResult(
                success=False,
                new_content=existing_content,
                message="Tree-sitter parser not available",
            )

        parse_result = ts_parser.parse(existing_content)
        class_info = parse_result.get_class(target_class)

        if class_info is None:
            return ModifyResult(
                success=False,
                new_content=existing_content,
                message=f"Class '{target_class}' not found",
            )

        # Определяем отступ метода
        method_indent = None
        if class_info.methods:
            first_method = class_info.methods[0]
            if first_method.span.start_line - 1 < len(lines):
                method_indent = first_method.indent

        if method_indent is None:
            class_indent = class_info.indent
            method_indent = class_indent + self.default_indent

        class_start = class_info.span.start_line - 1
        class_end = class_info.span.end_line

        insert_line = None

        # ============================================================
        # NEW: line-hint branch BEFORE method-name anchor search
        # ============================================================
        if (
            instruction.replace_pattern_line is not None
            and 1 <= instruction.replace_pattern_line <= len(lines)
        ):
            _hint_start_0 = instruction.replace_pattern_line - 1
            if class_start <= _hint_start_0 < class_end:
                anchor_text = insert_after or insert_before
                if anchor_text:
                    _hint = self._try_pattern_at_line(
                        lines, anchor_text,
                        instruction.replace_pattern_line,
                        instruction.replace_pattern_line_end,
                        scope_start=class_start,
                        scope_end=class_end,
                    )
                    if _hint is not None:
                        _hs, _he = _hint
                        insert_line = _hs if insert_before else _he
                else:
                    # Line-only hint (no anchor text)
                    if insert_before:
                        insert_line = _hint_start_0
                    else:
                        if instruction.replace_pattern_line_end is not None:
                            _he = instruction.replace_pattern_line_end
                        else:
                            _he = _hint_start_0 + 1
                        insert_line = _he
                    # Clamp to [class_start, class_end]
                    insert_line = max(class_start, min(insert_line, class_end))

        # ============================================================
        # Existing method-name anchor search (only if hint failed)
        # ============================================================
        if insert_line is None and insert_after and class_info.methods:
            for method in class_info.methods:
                if method.name == insert_after:
                    insert_line = method.span.end_line
                    break

        if insert_line is None and insert_before and class_info.methods:
            for method in class_info.methods:
                if method.name == insert_before:
                    insert_line = method.span.start_line - 1
                    break

        if insert_line is None:
            insert_line = class_info.span.end_line

        # Нормализуем отступы метода по PEP8 (сигнатура=4, тело=8+)
        _filepath = getattr(instruction, 'filepath', '') or ''
        if _filepath.endswith('.py') or not _filepath:
            code = self._normalize_method_indent_for_class(code)
        formatted_code = code

        # Добавляем пустую строку перед методом
        prefix = '\n'
        if insert_line > 0 and insert_line <= len(lines):
            prev_line = lines[insert_line - 1]
            if not prev_line.strip():
                prefix = ''

        # Вставляем
        insert_content = prefix + formatted_code + '\n'
        lines.insert(insert_line, insert_content)
        new_content = ''.join(lines)

        new_content = self._validate_and_fix_syntax(new_content, mode=instruction.mode)

        added_lines = len(formatted_code.splitlines())

        return ModifyResult(
            success=True,
            new_content=new_content,
            message=f"Inserted code into class '{target_class}'",
            changes_made=[f"Added method to {target_class} at line {insert_line + 1}"],
            lines_added=added_lines,
        )
    
    
    def _insert_into_file(
        self,
        existing_content: str,
        instruction: ModifyInstruction
    ) -> ModifyResult:
        """Single fixed Python insert engine (``PY_INSERT_NEW`` / ``INSERT_INTO_FILE``).

        A missed line hint falls back to an ordinary unique scoped anchor search.

        Only ONE insert engine backs the canonical ``PY_INSERT_NEW`` name and
        the hidden ``INSERT_INTO_FILE`` aliases; no specialised handler
        dispatcher is invoked here.

        Behaviour:
        - Strict target bounds come from ``_python_scope_target_requested``
          and ``_resolve_python_search_scope``. A requested-but-unresolved
          target returns an unchanged-content insert-anchor/target failure.
        - Target-bounded insertion is placed INSIDE the target body with body
          indentation: a class target lands on the first line of the class
          body (class header indent + ``self.default_indent``, derived from
          the actual source line), a function/method target lands inside that
          function's body with the body's indentation, and an attribute-only
          target lands adjacent to the attribute with the attribute's own
          indentation. Positions never precede ``scope_start`` and never
          reach ``scope_end``.
        - A successful result is syntax-validated: ``_validate_and_fix_syntax``
          is followed by ``_validate_full_content`` and
          ``_validate_structural_integrity``; an unresolved/broken result is
          refused with ``SYNTAX_VALIDATION_FAILED`` and the original content,
          using a message that contains ``produced invalid syntax``.
        - Line hints (``replace_pattern_line`` / ``replace_pattern_line_end``)
          are a PRIORITY FAST ATTEMPT with soft fallback: a valid in-scope
          hint selects a position immediately; a wrong, missing-content,
          out-of-range or out-of-scope hint continues into an ordinary unique
          scoped anchor search. Exactly one unified ``line hint ignored,
          scoped fallback used`` diagnostic is emitted via
          ``_assess_line_hint`` for a missed hint; a missing hint is silent.
        - Ordinary anchor search runs inside ``scope_start..scope_end`` across
          ``insert_after``/``insert_before`` (already normalized by the
          parser) and an optional ``replace_pattern`` used as a textual
          anchor via ``_find_unique_anchor``, with ``_find_fuzzy_anchor`` for
          multiline anchors. Additionally, a scope-bounded class-body
          attribute tier resolves a bare identifier (e.g. ``email``) to the
          unique ``name = …`` / ``name: …`` assignment line inside the
          resolved target. Uniqueness is mandatory: zero matches refuse with
          ``INSERT_PATTERN_NOT_FOUND``; two or more refuse with an ambiguity
          error. Existing exact-line anchors continue to work and now land
          inside the class body.
        - When ``_target_requested`` is false, the existing whole-file
          default (``_find_imports_end``), PEP8 ``\\n\\n`` framing,
          ``lines.insert``, ``lines_added`` and messages are preserved.
        """
        try:
            from app.agents.feedback_handler import StagingErrorType
        except Exception:
            StagingErrorType = None  # type: ignore

        code = instruction.code or ""

        if not existing_content.strip():
            formatted_code = code
            return ModifyResult(
                success=True,
                new_content=formatted_code + '\n',
                message="Created new file",
                changes_made=["Created new file with provided code"],
                lines_added=len(formatted_code.splitlines()),
            )

        lines = existing_content.splitlines(keepends=True)
        _total = len(lines)

        # 1. Strict target-request status and bounds.
        _target_requested = self._python_scope_target_requested(instruction)
        _scope_start_i, _scope_end_i = self._resolve_python_search_scope(
            existing_content, instruction
        )

        # 2. Requested-but-unresolved target → insert-anchor failure.
        if _target_requested and _scope_end_i <= _scope_start_i:
            return ModifyResult(
                success=False,
                new_content=existing_content,
                message=(
                    "PY_INSERT_NEW: requested target not found or ambiguous "
                    "in the file — insert refused"
                ),
                error_type=(
                    StagingErrorType.INSERT_PATTERN_NOT_FOUND
                    if StagingErrorType is not None
                    else None
                ),
            )

        # 3. Target-bounded default position AND body indentation.
        _body_start_line: Optional[int] = None
        _body_indent: int = 0
        _target_kind: str = "module"

        if _target_requested:
            _has_class = bool(
                isinstance(instruction.target_class, str)
                and instruction.target_class.strip()
            )
            _has_method = bool(
                isinstance(instruction.target_method, str)
                and instruction.target_method.strip()
            )
            _has_function = bool(
                isinstance(instruction.target_function, str)
                and instruction.target_function.strip()
            )
            _has_attr = bool(
                isinstance(instruction.target_attribute, str)
                and instruction.target_attribute.strip()
            )

            _ts_parser = _get_tree_sitter_parser()
            _parse_result = None
            if _ts_parser is not None:
                try:
                    _parse_result = _ts_parser.parse(existing_content)
                except Exception:
                    _parse_result = None

            if _parse_result is not None:
                try:
                    if _has_class and (_has_method or _has_function):
                        _m_name = (
                            instruction.target_method
                            or instruction.target_function
                            or ""
                        ).strip()
                        _c_name = instruction.target_class.strip()
                        _m_info = _parse_result.get_method(_c_name, _m_name)
                        if _m_info is not None:
                            _body_start_line = int(_m_info.span.start_line)
                            _body_indent = int(_m_info.indent) + self.default_indent
                            _target_kind = "function"
                    elif _has_class and _has_attr:
                        _c_info = _parse_result.get_class(
                            instruction.target_class.strip()
                        )
                        if _c_info is not None:
                            _body_start_line = int(_scope_end_i)
                            if _scope_start_i < _total:
                                _attr_src = lines[_scope_start_i]
                                _body_indent = (
                                    len(_attr_src) - len(_attr_src.lstrip())
                                )
                            _target_kind = "attribute"
                    elif _has_class:
                        _c_info = _parse_result.get_class(
                            instruction.target_class.strip()
                        )
                        if _c_info is not None:
                            _body_start_line = int(_c_info.span.start_line)
                            _body_indent = int(_c_info.indent) + self.default_indent
                            _target_kind = "class"
                    elif _has_function:
                        _f_info = _parse_result.get_function(
                            instruction.target_function.strip()
                        )
                        if _f_info is not None:
                            _body_start_line = int(_f_info.span.start_line)
                            _body_indent = int(_f_info.indent) + self.default_indent
                            _target_kind = "function"
                    elif _has_method:
                        _f_info = _parse_result.get_function(
                            instruction.target_method.strip()
                        )
                        if _f_info is not None:
                            _body_start_line = int(_f_info.span.start_line)
                            _body_indent = int(_f_info.indent) + self.default_indent
                            _target_kind = "function"
                    elif _has_attr:
                        _body_start_line = int(_scope_end_i)
                        if _scope_start_i < _total:
                            _attr_src = lines[_scope_start_i]
                            _body_indent = (
                                len(_attr_src) - len(_attr_src.lstrip())
                            )
                        _target_kind = "attribute"
                except Exception:
                    _body_start_line = None

            # Fallback derivation if tree-sitter info could not resolve
            if _body_start_line is None:
                if _has_class:
                    _body_start_line = _scope_start_i + 1
                    if _scope_start_i < _total:
                        _hdr = lines[_scope_start_i]
                        _hdr_indent = len(_hdr) - len(_hdr.lstrip())
                        _body_indent = _hdr_indent + self.default_indent
                    _target_kind = "class"
                else:
                    _body_start_line = _scope_end_i
                    if _scope_start_i < _total:
                        _src = lines[_scope_start_i]
                        _body_indent = len(_src) - len(_src.lstrip())
                    _target_kind = "attribute"

        # 4. Default position.
        if _target_requested and _body_start_line is not None:
            _default_pos = max(_scope_start_i, min(_body_start_line, _scope_end_i))
        elif _target_requested:
            _default_pos = max(_scope_start_i, min(_scope_start_i, _scope_end_i))
            _body_indent = 0
        else:
            _default_pos = self._find_imports_end(lines)
            _default_pos = max(0, min(_default_pos, _total))

        insert_line: Optional[int] = None

        # 5. Line-hint priority-fast attempt (soft: missed hints fall through).
        _anchor_text_for_hint = (
            instruction.insert_after
            or instruction.insert_before
            or instruction.replace_pattern
        )
        if instruction.replace_pattern_line is not None:
            _hint_matched = False
            if _anchor_text_for_hint:
                _hint = self._try_pattern_at_line(
                    lines, _anchor_text_for_hint,
                    instruction.replace_pattern_line,
                    instruction.replace_pattern_line_end,
                    scope_start=_scope_start_i if _target_requested else None,
                    scope_end=_scope_end_i if _target_requested else None,
                )
                if _hint is not None:
                    _hs_i, _he_i = _hint
                    insert_line = _hs_i if instruction.insert_before else _he_i
                    _hint_matched = True
            if not _hint_matched:
                if _anchor_text_for_hint:
                    self._assess_line_hint(
                        lines, _anchor_text_for_hint,
                        instruction.replace_pattern_line,
                        instruction.replace_pattern_line_end,
                        scope_start=_scope_start_i if _target_requested else None,
                        scope_end=_scope_end_i if _target_requested else None,
                    )
                else:
                    self._assess_line_hint(
                        lines, "",
                        instruction.replace_pattern_line,
                        instruction.replace_pattern_line_end,
                        scope_start=_scope_start_i if _target_requested else None,
                        scope_end=_scope_end_i if _target_requested else None,
                    )
                    insert_line = _default_pos

        # 6. Ordinary anchor search when hint missed or no hint exists.
        if insert_line is None:
            _anchor = (
                instruction.insert_after
                or instruction.insert_before
                or instruction.replace_pattern
            )
            if _anchor:
                _res = self._find_unique_anchor(
                    lines, _anchor, _scope_start_i, _scope_end_i
                )
                if (not _res['found']) and ('\n' in _anchor):
                    _res = self._find_fuzzy_anchor(
                        lines, _anchor, _scope_start_i, _scope_end_i
                    )
                # 6b. Scope-bounded class-body attribute identifier tier
                if (
                    (not _res['found'])
                    and _target_requested
                    and _target_kind in ("class", "attribute")
                ):
                    _ident = _anchor.strip()
                    if _ident and re.fullmatch(
                        r'[A-Za-z_][A-Za-z0-9_]*', _ident
                    ):
                        _ident_matches: List[int] = []
                        _upper = min(_scope_end_i, _total)
                        for _idx in range(_scope_start_i, _upper):
                            _plain = lines[_idx].strip()
                            if not _plain:
                                continue
                            if re.match(
                                rf'^{re.escape(_ident)}\s*[:=]', _plain
                            ):
                                _ident_matches.append(_idx)
                        if len(_ident_matches) == 1:
                            _hit = _ident_matches[0]
                            _res = {
                                'found': True,
                                'unique': True,
                                'line_number': _hit,
                                'match_end': _hit + 1,
                                'count': 1,
                            }
                        elif len(_ident_matches) > 1:
                            _res = {
                                'found': True,
                                'unique': False,
                                'line_number': -1,
                                'match_end': -1,
                                'count': len(_ident_matches),
                            }
                if _res['found'] and not _res['unique']:
                    return ModifyResult(
                        success=False,
                        new_content=existing_content,
                        message=(
                            f"Ambiguous insert anchor: '{_anchor[:40]}' matched "
                            f"{_res['count']} locations — insert refused"
                        ),
                        error_type=(
                            StagingErrorType.AMBIGUOUS_REPLACE_PATTERN
                            if StagingErrorType is not None
                            else None
                        ),
                    )
                if _res['found'] and _res['unique']:
                    _line_num = _res['line_number']
                    _match_end = _res['match_end']
                    insert_line = _line_num if instruction.insert_before else _match_end
                    insert_line = max(_scope_start_i, min(insert_line, _scope_end_i))
                else:
                    return ModifyResult(
                        success=False,
                        new_content=existing_content,
                        message=(
                            f"Insert anchor not found in target scope: "
                            f"'{_anchor[:40]}'"
                        ),
                        error_type=(
                            StagingErrorType.INSERT_PATTERN_NOT_FOUND
                            if StagingErrorType is not None
                            else None
                        ),
                    )
            else:
                insert_line = _default_pos

        if insert_line is None:
            insert_line = _default_pos

        # 7. Strict clamping to the target bounds when a target was requested.
        if _target_requested:
            insert_line = max(_scope_start_i, min(insert_line, _scope_end_i))
        else:
            insert_line = max(0, min(insert_line, _total))

        # 8. Framing: target-bounded indent-correct; module-level PEP8 preserved.
        if _target_requested:
            _normalized = self._apply_simple_reindent(
                code, max(_body_indent, 0)
            )
            _insert_text = _normalized
            if not _insert_text.endswith('\n'):
                _insert_text += '\n'
            lines.insert(insert_line, _insert_text)
            new_content = ''.join(lines)
        else:
            formatted_code = code
            insert_content = '\n\n' + formatted_code.strip() + '\n'
            lines.insert(insert_line, insert_content)
            new_content = ''.join(lines)

        new_content = self._validate_and_fix_syntax(new_content, mode=instruction.mode)

        # 9. Client-side syntax gate — a successful result must be parseable.
        _ok = self._validate_full_content(new_content, file_path=None)
        _struct_ok = _ok and self._validate_structural_integrity(
            existing_content, new_content
        )
        if not _ok or not _struct_ok:
            return ModifyResult(
                success=False,
                new_content=existing_content,
                message=(
                    "PY_INSERT_NEW produced invalid syntax — insert refused"
                ),
                error_type=(
                    StagingErrorType.SYNTAX_VALIDATION_FAILED
                    if StagingErrorType is not None
                    else None
                ),
            )

        return ModifyResult(
            success=True,
            new_content=new_content,
            message=f"Inserted code at line {insert_line + 1}",
            changes_made=[f"Added code at line {insert_line + 1}"],
            lines_added=len(code.splitlines()),
        )
    
    
    def _append_to_file(
        self,
        existing_content: str,
        instruction: ModifyInstruction
    ) -> ModifyResult:
        """
        Добавляет код в конец файла (по умолчанию) или в позицию, заданную
        line-hint (replace_pattern_line / _end). В line-hint ветке разделитель
        end-of-file НЕ применяется — код вставляется точно в указанное место.

        Если задан anchor text вместе с хинтом, позиция применяется только
        при успешном `_try_pattern_at_line`; иначе fallback на стандартный
        append в конец.
        """
        code = instruction.code

        # Line-hint branch — insert code + '\n' at exact position
        if (
            instruction.replace_pattern_line is not None
            and 1 <= instruction.replace_pattern_line <= len(existing_content.splitlines() or [''])
            or (instruction.replace_pattern_line is not None and existing_content == '')
        ):
            lines = existing_content.splitlines(keepends=True) if existing_content else []
            hint_start = instruction.replace_pattern_line - 1
            if 1 <= instruction.replace_pattern_line <= (len(lines) if lines else 1):
                if instruction.insert_before:
                    pos = hint_start
                else:
                    if instruction.replace_pattern_line_end is not None and 1 <= instruction.replace_pattern_line_end <= (len(lines) if lines else 1):
                        pos = instruction.replace_pattern_line_end
                    else:
                        pos = hint_start + 1
                pos = max(0, min(pos, len(lines)))

                anchor_text = instruction.insert_after or instruction.insert_before
                _proceed = True
                if anchor_text:
                    _hint = self._try_pattern_at_line(
                        lines, anchor_text,
                        instruction.replace_pattern_line,
                        instruction.replace_pattern_line_end,
                    )
                    if _hint is None:
                        _proceed = False
                if _proceed:
                    insert_code = code if code.endswith('\n') else code + '\n'
                    new_lines = lines[:pos] + [insert_code] + lines[pos:]
                    new_content = ''.join(new_lines)
                    new_content = self._validate_and_fix_syntax(new_content, mode=instruction.mode)
                    return ModifyResult(
                        success=True,
                        new_content=new_content,
                        message=f"Inserted code at line {pos + 1}",
                        changes_made=[f"Inserted code at line {pos + 1}"],
                        lines_added=len(code.splitlines()),
                    )

        # Default append behavior with separator logic
        if existing_content:
            if existing_content.endswith('\n\n'):
                separator = ''
            elif existing_content.endswith('\n'):
                separator = '\n'
            else:
                separator = '\n\n'
        else:
            separator = ''

        new_content = existing_content + separator + code + '\n'

        new_content = self._validate_and_fix_syntax(new_content, mode=instruction.mode)

        return ModifyResult(
            success=True,
            new_content=new_content,
            message="Appended code to end of file",
            changes_made=["Appended code to end of file"],
            lines_added=len(code.splitlines()),
        )
   
    
    def _replace_method(
        self,
        existing_content: str,
        instruction: ModifyInstruction
    ) -> ModifyResult:
        """
        Заменяет метод в классе используя Tree-sitter.
        """
        target_class = instruction.target_class
        target_method = instruction.target_method
        code = instruction.code
        
        if not target_class or not target_method:
            return ModifyResult(
                success=False,
                new_content=existing_content,
                message="target_class and target_method required",
            )
        
        lines = existing_content.splitlines(keepends=True)
        
        ts_parser = _get_tree_sitter_parser()
        if ts_parser is None:
            return ModifyResult(
                success=False,
                new_content=existing_content,
                message="Tree-sitter parser not available",
            )
        
        parse_result = ts_parser.parse(existing_content)
        
        method_info = parse_result.get_method(target_class, target_method)
        if method_info is None:
            return ModifyResult(
                success=False,
                new_content=existing_content,
                message=f"Method '{target_method}' not found in class '{target_class}'",
            )
        
        # Tree-sitter span — 1-indexed
        method_start = method_info.span.start_line - 1
        method_end = method_info.span.end_line
        
        # Determine indent
        method_indent = method_info.indent
        
        # Нормализуем отступы метода по PEP8 (сигнатура=4, тело=8+)
        # Только для Python файлов. Обязательно для REPLACE_METHOD.
        _filepath = getattr(instruction, 'filepath', '') or ''
        if _filepath.endswith('.py') or not _filepath:
            code = self._normalize_method_indent_for_class(code)
        formatted_code = code.rstrip()
        
        old_lines_count = method_end - method_start
        
        if not formatted_code.endswith('\n'):
            formatted_code += '\n'
        
        new_lines = lines[:method_start] + [formatted_code] + lines[method_end:]
        new_content = ''.join(new_lines)
        
        new_content = self._validate_and_fix_syntax(new_content, mode=instruction.mode)
        
        new_lines_count = len(formatted_code.splitlines())
        
        return ModifyResult(
            success=True,
            new_content=new_content,
            message=f"Replaced method '{target_method}' in class '{target_class}'",
            changes_made=[f"Replaced {target_class}.{target_method}"],
            lines_added=max(0, new_lines_count - old_lines_count),
            lines_removed=max(0, old_lines_count - new_lines_count),
        )
   
    
    def _replace_function(
        self,
        existing_content: str,
        instruction: ModifyInstruction
    ) -> ModifyResult:
        """
        Заменяет функцию на уровне модуля используя Tree-sitter.
        """
        target_function = instruction.target_function
        code = instruction.code
        
        if not target_function:
            return ModifyResult(
                success=False,
                new_content=existing_content,
                message="target_function required",
            )
        
        lines = existing_content.splitlines(keepends=True)
        
        ts_parser = _get_tree_sitter_parser()
        if ts_parser is None:
            return ModifyResult(
                success=False,
                new_content=existing_content,
                message="Tree-sitter parser not available",
            )
        
        parse_result = ts_parser.parse(existing_content)
        func_info = parse_result.get_function(target_function)
        
        if func_info is None:
            return ModifyResult(
                success=False,
                new_content=existing_content,
                message=f"Function '{target_function}' not found",
            )
        
        func_start = func_info.span.start_line - 1
        func_end = func_info.span.end_line
        func_indent = func_info.indent
        
        # Use code exactly as provided
        formatted_code = code.rstrip()
        
        old_lines_count = func_end - func_start
        
        if not formatted_code.endswith('\n\n'):
            formatted_code = formatted_code.rstrip('\n') + '\n\n'
        
        new_lines = lines[:func_start] + [formatted_code] + lines[func_end:]
        new_content = ''.join(new_lines)
        
        new_content = self._validate_and_fix_syntax(new_content, mode=instruction.mode)
        
        new_lines_count = len(formatted_code.splitlines())
        
        return ModifyResult(
            success=True,
            new_content=new_content,
            message=f"Replaced function '{target_function}'",
            changes_made=[f"Replaced function {target_function}"],
            lines_added=max(0, new_lines_count - old_lines_count),
            lines_removed=max(0, old_lines_count - new_lines_count),
        )
    
    
    def _replace_class(
        self,
        existing_content: str,
        instruction: ModifyInstruction
    ) -> ModifyResult:
        """
        Заменяет класс.
        
        УЛУЧШЕНО: Использует Tree-sitter для fault-tolerant парсинга.
        """
        target_class = instruction.target_class
        code = instruction.code
        
        if not target_class:
            return ModifyResult(
                success=False,
                new_content=existing_content,
                message="target_class required",
            )
        
        lines = existing_content.splitlines(keepends=True)
        
        ts_parser = _get_tree_sitter_parser()
        if ts_parser is None:
            return ModifyResult(
                success=False,
                new_content=existing_content,
                message="Tree-sitter parser not available",
            )
        
        parse_result = ts_parser.parse(existing_content)
        class_info = parse_result.get_class(target_class)
        
        if class_info is None:
            return ModifyResult(
                success=False,
                new_content=existing_content,
                message=f"Class '{target_class}' not found",
                warnings=[f"Errors: {parse_result.errors[:1]}"] if parse_result.has_errors else []
            )
        
        class_start = class_info.span.start_line - 1
        class_end = class_info.span.end_line
        
        # Определяем отступ из распарсенного дерева
        class_indent = class_info.indent
        
        # Use code exactly as provided
        formatted_code = code
        
        old_lines_count = class_end - class_start
        
        # Добавляем пустые строки после класса для PEP8
        if not formatted_code.endswith('\n\n'):
            formatted_code = formatted_code.rstrip('\n') + '\n\n'
        
        new_lines = lines[:class_start] + [formatted_code] + lines[class_end:]
        new_content = ''.join(new_lines)
        
        new_content = self._validate_and_fix_syntax(new_content, mode=instruction.mode)
        
        new_lines_count = len(formatted_code.splitlines())
        
        return ModifyResult(
            success=True,
            new_content=new_content,
            message=f"Replaced class '{target_class}'",
            changes_made=[f"Replaced class {target_class}"],
            lines_added=max(0, new_lines_count - old_lines_count),
            lines_removed=max(0, old_lines_count - new_lines_count),
        )

    def _replace_class_function(
        self,
        existing_content: str,
        instruction: ModifyInstruction,
    ) -> ModifyResult:
        """Replace exactly ONE whole class or whole function.

        Requires EXACTLY ONE of ``target_function`` (delegates to
        ``_replace_function``) XOR ``target_class`` (delegates to
        ``_replace_class``). If both or neither are present, returns a safe
        failure with unchanged content and does not modify anything.
        """
        has_function = bool(instruction.target_function)
        has_class = bool(instruction.target_class)
        if has_function == has_class:
            try:
                from app.agents.feedback_handler import StagingErrorType
                _xor_err = StagingErrorType.INVALID_TARGET_SELECTION
            except Exception:
                _xor_err = None
            return ModifyResult(
                success=False,
                new_content=existing_content,
                message=(
                    "PY REPLACE CLASS/FUNCTION requires exactly one of "
                    "TARGET_FUNCTION or TARGET_CLASS"
                ),
                error_type=_xor_err,
            )        
        
        if has_function:
            delegated = ModifyInstruction(
                mode=ModifyMode.REPLACE_FUNCTION,
                code=instruction.code,
                target_function=instruction.target_function,
                target_class=None,
                target_method=None,
                target_attribute=instruction.target_attribute,
                insert_after=instruction.insert_after,
                insert_before=instruction.insert_before,
                replace_pattern=instruction.replace_pattern,
                replace_pattern_line=instruction.replace_pattern_line,
                replace_pattern_line_end=instruction.replace_pattern_line_end,
                preserve_imports=instruction.preserve_imports,
                auto_format=instruction.auto_format,
                skip_normalization=instruction.skip_normalization,
            )
            return self._replace_function(existing_content, delegated)
        delegated = ModifyInstruction(
            mode=ModifyMode.REPLACE_CLASS,
            code=instruction.code,
            target_class=instruction.target_class,
            target_method=None,
            target_function=None,
            target_attribute=instruction.target_attribute,
            insert_after=instruction.insert_after,
            insert_before=instruction.insert_before,
            replace_pattern=instruction.replace_pattern,
            replace_pattern_line=instruction.replace_pattern_line,
            replace_pattern_line_end=instruction.replace_pattern_line_end,
            preserve_imports=instruction.preserve_imports,
            auto_format=instruction.auto_format,
            skip_normalization=instruction.skip_normalization,
        )
        return self._replace_class(existing_content, delegated)
    
    
    def _add_new_class(
        self,
        existing_content: str,
        instruction: "ModifyInstruction"
    ) -> "ModifyResult":
        """
        Добавляет новый класс в файл после указанного объекта.
        Строго соблюдает правило AS IS (без нормализации отступов).
        """
        from app.agents.feedback_handler import StagingErrorType
        
        insert_after = instruction.insert_after
        code = instruction.code
        
        if not insert_after:
            return ModifyResult(
                success=False,
                new_content=existing_content,
                message="Missing required parameter 'INSERT_AFTER' for ADD_NEW_CLASS mode.",
                error_type=StagingErrorType.INSERT_PATTERN_NOT_FOUND
            )
        
        lines = existing_content.splitlines(keepends=True)
        ts_parser = _get_tree_sitter_parser()
        if ts_parser is None:
            return ModifyResult(
                success=False,
                new_content=existing_content,
                message="Tree-sitter parser not available",
            )
        
        parse_result = ts_parser.parse(existing_content)
        
        # Поиск якоря (класс или функция)
        target_info = parse_result.get_class(insert_after) or parse_result.get_function(insert_after)
        
        if target_info is None:
            return ModifyResult(
                success=False,
                new_content=existing_content,
                message=f"Anchor '{insert_after}' not found in file (need an existing class or function).",
                error_type=StagingErrorType.INSERT_PATTERN_NOT_FOUND
            )
        
        # Позиция вставки (после целевого объекта)
        insert_idx = target_info.span.end_line
        
        # Подготовка кода: обеспечиваем 2 пустые строки (PEP8) перед новым классом
        # Вставляем AS IS, как требует план.
        formatted_code = "\n\n" + code.strip() + "\n"
        
        
        
        # Сборка
        new_lines = lines[:insert_idx] + [formatted_code] + lines[insert_idx:]
        new_content = "".join(new_lines)
        
        return ModifyResult(
            success=True,
            new_content=new_content,
            message=f"Added new class after '{insert_after}'",
            changes_made=[f"Added new class after {insert_after}"],
            lines_added=len(formatted_code.splitlines())
        )
   
    
    def _insert_import(
        self,
        existing_content: str,
        instruction: ModifyInstruction
    ) -> ModifyResult:
        """
        Добавляет импорт если его ещё нет. Поддерживает line-hint:
        если `replace_pattern_line` валиден, позиция вставки берётся из
        хинта (с проверкой anchor text через `_try_pattern_at_line`).
        Многострочные импорты переотступаются по leading whitespace hint-строки.
        """
        raw_code = instruction.code

        # 1. Очистка от markdown fences
        _fence_re = re.compile(r'^[ \t]*```[a-zA-Z0-9_+\-]*[ \t]*$')
        _raw_lines = raw_code.splitlines()
        _start = 0
        _end = len(_raw_lines)
        for _i, _ln in enumerate(_raw_lines):
            if not _ln.strip():
                continue
            if _fence_re.match(_ln):
                _start = _i + 1
                break
        for _i in range(len(_raw_lines) - 1, _start - 1, -1):
            if not _raw_lines[_i].strip():
                continue
            if _fence_re.match(_raw_lines[_i]):
                _end = _i
                break
        if _start > 0 or _end < len(_raw_lines):
            _stripped = '\n'.join(_raw_lines[_start:_end])
            if _stripped.strip():
                raw_code = _stripped

        # 2. Dedent
        import_statement = textwrap.dedent(raw_code).strip()

        if not import_statement:
            return ModifyResult(
                success=False,
                new_content=existing_content,
                message="Empty import code",
                warnings=["Empty import code, skipped"]
            )

        # 3. Idempotency check
        if import_statement in existing_content:
            return ModifyResult(
                success=True,
                new_content=existing_content,
                message="Import already exists",
                warnings=["Import already present, skipped"],
            )

        lines = existing_content.splitlines(keepends=True)

        # 4. Default end of imports via text
        insert_idx = self._find_imports_end(lines)
        target_indent_str = ""

        # 5. AST refinement of position and indent
        ts_parser = _get_tree_sitter_parser()
        if ts_parser:
            try:
                parse_result = ts_parser.parse(existing_content)
                if parse_result.parsed_imports:
                    best_import = None
                    for imp in parse_result.parsed_imports:
                        if imp.span.end_line <= insert_idx:
                            if best_import is None or imp.span.end_line > best_import.span.end_line:
                                best_import = imp

                    if best_import:
                        insert_idx = best_import.span.end_line
                        first_line_idx = best_import.span.start_line - 1
                        if 0 <= first_line_idx < len(lines):
                            first_line = lines[first_line_idx]
                            first_line_stripped = first_line.lstrip()
                            target_indent_str = first_line[:len(first_line) - len(first_line_stripped)]
                    elif insert_idx > 0 and insert_idx - 1 < len(lines):
                        prev_line = lines[insert_idx - 1]
                        prev_stripped = prev_line.lstrip()
                        if prev_stripped.endswith(':'):
                            target_indent_str = ' ' * (len(prev_line) - len(prev_stripped) + self.default_indent)
            except Exception as e:
                logger.debug(f"Tree-sitter import analysis failed: {e}")
                if insert_idx > 0 and insert_idx - 1 < len(lines):
                    prev_line = lines[insert_idx - 1]
                    prev_stripped = prev_line.lstrip()
                    if prev_stripped.startswith(('import ', 'from ')):
                        target_indent_str = prev_line[:len(prev_line) - len(prev_stripped)]
                    elif prev_stripped.endswith(':'):
                        target_indent_str = ' ' * (len(prev_line) - len(prev_stripped) + self.default_indent)
        else:
            if insert_idx > 0 and insert_idx - 1 < len(lines):
                prev_line = lines[insert_idx - 1]
                prev_stripped = prev_line.lstrip()
                if prev_stripped.startswith(('import ', 'from ')):
                    target_indent_str = prev_line[:len(prev_line) - len(prev_stripped)]
                elif prev_stripped.endswith(':'):
                    target_indent_str = ' ' * (len(prev_line) - len(prev_stripped) + self.default_indent)

        # ============================================================
        # NEW: line-hint branch — override position when valid
        # ============================================================
        if (
            instruction.replace_pattern_line is not None
            and 1 <= instruction.replace_pattern_line <= len(lines)
        ):
            hint_start = instruction.replace_pattern_line - 1
            if instruction.replace_pattern_line_end is not None and 1 <= instruction.replace_pattern_line_end <= len(lines):
                hint_end = instruction.replace_pattern_line_end
            else:
                hint_end = hint_start + 1

            anchor_text = instruction.insert_after or instruction.insert_before
            _hint_ok = True
            if anchor_text:
                _hint = self._try_pattern_at_line(
                    lines, anchor_text,
                    instruction.replace_pattern_line,
                    instruction.replace_pattern_line_end,
                )
                if _hint is None:
                    _hint_ok = False

            if _hint_ok:
                insert_idx = hint_start if instruction.insert_before else hint_end
                # Derive target_indent_str from hint line
                if 0 <= hint_start < len(lines):
                    first_line = lines[hint_start]
                    first_line_stripped = first_line.lstrip()
                    target_indent_str = first_line[:len(first_line) - len(first_line_stripped)]

        # 6. Multiline indentation step
        import_lines = import_statement.split('\n')
        indented_import = '\n'.join(
            target_indent_str + line if line.strip() else line
            for line in import_lines
        )

        # 7. Insert
        lines.insert(insert_idx, indented_import + '\n')
        new_content = ''.join(lines)

        # 8. Validation
        new_content = self._validate_and_fix_syntax(new_content, mode=instruction.mode)

        first_line_msg = import_lines[0] if import_lines else ""

        return ModifyResult(
            success=True,
            new_content=new_content,
            message=f"Added import: {first_line_msg}",
            changes_made=[f"Added import: {first_line_msg}"],
            lines_added=len(import_lines),
        )
        
            
    def _replace_import(
        self,
        existing_content: str,
        instruction: ModifyInstruction
    ) -> ModifyResult:
        """
        Заменяет существующий импорт.

        Поддерживает ДВА легитимных формата вывода LLM без новых полей
        и хелперов:

        * **items-style** — только содержимое списка импорта (existing
          behavior, byte-for-byte preserved);
        * **full-statement** — ``from … import ( … )`` / ``import …``
          (заменяет ЦЕЛЫЙ import-узел, не приклеивается к строке элемента
          и не получает element indent).

        Гарантия: метод НИКОГДА не возвращает success=True с синтаксически
        сломанным содержимым.
        """
        from app.agents.feedback_handler import StagingErrorType

        replace_pattern = instruction.replace_pattern

        # 1. Очистка от markdown fences (```python ... ```)
        raw_code = instruction.code
        _fence_re = re.compile(r'^[ \t]*```[a-zA-Z0-9_+\-]*[ \t]*$')
        _raw_lines = raw_code.splitlines()
        _start = 0
        _end = len(_raw_lines)
        for _i, _ln in enumerate(_raw_lines):
            if not _ln.strip():
                continue
            if _fence_re.match(_ln):
                _start = _i + 1
                break
        for _i in range(len(_raw_lines) - 1, _start - 1, -1):
            if not _raw_lines[_i].strip():
                continue
            if _fence_re.match(_raw_lines[_i]):
                _end = _i
                break
        if _start > 0 or _end < len(_raw_lines):
            _stripped = '\n'.join(_raw_lines[_start:_end])
            if _stripped.strip():
                raw_code = _stripped

        # Dedent для удаления случайных отступов LLM, чтобы применить целевые
        new_import = textwrap.dedent(raw_code).strip()

        # === CLASSIFICATION: full-statement vs. items-style ===
        _first_non_empty_new = next(
            (ln.strip() for ln in new_import.splitlines() if ln.strip()), ''
        )
        is_full_statement = _first_non_empty_new.startswith(('from ', 'import '))

        if not replace_pattern:
            return ModifyResult(
                success=False,
                new_content=existing_content,
                message="replace_pattern required for REPLACE_IMPORT",
            )

        ts_parser = _get_tree_sitter_parser()
        if ts_parser is None:
            return ModifyResult(
                success=False,
                new_content=existing_content,
                message="Tree-sitter parser not available",
            )

        def _final_gate(nc: str, msg: str, added: int, removed: int) -> ModifyResult:
            _ok = self._validate_full_content(nc)
            _struct_ok = _ok and self._validate_structural_integrity(existing_content, nc)
            if not _ok or not _struct_ok:
                return ModifyResult(
                    success=False,
                    new_content=existing_content,
                    message="REPLACE_IMPORT produced invalid syntax",
                    error_type=StagingErrorType.SYNTAX_VALIDATION_FAILED,
                )
            return ModifyResult(
                success=True,
                new_content=nc,
                message=msg,
                changes_made=[msg],
                lines_added=added,
                lines_removed=removed,
            )

        try:
            lines = existing_content.splitlines(keepends=True)

            # === FULL-STATEMENT PATH ===
            if is_full_statement:
                # Deterministic validity precondition: fragment claims to be a
                # complete statement — parse or refuse outright.
                try:
                    ast.parse(new_import)
                except (SyntaxError, ValueError):
                    return ModifyResult(
                        success=False,
                        new_content=existing_content,
                        message="REPLACE_IMPORT produced invalid syntax",
                        error_type=StagingErrorType.SYNTAX_VALIDATION_FAILED,
                    )

                parse_result = ts_parser.parse(existing_content)
                _all_imports = list(
                    getattr(parse_result, 'parsed_imports', []) or []
                )
                _pat_nonempty_lines = [
                    ln.strip() for ln in replace_pattern.splitlines() if ln.strip()
                ]

                target_import = None

                # Priority 1: hint range covered by a single import node
                if instruction.replace_pattern_line is not None:
                    _hint_start = instruction.replace_pattern_line
                    _hint_end = (
                        instruction.replace_pattern_line_end
                        if instruction.replace_pattern_line_end is not None
                        else _hint_start
                    )
                    for _imp in _all_imports:
                        try:
                            _imp_start = _imp.span.start_line
                            _imp_end = _imp.span.end_line
                        except Exception:
                            continue
                        # end_line exclusive → hint_end < _imp_end
                        if _imp_start <= _hint_start and _hint_end < _imp_end:
                            target_import = _imp
                            break

                # Priority 2: text-based resolution
                if target_import is None and _pat_nonempty_lines:
                    _first_pat_line = _pat_nonempty_lines[0]
                    _candidates = []
                    for _imp in _all_imports:
                        _imp_text = getattr(_imp, 'text', '') or ''
                        if _first_pat_line in _imp_text:
                            _candidates.append(_imp)
                    if len(_candidates) > 1:
                        _narrowed = []
                        for _imp in _candidates:
                            _imp_text = getattr(_imp, 'text', '') or ''
                            if all(_p in _imp_text for _p in _pat_nonempty_lines):
                                _narrowed.append(_imp)
                        _candidates = _narrowed
                    if len(_candidates) > 1:
                        return ModifyResult(
                            success=False,
                            new_content=existing_content,
                            message="REPLACE_IMPORT: ambiguous import target",
                        )
                    if len(_candidates) == 1:
                        target_import = _candidates[0]

                if target_import is None:
                    return ModifyResult(
                        success=False,
                        new_content=existing_content,
                        message=f"Import matching pattern '{replace_pattern}' not found",
                    )

                try:
                    _node_start_0 = target_import.span.start_line - 1
                    _node_end_excl = target_import.span.end_line
                except Exception:
                    return ModifyResult(
                        success=False,
                        new_content=existing_content,
                        message=f"Import matching pattern '{replace_pattern}' not found",
                    )

                # Re-indent by the leading whitespace of the node's first line
                _first_src_line = (
                    lines[_node_start_0]
                    if 0 <= _node_start_0 < len(lines)
                    else ""
                )
                _first_line_indent_str = _first_src_line[
                    : len(_first_src_line) - len(_first_src_line.lstrip())
                ]

                _full_import_lines = new_import.splitlines()
                _reindented_full = '\n'.join(
                    (_first_line_indent_str + _ln) if _ln.strip() else _ln
                    for _ln in _full_import_lines
                )

                # Replace the WHOLE node — one new block, no element indent
                new_lines = (
                    lines[:_node_start_0]
                    + [_reindented_full + '\n']
                    + lines[_node_end_excl:]
                )
                msg = f"Replaced import matching '{replace_pattern}'"
                nc = ''.join(new_lines)
                nc = self._validate_and_fix_syntax(nc, mode=instruction.mode)

                _old_count = _node_end_excl - _node_start_0
                _new_count = len(_full_import_lines)
                return _final_gate(
                    nc, msg,
                    added=max(0, _new_count - _old_count),
                    removed=max(0, _old_count - _new_count),
                )

            # === ITEMS-STYLE PATH (byte-for-byte current behavior) ===
            # 2. LINE-HINT: пробуем найти паттерн по номеру строки ДО Tree-sitter
            if instruction.replace_pattern_line is not None:
                hint_result = self._try_pattern_at_line(
                    lines, replace_pattern,
                    instruction.replace_pattern_line,
                    instruction.replace_pattern_line_end,
                )
                if hint_result is not None:
                    hint_start, hint_end = hint_result
                    if not new_import:
                        new_lines = lines[:hint_start] + lines[hint_end:]
                        msg = f"Removed import matching '{replace_pattern}' (via line hint)"
                    else:
                        original_line = lines[hint_start] if hint_start < len(lines) else ""
                        original_indent_str = original_line[:len(original_line) - len(original_line.lstrip())]
                        new_import_lines = new_import.split('\n')
                        indented_new_import = '\n'.join(
                            original_indent_str + line if line.strip() else line
                            for line in new_import_lines
                        )
                        new_lines = lines[:hint_start] + [indented_new_import + '\n'] + lines[hint_end:]
                        msg = f"Replaced import matching '{replace_pattern}' (via line hint)"
                    nc = ''.join(new_lines)
                    nc = self._validate_and_fix_syntax(nc, mode=instruction.mode)
                    logger.info(
                        f"REPLACE_IMPORT: Line hint {instruction.replace_pattern_line}"
                        f"{'-' + str(instruction.replace_pattern_line_end) if instruction.replace_pattern_line_end else ''} "
                        f"matched, using direct replacement at lines {hint_start + 1}-{hint_end}"
                    )
                    return _final_gate(
                        nc, msg,
                        added=1 if new_import else 0,
                        removed=hint_end - hint_start,
                    )
                logger.debug(
                    f"REPLACE_IMPORT: Line hint {instruction.replace_pattern_line} did not match, "
                    f"falling back to text-first / Tree-sitter search"
                )

            # 3. text-first path — multiline patterns only
            if replace_pattern and '\n' in replace_pattern:
                _ml_start, _ml_end = self._find_multiline_match(
                    lines, replace_pattern, 0, len(lines)
                )
                if _ml_start is not None and _ml_end is not None:
                    if not new_import:
                        _fb_lines = lines[:_ml_start] + lines[_ml_end:]
                        _fb_msg = f"Removed import matching '{replace_pattern}'"
                    else:
                        _orig_line = lines[_ml_start] if _ml_start < len(lines) else ""
                        _orig_indent = _orig_line[:len(_orig_line) - len(_orig_line.lstrip())]
                        _new_import_lines = new_import.split('\n')
                        _indented = '\n'.join(
                            _orig_indent + _l if _l.strip() else _l
                            for _l in _new_import_lines
                        )
                        _fb_lines = lines[:_ml_start] + [_indented + '\n'] + lines[_ml_end:]
                        _fb_msg = f"Replaced import matching '{replace_pattern}'"
                    _fb_content = ''.join(_fb_lines)
                    _fb_content = self._validate_and_fix_syntax(_fb_content, mode=instruction.mode)
                    logger.info(
                        f"REPLACE_IMPORT: text-first multiline match at lines "
                        f"{_ml_start + 1}-{_ml_end}"
                    )
                    return _final_gate(
                        _fb_content, _fb_msg,
                        added=1 if new_import else 0,
                        removed=_ml_end - _ml_start,
                    )
                logger.debug(
                    "REPLACE_IMPORT: text-first multiline search found no match, "
                    "falling back to Tree-sitter"
                )

            # 4. Tree-sitter whole-node path (single-line imports / whole-import span)
            parse_result = ts_parser.parse(existing_content)
            target_import = None
            for imp in parse_result.parsed_imports:
                if replace_pattern in imp.text:
                    target_import = imp
                    break

            if not target_import:
                return ModifyResult(
                    success=False,
                    new_content=existing_content,
                    message=f"Import matching pattern '{replace_pattern}' not found",
                )

            start_idx = target_import.span.start_line - 1
            end_idx = target_import.span.end_line

            if not new_import:
                new_lines = lines[:start_idx] + lines[end_idx:]
                msg = f"Removed import matching '{replace_pattern}'"
            else:
                original_line = lines[start_idx] if start_idx < len(lines) else ""
                original_indent_str = original_line[:len(original_line) - len(original_line.lstrip())]

                new_import_lines = new_import.split('\n')
                indented_new_import = '\n'.join(
                    original_indent_str + line if line.strip() else line
                    for line in new_import_lines
                )

                new_lines = lines[:start_idx] + [indented_new_import + '\n'] + lines[end_idx:]
                msg = f"Replaced import matching '{replace_pattern}'"

            nc = ''.join(new_lines)
            nc = self._validate_and_fix_syntax(nc, mode=instruction.mode)

            return _final_gate(
                nc, msg,
                added=1 if new_import else 0,
                removed=end_idx - start_idx,
            )

        except Exception as e:
            logger.error(f"Import replacement failed: {e}")
            return ModifyResult(
                success=False,
                new_content=existing_content,
                message=f"Error replacing import: {e}",
            )
    
    def _reindent_if_needed(self, code: str, target_indent: int) -> str:
        """Checks if code starts with 0 indent. If so, shifts it to target_indent. Otherwise returns as is."""
        lines = code.splitlines(keepends=True)
        
        if not lines:
            return code
        
        # Find the first non-empty line
        first_non_empty_idx = None
        for i, line in enumerate(lines):
            if line.strip():
                first_non_empty_idx = i
                break
        
        if first_non_empty_idx is None:
            # All lines are empty
            return code
        
        first_line = lines[first_non_empty_idx]
        current_indent = len(first_line) - len(first_line.lstrip())
        
        # If indentation is 0, shift ALL lines by target_indent spaces
        if current_indent == 0:
            result_lines = []
            indent_str = ' ' * target_indent
            
            for line in lines:
                if line.strip():
                    # Prepend target_indent spaces
                    result_lines.append(indent_str + line)
                else:
                    # Keep empty lines as is
                    result_lines.append(line)
            
            return ''.join(result_lines)
        
        # If indentation > 0, return code exactly as is
        return code
    
    def _normalize_block_indentation(self, code: str, target_indent: int) -> str:
        """
        Normalizes code block indentation for insertion inside methods/functions.
        
        Uses a simple "shift" approach that preserves relative indentation structure:
        1. Find the minimum indentation among all non-empty lines
        2. Compute delta = target_indent - min_indent (the shift amount)
        3. Shift all lines by delta while preserving relative indentation
        
        This preserves the LLM's indentation structure (which is typically correct)
        and only adjusts the base level to match the target.
        
        Args:
            code: Code block to normalize (may have wrong base indentation)
            target_indent: Target indentation level in spaces (e.g., 8 for method body)
            
        Returns:
            Code with correct indentation
        """
        # Step 1: If code is empty/whitespace-only, return unchanged
        if not code or not code.strip():
            return code
        
        # Step 2: Expand tabs to 4 spaces for consistency
        code = code.expandtabs(4)
        
        # Step 3: Split into lines
        lines = code.splitlines()
        
        # Step 4: Find minimum indentation among non-empty lines
        min_indent = None
        for line in lines:
            if line.strip():  # Non-empty line
                current_indent = len(line) - len(line.lstrip())
                if min_indent is None or current_indent < min_indent:
                    min_indent = current_indent
        
        # If no non-empty lines found, return code unchanged
        if min_indent is None:
            min_indent = 0
        
        # Step 4b: Consistency guard — detect wildly inconsistent internal indentation
        # If the LLM generated code with broken relative indentation (e.g., first line
        # at 0 indent, continuations at 12 indent), a uniform shift would preserve and
        # amplify the broken structure.  In such cases, skip normalization entirely and
        # let tree-sitter validation catch the real problem.
        non_empty_indents = [len(l) - len(l.lstrip()) for l in lines if l.strip()]
        if len(non_empty_indents) >= 2:
            max_indent = max(non_empty_indents)
            indent_range = max_indent - min_indent
            first_indent = non_empty_indents[0]
            # Heuristic: if the first non-empty line is at min_indent but other lines
            # are more than 3 nesting levels deeper (>12 spaces), the block is internally
            # inconsistent.  Don't corrupt it further with a uniform shift.
            if indent_range > 12 and first_indent == min_indent:
                logger.debug(
                    f"_normalize_block_indentation: skipping — inconsistent internal "
                    f"indent (range={indent_range}, min={min_indent}, max={max_indent})"
                )
                return code
        
        # Step 5: Compute delta (shift amount)
        delta = target_indent - min_indent
        
        # Step 6: If delta is 0, indentation is already correct
        if delta == 0:
            return code
        
        # Step 7: Build result_lines with shifted indentation
        result_lines = []
        for line in lines:
            if not line.strip():
                # Blank line - append empty string
                result_lines.append('')
            else:
                # Non-empty line - compute new indentation
                current_indent = len(line) - len(line.lstrip())
                new_indent = max(0, current_indent + delta)
                result_lines.append(' ' * new_indent + line.lstrip())
        
        # Step 8: Return joined result
        return '\n'.join(result_lines)
    
    
    def _patch_method(
        self,
        existing_content: str,
        instruction: ModifyInstruction
    ) -> ModifyResult:
        """
        Вставляет код внутрь существующего метода.

        УЛУЧШЕНО: Робастный поиск якорей (игнорирует пробелы, предпочитает точное
        совпадение) + приоритетная проверка хинта `REPLACE_PATTERN_LINE`
        (`_try_pattern_at_line`) ДО стандартного пайплайна. При валидном хинте
        `_find_statement_node`/`find_best_match` НЕ вызываются.
        """
        target_class = instruction.target_class
        # FIX: Sanitize method name
        target_method = instruction.target_method.strip().rstrip('()') if instruction.target_method else None
        code = instruction.code
        insert_after = instruction.insert_after
        insert_before = instruction.insert_before

        if not target_method:
            return ModifyResult(
                success=False,
                new_content=existing_content,
                message="target_method required for PATCH_METHOD",
            )

        lines = existing_content.splitlines(keepends=True)

        ts_parser = _get_tree_sitter_parser()
        if ts_parser is None:
            return ModifyResult(
                success=False,
                new_content=existing_content,
                message="Tree-sitter parser not available",
            )

        parse_result = ts_parser.parse(existing_content)

        if target_class:
            method_info = parse_result.get_method(target_class, target_method)
            if method_info is None:
                if parse_result.get_class(target_class) is None:
                    return ModifyResult(
                        success=False,
                        new_content=existing_content,
                        message=f"Class '{target_class}' not found",
                    )
                return ModifyResult(
                    success=False,
                    new_content=existing_content,
                    message=f"Method '{target_method}' not found in class '{target_class}'",
                )
        else:
            method_info = parse_result.get_function(target_method)
            if method_info is None:
                return ModifyResult(
                    success=False,
                    new_content=existing_content,
                    message=f"Function '{target_method}' not found",
                )

        method_start = method_info.span.start_line - 1
        method_end = method_info.span.end_line

    # ═══════════════════════════════════════════════════════════════════
    # 🔍 DIAGNOSTIC: Tree-sitter span vs. target pattern (read-only) ()
    # ═══════════════════════════════════════════════════════════════════
        try:
            _diag_pattern = (insert_before or insert_after or "").strip()
            _diag_target = f"{target_class}.{target_method}" if target_class else target_method
            _diag_total_lines = len(lines)
            _diag_span_size = method_end - method_start

            print(f"\n{'─'*70}")
            print(f"🔍 [DIAG-PATCH] target='{_diag_target}'")
            print(f"   Tree-sitter span: lines [{method_start + 1} .. {method_end}] "
                f"({_diag_span_size} lines)")
            print(f"   File total lines: {_diag_total_lines}")
            print(f"   has_errors inside: {method_info.has_errors}")
            print(f"   body_start_line:   {method_info.body_start_line}")

            if _diag_pattern:

                # Косметика диагностики: для многострочных паттернов проверяем
                # только stripped-первую-строку (иначе печатается ложное
                # «PATTERN NOT FOUND ANYWHERE IN FILE!»).
                _diag_pattern = next(
                    (seg.strip() for seg in _diag_pattern.splitlines() if seg.strip()),
                    _diag_pattern,
                )
                _diag_method_lines = lines[method_start:method_end]
                _diag_in_span = any(_diag_pattern in l for l in _diag_method_lines)
                _diag_in_file = any(_diag_pattern in l for l in lines)

                print(f"   Search pattern:   {_diag_pattern!r}")
                print(f"   → in method span: {'✅ YES' if _diag_in_span else '❌ NO'}")
                print(f"   → in full file:   {'✅ YES' if _diag_in_file else '❌ NO'}")

                if _diag_in_file and not _diag_in_span:
                    print(f"\n   ⚠️  PATTERN OUTSIDE TREE-SITTER SPAN!")
                    print(f"   Tree-sitter закрыл функцию на строке {method_end}, "
                        f"но паттерн находится дальше:")
                    for _i, _line in enumerate(lines):
                        if _diag_pattern in _line:
                            _in_marker = "IN span" if method_start <= _i < method_end else "OUTSIDE"
                            print(f"     Line {_i + 1:5d} [{_in_marker:>8s}]: "
                                f"{_line.rstrip()[:100]!r}")

                    if method_end <= _diag_total_lines:
                        print(f"\n   📍 At span boundary (line {method_end}):")
                        for _b in range(max(0, method_end - 2),
                                        min(_diag_total_lines, method_end + 3)):
                            _marker = "← SPAN END" if _b == method_end - 1 else ""
                            _indent = len(lines[_b]) - len(lines[_b].lstrip())
                            print(f"     {_b + 1:5d} [indent={_indent:2d}]: "
                                f"{lines[_b].rstrip()[:80]!r}  {_marker}")

                elif not _diag_in_file:
                    print(f"\n   🔴 PATTERN NOT FOUND ANYWHERE IN FILE!")
                    print(f"   Previous REPLACE_IN_METHOD block likely deleted it.")
                    _similar = [(i, l.rstrip()) for i, l in enumerate(lines)
                                if 'elif choice' in l or 'elif ' in l]
                    if _similar:
                        print(f"   Similar 'elif' lines in file:")
                        for _i, _l in _similar[:8]:
                            print(f"     Line {_i + 1:5d}: {_l[:100]!r}")
                else:
                    print(f"\n   ℹ️  Pattern IS in span. "
                        f"If staging fails, check find_best_match() logic.")
            else:
                print(f"   (no insert_before/insert_after — insertion at end of method)")

            print(f"{'─'*70}\n")
        except Exception as _diag_err:
            print(f"⚠️ [DIAG-PATCH] Diagnostic failed: {_diag_err}")
        # ═══════════════════════════════════════════════════════════════════

        # Получаем строки метода
        method_lines = lines[method_start:method_end]

        # === IDEMPOTENCY CHECK: Only for blind inserts (no anchor specified) ===
        if not insert_after and not insert_before:
            code_lines = [l.strip() for l in code.strip().splitlines() if l.strip()]
            method_lines_stripped = [l.strip() for l in method_lines]

            if code_lines:
                first_code_line = code_lines[0]
                match_start_offset = None
                for i, method_line in enumerate(method_lines_stripped):
                    if first_code_line == method_line:
                        # Found potential match - verify consecutive lines match
                        match_count = 0
                        for j, code_line in enumerate(code_lines):
                            if i + j < len(method_lines_stripped):
                                if code_line == method_lines_stripped[i + j]:
                                    match_count += 1
                                else:
                                    break
                            else:
                                break

                        if match_count == len(code_lines):
                            match_start_offset = i
                            break

                if match_start_offset is not None:
                    replace_start = method_start + match_start_offset
                    replace_end = replace_start + len(code_lines)

                    # Expand compound block if the matched block is a compound statement
                    replace_start, replace_end = self._expand_compound_block_python(
                        lines, replace_start, replace_end, method_end
                    )

                    matched_line = lines[replace_start]
                    _matched_expanded = matched_line.expandtabs(4)
                    body_indent = len(_matched_expanded) - len(_matched_expanded.lstrip(' '))

                    _BLOCK_HEADER_PREFIXES_IDEM = (
                        'if ', 'for ', 'while ', 'with ', 'try:', 'def ', 'class ',
                        'async def ', 'async for ', 'async with ', 'match ',
                    )
                    _matched_stripped = matched_line.strip()
                    _matched_is_block_header = (
                        _matched_stripped.endswith(':') and
                        any(
                            _matched_stripped == kw or _matched_stripped.startswith(kw)
                            for kw in _BLOCK_HEADER_PREFIXES_IDEM
                        )
                    )
                    _idem_code_first_stripped = next(
                        (ln.strip() for ln in code.splitlines() if ln.strip()), ''
                    )
                    _idem_code_first_is_block_header = (
                        _idem_code_first_stripped.endswith(':') and
                        any(
                            _idem_code_first_stripped == kw or _idem_code_first_stripped.startswith(kw)
                            for kw in _BLOCK_HEADER_PREFIXES_IDEM
                        )
                    )
                    _idem_match_is_single_line = (replace_end - replace_start) <= 1
                    if (
                        _matched_is_block_header and
                        _idem_match_is_single_line and
                        not _idem_code_first_is_block_header
                    ):
                        body_indent += 4
                        logger.debug(
                            f"_patch_method idempotency: matched_line is block-header, "
                            f"code omits header → body_indent+4={body_indent}"
                        )

                    _method_text_for_idem = ''.join(lines[method_start:method_end])
                    formatted_code = self._normalize_block_for_insertion(
                        code, body_indent, mode='replace', method_text=_method_text_for_idem
                    )
                    _idem_syntax_ok = self._validate_full_content(
                        ''.join(lines[:replace_start] + [formatted_code + '\n'] + lines[replace_end:])
                    )
                    if not _idem_syntax_ok:
                        formatted_code = code

                    new_lines = lines[:replace_start] + [formatted_code + '\n'] + lines[replace_end:]
                    new_content = ''.join(new_lines)

                    target_name = f"{target_class}.{target_method}" if target_class else target_method

                    return ModifyResult(
                        success=True,
                        new_content=new_content,
                        message=f"Replaced {replace_end - replace_start} lines in method '{target_name}'",
                        changes_made=[f"Replaced lines {replace_start + 1}-{replace_end} in {target_name}"],
                    )
        # === END IDEMPOTENCY CHECK ===

        # Get method body indent using Tree-sitter when possible
        # body_base_indent removal as per Plan V14

        insert_line_offset = None
        context_line_for_indent = None
        node_info = None
        _hint_line_in_method: Optional[int] = None  # offset inside method for container indent
        _is_multiline_match = False  # NEW: marks multiline text-search match (skip container calc)

        # Helper to find robust match
        def find_best_match(
            pattern: str,
            lines: List[str],
        ) -> Tuple[Optional[int], Optional[int], Optional[str]]:
            """Find the best matching block for a pattern within ``lines``.

            Returns ``(start_idx, end_idx_exclusive, matched_line)``.

            Multiline patterns (>= 2 non-empty lines) use a sequential search
            that never treats a blank file line as a match for a non-empty
            pattern line; three passes are tried per line: exact equality,
            normalized substring, then loose substring. Single-line patterns
            keep the previous three-pass strategy (exact → normalized
            substring → loose). Ambiguous matches return ``(None, None, None)``.
            """
            if not pattern:
                return None, None, None

            pattern_lines = [ln.strip() for ln in pattern.splitlines() if ln.strip()]
            if not pattern_lines:
                return None, None, None

            # === Multiline mode: >= 2 non-empty pattern lines ===
            if len(pattern_lines) >= 2:
                multiline_matches: List[Tuple[int, int, str]] = []
                n = len(lines)
                first_pl = pattern_lines[0]
                first_pl_norm = ' '.join(first_pl.split())

                for i, line in enumerate(lines):
                    line_stripped = line.strip()
                    # First line: (a) exact, (b) normalized substring, (c) loose substring
                    matched_first = (
                        line_stripped == first_pl
                        or (first_pl_norm and first_pl_norm in ' '.join(line.split()))
                        or (first_pl and first_pl in line)
                    )
                    if not matched_first:
                        continue

                    file_idx = i + 1
                    ok = True
                    for pline in pattern_lines[1:]:
                        # Skip blank file lines — an empty file line must NEVER
                        # match a non-empty pattern line.
                        while file_idx < n and not lines[file_idx].strip():
                            file_idx += 1
                        if file_idx >= n:
                            ok = False
                            break
                        src_line = lines[file_idx]
                        src_stripped = src_line.strip()
                        src_norm = ' '.join(src_line.split())
                        pline_norm = ' '.join(pline.split())
                        if src_stripped == pline:
                            pass  # (a) exact
                        elif pline_norm and pline_norm in src_norm:
                            pass  # (b) normalized substring
                        elif pline and pline in src_line:
                            pass  # (c) loose substring
                        else:
                            ok = False
                            break
                        file_idx += 1

                    if ok:
                        multiline_matches.append((i, file_idx, lines[i]))

                if len(multiline_matches) == 1:
                    return multiline_matches[0]
                elif len(multiline_matches) > 1:
                    logger.warning(
                        f"find_best_match: Ambiguous multiline anchor '{pattern[:40]}' "
                        f"found {len(multiline_matches)} matches. "
                        f"Returning no match to prevent wrong insertion."
                    )
                    return None, None, None
                return None, None, None

            # === Single-line mode ===
            pattern_stripped = pattern_lines[0]

            # Pass 1: Exact match of stripped content
            exact_matches: List[Tuple[int, int, str]] = []
            for i, line in enumerate(lines):
                if line.strip() == pattern_stripped:
                    exact_matches.append((i, i + 1, line))

            if len(exact_matches) == 1:
                return exact_matches[0]
            elif len(exact_matches) > 1:
                logger.warning(
                    f"find_best_match: Ambiguous anchor '{pattern[:40]}' "
                    f"found {len(exact_matches)} exact matches. "
                    f"Returning no match to prevent wrong insertion."
                )
                return None, None, None

            # Pass 2: Substring match (robust to spacing)
            substring_matches: List[Tuple[int, int, str]] = []
            pattern_norm = ' '.join(pattern.split())
            for i, line in enumerate(lines):
                # Normalize spaces to single space for comparison
                line_norm = ' '.join(line.split())
                if pattern_norm in line_norm:
                    substring_matches.append((i, i + 1, line))

            if len(substring_matches) == 1:
                return substring_matches[0]
            elif len(substring_matches) > 1:
                logger.warning(
                    f"find_best_match: Ambiguous substring anchor '{pattern[:40]}' "
                    f"found {len(substring_matches)} matches. "
                    f"Returning no match to prevent wrong insertion."
                )
                return None, None, None

            # Pass 3: Fallback loose substring
            loose_matches: List[Tuple[int, int, str]] = []
            for i, line in enumerate(lines):
                if pattern_stripped in line:
                    loose_matches.append((i, i + 1, line))

            if len(loose_matches) == 1:
                return loose_matches[0]
            elif len(loose_matches) > 1:
                logger.warning(
                    f"find_best_match: Ambiguous loose anchor '{pattern[:40]}' "
                    f"found {len(loose_matches)} matches. "
                    f"Returning no match to prevent wrong insertion."
                )
                return None, None, None

            return None, None, None

        # 1. Determine insertion point
        method_text = ''.join(method_lines)

        if insert_after:
            # ⭐ PRIORITY: check anchor line hint from AI (D-scope)
            hint_result = None
            if instruction.replace_pattern_line is not None:
                hint_result = self._try_pattern_at_line(
                    lines, insert_after,
                    instruction.replace_pattern_line,
                    instruction.replace_pattern_line_end,
                )
                if hint_result is not None:
                    _hs, _he = hint_result
                    if _hs < method_start or _he > method_end:
                        logger.debug(
                            f"PATCH_METHOD: line hint {instruction.replace_pattern_line} "
                            f"outside method bounds [{method_start}:{method_end}], ignored"
                        )
                        hint_result = None
            if hint_result is not None:
                _hs, _he = hint_result
                insert_line_offset = _he - method_start
                context_line_for_indent = lines[_hs]
                node_info = None
                _hint_line_in_method = _hs - method_start
                # Multiline hint range (e.g. `if …:` together with its full body)
                # marks the insertion as "after the closing line of a multiline
                # construct" — the same flag the text-search path sets itself.
                # Downstream this skips the extra "+4 per block-header" container
                # calc so the inserted code keeps the sibling-level indent of the
                # anchor (e.g. 8) instead of diving into the body indent (e.g. 12).
                _is_multiline_match = (_he - _hs) > 1
                logger.info(
                    f"PATCH_METHOD: Line hint {instruction.replace_pattern_line} matched "
                    f"for insert_after at lines {_hs + 1}-{_he}"
                )
            else:
                if instruction.replace_pattern_line is not None:
                    logger.debug(
                        f"PATCH_METHOD: line hint {instruction.replace_pattern_line} "
                        f"did not match for insert_after, falling back to standard search"
                    )
                # Try Tree-sitter first
                node_info, line_offset, matched_line = self._find_statement_node(
                    method_text, insert_after, lines, method_lines, method_start
                )

                if node_info:
                    insert_line_offset = line_offset + 1

                    # NEW: end_line-aware insertion offset — for a multiline node
                    # (if/for/try block, multi-line list/dict/call literal) place
                    # the generated code AFTER the statement's closing line, not
                    # between its header and body.
                    if (
                        isinstance(node_info.get('end_line'), int)
                        and node_info.get('end_line') > line_offset
                    ):
                        insert_line_offset = node_info.get('end_line') + 1
                        _is_multiline_match = True
                    context_line_for_indent = matched_line

                else:
                    # Unified text-search path: find_best_match handles BOTH
                    # single-line and multi-line patterns; it returns
                    # (start_idx, end_idx, matched_line) with end_idx EXCLUSIVE.
                    _start_idx, _end_idx, _match_line = find_best_match(insert_after, method_lines)
                    if _start_idx is not None:
                        _abs_start = method_start + _start_idx
                        _abs_end = method_start + _end_idx
                        _exp_s, _exp_e = self._expand_multiline_block(
                            lines, _abs_start, _abs_end, method_end
                        )
                        insert_line_offset = _exp_e - method_start
                        context_line_for_indent = _match_line
                        _is_multiline_match = (_exp_e - _exp_s) > 1
                    else:
                        # Distinguish between "not found" and "ambiguous"
                        _pat_lines_u = [ln.strip() for ln in (insert_after or "").splitlines() if ln.strip()]
                        if len(_pat_lines_u) >= 2:
                            _first_line_u = _pat_lines_u[0]
                            count = sum(1 for line in method_lines if _first_line_u in line)
                        else:
                            count = sum(1 for line in method_lines if insert_after in line)
                        if count > 1:
                            return ModifyResult(
                                success=False,
                                new_content=existing_content,
                                message=f"Ambiguous replace_pattern: Anchor '{insert_after[:40]}' has {count} occurrences found in method '{target_method}'",
                            )
                        return ModifyResult(
                            success=False,
                            new_content=existing_content,
                            message=f"Pattern '{insert_after}' not found in method '{target_method}'",
                        )

        elif insert_before:
            # ⭐ PRIORITY: check anchor line hint from AI (D-scope)
            hint_result = None
            if instruction.replace_pattern_line is not None:
                hint_result = self._try_pattern_at_line(
                    lines, insert_before,
                    instruction.replace_pattern_line,
                    instruction.replace_pattern_line_end,
                )
                if hint_result is not None:
                    _hs, _he = hint_result
                    if _hs < method_start or _he > method_end:
                        logger.debug(
                            f"PATCH_METHOD: line hint {instruction.replace_pattern_line} "
                            f"outside method bounds [{method_start}:{method_end}], ignored"
                        )
                        hint_result = None
            if hint_result is not None:
                _hs, _he = hint_result
                insert_line_offset = _hs - method_start
                context_line_for_indent = lines[_hs]
                node_info = None
                _hint_line_in_method = _hs - method_start
                logger.info(
                    f"PATCH_METHOD: Line hint {instruction.replace_pattern_line} matched "
                    f"for insert_before at lines {_hs + 1}-{_he}"
                )
            else:
                if instruction.replace_pattern_line is not None:
                    logger.debug(
                        f"PATCH_METHOD: line hint {instruction.replace_pattern_line} "
                        f"did not match for insert_before, falling back to standard search"
                    )
                # Try Tree-sitter first
                node_info, line_offset, matched_line = self._find_statement_node(
                    method_text, insert_before, lines, method_lines, method_start
                )

                if node_info:
                    insert_line_offset = line_offset
                    context_line_for_indent = matched_line

                else:
                    # Unified text-search path: find_best_match handles BOTH
                    # single-line and multi-line patterns; it returns
                    # (start_idx, end_idx, matched_line) with end_idx EXCLUSIVE.
                    _start_idx_b, _end_idx_b, _match_line_b = find_best_match(insert_before, method_lines)
                    if _start_idx_b is not None:
                        _abs_start_b = method_start + _start_idx_b
                        _abs_end_b = method_start + _end_idx_b
                        _exp_s_b, _exp_e_b = self._expand_multiline_block(
                            lines, _abs_start_b, _abs_end_b, method_end
                        )
                        insert_line_offset = _exp_s_b - method_start
                        context_line_for_indent = _match_line_b
                        _is_multiline_match = (_exp_e_b - _exp_s_b) > 1
                    else:
                        # Distinguish between "not found" and "ambiguous"
                        _pat_lines_u_b = [ln.strip() for ln in (insert_before or "").splitlines() if ln.strip()]
                        if len(_pat_lines_u_b) >= 2:
                            _first_line_u_b = _pat_lines_u_b[0]
                            count_b = sum(1 for line in method_lines if _first_line_u_b in line)
                        else:
                            count_b = sum(1 for line in method_lines if insert_before in line)
                        if count_b > 1:
                            return ModifyResult(
                                success=False,
                                new_content=existing_content,
                                message=f"Ambiguous replace_pattern: Anchor '{insert_before[:40]}' has {count_b} occurrences found in method '{target_method}'",
                            )
                        return ModifyResult(
                            success=False,
                            new_content=existing_content,
                            message=f"Pattern '{insert_before}' not found in method '{target_method}'",
                        )

        else:
            # Default: before first return or at end
            last_return_offset = None
            last_return_line = None

            for i, line in enumerate(method_lines):
                stripped = line.strip()
                if stripped.startswith('return ') or stripped == 'return':
                    last_return_offset = i
                    last_return_line = line

            if last_return_offset is not None:
                insert_line_offset = last_return_offset
                context_line_for_indent = last_return_line
            else:
                insert_line_offset = len(method_lines)
                for line in reversed(method_lines):
                    if line.strip():
                        context_line_for_indent = line
                        break

        # --- Вычисление body_indent через контейнер-блок (новая логика) ---
        # _resolve_insertion_indent_python НЕ вызывается (помечен deprecated).
        active_anchor = insert_after if insert_after else (insert_before if insert_before else None)
        active_mode = 'after' if insert_after else ('before' if insert_before else 'replace')

        body_indent = 0

        if _is_multiline_match and context_line_for_indent and context_line_for_indent.strip():
            _ctx_exp_ml = context_line_for_indent.expandtabs(4)
            body_indent = len(_ctx_exp_ml) - len(_ctx_exp_ml.lstrip(' '))
            logger.debug(
                f"_patch_method: multiline-match body_indent={body_indent} "
                f"(anchor={active_anchor!r}, mode={active_mode})"
            )
        elif active_anchor and active_anchor.strip():
            _ctx_exp = context_line_for_indent.expandtabs(4) if context_line_for_indent else ''
            body_indent = len(_ctx_exp) - len(_ctx_exp.lstrip(' '))
            logger.debug(
                f"_patch_method: anchor body_indent={body_indent} "
                f"(anchor={active_anchor!r}, mode={active_mode})"
            )
        if active_anchor and active_anchor.strip() and not _is_multiline_match:
            # Основной путь: Tree-sitter ищет контейнер в точке вставки
            _container_indent = self._find_container_indent_at_insertion(
                method_text=method_text,
                anchor_line=active_anchor,
                insert_after=bool(insert_after),
                global_offset=method_start,
                hint_line_idx=_hint_line_in_method,
            )
            if _container_indent is not None:
                body_indent = _container_indent
                logger.debug(
                    f"_patch_method: container-derived body_indent={body_indent} "
                    f"(anchor={active_anchor!r}, mode={active_mode})"
                )
            else:
                # Текстовый fallback: отступ из context_line_for_indent
                if context_line_for_indent and context_line_for_indent.strip():
                    _ctx_exp = context_line_for_indent.expandtabs(4)
                    body_indent = len(_ctx_exp) - len(_ctx_exp.lstrip(' '))
                    # Для insert_after: если context_line — clause/block-header, добавить +4
                    if insert_after:
                        _ctx_stripped = context_line_for_indent.strip()
                        _CLAUSE_BLOCK_HDRS = (
                            'else:', 'finally:', 'elif ', 'except:', 'except ',
                            'if ', 'for ', 'while ', 'with ', 'try:', 'def ',
                            'class ', 'async def ', 'async for ', 'async with ',
                        )
                        if (_ctx_stripped.endswith(':') and
                                any(_ctx_stripped == kw or _ctx_stripped.startswith(kw)
                                    for kw in _CLAUSE_BLOCK_HDRS)):
                            body_indent += 4
                            logger.debug(
                                f"_patch_method: text-fallback +4 for block-header "
                                f"context_line={context_line_for_indent.rstrip()!r}"
                            )
                    logger.debug(
                        f"_patch_method: text-fallback body_indent={body_indent} "
                        f"(context_line={context_line_for_indent.rstrip()!r})"
                    )

        else:
            # Default (нет anchor): отступ из context_line_for_indent.
            # Если context_line_for_indent is None — ищем первую непустую строку тела метода.
            if context_line_for_indent and context_line_for_indent.strip():
                body_indent = (
                    len(context_line_for_indent.expandtabs(4))
                    - len(context_line_for_indent.expandtabs(4).lstrip(' '))
                )
            else:
                # Fallback: сканируем строки метода, пропускаем def-строку и пустые,
                # берём отступ первой строки тела метода.
                _found_body_indent = None
                _skip_def = True
                for _ml in method_lines:
                    _ml_stripped = _ml.strip()
                    if not _ml_stripped:
                        continue
                    if _skip_def and (_ml_stripped.startswith('def ') or _ml_stripped.startswith('async def ')):
                        _skip_def = False
                        continue
                    _skip_def = False
                    _ml_exp = _ml.expandtabs(4)
                    _found_body_indent = len(_ml_exp) - len(_ml_exp.lstrip(' '))
                    break
                if _found_body_indent is not None:
                    body_indent = _found_body_indent
                # Если тело метода пустое — body_indent остаётся 0 (pass-метод), это корректно.
            logger.debug(
                f"_patch_method: no-anchor body_indent={body_indent} "
                f"context_line={repr(context_line_for_indent) if context_line_for_indent else 'None'}"
            )

        formatted_code = self._normalize_block_for_insertion(
            code,
            body_indent,
            file_path=None,
            method_text=method_text,
            anchor=active_anchor,
            mode=active_mode,
            target_class=target_class,
            target_method=target_method,
        )

        # 4. Calculate absolute position
        absolute_insert_line = method_start + insert_line_offset

        # Add spacing
        prefix = ''
        if absolute_insert_line > 0 and absolute_insert_line <= len(lines):
            prev_line = lines[absolute_insert_line - 1]
            if prev_line.strip():
                prefix = '\n'

        # Insert
        insert_content = prefix + formatted_code + '\n'
        lines.insert(absolute_insert_line, insert_content)
        new_content = ''.join(lines)

        # Full-file validation + structural-integrity check + non-destructive fallback
        emitted_code = formatted_code
        _syntax_ok = self._validate_full_content(new_content, file_path=None)
        _struct_ok = _syntax_ok and self._validate_structural_integrity(existing_content, new_content)
        if not _syntax_ok or not _struct_ok:
            reason = "syntax" if not _syntax_ok else "structural integrity"
            # Получить конкретное сообщение ошибки ast.parse для терминала
            _ast_error_msg = ''
            if not _syntax_ok:
                try:
                    ast.parse(new_content)
                except SyntaxError as _se:
                    _ast_error_msg = f"SyntaxError: {_se.msg} (line {_se.lineno})"
                except Exception as _e:
                    _ast_error_msg = f"{type(_e).__name__}: {_e}"
            print(
                f"\033[33m[NORMALIZE PATCH_METHOD]\033[0m "
                f"ast.parse нашёл ошибку после нормализации — "
                f"возвращён оригинальный код LLM. "
                f"Причина: {reason}. "
                + (f"Ошибка: {_ast_error_msg}" if _ast_error_msg else "")
            )
            logger.debug(
                f"_patch_method: full-file {reason} validation failed, "
                f"falling back to original un-normalized block"
            )
            insert_content = prefix + code + '\n'
            lines = existing_content.splitlines(keepends=True)
            lines.insert(absolute_insert_line, insert_content)
            new_content = ''.join(lines)
            emitted_code = code

            if not self._validate_full_content(new_content, file_path=None):
                _patched_target = f"{target_class}.{target_method}" if target_class else target_method
                _anchor_preview = (insert_after or insert_before or '')[:40]
                logger.warning(
                    f"PATCH_METHOD: raw fallback for target '{_patched_target}' "
                    f"(anchor '{_anchor_preview}') is still invalid — refusing the change"
                )
                return ModifyResult(
                    success=False,
                    new_content=existing_content,
                    message=(
                        f"PATCH_METHOD: raw fallback for target '{_patched_target}' "
                        f"(anchor '{_anchor_preview}') is still invalid — refusing the change"
                    ),
                )

        # Store inserted block info for SyntaxChecker
        FileModifier._last_inserted_block = {
            "start_line": absolute_insert_line,
            "end_line": absolute_insert_line + len(emitted_code.splitlines()),
            "code": emitted_code,
            "target_indent": body_indent
        }

        added_lines = len(emitted_code.splitlines())
        target_name = f"{target_class}.{target_method}" if target_class else target_method

        return ModifyResult(
            success=True,
            new_content=new_content,
            message=f"Patched method '{target_name}' at line {absolute_insert_line + 1}",
            changes_made=[f"Inserted {added_lines} lines into {target_name}"],
            lines_added=added_lines,
        )
    
    
    def _get_precise_indent(self, content: str, line_index: int) -> int:
        """Calculates precise indent for insertion after a specific line using AST analysis."""
        # 1. Get Tree-sitter parser. If unavailable, fallback to text heuristic
        parser = _get_tree_sitter_parser()
        
        if parser is None:
            # Fallback: text-based heuristic
            if line_index < 0 or line_index >= len(content.splitlines()):
                return 0
            
            lines = content.splitlines()
            line = lines[line_index]
            line_indent = len(line) - len(line.lstrip())
            
            # If line ends with ':', add default indent
            if line.rstrip().endswith(':'):
                return line_indent + self.default_indent
            
            return line_indent
        
        try:
            # 2. Parse content
            parse_result = parser.parse(content)
            
            if not parse_result.root_node:
                # Fallback logic...
                if line_index < 0 or line_index >= len(content.splitlines()):
                    return 0
                lines = content.splitlines()
                line = lines[line_index]
                line_indent = len(line) - len(line.lstrip())
                if line.rstrip().endswith(':'):
                    return line_indent + self.default_indent
                return line_indent
            
            # 3. Find the AST node at line_index using descendant_for_point_range
            # FIX: Use the actual indentation column to find the statement, not column 0
            if line_index < 0 or line_index >= len(content.splitlines()):
                return 0
                
            line_for_node = content.splitlines()[line_index]
            col_offset = len(line_for_node) - len(line_for_node.lstrip())
            target_point = (line_index, col_offset)
            
            # Find node at this position
            node = parse_result.root_node.descendant_for_point_range(target_point, target_point)
            
            if node is None:
                # Fallback logic...
                if line_index < 0 or line_index >= len(content.splitlines()):
                    return 0
                lines = content.splitlines()
                line = lines[line_index]
                if line.rstrip().endswith(':'):
                    return col_offset + self.default_indent
                return col_offset
            
            # 4. Traverse up from leaf node to find significant statement node
            BLOCK_OPENERS = {
                'class_definition',
                'function_definition',
                'if_statement',
                'for_statement',
                'while_statement',
                'with_statement',
                'try_statement',
                'match_statement',
                'elif_clause',
                'else_clause',
                'except_clause',
                'finally_clause',
                'case_clause',
            }
            
            DATA_STRUCTURES = {
                'dictionary',
                'list',
                'set',
                'tuple',
            }
            
            current = node
            while current is not None:
                # 5. Check if node type is in BLOCK_OPENERS and starts on line_index
                if current.type in BLOCK_OPENERS:
                    if current.start_point[0] == line_index:
                        node_indent = current.start_point[1]
                        return node_indent + self.default_indent
                
                # 6. Check if node type is in DATA_STRUCTURES and starts on line_index
                if current.type in DATA_STRUCTURES:
                    if current.start_point[0] == line_index:
                        node_indent = current.start_point[1]
                        return node_indent + self.default_indent
                
                current = current.parent
            
            # 7. Otherwise, return the line's current indentation
            return col_offset
            
        except Exception as e:
            # Error handling: catch generic Exception, log debug, fallback to simple text-based indent
            logger.debug(f"_get_precise_indent failed: {e}")
            
            if line_index < 0 or line_index >= len(content.splitlines()):
                return 0
            
            lines = content.splitlines()
            line = lines[line_index]
            return len(line) - len(line.lstrip())
    
    
    def _get_method_body_indent(self, method_info: Any, lines: List[str], method_start: int) -> int:
        """Determines the actual indent of method body using Tree-sitter or fallback to heuristic."""
        try:
            parser = _get_tree_sitter_parser()
            if parser and hasattr(method_info, 'body_start_line'):
                body_line_idx = method_info.body_start_line - 1
                if body_line_idx < len(lines):
                    line = lines[body_line_idx]
                    stripped = line.strip()
                    if stripped and not stripped.startswith(('"""', "'''")):
                        return len(line) - len(line.lstrip())
        except Exception as e:
            logger.debug(f"Tree-sitter body indent detection failed: {e}")
        
        # Fallback 1: Use method indent + default
        fallback_indent = method_info.indent + self.default_indent
        
        # Fallback 2: Find first non-empty line after method definition
        for i in range(method_start + 1, min(method_start + 10, len(lines))):
            line = lines[i]
            stripped = line.strip()
            if stripped and not stripped.startswith(('"""', "'''")):
                return len(line) - len(line.lstrip())
        
        # Default: Return fallback indent
        return fallback_indent
    
    
    def _is_block_statement(self, node_type: str) -> bool:
        """Checks if a Tree-sitter node type represents a block statement (if/for/while/with/try)."""
        block_types = {
            'if_statement',
            'for_statement',
            'while_statement',
            'with_statement',
            'try_statement',
            'match_statement'
        }
        
        if node_type in block_types:
            return True
        
        if node_type.endswith('_clause'):
            return True
        
        return False
    
    def _find_statement_node(
        self,
        method_text: str,
        pattern: str,
        lines: List[str],
        method_lines: List[str],
        method_start: int
    ) -> Tuple[Optional[Dict[str, Any]], Optional[int], Optional[str]]:
        """Finds a statement node matching pattern using Tree-sitter, returns node info, line offset, and matched line.

        Guard: кандидат с совпавшим нормализованным текстом принимается ТОЛЬКО
        если фактическая стартовая строка источника (`method_text.splitlines()`
        по `node.start_point[0]`) совпадает (strip) с первой непустой строкой
        паттерна. Это защищает от recovery-узлов tree-sitter с неверной стартовой
        строкой (вставка в чужой блок с `success=True`).

        NEW: range-aware + ambiguity-aware.

        * ``node_info['end_line']`` reports the 0-based index of the LAST line
          the node occupies (so a single-line node returns
          ``end_line == start_line`` and ``_patch_method`` can place code after
          the closing line of a multiline block).
        * Ambiguous anchors (single or multiline) without a line hint are
          refused: ``(None, None, None)`` is returned *before* parsing so the
          caller's canonical ambiguous-anchor failure path executes.
        """
        parser = _get_tree_sitter_parser()
        if not parser:
            return None, None, None

        # Первая непустая строка паттерна — контракт сверки со стартовой строкой источника.
        pattern_first_line = next(
            (ln.strip() for ln in pattern.strip().splitlines() if ln.strip()),
            None,
        )
        if pattern_first_line is None:
            return None, None, None

        # === NEW: Ambiguity gate (mirrors find_best_match precedence) ===
        _pat_nonempty = [ln.strip() for ln in pattern.splitlines() if ln.strip()]
        _anchor_ambiguous = False
        _ambig_count = 0
        try:
            if len(_pat_nonempty) == 1:
                _pat_line_single = _pat_nonempty[0]
                _pat_line_norm = ' '.join(_pat_line_single.split())

                _exact_count = sum(
                    1 for _ln in method_lines if _ln.strip() == _pat_line_single
                )
                if _exact_count == 1:
                    _anchor_ambiguous = False
                elif _exact_count > 1:
                    _anchor_ambiguous = True
                    _ambig_count = _exact_count
                else:
                    _norm_count = 0
                    for _ln in method_lines:
                        _ln_norm = ' '.join(_ln.split())
                        if _pat_line_norm and _pat_line_norm in _ln_norm:
                            _norm_count += 1
                    if _norm_count == 1:
                        _anchor_ambiguous = False
                    elif _norm_count > 1:
                        _anchor_ambiguous = True
                        _ambig_count = _norm_count
                    else:
                        _loose_count = sum(
                            1 for _ln in method_lines if _pat_line_single in _ln
                        )
                        if _loose_count > 1:
                            _anchor_ambiguous = True
                            _ambig_count = _loose_count
            elif len(_pat_nonempty) >= 2:
                _first_pl = _pat_nonempty[0]
                _first_pl_norm = ' '.join(_first_pl.split())
                _window_count = 0
                _n_ml = len(method_lines)
                for _i_ml, _line_ml in enumerate(method_lines):
                    _line_ml_stripped = _line_ml.strip()
                    _matched_first_ml = (
                        _line_ml_stripped == _first_pl
                        or (_first_pl_norm and _first_pl_norm in ' '.join(_line_ml.split()))
                        or (_first_pl and _first_pl in _line_ml)
                    )
                    if not _matched_first_ml:
                        continue
                    _file_idx_ml = _i_ml + 1
                    _ok_ml = True
                    for _pline_ml in _pat_nonempty[1:]:
                        while _file_idx_ml < _n_ml and not method_lines[_file_idx_ml].strip():
                            _file_idx_ml += 1
                        if _file_idx_ml >= _n_ml:
                            _ok_ml = False
                            break
                        _src_line_ml = method_lines[_file_idx_ml]
                        _src_stripped_ml = _src_line_ml.strip()
                        _src_norm_ml = ' '.join(_src_line_ml.split())
                        _pline_norm_ml = ' '.join(_pline_ml.split())
                        if _src_stripped_ml == _pline_ml:
                            pass
                        elif _pline_norm_ml and _pline_norm_ml in _src_norm_ml:
                            pass
                        elif _pline_ml and _pline_ml in _src_line_ml:
                            pass
                        else:
                            _ok_ml = False
                            break
                        _file_idx_ml += 1
                    if _ok_ml:
                        _window_count += 1
                if _window_count > 1:
                    _anchor_ambiguous = True
                    _ambig_count = _window_count
        except Exception as _ambig_err:
            logger.debug(
                f"_find_statement_node: ambiguity gate failed: {_ambig_err}"
            )
            _anchor_ambiguous = False

        if _anchor_ambiguous:
            logger.warning(
                f"_find_statement_node: Ambiguous anchor '{pattern[:40]}' "
                f"found {_ambig_count} matches in method. "
                f"Returning no match to let caller report canonical failure."
            )
            return None, None, None

        _pattern_nonempty_count = len(_pat_nonempty)

        try:
            parse_result = parser.parse(method_text)
            if not parse_result.root_node:
                return None, None, None

            # Normalize pattern for comparison
            pattern_normalized = ' '.join(pattern.split()).strip()

            def traverse_ast(node):
                """Recursively traverse AST to find statement nodes."""
                if 'statement' in node.type or 'expression' in node.type:
                    node_text = method_text[node.start_byte:node.end_byte]
                    node_text_normalized = ' '.join(node_text.split()).strip()

                    if node_text_normalized == pattern_normalized:
                        # NEW: candidate must cover the whole pattern (non-empty count).
                        _node_nonempty_count = len(
                            [ln for ln in node_text.splitlines() if ln.strip()]
                        )
                        if _node_nonempty_count < _pattern_nonempty_count:
                            logger.debug(
                                f"_find_statement_node: rejected narrow candidate "
                                f"(node_nonempty={_node_nonempty_count} < "
                                f"pattern_nonempty={_pattern_nonempty_count})"
                            )
                            # Fall through to child traversal instead of returning.
                        else:
                            start_line_idx = node.start_point[0]
                            # NEW: derive 'end_line' from node end point.
                            _end_line_raw = node.end_point[0]
                            if (
                                node.end_point[1] == 0
                                and _end_line_raw > start_line_idx
                            ):
                                _end_line_val = _end_line_raw - 1
                            else:
                                _end_line_val = _end_line_raw

                            source_lines_local = method_text.splitlines()
                            if 0 <= start_line_idx < len(source_lines_local):
                                src_line = source_lines_local[start_line_idx]
                                # Верификация реальной стартовой строки источника:
                                # recovery-узлы с неверной строкой отвергаются
                                # (не принимаем ложное совпадение по recovery-узлу).
                                if src_line.strip() != pattern_first_line:
                                    logger.debug(
                                        f"_find_statement_node: candidate at line "
                                        f"{start_line_idx + 1} (col {node.start_point[1]}) "
                                        f"rejected — source line {src_line.strip()!r} "
                                        f"!= pattern first line {pattern_first_line!r}"
                                    )
                                    # Не возвращаем — продолжаем обход по детям/следующим узлам.
                                else:
                                    expanded = src_line.expandtabs(4)
                                    indent = len(expanded) - len(expanded.lstrip(' '))
                                    return {
                                        'node_type': node.type,
                                        'start_line': node.start_point[0],
                                        'end_line': _end_line_val,
                                        'indent': indent,
                                        'text': node_text
                                    }
                            else:
                                # Fallback: use tree-sitter column as-is
                                indent = node.start_point[1]
                                return {
                                    'node_type': node.type,
                                    'start_line': node.start_point[0],
                                    'end_line': _end_line_val,
                                    'indent': indent,
                                    'text': node_text
                                }

                for child in node.children:
                    result = traverse_ast(child)
                    if result:
                        return result

                return None

            node_info = traverse_ast(parse_result.root_node)

            if node_info:
                line_offset = node_info['start_line']
                if line_offset < len(method_lines):
                    matched_line = method_lines[line_offset]
                    return node_info, line_offset, matched_line

            return None, None, None

        except Exception as e:
            logger.debug(f"Tree-sitter statement search failed: {e}")
            return None, None, None

    def _find_anchor_node_python(self, method_text: str, anchor: str) -> Optional[Dict[str, Any]]:
        """
        Resolve the minimal statement/block-level node matching the anchor and return
        the line-based indentation (leading whitespace of the source line), with
        comment/blank-line protection.

        Returns a dict with keys: node_type, start_line, end_line, indent, text.
        Returns None if no valid statement-level candidate is found or on any error.
        """
        parser = _get_tree_sitter_parser()
        if not parser:
            return None
        try:
            parse_result = parser.parse(method_text)
            if not parse_result.root_node:
                return None

            anchor_normalized = ' '.join(anchor.split()).strip()
            if not anchor_normalized:
                return None

            # Statement/block-level node types that are valid candidates
            STATEMENT_TYPES = {
                'expression_statement', 'function_definition', 'class_definition',
                'if_statement', 'for_statement', 'while_statement', 'with_statement',
                'try_statement', 'return_statement', 'assignment', 'decorated_definition',
                # Clause nodes — critical for else:/elif:/except:/finally: anchors
                'else_clause', 'elif_clause', 'except_clause', 'finally_clause',
                'except_group',
                # augmented assignment and other common statement forms
                'augmented_assignment', 'assert_statement', 'delete_statement',
                'raise_statement', 'pass_statement', 'break_statement', 'continue_statement',
                'import_statement', 'import_from_statement', 'global_statement', 'nonlocal_statement',
            }

            def _is_statement_node(node_type: str) -> bool:
                """Check if a node type is a statement/block-level type."""
                if 'statement' in node_type:
                    return True
                if node_type in STATEMENT_TYPES:
                    return True
                return False

            source_lines = method_text.splitlines()

            best_node = None
            best_span = float('inf')
            best_is_exact = False
            best_is_first_line = False

            def traverse(node):
                nonlocal best_node, best_span, best_is_exact, best_is_first_line

                # Skip comment nodes
                if node.type == 'comment':
                    return

                # Get node text
                node_bytes = method_text.encode('utf-8')[node.start_byte:node.end_byte]
                node_text = node_bytes.decode('utf-8', errors='ignore')

                # Skip blank/whitespace-only nodes
                if not node_text.strip():
                    return

                # Only consider statement/block-level nodes as candidates
                if _is_statement_node(node.type):
                    node_normalized = ' '.join(node_text.split()).strip()

                    is_exact = (node_normalized == anchor_normalized)

                    is_first_line_exact = False
                    node_lines = node_text.splitlines()
                    if node_lines:
                        first_line_norm = ' '.join(node_lines[0].split()).strip()
                        is_first_line_exact = (first_line_norm == anchor_normalized)

                    is_containing = (anchor_normalized in node_normalized)

                    span = node.end_byte - node.start_byte

                    if is_exact:
                        if (not best_is_exact) or (span < best_span):
                            best_node = node
                            best_span = span
                            best_is_exact = True
                            best_is_first_line = False
                    elif is_first_line_exact:
                        if (not best_is_exact) and ((not best_is_first_line) or (span < best_span)):
                            best_node = node
                            best_span = span
                            best_is_first_line = True
                    elif is_containing:
                        if (not best_is_exact) and (not best_is_first_line) and (span < best_span):
                            best_node = node
                            best_span = span

                # Always traverse children (even for non-statement nodes)
                for child in node.children:
                    traverse(child)

            traverse(parse_result.root_node)

            if best_node is not None:
                start_line_idx = best_node.start_point[0]

                # Edge case: if start_line is out of range of split lines
                if start_line_idx < 0 or start_line_idx >= len(source_lines):
                    return None

                # Compute indent from the actual source line's leading whitespace.
                # Tab-safe: expand tabs to 4 spaces, then count only leading spaces,
                # so the emitted ' ' * indent matches Python's column interpretation.
                source_line = source_lines[start_line_idx]
                expanded_source_line = source_line.expandtabs(4)
                indent = len(expanded_source_line) - len(expanded_source_line.lstrip(' '))

                node_bytes = method_text.encode('utf-8')[best_node.start_byte:best_node.end_byte]
                node_text = node_bytes.decode('utf-8', errors='ignore')

                return {
                    'node_type': best_node.type,
                    'start_line': best_node.start_point[0],
                    'end_line': best_node.end_point[0],
                    'indent': indent,
                    'text': node_text
                }

            # Text-based fallback
            if best_node is None:
                source_lines = method_text.splitlines()
                for line_idx, line in enumerate(source_lines):
                    line_norm = ' '.join(line.split()).strip()
                    if anchor_normalized == line_norm or (anchor_normalized and anchor_normalized in line_norm):
                        expanded = line.expandtabs(4)
                        indent = len(expanded) - len(expanded.lstrip(' '))
                        return {
                            'node_type': 'text_fallback',
                            'start_line': line_idx,
                            'end_line': line_idx,
                            'indent': indent,
                            'text': line.strip()
                        }

            return None
        except Exception as e:
            logger.debug(f"Error in _find_anchor_node_python: {e}")
            return None

    def _resolve_insertion_indent_python(self, method_text: str, anchor: str, mode: str) -> Optional[int]:
        """
        DEPRECATED: НЕ вызывать из _replace_in_method или _patch_method.
        Метод использует _find_anchor_node_python (Tree-sitter AST-поиск),
        который ненадёжен для определения отступа вставки.
        Оставлен для совместимости. Может быть удалён в будущем.
        Используется только в _expand_compound_block_python для end_line (не для отступа).
        НЕ ВЫЗЫВАТЬ из _replace_in_method, _patch_method, _normalize_block_for_insertion.
        """
        try:
            _anchor_stripped = anchor.strip()
            if not _anchor_stripped:
                return None

            # For multi-line anchors, use only the first non-blank line for
            # node resolution. Multi-line patterns cause _find_anchor_node_python
            # to match the containing compound statement (e.g. the whole function),
            # returning its column (often 0) instead of the target statement's column.
            _anchor_lines = _anchor_stripped.splitlines()
            _first_anchor_line = next(
                (ln.strip() for ln in _anchor_lines if ln.strip()), _anchor_stripped
            )

            _CLAUSE_KEYWORDS = ('else:', 'else :', 'finally:', 'finally :')
            _is_clause = (
                _first_anchor_line in _CLAUSE_KEYWORDS
                or _first_anchor_line.startswith('elif ')
                or _first_anchor_line.startswith('except ')
                or _first_anchor_line.startswith('except:')
            )
            if _is_clause:
                logger.debug(
                    f"_resolve_insertion_indent_python: skipping clause anchor "
                    f"{_first_anchor_line!r} — structural resolution not applicable"
                )
                return None

            # Reuse _find_anchor_node_python with the first-line anchor
            anchor_node = self._find_anchor_node_python(method_text, _first_anchor_line)
            if anchor_node is None:
                return None

            node_col = anchor_node['indent']
            node_type = anchor_node['node_type']

            BLOCK_HEADER_TYPES = {
                'if_statement', 'for_statement', 'while_statement', 'with_statement',
                'try_statement', 'match_statement', 'function_definition',
                'class_definition', 'decorated_definition',
                'else_clause', 'elif_clause', 'except_clause', 'finally_clause',
                'except_group',
            }

            if mode == 'replace' or mode == 'before':
                return node_col
            elif mode == 'after':
                if node_type in BLOCK_HEADER_TYPES:
                    return node_col + 4
                else:
                    return node_col
            else:
                return node_col
        except Exception as e:
            logger.debug(f"_resolve_insertion_indent_python failed: {e}")
            return None

    def _find_container_indent_at_insertion(
        self,
        method_text: str,
        anchor_line: str,
        insert_after: bool,
        global_offset: int = 0,
        hint_line_idx: Optional[int] = None,
    ) -> Optional[int]:
        """
        Определяет правильный отступ для вставляемого блока кода,
        анализируя anchor в method_text через текстовый поиск + AST-уточнение.

        Алгоритм:
        1. Нормализовать anchor_line (первая непустая stripped строка).
        2. Пропустить clause-ключевые слова (else:/except: и т.д.).
        3. Найти anchor в method_text:
           - если передан hint_line_idx (0-indexed, относительно method_text) —
             использовать его напрямую, пропустив текстовый поиск. Это гарантирует
             правильный отступ при повторяющихся якорях.
           - иначе — текстовый поиск (точный → подстрока).
        4. Вычислить anchor_indent из реальной строки (expandtabs → lstrip).
        5. Определить is_block_header: сначала текстово (надёжно), затем уточнить через
           Tree-sitter AST — обходить от узла вверх, пока узел начинается на anchor_line_idx.
        6. Вернуть: insert_after + is_block_header → anchor_indent + 4, иначе → anchor_indent.

        Используется ТОЛЬКО в _patch_method (режим PATCH_METHOD).
        """
        try:
            # Шаг 1: нормализация anchor
            anchor_stripped = next(
                (ln.strip() for ln in anchor_line.splitlines() if ln.strip()),
                anchor_line.strip()
            )
            if not anchor_stripped:
                return None

            # Шаг 2: пропускаем clause-ключевые слова
            _CLAUSE_PREFIXES = ('else:', 'finally:', 'elif ', 'except ', 'except:')
            if any(
                anchor_stripped == kw or anchor_stripped.startswith(kw)
                for kw in _CLAUSE_PREFIXES
            ):
                return None

            source_lines = method_text.splitlines()

            # Шаг 3: определить anchor_line_idx
            anchor_line_idx = None
            if hint_line_idx is not None and 0 <= hint_line_idx < len(source_lines):
                anchor_line_idx = hint_line_idx
                logger.debug(
                    f"_find_container_indent_at_insertion: using hint_line_idx={hint_line_idx}"
                )
            if anchor_line_idx is None:
                # Точный текстовый поиск
                for idx, src_line in enumerate(source_lines):
                    if src_line.strip() == anchor_stripped:
                        anchor_line_idx = idx
                        break
            if anchor_line_idx is None:
                # Мягкий поиск: подстрока
                for idx, src_line in enumerate(source_lines):
                    if anchor_stripped in src_line:
                        anchor_line_idx = idx
                        break
            if anchor_line_idx is None:
                return None

            # Шаг 4: вычислить indent самой anchor-строки из реальной строки файла.
            # ВАЖНО: expandtabs(4) обязателен — табы дают неправильный len().
            src_line = source_lines[anchor_line_idx]
            expanded = src_line.expandtabs(4)
            anchor_indent = len(expanded) - len(expanded.lstrip(' '))

            # Шаг 5a: текстовое определение is_block_header (надёжный baseline).
            BLOCK_HEADER_PREFIXES = (
                'if ', 'for ', 'while ', 'with ', 'try:', 'def ', 'class ',
                'async def ', 'async for ', 'async with ', 'match ',
            )
            is_block_header = (
                anchor_stripped.endswith(':') and
                any(
                    anchor_stripped == kw or anchor_stripped.startswith(kw)
                    for kw in BLOCK_HEADER_PREFIXES
                )
            )

            # Шаг 5b: AST-уточнение через Tree-sitter.
            try:
                parser = _get_tree_sitter_parser()
                if parser is not None:
                    BLOCK_HEADER_TYPES = frozenset({
                        'if_statement', 'for_statement', 'while_statement', 'with_statement',
                        'try_statement', 'match_statement', 'function_definition',
                        'class_definition', 'decorated_definition', 'async_statement',
                        'else_clause', 'elif_clause', 'except_clause', 'finally_clause',
                        'except_group',
                    })
                    import textwrap as _textwrap
                    dedented_text = _textwrap.dedent(method_text)
                    _first_src = next(
                        (ln for ln in method_text.splitlines() if ln.strip()), ''
                    )
                    _first_ded = next(
                        (ln for ln in dedented_text.splitlines() if ln.strip()), ''
                    )
                    _dedent_offset = (
                        len(_first_src) - len(_first_src.lstrip(' '))
                        - (len(_first_ded) - len(_first_ded.lstrip(' ')))
                    )
                    anchor_col_ded = max(0, anchor_indent - _dedent_offset)

                    parse_result = parser.parse(dedented_text)
                    if parse_result and parse_result.root_node:
                        node = parse_result.root_node.descendant_for_point_range(
                            (anchor_line_idx, anchor_col_ded),
                            (anchor_line_idx, anchor_col_ded + max(1, len(anchor_stripped)))
                        )
                        while node is not None:
                            # СНАЧАЛА guard: узел обязан сам начинаться на строке якоря.
                            # Если узел начался на более ранней строке (родительский compound-
                            # statement), подъём немедленно прекращается.
                            if node.start_point[0] != anchor_line_idx:
                                break
                            # Только после guard — проверка типа block-header.
                            if node.type in BLOCK_HEADER_TYPES:
                                is_block_header = True
                                break
                            if node.parent is None:
                                break
                            node = node.parent

            except Exception:
                pass  # Оставляем текстовый результат из шага 5a

            # Шаг 6: вычислить итоговый body_indent
            if insert_after and is_block_header:
                body_indent = anchor_indent + 4
            else:
                body_indent = anchor_indent

            logger.debug(
                f"_find_container_indent_at_insertion: anchor={anchor_stripped!r}, "
                f"anchor_indent={anchor_indent}, is_block_header={is_block_header}, "
                f"insert_after={insert_after}, body_indent={body_indent}, "
                f"global_offset={global_offset}, hint_line_idx={hint_line_idx}"
            )
            return body_indent

        except Exception as e:
            logger.debug(f"_find_container_indent_at_insertion failed: {e}")
            return None

    def _strip_code_block_to_zero_base(self, code: str) -> str:
        """Deterministic removal of LLM indents to zero base (base_indent=0).
        Comments (#...) are ignored when computing base_strip.
        Preserves relative indent structure.

        CONTRACT:
        - После вызова первая непустая строка ВСЕГДА имеет 0 ведущих пробелов.
        - Относительные отступы между строками сохраняются.
        - При аномалии (first_indent > rest_min): первая строка нормализуется
          к rest_min перед strip, чтобы тело не получило отрицательных отступов.
        """
        try:
            lines = code.expandtabs(4).splitlines()
            non_blank_non_comment = []
            for i, line in enumerate(lines):
                stripped = line.strip()
                if stripped and not stripped.startswith('#'):
                    leading = len(line) - len(line.lstrip(' '))
                    non_blank_non_comment.append((i, leading))

            if not non_blank_non_comment:
                # Все строки — комментарии или пустые.
                non_blank = []
                for i, line in enumerate(lines):
                    if line.strip():
                        non_blank.append((i, len(line) - len(line.lstrip(' '))))
                base_strip = non_blank[0][1] if non_blank else 0

            elif len(non_blank_non_comment) == 1:
                base_strip = non_blank_non_comment[0][1]

            else:
                first_idx, first_indent = non_blank_non_comment[0]
                rest_min = min(indent for (_, indent) in non_blank_non_comment[1:])

                if first_indent > rest_min:
                    # Аномалия LLM: первая строка глубже тела.
                    # Нормализуем первую строку к rest_min перед strip,
                    # чтобы после strip первая строка = 0 и тело сохраняет
                    # корректные относительные отступы.
                    # Без этого: base_strip = first_indent → over-stripping тела
                    # → строки с actual_indent < first_indent уходят в 0
                    # → теряется структура → SyntaxError: invalid syntax.
                    lines[first_idx] = (
                        ' ' * rest_min + lines[first_idx].lstrip(' ')
                    )
                    base_strip = rest_min
                else:
                    # Нормальный случай: first_indent <= rest_min.
                    # base_strip = first_indent гарантирует контракт "первая строка → 0".
                    base_strip = first_indent

            result_lines = []
            for line in lines:
                if not line.strip():
                    result_lines.append('')
                else:
                    strip_count = min(base_strip, len(line) - len(line.lstrip(' ')))
                    result_lines.append(line[strip_count:])
            return '\n'.join(result_lines)
        except Exception:
            return code

    def _check_anchor_inside_nested_function(self, method_text: str, anchor_node: Dict[str, Any]) -> bool:
        """Uses TS AST of method_text to determine if anchor_node lies inside a nested function_definition (not the top-level def)."""
        try:
            parser = _get_tree_sitter_parser()
            if parser is None:
                return False
            parse_result = parser.parse(method_text)
            if not parse_result or not parse_result.root_node:
                return False
            anchor_start_line = anchor_node.get('start_line', -1)
            func_nodes = []

            def collect_funcs(node, depth=0):
                if node.type == 'function_definition':
                    func_nodes.append((node, depth))
                for child in node.children:
                    collect_funcs(child, depth + 1)

            collect_funcs(parse_result.root_node)
            if not func_nodes:
                return False
            top_level_start = min(n.start_point[0] for n, _ in func_nodes)
            for func_node, depth in func_nodes:
                if func_node.start_point[0] == top_level_start:
                    continue
                if func_node.start_point[0] < anchor_start_line <= func_node.end_point[0]:
                    return True
            return False
        except Exception:
            return False

    def _first_non_comment_line_is_compound(self, stripped_code: str) -> bool:
        """Returns True if the first non-comment line of already zero-based stripped_code is a Python compound statement header."""
        COMPOUND_HEADERS = frozenset({
            'if ', 'elif ', 'else:', 'for ', 'while ', 'with ', 'try:',
            'except', 'finally:', 'def ', 'class ', 'async def ',
            'async for ', 'async with ', 'match ',
        })
        for line in stripped_code.splitlines():
            s = line.strip()
            if s and not s.startswith('#'):
                if any(s.startswith(kw) for kw in COMPOUND_HEADERS) or s in ('else:', 'try:', 'finally:'):
                    return True
                return False
        return False

    def _compute_effective_indent_for_scenario(
        self,
        scenario: str,
        anchor_node: Optional[Dict[str, Any]],
        target_indent: int,
        mode: str,
        stripped_code: str,
    ) -> int:
        """Computes PEP8-compliant effective indent for the 4 scenarios."""
        BLOCK_HEADER_TYPES = frozenset({
            'if_statement', 'for_statement', 'while_statement', 'with_statement',
            'try_statement', 'match_statement', 'function_definition',
            'class_definition', 'decorated_definition',
            'else_clause', 'elif_clause', 'except_clause', 'finally_clause',
        })
        if anchor_node is None:
            return target_indent
        node_indent = anchor_node['indent']
        node_type = anchor_node['node_type']
        if node_type == 'text_fallback':
            result = node_indent
            logger.debug(f"_compute_effective_indent: scenario={scenario}, node_type={node_type}, indent={node_indent}, mode={mode} → effective={result}")
            return result
        is_block_header = self._first_non_comment_line_is_compound(stripped_code)
        if is_block_header:
            return node_indent
        if mode == 'after' and node_type in BLOCK_HEADER_TYPES:
            return node_indent + 4
        result = node_indent
        logger.debug(f"_compute_effective_indent: scenario={scenario}, node_type={node_type}, indent={node_indent}, mode={mode} → effective={result}")
        return result

    def _classify_insertion_scenario(
        self,
        anchor_node: Optional[Dict[str, Any]],
        target_class: Optional[str],
        method_text: str,
    ) -> str:
        """Returns one of 'method_simple' | 'function_simple' | 'nested_in_method' | 'nested_in_function'."""
        is_in_class = bool(target_class and target_class.strip())
        is_inside_nested = False
        if anchor_node is not None and method_text:
            is_inside_nested = self._check_anchor_inside_nested_function(method_text, anchor_node)
        if is_in_class and is_inside_nested:
            return 'nested_in_method'
        if is_in_class and not is_inside_nested:
            return 'method_simple'
        if not is_in_class and is_inside_nested:
            return 'nested_in_function'
        return 'function_simple'



    def _normalize_block_for_insertion(
        self, code: str, target_indent: int,
        file_path: Optional[str] = None,
        method_text: Optional[str] = None,
        anchor: Optional[str] = None,
        mode: str = 'replace',
        target_class: Optional[str] = None,
        target_method: Optional[str] = None,
    ) -> str:
        if code is None or not code.strip():
            return code

        _original_code = code

        # ── Этап 1: Снять fence-маркеры ──────────────────────────────────────
        _fence_re = re.compile(r'^[ \t]*```[a-zA-Z0-9_+\-]*[ \t]*$')
        _raw_lines = code.splitlines()
        _start = 0
        _end = len(_raw_lines)
        for _i, _ln in enumerate(_raw_lines):
            if not _ln.strip():
                continue
            if _fence_re.match(_ln):
                _start = _i + 1
                break
        for _i in range(len(_raw_lines) - 1, _start - 1, -1):
            if not _raw_lines[_i].strip():
                continue
            if _fence_re.match(_raw_lines[_i]):
                _end = _i
                break
        if _start > 0 or _end < len(_raw_lines):
            _stripped = '\n'.join(_raw_lines[_start:_end])
            if _stripped.strip():
                code = _stripped
            else:
                return code

        try:
            # ── Этап 0: Выравнивание "ошибки первой линии" ───────────────────
            _pre_lines = code.expandtabs(4).splitlines()

            _nonempty_nc = []
            for _pi, _pl in enumerate(_pre_lines):
                _ps = _pl.strip()
                if _ps and not _ps.startswith('#'):
                    _nonempty_nc.append((_pi, len(_pl) - len(_pl.lstrip(' '))))
                if len(_nonempty_nc) >= 2:
                    break

            if len(_nonempty_nc) >= 2:
                _first_pi, _first_indent = _nonempty_nc[0]
                _second_pi, _second_indent = _nonempty_nc[1]
                
                _first_line_text = _pre_lines[_first_pi].strip()
                _code_part = _first_line_text.split('#')[0].rstrip()
                
                # Гвард 1: Незакрытые скобки
                _clean_for_brackets = re.sub(r'(\"\"\".*?\"\"\"|\'\'\'.*?\'\'\'|\".*?\"|\'.*?\')', '', _code_part)
                _open_b = sum(_clean_for_brackets.count(c) for c in '([{')
                _close_b = sum(_clean_for_brackets.count(c) for c in ')]}')
                _has_unclosed_bracket = _open_b > _close_b

                # Гвард 3: Незакрытые строки
                _has_unclosed_string = False
                for _quote in ("'''", '"""'):
                    if _code_part.count(_quote) % 2 != 0:
                        _has_unclosed_string = True
                        break

                if not _has_unclosed_bracket and not _has_unclosed_string:
                    _is_sibling = True
                    
                    if _code_part.startswith('@'):
                        _is_sibling = True
                    elif _code_part.endswith(':'):
                        _is_sibling = False
                    elif _code_part.endswith('\\'):
                        _is_sibling = False
                    elif _code_part.endswith(('+', '-', '*', '/', '=', ',', '(', '[', '{', 'and', 'or', '&', '|', '%')):
                        _is_sibling = False
                    elif _code_part.startswith(('"""', "'''", '"', "'")):
                        _is_sibling = False
                    
                    if _is_sibling:
                        _expected_second = _first_indent
                    else:
                        _expected_second = _first_indent + 4

                    if _second_indent != _expected_second:
                        _delta = _expected_second - _second_indent
                        
                        if _delta < 0:
                            # ТИП Б: Тело сдвинуто вправо сильнее, чем ожидалось.
                            # LLM написал первую строку с 0, а тело с 16.
                            if _is_sibling:
                                # Для независимых выражений выравниваем по телу
                                _new_first_indent = _second_indent
                            else:
                                # Для блоков (if/for/def) первая строка должна быть на 4 левее тела!
                                _new_first_indent = max(0, _second_indent - 4)
                                
                            _pre_lines[_first_pi] = (' ' * _new_first_indent) + _pre_lines[_first_pi].lstrip(' ')
                            print(
                                f"\033[36m[NORMALIZE Этап0 {mode}]\033[0m "
                                f"Тип Б: первая строка поднята с {_first_indent} → {_new_first_indent} "
                                f"(чтобы сохранить тело second_indent={_second_indent})"
                            )
                        else:
                            # ТИП А: Тело сдвинуто влево (second_indent < expected).
                            # LLM написал первую строку с 16, а тело с 0.
                            # Мы сдвигаем всё тело вправо на delta.
                            _result_pre = []
                            for _pi, _pl in enumerate(_pre_lines):
                                if _pi == _first_pi:
                                    _result_pre.append(_pl)
                                elif not _pl.strip():
                                    _result_pre.append('')
                                else:
                                    _cur_ind = len(_pl) - len(_pl.lstrip(' '))
                                    _new_ind = _cur_ind + _delta
                                    _result_pre.append(' ' * _new_ind + _pl.lstrip(' '))
                            _pre_lines = _result_pre
                            print(
                                f"\033[36m[NORMALIZE Этап0 {mode}]\033[0m "
                                f"Тип А: тело сдвинуто на delta={_delta:+d}: second_indent={_second_indent} → {_expected_second}"
                            )
            
            # ── Этап 2: Унифицированный сдвиг к target_indent ────────────────
            _base_indent = None
            for _pl in _pre_lines:
                _ps = _pl.strip()
                if _ps and not _ps.startswith('#'):
                    _base_indent = len(_pl) - len(_pl.lstrip(' '))
                    break
            
            if _base_indent is None:
                return code
                
            _shift_delta = target_indent - _base_indent
            
            if _shift_delta == 0:
                _result = '\n'.join(_pre_lines)
            else:
                _result_lines = []
                for _pl in _pre_lines:
                    if not _pl.strip():
                        _result_lines.append('')
                    else:
                        _cur_ind = len(_pl) - len(_pl.lstrip(' '))
                        _new_ind = max(0, _cur_ind + _shift_delta)
                        _result_lines.append(' ' * _new_ind + _pl.lstrip(' '))
                _result = '\n'.join(_result_lines)
            
            # ── Терминальный вывод ────────────────────────────────────────────
            _orig_stripped = _original_code.strip()
            _result_stripped = _result.strip()
            if _orig_stripped != _result_stripped:
                _mode_label = f"mode={mode}"
                _indent_label = f"target_indent={target_indent}"
                _anchor_label = f", anchor={anchor!r}" if anchor else ""
                print(
                    f"\033[32m[NORMALIZE {_mode_label}]\033[0m "
                    f"Нормализация применена ({_indent_label}{_anchor_label})"
                )
            else:
                logger.debug(
                    f"_normalize_block_for_insertion: код не изменился "
                    f"(target_indent={target_indent}, mode={mode})"
                )

            return _result

        except Exception as e:
            logger.debug(f"_normalize_block_for_insertion fallback: {e}")
            return code
        
                
    def _normalize_compound_block(self, code: str, effective_indent: int) -> str:
        """Dedicated normalization for code blocks that BEGIN with a compound-statement header (try:/for:/if:/while:/with:/def:/class:/elif:/else:/except:/finally:). Unlike the flat-statement path, the dedent base is taken from the HEADER line's own indentation so the relative internal indentation of the suite body is preserved. Returns the re-indented block, or the original `code` on any failure."""
        if not code or not code.strip():
            return code
        lines = code.expandtabs(4).splitlines()
        non_blank = [(i, len(l) - len(l.lstrip(' '))) for i, l in enumerate(lines) if l.strip()]
        if not non_blank:
            return code
        base_strip = non_blank[0][1]
        dedented_lines = []
        for line in lines:
            if not line.strip():
                dedented_lines.append('')
            else:
                strip_count = min(base_strip, len(line) - len(line.lstrip(' ')))
                dedented_lines.append(line[strip_count:])
        indent_prefix = ' ' * effective_indent
        normalized_lines = []
        for line in dedented_lines:
            if line:
                normalized_lines.append(indent_prefix + line)
            else:
                normalized_lines.append('')
        return '\n'.join(normalized_lines)

    def _apply_simple_reindent(self, code: str, target_indent: int) -> str:
        """A deterministic, heuristic-free dedent + reindent method. No tree-sitter, no first-line anomaly detection. Used as fallback level 2 in _replace_in_method/_patch_method and as last-resort inside _normalize_block_for_insertion when Exception occurs."""
        try:
            lines = code.expandtabs(4).splitlines()
            non_blank = [l for l in lines if l.strip()]
            if not non_blank:
                return code
            base_strip = min(len(l) - len(l.lstrip(' ')) for l in non_blank)
            result = []
            for line in lines:
                if not line.strip():
                    result.append('')
                else:
                    actual = len(line) - len(line.lstrip(' '))
                    result.append(' ' * target_indent + line[min(base_strip, actual):])
            return '\n'.join(result)
        except Exception:
            return code


    def _normalize_block_via_treesitter(self, code: str, target_indent: int) -> Optional[str]:
        """Tree-sitter structural normalization engine implementing Strip-then-Parse strategy."""
        try:
            expanded = code.expandtabs(4)
            raw_lines = expanded.splitlines()
            non_blank = [(i, len(l) - len(l.lstrip(' '))) for i, l in enumerate(raw_lines) if l.strip()]
            
            if len(non_blank) < 2:
                base = non_blank[0][1] if non_blank else 0
            else:
                first_idx, first_indent = non_blank[0]
                rest_min = min(indent for _, indent in non_blank[1:])
                if first_indent < rest_min:
                    raw_lines[first_idx] = (' ' * rest_min) + raw_lines[first_idx].lstrip(' ')
                    base = rest_min
                else:
                    base = min(first_indent, rest_min)
            
            stripped_lines = []
            for line in raw_lines:
                if not line.strip():
                    stripped_lines.append('')
                else:
                    actual = len(line) - len(line.lstrip(' '))
                    stripped_lines.append(line[min(base, actual):])
            
            stripped_code = '\n'.join(stripped_lines)
            
            parser_instance = _get_tree_sitter_parser()
            if parser_instance is None:
                return None
            
            fragment_info = parser_instance.parse_block_fragment(stripped_code)
            if fragment_info is None:
                return None
            if fragment_info.get("has_errors"):
                return None
            
            line_indent_map = fragment_info.get("line_indent_map")
            if not line_indent_map:
                return None
            
            result = []
            for i, line in enumerate(stripped_lines):
                if not line.strip():
                    result.append('')
                else:
                    absolute = target_indent + line_indent_map.get(i, 0)
                    result.append(' ' * absolute + line.strip())
            
            return '\n'.join(result)
        except Exception as e:
            logger.debug(f"_normalize_block_via_treesitter failed: {e}", exc_info=True)
            return None

    def _try_treesitter_compound_normalization(self, code: str, target_indent: int) -> Optional[str]:
        """Dispatcher gate for tree-sitter compound normalization with corrected activation conditions."""
        try:
            parser_instance = _get_tree_sitter_parser()
            if parser_instance is None:
                return None
            
            fragment_info = parser_instance.parse_block_fragment(code)
            if fragment_info is None:
                return None
            
            is_compound = fragment_info.get("is_compound", False)
            has_errors = fragment_info.get("has_errors", False)
            
            if not is_compound and not has_errors:
                return None
            
            return self._normalize_block_via_treesitter(code, target_indent)
        except Exception as e:
            logger.debug(f"_try_treesitter_compound_normalization failed: {e}", exc_info=True)
            return None



    def _python_body_offset_for_node(self, node_type: Optional[str]) -> int:
        """Return the indentation offset (in spaces) to apply to a CODE BLOCK that is inserted INTO the body of a Python block header node.

        For function/method/class and compound-statement header nodes, the body lives one indentation level (4 spaces) deeper than the header line itself. For ordinary statement nodes (assignments, expressions, returns, etc.) the offset is 0, so inserted code aligns with the anchored statement. This isolates function-scoped normalization from the main re-indentation flow and is identical for top-level functions, methods, and nested functions.

        Returns 0 for None or unrecognized node types (safe default).
        """
        if not node_type:
            return 0
        BODY_HEADER_NODE_TYPES = {
            'function_definition', 'async_function_definition', 'decorated_definition',
            'class_definition', 'if_statement', 'for_statement', 'while_statement',
            'with_statement', 'try_statement', 'match_statement', 'else_clause',
            'elif_clause', 'except_clause', 'finally_clause', 'except_group'
        }
        if node_type in BODY_HEADER_NODE_TYPES:
            return 4
        return 0

    
    def _validate_full_content(self, content: str, file_path: Optional[str] = None) -> bool:
        """Fast full-file validation of the COMPLETE modified file content. For Python (file_path is None or ends with .py/.pyi) uses ast.parse; for other languages uses tree-sitter error detection. Returns True if the content is syntactically valid, False otherwise. Never raises."""
        if content is None:
            return False
        is_py = (file_path is None) or (isinstance(file_path, str) and (file_path.endswith('.py') or file_path.endswith('.pyi')))
        if is_py:
            try:
                ast.parse(content)
                return True
            except Exception as e:
                logger.debug(f"_validate_full_content: python ast.parse failed: {e}")
                return False
        else:
            try:
                ts = _get_tree_sitter_parser()
                if ts is None:
                    return True
                pr = ts.parse(content)
                return bool(getattr(pr, 'root_node', None)) and not getattr(pr, 'has_error', False)
            except Exception as e:
                logger.debug(f"_validate_full_content: tree-sitter failed: {e}")
                return True
    
    def _validate_structural_integrity(self, original_content: str, new_content: str) -> bool:
        """Verify that all top-level and class-level function/class names present in
        original_content are still discoverable in new_content after a code block
        insertion or replacement. Uses ast.parse for Python.
        Returns True if structural integrity is preserved or if the check cannot be
        performed. Never raises."""
        try:
            # Baseline: parse original
            try:
                orig_tree = ast.parse(original_content)
            except Exception:
                # Cannot establish baseline — allow the change
                return True

            # Parse new content; syntax failure = structural break
            try:
                new_tree = ast.parse(new_content)
            except Exception:
                return False

            def _collect_names(tree) -> set:
                """Collect module-level def/class names and class.method names."""
                names = set()
                for node in ast.iter_child_nodes(tree):
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        names.add(node.name)
                    elif isinstance(node, ast.ClassDef):
                        names.add(node.name)
                        for child in ast.iter_child_nodes(node):
                            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                                names.add(f"{node.name}.{child.name}")
                return names

            orig_names = _collect_names(orig_tree)
            new_names = _collect_names(new_tree)
            missing = orig_names - new_names

            if missing:
                logger.debug(
                    f"_validate_structural_integrity: missing elements after "
                    f"modification: {missing}"
                )
                return False

            return True

        except Exception as e:
            logger.debug(
                f"_validate_structural_integrity: check failed ({e}), allowing change"
            )
            return True
    
    
    # ========================================================================
    # НОВЫЕ РЕЖИМЫ РЕАЛИЗАЦИЯ
    # ========================================================================
    
    def _insert_in_class(
        self,
        existing_content: str,
        instruction: ModifyInstruction
    ) -> ModifyResult:
        """
        Вставляет код в тело класса.

        Оба пути (line-hint и текстовый anchor) расширяют найденный диапазон
        через `_expand_multiline_block`, чтобы код никогда не оказался внутри
        списка/словаря. Идемпотентность проверяется по последовательности
        непустых stripped строк в области класса. Вставка AS-IS с валидацией
        и неразрушающим откатом.
        """
        from app.agents.feedback_handler import StagingErrorType

        target_class = instruction.target_class
        insert_after = instruction.insert_after
        insert_before = instruction.insert_before
        code = instruction.code

        if not target_class:
            return ModifyResult(
                success=False,
                new_content=existing_content,
                message="target_class is required for INSERT_IN_CLASS",
            )

        lines = existing_content.splitlines(keepends=True)

        ts_parser = _get_tree_sitter_parser()
        if ts_parser is None:
            return ModifyResult(
                success=False,
                new_content=existing_content,
                message="Tree-sitter parser not available",
            )

        parse_result = ts_parser.parse(existing_content)
        class_info = parse_result.get_class(target_class)
        if class_info is None:
            return ModifyResult(
                success=False,
                new_content=existing_content,
                message=f"Class '{target_class}' not found",
            )

        class_start = class_info.span.start_line - 1
        class_end = class_info.span.end_line
        class_indent = class_info.indent
        body_indent = class_indent + self.default_indent

        # === IDEMPOTENCY: compare sequence of non-empty stripped lines within class scope ===
        code_stripped_lines = [l.strip() for l in code.strip().splitlines() if l.strip()]
        if code_stripped_lines:
            scope_lines = [l.strip() for l in lines[class_start:class_end]]
            n = len(code_stripped_lines)
            for i in range(len(scope_lines) - n + 1):
                if scope_lines[i:i + n] == code_stripped_lines:
                    return ModifyResult(
                        success=True,
                        new_content=existing_content,
                        message=f"Code already exists in class '{target_class}'",
                        changes_made=["Already present, skipped"],
                    )

        insert_line = max(class_start, class_end - 1)  # before class end fallback
        hint_used = False

        # Line-hint path (validated inside class span) — expand via _expand_multiline_block
        if instruction.replace_pattern_line is not None:
            anchor_pattern = insert_after or insert_before or instruction.replace_pattern or ""
            hint_result = self._try_pattern_at_line(
                lines, anchor_pattern,
                instruction.replace_pattern_line,
                instruction.replace_pattern_line_end,
                scope_start=class_start,
                scope_end=class_end,
            )
            if hint_result is not None:
                hs, he = hint_result
                # Extend to the full multiline block (list/dict/etc.)
                hs, he = self._expand_multiline_block(lines, hs, he, class_end)
                insert_line = hs if insert_before else he
                hint_used = True

        # Textual anchor search inside class
        if not hint_used and (insert_after or insert_before):
            anchor = insert_after or insert_before
            anchor_res = self._find_unique_anchor(lines, anchor, class_start, class_end)
            if anchor_res['found'] and anchor_res['unique']:
                hs = anchor_res['line_number']
                he = anchor_res['match_end']
                # Extend to the full multiline block (list/dict/etc.)
                hs, he = self._expand_multiline_block(lines, hs, he, class_end)
                if insert_before:
                    insert_line = hs
                else:
                    insert_line = he
                hint_used = True

        # Fallback: before first method / before class end
        if not hint_used:
            for method in class_info.methods:
                method_start = method.span.start_line - 1
                if method_start > class_info.span.start_line:
                    insert_line = method_start
                    break

        insert_line = max(class_start, min(insert_line, class_end))

        # AS-IS insertion path (no new dedent/reindent normalization)
        formatted_code = code.expandtabs(4)
        if not formatted_code.endswith('\n'):
            formatted_code += '\n'

        formatted_lines = formatted_code.splitlines(keepends=True)
        added_lines = len(formatted_code.splitlines())
        lines[insert_line:insert_line] = formatted_lines
        new_content = ''.join(lines)

        # Validation gate with non-destructive fallback to raw LLM code
        _syntax_ok = self._validate_full_content(new_content, file_path=None)
        _struct_ok = _syntax_ok and self._validate_structural_integrity(existing_content, new_content)
        if not _syntax_ok or not _struct_ok:
            logger.debug("_insert_in_class: validation failed, falling back to raw code")
            lines = existing_content.splitlines(keepends=True)
            raw = code.expandtabs(4)
            if not raw.endswith('\n'):
                raw += '\n'
            lines[insert_line:insert_line] = raw.splitlines(keepends=True)
            new_content = ''.join(lines)
            if not self._validate_full_content(new_content, file_path=None):
                return ModifyResult(
                    success=False,
                    new_content=existing_content,
                    message="INSERT_IN_CLASS produced invalid syntax",
                    error_type=StagingErrorType.SYNTAX_VALIDATION_FAILED,
                )

        return ModifyResult(
            success=True,
            new_content=new_content,
            message=f"Inserted code into class '{target_class}'",
            changes_made=[f"Added {added_lines} line(s) to {target_class} at line {insert_line + 1}"],
            lines_added=added_lines,
        )
    
    def _replace_in_class(
            self,
            existing_content: str,
            instruction: ModifyInstruction
        ) -> ModifyResult:
            """
            Заменяет атрибут в теле класса.

            Hint ranges landing INSIDE a multiline attribute (e.g. an element
            of a list literal) are widened to the enclosing
            ``ast.Assign``/``ast.AnnAssign`` full span. A final syntactic
            validation gate guarantees the returned content parses.

            Args:
                instruction:
                    - target_class: Имя класса
                    - replace_pattern: Старая строка атрибута (полностью или частично)
                    - code: Новая строка атрибута
            """
            from app.agents.feedback_handler import StagingErrorType

            target_class = instruction.target_class
            replace_pattern = instruction.replace_pattern
            target_attribute = instruction.target_attribute
            code = instruction.code

            if not target_class or (not replace_pattern and not target_attribute):
                return ModifyResult(
                    success=False,
                    new_content=existing_content,
                    message="target_class and (replace_pattern or target_attribute) required for REPLACE_IN_CLASS",
                )

            lines = existing_content.splitlines(keepends=True)

            ts_parser = _get_tree_sitter_parser()
            if ts_parser is None:
                return ModifyResult(
                    success=False,
                    new_content=existing_content,
                    message="Tree-sitter parser not available",
                )

            parse_result = ts_parser.parse(existing_content)
            class_info = parse_result.get_class(target_class)

            if class_info is None:
                return ModifyResult(
                    success=False,
                    new_content=existing_content,
                    message=f"Class '{target_class}' not found",
                )

            # Получаем отступ класса
            class_indent = class_info.indent
            body_indent = class_indent + self.default_indent

            # Ищем заменяемую строку в теле класса
            class_start = class_info.span.start_line - 1
            class_end = class_info.span.end_line

            target_line_idx = -1
            target_match_end = -1

            _hint_used_range = False
            if instruction.replace_pattern_line is not None and replace_pattern:
                hint_result = self._try_pattern_at_line(
                    lines, replace_pattern,
                    instruction.replace_pattern_line,
                    instruction.replace_pattern_line_end,
                    scope_start=class_start,
                    scope_end=class_end,
                )
                if hint_result is not None:
                    hint_start, hint_end = hint_result
                    # Validate BOTH ends of the returned range against class bounds
                    _hint_used_range = True
                    if class_start <= hint_start and hint_end <= class_end:
                        # Authoritative hint range: a proven exact textual
                        # range with a valid hint must NOT be widened to the
                        # whole assignment (mandatory plan §2.3.7) — the
                        # exact range is applied and the ast.parse gate
                        # decides success or a safe refusal.
                        target_line_idx = hint_start
                        target_match_end = hint_end

                        _hinted_line_indent = None
                        if 0 <= target_line_idx < len(lines):
                            _hinted_line_exp = lines[target_line_idx].expandtabs(4)
                            _hinted_line_indent = len(_hinted_line_exp) - len(_hinted_line_exp.lstrip(' '))

                        if _hinted_line_indent is None:
                            logger.warning(
                                f"REPLACE_IN_CLASS: hint line {instruction.replace_pattern_line} "
                                f"is out of range (file has {len(lines)} lines); "
                                f"falling back to pattern search"
                            )
                            target_line_idx = -1
                            target_match_end = -1
                        elif _hinted_line_indent > body_indent:
                            logger.warning(
                                f"REPLACE_IN_CLASS: hint line {instruction.replace_pattern_line} "
                                f"points inside a multi-line class-level expression "
                                f"(indent={_hinted_line_indent} > body_indent={body_indent}); "
                                f"falling back to pattern search"
                            )
                            target_line_idx = -1
                            target_match_end = -1
                        logger.info(
                            f"REPLACE_IN_CLASS: Line hint {instruction.replace_pattern_line}"
                            f"{'-' + str(instruction.replace_pattern_line_end) if instruction.replace_pattern_line_end else ''} "
                            f"matched, using direct replacement at lines {hint_start + 1}-{hint_end}"
                        )
                    else:
                        logger.debug(
                            f"REPLACE_IN_CLASS: Line hint {instruction.replace_pattern_line} "
                            f"is outside class '{target_class}' bounds, falling back to search"
                        )
                else:
                    logger.debug(
                        f"REPLACE_IN_CLASS: Line hint {instruction.replace_pattern_line} did not match, "
                        f"falling back to standard search"
                    )

            if target_line_idx == -1:
                def _expand_replace_range(start_idx: int, end_idx: int) -> Tuple[int, int]:
                    """Expand the found replacement range to the full expression."""
                    s_idx, e_idx = start_idx, end_idx

                    try:
                        s_idx, e_idx = self._expand_multiline_block(
                            lines, s_idx, e_idx, class_end
                        )
                    except Exception:
                        pass

                    try:
                        s_idx, e_idx = self._expand_compound_block_python(
                            lines, s_idx, e_idx, class_end
                        )
                    except Exception:
                        pass

                    return s_idx, e_idx

                if replace_pattern:
                    ml_start, ml_end = self._find_multiline_match(
                        lines, replace_pattern, class_start, class_end
                    )

                    if ml_start is not None and ml_end is not None:
                        target_line_idx, target_match_end = _expand_replace_range(
                            ml_start, ml_end
                        )
                    else:
                        for i in range(class_start, class_end):
                            line = lines[i]
                            line_stripped = line.strip()
                            line_indent = len(line) - len(line.lstrip())

                            if line_indent == body_indent and replace_pattern in line_stripped:
                                target_line_idx, target_match_end = _expand_replace_range(
                                    i, i + 1
                                )
                                break

                if target_line_idx == -1 and target_attribute:
                    for i in range(class_start, class_end):
                        line = lines[i]
                        line_stripped = line.strip()
                        line_indent = len(line) - len(line.lstrip())

                        if line_indent == body_indent and (
                            line_stripped.startswith(f"{target_attribute} = ")
                            or line_stripped.startswith(f"{target_attribute}:")
                        ):
                            target_line_idx, target_match_end = _expand_replace_range(
                                i, i + 1
                            )
                            break

            if target_line_idx == -1:
                pattern_desc = replace_pattern if replace_pattern else f"attribute '{target_attribute}'"
                return ModifyResult(
                    success=False,
                    new_content=existing_content,
                    message=f"Pattern or attribute '{pattern_desc}' not found in class '{target_class}'",
                )

            # === RANGE WIDENING: locate enclosing Assign/AnnAssign ===
            def _widen_range_to_statement(
                s_idx: int, e_idx: int
            ) -> Tuple[int, int]:
                """Widen ``[s_idx, e_idx)`` to the enclosing ast.Assign/AnnAssign span.

                Silently returns the input range on AST failure or when no
                enclosing assignment is found. A hint pointing at the HEADER
                of a multiline attribute is a no-op (range already covers).
                """
                try:
                    try:
                        _tree = ast.parse(existing_content)
                    except Exception:
                        return s_idx, e_idx

                    _target_class_node = None
                    for _n in ast.walk(_tree):
                        if isinstance(_n, ast.ClassDef) and _n.name == target_class:
                            _target_class_node = _n
                            break

                    if _target_class_node is None:
                        return s_idx, e_idx

                    _stmt_match = None
                    for _child in ast.iter_child_nodes(_target_class_node):
                        if not isinstance(_child, (ast.Assign, ast.AnnAssign)):
                            continue
                        _stmt_end = getattr(_child, 'end_lineno', _child.lineno)
                        if (_child.lineno - 1) <= s_idx <= (_stmt_end - 1):
                            _stmt_match = _child
                            break

                    if _stmt_match is None:
                        return s_idx, e_idx

                    _new_start = _stmt_match.lineno - 1
                    _new_end = getattr(_stmt_match, 'end_lineno', _stmt_match.lineno)
                    # Only accept widening when it lies inside class bounds.
                    if _new_start >= class_start and _new_end <= class_end:
                        return _new_start, _new_end
                    return s_idx, e_idx
                except Exception:
                    return s_idx, e_idx

            # Whole-assignment widening is a legacy NO-HINT behaviour only:
            # with an explicit hint the proven exact range is never widened.
            if not _hint_used_range:
                target_line_idx, target_match_end = _widen_range_to_statement(
                    target_line_idx, target_match_end
                )

            # SAFE: Do not touch LLM indentation. Insert exactly as generated (AS-IS).
            formatted_code = code.expandtabs(4)
            if not formatted_code.endswith('\n'):
                formatted_code += '\n'

            old_lines_count = target_match_end - target_line_idx
            if old_lines_count <= 0:
                return ModifyResult(
                    success=False,
                    new_content=existing_content,
                    message=f"Invalid match range: target_line_idx={target_line_idx}, target_match_end={target_match_end}",
                )

            # Replace the matched range with the new code using slice assignment
            replacement_lines = formatted_code.splitlines(keepends=True)
            lines[target_line_idx:target_match_end] = replacement_lines
            new_content = ''.join(lines)

            # === FINAL VALIDATION GATE ===
            if not self._validate_full_content(new_content):
                logger.debug(
                    f"REPLACE_IN_CLASS: _validate_full_content failed for "
                    f"{target_class}, restoring original content"
                )
                return ModifyResult(
                    success=False,
                    new_content=existing_content,
                    message="REPLACE_IN_CLASS produced invalid syntax",
                    error_type=StagingErrorType.SYNTAX_VALIDATION_FAILED,
                )
            if not self._validate_structural_integrity(existing_content, new_content):
                logger.debug(
                    f"REPLACE_IN_CLASS: _validate_structural_integrity failed for "
                    f"{target_class}, restoring original content"
                )
                return ModifyResult(
                    success=False,
                    new_content=existing_content,
                    message="REPLACE_IN_CLASS produced invalid syntax",
                    error_type=StagingErrorType.SYNTAX_VALIDATION_FAILED,
                )

            new_lines_count = len(replacement_lines)
            lines_added = max(0, new_lines_count - old_lines_count)
            lines_removed = max(0, old_lines_count - new_lines_count)

            return ModifyResult(
                success=True,
                new_content=new_content,
                message=f"Replaced attribute in class '{target_class}'",
                changes_made=[f"Replaced lines {target_line_idx + 1}-{target_match_end} in {target_class}"],
                lines_added=lines_added,
                lines_removed=lines_removed,
            )
    
    def _find_multiline_match(self, source_lines: List[str], pattern: str, start_idx: int, end_idx: int) -> Tuple[Optional[int], Optional[int]]:
        """
        Finds a multi-line pattern within a range of source lines.

        PRIMARY is a delegation to the unified exact contract
        ``_find_text_match_in_scope`` (strict on content, tolerant only to
        leading/trailing whitespace, tabs, ``\\r\\n`` and a final newline).
        Zero or ambiguous exact matches return ``(None, None)`` — the first
        hit is never returned and no quote/fuzzy normalisation happens here.

        A proven exact match is returned verbatim: it is never extended by
        bracket balancing or to a whole AST node. Bracket/whole-node
        extension is permitted only in the documented legacy whole-node
        fallback paths taken by callers when there is no exact match and no
        line hint.
        """
        match = self._find_text_match_in_scope(
            source_lines, pattern, start_idx, end_idx,
        )
        if match is None:
            return (None, None)
        return match
    
    def _split_pattern_into_lines(self, pattern: str) -> List[str]:
        """
        Split ``pattern`` on physical line endings only (escape-aware).

        ``\\r\\n`` is normalised to ``\\n`` and a trailing final newline is
        ignored. Escape TEXT (``\\n``, ``\\\\n``, ``\\\\\\\\n``, literal
        ``\\r\\n`` four-character sequences) is never converted into extra
        lines because it contains no physical newline. Blank pattern lines
        are retained in the returned list.
        """
        if pattern is None:
            return []
        normalized = pattern.replace('\r\n', '\n').replace('\r', '\n')
        if normalized.endswith('\n'):
            normalized = normalized[:-1]
        return normalized.split('\n')

    def _normalize_pattern_line(self, line: str) -> str:
        """
        Tolerant ONLY at line boundaries: expand tabs, map ``\\xa0`` to a
        plain space, strip leading/trailing whitespace (including the line
        ending). Interior whitespace, quotes, backslashes, escape sequences
        and ordering remain byte-identical.
        """
        if line is None:
            return ''
        expanded = line.replace('\xa0', ' ').expandtabs(4)
        return expanded.strip()

    def _count_text_matches_in_scope(
        self,
        lines: List[str],
        pattern: str,
        scope_start: int,
        scope_end: int,
    ) -> List[Tuple[int, int]]:
        """
        Return every exact textual match as 0-indexed
        ``(match_start, match_end_exclusive)``.

        Matching is a line-sequence comparison using
        ``_split_pattern_into_lines`` + ``_normalize_pattern_line``: every
        non-empty pattern line must equal the corresponding file line; blank
        pattern/file lines are treated as separators only and a non-empty
        pattern line is never satisfied by a blank file line. Order is
        preserved; ``match_end`` is exclusive immediately after the last
        matched non-empty line. The result never leaves
        ``[scope_start, scope_end)``. No AST, bracket-balancing, fuzzy or
        quote/aggressive normalisation is involved.
        """
        pattern_lines_raw = self._split_pattern_into_lines(pattern)
        non_empty = [
            self._normalize_pattern_line(pl)
            for pl in pattern_lines_raw
            if self._normalize_pattern_line(pl)
        ]
        if not non_empty:
            return []

        upper = max(0, min(scope_end, len(lines)))
        lower = max(0, min(scope_start, upper))
        norm_file = [self._normalize_pattern_line(l) for l in lines]

        matches: List[Tuple[int, int]] = []
        n = len(non_empty)
        for i in range(lower, upper):
            if norm_file[i] != non_empty[0]:
                continue
            file_idx = i + 1
            ok = True
            for k in range(1, n):
                while file_idx < upper and not norm_file[file_idx]:
                    file_idx += 1
                if file_idx >= upper or norm_file[file_idx] != non_empty[k]:
                    ok = False
                    break
                file_idx += 1
            if ok:
                matches.append((i, file_idx))
        return matches

    def _find_text_match_in_scope(
        self,
        lines: List[str],
        pattern: str,
        scope_start: int,
        scope_end: int,
        *,
        line_hint: Optional[int] = None,
        line_end: Optional[int] = None,
        allow_indent_tolerance: bool = True,
        allow_compat_fallback: bool = False,
    ) -> Optional[Tuple[int, int]]:
        """
        Single PRIMARY exact matcher (Tree-sitter is NOT invoked here).

        Comparison is strict on content and tolerant only to leading/trailing
        whitespace, tabs, ``\\r\\n``, ``\\xa0`` and a final newline. Forbidden
        here: ``"``→``'`` replacement, whitespace removal, escape rewriting,
        ``SequenceMatcher``, whole-node extension, bracket balancing.

        With a ``line_hint`` (1-indexed): the hint must lie wholly inside the
        scope; with ``line_end`` the inclusive ``[line_hint, line_end]`` range
        is AUTHORITATIVE (``hint_end_exclusive == line_end``) — the pattern is
        confirmed as an in-order line sequence inside the pinned range, but
        the range is never shrunk to the pattern length and never extended.
        Without ``line_end`` the returned end is the actual last matched
        pattern line, never derived from ``code`` length. On mismatch there
        is no whole-file search and no compat fallback.

        Without a hint: 0 matches → ``None`` (caller maps to
        ``Pattern ... not found``); exactly 1 → that range; 2+ → ``None``
        (ambiguity is available to the caller via
        ``_count_text_matches_in_scope``). "First hit" is forbidden.
        ``allow_compat_fallback`` is only consulted by callers on a no-hint
        legacy path; compat is always disabled when a valid hint exists.
        """
        del allow_indent_tolerance, allow_compat_fallback
        if pattern is None:
            return None
        upper = max(0, min(scope_end, len(lines)))
        lower = max(0, min(scope_start, upper))
        pattern_lines_raw = self._split_pattern_into_lines(pattern)
        non_empty_pat = [
            t for t in (self._normalize_pattern_line(pl) for pl in pattern_lines_raw)
            if t
        ]
        if not non_empty_pat:
            return None

        if line_hint is not None:
            hint_start = line_hint - 1
            if hint_start < lower or hint_start >= upper:
                return None
            if line_end is not None:
                if line_end < line_hint or line_end > upper:
                    return None
                hint_end_exclusive = line_end
                range_norm = [
                    self._normalize_pattern_line(l)
                    for l in lines[hint_start:hint_end_exclusive]
                ]
                range_non_empty = [t for t in range_norm if t]
                # In-order subsequence confirmation inside the pinned range.
                pi = 0
                for ft in range_non_empty:
                    if pi < len(non_empty_pat) and ft == non_empty_pat[pi]:
                        pi += 1
                if pi != len(non_empty_pat):
                    return None
                return (hint_start, hint_end_exclusive)
            # No explicit end: match exactly the non-empty pattern lines in
            # order starting at the hint line (blank file lines skipped).
            if self._normalize_pattern_line(lines[hint_start]) != non_empty_pat[0]:
                return None
            file_idx = hint_start + 1
            match_end = hint_start + 1
            for p_txt in non_empty_pat[1:]:
                while file_idx < upper and not self._normalize_pattern_line(lines[file_idx]):
                    file_idx += 1
                if file_idx >= upper:
                    return None
                if self._normalize_pattern_line(lines[file_idx]) != p_txt:
                    return None
                file_idx += 1
                match_end = file_idx
            if match_end > upper:
                return None
            return (hint_start, match_end)

        # No hint: exact line-sequence count decides.
        matches = self._count_text_matches_in_scope(lines, pattern, lower, upper)
        if len(matches) == 1:
            return matches[0]
        return None

    def _find_compat_match_in_scope(
        self,
        lines: List[str],
        pattern: str,
        scope_start: int,
        scope_end: int,
    ) -> Optional[Tuple[int, int]]:
        """
        LEGACY compat matcher (functional preservation, never a PRIMARY path).

        Preserves the legacy ``replace('"', "'")``, ``normalize_aggressive()``
        (whitespace/quote removal) and the ``SequenceMatcher`` >= 0.90 fuzzy
        candidate search. Returns a range only when exactly one candidate
        exists inside the scope; zero or 2+ candidates → ``None``. A
        successful compat match emits a diagnostic warning. Compat never
        overrides a proven exact match, never runs with an explicit line hint
        (callers enforce this) and never silently modifies a different
        region. Callers remain responsible for all validation gates.
        """
        from difflib import SequenceMatcher

        def _compat(s: str) -> str:
            s = s.expandtabs(4).replace('\xa0', ' ').replace('"', "'")
            return ' '.join(s.split())

        def _compat_aggressive(s: str) -> str:
            s = s.expandtabs(4).replace('\xa0', '').replace('"', "'").replace("'", '')
            return ''.join(s.split())

        pat_lines = [ln for ln in (pattern or '').splitlines() if ln.strip()]
        if not pat_lines:
            return None
        upper = max(0, min(scope_end, len(lines)))
        lower = max(0, min(scope_start, upper))
        candidates: List[Tuple[int, int]] = []

        if len(pat_lines) == 1:
            target = _compat(pat_lines[0])
            target_aggr = _compat_aggressive(pat_lines[0])
            for i in range(lower, upper):
                if target and target in _compat(lines[i]):
                    candidates.append((i, i + 1))
                    continue
                if target_aggr and target_aggr in _compat_aggressive(lines[i]):
                    candidates.append((i, i + 1))
        else:
            window = len(pat_lines)
            pat_joined = '\n'.join(_compat(ln) for ln in pat_lines)
            pat_aggr_joined = ''.join(_compat_aggressive(ln) for ln in pat_lines)
            for i in range(lower, max(lower, upper - window + 1)):
                window_norm = '\n'.join(_compat(lines[i + j]) for j in range(window))
                ratio = SequenceMatcher(None, pat_joined, window_norm).ratio()
                if ratio >= 0.90:
                    candidates.append((i, i + window))
                    continue
                window_aggr = ''.join(
                    _compat_aggressive(lines[i + j]) for j in range(window)
                )
                if pat_aggr_joined and (
                    pat_aggr_joined in window_aggr or window_aggr in pat_aggr_joined
                ):
                    candidates.append((i, i + window))

        if len(candidates) == 1:
            logger.warning(
                f"Compat (legacy) pattern match used at lines "
                f"{candidates[0][0] + 1}-{candidates[0][1]} — no exact match "
                f"was available; all validation gates remain mandatory."
            )
            return candidates[0]
        return None
    def _extend_match_by_brackets(
        self,
        source_lines: List[str],
        match_start: int,
        match_end: int,
        scope_end: int,
    ) -> Tuple[int, int]:
        """
        Расширяет найденный диапазон [match_start, match_end) до конца полной
        скобочно-сбалансированной конструкции () [] {}.

        Если внутри найденного диапазона остаются незакрытые открывающие скобки
        (типично, когда replace_pattern короче реального многострочного выражения
        в файле и короче кода замены), двигает match_end вперёд до строки, где
        баланс восстанавливается. Это гарантирует, что замена удалит ВСЁ старое
        выражение целиком и после вставки более длинного кода не останется
        «хвоста», который ломает отступы (unexpected indent).

        Скобки внутри строк/комментариев игнорируются через _count_brace_delta.
        Если баланс не закрывается в пределах scope_end — диапазон не меняется
        (безопасный no-op, чтобы не вылезти за границы класса/метода).
        """
        balance = 0
        for idx in range(match_start, min(match_end, len(source_lines))):
            balance += self._count_brace_delta(source_lines[idx].rstrip('\r\n'))

        # Скобки внутри найденного диапазона уже сбалансированы — расширять нечего
        if balance <= 0:
            return match_start, match_end

        # Ищем строку, закрывающую оставшиеся открытые скобки
        for idx in range(match_end, min(scope_end, len(source_lines))):
            balance += self._count_brace_delta(source_lines[idx].rstrip('\r\n'))
            if balance <= 0:
                return match_start, idx + 1

        # Не нашли закрытие в пределах области — оставляем как есть
        return match_start, match_end    
    
    
    def _expand_multiline_block(
        self,
        lines: List[str],
        match_start: int,
        match_end: int,
        scope_end: int,
    ) -> Tuple[int, int]:
        """
        Expands a single-line match to cover the full multi-line expression.

        When ``_find_multiline_match`` finds a pattern like ``result = {`` as a
        single line (match_end == match_start + 1), the replacement would only
        remove that one line and leave the remaining lines of the dict/list/tuple
        orphaned.  This helper detects unclosed delimiters on the matched line
        and scans forward until the balancing close delimiter is found, then
        returns the expanded ``(match_start, new_match_end)``.

        Handles:
        - ``{}``, ``[]``, ``()`` including nested variants
        - String literals (skips brackets inside quotes)
        - Already-balanced single-line expressions (no expansion)
        - Edge case where match already spans multiple lines

        Args:
            lines: All source lines of the file (with line endings).
            match_start: Start index returned by ``_find_multiline_match``.
            match_end: End index returned by ``_find_multiline_match``.
            scope_end: Hard upper boundary (e.g. method/class end) — never
                       scan past this.

        Returns:
            ``(match_start, expanded_match_end)`` — unchanged if no expansion
            is needed.
        """
        # Only expand single-line matches
        # FIX: обрабатываем и однострочные, и многострочные совпадения.
        # Если паттерн короче реального выражения в файле, нужно добить
        # диапазон до закрывающей скобки.
        if match_end <= match_start:
            return match_start, match_end

        line_text = lines[match_start] if match_start < len(lines) else ""

        # --- Count open/close delimiters on the matched line, ignoring strings ---
        OPEN = {'{': '}', '[': ']', '(': ')'}
        CLOSE = set(OPEN.values())

        def count_delimiters(text: str) -> int:
            """Return net open-delimiter balance, skipping string literals."""
            balance = 0
            in_single = False
            in_double = False
            in_triple_single = False
            in_triple_double = False
            i = 0
            while i < len(text):
                c = text[i]
                # --- triple-quote detection (must come before single-quote) ---
                if not in_double and not in_triple_double:
                    if text[i:i+3] == "'''":
                        in_triple_single = not in_triple_single
                        i += 3
                        continue
                if not in_single and not in_triple_single:
                    if text[i:i+3] == '"""':
                        in_triple_double = not in_triple_double
                        i += 3
                        continue
                # --- single/double quote handling ---
                if not in_triple_single and not in_triple_double:
                    if c == "'" and not in_double:
                        in_single = not in_single
                        i += 1
                        continue
                    if c == '"' and not in_single:
                        in_double = not in_double
                        i += 1
                        continue
                # skip escaped characters
                if c == '\\' and i + 1 < len(text):
                    i += 2
                    continue
                # inside any string — skip
                if in_single or in_double or in_triple_single or in_triple_double:
                    i += 1
                    continue
                # --- comment detection (Python-style) ---
                if c == '#':
                    break  # rest of line is comment
                # --- delimiter counting ---
                if c in OPEN:
                    balance += 1
                elif c in CLOSE:
                    balance -= 1
                i += 1
            return balance
        
        # baza
        # FIX: считаем баланс по всему уже найденному диапазону,
        # а не только по первой строке.
        balance = 0
        for idx in range(match_start, min(match_end, len(lines))):
            balance += count_delimiters(lines[idx])

        # Если внутри найденного диапазона скобки уже сбалансированы,
        # расширять нечего.
        if balance <= 0:
            return match_start, match_end

        # --- Scan forward from current match end to find the balancing close ---
        for idx in range(match_end, min(scope_end, len(lines))):
            balance += count_delimiters(lines[idx])
            if balance <= 0:
                expanded_end = idx + 1
                logger.debug(
                    f"_expand_multiline_block: expanded match from "
                    f"[{match_start+1}:{match_end}] to [{match_start+1}:{expanded_end}]"
                )
                return match_start, expanded_end


        # Could not find the closing delimiter within scope — don't expand
        # (let the original single-line match proceed to avoid data loss)
        logger.debug(
            f"_expand_multiline_block: could not find closing delimiter "
            f"within scope (lines {match_start+1}..{scope_end}). "
            f"Keeping original match range."
        )
        return match_start, match_end

    def _expand_compound_block_python(self, lines: List[str], match_start: int, match_end: int, scope_end: int) -> Tuple[int, int]:
        """Expand a single-line match that landed on a Python compound-statement header (for/if/while/with/try/def/class/elif/else/except/finally and async variants) so the returned range covers the FULL block suite. PRIMARY strategy: re-parse the enclosing scope with tree-sitter via _find_anchor_node_python and use the matched node's real end_line — this is robust and avoids indentation heuristics. FALLBACK strategy (only if tree-sitter cannot resolve the node, e.g. an incomplete/invalid block): an indentation scan that consumes deeper-indented body lines plus chained clauses (elif/else/except/finally). Returns (match_start, expanded_match_end). Returns the input range unchanged when the matched line is not a compound header, the match already spans multiple lines, or on any failure (non-destructive)."""
        if match_end - match_start != 1:
            return match_start, match_end
        if match_start < 0 or match_start >= len(lines):
            return match_start, match_end

        try:
            header = lines[match_start].expandtabs(4)
            header_stripped = header.strip()
            if not header_stripped or header_stripped.startswith('#'):
                return match_start, match_end

            COMPOUND_PREFIXES = ('for ', 'if ', 'while ', 'with ', 'try', 'def ', 'class ', 'elif ', 'else', 'except', 'finally', 'async def ', 'async for ', 'async with ', 'match ', 'case ')
            is_keyword = any(header_stripped == kw.strip().rstrip(':') or header_stripped.startswith(kw) for kw in COMPOUND_PREFIXES)
            is_compound = header_stripped.endswith(':') and is_keyword

            if not is_compound:
                return match_start, match_end
        except Exception as e:
            logger.debug(f"_expand_compound_block_python header check failed: {e}")
            return match_start, match_end

        # PRIMARY — tree-sitter node boundary
        try:
            scope_lines = lines[match_start:min(scope_end, len(lines))]
            scope_text = ''.join(scope_lines)
            anchor_node = self._find_anchor_node_python(scope_text, header_stripped)
            if anchor_node is not None:
                node_end = anchor_node.get('end_line')
                if isinstance(node_end, int) and node_end >= 0:
                    ts_expanded_end = match_start + node_end + 1
                    ts_expanded_end = min(ts_expanded_end, scope_end, len(lines))
                    if ts_expanded_end > match_end:
                        logger.debug(f"_expand_compound_block_python: tree-sitter expanded match from [{match_start+1}:{match_end}] to [{match_start+1}:{ts_expanded_end}] (node_type={anchor_node.get('node_type')})")
                        return match_start, ts_expanded_end
        except Exception as e:
            logger.debug(f"_expand_compound_block_python: tree-sitter path failed, using fallback: {e}")

        # FALLBACK — indentation scan
        try:
            header_indent = len(header) - len(header.lstrip(' '))
            expanded_end = match_end
            idx = match_start + 1
            while idx < min(scope_end, len(lines)):
                cur = lines[idx]
                if cur.strip() == '':
                    idx += 1
                    continue
                cur_e = cur.expandtabs(4)
                cur_indent = len(cur_e) - len(cur_e.lstrip(' '))
                cur_s = cur_e.strip()
                if cur_indent > header_indent:
                    expanded_end = idx + 1
                    idx += 1
                    continue
                if cur_indent == header_indent:
                    if cur_s.endswith(':') and any(cur_s == c.rstrip(':') or cur_s.startswith(c) for c in ('elif ', 'else', 'except', 'finally')):
                        expanded_end = idx + 1
                        idx += 1
                        continue
                    else:
                        break
                else:  # cur_indent < header_indent
                    break

            while expanded_end > match_start + 1 and lines[expanded_end - 1].strip() == '':
                expanded_end -= 1

            if expanded_end > match_end:
                logger.debug(f"_expand_compound_block_python: heuristic expanded match from [{match_start+1}:{match_end}] to [{match_start+1}:{expanded_end}] (header_indent={header_indent})")
            return match_start, max(expanded_end, match_end)
        except Exception as e:
            logger.debug(f"_expand_compound_block_python fallback failed: {e}")
            return match_start, match_end


    def _try_pattern_at_line_radius(
        self,
        lines: List[str],
        pattern: str,
        line_number: int,
        line_end: Optional[int] = None,
        # Радиус тут, а именно насколько смещается
        radius: int = 5,
    ) -> Optional[Tuple[int, int]]:
        """
        АДДИТИВНЫЙ поиск-фолбэк для промахнувшегося line-hint в DIFF-режимах.

        Вызывается ТОЛЬКО когда явный хинт задан, а точная проверка
        ``_try_pattern_at_line`` вернула None (паттерна на закреплённой
        строке нет). Ищет паттерн в радиусе ±3 строк от указанной строки,
        НЕ ограничиваясь областью целевой сущности
        (TARGET_CLASS/METHOD/FUNCTION) — по требованию «искать не только
        по сущности, где расположено».

        Контракт совпадает с ``_try_pattern_at_line`` (точное построчное
        сравнение через ``_normalize_pattern_line``, толерантное только к
        граничным пробелам/табам/``\r\n``):

        - однострочный паттерн: строка совпадения должна начинаться
          в радиусе;
        - многострочный паттерн: в радиусе должна начинаться ПЕРВАЯ
          строка паттерна; остальные строки сверяются по порядку (пустые
          строки файла пропускаются), само совпадение может выходить
          за радиус;
        - явный ``line_end``: весь закреплённый диапазон сдвигается на
          каждое смещение из [-3, +3] (0 пропускается — он уже не
          сошёлся); сдвинутый диапазон остаётся авторитарным, как и
          раньше.

        Уникальность: фолбэк срабатывает ТОЛЬКО при ровно одном
        различном совпадении внутри окна радиуса; 0 или 2+ совпадений
        → None, и вызывающий код продолжает свой прежний путь без
        изменений.

        Возвращает ``(match_start, match_end)`` — 0-indexed, end
        exclusive, либо None. Чистый поиск: ничего не модифицирует и
        не обходит валидацию — все проверки вызывающего кода остаются
        нетронутыми.
        """
        if line_number is None or line_number < 1:
            return None
        if pattern is None or not lines:
            return None

        hint_start = line_number - 1
        file_end = len(lines)

        matches: List[Tuple[int, int]] = []

        if line_end is not None:
            # Диапазонный хинт: пробуем весь авторитарный диапазон со
            # сдвигом ±3 (границы диапазона остаются авторитарными).
            for offset in range(-radius, radius + 1):
                if offset == 0:
                    continue  # Точная проверка уже не сошлась.
                shifted_start = line_number + offset
                shifted_end = line_end + offset
                if shifted_start < 1 or shifted_end > file_end:
                    continue
                _res = self._try_pattern_at_line(
                    lines, pattern, shifted_start, shifted_end,
                )
                if _res is not None:
                    matches.append(_res)
        else:
            # Хинт без явного конца: старт паттерна должен попасть в
            # окно [hint-3, hint+3] (0-indexed), сам паттерн может быть
            # многострочным и выходить за окно.
            window_start = max(0, hint_start - radius)
            window_end = min(file_end, hint_start + radius + 1)
            for start in range(window_start, window_end):
                if start == hint_start:
                    continue  # Точная проверка уже не сошлась.
                _res = self._try_pattern_at_line(
                    lines, pattern, start + 1, None,
                )
                if _res is not None:
                    matches.append(_res)

        # Только различные диапазоны — детерминированный вердикт по
        # уникальности (2+ → неоднозначно, фолбэк не срабатывает).
        distinct: List[Tuple[int, int]] = []
        for m in matches:
            if m not in distinct:
                distinct.append(m)

        if len(distinct) == 1:
            return distinct[0]
        return None



    def _try_pattern_at_line(
        self,
        lines: List[str],
        pattern: str,
        line_number: int,
        line_end: Optional[int] = None,
        *,
        scope_start: Optional[int] = None,
        scope_end: Optional[int] = None,
    ) -> Optional[Tuple[int, int]]:
        """
        Проверяет совпадение паттерна на указанной строке (1-indexed) через
        единый точный контракт: сравнение построчное, толерантное ТОЛЬКО к
        граничным пробелам/табам/``\\r\\n`` (``_normalize_pattern_line``).

        Возвращает `(match_start, match_end)` — 0-indexed границы, где
        `match_end` exclusive — или None при несовпадении/невалидном хинте.

        Явный `line_end` АВТОРИТАТЕН: весь закреплённый диапазон
        `[line_number, line_end]` заменяется целиком, даже если
        `replace_pattern`/`code` короче; конец НИКОГДА не выводится из длины
        `code` или `replace_pattern`. Паттерн должен быть подтверждён как
        упорядоченная последовательность строк внутри диапазона.

        Keyword-only `scope_start`/`scope_end` (0-indexed, exclusive end)
        ограничивают допустимую область; при нарушении возвращается None.
        """
        if line_number is None or line_number < 1:
            return None
        hint_start = line_number - 1
        if hint_start >= len(lines):
            return None

        # === SCOPE validation for hint start ===
        if scope_start is not None and hint_start < scope_start:
            return None
        if scope_end is not None and hint_start >= scope_end:
            return None

        pattern_lines_raw = self._split_pattern_into_lines(pattern)
        non_empty_pat = [
            t for t in (self._normalize_pattern_line(pl) for pl in pattern_lines_raw)
            if t
        ]
        if not non_empty_pat:
            return None

        # Случай 1: явный диапазон — авторитарный, диапазон не сжимается
        if line_end is not None:
            if line_end < line_number or line_end > len(lines):
                return None
            hint_end_exclusive = line_end
            # Whole hint range must lie inside scope
            if scope_end is not None and hint_end_exclusive > scope_end:
                return None
            range_norm = [
                self._normalize_pattern_line(l)
                for l in lines[hint_start:hint_end_exclusive]
            ]
            range_non_empty = [t for t in range_norm if t]
            # In-order confirmation of the pattern inside the pinned range;
            # a shorter pattern never requires equality of every file line.
            pi = 0
            for ft in range_non_empty:
                if pi < len(non_empty_pat) and ft == non_empty_pat[pi]:
                    pi += 1
            if pi != len(non_empty_pat):
                return None
            return (hint_start, hint_end_exclusive)

        # Случай 2: одиночная строка паттерна
        if len(non_empty_pat) == 1:
            if self._normalize_pattern_line(lines[hint_start]) == non_empty_pat[0]:
                match_end = hint_start + 1
                if match_end > len(lines):
                    return None
                if scope_end is not None and match_end > scope_end:
                    return None
                return (hint_start, match_end)
            return None

        # Случай 3: многострочный паттерн без явного конца
        if self._normalize_pattern_line(lines[hint_start]) != non_empty_pat[0]:
            return None
        file_idx = hint_start + 1
        match_end = hint_start + 1
        for pattern_line in non_empty_pat[1:]:
            while file_idx < len(lines) and not self._normalize_pattern_line(lines[file_idx]):
                file_idx += 1
            if file_idx >= len(lines):
                return None
            if self._normalize_pattern_line(lines[file_idx]) != pattern_line:
                return None
            file_idx += 1
            match_end = file_idx

        if match_end > len(lines):
            return None
        if scope_end is not None and match_end > scope_end:
            return None
        return (hint_start, match_end)
    
    def _replace_in_method(
        self,
        existing_content: str,
        instruction: ModifyInstruction
    ) -> ModifyResult:
        """
        Заменяет конкретную строку или блок внутри метода.
        
        Args:
            instruction:
                - target_class: Имя класса (опционально)
                - target_method: Имя метода
                - replace_pattern: Что заменять
                - code: На что заменять
        
        ВАЖНО: line_indent берётся ТОЛЬКО из lines[match_start] (строка файла,
        где найден replace_pattern). _resolve_insertion_indent_python НЕ вызывается.
        """
        target_class = instruction.target_class
        # FIX: Sanitize method name
        target_method = instruction.target_method.strip().rstrip('()') if instruction.target_method else None
        replace_pattern = instruction.replace_pattern
        code = instruction.code
        
        if not target_method or not replace_pattern:
            return ModifyResult(
                success=False,
                new_content=existing_content,
                message="target_method and replace_pattern required for REPLACE_IN_METHOD",
            )
        
        lines = existing_content.splitlines(keepends=True)
        
        ts_parser = _get_tree_sitter_parser()
        if ts_parser is None:
            return ModifyResult(
                success=False,
                new_content=existing_content,
                message="Tree-sitter parser not available",
            )
        
        parse_result = ts_parser.parse(existing_content)
        
        # Получаем информацию о методе
        method_info = None
        if target_class:
            method_info = parse_result.get_method(target_class, target_method)
        else:
            # Ищем как функцию
            method_info = parse_result.get_function(target_method)
        
        if method_info is None:
            target_name = f"{target_class}.{target_method}" if target_class else target_method
            return ModifyResult(
                success=False,
                new_content=existing_content,
                message=f"Method/function '{target_name}' not found",
            )
        
        # Находим диапазон метода
        method_start = method_info.span.start_line - 1
        method_end = method_info.span.end_line
        
    # ═══════════════════════════════════════════════════════════════════
    # 🔍 DIAGNOSTIC: Tree-sitter span vs. replace_pattern (read-only)
    # ═══════════════════════════════════════════════════════════════════
        try:
            _diag_rp = (replace_pattern or "").strip()
            _diag_target = f"{target_class}.{target_method}" if target_class else target_method
            _diag_total_lines = len(lines)
            _diag_span_size = method_end - method_start
            
            print(f"\n{'─'*70}")
            print(f"🔍 [DIAG-REPLACE] target='{_diag_target}'")
            print(f"   Tree-sitter span: lines [{method_start + 1} .. {method_end}] "
                f"({_diag_span_size} lines)")
            print(f"   File total lines: {_diag_total_lines}")
            print(f"   has_errors inside: {method_info.has_errors}")
            
            if _diag_rp:
                _diag_method_lines = lines[method_start:method_end]
                # Нормализованный поиск (как в _find_multiline_match)
                _diag_rp_norm = ' '.join(_diag_rp.split())
                _diag_in_span = any(
                    _diag_rp in l or _diag_rp_norm in ' '.join(l.split())
                    for l in _diag_method_lines
                )
                _diag_in_file = any(
                    _diag_rp in l or _diag_rp_norm in ' '.join(l.split())
                    for l in lines
                )
                
                # Показываем первые 60 символов паттерна
                _diag_rp_short = _diag_rp[:80] + "..." if len(_diag_rp) > 80 else _diag_rp
                print(f"   Replace pattern:  {_diag_rp_short!r}")
                print(f"   → in method span: {'✅ YES' if _diag_in_span else '❌ NO'}")
                print(f"   → in full file:   {'✅ YES' if _diag_in_file else '❌ NO'}")
                
                if _diag_in_file and not _diag_in_span:
                    print(f"\n   ⚠️  PATTERN OUTSIDE TREE-SITTER SPAN!")
                    for _i, _line in enumerate(lines):
                        if _diag_rp in _line or _diag_rp_norm in ' '.join(_line.split()):
                            _in_marker = "IN span" if method_start <= _i < method_end else "OUTSIDE"
                            print(f"     Line {_i + 1:5d} [{_in_marker:>8s}]: "
                                f"{_line.rstrip()[:100]!r}")
                
                elif not _diag_in_file:
                    print(f"\n   🔴 PATTERN NOT FOUND ANYWHERE!")
                    # Показать первые 30 символов паттерна для ручного поиска
                    _diag_first_line = _diag_rp.split('\n')[0][:60]
                    print(f"   First line of pattern: {_diag_first_line!r}")
                    # Ищем похожие
                    _similar = [(i, l.rstrip()) for i, l in enumerate(lines)
                                if any(word in l for word in _diag_first_line.split()[:3])
                                and l.strip()]
                    if _similar:
                        print(f"   Lines containing similar words:")
                        for _i, _l in _similar[:5]:
                            print(f"     Line {_i + 1:5d}: {_l[:100]!r}")
                
                # Всегда показываем, что будет ЗАМЕЩЕНО (если найдено)
                if _diag_in_span:
                    _diag_match_start = None
                    for _i, _ml in enumerate(_diag_method_lines):
                        if _diag_rp in _ml:
                            _diag_match_start = _i
                            break
                    if _diag_match_start is not None:
                        _abs_line = method_start + _diag_match_start + 1
                        print(f"\n   📍 Will REPLACE at line {_abs_line}:")
                        for _s in range(max(0, _diag_match_start - 1),
                                        min(len(_diag_method_lines), _diag_match_start + 4)):
                            _abs = method_start + _s + 1
                            _marker = " ← MATCH" if _s == _diag_match_start else ""
                            print(f"     {_abs:5d}: "
                                f"{_diag_method_lines[_s].rstrip()[:80]!r}{_marker}")
            
            print(f"{'─'*70}\n")
        except Exception as _diag_err:
            print(f"⚠️ [DIAG-REPLACE] Diagnostic failed: {_diag_err}")
    # ═══════════════════════════════════════════════════════════════════        
        
        # ⭐ НОВОЕ: Проверка опционального хинта номера строки от ИИ.
        match_start = None
        match_end = None

        # Xoчy vibe
        if instruction.replace_pattern_line is not None:
            hint_result = self._try_pattern_at_line(
                lines, replace_pattern,
                instruction.replace_pattern_line,
                instruction.replace_pattern_line_end,
                scope_start=method_start,
                scope_end=method_end,
            )
            
            if hint_result is not None:
                if hint_result[0] < method_start or hint_result[1] > method_end:
                    logger.debug(
                        f"REPLACE_IN_METHOD: line hint {instruction.replace_pattern_line} "
                        f"outside method bounds [{method_start}:{method_end}], ignored"
                    )
                    match_start = None
                    match_end = None
                else:
                    match_start, match_end = hint_result
                    if instruction.replace_pattern_line_end is None:
                        # No explicit end: a proven single-line match may be
                        # widened to the full expression/compound block, but
                        # a proven match with a complete exact pattern and/or
                        # a valid line_end must NOT be expanded to a whole
                        # compound node, and an explicit range is never
                        # compressed or extended by `code` length.
                        match_start, match_end = self._expand_multiline_block(
                            lines, match_start, match_end, method_end
                        )
                        match_start, match_end = self._expand_compound_block_python(
                            lines, match_start, match_end, method_end
                        )
                    # Re-verify the (possibly widened) range stays inside the method.
                    if match_start < method_start or match_end > method_end:
                        match_start = None
                        match_end = None
                if match_start is not None:
                    logger.info(
                        f"REPLACE_IN_METHOD: Line hint {instruction.replace_pattern_line} matched, "
                        f"using direct replacement at lines {match_start + 1}-{match_end}"
                    )

        if match_start is None:
            # === ОГРАНИЧЕНИЕ ОБЛАСТИ ПОИСКА ЧЕРЕЗ insert_after / insert_before ===
            search_start = method_start
            search_end = method_end
            
            target_name = f"{target_class}.{target_method}" if target_class else target_method

            if instruction.insert_after:
                anchor_res = self._find_unique_anchor(lines, instruction.insert_after, search_start, search_end)
                if not anchor_res['found'] or not anchor_res['unique']:
                    return ModifyResult(
                        success=False,
                        new_content=existing_content,
                        message=f"Anchor for insert_after '{instruction.insert_after}' not found or ambiguous in '{target_name}'",
                    )
                # Сдвигаем начало поиска строго ПОСЛЕ якоря
                search_start = max(search_start, anchor_res['match_end'])
                if search_start >= search_end:
                    return ModifyResult(
                        success=False,
                        new_content=existing_content,
                        message=f"Invalid scope: insert_after '{instruction.insert_after}' leaves no room for replace_pattern in '{target_name}'",
                    )

            if instruction.insert_before:
                anchor_res = self._find_unique_anchor(lines, instruction.insert_before, search_start, search_end)
                if not anchor_res['found'] or not anchor_res['unique']:
                    return ModifyResult(
                        success=False,
                        new_content=existing_content,
                        message=f"Anchor for insert_before '{instruction.insert_before}' not found or ambiguous in '{target_name}'",
                    )
                # Сдвигаем конец поиска строго ДО якоря
                search_end = min(search_end, anchor_res['line_number'])
                if search_start >= search_end:
                    return ModifyResult(
                        success=False,
                        new_content=existing_content,
                        message=f"Invalid scope: insert_before '{instruction.insert_before}' leaves no room for replace_pattern in '{target_name}'",
                    )

            # Используем _find_multiline_match для поиска паттерна в ограниченном диапазоне
            match_start, match_end = self._find_multiline_match(lines, replace_pattern, search_start, search_end)
            
            # Expand single-line match to cover full multi-line expression
            # ВАЖНО: передаем search_end вместо method_end, чтобы расширение блоков
            # не вышло за пределы разрешенной области (не "съело" якорь INSERT_BEFORE)
            if match_start is not None and match_end is not None:
                match_start, match_end = self._expand_multiline_block(
                    lines, match_start, match_end, search_end
                )
                match_start, match_end = self._expand_compound_block_python(
                    lines, match_start, match_end, search_end
                )       
        
            # Fallback: search for comment pattern with exact unique match
            if match_start is None and replace_pattern.strip().startswith('#'):
                comment_pattern = replace_pattern.strip()
                matches = []
                for i in range(method_start, method_end):
                    if i < len(lines):
                        line_stripped = lines[i].strip()
                        if line_stripped == comment_pattern:
                            matches.append(i)
                
                if len(matches) == 1:
                    match_start = matches[0]
                    match_end = matches[0] + 1
                    logger.debug(f"Found unique comment anchor '{comment_pattern}' at line {match_start + 1}")
        
            # Check if match_start is None
            if match_start is None:
                target_name = f"{target_class}.{target_method}" if target_class else target_method
                
                # Check for ambiguity to provide a precise error
                pattern_lines = [line.strip() for line in replace_pattern.splitlines() if line.strip()]
                if len(pattern_lines) == 1:
                    target = pattern_lines[0]
                    count = sum(1 for line in lines[method_start:method_end] if target in line)
                    if count > 1:
                        return ModifyResult(
                            success=False,
                            new_content=existing_content,
                            message=f"Ambiguous replace_pattern: {count} occurrences found in '{target_name}'",
                        )
                
                return ModifyResult(
                    success=False,
                    new_content=existing_content,
                    message=f"Pattern '{replace_pattern}' not found in '{target_name}'",
                )        
        
        # line_indent — ЕДИНСТВЕННЫЙ ИСТОЧНИК: строка файла где найден replace_pattern.
        # Шаг 1: вычислить базовый отступ строки-паттерна.
        old_line = lines[match_start]
        expanded_old = old_line.expandtabs(4)
        line_indent = len(expanded_old) - len(expanded_old.lstrip(' '))
        logger.debug(
            f"_replace_in_method: text-derived line_indent={line_indent} "
            f"(from lines[{match_start}], content={old_line.rstrip()!r})"
        )

        # Шаг 2: уточнение для случая когда replace_pattern — block-header.
        # Контракт: "для первой строки CODE BLOCK добавляем столько отступов,
        # сколько было у replace pattern". Это line_indent — уже правильно.
        # НО: если CODE BLOCK содержит составной оператор (if/for/def/...) и
        # replace_pattern сам является block-header — нормализация должна
        # применять line_indent к первой строке CODE BLOCK и сохранять
        # относительные отступы внутри. _normalize_block_for_insertion делает
        # именно это через _strip_code_block_to_zero_base + effective_indent.
        # Дополнительного уточнения через _find_container_indent_at_insertion
        # НЕ требуется: для REPLACE мы ЗАМЕНЯЕМ паттерн, а не ВСТАВЛЯЕМ после него.
        # Отступ первой строки CODE BLOCK = отступ replace_pattern = line_indent. ✅

        _method_lines_for_norm = lines[method_start:method_end]
        _method_text_for_norm = ''.join(_method_lines_for_norm)

        # Шаг 3: если replace_pattern является block-header и CODE BLOCK
        # НЕ содержит того же заголовка (т.е. LLM написал только тело),
        # нужно добавить +4 к line_indent. Проверяем это через
        # _find_container_indent_at_insertion с insert_after=True
        # (смысл: "какой отступ у тела этого блока?").
        # Шаг 3: если replace_pattern является block-header и CODE BLOCK
        # НЕ содержит того же заголовка (т.е. LLM написал только тело),
        # нужно добавить +4 к line_indent. Проверяем это через анализ CODE BLOCK.
        _replace_stripped = next(
            (ln.strip() for ln in replace_pattern.splitlines() if ln.strip()),
            replace_pattern.strip()
        )
        _code_first_stripped = next(
            (ln.strip() for ln in code.splitlines() if ln.strip()),
            ''
        )
        # Определяем: является ли replace_pattern block-header
        _BLOCK_HEADER_PREFIXES = (
            'if ', 'for ', 'while ', 'with ', 'try:', 'def ', 'class ',
            'async def ', 'async for ', 'async with ', 'match ',
        )
        _replace_is_block_header = (
            _replace_stripped.endswith(':') and
            any(
                _replace_stripped == kw or _replace_stripped.startswith(kw)
                for kw in _BLOCK_HEADER_PREFIXES
            )
        )
        # Определяем: расширенный match охватывает больше одной строки?
        # Если match_end > match_start + 1, значит _expand_compound_block_python
        # захватил тело блока — CODE BLOCK заменяет header+body → не нужен +4.
        _match_is_single_line = (match_end - match_start) <= 1

        # Определяем: CODE BLOCK начинается с того же block-header что replace_pattern,
        # или CODE BLOCK НЕ содержит block-header вообще (только тело).
        _code_first_is_block_header = (
            _code_first_stripped.endswith(':') and
            any(
                _code_first_stripped == kw or _code_first_stripped.startswith(kw)
                for kw in _BLOCK_HEADER_PREFIXES
            )
        )
        # Применяем +4 ТОЛЬКО если:
        # 1. replace_pattern — block-header
        # 2. match расширился не более чем на 1 строку (только заголовок)
        # 3. CODE BLOCK НЕ начинается с block-header (т.е. LLM дал только тело)
        _code_omits_header = (
            _replace_is_block_header and
            _match_is_single_line and
            not _code_first_is_block_header
        )
        if _code_omits_header:
            # CODE BLOCK содержит только тело → первая строка должна иметь line_indent+4
            _body_indent = line_indent + 4
            logger.debug(
                f"_replace_in_method: replace_pattern is block-header, code omits header → "
                f"body_indent={_body_indent} (line_indent={line_indent}+4)"
            )
        else:
            # Стандартный случай: CODE BLOCK начинается с той же строки что и паттерн,
            # или match охватил весь блок (header+body) → используем line_indent
            _body_indent = line_indent
            logger.debug(
                f"_replace_in_method: standard replace, body_indent={_body_indent}"
            )

        formatted_code = self._normalize_block_for_insertion(
            code,
            _body_indent,
            file_path=None,
            method_text=_method_text_for_norm,
            anchor=replace_pattern,
            mode='replace',
            target_class=target_class,
            target_method=target_method,
        )

        # Ensure newline at end of formatted code
        if not formatted_code.endswith('\n'):
            formatted_code += '\n'
        
        # Replace lines
        if '\n' in formatted_code.rstrip('\n'):
            new_lines = lines[:match_start] + [formatted_code] + lines[match_end:]
        else:
            new_lines = lines[:match_start] + [formatted_code] + lines[match_end:]
        
        new_content = ''.join(new_lines)

        # Full-file quick check (ast.parse для Python) + non-destructive fallback
        emitted_code = formatted_code
        _syntax_ok = self._validate_full_content(new_content, file_path=None)
        _struct_ok = _syntax_ok and self._validate_structural_integrity(existing_content, new_content)
        if not _syntax_ok or not _struct_ok:
            reason = "syntax" if not _syntax_ok else "structural integrity"
            # Получить конкретное сообщение ошибки ast.parse для терминала
            _ast_error_msg = ''
            if not _syntax_ok:
                try:
                    ast.parse(new_content)
                except SyntaxError as _se:
                    _ast_error_msg = f"SyntaxError: {_se.msg} (line {_se.lineno})"
                except Exception as _e:
                    _ast_error_msg = f"{type(_e).__name__}: {_e}"
            print(
                f"\033[33m[NORMALIZE REPLACE_IN_METHOD]\033[0m "
                f"ast.parse нашёл ошибку после нормализации — "
                f"возвращён оригинальный код LLM. "
                f"Причина: {reason}. "
                + (f"Ошибка: {_ast_error_msg}" if _ast_error_msg else "")
            )
            logger.debug(
                f"_replace_in_method: full-file {reason} validation failed, "
                f"falling back to original un-normalized block"
            )
            fallback_code = code if code.endswith('\n') else code + '\n'
            fallback_lines = lines[:match_start] + [fallback_code] + lines[match_end:]
            new_content = ''.join(fallback_lines)
            emitted_code = fallback_code

            if not self._validate_full_content(new_content, file_path=None):
                _replaced_target = f"{target_class}.{target_method}" if target_class else target_method
                _pattern_preview = (replace_pattern or '')[:40]
                logger.warning(
                    f"REPLACE_IN_METHOD: raw fallback for target '{_replaced_target}' "
                    f"(pattern '{_pattern_preview}') is still invalid — refusing the change"
                )
                return ModifyResult(
                    success=False,
                    new_content=existing_content,
                    message=(
                        f"REPLACE_IN_METHOD: raw fallback for target '{_replaced_target}' "
                        f"(pattern '{_pattern_preview}') is still invalid — refusing the change"
                    ),
                )


        # Store inserted block info for SyntaxChecker
        FileModifier._last_inserted_block = {
            "start_line": match_start,
            "end_line": match_start + len(emitted_code.splitlines()),
            "code": emitted_code,
            "target_indent": line_indent
        }

        return ModifyResult(
            success=True,
            new_content=new_content,
            message=f"Replaced code in {target_method}",
            changes_made=[f"Replaced lines {match_start + 1}-{match_end} in {target_method}"],
            lines_added=len(emitted_code.splitlines()),
            lines_removed=match_end - match_start,
        )
    
            
    def _insert_in_function(
        self,
        existing_content: str,
        instruction: ModifyInstruction
    ) -> ModifyResult:
        """
        Вставляет код внутрь функции.
        Делегирует в _patch_method, адаптируя target_function -> target_method.
        """
        if not instruction.target_function:
            return ModifyResult(
                success=False,
                new_content=existing_content,
                message="target_function is required for INSERT_IN_FUNCTION",
            )

        # Создаем копию инструкции, маппим target_function -> target_method
        patch_instruction = ModifyInstruction(
            mode=ModifyMode.PATCH_METHOD,
            code=instruction.code,
            target_method=instruction.target_function,  # ВАЖНО: маппим сюда!
            target_class=None,                          # Класса нет
            insert_after=instruction.insert_after,
            insert_before=instruction.insert_before,
            replace_pattern=instruction.replace_pattern,
            replace_pattern_line=instruction.replace_pattern_line,
            replace_pattern_line_end=instruction.replace_pattern_line_end,
            preserve_imports=instruction.preserve_imports,
            auto_format=instruction.auto_format,
            skip_normalization=instruction.skip_normalization  # FIX: Propagate flag
        )

        return self._patch_method(existing_content, patch_instruction)

    def _replace_in_function(
        self,
        existing_content: str,
        instruction: ModifyInstruction
    ) -> ModifyResult:
        """
        Заменяет строку внутри функции.
        Делегирует в _replace_in_method, адаптируя target_function -> target_method.
        """
        # FIX: Sanitize function name
        target_function = instruction.target_function.strip().rstrip('()') if instruction.target_function else None
        
        if not target_function or not instruction.replace_pattern:
            return ModifyResult(
                success=False,
                new_content=existing_content,
                message="target_function and replace_pattern required for REPLACE_IN_FUNCTION",
            )

        # Создаем копию инструкции, маппим target_function -> target_method
        replace_instruction = ModifyInstruction(
            mode=ModifyMode.REPLACE_IN_METHOD,
            code=instruction.code,
            target_method=target_function,  # ВАЖНО: маппим сюда!
            target_class=None,              # Класса нет
            replace_pattern=instruction.replace_pattern,
            replace_pattern_line=instruction.replace_pattern_line,  # ⭐ НОВОЕ
            replace_pattern_line_end=instruction.replace_pattern_line_end,
            insert_after=instruction.insert_after,
            insert_before=instruction.insert_before,
            preserve_imports=instruction.preserve_imports,
            auto_format=instruction.auto_format,
            skip_normalization=instruction.skip_normalization  # FIX: Propagate flag
        )
        
        return self._replace_in_method(existing_content, replace_instruction)

    
    def _add_new_function(
        self,
        existing_content: str,
        instruction: ModifyInstruction
    ) -> ModifyResult:
        """
        Добавляет новую функцию в файл.
        
        Args:
            instruction:
                - insert_after: После какой функции/класса вставить
                - code: Код новой функции (полностью, начиная с def)
        """
        code = instruction.code.strip()
        insert_after = instruction.insert_after
        # Проверка отключена: код может содержать условные определения функций (хаха, руками отключил, хотя просто скопировал ДАЖЕ ЭТО с веб версии ИИ)
        # (например, "if not AVAILABLE: async def stub(): ...")
        # Валидация синтаксиса выполняется позже через Tree-sitter.        
        
        
        lines = existing_content.splitlines(keepends=True)
                
        ts_parser = _get_tree_sitter_parser()
        if ts_parser is None:
            return ModifyResult(
                success=False,
                new_content=existing_content,
                message="Tree-sitter parser not available",
            )
        
        parse_result = ts_parser.parse(existing_content)
        
        parse_result = ts_parser.parse(existing_content)
        
        # 1. Ищем блок if __name__ == "__main__": (чтобы не вставлять после него)
        main_block_line = None
        for i, line in enumerate(lines):
            if re.match(r'^if\s+__name__\s*==\s*["\']__main__["\']\s*:', line.strip()):
                main_block_line = i
                break
        
        # По умолчанию вставляем в конец файла, НО если есть main-блок, то перед ним
        insert_line = len(lines)
        if main_block_line is not None:
            insert_line = main_block_line
        
        # 2. Если указан insert_after, ищем его и переопределяем insert_line
        if insert_after:
            found = False
            for func in parse_result.functions:
                if func.name == insert_after:
                    insert_line = func.span.end_line
                    found = True
                    break
            if not found:
                for cls in parse_result.classes:
                    if cls.name == insert_after:
                        insert_line = cls.span.end_line
                        found = True
                        break
        
        # 3. Нормализуем отступ функции (должен быть 0 для module-level)
        formatted_code = self._analyze_and_normalize_indent(code, 0).strip()
        
        # 4. Формируем отступы по PEP8 (2 пустые строки до и после для module-level)
        prefix = '\n\n\n'  # 2 blank lines before
        if insert_line == 0:
            prefix = ''
        elif insert_line > 0 and not lines[insert_line - 1].strip():
            prefix = '\n\n'
            if insert_line > 1 and not lines[insert_line - 2].strip():
                prefix = '\n'
        
        suffix = '\n\n\n'  # 2 blank lines after
        if insert_line == len(lines):
            suffix = '\n'
        elif insert_line < len(lines) and not lines[insert_line].strip():
            suffix = '\n\n'
            if insert_line + 1 < len(lines) and not lines[insert_line + 1].strip():
                suffix = '\n'
        
        formatted_code = prefix + formatted_code + suffix
        
        # Вставляем
        lines.insert(insert_line, formatted_code)
        new_content = ''.join(lines)        
        
        
        
        return ModifyResult(
            success=True,
            new_content=new_content,
            message=f"Added new function",
            changes_made=[f"Added function at line {insert_line + 1}"],
            lines_added=len(formatted_code.splitlines()),
        )
    
    def _replace_global(
        self,
        existing_content: str,
        instruction: ModifyInstruction
    ) -> ModifyResult:
        """Single fixed Python replace engine (``PY_REPLACE_EXISTING`` / ``REPLACE_GLOBAL``).

        Only ONE replace engine backs both the canonical
        ``PY_REPLACE_EXISTING`` name and the hidden ``REPLACE_GLOBAL``
        aliases; no specialised handler dispatcher (``_replace_import``,
        ``_replace_in_class``) is invoked here.

        Behaviour:
        - Target-request status and strict bounds are resolved once. A
          requested target with empty bounds returns unchanged content
          classified as ``REPLACE_PATTERN_NOT_FOUND`` before any textual or
          Tree-sitter search.
        - A line hint is a prioritized SOFT attempt: a valid in-scope match
          through ``_try_pattern_at_line`` remains a proven match, with
          explicit ranges authoritative only when actually proven. A missed
          hint continues into ordinary unique scoped search.
        - The inline-substring tier applies only when its pinned line lies
          wholly inside ``scope_start <= pinned_idx < scope_end``;
          out-of-range or out-of-scope hints skip this tier so a
          ``TARGET_CLASS`` never edits a global fragment outside the class.
        - The no-hint / soft-fallback sequence is preserved:
          ``_count_text_matches_in_scope`` uniqueness gate, then
          ``_find_compat_match_in_scope``, then the legacy Tree-sitter
          whole-node fallback. Every tier — including compat and whole-node
          fallback — is bounded by the same scope, and the whole-node
          fallback rejects any candidate whose ``[start_line, end_line + 1)``
          range falls outside the strict bounds while continuing to skip
          whole class/function definitions.
        - A proven textual match is FINAL: an invalid-syntax result returns
          ``SYNTAX_VALIDATION_FAILED`` and refuses whole-node fallback.
        - Downstream checks remain unchanged: ``_validate_full_content``,
          ``_validate_structural_integrity``, ``StagingErrorType`` values,
          ``ModifyResult`` structure, message formats, and exception
          recovery (including Tree-sitter / pyright integration).
        """
        from app.agents.feedback_handler import StagingErrorType

        replace_pattern = instruction.replace_pattern
        code = instruction.code

        if not replace_pattern:
            return ModifyResult(
                success=False,
                new_content=existing_content,
                message="replace_pattern required for REPLACE_GLOBAL",
            )

        lines = existing_content.splitlines(keepends=True)
        _total = len(lines)

        ts_parser = _get_tree_sitter_parser()
        if ts_parser is None:
            return ModifyResult(
                success=False,
                new_content=existing_content,
                message="Tree-sitter parser not available",
            )

        def _build_replacement(s_idx: int, e_idx: int) -> Optional[ModifyResult]:
            formatted_code = code
            if not formatted_code.endswith('\n'):
                formatted_code += '\n'
            old_count = e_idx - s_idx
            new_lines_list = lines[:s_idx] + [formatted_code] + lines[e_idx:]
            nc = ''.join(new_lines_list)
            _ok = self._validate_full_content(nc, file_path=None)
            _struct_ok = _ok and self._validate_structural_integrity(existing_content, nc)
            if not _ok or not _struct_ok:
                return None
            new_count = len(formatted_code.splitlines())
            return ModifyResult(
                success=True,
                new_content=nc,
                message="Replaced global statement",
                changes_made=[f"Replaced global statement at lines {s_idx + 1}-{e_idx}"],
                lines_added=max(0, new_count - old_count),
                lines_removed=max(0, old_count - new_count),
            )

        def _build_inline_replacement(line_idx: int, char_start: int, char_end: int) -> Optional[ModifyResult]:
            original_line = lines[line_idx]
            new_line = original_line[:char_start] + code + original_line[char_end:]
            new_lines_list = lines[:line_idx] + [new_line] + lines[line_idx + 1:]
            nc = ''.join(new_lines_list)
            _ok = self._validate_full_content(nc, file_path=None)
            _struct_ok = _ok and self._validate_structural_integrity(existing_content, nc)
            if not _ok or not _struct_ok:
                return None
            return ModifyResult(
                success=True,
                new_content=nc,
                message="Replaced global statement (inline)",
                changes_made=[f"Replaced fragment in line {line_idx + 1}"],
                lines_added=0,
                lines_removed=0,
            )

        def _find_inline_span(line_text: str, single_pattern_line: str) -> Optional[Tuple[int, int]]:
            """Locate the exact pattern string with boundary-whitespace tolerance."""
            pat = (single_pattern_line or '').strip()
            if not pat:
                return None
            idx = line_text.find(pat)
            if idx == -1:
                return None
            return (idx, idx + len(pat))

        try:
            # --- Resolve target status and strict bounds ONCE. ---
            _target_requested = self._python_scope_target_requested(instruction)
            _scope_start, _scope_end = self._resolve_python_search_scope(
                existing_content, instruction
            )
            if _target_requested and _scope_end <= _scope_start:
                return ModifyResult(
                    success=False,
                    new_content=existing_content,
                    message=(
                        "REPLACE_PATTERN_NOT_FOUND: target scope empty or "
                        "unresolved"
                    ),
                    error_type=StagingErrorType.REPLACE_PATTERN_NOT_FOUND,
                )

            proven_match = False
            proven_result: Optional[ModifyResult] = None

            # --- HINT PATH (prioritized fast attempt, soft hint). ---
            if instruction.replace_pattern_line is not None:
                hint_result = self._try_pattern_at_line(
                    lines, replace_pattern,
                    instruction.replace_pattern_line,
                    instruction.replace_pattern_line_end,
                    scope_start=_scope_start,
                    scope_end=_scope_end,
                )
                if hint_result is not None:
                    proven_match = True
                    hint_start, hint_end = hint_result
                    proven_result = _build_replacement(hint_start, hint_end)
                    logger.info(
                        f"REPLACE_GLOBAL: Line hint {instruction.replace_pattern_line} matched, "
                        f"using direct replacement at lines {hint_start + 1}-{hint_end}"
                    )
                else:
                    # Tier (b): single-line exact substring on the PINNED line,
                    # permitted only when the pinned line lies wholly within scope.
                    pat_lines = [ln for ln in replace_pattern.splitlines() if ln.strip()]
                    if len(pat_lines) == 1:
                        pinned_idx = instruction.replace_pattern_line - 1
                        _in_scope = (
                            _scope_start <= pinned_idx < _scope_end
                            and 0 <= pinned_idx < _total
                        )
                        if _in_scope:
                            span = _find_inline_span(lines[pinned_idx], pat_lines[0])
                            if span is not None:
                                _prov = _build_inline_replacement(
                                    pinned_idx, span[0], span[1]
                                )
                                if _prov is not None:
                                    proven_match = True
                                    proven_result = _prov
                                    logger.info(
                                        f"REPLACE_GLOBAL: in-line substring match at line "
                                        f"{instruction.replace_pattern_line}"
                                    )
                if not proven_match:
                    # Soft hint: unified diagnostic, then ordinary scoped search.
                    self._assess_line_hint(
                        lines, replace_pattern,
                        instruction.replace_pattern_line,
                        instruction.replace_pattern_line_end,
                        scope_start=_scope_start,
                        scope_end=_scope_end,
                    )

            # --- ORDINARY NO-HINT / SOFT-FALLBACK: unique scoped exact match. ---
            if not proven_match:
                exact_matches = self._count_text_matches_in_scope(
                    lines, replace_pattern, _scope_start, _scope_end
                )
                if len(exact_matches) > 1:
                    _where = "target scope" if _target_requested else "global scope"
                    return ModifyResult(
                        success=False,
                        new_content=existing_content,
                        message=(
                            f"Ambiguous replace_pattern: {len(exact_matches)} occurrences "
                            f"found in {_where}"
                        ),
                        error_type=StagingErrorType.AMBIGUOUS_REPLACE_PATTERN,
                    )
                if len(exact_matches) == 1:
                    proven_match = True
                    _s, _e = exact_matches[0]
                    proven_result = _build_replacement(_s, _e)
                else:
                    # Zero exact matches: legacy compat tier (warning inside).
                    compat = self._find_compat_match_in_scope(
                        lines, replace_pattern, _scope_start, _scope_end
                    )
                    if compat is not None:
                        proven_match = True
                        proven_result = _build_replacement(compat[0], compat[1])

            # A proven match is FINAL — never fall through to the whole-node fallback.
            if proven_match:
                if proven_result is not None:
                    return proven_result
                logger.warning(
                    "REPLACE_GLOBAL: proven textual match produced invalid syntax; "
                    "refusing whole-node fallback."
                )
                return ModifyResult(
                    success=False,
                    new_content=existing_content,
                    error_type=StagingErrorType.SYNTAX_VALIDATION_FAILED,
                    message="REPLACE_GLOBAL produced invalid syntax",
                )

            # --- Legacy Tree-sitter whole-node fallback (last resort, bounded). ---
            parse_result = ts_parser.parse(existing_content)
            target_node = None
            for child in parse_result.root_node.children:
                if child.type in ('class_definition', 'function_definition'):
                    continue
                start_line = child.start_point[0]
                end_line = child.end_point[0]
                _cand_end_excl = end_line + 1
                # Reject any candidate whose [start_line, end_line + 1)
                # range is outside the strict bounds.
                if _cand_end_excl <= _scope_start or start_line >= _scope_end:
                    continue
                if start_line < _scope_start or _cand_end_excl > _scope_end:
                    continue
                node_text = ''.join(lines[start_line:end_line + 1])
                if replace_pattern in node_text:
                    target_node = child
                    break

            if target_node is None:
                logger.warning(
                    f"[STAGING FAILED] REPLACE_GLOBAL: Pattern '{replace_pattern}' not found in global scope. "
                    f"This may indicate a rename scenario where REPLACE_PATTERN should be the OLD variable name."
                )
                return ModifyResult(
                    success=False,
                    new_content=existing_content,
                    message=f"Pattern '{replace_pattern}' not found in global scope",
                    error_type=StagingErrorType.REPLACE_PATTERN_NOT_FOUND,
                )

            start_line = target_node.start_point[0]
            end_line = target_node.end_point[0]
            if target_node.end_point[1] == 0:
                end_line -= 1

            formatted_code = code
            if not formatted_code.endswith('\n'):
                formatted_code += '\n'

            old_count = end_line - start_line + 1
            new_lines = lines[:start_line] + [formatted_code] + lines[end_line + 1:]
            new_content = ''.join(new_lines)

            _ok = self._validate_full_content(new_content, file_path=None)
            _struct_ok = _ok and self._validate_structural_integrity(existing_content, new_content)
            if not _ok or not _struct_ok:
                return ModifyResult(
                    success=False,
                    new_content=existing_content,
                    message="REPLACE_GLOBAL produced invalid syntax",
                    error_type=StagingErrorType.SYNTAX_VALIDATION_FAILED,
                )

            new_count = len(formatted_code.splitlines())
            return ModifyResult(
                success=True,
                new_content=new_content,
                message="Replaced global statement",
                changes_made=[f"Replaced global statement at lines {start_line + 1}-{end_line + 1}"],
                lines_added=max(0, new_count - old_count),
                lines_removed=max(0, old_count - new_count),
            )

        except Exception as e:
            logger.error(f"Global replacement failed: {e}", exc_info=True)
            return ModifyResult(
                success=False,
                new_content=existing_content,
                message=f"Error replacing global: {e}",
                error_type=StagingErrorType.UNKNOWN,
            )
    
    # ========================================================================
    # HELPER METHODS (большинство удалено)
    # ========================================================================
    
# This method and the following two helper methods will be deleted:
# - _find_class
# - _get_node_indent
# - _find_method_end
# They are no longer needed as we use Tree-sitter exclusively.
    
    
# This method and the following two helper methods will be deleted:
# - _find_class
# - _get_node_indent
# - _find_method_end
# They are no longer needed as we use Tree-sitter exclusively.
    
    def _find_imports_end(self, lines: List[str]) -> int:
        """Находит номер строки после блока импортов"""
        last_import_line = 0
        in_multiline = False
        
        for i, line in enumerate(lines):
            stripped = line.strip()
            
            if not stripped or stripped.startswith('#'):
                if last_import_line == 0:
                    continue
            
            if stripped.startswith(('import ', 'from ')):
                last_import_line = i + 1
                in_multiline = stripped.endswith(('(', '\\'))
            elif in_multiline:
                last_import_line = i + 1
                if stripped.endswith(')') or not stripped.endswith('\\'):
                    in_multiline = False
            elif last_import_line > 0:
                break
        
        return last_import_line
    
    def _indent_code(self, code: str, indent: int) -> str:
        """
        Применяет отступ к коду.
        
        Нормализует существующий отступ и добавляет требуемый.
        """
        lines = code.splitlines()
        
        if not lines:
            return code
        
        # Находим минимальный отступ (игнорируя пустые строки)
        min_indent = float('inf')
        for line in lines:
            if line.strip():
                line_indent = len(line) - len(line.lstrip())
                min_indent = min(min_indent, line_indent)
        
        if min_indent == float('inf'):
            min_indent = 0
        
        # Нормализуем и добавляем новый отступ
        result_lines = []
        indent_str = ' ' * indent
        
        for line in lines:
            if line.strip():
                # Убираем старый отступ, добавляем новый
                normalized = line[int(min_indent):] if len(line) >= min_indent else line.lstrip()
                result_lines.append(indent_str + normalized)
            else:
                result_lines.append('')
        
        return '\n'.join(result_lines)
    
    
    def _normalize_and_indent_code(self, code: str, target_indent: int, aggressive_strip: bool = False, node_context: str = "module") -> str:
        """
        Нормализует отступы в коде.
        
        Args:
            code: Исходный код
            target_indent: Целевой отступ (в пробелах)
            aggressive_strip: Если True, использует стратегию "Minimum Significant Indent".
                            Игнорирует комментарии, markdown-фенсы и пустые строки при поиске
                            базового отступа. Это предотвращает "16 пробелов" при вставке кода от LLM.
            node_context: Контекст узла AST. Один из:
                "module"   — вставка на уровне модуля (по умолчанию)
                "function" — вставка внутрь тела функции
                "method"   — вставка внутрь тела метода класса
                Используется как защитный барьер: если target_indent
                не соответствует минимальному уровню для контекста,
                он автоматически поднимается до минимума.
        """
        if not code:
            return code

        # Context-aware scenario selection:
        # "module"   — top-level, target_indent is already correct
        # "function" — inside a standalone function body; target_indent must be >= default_indent
        # "method"   — inside a class method body; target_indent must be >= 2 * default_indent
        # If the caller computed target_indent from the 'def' line (not the body), fix it here.
        if node_context == "function":
            if target_indent < self.default_indent:
                target_indent = self.default_indent
        elif node_context == "method":
            if target_indent < 2 * self.default_indent:
                target_indent = 2 * self.default_indent

        # 1. Expand tabs for consistency
        code = code.expandtabs(4)
        
        # Trim global leading/trailing whitespace lines if aggressive
        if aggressive_strip:
            code = code.strip('\n')
            
        if not code.strip():
            return code
        
        lines = code.splitlines()
        
        if aggressive_strip:
            # === STRATEGY: Minimum Significant Indent ===
            # Find the minimum indent among "real" code lines
            significant_indents = []
            
            for line in lines:
                stripped = line.strip()
                if not stripped:
                    continue
                # Ignore comments
                if stripped.startswith('#'):
                    continue
                # Ignore Markdown code fences
                if stripped.startswith('```'):
                    continue
                
                indent = len(line) - len(line.lstrip())
                significant_indents.append(indent)
            
            # Determine Anchor
            if significant_indents:
                anchor_indent = min(significant_indents)
            else:
                # Fallback: if only comments/noise, use 0 or min of all
                anchor_indent = 0
                for line in lines:
                    if line.strip():
                        curr = len(line) - len(line.lstrip())
                        if anchor_indent == 0 or curr < anchor_indent:
                            anchor_indent = curr
            
            # Reconstruct code
            result_lines = []
            for line in lines:
                # Handle empty lines
                if not line.strip():
                    result_lines.append('')
                    continue
                
                # Handle fences - generally we want to strip them, but if we keep them, indent them
                if line.strip().startswith('```'):
                    # Option: Skip fences entirely? Or just indent? 
                    # Let's treat them as comments for output
                    current_indent = len(line) - len(line.lstrip())
                else:
                    current_indent = len(line) - len(line.lstrip())
                
                # Calculate relative offset
                relative_offset = current_indent - anchor_indent
                
                # New indent = Target + Relative
                new_indent = max(0, target_indent + relative_offset)
                
                content = line.strip()
                result_lines.append(' ' * new_indent + content)
                
            return '\n'.join(result_lines)
            
        else:
            # === STRATEGY: Standard Textwrap ===
            dedented_code = textwrap.dedent(code)
            
            # Add target indent
            prefix = ' ' * target_indent
            indented_code = textwrap.indent(dedented_code, prefix)
            
            # Trim surrounding newlines
            return indented_code.strip('\n')


    def _repair_first_line_indent(self, code: str) -> str:
        """
        DEPRECATED: Heuristic repair disabled.
        Returns code as-is to let SyntaxChecker handle indentation fixes reliably.
        """
        return code

    def _normalize_method_indent_for_class(self, code: str) -> str:
        """Обязательная PEP8-нормализация отступов для методов класса.
        Применяется ТОЛЬКО для режимов INSERT_INTO_CLASS и REPLACE_METHOD.
        НЕ затрагивает PATCH_METHOD / REPLACE_IN_METHOD.

        Алгоритм:
          1. Снять fence-маркеры (```python ... ```).
          2. Найти первую непустую строку кода (сигнатуру: def / async def / @decorator).
          3. Вычислить её текущий отступ current_first_indent.
          4. Вычислить delta = 4 - current_first_indent.
          5. Сдвинуть ВСЕ строки на delta (сохраняя относительные отступы тела).
          Результат: сигнатура всегда имеет ровно 4 пробела, тело — 8+ (4 + собственный отступ).

        Покрывает два типа ошибок LLM:
          1. Сигнатура без отступа (0 пробел), тело с правильными относительными → delta=+4.
          2. Весь метод на 0 (как функция модуля) → delta=+4 (тот же случай).
          3. Сигнатура с fence-маркерами → fence удаляется перед нормализацией.
        """
        try:
            if not code or not code.strip():
                return code

            # Шаг 1: Снять fence-маркеры (```python ... ``` или ``` ... ```)
            _fence_re = re.compile(r'^[ \t]*```[a-zA-Z0-9_+\-]*[ \t]*$')
            _raw_lines = code.splitlines()
            _start = 0
            _end = len(_raw_lines)
            for _i, _ln in enumerate(_raw_lines):
                if not _ln.strip():
                    continue
                if _fence_re.match(_ln):
                    _start = _i + 1
                    break
            for _i in range(len(_raw_lines) - 1, _start - 1, -1):
                if not _raw_lines[_i].strip():
                    continue
                if _fence_re.match(_raw_lines[_i]):
                    _end = _i
                    break
            if _start > 0 or _end < len(_raw_lines):
                _stripped = '\n'.join(_raw_lines[_start:_end])
                if _stripped.strip():
                    code = _stripped

            # Шаг 2: expandtabs + splitlines
            code = code.expandtabs(4)
            lines = code.splitlines()

            # Шаг 3: найти первую непустую строку (сигнатуру)
            first_nonempty_idx = None
            for i, line in enumerate(lines):
                if line.strip() != '':
                    first_nonempty_idx = i
                    break
            if first_nonempty_idx is None:
                return code

            current_first_indent = len(lines[first_nonempty_idx]) - len(lines[first_nonempty_idx].lstrip())
            delta = 4 - current_first_indent

            if delta == 0:
                print(
                    f"\033[36m[NORMALIZE REPLACE_METHOD/insert_class]\033[0m "
                    f"delta=0, отступ уже корректен (first_indent={current_first_indent})"
                )
                return code

            # Шаг 4: сдвиг всех строк на delta
            result_lines = []
            if delta > 0:
                for line in lines:
                    if line.strip() == '':
                        result_lines.append('')
                    else:
                        result_lines.append((' ' * delta) + line)
            else:
                for line in lines:
                    if line.strip() == '':
                        result_lines.append('')
                    else:
                        current_indent = len(line) - len(line.lstrip())
                        new_indent = max(0, current_indent + delta)
                        result_lines.append(' ' * new_indent + line.lstrip())

            result = '\n'.join(result_lines)
            print(
                f"\033[32m[NORMALIZE REPLACE_METHOD/insert_class]\033[0m "
                f"Нормализация применена: first_indent={current_first_indent} → 4 "
                f"(delta={delta:+d})"
            )
            return result
        except Exception as e:
            print(
                f"\033[31m[NORMALIZE REPLACE_METHOD/insert_class]\033[0m "
                f"Ошибка нормализации: {e} — возвращён оригинальный код"
            )
            return code


    def _prepare_code_for_mode_switch(self, code: str) -> str:
        """
        Подготавливает код для переключения режима вставки в _try_auto_correct.
        
        УПРОЩЕНО: Мы больше не пытаемся "умно" выравнивать первую строку, так как
        это часто ломает структуру блоков (например, сплющивает if/def).
        
        Вместо этого мы делаем простой dedent. Если это приведет к IndentationError
        (например, unexpected indent), это будет исправлено штатным SyntaxChecker
        (autopep8/black) на этапе валидации, который справляется с этим лучше.
        """
        if not code or not code.strip():
            return code
            
        # 1. Expand tabs
        code = code.expandtabs(4)
        
        # 2. Dedent to remove common leading whitespace
        # Note: If the first line is detached (indent 0) and body is indented,
        # dedent will do nothing. This is INTENTIONAL. 
        # The resulting code might look like:
        #   x = 1
        #       y = 2
        # Inserting this will cause IndentationError, which SyntaxChecker will fix
        # by aligning y=2 with x=1 (dedenting y).
        dedented_code = textwrap.dedent(code)
        
        return dedented_code.strip()

    def _normalize_code_for_insertion(self, code: str, target_indent: int, node_context: str = "module") -> str:
        """
        Нормализует код для вставки внутрь метода/функции.
        
        Автоматически исправляет проблему "First Line Stripped", когда первая строка
        потеряла отступ, а последующие сохранили его.
        """
        if not code or not code.strip():
            return code
        
        # 1. Basic check: if code empty, return
        # 2. Preprocessing: expand tabs
        code = code.expandtabs(4)

        # Защитный барьер: target_indent должен соответствовать контексту
        if node_context == "function":
            if target_indent < self.default_indent:
                target_indent = self.default_indent
        elif node_context == "method":
            if target_indent < 2 * self.default_indent:
                target_indent = 2 * self.default_indent
        
        # 3. Repair: repair first line indent
        code = self._repair_first_line_indent(code)
        
        # 4. Split into lines
        lines = code.splitlines()
        
        # 5. Anchor Detection (Tree-sitter)
        anchor_indent = None
        parser = _get_tree_sitter_parser()
        
        if parser:
            try:
                parse_result = parser.parse(code)
                if parse_result.root_node:
                    # Iterate root children
                    for child in parse_result.root_node.children:
                        # Skip ERROR, comment, empty types
                        if child.type in ('ERROR', 'comment', ''):
                            continue
                        
                        # Skip nodes with text length <= 1
                        child_text = code.encode('utf-8')[child.start_byte:child.end_byte].decode('utf-8').strip()
                        if len(child_text) <= 1:
                            continue
                        
                        # Set anchor_indent from first valid node
                        anchor_indent = child.start_point[1]
                        break
            except Exception as e:
                logger.debug(f"Tree-sitter anchor detection failed: {e}")
        
        # 6. Anchor Detection (Fallback)
        if anchor_indent is None:
            valid_indents = []
            
            for line in lines:
                stripped = line.strip()
                # Skip empty, # comments, ``` fences, single-char lines
                if not stripped:
                    continue
                if stripped.startswith('#'):
                    continue
                if stripped.startswith('```'):
                    continue
                if len(stripped) <= 1:
                    continue
                
                current_indent = len(line) - len(line.lstrip())
                valid_indents.append(current_indent)
            
            if valid_indents:
                anchor_indent = min(valid_indents)
            else:
                anchor_indent = 0
        
        # 7. Normalization Loop
        result_lines = []
        for line in lines:
            if not line.strip():
                result_lines.append('')
                continue
            
            current_indent = len(line) - len(line.lstrip())
            relative_offset = current_indent - anchor_indent
            new_indent = max(0, target_indent + relative_offset)
            
            content = line.lstrip()
            result_lines.append(' ' * new_indent + content)
        
        return '\n'.join(result_lines)


    def _analyze_and_normalize_indent(self, code: str, target_indent: int) -> str:
        """Analyzes code indentation using Tree-sitter. If correct, returns as is; otherwise normalizes."""
        # 1. If code is empty/whitespace, return it
        if not code or not code.strip():
            return code
        
        # 2. Get parser via _get_tree_sitter_parser()
        parser = _get_tree_sitter_parser()
        
        # 3. If parser exists
        if parser:
            try:
                # a. Parse code
                result = parser.parse(code)
                
                # b. Check result.root_node
                if result.root_node:
                    # c. Iterate children of root (skipping purely empty ones)
                    children = result.root_node.children
                    
                    if children:
                        # Find first significant node
                        for child in children:
                            if child.type not in ('ERROR', ''):
                                # Get the start column (indentation) of first significant node
                                current_indent = child.start_point[1]
                                
                                # d. If current_indent == target_indent, return code as is
                                if current_indent == target_indent:
                                    return code
                                break
            except Exception as e:
                logger.debug(f"Tree-sitter analysis failed: {e}")
        
        # 4. Fallback: Return normalized code
        return self._normalize_and_indent_code(code, target_indent)


    def _detect_insertion_context_indent(
        self,
        lines: List[str],
        insert_line: int,
        is_inside_block: bool = False
    ) -> Tuple[int, str]:
        """
        Определяет правильный отступ и контекст для вставки кода.

        Анализирует строки вокруг точки вставки и определяет:
        - Какой отступ должен быть у вставляемого кода
        - В каком контексте происходит вставка (module / function / method)

        Args:
            lines: Все строки файла
            insert_line: Номер строки, ПОСЛЕ которой будет вставка (0-indexed)
            is_inside_block: True если вставка внутрь блока (после if/for/while:)

        Returns:
            Tuple (indent: int, node_context: str)
            node_context: "module" | "function" | "method"
        """
        if insert_line < 0:
            return (0, "module")

        context_indent = 0
        context_line = None

        # Ищем ближайшую непустую строку перед точкой вставки
        for i in range(min(insert_line, len(lines) - 1), -1, -1):
            line = lines[i]
            stripped = line.strip()
            if stripped and not stripped.startswith('#'):
                context_indent = len(line) - len(line.lstrip())
                context_line = stripped
                break

        # Если предыдущая строка заканчивается на : — вставка внутрь блока
        if context_line and context_line.endswith(':'):
            final_indent = context_indent + self.default_indent
        elif is_inside_block:
            final_indent = context_indent + self.default_indent
        else:
            final_indent = context_indent

        # Определяем node_context
        node_context = "module"
        if context_line:
            if context_line.startswith(('def ', 'async def ')):
                node_context = "function"
            elif context_line.startswith('class '):
                node_context = "method"

        return (final_indent, node_context)


    def _validate_and_fix_syntax(self, content: str, mode=None) -> str:
        """
        Проверяет синтаксис через Tree-sitter и пытается исправить.
        Передаёт информацию о вставленном блоке в SyntaxChecker.
        
        IMPORTANT: Auto-fix is only triggered for CRITICAL structural errors
        (errors that break class/def/indent structure), not for minor issues.
        """
        ts_parser = _get_tree_sitter_parser()
        if not ts_parser:
            return content
            
        result = ts_parser.parse(content)
        if not result.has_errors:
            # Clear inserted block info on success
            FileModifier._last_inserted_block = None
            return content
        
        # Check if errors are critical (structural) — only then attempt auto-fix
        critical_error = False
        for error in result.errors[:5]:
            error_str = str(error).lower()
            if any(kw in error_str for kw in ['class', 'def', 'indent', 'expected', 'block', 'colon']):
                critical_error = True
                break
        
        if not critical_error:
            # Non-critical errors (e.g. minor syntax issues) — don't auto-fix,
            # let the staging validation handle them
            logger.debug(f"Non-critical syntax errors detected, skipping auto-fix: {result.errors[:1]}")
            FileModifier._last_inserted_block = None
            return content
        
        # Код невалиден — пробуем исправить
        logger.warning(f"Syntax error detected after modification. Errors: {result.errors[:1]}")
        
        # [V18.6] Disable mechanical auto-fix for PATCH_METHOD and REPLACE_IN_METHOD
        # to ensure raw generator code (indents) is preserved byte-for-byte.
        if mode in [ModifyMode.PATCH_METHOD, ModifyMode.REPLACE_IN_METHOD]:
            logger.debug(f"Skipping mechanical auto-fix for mode {mode.name}")
            return content

        # Пробуем через SyntaxChecker (если доступен)
        try:
            from app.services.syntax_checker import SyntaxChecker
            # Pass project python path to ensure formatting tools are found in project's venv
            checker = SyntaxChecker(
                use_black=False, 
                use_autopep8=False,
                project_python_path=self.project_python_path
            )
            
            # Pass inserted block info to checker
            if FileModifier._last_inserted_block:
                checker.set_inserted_block_info(FileModifier._last_inserted_block)
            
            fix_result = checker.check_python(content, auto_fix=True)
            
            # Clear inserted block info after use
            FileModifier._last_inserted_block = None
            
            if fix_result.was_auto_fixed and fix_result.fixed_content:
                # Проверяем что исправление валидно
                new_parse = ts_parser.parse(fix_result.fixed_content)
                if not new_parse.has_errors:
                    logger.info("Auto-fix successful via SyntaxChecker")
                    return fix_result.fixed_content
                else:
                    logger.warning("Auto-fix produced invalid code, using original")
        except ImportError:
            logger.debug("SyntaxChecker not available for fallback")
        except Exception as e:
            logger.warning(f"Auto-fix failed: {e}")
        
        # Clear inserted block info on failure
        FileModifier._last_inserted_block = None
        return content

    def _is_declaration_line(self, stripped_line: str) -> bool:
        """
        Проверяет, является ли строка объявлением (def/class/async def).
        
        Args:
            stripped_line: Строка без начальных/конечных пробелов
            
        Returns:
            True если это объявление функции/класса
        """
        declaration_patterns = [
            'def ',
            'async def ',
            'class ',
        ]
        
        for pattern in declaration_patterns:
            if stripped_line.startswith(pattern):
                return True
        
        # Проверяем декораторы (они предшествуют объявлениям)
        if stripped_line.startswith('@'):
            return True
        
        return False

    def _code_starts_with_function_def(self, code: str) -> bool:
        """
        Проверяет, что код представляет собой определение функции,
        допускает наличие декораторов и комментариев перед `def`.
        
        Пропускаемые префиксы:
        - пустые строки
        - комментарии (# ...)
        - декораторы (@decorator, возможно многострочные через (...) или \\)
        
        После пропускания префикса первая значимая строка должна начинаться
        с 'def ' или 'async def '.
        
        Args:
            code: Строка с кодом (рекомендуется .strip() перед вызовом)
        
        Returns:
            True если код — определение функции (возможно, декорированной)
        """
        if not code or not code.strip():
            return False
        
        lines = code.expandtabs(4).splitlines()
        i = 0
        paren_balance = 0  # баланс () [] {} для многострочных декораторов
        
        while i < len(lines):
            line = lines[i]
            stripped = line.strip()
            
            # Пустая строка в префиксе — допускается
            if not stripped:
                i += 1
                continue
            
            # Комментарий — допускается в префиксе
            if stripped.startswith('#'):
                i += 1
                continue
            
            # Если мы внутри скобок многострочного декоратора — пропускаем,
            # обновляя баланс
            if paren_balance > 0:
                paren_balance += self._count_brace_delta(stripped)
                i += 1
                continue
            
            # Декоратор: начинается с '@'
            if stripped.startswith('@'):
                paren_balance += self._count_brace_delta(stripped)
                # Backslash-продолжение строки
                if stripped.endswith('\\'):
                    i += 1
                    # Продолжаем собирать строку, пока встречается '\'
                    while i < len(lines):
                        nxt = lines[i].strip()
                        if not nxt:
                            i += 1
                            continue
                        paren_balance += self._count_brace_delta(nxt)
                        if nxt.endswith('\\') and paren_balance <= 0:
                            i += 1
                            continue
                        if paren_balance > 0:
                            i += 1
                            continue
                        i += 1
                        break
                    continue
                i += 1
                continue
            
            # Первая значимая строка без декоратора/комментария —
            # должна быть определением функции
            return stripped.startswith(('def ', 'async def '))
        
        # Дошли до конца, не встретив def — это только декораторы без функции
        return False


    def _count_brace_delta(self, text: str) -> int:
        """
        Считает баланс скобок () [] {} в строке, игнорируя строки и комментарии.
        Возвращает положительное число для незакрытых открывающих скобок,
        отрицательное — для лишних закрывающих.
        """
        delta = 0
        i = 0
        n = len(text)
        in_single = False
        in_double = False
        in_triple_single = False
        in_triple_double = False
        
        while i < n:
            c = text[i]
            
            # Пропуск строковых литералов
            if not in_single and not in_double and not in_triple_single and not in_triple_double:
                if text[i:i+3] == "'''":
                    in_triple_single = not in_triple_single
                    i += 3
                    continue
                if text[i:i+3] == '"""':
                    in_triple_double = not in_triple_double
                    i += 3
                    continue
                if c == "'":
                    in_single = True
                    i += 1
                    continue
                if c == '"':
                    in_double = True
                    i += 1
                    continue
                if c == '#':
                    break  # комментарий до конца строки
            else:
                if in_triple_single:
                    if text[i:i+3] == "'''":
                        in_triple_single = False
                        i += 3
                        continue
                elif in_triple_double:
                    if text[i:i+3] == '"""':
                        in_triple_double = False
                        i += 3
                        continue
                elif in_single:
                    if c == '\\':
                        i += 2
                        continue
                    if c == "'":
                        in_single = False
                elif in_double:
                    if c == '\\':
                        i += 2
                        continue
                    if c == '"':
                        in_double = False
            
            if not in_single and not in_double and not in_triple_single and not in_triple_double:
                if c in '([{':
                    delta += 1
                elif c in ')]}':
                    delta -= 1
            
            i += 1
        
        return delta

    def _analyze_code_indents(
        self, 
        lines: List[str], 
        first_content_idx: int,
        is_declaration: bool
    ) -> Dict[str, Any]:
        """
        Анализирует структуру отступов в коде.
        
        Определяет:
        - base_indent: базовый отступ (первая значимая строка)
        - body_indent: отступ тела (для def/class)
        - expected_body_offset: ожидаемый сдвиг тела относительно объявления
        - has_anomaly: есть ли аномальные отступы
        - indent_map: карта уровней отступов
        
        Returns:
            Dict с результатами анализа
        """
        analysis = {
            'base_indent': 0,
            'body_indent': None,
            'expected_body_offset': self.default_indent,
            'has_anomaly': False,
            'decorator_lines': [],  # Индексы строк с декораторами
            'actual_declaration_idx': first_content_idx,  # Реальное объявление (после декораторов)
        }
        
        if first_content_idx < 0 or first_content_idx >= len(lines):
            return analysis
        
        # Находим базовый отступ
        first_line = lines[first_content_idx]
        analysis['base_indent'] = len(first_line) - len(first_line.lstrip())
        
        # Обрабатываем декораторы
        if is_declaration:
            # Проверяем, есть ли декораторы перед объявлением
            decorator_idx = first_content_idx
            while decorator_idx < len(lines):
                stripped = lines[decorator_idx].strip()
                if stripped.startswith('@'):
                    analysis['decorator_lines'].append(decorator_idx)
                    decorator_idx += 1
                elif stripped.startswith(('def ', 'async def ', 'class ')):
                    analysis['actual_declaration_idx'] = decorator_idx
                    break
                elif stripped and not stripped.startswith('#'):
                    # Не декоратор и не объявление — что-то другое
                    break
                else:
                    decorator_idx += 1
        
        # Находим отступ тела (первая строка после объявления)
        if is_declaration:
            decl_idx = analysis['actual_declaration_idx']

            i = decl_idx + 1
            while i < len(lines):
                line = lines[i]
                stripped = line.strip()

                # Пропускаем пустые строки и комментарии
                if not stripped or stripped.startswith('#'):
                    i += 1
                    continue

                # Пропускаем docstring (начинается с """ или ''')
                if stripped.startswith(('"""', "'''")):
                    # Однострочный docstring — обе кавычки на одной строке
                    quote_char = '"""' if stripped.startswith('"""') else "'''"
                    if stripped.count(quote_char) >= 2 and len(stripped) > 3:
                        # однострочный: """..."""
                        i += 1
                        continue
                    else:
                        # Многострочный: ищем закрывающие кавычки
                        i += 1
                        while i < len(lines):
                            if quote_char in lines[i]:
                                i += 1  # пропускаем строку с закрывающими кавычками
                                break
                            i += 1
                        continue

                # Нашли первую значимую строку тела
                analysis['body_indent'] = len(line) - len(line.lstrip())
                break

                i += 1  # never reached after break, but keeps structure clear
        
        # Проверяем на другие аномалии: строки с меньшим отступом чем базовый
        base = analysis['base_indent']
        for i, line in enumerate(lines):
            stripped = line.strip()
            if stripped and not stripped.startswith('#'):
                current = len(line) - len(line.lstrip())
                if current < base and i > first_content_idx:
                    analysis['has_anomaly'] = True
                    break
        
        return analysis


    def _calculate_new_indent(
        self,
        line_index: int,
        current_indent: int,
        first_content_idx: int,
        target_indent: int,
        indent_analysis: Dict[str, Any],
        is_declaration: bool
    ) -> int:
        """
        Вычисляет новый отступ для строки.
        
        Args:
            line_index: Индекс текущей строки
            current_indent: Текущий отступ строки
            first_content_idx: Индекс первой значимой строки
            target_indent: Целевой отступ
            indent_analysis: Результаты анализа отступов
            is_declaration: Является ли код объявлением
            
        Returns:
            Новый отступ в пробелах
        """
        base_indent = indent_analysis['base_indent']
        body_indent = indent_analysis['body_indent']
        actual_decl_idx = indent_analysis['actual_declaration_idx']
        decorator_lines = indent_analysis['decorator_lines']
        
        # Декораторы — такой же отступ как target_indent
        if line_index in decorator_lines:
            return target_indent
        
        # Строка объявления (def/class) — ВСЕГДА target_indent
        # Это ключевое исправление: независимо от текущего отступа в исходном коде,
        # строка def/class должна быть на уровне target_indent
        if line_index == actual_decl_idx:
            return target_indent
        
        # Строки до первого контента (например, комментарии в начале)
        if line_index < first_content_idx:
            # Сохраняем относительный отступ
            relative = current_indent - base_indent
            return target_indent + max(0, relative)
        
        # Для объявлений: тело должно быть на target_indent + default_indent
        if is_declaration and body_indent is not None:
            # Вычисляем относительный отступ от тела
            if current_indent >= body_indent:
                # Строка внутри тела — вычисляем вложенность
                nesting = current_indent - body_indent
                return target_indent + self.default_indent + nesting
            elif current_indent > base_indent and line_index > actual_decl_idx:
                # Строка между объявлением и телом (например, docstring на неправильном уровне)
                # или строка с неправильным отступом от Генератора
                # Нормализуем к уровню тела
                return target_indent + self.default_indent
            else:
                # Строка на уровне объявления (маловероятно в валидном коде после actual_decl_idx)
                # Но если это происходит — это скорее всего ошибка Генератора
                # Возвращаем target_indent для безопасности
                return target_indent
        
        # Для statements: все относительно первой строки
        relative = current_indent - base_indent
        return target_indent + max(0, relative)




    def _detect_indent_from_context(self, lines: List[str], line_index: int, direction: str = "before") -> int:
        """
        Определяет отступ из контекста (соседних строк).

        Args:
            lines: Все строки файла
            line_index: Индекс строки, около которой ищем контекст
            direction: "before" — искать выше, "after" — искать ниже

        Returns:
            Отступ в пробелах для вставляемого кода.
            Если ближайшая непустая строка заканчивается на ':', возвращает
            её отступ + default_indent (код идёт внутрь блока).
        """
        search_range = range(line_index - 1, -1, -1) if direction == "before" else range(line_index, len(lines))

        for i in search_range:
            if 0 <= i < len(lines):
                line = lines[i]
                stripped = line.strip()

                # Пропускаем пустые строки, комментарии и docstring-строки
                if not stripped:
                    continue
                if stripped.startswith('#'):
                    continue
                if stripped.startswith('"""') or stripped.startswith("'''"):
                    continue

                ref_indent = len(line) - len(line.lstrip())

                # Ключевое исправление: если строка открывает блок — вставка идёт ВНУТРЬ
                if stripped.endswith(':'):
                    return ref_indent + self.default_indent

                return ref_indent

        # Fallback
        return self.default_indent
    
    
    def _extract_imports(self, content: str) -> List[str]:
        """Извлекает все строки импортов используя Tree-sitter"""
        ts_parser = _get_tree_sitter_parser()
        
        # Если парсер доступен
        if ts_parser:
            try:
                result = ts_parser.parse(content)
                if result.imports:
                    return result.imports
            except Exception as e:
                logger.warning(f"Tree-sitter import extraction failed: {e}")
        
        # Fallback: regex (простой)
        imports = []
        for line in content.splitlines():
            if line.strip().startswith(('import ', 'from ')):
                imports.append(line)
        return imports

    
    def detect_indent_style(self, content: str) -> Tuple[int, str]:
        """
        Определяет стиль отступов в файле.
        
        Returns:
            Tuple (размер_отступа, "spaces"|"tabs")
        """
        lines = content.splitlines()
        
        space_indents = []
        tab_count = 0
        
        for line in lines:
            if not line.strip():
                continue
            
            leading = len(line) - len(line.lstrip())
            if leading == 0:
                continue
            
            if line[0] == '\t':
                tab_count += 1
            else:
                space_indents.append(leading)
        
        if tab_count > len(space_indents):
            return (1, "tabs")
        
        if space_indents:
            # Находим GCD всех отступов
            from math import gcd
            from functools import reduce
            indent_size = reduce(gcd, space_indents)
            return (indent_size, "spaces")
        
        return (self.default_indent, "spaces")
    
    # ========================================================================
    # HIGH-LEVEL API
    # ========================================================================
    
    def smart_apply(
        self,
        existing_content: str,
        code: str,
        context: Optional[str] = None,
        target_element: Optional[str] = None,
    ) -> ModifyResult:
        """
        Умное применение кода с автоопределением режима (Tree-sitter).
        """
        ts_parser = _get_tree_sitter_parser()
        
        # Анализируем новый код
        has_class = False
        has_function = False
        func_name = None
        
        if ts_parser:
            try:
                new_tree = ts_parser.parse(code)
                has_class = len(new_tree.classes) > 0
                has_function = len(new_tree.functions) > 0
                if has_function:
                    func_name = new_tree.functions[0].name
            except Exception:
                pass
        
        # Если не удалось распарсить или нет парсера - используем эвристику или fallback
        if not ts_parser:
             # Fallback logic could go here, but we assume TS is available
             pass

        # Если это целый класс и указан target_element
        if has_class and target_element:
            return self.apply(existing_content, ModifyInstruction(
                mode=ModifyMode.REPLACE_CLASS,
                code=code,
                target_class=target_element,
            ))
        
        # Если это функция/метод
        if has_function:
            if context:
                # Это метод для вставки/замены в класс
                if target_element:
                    return self.apply(existing_content, ModifyInstruction(
                        mode=ModifyMode.REPLACE_METHOD,
                        code=code,
                        target_class=context,
                        target_method=target_element or func_name,
                    ))
                else:
                    return self.apply(existing_content, ModifyInstruction(
                        mode=ModifyMode.INSERT_INTO_CLASS,
                        code=code,
                        target_class=context,
                    ))
            else:
                # Функция на уровне модуля
                if target_element:
                    return self.apply(existing_content, ModifyInstruction(
                        mode=ModifyMode.REPLACE_FUNCTION,
                        code=code,
                        target_function=target_element or func_name,
                    ))
                else:
                    return self.apply(existing_content, ModifyInstruction(
                        mode=ModifyMode.INSERT_INTO_FILE,
                        code=code,
                    ))
        
        # По умолчанию — добавляем в конец
        return self.apply(existing_content, ModifyInstruction(
            mode=ModifyMode.APPEND_TO_FILE,
            code=code,
        ))

    
    def __repr__(self) -> str:
        return f"FileModifier(default_indent={self.default_indent})"

    def _count_braces_ignoring_strings(self, text: str) -> Tuple[int, int]:
        """
        Count opening and closing braces in text, ignoring characters inside
        string literals and comments.
        """
        open_count = 0
        close_count = 0
        i = 0
        n = len(text)
        while i < n:
            if text[i:i+2] == '//':
                while i < n and text[i] != '\n':
                    i += 1
                continue
            if text[i:i+2] == '/*':
                i += 2
                while i < n and text[i:i+2] != '*/':
                    i += 1
                i += 2
                continue
            if text[i] in ('"', "'", '`'):
                quote_char = text[i]
                i += 1
                while i < n and text[i] != quote_char:
                    if text[i] == '\\':
                        i += 2
                    else:
                        i += 1
                i += 1
                continue
            if text[i] == '{':
                open_count += 1
            elif text[i] == '}':
                close_count += 1
            i += 1
        return open_count, close_count

    def _normalize_multilang_code(self, existing_content: str, instruction: 'MultiLangDiffInstruction', is_replace: bool) -> Optional[ModifyResult]:
        """
        Smart non-Python (JS/TS, Go, Java) insertion/replacement with brace-balance correction
        and tree-sitter ERROR/MISSING post-validation.
        """
        try:
            if instruction.language not in ['javascript', 'typescript', 'go', 'java']:
                return None
                
            lines = existing_content.splitlines()
            
            anchor = None
            if is_replace:
                anchor = instruction.replace_pattern
            else:
                anchor = instruction.insert_after or instruction.insert_before
                
            start_line = 0
            end_line = len(lines)
            
            if anchor:
                anchor_res = self._find_unique_anchor(lines, anchor, start_line, end_line)
                if not anchor_res['found'] or not anchor_res['unique']:
                    return None
                match_start = anchor_res['line_number']
                match_end = anchor_res['match_end']
            else:
                from app.services.tree_sitter_parser import MultiLanguageParser
                parser = MultiLanguageParser()
                source_bytes = existing_content.encode('utf-8')
                target_info = self._find_multilang_target(
                    parser,
                    source_bytes,
                    instruction.language,
                    instruction.target_class,
                    instruction.target_method,
                    instruction.target_function
                )
                if not target_info or 'error' in target_info:
                    return None
                match_start = target_info['start_line'] - 1
                match_end = target_info['end_line']
                
            open_c, close_c = self._count_braces_ignoring_strings(instruction.code)
            corrected_code = instruction.code
            if open_c > close_c:
                corrected_code = corrected_code + '\n}'
            elif close_c > open_c:
                last_idx = corrected_code.rfind('}')
                if last_idx != -1:
                    corrected_code = corrected_code[:last_idx] + corrected_code[last_idx+1:]
                    
            new_code_lines = corrected_code.splitlines()
            
            if is_replace:
                modified_lines = lines[:match_start] + new_code_lines + lines[match_end:]
                lines_removed = match_end - match_start
                insert_pos = match_start
            else:
                if instruction.insert_after:
                    insert_pos = match_end
                elif instruction.insert_before:
                    insert_pos = match_start
                else:
                    insert_pos = match_end
                modified_lines = lines[:insert_pos] + new_code_lines + lines[insert_pos:]
                lines_removed = 0
                
            modified_content = '\n'.join(modified_lines)
            
            if not self._smart_validate_multilang(modified_content, instruction.language):
                return None
                
            if is_replace:
                message = f"Smart replaced non-Python code in {instruction.file_path}"
                changes_made = [f"Smart replaced lines {match_start + 1}-{match_end} with corrected code"]
            else:
                message = f"Smart inserted non-Python code in {instruction.file_path}"
                changes_made = [f"Smart inserted corrected code at line {insert_pos + 1}"]
                
            return ModifyResult(
                success=True,
                new_content=modified_content,
                message=message,
                changes_made=changes_made,
                lines_added=len(new_code_lines),
                lines_removed=lines_removed
            )
        except Exception as e:
            logger.debug(f"Smart multilang code modification failed with exception: {e}")
            return None

    def _is_block_header_line(self, line: str, method_text: str) -> bool:
            """Return True if the given source line is a block-opening header in the Python AST."""
            BLOCK_KEYWORDS = (
                'if ', 'elif ', 'else:', 'for ', 'while ', 'with ', 'try:',
                'except', 'finally:', 'def ', 'class ', 'async def ',
                'async for ', 'async with ', 'match '
            )
            BARE_KEYWORDS = ('else:', 'try:', 'finally:')

            stripped = line.strip()
            if not stripped:
                return False
            if not (any(stripped.startswith(kw) for kw in BLOCK_KEYWORDS) or stripped in BARE_KEYWORDS):
                return False

            BLOCK_HEADER_TYPES = frozenset({
                'if_statement', 'for_statement', 'while_statement', 'with_statement',
                'try_statement', 'match_statement', 'function_definition',
                'class_definition', 'decorated_definition',
                'else_clause', 'elif_clause', 'except_clause', 'finally_clause'
            })

            try:
                parser = _get_tree_sitter_parser()
                if parser is None:
                    return True
                parse_result = parser.parse(method_text)
                src_lines = method_text.splitlines()
                target_line_idx = None
                for idx, src_line in enumerate(src_lines):
                    if src_line.strip() == stripped:
                        target_line_idx = idx
                        break
                if target_line_idx is None:
                    return True
                node = parse_result.root_node.descendant_for_point_range(
                    (target_line_idx, 0), (target_line_idx + 1, 0)
                )
                while node is not None and node.type not in BLOCK_HEADER_TYPES:
                    if node.parent is None or node.parent.start_point[0] != target_line_idx:
                        break
                    node = node.parent
                return node is not None and node.type in BLOCK_HEADER_TYPES
            except Exception:
                return True

    def _compute_effective_indent_for_scenario(
        self,
        scenario: str,
        anchor_node: Optional[Dict[str, Any]],
        target_indent: int,
        mode: str,
        stripped_code: str,
    ) -> int:
        """Computes PEP8-compliant effective indent for the 4 scenarios."""
        BLOCK_HEADER_TYPES = frozenset({
            'if_statement', 'for_statement', 'while_statement', 'with_statement',
            'try_statement', 'match_statement', 'function_definition',
            'class_definition', 'decorated_definition',
            'else_clause', 'elif_clause', 'except_clause', 'finally_clause',
        })
        if anchor_node is None:
            return target_indent
        node_indent = anchor_node['indent']
        node_type = anchor_node['node_type']
        is_block_header = self._first_non_comment_line_is_compound(stripped_code)
        if is_block_header:
            return node_indent
        if mode == 'after' and node_type in BLOCK_HEADER_TYPES:
            return node_indent + 4
        return node_indent

    def _classify_insertion_scenario(
        self,
        anchor_node: Optional[Dict[str, Any]],
        target_class: Optional[str],
        method_text: str,
    ) -> str:
        """Returns one of 'method_simple' | 'function_simple' | 'nested_in_method' | 'nested_in_function'."""
        is_in_class = bool(target_class and target_class.strip())
        is_inside_nested = False
        if anchor_node is not None and method_text:
            is_inside_nested = self._check_anchor_inside_nested_function(method_text, anchor_node)
        if is_in_class and is_inside_nested:
            return 'nested_in_method'
        if is_in_class and not is_inside_nested:
            return 'method_simple'
        if not is_in_class and is_inside_nested:
            return 'nested_in_function'
        return 'function_simple'

    def _first_non_comment_line_is_compound(self, stripped_code: str) -> bool:
        """Returns True if the first non-comment line of already zero-based stripped_code is a Python compound statement header."""
        COMPOUND_HEADERS = frozenset({
            'if ', 'elif ', 'else:', 'for ', 'while ', 'with ', 'try:',
            'except', 'finally:', 'def ', 'class ', 'async def ',
            'async for ', 'async with ', 'match ',
        })
        for line in stripped_code.splitlines():
            s = line.strip()
            if s and not s.startswith('#'):
                if any(s.startswith(kw) for kw in COMPOUND_HEADERS) or s in ('else:', 'try:', 'finally:'):
                    return True
                return False
        return False

    def _check_anchor_inside_nested_function(self, method_text: str, anchor_node: Dict[str, Any]) -> bool:
        """Uses TS AST of method_text to determine if anchor_node lies inside a nested function_definition (not the top-level def)."""
        try:
            parser = _get_tree_sitter_parser()
            if parser is None:
                return False
            parse_result = parser.parse(method_text)
            if not parse_result or not parse_result.root_node:
                return False
            anchor_start_line = anchor_node.get('start_line', -1)
            func_nodes = []

            def collect_funcs(node, depth=0):
                if node.type == 'function_definition':
                    func_nodes.append((node, depth))
                for child in node.children:
                    collect_funcs(child, depth + 1)

            collect_funcs(parse_result.root_node)
            if not func_nodes:
                return False
            top_level_start = min(n.start_point[0] for n, _ in func_nodes)
            for func_node, depth in func_nodes:
                if func_node.start_point[0] == top_level_start:
                    continue
                if func_node.start_point[0] < anchor_start_line <= func_node.end_point[0]:
                    return True
            return False
        except Exception:
            return False

    def _normalize_python_code(self, existing_content: str, instruction: ModifyInstruction, is_replace: bool) -> Optional[ModifyResult]:
        """
        Apply the smart edit using the corrected line-based indentation and guarantee
        ast.parse() post-validation with non-destructive fallback.
        
        Returns ModifyResult on success, or None to signal fallback to the standard
        pipeline with the original unmodified instruction.code.
        """
        try:
            target_class = instruction.target_class
            target_method = instruction.target_method.strip().rstrip('()') if instruction.target_method else None
            if not target_method:
                return None
            
            ts_parser = _get_tree_sitter_parser()
            if not ts_parser:
                return None
            
            parse_result = ts_parser.parse(existing_content)
            if target_class:
                method_info = parse_result.get_method(target_class, target_method)
            else:
                method_info = parse_result.get_function(target_method)
            
            if not method_info:
                return None
            
            method_start = method_info.span.start_line - 1
            method_end = method_info.span.end_line
            lines = existing_content.splitlines(keepends=True)
            method_lines = lines[method_start:method_end]
            method_text = ''.join(method_lines)
            
            # Determine anchor text based on mode
            if is_replace:
                anchor = instruction.replace_pattern
            else:
                anchor = instruction.insert_before or instruction.insert_after
            
            if not anchor:
                return None
            
            # Find the anchor node (now returns line-based indent from source line)
            anchor_node = self._find_anchor_node_python(method_text, anchor)
            if not anchor_node:
                return None
            
            # target_indent is now the matched statement line's leading-whitespace count
            target_indent = anchor_node['indent']
            
            # === Re-indentation block: tab-safe, robust common-prefix dedent ===
            # Step 1: Tab unification of the LLM block
            raw_code = instruction.code.expandtabs(4).rstrip('\r\n')
            
            # Step 2: Robust common-prefix removal (replaces textwrap.dedent)
            raw_lines = raw_code.splitlines()
            
            # Find first non-blank line to determine base_strip
            base_strip = 0
            for line in raw_lines:
                if line.strip():
                    base_strip = len(line) - len(line.lstrip(' '))
                    break
            
            # Remove up to base_strip leading spaces from each non-blank line
            dedented_lines = []
            for line in raw_lines:
                if not line.strip():
                    dedented_lines.append('')
                else:
                    # Remove up to base_strip leading spaces from the START only
                    leading_spaces = len(line) - len(line.lstrip(' '))
                    strip_count = min(base_strip, leading_spaces)
                    dedented_lines.append(line[strip_count:])
            
            # Step 3: Re-indent to target base
            indent_prefix = ' ' * target_indent
            normalized_lines = []
            for line in dedented_lines:
                if line:  # non-blank
                    normalized_lines.append(indent_prefix + line)
                else:
                    normalized_lines.append('')
            normalized_code = '\n'.join(normalized_lines)
            
            # Compute absolute line positions
            node_start_abs = method_start + anchor_node['start_line']
            node_end_abs = method_start + anchor_node['end_line']
            
            if is_replace:
                # Replace mode: replace inclusive line span node_start_abs..node_end_abs
                new_lines = lines[:node_start_abs] + [normalized_code + '\n'] + lines[node_end_abs + 1:]
                lines_removed = node_end_abs - node_start_abs + 1
                start_line = node_start_abs
                end_line = node_start_abs + len(normalized_code.splitlines())
            else:
                # Insert mode: anchor node is guaranteed statement-level
                if instruction.insert_after:
                    # Insert AFTER node_end_abs
                    insert_pos = node_end_abs + 1
                else:
                    # Insert BEFORE node_start_abs
                    insert_pos = node_start_abs
                new_lines = lines[:insert_pos] + [normalized_code + '\n'] + lines[insert_pos:]
                lines_removed = 0
                start_line = insert_pos
                end_line = insert_pos + len(normalized_code.splitlines())
            
            new_content = ''.join(new_lines)
            
            # Mandatory post-validation: ast.parse must succeed
            # If it raises ANY exception (SyntaxError, IndentationError, etc.), return None
            # to trigger non-destructive fallback to the standard pipeline
            ast.parse(new_content)
            
            # Success path: update _last_inserted_block and return ModifyResult
            FileModifier._last_inserted_block = {
                "start_line": start_line,
                "end_line": end_line,
                "code": normalized_code,
                "target_indent": target_indent
            }
            
            target_name = f"{target_class}.{target_method}" if target_class else target_method
            if is_replace:
                message = f"Smart replaced code in '{target_name}'"
                changes_made = [f"Smart replaced lines {node_start_abs + 1}-{node_end_abs + 1} in {target_name}"]
            else:
                action_str = "after" if instruction.insert_after else "before"
                message = f"Smart inserted code {action_str} anchor in '{target_name}'"
                changes_made = [f"Smart inserted code {action_str} anchor at line {start_line + 1} in {target_name}"]
            
            return ModifyResult(
                success=True,
                new_content=new_content,
                message=message,
                changes_made=changes_made,
                lines_added=len(normalized_code.splitlines()),
                lines_removed=lines_removed
            )
        except Exception as e:
            logger.debug(f"Smart Python code modification failed with exception: {e}")
            return None




_PY_CANONICAL_MODES_FOR_NORMALIZATION: Tuple[str, ...] = (
    "PY_REPLACE_EXISTING",
    "PY_INSERT_NEW",
    "PY PATCH IN METHOD/FUNCTION",
    "PY REPLACE IN METHOD/FUNCTION",
    "PY REPLACE CLASS/FUNCTION",
)


def _python_mode_skeleton(raw: str) -> str:
    """Build the mode skeleton: uppercase, underscores/whitespace removed, '/' preserved."""
    try:
        text = (raw or "").strip().upper()
        return "".join(ch for ch in text if ch not in (" ", "\t", "\n", "\r", "_"))
    except Exception:
        return ""


_PY_CANONICAL_SKELETONS: Dict[str, str] = {
    _python_mode_skeleton(name): name
    for name in _PY_CANONICAL_MODES_FOR_NORMALIZATION
}


def normalize_python_mode_name(raw: str) -> str:
    """Normalize a Python mode name via skeleton comparison (identity for non-canonical).

    Uppercases and strips the input, removes ALL underscores and whitespace (spaces,
    tabs, newlines), collapsing repeated separators, while preserving the '/' inside
    ``METHOD/FUNCTION`` / ``CLASS/FUNCTION``. When the resulting skeleton exactly matches
    one of the five canonical new AI-facing Python mode names, the canonical string is
    returned. Otherwise the uppercased, stripped input is returned unchanged — which is
    the identity for canonical names, legacy/hidden aliases, ``DIFF_*`` names,
    ``REPLACE_FILE``, ``REPLACE_GLOBAL`` and arbitrary unknown strings. Never raises.
    """
    try:
        stripped_upper = (raw or "").strip().upper()
    except Exception:
        return raw
    try:
        skeleton = _python_mode_skeleton(stripped_upper)
    except Exception:
        return stripped_upper
    canonical = _PY_CANONICAL_SKELETONS.get(skeleton)
    if canonical is not None:
        return canonical
    return stripped_upper



def _underscore_tolerant_python_aliases(
    mapping: Dict[str, ModifyMode],
) -> Dict[str, ModifyMode]:
    """Return a copy of ``mapping`` with deterministic underscore-tolerant aliases.

    For each of the five canonical new AI-facing Python mode names, deterministic
    variant keys are generated: all ``_``→space; all space→``_`` (``/`` preserved);
    removal of all separators; removal of only the FIRST separator; replacement of
    only the FIRST separator by the alternative separator. New keys are inserted
    with ``setdefault`` semantics so every existing key keeps its exact value.
    Never raises; never mutates the input mapping.
    """
    try:
        result: Dict[str, ModifyMode] = dict(mapping)
    except Exception:
        return dict(mapping) if mapping else {}
    for canonical in _PY_CANONICAL_MODES_FOR_NORMALIZATION:
        try:
            target = mapping.get(canonical)
        except Exception:
            continue
        if target is None:
            continue
        variants = set()
        try:
            variants.add(canonical.replace("_", " "))
            variants.add(canonical.replace(" ", "_"))
            variants.add("".join(ch for ch in canonical if ch not in (" ", "_")))
            first_idx = None
            for i, ch in enumerate(canonical):
                if ch in (" ", "_"):
                    first_idx = i
                    break
            if first_idx is not None:
                variants.add(canonical[:first_idx] + canonical[first_idx + 1:])
                if canonical[first_idx] == "_":
                    variants.add(canonical[:first_idx] + " " + canonical[first_idx + 1:])
                else:
                    variants.add(canonical[:first_idx] + "_" + canonical[first_idx + 1:])
        except Exception:
            continue
        for variant in variants:
            if variant:
                try:
                    result.setdefault(variant, target)
                except Exception:
                    continue
    return result



def _detect_mode_language_family(file_path: str) -> str:
    """Return one of "python" | "non_python" | "unknown" from the file extension.

    Suffix is obtained from ``Path(file_path).suffix.lower()`` (``.py`` / ``.pyi`` →
    ``"python"``; any other non-empty suffix → ``"non_python"``; empty suffix →
    ``"unknown"``). The block's ``language`` field is ignored — the extension is
    authoritative. Handles ``None``/non-string defensively. Never raises.
    """
    try:
        if not isinstance(file_path, str):
            return "unknown"
        suffix = Path(file_path).suffix.lower()
        if not suffix:
            return "unknown"
        if suffix in (".py", ".pyi"):
            return "python"
        return "non_python"
    except Exception:
        return "unknown"



def _canonical_ai_facing_name_for_mode(mode: str) -> Optional[str]:
    """Return a canonical AI-facing Python name sharing the same ``ModifyMode`` engine.

    For an already-canonical ``FileModifier.AI_FACING_MODES[:8]`` name, returns that
    name. For any other key present in ``FileModifier.MODE_MAPPING``, resolves the
    enum value and returns the FIRST AI-facing name whose mapping value equals that
    enum (deterministic order). When no AI-facing name shares the engine (e.g.
    ``ModifyMode.APPEND_TO_FILE``, ``REPLACE_FUNCTION``, ``ADD_NEW_CLASS``), returns
    ``None``. Every ``FileModifier`` reference is late-bound inside the body. Never
    raises.
    """
    try:
        if not isinstance(mode, str):
            return None
        target_u = mode.strip().upper()
        fm = FileModifier
        try:
            ai_modes = list(getattr(fm, "AI_FACING_MODES", ()) or ())
        except Exception:
            ai_modes = []
        python_ai = ai_modes[:8]
        if not python_ai:
            python_ai = [
                "REPLACE_FILE",
                "REPLACE_METHOD",
                "INSERT_INTO_CLASS",
                "PY REPLACE CLASS/FUNCTION",
                "PY PATCH IN METHOD/FUNCTION",
                "PY REPLACE IN METHOD/FUNCTION",
                "PY_REPLACE_EXISTING",
                "PY_INSERT_NEW",
            ]
        if target_u in python_ai:
            return target_u
        try:
            mapping = getattr(fm, "MODE_MAPPING", {}) or {}
        except Exception:
            return None
        enum_val = mapping.get(target_u)
        if enum_val is None:
            enum_val = mapping.get(mode)
        if enum_val is None:
            return None
        for name in python_ai:
            try:
                if mapping.get(name) == enum_val:
                    return name
            except Exception:
                continue
        return None
    except Exception:
        return None



MODE_LANGUAGE_ANALOGUES: Dict[str, str] = {
    "PY REPLACE CLASS/FUNCTION": "DIFF_REPLACE_TARGET",
    "PY REPLACE IN METHOD/FUNCTION": "DIFF_REPLACE",
    "PY PATCH IN METHOD/FUNCTION": "DIFF_INSERT",
    "PY_REPLACE_EXISTING": "DIFF_REPLACE",
    "PY_INSERT_NEW": "DIFF_INSERT",
    "INSERT_INTO_CLASS": "DIFF_INSERT_TARGET",
    "REPLACE_METHOD": "DIFF_REPLACE_TARGET",
    "REPLACE_CLASS": "DIFF_REPLACE_TARGET",
    "REPLACE_FUNCTION": "DIFF_REPLACE_TARGET",
    "REPLACE CLASS/FUNCTION": "DIFF_REPLACE_TARGET",
    "REPLACE IN METHOD/FUNCTION": "DIFF_REPLACE",
    "PATCH IN METHOD/FUNCTION": "DIFF_INSERT",
    "DIFF_REPLACE": "PY_REPLACE_EXISTING",
    "DIFF_INSERT": "PY_INSERT_NEW",
    "DIFF_REPLACE_TARGET": "PY REPLACE CLASS/FUNCTION",
    "DIFF_INSERT_TARGET": "INSERT_INTO_CLASS",
}

_DIFF_MODE_NAMES: frozenset = frozenset({
    "DIFF_INSERT",
    "DIFF_REPLACE",
    "DIFF_REPLACE_TARGET",
    "DIFF_INSERT_TARGET",
})



def _resolve_mode_for_language(block) -> Tuple[str, bool, Optional[str]]:
    """Return ``(effective_mode, was_corrected, original_mode | None)``.

    Decision contract:
    1. Unknown file family -> no correction.
    2. ``normalize_python_mode_name(block.mode)`` is used for dispatching.
    3. ``REPLACE_FILE`` is language-neutral (no correction).
    4. DIFF family on a Python file -> analogue via ``MODE_LANGUAGE_ANALOGUES``.
    5. Python mode on a non-Python file -> analogue resolved via the shared
       ``resolve_python_mode_diff_analogue`` helper; missing analogue -> no
       correction (leaves the standard refusal intact).
    6. A mode in neither ``MODE_MAPPING`` nor ``_DIFF_MODE_NAMES`` -> no correction.
    7. Already-matching pairs -> no correction.

    Only the mode STRING is corrected; ``block`` is never mutated. Idempotent: a
    second call with an already-corrected ``effective_mode`` yields no correction.
    Never logs, never raises.
    """
    try:
        requested = getattr(block, "mode", "") or ""
        file_path = getattr(block, "file_path", "") or ""
        family = _detect_mode_language_family(file_path)
        if family == "unknown":
            return (requested, False, None)
        mode_u = normalize_python_mode_name(requested)
        if mode_u == "REPLACE_FILE":
            return (requested, False, None)
        if mode_u in _DIFF_MODE_NAMES and family == "python":
            analogue = MODE_LANGUAGE_ANALOGUES.get(mode_u)
            if analogue:
                return (analogue, True, mode_u)
            return (requested, False, None)
        if family == "non_python":
            try:
                fm = FileModifier
                mapping = getattr(fm, "MODE_MAPPING", {}) or {}
            except Exception:
                mapping = {}
            if mode_u in mapping:
                analogue = resolve_python_mode_diff_analogue(mode_u)
                if analogue:
                    return (analogue, True, mode_u)
            return (requested, False, None)
        return (requested, False, None)
    except Exception:
        return (getattr(block, "mode", "") or "", False, None)



def resolve_python_mode_diff_analogue(mode: str) -> Optional[str]:
    """Return the unambiguous non-Python DIFF analogue for a Python-family mode.

    Pure, non-logging, non-raising shared source of truth consumed both by
    ``_resolve_mode_for_language`` (this module) and
    ``_staging_feedback_is_diff_family`` (``app/agents/feedback_handler.py``).

    Behavioural contract:
    - Normalizes ``mode`` via ``normalize_python_mode_name`` and keeps the
      plain uppercased/stripped form.
    - Returns ``None`` for ``None``/non-string input, unknown strings, the
      language-neutral ``REPLACE_FILE`` / ``CREATE_FILE`` names, and any
      ``DIFF_*`` name.
    - Resolution uses only existing ``MODE_LANGUAGE_ANALOGUES`` entries:
      1. a direct entry for the normalized or raw-uppercased requested mode
         whose value is a ``DIFF_*`` name;
      2. otherwise, for a requested mode that is a key of
         ``FileModifier.MODE_MAPPING``, the first mapping key sharing the
         same ``ModifyMode`` enum value that has a DIFF-valued table entry
         (deterministic: mapping insertion order);
      3. otherwise, ``_canonical_ai_facing_name_for_mode`` followed by a
         DIFF-valued table lookup.
    - A returned value is always a member of ``_DIFF_MODE_NAMES``.
    - Never mutates ``MODE_MAPPING`` and never raises.
    """
    try:
        if not isinstance(mode, str) or not mode.strip():
            return None

        try:
            normalized = normalize_python_mode_name(mode)
        except Exception:
            normalized = mode.strip().upper()
        raw_upper = mode.strip().upper()

        if normalized in ("REPLACE_FILE", "CREATE_FILE") or raw_upper in (
            "REPLACE_FILE",
            "CREATE_FILE",
        ):
            return None

        if normalized in _DIFF_MODE_NAMES or raw_upper in _DIFF_MODE_NAMES:
            return None

        def _diff_value(value: Any) -> Optional[str]:
            """Return ``value`` if it is a DIFF name, else ``None``."""
            if isinstance(value, str) and value in _DIFF_MODE_NAMES:
                return value
            return None

        # 1. Direct table lookup for the normalized / raw-uppercased mode.
        for candidate in (normalized, raw_upper):
            if not candidate:
                continue
            direct = _diff_value(MODE_LANGUAGE_ANALOGUES.get(candidate))
            if direct is not None:
                return direct

        # 2. Same-engine mapping key with a DIFF-valued table entry.
        try:
            mapping = getattr(FileModifier, "MODE_MAPPING", {}) or {}
        except Exception:
            mapping = {}
        target_enum = mapping.get(normalized)
        if target_enum is None:
            target_enum = mapping.get(raw_upper)
        if target_enum is not None:
            for key, enum_value in mapping.items():
                if enum_value != target_enum:
                    continue
                analogue = _diff_value(MODE_LANGUAGE_ANALOGUES.get(key))
                if analogue is not None:
                    return analogue

        # 3. Canonical AI-facing name lookup.
        try:
            canonical = _canonical_ai_facing_name_for_mode(normalized)
        except Exception:
            canonical = None
        if canonical:
            analogue = _diff_value(MODE_LANGUAGE_ANALOGUES.get(canonical))
            if analogue is not None:
                return analogue

        return None
    except Exception:
        return None



def _block_with_correction_metadata(block) -> ParsedCodeBlock:
    """Complete missing required target metadata after a wrong-language correction.

    Narrowly-scoped, additive completion of missing required target metadata
    that is performed only when ``_resolve_mode_for_language`` produced an
    explicit cross-family correction. Never renames, deletes or overwrites
    existing fields and never mutates the input object.

    Contract:
    - Internally calls ``_resolve_mode_for_language(block)``. When
      ``was_corrected`` is False, returns the exact same ``block`` object.
    - When an explicit correction occurred AND the effective mode is
      ``DIFF_INSERT_TARGET`` on a ``non_python`` family file AND both
      ``insert_after_target`` and ``insert_before_target`` are empty: derive
      a non-empty trimmed entity name from the first populated of
      ``target_method``, ``target_function``, ``target_class``,
      ``insert_after``, ``insert_before`` and supply it as
      ``insert_after_target``.
    - When an explicit correction occurred AND the effective mode is
      ``INSERT_INTO_CLASS`` on a ``python`` family file AND ``target_class``
      is empty: derive a non-empty trimmed name from the first populated of
      ``insert_after_target``, ``insert_before_target``, ``target_method``,
      ``target_function`` and supply it as ``target_class``.
    - For every other effective mode: no completion, return the original
      object.
    - When completion is required, produce a new ``ParsedCodeBlock`` from the
      original ``to_dict()`` mapping plus only the derived field(s); all
      other attributes remain identical to the original. The original object
      is untouched.
    - On any exception or when no source name is derivable: return the
      original ``block`` unchanged.
    """
    try:
        effective_mode, was_corrected, _original_mode = _resolve_mode_for_language(block)
        if not was_corrected:
            return block

        file_path = getattr(block, "file_path", "") or ""
        family = _detect_mode_language_family(file_path)

        def _trimmed(value: Any) -> str:
            """Return ``value`` as a trimmed non-empty string or ``''``."""
            if isinstance(value, str):
                return value.strip()
            return ""

        def _first_name(*candidates: Any) -> str:
            """Return the first non-empty trimmed candidate or ``''``."""
            for candidate in candidates:
                cleaned = _trimmed(candidate)
                if cleaned:
                    return cleaned
            return ""

        def _extract_entity_name(anchor_text: str) -> Tuple[Optional[str], Optional[str]]:
            """Extract (kind, name) from a text anchor like 'class Alpha:' or 'def foo():'.
            Returns ('class'|'function', name) or (None, None)."""
            if not anchor_text:
                return None, None
            _fl = anchor_text.split('\n')[0].strip()
            _cm = re.match(r'^class\s+(\w+)', _fl)
            if _cm:
                return 'class', _cm.group(1)
            _fm = re.match(r'^(?:async\s+)?def\s+(\w+)', _fl)
            if _fm:
                return 'function', _fm.group(1)
            return None, None

        updates: Dict[str, Any] = {}
        
        if effective_mode == "DIFF_INSERT_TARGET" and family == "non_python":
            if not _trimmed(getattr(block, "insert_after_target", None)) and not _trimmed(
                getattr(block, "insert_before_target", None)
            ):
                derived = _first_name(
                    getattr(block, "target_method", None),
                    getattr(block, "target_function", None),
                    getattr(block, "target_class", None),
                    getattr(block, "insert_after", None),
                    getattr(block, "insert_before", None),
                )
                if derived:
                    updates["insert_after_target"] = derived
        elif effective_mode == "INSERT_INTO_CLASS" and family == "python":
            if not _trimmed(getattr(block, "target_class", None)):
                derived = _first_name(
                    getattr(block, "insert_after_target", None),
                    getattr(block, "insert_before_target", None),
                    getattr(block, "target_method", None),
                    getattr(block, "target_function", None),
                )
                # Q2-FIX: fallback — извлекаем имя класса из текстового якоря
                if not derived:
                    _anch = (
                        _trimmed(getattr(block, "insert_after", None))
                        or _trimmed(getattr(block, "insert_before", None))
                    )
                    _kind, _name = _extract_entity_name(_anch)
                    if _kind == 'class' and _name:
                        derived = _name
                if derived:
                    updates["target_class"] = derived
        elif effective_mode == "PY_INSERT_NEW" and family == "python":
            # Q1-FIX: выводим целевую область из якоря, чтобы
            # _insert_into_file использовал target-bounded ветку
            # (сохраняет отступы вместо .strip())
            if (
                not _trimmed(getattr(block, "target_class", None))
                and not _trimmed(getattr(block, "target_function", None))
                and not _trimmed(getattr(block, "target_method", None))
                and not _trimmed(getattr(block, "target_attribute", None))
            ):
                _anch = (
                    _trimmed(getattr(block, "insert_after", None))
                    or _trimmed(getattr(block, "insert_before", None))
                )
                _kind, _name = _extract_entity_name(_anch)
                if _kind == 'class' and _name:
                    updates["target_class"] = _name
                elif _kind == 'function' and _name:
                    updates["target_function"] = _name
        if not updates:
            return block

        try:
            data = block.to_dict()
        except Exception:
            return block
        for key, value in updates.items():
            data[key] = value
        try:
            return ParsedCodeBlock(**data)
        except Exception:
            return block
    except Exception:
        return block


FileModifier.MODE_MAPPING.update(_underscore_tolerant_python_aliases(FileModifier.MODE_MAPPING))
