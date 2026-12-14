from __future__ import annotations
from app.utils.executable_resolver import resolve_executable
import sys

import logging
import shutil
import subprocess
import tempfile
import json
import os
import time
import re
from pathlib import Path
from typing import Optional, List, Dict, Tuple


from app.services.language_adapter import LanguageAdapter

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.services.virtual_fs import VirtualFileSystem


logger = logging.getLogger(__name__)


JS_TS_SOURCE_EXTS = ('.js', '.jsx', '.mjs', '.cjs', '.ts', '.tsx', '.mts', '.cts')
JS_TS_SKIP_DIRS = {'node_modules', 'dist', 'build', 'coverage', 'out', '.git'}


def _is_ts_source(name: str) -> bool:
    return str(name).endswith(JS_TS_SOURCE_EXTS)


def _is_skipped_rel(rel: str) -> bool:
    return any(
        p.startswith('.') or p in JS_TS_SKIP_DIRS
        for p in Path(str(rel).replace('\\', '/')).parts
    )


class JsTsAdapter(LanguageAdapter):
    """Adapter for JavaScript and TypeScript files."""
    
    def __init__(self, project_root: Optional[Path] = None, vfs: Optional['VirtualFileSystem'] = None, node_modules_bin_dir: Optional[Path] = None):
            """Initialize JS/TS adapter and check tool availability."""
            self.project_root = project_root
            self.vfs = vfs  # VFS reference for reading staged files
            self._node_available = shutil.which('node') is not None
            self._npm_available = shutil.which('npm') is not None
            self._eslint_available = shutil.which('eslint') is not None
            self._prettier_available = shutil.which('prettier') is not None
            self._ts_node_available = shutil.which('ts-node') is not None
            self._tsc_available = shutil.which('tsc') is not None

            # Initialize path attributes
            self._tsc_path: Optional[str] = None
            self._eslint_path: Optional[str] = None
            self._prettier_path: Optional[str] = None
            self._ts_node_path: Optional[str] = None

            # Determine local node_modules/.bin directory
            effective_root = node_modules_bin_dir or project_root
            self._node_modules_bin_dir = node_modules_bin_dir or (project_root / 'node_modules' / '.bin' if project_root else None)

            # Local tool resolution logic
            tools = [
                ('tsc', '_tsc_available', '_tsc_path'),
                ('eslint', '_eslint_available', '_eslint_path'),
                ('prettier', '_prettier_available', '_prettier_path'),
                ('ts-node', '_ts_node_available', '_ts_node_path'),
            ]

            for tool_name, available_attr, path_attr in tools:
                if getattr(self, available_attr):
                    # Already found globally — store resolved path
                    setattr(self, path_attr, resolve_executable(tool_name))
                else:
                    # Not found globally — check local node_modules/.bin
                    local_path = self._resolve_local_tool(tool_name)
                    if local_path:
                        setattr(self, available_attr, True)
                        setattr(self, path_attr, local_path)

            logger.debug(
                f"JsTsAdapter initialized: "
                f"node={self._node_available}, npm={self._npm_available}, "
                f"eslint={self._eslint_available} (path={self._eslint_path}), "
                f"prettier={self._prettier_available} (path={self._prettier_path}), "
                f"ts-node={self._ts_node_available} (path={self._ts_node_path}), "
                f"tsc={self._tsc_available} (path={self._tsc_path}), "
                f"vfs={'yes' if self.vfs else 'no'}, "
                f"node_modules_bin={self._node_modules_bin_dir}"
            )

    def _resolve_local_tool(self, tool_name: str) -> Optional[str]:
            """Resolve a tool's full path using multi-level fallback strategy.

            Checks local node_modules/.bin first, then falls back to global resolution.
            On Windows, checks .cmd wrapper before the extensionless binary.
            """
            if self._node_modules_bin_dir:
                if sys.platform == 'win32':
                    # Windows: check .cmd first to avoid WinError 193
                    tool_cmd = self._node_modules_bin_dir / f'{tool_name}.cmd'
                    try:
                        if tool_cmd.exists():
                            return str(tool_cmd)
                    except PermissionError:
                        pass
                    tool_path = self._node_modules_bin_dir / tool_name
                    try:
                        if tool_path.exists():
                            return str(tool_path)
                    except PermissionError:
                        pass
                else:
                    # Non-Windows: check extensionless first, then .cmd
                    tool_path = self._node_modules_bin_dir / tool_name
                    try:
                        if tool_path.exists():
                            return str(tool_path)
                    except PermissionError:
                        pass
                    tool_cmd = self._node_modules_bin_dir / f'{tool_name}.cmd'
                    try:
                        if tool_cmd.exists():
                            return str(tool_cmd)
                    except PermissionError:
                        pass

            # Global fallback
            global_path = resolve_executable(tool_name)
            if shutil.which(tool_name):
                return str(global_path)
            return None
    
    def _extract_imports_from_code(self, code: str) -> List[str]:
        """
        Extract relative import paths from JavaScript/TypeScript source code.
        
        Args:
            code: JS/TS source code
            
        Returns:
            List of relative import paths (e.g., ['../utils/helper', './config'])
        """
        imports = []
        
        # Match ES6 imports: import { foo } from './path' or import foo from "../path"
        es6_pattern = r'''import\s+(?:[\w{}\s,*]+\s+from\s+)?['"]([./][^'"]+)['"]'''
        imports.extend(re.findall(es6_pattern, code))
        
        # Match require statements: require('./path') or require("../path")
        require_pattern = r'''require\s*\(\s*['"]([./][^'"]+)['"]\s*\)'''
        imports.extend(re.findall(require_pattern, code))
        
        # Match dynamic imports: import('./path')
        dynamic_pattern = r'''import\s*\(\s*['"]([./][^'"]+)['"]\s*\)'''
        imports.extend(re.findall(dynamic_pattern, code))
        
        # Filter to only relative imports (starting with ./ or ../)
        return [imp for imp in imports if imp.startswith('./') or imp.startswith('../')]
    
    @staticmethod
    def _find_common_ancestor(paths: List[Path]) -> Optional[Path]:
        """
        Find the common ancestor directory of multiple paths.
        
        Args:
            paths: List of Path objects
            
        Returns:
            Common ancestor Path or None if no common ancestor
        """
        if not paths:
            return None
        
        if len(paths) == 1:
            return paths[0].parent
        
        # Convert all paths to absolute and get their parts
        abs_paths = [p.resolve() if not p.is_absolute() else p for p in paths]
        
        # Get parts of each path
        all_parts = [p.parts for p in abs_paths]
        
        # Find common prefix
        common_parts = []
        for parts_tuple in zip(*all_parts):
            if len(set(parts_tuple)) == 1:
                common_parts.append(parts_tuple[0])
            else:
                break
        
        if not common_parts:
            return None
        
        return Path(*common_parts)
    
    def _normalize_path_for_temp(self, code: str, file_path: str, effective_root: Optional[Path], all_paths: List[str]) -> Path:
        """
        Normalize file path for temporary directory, preserving JS/TS module structure.
        
        Uses semantic analysis (relative imports) and common ancestor detection as primary methods,
        falls back to directory name heuristics only as last resort.
        
        Args:
            code: JS/TS source code (used to analyze import structure)
            file_path: Original file path
            effective_root: Project root path (if available)
            all_paths: List of all file paths being processed (for common ancestor detection)
            
        Returns:
            Normalized relative path preserving module structure
        """
        rel_path = Path(file_path)
        
        # Priority 1: If path is already relative, use as-is
        if not rel_path.is_absolute():
            return rel_path
        
        # Priority 2: If we have project root, try to make relative
        if effective_root:
            try:
                return rel_path.relative_to(effective_root)
            except ValueError:
                pass  # Path is not under project root, continue to other methods
        
        # Priority 3: Find common ancestor of all files and make paths relative to it
        # This is the most reliable method for JS/TS as it preserves relative imports
        if len(all_paths) > 1:
            all_path_objects = [Path(p) for p in all_paths if Path(p).is_absolute()]
            if all_path_objects:
                common_ancestor = self._find_common_ancestor(all_path_objects)
                if common_ancestor:
                    try:
                        return rel_path.relative_to(common_ancestor)
                    except ValueError:
                        pass
        
        # Priority 4: Analyze import depth to determine how much path to preserve
        # If file has imports like '../../utils', we need at least 3 levels of path
        imports = self._extract_imports_from_code(code)
        max_depth = 1  # At minimum, preserve the file name
        for imp in imports:
            # Count how many levels up the import goes
            depth = imp.count('../') + 1
            max_depth = max(max_depth, depth + 1)  # +1 for the current directory
        
        parts = rel_path.parts
        if len(parts) > max_depth:
            return Path(*parts[-max_depth:])
        
        # Priority 5: Look for common JS/TS source directories
        # Only as fallback when other methods don't work
        known_dirs = ('src', 'lib', 'app', 'components', 'pages', 'modules', 'dist', 'build')
        for i, part in enumerate(parts):
            if part in known_dirs:
                return Path(*parts[i:])
        
        # Priority 6: Preserve last 4 parts to maintain reasonable structure
        return Path(*parts[-min(len(parts), 4):])
    
    def _read_file_content(self, file_path: Path, rel_path: str) -> Optional[str]:
        """
        Read file content, preferring VFS staged content over disk content.
        
        This ensures that when compiling JS/TS files together, we use the latest
        staged versions of ALL files, not just the ones explicitly passed to
        compile_check_with_deps.
        
        Args:
            file_path: Absolute path to the file on disk
            rel_path: Relative path from project root (for VFS lookup)
            
        Returns:
            File content as string, or None if file cannot be read
        """
        # Priority 1: Try VFS (includes staged changes)
        if self.vfs is not None:
            # Normalize path for VFS lookup (use forward slashes)
            vfs_path = rel_path.replace('\\', '/')
            content = self.vfs.read_file(vfs_path)
            if content is not None:
                logger.debug(f"Read {rel_path} from VFS (staged or original)")
                return content
        
        # Priority 2: Fall back to disk
        try:
            content = file_path.read_text(encoding='utf-8')
            logger.debug(f"Read {rel_path} from disk")
            return content
        except Exception as e:
            logger.warning(f"Could not read {file_path}: {e}")
            return None
    
    
    def get_language_name(self) -> str:
        """Return the language name."""
        return "javascript"
    
    def is_available(self) -> bool:
        """Check if the adapter is available."""
        return self._node_available
    
    def lint(self, code: str, file_path: str, fix: bool = False) -> Tuple[str, List[Dict]]:
                """
                Lint code using eslint.

                Args:
                    code: Source code to lint
                    file_path: Path to the file (for context)
                    fix: Whether to apply auto-fixes

                Returns:
                    Tuple of (fixed_code, issues_list)
                """
                fixed_code = code
                issues = []

                # Check if Node.js is available - this is required for JS/TS
                if not self._node_available:
                    logger.warning("node not available, returning error")
                    issues.append({
                        'line': 1,
                        'column': 1,
                        'message': 'Node.js runtime not available. Please install Node.js to validate JavaScript/TypeScript files.',
                        'severity': 'error',
                    })
                    return code, issues

                if not self._eslint_available:
                    logger.warning("eslint not available, adding warning")
                    issues.append({
                        'line': None,
                        'column': None,
                        'message': 'ESLint not available. Install eslint for detailed linting. Basic syntax check will be performed with node --check.',
                        'severity': 'warning',
                    })
                    # Continue without eslint - we can still do basic syntax check

                temp_dir = None
                try:
                    temp_dir = tempfile.mkdtemp()

                    # Write code to temp file using just the filename
                    temp_file = Path(temp_dir) / Path(file_path).name
                    temp_file.write_text(code, encoding='utf-8')

                    # Apply fixes if requested and eslint is available
                    if fix and self._eslint_available:
                        try:
                            result = subprocess.run(
                                [resolve_executable('eslint'), '--fix', str(temp_file)],
                                capture_output=True,
                                text=True,
                                timeout=30,
                            )
                            # Read back fixed code
                            fixed_code = temp_file.read_text(encoding='utf-8')
                        except subprocess.TimeoutExpired:
                            issues.append({
                                'line': None,
                                'column': None,
                                'message': 'eslint --fix timed out',
                                'severity': 'warning',
                            })
                        except Exception as e:
                            logger.warning(f"eslint --fix failed: {e}")

                    # Run eslint to get issues if available
                    if self._eslint_available:
                        try:
                            result = subprocess.run(
                                [resolve_executable('eslint'), '--format', 'json', str(temp_file)],
                                capture_output=True,
                                text=True,
                                timeout=30,
                            )

                            # Parse JSON output
                            if result.stdout.strip():
                                try:
                                    eslint_output = json.loads(result.stdout)
                                    if eslint_output and len(eslint_output) > 0:
                                        file_results = eslint_output[0]
                                        for msg in file_results.get('messages', []):
                                            issues.append({
                                                'line': msg.get('line'),
                                                'column': msg.get('column'),
                                                'message': msg.get('message', ''),
                                                'severity': 'error' if msg.get('severity', 2) == 2 else 'warning',
                                            })
                                except json.JSONDecodeError:
                                    logger.warning("Failed to parse eslint JSON output")
                                    # Parse stderr for errors
                                    if result.stderr:
                                        for line in result.stderr.split('\n'):
                                            if line.strip():
                                                issues.append({
                                                    'line': None,
                                                    'column': None,
                                                    'message': line.strip(),
                                                    'severity': 'error',
                                                })

                            # Check return code
                            if result.returncode != 0 and not any(i.get('severity') == 'error' for i in issues):
                                # eslint found issues but we didn't parse them
                                if result.stderr:
                                    issues.append({
                                        'line': None,
                                        'column': None,
                                        'message': f'eslint error: {result.stderr[:200]}',
                                        'severity': 'error',
                                    })

                        except subprocess.TimeoutExpired:
                            issues.append({
                                'line': None,
                                'column': None,
                                'message': 'eslint timed out',
                                'severity': 'error',
                            })
                        except Exception as e:
                            logger.warning(f"eslint check failed: {e}")
                            issues.append({
                                'line': None,
                                'column': None,
                                'message': f'eslint error: {e}',
                                'severity': 'warning',
                            })
                    else:
                        # Fallback to node --check for basic syntax validation (JS only)
                        if not file_path.endswith('.ts') and not file_path.endswith('.tsx'):
                            try:
                                result = subprocess.run(
                                    [resolve_executable('node'), '--check', str(temp_file)],
                                    capture_output=True,
                                    text=True,
                                    timeout=30,
                                )

                                if result.returncode != 0:
                                    # Parse node --check output for errors
                                    error_output = result.stderr or result.stdout
                                    if error_output:
                                        for line in error_output.split('\n'):
                                            if line.strip():
                                                issues.append({
                                                    'line': None,
                                                    'column': None,
                                                    'message': line.strip(),
                                                    'severity': 'error',
                                                })
                                    else:
                                        issues.append({
                                            'line': None,
                                            'column': None,
                                            'message': f'node --check failed with exit code {result.returncode}',
                                            'severity': 'error',
                                        })
                            except subprocess.TimeoutExpired:
                                issues.append({
                                    'line': None,
                                    'column': None,
                                    'message': 'node --check timed out',
                                    'severity': 'error',
                                })
                            except Exception as e:
                                logger.warning(f"node --check failed: {e}")
                                issues.append({
                                    'line': None,
                                    'column': None,
                                    'message': f'node --check error: {e}',
                                    'severity': 'error',
                                })
                        elif self._tsc_available:
                            try:
                                tsc_cmd = [self._tsc_path or resolve_executable('tsc'), '--noEmit', '--skipLibCheck']
                                if file_path.endswith('.tsx'):
                                    tsc_cmd.extend(['--jsx', 'react'])
                                tsc_cmd.append(str(temp_file))
                                result = subprocess.run(
                                    tsc_cmd,
                                    capture_output=True,
                                    text=True,
                                    timeout=30,
                                )
                                if result.returncode != 0:
                                    error_output = result.stderr or result.stdout
                                    if error_output:
                                        for line in error_output.split('\n'):
                                            if line.strip():
                                                issues.append({
                                                    'line': None,
                                                    'column': None,
                                                    'message': line.strip(),
                                                    'severity': 'error',
                                                })
                                    else:
                                        issues.append({
                                            'line': None,
                                            'column': None,
                                            'message': f'tsc failed with exit code {result.returncode}',
                                            'severity': 'error',
                                        })
                            except subprocess.TimeoutExpired:
                                issues.append({
                                    'line': None,
                                    'column': None,
                                    'message': 'tsc timed out',
                                    'severity': 'error',
                                })
                            except Exception as e:
                                logger.warning(f"tsc check failed: {e}")
                                issues.append({
                                    'line': None,
                                    'column': None,
                                    'message': f'tsc error: {e}',
                                    'severity': 'error',
                                })

                        else:
                            if shutil.which('npx'):
                                try:
                                    npx_bin = resolve_executable('npx')
                                    npx_cmd = [npx_bin, 'tsc', '--noEmit', '--skipLibCheck']
                                    if file_path.endswith('.tsx'):
                                        npx_cmd.extend(['--jsx', 'react'])
                                    npx_cmd.append(str(temp_file))
                                    result = subprocess.run(
                                        npx_cmd,
                                        capture_output=True,
                                        text=True,
                                        timeout=30,
                                    )
                                    if result.returncode != 0:
                                        error_output = result.stderr or result.stdout
                                        if error_output:
                                            for line in error_output.split('\n'):
                                                if line.strip():
                                                    issues.append({
                                                        'line': None,
                                                        'column': None,
                                                        'message': line.strip(),
                                                        'severity': 'error',
                                                    })
                                        else:
                                            issues.append({
                                                'line': None,
                                                'column': None,
                                                'message': f'npx tsc failed with exit code {result.returncode}',
                                                'severity': 'error',
                                            })
                                except subprocess.TimeoutExpired:
                                    issues.append({
                                        'line': None,
                                        'column': None,
                                        'message': 'npx tsc timed out',
                                        'severity': 'error',
                                    })
                                except Exception as e:
                                    logger.warning(f"npx tsc check failed: {e}")
                                    issues.append({
                                        'line': None,
                                        'column': None,
                                        'message': f'npx tsc error: {e}',
                                        'severity': 'error',
                                    })
                            else:
                                issues.append({
                                    'line': None,
                                    'column': None,
                                    'message': 'TypeScript compiler (tsc) not available. Install TypeScript: npm install -D typescript',
                                    'severity': 'warning',
                                })

                finally:
                    if temp_dir:
                        shutil.rmtree(temp_dir, ignore_errors=True)

                return fixed_code, issues

    
    def format_code(self, code: str, file_path: str) -> str:
            """
            Format code using prettier.

            Args:
                code: Source code to format
                file_path: Path to the file (for context)

            Returns:
                Formatted code
            """
            if not self._prettier_available:
                logger.warning("prettier not available, skipping format")
                return code

            try:
                result = subprocess.run(
                    [self._prettier_path or resolve_executable('prettier'), '--stdin-filepath', file_path],
                    input=code,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )

                if result.returncode == 0:
                    return result.stdout
                else:
                    logger.warning(f"prettier failed: {result.stderr}")
                    return code
            except Exception as e:
                logger.warning(f"prettier format failed: {e}")
                return code
    
    def compile_check(self, code: str, file_path: str, project_root: Optional[Path] = None) -> Dict:
            """Check JavaScript/TypeScript code compilation."""
            effective_root = project_root or self.project_root

            # Determine if we should use project root
            use_project_root = False
            cwd = None

            if effective_root:
                effective_root_path = Path(effective_root)
                package_json = effective_root_path / 'package.json'
                node_modules = effective_root_path / 'node_modules'

                if package_json.exists() or node_modules.exists():
                    use_project_root = True
                    cwd = str(effective_root_path)

            temp_dir = None
            try:
                temp_dir = tempfile.mkdtemp(prefix='js_check_')

                # Determine file extension
                if file_path.endswith('.ts'):
                    ext = '.ts'
                    is_typescript = True
                elif file_path.endswith('.tsx'):
                    ext = '.tsx'
                    is_typescript = True
                else:
                    ext = '.js'
                    is_typescript = False

                temp_file = Path(temp_dir) / f"temp_check{ext}"
                temp_file.write_text(code, encoding='utf-8')

                # Use TypeScript compiler if available and file is TypeScript
                if is_typescript and self._tsc_available:
                    tsc_bin = self._tsc_path or resolve_executable('tsc')
                    cmd = [tsc_bin, '--noEmit', '--skipLibCheck']
                    if file_path.endswith('.tsx'):
                        cmd.extend(['--jsx', 'react'])
                    cmd.append(str(temp_file))
                    result = subprocess.run(
                        cmd,
                        capture_output=True,
                        text=True,
                        encoding='utf-8',
                        errors='replace',
                        timeout=30,
                        cwd=cwd,
                    )
                    return {
                        'success': result.returncode == 0,
                        'stderr': result.stderr,
                        'stdout': result.stdout,
                        'exit_code': result.returncode,
                    }

# Fallback for TypeScript when tsc is not available: try npx tsc
                if is_typescript and not self._tsc_available:
                    if shutil.which('npx'):
                        npx_bin = resolve_executable('npx')
                        npx_cmd = [npx_bin, 'tsc', '--noEmit', '--skipLibCheck']
                        if file_path.endswith('.tsx'):
                            npx_cmd.extend(['--jsx', 'react'])
                        npx_cmd.append(str(temp_file))
                        try:
                            result = subprocess.run(
                                npx_cmd,
                                capture_output=True,
                                text=True,
                                encoding='utf-8',
                                errors='replace',
                                timeout=30,
                                cwd=cwd,
                            )
                            return {
                                'success': result.returncode == 0,
                                'stderr': result.stderr,
                                'stdout': result.stdout,
                                'exit_code': result.returncode,
                            }
                        except subprocess.TimeoutExpired:
                            return {
                                'success': False,
                                'stderr': 'Compilation timed out',
                                'exit_code': -1,
                                'error_kind': 'environment',
                            }
                        except Exception as e:
                            return {
                                'success': False,
                                'stderr': str(e),
                                'exit_code': -1,
                                'error_kind': 'environment',
                            }
                    else:
                        return {
                            'success': False,
                            'stderr': 'TypeScript compiler (tsc) not available. Install TypeScript: npm install -D typescript',
                            'exit_code': -1,
                            'error_kind': 'environment',
                        }

                # Use Node.js for basic syntax check (JavaScript only)
                if not is_typescript and self._node_available:
                    result = subprocess.run(
                        [resolve_executable('node'), '--check', str(temp_file)],
                        capture_output=True,
                        text=True,
                        encoding='utf-8',
                        errors='replace',
                        timeout=30,
                        cwd=cwd,
                    )

                    return {
                        'success': result.returncode == 0,
                        'stderr': result.stderr,
                        'stdout': result.stdout,
                        'exit_code': result.returncode,
                    }
# if self._node_available:
                #     result = subprocess.run(
                #         [resolve_executable('node'), '--check', str(temp_file)],
                #         capture_output=True,
                #         text=True,
                #         encoding='utf-8',
                #         errors='replace',
                #         timeout=30,
                #         cwd=cwd,
                #     )
                #
                #     return {
                #         'success': result.returncode == 0,
                #         'stderr': result.stderr,
                #         'stdout': result.stdout,
                #         'exit_code': result.returncode,
                #     }

                return {
                    'success': False,
                    'stderr': 'No JavaScript/TypeScript compiler available',
                    'exit_code': -1,
                    'error_kind': 'environment',
                }

            except subprocess.TimeoutExpired:
                return {
                    'success': False,
                    'stderr': 'Compilation timed out',
                    'exit_code': -1,
                    'error_kind': 'environment',
                }
            except Exception as e:
                return {
                    'success': False,
                    'stderr': str(e),
                    'exit_code': -1,
                    'error_kind': 'environment',
                }
            finally:
                if temp_dir and Path(temp_dir).exists():
                    shutil.rmtree(temp_dir, ignore_errors=True)
                
    def compile_check_with_deps(self, files: List[Tuple[str, str]], project_root: Optional[Path] = None) -> Dict:
                """
                Check JavaScript/TypeScript code compilation for multiple files together.
                TypeScript files are compiled together with tsc, JavaScript files are checked individually.

                CRITICAL: For JS/TS projects, we must include ALL project source files,
                ...
                """
                if not files:
                    return {
                        'success': True,
                        'results': [],
                        'stderr': '',
                        'stdout': '',
                        'exit_code': 0,
                    }

                # [НОВОЕ] Перехватываем .tsx и .jsx файлы для отдельной проверки
                # Единый путь для всего JS/TS-семейства: .ts/.tsx/.mts/.cts/.js/.jsx/.mjs/.cjs
                return self._compile_js_ts_unified(files, project_root)

                effective_root = project_root or self.project_root
                temp_dir = None
                _orig_tsc_path = self._tsc_path

                try:
                    temp_dir = tempfile.mkdtemp(prefix='js_ts_check_deps_')
                    

                    # Build a map of staged files with MULTIPLE path formats for robust lookup
                    staged_files_map: Dict[str, str] = {}
                    staged_paths_normalized: set = set()

                    for code, file_path in files:
                        staged_files_map[file_path] = code
                        forward_slash_path = file_path.replace('\\', '/')
                        staged_files_map[forward_slash_path] = code
                        back_slash_path = file_path.replace('/', '\\')
                        staged_files_map[back_slash_path] = code
                        normalized_path = str(Path(file_path)).replace('\\', '/')
                        staged_files_map[normalized_path] = code
                        staged_paths_normalized.add(forward_slash_path)
                        staged_paths_normalized.add(normalized_path)

                    # Separate TypeScript and JavaScript files from staged files
                    ts_staged_files = []
                    js_staged_files = []

                    for code, file_path in files:
                        if file_path.endswith('.ts') or file_path.endswith('.tsx'):
                            ts_staged_files.append((code, file_path))
                        else:
                            js_staged_files.append((code, file_path))

                    # ================================================================
                    # STEP 1: Copy ALL JS/TS files from project to temp directory
                    # ================================================================
                    all_ts_files_in_temp = []
                    all_js_files_in_temp = []
                    processed_rel_paths: set = set()

                    if effective_root and Path(effective_root).exists():
                        for source_file in Path(effective_root).rglob('*'):
                            if not (source_file.suffix in ('.js', '.jsx', '.ts', '.tsx')):
                                continue

                            try:
                                rel_path = source_file.relative_to(effective_root)
                                rel_path_str = str(rel_path).replace('\\', '/')

                                parts = rel_path.parts
                                if any(p.startswith('.') or p in ('node_modules', 'dist', 'build', 'coverage') for p in parts):
                                    continue

                                processed_rel_paths.add(rel_path_str)
                                content = None

                                if rel_path_str in staged_files_map:
                                    content = staged_files_map[rel_path_str]
                                elif str(rel_path) in staged_files_map:
                                    content = staged_files_map[str(rel_path)]
                                elif rel_path_str in staged_paths_normalized:
                                    content = staged_files_map.get(rel_path_str)
                                else:
                                    content = self._read_file_content(source_file, rel_path_str)

                                if content is None:
                                    continue

                                temp_file = Path(temp_dir) / rel_path
                                temp_file.parent.mkdir(parents=True, exist_ok=True)
                                temp_file.write_text(content, encoding='utf-8')

                                if source_file.suffix in ('.ts', '.tsx'):
                                    all_ts_files_in_temp.append(str(temp_file))
                                else:
                                    all_js_files_in_temp.append(str(temp_file))

                            except ValueError:
                                continue
                            except Exception as e:
                                logger.warning(f"Error processing {source_file}: {e}")
                                continue

                        # [TSX FIX] Читаем tsconfig*.json и jsconfig.json из VFS (самые свежие), 
                        # если их там нет — берем с диска.
                        cfg_files_to_copy = set()
                        
                        # 1. Собираем имена конфигов, которые есть на диске
                        for cfg_file in Path(effective_root).glob('tsconfig*.json'):
                            cfg_files_to_copy.add(cfg_file.name)
                        if (Path(effective_root) / 'jsconfig.json').exists():
                            cfg_files_to_copy.add('jsconfig.json')
                            
                        # 2. Проверяем, нет ли ИИ-созданных или измененных конфигов в VFS
                        if self.vfs is not None:
                            for staged_file in self.vfs.get_staged_files():
                                if staged_file.startswith('tsconfig') and staged_file.endswith('.json'):
                                    cfg_files_to_copy.add(staged_file)
                                elif staged_file == 'jsconfig.json':
                                    cfg_files_to_copy.add(staged_file)
                                    
                        # 3. Читаем и записываем во временную папку
                        for cfg_name in cfg_files_to_copy:
                            content = None
                            if self.vfs is not None:
                                content = self.vfs.read_file(cfg_name)
                            
                            if content is not None:
                                (Path(temp_dir) / cfg_name).write_text(content, encoding='utf-8')
                            else:
                                # Фолбэк: если VFS вернул None, пробуем скопировать с диска
                                disk_path = Path(effective_root) / cfg_name
                                if disk_path.exists():
                                    try:
                                        shutil.copy(str(disk_path), str(Path(temp_dir) / cfg_name))
                                    except Exception as e:
                                        logger.warning(f"Could not copy {cfg_name}: {e}")                        
                        jsconfig_path = Path(effective_root) / 'jsconfig.json'
                        if jsconfig_path.exists():
                            try:
                                shutil.copy(str(jsconfig_path), str(Path(temp_dir) / 'jsconfig.json'))
                            except Exception as e:
                                logger.warning(f"Could not copy jsconfig.json: {e}")

                        package_json_copied = False                        
                        
                        package_json_path = Path(effective_root) / 'package.json'
                        package_json_content = None
                        if self.vfs is not None:
                            package_json_content = self.vfs.read_file('package.json')

                        if package_json_content is not None:
                            temp_package_json = Path(temp_dir) / 'package.json'
                            temp_package_json.write_text(package_json_content, encoding='utf-8')
                            package_json_copied = True
                        elif package_json_path.exists():
                            shutil.copy(str(package_json_path), str(Path(temp_dir) / 'package.json'))
                            package_json_copied = True

                        package_lock_path = Path(effective_root) / 'package-lock.json'
                        if package_lock_path.exists():
                            shutil.copy(str(package_lock_path), str(Path(temp_dir) / 'package-lock.json'))

                        # Link node_modules via junction (Windows) / symlink (POSIX)
                        node_modules_src = Path(effective_root) / 'node_modules'
                        node_modules_dst = Path(temp_dir) / 'node_modules'
                        _nm_linked = False
                        if node_modules_dst.exists():
                            _nm_linked = True
                        elif node_modules_src.exists():
                            try:
                                _nm_linked = self._link_node_modules(
                                    temp_dir, Path(effective_root)
                                )
                            except Exception as e:
                                logger.debug(f"Could not link node_modules: {e}")
                                _nm_linked = False

                        npm_available = shutil.which('npm') is not None
                        _typescript_present = (
                            Path(temp_dir) / 'node_modules' / 'typescript'
                        ).is_dir()
                        _need_npm_install = (not _nm_linked) or (not _typescript_present)
                        if package_json_copied and npm_available and _need_npm_install:
                            try:
                                npm_cmd = [resolve_executable('npm'), 'ci', '--ignore-scripts', '--no-audit', '--no-fund'] \
                                    if (Path(temp_dir) / 'package-lock.json').exists() \
                                    else [resolve_executable('npm'), 'install', '--ignore-scripts', '--no-audit', '--no-fund']

                                subprocess.run(
                                    npm_cmd,
                                    capture_output=True,
                                    text=True,
                                    encoding='utf-8',
                                    errors='replace',
                                    timeout=120,
                                    cwd=temp_dir,
                                )
                            except Exception as e:
                                logger.warning(f"Error running npm install: {e}")

                        # Local tsc discovery for THIS RUN ONLY: never leave
                        # self._tsc_path pointing inside temp_dir.
                        if package_json_copied:
                            try:
                                if (
                                    Path(temp_dir) / 'node_modules' / 'typescript' / 'lib' / 'tsc.js'
                                ).is_file():
                                    self._tsc_available = True
                                    logger.debug(
                                        "Found local TypeScript in temp directory "
                                        "(will launch via node tsc.js)"
                                    )
                            except Exception:
                                pass

                    # ================================================================
                    # STEP 1.5: Include VFS-staged JS/TS files that don't exist on disk
                    # ================================================================
                    if self.vfs is not None:
                        try:
                            affected_files = self.vfs.get_staged_files()
                            for vfs_rel_path in affected_files:
                                if not any(vfs_rel_path.endswith(ext) for ext in ('.js', '.jsx', '.ts', '.tsx')):
                                    continue

                                vfs_path_normalized = vfs_rel_path.replace('\\', '/')
                                if vfs_path_normalized in processed_rel_paths:
                                    continue


                                parts = Path(vfs_rel_path).parts
                                if any(p.startswith('.') or p in ('node_modules', 'dist', 'build', 'coverage') for p in parts):
                                    continue

                                content = None
                                if vfs_path_normalized in staged_files_map:
                                    content = staged_files_map[vfs_path_normalized]
                                else:
                                    content = self.vfs.read_file(vfs_rel_path)

                                if content is None:
                                    continue

                                temp_file = Path(temp_dir) / vfs_rel_path
                                temp_file.parent.mkdir(parents=True, exist_ok=True)
                                temp_file.write_text(content, encoding='utf-8')

                                if vfs_rel_path.endswith('.ts') or vfs_rel_path.endswith('.tsx'):
                                    all_ts_files_in_temp.append(str(temp_file))
                                else:
                                    all_js_files_in_temp.append(str(temp_file))

                                processed_rel_paths.add(vfs_path_normalized)
                        except Exception as e:
                            logger.warning(f"Error scanning VFS for additional JS/TS files: {e}")

                    # ================================================================
                    # STEP 2: Write any staged files that don't exist in project yet
                    # ================================================================
                    all_paths = [file_path for _, file_path in files]
                    for code, file_path in files:
                        # Строго вычисляем относительный путь, чтобы не сломать baseUrl и path aliases
                        rel_path = None
                        if effective_root:
                            try:
                                # resolve() критически важен для Windows: он нормализует слэши и регистр
                                abs_file_path = Path(file_path).resolve()
                                rel_path = abs_file_path.relative_to(Path(effective_root).resolve())
                            except (ValueError, RuntimeError, OSError):
                                pass # Если путь не внутри effective_root, падаем в фолбэк
                        
                        if rel_path is None and not Path(file_path).is_absolute():
                            rel_path = Path(file_path)
                        
                        if rel_path is None:
                            # Фолбэк на старую эвристику, только если ничего не помогло
                            rel_path = self._normalize_path_for_temp(code, file_path, effective_root, all_paths)
                        
                        rel_path_str = str(rel_path).replace('\\', '/')
                        if rel_path_str in processed_rel_paths:
                            continue
                        
                        temp_file = Path(temp_dir) / rel_path
                        if not temp_file.exists():
                            temp_file.parent.mkdir(parents=True, exist_ok=True)
                            temp_file.write_text(code, encoding='utf-8')

                            if file_path.endswith('.ts') or file_path.endswith('.tsx'):
                                all_ts_files_in_temp.append(str(temp_file))
                            else:
                                all_js_files_in_temp.append(str(temp_file))
                            processed_rel_paths.add(rel_path_str)

                    # ================================================================
                    # STEP 3: Compile all JS/TS/JSX/TSX files together using tsc
                    # Architectural concept: Compile all files together to resolve 
                    # cross-file imports and ensure they compile successfully.
                    # ================================================================
                    individual_results = []
                    all_js_ts_files = all_ts_files_in_temp + all_js_files_in_temp
                    all_staged_js_ts = ts_staged_files + js_staged_files
                    
                    if all_js_ts_files:
                        base = self._resolve_tsc_invocation(temp_dir)
                        cmd: List[str] = []
                        launch_ok = bool(base)
                        if launch_ok:
                            cmd = list(base)

                        if launch_ok:
                            cmd.extend(['--noEmit', '--skipLibCheck'])

                            tsconfig_exists = (Path(temp_dir) / 'tsconfig.json').exists()
                            jsconfig_exists = (Path(temp_dir) / 'jsconfig.json').exists()

                            if tsconfig_exists:
                                cmd.extend(['-p', 'tsconfig.json'])
                            elif jsconfig_exists:
                                cmd.extend(['-p', 'jsconfig.json'])
                            else:
                                # Generate tsconfig.json so argv length is
                                # independent of project size.
                                try:
                                    _has_react = any(
                                        f.endswith(('.tsx', '.jsx')) for f in all_js_ts_files
                                    )
                                    _co = {
                                        'noEmit': True,
                                        'skipLibCheck': True,
                                        'allowJs': True,
                                        'esModuleInterop': True,
                                    }
                                    if _has_react:
                                        _co['jsx'] = 'react-jsx'
                                    _include: List[str] = []
                                    for _f in all_js_ts_files:
                                        try:
                                            _rel = Path(_f).relative_to(temp_dir)
                                            _include.append(str(_rel).replace('\\', '/'))
                                        except Exception:
                                            _include.append(Path(_f).name)
                                    _tsconfig = {
                                        'compilerOptions': _co,
                                        'include': _include or ['./'],
                                    }
                                    (Path(temp_dir) / 'tsconfig.json').write_text(
                                        json.dumps(_tsconfig, indent=2), encoding='utf-8'
                                    )
                                    cmd.extend(['-p', 'tsconfig.json'])
                                except Exception as _cfg_err:
                                    logger.debug(
                                        f"tsconfig fallback generation failed: {_cfg_err}"
                                    )
                                    if any(
                                        f.endswith(('.tsx', '.jsx')) for f in all_js_ts_files
                                    ):
                                        cmd.extend(['--jsx', 'react'])
                                    cmd.append('--allowJs')
                                    cmd.extend(all_js_ts_files)

                            try:
                                result = subprocess.run(
                                    cmd,
                                    capture_output=True,
                                    text=True,
                                    encoding='utf-8',
                                    errors='replace',
                                    timeout=60,
                                    cwd=temp_dir,
                                )
                                combined_stderr = (
                                    (result.stderr + "\n" + result.stdout).strip()
                                    if result.returncode != 0 else ''
                                )
                                _has_ts_diag = bool(
                                    re.search(r'error\s+TS\d+', combined_stderr, re.I)
                                )
                                _file_kind = None
                                if _has_ts_diag:
                                    _file_kind = (
                                        'environment'
                                        if self._is_config_only_ts_failure(combined_stderr)
                                        else 'type_error'
                                    )
                                for code, file_path in all_staged_js_ts:
                                    _entry = {
                                        'file_path': file_path,
                                        'success': result.returncode == 0,
                                        'stderr': combined_stderr,
                                        'stdout': result.stdout,
                                        'exit_code': result.returncode,
                                    }
                                    if _file_kind:
                                        _entry['error_kind'] = _file_kind
                                    individual_results.append(_entry)
                            except subprocess.TimeoutExpired:
                                for code, file_path in all_staged_js_ts:
                                    individual_results.append({
                                        'file_path': file_path,
                                        'success': False,
                                        'stderr': 'tsc compilation timed out',
                                        'stdout': '',
                                        'exit_code': -1,
                                        'error_kind': 'environment',
                                    })
                            except Exception as e:
                                for code, file_path in all_staged_js_ts:
                                    individual_results.append({
                                        'file_path': file_path,
                                        'success': False,
                                        'stderr': f'tsc compilation failed: {e}',
                                        'stdout': '',
                                        'exit_code': -1,
                                        'error_kind': 'environment',
                                    })
                        else:
                            # No valid launcher — environment failure, no process spawned.
                            _env_msg = (
                                'TypeScript compiler not found. '
                                'Please install Node.js and TypeScript '
                                '(npm install -D typescript).'
                            )
                            _node_bin = (
                                resolve_executable('node')
                                if shutil.which('node') else None
                            )
                            for code, file_path in all_staged_js_ts:
                                if not file_path.endswith('.js'):
                                    individual_results.append({
                                        'file_path': file_path,
                                        'success': False,
                                        'stderr': _env_msg,
                                        'stdout': '',
                                        'exit_code': -1,
                                        'error_kind': 'environment',
                                    })
                                    continue
                                target_file = None
                                try:
                                    _fp_basename = Path(file_path).name
                                    for _cand in all_js_files_in_temp:
                                        try:
                                            if file_path in _cand or (
                                                _fp_basename and _cand.endswith(_fp_basename)
                                            ):
                                                target_file = _cand
                                                break
                                        except Exception:
                                            continue
                                except Exception:
                                    target_file = None
                                if (not target_file) or (not _node_bin):
                                    individual_results.append({
                                        'file_path': file_path,
                                        'success': False,
                                        'stderr': _env_msg,
                                        'stdout': '',
                                        'exit_code': -1,
                                        'error_kind': 'environment',
                                    })
                                    continue
                                try:
                                    _nr = subprocess.run(
                                        [_node_bin, '--check', target_file],
                                        capture_output=True,
                                        text=True,
                                        encoding='utf-8',
                                        errors='replace',
                                        timeout=30,
                                        cwd=temp_dir,
                                    )
                                    _nr_stderr = _nr.stderr or ''
                                    _nr_stdout = _nr.stdout or ''
                                    if _nr.returncode == 0:
                                        individual_results.append({
                                            'file_path': file_path,
                                            'success': True,
                                            'stderr': '',
                                            'stdout': _nr_stdout,
                                            'exit_code': _nr.returncode,
                                        })
                                    else:
                                        individual_results.append({
                                            'file_path': file_path,
                                            'success': False,
                                            'stderr': _nr_stderr,
                                            'stdout': _nr_stdout,
                                            'exit_code': _nr.returncode,
                                            'error_kind': 'type_error',
                                        })
                                except subprocess.TimeoutExpired:
                                    individual_results.append({
                                        'file_path': file_path,
                                        'success': False,
                                        'stderr': (
                                            f'node --check timed out for {file_path}'
                                        ),
                                        'stdout': '',
                                        'exit_code': -1,
                                        'error_kind': 'environment',
                                    })
                                except Exception as _node_err:
                                    individual_results.append({
                                        'file_path': file_path,
                                        'success': False,
                                        'stderr': (
                                            f'node --check failed for {file_path}: '
                                            f'{_node_err}'
                                        ),
                                        'stdout': '',
                                        'exit_code': -1,
                                        'error_kind': 'environment',
                                    })

                    overall_success = all(
                        r['success'] for r in individual_results
                    ) if individual_results else True
                    _any_env = any(
                        r.get('error_kind') == 'environment'
                        for r in individual_results
                    )
                    _top = {
                        'success': overall_success,
                        'results': individual_results,
                        'stderr': '',
                        'stdout': '',
                        'exit_code': 0 if overall_success else 1,
                    }
                    if _any_env:
                        _top['error_kind'] = 'environment'
                    return _top

                except subprocess.TimeoutExpired:
                    return {
                        'success': False,
                        'results': [{'file_path': fp, 'success': False, 'stderr': 'Compilation timed out', 'exit_code': -1, 'error_kind': 'environment'} for _, fp in files],
                        'stderr': 'Compilation timed out', 'stdout': '', 'exit_code': -1,
                        'error_kind': 'environment',
                    }
                except Exception as e:
                    logger.error(f"JS/TS compilation error: {e}", exc_info=True)
                    return {
                        'success': False,
                        'results': [{'file_path': fp, 'success': False, 'stderr': str(e), 'exit_code': -1, 'error_kind': 'environment'} for _, fp in files],
                        'stderr': str(e), 'stdout': '', 'exit_code': -1,
                        'error_kind': 'environment',
                    }
                finally:
                    self._tsc_path = _orig_tsc_path
                    if temp_dir and Path(temp_dir).exists():
                        shutil.rmtree(temp_dir, ignore_errors=True)
                        
    def _link_node_modules(self, temp_dir: str, project_root: Path) -> bool:
        """Создает символическую ссылку или junction для node_modules."""
        node_modules_src = Path(project_root) / 'node_modules'
        node_modules_dst = Path(temp_dir) / 'node_modules'
        
        if not node_modules_src.exists():
            return False
            
        if node_modules_dst.exists():
            return True
            
        try:
            if sys.platform == 'win32':
                # Windows: используем junction (не требует прав администратора)
                subprocess.run(
                    ['cmd', '/c', 'mklink', '/J', str(node_modules_dst), str(node_modules_src)],
                    check=True,
                    capture_output=True
                )
            else:
                os.symlink(node_modules_src, node_modules_dst)
            return True
        except Exception as e:
            logger.warning(f"Failed to link node_modules: {e}")
            return False

    def _resolve_tsc_invocation(self, temp_dir: str) -> Optional[List[str]]:
        """Resolve a node-based argv for launching tsc (never a .cmd/shim).

        Candidates for ``tsc.js`` are checked in order:
        ``<temp_dir>/node_modules/typescript/lib/tsc.js``, the project root
        equivalent, a sibling derived from ``self._tsc_path`` when inside a
        ``node_modules`` tree, a global ``../node_modules/typescript/lib/tsc.js``
        adjacent to ``shutil.which('node')``, then ``%APPDATA%/npm/...``.
        Additional path-only candidates are then derived from ``self._tsc_path``
        without ever executing it: a ``.cmd``/shim located in an npm global
        prefix yields ``<parent>/node_modules/typescript/lib/tsc.js`` and a
        launcher located inside ``node_modules/.bin`` yields
        ``<parent>/../typescript/lib/tsc.js``.
        Returns ``[node_exe, tsc_js]`` for the first valid candidate, else
        ``None``. Never mutates ``self._tsc_path`` and never raises.
        """
        try:
            node_exe = shutil.which('node')
            if not node_exe:
                return None
            try:
                if not Path(node_exe).is_file():
                    return None
            except Exception:
                return None

            candidates: List[Path] = []
            try:
                candidates.append(
                    Path(temp_dir) / 'node_modules' / 'typescript' / 'lib' / 'tsc.js'
                )
            except Exception:
                pass
            try:
                if self.project_root:
                    candidates.append(
                        Path(self.project_root) / 'node_modules' / 'typescript' / 'lib' / 'tsc.js'
                    )
            except Exception:
                pass
            try:
                if self._tsc_path:
                    tsc_p = Path(self._tsc_path)
                    parts = tsc_p.parts
                    if 'node_modules' in parts:
                        nm_idx = parts.index('node_modules')
                        nm_root = Path(*parts[: nm_idx + 1])
                        candidates.append(nm_root / 'typescript' / 'lib' / 'tsc.js')
            except Exception:
                pass
            try:
                candidates.append(
                    Path(node_exe).parent / '..' / 'node_modules' / 'typescript' / 'lib' / 'tsc.js'
                )
            except Exception:
                pass
            try:
                appdata = os.environ.get('APPDATA')
                if appdata:
                    candidates.append(
                        Path(appdata) / 'npm' / 'node_modules' / 'typescript' / 'lib' / 'tsc.js'
                    )
            except Exception:
                pass

            # Additional path-only candidates derived from self._tsc_path.
            # Appended AFTER the existing sources so global TypeScript stays
            # reachable through node even when %APPDATA% is unset or node is
            # installed elsewhere. All derivation is path-only and never
            # invokes the launcher.
            try:
                if self._tsc_path:
                    tsc_p = Path(self._tsc_path)
                    parts = tsc_p.parts
                    # A .cmd / shim located in an npm global prefix.
                    try:
                        if parts and parts[-1].lower().endswith(('.cmd', '.bat', '.exe')):
                            candidates.append(
                                tsc_p.parent / 'node_modules' / 'typescript' / 'lib' / 'tsc.js'
                            )
                    except Exception:
                        pass
                    # A launcher located inside node_modules/.bin.
                    try:
                        bin_parent = tsc_p.parent
                        if bin_parent.name == '.bin':
                            candidates.append(
                                bin_parent / '..' / 'typescript' / 'lib' / 'tsc.js'
                            )
                        elif len(parts) >= 2 and parts[-2] == '.bin':
                            candidates.append(
                                bin_parent / '..' / 'typescript' / 'lib' / 'tsc.js'
                            )
                    except Exception:
                        pass
            except Exception:
                pass

            for cand in candidates:
                try:
                    if cand.is_file():
                        return [node_exe, str(cand)]
                except Exception:
                    continue
            return None
        except Exception as exc:
            logger.debug(f"_resolve_tsc_invocation error: {exc}")
            return None

    @staticmethod
    def _is_config_only_ts_failure(text: str) -> bool:
        """Return True when every TS diagnostic is a config/tooling option error.

        TypeScript 7 reports removed/invalid compiler options as
        ``error TS5108`` / ``error TS5102`` or ``Option ... has been removed``.
        These are tooling configuration failures rather than source type
        errors. Returns False when a real source diagnostic is present or when
        no TS diagnostic exists.

        Args:
            text: Combined compiler output (stderr + stdout).

        Returns:
            ``True`` only when all present TS diagnostics are config/tooling.
        """
        try:
            if not isinstance(text, str) or not text:
                return False
            lines = [
                line for line in text.splitlines()
                if re.search(r'error\s+TS\d+', line, re.I)
            ]
            if not lines:
                return False
            for line in lines:
                lowered = line.lower()
                is_cfg = (
                    'ts5108' in lowered
                    or 'ts5102' in lowered
                    or bool(re.search(
                        r"option\s+'[^']+'\s+has\s+been\s+(?:removed|deprecated)",
                        lowered,
                    ))
                    or 'unknown compiler option' in lowered
                    or bool(re.search(r'tsconfig(?:\.\w+)?\.json\s*\(', lowered))
                )
                if not is_cfg:
                    return False
            return True
        except Exception:
            return False


    def _mirror_project_for_ts(self, effective_root: Optional[Path], temp_dir: str) -> List[str]:
        """Полное зеркало проекта + VFS-оверлей. Копируются ВСЕ файлы, а не только код.

        Это убирает ложные TS2307 на .cts/.mts/.cjs/.mjs, .json (resolveJsonModule),
        css/svg-импорты, а также ломает не резолв package.json exports/type и
        tsconfig extends-цепочки.
        """
        written: List[str] = []
        seen: set = set()
        root = Path(effective_root) if effective_root else None

        if root and root.exists():
            for src in root.rglob('*'):
                if not src.is_file():
                    continue
                try:
                    rel = src.relative_to(root)
                except ValueError:
                    continue
                rel_str = str(rel).replace('\\', '/')
                if _is_skipped_rel(rel_str):
                    continue
                content = None
                if self.vfs is not None:
                    content = self.vfs.read_file(rel_str)   # staged deletion -> None
                if content is None:
                    try:
                        content = src.read_text(encoding='utf-8', errors='replace')
                    except Exception:
                        continue
                try:
                    dst = Path(temp_dir) / rel
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    dst.write_text(content, encoding='utf-8')
                except Exception:
                    continue
                seen.add(rel_str)
                if _is_ts_source(rel_str):
                    written.append(rel_str)

        if self.vfs is not None:
            try:
                staged = self.vfs.get_staged_files()
            except Exception:
                staged = []
            for rel_str in staged:
                rel_str = str(rel_str).replace('\\', '/')
                if rel_str in seen or _is_skipped_rel(rel_str):
                    continue
                content = self.vfs.read_file(rel_str)
                if content is None:
                    continue
                try:
                    dst = Path(temp_dir) / rel_str
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    dst.write_text(content, encoding='utf-8')
                except Exception:
                    continue
                seen.add(rel_str)
                if _is_ts_source(rel_str):
                    written.append(rel_str)
        return written

    def _link_available_node_modules(self, effective_root: Optional[Path], temp_dir: str) -> None:
        """Линкует node_modules и корня, и вложенных workspace (frontend/, packages/*)."""
        if not effective_root:
            return
        root = Path(effective_root)
        candidates = [root]
        try:
            for child in root.iterdir():
                if child.is_dir() and not child.name.startswith('.') and child.name not in JS_TS_SKIP_DIRS:
                    candidates.append(child)
                    for grand in child.iterdir():
                        if grand.is_dir() and not grand.name.startswith('.') and grand.name not in JS_TS_SKIP_DIRS:
                            candidates.append(grand)
        except Exception:
            pass
        for base in candidates:
            nm = base / 'node_modules'
            try:
                if not nm.is_dir():
                    continue
                rel = base.relative_to(root)
            except Exception:
                continue
            dst_root = Path(temp_dir) / rel
            try:
                dst_root.mkdir(parents=True, exist_ok=True)
            except Exception:
                continue
            if (dst_root / 'node_modules').exists():
                continue
            try:
                self._link_node_modules(str(dst_root), base)
            except Exception as e:
                logger.debug(f"node_modules link skipped for {base}: {e}")

    def _find_tsc_for_workspace(self, temp_dir: str, cfg_root: Path,
                                effective_root: Optional[Path]) -> Optional[List[str]]:
        """Ищет tsc.js в workspace и выше, затем глобально."""
        candidates: List[Path] = []
        try:
            cur = Path(cfg_root)
            stop = Path(effective_root) if effective_root else None
            for _ in range(8):
                candidates.append(cur / 'node_modules' / 'typescript' / 'lib' / 'tsc.js')
                if stop is not None and cur == stop:
                    break
                if cur.parent == cur:
                    break
                cur = cur.parent
        except Exception:
            pass
        node_exe = shutil.which('node')
        for cand in candidates:
            try:
                if cand.is_file() and node_exe:
                    return [node_exe, str(cand)]
            except Exception:
                continue
        return self._resolve_tsc_invocation(temp_dir)

    def _compile_js_ts_unified(self, files: List[Tuple[str, str]],
                               project_root: Optional[Path] = None) -> Dict:
        """Единая проверка всего JS/TS-семейства.

        Конфиг проекта НЕ переписывается (кроме noEmit/skipLibCheck/pretty):
        baseUrl, paths, include, exclude, jsx, allowJs остаются как в проекте.
        diagnostics атрибутируются по реальному пути; всё найденное = ошибка.
        """
        if not files:
            return {'success': True, 'results': [], 'stderr': '', 'stdout': '', 'exit_code': 0}

        effective_root = Path(project_root or self.project_root) if (project_root or self.project_root) else None
        temp_dir = tempfile.mkdtemp(prefix='js_ts_unified_')
        try:
            written = self._mirror_project_for_ts(effective_root, temp_dir)

            req_rel: Dict[str, str] = {}
            for code, fp in files:
                rel = None
                if effective_root:
                    try:
                        rel = Path(fp).resolve().relative_to(effective_root.resolve())
                    except Exception:
                        rel = None
                if rel is None:
                    rel = self._normalize_path_for_temp(code, fp, effective_root, [f for _, f in files])
                rel_str = str(rel).replace('\\', '/')
                req_rel[rel_str] = fp
                dst = Path(temp_dir) / rel_str
                if not dst.exists():
                    try:
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        dst.write_text(code, encoding='utf-8')
                    except Exception:
                        pass
                if _is_ts_source(rel_str) and rel_str not in written:
                    written.append(rel_str)

            if not written:
                return {'success': True,
                        'results': [{'file_path': fp, 'success': True, 'stderr': '', 'stdout': '', 'exit_code': 0}
                                    for _, fp in files],
                        'stderr': '', 'stdout': '', 'exit_code': 0}

            self._link_available_node_modules(effective_root, temp_dir)

            # --- workspace discovery: собственный tsconfig проекта ---
            cfg_rels: List[str] = []
            if effective_root and effective_root.exists():
                for p in effective_root.rglob('*'):
                    if not p.is_file():
                        continue
                    n = p.name.lower()
                    if not (n.startswith('tsconfig') and n.endswith('.json')):
                        continue
                    try:
                        r = str(p.relative_to(effective_root)).replace('\\', '/')
                    except ValueError:
                        continue
                    if _is_skipped_rel(r):
                        continue
                    cfg_rels.append(r)
            if self.vfs is not None:
                try:
                    for r in self.vfs.get_staged_files():
                        r = str(r).replace('\\', '/')
                        n = Path(r).name.lower()
                        if n.startswith('tsconfig') and n.endswith('.json') and not _is_skipped_rel(r) and r not in cfg_rels:
                            cfg_rels.append(r)
                except Exception:
                    pass

            workspaces: List[Tuple[Path, str]] = []
            for r in sorted(cfg_rels, key=lambda s: (len(Path(s).parts), s)):
                content = self.vfs.read_file(r) if self.vfs is not None else None
                if content is None:
                    try:
                        content = (Path(temp_dir) / r).read_text(encoding='utf-8')
                    except Exception:
                        continue
                try:
                    data = json.loads(content)
                except Exception:
                    continue
                if not isinstance(data, dict):
                    continue
                # solution-style конфиг (references + files:[]) ничего не проверяет
                if data.get('references') and not data.get('include') and data.get('files') == []:
                    continue
                co = data.get('compilerOptions')
                if not isinstance(co, dict):
                    co = {}
                co['noEmit'] = True
                co['skipLibCheck'] = True
                co['pretty'] = False
                data['compilerOptions'] = co
                try:
                    (Path(temp_dir) / r).write_text(json.dumps(data, indent=2), encoding='utf-8')
                except Exception:
                    continue
                workspaces.append((Path(temp_dir) / Path(r).parent, r))

            covered: set = set()
            groups: List[Tuple[Path, str, List[str]]] = []
            for cfg_root, cfg_rel in workspaces:
                members = []
                for rel in written:
                    if rel in covered:
                        continue
                    try:
                        Path(temp_dir) / rel
                        (Path(temp_dir) / rel).relative_to(cfg_root)
                    except Exception:
                        continue
                    members.append(rel)
                    covered.add(rel)
                if members:
                    groups.append((cfg_root, cfg_rel, members))

            leftover = [r for r in written if r not in covered]
            if leftover:
                co = {'noEmit': True, 'skipLibCheck': True, 'pretty': False,
                      'allowJs': True, 'esModuleInterop': True}
                if any(r.endswith(('.tsx', '.jsx')) for r in leftover):
                    co['jsx'] = 'react-jsx'
                try:
                    (Path(temp_dir) / 'tsconfig.autogen.json').write_text(
                        json.dumps({'compilerOptions': co, 'include': leftover}, indent=2),
                        encoding='utf-8')
                except Exception:
                    pass
                groups.append((Path(temp_dir), 'tsconfig.autogen.json', leftover))

            # --- запуск tsc по каждому workspace ---
            outputs: List[str] = []
            env_failures: List[str] = []
            for cfg_root, cfg_rel, members in groups:
                base = self._find_tsc_for_workspace(temp_dir, cfg_root, effective_root)
                if not base:
                    env_failures.append(
                        'TypeScript compiler not found. Install Node.js and TypeScript '
                        '(npm install -D typescript).')
                    continue
                try:
                    proc = subprocess.run(
                        list(base) + ['-p', Path(cfg_rel).name],
                        capture_output=True, text=True, encoding='utf-8', errors='replace',
                        cwd=str(cfg_root), timeout=180,
                    )
                except subprocess.TimeoutExpired:
                    env_failures.append(f'tsc timed out in {cfg_root}')
                    continue
                except Exception as e:
                    env_failures.append(f'tsc launch failed in {cfg_root}: {e}')
                    continue
                out = ((proc.stdout or '') + '\n' + (proc.stderr or '')).strip()
                if out:
                    outputs.append(out)

            combined = '\n'.join(outputs)

            def _norm(p) -> str:
                s = str(p).replace('\\', '/')
                while s.startswith('./'):
                    s = s[2:]
                return s

            diag_re = re.compile(r'^(?P<path>.+)\((\d+),(\d+)\):\s*error\s+TS\d+:', re.I)
            errs: Dict[str, List[str]] = {}
            for line in combined.splitlines():
                if not line.strip():
                    continue
                m = diag_re.match(line)
                if not m:
                    continue
                raw = m.group('path')
                p = _norm(raw)
                try:
                    if Path(raw).is_absolute():
                        p = _norm(Path(raw).relative_to(temp_dir))
                except Exception:
                    pass
                low = p.lower()
                if low.endswith('.json') or '/node_modules/' in '/' + low:
                    continue
                errs.setdefault(p, []).append(line)

            lower_index = {r.lower(): r for r in req_rel}
            results: List[Dict] = []
            seen: set = set()

            if not errs and env_failures:
                msg = '\n'.join(env_failures)[:2000]
                return {'success': False,
                        'results': [{'file_path': fp, 'success': False, 'stderr': msg,
                                     'stdout': '', 'exit_code': -1, 'error_kind': 'environment'}
                                    for _, fp in files],
                        'stderr': msg, 'stdout': '', 'exit_code': -1, 'error_kind': 'environment'}

            for rel, fp in req_rel.items():
                if rel in seen:
                    continue
                seen.add(rel)
                e = errs.get(rel) or errs.get(lower_index.get(rel.lower(), rel)) or []
                entry = {'file_path': fp, 'success': not e,
                         'stderr': '\n'.join(e)[:4000], 'stdout': '',
                         'exit_code': 1 if e else 0}
                if e:
                    entry['error_kind'] = 'type_error'
                results.append(entry)

            # любой файл с реальной диагностикой репортится, даже если его не передавали
            for rel in sorted(errs):
                if rel in seen:
                    continue
                seen.add(rel)
                results.append({'file_path': rel, 'success': False,
                                'stderr': '\n'.join(errs[rel])[:4000], 'stdout': '',
                                'exit_code': 1, 'error_kind': 'type_error'})

            overall = all(r['success'] for r in results)
            return {'success': overall, 'results': results,
                    'stderr': combined if not overall else '', 'stdout': '',
                    'exit_code': 0 if overall else 1}
        except Exception as e:
            logger.error(f"JS/TS unified check error: {e}", exc_info=True)
            return {'success': False,
                    'results': [{'file_path': fp, 'success': False, 'stderr': str(e),
                                 'exit_code': -1, 'error_kind': 'environment'} for _, fp in files],
                    'stderr': str(e), 'stdout': '', 'exit_code': -1, 'error_kind': 'environment'}
        finally:
            if temp_dir and Path(temp_dir).exists():
                shutil.rmtree(temp_dir, ignore_errors=True)

    def _compile_react_files(self, files: List[Tuple[str, str]], project_root: Optional[Path] = None) -> Dict:
        """Совместимость: делегирует в единый путь."""
        return self._compile_js_ts_unified(files, project_root)