"""Fault-tolerant storage for MCP server configuration.

Mirrors the ``app/tui/settings_io.py`` pattern: never raises, atomic writes,
loss-less round-trip. Configuration lives in ``data/mcp_servers.json``.
"""

from __future__ import annotations
# duplicate import removed (single occurrence kept below)

import json
import logging
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

_APP_ROOT = Path(__file__).resolve().parent.parent.parent
MCP_CONFIG_PATH = _APP_ROOT / "data" / "mcp_servers.json"
_LEGACY_CONFIG_PATH = Path("data") / "mcp_servers.json"

_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,32}$")
_TRANSPORTS = {"stdio", "http", "sse"}
_TARGET_AGENTS = {"orchestrator", "tester", "all"}

#: Single source of truth for transport explanations rendered by both UIs and
#: reused by the validator messages. Must stay a superset-equivalent of
#: ``_TRANSPORTS`` — ``_TRANSPORTS`` and ``TRANSPORT_DESCRIPTIONS`` must never
#: diverge: the UI help and the validator draw from the same vocabulary.
TRANSPORT_DESCRIPTIONS: Dict[str, str] = {
    "stdio": (
        "Локальная программа, запускаемая как дочерний процесс "
        "(например npx, uvx, python); обмен данными идёт через stdin/stdout. "
        "Выбор по умолчанию."
    ),
    "http": (
        "Удалённый сервер по URL через streamable HTTP "
        "(современный удалённый MCP)."
    ),
    "sse": (
        "Удалённый сервер по URL через устаревший протокол Server-Sent "
        "Events (только для старых серверов)."
    ),
}


def load_servers() -> List[Dict[str, Any]]:
    """Load MCP server entries (never raises).

    Reads the absolute, CWD-independent :data:`MCP_CONFIG_PATH`; returns
    ``[]`` for missing/corrupt/non-list content. When the canonical file is
    missing and the legacy CWD-relative path is a physically distinct
    existing file, its list is loaded and best-effort migrated to the
    canonical path (a failed migration never affects the returned data).
    """
    path = MCP_CONFIG_PATH
    try:
        if path.exists():
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, list):
                logger.warning(f"MCP config is not a list: {path}")
                return []
            return data

        # -------- Legacy migration on read --------
        try:
            legacy = _LEGACY_CONFIG_PATH
            try:
                same = legacy.resolve() == path.resolve()
            except Exception:
                same = False
            if same:
                return []
            if not legacy.exists():
                return []
            with open(legacy, "r", encoding="utf-8") as f:
                legacy_data = json.load(f)
            if not isinstance(legacy_data, list):
                logger.warning(f"Legacy MCP config is not a list: {legacy}")
                return []
            if legacy_data:
                try:
                    save_servers(legacy_data)
                except Exception as exc:
                    logger.debug(f"Legacy migration write skipped: {exc}")
            return legacy_data
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning(f"Failed to load legacy MCP servers: {exc}")
            return []
        except Exception as exc:
            logger.warning(f"Legacy migration probe failed: {exc}")
            return []
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning(f"Failed to load MCP servers from {path}: {exc}")
        return []



def save_servers(servers: List[Dict[str, Any]]) -> bool:
    """Atomically persist ``servers``; returns a success flag. Never raises."""
    path = MCP_CONFIG_PATH
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=".mcp-", suffix=".json", dir=str(path.parent)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(servers, f, ensure_ascii=False, indent=2)
            os.replace(tmp_name, path)
        except Exception:
            try:
                os.remove(tmp_name)
            except OSError:
                pass
            raise
        return True
    except (OSError, TypeError) as exc:
        logger.warning(f"Failed to save MCP servers to {path}: {exc}")
        return False


def validate_server_entry(
    entry: Dict[str, Any], existing_names: List[str]
) -> Tuple[bool, str]:
    """Validate an MCP server entry for storage.

    Required fields: ``name`` (unique, ``[a-zA-Z0-9_-]{1,32}``),
    ``transport`` in ``{"stdio", "http", "sse"}``. For ``stdio`` a
    ``command`` is required; for ``http``/``sse`` a ``url`` is required.
    Optional fields: ``args: List[str]``, ``env: Dict[str, str]``,
    ``enabled: bool`` (default True), ``timeout: int`` (default 60).

    Each failure returns an explanatory Russian message with a valid example.
    """
    if not isinstance(entry, dict):
        return False, "Запись должна быть словарём. Пример корректной записи: {\"name\": \"fetch\", \"transport\": \"stdio\", \"command\": \"uvx\", \"args\": [\"mcp-server-fetch\"]}"

    name = entry.get("name")
    if not isinstance(name, str) or not _NAME_RE.match(name):
        return False, (
            "Недопустимое имя сервера. Имя — произвольный идентификатор латиницей, "
            "цифрами, '_' или '-' (1..32 символа, уникальный). Пример: \"fetch\". "
            "Пример корректной записи: {\"name\": \"fetch\", \"transport\": \"stdio\", "
            "\"command\": \"uvx\", \"args\": [\"mcp-server-fetch\"]}"
        )
    if name in existing_names:
        return False, (
            f"Сервер с именем «{name}» уже существует — выберите другое имя. "
            "Пример корректной записи: {\"name\": \"fetch2\", \"transport\": \"stdio\", "
            "\"command\": \"uvx\", \"args\": [\"mcp-server-fetch\"]}"
        )

    transport = entry.get("transport")
    if transport not in _TRANSPORTS:
        try:
            _help_text = "\n".join(transport_help_lines())
            return False, (
                "Недопустимый transport. Возможные значения: "
                "stdio=локальная программа, http=удалённый URL, sse=удалённый URL (legacy). "
                + _help_text + "\n"
                "Пример корректной записи: {\"name\": \"fetch\", \"transport\": \"stdio\", "
                "\"command\": \"uvx\", \"args\": [\"mcp-server-fetch\"]}"
            )
        except Exception:
            return False, (
                "Недопустимый transport. Возможные значения: "
                "stdio=локальная программа, http=удалённый URL, sse=удалённый URL (legacy). "
                "Пример корректной записи: {\"name\": \"fetch\", \"transport\": \"stdio\", "
                "\"command\": \"uvx\", \"args\": [\"mcp-server-fetch\"]}"
            )

    if transport == "stdio":
        command = entry.get("command")
        if not isinstance(command, str) or not command.strip():
            try:
                _rule = (
                    "Поле command должно содержать ТОЛЬКО имя исполняемого файла "
                    "(например uvx, npx, python), а аргументы указываются отдельно в поле args. "
                )
                _example_line = f"Допустимый пример: {transport_example('stdio')}. "
                return False, (
                    "Для transport=stdio обязателен параметр command — команда запуска "
                    "локальной программы. Примеры: \"uvx mcp-server-fetch\", "
                    "\"npx -y @modelcontextprotocol/server-filesystem C:\\\\path\", "
                    "\"python -m mcp_server_git\". "
                    + _rule + _example_line +
                    "Пример корректной записи: {\"name\": \"fetch\", \"transport\": \"stdio\", "
                    "\"command\": \"uvx\", \"args\": [\"mcp-server-fetch\"]}"
                )
            except Exception:
                return False, (
                    "Для transport=stdio обязателен параметр command — команда запуска "
                    "локальной программы. Примеры: \"uvx mcp-server-fetch\", "
                    "\"npx -y @modelcontextprotocol/server-filesystem C:\\\\path\", "
                    "\"python -m mcp_server_git\". "
                    "Пример корректной записи: {\"name\": \"fetch\", \"transport\": \"stdio\", "
                    "\"command\": \"uvx\", \"args\": [\"mcp-server-fetch\"]}"
                )
    else:
        url = entry.get("url")
        if not isinstance(url, str) or not url.strip():
            return False, (
                f"Для transport={transport} обязателен параметр url — адрес "
                "удалённого MCP-сервера. Пример: \"https://example.com/mcp\". "
                f"Пример корректной записи: {{\"name\": \"remote\", \"transport\": \"{transport}\", "
                "\"url\": \"https://example.com/mcp\"}"
            )

    args = entry.get("args")
    if args is not None and not isinstance(args, list):
        return False, (
            "Поле args должно быть списком строк. Пример: [\"mcp-server-fetch\"]. "
            "Пример корректной записи: {\"name\": \"fetch\", \"transport\": \"stdio\", "
            "\"command\": \"uvx\", \"args\": [\"mcp-server-fetch\"]}"
        )
    if isinstance(args, list):
        for a in args:
            if not isinstance(a, str):
                return False, (
                    "Все элементы args должны быть строками. "
                    "Пример: [\"mcp-server-fetch\", \"--flag\"]"
                )

    env = entry.get("env")
    if env is not None and not isinstance(env, dict):
        return False, (
            "Поле env должно быть словарём. Значения env — ТОЛЬКО строки. "
            "Пример: {\"API_KEY\": \"secret\"}"
        )
    if isinstance(env, dict):
        for k, v in env.items():
            if not isinstance(k, str) or not isinstance(v, str):
                return False, (
                    "Все значения env должны быть строками (не числа, не null). "
                    "Пример: {\"API_KEY\": \"secret\"}"
                )

    target_agents = entry.get("target_agents", "all")
    if target_agents not in _TARGET_AGENTS:
        return False, (
            "target_agents должен быть одним из: orchestrator, tester, all "
            "(определяет, какие агенты видят инструменты этого сервера). "
            "Пример корректной записи: {\"name\": \"fetch\", \"transport\": \"stdio\", "
            "\"command\": \"uvx\", \"args\": [\"mcp-server-fetch\"], \"target_agents\": \"all\"}"
        )

    timeout = entry.get("timeout")
    if timeout is not None and not isinstance(timeout, int):
        return False, (
            "timeout должен быть целым положительным числом (секунды). "
            "Пример: 60"
        )
    if isinstance(timeout, int) and timeout <= 0:
        return False, "timeout должен быть положительным целым числом (секунды), например 60"

    return True, "OK"




def normalize_command_entry(
    entry: Dict[str, Any]
) -> Tuple[Dict[str, Any], Optional[str]]:
    """Repair a whole command line stored in the ``command`` field.

    Only applies when ``transport == "stdio"``. Windows absolute paths with
    spaces are preserved verbatim and are never split; normalization is
    skipped entirely when the whole string resolves as a single launcher
    (an existing executable, a PATH hit, or a Windows drive-letter/UNC path).
    Never mutates the input dict (returns a shallow copy; a new ``args`` list
    when splitting) and never raises. Idempotent: re-applying to its own
    output returns ``notice=None`` and an unchanged dict.

    Returns:
        ``(normalized_copy, notice_or_None)``.
    """
    if not isinstance(entry, dict):
        return {}, None

    copy = dict(entry)
    if copy.get("transport") != "stdio":
        return copy, None

    command = copy.get("command")
    if not isinstance(command, str) or not command.strip():
        return copy, None

    # R1 — fast path: no whitespace and no surrounding quotes.
    _has_ws = any(ch.isspace() for ch in command)
    _has_quotes = (
        len(command) >= 2
        and command[0] == command[-1]
        and command[0] in ('"', "'")
    )
    if not _has_ws and not _has_quotes:
        return copy, None

    # Deferred import avoids a module-level import cycle. Fail safe: return the
    # entry unchanged rather than applying an unguarded split — an unguarded
    # split is precisely the data-corrupting path this function fixes.
    try:
        from app.mcp.bootstrap import (
            is_single_launcher,
            split_command_line,
            strip_matching_quotes,
        )
    except Exception as exc:
        logger.debug(f"normalize_command_entry import skipped: {exc}")
        return dict(entry), None

    raw = command.strip()
    dequoted = strip_matching_quotes(raw)

    # R2 — single-launcher guard: never split a whole executable path.
    try:
        if is_single_launcher(dequoted):
            if dequoted != raw:
                new_copy = dict(copy)
                new_copy["command"] = dequoted
                notice = (
                    'Убраны обрамляющие кавычки вокруг пути к исполняемому файлу: '
                    f'command="{dequoted}"'
                )
                return new_copy, notice
            return copy, None
    except Exception:
        pass

    # R3 — quoted single token: `"uvx"` -> `uvx`.
    if _has_quotes and not any(ch.isspace() for ch in dequoted):
        new_copy = dict(copy)
        new_copy["command"] = dequoted
        notice = f'Убраны обрамляющие кавычки вокруг команды: command="{dequoted}"'
        return new_copy, notice

    # R4 — genuine command line (unchanged behaviour): split into head + tail.
    if not _has_ws:
        return copy, None

    try:
        head, tail = split_command_line(command)
    except Exception:
        return copy, None

    if not tail:
        return copy, None

    existing = copy.get("args")
    extra: List[str] = []
    if isinstance(existing, list):
        for item in existing:
            try:
                extra.append(str(item))
            except Exception:
                continue

    new_copy = dict(copy)
    new_copy["command"] = head
    new_copy["args"] = tail + extra

    notice = (
        f'Команда содержала аргументы — они перенесены в args: '
        f'command="{head}", args={tail!r}'
    )
    return new_copy, notice




def transport_help_lines() -> List[str]:
    """Return ready-to-render Russian lines describing MCP transports.

    Pure, never raises, no I/O. Uses :data:`TRANSPORT_DESCRIPTIONS` so the
    wording can never drift from the validator vocabulary. Each line includes
    a concrete valid example rendered by :func:`transport_example`.
    """
    stdio_desc = TRANSPORT_DESCRIPTIONS.get("stdio", "")
    http_desc = TRANSPORT_DESCRIPTIONS.get("http", "")
    sse_desc = TRANSPORT_DESCRIPTIONS.get("sse", "")
    return [
        "Что такое transport и когда его выбирать:",
        f'  • stdio — {stdio_desc} Пример: {transport_example("stdio")}',
        f'  • http  — {http_desc} Пример: {transport_example("http")}',
        f'  • sse   — {sse_desc} Пример: {transport_example("sse")}',
        "Правило: если не уверены — локальная программа → stdio, "
        "удалённый адрес → http; sse — только для старых серверов.",
    ]



def transport_example(transport: str) -> str:
    """Return a one-line JSON-shaped valid entry for the given transport.

    ``stdio`` yields ``command`` + ``args``; ``http``/``sse`` yield ``url``.
    Unknown transport values return the ``stdio`` example (never raises).
    """
    if transport == "http":
        return '{"name": "remote", "transport": "http", "url": "https://example.com/mcp"}'
    if transport == "sse":
        return '{"name": "remote", "transport": "sse", "url": "https://example.com/sse"}'
    return '{"name": "fetch", "transport": "stdio", "command": "uvx", "args": ["mcp-server-fetch"]}'



def default_entry(
    name: str, transport: str, target_agents: str = "all"
) -> Dict[str, Any]:
    """Build a config entry with sensible defaults."""
    return {
        "name": name,
        "transport": transport,
        "command": None,
        "args": [],
        "env": {},
        "url": None,
        "enabled": True,
        "timeout": 60,
        "target_agents": target_agents if target_agents in _TARGET_AGENTS else "all",
    }
