"""Singleton manager for MCP server lifecycle.

Connections live in a dedicated background daemon thread with its own event
loop, so the orchestrator's loop is never touched and ``nest_asyncio`` is not
required. Every public method is synchronous and thread-safe; coroutines are
driven through ``asyncio.run_coroutine_threadsafe(...).result(timeout)``.
"""

from __future__ import annotations


def _MCP_ARTIFACT_ROOT() -> str:
    """Best-effort project directory used for MCP artifact storage."""
    try:
        return os.getcwd()
    except Exception:
        return "."

import asyncio
import atexit
import logging
import os
import re
import threading
from typing import Any, Dict, List, Optional, Tuple

from app.mcp.config_store import (
    load_servers,
    save_servers,
    validate_server_entry,
    normalize_command_entry,
)
from app.mcp.bootstrap import (
    ensure_mcp_sdk,
    resolve_launcher_extended,
    uv_install_hint,
    SDK_INSTALL_HINT,
)
from app.mcp.artifacts import save_artifact

logger = logging.getLogger(__name__)

TOOL_NAME_RE = re.compile(r"[^a-zA-Z0-9_-]")
MAX_TOOL_NAME_LEN = 56
# MAX_RESULT_CHARS = 20000  # Removed: MCP results are passed to the model in full (no truncation)

# _TRUNCATION_MARKER = "...[обрезано MCP-менеджером]"  # Removed: truncation marker no longer needed


def _prefixed_tool_name(server: str, native_name: str, used: set) -> str:
    """Build a collision-safe ``mcp__<server>__<tool>`` name.

    Both server and tool names are sanitised; collisions within a single
    server are resolved with ``_2``, ``_3`` suffixes. The ``mcp__`` prefix
    guarantees no collision with project tools.
    """
    clean_server = TOOL_NAME_RE.sub("_", server or "")[:MAX_TOOL_NAME_LEN] or "server"
    clean_tool = TOOL_NAME_RE.sub("_", native_name or "")[:MAX_TOOL_NAME_LEN] or "tool"

    candidate = f"mcp__{clean_server}__{clean_tool}"
    counter = 2
    while candidate in used:
        candidate = f"mcp__{clean_server}__{clean_tool}_{counter}"
        counter += 1
    return candidate


def _render_content(result: Any, project_dir: Optional[str] = None, server: str = "", tool: str = "", arguments: Optional[Dict[str, Any]] = None) -> str:
    """Render ``result.content`` into a complete plain-text string.

    ``TextContent`` is emitted verbatim (never truncated). Non-text items
    (``ImageContent`` / ``AudioContent`` / ``EmbeddedResource``) are saved as
    project-local artifacts; when a path is obtained, ``saved_path=...`` is
    appended to the descriptor. On saving failure the original descriptor is
    kept untouched. Callable as ``_render_content(result)`` (backward compatible).
    """
    parts: List[str] = []
    contents = getattr(result, "content", None) or []
    for item in contents:
        item_type = type(item).__name__

        text = getattr(item, "text", None)
        if isinstance(text, str):
            parts.append(text)
            continue

        mime = getattr(item, "mimeType", None) or getattr(item, "mime_type", None)
        uri = getattr(item, "uri", None)
        resource = getattr(item, "resource", None)
        if resource is not None:
            if uri is None:
                uri = getattr(resource, "uri", None)
            if mime is None:
                mime = getattr(resource, "mimeType", None)

        descriptor_bits = [f"type={item_type}"]
        if mime:
            descriptor_bits.append(f"mime={mime}")
        if uri:
            descriptor_bits.append(f"uri={uri}")

        data = getattr(item, "data", None)
        if data is None and resource is not None:
            data = getattr(resource, "text", None) or getattr(resource, "blob", None)
        if data is not None:
            try:
                descriptor_bits.append(f"size={len(str(data))}")
            except Exception:
                pass

        # Persist artifact (best-effort) and append saved_path when obtained
        saved_path = ""
        try:
            _proj = project_dir
            if not _proj:
                try:
                    _proj = _MCP_ARTIFACT_ROOT()
                except Exception:
                    _proj = os.getcwd()
            saved_path = save_artifact(
                project_dir=_proj,
                server=server or "server",
                tool=tool or item_type,
                data=data,
                mime=mime or "",
                text=None,
                arguments=arguments,
            )
        except Exception as exc:
            logger.debug(f"artifact save skipped: {exc}")
            saved_path = ""

        if saved_path:
            descriptor_bits.append(f"saved_path={saved_path}")

        parts.append(f"[нетекстовый контент: {', '.join(descriptor_bits)}]")

    return "\n".join(parts)




def _matches_role(target_agents: str, role: Optional[str]) -> bool:
    """Deterministic role-to-target-agents scope predicate.

    Semantics:
    - ``role is None`` or ``target_agents == "all"`` → True.
    - ``role in ("orchestrator", "pre_filter")`` → ``target_agents in ("orchestrator", "all")``.
    - ``role == "tester"`` → ``target_agents in ("tester", "all")``.
    - Any other role → False.
    """
    if role is None:
        return True
    if target_agents == "all":
        return True
    if role in ("orchestrator", "pre_filter"):
        return target_agents in ("orchestrator", "all")
    if role == "tester":
        return target_agents in ("tester", "all")
    return False




def _format_error(message: str) -> str:
    """Вернуть каноническую XML-форму ошибки MCP-диспетчера.

    Точная копия формы из ``app/tools/tool_executor.py::ToolExecutor._format_error``
    и ``app/mcp/definitions.py::_format_error`` (в проекте намеренно дублируется).
    Оркестраторы классифицируют результат как ошибку по префиксу
    ``startswith("<!-- ERROR")``, поэтому наличие этого префикса критично.
    Текст ``message`` вставляется как есть — информативность сохраняется.
    """
    return (
        "<!-- ERROR -->\n"
        "<error>\n"
        f"  <message>{message}</message>\n"
        "</error>"
    )



def _server_signature(entry: Dict[str, Any]) -> Tuple:
    """Compute a duplicate-detection identity from a normalized server entry.

    ``stdio`` uses (transport, command.casefold(), args-tuple); http/sse use
    (transport, url.rstrip('/').casefold()). ``env``/``timeout``/
    ``target_agents``/``enabled``/``name`` are excluded. Never raises.
    """
    try:
        if not isinstance(entry, dict):
            return ("invalid",)
        try:
            normalized, _ = normalize_command_entry(dict(entry))
        except Exception:
            normalized = dict(entry)
        transport = normalized.get("transport") or "stdio"
        if transport == "stdio":
            command = str(normalized.get("command") or "").strip().casefold()
            args = tuple(str(a) for a in (normalized.get("args") or []))
            return ("stdio", command, args)
        url = str(normalized.get("url") or "").strip().rstrip("/").casefold()
        return (transport, url)
    except Exception:
        return ("invalid",)


async def _open_session(entry: Dict[str, Any], stack: Any) -> Any:
    """Open a ClientSession with the right transport for ``entry``.

    The ``mcp`` SDK is imported lazily here so an absent package does not
    break module import. A legacy whole-command-line stored in ``command``
    is repaired on use via :func:`normalize_command_entry`; the input dict
    is never mutated.
    """
    try:
        _sdk_ok, _sdk_msg = ensure_mcp_sdk(allow_install=False)
    except Exception:
        _sdk_ok, _sdk_msg = True, ""
    if not _sdk_ok:
        raise RuntimeError(_sdk_msg)

    # Repair on use: a stored whole command line (e.g. "uvx blenderwright")
    # is normalized into command + args. The input dict is never mutated.
    try:
        effective_entry, _notice = normalize_command_entry(dict(entry))
    except Exception:
        effective_entry, _notice = dict(entry), None
    if _notice:
        logger.info(f"MCP entry normalized: {_notice}")

    transport = effective_entry.get("transport", "stdio")

    if transport == "stdio":
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        # Resolve the launcher; a non-empty hint relays an actionable
        # recommendation (missing mcp SDK / Node.js / uv / pip package).
        _effective_cmd = effective_entry.get("command") or ""
        _user_args = list(effective_entry.get("args") or [])
        _resolved_cmd, _launcher_hint = resolve_launcher_extended(
            _effective_cmd,
            _user_args,
        )
        if _launcher_hint:
            _hint = _launcher_hint
            try:
                _cmd_name = (_effective_cmd or "").strip().lower()
                if _cmd_name in ("uv", "uvx") and "pip install uv" not in _hint:
                    _hint = f"{_hint} {uv_install_hint()}"
            except Exception:
                pass
            raise RuntimeError(_hint)

        _user_env = effective_entry.get("env") or {}
        try:
            _safe_env = {str(k): str(v) for k, v in _user_env.items() if v is not None}
        except Exception:
            _safe_env = {}

        # Merge with os.environ so PATH/PATHEXT/SystemRoot survive and
        # node/python remain discoverable by the child process.
        _merged_env: Dict[str, str] = {**os.environ, **_safe_env}
        try:
            from pathlib import Path as _Path
            _resolved_path = _Path(_resolved_cmd)
            if _resolved_path.is_absolute() and _resolved_path.is_file():
                _dirname = str(_resolved_path.parent)
                _prefix = _dirname + os.pathsep
                _current_path = str(_merged_env.get("PATH", "") or "")
                _merged_env["PATH"] = _prefix + _current_path
        except Exception as exc:
            logger.debug(f"MCP PATH prefix skipped: {exc}")

        params = StdioServerParameters(
            command=_resolved_cmd,
            args=_user_args,
            env=_merged_env,
        )
        read, write = await stack.enter_async_context(stdio_client(params))
        return await stack.enter_async_context(ClientSession(read, write))

    if transport == "http":
        from mcp import ClientSession

        try:
            from mcp.client.streamable_http import (
                streamable_http_client as _streamable_http,
            )
        except ImportError:
            from mcp.client.streamable_http import (
                streamablehttp_client as _streamable_http,
            )

        read, write, _get_session_id = await stack.enter_async_context(
            _streamable_http(effective_entry.get("url", ""))
        )
        return await stack.enter_async_context(ClientSession(read, write))

    if transport == "sse":
        from mcp import ClientSession
        from mcp.client.sse import sse_client

        read, write = await stack.enter_async_context(
            sse_client(effective_entry.get("url", ""))
        )
        return await stack.enter_async_context(ClientSession(read, write))

    raise ValueError(f"Unsupported transport: {transport}")




class MCPManager:
    """Singleton owning MCP connections; exposes a synchronous façade."""

    def __init__(self) -> None:
        """Initialise an empty manager (no background thread yet)."""
        self._thread: Optional[threading.Thread] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._connections: Dict[str, Dict[str, Any]] = {}
        self._reverse_map: Dict[str, Tuple[str, str]] = {}
        self._lock = threading.Lock()
        self._atexit_registered = False
        self._mcp_available: Optional[bool] = None

    # -------------------------------------------------------------- thread
    def _ensure_thread(self) -> bool:
        """Start the background daemon thread and its event loop if needed."""
        with self._lock:
            if (
                self._loop is not None
                and self._thread is not None
                and self._thread.is_alive()
            ):
                return True

            ready = threading.Event()

            def _runner() -> None:
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                self._loop = loop
                ready.set()
                loop.run_forever()

            thread = threading.Thread(
                target=_runner, name="mcp-manager", daemon=True
            )
            thread.start()
            self._thread = thread

            if not ready.wait(timeout=10):
                logger.warning("MCP manager thread did not start in time")
                return False

            if not self._atexit_registered:
                try:
                    atexit.register(self.disconnect_all)
                    self._atexit_registered = True
                except Exception:
                    pass
            return True

    def _run(self, coro: Any, timeout: Optional[float] = None) -> Any:
        """Schedule ``coro`` on the background loop and wait for the result."""
        if self._loop is None:
            raise RuntimeError("MCP loop is not running")
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        if timeout is not None:
            return future.result(timeout=timeout)
        return future.result()

    def _is_loop_running(self) -> bool:
        """Return True only when the background loop and thread are alive.

        Reads ``_loop`` and ``_thread`` without acquiring ``self._lock`` on
        purpose: acquiring the lock here could recurse into
        :meth:`_ensure_thread`, which already holds it. Attribute reads are
        atomic enough for a best-effort liveness check, and this predicate
        never raises.
        """
        try:
            return (
                self._loop is not None
                and self._thread is not None
                and self._thread.is_alive()
            )
        except Exception:
            return False

    # -------------------------------------------------------------- public
    def connect_all(self) -> None:
        """Start the background thread and connect all enabled servers.

        Non-blocking: the coroutine is scheduled on the background loop and
        the method returns immediately. Per-server errors are recorded and
        never affect the pipeline.
        """
        if not self._ensure_thread():
            return
        try:
            asyncio.run_coroutine_threadsafe(self._connect_all_async(), self._loop)
        except Exception as exc:
            logger.warning(f"connect_all failed to schedule: {exc}")

    async def _connect_all_async(self) -> None:
        """Coroutine body of :meth:`connect_all`.

        Legacy entries (command = whole command line) are repaired and, when
        at least one entry actually changed, the repaired list is best-effort
        persisted once. The connecting loop iterates the repaired entries.
        """
        servers = load_servers()

        # Repair on connect: apply normalization to each entry and persist
        # once when anything actually changed. Failures never abort connecting.
        repaired_servers: List[Dict[str, Any]] = []
        changed = False
        for entry in servers:
            try:
                normalized, _n = normalize_command_entry(dict(entry))
                if _n:
                    changed = True
                repaired_servers.append(normalized)
            except Exception:
                repaired_servers.append(entry)
        if changed:
            try:
                if not save_servers(repaired_servers):
                    logger.debug(
                        "_connect_all_async: repaired config save returned False"
                    )
            except Exception as exc:
                logger.debug(
                    f"_connect_all_async: repaired config save skipped: {exc}"
                )
        servers = repaired_servers

        if not any(entry.get("enabled", True) for entry in servers):
            return

        try:
            _sdk_ok, _sdk_hint = ensure_mcp_sdk(allow_install=False)
        except Exception:
            _sdk_ok, _sdk_hint = True, ""

        if not _sdk_ok:
            logger.warning(
                f"mcp package not installed — MCP disabled. {_sdk_hint}"
            )
            return

        for entry in servers:
            if not entry.get("enabled", True):
                continue
            name = entry.get("name", "")
            if not name:
                continue
            try:
                await self._connect_one_async(entry)
            except Exception as exc:
                logger.warning(f"MCP server «{name}» failed to connect: {exc}")
                self._connections[name] = {
                    "session": None,
                    "exit_stack": None,
                    "tools": [],
                    "connected": False,
                    "error": str(exc),
                    "timeout": entry.get("timeout", 60),
                    "target_agents": entry.get("target_agents", "all"),
                }

    def disconnect_all(self) -> None:
        """Close every connection in the background loop. Idempotent.

        Safe to call from ``atexit``; missing loop or connections are a no-op.
        """
        with self._lock:
            connections = list(self._connections.items())
            self._connections.clear()
            self._reverse_map.clear()

        if self._loop is None:
            return

        async def _close() -> None:
            for _name, info in connections:
                stack = info.get("exit_stack")
                if stack is not None:
                    try:
                        await stack.aclose()
                    except Exception as exc:
                        logger.debug(f"MCP exit stack close error: {exc}")

        try:
            self._run(_close(), timeout=20)
        except Exception as exc:
            logger.debug(f"disconnect_all error: {exc}")

    def list_definitions(self, role: Optional[str] = None) -> List[Dict[str, Any]]:
        """Return OpenAI-compatible tool schemas; ``[]`` when unavailable.

        Guarded against a not-yet-started manager: when the background loop
        is not running we return ``[]`` WITHOUT constructing the coroutine,
        which avoids ``RuntimeWarning: coroutine was never awaited`` when
        this is called before :meth:`connect_all` (for example from the TUI).

        ``role`` (optional) filters servers by their ``target_agents`` scope.
        """
        if not self._is_loop_running():
            return []
        try:
            return self._run(
                self._list_definitions_async(role=role), timeout=10
            ) or []
        except Exception as exc:
            logger.debug(f"list_definitions error: {exc}")
            return []

    async def _list_definitions_async(
        self, role: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """Coroutine body of :meth:`list_definitions`."""
        result: List[Dict[str, Any]] = []
        for name, info in self._connections.items():
            if not info.get("connected"):
                continue
            if not _matches_role(info.get("target_agents", "all"), role):
                continue
            for tool in info.get("tools", []):
                schema = tool.get("schema", {})
                result.append(
                    {
                        "type": "function",
                        "function": {
                            "name": tool["_prefixed_name"],
                            "description": (
                                f"[MCP server '{name}'] "
                                f"{schema.get('description', '') or ''}"
                            ),
                            "parameters": schema.get("parameters")
                            or {"type": "object", "properties": {}},
                        },
                    }
                )
        return result

    def call_tool(
        self,
        prefixed_name: str,
        arguments: Dict[str, Any],
        role: Optional[str] = None,
    ) -> str:
        """Invoke an MCP tool by its prefixed name. Never raises.

        Guards against a stopped background loop before constructing the
        coroutine, so a call made before :meth:`connect_all` cannot leak an
        un-awaited coroutine. All error paths return the canonical XML error
        form ``<!-- ERROR -->`` (compatible with the orchestrator heuristic).
        When ``role`` is provided and the target server is not scoped to that
        role, a canonical error is returned without touching the session.
        """
        if not self._is_loop_running():
            return _format_error("MCP manager is not running")

        target = self._reverse_map.get(prefixed_name)
        if target is None:
            return _format_error(f"MCP tool not found: {prefixed_name}")

        server, native_name = target
        info = self._connections.get(server, {})

        if role is not None and not _matches_role(
            info.get("target_agents", "all"), role
        ):
            return _format_error(
                f"MCP server '{server}' is not enabled for role '{role}'"
            )

        session = info.get("session")
        if session is None:
            return _format_error(f"MCP server '{server}' is not connected")

        timeout = float(info.get("timeout") or 60)
        try:
            return self._run(
                self._call_tool_async(session, native_name, arguments),
                timeout=timeout,
            )
        except Exception as exc:
            logger.warning(f"MCP call_tool '{prefixed_name}' failed: {exc}")
            return _format_error(f"MCP tool '{prefixed_name}' error: {exc}")

    async def _call_tool_async(
        self, session: Any, native_name: str, arguments: Dict[str, Any]
    ) -> str:
        """Coroutine body of :meth:`call_tool`."""
        result = await session.call_tool(native_name, arguments or {})
        # Best-effort project dir for artifact saving; never raises.
        _proj = None
        try:
            _proj = _MCP_ARTIFACT_ROOT()
        except Exception:
            try:
                _proj = os.getcwd()
            except Exception:
                _proj = None
        # Best-effort resolution of server for the current native tool name.
        _server = ""
        _tool = native_name or ""
        try:
            for prefixed, target in self._reverse_map.items():
                if target[1] == native_name:
                    _server = target[0]
                    break
        except Exception:
            _server = ""
        try:
            return _render_content(
                result,
                project_dir=_proj,
                server=_server,
                tool=_tool,
                arguments=arguments or {},
            )
        except Exception:
            return _render_content(result)

    def add_server(self, entry: Dict[str, Any]) -> Tuple[bool, str]:
        """Validate, persist and (optionally) connect a new server entry.

        Normalizes the entry first (a pasted whole command line is split
        into ``command`` + ``args``); the normalized dict is what gets
        validated/saved. Runs ``ensure_mcp_sdk(allow_install=False)`` before
        connecting; when the SDK is missing the entry is still saved and an
        actionable message is returned. Messages name the right remedy for
        each failure.
        """
        try:
            entry, notice = normalize_command_entry(dict(entry))
        except Exception:
            notice = None

        servers = load_servers()
        existing_names = [s.get("name", "") for s in servers]
        ok, msg = validate_server_entry(entry, existing_names)
        if not ok:
            return False, msg

        # Duplicate detection by canonical signature; any failure degrades to
        # the old add path (no duplicate detected).
        try:
            new_sig = _server_signature(entry)
            for existing in servers:
                try:
                    existing_sig = _server_signature(existing)
                except Exception:
                    continue
                if existing_sig == new_sig:
                    _dup_name = str(existing.get("name") or "")
                    return False, (
                        f"Такой сервер уже есть под именем «{_dup_name}». "
                        f"Чтобы включить его, используйте пункт [2]; "
                        f"чтобы проверить подключение — пункт [4]."
                    )
        except Exception as exc:
            logger.debug(f"add_server duplicate check skipped: {exc}")

        servers.append(entry)
        if not save_servers(servers):
            return False, (
                "Не удалось сохранить конфигурацию: ошибка записи. "
                "Проверьте права на каталог data/ и повторите."
            )

        try:
            _sdk_ok, _sdk_hint = ensure_mcp_sdk(allow_install=False)
        except Exception:
            _sdk_ok, _sdk_hint = True, ""

        if not _sdk_ok:
            _hint_text = _sdk_hint or SDK_INSTALL_HINT
            return False, (
                f"Сервер сохранён, но подключение невозможно: {_hint_text} "
                f"Установите SDK: пункт [5], затем проверьте подключение: пункт [4]."
            )

        if not entry.get("enabled", True):
            success_msg = (
                "Сервер сохранён без подключения (отключён). Включите: пункт [2]."
            )
            if notice:
                success_msg += f" {notice}"
            return True, success_msg

        if not self._ensure_thread():
            return False, (
                "Не удалось запустить фоновый поток MCP. "
                "Проверьте подключение: пункт [4]."
            )

        try:
            timeout = float(entry.get("timeout") or 60) + 30
            self._run(self._connect_one_async(entry), timeout=timeout)
        except Exception as exc:
            text = str(exc)
            if "No module named 'mcp'" in text or "ModuleNotFoundError" in text:
                _hint_text = _sdk_hint or SDK_INSTALL_HINT
                return False, (
                    f"Сервер сохранён, подключение невозможно: {_hint_text} "
                    f"Установите SDK: пункт [5], затем проверьте подключение: пункт [4]."
                )
            _cmd_name = ""
            try:
                _cmd_name = str(entry.get("command") or "").strip().lower()
            except Exception:
                _cmd_name = ""
            _text_lower = text.lower()
            _is_uv = _cmd_name in ("uv", "uvx")
            _mentions_uv = (
                "uv/uvx" in _text_lower or "pip install uv" in _text_lower
            )
            if _is_uv or _mentions_uv:
                return False, (
                    f"Сервер сохранён, подключение не удалось: {exc}. "
                    f"{uv_install_hint()} Проверьте подключение: пункт [4]."
                )
            return False, (
                f"Сервер сохранён, подключение не удалось: {exc}. "
                f"Проверьте подключение: пункт [4]."
            )

        success_msg = "Сервер успешно добавлен"
        if notice:
            success_msg += f". {notice}"
        success_msg += ". Проверьте подключение: пункт [4]."
        return True, success_msg

    def remove_server(self, name: str) -> Tuple[bool, str]:
        """Disconnect the server and remove it from the config atomically.

        Removal only reports success after a read-back confirms the name is
        genuinely gone — the false "Сервер удалён" message is impossible.
        Works without a running background loop (no ``_ensure_thread``).
        The canonical stored name (not the caller's argument) is used when
        disconnecting.
        """
        try:
            from app.mcp.config_store import MCP_CONFIG_PATH as _CFG_PATH
        except Exception:
            _CFG_PATH = "data/mcp_servers.json"

        try:
            servers = load_servers()
        except Exception as exc:
            logger.debug(f"remove_server load_servers error: {exc}")
            servers = []

        target = str(name).strip().casefold()

        def _matches(s: Any) -> bool:
            """Return True when the config entry's name matches ``target``."""
            if not isinstance(s, dict):
                return False
            return str(s.get("name", "")).strip().casefold() == target

        remaining = [s for s in servers if not _matches(s)]

        if len(remaining) == len(servers):
            return (
                False,
                f"Сервер «{name}» не найден в конфигурации. "
                f"Возможно, он уже удалён.",
            )

        # Resolve the canonical stored name BEFORE persisting so the
        # disconnect call targets the actual stored key, not the raw argument.
        canonical_name = str(name)
        for _s in servers:
            if _matches(_s):
                try:
                    canonical_name = str(_s.get("name") or name)
                except Exception:
                    canonical_name = str(name)
                break

        try:
            write_ok = save_servers(remaining)
        except Exception as exc:
            logger.debug(f"remove_server save_servers error: {exc}")
            write_ok = False
        if not write_ok:
            return (
                False,
                f"Не удалось удалить сервер «{name}»: ошибка записи "
                f"{_CFG_PATH}. Проверьте права на каталог data/ и повторите.",
            )

        # Read-back verification: report a failure if the name is still there.
        try:
            verify = load_servers()
        except Exception as exc:
            logger.debug(f"remove_server verify error: {exc}")
            verify = []
        if any(
            isinstance(s, dict)
            and str(s.get("name", "")).strip().casefold() == target
            for s in verify
        ):
            return (
                False,
                f"Не удалось удалить сервер «{name}»: ошибка записи "
                f"{_CFG_PATH}. Проверьте права на каталог data/ и повторите.",
            )

        # Best-effort disconnect after verified persistence — use the canonical
        # stored name so case-insensitive callers close the right connection.
        if self._loop is not None:
            try:
                self._run(self._disconnect_one_async(canonical_name), timeout=20)
            except Exception as exc:
                logger.debug(f"remove_server disconnect error: {exc}")

        with self._lock:
            for key in list(self._connections.keys()):
                if str(key).strip().casefold() == target:
                    self._connections.pop(key, None)
            self._reverse_map = {
                k: v for k, v in self._reverse_map.items()
                if str(v[0]).strip().casefold() != target
            }

        return True, f"Сервер «{name}» удалён. Файлы .ai-agent/mcp_outputs/ сохранены."

    async def _disconnect_one_async(self, name: str) -> None:
        """Coroutine body: close a single server's exit stack (bounded).

        Exact-key lookup first; case-insensitive fallback when the exact key
        misses. Stack close is awaited under ``asyncio.wait_for(..., 10)``;
        timeouts and any exceptions are swallowed after a debug log. Never
        raises and never blocks beyond the 10-second bound.
        """
        info = self._connections.get(name)
        matched_key = name
        if not info:
            try:
                _target = str(name).strip().casefold()
                for key in list(self._connections.keys()):
                    if str(key).strip().casefold() == _target:
                        matched_key = key
                        info = self._connections.get(key)
                        break
            except Exception:
                info = None
        if not info:
            return
        stack = info.get("exit_stack")
        if stack is None:
            return
        try:
            await asyncio.wait_for(stack.aclose(), timeout=10)
        except asyncio.TimeoutError:
            logger.debug(f"MCP close timed out for {matched_key}")
        except Exception as exc:
            logger.debug(f"MCP close error for {matched_key}: {exc}")

    def set_enabled(self, name: str, enabled: bool) -> Tuple[bool, str]:
        """Update ``enabled`` and connect/disconnect accordingly.

        Lookup is tolerant: exact match first, then strip/casefold fallback.
        The canonical stored name is used for every subsequent operation so
        ``_connections`` / ``_reverse_map`` are cleaned up correctly even if
        the caller passes a differently-cased or whitespace-padded name.
        Persists the flag first; only after persistence is verified does
        runtime connectivity change. Returns a ``(ok, message)`` tuple and
        never raises — a failed connect is reported as ``ok=False``.
        """
        servers = load_servers()
        entry: Optional[Dict[str, Any]] = None
        canonical_name = str(name)
        for s in servers:
            if s.get("name") == name:
                s["enabled"] = enabled
                entry = s
                try:
                    canonical_name = str(s.get("name") or name)
                except Exception:
                    canonical_name = str(name)
                break
        if entry is None:
            _target = str(name).strip().casefold()
            for s in servers:
                try:
                    if str(s.get("name", "")).strip().casefold() == _target:
                        s["enabled"] = enabled
                        entry = s
                        canonical_name = str(s.get("name") or name)
                        break
                except Exception:
                    continue
        if entry is None:
            return False, f"Сервер «{name}» не найден в конфигурации."

        try:
            saved = save_servers(servers)
        except Exception as exc:
            logger.debug(f"set_enabled save error: {exc}")
            saved = False
        if not saved:
            return (
                False,
                f"Не удалось сохранить состояние сервера «{canonical_name}»: "
                f"ошибка записи. Повторите.",
            )

        if enabled:
            if not self._ensure_thread():
                return (
                    False,
                    f"Сервер «{canonical_name}» включён в конфиге, но фоновый поток MCP "
                    f"не запустился. Проверьте подключение: пункт [4].",
                )
            if self._connections.get(canonical_name, {}).get("connected"):
                return (
                    True,
                    f"Сервер «{canonical_name}» включён. Нажмите [4], чтобы проверить подключение.",
                )
            try:
                timeout = float(entry.get("timeout") or 60) + 30
                self._run(self._connect_one_async(entry), timeout=timeout)
            except Exception as exc:
                logger.warning(
                    f"set_enabled(connect) failed for {canonical_name}: {exc}"
                )
                _effective_cmd = ""
                try:
                    _norm_copy, _n = normalize_command_entry(dict(entry))
                    _effective_cmd = str(_norm_copy.get("command") or "").strip().lower()
                except Exception:
                    _effective_cmd = str(entry.get("command") or "").strip().lower()
                _is_uv = _effective_cmd in ("uv", "uvx")
                _text_lower = str(exc).lower()
                _mentions_uv = (
                    "uv/uvx" in _text_lower or "pip install uv" in _text_lower
                )
                base_msg = (
                    f"Сервер «{canonical_name}» включён в конфиге, но подключиться не удалось: "
                    f"{exc}. Проверьте подключение: пункт [4]."
                )
                if _is_uv or _mentions_uv:
                    base_msg += f" {uv_install_hint()}"
                return False, base_msg
            return (
                True,
                f"Сервер «{canonical_name}» включён. Нажмите [4], чтобы проверить подключение.",
            )

        if self._loop is not None:
            try:
                self._run(
                    self._disconnect_one_async(canonical_name), timeout=20
                )
            except Exception as exc:
                logger.debug(
                    f"set_enabled(disable) failed for {canonical_name}: {exc}"
                )
        with self._lock:
            _target_cf = str(canonical_name).strip().casefold()
            for key in list(self._connections.keys()):
                if str(key).strip().casefold() == _target_cf:
                    self._connections.pop(key, None)
            self._reverse_map = {
                k: v for k, v in self._reverse_map.items()
                if str(v[0]).strip().casefold() != _target_cf
            }
        return (
            True,
            f"Сервер «{canonical_name}» выключен. Нажмите [1], чтобы добавить другой сервер, "
            f"или Esc — назад.",
        )

    def test_connection(self, name: str) -> Tuple[bool, str]:
        """Open a throwaway connection, initialize and list tools.

        Runs an ``ensure_mcp_sdk(allow_install=False)`` pre-check first; if the
        SDK is missing, an actionable error is returned. The stored entry is
        normalized before use so a legacy whole-command-line also tests
        cleanly. A uv/uvx hint is appended only when relevant and not already
        present in the message.
        """
        try:
            _sdk_ok, _sdk_hint = ensure_mcp_sdk(allow_install=False)
        except Exception:
            _sdk_ok, _sdk_hint = True, ""
        if not _sdk_ok:
            return False, f"MCP SDK недоступен: {_sdk_hint}"

        servers = load_servers()
        entry = next((s for s in servers if s.get("name") == name), None)
        if entry is None:
            try:
                _target_cf = str(name).strip().casefold()
                entry = next(
                    (s for s in servers
                     if str(s.get("name", "")).strip().casefold() == _target_cf),
                    None,
                )
            except Exception:
                entry = None
        if entry is None:
            return False, f"Сервер «{name}» не найден"

        try:
            effective_entry, _notice = normalize_command_entry(dict(entry))
        except Exception:
            effective_entry = entry

        if not self._ensure_thread():
            return False, "Не удалось запустить фоновый поток MCP"

        if not self._is_loop_running():
            return False, "MCP manager is not running"

        try:
            timeout = float(effective_entry.get("timeout") or 60) + 30
            return self._run(
                self._test_connection_async(effective_entry), timeout=timeout
            )
        except Exception as exc:
            text = str(exc)
            if "No module named 'mcp'" in text or "ModuleNotFoundError" in text:
                return False, f"MCP SDK недоступен: {_sdk_hint}. python -m pip install mcp"
            message = f"Ошибка подключения: {exc}"
            try:
                _cmd_name = str(effective_entry.get("command") or "").strip().lower()
            except Exception:
                _cmd_name = ""
            _is_uv = _cmd_name in ("uv", "uvx")
            _text_lower = text.lower()
            _mentions_uv = (
                "uv/uvx" in _text_lower or "pip install uv" in _text_lower
            )
            if (_is_uv or _mentions_uv) and "pip install uv" not in message:
                message = f"{message} {uv_install_hint()}"
            return False, message

    async def _test_connection_async(
        self, entry: Dict[str, Any]
    ) -> Tuple[bool, str]:
        """Coroutine body of :meth:`test_connection`."""
        from contextlib import AsyncExitStack

        stack = AsyncExitStack()
        try:
            session = await _open_session(entry, stack)
            await session.initialize()
            response = await session.list_tools()
            tools = getattr(response, "tools", []) or []
            names = ", ".join(getattr(t, "name", "?") for t in tools[:5])
            return True, f"OK: {len(tools)} инструментов: {names}"
        except Exception as exc:
            return False, str(exc)
        finally:
            try:
                await stack.aclose()
            except Exception:
                pass

    def status(self) -> List[Dict[str, Any]]:
        """Return a status snapshot suitable for menu rendering.

        Purely additive: every legacy key keeps its meaning; ``command`` and
        ``args`` expose which launcher is configured — derived from the
        normalized entry so the menu shows the effective launcher
        (``command="uvx"``, ``args=["blenderwright"]``) instead of an
        unusable combined line.
        """
        servers = load_servers()
        result: List[Dict[str, Any]] = []
        for entry in servers:
            name = entry.get("name", "")
            info = self._connections.get(name, {})
            try:
                normalized, _notice = normalize_command_entry(dict(entry))
            except Exception:
                normalized = entry
            result.append(
                {
                    "name": name,
                    "transport": entry.get("transport", ""),
                    "enabled": entry.get("enabled", True),
                    "connected": bool(info.get("connected")),
                    "tool_count": len(info.get("tools", [])),
                    "error": info.get("error"),
                    "target_agents": entry.get("target_agents", "all"),
                    "command": normalized.get("command") or "",
                    "args": list(normalized.get("args") or []),
                }
            )
        return result

    # -------------------------------------------------------- connecting
    async def _connect_one_async(self, entry: Dict[str, Any]) -> None:
        """Connect a single server and cache its tools / prefixed names."""
        name = entry.get("name", "")
        if not name:
            return

        with self._lock:
            self._reverse_map = {
                k: v for k, v in self._reverse_map.items() if v[0] != name
            }

        from contextlib import AsyncExitStack

        stack = AsyncExitStack()
        try:
            session = await _open_session(entry, stack)
            await session.initialize()
            response = await session.list_tools()

            tools: List[Dict[str, Any]] = []
            used_names: set = set()
            for tool in getattr(response, "tools", []) or []:
                native_name = getattr(tool, "name", "")
                prefixed = _prefixed_tool_name(name, native_name, used_names)
                used_names.add(prefixed)
                tools.append(
                    {
                        "_native_name": native_name,
                        "_prefixed_name": prefixed,
                        "schema": {
                            "description": getattr(tool, "description", "") or "",
                            "parameters": getattr(tool, "input_schema", None)
                            or getattr(tool, "inputSchema", None)
                            or {"type": "object", "properties": {}},
                        },
                    }
                )

            self._connections[name] = {
                "session": session,
                "exit_stack": stack,
                "tools": tools,
                "connected": True,
                "error": None,
                    "timeout": entry.get("timeout", 60),
                    "target_agents": entry.get("target_agents", "all"),
            }

            with self._lock:
                for tool in tools:
                    self._reverse_map[tool["_prefixed_name"]] = (
                        name,
                        tool["_native_name"],
                    )
        except Exception as exc:
            try:
                await stack.aclose()
            except Exception:
                pass
            self._connections[name] = {
                "session": None,
                "exit_stack": None,
                "tools": [],
                "connected": False,
                "error": str(exc),
                    "timeout": entry.get("timeout", 60),
                    "target_agents": entry.get("target_agents", "all"),
            }
            raise


_singleton_lock = threading.Lock()
_singleton_instance: Optional[MCPManager] = None


def _get_mcp_manager() -> MCPManager:
    """Return the process-wide :class:`MCPManager` singleton (thread-safe)."""
    global _singleton_instance
    if _singleton_instance is None:
        with _singleton_lock:
            if _singleton_instance is None:
                _singleton_instance = MCPManager()
    return _singleton_instance


def get_mcp_manager() -> MCPManager:
    """Public accessor for the MCP manager singleton."""
    return _get_mcp_manager()