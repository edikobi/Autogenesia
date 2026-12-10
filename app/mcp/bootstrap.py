"""Consent-gated MCP SDK installation plus launcher resolution/hints.

All functions are synchronous, pure w.r.t. config, never raise, and never
mutate process globals other than ``importlib.invalidate_caches()``.
"""

from __future__ import annotations
import shlex
from pathlib import Path

import importlib
import importlib.util
import logging
import os
import re
import shutil
import subprocess
import sys
import sysconfig
# duplicate typing import removed (single occurrence kept below)
from typing import List, Optional, Tuple

logger = logging.getLogger(__name__)

SDK_INSTALL_HINT = (
    'SDK mcp не установлен. Нажмите "Установить SDK" в меню MCP или выполните: '
    "python -m pip install mcp"
)


def ensure_mcp_sdk(allow_install: bool = False) -> Tuple[bool, str]:
    """Ensure the ``mcp`` SDK is importable; optionally install it.

    Args:
        allow_install: When True and the SDK is missing, run a bounded
            ``pip install mcp>=1.2.0`` using the current interpreter.

    Returns:
        (ok, human_readable_message). Never raises.
    """
    try:
        found = importlib.util.find_spec("mcp") is not None
    except Exception:
        found = False

    if found:
        return True, "SDK mcp установлен и доступен."

    if not allow_install:
        return False, SDK_INSTALL_HINT

    try:
        result = subprocess.run(
            [sys.executable, "-m", "pip", "install", "mcp>=1.2.0"],
            capture_output=True,
            text=True,
            timeout=300,
        )
    except Exception as exc:
        logger.warning(f"pip install mcp failed: {exc}")
        return False, f"Не удалось установить SDK mcp: {exc}. {SDK_INSTALL_HINT}"

    try:
        importlib.invalidate_caches()
    except Exception:
        pass

    try:
        found = importlib.util.find_spec("mcp") is not None
    except Exception:
        found = False

    if found:
        return True, "SDK mcp успешно установлен."

    tail = ""
    try:
        tail = (result.stderr or result.stdout or "")[-400:]
    except Exception:
        tail = ""
    return False, f"Установка SDK mcp не удалась. {tail} {SDK_INSTALL_HINT}"



def strip_matching_quotes(value: str) -> str:
    """Remove exactly one matching outer quote pair from ``value``.

    Non-``str`` input yields ``""`` (never raises). The value is returned
    unchanged unless it is at least two characters long and its first and
    last characters are the same character that is either ``"`` or ``'``.
    In that case the interior is returned with the outer pair stripped —
    no unescaping is performed, so Windows backslashes survive literally
    (e.g. ``"C:\\Program Files\\uv\\uvx.exe"`` -> ``C:\\Program Files\\uv\\uvx.exe``).
    """
    if not isinstance(value, str):
        return ""
    if len(value) < 2:
        return value
    first = value[0]
    last = value[-1]
    if first == last and first in ('"', "'"):
        return value[1:-1]
    return value



_WIN_ABSOLUTE_PATH_RE = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\)")


def looks_like_absolute_path(value: str) -> bool:
    """Return True when ``value`` looks like an absolute executable path.

    Deterministic, never raises:
    - non-``str`` / empty -> ``False``;
    - ``True`` when the value starts with ``/`` (POSIX absolute);
    - on Windows (``os.name == "nt"``) also ``True`` for a drive-letter prefix
      (``<letter>:<slash-or-backslash>``) or a UNC prefix (``\\\\``).
    The compiled window-path pattern is applied only on Windows.
    """
    if not isinstance(value, str) or not value:
        return False
    if value.startswith("/"):
        return True
    if os.name == "nt":
        try:
            if _WIN_ABSOLUTE_PATH_RE.match(value):
                return True
        except Exception:
            return False
    return False



def is_single_launcher(value: str) -> bool:
    """Return True when ``value`` is one executable that must never be split.

    The single decision point answering "is this whole string one executable,
    so it must never be split?". Returns ``True`` if ANY holds, otherwise
    ``False``; empty/whitespace/non-``str`` -> ``False``; never raises.

    1. ``Path(value).is_file()`` — an existing executable path (spaces allowed).
    2. ``shutil.which(value)`` — the whole string resolves via PATH lookup.
    3. ``looks_like_absolute_path(value) and os.name == "nt"`` — a Windows
       drive-letter/UNC path is never split even when the file is missing: a
       missing path must be *reported*, never *shredded*. Deliberately
       Windows-only so a POSIX ``/usr/bin/python -m foo`` command line still
       splits correctly.

    Every probe is individually guarded so an unusable path name degrades to
    ``False`` instead of crashing.
    """
    if not isinstance(value, str):
        return False
    candidate = value.strip()
    if not candidate:
        return False
    try:
        if Path(candidate).is_file():
            return True
    except Exception:
        pass
    try:
        if shutil.which(candidate):
            return True
    except Exception:
        pass
    try:
        if looks_like_absolute_path(candidate) and os.name == "nt":
            return True
    except Exception:
        pass
    return False



def _tokenize_command_line(line: str) -> List[str]:
    """Platform-correct shell-like tokenisation. Never raises.

    Shared by :func:`split_command_line` and :func:`split_args_line`.
    Non-``str`` / empty / whitespace-only input yields ``[]``.

    ``shlex`` follows Unix shell rules; its POSIX mode treats ``\\`` as an
    escape and thus destroys Windows backslash paths. On Windows we therefore
    use ``shlex.split(line, posix=False)`` (which keeps backslashes intact and
    preserves the quote characters inside tokens), then dequote every token
    through :func:`strip_matching_quotes`. On POSIX the standard
    ``shlex.split`` matches the shell. Any parse failure falls back to
    ``line.split()``; never raises.
    """
    if not isinstance(line, str) or not line.strip():
        return []
    try:
        if os.name == "nt":
            raw = shlex.split(line, posix=False)
            cleaned: List[str] = []
            for token in raw:
                try:
                    cleaned.append(strip_matching_quotes(token))
                except Exception:
                    cleaned.append(token)
            return cleaned
        return shlex.split(line)
    except Exception:
        try:
            return line.split()
        except Exception:
            return []


def _resolve_with_helpers(command: str) -> str:
    """Best-effort resolution using shutil.which and executable_resolver.

    ``resolve_executable`` returns the original name unchanged when lookup
    fails; such a passthrough (a value equal to ``command``, or a value that is
    not an existing file / absolute path) is treated as **not resolved**
    (``""``). ``shutil.which()`` remains the primary resolver. An absolute
    path to an existing executable file is accepted as resolved.
    """
    resolved = ""
    try:
        resolved = shutil.which(command) or ""
    except Exception:
        resolved = ""

    try:
        from app.utils.executable_resolver import resolve_executable
        resolved2 = resolve_executable(command) or ""
        if resolved2 and resolved2 != command:
            from pathlib import Path as _Path
            try:
                if _Path(resolved2).is_file():
                    return resolved2
            except Exception:
                pass
            # Treat non-file passthroughs as unresolved.
            if resolved:
                return resolved
            return ""
    except Exception:
        pass

    return resolved



def resolve_launcher(command: str, args: Optional[List[str]] = None) -> Tuple[str, str]:
    """Resolve a launcher command, returning ``(resolved_or_original, hint)``.

    ``hint`` is an empty string on success. The ``python -m`` missing-module
    hint is reachable even though ``python`` itself resolves. On failure the
    original command plus an actionable Russian hint is returned (known
    ``npx``/``uv``/``uvx`` cases, a "whole command line stored in command"
    branch, or a generic "not found in PATH" hint). Never raises.
    """
    if not command:
        return "", ""

    resolved = _resolve_with_helpers(command)
    if resolved:
        cmd_lower = command.lower()
        if cmd_lower in ("python", "python3") and args and len(args) >= 2 and args[0] == "-m":
            pkg = args[1]
            try:
                if importlib.util.find_spec(pkg) is None:
                    return resolved, f"Модуль '{pkg}' не найден. Установите: python -m pip install {pkg}"
            except Exception:
                pass
        return resolved, ""

    cmd_lower = command.lower()

    if cmd_lower == "npx":
        return command, (
            "npx не найден. Установите Node.js (https://nodejs.org/) и перезапустите. "
            "Затем в меню MCP: [7] Установить uv/пакет и [4] Проверить подключение."
        )

    if cmd_lower in ("uvx", "uv"):
        return command, (
            "uv/uvx не найдены. Установите: python -m pip install uv "
            "(или в меню MCP: [7] Установить uv), затем [4] Проверить подключение."
        )

    if cmd_lower in ("python", "python3"):
        pkg = None
        if args and len(args) >= 2 and args[0] == "-m":
            pkg = args[1]
        if pkg:
            return command, f"Модуль '{pkg}' не найден. Установите: python -m pip install {pkg}"

    # Whole-command-line stored in the "command" field.
    if any(ch.isspace() for ch in command):
        try:
            _head, _tail = split_command_line(command)
            if not _head:
                _head = command.split()[0]
        except Exception:
            try:
                _head = command.split()[0]
            except Exception:
                _head = command
        _msg = (
            f'Поле «Команда» должно содержать ТОЛЬКО имя исполняемого файла '
            f'(найдена строка с аргументами: "{_head}" и др.). '
            f'Аргументы указываются в отдельном поле args. '
            f'Вернитесь в [1] Добавить сервер, при необходимости используйте '
            f'[7] Установить uv и [4] Проверить подключение.'
        )
        try:
            if looks_like_absolute_path(command) and os.name == "nt":
                _msg += (
                    ' Если это один исполняемый файл, путь сохраняется как есть '
                    'и должен существовать; иначе в поле «Команда» указывается '
                    'только имя исполняемого файла, а аргументы — в поле args.'
                )
        except Exception:
            pass
        return command, _msg

    return command, (
        f"Команда '{command}' не найдена в PATH. Укажите в поле «Команда» "
        f"только имя исполняемого файла (аргументы — отдельным полем) "
        f"или полный путь к нему."
    )



def split_command_line(command: str) -> Tuple[str, List[str]]:
    """Split a command line into ``(head, tail_tokens)``. Never raises.

    A single executable path — POSIX or Windows, with or without surrounding
    quotes (e.g. ``/opt/my apps/uvx``, ``C:\\Program Files\\uv\\uvx.exe``,
    ``"C:\\Program Files\\uv\\uvx.exe"``) — is returned as ``(path, [])`` and
    is never split. Otherwise the line is tokenised with the platform-aware
    :func:`_tokenize_command_line` (POSIX ``shlex.split`` on Unix;
    non-POSIX ``shlex.split(..., posix=False)`` on Windows so backslashes
    survive). Empty / non string / whitespace-only input yields ``("", [])``.
    """
    if not isinstance(command, str) or not command.strip():
        return "", []
    try:
        candidate = strip_matching_quotes(command.strip())
        if is_single_launcher(candidate):
            return candidate, []
    except Exception:
        pass
    tokens = _tokenize_command_line(command)
    if not tokens:
        return "", []
    return tokens[0], tokens[1:]



def split_args_line(text: str) -> List[str]:
    """Parse an arguments field with the platform-correct tokeniser.

    Pure; shares the rules used for the command field so ``-y "C:\\Users\\My
    Folder"`` yields two tokens and the path keeps its backslashes.
    Non-``str`` / empty / whitespace-only input yields ``[]``; never raises.
    """
    if not isinstance(text, str) or not text.strip():
        return []
    return _tokenize_command_line(text)




def uv_install_hint() -> str:
    """Return the canonical actionable hint about installing uv/uvx.

    Reused by the manager and both UIs so the instruction is written once.
    Contains the literal ``pip install uv`` and ``Установить uv``.
    """
    return (
        "uv/uvx не найдены. Установите: python -m pip install uv "
        "(или в меню MCP: [7] Установить uv), затем [4] Проверить подключение."
    )



def resolve_launcher_extended(
    command: Optional[str], args: Optional[List[str]] = None
) -> Tuple[str, str]:
    """Resolve a launcher, falling back to well-known directories.

    Strictly additive over :func:`resolve_launcher`: any case where the base
    resolver returns an empty hint or the command itself already resolves is
    passed through unchanged. Otherwise candidate directories
    (``AI_AGENT_EXTRA_PATH`` first, then platform-specific locations, then the
    active interpreter's scripts directory and ``sysconfig.get_path("scripts")``)
    are probed for an existing executable file. Never raises.
    """
    if not isinstance(command, str):
        return "", ""

    resolved, hint = resolve_launcher(command, args)
    if not hint:
        return resolved, hint

    # Command itself resolves → preserve the (e.g. missing-module) hint.
    try:
        if _resolve_with_helpers(command):
            return resolved, hint
    except Exception:
        pass

    # Whitespace command line — never guess arguments.
    if any(ch.isspace() for ch in command):
        return resolved, hint

    name = command.strip()
    if not name:
        return resolved, hint

    candidates: List[Path] = []

    # a) AI_AGENT_EXTRA_PATH first (tests / power users inject a location).
    try:
        extra = os.environ.get("AI_AGENT_EXTRA_PATH", "")
        if extra:
            for entry in extra.split(os.pathsep):
                if entry:
                    try:
                        candidates.append(Path(entry))
                    except Exception:
                        continue
    except Exception:
        pass

    # b) Windows locations; c) POSIX defaults.
    try:
        if os.name == "nt":
            userprofile = os.environ.get("USERPROFILE", "")
            localappdata = os.environ.get("LOCALAPPDATA", "")
            appdata = os.environ.get("APPDATA", "")
            if userprofile:
                candidates.append(Path(userprofile) / ".local" / "bin")
            if localappdata:
                candidates.append(Path(localappdata) / "Programs" / "uv")
            if appdata:
                candidates.append(Path(appdata) / "npm")
            # Active interpreter's Scripts dir — exactly where ``pip install uv``
            # places ``uv.exe``/``uvx.exe``.
            try:
                candidates.append(Path(sys.executable).parent)
            except Exception:
                pass
            try:
                candidates.append(Path(sys.executable).parent / "Scripts")
            except Exception:
                pass
        else:
            try:
                home = os.path.expanduser("~")
                if home:
                    candidates.append(Path(home) / ".local" / "bin")
            except Exception:
                pass
            candidates.append(Path("/opt/homebrew/bin"))
            candidates.append(Path("/usr/local/bin"))
            try:
                candidates.append(Path(sys.executable).parent)
            except Exception:
                pass
    except Exception:
        pass

    # d) Platform-independent: the interpreter's scripts directory as reported
    # by ``sysconfig`` (covers venvs / non-standard installs).
    try:
        scripts_dir = sysconfig.get_path("scripts")
        if isinstance(scripts_dir, str) and scripts_dir:
            candidates.append(Path(scripts_dir))
    except Exception as exc:
        logger.debug(f"sysconfig scripts probe skipped: {exc}")

    pathext: List[str] = []
    if os.name == "nt":
        try:
            raw_pathext = os.environ.get("PATHEXT", "")
            if raw_pathext:
                pathext = [ext for ext in raw_pathext.split(os.pathsep) if ext]
            if not pathext:
                pathext = [".EXE", ".CMD", ".BAT"]
        except Exception:
            pathext = [".EXE", ".CMD", ".BAT"]

    for directory in candidates:
        try:
            try:
                direct = directory / name
                if direct.is_file():
                    return str(direct), ""
            except Exception:
                pass
            if os.name == "nt":
                for ext in pathext:
                    try:
                        candidate = directory / (name + ext)
                        if candidate.is_file():
                            return str(candidate), ""
                    except Exception:
                        continue
        except Exception:
            continue

    return resolved, hint





def install_server_package(package: str) -> Tuple[bool, str]:
    """Install a pip package for an MCP server. Consent is enforced by callers.

    Validates the package spec against a conservative allow-list and rejects
    empty/absolute/``..``/shell-metacharacter inputs. Runs
    ``[sys.executable, "-m", "pip", "install", <package>]`` with
    ``shell=False``; on success invalidates import caches. Never raises and
    never installs without being called.

    Args:
        package: pip package spec (e.g. ``mcp-server-fetch``).

    Returns:
        (ok, human_readable_message).
    """
    import re as _re

    if not package or not isinstance(package, str):
        return False, "Имя пакета не задано."
    pkg = package.strip()
    if not pkg:
        return False, "Имя пакета не задано."
    if pkg.startswith(('/', '\\')) or '://' in pkg or '..' in pkg:
        return False, f"Недопустимое имя пакета: {pkg}"
    try:
        if not _re.fullmatch(r'[A-Za-z0-9._\-\[\]>=<~! ]+', pkg):
            return False, f"Недопустимое имя пакета: {pkg}"
    except Exception:
        return False, f"Недопустимое имя пакета: {pkg}"

    try:
        result = subprocess.run(
            [sys.executable, "-m", "pip", "install", pkg],
            capture_output=True,
            text=True,
            timeout=300,
            shell=False,
        )
    except Exception as exc:
        logger.warning(f"pip install {pkg} failed: {exc}")
        return False, f"Не удалось установить '{pkg}': {exc}"

    try:
        importlib.invalidate_caches()
    except Exception:
        pass

    if result.returncode == 0:
        return True, f"Пакет '{pkg}' установлен."

    tail = ""
    try:
        tail = (result.stderr or result.stdout or "")[-400:]
    except Exception:
        tail = ""
    return False, f"Установка '{pkg}' не удалась. {tail}"


