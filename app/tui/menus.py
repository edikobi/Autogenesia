"""Главное меню TUI (100% паритет пунктов с main.py:925–952) и полный флоу
настроек провайдеров API (паритет с main.py ``select_provider_settings``).

main.py не импортируется; используются ``config.settings.cfg``,
``app.llm.api_client``, диалоги ``app/tui/dialogs.py`` и ``settings_io``.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Dict, List, Optional

# from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Label, OptionList, Static
from textual.widgets.option_list import Option

try:
    from config.settings import cfg
except ImportError:  # pragma: no cover - defensive
    cfg = None

from .app import AboutScreen
from .dialogs import (
    NEW_THREAD,
    GeneratorModelSelectDialog,
    ModelSelectDialog,
    PrefilterSettingsDialog,
    ProvidersDialog,
    all_provider_names,
    provider_for_model,
    push_modal,
    resolve_modal,
    tui_confirm,
    tui_prompt,
)
from .settings_io import load_user_settings, save_user_settings

logger = logging.getLogger(__name__)

_PROVIDERS = ["openrouter", "routerai", "deepseek", "glm", "opencode_go", "qwencloud"]

_MENU_CSS = """
    #menu-box {
        height: 100%;
        max-height: 100%;
        width: 60;
        max-width: 100%;
        layout: vertical;
        overflow-y: hidden;
        padding: 0 2;
    }
    #menu-box OptionList {
        height: 1fr;
        max-height: 1fr;
        min-height: 3;
        overflow-y: auto;
    }
    #menu-box > #dialog-buttons {
        dock: bottom;
        height: 3;
        min-height: 3;
        margin-top: 0;
    }
    #provider-status { margin-bottom: 1; }
    #mcp-nav-hint { color: $text-muted; }
    #mcp-last-result { color: $text-muted; margin-bottom: 1; }
"""


def _mask_key(key: str) -> str:
    """Маскировать API-ключ для отображения."""
    return (key[:6] + "..." + key[-4:]) if len(key) > 10 else ("***" if key else "")


def _provider_status_lines() -> List[str]:
    """Строки статуса провайдеров + текущий reasoning_effort."""
    lines: List[str] = []
    keys: Dict[str, Dict] = {}
    try:
        keys = cfg.get_provider_keys()
    except Exception:
        keys = {}
    for provider in all_provider_names():
        api_key = keys.get(provider, {}).get("api_key", "")
        if not api_key:
            status = "❌ отсутствует"
        else:
            masked = _mask_key(api_key)
            try:
                disabled = cfg.is_provider_disabled(provider)
            except Exception:
                disabled = False
            status = f"🚫 отключён (ключ: {masked})" if disabled else f"✅ активен (ключ: {masked})"
        lines.append(f"  [{provider}] {status}")
    effort = keys.get("reasoning_effort", "high")
    lines.append(f"  Текущий reasoning_effort: {effort}")
    return lines



class MainMenuScreen(ModalScreen):
    """Главное меню приложения (пункты 1:1 с main.py + [T] новая вкладка)."""

    DEFAULT_CSS = _MENU_CSS
    BINDINGS = [("escape", "back", "Назад"), ("n", "new_project", "🆕 Новый проект")]

    def __init__(self) -> None:
        """Создать экран меню с future для выбора."""
        super().__init__()
        self.future: asyncio.Future = asyncio.get_running_loop().create_future()

    def compose(self) -> ComposeResult:
        """Список пунктов главного меню."""
        with Vertical(id="menu-box"):
            yield Label("📖 Главное меню", id="menu-title")
            yield OptionList(
                Option("[1] 💬 Режим Вопросов", id="1"),
                Option("[2] 🤖 Режим Агента", id="2"),
                Option("[3] 💡 Общий Чат", id="3"),
                Option("[4] 📜 История диалогов", id="4"),
                Option("[5] ⚙️ Настройки модели оркестратора", id="5"),
                Option("[6] 🔧 Настройки модели генератора", id="6"),
                Option("[7] 🔍 Проверка типов (mypy)", id="7"),
                Option("[8] 🔬 Настройки Pre-filter", id="8"),
                Option("[9] 📖 О программе", id="9"),
                Option("[10] 🔑 Настройки провайдеров API", id="10"),
                    Option("[11] 🛡 Доступ и venv", id="11"),
                    Option("[12] 🔌 MCP-серверы", id="12"),

                    Option("[13] 🧪 Тестировщик вкл/выкл", id="13"),
                        Option("[14] 📊 Индексация проекта", id="14"),
                        Option("[15] 🧠 Reasoning Effort", id="15"),

                        Option("[16] 🆕 Режим нового проекта (N)", id="16"),
                    Option("[0] 🚪 Выход", id="0"),
                        Option("[D] 📁 Сменить/выбрать директорию", id="D"),
                    Option("[R] ▶ Продолжить восстановленную сессию", id="R"),
                    Option("[S] 🚀 Мастер настройки (как в CLI)", id="S"),
                    Option("[T] ➕ Новая вкладка", id="T"),
                id="menu-options",
            )
            with Horizontal(id="dialog-buttons"):
                yield Button("▶ Продолжить", id="menu-continue-btn", variant="primary")
                yield Button("[ Закрыть ]", id="cancel-btn")

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        """Выбор пункта → резолв future."""
        event.stop()
        self._done(str(event.option.id))

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Кнопки «▶ Продолжить» и «[ Закрыть ]» → закрыть меню (future → None).

        Обе кнопки меню (``menu-continue-btn`` — «▶ Продолжить» и
        ``cancel-btn`` — «[ Закрыть ]»), как и любой неизвестный или
        отсутствующий id, сходятся к единственному пути закрытия
        ``_cancel()`` → ``resolve_modal(self, None)``. «▶ Продолжить»
        никогда не эмулирует выбор пункта меню (никаких значений
        ``choice``: "1"…"16", "0", "D", "R", "S", "T", "N"); обработчик
        остаётся синхронным и не ждёт future; повторные нажатия безвредны
        (``resolve_modal`` идемпотентен).
        """
        event.stop()
        # Безопасное чтение id нажатой кнопки (может быть None): обе кнопки —
        # menu-continue-btn и cancel-btn — и любой неизвестный/отсутствующий
        # id закрываются одинаково, через единственный generic-cancel путь.
        button_id = getattr(event.button, "id", None)
        logger.debug(f"MainMenuScreen.on_button_pressed: id={button_id!r} → cancel")
        self._cancel()

    def action_back(self) -> None:
        """Escape → закрыть меню."""
        self._cancel()

    def action_new_project(self) -> None:
        """Клавиша 'n' → закрыть меню с выбором нового проекта."""
        self._done("N")

    def _done(self, value: str) -> None:
        """Резолвить future и закрыть экран (идемпотентно, через resolve_modal)."""
        resolve_modal(self, value)

    def _cancel(self) -> None:
        """Отменить меню (future → None) — идемпотентно, через resolve_modal."""
        resolve_modal(self, None)


class ProviderMenuScreen(ModalScreen):
    """Меню настроек провайдеров API (паритет с CLI)."""

    DEFAULT_CSS = _MENU_CSS
    BINDINGS = [("escape", "back", "Назад")]

    def __init__(self) -> None:
        """Создать экран с future для выбора."""
        super().__init__()
        self.future: asyncio.Future = asyncio.get_running_loop().create_future()

    def compose(self) -> ComposeResult:
        """Статус-заголовок с нумерованным списком провайдеров + меню."""
        _names = all_provider_names()
        _status_map = {}
        try:
            _keys = cfg.get_provider_keys()
        except Exception:
            _keys = {}
        _lines: List[str] = []
        _numbered: List[str] = []
        for _idx, _prov in enumerate(_names, 1):
            _api = _keys.get(_prov, {}).get("api_key", "") if isinstance(_keys.get(_prov), dict) else ""
            if not _api:
                _st = "❌ отсутствует"
            else:
                _masked = _mask_key(_api)
                try:
                    _disabled = cfg.is_provider_disabled(_prov)
                except Exception:
                    _disabled = False
                _st = f"🚫 отключён ({_masked})" if _disabled else f"✅ активен ({_masked})"
            _status_map[_prov] = _st
            _numbered.append(f"  [{_idx}] {_prov} — {_st}")
        header = "\n".join(_provider_status_lines())
        hint = (
            "Чтобы добавить модель в существующий провайдер, выберите "
            "[6] Модели провайдера, затем выберите провайдера из списка выше, затем add"
        )
        with Vertical(id="menu-box"):
            yield Label("🔑 Настройки провайдеров API", id="menu-title")
            yield Static(header, id="provider-status")
            yield Static("Доступные провайдеры:\n" + "\n".join(_numbered), id="provider-numbered")
            yield Static(hint, id="provider-hint")
            yield OptionList(
                Option("[1] Настроить API ключ провайдера", id="1"),
                Option("[2] Изменить reasoning_effort", id="2"),
                Option("[3] Отключить/включить провайдер", id="3"),
                Option("[4] Проверить действительность ключей", id="4"),
                Option("[5] Выбрать провайдер для фоновых ИИ-агентов", id="5"),
                Option("[6] Модели провайдера (добавить/удалить)", id="6"),
                Option("[7] Роли агентов", id="7"),
                Option("[8] Добавить провайдера", id="8"),
                Option("[9] Удалить провайдера", id="9"),
                Option("[0] Назад", id="0"),
                id="provider-options",
            )
            with Horizontal(id="dialog-buttons"):
                yield Button("[ Закрыть ]", id="cancel-btn")

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        """Выбор действия → резолв future."""
        event.stop()
        self._done(str(event.option.id))

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Закрыть меню."""
        event.stop()
        self._cancel()

    def action_back(self) -> None:
        """Escape → закрыть меню."""
        self._cancel()

    def _done(self, value: str) -> None:
        """Резолвить future и закрыть экран (идемпотентно, через resolve_modal)."""
        resolve_modal(self, value)

    def _cancel(self) -> None:
        """Отменить меню (future → None) — идемпотентно, через resolve_modal."""
        resolve_modal(self, None)


async def show_main_menu(app) -> None:
    """Показать главное меню и применить выбранное действие к активному воркспейсу."""
    while True:
        # Каждый iteration создаёт свежий MainMenuScreen на UI-loop.
        choice = await push_modal(app, lambda: MainMenuScreen())
        if choice is None:
            return
        ws = app.active_workspace

        if choice in ("1", "2", "3"):
            target_mode = {"1": "ask", "2": "agent", "3": "general"}[choice]
            try:
                ok = await app._run_setup_wizard_flow(mode=target_mode)
            except Exception as e:
                logger.debug(f"setup wizard via menu failed: {e}")
                ok = False
            if ok:
                return
            continue

        if choice == "4":
            if ws is None or ws.history_adapter is None:
                app.notify("История недоступна", severity="warning")
                continue
            from .dialogs import select_thread

            thread_id = await select_thread(app, ws.history_adapter)
            if thread_id in (None, NEW_THREAD):
                continue
            ws.state.thread_id = thread_id
            try:
                ws.bridge.history = await ws.history_adapter.get_session_history(
                    thread_id, "", ws.state.get_current_orchestrator_model()
                )
            except Exception:
                logger.debug("history reload failed", exc_info=True)
            ws.write_line(f"📜 Переключено на тред {thread_id}")
            continue

        if choice in ("5", "6"):
            if ws is None:
                app.notify("Нет активной вкладки", severity="warning")
                continue
            if choice == "5":
                result = await push_modal(
                    app,
                    lambda: ModelSelectDialog(current_model=ws.state.orchestrator_model),
                )
            else:
                result = await push_modal(
                    app,
                    lambda: GeneratorModelSelectDialog(
                        current_model=ws.state.generator_model
                    ),
                )
            if result:
                if len(result) >= 3:
                    kind = result[0]
                    model_id = result[1]
                    picked_provider = result[2]
                else:
                    kind = result[0]
                    model_id = result[1]
                    picked_provider = None
                if choice == "5":
                    if kind == "auto":
                        ws.state.use_router = True
                        ws.state.orchestrator_model = None
                        ws.state.orchestrator_provider = None
                    else:
                        ws.state.use_router = False
                        ws.state.orchestrator_model = model_id
                        ws.state.orchestrator_provider = picked_provider or provider_for_model(model_id, "orchestrator")
                else:
                    if kind == "auto":
                        ws.state.generator_model = None
                        ws.state.generator_provider = None
                    else:
                        ws.state.generator_model = model_id
                        ws.state.generator_provider = picked_provider or provider_for_model(model_id, "generator")
                ws.bridge.sync_models_to_pipeline()
                settings = load_user_settings()
                settings.update(
                    {
                        "use_router": ws.state.use_router,
                        "fixed_orchestrator_model": ws.state.orchestrator_model,
                        "orchestrator_provider": ws.state.orchestrator_provider,
                        "generator_model": ws.state.generator_model,
                        "generator_provider": ws.state.generator_provider,
                    }
                )
                save_user_settings(settings)
                app.notify("Настройки модели обновлены", severity="information")
            continue

        if choice == "7":
            if ws is None:
                app.notify("Нет активной вкладки", severity="warning")
                continue
            ws.state.enable_type_checking = not ws.state.enable_type_checking
            settings = load_user_settings()
            settings["enable_type_checking"] = ws.state.enable_type_checking
            save_user_settings(settings)
            app.notify(
                f"Проверка типов (mypy): {'ВКЛ' if ws.state.enable_type_checking else 'ВЫКЛ'}",
                severity="information",
            )
            continue

        if choice == "8":
            if ws is None:
                app.notify("Нет активной вкладки", severity="warning")
                continue
            result = await push_modal(
                app,
                lambda: PrefilterSettingsDialog(
                    current_mode=ws.state.prefilter_mode,
                    current_model=ws.state.prefilter_model,
                ),
            )
            if result:
                mode, model = result
                ws.state.prefilter_mode = mode
                ws.state.prefilter_model = model
                try:
                    ws.state.prefilter_provider = (
                        provider_for_model(model, "orchestrator") if model else None
                    )
                except Exception:
                    ws.state.prefilter_provider = None
                settings = load_user_settings()
                settings.update(
                    {
                        "prefilter_mode": ws.state.prefilter_mode,
                        "prefilter_model": ws.state.prefilter_model,
                        "prefilter_provider": ws.state.prefilter_provider,
                    }
                )
                save_user_settings(settings)
                app.notify(f"Pre-filter: {mode}", severity="information")
            continue

        if choice == "9":
            # О программе — через центральный пуш пользовательских экранов.
            app._push_user_screen(AboutScreen())
            continue

        if choice == "10":
            await show_provider_settings(app)

            continue

        if choice == "11":
            await show_env_access_settings(app)
            continue

        if choice == "12":
            await show_mcp_settings(app)
            continue

        if choice == "13":
            if ws is None:
                app.notify("Нет активной вкладки", severity="warning")
                continue
            try:
                ws.state.enable_tester = not bool(getattr(ws.state, "enable_tester", True))
                settings = load_user_settings()
                settings["enable_tester"] = bool(ws.state.enable_tester)
                save_user_settings(settings)
            except Exception as e:
                logger.debug(f"enable_tester toggle failed: {e}")
            state_txt = "ON" if getattr(ws.state, "enable_tester", True) else "OFF"
            app.notify(f"🧪 Тестер: {state_txt}", severity="information")
            try:
                ws.write_line(f"🧪 Тестер: {state_txt}")
            except Exception:
                pass
            continue

        if choice == "14":
            if ws is None:
                app.notify("Нет активной вкладки", severity="warning")
                continue
            if not ws.state.project_dir:
                app.notify("Проект не выбран", severity="warning")
                continue
            sub = await tui_prompt(
                app,
                "Индексация проекта:",
                choices=[
                    "status — 📊 Статус индекса",
                    "update — ♻️ Инкрементальное обновление",
                    "rebuild — 🔨 Полная пересборка",
                    "cancel — ❌ Отмена",
                ],
                title="📊 Индексация",
            )
            if not sub or sub.startswith("cancel"):
                continue
            try:
                from .pipeline_bridge import run_blocking

                if sub.startswith("status"):
                    from app.services.index_manager import get_index_stats

                    stats = await run_blocking(get_index_stats, ws.state.project_dir)
                    if isinstance(stats, dict):
                        lines = ["📊 Статистика индекса:"]
                        for k, v in stats.items():
                            lines.append(f"  • {k}: {v}")
                        ws.write_line("\n".join(lines), markup=False)
                    else:
                        ws.write_line(f"📊 Статистика индекса: {stats}", markup=False)
                elif sub.startswith("update"):
                    await ws.bridge.update_index(incremental=True)
                elif sub.startswith("rebuild"):
                    await ws.bridge.update_index(incremental=False)
            except Exception as e:
                app.notify(f"Ошибка индексации: {e}", severity="error")
            continue

        if choice == "15":
            if ws is None:
                app.notify("Нет активной вкладки", severity="warning")
                continue
            picked = await tui_prompt(
                app,
                "Уровень Reasoning Effort:",
                choices=["low", "medium", "high", "auto — сбросить"],
                title="🧠 Reasoning Effort",
            )
            if not picked:
                continue
            if picked.startswith("auto"):
                ws.state.reasoning_effort = None
            elif picked in ("low", "medium", "high"):
                ws.state.reasoning_effort = picked
            else:
                continue
            try:
                setter = getattr(ws.bridge, "set_orchestrator_reasoning_effort", None)
                if callable(setter):
                    setter(ws.state.reasoning_effort)
            except Exception:
                pass
            try:
                settings = load_user_settings()
                settings["reasoning_effort"] = ws.state.reasoning_effort
                save_user_settings(settings)
            except Exception:
                pass
            app.notify(
                f"🧠 Reasoning Effort: {ws.state.reasoning_effort or 'auto'}",
                severity="information",
            )
            continue

        if choice in ("16", "N"):
            await _handle_new_project_toggle(ws, app)
            continue

        if choice == "0":
            await app.action_quit()
            return

        if choice == "T":
            await app.action_new_tab()
            continue

        if choice == "D":
            try:
                ok = await app._run_change_directory_flow()
            except Exception as e:
                logger.debug(f"change directory flow failed: {e}")
                ok = False
            if ok:
                return
            continue

        if choice == "R":
            try:
                await app._run_resume_session_flow()
            except Exception as e:
                logger.debug(f"resume session flow failed: {e}")
            return

        if choice == "S":
            try:
                target_mode = ws.state.mode if ws is not None else "agent"
                ok = await app._run_setup_wizard_flow(mode=target_mode)
            except Exception as e:
                logger.debug(f"setup wizard flow failed: {e}")
                ok = False
            if ok:
                return
            continue



async def _handle_new_project_toggle(ws, app) -> None:
    """Включить/выключить режим нового проекта (NEW_PROJECT поверх agent-режима).

    Никогда не возбуждает исключений наружу: все сбои сохранения настроек,
    обновления статус-строки и записи в чат поглощаются локально.
    """
    # Guard: нет активной вкладки
    if ws is None:
        app.notify("Нет активной вкладки", severity="warning")
        return

    # Toggle состояния (NEW_PROJECT работает поверх agent-режима)
    ws.state.mode = "agent"
    ws.state.is_new_project = not bool(getattr(ws.state, "is_new_project", False))

    # Сохранение настроек через существующие контракты (merge-on-save)
    try:
        settings = load_user_settings()
        settings["mode"] = "agent"
        settings["is_new_project"] = ws.state.is_new_project
        save_user_settings(settings)
    except Exception:
        pass

    # Обновление статус-строки защитным образом (getattr + callable)
    updater = getattr(app, "_update_app_status", None)
    if callable(updater):
        try:
            updater()
        except Exception:
            pass

    # Уведомление и дублирующая строка в чат вкладки
    state_txt = "ВКЛ" if ws.state.is_new_project else "ВЫКЛ"
    message = f"🆕 Новый проект: {state_txt} (режим agent)"
    app.notify(message, severity="information")
    try:
        ws.write_line(message, markup=False)
    except Exception:
        pass

    # Подсказка: каталог проекта не выбран
    if not getattr(ws.state, "project_dir", ""):
        app.notify("Выберите каталог проекта для полной индексации", severity="warning")


async def _check_provider_key(provider: str) -> str:
    """Минимальный тестовый запрос к провайдеру → строка результата."""
    from app.llm.api_client import LLMAPIError, call_llm

    try:
        api_key = cfg.get_provider_keys().get(provider, {}).get("api_key", "")
    except Exception:
        api_key = ""
    masked = _mask_key(api_key)
    try:
        disabled = cfg.is_provider_disabled(provider)
    except Exception:
        disabled = False
    if disabled:
        return f"  [{provider}] ключ: {masked or '—'} 🚫 отключён"
    try:
        test_model = cfg.get_test_model_for_provider(provider)
    except Exception:
        test_model = None
    try:
        await call_llm(
            model=test_model,
            messages=[{"role": "user", "content": "ping"}],
            max_tokens=1,
            temperature=0,
            preferred_provider=provider,
        )
    except LLMAPIError as e:
        return f"  [{provider}] ключ: {masked or '—'} ❌ ошибка: {str(e)[:100]}"
    except Exception as e:
        return f"  [{provider}] ключ: {masked or '—'} ❌ ошибка: {str(e)[:100]}"
    return f"  [{provider}] ключ: {masked or '—'} ✅ действителен (модель: {test_model})"


async def show_provider_settings(app) -> None:
    """Полный флоу настроек провайдеров (паритет с main.py:7989–8190).

    После каждого действия (кроме «Назад») меню открывается заново.
    """
    while True:
        choice = await push_modal(app, lambda: ProviderMenuScreen())
        if choice is None or choice == "0":
            return

        if choice == "1":
            provider = await push_modal(app, lambda: ProvidersDialog())
            if not provider:
                continue
            key = await tui_prompt(
                app,
                f"Введите API ключ для {provider} (пусто — отмена):",
                free_input=True,
                title="🔑 API ключ",
            )
            if not key or not key.strip():
                continue
            try:
                keys = cfg.get_provider_keys()
                keys.setdefault(provider, {})["api_key"] = key.strip()
                try:
                    cfg.record_provider_entry(provider)
                except Exception:
                    pass
                cfg.save_provider_keys(keys)
                app.notify(f"✅ Ключ {provider} сохранён", severity="information")
                if await tui_confirm(app, "Проверить действительность ключа?", default=False):
                    line = await _check_provider_key(provider)
                    ws = getattr(app, "active_workspace", None)
                    if ws is not None:
                        ws.write_line(line, markup=False)
                    else:
                        app.notify(line, severity="information")
            except Exception as e:
                logger.error(f"provider key save failed: {e}")
                app.notify(f"Ошибка сохранения ключа: {e}", severity="error")
            continue

        if choice == "2":
            options = ["none", "minimal", "low", "medium", "high", "xhigh", "max"]
            selected = await tui_prompt(
                app, "Выберите reasoning_effort:", choices=options, title="⚙️ reasoning_effort"
            )
            if selected:
                try:
                    keys = cfg.get_provider_keys()
                    keys["reasoning_effort"] = selected
                    cfg.save_provider_keys(keys)
                    app.notify(f"reasoning_effort: {selected}", severity="information")
                except Exception as e:
                    app.notify(f"Ошибка сохранения: {e}", severity="error")
            continue

        if choice == "3":
            try:
                providers = list(cfg.get_all_configured_providers())
            except Exception:
                providers = []
            if not providers:
                app.notify("Нет настроенных провайдеров", severity="warning")
                continue
            mapping: Dict[str, str] = {}
            labels: List[str] = []
            for p in providers:
                try:
                    disabled = cfg.is_provider_disabled(p)
                except Exception:
                    disabled = False
                label = f"{p} — {'🚫 отключён' if disabled else '✅ активен'}"
                mapping[label] = p
                labels.append(label)
            selected = await tui_prompt(
                app, "Выберите провайдера для переключения:", choices=labels, title="🔀 Вкл/выкл"
            )
            provider = mapping.get(selected or "")
            if provider:
                try:
                    if cfg.is_provider_disabled(provider):
                        cfg.enable_provider(provider)
                        app.notify(f"Провайдер {provider} включён", severity="information")
                    else:
                        cfg.disable_provider(provider)
                        app.notify(f"Провайдер {provider} отключён", severity="information")
                except Exception as e:
                    app.notify(f"Ошибка: {e}", severity="error")
            continue

        if choice == "4":
            try:
                providers = list(cfg.get_all_configured_providers())
            except Exception:
                providers = []
            if not providers:
                app.notify("Нет настроенных провайдеров для проверки", severity="warning")
                continue
            lines = ["🔍 Проверка ключей провайдеров:"]
            for p in providers:
                lines.append(await _check_provider_key(p))
            ws = getattr(app, "active_workspace", None)
            text = "\n".join(lines)
            if ws is not None:
                ws.write_line(text, markup=False)
            app.notify("Проверка ключей завершена", severity="information")
            continue

        if choice == "5":
            try:
                avail = list(cfg.get_available_providers())
            except Exception:
                avail = []
            if len(avail) < 2:
                app.notify("Доступен только один провайдер — выбор не нужен.", severity="information")
                continue
            labels = ["Авто (по порядку ввода ключей)"] + [p.upper() for p in avail]
            selected = await tui_prompt(
                app, "Провайдер для фоновых ИИ-агентов:", choices=labels, title="🎯 Провайдер агентов"
            )
            if selected is None:
                continue
            if selected.startswith("Авто"):
                cfg.set_selected_agent_provider(None)
                app.notify("Провайдер для агентов: Авто", severity="information")
            else:
                lowered = selected.lower()
                if lowered in avail:
                    cfg.set_selected_agent_provider(lowered)
                    app.notify(f"Провайдер для агентов: {lowered.upper()}", severity="information")
            continue

        if choice == "6":
            try:
                from config.provider_models import (
                    get_provider_models as _gpm,
                    add_user_model as _aum,
                    remove_user_model as _rum,
                    get_provider_model_details as _gpd,
                )
            except Exception as exc:
                app.notify(f"CRUD моделей недоступен: {exc}", severity="error")
                continue
            provider = await tui_prompt(
                app,
                "Провайдер для управления моделями:",
                choices=all_provider_names(),
                title="🧩 Модели провайдера",
            )
            if not provider:
                continue

            try:
                _details = await asyncio.to_thread(_gpd, provider)
            except Exception:
                _details = []

            _listing_lines = [
                f"{_d.get('id')} — {_d.get('name')} "
                f"[{_d.get('origin')}] "
                f"{','.join(_d.get('roles') or []) or '—'}"
                for _d in _details
            ]
            _listing_text = "\n".join(_listing_lines) or "(нет моделей)"
            _total = len(_details)

            await tui_prompt(
                app,
                text=_listing_text,
                choices=_listing_lines or ["(нет моделей)"],
                title=f"🧩 {provider}: модели ({_total})",
            )

            action = await tui_prompt(
                app,
                f"[{provider}] Действие: add — добавить, remove — удалить:",
                choices=["add — добавить модель", "remove — удалить модель"],
                title=f"🧩 {provider}: модели",
            )
            if not action:
                continue
            _existing_ids = {_d.get("id") for _d in _details}
            if action.startswith("add"):
                model_id = await tui_prompt(
                    app,
                    "[{p}] ID модели (латиница). Существующие: {ids}".format(
                        p=provider,
                        ids=", ".join(_existing_ids) or "—",
                    ),
                    free_input=True,
                    title=f"🧩 {provider}: добавить модель",
                )
                if not model_id or not model_id.strip():
                    continue
                _mid = model_id.strip()
                if _mid in _existing_ids:
                    if not await tui_confirm(
                        app,
                        "Модель уже есть. Обновить имя/описание?",
                        default=False,
                    ):
                        app.notify("Добавление отменено", severity="information")
                        continue
                display = await tui_prompt(
                    app,
                    f"[{provider}] Отображаемое имя:",
                    free_input=True,
                    default=_mid,
                    title=f"🧩 {provider}: добавить модель",
                )
                desc = await tui_prompt(
                    app,
                    f"[{provider}] Описание:",
                    free_input=True,
                    default="",
                    title=f"🧩 {provider}: добавить модель",
                )
                orch_flag = await tui_confirm(
                    app, f"[{provider}] Доступна роли Orchestrator?", default=True
                )
                gen_flag = await tui_confirm(
                    app, f"[{provider}] Доступна роли Generator?", default=False
                )
                roles = {}
                if orch_flag:
                    roles["orchestrator"] = [_mid]
                if gen_flag:
                    roles["generator"] = [_mid]
                ok = await asyncio.to_thread(
                    _aum, provider, _mid, display or _mid, desc or "", roles or None
                )
                if ok:
                    try:
                        _new_details = await asyncio.to_thread(_gpd, provider)
                        _n = len(_new_details)
                    except Exception:
                        _n = _total
                    _msg_added = (
                        f"[{provider}] Модель {_mid} добавлена к существующим, "
                        f"всего: {_n}"
                    )
                    app.notify(_msg_added, severity="information")
                    try:
                        _ws = getattr(app, "active_workspace", None)
                        if _ws is not None:
                            _ws.write_line(_msg_added, markup=False)
                    except Exception:
                        pass
                else:
                    app.notify("Не удалось добавить модель", severity="error")
            else:
                models = await asyncio.to_thread(_gpm, provider)
                if not models:
                    app.notify(f"Нет моделей для {provider}", severity="warning")
                    continue
                labels = [f"{m[0]} — {m[1]}" for m in models]
                mapping = {lbl: m[0] for lbl, m in zip(labels, models)}
                selected = await tui_prompt(
                    app,
                    f"[{provider}] Модель для удаления:",
                    choices=labels,
                    title=f"🧩 {provider}: удалить модель",
                )
                target = mapping.get(selected or "")
                if not target:
                    continue
                if await tui_confirm(
                    app,
                    f"Удалить модель {target} у провайдера {provider}?",
                    default=False,
                ):
                    ok = await asyncio.to_thread(_rum, provider, target)
                    if ok:
                        try:
                            _new_details = await asyncio.to_thread(_gpd, provider)
                            _n = len(_new_details)
                        except Exception:
                            _n = _total
                        app.notify(
                            f"[{provider}] Модель {target} удалена (всего: {_n})",
                            severity="information",
                        )
                        try:
                            _ws = getattr(app, "active_workspace", None)
                            if _ws is not None:
                                _ws.write_line(
                                    f"[{provider}] Модель {target} удалена (всего: {_n})",
                                    markup=False,
                                )
                        except Exception:
                            pass
                    else:
                        app.notify("Не удалось удалить модель", severity="error")
            continue

        if choice == "7":
            try:
                from config.intermediate_agent_models import (
                    list_configurable_roles as _lcr,
                    ROLE_LABELS as _RL,
                )
                from config.provider_models import (
                    set_role_override as _sro,
                    clear_role_override as _cro,
                    set_role_models as _srm,
                    get_role_override as _gro,
                    get_provider_models as _gpm7,
                )
            except Exception as exc:
                app.notify(f"Управление ролями недоступно: {exc}", severity="error")
                continue
            _roles = list(_lcr())
            _role_labels = [f"{r} — {_RL.get(r, r)}" for r in _roles]
            _role_pick = await tui_prompt(
                app, "Роль для настройки:", choices=_role_labels, title="🎯 Роли агентов"
            )
            if not _role_pick:
                continue
            try:
                agent_name = _roles[_role_labels.index(_role_pick)]
            except (ValueError, IndexError):
                continue
            _cur = await asyncio.to_thread(_gro, agent_name)
            _cur_str = f"{_cur.get('provider')}/{_cur.get('model')}" if _cur else "авто"
            _action = await tui_prompt(
                app,
                f"Роль `{agent_name}` (текущая: {_cur_str}). Действие:",
                choices=[
                    "set — задать модель",
                    "reset — Авто/сброс (clear_role_override)",
                    "full — Полная замена списка роли (expert, set_role_models)",
                ],
                title="🎯 Роли агентов",
            )
            if not _action:
                continue
            if _action.startswith("reset"):
                ok = await asyncio.to_thread(_cro, agent_name)
                app.notify(
                    f"Роль {agent_name}: сброшено на авто" if ok else "Не удалось сбросить роль",
                    severity="information" if ok else "error",
                )
                continue
            providers_avail = list(cfg.get_available_providers())
            if not providers_avail:
                app.notify("Нет доступных провайдеров", severity="warning")
                continue
            provider = await tui_prompt(
                app, "Провайдер:", choices=providers_avail, title="🎯 Роли агентов"
            )
            if not provider:
                continue
            models = await asyncio.to_thread(_gpm7, provider)
            if not models:
                app.notify(f"Нет моделей для {provider}", severity="warning")
                continue
            labels = [f"{m[0]} — {m[1]}" for m in models]
            mapping = {lbl: m[0] for lbl, m in zip(labels, models)}
            selected = await tui_prompt(
                app, "Модель:", choices=labels, title="🎯 Роли агентов"
            )
            target_model = mapping.get(selected or "")
            if not target_model:
                continue
            if _action.startswith("full"):
                ok = await asyncio.to_thread(_srm, provider, agent_name, [target_model])
            else:
                ok = await asyncio.to_thread(_sro, agent_name, provider, target_model)
            if ok:
                _display_provider = provider
                _display_model = target_model
                if not _action.startswith("full"):
                    try:
                        _readback = await asyncio.to_thread(_gro, agent_name)
                    except Exception:
                        _readback = None
                    if isinstance(_readback, dict):
                        _rb_prov = _readback.get("provider")
                        _rb_model = _readback.get("model")
                        if _rb_prov and _rb_model:
                            _display_provider = str(_rb_prov)
                            _display_model = str(_rb_model)
                app.notify(
                    f"Роль {agent_name}: {_display_provider}/{_display_model}",
                    severity="information",
                )
            else:
                app.notify(
                    "Не удалось сохранить роль",
                    severity="error",
                )
            continue

        if choice == "8":
            name = await tui_prompt(
                app, "Имя нового провайдера (латиница):", free_input=True, title="➕ Провайдер"
            )
            if not name or not name.strip():
                continue
            base_url = await tui_prompt(
                app, "Base URL (например https://api.example.com/v1):", free_input=True, title="➕ Провайдер"
            )
            if not base_url or not base_url.strip():
                continue
            api_key = await tui_prompt(
                app, "API ключ:", free_input=True, title="➕ Провайдер"
            )
            if not api_key or not api_key.strip():
                continue
            ok = await asyncio.to_thread(
                cfg.add_provider, name.strip(), api_key.strip(), base_url.strip()
            )
            app.notify(
                f"Провайдер {name.strip()} добавлен" if ok else "Не удалось добавить провайдера",
                severity="information" if ok else "error",
            )
            continue

        if choice == "9":
            providers_to_remove = list(cfg.get_all_configured_providers())
            if not providers_to_remove:
                app.notify("Нет настроенных провайдеров", severity="warning")
                continue
            name = await tui_prompt(
                app, "Провайдер для удаления:", choices=providers_to_remove, title="➖ Удалить провайдера"
            )
            if not name:
                continue
            if await tui_confirm(app, f"Точно удалить провайдера {name}?", default=False):
                ok = await asyncio.to_thread(cfg.remove_provider, name)
                app.notify(
                    f"Провайдер {name} удалён" if ok else "Не удалось удалить провайдера",
                    severity="information" if ok else "error",
                )
            continue


class EnvAccessMenuScreen(ModalScreen):
    """Меню диагностики прав доступа к каталогу проекта и venv."""

    DEFAULT_CSS = _MENU_CSS
    BINDINGS = [("escape", "back", "Назад")]

    def __init__(self, status_lines: List[str]) -> None:
        """Создать экран с future и строками текущего статуса."""
        super().__init__()
        self.future: asyncio.Future = asyncio.get_running_loop().create_future()
        self._status_lines = status_lines

    def compose(self) -> ComposeResult:
        """Статус-заголовок + список действий."""
        header = "\n".join(self._status_lines)
        with Vertical(id="menu-box"):
            yield Label("🛡 Доступ и venv", id="menu-title")
            yield Static(header, id="env-status")
            yield OptionList(
                Option("[1] Исправить права автоматически (UAC/admin)", id="1"),
                Option("[2] Создать .venv сейчас", id="2"),
                Option("[3] Инструкции для моей ОС", id="3"),
                    Option("[4] Разрешить выполнение локальных скриптов (PowerShell)", id="4"),
                    Option("[0] Назад", id="0"),
                id="env-options",
            )
            with Horizontal(id="dialog-buttons"):
                yield Button("[ Закрыть ]", id="cancel-btn")

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        """Выбор действия → резолв future."""
        event.stop()
        self._done(str(event.option.id))

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Закрыть меню."""
        event.stop()
        self._cancel()

    def action_back(self) -> None:
        """Escape → закрыть меню."""
        self._cancel()

    def _done(self, value: str) -> None:
        """Резолвить future и закрыть экран (идемпотентно, через resolve_modal)."""
        resolve_modal(self, value)

    def _cancel(self) -> None:
        """Отменить меню (future → None) — идемпотентно, через resolve_modal."""
        resolve_modal(self, None)


async def show_env_access_settings(app) -> None:
    """Меню диагностики и исправления прав доступа к каталогу проекта."""
    import os as _os
    import sys as _sys

    from app.services.env_access import (
        create_venv,
        manual_instructions,
        probe,
        request_elevation_and_fix,
        get_powershell_policy,
        explain_execution_policy,
        enable_local_scripts,
    )

    while True:
        project_dir = (
            getattr(getattr(app.active_workspace, "state", None), "project_dir", None)
            or _os.getcwd()
        )

        status = await asyncio.to_thread(probe, project_dir)

        status_lines: List[str] = []
        if status.has_venv:
            status_lines.append(f"venv: найден {status.venv_path}")
        else:
            status_lines.append("venv: не найден")
        status_lines.append(
            f"права записи: {'✅' if status.has_write_access else '❌'}"
        )
        if status.reason:
            status_lines.append(f"причина: {status.reason}")
        status_lines.append(f"платформа: {status.platform}")

        choice = await push_modal(app, lambda: EnvAccessMenuScreen(status_lines))
        if choice is None or choice == "0":
            return

        if choice == "1":
            if await tui_confirm(
                app, "Принимаю — запросить права (UAC/admin)?", default=False
            ):
                ok = await asyncio.to_thread(
                    request_elevation_and_fix, project_dir
                )
                if ok:
                    app.notify(
                        "Права записи предоставлены", severity="information"
                    )
                else:
                    app.notify(
                        "Не удалось получить права (см. инструкции для вашей ОС)",
                        severity="warning",
                    )
            continue

        if choice == "2":
            ok = await asyncio.to_thread(create_venv, project_dir)
            if ok:
                app.notify(
                    "Виртуальное окружение .venv создано",
                    severity="information",
                )
            else:
                app.notify("Не удалось создать .venv", severity="error")
            continue

        if choice == "3":
            text = manual_instructions(_sys.platform)
            ws = getattr(app, "active_workspace", None)
            if ws is not None:
                ws.write_line(text, markup=False)
            else:
                app.notify("Нет активной вкладки — откройте вкладку, чтобы увидеть инструкции", severity="warning")
            continue

        if choice == "4":
            policy = get_powershell_policy()
            try:
                policies = policy.get("policies", {}) if isinstance(policy, dict) else {}
                current_user_policy = policies.get("CurrentUser", "неизвестно")
            except Exception:
                current_user_policy = "неизвестно"
            explain_text = explain_execution_policy()
            ws = getattr(app, "active_workspace", None)
            block = (
                explain_text
                + f"\n\nТекущая политика CurrentUser: {current_user_policy}"
            )
            if ws is not None:
                ws.write_line(block, markup=False)
            else:
                app.notify("Откройте вкладку, чтобы увидеть объяснение политики", severity="warning")
            if await tui_confirm(
                app,
                "Выполнить Set-ExecutionPolicy RemoteSigned -Scope CurrentUser? [y/N]",
                default=False,
            ):
                ok, message = await asyncio.to_thread(enable_local_scripts, project_dir)
                app.notify(
                    message,
                    severity="information" if ok else "warning",
                )
            continue


class McpMenuScreen(ModalScreen):
    """Меню управления MCP-серверами."""

    DEFAULT_CSS = _MENU_CSS
    BINDINGS = [("escape", "back", "Назад")]

    def __init__(
        self,
        status_lines: List[str],
        hint_lines: Optional[List[str]] = None,
    ) -> None:
        """Создать экран с future, статусом MCP и необязательной подсказкой."""
        super().__init__()
        self.future: asyncio.Future = asyncio.get_running_loop().create_future()
        self._status_lines = status_lines
        self._hint_lines = list(hint_lines or [])

    def compose(self) -> ComposeResult:
        """Статус-заголовок + список действий и подсказки навигации."""
        header = "\n".join(self._status_lines)
        with Vertical(id="menu-box"):
            yield Label("🔌 MCP-серверы", id="menu-title")
            yield Static(header, id="mcp-status")
            yield OptionList(
                Option("[1] Добавить сервер", id="1"),
                Option("[2] Включить/выключить", id="2"),
                Option("[3] Удалить", id="3"),
                Option("[4] Проверить подключение", id="4"),
                Option("[5] Установить SDK mcp", id="5"),
                Option("[6] Установить пакет сервера (pip)", id="6"),
                Option("[7] Установить uv (для uvx-серверов)", id="7"),
                Option("[8] Справка: что такое transport", id="8"),
                Option("[0] Назад", id="0"),
                id="mcp-options",
            )
            if self._hint_lines:
                yield Static("\n".join(self._hint_lines), id="mcp-last-result")
            with Horizontal(id="dialog-buttons"):
                yield Button("[ Закрыть ]", id="cancel-btn")
            yield Static(
                "↑/↓ — выбор · Enter — выполнить · Esc — назад в главное меню",
                id="mcp-nav-hint",
            )

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        """Выбор действия → резолв future."""
        event.stop()
        self._done(str(event.option.id))

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Закрыть меню."""
        event.stop()
        self._cancel()

    def action_back(self) -> None:
        """Escape → закрыть меню."""
        self._cancel()

    def _done(self, value: str) -> None:
        """Резолвить future и закрыть экран (идемпотентно, через resolve_modal)."""
        resolve_modal(self, value)

    def _cancel(self) -> None:
        """Отменить меню (future → None) — идемпотентно, через resolve_modal."""
        resolve_modal(self, None)


async def show_mcp_settings(app) -> None:
    """Меню управления MCP-серверами (подключение, добавление, тест)."""
    import json
    from app.mcp.bootstrap import split_args_line

    from app.mcp import get_mcp_manager
    from app.mcp.config_store import (
        default_entry,
        load_servers,
        normalize_command_entry,
        transport_help_lines,
    )

    manager = get_mcp_manager()
    last_result: Optional[str] = None
    last_result_ok: Optional[bool] = None

    while True:
        status = await asyncio.to_thread(manager.status)

        status_lines: List[str] = []
        hint_lines: List[str] = []
        if last_result:
            if last_result_ok is True:
                prefix = "✔ "
            elif last_result_ok is False:
                prefix = "⚠ "
            else:
                prefix = "ℹ "
            hint_lines.append(f"{prefix}{last_result}")
            last_result = None
            last_result_ok = None
        if not status:
            status_lines.append("Серверы не настроены — добавьте первый")
        else:
            for item in status:
                enabled = "✅" if item.get("enabled") else "🚫"
                connected = "подключён" if item.get("connected") else "не подключён"
                target_agents = item.get("target_agents", "all")
                scope_label = {
                    "orchestrator": "[Оркестратор+Пре-фильтр]",
                    "tester": "[Тестировщик]",
                    "all": "[Все]",
                }.get(target_agents, "[Все]")
                line = (
                    f"{item.get('name')} [{item.get('transport')}] {enabled} "
                    f"{connected}, N инструментов: {item.get('tool_count', 0)} "
                    f"{scope_label}"
                )
                if item.get("error"):
                    line += f" | ошибка: {item['error']}"
                _cmd = item.get("command") or ""
                if _cmd:
                    _args_joined = " ".join(
                        str(a) for a in (item.get("args") or [])
                    )
                    _launcher = _cmd + (f" {_args_joined}" if _args_joined else "")
                    line += f" (launcher: {_launcher})"
                status_lines.append(line)

        choice = await push_modal(
            app,
            lambda _s=status_lines, _h=hint_lines: McpMenuScreen(_s, _h),
        )
        if choice is None or choice == "0":
            return

        try:
            if choice == "1":
                name = await tui_prompt(
                    app, "Имя сервера (латиница):", free_input=True, title="🔌 MCP"
                )
                if not name or not name.strip():
                    continue
                try:
                    _existing_servers = load_servers()
                except Exception:
                    _existing_servers = []
                _target_cf = str(name).strip().casefold()
                _dup_srv = None
                for _s in _existing_servers:
                    try:
                        if _s.get("name") == name.strip():
                            _dup_srv = _s
                            break
                        if str(_s.get("name", "")).strip().casefold() == _target_cf:
                            _dup_srv = _s
                            break
                    except Exception:
                        continue
                if _dup_srv is not None:
                    _dup_name = _dup_srv.get("name", "")
                    last_result = (
                        f"Сервер с именем «{_dup_name}» уже существует. "
                        f"Введите другое имя."
                    )
                    last_result_ok = False
                    app.notify(last_result, severity="warning")
                    continue
                transport = await tui_prompt(
                    app,
                    "Transport:\n" + "\n".join(transport_help_lines()),
                    choices=["stdio", "http", "sse"],
                    default="stdio",
                    hint=None,
                    title="🔌 MCP transport",
                )
                if not transport:
                    continue

                entry = default_entry(name.strip(), transport)

                scope = await tui_prompt(
                    app,
                    "Назначение MCP-сервера:\n"
                    "  1 — orchestrator — 🎯 Только для Оркестратора и Пре-фильтра (анализ и планирование)\n"
                    "  2 — tester — 🧪 Только для Тестировщика (тестирование и верификация)\n"
                    "  3 — all — 🌐 Для всех агентов (Оркестратор, Пре-фильтр и Тестировщик)\n\n"
                    "Введите 1/2/3, названия роли (orchestrator/tester/all) или Enter для 'all'.",
                    choices=[
                        "1 — orchestrator — 🎯 Только для Оркестратора и Пре-фильтра",
                        "2 — tester — 🧪 Только для Тестировщика",
                        "3 — all — 🌐 Для всех агентов",
                    ],
                    free_input=True,
                    title="🔌 Назначение MCP-сервера",
                )
                if scope is None:
                    scope_value = "all"
                else:
                    scope_norm = str(scope).strip().lower()
                    if scope_norm.startswith("1") or scope_norm in ("orchestrator", "оркестратор"):
                        scope_value = "orchestrator"
                    elif scope_norm.startswith("2") or scope_norm in ("tester", "тестировщик", "тестер"):
                        scope_value = "tester"
                    else:
                        scope_value = "all"
                entry["target_agents"] = scope_value

                if transport == "stdio":
                    command = await tui_prompt(
                        app,
                        "Команда — имя исполняемого файла (uvx, npx, python) "
                        "или полный путь к нему (сохраняется как есть); "
                        "аргументы — в следующем поле:",
                        free_input=True,
                        title="🔌 MCP",
                    )
                    if not command or not command.strip():
                        continue
                    entry["command"] = command.strip()

                    args_raw = await tui_prompt(
                        app,
                        "Аргументы через пробел (например: blenderwright) — Enter, если нет:",
                        free_input=True,
                        title="🔌 MCP",
                    )
                    if args_raw and args_raw.strip():
                        entry["args"] = split_args_line(args_raw)
                else:
                    url = await tui_prompt(
                        app, "URL:", free_input=True, title="🔌 MCP"
                    )
                    if not url or not url.strip():
                        continue
                    entry["url"] = url.strip()

                timeout_raw = await tui_prompt(
                    app, "Timeout, сек (по умолчанию 60):", free_input=True, title="🔌 MCP"
                )
                if timeout_raw and timeout_raw.strip().isdigit():
                    entry["timeout"] = int(timeout_raw.strip())

                entry, notice = normalize_command_entry(entry)
                if notice:
                    app.notify(notice, severity="information")
                    last_result = notice
                    last_result_ok = None

                ok, msg = await asyncio.to_thread(manager.add_server, entry)
                last_result = msg
                last_result_ok = ok
                app.notify(msg, severity="information" if ok else "error")
                continue

            if choice == "2":
                servers = load_servers()
                if not servers:
                    app.notify("Нет настроенных серверов", severity="warning")
                    continue
                labels: List[str] = []
                mapping: Dict[str, Dict] = {}
                for item in servers:
                    sname = item.get("name", "")
                    enabled_mark = "✅" if item.get("enabled", True) else "🚫"
                    label = f"{sname} — {enabled_mark}"
                    labels.append(label)
                    mapping[label] = item
                selected = await tui_prompt(
                    app, "Выберите сервер:", choices=labels, title="🔌 MCP"
                )
                target = mapping.get(selected or "")
                if target is None:
                    continue
                new_enabled = not target.get("enabled", True)
                ok, msg = await asyncio.to_thread(
                    manager.set_enabled, target.get("name"), new_enabled
                )
                last_result = msg
                last_result_ok = ok
                app.notify(msg, severity="information" if ok else "error")
                continue

            if choice == "3":
                servers = load_servers()
                if not servers:
                    app.notify("Нет настроенных серверов", severity="warning")
                    continue
                labels = [item.get("name", "") for item in servers]
                selected = await tui_prompt(
                    app,
                    "Выберите сервер для удаления:",
                    choices=labels,
                    title="🔌 MCP",
                )
                if not selected:
                    continue
                if await tui_confirm(
                    app,
                    f"Удалить сервер '{selected}'? Будет удалён только конфиг; "
                    f"артефакты .ai-agent/mcp_outputs останутся.",
                    default=False,
                ):
                    ok, msg = await asyncio.to_thread(manager.remove_server, selected)
                    last_result = msg
                    last_result_ok = ok
                    app.notify(msg, severity="information" if ok else "error")
                continue

            if choice == "4":
                servers = load_servers()
                if not servers:
                    app.notify("Нет настроенных серверов", severity="warning")
                    continue
                labels = [item.get("name", "") for item in servers]
                selected = await tui_prompt(
                    app,
                    "Выберите сервер для проверки:",
                    choices=labels,
                    title="🔌 MCP",
                )
                if not selected:
                    continue
                ok, msg = await asyncio.to_thread(manager.test_connection, selected)
                ws = getattr(app, "active_workspace", None)
                if ws is not None:
                    try:
                        ws.write_line(
                            f"[{selected}] {'✅ ' if ok else '❌ '}{msg}", markup=False
                        )
                    except Exception:
                        app.notify(
                            msg,
                            severity="information" if ok else "error",
                        )
                else:
                    app.notify(msg, severity="information" if ok else "error")
                last_result = msg
                last_result_ok = ok
                continue

            if choice == "5":
                if await tui_confirm(
                    app,
                    "Будет выполнен: python -m pip install mcp. Установить SDK mcp?",
                    default=False,
                ):
                    from app.mcp import bootstrap as _mcp_bootstrap
                    ok, msg = await asyncio.to_thread(_mcp_bootstrap.ensure_mcp_sdk, True)
                    app.notify(msg, severity="information" if ok else "error")
                    last_result = (
                        f"{msg} Готово. Нажмите [4], чтобы проверить сервер, "
                        f"или Esc — назад."
                    )
                    last_result_ok = ok
                else:
                    app.notify("Установка отклонена", severity="information")
                    last_result = "Установка отклонена"
                    last_result_ok = None
                continue

            if choice == "6":
                package = await tui_prompt(
                    app,
                    "Имя pip-пакета для установки:",
                    free_input=True,
                    title="🔌 MCP: установка пакета",
                )
                if not package or not package.strip():
                    continue
                if await tui_confirm(
                    app,
                    f"Установить пакет '{package.strip()}' через pip?",
                    default=False,
                ):
                    from app.mcp import bootstrap as _mcp_bootstrap
                    ok, msg = await asyncio.to_thread(
                        _mcp_bootstrap.install_server_package, package.strip()
                    )
                    app.notify(msg, severity="information" if ok else "error")
                    last_result = (
                        f"{msg} Готово. Нажмите [4], чтобы проверить сервер, "
                        f"или Esc — назад."
                    )
                    last_result_ok = ok
                else:
                    app.notify("Установка отклонена", severity="information")
                    last_result = "Установка отклонена"
                    last_result_ok = None
                continue

            if choice == "7":
                if await tui_confirm(
                    app,
                    "Будет выполнен: python -m pip install uv "
                    "(даёт команды uv и uvx). Установить?",
                    default=False,
                ):
                    from app.mcp import bootstrap as _mcp_bootstrap
                    ok, msg = await asyncio.to_thread(
                        _mcp_bootstrap.install_server_package, "uv"
                    )
                    try:
                        from app.mcp.bootstrap import resolve_launcher_extended
                        _uvx_path, _uvx_hint = resolve_launcher_extended("uvx")
                    except Exception:
                        _uvx_path, _uvx_hint = "", ""
                    try:
                        if not _uvx_hint:
                            msg = f"{msg} uvx найден: {_uvx_path}."
                        else:
                            msg = (
                                f"{msg} uvx пока не найден в PATH — перезапустите "
                                f"приложение или укажите полный путь в поле «Команда»."
                            )
                    except Exception:
                        pass
                    last_result = (
                        f"{msg} Готово. Повторите [1] Добавить сервер и "
                        f"[4] Проверить подключение."
                    )
                    last_result_ok = ok
                    app.notify(msg, severity="information" if ok else "error")
                else:
                    last_result = "Установка отклонена"
                    last_result_ok = None
                    app.notify("Установка отклонена", severity="information")
                continue

            if choice == "8":
                help_lines = transport_help_lines()
                examples: List[str] = []
                specs = (
                    ("fetch", "stdio"),
                    ("remote", "http"),
                    ("remote-sse", "sse"),
                )
                for ename, etransport in specs:
                    try:
                        example_entry = default_entry(ename, etransport)
                        if etransport == "stdio":
                            example_entry["command"] = "uvx"
                            example_entry["args"] = ["mcp-server-fetch"]
                        else:
                            example_entry["url"] = "https://example.com/mcp"
                        rendered = json.dumps(
                            example_entry, ensure_ascii=False, indent=2
                        )
                        examples.append(f"--- {etransport} ---\n{rendered}")
                    except Exception:
                        continue
                text = "\n".join(help_lines)
                if examples:
                    text += "\n\n" + "\n\n".join(examples)
                ws = getattr(app, "active_workspace", None)
                if ws is not None:
                    try:
                        ws.write_line(text, markup=False)
                    except Exception:
                        app.notify(text, severity="information")
                else:
                    app.notify(text, severity="information")
                last_result = "Справка выведена в чат вкладки. Esc — назад."
                last_result_ok = None
                continue

        except Exception as exc:
            last_result = f"Ошибка: {exc}"
            last_result_ok = False
            app.notify(f"Ошибка: {exc}", severity="error")
            continue



