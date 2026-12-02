"""
Gestión del registro de proveedores: CRUD, generación de configs litellm, switch activo.
El estado persiste en providers.json. Los configs YAML se generan dinámicamente.
"""
import asyncio
import ipaddress
import json
import os
import re
import shutil
import sys
import threading
import time
import httpx
import yaml
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Optional
from urllib.parse import SplitResult, urlsplit
from app.models.provider import Provider, ProviderRegistry
from app.models.smart import DEFAULT_CLI_AGENTS, CliAgent, default_tier_table
from app.core.config import env_value, get_settings
from app.core.logging import get_logger
from app.services.process_identity import (
    ProcessIdentity,
    find_owned_processes,
    kill_quietly,
    owned_process,
)
from app.services.settings_service import is_valid_env_key

log = get_logger(__name__)

_registry_lock = threading.Lock()
_switch_lock = asyncio.Lock()

_RETIRED_ANTIGRAVITY_MODEL_RE = re.compile(r"^gemini-3\.8-flash-(low|medium|high)$")
_OLD_ANTIGRAVITY_ALT_MODEL = "claude-sonnet-4-6"  # agy dropped the old slugs and second pool on 2026-12-01

LITELLM_PORT = 4001
_LITELLM_IDENTITY = ProcessIdentity(
    name_prefixes=("python", "litellm"), port=LITELLM_PORT, cmdline_marker="litellm",
)

# Aliases que el proxy siempre expone — las herramientas externas (Claude Code, etc.) los usan
PROXY_ALIASES = ["claude-sonnet-5-5", "claude-opus-5-5", "claude-haiku-5-5", "claude-fable-5-1", "claude-sonnet-4-6", "claude-opus-4-6", "gpt-4o"]

_DEFAULTS: list[dict] = [
    {
        "id": "copilot",
        "name": "GitHub Copilot",
        "description": "GitHub Copilot Business API",
        "api_base": "https://api.business.githubcopilot.com",
        "litellm_prefix": "openai",
        "auth_env_var": "COPILOT_SESSION_TOKEN",
        "extra_headers": {
            "Copilot-Integration-Id": "vscode-chat",
            "Editor-Version": "vscode/1.85.0",
        },
        "models_endpoint": "https://api.business.githubcopilot.com/models",
        "models_auth_env_var": "COPILOT_SESSION_TOKEN",
        "active_model": "claude-sonnet-4.6",
        "model_info": {"supports_response_api": False},
        "use_chat_completions_for_anthropic": True,
        "max_tools": 128,
    },
    {
        "id": "anthropic",
        "name": "Anthropic",
        "description": "Claude API directa",
        "api_base": "https://api.anthropic.com",
        "litellm_prefix": "anthropic",
        "auth_env_var": "ANTHROPIC_API_KEY",
        "active_model": "claude-sonnet-5-5",
        "use_chat_completions_for_anthropic": True,
    },
    {
        "id": "lmstudio",
        "name": "LM Studio",
        "description": "Servidor local OpenAI-compatible (LM Studio / Ollama)",
        "api_base": "http://127.0.0.1:1234/v1",
        "litellm_prefix": "openai",
        "auth_env_var": "",
        "models_endpoint": "http://127.0.0.1:1234/v1/models",
        "active_model": "google/gemma-4-26b-a4b",
    },
    {
        "id": "nvidia_nim",
        "name": "NVIDIA NIM",
        "description": "NVIDIA NIM — 150+ modelos gratis (DeepSeek V4 Flash, Llama, Qwen, Nemotron). 40 req/min.",
        "api_base": "https://integrate.api.nvidia.com/v1",
        "litellm_prefix": "openai",
        "auth_env_var": "NVIDIA_NIM_API_KEY",
        "models_endpoint": "https://integrate.api.nvidia.com/v1/models",
        "models_auth_env_var": "NVIDIA_NIM_API_KEY",
        "active_model": "deepseek-ai/deepseek-v4-flash",
        "drop_params": True,
        "rate_limit_rpm": 40,
    },
    {
        "id": "openrouter",
        "name": "OpenRouter",
        "description": "Cientos de modelos — incluye opciones gratuitas",
        "api_base": "https://openrouter.ai/api/v1",
        "litellm_prefix": "openrouter",
        "auth_env_var": "OPENROUTER_API_KEY",
        "models_endpoint": "https://openrouter.ai/api/v1/models",
        "models_auth_env_var": "OPENROUTER_API_KEY",
        "active_model": "minimax/minimax-m3.1-flash:free",
        "drop_params": True,
    },
    {
        "id": "deepseek",
        "name": "DeepSeek",
        "description": "Modelos DeepSeek — Chat y Reasoner",
        "api_base": "https://api.deepseek.com/v1",
        "litellm_prefix": "deepseek",
        "auth_env_var": "DEEPSEEK_API_KEY",
        "active_model": "deepseek-chat",
        "drop_params": True,
    },
    {
        "id": "llamacpp",
        "name": "llama.cpp (Local multi-GPU)",
        "description": "llama-server gestionado — Vulkan multi-GPU (tensor-split), Anthropic Messages API nativa",
        "api_base": "http://127.0.0.1:4002",
        "litellm_prefix": "openai",
        "auth_env_var": "",
        "models_endpoint": "http://127.0.0.1:4002/v1/models",
        "active_model": "local",
        "anthropic_native": True,
        "drop_params": True,
        "local_launch": {
            "exe_path": "",
            "model_path": "",
            "ctx_size": 32768,
            "split_mode": "layer",
            "tensor_split": "auto",
            "ngl": 999,
            "extra_args": [],
        },
    },
    {
        "id": "ollama",
        "name": "Ollama (Local)",
        "description": "Modelos locales via Ollama — Anthropic Messages API nativa (Ollama >= 0.33)",
        "api_base": "http://127.0.0.1:11434",
        "litellm_prefix": "openai",
        "auth_env_var": "",
        "models_endpoint": "http://127.0.0.1:11434/api/tags",
        "active_model": "llama3.2",
        "anthropic_native": True,
        "drop_params": True,
    },
]


def _registry_path() -> Path:
    return Path(get_settings().litellm_config_dir) / "providers.json"


def _config_dir() -> Path:
    return Path(get_settings().litellm_config_dir)


def _new_default_fields(provider: Provider, defaults: dict) -> dict:
    """Fields from defaults that differ from Pydantic zero-value and aren't already set on provider."""
    pydantic_defaults = {name: field.default for name, field in Provider.model_fields.items()}
    p_dict = provider.model_dump()
    patches = {}
    for key, default_val in defaults.items():
        if key not in pydantic_defaults:
            continue
        pydantic_default = pydantic_defaults[key]
        current_val = p_dict.get(key, pydantic_default)
        if current_val == pydantic_default and default_val != pydantic_default:
            patches[key] = default_val
    return patches


def model_info_for(provider: Provider, model: str) -> dict:
    if not model or model == provider.active_model:
        return provider.model_info
    return provider.model_info_by_model.get(model, {})


def _backup_corrupt_registry(path: Path) -> Optional[Path]:
    """Copia el providers.json dañado a un respaldo providers.json.corrupt-<AAAAMMDD-HHMMSS>.

    Nunca pisa un respaldo existente: si el nombre ya está ocupado agrega -1, -2, ...
    Retorna la ruta del respaldo o None si no se pudo copiar."""
    try:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        backup = path.with_name(f"providers.json.corrupt-{stamp}")
        if backup.exists():
            i = 1
            while path.with_name(f"providers.json.corrupt-{stamp}-{i}").exists():
                i += 1
            backup = path.with_name(f"providers.json.corrupt-{stamp}-{i}")
        shutil.copy2(path, backup)
        return backup
    except Exception as e:
        log.warning("registry_backup_failed", error=str(e))
        return None


def load_registry() -> ProviderRegistry:
    path = _registry_path()
    if not path.exists():
        log.info("registry_not_found_seeding_defaults")
        registry = ProviderRegistry(
            active_provider_id="copilot",
            providers=[Provider(**d) for d in _DEFAULTS],
        )
        save_registry(registry)
        return registry
    last_error: Optional[Exception] = None
    registry = None
    for _attempt in range(2):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            registry = ProviderRegistry(**data)
            last_error = None
            break
        except Exception as e:
            last_error = e
            if _attempt == 0:
                # Puede ser una lectura a mitad de una escritura: reintentar una vez.
                time.sleep(0.1)
    if last_error is not None or registry is None:
        backup = _backup_corrupt_registry(path) if path.exists() else None
        log.error("registry_load_error", error=str(last_error), backup=str(backup) if backup else "")
        fallback = ProviderRegistry(providers=[Provider(**d) for d in _DEFAULTS])
        fallback._loaded_from_defaults = True
        return fallback
    try:
        existing_ids = {p.id for p in registry.providers}

        # Add new providers that weren't in providers.json
        added = [Provider(**d) for d in _DEFAULTS if d["id"] not in existing_ids]
        if added:
            registry.providers.extend(added)

        # Patch existing providers with new default fields (e.g. max_tools added in a new release)
        defaults_by_id = {d["id"]: d for d in _DEFAULTS}
        patched = []
        for i, p in enumerate(registry.providers):
            if p.id in defaults_by_id:
                patches = _new_default_fields(p, defaults_by_id[p.id])
                if p.id == "anthropic" and p.active_model == "claude-sonnet-4-6":
                    patches["active_model"] = "claude-sonnet-5-5"
                if patches:
                    registry.providers[i] = p.model_copy(update=patches)
                    patched.append(p.id)

        seeded = _seed_smart_defaults(registry)
        if added or patched or seeded:
            save_registry(registry)
            log.info("registry_migrated", added=[p.id for p in added], patched=patched, seeded=seeded)
        return registry
    except Exception as e:
        log.error("registry_load_error", error=str(e))
        return ProviderRegistry(providers=[Provider(**d) for d in _DEFAULTS])


def _place_seeded_agent(agent_id: str, order: list[str]) -> list[str]:
    if agent_id in ("muse", "anthropic"):
        return [agent_id] + order
    if agent_id == "nvidia" and "openrouter" in order:
        position = order.index("openrouter") + 1
        return order[:position] + [agent_id] + order[position:]
    if agent_id in ("openrouter", "junie", "nvidia") and "deepseek" in order:
        position = order.index("deepseek")
        return order[:position] + [agent_id] + order[position:]
    return order + [agent_id]


def _seed_agent_order(registry: ProviderRegistry, existing: set[str], agent_id: str) -> None:
    if agent_id in existing:
        return
    orders = registry.delegation.tier_order
    if any(agent_id in order for order in orders.values()):
        return
    # La posición inicial se migra solo al sembrar el agente; después el orden es del usuario.
    registry.delegation.tier_order = {
        tier: _place_seeded_agent(agent_id, order) for tier, order in orders.items()
    }


def _seed_claude_tier_models(registry: ProviderRegistry) -> list[str]:
    tier_models = next(d["model_by_tier"] for d in DEFAULT_CLI_AGENTS if d["id"] == "claude")
    seeded: list[str] = []
    for agent in registry.cli_agents:
        # sin modelo explícito Claude Code corre todo en Opus con la cuenta Max
        if agent.base == "claude" and not agent.model_by_tier and not agent.default_model:
            agent.model_by_tier = dict(tier_models)
            seeded.append(f"{agent.key}.model_by_tier")
    return seeded


def _map_retired_antigravity_model(model: str) -> str:
    match = _RETIRED_ANTIGRAVITY_MODEL_RE.fullmatch(model)
    if not match:
        return model
    return f"gemini-4-hydrogen-{match.group(1)}"


def _migrate_antigravity_models(registry: ProviderRegistry) -> list[str]:
    migrated: list[str] = []
    for agent in registry.cli_agents:
        if agent.base != "antigravity":
            continue

        mapped_default = _map_retired_antigravity_model(agent.default_model)
        if mapped_default != agent.default_model:
            agent.default_model = mapped_default
            migrated.append(f"{agent.key}.default_model")

        mapped_tiers = {
            tier: _map_retired_antigravity_model(model)
            for tier, model in agent.model_by_tier.items()
        }
        for tier, model in mapped_tiers.items():
            if model != agent.model_by_tier[tier]:
                migrated.append(f"{agent.key}.model_by_tier.{tier}")
        if mapped_tiers != agent.model_by_tier:
            agent.model_by_tier = mapped_tiers

        if agent.alt_model_on_quota == _OLD_ANTIGRAVITY_ALT_MODEL:
            agent.alt_model_on_quota = ""
            migrated.append(f"{agent.key}.alt_model_on_quota")
    return migrated


def _seed_nvidia_model_info(registry: ProviderRegistry) -> list[str]:
    seeded: list[str] = []
    agent = next((a for a in registry.cli_agents if a.id == "nvidia"), None)
    provider = next((p for p in registry.providers if p.id == "nvidia_nim"), None)
    if agent is None or provider is None:
        return seeded
    models: list[str] = []
    for m in [agent.default_model, *agent.fallback_models]:
        if m and m not in models:
            models.append(m)
    for m in models:
        entry = provider.model_info_by_model.setdefault(m, {})
        if "supports_tools" not in entry:
            entry["supports_tools"] = True
            seeded.append(f"nvidia_nim.model_info_by_model[{m}].supports_tools")
    return seeded


def _seed_smart_defaults(registry: ProviderRegistry) -> list[str]:
    """Agrega agentes CLI faltantes (deshabilitados) y una tabla de tiers inicial
    cuando no hay ninguna. Nunca toca lo que el usuario ya configuró."""
    seeded: list[str] = []
    existing = {a.id for a in registry.cli_agents}
    for defaults in DEFAULT_CLI_AGENTS:
        if defaults["id"] not in existing:
            registry.cli_agents.append(CliAgent(**defaults))
            seeded.append(f"cli:{defaults['id']}")
    seeded += _seed_claude_tier_models(registry)
    seeded += _migrate_antigravity_models(registry)
    _seed_agent_order(registry, existing, "deepseek")
    _seed_agent_order(registry, existing, "muse")
    _seed_agent_order(registry, existing, "openrouter")
    _seed_agent_order(registry, existing, "nvidia")
    _seed_agent_order(registry, existing, "junie")
    _seed_agent_order(registry, existing, "anthropic")
    if "anthropic" not in existing and "anthropic" not in registry.delegation.thinkers:
        registry.delegation.thinkers.insert(0, "anthropic")
    if not registry.smart.tiers and registry.providers:
        registry.smart.tiers = default_tier_table({p.id for p in registry.providers})
        seeded.append("smart.tiers")
    seeded += _seed_nvidia_model_info(registry)
    return seeded


def _replace_with_retry(source: Path, target: Path, attempts: int = 5) -> None:
    """En Windows os.replace falla si otro proceso tiene el destino abierto en ese instante."""
    for attempt in range(attempts):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if attempt == attempts - 1:
                source.unlink(missing_ok=True)
                raise
            time.sleep(0.05)


class RegistryNotSaved(RuntimeError):
    """El registro en memoria salió de los defaults porque providers.json no se pudo leer."""


def save_registry(registry: ProviderRegistry) -> None:
    if registry._loaded_from_defaults:
        log.error("registry_save_refused", reason="loaded_from_defaults")
        raise RegistryNotSaved("providers.json no se pudo leer; no se guardan los valores por defecto encima")
    path = _registry_path()
    tmp_path = path.with_name(f"providers.json.tmp-{os.getpid()}-{threading.get_ident()}")
    tmp_path.write_text(registry.model_dump_json(indent=2), encoding="utf-8")
    _replace_with_retry(tmp_path, path)
    log.info("registry_saved", active=registry.active_provider_id, count=len(registry.providers))


def get_provider(provider_id: str) -> Optional[Provider]:
    registry = load_registry()
    return next((p for p in registry.providers if p.id == provider_id), None)


# Patrones en el model ID que indican que NO es un LLM de chat compatible con Claude Code
_NON_CHAT_PATTERNS = re.compile(
    r'(rerank|embed|encod|classif|safety|moderat|detect|segment|caption|'
    r'whisper|tts|speech|transcri|ocr|vision-only|image-gen|diffusion|'
    r'speaker|lip.?sync|religh|rembg|ising|synthetic-video)',
    re.IGNORECASE,
)


def is_chat_model(model_id: str) -> bool:
    return not _NON_CHAT_PATTERNS.search(model_id)


def _models_headers(provider: Provider) -> dict:
    env_var = provider.models_auth_env_var or provider.auth_env_var
    token = env_value(env_var) if env_var else ""
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    headers.update(provider.extra_headers)
    return headers


def _raw_model_items(raw) -> list:
    # OpenAI devuelve {"data": [...]}, otros una lista directa o {"models": [...]}
    return raw if isinstance(raw, list) else raw.get("data", raw.get("models", []))


def _chat_model_items(items: list) -> list[dict]:
    seen: set[str] = set()
    result = []
    for m in items:
        if not isinstance(m, dict):
            continue
        model_id = m.get("id") or m.get("name")
        if not model_id or model_id in seen or not is_chat_model(model_id):
            continue
        seen.add(model_id)
        result.append({**m, "id": model_id})
    return result


async def fetch_model_items(provider: Provider) -> list[dict]:
    if not provider.models_endpoint:
        return []
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(provider.models_endpoint, headers=_models_headers(provider))
        resp.raise_for_status()
        raw = resp.json()
    return _chat_model_items(_raw_model_items(raw))


def set_routing(enabled: bool, rules: list, fallback_provider_ids: Optional[list[str]] = None) -> dict:
    with _registry_lock:
        registry = load_registry()
        registry.routing_enabled = enabled
        registry.routing_rules = rules
        if fallback_provider_ids is not None:
            registry.fallback_provider_ids = fallback_provider_ids
        save_registry(registry)
        return {
            "enabled": enabled,
            "rules": rules,
            "fallback_provider_ids": registry.fallback_provider_ids,
        }


def update_smart_config(smart=None, cli_agents=None, delegation=None) -> ProviderRegistry:
    """Actualización parcial de la gestión inteligente (None = no tocar)."""
    with _registry_lock:
        registry = load_registry()
        if smart is not None:
            registry.smart = smart
        if cli_agents is not None:
            registry.cli_agents = cli_agents
        if delegation is not None:
            registry.delegation = delegation
        save_registry(registry)
        if cli_agents is not None:
            log.info(
                "smart_config_saved",
                enabled_agents=[a.id for a in registry.cli_agents if a.enabled],
                delegation_enabled=registry.delegation.enabled,
            )
        return registry


def _rule_matches(rule, model_name: str, prompt_tokens: int, tier: str) -> bool:
    if rule.min_tokens and prompt_tokens < rule.min_tokens:
        return False
    if rule.max_tokens and prompt_tokens > rule.max_tokens:
        return False
    if rule.pattern and rule.pattern.lower() not in model_name.lower():
        return False
    if rule.tier and rule.tier != tier:
        return False
    return True


def resolve_route(model_name: str, prompt_tokens: int = 0, tier: str = "") -> Optional[tuple[Provider, str]]:
    """Primer RoutingRule que matchea → (provider destino, model destino).
    None = sin routing (usar provider activo). Una regla con `tier` solo matchea
    cuando el clasificador entregó ese tier."""
    registry = load_registry()
    if not registry.routing_enabled:
        return None
    for rule in registry.routing_rules:
        if not _rule_matches(rule, model_name, prompt_tokens, tier):
            continue
        provider = next((p for p in registry.providers if p.id == rule.provider_id), None)
        if provider:
            return provider, (rule.model or provider.active_model or model_name)
    return None


def _skips_cooling(registry: ProviderRegistry) -> bool:
    return registry.smart.enabled and registry.smart.skip_cooling_providers


def _is_cooling(provider_id: str) -> bool:
    from app.services import health_service
    return not health_service.is_available(f"provider:{provider_id}")


def oai_chat_completions_url(provider: Provider) -> str:
    """URL OpenAI-compatible del provider. Ollama expone chat/completions bajo /v1
    aunque su api_base por defecto no lo lleve."""
    base = provider.api_base.rstrip("/")
    if provider.id == "ollama" and not base.endswith("/v1"):
        base += "/v1"
    return f"{base}/chat/completions"


_TAILSCALE_CGNAT = ipaddress.ip_network("100.64.0.0/10")
_LOCAL_HOSTNAMES = frozenset({"localhost", "host.docker.internal"})
_LOCAL_HOST_SUFFIXES = (".local", ".lan", ".home.arpa")


def _default_port(api_base: str) -> int:
    return 443 if api_base.startswith("https") else 80


def _explicit_port(parts: SplitResult) -> Optional[int]:
    try:
        return parts.port
    except ValueError:
        return None


def _split_base(api_base: str) -> Optional[SplitResult]:
    # Sin "//" urlsplit toma "host:puerto" como esquema y ruta
    try:
        return urlsplit(api_base if "//" in api_base else f"//{api_base}")
    except ValueError:
        return None


def _base_host_port(api_base: str) -> tuple[str, int]:
    parts = _split_base(api_base)
    if parts is None:
        return "", _default_port(api_base)
    return parts.hostname or "", _explicit_port(parts) or _default_port(api_base)


def _is_local_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return ip.is_private or ip.is_loopback or ip.is_link_local or ip in _TAILSCALE_CGNAT


def _is_local_hostname(host: str) -> bool:
    return host in _LOCAL_HOSTNAMES or "." not in host or host.endswith(_LOCAL_HOST_SUFFIXES)


def _is_local_base(api_base: str) -> bool:
    host, _ = _base_host_port(api_base)
    if not host:
        return False
    try:
        return _is_local_ip(ipaddress.ip_address(host))
    except ValueError:
        return _is_local_hostname(host)


async def _is_reachable(api_base: str, timeout: float = 0.4) -> bool:
    host, port = _base_host_port(api_base)
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
        writer.close()
        await writer.wait_closed()
        return True
    except (OSError, asyncio.TimeoutError, ValueError):
        return False


async def pick_provider(model_name: str, prompt_tokens: int = 0) -> tuple[Optional[Provider], Optional[str], bool]:
    """Provider efectivo para un request: routing → failover si el destino local
    no responde. Retorna (provider, model_override, es_el_provider_activo) —
    el flag decide si un provider anthropic puede ir vía litellm (solo el activo:
    litellm corre con SU config)."""
    registry = load_registry()
    route = resolve_route(model_name, prompt_tokens)
    primary = route[0] if route else get_provider(registry.active_provider_id)
    routed_model = route[1] if route else None

    if not registry.fallback_provider_ids or not primary:
        return primary, routed_model, bool(primary and primary.id == registry.active_provider_id)

    candidates: list[Provider] = [primary]
    for pid in registry.fallback_provider_ids:
        if pid != primary.id:
            fallback = next((p for p in registry.providers if p.id == pid), None)
            if fallback:
                candidates.append(fallback)

    skip_cooling = _skips_cooling(registry)
    for candidate in candidates:
        if skip_cooling and _is_cooling(candidate.id):
            log.info("provider_skipped_cooling", provider=candidate.id)
            continue
        # Solo se chequea reachability de bases locales/LAN; las cloud se asumen arriba
        if not _is_local_base(candidate.api_base) or await _is_reachable(candidate.api_base):
            is_active = candidate.id == registry.active_provider_id
            if candidate.id != primary.id:
                log.warning("provider_failover", primary=primary.id, fallback=candidate.id)
                return candidate, None, is_active
            return candidate, routed_model, is_active

    return primary, routed_model, primary.id == registry.active_provider_id


def get_active_provider() -> Optional[Provider]:
    registry = load_registry()
    return get_provider(registry.active_provider_id)


def add_provider(provider: Provider) -> Provider:
    registry = load_registry()
    if any(p.id == provider.id for p in registry.providers):
        raise ValueError(f"Provider '{provider.id}' ya existe")
    registry.providers.append(provider)
    save_registry(registry)
    log.info("provider_added", id=provider.id)
    return provider


def update_provider(provider_id: str, updates: dict) -> Provider:
    with _registry_lock:
        registry = load_registry()
        for i, p in enumerate(registry.providers):
            if p.id == provider_id:
                updated = p.model_copy(update=updates)
                registry.providers[i] = updated
                save_registry(registry)
                log.info("provider_updated", id=provider_id)
                return updated
    raise ValueError(f"Provider '{provider_id}' no encontrado")


def delete_provider(provider_id: str) -> None:
    with _registry_lock:
        registry = load_registry()
        if registry.active_provider_id == provider_id:
            raise ValueError("No se puede eliminar el proveedor activo")
        original = len(registry.providers)
        registry.providers = [p for p in registry.providers if p.id != provider_id]
        if len(registry.providers) == original:
            raise ValueError(f"Provider '{provider_id}' no encontrado")
        save_registry(registry)
        log.info("provider_deleted", id=provider_id)


def generate_litellm_config(provider: Provider) -> Path:
    """Genera config-{id}.yaml para el proveedor dado y lo escribe en disco."""
    model_ref = f"{provider.litellm_prefix}/{provider.active_model}" if provider.active_model else provider.litellm_prefix

    entry_base: dict = {
        "model": model_ref,
        "api_base": provider.api_base,
    }
    if provider.auth_env_var:
        entry_base["api_key"] = f"os.environ/{provider.auth_env_var}"
    elif provider.litellm_prefix == "openai":
        # Servidores OpenAI-compatible locales (LM Studio, Ollama) necesitan
        # algún valor en api_key o litellm lanza AuthenticationError
        entry_base["api_key"] = "lm-studio"
    if provider.extra_headers:
        entry_base["extra_headers"] = provider.extra_headers

    config: dict = {
        "model_list": [
            {
                "model_name": alias,
                "litellm_params": entry_base.copy(),
                **({"model_info": provider.model_info} if provider.model_info else {}),
            }
            for alias in PROXY_ALIASES
        ],
        "litellm_settings": {
            "drop_params": provider.drop_params,
            # Non-Anthropic backends need this so litellm translates /v1/messages → /v1/chat/completions
            "use_chat_completions_url_for_anthropic_messages": provider.litellm_prefix != "anthropic",
        },
        "general_settings": {"master_key": "os.environ/LITELLM_MASTER_KEY"},
    }

    config_path = _config_dir() / f"config-{provider.id}.yaml"
    config_path.write_text(yaml.dump(config, default_flow_style=False, allow_unicode=True), encoding="utf-8")
    log.info("config_generated", provider=provider.id, path=str(config_path))
    return config_path


def detect_active_provider_from_health(health: dict) -> str:
    """Infiere el proveedor activo inspeccionando el api_base del health check."""
    endpoints = health.get("healthy_endpoints", []) + health.get("unhealthy_endpoints", [])
    if not endpoints:
        return load_registry().active_provider_id

    first_base = endpoints[0].get("api_base", "").rstrip("/")
    registry = load_registry()
    for p in registry.providers:
        if p.api_base.rstrip("/") in first_base or first_base in p.api_base.rstrip("/"):
            return p.id

    return registry.active_provider_id


async def switch_to_provider(provider_id: str) -> dict:
    """Genera el config, actualiza el registry PRIMERO, luego reinicia litellm.
    Actualizar el registry antes del restart garantiza consistencia si el proceso
    crashea durante la transición."""
    async with _switch_lock:
        import httpx
        provider = get_provider(provider_id)
        if not provider:
            raise ValueError(f"Provider '{provider_id}' no encontrado")

        config_path = generate_litellm_config(provider)
        log.info("switching_provider", provider=provider_id, config=str(config_path))

        # Guardar registry ANTES de matar litellm
        registry = load_registry()
        previous_provider_id = registry.active_provider_id
        registry.active_provider_id = provider_id
        save_registry(registry)

        try:
            await _kill_litellm()
            _start_litellm(config_path)
        except Exception as e:
            # Si falla el restart, revertir el registry
            log.error("switch_restart_failed", provider=provider_id, error=str(e))
            registry = load_registry()
            registry.active_provider_id = previous_provider_id
            save_registry(registry)
            raise

        # Esperar a que LiteLLM esté listo (máx 15 s)
        proxy_url = get_settings().proxy_url
        ready = False
        async with httpx.AsyncClient() as client:
            for _ in range(30):
                await asyncio.sleep(0.5)
                try:
                    resp = await client.get(
                        f"{proxy_url}/health/readiness",
                        timeout=httpx.Timeout(1.0),
                    )
                    if resp.status_code < 400:
                        ready = True
                        break
                except Exception:
                    pass

        log.info("switch_complete", provider=provider_id, ready=ready)
        return {"switched_to": provider_id, "config": str(config_path), "ready": ready}


async def _kill_litellm() -> None:
    killed = _kill_pid_file_litellm() + _kill_stray_litellm()
    log.info("litellm_kill_done", killed=killed)
    await _wait_litellm_port_released()


def _read_litellm_pid(pid_file: Path) -> int | None:
    try:
        return int(pid_file.read_text().strip())
    except (FileNotFoundError, ValueError):
        return None


def _remove_pid_file(pid_file: Path) -> None:
    try:
        pid_file.unlink(missing_ok=True)
    except OSError as e:
        log.warning("pid_file_remove_failed", error=str(e))


def _kill_pid_file_litellm() -> int:
    pid_file = _pid_file_path()
    pid = _read_litellm_pid(pid_file)
    _remove_pid_file(pid_file)
    if pid is None:
        return 0
    proc = owned_process(pid, _LITELLM_IDENTITY)
    if proc is None:
        log.warning("litellm_stale_pid_file", pid=pid)
        return 0
    if not kill_quietly(proc):
        log.warning("pid_file_kill_failed", pid=pid)
        return 0
    log.info("litellm_killed_by_pid_file", pid=pid)
    return 1


def _kill_stray_litellm() -> int:
    killed = 0
    for proc in find_owned_processes(_LITELLM_IDENTITY):
        if kill_quietly(proc):
            killed += 1
            log.info("litellm_process_killed_by_cmdline", pid=proc.pid)
    return killed


async def _wait_litellm_port_released() -> None:
    for _ in range(30):
        try:
            _, writer = await asyncio.wait_for(
                asyncio.open_connection("127.0.0.1", LITELLM_PORT), timeout=0.3
            )
            writer.close()
            await writer.wait_closed()
            await asyncio.sleep(0.4)
        except (ConnectionRefusedError, OSError, asyncio.TimeoutError):
            return
    log.warning("litellm_port_not_released", port=LITELLM_PORT)


async def refresh_copilot_token() -> dict:
    """Refresca el token de sesión de Copilot llamando a la GitHub Copilot token API."""
    import httpx, os
    settings = get_settings()
    oauth_token = os.environ.get("GITHUB_OAUTH_TOKEN", "") or settings.github_oauth_token
    if not oauth_token:
        raise ValueError("GITHUB_OAUTH_TOKEN no configurado")

    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(
            "https://api.github.com/copilot_internal/v2/token",
            headers={
                "Authorization": f"Bearer {oauth_token}",
                "Editor-Version": "vscode/1.85.0",
                "Editor-Plugin-Version": "copilot-chat/0.22.0",
                "User-Agent": "GithubCopilot/1.138.0",
            }
        )
    resp.raise_for_status()
    data = resp.json()
    new_token = data.get("token", "")
    if not new_token:
        raise ValueError(f"GitHub no devolvió token: {data}")

    import os as _os
    env_path = _config_dir() / ".env"
    lines = [l for l in env_path.read_text(encoding="utf-8").splitlines()
             if not l.startswith("COPILOT_SESSION_TOKEN")]
    lines.append(f"COPILOT_SESSION_TOKEN={new_token}")
    tmp_path = env_path.with_suffix(".env.tmp")
    tmp_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    _os.replace(tmp_path, env_path)

    import os as _os
    _os.environ["COPILOT_SESSION_TOKEN"] = new_token
    from app.core.config import get_settings as _gs
    _gs.cache_clear()

    # Reiniciar litellm para que tome el nuevo token (solo si copilot está activo)
    registry = load_registry()
    if registry.active_provider_id == "copilot":
        provider = get_provider("copilot")
        if provider:
            config_path = generate_litellm_config(provider)
            await _kill_litellm()
            _start_litellm(config_path)
            log.info("litellm_restarted_with_fresh_copilot_token")

    log.info("copilot_token_refreshed", token_length=len(new_token))
    return {"refreshed": True, "token_length": len(new_token)}


def _pid_file_path() -> Path:
    return Path(get_settings().litellm_config_dir) / "litellm.pid"


def _litellm_executable() -> str:
    is_windows = sys.platform == "win32"
    name = "litellm.exe" if is_windows else "litellm"
    bin_dir = Path(sys.executable).parent
    # En un venv python y litellm comparten Scripts/; en la instalación base litellm vive en Scripts/
    sibling = bin_dir / name
    base_scripts = bin_dir / "Scripts" / name
    for candidate in (sibling, base_scripts):
        if candidate.exists():
            return str(candidate)
    fallback = base_scripts if is_windows else sibling
    return shutil.which("litellm") or str(fallback)


def _start_litellm(config_path: Path) -> None:
    import os
    import copy
    import shutil
    settings = get_settings()
    env_path = Path(settings.litellm_config_dir) / ".env"

    # Cargar variables del .env en el entorno del nuevo proceso
    child_env = copy.copy(os.environ)
    child_env["PYTHONIOENCODING"] = "utf-8"
    child_env["PYTHONUTF8"] = "1"
    try:
        for line in env_path.read_text(encoding="utf-8").splitlines():
            if line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            child_env[k.strip()] = v.strip()
    except Exception as e:
        log.warning("env_load_warning", error=str(e))
    # El .env puede no tener aún la clave si get_settings la generó en este mismo proceso
    child_env["LITELLM_MASTER_KEY"] = settings.litellm_master_key

    litellm_exe = _litellm_executable()
    log.info("litellm_executable", path=litellm_exe)

    out_log = Path(settings.litellm_config_dir) / "litellm-out.log"
    err_log = Path(settings.litellm_config_dir) / "litellm-err.log"

    if sys.platform == "win32":
        # PowerShell script — evita UnicodeEncodeError en consolas cp1252
        ps1_file = Path(settings.litellm_config_dir) / "_start_litellm.ps1"
        lines = ["$ErrorActionPreference = 'Stop'"]
        # Pasar todas las variables de credenciales (cualquier *_KEY, *_TOKEN, *_SECRET)
        _CRED_SUFFIXES = ("_API_KEY", "_TOKEN", "_SECRET", "_PASSWORD")
        _ALWAYS_PASS = ("PYTHONIOENCODING", "PYTHONUTF8", "LITELLM_MASTER_KEY")
        for k, v in child_env.items():
            if not is_valid_env_key(k):
                continue
            if k in _ALWAYS_PASS or any(k.endswith(s) for s in _CRED_SUFFIXES):
                escaped = v.replace("'", "''")
                lines.append(f"$env:{k} = '{escaped}'")
        def _ps_escape(s: str) -> str:
            return str(s).replace("'", "''")

        lines += [
            f"$litellmExe = '{_ps_escape(litellm_exe)}'",
            f"$configPath = '{_ps_escape(config_path)}'",
            f"$workDir = '{_ps_escape(settings.litellm_config_dir)}'",
            f"$outLog = '{_ps_escape(out_log)}'",
            f"$errLog = '{_ps_escape(err_log)}'",
            f"$pidFile = '{_ps_escape(str(_pid_file_path()))}'",
            "$proc = Start-Process $litellmExe "
            "-ArgumentList '--config',$configPath,'--port','4001' "
            "-WorkingDirectory $workDir "
            "-RedirectStandardOutput $outLog "
            "-RedirectStandardError $errLog "
            "-WindowStyle Hidden "
            "-PassThru",
            "$proc.Id | Out-File -FilePath $pidFile -Encoding utf8 -NoNewline",
        ]
        ps1_file.write_text("\n".join(lines), encoding="utf-8")
        subprocess.Popen(
            ["powershell.exe", "-ExecutionPolicy", "Bypass", "-NonInteractive", "-File", str(ps1_file)],
            creationflags=subprocess.CREATE_NO_WINDOW,
            stdin=subprocess.DEVNULL,
        )
    else:
        # Linux / macOS: subprocess directo con start_new_session
        with open(out_log, "ab") as fout, open(err_log, "ab") as ferr:
            proc = subprocess.Popen(
                [litellm_exe, "--config", str(config_path), "--port", "4001"],
                env=child_env,
                stdout=fout,
                stderr=ferr,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
        try:
            _pid_file_path().write_text(str(proc.pid), encoding="utf-8")
            log.info("litellm_pid_written", pid=proc.pid)
        except Exception as e:
            log.warning("pid_file_write_failed", error=str(e))

    log.info("litellm_started", config=str(config_path), out_log=str(out_log))
