"""CLI-совместимое чтение/запись data/user_settings.json.

CLI (main.py) и TUI делят один файл настроек. Формат — словарь с полями:
модели (оркестратор/генератор/тестер), провайдеры, режим pre-filter и его
модель, флаг mypy и прочие пользовательские предпочтения. Неизвестные ключи
сохраняются как есть (round-trip без потерь).
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict

logger = logging.getLogger(__name__)

_APP_ROOT = Path(__file__).resolve().parent.parent.parent
SETTINGS_PATH = _APP_ROOT / "data" / "user_settings.json"
_LEGACY_SETTINGS_PATH = Path("data") / "user_settings.json"


def load_user_settings() -> Dict[str, Any]:
    """Load user settings; empty dict when missing or corrupt (never raises).

    Reads the absolute, CWD-independent :data:`SETTINGS_PATH` first. When it
    is missing and the legacy CWD-relative path is a physically distinct
    existing file, that file is parsed tolerantly as a read-only fallback.
    Does NOT write during load (loss-less merge-on-save covers promotion).
    """
    path = SETTINGS_PATH
    try:
        if path.exists():
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                logger.warning(f"user settings file is not a dict: {path}")
                return {}
            return data

        # Legacy fallback when the two paths are physically distinct.
        try:
            legacy = _LEGACY_SETTINGS_PATH
            try:
                same = legacy.resolve() == path.resolve()
            except Exception:
                same = False
            if same:
                return {}
            if not legacy.exists():
                return {}
            with open(legacy, "r", encoding="utf-8") as f:
                legacy_data = json.load(f)
            if not isinstance(legacy_data, dict):
                logger.warning(
                    f"legacy user settings file is not a dict: {legacy}"
                )
                return {}
            return legacy_data
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning(f"Failed to load legacy user settings: {exc}")
            return {}
        except Exception as exc:
            logger.warning(f"Legacy user settings probe failed: {exc}")
            return {}
    except (OSError, json.JSONDecodeError) as e:
        logger.warning(f"Failed to load user settings from {path}: {e}")
        return {}



def save_user_settings(settings: Dict[str, Any]) -> None:
    """Merge ``settings`` over the on-disk file and persist it.

    Keys that the TUI did not change are preserved as-is, so the CLI's own
    preferences survive a TUI save (round-trip without data loss). The merge
    baseline is read through :func:`load_user_settings` (which prefers
    :data:`SETTINGS_PATH` and falls back to the legacy read-only path) so the
    first save after a legacy-only install preserves every legacy key. The
    legacy file itself is never deleted or rewritten.
    """
    path = SETTINGS_PATH
    try:
        baseline = load_user_settings()
        if not isinstance(baseline, dict):
            baseline = {}
        merged: Dict[str, Any] = dict(baseline)
        merged.update(settings)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(merged, f, ensure_ascii=False, indent=2)
    except (OSError, TypeError) as e:
        logger.warning(f"Failed to save user settings to {path}: {e}")

