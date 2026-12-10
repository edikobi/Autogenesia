"""
Centralized registry of models per provider.
Easy to add/remove models by editing a single list.
"""
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple


USER_OVERLAY_PATH = Path(__file__).resolve().parent / "provider_models_user.json"

_USER_OVERLAY_CACHE: Optional[Dict[str, Any]] = None


def _empty_overlay() -> Dict[str, Any]:
    """Return a fresh empty overlay structure."""
    return {"providers": {}, "role_overrides": {}}


def _load_user_overlay() -> Dict[str, Any]:
    """Fault-tolerant load of the user overlay JSON. Never raises."""
    global _USER_OVERLAY_CACHE
    if _USER_OVERLAY_CACHE is not None:
        return _USER_OVERLAY_CACHE
    data = _empty_overlay()
    try:
        if USER_OVERLAY_PATH.exists():
            with open(USER_OVERLAY_PATH, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                providers = loaded.get("providers")
                if isinstance(providers, dict):
                    data["providers"] = providers
                role_overrides = loaded.get("role_overrides")
                if isinstance(role_overrides, dict):
                    data["role_overrides"] = role_overrides
    except Exception:
        data = _empty_overlay()
    _USER_OVERLAY_CACHE = data
    return data


def _save_user_overlay(data: Dict[str, Any]) -> bool:
    """Atomically persist the overlay; invalidate the cache. Never raises."""
    global _USER_OVERLAY_CACHE
    try:
        if not isinstance(data, dict):
            return False
        USER_OVERLAY_PATH.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=".pmo-", suffix=".json", dir=str(USER_OVERLAY_PATH.parent)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp_name, str(USER_OVERLAY_PATH))
        except Exception:
            try:
                os.remove(tmp_name)
            except OSError:
                pass
            raise
        _USER_OVERLAY_CACHE = None
        return True
    except Exception:
        return False

OPENROUTER_MODELS = [
    # Orchestrator models
    ("openai/gpt-5.2-codex", "GPT-5.2 Codex", "Новая модель от OpenAI, отзывы очень хорошие."),
    ("anthropic/claude-sonnet-4.5", "Claude Sonnet 4.5", "Рабочая лошадка. Хорошо работает с инструментами, неплохо анализирует."),
    ("anthropic/claude-sonnet-5", "Claude Sonnet 5", "Новая рабочая лошадка, говорят, лучше прошлой."),
    ("anthropic/claude-opus-4.5", "Claude Opus 4.5", "Гигант мысли! Только для ОЧЕНЬ серьёзных задач. Очень дорогой! Контекстное окно 200к токенов."),
    ("anthropic/claude-opus-4.8", "Claude Opus 4.8", "Гигант мысли! Контекстное окно 1 млн. токенов. Очень дорогой!"),
    ("google/gemini-3.1-pro-preview", "Gemini 3.1 Pro", "Огромное окно 1 млн токенов. Относительно дешёвая."),
    ("anthropic/claude-opus-5.5", "Claude Opus 5.5", "Гигант мысли нового поколения! Очень дорогой, только для ОЧЕНЬ серьёзных задач."),
    ("deepseek-v4-pro", "DeepSeek V4 PRO", "Неплохо думает, ОЧЕНЬ дешёвый! Маленькое контекстное окно."),
    ("deepseek-v4-flash", "DeepSeek V4 Flash", "Так себе думает, ОЧЕНЬ дешёвый! Маленькое контекстное окно."),
    ("moonshotai/kimi-k2.7-code", "Kimi K2.7 Code", "Очень неплохой китайский ИИ, но маленький контекст (200к)."),
    ("qwen/qwen3.7-plus", "Qwen3.7 Plus", "ИИ от китайцев, дешевый с неплохим знанием кода."),
    ("xiaomi/mimo-v2.5-pro", "Xiaomi MiMo-V2.5-Pro", "Нахваливают эту модель, должна быть топ за свои деньги."),
    ("z-ai/glm-5.2", "GLM 5.2", "Говорят, что передовая модель."),
    ("qwen/qwen3.7-max", "Qwen 3.7 Max", "Флагманская модель в серии Qwen3.7 от Alibaba."),
    ("minimax/minimax-m3", "MiniMAX M3", "Бьют рейтинги в тестах, как все китайцы."),
    ("x-ai/grok-4.3", "Grok 4.3", "Контекстное окно 1 млн., вроде особо не пиздит."),
    # Generator models
    ("z-ai/glm-5-turbo", "GLM 5 Turbo", "Китайская модель от Zhipu AI. Поддерживает thinking mode."),
    ("anthropic/claude-haiku-4.5", "Claude Haiku 4.5", "Лёгкая модель от Anthropic. Самая лучшая и исполнительная."),
    ("google/gemini-3-flash-preview", "Gemini 3 Flash", "Быстрая модель Google через OpenRouter. Хорошо подходит для генерации кода."),
    ("openai/gpt-5.1-codex-mini", "GPT-5.1-Codex-Mini", "Младшая модель CODEX от OpenAI, минимально думает."),
    ("qwen/qwen3.5-397b-a17b", "Qwen3.5 397B A17B", "Китайская ИИ с большим контекстным окном."),
    ("nvidia/nemotron-3-ultra-550b-a55b", "Nemotron 3 ULTRA", "Одна из лучших открытых моделей от NVIDIA, 262К контекста."),
    # Intermediate agent models (via OpenRouter)
    ("google/gemini-2.0-flash-001", "Gemini 2.0 Flash", "Быстрая модель для роутера и сжатия истории."),
    ("google/gemini-3.1-flash-lite", "Gemini 3.1 Flash Lite", "Лёгкая модель для валидации и перевода."),
    ("deepseek-chat", "DeepSeek Chat", "Базовая модель DeepSeek через OpenRouter."),
    ("qwen/qwen3-coder-next", "Qwen3 Coder Next", "Модель для исправления синтаксиса и индексации."),
    ("qwen/qwen3-30b-a3b-instruct-2507", "Qwen3 30B Instruct", "Модель для построения индекса."),
    # Additional models from MODEL_CONFIGS
    ("google/gemini-3.5-flash", "Gemini 3.5 Flash", "Модель Google с reasoning."),
    ("qwen/qwen3.5-plus-02-15", "Qwen3.5 Plus", "Модель Qwen с reasoning."),
    ("google/gemini-2.5-flash-lite-preview-09-2025", "Gemini 2.5 Flash Lite", "Предварительная версия Gemini 2.5 Flash Lite."),
]

ROUTERAI_MODELS = [
    ("openai/gpt-5.2-codex", "GPT-5.2 Codex", "GPT model via RouterAI"),
    ("anthropic/claude-opus-5.5", "Claude Opus 5.5", "Гигант мысли нового поколения! Очень дорогой, только для ОЧЕНЬ серьёзных задач."),
    ("google/gemini-4-argon", "Gemini 4 Argon", "это флагманская модель рассуждений от Google, созданная для сложной разработки программного обеспечения, глубокого математического и научного решения задач"),
    ("moonshotai/kimi-k3.1-pro", "Kimi K3.1 Pro", "флагманская open-weight мультимодальная модель рассуждений от Moonshot AI и преемник Kimi K3, прошедший пост-обучение, с контекстным окном в 1 млн токенов"),
    ("tencent/hy4", "Hy4", "Официальный выпуск Hy4 обеспечивает всесторонние и существенные улучшения по сравнению с Hy4 Preview, с особенно значительным приростом в агентных возможностях и эффективности в широком спектре долгосрочных, реальных задач продуктивности. Он также впервые представляет визуальное понимание."),
    ("qwen/qwen4-max", "Qwen4 Max", "флагманская модель в серии Qwen4 от Alibaba. Она принимает на вход текст, изображения и видео и возвращает текст."),
    ("google/gemini-4-carbon", "Gemini 4 Carbon", "это передовая модель Gemini 4 от Google для программирования, агентных сценариев и сложной работы с рассуждениями."),
    ("google/gemini-4-neon", "Gemini 4 Neon", "быстрая модель средней ценовой категории в семействе Gemini 4 от Google, созданная для программирования и агентной работы."),
    ("z-ai/glm-5.3-flash", "GLM 5.3 Flash (ROUTERAI)", "Это нативная мультимодальная модель обеспечивающая более высокую интеллектуальность, чем GLM-5.2, при сохранении исключительно экономичной архитектуры."),
    ("minimax/minimax-m4", "MiniMax M4", "подходит для требовательных агентных рабочих нагрузок, включая сложную разработку программного обеспечения."),
    ("z-ai/glm-5.4", "GLM 5.4", "первая флагманская модель Z.ai с нативными возможностями зрения."),

]

DEEPSEEK_MODELS = [
    ("deepseek-v4-flash", "DeepSeek V4 Flash", "Быстрая и дешёвая. Заменяет deepseek-chat."),
    ("deepseek-v4-pro", "DeepSeek V4 PRO", "Топовая с reasoning. Заменяет deepseek-reasoner."),
    ("deepseek-chat", "DeepSeek Chat (legacy)", "Устаревший алиас → deepseek-v4-flash (до 2026-07-24)."),
    ("deepseek-reasoner", "DeepSeek Reasoner (legacy)", "Устаревший алиас → deepseek-v4-pro (до 2026-07-24)."),
]

GLM_MODELS = [
    ("glm-5.3", "GLM 5.3", "Флагманская модель GLM от Zhipu AI. Передовая модель."),
    ("glm-5.2", "GLM 5.2", "Старый, но все еще акутальный флагман от Zhipu AI."),
    ("glm-5-turbo", "GLM 5 Turbo", "Быстрая модель GLM. Хороша для структурированного кода."),
    ("glm-5.3-flash", "GLM 5.3-Flash", "Это нативная мультимодальная модель обеспечивающая более высокую интеллектуальность, чем GLM-5.2, при сохранении исключительно экономичной архитектуры."),

]

OPENCODE_GO_MODELS = [
    ("deepseek-v4-pro", "DeepSeek V4 PRO", "Неплохо думает, ОЧЕНЬ дешёвый! Маленькое контекстное окно."),
    ("deepseek-v4-flash", "DeepSeek V4 Flash", "Так себе думает, ОЧЕНЬ дешёвый! Маленькое контекстное окно."),
    ("kimi-k2.7-code", "Kimi K2.7 Code", "Очень неплохой китайский ИИ, но маленький контекст (200к)."),
    ("kimi-k2.6", "Kimi K2.6", "Предыдущая версия Kimi, стабильная для генерации кода."),
    ("qwen3.7-plus", "Qwen3.7 Plus", "ИИ от китайцев, дешевый с неплохим знанием кода."),
    ("qwen3.7-max", "Qwen3.7 Max", "Флагманская модель в серии Qwen3.7 от Alibaba."),
    ("qwen3.6-plus", "Qwen3.6 Plus", "Предыдущая версия Qwen3.6 Plus, дешевле."),
    ("mimo-v2.5", "Xiaomi MiMo-V2.5", "Базовая модель Xiaomi MiMo."),
    ("mimo-v2.5-pro", "Xiaomi MiMo-V2.5-Pro", "Нахваливают эту модель, должна быть топ за свои деньги."),
    ("glm-5.2", "GLM 5.2", "Говорят, что передовая модель."),
    ("glm-5-turbo", "GLM 5 Turbo", "Быстрая модель GLM. Хороша для структурированного кода."),
    ("minimax-m3", "MiniMAX M3", "Бьют рейтинги в тестах, как все китайцы."),
]

QWENCLOUD_MODELS = [
    ("qwen3.7-max", "Qwen3.7 Max", "Флагманская модель Qwen3.7 от Alibaba через QwenCloud."),
    ("qwen3.5-plus", "Qwen3.5 Plus", "Быстрая и дешёвая модель Qwen3.5 Plus."),
    ("qwen3-coder-next", "Qwen3 Coder Next", "Специализированная модель для кода от Qwen."),
    ("qwen/qwen3.7-plus", "Qwen3.7 Plus", "ИИ от китайцев, дешевый с неплохим знанием кода."),
    ("deepseek-v4-pro", "DeepSeek V4 PRO", "Неплохо думает, ОЧЕНЬ дешёвый! Маленькое контекстное окно."),
    ("deepseek-v4-flash", "DeepSeek V4 Flash", "Так себе думает, ОЧЕНЬ дешёвый! Маленькое контекстное окно."),
    ("moonshotai/kimi-k2.7-code", "Kimi K2.7 Code", "Очень неплохой китайский ИИ, но маленький контекст (200к)."),
]

PROVIDER_MODELS = {
    "openrouter": OPENROUTER_MODELS,
    "routerai": ROUTERAI_MODELS,
    "deepseek": DEEPSEEK_MODELS,
    "glm": GLM_MODELS,
    "opencode_go": OPENCODE_GO_MODELS,
    "qwencloud": QWENCLOUD_MODELS,
}



# ============================================================================
# ЛИМИТЫ ВЫВОДА МОДЕЛЕЙ (редактируется пользователем)
# ============================================================================
# Максимальное количество токенов, которое модель может сгенерировать
# в одном ответе. api_client.py использует эту таблицу: если запрошенный
# max_tokens выше потолка, он автоматически снижается до потолка.
#
# Правила заполнения:
#   - Ключ — ID модели БЕЗ вендорного префикса (нормализация автоматическая:
#     "glm-5-turbo" и "z-ai/glm-5-turbo" считаются одной моделью).
#   - Значение — целое число токенов.
#   - Если модели нет в таблице — max_tokens отправляется как есть.
MODEL_OUTPUT_LIMITS = {
    "deepseek-chat": 7000,        # прямой API DeepSeek: жёсткий предел 8192 (с запасом)
    # Примеры (раскомментируйте/добавьте свои):
    # "glm-5-turbo": 32768,
    "deepseek-v4-pro": 160000,
    "deepseek-v4-flash": 160000,
    "mimo-v2.5-pro": 175000,
    "glm-5.2": 100000,
    "glm-5.3": 100000,
    "minimax-m3": 200000,
}


def get_model_output_limit(model_id: str) -> Optional[int]:
    """Возвращает заданный пользователем лимит вывода модели или None.

    None означает «модель не внесена в таблицу» — тогда действует значение роли.
    Поиск не зависит от вендорного префикса (та же нормализация, что и
    cfg.normalize_model_id, но без импорта settings — во избежание циклов).

    Args:
        model_id: Идентификатор модели (с префиксом или без).

    Returns:
        Лимит (int > 0) или None.
    """
    if not model_id:
        return None
    normalized = model_id.split("/", 1)[1] if "/" in model_id else model_id
    limit = MODEL_OUTPUT_LIMITS.get(normalized)
    return limit if isinstance(limit, int) and limit > 0 else None



def get_provider_models(provider: str) -> list:
    """Return 3-tuples ``(model_id, display_name, description)`` for provider.

    Static PROVIDER_MODELS entries + user-added overlay tuples − removed models,
    de-duplicated by model_id preserving static order first. Unknown/custom
    providers with overlay entries work; empty list when nothing configured.
    """
    static = list(PROVIDER_MODELS.get(provider, []) or [])
    overlay = _load_user_overlay()
    providers_overlay = overlay.get("providers") or {}
    entry = providers_overlay.get(provider) or {}

    removed = set(entry.get("removed_models") or [])
    added = entry.get("models") or []

    seen = set()
    out: List[Tuple[str, str, str]] = []
    for item in static:
        try:
            mid, name, desc = item[0], item[1], item[2]
        except Exception:
            continue
        if mid in removed:
            continue
        if mid in seen:
            continue
        seen.add(mid)
        out.append((mid, name, desc))

    for item in added:
        try:
            mid = item[0]
            name = item[1] if len(item) > 1 else mid
            desc = item[2] if len(item) > 2 else ""
        except Exception:
            continue
        if mid in removed:
            continue
        if mid in seen:
            continue
        seen.add(mid)
        out.append((mid, name, desc))

    return out



def get_provider_model_details(provider: str) -> List[Dict]:
    """Return per-model details for a provider (read-only, never raises).

    For every ``(model_id, name, description)`` returned by
    :func:`get_provider_models`, returns a dict with keys:
    ``id``, ``name``, ``description``, ``origin`` ("user"/"static"),
    ``roles`` — union of overlay role names whose authoritative id list
    contains the model id and static classification roles (``"orchestrator"``
    when the id is in :data:`ORCHESTRATOR_MODEL_IDS`, ``"generator"`` when it
    is in :data:`GENERATOR_MODEL_IDS`). Role names are de-duplicated and
    ordered stably: overlay roles first, then static ``"orchestrator"`` and
    ``"generator"``.

    Malformed overlay shapes degrade to empty ``roles`` / "static" origin.
    """
    try:
        base_models = get_provider_models(provider)
    except Exception:
        base_models = []

    user_model_ids: Set[str] = set()
    roles_map: Dict[str, List] = {}
    try:
        overlay = _load_user_overlay()
        providers_overlay = (overlay or {}).get("providers") or {}
        entry = providers_overlay.get(provider) or {}
        for item in (entry.get("models") or []):
            try:
                if isinstance(item, (list, tuple)) and item:
                    user_model_ids.add(item[0])
            except Exception:
                continue
        raw_roles = entry.get("roles") or {}
        if isinstance(raw_roles, dict):
            for role_name, ids in raw_roles.items():
                if isinstance(ids, list):
                    roles_map[role_name] = ids
    except Exception:
        user_model_ids = set()
        roles_map = {}

    # Resolve static classification sets defensively (module constants are
    # defined later in the same module; reference them lazily inside a guard).
    try:
        _orchestrator_ids = ORCHESTRATOR_MODEL_IDS
    except Exception:
        _orchestrator_ids = set()
    try:
        _generator_ids = GENERATOR_MODEL_IDS
    except Exception:
        _generator_ids = set()

    details: List[Dict] = []
    for mid, name, desc in base_models:
        try:
            roles_for_model: List[str] = []
            for role_name, ids in roles_map.items():
                if mid in ids and role_name not in roles_for_model:
                    roles_for_model.append(role_name)
            try:
                if mid in _orchestrator_ids and "orchestrator" not in roles_for_model:
                    roles_for_model.append("orchestrator")
            except Exception:
                pass
            try:
                if mid in _generator_ids and "generator" not in roles_for_model:
                    roles_for_model.append("generator")
            except Exception:
                pass
            details.append({
                "id": mid,
                "name": name,
                "description": desc,
                "origin": "user" if mid in user_model_ids else "static",
                "roles": roles_for_model,
            })
        except Exception:
            details.append({
                "id": str(mid),
                "name": str(name),
                "description": str(desc),
                "origin": "static",
                "roles": [],
            })
    return details



# ============================================================================
# ROLE CLASSIFICATION SETS
# ============================================================================

ORCHESTRATOR_MODEL_IDS = {
    "anthropic/claude-sonnet-5",
    "anthropic/claude-opus-4.5", "anthropic/claude-opus-4.8",
    "anthropic/claude-opus-5.5",
    "google/gemini-3.1-pro-preview",
    "deepseek-v4-pro",
    "qwen/qwen3.8-max",
    "xiaomi/mimo-v2.5-pro", "mimo-v2.5-pro", "mimo-v2.5",
    "z-ai/glm-5.2", "glm-5.2", "glm-5.3", "glm-5.3-flash", "z-ai/glm-5.3-flash",
    "minimax/minimax-m3", "minimax-m3",
    "x-ai/grok-4.7",
    "tencent/hy4",
    "google/gemini-4-argon",
    "moonshotai/kimi-k3.1-pro",
    "nvidia/nemotron-3-ultra-550b-a55b",
    "deepseek/deepseek-v4-flash", "deepseek-v4-flash",
    "qwen/qwen4-max",
    "google/gemini-4-carbon",
    "google/gemini-4-neon",
    "z-ai/glm-5.3-flash",
    "z-ai/glm-5.4",
    "minimax/minimax-m4",
    
}

GENERATOR_MODEL_IDS = {
    # --- OpenRouter / RouterAI variants (full vendor/model prefix) ---
    "z-ai/glm-5-turbo",
    "nvidia/nemotron-3-ultra-550b-a55b",
    "qwen/qwen3-coder-next",
    "qwen/qwen3-30b-a3b-instruct-2507",
    "qwen/qwen3.7-plus",
    "minimax/minimax-m3",
    "z-ai/glm-5.2",
    "glm-5.3",
    "z-ai/glm-5.3-flash",
    "deepseek/deepseek-v4-flash",
    "deepseek/deepseek-v4-pro",
    "xiaomi/mimo-v2.5-pro",
    # --- Direct-provider variants (no prefix, for deepseek / glm / opencode_go / qwencloud) ---
    "glm-5-turbo",
    "glm-5.3-flash",
    "qwen3-coder-next",
    "qwen3.7-max",
    "minimax-m3",
    "glm-5.2",
    "kimi-k2.7-code",
    "deepseek-v4-flash",
    "deepseek-v4-pro",
    "mimo-v2.5-pro",
    "mimo-v2.5",
    "tencent/hy4",
    "qwen/qwen4-max",
    "z-ai/glm-5.3-flash",
    "z-ai/glm-5.4",
    "minimax/minimax-m4",

}


def get_role_models(provider: str, role: str) -> list:
    """Return models for a given provider filtered by role classification.

    Overlay ``roles`` (per provider) is authoritative when present and non-empty:
    matching entries are returned from ``get_provider_models(provider)`` in the
    declared order. Otherwise static classification is applied against
    ``get_provider_models(provider)`` (overlay-aware) with the historical
    orchestrator-tier safety-net preserved.
    """
    overlay = _load_user_overlay()
    providers_overlay = overlay.get("providers") or {}
    provider_entry = providers_overlay.get(provider) or {}
    role_lists = provider_entry.get("roles") or {}

    orchestrator_tier_roles = {"orchestrator", "pre_filter", "tester", "pipeline"}

    def _tier_alias(r: str) -> str:
        if r in orchestrator_tier_roles:
            return "orchestrator"
        return r

    requested = _tier_alias(role)

    # Authoritative overlay roles: try the exact role, then the tier alias.
    authoritative_ids = None
    for key in (role, requested, "orchestrator" if requested == "orchestrator" else None):
        if key and isinstance(role_lists, dict):
            val = role_lists.get(key)
            if isinstance(val, list) and val:
                authoritative_ids = list(val)
                break

    provider_models = get_provider_models(provider)

    if authoritative_ids is not None:
        by_id = {}
        for (m, n, d) in provider_models:
            by_id.setdefault(m, (m, n, d))
        result = []
        for mid in authoritative_ids:
            if mid in by_id:
                result.append(by_id[mid])
        if result:
            return result
        # None of the authoritative ids resolve to catalogue entries: preserve
        # the user's expert ``set_role_models`` choice as synthetic
        # catalogue-shaped tuples in the declared order, rather than silently
        # discarding it in favour of static classification.
        _synthetic: list = []
        for mid in authoritative_ids:
            if isinstance(mid, str) and mid:
                _synthetic.append((mid, mid, ""))
        if _synthetic:
            return _synthetic

    is_orchestrator_tier = role in orchestrator_tier_roles
    ids = ORCHESTRATOR_MODEL_IDS if is_orchestrator_tier else GENERATOR_MODEL_IDS
    result = [(m, n, d) for (m, n, d) in provider_models if m in ids]

    if is_orchestrator_tier:
        classified = GENERATOR_MODEL_IDS | ORCHESTRATOR_MODEL_IDS
        for (m, n, d) in provider_models:
            if m not in classified and (m, n, d) not in result:
                result.append((m, n, d))

    return result




VISION_MODEL_IDS: Set[str] = {
    "google/gemini-3.1-pro-preview",
    "google/gemini-3.5-flash",
    "tencent/hy4",
    "qwen/qwen4-max",
    "glm-5.3-flash",
    "moonshotai/kimi-k3.1-pro",
}


def model_supports_vision(model_id: str) -> bool:
    """Return True when the model appears vision-capable.

    Checks the exact known set, prefix/substring heuristics (gpt-4o,
    claude-3+, gemini, vision, multimodal) and any overlay-declared ids.
    Never raises; empty → False.
    """
    if not model_id or not isinstance(model_id, str):
        return False
    try:
        normalized = model_id.split("/", 1)[1] if "/" in model_id else model_id
    except Exception:
        normalized = model_id

    def _match(candidate: str) -> bool:
        c = candidate.split("/", 1)[1] if "/" in candidate else candidate
        if c == normalized or candidate == model_id:
            return True
        return c in model_id or model_id in candidate

    for known in VISION_MODEL_IDS:
        if _match(known):
            return True

    lower = normalized.lower()
    lower_full = model_id.lower()
    heuristic_substrings = (
        "gpt-4o", "gpt-4.1", "gpt-4.5", "gpt-5",
        "claude-3", "claude-opus", "claude-sonnet", "claude-haiku",
        "gemini-1", "gemini-2", "gemini-3", "gemini-4",
        "vision", "multimodal", "pixtral",
    )
    for sub in heuristic_substrings:
        if sub in lower or sub in lower_full:
            return True

    try:
        overlay = _load_user_overlay()
        providers_overlay = overlay.get("providers") or {}
        for _prov, entry in providers_overlay.items():
            if not isinstance(entry, dict):
                continue
            for vid in (entry.get("supports_vision") or []):
                if isinstance(vid, str) and _match(vid):
                    return True
    except Exception:
        pass

    return False

# ============================================================================
# OVERLAY CRUD (additive, atomic, cache-invalidating)
# ============================================================================

def get_overlay() -> Dict[str, Any]:
    """Return a deep-safe copy of the current user overlay."""
    data = _load_user_overlay()
    try:
        return json.loads(json.dumps(data))
    except Exception:
        return _empty_overlay()


def get_role_override(agent_name: str) -> Optional[Dict[str, str]]:
    """Return the per-agent override ``{'provider', 'model'}`` or None.

    Preserves the signature, return type, direct single-role behaviour,
    tolerance to malformed overlay data, and never-raise behaviour. Adds
    virtual readback for ``"indexer"``: the three concrete override entries
    (``index_builder_qwen``, ``index_builder_deepseek``, ``index_updater``)
    are read together and returned as a single ``{'provider', 'model'}`` only
    when all three exist, are well-formed, and agree on both provider and
    model. If they are missing or disagree, a well-formed explicit legacy
    ``role_overrides["indexer"]`` entry is used as a compatibility fallback;
    otherwise ``None`` is returned. Never creates or writes an ``indexer``
    key here — the overlay schema remains
    ``{"providers", "role_overrides"}``.
    """
    if not agent_name:
        return None

    try:
        overlay = _load_user_overlay()
        overrides = overlay.get("role_overrides") or {}
    except Exception:
        return None

    # === VIRTUAL-ROLE READBACK: indexer ===
    if agent_name == "indexer":
        try:
            _targets = None
            try:
                from config.intermediate_agent_models import (
                    expand_role_override_targets as _expand,
                )
                _targets = _expand("indexer")
            except Exception:
                _targets = None

            if _targets:
                _entries: List[tuple] = []
                _all_ok = True
                for _target in _targets:
                    _entry = overrides.get(_target)
                    if not isinstance(_entry, dict):
                        _all_ok = False
                        break
                    _p = _entry.get("provider")
                    _m = _entry.get("model")
                    if not _p or not _m:
                        _all_ok = False
                        break
                    _entries.append((str(_p), str(_m)))
                if _all_ok and _entries:
                    _first = _entries[0]
                    if all(_e == _first for _e in _entries):
                        return {
                            "provider": _first[0],
                            "model": _first[1],
                        }
        except Exception:
            pass

        # Compatibility fallback: well-formed explicit legacy entry.
        try:
            _legacy = overrides.get("indexer")
            if (
                isinstance(_legacy, dict)
                and _legacy.get("provider")
                and _legacy.get("model")
            ):
                return {
                    "provider": str(_legacy["provider"]),
                    "model": str(_legacy["model"]),
                }
        except Exception:
            pass
        return None

    entry = overrides.get(agent_name)
    if isinstance(entry, dict) and entry.get("provider") and entry.get("model"):
        return {"provider": str(entry["provider"]), "model": str(entry["model"])}
    return None



def get_provider_flags(provider: str) -> Dict[str, Any]:
    """Return overlay flags for a provider (strip_vendor_prefix, reasoning, etc.)."""
    if not provider:
        return {}
    overlay = _load_user_overlay()
    entry = (overlay.get("providers") or {}).get(provider) or {}
    flags: Dict[str, Any] = {}
    if "strip_vendor_prefix" in entry:
        flags["strip_vendor_prefix"] = bool(entry.get("strip_vendor_prefix"))
    if "supports_reasoning_effort" in entry:
        flags["supports_reasoning_effort"] = bool(entry.get("supports_reasoning_effort"))
    return flags


def list_custom_providers() -> List[str]:
    """Return provider names defined only in the overlay (custom)."""
    overlay = _load_user_overlay()
    providers_overlay = overlay.get("providers") or {}
    custom: List[str] = []
    for name, entry in providers_overlay.items():
        if not isinstance(entry, dict):
            continue
        # Custom = not one of the built-in PROVIDER_MODELS keys.
        if name not in PROVIDER_MODELS:
            custom.append(name)
    return custom



def list_all_provider_names(configured_providers=None) -> List[str]:
    """Return a stable, de-duplicated, ordered provider catalogue.

    Built-in ``PROVIDER_MODELS`` keys first, then the passed
    ``configured_providers`` (if any), then ``list_custom_providers()``
    overlay names. Never raises; on any failure returns at least the built-in
    keys.
    """
    names: List[str] = []
    seen: Set[str] = set()

    def _add(candidate: Any) -> None:
        """Append ``candidate`` when it is a non-empty unseen string."""
        if isinstance(candidate, str) and candidate and candidate not in seen:
            seen.add(candidate)
            names.append(candidate)

    try:
        for _p in PROVIDER_MODELS.keys():
            _add(_p)
    except Exception:
        pass
    try:
        for _p in (configured_providers or []):
            _add(_p)
    except Exception:
        pass
    try:
        for _p in list_custom_providers():
            _add(_p)
    except Exception:
        pass
    return names



def add_user_model(provider: str, model_id: str, display_name: str = "", description: str = "", roles=None) -> bool:
    """Add a user model to the overlay. Returns False on invalid input."""
    if not provider or not model_id:
        return False
    try:
        overlay = _load_user_overlay()
        providers = overlay.setdefault("providers", {})
        entry = providers.setdefault(provider, {})
        models = entry.setdefault("models", [])
        display = display_name or model_id
        desc = description or ""
        # Remove from removed_models if present
        removed = entry.get("removed_models") or []
        if model_id in removed:
            removed = [m for m in removed if m != model_id]
            entry["removed_models"] = removed
        # Deduplicate: replace existing entry with same id
        models = [m for m in models if not (isinstance(m, (list, tuple)) and m and m[0] == model_id)]
        models.append([model_id, display, desc])
        entry["models"] = models
        if roles and isinstance(roles, dict):
            role_map = entry.setdefault("roles", {})
            for role_name, ids in roles.items():
                if isinstance(ids, list):
                    existing = role_map.get(role_name)
                    if isinstance(existing, list) and existing:
                        merged = list(existing)
                        seen = set(merged)
                        for mid in ids:
                            if mid not in seen:
                                merged.append(mid)
                                seen.add(mid)
                        role_map[role_name] = merged
                    else:
                        # First add for this role: seed the authoritative list with
                        # the models currently visible for the role so an additive
                        # add never shrinks it. Best-effort only — a seed failure or
                        # a non-iterable result degrades to ``list(ids)``.
                        seeded: List[str] = []
                        try:
                            visible = get_role_models(provider, role_name)
                            seed_ids: List[str] = []
                            for item in visible:
                                seed_ids.append(item[0])
                            seeded = seed_ids
                        except Exception:
                            seeded = []
                        merged = list(seeded)
                        seen = set(merged)
                        for mid in ids:
                            if mid not in seen:
                                merged.append(mid)
                                seen.add(mid)
                        role_map[role_name] = merged
        return _save_user_overlay(overlay)
    except Exception:
        return False



def remove_user_model(provider: str, model_id: str) -> bool:
    """Remove a model (records removal even for static defaults)."""
    if not provider or not model_id:
        return False
    try:
        overlay = _load_user_overlay()
        providers = overlay.setdefault("providers", {})
        entry = providers.setdefault(provider, {})
        models = entry.get("models") or []
        models = [m for m in models if not (isinstance(m, (list, tuple)) and m and m[0] == model_id)]
        entry["models"] = models
        removed = entry.get("removed_models") or []
        if model_id not in removed:
            removed.append(model_id)
        entry["removed_models"] = removed
        roles_map = entry.get("roles") or {}
        if isinstance(roles_map, dict):
            for role_name, ids in list(roles_map.items()):
                if isinstance(ids, list):
                    roles_map[role_name] = [m for m in ids if m != model_id]
        return _save_user_overlay(overlay)
    except Exception:
        return False


def set_role_models(provider: str, role: str, model_ids) -> bool:
    """Set the authoritative overlay model list for a provider role."""
    if not provider or not role:
        return False
    try:
        ids = list(model_ids or [])
        overlay = _load_user_overlay()
        providers = overlay.setdefault("providers", {})
        entry = providers.setdefault(provider, {})
        role_map = entry.setdefault("roles", {})
        role_map[role] = ids
        return _save_user_overlay(overlay)
    except Exception:
        return False


def add_user_provider(name: str, base_url: str = "", strip_vendor_prefix: bool = True, supports_reasoning_effort: bool = False) -> bool:
    """Register an overlay custom provider with flags."""
    if not name:
        return False
    try:
        overlay = _load_user_overlay()
        providers = overlay.setdefault("providers", {})
        entry = providers.setdefault(name, {})
        if base_url:
            entry["base_url"] = base_url
        entry["strip_vendor_prefix"] = bool(strip_vendor_prefix)
        entry["supports_reasoning_effort"] = bool(supports_reasoning_effort)
        return _save_user_overlay(overlay)
    except Exception:
        return False


def remove_user_provider(name: str) -> bool:
    """Remove overlay provider metadata."""
    if not name:
        return False
    try:
        overlay = _load_user_overlay()
        providers = overlay.get("providers") or {}
        if name in providers:
            del providers[name]
            overlay["providers"] = providers
            return _save_user_overlay(overlay)
        return True
    except Exception:
        return False


def set_role_override(agent_name: str, provider: str, model: str) -> bool:
    """Persist a per-agent override mapping ``{provider, model}``.

    Preserves input validation, one atomic write through
    ``_save_user_overlay``, lazy expansion, and the three concrete
    ``indexer`` writes. When ``agent_name == "indexer"`` the obsolete
    explicit ``role_overrides["indexer"]`` entry is removed in the same
    in-memory overlay before the single atomic save, so the readback is
    derived from the three concrete roles and no stale value can mask the
    group. No new explicit virtual key is created.
    """
    if not agent_name or not provider or not model:
        return False
    try:
        overlay = _load_user_overlay()
        overrides = overlay.setdefault("role_overrides", {})
        _targets = [agent_name]
        _remove_legacy_indexer = False
        if agent_name == "indexer":
            try:
                from config.intermediate_agent_models import expand_role_override_targets
                _expanded = expand_role_override_targets(agent_name)
            except Exception:
                _expanded = None
            if _expanded:
                _targets = list(_expanded)
                _remove_legacy_indexer = True
        for _target in _targets:
            overrides[_target] = {"provider": provider, "model": model}
        if _remove_legacy_indexer:
            try:
                overrides.pop("indexer", None)
            except Exception:
                pass
        overlay["role_overrides"] = overrides
        return _save_user_overlay(overlay)
    except Exception:
        return False




def clear_role_override(agent_name: str) -> bool:
    """Remove the per-agent override for ``agent_name``.

    Preserves one atomic ``_save_user_overlay`` call, isolated deletion,
    and neighbouring override preservation. Resolves the virtual group
    through a lazy import of
    ``config.intermediate_agent_models.expand_role_override_targets`` and
    deletes only those override keys from ``role_overrides``. For
    ``"indexer"`` the three expanded concrete keys AND any obsolete
    explicit ``role_overrides["indexer"]`` key are removed together so the
    virtual group is fully cleared. Invalid/empty ``agent_name``, expansion
    failure, or write failure returns ``False`` without mutating the
    persisted overlay.
    """
    if not agent_name:
        return False
    try:
        try:
            from config.intermediate_agent_models import expand_role_override_targets
        except Exception:
            return False
        try:
            _targets = expand_role_override_targets(agent_name)
        except Exception:
            return False
        if not _targets:
            _targets = [agent_name]
        overlay = _load_user_overlay()
        overrides = overlay.get("role_overrides")
        if not isinstance(overrides, dict):
            overrides = {}
        for _target in _targets:
            overrides.pop(_target, None)
        if agent_name == "indexer":
            overrides.pop("indexer", None)
        overlay["role_overrides"] = overrides
        return _save_user_overlay(overlay)
    except Exception:
        return False



