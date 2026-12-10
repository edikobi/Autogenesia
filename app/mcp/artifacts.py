"""Persist non-text MCP results into a project-local artifact store.

Text payloads are returned in full to the model (no truncation); only bytes
and other binary payloads are stored on disk. A JSONL index is appended for
every artifact. Never raises.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import mimetypes
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

ARTIFACT_ROOT_REL = ".ai-agent/mcp_outputs"

_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9_-]")
_MIME_EXT = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/webp": "webp",
    "image/gif": "gif",
    "text/plain": "txt",
    "text/markdown": "md",
    "text/html": "html",
    "application/json": "json",
    "audio/mpeg": "mp3",
    "audio/wav": "wav",
    "audio/ogg": "ogg",
}


def _sanitize(value: str) -> str:
    """Sanitize a name segment to [A-Za-z0-9_-], never returning '' (uses 'x')."""
    if not isinstance(value, str):
        return "x"
    cleaned = _SAFE_NAME_RE.sub("_", value)[:64]
    return cleaned or "x"


def _derive_ext(mime: str, is_text: bool) -> str:
    """Derive a file extension from the mime type or fallback."""
    if mime:
        m = mime.split(";", 1)[0].strip().lower()
        if m in _MIME_EXT:
            return _MIME_EXT[m]
        guessed = mimetypes.guess_extension(m)
        if guessed:
            return guessed.lstrip(".")
    return "txt" if is_text else "bin"


def _decode_payload(data: Any) -> Optional[bytes]:
    """Normalise ``data`` into raw bytes (bytes/bytearray/base64 str/obj)."""
    if data is None:
        return None
    if isinstance(data, (bytes, bytearray)):
        return bytes(data)
    if isinstance(data, str):
        try:
            return base64.b64decode(data, validate=False)
        except Exception:
            return data.encode("utf-8", errors="replace")
    for attr in ("data", "blob"):
        try:
            value = getattr(data, attr, None)
        except Exception:
            value = None
        if value is not None:
            return _decode_payload(value)
    try:
        return str(data).encode("utf-8", errors="replace")
    except Exception:
        return None


def _args_hash(arguments: Optional[Dict[str, Any]]) -> str:
    """Stable sha256 hash of JSON-sorted arguments."""
    try:
        serialised = json.dumps(arguments or {}, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:
        serialised = ""
    return hashlib.sha256(serialised.encode("utf-8", errors="replace")).hexdigest()


def save_artifact(
    project_dir: str,
    server: str,
    tool: str,
    data: Any,
    mime: str = "",
    text: Optional[str] = None,
    arguments: Optional[Dict[str, Any]] = None,
) -> str:
    """Persist an artifact into ``<project_dir>/.ai-agent/mcp_outputs/...``.

    Returns an absolute path string, or ``""`` on any failure. Never raises.
    """
    try:
        if not project_dir:
            project_dir = os.getcwd()
        root = Path(project_dir) / ".ai-agent" / "mcp_outputs"
        safe_server = _sanitize(server)
        server_dir = root / safe_server
        server_dir.mkdir(parents=True, exist_ok=True)

        safe_tool = _sanitize(tool)
        timestamp = time.strftime("%Y%m%d_%H%M%S", time.localtime())

        # Text-only artifact (large text result copy) — no binary payload.
        if text is not None:
            ext = _derive_ext(mime or "text/plain", is_text=True) or "txt"
            base_name = f"{timestamp}_{safe_tool}"
            candidate = server_dir / f"{base_name}.{ext}"
            counter = 1
            while candidate.exists():
                candidate = server_dir / f"{base_name}_{counter}.{ext}"
                counter += 1
            candidate.write_text(text, encoding="utf-8")
            _append_index(root, safe_server, safe_tool, candidate, root, mime, arguments, timestamp)
            return str(candidate.resolve())

        payload = _decode_payload(data)
        if payload is None:
            return ""

        ext = _derive_ext(mime, is_text=False) or "bin"
        base_name = f"{timestamp}_{safe_tool}"
        candidate = server_dir / f"{base_name}.{ext}"
        counter = 1
        while candidate.exists():
            candidate = server_dir / f"{base_name}_{counter}.{ext}"
            counter += 1
        candidate.write_bytes(payload)
        _append_index(root, safe_server, safe_tool, candidate, root, mime, arguments, timestamp)
        return str(candidate.resolve())
    except Exception as exc:
        logger.debug(f"save_artifact failed: {exc}")
        return ""


def _append_index(
    root: Path,
    server: str,
    tool: str,
    path: Path,
    root_dir: Path,
    mime: str,
    arguments: Optional[Dict[str, Any]],
    timestamp: str,
) -> None:
    """Append one JSONL record describing the artifact."""
    try:
        index_path = root_dir / "index.jsonl"
        try:
            rel = str(path.relative_to(root_dir)).replace("\\", "/")
        except Exception:
            rel = str(path).replace("\\", "/")
        record = {
            "server": server,
            "tool": tool,
            "args_hash": _args_hash(arguments),
            "path": rel,
            "timestamp": timestamp,
            "mime": mime or "",
        }
        with open(index_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception as exc:
        logger.debug(f"_append_index failed: {exc}")