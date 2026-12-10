# app/tools/file_relations.py
"""
Show file relations in the project: dependencies (imports), usage (imported by), tests, and siblings.
Supports Python, JavaScript, TypeScript, Go, and Java.
Helps understand the architectural role of a file and the impact of its changes.
"""

import os
import re
from pathlib import Path
from typing import Dict, Any, List, Optional, Set, Tuple
import logging
from app.services.tree_sitter_parser import get_multi_language_parser, get_parser
# import json  # removed: unused at top level (local `import json as _json` inside _resolve_import_to_path remains)

logger = logging.getLogger(__name__)


def show_file_relations_tool(
    file_path: str,
    project_dir: str,
    virtual_fs: Optional[Any] = None,
    include_tests: bool = True,
    include_siblings: bool = True,
    max_relations: int = 20,
    element_name: Optional[str] = None,
    element_type: str = "all"
) -> str:
    """
    Analyzes and displays structural relationships of the target file or a specific element within it.
    Works with Python, JS/TS, Go, and Java.
    
    Args:
        file_path: Relative path to the file to analyze.
        project_dir: Project root directory.
        virtual_fs: VirtualFileSystem instance (optional, for staged changes).
        include_tests: Whether to find associated test files.
        include_siblings: Whether to include files in the same directory.
        max_relations: Maximum results per category (0 = all).
        
    Returns:
        XML-formatted list of file relations.
    """
    logger.info(f"show_file_relations: analyzing {file_path}")
    
    # Нормализуем путь
    normalized_path = file_path.replace('\\', '/')
    
    # Проверяем существование файла
    file_exists = False
    if virtual_fs is not None:
        file_exists = virtual_fs.file_exists(normalized_path)
    else:
        full_path = Path(project_dir) / normalized_path
        file_exists = full_path.exists()
    
    if not file_exists:
        return _format_error(f"Файл не найден: {normalized_path}")
    
    # Анализируем связи
    relations = _analyze_file_relations(
        file_path=normalized_path,
        project_dir=project_dir,
        virtual_fs=virtual_fs,
        include_tests=include_tests,
        include_siblings=include_siblings,
        max_relations=max_relations,
        element_name=element_name,
        element_type=element_type,
    )
    
    return _format_relations(normalized_path, relations)


def _analyze_file_relations(
    file_path: str,
    project_dir: str,
    virtual_fs: Optional[Any],
    include_tests: bool,
    include_siblings: bool,
    max_relations: int,
    element_name: Optional[str] = None,
    element_type: str = "all",
) -> Dict[str, Any]:
    """
    Analyzes all types of relations for a file.
    relations = {
        "imports": [],      # Что этот файл импортирует
        "imported_by": [],  # Кто импортирует этот файл
        "tests": [],        # Тестовые файлы
        "siblings": [],     # Файлы в той же директории
    }
    """
    relations: Dict[str, Any] = {
        "imports": [],
        "imported_by": [],
        "tests": [],
        "siblings": [],
    }

    def _slice(items: List[str]) -> List[str]:
        if max_relations is None or max_relations <= 0:
            return list(items)
        return list(items)[:max_relations]

    try:
        content = _read_file_content(file_path, project_dir, virtual_fs)

        # Cross-language paths set (shared with element relations).
        cross_language_paths: Set[str] = set()
        relations["cross_language_paths"] = cross_language_paths

        if content:
            lang = _detect_language(file_path)
            relations["imports"] = _slice(_extract_imports(content, lang))

            # Who imports this file (works without VFS via disk fallback)
            imported_by: List[str] = []
            try:
                imported_by = list(_find_importers(file_path, project_dir, virtual_fs))
            except Exception as e:
                logger.debug(f"_find_importers failed: {e}")

            # Cross-language links (both directions)
            try:
                cross_language_paths.update(
                    _find_cross_language_paths(file_path, content, project_dir, virtual_fs)
                )
            except Exception as e:
                logger.debug(f"_find_cross_language_paths failed: {e}")

            # Element-specific relations (works without VFS)
            if element_name:
                try:
                    relations["element_relations"] = _analyze_element_relations(
                        file_path, element_name, element_type, content, project_dir, virtual_fs, max_relations,
                        cross_paths=cross_language_paths,
                    )
                except Exception as e:
                    logger.debug(f"_analyze_element_relations failed: {e}")

            # Union of imported_by and cross-language paths (dedup, order-preserving)
            for cp in cross_language_paths:
                if cp not in imported_by:
                    imported_by.append(cp)
            relations["imported_by"] = _slice(imported_by)

        # Test files (works without VFS via disk fallback)
        if include_tests:
            try:
                relations["tests"] = _slice(_find_test_files(file_path, virtual_fs, project_dir))
            except Exception as e:
                logger.debug(f"_find_test_files failed: {e}")

        # Siblings
        if include_siblings:
            try:
                relations["siblings"] = _slice(_find_sibling_files(file_path, project_dir, virtual_fs))
            except Exception as e:
                logger.debug(f"_find_sibling_files failed: {e}")

    except Exception as e:
        logger.error(f"Error analyzing file relations for {file_path}: {e}")

    return relations



def _read_file_content(
    file_path: str, 
    project_dir: str, 
    virtual_fs: Optional[Any]
) -> Optional[str]:
    """Читает содержимое файла с учётом VFS."""
    if virtual_fs is not None:
        return virtual_fs.read_file(file_path)
    else:
        full_path = Path(project_dir) / file_path
        if full_path.exists():
            try:
                return full_path.read_text(encoding='utf-8')
            except Exception:
                return None
    return None



def _read_project_file(file_path: str, project_dir: str, virtual_fs: Optional[Any]) -> Optional[str]:
    """Read a project file: VFS-first with disk fallback. Never raises."""
    if virtual_fs is not None:
        try:
            content = virtual_fs.read_file(file_path)
        except Exception:
            content = None
        if content is not None:
            return content
    return _read_file_content(file_path, project_dir, None)


def _file_exists(path: str, project_dir: str, virtual_fs: Optional[Any]) -> bool:
    """VFS-aware file existence check. Never raises."""
    try:
        if virtual_fs is not None:
            try:
                if virtual_fs.file_exists(path):
                    return True
            except Exception:
                pass
        return (Path(project_dir) / path).exists()
    except Exception:
        return False


def _extract_imports(content: str, language: Optional[str] = None) -> List[str]:
    """Извлекает импорты из содержимого файла (поддержка нескольких языков).

    Language-aware when ``language`` is provided; falls back to regex that
    deterministically preserves the legacy behaviour (and first-seen order).
    """
    imports: List[str] = []

    # Python
    import_pattern = r'^import\s+([\w.]+)'
    for match in re.finditer(import_pattern, content, re.MULTILINE):
        imports.append(match.group(1))

    from_pattern = r'^from\s+([\w.]+)\s+import'
    for match in re.finditer(from_pattern, content, re.MULTILINE):
        imports.append(match.group(1))

    # JavaScript/TypeScript: import ... from 'X' or "X"
    js_import_from = r'''import\s+.*?\s+from\s+['"]([^'"]+)['"]'''
    for match in re.finditer(js_import_from, content, re.MULTILINE):
        imports.append(match.group(1))

    # export ... from 'X'
    js_export_from = r'''export\s+.*?\s+from\s+['"]([^'"]+)['"]'''
    for match in re.finditer(js_export_from, content, re.MULTILINE):
        imports.append(match.group(1))

    # JavaScript/TypeScript: import 'X' or "X" (side-effect import)
    js_import_direct = r'''import\s+['"]([^'"]+)['"]'''
    for match in re.finditer(js_import_direct, content, re.MULTILINE):
        imports.append(match.group(1))

    # dynamic import('X')
    js_dynamic = r'''import\s*\(\s*['"]([^'"]+)['"]\s*\)'''
    for match in re.finditer(js_dynamic, content):
        imports.append(match.group(1))

    # require('X') or require("X")
    js_require = r'''require\s*\(\s*['"]([^'"]+)['"]\s*\)'''
    for match in re.finditer(js_require, content):
        imports.append(match.group(1))

    # Go: import "X"
    go_import = r'''import\s+["']([^"']+)["']'''
    for match in re.finditer(go_import, content, re.MULTILINE):
        imports.append(match.group(1))

    # Go: import block (aliases _ / named allowed)
    go_import_block = r'''import\s*\(\s*([^)]+)\s*\)'''
    for block_match in re.finditer(go_import_block, content, re.DOTALL):
        block = block_match.group(1)
        for line_match in re.finditer(r'''["']([^"']+)["']''', block):
            imports.append(line_match.group(1))

    # Java: import, import static, wildcard
    java_import = r'^import\s+(?:static\s+)?([\w.*]+);'
    for match in re.finditer(java_import, content, re.MULTILINE):
        imports.append(match.group(1))

    seen = set()
    unique_imports: List[str] = []
    for imp in imports:
        if imp not in seen:
            seen.add(imp)
            unique_imports.append(imp)

    return unique_imports



def _drop_subdirs(paths: List[str]) -> List[str]:
    """Remove entries inside .git/.venv/node_modules/.ai-agent/__pycache__."""
    skip_parts = {".git", ".venv", "node_modules", ".ai-agent", "__pycache__"}
    result = []
    for p in paths:
        parts = Path(p).parts
        if any(part in skip_parts for part in parts):
            continue
        result.append(p)
    return result


def _iter_supported_files_disk(project_dir: str) -> List[str]:
    """Enumerate supported source files under ``project_dir`` (capped, sorted)."""
    supported_ext = ('.py', '.js', '.jsx', '.mjs', '.ts', '.tsx', '.go', '.java')
    try:
        root = Path(project_dir).resolve()
    except Exception:
        return []
    skip_dirs = {".git", ".venv", "node_modules", ".ai-agent", "__pycache__"}
    out: List[str] = []
    try:
        for dirpath, dirnames, filenames in os.walk(str(root)):
            dirnames[:] = sorted([d for d in dirnames if d not in skip_dirs])
            for fn in sorted(filenames):
                if any(fn.endswith(ext) for ext in supported_ext):
                    try:
                        rel = str(Path(dirpath).joinpath(fn).relative_to(root)).replace('\\', '/')
                    except Exception:
                        continue
                    out.append(rel)
                    if len(out) >= 2000:
                        return sorted(out)
    except Exception as e:
        logger.debug(f"disk enumeration failed: {e}")
    return sorted(out)



def _iter_source_files(project_dir: str, virtual_fs: Optional[Any]) -> List[str]:
    """Deduplicated, sorted union of on-disk and VFS-staged source files."""
    out: List[str] = list(_iter_supported_files_disk(project_dir) or [])
    if virtual_fs is not None:
        staged: List[str] = []
        try:
            getter = getattr(virtual_fs, 'get_all_supported_files', None)
            if callable(getter):
                staged = list(getter() or [])
            else:
                getter = getattr(virtual_fs, 'get_all_python_files', None)
                if callable(getter):
                    staged = list(getter() or [])
        except Exception:
            staged = []
        for f in staged:
            try:
                if f and f not in out:
                    out.append(f)
            except Exception:
                continue
    try:
        return sorted(set(out))
    except Exception:
        return out



def _import_matches_target(
    candidate: str,
    target_path: str,
    project_dir: str,
    virtual_fs: Optional[Any],
) -> bool:
    """Return True when ``candidate`` refers to ``target_path`` (any language)."""
    if not candidate or not target_path:
        return False
    try:
        def _norm(p: str) -> str:
            s = str(p).replace('\\', '/').strip()
            while s.startswith('./'):
                s = s[2:]
            return s

        cand = _norm(candidate)
        target = _norm(target_path)

        if cand == target:
            return True

        supported_exts = ('.py', '.js', '.jsx', '.mjs', '.ts', '.tsx', '.go', '.java')
        for ext in supported_exts:
            if target.endswith(ext) and cand == target[:-len(ext)]:
                return True

        parent = target.rsplit('/', 1)[0] if '/' in target else ''
        if parent and cand == parent:
            return True

        cand_dir = cand.rstrip('/')
        if cand_dir and target.startswith(cand_dir + '/'):
            return True

        # src/main/java FQCN resolution
        if '/src/main/java/' in ('/' + target):
            fqcn = cand.replace('.', '/')
            if (fqcn + '.java') in target:
                return True
        return False
    except Exception:
        return False


def _resolve_import_to_path(
    import_name: str,
    from_file: str,
    language: str,
    project_dir: str,
    virtual_fs: Optional[Any],
) -> Optional[str]:
    """Resolve a language-specific import to a project-relative path (or None)."""
    if not import_name:
        return None
    try:
        # JS/TS
        if language in ('javascript', 'typescript', 'tsx', 'jsx', 'mjs'):
            if import_name.startswith('./') or import_name.startswith('../'):
                base_dir = Path(from_file).parent
                try:
                    base_str = str((base_dir / import_name)).replace('\\', '/')
                except Exception:
                    return None
                candidates = [base_str]
                for ext in ('.ts', '.tsx', '.js', '.jsx', '.mjs'):
                    candidates.append(base_str + ext)
                for ext in ('.ts', '.tsx', '.js', '.jsx', '.mjs'):
                    candidates.append(base_str + '/index' + ext)
                for c in candidates:
                    norm = str(c).replace('\\', '/')
                    if _file_exists(norm, project_dir, virtual_fs):
                        return norm
                return None
            if import_name.startswith('@/'):
                try:
                    import json as _json
                    tsconfig_path = Path(project_dir) / 'tsconfig.json'
                    if not tsconfig_path.exists():
                        return None
                    raw = tsconfig_path.read_text(encoding='utf-8')
                    raw = re.sub(r'//.*?$', '', raw, flags=re.MULTILINE)
                    cfg_data = _json.loads(raw)
                    co = cfg_data.get('compilerOptions', {}) or {}
                    base_url = co.get('baseUrl', '.') or '.'
                    paths = co.get('paths', {}) or {}
                    rest = import_name[2:]
                    if base_url:
                        base_dir = (Path(project_dir) / base_url).resolve()
                        cand_base = str(base_dir / rest).replace('\\', '/')
                        for ext in ('.ts', '.tsx', '.js', '.jsx'):
                            c = cand_base + ext
                            if _file_exists(c, project_dir, virtual_fs):
                                return c
                        for ext in ('.ts', '.tsx', '.js', '.jsx'):
                            c = cand_base + '/index' + ext
                            if _file_exists(c, project_dir, virtual_fs):
                                return c
                    for alias_pattern, targets in paths.items():
                        if not isinstance(targets, list):
                            continue
                        prefix = alias_pattern.split('*')[0]
                        if import_name.startswith(prefix):
                            for tgt in targets:
                                if not isinstance(tgt, str):
                                    continue
                                suffix = import_name[len(prefix):]
                                resolved = tgt.replace('*', suffix)
                                base_dir = (Path(project_dir) / base_url).resolve()
                                cand = str(base_dir / resolved).replace('\\', '/')
                                for ext in ('.ts', '.tsx', '.js', '.jsx', '.mjs', '.json'):
                                    c = cand + ext
                                    if _file_exists(c, project_dir, virtual_fs):
                                        return c
                                if _file_exists(cand, project_dir, virtual_fs):
                                    return cand
                except Exception:
                    pass
            return None

        # Go
        if language == 'go':
            parts = import_name.split('/')
            if len(parts) >= 1 and '.' not in parts[0]:
                return None
            try:
                gomod_content = _read_project_file('go.mod', project_dir, virtual_fs)
                if gomod_content:
                    m = re.search(r'^\s*module\s+(\S+)', gomod_content, re.MULTILINE)
                    if m:
                        module_prefix = m.group(1)
                        if import_name.startswith(module_prefix):
                            rel = import_name[len(module_prefix):].lstrip('/')
                            return rel or '.'
            except Exception:
                pass
            return None

        # Java
        if language == 'java':
            name = import_name
            if name.startswith('static '):
                name = name[len('static '):]
            if name.endswith('.*'):
                pkg = name[:-2]
                return 'src/main/java/' + pkg.replace('.', '/')
            parts = name.split('.')
            if len(parts) >= 2:
                cls_name = parts[-1]
                pkg = '.'.join(parts[:-1])
                return 'src/main/java/' + pkg.replace('.', '/') + '/' + cls_name + '.java'
            return None

        # Python
        if language == 'python':
            if import_name.endswith('.__init__'):
                import_name = import_name[:-9]
            mod_path = import_name.replace('.', '/')
            for c in (mod_path + '.py', mod_path + '/__init__.py'):
                if _file_exists(c, project_dir, virtual_fs):
                    return c
            return None
    except Exception:
        return None
    return None



def _extract_path_literals(content: str) -> List[str]:
    """Extract quoted string literals that look like source references.

    Matches strings containing ``/`` or ``\\`` plus a supported source
    extension, or an explicit ``./``/``../``/``@/`` prefix. Preserves
    first-seen order and deduplicates; never raises.
    """
    if not content:
        return []
    seen = set()
    out: List[str] = []
    supported_exts = ('.py', '.js', '.jsx', '.mjs', '.ts', '.tsx', '.go', '.java')
    for m in re.finditer(r"""['"]([^'"]+?)['"]""", content):
        lit = m.group(1)
        if not lit or lit in seen:
            continue
        has_slash = '/' in lit or '\\' in lit
        has_ext = any(lit.endswith(ext) for ext in supported_exts)
        is_relative = lit.startswith('./') or lit.startswith('../') or lit.startswith('@/')
        if (has_slash and has_ext) or is_relative:
            seen.add(lit)
            out.append(lit)
    return out


def _find_cross_language_paths(
    file_path: str,
    content: str,
    project_dir: str,
    virtual_fs: Optional[Any],
) -> Set[str]:
    """Return the set of cross-language files that link to/from ``file_path``.

    A candidate is marked when either (a) the candidate's string literals /
    language-resolved imports reference the target path, or (b) the target's
    string literals / resolved imports reference the candidate path. Never
    raises and respects the 2000-file cap of ``_iter_supported_files_disk``.
    """
    try:
        target_lang = _detect_language(file_path)
        if not target_lang:
            return set()

        target_literals = set(_extract_path_literals(content or ''))
        target_resolved_imports: Set[str] = set()
        for imp in _extract_imports(content or '', target_lang):
            resolved = _resolve_import_to_path(imp, file_path, target_lang, project_dir, virtual_fs)
            if resolved:
                target_resolved_imports.add(resolved.replace('\\', '/'))

        cross: Set[str] = set()
        for candidate in _iter_source_files(project_dir, virtual_fs):
            if candidate == file_path:
                continue
            cand_lang = _detect_language(candidate)
            if not cand_lang or cand_lang == target_lang:
                continue
            cand_content = _read_project_file(candidate, project_dir, virtual_fs)
            if not cand_content:
                continue

            linked = False
            for lit in _extract_path_literals(cand_content):
                if _import_matches_target(lit, file_path, project_dir, virtual_fs):
                    linked = True
                    break
            if not linked:
                for imp in _extract_imports(cand_content, cand_lang):
                    resolved = _resolve_import_to_path(imp, candidate, cand_lang, project_dir, virtual_fs)
                    if resolved and _import_matches_target(resolved, file_path, project_dir, virtual_fs):
                        linked = True
                        break
                    if _import_matches_target(imp, file_path, project_dir, virtual_fs):
                        linked = True
                        break
            if not linked:
                for lit in target_literals:
                    if _import_matches_target(lit, candidate, project_dir, virtual_fs):
                        linked = True
                        break
            if not linked:
                for resolved in target_resolved_imports:
                    if _import_matches_target(resolved, candidate, project_dir, virtual_fs):
                        linked = True
                        break
            if linked:
                cross.add(candidate)
        return cross
    except Exception as e:
        logger.debug(f"_find_cross_language_paths failed: {e}")
        return set()


def _find_importers(
    file_path: str,
    project_dir: str,
    virtual_fs: Optional[Any]
) -> List[str]:
    """Finds files that import/use this file (Reverse Dependencies)."""
    lang = _detect_language(file_path)
    if not lang:
        return []

    importers: List[str] = []

    source_files = _iter_source_files(project_dir, virtual_fs)

    import_names = _get_possible_import_names(file_path, lang, virtual_fs, project_dir)
    if not import_names:
        return []

    for other_file in source_files:
        if other_file == file_path:
            continue

        content = _read_project_file(other_file, project_dir, virtual_fs)
        if not content:
            continue

        other_lang = _detect_language(other_file) or lang

        matched = False
        for name in import_names:
            if _file_imports_name(content, name, other_lang):
                matched = True
                break

        # Additional: language-aware import resolution
        if not matched:
            try:
                for imp in _extract_imports(content, other_lang):
                    resolved = _resolve_import_to_path(imp, other_file, other_lang, project_dir, virtual_fs)
                    if resolved and _import_matches_target(resolved, file_path, project_dir, virtual_fs):
                        matched = True
                        break
            except Exception:
                pass

        if matched and other_file not in importers:
            importers.append(other_file)

    return importers




def _find_test_files(file_path: str, virtual_fs: Optional[Any] = None, project_dir: str = ".") -> List[str]:
    """Finds associated test files for the given file (VFS-first, disk fallback)."""
    if virtual_fs is not None and hasattr(virtual_fs, 'find_test_files'):
        try:
            vfs_tests = virtual_fs.find_test_files(file_path)
            if vfs_tests:
                return vfs_tests
        except Exception:
            pass

    test_files: List[str] = []
    stem = Path(file_path).stem
    ext = Path(file_path).suffix.lower()
    parent = Path(file_path).parent

    patterns: List[str] = []
    if ext == '.py':
        patterns = [
            f"test_{stem}.py", f"{stem}_test.py",
            str(parent / f"test_{stem}.py"),
            str(parent / "tests" / f"test_{stem}.py"),
            str(parent / "test" / f"test_{stem}.py"),
        ]
    elif ext in ('.js', '.jsx', '.ts', '.tsx', '.mjs'):
        patterns = [
            f"{stem}.test{ext}", f"{stem}.spec{ext}",
            str(parent / f"{stem}.test{ext}"),
            str(parent / f"{stem}.spec{ext}"),
            str(parent / "__tests__" / f"{stem}{ext}"),
            str(parent / "tests" / f"{stem}.test{ext}"),
        ]
    elif ext == '.go':
        patterns = [f"{stem}_test.go", str(parent / f"{stem}_test.go")]
    elif ext == '.java':
        patterns = [
            f"{stem}Test.java", f"{stem}Tests.java",
            str(parent).replace("src/main/java", "src/test/java") + f"/{stem}Test.java",
        ]

    for pattern in patterns:
        normalized = pattern.replace('\\', '/')
        exists = False
        if virtual_fs is not None:
            try:
                exists = virtual_fs.file_exists(normalized)
            except Exception:
                exists = False
        if not exists:
            try:
                exists = (Path(project_dir) / normalized).exists()
            except Exception:
                exists = False
        if exists and normalized not in test_files:
            test_files.append(normalized)

    return sorted(list(set(test_files)))



def _find_sibling_files(
    file_path: str, 
    project_dir: str, 
    virtual_fs: Optional[Any]
) -> List[str]:
    """Находит файлы в той же директории."""
    file_dir = Path(file_path).parent
    siblings = []
    
    # Используем VFS или прямой доступ к файловой системе
    if virtual_fs is not None:
        # Получаем все файлы в проекте и фильтруем по директории
        all_files = []
        # Простой способ: получить все staged файлы и файлы на диске
        # Для простоты используем прямой доступ к файловой системе
        try:
            dir_path = Path(project_dir) / file_dir
            if dir_path.exists():
                for item in dir_path.iterdir():
                    if item.is_file() and item.name != Path(file_path).name:
                        rel_path = str(item.relative_to(project_dir)).replace('\\', '/')
                        siblings.append(rel_path)
        except Exception as e:
            logger.debug(f"Error finding siblings: {e}")
    else:
        # Прямой доступ к файловой системе
        dir_path = Path(project_dir) / file_dir
        if dir_path.exists():
            for item in dir_path.iterdir():
                if item.is_file() and item.name != Path(file_path).name:
                    rel_path = str(item.relative_to(project_dir)).replace('\\', '/')
                    siblings.append(rel_path)
    
    return sorted(siblings)[:50]  # Ограничиваем количество


def _detect_language(file_path: str) -> Optional[str]:
    """Detects language from extension."""
    ext = Path(file_path).suffix.lower()
    if ext == '.py': return 'python'
    if ext in ('.js', '.mjs'): return 'javascript'
    if ext == '.jsx': return 'jsx'
    if ext == '.ts': return 'typescript'
    if ext == '.tsx': return 'tsx'
    if ext == '.go': return 'go'
    if ext == '.java': return 'java'
    return None




def _get_possible_import_names(file_path: str, lang: str, virtual_fs: Any, project_dir: str = ".") -> List[str]:
    """Returns possible names or path fragments used to import the given file."""
    names = []
    path_obj = Path(file_path)
    stem = path_obj.stem

    if lang == 'python':
        mod = file_path[:-3].replace('/', '.') if file_path.endswith('.py') else file_path.replace('/', '.')
        if mod.endswith('.__init__'):
            mod = mod[:-9]
        names.append(mod)
        # Handle case where it's imported from direct parent
        if len(path_obj.parts) > 1:
            names.append(stem)

    elif lang in ('javascript', 'typescript', 'tsx', 'jsx', 'mjs'):
        # JS/TS: usually relative. Search for path suffix (smart suffix).
        parts = list(path_obj.parent.parts) + [stem]
        if 'src' in parts:
            idx = parts.index('src')
            names.append("/".join(parts[idx+1:]))
        if len(parts) >= 2:
            names.append("/".join(parts[-2:]))
        names.append(stem)

    elif lang == 'go':
        content = _read_project_file(file_path, project_dir, virtual_fs)
        if content:
            match = re.search(r'package\s+(\w+)', content)
            if match:
                names.append(match.group(1))
        # Also use directory path as package path
        parent_dir = str(path_obj.parent).replace('\\', '/')
        if parent_dir and parent_dir != '.':
            names.append(parent_dir)
        # Module-relative directory path when go.mod readable
        try:
            gomod_content = _read_project_file('go.mod', project_dir, virtual_fs)
            if gomod_content:
                m = re.search(r'^\s*module\s+(\S+)', gomod_content, re.MULTILINE)
                if m:
                    module_prefix = m.group(1)
                    rel_dir = parent_dir if parent_dir and parent_dir != '.' else ''
                    if rel_dir:
                        names.append(f"{module_prefix}/{rel_dir}")
                    else:
                        names.append(module_prefix)
        except Exception:
            pass

    elif lang == 'java':
        # Java: need FQCN. Package declaration + ClassName.
        content = _read_project_file(file_path, project_dir, virtual_fs)
        if content:
            match = re.search(r'package\s+([\w.]+);', content)
            if match:
                pkg = match.group(1)
                names.append(f"{pkg}.{stem}")
                # src/main/java normalized path
                normalized = 'src/main/java/' + pkg.replace('.', '/') + '/' + stem + '.java'
                names.append(normalized)
        # Secondary: class name alone
        names.append(stem)

    return list(set(names))



def _file_imports_name(content: str, name: str, lang: str) -> bool:
    """Checks if content imports the given name/path for specific language."""
    if not name:
        return False

    patterns: List[str] = []

    if lang == 'python':
        escaped = re.escape(name)
        patterns = [
            rf'^import\s+{escaped}(?:\s|,|$)',
            rf'^from\s+{escaped}\s+import',
        ]
        if '.' in name:
            parent, child = name.rsplit('.', 1)
            patterns.append(rf'^from\s+{re.escape(parent)}\s+import\s+.*\b{re.escape(child)}\b')
        else:
            patterns.append(rf'^import\s+.*\b{re.escape(name)}\b')

    elif lang in ('javascript', 'typescript', 'tsx', 'jsx', 'mjs'):
        escaped = re.escape(name)
        patterns = [
            rf'''from\s+['"].*?{escaped}['"]''',
            rf'''import\s*\(?\s*['"].*?{escaped}['"]''',
            rf'''require\s*\(\s*['"].*?{escaped}['"]''',
            rf'''export\s+.*?from\s+['"].*?{escaped}['"]''',
        ]

    elif lang == 'go':
        escaped = re.escape(name)
        patterns = [rf'''["']\s*.*?{escaped}\s*["']''']

    elif lang == 'java':
        escaped = re.escape(name)
        patterns = [
            rf'^import\s+(?:static\s+)?{escaped};',
            rf'\b{re.escape(name.split(".")[-1])}\b',
        ]

    for p in patterns:
        try:
            if re.search(p, content, re.MULTILINE):
                return True
        except re.error:
            continue
    return False



def _analyze_element_relations(
    file_path: str,
    element_name: str,
    element_type: str,
    file_content: str,
    project_dir: str,
    virtual_fs: Optional[Any],
    max_relations: int,
    cross_paths: Optional[Set[str]] = None,
) -> Dict[str, Any]:
    """Analyzes dependencies and usage of a specific code element.

    Cross-language usage paths are merged into ``cross_paths`` when provided.
    """
    lang = _detect_language(file_path)
    if not lang:
        return {"name": element_name, "type": element_type, "dependencies": [], "usages": []}

    if lang == "python":
        parser = get_parser()
    else:
        parser = get_multi_language_parser()

    try:
        element = parser.find_element(file_content, lang, element_name, element_type)
    except Exception as e:
        logger.warning(f"Element {element_name} ({element_type}) not found in {file_path}: {e}")
        element = None

    if not element:
        logger.warning(f"Element {element_name} ({element_type}) not found in {file_path}")
        return {"name": element_name, "type": element_type, "dependencies": [], "usages": []}

    try:
        used_ids = parser.get_used_identifiers(element['content'], lang)
    except Exception:
        used_ids = set()

    file_imports = _extract_imports(file_content, lang)
    try:
        local_elements = parser.get_defined_elements(file_content, lang)
    except Exception:
        local_elements = set()

    dependencies: List[str] = []
    for imp in file_imports:
        for uid in used_ids:
            if uid in imp:
                dependencies.append(imp)
                break

    for loc in local_elements:
        if loc in used_ids and loc != element_name:
            dependencies.append(f"local:{loc}")

    usages, total_count = _find_element_usages(
        element_name, element_type, file_path, lang, project_dir, virtual_fs, max_relations,
        cross_paths=cross_paths,
    )

    return {
        "name": element_name,
        "type": element_type,
        "dependencies": sorted(list(set(dependencies))),
        "usages": usages,
        "total_usages": total_count,
    }




def _find_element_usages(
    name: str,
    elem_type: str,
    file_path: str,
    lang: str,
    project_dir: str,
    virtual_fs: Optional[Any],
    max_results: int,
    cross_paths: Optional[Set[str]] = None,
) -> Tuple[List[str], int]:
    """Finds project-wide usages of a specific class or method using smart patterns.

    ``cross_paths`` (optional) is a shared mutable set; usages hit in files
    whose language differs from ``lang`` are added to it so the formatter can
    emit ``cross_language="true"``.
    """
    source_files = _iter_source_files(project_dir, virtual_fs)

    if not source_files:
        return [], 0

    usages: List[str] = []
    total_count = 0

    escaped_name = re.escape(name)
    patterns: List[str] = []

    if elem_type == "class":
        patterns = [
            rf'\b{escaped_name}\b',
            rf'new\s+{escaped_name}\b',
            rf'{escaped_name}\s*\(',
        ]
    elif elem_type in ("method", "function"):
        patterns = [
            rf'\.\s*{escaped_name}\s*\(',
            rf'\b{escaped_name}\s*\(',
        ]
        if lang in ("javascript", "typescript", "tsx", "jsx", "mjs"):
            patterns.append(rf'{escaped_name}\s*:')

    for other_file in source_files:
        if other_file == file_path:
            continue
        content = _read_project_file(other_file, project_dir, virtual_fs)
        if not content:
            continue

        found = False
        for p in patterns:
            try:
                if re.search(p, content):
                    found = True
                    break
            except re.error:
                continue

        if found:
            total_count += 1
            if len(usages) < max_results:
                usages.append(other_file)
            if cross_paths is not None:
                try:
                    other_lang = _detect_language(other_file)
                    if other_lang and other_lang != lang:
                        cross_paths.add(other_file)
                except Exception:
                    pass

    return usages, total_count




def _format_relations(file_path: str, relations: Dict[str, Any]) -> str:
    """Formats relations as XML with consistent escaping and structure."""
    res = []

    cross_paths = relations.get("cross_language_paths", set()) or set()

    def _is_cross(p: str) -> bool:
        try:
            return p in cross_paths
        except Exception:
            return False

    res.append(f"<!-- FILE RELATIONS: {file_path} -->")
    res.append(f"<!-- Total imports: {len(relations['imports'])} | Imported by: {len(relations['imported_by'])} -->")
    res.append(f"<!-- Test files: {len(relations['tests'])} | Sibling files: {len(relations['siblings'])} -->")
    res.append("")

    res.append(f'<file_relations path="{_escape_xml(file_path)}">')

    # Imports
    res.append(f'  <imports count="{len(relations["imports"])}">')
    for imp in relations["imports"]:
        res.append(f'    <import>{_escape_xml(imp)}</import>')
    res.append('  </imports>')

    # Imported by
    res.append(f'  <imported_by count="{len(relations["imported_by"])}">')
    for importer in relations["imported_by"]:
        attr = ' cross_language="true"' if _is_cross(importer) else ""
        res.append(f'    <importer{attr}>{_escape_xml(importer)}</importer>')
    res.append('  </imported_by>')

    # Test files
    res.append(f'  <tests count="{len(relations["tests"])}">')
    for test in relations["tests"]:
        attr = ' cross_language="true"' if _is_cross(test) else ""
        res.append(f'    <test{attr}>{_escape_xml(test)}</test>')
    res.append('  </tests>')

    # Siblings
    res.append(f'  <siblings count="{len(relations["siblings"])}">')
    for sibling in relations["siblings"]:
        attr = ' cross_language="true"' if _is_cross(sibling) else ""
        res.append(f'    <sibling{attr}>{_escape_xml(sibling)}</sibling>')
    res.append('  </siblings>')

    # Element relations
    if "element_relations" in relations:
        elem = relations["element_relations"]
        res.append(f'  <element_relations name="{_escape_xml(elem["name"])}" type="{_escape_xml(elem["type"])}">')

        deps = elem.get("dependencies", [])
        res.append(f'    <dependencies count="{len(deps)}">')
        for dep in deps:
            res.append(f'      <dependency>{_escape_xml(dep)}</dependency>')
        res.append('    </dependencies>')

        usages = elem.get("usages", [])
        total_usages = elem.get("total_usages", len(usages))
        trunc_attr = f' total_found="{total_usages}"' if total_usages > len(usages) else ""
        res.append(f'    <usages count="{len(usages)}"{trunc_attr}>')
        for usage in usages:
            attr = ' cross_language="true"' if _is_cross(usage) else ""
            res.append(f'      <usage{attr}>{_escape_xml(usage)}</usage>')
        res.append('    </usages>')

        if total_usages > len(usages):
            res.append(f'    <!-- NOTE: Only first {len(usages)} of {total_usages} usages are shown. -->')

        res.append('  </element_relations>')

    res.append('</file_relations>')

    return "\n".join(res)



def _format_error(message: str) -> str:
    """Форматирует сообщение об ошибке."""
    return f"""<!-- FILE RELATIONS ERROR -->
<error>
  <message>{_escape_xml(message)}</message>
  <suggestion>Проверьте путь к файлу и убедитесь, что он существует в проекте.</suggestion>
</error>"""


def _escape_xml(text: str) -> str:
    """Escapes special characters for XML."""
    if not isinstance(text, str):
        return str(text)
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("\"", "&quot;").replace("'", "&apos;")