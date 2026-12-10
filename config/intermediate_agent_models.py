"""
Constants for intermediate agent models per provider, plus a function to select
the appropriate model based on available providers.

These models are protected from the user's global reasoning_effort — each agent
has its own *_REASONING_EFFORT constant (default None).
"""

from typing import List, Tuple, Optional, Dict


# Pre-filter model is chosen by the user from ORCHESTRATOR_MODEL_IDS (same list).
# No separate PREFILTER_MODELS constant — it does not exist by design.

# 2. Router
ROUTER_MODELS = {
    "openrouter": "google/gemini-2.0-flash-001",
    "routerai": "google/gemini-2.0-flash-001",
    "deepseek": "deepseek-v4-flash",
    "glm": "glm-5-turbo",
    "opencode_go": "deepseek-v4-flash",
    "qwencloud": "qwen3.5-plus",
}
ROUTER_REASONING_EFFORT = None

# 3. Validator (small and large)
VALIDATOR_SMALL_MODELS = {
    "openrouter": "google/gemini-3.1-flash-lite",
    "routerai": "google/gemini-3.1-flash-lite",
    "deepseek": "deepseek-v4-flash",
    "glm": "glm-5-turbo",
    "opencode_go": "deepseek-v4-flash",
    "qwencloud": "qwen3-coder-next",
}
VALIDATOR_LARGE_MODELS = {
    "openrouter": "deepseek/deepseek-v4-flash",
    "routerai": "deepseek/deepseek-v4-flash",
    "deepseek": "deepseek-v4-flash",
    "glm": "glm-5.2",
    "opencode_go": "deepseek-v4-flash",
    "qwencloud": "qwen3.5-plus",
}
VALIDATOR_REASONING_EFFORT = None

# 4. Syntax Fixer (A and B)
SYNTAX_FIXER_MODEL_A = {
    "openrouter": "qwen/qwen3-coder-next",
    "routerai": "qwen/qwen3-coder-next",
    "deepseek": "deepseek-v4-flash",
    "glm": "glm-5-turbo",
    "opencode_go": "deepseek-v4-flash",
    "qwencloud": "qwen3-coder-next",
}
SYNTAX_FIXER_MODEL_B = {
    "openrouter": "google/gemini-3.1-flash-lite",
    "routerai": "google/gemini-3.1-flash-lite",
    "deepseek": "deepseek-v4-flash",
    "glm": "glm-5-turbo",
    "opencode_go": "deepseek-v4-flash",
    "qwencloud": "qwen3-coder-next",
}
SYNTAX_FIXER_REASONING_EFFORT = None

# 5. Index Builder (Qwen and DeepSeek)
INDEX_BUILDER_QWEN_MODELS = {
    "openrouter": "qwen/qwen3-30b-a3b-instruct-2507",
    "routerai": "qwen/qwen3-30b-a3b-instruct-2507",
    "qwencloud": "qwen3-coder-next",
    "opencode_go": "deepseek-v4-flash",
    "deepseek": "deepseek-v4-flash",
    "glm": "glm-5-turbo",
}
INDEX_BUILDER_DEEPSEEK_MODELS = {
    "openrouter": "deepseek/deepseek-v4-flash",
    "routerai": "deepseek/deepseek-v4-flash",
    "deepseek": "deepseek-v4-flash",
    "glm": "glm-5-turbo",
    "qwencloud": "deepseek-v4-flash",
    "opencode_go": "deepseek-v4-flash",
}
INDEX_BUILDER_REASONING_EFFORT = None

# 6. Compressor
COMPRESSOR_MODELS = {
    "openrouter": "google/gemini-2.0-flash-001",
    "routerai": "openai/gpt-5.2-codex",
    "deepseek": "deepseek-v4-flash",
    "glm": "glm-5-turbo",
    "qwencloud": "qwen3.5-plus",
    "opencode_go": "deepseek-v4-flash",
}
COMPRESSOR_REASONING_EFFORT = None

# 7. Context Manager
CONTEXT_MANAGER_MODELS = {
    "openrouter": "google/gemini-2.0-flash-001",
    "routerai": "openai/gpt-5.2-codex",
    "deepseek": "deepseek-v4-flash",
    "glm": "glm-5-turbo",
    "qwencloud": "deepseek-v4-flash",
    "opencode_go": "deepseek-v4-flash",
}
CONTEXT_MANAGER_REASONING_EFFORT = None

# 8. Tester Translator
TESTER_TRANSLATOR_MODELS = {
    "openrouter": "google/gemini-3.1-flash-lite",
    "routerai": "google/gemini-3.1-flash-lite",
    "deepseek": "deepseek-v4-flash",
    "glm": "glm-5-turbo",
    "opencode_go": "deepseek-v4-flash",
    "qwencloud": "deepseek-v4-flash",
}
TESTER_TRANSLATOR_REASONING_EFFORT = None

# 9. Translator
TRANSLATOR_MODELS = {
    "openrouter": "google/gemini-3.1-flash-lite",
    "routerai": "google/gemini-3.1-flash-lite",
    "deepseek": "deepseek-v4-flash",
    "glm": "glm-5-turbo",
    "opencode_go": "deepseek-v4-flash",
    "qwencloud": "deepseek-v4-flash",
}
TRANSLATOR_REASONING_EFFORT = None

# 10. Project Map
PROJECT_MAP_MODELS = {
    "openrouter": "deepseek-v4-flash",
    "routerai": "deepseek-v4-flash",
    "deepseek": "deepseek-v4-flash",
    "glm": "glm-5-turbo",
    "qwencloud": "deepseek-v4-flash",
    "opencode_go": "deepseek-v4-flash",
}
PROJECT_MAP_REASONING_EFFORT = None

# 11. Index Updater
INDEX_UPDATER_MODELS = {
    "openrouter": "deepseek-v4-flash",
    "routerai": "deepseek-v4-flash",
    "deepseek": "deepseek-v4-flash",
    "glm": "glm-5-turbo",
    "qwencloud": "deepseek-v4-flash",
    "opencode_go": "deepseek-v4-flash",
}
INDEX_UPDATER_REASONING_EFFORT = None

# Models for which thinking MUST be disabled by default in intermediate agent roles.
# According to DeepSeek API docs: thinking is ON by default for V4 models.
# Disabling is done via extra_body={"thinking": {"type": "disabled"}} (handled by api_client).
# The sentinel value "disabled" in reasoning_effort signals this to api_client._make_request().
THINKING_DISABLED_INTERMEDIATE_MODELS = {
    # DeepSeek V4 Flash — fast/cheap, thinking overhead is counterproductive for agent tasks
    "deepseek-v4-flash",
    "deepseek/deepseek-v4-flash",
    # GLM 5 Turbo — fast model, no native reasoning benefit for agent tasks
    "glm-5-turbo",
    "z-ai/glm-5-turbo",
}

# 12. Master registry
# "pre_filter" removed — pre-filter uses ORCHESTRATOR_MODEL_IDS (same list).
INTERMEDIATE_AGENT_REGISTRY: Dict[str, Tuple[dict, Optional[str]]] = {
    "router":             (ROUTER_MODELS,             ROUTER_REASONING_EFFORT),
    "validator_small":    (VALIDATOR_SMALL_MODELS,    VALIDATOR_REASONING_EFFORT),
    "validator_large":    (VALIDATOR_LARGE_MODELS,    VALIDATOR_REASONING_EFFORT),
    "syntax_fixer_a":     (SYNTAX_FIXER_MODEL_A,      SYNTAX_FIXER_REASONING_EFFORT),
    "syntax_fixer_b":     (SYNTAX_FIXER_MODEL_B,      SYNTAX_FIXER_REASONING_EFFORT),
    "index_builder_qwen": (INDEX_BUILDER_QWEN_MODELS, INDEX_BUILDER_REASONING_EFFORT),
    "index_builder_deepseek": (INDEX_BUILDER_DEEPSEEK_MODELS, INDEX_BUILDER_REASONING_EFFORT),
    "compressor":         (COMPRESSOR_MODELS,         COMPRESSOR_REASONING_EFFORT),
    "context_manager":    (CONTEXT_MANAGER_MODELS,    CONTEXT_MANAGER_REASONING_EFFORT),
    "tester_translator":  (TESTER_TRANSLATOR_MODELS,  TESTER_TRANSLATOR_REASONING_EFFORT),
    "translator":         (TRANSLATOR_MODELS,         TRANSLATOR_REASONING_EFFORT),
    "project_map":        (PROJECT_MAP_MODELS,        PROJECT_MAP_REASONING_EFFORT),
    "index_updater":      (INDEX_UPDATER_MODELS,      INDEX_UPDATER_REASONING_EFFORT),
}


def get_intermediate_model(agent_name: str, available_providers: list, preferred_provider: Optional[str] = None) -> Tuple[str, Optional[str], Optional[str]]:
    """Select the appropriate model for an intermediate agent based on available providers.

    Before the registry lookup, consults ``config.provider_models.get_role_override``
    so a user overlay override wins. Custom provider names are appended to the
    priority list so a user-selected custom provider is reachable.

    Returns:
        Tuple of (model_id, reasoning_effort, provider_name).
    """
    if agent_name not in INTERMEDIATE_AGENT_REGISTRY:
        raise ValueError(f"Unknown intermediate agent: {agent_name}. "
                         f"Valid agents: {list(INTERMEDIATE_AGENT_REGISTRY.keys())}")

    # Overlay role override wins when its provider is actually available.
    try:
        from config.provider_models import get_role_override, list_custom_providers
    except Exception:
        get_role_override = None

    if get_role_override is not None:
        try:
            override = get_role_override(agent_name)
        except Exception:
            override = None
        if override:
            ov_provider = override.get("provider")
            ov_model = override.get("model")
            if ov_provider in (available_providers or []) and ov_model:
                # Respect the registry reasoning-effort sentinel only when no
                # explicit override reasoning is declared — default None.
                registry_effort = None
                try:
                    _models_dict, registry_effort = INTERMEDIATE_AGENT_REGISTRY[agent_name]
                except Exception:
                    registry_effort = None
                return ov_model, registry_effort, ov_provider

    models_dict, reasoning_effort = INTERMEDIATE_AGENT_REGISTRY[agent_name]

    model_id = None
    resolved_provider: Optional[str] = None

    if preferred_provider is not None and preferred_provider in available_providers and preferred_provider in models_dict:
        model_id = models_dict[preferred_provider]
        resolved_provider = preferred_provider
    else:
        # Provider priority order; custom providers are appended.
        priority = ["deepseek", "glm", "qwencloud", "opencode_go", "openrouter", "routerai"]
        try:
            from config.provider_models import list_custom_providers
            for cp in list_custom_providers():
                if cp not in priority:
                    priority.append(cp)
        except Exception:
            pass

        for provider in priority:
            if provider in available_providers and provider in models_dict:
                model_id = models_dict[provider]
                resolved_provider = provider
                break

    if model_id is None and "openrouter" in models_dict:
        model_id = models_dict["openrouter"]
        resolved_provider = "openrouter"

    if model_id is None and models_dict:
        first_provider = next(iter(models_dict))
        model_id = models_dict[first_provider]
        resolved_provider = first_provider

    if model_id is None:
        raise ValueError(f"No model available for agent: {agent_name}")

    if model_id in THINKING_DISABLED_INTERMEDIATE_MODELS and reasoning_effort is None:
        return model_id, "disabled", resolved_provider

    return model_id, reasoning_effort, resolved_provider




def get_orchestrator_model_for_agent(available_providers: list, preferred_provider: Optional[str] = None) -> Tuple[str, Optional[str], Optional[str]]:
    """Select an orchestrator-tier model for agents that need orchestrator-level intelligence.

    Reads ``get_role_override("orchestrator")`` first. The override wins
    ONLY when its provider is in ``available_providers``, its model ID is
    non-empty, AND that exact model ID appears as ``item[0]`` in
    ``get_provider_models(provider)`` — custom models added through the
    CLI/TUI are included because ``get_provider_models`` merges the user
    overlay. A missing, malformed, stale, or unavailable override silently
    falls through to the existing ordered
    ``get_role_models(provider, "orchestrator")`` loop. Exceptions from
    override or catalogue lookup are treated as "no valid override"; there
    is no speculative fallback tree beyond the existing dynamic loop.
    Custom-provider support and reasoning-effort sentinel handling are
    preserved.

    Args:
        available_providers: List of provider names that have API keys configured.
        preferred_provider: Optional explicitly preferred provider. Tried first.

    Returns:
        Tuple of (model_id, None, provider_name).

    Raises:
        ValueError: If no orchestrator model available from any configured provider.
    """
    from config.provider_models import (
        get_role_models,
        get_role_override,
        get_provider_models,
    )

    # Role override wins ONLY with verified catalogue membership.
    try:
        _override = get_role_override("orchestrator")
    except Exception:
        _override = None
    if _override:
        try:
            _ov_provider = _override.get("provider")
            _ov_model = _override.get("model")
            _override_valid = False
            if _ov_provider in (available_providers or []) and _ov_model:
                try:
                    _catalogue = get_provider_models(_ov_provider) or []
                except Exception:
                    _catalogue = []
                for _item in _catalogue:
                    try:
                        if _item and _item[0] == _ov_model:
                            _override_valid = True
                            break
                    except Exception:
                        continue
            if _override_valid:
                return (_ov_model, None, _ov_provider)
        except Exception:
            pass

    # Build ordered provider list: preferred first, then priority, then remaining
    priority = ["deepseek", "glm", "qwencloud", "opencode_go", "openrouter", "routerai"]
    ordered = []
    if preferred_provider and preferred_provider in available_providers:
        ordered.append(preferred_provider)
    for provider in priority:
        if provider in available_providers and provider not in ordered:
            ordered.append(provider)
    for provider in available_providers:
        if provider not in ordered:
            ordered.append(provider)

    # Try ordered providers
    for provider in ordered:
        models = get_role_models(provider, "orchestrator")
        if models:
            return (models[0][0], None, provider)

    raise ValueError("No orchestrator model available from any configured provider")





def get_generator_model_for_agent(available_providers: list, preferred_provider: Optional[str] = None) -> Tuple[str, Optional[str], Optional[str]]:
    """Select a generator-tier model for the code_generator agent.

    Reads ``get_role_override("generator")`` first. The override wins ONLY
    when its provider is in ``available_providers``, its model ID is
    non-empty, AND that exact model ID appears as ``item[0]`` in
    ``get_provider_models(provider)`` — custom models added through the
    CLI/TUI are included because ``get_provider_models`` merges the user
    overlay. A missing, malformed, stale, or unavailable override silently
    falls through to the existing ordered
    ``get_role_models(provider, "generator")`` loop. Exceptions from
    override or catalogue lookup are treated as "no valid override"; there
    is no speculative fallback tree beyond the existing dynamic loop.

    Args:
        available_providers: List of provider names that have API keys configured.
        preferred_provider: Optional explicitly preferred provider. Tried first.

    Returns:
        Tuple of (model_id, None, provider_name).

    Raises:
        ValueError: If no generator model available from any configured provider.
    """
    from config.provider_models import (
        get_role_models,
        get_role_override,
        get_provider_models,
    )

    # Role override wins ONLY with verified catalogue membership.
    try:
        _override = get_role_override("generator")
    except Exception:
        _override = None
    if _override:
        try:
            _ov_provider = _override.get("provider")
            _ov_model = _override.get("model")
            _override_valid = False
            if _ov_provider in (available_providers or []) and _ov_model:
                try:
                    _catalogue = get_provider_models(_ov_provider) or []
                except Exception:
                    _catalogue = []
                for _item in _catalogue:
                    try:
                        if _item and _item[0] == _ov_model:
                            _override_valid = True
                            break
                    except Exception:
                        continue
            if _override_valid:
                return (_ov_model, None, _ov_provider)
        except Exception:
            pass

    # Build ordered provider list: preferred first, then priority, then remaining
    priority = ["deepseek", "glm", "qwencloud", "opencode_go", "openrouter", "routerai"]
    ordered = []
    if preferred_provider and preferred_provider in available_providers:
        ordered.append(preferred_provider)
    for provider in priority:
        if provider in available_providers and provider not in ordered:
            ordered.append(provider)
    for provider in available_providers:
        if provider not in ordered:
            ordered.append(provider)

    # Try ordered providers
    for provider in ordered:
        models = get_role_models(provider, "generator")
        if models:
            return (models[0][0], None, provider)

    raise ValueError("No generator model available from any configured provider")





def get_orchestrator_models_3level(available_providers: list, preferred_provider: Optional[str] = None) -> Tuple[Dict[str, str], Optional[str]]:
    """Select three orchestrator-tier models (simple/medium/complex) for the 3-level router.

    Picks models from the orchestrator list of the preferred provider (or first
    available provider with orchestrator models). The list is split into three tiers:
        - 3+ models: first=simple, middle=medium, last=complex
        - 2 models:  first=simple, last=complex; medium=complex
        - 1 model:   all three levels = that single model

    Args:
        available_providers: List of provider names that have API keys configured.
        preferred_provider: Optional explicitly preferred provider. Tried first.

    Returns:
        Tuple of (models_dict, provider_name) where models_dict has keys
        "simple", "medium", "complex" mapping to model_id strings, and
        provider_name is the provider from which models were selected.

    Raises:
        ValueError: If no orchestrator model available from any configured provider.
    """
    from config.provider_models import get_role_models

    # Build ordered provider list: preferred first, then priority, then remaining
    priority = ["deepseek", "glm", "qwencloud", "opencode_go", "openrouter", "routerai"]
    ordered = []
    if preferred_provider and preferred_provider in available_providers:
        ordered.append(preferred_provider)
    for provider in priority:
        if provider in available_providers and provider not in ordered:
            ordered.append(provider)
    for provider in available_providers:
        if provider not in ordered:
            ordered.append(provider)

    selected_models = None
    selected_provider: Optional[str] = None
    for provider in ordered:
        models = get_role_models(provider, "orchestrator")
        if models:
            selected_models = models
            selected_provider = provider
            break

    if not selected_models:
        raise ValueError("No orchestrator model available from any configured provider")

    model_ids = [m[0] for m in selected_models]

    if len(model_ids) >= 3:
        simple = model_ids[0]
        medium = model_ids[len(model_ids) // 2]
        complex_m = model_ids[-1]
    elif len(model_ids) == 2:
        simple = model_ids[0]
        medium = model_ids[-1]
        complex_m = model_ids[-1]
    else:
        simple = medium = complex_m = model_ids[0]

    return ({"simple": simple, "medium": medium, "complex": complex_m}, selected_provider)

# ============================================================================
# ROLE LABELS, CONFIGURABLE ROLES AND VIRTUAL-ROLE EXPANSION
# ============================================================================

ROLE_LABELS: Dict[str, str] = {
    "router": "Маршрутизатор запросов",
    "validator_small": "Валидатор (малая модель)",
    "validator_large": "Валидатор (большая модель)",
    "syntax_fixer_a": "Исправитель синтаксиса A",
    "syntax_fixer_b": "Исправитель синтаксиса B",
    "index_builder_qwen": "Построитель индекса (Qwen)",
    "index_builder_deepseek": "Построитель индекса (DeepSeek)",
    "compressor": "Компрессор истории",
    "context_manager": "Менеджер контекста",
    "tester_translator": "Переводчик тестировщика",
    "translator": "Переводчик",
    "project_map": "Карта проекта",
    "index_updater": "Обновитель индекса",
    "orchestrator": "Оркестратор",
    "generator": "Генератор кода",
    "indexer": "Индексация (группа)",
}


def list_configurable_roles() -> List[str]:
    """Ordered list of all configurable roles for UI menus.

    Returns every ``INTERMEDIATE_AGENT_REGISTRY`` key in registry order, then
    ``orchestrator``, ``generator`` and ``indexer``. Pure and never raises.
    """
    roles: List[str] = list(INTERMEDIATE_AGENT_REGISTRY.keys())
    for _extra in ("orchestrator", "generator", "indexer"):
        if _extra not in roles:
            roles.append(_extra)
    return roles


def expand_role_override_targets(role_name: str) -> List[str]:
    """Expand a virtual role into its concrete override target names.

    ``"indexer"`` -> ``["index_builder_qwen", "index_builder_deepseek", "index_updater"]``;
    any other name -> ``[role_name]``; empty/None -> ``[]``. Never raises.
    """
    if not role_name:
        return []
    if role_name == "indexer":
        return ["index_builder_qwen", "index_builder_deepseek", "index_updater"]
    return [role_name]
