# app/services/change_validator.py
"""
Change Validator для Agent Mode.

Многоуровневая валидация изменений кода через VirtualFileSystem.
Проверяет код ДО его реального применения к файлам.

Уровни валидации:
1. SYNTAX - синтаксис всех затронутых файлов
2. IMPORTS - все импорты разрешимы (stdlib, pip, project)
3. TYPES - проверка типов через mypy
4. INTEGRATION - совместимость с зависимыми файлами
5. RUNTIME - import без ошибок в subprocess
6. TESTS - запуск связанных тестов (test_*.py)
"""

from __future__ import annotations
import threading
import asyncio

import ast
import sys
import os
import re
import json
import logging
import tempfile
import shutil
import subprocess
from pathlib import Path
from typing import Dict, List, Optional, Set, Any, Tuple, TYPE_CHECKING
from dataclasses import dataclass, field
from enum import Enum
from app.tools.dependency_manager import IMPORT_TO_PACKAGE, get_import_to_package_mapping, DependencyManager, InstallResult
from app.services.runtime_tester import RuntimeTester, RuntimeTestSummary, TestStatus, AppType
from app.services.language_adapter import AdapterManager

import time

if TYPE_CHECKING:
    from app.services.virtual_fs import VirtualFileSystem, AffectedFiles




logger = logging.getLogger(__name__)


# ============================================================================
# ENUMS & DATA STRUCTURES
# ============================================================================

class ValidationLevel(Enum):
    """Уровни валидации"""
    SYNTAX = "syntax"
    IMPORTS = "imports"
    TYPES = "types"
    INTEGRATION = "integration"
    RUNTIME = "runtime"
    TESTS = "tests"


class IssueSeverity(Enum):
    """Серьёзность проблемы"""
    ERROR = "error"
    WARNING = "warning"
    INFO = "info"

class ValidationErrorCode(Enum):
    """Unique error codes for validation issues, categorized by language and error type."""
    
    # Python errors
    PYTHON_SYNTAX_ERROR = "python_syntax_error"
    PYTHON_IMPORT_ERROR = "python_import_error"
    PYTHON_RUNTIME_ERROR = "python_runtime_error"
    PYTHON_TYPE_ERROR = "python_type_error"
    
    # JavaScript/TypeScript errors
    JS_SYNTAX_ERROR = "javascript_syntax_error"
    JS_LINT_ERROR = "javascript_lint_error"
    JS_COMPILE_ERROR = "javascript_compile_error"
    JS_MISSING_MODULE = "javascript_missing_module"
    TS_SYNTAX_ERROR = "typescript_syntax_error"
    TS_COMPILE_ERROR = "typescript_compile_error"
    TS_TYPE_ERROR = "typescript_type_error"
    
    # Go errors
    GO_SYNTAX_ERROR = "go_syntax_error"
    GO_COMPILE_ERROR = "go_compile_error"
    GO_LINT_ERROR = "go_lint_error"
    GO_MISSING_PACKAGE = "go_missing_package"
    
    # Java errors
    JAVA_SYNTAX_ERROR = "java_syntax_error"
    JAVA_COMPILE_ERROR = "java_compile_error"
    JAVA_LINT_ERROR = "java_lint_error"
    JAVA_MISSING_PACKAGE = "java_missing_package"
    
    # Generic errors
    UNKNOWN_ERROR = "unknown_error"
    TIMEOUT_ERROR = "timeout_error"


def get_error_code_for_language(language: str, error_type: str) -> str:
    code_map = {
        ("python", "syntax"): ValidationErrorCode.PYTHON_SYNTAX_ERROR.value,
        ("python", "import"): ValidationErrorCode.PYTHON_IMPORT_ERROR.value,
        ("python", "runtime"): ValidationErrorCode.PYTHON_RUNTIME_ERROR.value,
        ("python", "type"): ValidationErrorCode.PYTHON_TYPE_ERROR.value,
        ("javascript", "syntax"): ValidationErrorCode.JS_SYNTAX_ERROR.value,
        ("javascript", "lint"): ValidationErrorCode.JS_LINT_ERROR.value,
        ("javascript", "compile"): ValidationErrorCode.JS_COMPILE_ERROR.value,
        ("javascript", "missing"): ValidationErrorCode.JS_MISSING_MODULE.value,
        ("typescript", "syntax"): ValidationErrorCode.TS_SYNTAX_ERROR.value,
        ("typescript", "compile"): ValidationErrorCode.TS_COMPILE_ERROR.value,
        ("typescript", "type"): ValidationErrorCode.TS_TYPE_ERROR.value,
        # [TSX FIX] TSX reuses TS error codes but has separate language identifier
        ("tsx", "syntax"): ValidationErrorCode.TS_SYNTAX_ERROR.value,
        ("tsx", "compile"): ValidationErrorCode.TS_COMPILE_ERROR.value,
        ("tsx", "type"): ValidationErrorCode.TS_TYPE_ERROR.value,
        ("go", "syntax"): ValidationErrorCode.GO_SYNTAX_ERROR.value,
        ("go", "compile"): ValidationErrorCode.GO_COMPILE_ERROR.value,
        ("go", "lint"): ValidationErrorCode.GO_LINT_ERROR.value,
        ("go", "missing"): ValidationErrorCode.GO_MISSING_PACKAGE.value,
        ("java", "syntax"): ValidationErrorCode.JAVA_SYNTAX_ERROR.value,
        ("java", "compile"): ValidationErrorCode.JAVA_COMPILE_ERROR.value,
        ("java", "lint"): ValidationErrorCode.JAVA_LINT_ERROR.value,
        ("java", "missing"): ValidationErrorCode.JAVA_MISSING_PACKAGE.value,
    }
    return code_map.get((language.lower(), error_type.lower()), ValidationErrorCode.UNKNOWN_ERROR.value)

@dataclass
class ValidationIssue:
    """Проблема, обнаруженная при валидации"""
    level: ValidationLevel
    severity: IssueSeverity
    file_path: str
    message: str
    line: Optional[int] = None
    column: Optional[int] = None
    code: Optional[str] = None
    suggestion: Optional[str] = None
    language: Optional[str] = None
    
    def __str__(self) -> str:
        loc = f":{self.line}" if self.line else ""
        col = f":{self.column}" if self.column else ""
        lang = f" [{self.language}]" if self.language else ""
        return f"[{self.level.value}]{lang} {self.file_path}{loc}{col}: {self.message}"
    
    def to_dict(self) -> Dict[str, Any]:
        return {
            "level": self.level.value,
            "severity": self.severity.value,
            "file_path": self.file_path,
            "message": self.message,
            "line": self.line,
            "column": self.column,
            "code": self.code,
            "suggestion": self.suggestion,
            "language": self.language,
        }


@dataclass
class TestFileInfo:
    """Информация о найденном тестовом файле"""
    path: str
    related_to: str
    test_type: str
    priority: int


@dataclass
class ValidationResult:
    """Результат валидации"""
    success: bool
    issues: List[ValidationIssue] = field(default_factory=list)
    checked_files: List[str] = field(default_factory=list)
    new_files: List[str] = field(default_factory=list)
    levels_passed: List[ValidationLevel] = field(default_factory=list)
    levels_failed: List[ValidationLevel] = field(default_factory=list)
    levels_skipped: List[ValidationLevel] = field(default_factory=list)
    duration_ms: float = 0.0
    details: Dict[str, Any] = field(default_factory=dict)
    
    test_files_found: List[TestFileInfo] = field(default_factory=list)
    tests_run: int = 0
    tests_passed: int = 0
    tests_failed: int = 0
    
    # NEW: RUNTIME статистика
    runtime_files_checked: int = 0
    runtime_files_passed: int = 0
    runtime_files_failed: int = 0
    
    runtime_files_skipped: int = 0
    runtime_test_summary: Optional[Dict[str, Any]] = None  # RuntimeTestSummary.to_dict()
    
    auto_format_stats: Dict[str, Any] = field(default_factory=dict)

    
    @property
    def errors(self) -> List[ValidationIssue]:
        return [i for i in self.issues if i.severity == IssueSeverity.ERROR]
    
    @property
    def warnings(self) -> List[ValidationIssue]:
        return [i for i in self.issues if i.severity == IssueSeverity.WARNING]
    
    @property
    def error_count(self) -> int:
        return len(self.errors)
    
    @property
    def warning_count(self) -> int:
        return len(self.warnings)
    
    def summary(self) -> str:
        parts = [f"{'✅ PASSED' if self.success else '❌ FAILED'}"]
        parts.append(f"Files: {len(self.checked_files)}")
        if self.errors:
            parts.append(f"Errors: {self.error_count}")
        if self.warnings:
            parts.append(f"Warnings: {self.warning_count}")
        if self.test_files_found:
            parts.append(f"Tests: {self.tests_passed}/{self.tests_run}")
        parts.append(f"Time: {self.duration_ms:.1f}ms")
        return " | ".join(parts)
    
    
    def to_dict(self) -> Dict[str, Any]:
        return {
            "success": self.success,
            "issues": [i.to_dict() for i in self.issues],
            "checked_files": self.checked_files,
            "new_files": self.new_files,
            "levels_passed": [l.value for l in self.levels_passed],
            "levels_failed": [l.value for l in self.levels_failed],
            "levels_skipped": [l.value for l in self.levels_skipped],
            "duration_ms": self.duration_ms,
            "error_count": self.error_count,
            "warning_count": self.warning_count,
            # TESTS
            "test_files_found": [
                {"path": t.path, "related_to": t.related_to, "type": t.test_type}
                for t in self.test_files_found
            ],
            "tests_run": self.tests_run,
            "tests_passed": self.tests_passed,
            "tests_failed": self.tests_failed,
            # RUNTIME
            "runtime_files_checked": self.runtime_files_checked,
            "runtime_files_passed": self.runtime_files_passed,
            "runtime_files_failed": self.runtime_files_failed,
            "runtime_files_skipped": self.runtime_files_skipped,  # NEW
            "runtime_test_summary": self.runtime_test_summary,     # NEW
            "auto_format_stats": self.auto_format_stats,
        }


@dataclass
class ValidatorConfig:
    """Конфигурация валидатора"""
    enabled_levels: List[ValidationLevel] = field(default_factory=lambda: [
        ValidationLevel.SYNTAX,
        ValidationLevel.IMPORTS,
        ValidationLevel.TYPES,
        ValidationLevel.INTEGRATION,
        ValidationLevel.RUNTIME,
    ])
    
    # IMPORTS
    check_pip_packages: bool = True
    check_stdlib: bool = True
    check_project_modules: bool = True
    
    # TYPES (mypy)
    mypy_strict: bool = False
    mypy_ignore_missing_imports: bool = True
    
    # RUNTIME
    runtime_timeout_sec: int = 150
    
    # TESTS
    run_related_tests: bool = True
    test_timeout_sec: int = 750
    test_patterns: List[str] = field(default_factory=lambda: [
        "test_{name}.py",
        "{name}_test.py",
        "tests/test_{name}.py",
        "tests/{name}_test.py",
        "test/test_{name}.py",
    ])
    
    max_workers: int = 4
    fail_on_warnings: bool = False
    fail_on_test_failure: bool = True


# ============================================================================
# MAIN VALIDATOR CLASS
# ============================================================================

class ChangeValidator:
    """
    Многоуровневый валидатор изменений кода.
    Работает с VirtualFileSystem.
    """
    
    _STDLIB_MODULES: Optional[Set[str]] = None
    
    PLATFORM_SPECIFIC_MODULES: Set[str] = {
        # Windows
        'win32gui', 'win32process', 'win32api', 'win32con', 'win32com',
        'win32file', 'win32event', 'win32security', 'win32service',
        'win32pipe', 'win32net', 'win32print', 'win32clipboard',
        'pythoncom', 'pywintypes', 'wmi', 'winreg', 'msvcrt',
        'ctypes.wintypes',
        
        # macOS
        'AppKit', 'Foundation', 'Cocoa', 'CoreFoundation', 'CoreGraphics',
        'CoreServices', 'CoreText', 'objc', 'PyObjCTools',
        'Quartz', 'LaunchServices', 'ScriptingBridge',
        
        # Linux
        'Xlib', 'gi', 'dbus', 'apt', 'rpm',
        'xdg', 'pyudev', 'evdev',
        
        # Platform detection (always valid)
        'platform', 'sys',
    }    
    
    
    def __init__(
        self,
        vfs: 'VirtualFileSystem',
        config: Optional[ValidatorConfig] = None,
    ):
        self.vfs = vfs
        self.config = config or ValidatorConfig()
        
        self._pip_packages_cache: Optional[Set[str]] = None
        self._project_modules_cache: Optional[Set[str]] = None
        self._requirements_cache: Optional[Set[str]] = None
        self._syntax_checker = None
        
        
        if ChangeValidator._STDLIB_MODULES is None:
            ChangeValidator._STDLIB_MODULES = self._get_stdlib_modules()
        
        logger.debug(f"ChangeValidator initialized with levels: {[l.value for l in self.config.enabled_levels]}")
    
    @property
    def syntax_checker(self):
        if self._syntax_checker is None:
            from app.services.syntax_checker import SyntaxChecker
            # Pass project python path to ensure formatting tools are found in project's venv
            project_python = self.vfs.get_project_python()
            self._syntax_checker = SyntaxChecker(project_python_path=project_python)
        return self._syntax_checker
    
    # ========================================================================
    # PUBLIC API
    # ========================================================================
    
    async def validate(
        self,
        levels: Optional[List[ValidationLevel]] = None,
    ) -> ValidationResult:
        """Запускает валидацию по указанным уровням."""
        start_time = time.time()
        
        # NEW: Инвалидируем кэши перед каждой валидацией
        # Это критично для корректной работы с VFS между итерациями
        self._project_modules_cache = None
        self._pip_packages_cache = None
        
        levels_to_check = levels or self.config.enabled_levels
        
        result = ValidationResult(
            success=True,
            checked_files=[],
            levels_passed=[],
            levels_failed=[],
            levels_skipped=[],
        )
        
        # Получаем affected files
        affected = self.vfs.get_affected_files()
        all_files = list(affected.changed_files) + list(affected.new_files) + list(affected.dependent_files)
        result.checked_files = all_files
        result.new_files = list(affected.new_files)  # Сохраняем список новых файлов
        
        # Ищем тестовые файлы
        test_files = self._find_related_test_files(list(affected.changed_files))
        result.test_files_found = test_files
        
        if test_files:
            logger.info(f"Found {len(test_files)} related test files")
        
        if not all_files and not test_files:
            logger.info("No files to validate")
            result.duration_ms = (time.time() - start_time) * 1000
            return result
        
        logger.info(f"Validating {len(all_files)} files")
        
        # Проходим по уровням
        for level in ValidationLevel:
            if level not in levels_to_check:
                result.levels_skipped.append(level)
                continue
            
            if level not in self.config.enabled_levels:
                result.levels_skipped.append(level)
                continue
            
            logger.debug(f"Running {level.value} validation...")
            
            try:
                issues = await self._run_level(level, all_files, result)
                result.issues.extend(issues)
                
                level_errors = [i for i in issues if i.severity == IssueSeverity.ERROR]
                
                if level_errors:
                    result.levels_failed.append(level)
                    result.success = False
                    
                    if level in (ValidationLevel.SYNTAX, ValidationLevel.IMPORTS):
                        logger.warning(f"Stopping validation due to {level.value} errors")
                        break
                else:
                    result.levels_passed.append(level)
                    
            except Exception as e:
                logger.error(f"Error in {level.value} validation: {e}", exc_info=True)
                result.issues.append(ValidationIssue(
                    level=level,
                    severity=IssueSeverity.ERROR,
                    file_path="<validator>",
                    message=f"Validation error: {e}",
                ))
                result.levels_failed.append(level)
                result.success = False
        
        result.duration_ms = (time.time() - start_time) * 1000
        
        if self.config.fail_on_warnings and result.warnings:
            result.success = False
        
        logger.info(f"Validation complete: {result.summary()}")
        
        return result

    
    async def validate_syntax_only(self) -> ValidationResult:
        return await self.validate(levels=[ValidationLevel.SYNTAX])
    
    async def validate_before_commit(self) -> ValidationResult:
        return await self.validate(levels=[
            ValidationLevel.SYNTAX,
            ValidationLevel.IMPORTS,
            ValidationLevel.TYPES,
            ValidationLevel.INTEGRATION,
        ])
    
    async def validate_full(self) -> ValidationResult:
        return await self.validate(levels=list(ValidationLevel))

    async def validate_quick(self) -> ValidationResult:
        """Быстрая валидация (только синтаксис и импорты)."""
        return await self.validate(levels=[
            ValidationLevel.SYNTAX,
            ValidationLevel.IMPORTS,
        ])
    
    # ========================================================================
    # LEVEL DISPATCHER
    # ========================================================================
    
    async def _run_level(
        self,
        level: ValidationLevel,
        files: List[str],
        result: Optional[ValidationResult] = None,
    ) -> List[ValidationIssue]:
        """Run validation for a specific level."""
        if level == ValidationLevel.SYNTAX:
            return await self._check_syntax(files, result)
        elif level == ValidationLevel.IMPORTS:
            return await self._check_imports(files)
        elif level == ValidationLevel.TYPES:
            return await self._check_types(files)
        elif level == ValidationLevel.INTEGRATION:
            return await self._check_integration(files)
        elif level == ValidationLevel.RUNTIME:
            return await self._check_runtime(files, result)
        elif level == ValidationLevel.TESTS:
            if result is None:
                return []
            return await self._check_tests(result)
        else:
            return []
    
    
    
    # ========================================================================
    # LEVEL 1: SYNTAX
    # ========================================================================
    
    async def _check_syntax(self, files: List[str], result: Optional[ValidationResult] = None) -> List[ValidationIssue]:
            """Проверяет синтаксис Python файлов и выполняет linting/компиляцию для других языков."""
            issues = []

            # Initialize stats if result object is provided
            if result is not None and "tools" not in result.auto_format_stats:
                checker = self.syntax_checker
                result.auto_format_stats = {
                    "tools": {
                        "black": getattr(checker, "_black_available", False),
                        "autopep8": getattr(checker, "_autopep8_available", False),
                        "isort": getattr(checker, "_isort_available", False),
                        "yapf": getattr(checker, "_yapf_available", False),
                    },
                    "stats": {
                        "checked": 0,
                        "with_errors": 0,
                        "fixed": 0,
                        "failed": 0
                    },
                    "fixed_files": [],
                    "failed_files": []  # NEW: Track failures
                }

            # ========================================================================
            # PYTHON FILE VALIDATION
            # ========================================================================
            for file_path in files:
                if not file_path.endswith('.py'):
                    continue
    
                if result:
                    result.auto_format_stats["stats"]["checked"] += 1
    
                content = self.vfs.read_file(file_path)
                if content is None:
                    continue
    
                check_result = self.syntax_checker.check_python(content, auto_fix=True)
    
                # === LOGIC FOR STATS ===
                if check_result.was_auto_fixed:
                    # Success
                    logger.info(f"[VALIDATION] Auto-formatted {file_path}: {check_result.applied_fixes}")
                    if result:
                        result.auto_format_stats["stats"]["fixed"] += 1
                        result.auto_format_stats["stats"]["with_errors"] += 1
                        result.auto_format_stats["fixed_files"].append({
                            "file": file_path,
                            "fixes": check_result.applied_fixes
                        })
                elif not check_result.is_valid:
                    # Failure
                    logger.warning(f"[VALIDATION] Syntax errors in {file_path} could not be auto-fixed.")
                    if result:
                        result.auto_format_stats["stats"]["failed"] += 1
                        result.auto_format_stats["stats"]["with_errors"] += 1
                        result.auto_format_stats["failed_files"].append({
                            "file": file_path,
                            "attempts": getattr(check_result, "attempted_fixes", []),
                            "errors": [i.message for i in check_result.issues[:2]]
                        })
    
                # === COLLECT ISSUES ===
                if not check_result.is_valid:
                    for issue in check_result.issues:
                        issues.append(ValidationIssue(
                            level=ValidationLevel.SYNTAX,
                            severity=IssueSeverity.ERROR,
                            file_path=file_path,
                            message=issue.message,
                            line=issue.line,
                            column=issue.column,
                            suggestion=issue.suggestion,
                            language="python",
                        ))
    
    
    
    
                # === STAGE VALID CHANGES ===
                if check_result.was_auto_fixed and check_result.fixed_content and check_result.is_valid:
                    # === ОТЛАДКА 2: Проверка авто-фикса ===
                    is_reverted = (check_result.fixed_content.strip() == content.strip())
                    print(f"🔍 [TRACE-AUTOFIX] Файл: {file_path}")
                    print(f"   Код из VFS:       {len(content)} символов")
                    print(f"   Код после фикса:  {len(check_result.fixed_content)} символов")
                    print(f"   Код изменен:      {not is_reverted}")
                    if len(check_result.fixed_content) < len(content) - 50:
                        print("[TRACE-AUTOFIX] ВНИМАНИЕ: Авто-фикс значительно уменьшил размер файла (возможен откат к старой версии)")
                    # =====================================

                    logger.info(f"[VALIDATION] Staging auto-fixed content for {file_path}")
                    self.vfs.stage_change(file_path, check_result.fixed_content)
            # ========================================================================
            # NON-PYTHON FILE VALIDATION (JS/TS, Go, Java)
            # Uses two-phase approach:
            # 1. Auto-fix phase: Apply fixes to individual files
            # 2. Grouped validation phase: Compile files together to resolve dependencies
            # ========================================================================

            adapter_manager = AdapterManager.get_instance(project_root=self.vfs.project_root, vfs=self.vfs)

            # [go.sum] Quiet sanity check BEFORE DependencyManager init / config
            # materialization: a malformed staged go.sum must never reach the disk.
            # Pure string check, no subprocess, never raises, no ValidationIssue.
            go_adapter_for_sum = None
            try:
                from app.services.go_adapter import GoAdapter
                go_adapter_for_sum = GoAdapter(project_root=self.vfs.project_root, vfs=self.vfs)
                go_adapter_for_sum.sanitize_go_sum()
            except Exception as e:
                logger.debug(f"[SYNTAX] go.sum sanitize skipped: {e}")

            dependency_manager = DependencyManager(project_root=self.vfs.project_root, vfs=self.vfs)

            # ========================================================================
            # PRE-INSTALL: Install dependencies from config files (pom.xml, package.json, go.mod)
            # This ensures dependencies are available before compilation
            # ========================================================================
            try:
                config_install_results = dependency_manager.install_all_dependencies_from_config(vfs=self.vfs)
                for lang, install_result in config_install_results.items():
                    if install_result is not None:
                        if install_result.all_success:
                            logger.info(f"[SYNTAX] Pre-installed {lang} dependencies: {install_result.successful} packages")
                        elif install_result.failed > 0:
                            logger.warning(f"[SYNTAX] Some {lang} dependencies failed to install: {install_result.failed} failed")
            except Exception as e:
                logger.warning(f"[SYNTAX] Failed to pre-install dependencies from config files: {e}")

            # [go.sum] Pick up the copy regenerated on disk by the pre-install above.
            # This is the safe (main-thread) hand-off of the background disk repair.
            if go_adapter_for_sum is not None:
                try:
                    go_adapter_for_sum.sanitize_go_sum()
                except Exception as e:
                    logger.debug(f"[SYNTAX] go.sum re-sanitize skipped: {e}")

# Launch silent dependency installation in background thread
            try:
                thread = threading.Thread(target=self._silent_dependency_install, args=(files,), daemon=True)
                thread.start()
            except Exception:
                pass

            # Collect non-Python files that have adapters
            non_py_files = [f for f in files if not f.endswith('.py') and adapter_manager.is_supported(f)]

            if not non_py_files:
                return issues

            logger.info(f"[SYNTAX] Processing {len(non_py_files)} non-Python files with grouped validation")

            # ========================================================================
            # PHASE 1: Auto-fix individual files (formatting, simple fixes)
            # ========================================================================
            for file_path in non_py_files:
                if result:
                    result.auto_format_stats["stats"]["checked"] += 1
    
                content = self.vfs.read_file(file_path)
                if content is None:
                    continue
    
                file_language = adapter_manager.get_language_for_file(file_path) or "unknown"
                original_content = content
    
                # Skip Java files from Phase 1 auto-fix; defer to Phase 2 check_java
                if file_language == 'java':
                    continue
    
                # Try auto-fix for formatting issues (non-Java only)
                try:
                    fixed_code, _ = adapter_manager.lint_file(content, file_path, fix=True)
        
                    # Stage fixed code if it changed (we'll validate it in phase 2)
                    if fixed_code != content and fixed_code.strip():
                        logger.info(f"[SYNTAX] Auto-formatted {file_path} ({file_language})")
                        self.vfs.stage_change(file_path, fixed_code)
                        if result:
                            result.auto_format_stats["stats"]["fixed"] += 1
                            result.auto_format_stats["fixed_files"].append({
                                "file": file_path,
                                "fixes": [f"Auto-format applied ({file_language})"]
                            })
                except Exception as e:
                    logger.warning(f"[SYNTAX] Auto-fix failed for {file_path}: {e}")

            # ========================================================================
            # PHASE 2: Grouped compilation check (resolves inter-file dependencies)
            # ========================================================================

            # Group files by language for batch compilation
            files_by_language: Dict[str, List[Tuple[str, str]]] = {}

            for file_path in non_py_files:
                # Read the latest content (may have been auto-fixed in phase 1)
                content = self.vfs.read_file(file_path)
                if content is None:
                    continue
    
                language = adapter_manager.get_language_for_file(file_path) or "unknown"
    
                if language not in files_by_language:
                    files_by_language[language] = []
    
                files_by_language[language].append((content, file_path))

            # Compile each language group together
            for language, language_files in files_by_language.items():
                if not language_files:
                    continue
    
                logger.info(f"[SYNTAX] Batch compiling {len(language_files)} {language} files together")

                # Handle JS/TS/Go using tree-sitter syntax checks
                if language in ('javascript', 'js', 'typescript', 'ts', 'tsx', 'jsx', 'go'):
                    for code, file_path in language_files:
                        if language in ('javascript', 'js'):
                            check_result = self.syntax_checker.check_javascript(code, auto_fix=True)
                        elif language in ('typescript', 'ts'):
                            if file_path.endswith('.tsx'):
                                check_result = self.syntax_checker.check_tsx(code, auto_fix=True)
                            else:
                                check_result = self.syntax_checker.check_typescript(code, auto_fix=True)
                        elif language in ('tsx', 'jsx'):  # Объединяем tsx и jsx
                            check_result = self.syntax_checker.check_tsx(code, auto_fix=True)
                        elif language == 'go':                            
                            check_result = self.syntax_checker.check_go(code, auto_fix=True)

                        # Process tree-sitter check results for JS/TS/Go/TSX
                        if not check_result.is_valid:
                            for issue in check_result.issues:
                                issues.append(ValidationIssue(
                                    level=ValidationLevel.SYNTAX,
                                    severity=IssueSeverity.ERROR,
                                    file_path=file_path,
                                    message=f"[{language.upper()} Syntax Error] {file_path}: {issue.message}",
                                    line=issue.line,
                                    column=issue.column,
                                    code=f"{language}_syntax_error",
                                    language=language,
                                    suggestion=issue.suggestion,
                                ))
                            if result is not None:
                                result.auto_format_stats["stats"]["with_errors"] += 1
                                result.auto_format_stats["stats"]["failed"] += 1
                                result.auto_format_stats["failed_files"].append({
                                    "file": file_path,
                                    "errors": [i.message for i in check_result.issues[:2]]
                                })
                        elif check_result.was_auto_fixed and check_result.fixed_content and check_result.is_valid:
                            self.vfs.stage_change(file_path, check_result.fixed_content)
                            if result is not None:
                                result.auto_format_stats["stats"]["fixed"] += 1
                                result.auto_format_stats["fixed_files"].append({
                                    "file": file_path,
                                    "fixes": check_result.applied_fixes
                                })

                continue  # Skip compile_check_with_deps for JS/TS/Go/TSX (handled by tree-sitter above)
               
                if language == 'java':
                    for code, file_path in language_files:
                        # PHASE 2A: Check for syntax errors WITHOUT auto-fixing
                        check_result_no_fix = self.syntax_checker.check_java(code, auto_fix=False)

                        # If no errors, file is valid
                        if check_result_no_fix.is_valid:
                            logger.info(f"[SYNTAX] Java file valid: {file_path}")
                            continue

                            # Examine errors to determine if they are ONLY semicolon-related
                            has_non_semicolon_errors = False
                            for issue in check_result_no_fix.issues:
                                # Check if error is about missing semicolons
                                if not (("Missing ';'" in issue.message or "missing ';'" in issue.message or "';'" in issue.message)):
                                    has_non_semicolon_errors = True
                                    break

                                    if has_non_semicolon_errors:
                                        # Non-semicolon errors - report as errors, don't attempt fix
                                        for issue in check_result_no_fix.issues:
                                            logger.error(f"[JAVA SYNTAX] Unfixable error in {file_path}: {issue.message}")
                                            issues.append(ValidationIssue(
                                            level=ValidationLevel.SYNTAX,
                                            severity=IssueSeverity.ERROR,
                                            file_path=file_path,
                                            message=f"[Java Syntax Error] {file_path}: {issue.message}",
                                            line=issue.line,
                                            column=issue.column,
                                            code="java_syntax_error",
                                            language="java"
                                            ))

                                            if result is not None:
                                                result.auto_format_stats["stats"]["with_errors"] += 1
                                                result.auto_format_stats["stats"]["failed"] += 1
                                                result.auto_format_stats["failed_files"].append({
                                                "file": file_path,
                                                "errors": [i.message for i in check_result_no_fix.issues]
                                                })
                                            else:
                                                # All errors are semicolon-only - attempt auto-fix
                                                check_result_fix = self.syntax_checker.check_java(code, auto_fix=True)

                                                if check_result_fix.was_auto_fixed and check_result_fix.fixed_content and check_result_fix.is_valid:
                                                    # Auto-fix succeeded
                                                    logger.info(f"[SYNTAX] Successfully auto-fixed semicolon errors in {file_path}")
                                                    self.vfs.stage_change(file_path, check_result_fix.fixed_content)
                                                    if result is not None:
                                                        result.auto_format_stats["stats"]["fixed"] += 1
                                                        result.auto_format_stats["fixed_files"].append({
                                                        "file": file_path,
                                                        "fixes": check_result_fix.applied_fixes
                                                        })
                                                    else:
                                                        # Auto-fix failed - report error and don't stage
                                                        logger.error(f"[JAVA SYNTAX] Auto-fix failed for semicolon errors in {file_path}")
                                                        for issue in check_result_no_fix.issues:
                                                            issues.append(ValidationIssue(
                                                            level=ValidationLevel.SYNTAX,
                                                            severity=IssueSeverity.ERROR,
                                                            file_path=file_path,
                                                            message=f"[Java Syntax Error] {file_path}: {issue.message}",
                                                            line=issue.line,
                                                            column=issue.column,
                                                            code="java_syntax_error",
                                                            language="java"
                                                            ))

                                                            if result is not None:
                                                                result.auto_format_stats["stats"]["with_errors"] += 1
                                                                result.auto_format_stats["stats"]["failed"] += 1
                                                                result.auto_format_stats["failed_files"].append({
                                                                "file": file_path,
                                                                "errors": [i.message for i in check_result_no_fix.issues]
                                                                })

                                                                continue  # Skip compile_check_with_deps for Java
                    for code, file_path in language_files:
                        check_result = self.syntax_checker.check_java(code, auto_fix=True)
                
                        if check_result.was_auto_fixed and check_result.fixed_content and check_result.is_valid:
                            logger.info(f"[SYNTAX] Successfully auto-fixed syntax errors in {file_path}")
                            self.vfs.stage_change(file_path, check_result.fixed_content)
                            if result is not None:
                                result.auto_format_stats["stats"]["fixed"] += 1
                                result.auto_format_stats["fixed_files"].append({
                                    "file": file_path,
                                    "fixes": check_result.applied_fixes
                                })
                        elif not check_result.is_valid:
                            for issue in check_result.issues:
                                # Format message with file name and error type
                                message = f"[Java Syntax Error] {file_path}: {issue.message}"
                                if issue.line is not None:
                                    message += f" (line {issue.line})"
                            
                                issues.append(ValidationIssue(
                                    level=ValidationLevel.SYNTAX,
                                    severity=IssueSeverity.ERROR,
                                    file_path=file_path,
                                    message=message,
                                    line=issue.line,
                                    column=issue.column,
                                    code="java_syntax_error",
                                    language="java"
                                ))
                            
                                # Log at error level with clear formatting
                                log_message = f"[JAVA SYNTAX] Unfixable syntax error in {file_path}: {issue.message}"
                                if issue.line is not None:
                                    log_message += f" (line {issue.line})"
                                logger.error(log_message)
                    
                            if result is not None:
                                result.auto_format_stats["stats"]["with_errors"] += 1
                                result.auto_format_stats["stats"]["failed"] += 1
                                result.auto_format_stats["failed_files"].append({
                                    "file": file_path,
                                    "errors": [i.message for i in check_result.issues]
                                })
            
                    continue  # Skip compile_check_with_deps for Java
    
                try:
                    # Use compile_check_with_deps for grouped compilation
                    compile_result = adapter_manager.compile_check_with_deps(
                        [(code, fp, language) for code, fp in language_files]
                    )
        
                    if compile_result.get('success', False):
                        logger.info(f"[SYNTAX] All {len(language_files)} {language} files passed grouped compilation")
                    else:
                        # Compilation failed - collect errors
                        stderr = compile_result.get('stderr', '')
            
                        # Check for missing dependencies
                        missing_deps = dependency_manager.detect_missing_dependencies_from_errors(
                            stderr, language
                        )
            
                        if missing_deps:
                            logger.info(f"[SYNTAX] Detected missing dependencies for {language}: {missing_deps}")
                
                            # Try to install missing dependencies
                            any_installed = False
                            for package in missing_deps:
                                try:
                                    logger.info(f"[SYNTAX] Installing missing dependency: {package} for {language}")
                                    install_result = dependency_manager.install_dependency_for_language(package, language)
                                    if install_result.status == InstallResult.SUCCESS:
                                        logger.info(f"[SYNTAX] Successfully installed {package}")
                                        any_installed = True
                                    else:
                                        logger.warning(f"[SYNTAX] Failed to install {package}: {install_result.message}")
                                except Exception as e:
                                    logger.warning(f"[SYNTAX] Error installing {package}: {e}")
                
                            # Re-run compilation if dependencies were installed
                            if any_installed:
                                logger.info(f"[SYNTAX] Re-running grouped compilation for {language} after dependency installation")
                    
                                # Re-read files (content unchanged, but dependencies now available)
                                compile_result = adapter_manager.compile_check_with_deps(
                                    [(code, fp, language) for code, fp in language_files]
                                )
                    
                                if compile_result.get('success', False):
                                    logger.info(f"[SYNTAX] All {language} files passed after dependency installation")
                                    continue
            
                        # Still failing - report errors
                        individual_results = compile_result.get('by_language', {}).get(language, {}).get('results', [])
            
                        if individual_results:
                            # Report individual file errors
                            for file_result in individual_results:
                                if not file_result.get('success', False):
                                    file_path = file_result.get('file_path', 'unknown')
                                    file_stderr = file_result.get('stderr', stderr)
                        
                                    issues.append(ValidationIssue(
                                        level=ValidationLevel.SYNTAX,
                                        severity=IssueSeverity.ERROR,
                                        file_path=file_path,
                                        message=f"Compilation/syntax check failed:\n{file_stderr[:500]}",
                                        code=get_error_code_for_language(language, "compile"),
                                        language=language,
                                    ))
                        
                                    if result:
                                        result.auto_format_stats["stats"]["with_errors"] += 1
                                        result.auto_format_stats["stats"]["failed"] += 1
                                        result.auto_format_stats["failed_files"].append({
                                            "file": file_path,
                                            "errors": [f"Grouped compilation failed"]
                                        })
                        else:
                            # No individual results - report batch error for all files
                            for code, file_path in language_files:
                                issues.append(ValidationIssue(
                                    level=ValidationLevel.SYNTAX,
                                    severity=IssueSeverity.ERROR,
                                    file_path=file_path,
                                    message=f"Batch compilation failed for {language} files:\n{stderr[:500]}",
                                    code=get_error_code_for_language(language, "compile"),
                                    language=language,
                                ))
                    
                                if result:
                                    result.auto_format_stats["stats"]["with_errors"] += 1
                                    result.auto_format_stats["stats"]["failed"] += 1
                                    result.auto_format_stats["failed_files"].append({
                                        "file": file_path,
                                        "errors": [f"Batch compilation failed"]
                                    })
    
                except Exception as e:
                    logger.error(f"[SYNTAX] Grouped compilation error for {language}: {e}")
                    for code, file_path in language_files:
                        issues.append(ValidationIssue(
                            level=ValidationLevel.SYNTAX,
                            severity=IssueSeverity.ERROR,
                            file_path=file_path,
                            message=f"Grouped compilation error for {language}: {e}",
                            code=get_error_code_for_language(language, "compile"),
                            language=language,
                        ))
            
                        if result:
                            result.auto_format_stats["stats"]["with_errors"] += 1
                            result.auto_format_stats["stats"]["failed"] += 1
                            result.auto_format_stats["failed_files"].append({
                                "file": file_path,
                                "errors": [str(e)]
                            })

            return issues

    def _silent_dependency_install(self, files: List[str]) -> None:
            """
            Perform non-blocking background installation of dependencies for given files.

            This method must NEVER raise exceptions and NEVER block the pipeline.
            All errors are caught and logged at DEBUG level.

            Args:
                files: List of file paths to analyze for dependencies.
            """
            try:
                from app.tools.dependency_manager import DependencyManager, BulkInstallResult

                # Group files by language
                lang_groups: Dict[str, List[str]] = {}
                for f in files:
                    ext = os.path.splitext(f)[1].lower()
                    if ext == '.py':
                        lang = 'python'
                    elif ext in ('.js', '.jsx', '.mjs'):
                        lang = 'javascript'
                    elif ext in ('.ts', '.tsx'):
                        lang = 'typescript'
                    elif ext == '.go':
                        lang = 'go'
                    elif ext == '.java':
                        lang = 'java'
                    else:
                        continue
                    lang_groups.setdefault(lang, []).append(f)

                dependency_manager = DependencyManager(project_root=self.vfs.project_root, vfs=self.vfs)

                for lang, lang_files in lang_groups.items():
                    # First try config-based install
                    try:
                        config_results = dependency_manager.install_all_dependencies_from_config(vfs=self.vfs)
                        if config_results.get(lang) is not None and config_results[lang].successful > 0:
                            logger.debug(f"Silent dependency install: {lang} installed via config")
                            continue
                    except Exception:
                        pass

                    # Fallback: language-specific scan
                    try:
                        if lang == 'python':
                            dependency_manager.scan_and_install_all_dependencies()
                        elif lang in ('javascript', 'typescript'):
                            # Try to install from package.json if exists
                            pkg_json = dependency_manager._materialize_config_file("package.json") or \
                                       (self.vfs.project_root / "package.json").exists()
                            if pkg_json:
                                dependency_manager.install_dependencies_from_package_json()
                        elif lang == 'go':
                            go_mod = dependency_manager._materialize_config_file("go.mod") or \
                                     (self.vfs.project_root / "go.mod").exists()
                            if go_mod:
                                dependency_manager.install_dependencies_from_go_mod()
                        elif lang == 'java':
                            pom = dependency_manager._materialize_config_file("pom.xml") or \
                                  (self.vfs.project_root / "pom.xml").exists()
                            if pom:
                                dependency_manager.install_dependencies_from_pom_xml()
                    except Exception:
                        pass
            except Exception:
                pass
    
    # ========================================================================
    # LEVEL 2: IMPORTS
    # ========================================================================
    
    async def _check_imports(self, files: List[str]) -> List[ValidationIssue]:
        """Проверяет, что все импорты разрешимы."""
        issues = []
        
        for file_path in files:
            if not file_path.endswith('.py'):
                continue
            
            content = self.vfs.read_file(file_path)
            if content is None:
                continue
            
            try:
                tree = ast.parse(content)
            except SyntaxError:
                continue
            
            imports = self._extract_imports(tree)
            
            for imp in imports:
                is_valid, error = self._validate_import(imp, file_path)
                if not is_valid:
                    issues.append(ValidationIssue(
                        level=ValidationLevel.IMPORTS,
                        severity=IssueSeverity.ERROR,
                        file_path=file_path,
                        message=error,
                        line=imp.get('line'),
                        suggestion=self._suggest_import_fix(imp),
                    ))
        
        return issues
    
    def _extract_imports(self, tree: ast.AST) -> List[Dict[str, Any]]:
        """Извлекает все импорты из AST."""
        imports = []
        
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imports.append({
                        'type': 'import',
                        'module': alias.name,
                        'name': None,
                        'line': node.lineno,
                    })
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ''
                for alias in node.names:
                    imports.append({
                        'type': 'from',
                        'module': module,
                        'name': alias.name,
                        'level': node.level,
                        'line': node.lineno,
                    })
        
        return imports
    
    def _count_parent_calls(self, node: ast.AST) -> int:
        """Counts the number of .parent attribute accesses in an AST node chain."""
        count = 0
        while isinstance(node, ast.Attribute):
            if node.attr == 'parent':
                count += 1
            node = node.value
        return count
    
    def _extract_sys_path_additions(self, content: str, source_file: str) -> List[str]:
        """Extracts paths added via sys.path.insert() or sys.path.append() patterns. Returns list of relative paths that would be added to sys.path."""
        paths = []
        
        try:
            tree = ast.parse(content)
        except SyntaxError:
            return paths
        
        try:
            for node in ast.walk(tree):
                # Look for ast.Expr nodes containing ast.Call
                if not isinstance(node, ast.Expr):
                    continue
                
                if not isinstance(node.value, ast.Call):
                    continue
                
                call = node.value
                
                # Check if this is a call to sys.path.insert() or sys.path.append()
                if not isinstance(call.func, ast.Attribute):
                    continue
                
                attr = call.func
                if attr.attr not in ('insert', 'append'):
                    continue
                
                # Check if the value is sys.path
                if not isinstance(attr.value, ast.Attribute):
                    continue
                
                if attr.value.attr != 'path':
                    continue
                
                if not isinstance(attr.value.value, ast.Name):
                    continue
                
                if attr.value.value.id != 'sys':
                    continue
                
                # Now we have a sys.path.insert() or sys.path.append() call
                # Extract the path argument
                
                # For insert: sys.path.insert(0, path_arg)
                # For append: sys.path.append(path_arg)
                
                if attr.attr == 'insert' and len(call.args) >= 2:
                    path_arg = call.args[1]
                elif attr.attr == 'append' and len(call.args) >= 1:
                    path_arg = call.args[0]
                else:
                    continue
                
                # Try to extract the path from the argument
                extracted_path = self._extract_path_from_call(path_arg, source_file)
                if extracted_path:
                    paths.append(extracted_path)
        
        except Exception as e:
            logger.warning(f"Error extracting sys.path additions from {source_file}: {e}")
            return []
        
        return paths
    
    
    def _extract_path_from_call(self, node: ast.AST, source_file: str) -> Optional[str]:
        """Extracts a path from an AST node representing a path expression."""
        # Handle str(Path(__file__).parent) or str(Path(__file__).parent.parent)
        if isinstance(node, ast.Call):
            # Check if it's str(...)
            if isinstance(node.func, ast.Name) and node.func.id == 'str':
                if len(node.args) >= 1:
                    return self._extract_path_from_call(node.args[0], source_file)
        
        # Handle Path(__file__).parent or Path(__file__).parent.parent
        if isinstance(node, ast.Attribute):
            if node.attr == 'parent':
                # Count how many .parent calls we have
                parent_count = self._count_parent_calls(node)
                
                # Get the base (should be Path(__file__))
                base = node
                for _ in range(parent_count):
                    if isinstance(base, ast.Attribute):
                        base = base.value
                
                # Check if base is Path(__file__)
                if isinstance(base, ast.Call):
                    if isinstance(base.func, ast.Name) and base.func.id == 'Path':
                        if len(base.args) >= 1:
                            arg = base.args[0]
                            if isinstance(arg, ast.Name) and arg.id == '__file__':
                                # We have Path(__file__).parent[.parent...]
                                source_path = Path(source_file)
                                
                                # Go up parent_count levels
                                result_path = source_path.parent
                                for _ in range(parent_count - 1):
                                    result_path = result_path.parent
                                
                                # Convert to relative path from project root
                                try:
                                    rel_path = result_path.relative_to(self.vfs.project_root)
                                    # Return as string with forward slashes
                                    return str(rel_path).replace('\\', '/')
                                except ValueError:
                                    # Path is outside project root
                                    return None
        
        return None
    
    def _validate_import(
        self,
        imp: Dict[str, Any],
        source_file: str,
    ) -> Tuple[bool, Optional[str]]:
        """Проверяет валидность одного импорта."""
        module = imp['module']
        name = imp.get('name')
        level = imp.get('level', 0)
        
        if level > 0:
            return self._validate_relative_import(imp, source_file)
        
        if not module:
            return True, None
        
        parts = module.split('.')
        top_level = parts[0]
        
        # =========================================================================
        # Skip platform-specific modules
        # =========================================================================
        if top_level in self.PLATFORM_SPECIFIC_MODULES:
            logger.debug(f"Skipping platform-specific import: {module}")
            return True, None
        
        # Also check for nested platform modules (e.g., ctypes.wintypes)
        if module in self.PLATFORM_SPECIFIC_MODULES:
            logger.debug(f"Skipping platform-specific import: {module}")
            return True, None
        
        # =========================================================================
        # Special handling for imports that are runtime-only or conditional
        # These often fail validation but work at runtime
        # =========================================================================
        runtime_only_patterns = [
            # Dynamic imports
            r'__import__',
            r'importlib\.import_module',
            
            # Conditional imports (common in CLI tools)
            r'click\.',
            r'argparse\.',
            r'typer\.',
            
            # Type checking imports
            r'typing\.TYPE_CHECKING',
            r'if TYPE_CHECKING:',
            
            # Lazy imports
            r'from.*import.*as.*_lazy',
        ]
        
        # Check if this import appears in a conditional context
        # (we can't determine this statically, so we're permissive)
        source_content = self.vfs.read_file(source_file)
        if source_content:
            # Look for patterns indicating runtime/conditional imports
            import_line = imp.get('line')
            if import_line:
                # Get context around the import line
                lines = source_content.split('\n')
                start_line = max(0, import_line - 3)
                end_line = min(len(lines), import_line + 2)
                context = '\n'.join(lines[start_line:end_line])
                
                # Check for conditional patterns
                conditional_patterns = [
                    r'if.*:',
                    r'try:',
                    r'except.*:',
                    r'def.*:.*#.*lazy',
                    r'@.*lazy',
                ]
                
                if any(re.search(pattern, context, re.IGNORECASE) for pattern in conditional_patterns):
                    logger.debug(f"Skipping validation for conditional import: {module} in {source_file}")
                    return True, None
        
        # 1. stdlib
        if self.config.check_stdlib and self._is_stdlib_module(top_level):
            return True, None
        
        # 2. project modules
        if self.config.check_project_modules and self._is_project_module(module):
            if name and name != '*':
                exists = self._check_name_in_module(module, name)
                if not exists:
                    return False, f"Cannot import '{name}' from '{module}'"
            return True, None
        
        # 3. pip packages
        if self.config.check_pip_packages and self._is_pip_package(top_level):
            return True, None
        
        # 4. NEW: Check sys.path additions
        if source_content:
            added_paths = self._extract_sys_path_additions(source_content, source_file)
            for added_path in added_paths:
                # Build full module path by prepending added path
                full_module = f"{added_path}.{module}".replace('/', '.')
                
                # Check if this combined path exists as a project module
                if self._is_project_module(full_module):
                    logger.debug(f"Import '{module}' resolved via sys.path addition '{added_path}'")
                    return True, None
        
        # 5. Check requirements.txt of the TARGET PROJECT for declared dependencies.
        #    This prevents false "Module not found" errors when:
        #    - The project has its own venv that wasn't found by get_project_python()
        #      (e.g., venv is named differently from standard names), OR
        #    - The package was just added to requirements.txt as a staged change
        #      but not yet installed.
        #    Logic: if the top-level import name OR any common alias matches a
        #    package declared in requirements.txt (or staged requirements.txt),
        #    treat the import as valid.
        if self._is_declared_in_requirements(top_level):
            logger.debug(
                f"Import '{module}' found in project requirements.txt — treating as valid"
            )
            return True, None
        
        return False, f"Module '{module}' not found"
    
    
    
    def _validate_relative_import(
        self,
        imp: Dict[str, Any],
        source_file: str,
    ) -> Tuple[bool, Optional[str]]:
        """Проверяет relative import с учётом VFS staged files."""
        level = imp.get('level', 0)
        module = imp.get('module', '')
        
        source_path = Path(source_file)
        parent = source_path.parent
        
        # Go up 'level' directories (level=1 means current package)
        for _ in range(level - 1):
            parent = parent.parent
        
        if module:
            module_path = parent / module.replace('.', '/')
        else:
            module_path = parent
        
        # Build possible file paths
        py_file = str(module_path).replace('\\', '/') + '.py'
        package_init = str(module_path / '__init__.py').replace('\\', '/')
        
        # Check 1: VFS file_exists (includes both real FS and staged)
        if self.vfs.file_exists(py_file) or self.vfs.file_exists(package_init):
            return True, None
        
        # Check 2: Explicitly check staged files (belt and suspenders)
        staged_files = set(self.vfs.get_staged_files())
        if py_file in staged_files or package_init in staged_files:
            return True, None
        
        # Check 3: Build full module name and check against scanned modules
        source_module = self._path_to_module(source_file)
        if source_module:
            source_parts = source_module.split('.')
            # Remove 'level' parts from end
            base_parts = source_parts[:-level] if level <= len(source_parts) else []
            
            if module:
                full_module = '.'.join(base_parts + module.split('.'))
            else:
                full_module = '.'.join(base_parts) if base_parts else ''
            
            if full_module and self._is_project_module(full_module):
                return True, None
        
        return False, f"Relative import: module '{module}' not found (from {source_file})"


    def _path_to_module(self, file_path: str) -> Optional[str]:
        """Конвертирует путь файла в имя модуля."""
        if not file_path.endswith('.py'):
            return None
        
        # Normalize path
        normalized = file_path.replace('\\', '/').replace('/', '.')
        
        if normalized.endswith('.__init__.py'):
            return normalized[:-12]  # Remove .__init__.py
        else:
            return normalized[:-3]  # Remove .py



    def _get_staged_modules_set(self) -> Set[str]:
        """Возвращает множество модулей из staged файлов VFS."""
        modules = set()
        
        for file_path in self.vfs.get_staged_files():
            if not file_path.endswith('.py'):
                continue
            
            change = self.vfs.get_change(file_path)
            if change and change.is_deletion:
                continue
            
            module = self._path_to_module_from_path(file_path)
            if module:
                modules.add(module)
                # Добавляем родительские пакеты
                parts = module.split('.')
                for i in range(1, len(parts)):
                    modules.add('.'.join(parts[:i]))
        
        return modules

    def _path_to_module_from_path(self, file_path: str) -> Optional[str]:
        """Конвертирует путь файла в имя модуля (без проверки существования)."""
        if not file_path.endswith('.py'):
            return None
        
        # Нормализуем путь
        normalized = file_path.replace('\\', '/').replace('/', '.')
        
        if normalized.endswith('.__init__.py'):
            module = normalized[:-12]  # Убираем .__init__.py
        else:
            module = normalized[:-3]  # Убираем .py
        
        return module if module else None    
    
    
    def _normalize_path(self, path: str) -> str:
        """Нормализует путь относительно project_root."""
        p = Path(path)
        try:
            return str(p.relative_to(self.vfs.project_root))
        except ValueError:
            return str(p).replace('\\', '/')
    
    def _is_stdlib_module(self, module: str) -> bool:
        return module in ChangeValidator._STDLIB_MODULES
    
    def _is_pip_package(self, package: str) -> bool:
        """
        Проверяет, соответствует ли имя модуля установленному pip-пакету.
        
        Uses dynamic mapping from importlib.metadata for accurate resolution.
        Например: 'docx' → 'python-docx', 'cv2' → 'opencv-python',
                  'googleapiclient' → 'google-api-python-client'
        """
        if self._pip_packages_cache is None:
            self._pip_packages_cache = self._get_pip_packages()
        
        # Нормализуем имя модуля
        normalized = package.lower().replace('-', '_')
        
        # 1. Прямая проверка: модуль совпадает с именем пакета
        if normalized in self._pip_packages_cache:
            return True
        
        if package.lower() in self._pip_packages_cache:
            return True
        
        # 2. Проверка через ДИНАМИЧЕСКИЙ маппинг import → pip
        # Использует importlib.metadata.packages_distributions() для точного маппинга
        dynamic_mapping = get_import_to_package_mapping()
        pip_name = dynamic_mapping.get(package)
        if pip_name:
            pip_normalized = pip_name.lower().replace('-', '_')
            if pip_normalized in self._pip_packages_cache:
                return True
            if pip_name.lower() in self._pip_packages_cache:
                return True
        
        # 3. Проверка вариаций имени
        # Некоторые пакеты: python-xxx, py-xxx, xxx-python
        variations = [
            f"python_{normalized}",
            f"python-{package.lower()}",
            f"py{normalized}",
            f"py_{normalized}",
        ]
        
        for var in variations:
            var_normalized = var.replace('-', '_')
            if var_normalized in self._pip_packages_cache:
                return True
        
        return False
    
    
    
    def _is_project_module(self, module: str) -> bool:
        if self._project_modules_cache is None:
            self._project_modules_cache = self._scan_project_modules()
        
        parts = module.split('.')
        for i in range(len(parts), 0, -1):
            check_module = '.'.join(parts[:i])
            if check_module in self._project_modules_cache:
                return True
        
        return False
    
    def _check_name_in_module(self, module: str, name: str) -> bool:
        """Проверяет, экспортирует ли модуль указанное имя."""
        module_path = module.replace('.', '/')
        candidates = [f"{module_path}.py", f"{module_path}/__init__.py"]
        
        for candidate in candidates:
            # NEW: Используем VFS read_file вместо прямого чтения
            # Это позволяет видеть содержимое staged файлов
            content = self.vfs.read_file(candidate)
            if content is None:
                continue
            
            try:
                tree = ast.parse(content)
                
                for node in ast.walk(tree):
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        if node.name == name:
                            return True
                    if isinstance(node, ast.ClassDef) and node.name == name:
                        return True
                    if isinstance(node, ast.Assign):
                        for target in node.targets:
                            if isinstance(target, ast.Name) and target.id == name:
                                return True
                
            except SyntaxError:
                pass
        
        return True  # Оптимистично

    
    def _suggest_import_fix(self, imp: Dict[str, Any]) -> Optional[str]:
        """
        Предлагает исправление для неразрешённого импорта.
        
        Проверяет:
        1. Известные маппинги import → pip
        2. Похожие модули в проекте
        """
        module = imp['module']
        root_module = module.split('.')[0] if module else ''
        
        suggestions = []
        
        # 1. Проверяем известные маппинги
        if root_module in IMPORT_TO_PACKAGE:
            pip_name = IMPORT_TO_PACKAGE[root_module]
            suggestions.append(f"pip install {pip_name}")
        
        # 2. Проверяем вариации имени пакета
        if not suggestions:
            variations = [
                f"python-{root_module}",
                f"py{root_module}",
                f"{root_module}-python",
            ]
            suggestions.extend([f"pip install {v}" for v in variations[:2]])
        
        # 3. Проверяем похожие модули в проекте
        if self._project_modules_cache:
            similar = [m for m in self._project_modules_cache 
                    if root_module.lower() in m.lower()][:3]
            if similar:
                suggestions.append(f"Did you mean: {', '.join(similar)}")
        
        if suggestions:
            return "; ".join(suggestions[:3])
        
        return None    
    
    
    def _get_stdlib_modules(self) -> Set[str]:
        """Возвращает множество модулей stdlib."""
        stdlib = set()
        
        if hasattr(sys, 'stdlib_module_names'):
            stdlib.update(sys.stdlib_module_names)
        
        # Известные встроенные
        stdlib.update({
            'abc', 'argparse', 'ast', 'asyncio', 'base64', 'collections',
            'concurrent', 'configparser', 'contextlib', 'copy', 'csv',
            'dataclasses', 'datetime', 'decimal', 'difflib', 'email',
            'enum', 'functools', 'glob', 'hashlib', 'heapq', 'html',
            'http', 'importlib', 'inspect', 'io', 'itertools', 'json',
            'logging', 'math', 'multiprocessing', 'os', 'pathlib',
            'pickle', 'platform', 'pprint', 'queue', 'random', 're',
            'shutil', 'signal', 'socket', 'sqlite3', 'ssl', 'string',
            'struct', 'subprocess', 'sys', 'tempfile', 'textwrap',
            'threading', 'time', 'traceback', 'types', 'typing',
            'unittest', 'urllib', 'uuid', 'warnings', 'weakref', 'xml',
            'zipfile', 'zlib', '__future__', 'typing_extensions', 'builtins',
        })
        
        return stdlib
    
    def _get_pip_packages(self) -> Set[str]:
        """
        Возвращает множество установленных pip-пакетов.
        
        CRITICAL: Использует Python интерпретатор ПРОЕКТА, а не агента.
        Это гарантирует, что валидация проверяет пакеты, доступные
        в окружении проекта пользователя.
        """
        packages = set()
        
        # Используем Python проекта, а не sys.executable
        python_path = self.vfs.get_project_python()
        
        try:
            result = subprocess.run(
                [python_path, '-m', 'pip', 'list', '--format=json'],
                capture_output=True,
                text=True,
                encoding='utf-8',
                errors='replace',
                timeout=30,
            )
            
            if result.returncode == 0:
                pip_list = json.loads(result.stdout)
                for pkg in pip_list:
                    name = pkg.get('name', '')
                    if not name:
                        continue
                        
                    # Добавляем оригинальное имя
                    packages.add(name.lower())
                    
                    # Добавляем нормализованное имя (- → _)
                    normalized = name.lower().replace('-', '_')
                    packages.add(normalized)
                        
        except Exception as e:
            logger.warning(f"Failed to get pip packages from project venv: {e}")
        
        # Добавляем import-имена через обратный маппинг
        # Использует динамический маппинг для точного разрешения
        dynamic_mapping = get_import_to_package_mapping()
        pip_to_import: Dict[str, str] = {}
        for import_name, pip_name in dynamic_mapping.items():
            pip_normalized = pip_name.lower().replace('-', '_')
            pip_to_import[pip_normalized] = import_name.lower()
            pip_to_import[pip_name.lower()] = import_name.lower()
        
        packages_to_add = set()
        for pip_name in packages:
            if pip_name in pip_to_import:
                import_name = pip_to_import[pip_name]
                packages_to_add.add(import_name)
                packages_to_add.add(import_name.replace('-', '_'))
        
        packages.update(packages_to_add)
        
        return packages
    
    def _is_declared_in_requirements(self, import_name: str) -> bool:
        """
        Check whether import_name is declared in the target project's
        requirements.txt (or staged version). Uses a simple heuristic:
        normalises the requirement line and checks if the import name is a
        substring. Handles common cases: fpdf2→fpdf, python-docx→docx,
        Pillow→PIL, etc.
        """
        import os
        from typing import Set, Optional

        if self._requirements_cache is not None:
            # already populated
            pass
        else:
            self._requirements_cache: Optional[Set[str]] = set()

            try:
                # 1. Try VFS (staged) first
                content = self.vfs.read_file("requirements.txt")
                if content is None:
                    # 2. Fall back to disk
                    req_path = os.path.join(self.vfs.project_root, "requirements.txt")
                    if os.path.exists(req_path):
                        with open(req_path, "r", encoding="utf-8") as f:
                            content = f.read()
                    else:
                        self._requirements_cache = set()
                        return False

                # Parse requirements
                for line in content.splitlines():
                    line = line.strip()
                    if not line or line.startswith("#") or line.startswith("-"):
                        continue
                    # Extract package name before any version specifier
                    pkg = line.split(";", 1)[0].split("[", 1)[0]
                    for sep in (">=", "<=", "==", "!=", "~=", ">", "<"):
                        if sep in pkg:
                            pkg = pkg.split(sep, 1)[0]
                            break
                    pkg = pkg.strip().lower().replace("-", "_")
                    if pkg:
                        self._requirements_cache.add(pkg)

            except (OSError, IOError, Exception):
                self._requirements_cache = set()
                return False

        # Normalise import name
        norm_import = import_name.lower().replace("-", "_")

        if norm_import in self._requirements_cache:
            return True

        # Common alias mapping (pip name → import name)
        KNOWN_ALIASES = {
            "fpdf": "fpdf2",
            "fpdf2": "fpdf2",
            "docx": "python_docx",
            "pil": "pillow",
            "cv2": "opencv_python",
            "sklearn": "scikit_learn",
            "bs4": "beautifulsoup4",
            "yaml": "pyyaml",
            "usb": "pyusb",
            "gi": "pygobject",
        }
        if norm_import in KNOWN_ALIASES and KNOWN_ALIASES[norm_import] in self._requirements_cache:
            return True

        return False
    
    
    def _scan_project_modules(self) -> Set[str]:
        """Сканирует проект и возвращает все модули (включая staged в VFS)."""
        modules = set()
        
        # 1. Реальная файловая система
        for py_file in self.vfs.project_root.rglob('*.py'):
            try:
                rel_path = py_file.relative_to(self.vfs.project_root)
                
                # Пропускаем .venv, __pycache__ и т.д.
                parts = rel_path.parts
                if any(p.startswith('.') or p == '__pycache__' or p == 'venv' 
                    for p in parts):
                    continue
                
                # Конвертируем путь в модуль
                if rel_path.name == '__init__.py':
                    module = '.'.join(parts[:-1])
                else:
                    module = '.'.join(parts)[:-3]  # Убираем .py
                
                if module:
                    modules.add(module)
                    # Добавляем все родительские пакеты
                    module_parts = module.split('.')
                    for i in range(1, len(module_parts)):
                        modules.add('.'.join(module_parts[:i]))
                        
            except ValueError:
                continue
        
        # 2. NEW: Staged files из VFS (файлы, созданные в текущей сессии)
        for file_path in self.vfs.get_staged_files():
            if not file_path.endswith('.py'):
                continue
            
            # Пропускаем удалённые файлы
            change = self.vfs.get_change(file_path)
            if change and change.is_deletion:
                continue
            
            # Пропускаем системные директории
            parts = Path(file_path).parts
            if any(p.startswith('.') or p == '__pycache__' or p == 'venv' 
                for p in parts):
                continue
            
            # Конвертируем путь в модуль
            if file_path.endswith('__init__.py'):
                module = '.'.join(parts[:-1])
            else:
                # Убираем .py и заменяем / на .
                module = file_path[:-3].replace('/', '.').replace('\\', '.')
            
            if module:
                modules.add(module)
                # Добавляем все родительские пакеты
                module_parts = module.split('.')
                for i in range(1, len(module_parts)):
                    modules.add('.'.join(module_parts[:i]))
                
                logger.debug(f"Added VFS staged module: {module}")
        
        return modules
    
    # ========================================================================
    # LEVEL 3: TYPES (mypy)
    # ========================================================================
    
    async def _check_types(self, files: List[str]) -> List[ValidationIssue]:
        """Проверяет типы через mypy."""
        issues = []
        
        py_files = [f for f in files if f.endswith('.py')]
        if not py_files:
            return issues
        
        # Проверяем доступность mypy
        try:
            subprocess.run(['mypy', '--version'], capture_output=True, timeout=5)
        except (FileNotFoundError, subprocess.TimeoutExpired):
            logger.warning("mypy not available, skipping type check")
            return issues
        
        # Материализуем VFS во временную директорию
        temp_dir = None
        try:
            temp_dir = self._materialize_vfs()
            
            # Запускаем mypy
            cmd = ['mypy', '--no-error-summary']
            
            if self.config.mypy_ignore_missing_imports:
                cmd.append('--ignore-missing-imports')
            
            if self.config.mypy_strict:
                cmd.append('--strict')
            
            # Добавляем файлы
            for f in py_files:
                cmd.append(str(Path(temp_dir) / f))
            
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding='utf-8',  # ✅ Добавить это
                errors='replace',   # ✅ Опционально: заменять невалидные символы вместо падения
                timeout=120,
                cwd=temp_dir,
            )
            
            # Парсим вывод mypy
            for line in result.stdout.splitlines():
                issue = self._parse_mypy_line(line, py_files)
                if issue:
                    issues.append(issue)
            
        except subprocess.TimeoutExpired:
            logger.warning("mypy timed out")
        except Exception as e:
            logger.error(f"mypy check failed: {e}")
        finally:
            if temp_dir:
                shutil.rmtree(temp_dir, ignore_errors=True)
        
        return issues
    
    def _parse_mypy_line(self, line: str, files: List[str]) -> Optional[ValidationIssue]:
        """Парсит строку вывода mypy."""
        # Формат: file.py:10: error: Message [error-code]
        match = re.match(r'^(.+?):(\d+):\s*(error|warning|note):\s*(.+)$', line)
        if not match:
            return None
        
        file_path, line_num, severity_str, message = match.groups()
        
        # Извлекаем относительный путь
        file_path = Path(file_path).name
        for f in files:
            if f.endswith(file_path) or Path(f).name == file_path:
                file_path = f
                break
        
        # Определяем severity
        severity = IssueSeverity.ERROR
        if severity_str == 'warning':
            severity = IssueSeverity.WARNING
        elif severity_str == 'note':
            severity = IssueSeverity.INFO
        
        # Извлекаем код ошибки [error-code]
        code = None
        bracket_match = re.search(r'\[([^\]\n]+)\]$', message)
        if bracket_match:
            code = bracket_match.group(1)
        
        return ValidationIssue(
            level=ValidationLevel.TYPES,
            severity=severity,
            file_path=file_path,
            message=message,
            line=int(line_num),
            code=code,
        )
    
    
    def _materialize_vfs(self) -> str:
        """
        Материализует VFS во временную директорию.
        
        CRITICAL: Staged файлы из VFS ВСЕГДА перезаписывают файлы из project_root.
        Это гарантирует, что тестируется актуальная версия кода.
        """
        temp_dir = tempfile.mkdtemp(prefix='validator_')
        
        # Получаем список staged файлов ЗАРАНЕЕ
        staged_files = set(self.vfs.get_staged_files())
        
        logger.debug(f"Materializing VFS to {temp_dir}")
        logger.debug(f"Staged files ({len(staged_files)}): {list(staged_files)[:10]}{'...' if len(staged_files) > 10 else ''}")
        
        # 1. Копируем project_root, ИСКЛЮЧАЯ staged файлы
        # (они будут записаны из VFS с актуальным содержимым)
        for item in self.vfs.project_root.iterdir():
            if item.name.startswith('.') or item.name in ('__pycache__', 'venv', '.venv'):
                continue
            
            dest = Path(temp_dir) / item.name
            
            if item.is_dir():
                # Для директорий используем custom copytree с фильтрацией staged файлов
                def ignore_staged(directory, files):
                    ignored = set()
                    for f in files:
                        # Строим относительный путь
                        full_path = Path(directory) / f
                        try:
                            rel_path = str(full_path.relative_to(self.vfs.project_root)).replace('\\', '/')
                        except ValueError:
                            continue
                        
                        # Игнорируем staged файлы и системные директории
                        if rel_path in staged_files:
                            ignored.add(f)
                            logger.debug(f"Skipping staged file from copy: {rel_path}")
                        elif f in ('__pycache__', '.git', '.venv', 'venv') or f.endswith('.pyc'):
                            ignored.add(f)
                    
                    return ignored
                
                shutil.copytree(item, dest, ignore=ignore_staged)
            else:
                # Для файлов в корне проверяем, не staged ли они
                rel_path = item.name
                if rel_path not in staged_files:
                    shutil.copy2(item, dest)
                else:
                    logger.debug(f"Skipping staged root file from copy: {rel_path}")
        
        # 2. Записываем ВСЕ staged файлы из VFS
        # Это гарантирует, что тестируется актуальная версия
        files_written = 0
        for file_path in staged_files:
            # Читаем содержимое из VFS (это вернёт staged версию)
            content = self.vfs.read_file(file_path)
            
            if content is None:
                # Проверяем, может это удаление
                change = self.vfs.get_change(file_path)
                if change and change.is_deletion:
                    logger.debug(f"Skipping deleted file: {file_path}")
                    continue
                else:
                    logger.warning(f"Staged file has no content: {file_path}")
                    continue
            
            # === ОТЛАДКА 3: Проверка материализации ===
            print(f"🔍 [TRACE-MATERIALIZE] Подготовка файла для RuntimeTester: {file_path}")
            print(f"   Размер записываемого кода: {len(content)} символов")
            if "TESTER_TOOLS" in content and "TESTER_UNIQUE_TOOLS" not in content:
                print(f"❌ [TRACE-MATERIALIZE] ВНИМАНИЕ! Во временную папку записан СТАРЫЙ код (найден TESTER_TOOLS)!")
            elif "TESTER_UNIQUE_TOOLS" in content:
                print(f"✅ [TRACE-MATERIALIZE] Временная папка содержит НОВЫЙ код (найден TESTER_UNIQUE_TOOLS).")
            
            dest_path = Path(temp_dir) / file_path
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            dest_path.write_text(content, encoding='utf-8')
            files_written += 1
            logger.debug(f"Wrote staged file: {file_path} ({len(content)} chars)")
        
        # Log Click-related staged files for debugging
        click_files = []
        for file_path in staged_files:
            if file_path.endswith('.py'):
                try:
                    content = self.vfs.read_file(file_path)
                    if content and ('@click.' in content or 'click.command' in content or 'click.group' in content):
                        click_files.append(file_path)
                except Exception:
                    pass
        
        if click_files:
            logger.debug(f"Materialized VFS contains {len(click_files)} Click-decorated files: {click_files}")
        
        # [REMOVED] Automatic __init__.py creation logic.
        # We now respect the project's original structure (namespace packages support).
        # Imports are handled by proper PYTHONPATH configuration in RuntimeTester.
        
        # Create setup.cfg to declare namespace packages if needed
        setup_cfg_path = Path(temp_dir) / 'setup.cfg'
        if not setup_cfg_path.exists():
            setup_cfg_content = """[metadata]
name = ai-assistant-temp-project
version = 0.0.1

[options]
packages = find:
zip_safe = False

[options.packages.find]
exclude = 
    tests*
    test*
    *test
    *tests
    """
            setup_cfg_path.write_text(setup_cfg_content, encoding='utf-8')
            logger.debug(f"Created setup.cfg at {temp_dir}")
        
        logger.info(f"Materialized VFS: {files_written} files, {temp_dir}")
        
        return temp_dir

    
    # ========================================================================
    # LEVEL 4: INTEGRATION
    # ========================================================================
    
    async def _check_integration(self, files: List[str]) -> List[ValidationIssue]:
        """Проверяет интеграционную совместимость."""
        issues = []
        
        affected = self.vfs.get_affected_files()
        
        for changed_file in affected.changed_files:
            if not changed_file.endswith('.py'):
                continue
            
            # Анализируем что изменилось
            changes = self._analyze_changes(changed_file)
            
            if not changes:
                continue
            
            # Проверяем зависимые файлы
            for dep_file in affected.dependent_files:
                dep_issues = self._check_dependent_compatibility(
                    changed_file, dep_file, changes
                )
                issues.extend(dep_issues)
        
        return issues
    
    def _analyze_changes(self, file_path: str) -> Dict[str, Any]:
        """Анализирует изменения в файле."""
        changes = {
            'removed_functions': [],
            'removed_classes': [],
            'changed_signatures': [],
            'added_functions': [],
            'added_classes': [],
        }
        
        old_content = self.vfs.read_file_original(file_path)
        new_content = self.vfs.read_file(file_path)
        
        if old_content is None or new_content is None:
            return changes
        
        try:
            old_tree = ast.parse(old_content)
            new_tree = ast.parse(new_content)
        except SyntaxError:
            return changes
        
        # Извлекаем определения
        old_defs = self._extract_definitions(old_tree)
        new_defs = self._extract_definitions(new_tree)
        
        # Находим удалённые
        for name, info in old_defs.items():
            if name not in new_defs:
                if info['type'] == 'function':
                    changes['removed_functions'].append(name)
                elif info['type'] == 'class':
                    changes['removed_classes'].append(name)
            else:
                # Проверяем изменение сигнатуры
                if info['type'] == 'function':
                    old_sig = info.get('signature', '')
                    new_sig = new_defs[name].get('signature', '')
                    if old_sig != new_sig:
                        changes['changed_signatures'].append({
                            'name': name,
                            'old': old_sig,
                            'new': new_sig,
                        })
        
        # Находим добавленные
        for name, info in new_defs.items():
            if name not in old_defs:
                if info['type'] == 'function':
                    changes['added_functions'].append(name)
                elif info['type'] == 'class':
                    changes['added_classes'].append(name)
        
        return changes
    
    def _extract_definitions(self, tree: ast.AST) -> Dict[str, Dict]:
        """Извлекает определения функций и классов."""
        defs = {}
        
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                sig = self._get_signature(node)
                defs[node.name] = {
                    'type': 'function',
                    'signature': sig,
                    'line': node.lineno,
                }
            elif isinstance(node, ast.ClassDef):
                defs[node.name] = {
                    'type': 'class',
                    'line': node.lineno,
                    'methods': [n.name for n in node.body 
                               if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))],
                }
        
        return defs
    
    def _get_signature(self, node: ast.FunctionDef) -> str:
        """Извлекает сигнатуру функции."""
        args = []
        
        for arg in node.args.args:
            args.append(arg.arg)
        
        for arg in node.args.kwonlyargs:
            args.append(f"{arg.arg}=")
        
        if node.args.vararg:
            args.append(f"*{node.args.vararg.arg}")
        
        if node.args.kwarg:
            args.append(f"**{node.args.kwarg.arg}")
        
        return f"({', '.join(args)})"
    
    def _check_dependent_compatibility(
        self,
        changed_file: str,
        dependent_file: str,
        changes: Dict[str, Any],
    ) -> List[ValidationIssue]:
        """Проверяет совместимость зависимого файла."""
        issues = []
        
        content = self.vfs.read_file(dependent_file)
        if content is None:
            return issues
        
        try:
            tree = ast.parse(content)
        except SyntaxError:
            return issues
        
        # Ищем использование удалённых функций/классов
        removed = set(changes['removed_functions'] + changes['removed_classes'])
        
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id in removed:
                # Integration issues are WARNINGS, not blocking errors
                issues.append(ValidationIssue(
                    level=ValidationLevel.INTEGRATION,
                    severity=IssueSeverity.WARNING,
                    file_path=dependent_file,
                    message=f"Uses '{node.id}' which was removed from {changed_file}",
                    line=node.lineno,
                    suggestion=f"Update {dependent_file} to handle removal of '{node.id}'",
                ))
            
            if isinstance(node, ast.Attribute) and node.attr in removed:
                issues.append(ValidationIssue(
                    level=ValidationLevel.INTEGRATION,
                    severity=IssueSeverity.WARNING,
                    file_path=dependent_file,
                    message=f"May use '{node.attr}' which was removed from {changed_file}",
                    line=node.lineno,
                ))
        
        if issues:
            logger.info(f"[INTEGRATION] Found {len(issues)} compatibility warnings for {dependent_file}")
        
        return issues
    
    
    # ========================================================================
    # LEVEL 5: RUNTIME
    # ========================================================================
    
    
    async def _check_runtime(self, files: List[str], result: ValidationResult = None) -> List[ValidationIssue]:
            """
            Проверяет runtime — выполняет каждый файл с учётом его типа.
        
            Использует RuntimeTester для умного тестирования:
            - Standard Python: runpy.run_path()
            - GUI/Game: headless import test
            - SQL: temp database validation
            - API: network check + graceful handling
            - Web: skip with INFO
        
            Для не-Python файлов (JS/TS, Go, Java):
            - Использует compile_check_with_deps для групповой компиляции
            - Файлы компилируются вместе для разрешения зависимостей
        
            Args:
                files: List of file paths to check
                result: ValidationResult to update statistics
            
            Returns:
                List of ValidationIssues
            """
            issues = []
        
            # Separate Python and non-Python files
            py_files = [f for f in files if f.endswith('.py')]
        
            adapter_manager = AdapterManager.get_instance(project_root=self.vfs.project_root, vfs=self.vfs)
            non_py_files = [f for f in files if not f.endswith('.py') and adapter_manager.is_supported(f)]
        
            # If no files to check at all, return early
            if not py_files and not non_py_files:
                logger.info("RUNTIME: No files to check")
                return issues
        
            logger.info(f"RUNTIME: Checking {len(py_files)} Python files and {len(non_py_files)} non-Python files")
        
            temp_dir = None
            try:
                # Materialize VFS to temp directory - this is used by BOTH Python and non-Python checks
                temp_dir = self._materialize_vfs()
            
                # ========================================================================
                # PYTHON FILE VALIDATION
                # ========================================================================
                if py_files:
                    logger.info(f"RUNTIME: Checking {len(py_files)} Python files with RuntimeTester")
                
                    # Create RuntimeTester
                    tester = RuntimeTester(self.vfs)
                
                    # Analyze project
                    analysis = await tester.analyze_project(py_files)
                
                    logger.info(
                        f"RUNTIME: Project analysis - {analysis.total_tokens} tokens, "
                        f"category={analysis.size_category.value}, "
                        f"timeout={analysis.total_timeout_seconds}s, "
                        f"frameworks={list(analysis.detected_frameworks.keys())}"
                    )
                
                    # Run all tests
                    summary = await tester.run_all_tests(
                        files=py_files,
                        temp_dir=temp_dir,
                        total_timeout=analysis.total_timeout_seconds,
                        analysis=analysis,
                    )
                
                    # Process results
                    for test_result in summary.results:
                        if test_result.status == TestStatus.PASSED:
                            logger.info(f"RUNTIME PASSED: {test_result.file_path} ({test_result.app_type.value})")
                        
                        elif test_result.status == TestStatus.SKIPPED:
                            issues.append(ValidationIssue(
                                level=ValidationLevel.RUNTIME,
                                severity=IssueSeverity.INFO,
                                file_path=test_result.file_path,
                                message=test_result.message,
                                suggestion=test_result.suggestion,
                                language="python",
                            ))
                            logger.info(f"RUNTIME SKIPPED: {test_result.file_path} - {test_result.message}")
                        
                        elif test_result.status == TestStatus.FAILED:
                            full_message = test_result.message
                            if test_result.details:
                                details_lines = test_result.details.strip().split('\n')
                                relevant_lines = details_lines[-10:] if len(details_lines) > 10 else details_lines
                                details_preview = '\n'.join(relevant_lines)
                                full_message = f"{test_result.message}\n\nTraceback (last 10 lines):\n{details_preview}"
                        
                            issues.append(ValidationIssue(
                                level=ValidationLevel.RUNTIME,
                                severity=IssueSeverity.ERROR,
                                file_path=test_result.file_path,
                                message=full_message,
                                suggestion=test_result.suggestion,
                                language="python",
                            ))
                            logger.warning(f"RUNTIME FAILED: {test_result.file_path} - {test_result.message}")
                        
                        elif test_result.status == TestStatus.TIMEOUT:
                            issues.append(ValidationIssue(
                                level=ValidationLevel.RUNTIME,
                                severity=IssueSeverity.ERROR,
                                file_path=test_result.file_path,
                                message=test_result.message,
                                suggestion=test_result.suggestion or "Check for infinite loops or blocking operations",
                                language="python",
                            ))
                            logger.warning(f"RUNTIME TIMEOUT: {test_result.file_path} - {test_result.message}")
                        
                        elif test_result.status == TestStatus.ERROR:
                            full_message = test_result.message
                            if test_result.details:
                                details_lines = test_result.details.strip().split('\n')
                                relevant_lines = details_lines[-10:] if len(details_lines) > 10 else details_lines
                                details_preview = '\n'.join(relevant_lines)
                                full_message = f"{test_result.message}\n\nTraceback (last 10 lines):\n{details_preview}"
                        
                            issues.append(ValidationIssue(
                                level=ValidationLevel.RUNTIME,
                                severity=IssueSeverity.ERROR,
                                file_path=test_result.file_path,
                                message=full_message,
                                suggestion=test_result.suggestion,
                                language="python",
                            ))
                            logger.error(f"RUNTIME ERROR: {test_result.file_path} - {test_result.message}")
                
                    # Update result statistics
                    if result is not None:
                        result.runtime_files_checked = summary.total_files
                        result.runtime_files_passed = summary.passed
                        result.runtime_files_failed = summary.failed + summary.errors + summary.timeouts
                        result.runtime_files_skipped = summary.skipped
                        result.runtime_test_summary = summary.to_dict()
                
                    logger.info(
                        f"RUNTIME SUMMARY (Python): {summary.passed}/{summary.total_files} passed, "
                        f"{summary.failed} failed, {summary.skipped} skipped, "
                        f"{summary.timeouts} timeouts, {summary.errors} errors"
                    )
            
                # ========================================================================
            
                # ========================================================================
                # NON-PYTHON FILE COMPILATION CHECKS (JS/TS, Go, Java)
                # Uses compile_check_with_deps for grouped compilation with dependencies
                # ========================================================================
                if non_py_files:
                    logger.info(f"RUNTIME: Checking {len(non_py_files)} non-Python files with language adapters")
                
                    dependency_manager = DependencyManager(project_root=self.vfs.project_root, vfs=self.vfs)
                
                    # Group files by language for batch compilation
                    files_by_language: Dict[str, List[Tuple[str, str]]] = {}
                
                    for file_path in non_py_files:
                        # ALWAYS read content from VFS to get the latest staged version
                        content = self.vfs.read_file(file_path)
                    
                        if content is None:
                            logger.warning(f"Could not read {file_path} from VFS, skipping")
                            continue
                    
                        language = adapter_manager.get_language_for_file(file_path) or "unknown"
                    
                        if language not in files_by_language:
                            files_by_language[language] = []
                    
                        files_by_language[language].append((content, file_path))
                
                    # Compile each language group together using compile_check_with_deps
                    for language, language_files in files_by_language.items():
                        if not language_files:
                            continue
                    
                        logger.info(f"RUNTIME: Batch compiling {len(language_files)} {language} files together")
                    
                        try:
                            # Use compile_check_with_deps for grouped compilation
                            # This allows files to see each other's dependencies
                            compile_result = adapter_manager.compile_check_with_deps(
                                [(code, fp, language) for code, fp in language_files],
                                project_root=self.vfs.project_root  # [TSX FIX] Use original project root to reuse node_modules
                            )
                        
                            if compile_result.get('success', False):
                                logger.info(f"RUNTIME PASSED ({language}): All {len(language_files)} files compiled successfully")
                                if result is not None:
                                    result.runtime_files_checked += len(language_files)
                                    result.runtime_files_passed += len(language_files)
                            else:
                                # Process individual results if available
                                individual_results = compile_result.get('by_language', {}).get(language, {}).get('results', [])
                                failed_files = compile_result.get('failed_files', [])
                                stderr = compile_result.get('stderr', '')
                                _lang_result = compile_result.get('by_language', {}).get(language, {})
                                batch_env = (
                                    _lang_result.get('error_kind') == 'environment'
                                    or (
                                        _is_environment_compile_failure(stderr, None)
                                        and not _is_missing_dependency_diagnostic(stderr)
                                    )
                                )

                                # Skip dependency install entirely on environment failures
                                if batch_env:
                                    missing_deps = []
                                else:
                                    missing_deps = dependency_manager.detect_missing_dependencies_from_errors(
                                        stderr, language
                                    )
                            
                                if missing_deps:
                                    logger.info(f"[RUNTIME] Detected missing dependencies for {language}: {missing_deps}")
                                
                                    # Try to install each missing dependency
                                    any_installed = False
                                    for package in missing_deps:
                                        try:
                                            logger.info(f"[RUNTIME] Installing missing dependency: {package} for {language}")
                                            install_result = dependency_manager.install_dependency_for_language(package, language)
                                        
                                            if install_result.status == InstallResult.SUCCESS:
                                                logger.info(f"[RUNTIME] Successfully installed {package}")
                                                any_installed = True
                                            else:
                                                logger.warning(f"[RUNTIME] Failed to install {package}: {install_result.message}")
                                        
                                        except Exception as e:
                                            logger.warning(f"[RUNTIME] Error installing {package}: {e}")
                                
                                    # If any packages were installed, re-run compile check
                                    if any_installed:
                                        logger.info(f"[RUNTIME] Re-running batch compile check for {language} after dependency installation")
                                        compile_result = adapter_manager.compile_check_with_deps(
                                            [(code, fp, language) for code, fp in language_files],
                                            project_root=self.vfs.project_root  # [TSX FIX] Use original project root to reuse node_modules
                                        )
                                    
                                        if compile_result.get('success', False):
                                            logger.info(f"RUNTIME PASSED ({language}): All files compiled after dependency install")
                                            if result is not None:
                                                result.runtime_files_checked += len(language_files)
                                                result.runtime_files_passed += len(language_files)
                                            continue
                            
                                # Report errors for failed files
                                if individual_results:
                                    for file_result in individual_results:
                                        file_path = file_result.get('file_path', 'unknown')
                                        file_success = file_result.get('success', False)
                                        file_stderr = file_result.get('stderr', '')
                                    
                                        if file_success:
                                            logger.info(f"RUNTIME PASSED ({language}): {file_path}")
                                            if result is not None:
                                                result.runtime_files_checked += 1
                                                result.runtime_files_passed += 1
                                        else:
                                            is_env = batch_env or _is_environment_compile_failure(
                                                file_stderr, file_result
                                            )
                                            if is_env:
                                                logger.info(
                                                    f"RUNTIME SKIPPED ({language}, env): {file_path}"
                                                )
                                                issues.append(ValidationIssue(
                                                    level=ValidationLevel.RUNTIME,
                                                    severity=IssueSeverity.WARNING,
                                                    file_path=file_path,
                                                    message=(
                                                        f"Type check skipped for {language} file "
                                                        f"(tooling/environment issue, not a code error).\n"
                                                        f"Details:\n{file_stderr[:500]}"
                                                    ),
                                                    code=f"{language}_environment_warning",
                                                    suggestion=(
                                                        "Install Node.js and TypeScript, then run "
                                                        "npm install in the project root."
                                                    ),
                                                    language=language,
                                                ))
                                                if result is not None:
                                                    result.runtime_files_checked += 1
                                                    result.runtime_files_skipped += 1
                                            else:
                                                error_message = (
                                                    f"Type check failed for {language} file.\n"
                                                    f"Error output:\n{file_stderr[:500]}"
                                                )

                                                issues.append(ValidationIssue(
                                                    level=ValidationLevel.RUNTIME,
                                                    severity=IssueSeverity.ERROR,
                                                    file_path=file_path,
                                                    message=error_message,
                                                    code=f"{language}_compile_error",
                                                    suggestion=f"Fix the {language} type errors shown above",
                                                    language=language,
                                                ))

                                                logger.warning(f"RUNTIME FAILED ({language}): {file_path}")
                                                if result is not None:
                                                    result.runtime_files_checked += 1
                                                    result.runtime_files_failed += 1
                                else:
                                    # No individual results - batch classification
                                    _batch_is_env = batch_env or _is_environment_compile_failure(
                                        stderr, None
                                    )
                                    for file_path in [fp for _, fp in language_files]:
                                        if _batch_is_env:
                                            issues.append(ValidationIssue(
                                                level=ValidationLevel.RUNTIME,
                                                severity=IssueSeverity.WARNING,
                                                file_path=file_path,
                                                message=(
                                                    f"Type check skipped for {language} file "
                                                    f"(tooling/environment issue, not a code error).\n"
                                                    f"Details:\n{stderr[:500]}"
                                                ),
                                                code=f"{language}_environment_warning",
                                                suggestion=(
                                                    "Install Node.js and TypeScript, then run "
                                                    "npm install in the project root."
                                                ),
                                                language=language,
                                            ))
                                            if result is not None:
                                                result.runtime_files_checked += 1
                                                result.runtime_files_skipped += 1
                                        else:
                                            error_message = (
                                                f"Batch compilation failed for {language} files.\n"
                                                f"Error output:\n{stderr[:500]}"
                                            )
                                            issues.append(ValidationIssue(
                                                level=ValidationLevel.RUNTIME,
                                                severity=IssueSeverity.ERROR,
                                                file_path=file_path,
                                                message=error_message,
                                                code=f"{language}_compile_error",
                                                suggestion=f"Fix the {language} compilation errors shown above",
                                                language=language,
                                            ))
                                            if result is not None:
                                                result.runtime_files_checked += 1
                                                result.runtime_files_failed += 1
                    
                        except Exception as e:
                            logger.error(f"RUNTIME ERROR ({language}): Batch compilation failed - {e}")
                            for _, file_path in language_files:
                                issues.append(ValidationIssue(
                                    level=ValidationLevel.RUNTIME,
                                    severity=IssueSeverity.ERROR,
                                    file_path=file_path,
                                    message=f"Compilation check error for {language}: {e}",
                                    code=f"{language}_check_error",
                                    language=language,
                                ))
                                if result is not None:
                                    result.runtime_files_checked += 1
                                    result.runtime_files_failed += 1
                
                    logger.info(f"RUNTIME: Non-Python checks complete for {len(non_py_files)} files")
        
            except Exception as e:
                logger.error(f"Runtime check failed: {e}", exc_info=True)
                issues.append(ValidationIssue(
                    level=ValidationLevel.RUNTIME,
                    severity=IssueSeverity.ERROR,
                    file_path="<runtime>",
                    message=f"Runtime validation error: {e}",
                    language="python",
                ))
            finally:
                if temp_dir:
                    shutil.rmtree(temp_dir, ignore_errors=True)
        
            return issues
    
    
    
    # ========================================================================
    # LEVEL 6: TESTS
    # ========================================================================
    
    async def _check_tests(self, result: ValidationResult) -> List[ValidationIssue]:
        """Запускает связанные тесты."""
        issues = []
        
        if not self.config.run_related_tests:
            return issues
        
        if not result.test_files_found:
            return issues
        
        temp_dir = None
        try:
            temp_dir = self._materialize_vfs()
            
            for test_info in result.test_files_found:
                test_path = Path(temp_dir) / test_info.path
                
                if not test_path.exists():
                    # Пробуем найти в project_root
                    test_path = self.vfs.project_root / test_info.path
                    if not test_path.exists():
                        continue
                
                result.tests_run += 1
                
                # Запускаем pytest
                proc_result = subprocess.run(
                    [sys.executable, '-m', 'pytest', str(test_path), '-v', '--tb=short'],
                    capture_output=True,
                    text=True,
                    encoding='utf-8',  # ✅ Добавить это
                    errors='replace',   # ✅ Опционально: заменять невалидные символы вместо падения
                    timeout=self.config.test_timeout_sec,
                    cwd=temp_dir if temp_dir else str(self.vfs.project_root),
                )
                
                if proc_result.returncode == 0:
                    result.tests_passed += 1
                else:
                    result.tests_failed += 1
                    
                    # Извлекаем информацию о падении
                    error_lines = proc_result.stdout.split('\n')
                    failed_tests = [l for l in error_lines if 'FAILED' in l]
                    
                    for failed in failed_tests[:3]:  # Максимум 3 ошибки
                        issues.append(ValidationIssue(
                            level=ValidationLevel.TESTS,
                            severity=IssueSeverity.ERROR if self.config.fail_on_test_failure else IssueSeverity.WARNING,
                            file_path=test_info.path,
                            message=f"Test failed: {failed.strip()}",
                        ))
                    
        except subprocess.TimeoutExpired:
            logger.warning("Test execution timed out")
            issues.append(ValidationIssue(
                level=ValidationLevel.TESTS,
                severity=IssueSeverity.WARNING,
                file_path="<tests>",
                message="Test execution timed out",
            ))
        except Exception as e:
            logger.error(f"Test execution failed: {e}")
        finally:
            if temp_dir:
                shutil.rmtree(temp_dir, ignore_errors=True)
        
        return issues
    
    def _find_related_test_files(self, changed_files: List[str]) -> List[TestFileInfo]:
        """Находит тестовые файлы для изменённых модулей."""
        test_files = []
        seen = set()
        
        for file_path in changed_files:
            if not file_path.endswith('.py'):
                continue
            
            # Извлекаем имя модуля
            module_name = Path(file_path).stem
            
            # Пробуем разные паттерны
            for pattern in self.config.test_patterns:
                test_path = pattern.format(name=module_name)
                
                # Проверяем существование
                if self.vfs.file_exists(test_path):
                    if test_path not in seen:
                        seen.add(test_path)
                        test_files.append(TestFileInfo(
                            path=test_path,
                            related_to=file_path,
                            test_type=self._detect_test_type(test_path),
                            priority=1,
                        ))
            
            # Также ищем по директории
            file_dir = Path(file_path).parent
            test_dirs = ['tests', 'test', str(file_dir / 'tests')]
            
            for test_dir in test_dirs:
                test_path = f"{test_dir}/test_{module_name}.py"
                if self.vfs.file_exists(test_path) and test_path not in seen:
                    seen.add(test_path)
                    test_files.append(TestFileInfo(
                        path=test_path,
                        related_to=file_path,
                        test_type='unit',
                        priority=1,
                    ))
        
        # Сортируем по приоритету
        test_files.sort(key=lambda t: t.priority)
        
        return test_files
    

    def _normalize_test_path(self, path: str) -> str:
        """Нормализует путь к тестовому файлу."""
        # Убираем лишние слэши и точки
        path = str(Path(path)).replace('\\', '/')
        # Убираем начальный ./
        if path.startswith('./'):
            path = path[2:]
        return path

    
    def _detect_test_type(self, test_path: str) -> str:
        """Определяет тип теста по пути."""
        path_lower = test_path.lower()
        
        if 'integration' in path_lower:
            return 'integration'
        elif 'e2e' in path_lower or 'end_to_end' in path_lower:
            return 'e2e'
        else:
            return 'unit'
    
    def __repr__(self) -> str:
        return f"ChangeValidator(levels={[l.value for l in self.config.enabled_levels]})"


def _is_environment_compile_failure(stderr, file_result=None) -> bool:
    """Classify a compile failure as environment/tooling vs real type error.

    Priority order:
    1. ``file_result['error_kind']`` 'environment' → True. 'type_error' → False
       UNLESS the aggregate text is exclusively missing-dependency diagnostics
       (package ``TS2307`` / ``TS2875`` / ``TS2688``), in which case the
       dependency rule below applies so auto-install still runs.
    2. Known TypeScript tooling/configuration diagnostics (``TS5108`` /
       ``TS5102`` codes, removed/deprecated/unknown compiler-option text, and
       ``tsconfig.json(...)`` config diagnostics without a source-file
       diagnostic) → True, even though they match ``error TS\\d+``.
    3. Missing-dependency-only diagnostics (package TS2307/TS2875/TS2688) →
       True, without overriding tooling or launcher classification.
    4. Any other real source diagnostic (``error TS####``) → False.
    5. Known environment markers → True.
    6. Otherwise False.

    Never raises.
    """
    try:
        if stderr is None:
            text = ""
        elif isinstance(stderr, str):
            text = stderr
        else:
            text = str(stderr)
    except Exception:
        text = ""

    lowered = text.lower()

    try:
        if isinstance(file_result, dict):
            kind = file_result.get('error_kind')
            if kind == 'environment':
                return True
            if kind == 'type_error':
                try:
                    if not _is_missing_dependency_diagnostic(text):
                        return False
                except Exception:
                    return False
    except Exception:
        pass

    # Step 2: explicit tooling/configuration TS diagnostic codes → environment.
    try:
        tooling_codes = ("ts5108", "ts5102")
        for tc in tooling_codes:
            if tc in lowered:
                return True
    except Exception:
        pass

    # Step 2b: text markers for removed/deprecated/unknown compiler options.
    try:
        tooling_patterns = (
            r"option\s+'[^']+'\s+has\s+been\s+removed",
            r"option\s+'[^']+'\s+has\s+been\s+deprecated",
            r"unknown\s+compiler\s+option",
        )
        for pattern in tooling_patterns:
            if re.search(pattern, lowered):
                return True
    except Exception:
        pass

    # Step 2c: tsconfig.json(...) config diagnostics without a source-file
    # diagnostic must be treated as tooling/environment.
    try:
        if re.search(r'tsconfig(?:\.\w+)?\.json\s*\(\s*\d+', lowered):
            if not re.search(r'[^\s(]+\.(?:ts|tsx|js|jsx)\(\s*\d+', lowered):
                return True
    except Exception:
        pass

    # Step 3: missing-dependency-only diagnostics → environment.
    try:
        if _is_missing_dependency_diagnostic(text):
            return True
    except Exception:
        pass

    # Step 4: any other real source diagnostic → not an environment failure.
    try:
        if re.search(r'error\s+TS\d+', text, re.I):
            return False
    except Exception:
        pass

    markers = (
        "winerror 2",
        "command line is too long",
        "not available",
        "typescript compiler not found",
        "tsc not available",
        "node_modules not found",
        "failed to link node_modules",
        "no such file or directory",
        "compilation timed out",
        "compilation check error",
        "cannot find module 'typescript'",
    )
    for marker in markers:
        if marker in lowered:
            return True
    return False




def _is_missing_dependency_diagnostic(stderr) -> bool:
    """Classify compiler output as missing-dependency-only diagnostics.

    Returns ``True`` only when ALL of the following hold, otherwise ``False``:

    1. The text contains at least one ``error TS####`` diagnostic line and
       every such line carries one of the dependency codes ``TS2307`` /
       ``TS2875`` / ``TS2688`` (case-insensitive).
    2. For ``TS2307`` lines, any quoted module specifier is a package
       specifier (it does not begin with ``.``, ``/``, ``\\`` or a Windows
       drive letter). Relative-import typos must not be classified here.
    3. The text contains no launch/environment markers (``winerror`` /
       ``command line is too long`` / ``no such file or directory`` /
       ``compiler not found`` / ``not available`` / ``timed out``) so genuine
       launcher failures keep the existing environment path.

    Deterministic, no I/O and never raises. Non-str input is stringified
    defensively and degrades to ``False`` when nothing matches.
    """
    try:
        if stderr is None:
            text = ""
        elif isinstance(stderr, str):
            text = stderr
        else:
            text = str(stderr)
    except Exception:
        return False

    if not text:
        return False

    lowered = text.lower()

    # Step 3: launch/environment markers must not be present.
    env_markers = (
        "winerror",
        "command line is too long",
        "no such file or directory",
        "compiler not found",
        "not available",
        "timed out",
    )
    for marker in env_markers:
        if marker in lowered:
            return False

    # Step 1: collect every `error TS####` diagnostic line.
    diagnostic_lines = []
    try:
        for line in text.splitlines():
            if re.search(r'error\s+TS\d+', line, re.I):
                diagnostic_lines.append(line)
    except Exception:
        return False

    if not diagnostic_lines:
        return False

    dependency_codes = ("ts2307", "ts2875", "ts2688")

    for line in diagnostic_lines:
        match = re.search(r'error\s+(TS\d+)', line, re.I)
        if not match:
            return False
        code = match.group(1).lower()
        if code not in dependency_codes:
            return False

        # Step 2: TS2307 module specifier must be a package, not relative/absolute.
        if code == "ts2307":
            try:
                specifiers = re.findall(r'["\']([^"\']+)["\']', line)
            except Exception:
                specifiers = []
            for specifier in specifiers:
                if not specifier:
                    continue
                if specifier.startswith(('.', '/', '\\', '@/', '~/', '#')):
                    return False
                if re.match(r'^[a-zA-Z]:[\\/]', specifier):
                    return False
                if '/' not in specifier and ':' in specifier:
                    return False

    return True
