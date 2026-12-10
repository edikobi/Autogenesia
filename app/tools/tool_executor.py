# app/tools/tool_executor.py
"""
Tool Executor - Central dispatcher for all tools.

Routes tool calls to appropriate implementations and handles errors.
"""

from __future__ import annotations
import json
import logging
from typing import Dict, Any, Optional, Callable
from pathlib import Path
from app.advice.advice_loader import execute_get_advice
from app.tools.read_line_context import read_line_context_tool
from app.tools.file_version_diff import file_version_diff_tool
from app.tools.ask_user import ask_user_tool
from app.tools.environment_info import collect_environment_info, format_environment_xml
from app.tools.threat_scan import threat_scan_tool
from app.services.tree_sitter_parser import get_multi_language_parser
from app.utils.token_counter import TokenCounter

from app.tools.read_file import read_file_tool
from app.tools.list_files import list_files_tool
from app.tools.search_code import search_code_tool
from app.tools.web_search import web_search_tool
from app.tools.grep_search import grep_search_tool
from app.tools.file_relations import show_file_relations_tool
from app.services.python_chunker import SmartPythonChunker

from app.tools.dependency_manager import (
    list_installed_packages_tool,
    install_dependency_tool,
    search_pypi_tool,
)

from app.tools.web_tools import (
    fetch_webpage_tool,
    analyze_webpage_tool,
    check_security_tool,
    extract_media_tool
)

logger = logging.getLogger(__name__)


class ToolExecutor:
    """
    Executes tools by name with provided arguments.
    
    Supports:
    - read_file: Read project files
    - search_code: Search code in index
    - web_search: Search the internet
    
    Can be extended with custom tools.
    """
    
    def __init__(
        self,
        project_dir: str,
        index: Optional[Dict[str, Any]] = None,
        virtual_fs: Optional[Any] = None,  # NEW: VirtualFileSystem instance
        role: Optional[str] = "orchestrator",
    ):
        """
        Initialize tool executor.

        Args:
            project_dir: Path to project root (for file operations)
            index: Project semantic index (for code search)
            virtual_fs: Optional VirtualFileSystem instance
            role: Optional role identifier used to scope MCP tool access
                  ("orchestrator", "tester", "pre_filter", or None).
        """
        self.project_dir = project_dir
        self.index = index or {}
        self.virtual_fs = virtual_fs  # NEW
        self.role = role
        self._custom_tools: Dict[str, Callable] = {}
    
    
    
    
    def execute(self, tool_name: str, arguments: Dict[str, Any]) -> str:
        """
        Execute a tool by name.
        
        Args:
            tool_name: Name of the tool to execute
            arguments: Tool arguments as dict
            
        Returns:
            Tool output as string (usually XML-formatted)
        """
        logger.info(f"Executing tool: {tool_name} with args: {list(arguments.keys())}")

        # MCP tools are routed to the isolated MCP subsystem (prefix mcp__)
        if tool_name.startswith("mcp__"):
            from app.mcp.definitions import dispatch_mcp_tool
            return dispatch_mcp_tool(tool_name, arguments, role=self.role)
        
        try:
            # Check custom tools first
            if tool_name in self._custom_tools:
                return self._custom_tools[tool_name](**arguments)
            
            # Built-in tools
            if tool_name == "read_code_chunk":
                return self._execute_read_code_chunk(arguments)
            elif tool_name == "list_files":
                return self._execute_list_files(arguments)
            elif tool_name == "read_file":
                return self._execute_read_file(arguments)
            if tool_name == "read_file":
               return self._execute_read_file(arguments) 
            elif tool_name == "search_code":
                return self._execute_search_code(arguments)
            elif tool_name == "web_search":
                return self._execute_web_search(arguments)
            elif tool_name == "get_advice":
                return self._execute_get_advice(arguments)
            elif tool_name == "list_installed_packages":
                return self._execute_list_installed_packages(arguments)
            elif tool_name == "install_dependency":
                return self._execute_install_dependency(arguments)
            elif tool_name == "search_pypi":
                return self._execute_search_pypi(arguments)
            elif tool_name == "fetch_webpage":
                return self._execute_fetch_webpage(arguments)
            elif tool_name == "analyze_webpage":
                return self._execute_analyze_webpage(arguments)
            elif tool_name == "check_security":
                return self._execute_check_security(arguments)
            elif tool_name == "extract_media":
                return self._execute_extract_media(arguments)
            elif tool_name == "grep_search":
                return self._execute_grep_search(arguments)
            elif tool_name == "show_file_relations":
                return self._execute_show_file_relations(arguments)
            elif tool_name == "read_line_context":
                return self._execute_read_line_context(arguments)
            elif tool_name == "get_file_version_diff":
                return self._execute_get_file_version_diff(arguments)
            elif tool_name == "ask_user":
                return ask_user_tool(
                    question=arguments.get("question", ""),
                    options=arguments.get("options"),
                    context=arguments.get("context"),
                )
            elif tool_name == "check_environment":
                return self._execute_check_environment(arguments)
            elif tool_name == "scan_file_threats":
                return self._execute_scan_file_threats(arguments)
            else:
                return self._format_error(f"Unknown tool: {tool_name}")
                
        except Exception as e:
            logger.error(f"Tool execution error ({tool_name}): {e}")
            return self._format_error(f"Tool execution failed: {e}")
    
    
    def _execute_list_files(self, arguments: Dict[str, Any]) -> str:
        """Execute list_files tool"""
        return list_files_tool(
            directory_path=arguments.get("directory_path", "."),
            recursive=arguments.get("recursive", True),
            project_dir=self.project_dir,
            virtual_fs=self.virtual_fs,
            show_hidden=arguments.get("show_hidden", False)
        )
    
    def _execute_read_code_chunk(self, arguments: Dict[str, Any]) -> str:
        """
        Execute read_code_chunk tool.

        Python path: VFS-first read, temp .py file, SmartPythonChunker
        (preserved verbatim from the Python-only contract).

        Non-Python path: determine language via MultiLanguageParser; read
        VFS-first with disk fallback; use chunk_source on the string content
        (no temporary file, no VFS materialization). Supports chunk_name as
        exact name, Class.method / Receiver.method, and disambiguation by kind.
        Multiple matches yield a canonical ambiguity error listing all
        candidates. Token count comes from TokenCounter.
        """
        file_path = arguments.get("file_path", "")
        chunk_name = arguments.get("chunk_name", "")

        if not file_path or not chunk_name:
            return self._format_error("file_path and chunk_name are required")

        # Check VFS first for staged files
        content = None
        source = "disk"

        if self.virtual_fs is not None:
            try:
                staged_content = self.virtual_fs.read_file(file_path)
            except Exception:
                staged_content = None
            if staged_content is not None:
                content = staged_content
                source = "VFS"
                logger.info(f"read_code_chunk: Reading '{file_path}' from VFS (staged)")

        if content is None:
            full_path = Path(self.project_dir) / file_path
            if not full_path.exists():
                return self._format_error(f"File not found: {file_path}")
            try:
                content = full_path.read_text(encoding='utf-8')
                source = "disk"
            except Exception as e:
                return self._format_error(f"Failed to read file: {e}")

        # Determine language
        try:
            ml_parser = get_multi_language_parser()
            language = ml_parser.get_language_for_file(file_path)
        except Exception:
            language = None

        is_python_path = file_path.endswith('.py')

        # === PYTHON PATH (verbatim contract) ===
        if is_python_path or (language is None and file_path.endswith('.pyi')):
            try:
                import tempfile
                import os

                with tempfile.NamedTemporaryFile(mode='w', suffix='.py', delete=False, encoding='utf-8') as f:
                    f.write(content)
                    temp_path = f.name

                try:
                    chunker = SmartPythonChunker()
                    chunks = chunker.chunk_file(temp_path)
                finally:
                    os.unlink(temp_path)

                target_chunk = next((c for c in chunks if c.name == chunk_name), None)

                if not target_chunk:
                    return self._format_error(f"Chunk '{chunk_name}' not found in {file_path}")

                return f"""<!-- Source: {source} -->
<code_chunk>
<file>{file_path}</file>
<name>{target_chunk.name}</name>
<type>{target_chunk.kind}</type>
<lines>{target_chunk.start_line}-{target_chunk.end_line}</lines>
<content>
{target_chunk.content}
</content>
</code_chunk>
"""
            except Exception as e:
                logger.error(f"Error reading chunk: {e}")
                return self._format_error(f"Failed to read chunk: {e}")

        # === NON-PYTHON PATH ===
        if language is None:
            return self._format_error(f"Unsupported file type for read_code_chunk: {file_path}")

        try:
            chunks = ml_parser.chunk_source(content, language, file_path)
        except Exception as e:
            logger.error(f"chunk_source failed for {file_path}: {e}")
            return self._format_error(f"Failed to parse chunks: {e}")

        # Resolve chunk_name: "Name", "Class.method", "Receiver.method"
        desired_parent: Optional[str] = None
        desired_name = chunk_name
        if "." in chunk_name:
            parent_part, name_part = chunk_name.rsplit(".", 1)
            desired_parent = parent_part
            desired_name = name_part

        def _matches(c) -> bool:
            if c.name != desired_name:
                return False
            if desired_parent is not None:
                return c.parent == desired_parent
            return True

        matches = [c for c in chunks if _matches(c) and c.kind != "imports"]

        if not matches:
            available = [
                f"{c.name} ({c.kind}, parent={c.parent or '-'}, lines {c.start_line}-{c.end_line})"
                for c in chunks if c.kind != "imports"
            ]
            return self._format_error(
                f"Chunk '{chunk_name}' not found in {file_path}. Available: {available}"
            )

        if len(matches) > 1:
            # Deterministic bare-name precedence: a class named ``X`` collides
            # with its constructor method chunk. When exactly one class
            # candidate exists, prefer it; otherwise keep the ambiguity error.
            if "." not in chunk_name:
                _class_matches = [c for c in matches if c.kind == "class"]
                if len(_class_matches) == 1:
                    matches = _class_matches
            if len(matches) > 1:
                available = [
                    f"{c.name} ({c.kind}, parent={c.parent or '-'}, lines {c.start_line}-{c.end_line})"
                    for c in matches
                ]
                return self._format_error(
                    f"Ambiguous chunk '{chunk_name}' in {file_path}. Available: {available}"
                )

        target_chunk = matches[0]

        try:
            token_count = TokenCounter().count(target_chunk.content)
        except Exception:
            token_count = target_chunk.tokens or len(target_chunk.content.split())

        parent_line = f"\n<parent>{target_chunk.parent}</parent>" if target_chunk.parent else ""
        kind_line = f"\n<kind>{target_chunk.kind}</kind>"
        tokens_line = f"\n<tokens>{token_count}</tokens>"

        return f"""<!-- Source: {source} -->
<code_chunk>
<file>{file_path}</file>
<name>{target_chunk.name}</name>
<type>{target_chunk.kind}</type>
<lines>{target_chunk.start_line}-{target_chunk.end_line}</lines>{parent_line}{kind_line}{tokens_line}
<content>
{target_chunk.content}
</content>
</code_chunk>
"""
    
    
    
    def _execute_read_file(self, arguments: Dict[str, Any]) -> str:
        """
        Execute read_file tool.
        
        UPDATED: Checks VirtualFileSystem first for staged files.
        This ensures Orchestrator sees the latest generated code during feedback loops.
        """
        file_path = arguments.get("file_path", "")
        include_line_numbers = arguments.get("include_line_numbers", True)
        
        # Check VFS first for staged files
        if self.virtual_fs is not None:
            # Check if file is staged (created or modified in current session)
            staged_content = self.virtual_fs.read_file(file_path)
            if staged_content is not None:
                # File exists in VFS - return it with XML formatting
                logger.info(f"read_file: Reading '{file_path}' from VFS (staged)")
                
                # Count lines and tokens
                lines = staged_content.count('\n') + 1
                tokens = len(staged_content) // 4  # Approximate
                
                # Add line numbers if requested
                if include_line_numbers:
                    content_lines = staged_content.split('\n')
                    max_width = len(str(len(content_lines)))
                    numbered = [f"{i+1:>{max_width}} | {line}" for i, line in enumerate(content_lines)]
                    display_content = '\n'.join(numbered)
                else:
                    display_content = staged_content
                
                # Determine file type
                if file_path.endswith('.py'):
                    file_type = 'code/python'
                elif file_path.endswith('.json'):
                    file_type = 'data/json'
                else:
                    file_type = 'other'
                
                # Format as XML (matching read_file_tool output format)
                result = f"""<!-- File: {file_path} -->
<!-- Type: {file_type} | Lines: {lines} | Tokens: {tokens} -->
<!-- Source: VFS (staged changes) -->

<file path="{file_path}" type="{file_type}" tokens="{tokens}" encoding="utf-8">
<content><![CDATA[
{display_content}
]]></content>
</file>"""
                return result
        
        # Fall back to disk read
        logger.info(f"read_file: Reading '{file_path}' from disk")
        return read_file_tool(
            file_path=file_path,
            project_dir=self.project_dir,
            include_line_numbers=include_line_numbers
        )
    
    
    
    def _execute_search_code(self, arguments: Dict[str, Any]) -> str:
        """Execute search_code tool"""
        query = arguments.get("query", "")
        search_type = arguments.get("search_type", "all")
        
        return search_code_tool(
            query=query,
            index=self.index,
            project_dir=self.project_dir,
            search_type=search_type
        )
    
    
    def _execute_grep_search(self, arguments: Dict[str, Any]) -> str:
        """Execute grep_search tool with VFS support."""
        pattern = arguments.get("pattern", "")
        if not pattern:
            return self._format_error("pattern is required")
        language = arguments.get("language")                 # <-- добавить
        return grep_search_tool(
            pattern=pattern,
            project_dir=self.project_dir,
            is_regex=arguments.get("is_regex", False),
            case_sensitive=arguments.get("case_sensitive", False),
            file_pattern=arguments.get("file_pattern"),
            path=arguments.get("path"),
            max_files=arguments.get("max_files", 200),
            max_matches_per_file=arguments.get("max_matches_per_file", 50),  # <-- изменить на 50
            max_total_matches=arguments.get("max_total_matches", 50),
            context_lines=arguments.get("context_lines", 2),
            virtual_fs=self.virtual_fs,
            language=language,
            multiline=arguments.get("multiline", False)
        )
    
    
    def _execute_show_file_relations(self, arguments: Dict[str, Any]) -> str:
        """Показывает связи файла в проекте (element_name/element_type forwarded)."""
        file_path = arguments.get("file_path", "")

        if not file_path:
            return self._format_error("file_path is required")

        return show_file_relations_tool(
            file_path=file_path,
            project_dir=self.project_dir,
            virtual_fs=self.virtual_fs,
            include_tests=arguments.get("include_tests", True),
            include_siblings=arguments.get("include_siblings", True),
            max_relations=arguments.get("max_relations", 20),
            element_name=arguments.get("element_name"),
            element_type=arguments.get("element_type", "all"),
        )
        
    def _execute_web_search(self, arguments: Dict[str, Any]) -> str:
        """Execute web_search tool"""
        query = arguments.get("query", "")
        max_results = arguments.get("max_results", 10)
        region = arguments.get("region", "wt-wt")
        
        return web_search_tool(
            query=query,
            max_results=max_results,
            region=region
        )

    def _execute_get_advice(self, arguments: Dict[str, Any]) -> str:
        """Execute get_advice tool to load methodological thinking frameworks"""
        advice_ids = arguments.get("advice_ids", "")
        if not advice_ids:
            return self._format_error("advice_ids parameter is required")
        return execute_get_advice(advice_ids)
    

    def _execute_list_installed_packages(self, arguments: Dict[str, Any]) -> str:
        """Execute list_installed_packages tool with VFS python_path and optional language filter."""
        python_path = None
        language = arguments.get("language")  # Optional: None means all languages

        if self.virtual_fs is not None:
            python_path = self.virtual_fs.get_project_python()

        return list_installed_packages_tool(
            project_dir=self.project_dir,
            language=language,
            python_path=python_path
        )
    
    
    
    def _execute_install_dependency(self, arguments: Dict[str, Any]) -> str:
        """Execute install_dependency tool"""
        package_name = arguments.get("package_name")
        if not package_name:
            return self._format_error("package_name is required")
        
        language = arguments.get("language")
        version = arguments.get("version")
        python_path = arguments.get("python_path")
        
        # Get python_path from VFS if not provided
        if python_path is None and self.virtual_fs is not None:
            python_path = self.virtual_fs.get_project_python()
        
        project_dir = str(self.project_dir)
        
        # Pass VFS to install_dependency_tool so it can materialize config files
        # (pom.xml, package.json, go.mod) from staging before running package managers
        return install_dependency_tool(
            project_dir=project_dir,
            package_name=package_name,
            language=language,
            version=version,
            python_path=python_path,
            vfs=self.virtual_fs,
        )
    
    
    def _execute_search_pypi(self, arguments: Dict[str, Any]) -> str:
        """Execute search_pypi tool"""
        query = arguments.get("query", "")
        if not query:
            return self._format_error("query is required")
        return search_pypi_tool(query=query)

    def _execute_fetch_webpage(self, arguments: Dict[str, Any]) -> str:
        return fetch_webpage_tool(**arguments)

    def _execute_analyze_webpage(self, arguments: Dict[str, Any]) -> str:
        return analyze_webpage_tool(**arguments)

    def _execute_check_security(self, arguments: Dict[str, Any]) -> str:
        return check_security_tool(**arguments)

    def _execute_extract_media(self, arguments: Dict[str, Any]) -> str:
        return extract_media_tool(**arguments)

    def _execute_check_environment(self, arguments: Dict[str, Any]) -> str:
        """Execute check_environment tool: shared read-only environment report."""
        try:
            project_python = None
            if self.virtual_fs is not None:
                try:
                    getter = getattr(self.virtual_fs, "get_project_python", None)
                    if callable(getter):
                        project_python = getter()
                except Exception:
                    project_python = None
            info = collect_environment_info(
                project_dir=self.project_dir,
                project_python_path=project_python,
            )
            return format_environment_xml(info)
        except Exception as e:
            logger.error(f"check_environment failed: {e}")
            return self._format_error(f"check_environment failed: {e}")

    def _execute_scan_file_threats(self, arguments: Dict[str, Any]) -> str:
        """Execute scan_file_threats tool via the local offline scanner."""
        try:
            file_path = arguments.get("file_path")
            if not file_path:
                return self._format_error("file_path is required")

            python_path = None
            if self.virtual_fs is not None:
                try:
                    getter = getattr(self.virtual_fs, "get_project_python", None)
                    if callable(getter):
                        python_path = getter()
                except Exception:
                    python_path = None

            return threat_scan_tool(
                file_path=file_path,
                project_dir=self.project_dir,
                virtual_fs=self.virtual_fs,
                python_path=python_path,
                role=(self.role or "orchestrator"),
                severity=arguments.get("severity", "ERROR"),
                max_findings=arguments.get("max_findings", 20),
                include_context=arguments.get("include_context", False),
            )
        except Exception as e:
            logger.error(f"scan_file_threats failed: {e}")
            return self._format_error(f"scan_file_threats failed: {e}")

    def _execute_read_line_context(self, arguments: Dict[str, Any]) -> str:
        """
        Execute read_line_context tool.
        
        Provides context around a specific line or pattern, resolving through VFS first.
        """
        return read_line_context_tool(
            file_path=arguments.get("file_path", ""),
            line_number=arguments.get("line_number"),
            pattern=arguments.get("pattern"),
            context_lines=arguments.get("context_lines", 5),
            direction=arguments.get("direction", "after"),
            project_dir=self.project_dir,
            virtual_fs=self.virtual_fs
        )

    def _execute_get_file_version_diff(self, arguments: Dict[str, Any]) -> str:
        """
        Execute get_file_version_diff tool.

        Returns a read-only unified diff (previous_vs_latest / disk_vs_latest / history)
        for a file staged in the current VFS session. Delegates the actual work
        to file_version_diff_tool after normalising and validating the path.
        """
        from pathlib import PurePosixPath

        file_path = arguments.get("file_path", "")
        mode = arguments.get("mode", "previous_vs_latest")

        if not file_path:
            return self._format_error("file_path is required")

        normalized = str(file_path).replace("\\", "/")

        if (
            PurePosixPath(normalized).is_absolute()
            or normalized.startswith("/")
            or (len(normalized) >= 2 and normalized[1] == ":")
        ):
            return self._format_error(f"Absolute paths are not allowed: {file_path}")

        if ".." in PurePosixPath(normalized).parts:
            return self._format_error(f"Path traversal is not allowed: {file_path}")

        if self.virtual_fs is None:
            return self._format_error("VirtualFileSystem is not available in this session")

        return file_version_diff_tool(
            file_path=normalized,
            mode=mode,
            project_dir=self.project_dir,
            virtual_fs=self.virtual_fs,
        )


    def register_tool(self, name: str, func: Callable) -> None:
        """
        Register a custom tool.
        
        Args:
            name: Tool name (must be unique)
            func: Tool function (must accept **kwargs and return str)
        """
        if name in ["read_file", "search_code", "web_search"]:
            raise ValueError(f"Cannot override built-in tool: {name}")
        
        self._custom_tools[name] = func
        logger.info(f"Registered custom tool: {name}")
    
    def update_index(self, index: Dict[str, Any]) -> None:
        """Update the project index"""
        self.index = index
    
    def update_virtual_fs(self, virtual_fs: Any) -> None:
        """Update the VirtualFileSystem instance"""
        self.virtual_fs = virtual_fs

    def update_mcp(self) -> None:
        """No-op symmetric with ``update_virtual_fs``.

        The MCP subsystem is self-contained: a singleton manager owns its
        own background thread and MCP tools are routed through the
        ``mcp__`` prefix inside :meth:`execute`. No executor state needs to
        be refreshed, so this method intentionally does nothing.
        """
        pass
    
    def _format_error(self, message: str) -> str:
        """Format error message"""
        return f"""<!-- ERROR -->
<error>
  <message>{message}</message>
</error>"""


# ============================================================================
# CONVENIENCE FUNCTION
# ============================================================================

def execute_tool(
    tool_name: str,
    arguments: Dict[str, Any],
    project_dir: str,
    virtual_fs: Optional[Any] = None,  # NEW
    index: Optional[Dict[str, Any]] = None,
) -> str:
    """
    Execute a tool (convenience function).
    
    Creates a ToolExecutor instance and executes the tool.
    For repeated calls, prefer creating a ToolExecutor instance directly.
    
    Args:
        tool_name: Name of the tool
        arguments: Tool arguments
        project_dir: Path to project root
        index: Project semantic index
        
    Returns:
        Tool output as string
    """
    executor = ToolExecutor(project_dir=project_dir, index=index)
    return executor.execute(tool_name, arguments)


def parse_tool_call(tool_call: Dict[str, Any]) -> tuple:
    """
    Parse a tool call from LLM response.
    
    Args:
        tool_call: Tool call dict from LLM response
        
    Returns:
        Tuple of (tool_name, arguments_dict, tool_call_id)
    """
    func_info = tool_call.get("function", {})
    tool_name = func_info.get("name", "")
    arguments_str = func_info.get("arguments", "{}")
    tool_call_id = tool_call.get("id", "")
    
    try:
        arguments = json.loads(arguments_str)
    except json.JSONDecodeError:
        arguments = {}
    
    return tool_name, arguments, tool_call_id