"""
Modelos de la gestión inteligente: routing por complejidad (tiers, presupuestos)
y agentes CLI delegables. Todo con defaults neutros: un providers.json viejo carga
sin cambios y `smart.enabled=False` reproduce el comportamiento previo.
"""
from typing import Literal, Optional

from pydantic import BaseModel, Field, model_validator

Tier = Literal["trivial", "simple", "standard", "complex"]
TIER_ORDER: tuple[str, ...] = ("trivial", "simple", "standard", "complex")

AgentId = Literal["claude", "codex", "copilot", "antigravity", "ollama", "cursor", "deepseek", "muse", "openrouter", "nvidia", "anthropic", "junie"]
AGENT_IDS: tuple[str, ...] = ("claude", "codex", "copilot", "antigravity", "ollama", "cursor", "deepseek", "muse", "openrouter", "nvidia", "anthropic", "junie")

AGENT_ID_PATTERN = r"^(claude|codex|copilot|antigravity|ollama|cursor|deepseek|muse|openrouter|nvidia|anthropic|junie)(-[a-z0-9]{1,24})?$"

TargetState = Literal["available", "cooling", "exhausted", "unavailable"]
QuotaReset = Literal["none", "5h", "daily", "weekly"]


def tier_index(tier: str) -> int:
    return TIER_ORDER.index(tier) if tier in TIER_ORDER else -1


class RouteTarget(BaseModel):
    provider_id: str
    model: str = ""  # "" = active_model del provider

    @property
    def key(self) -> str:
        return f"provider:{self.provider_id}"


class TierPolicy(BaseModel):
    tier: Tier
    targets: list[RouteTarget] = Field(default_factory=list)  # orden = preferencia


class BudgetWindow(BaseModel):
    target_key: str  # "provider:<id>" | "cli:<id>"
    window: Literal["day", "week", "month"] = "day"
    max_requests: int = 0  # 0 = sin límite
    max_cost_usd: float = 0.0


class SmartRoutingConfig(BaseModel):
    enabled: bool = False
    mode: Literal["shadow", "active"] = "shadow"
    thresholds: dict[str, int] = Field(default_factory=lambda: {"simple": 25, "standard": 50, "complex": 75})
    tiers: list[TierPolicy] = Field(default_factory=list)
    budgets: list[BudgetWindow] = Field(default_factory=list)
    honor_tier_header: bool = True
    sticky_tool_loops: bool = True
    sticky_ttl_seconds: int = 1800
    skip_cooling_providers: bool = True
    respect_capabilities: bool = True
    max_failover_attempts: int = Field(default=4, ge=1, le=10)

    def policy_for(self, tier: str) -> Optional[TierPolicy]:
        return next((p for p in self.tiers if p.tier == tier), None)


class CliAgent(BaseModel):
    id: str = Field(pattern=AGENT_ID_PATTERN)
    adapter: str = ""
    account_dir: str = ""
    account_label: str = ""
    name: str = ""
    enabled: bool = False
    exe_path: str = ""
    default_model: str = ""
    model_by_tier: dict[str, str] = Field(default_factory=dict)
    alt_model_on_quota: str = ""
    supported_tiers: list[str] = Field(default_factory=lambda: ["simple", "standard", "complex"])
    agentic: bool = True
    priority: int = 50
    cost_weight: float = 1.0
    max_concurrency: int = 1
    timeout_s: int = 600
    cooldown_s: int = 900
    quota_reset: QuotaReset = "none"
    max_credits: int = 0
    max_monthly_usd: float = Field(default=0, ge=0)
    workspace_allowlist: list[str] = Field(default_factory=list)
    extra_args: list[str] = Field(default_factory=list)
    skill_locations: list[str] = Field(default_factory=list)
    fallback_models: list[str] = Field(default_factory=list)

    @property
    def key(self) -> str:
        return f"cli:{self.id}"

    @model_validator(mode="after")
    def _fill_adapter(self) -> "CliAgent":
        prefix = self.id.split("-", 1)[0]
        if self.adapter and self.adapter != prefix:
            raise ValueError("adapter debe coincidir con el prefijo del id")
        if not self.adapter and "-" in self.id:
            self.adapter = prefix
        return self

    @property
    def base(self) -> str:
        return self.adapter or self.id.split("-", 1)[0]

    @property
    def is_account(self) -> bool:
        return bool(self.account_dir)

    def model_for(self, tier: str, requested: str = "") -> str:
        return requested or self.model_by_tier.get(tier, "") or self.default_model


class DelegationConfig(BaseModel):
    enabled: bool = False
    workspace_allowlist: list[str] = Field(default_factory=list)
    tier_order: dict[str, list[str]] = Field(default_factory=lambda: {
        "trivial": ["anthropic", "muse", "ollama", "copilot", "cursor", "antigravity", "claude", "openrouter", "nvidia", "junie", "deepseek"],
        "simple": ["anthropic", "muse", "copilot", "cursor", "antigravity", "codex", "claude", "openrouter", "nvidia", "junie", "deepseek"],
        "standard": ["anthropic", "muse", "codex", "claude", "antigravity", "copilot", "cursor", "openrouter", "nvidia", "junie", "deepseek"],
        "complex": ["anthropic", "muse", "codex", "claude", "antigravity", "deepseek"],
    })
    max_parallel_jobs: int = 3
    max_attempts: int = 3
    job_retention: int = 200
    thinkers: list[str] = Field(default_factory=lambda: ["anthropic", "claude", "codex"])
    account_exhausted_pct: int = Field(default=98, ge=50, le=100)
    allow_request_verify: bool = False
    review_default: bool = True
    verify_timeout_s: int = Field(default=600, ge=30, le=3600)
    idle_timeout_s: int = Field(default=600, ge=0, le=3600)
    review_timeout_s: int = Field(default=900, ge=60, le=3600)
    demote_low_acceptance: bool = False
    demote_min_samples: int = Field(default=5, ge=1, le=100)
    demote_below_pct: int = Field(default=40, ge=0, le=100)


DEFAULT_CLI_AGENTS: list[dict] = [
    {
        "id": "anthropic", "name": "Anthropic API (créditos Max)",
        "supported_tiers": ["trivial", "simple", "standard", "complex"],
        "model_by_tier": {"trivial": "claude-haiku-5-5", "simple": "claude-haiku-5-5",
                          "standard": "claude-sonnet-5-5", "complex": "claude-opus-5-5"},
        "default_model": "claude-sonnet-5-5", "priority": 0, "cost_weight": 0.1,
        "agentic": True, "quota_reset": "none", "cooldown_s": 21600,
        "timeout_s": 900, "max_monthly_usd": 200,
    },
    {
        "id": "claude", "name": "Claude Code", "supported_tiers": ["simple", "standard", "complex"],
        "quota_reset": "5h", "cost_weight": 1.0, "priority": 40, "max_concurrency": 2,
        "model_by_tier": {"trivial": "haiku", "simple": "sonnet", "standard": "sonnet", "complex": "opus"},
    },
    {
        "id": "codex", "name": "OpenAI Codex CLI", "supported_tiers": ["simple", "standard", "complex"],
        "quota_reset": "5h", "cost_weight": 1.0, "priority": 30, "timeout_s": 900,
    },
    {
        "id": "copilot", "name": "GitHub Copilot CLI", "supported_tiers": ["trivial", "simple", "standard"],
        "quota_reset": "weekly", "cost_weight": 0.5, "priority": 50, "max_credits": 30,
    },
    {
        "id": "antigravity", "name": "Google Antigravity CLI (agy)",
        "supported_tiers": ["trivial", "simple", "standard", "complex"],
        "default_model": "gemini-4-hydrogen-high",
        "model_by_tier": {"trivial": "gemini-4-hydrogen-low", "simple": "gemini-4-hydrogen-low",
                          "standard": "gemini-4-hydrogen-high", "complex": "gemini-4-hydrogen-high"},
        "quota_reset": "weekly", "cost_weight": 1.0, "priority": 45,
    },
    {
        "id": "ollama", "name": "Ollama (solo texto)", "supported_tiers": ["trivial"],
        "agentic": False, "cost_weight": 0.0, "priority": 10, "timeout_s": 900,
    },
    {
        "id": "cursor", "name": "Cursor Agent CLI", "supported_tiers": ["trivial", "simple", "standard"],
        "default_model": "auto", "quota_reset": "none", "cost_weight": 0.5, "priority": 55, "timeout_s": 600,
    },
    {
        "id": "deepseek", "name": "DeepSeek Harness (dsh)", "supported_tiers": ["trivial", "simple", "standard", "complex"],
        "default_model": "deepseek-flash",
        "model_by_tier": {"standard": "deepseek-v4-pro", "complex": "deepseek-v4-pro"},
        "quota_reset": "none", "cost_weight": 0.3, "priority": 90, "timeout_s": 900,
    },
    {
        "id": "muse", "name": "Muse (Meta)", "supported_tiers": ["trivial", "simple", "standard", "complex"],
        "quota_reset": "none", "cost_weight": 0.4, "priority": 5, "timeout_s": 900,
        "max_concurrency": 3,
    },
    {
        "id": "openrouter", "name": "OpenRouter (modelos :free vía Claude Code)",
        "supported_tiers": ["trivial", "simple", "standard"],
        "default_model": "minimax/minimax-m3.1-flash:free",
        "quota_reset": "daily", "cost_weight": 0.0, "priority": 85, "timeout_s": 900,
        "fallback_models": [
            "nvidia/nemotron-3-ultra-550b-a55b:free",
            "poolside/laguna-s-2.1:free",
            "minimax/minimax-m3.1-flash:free",
        ],
    },
    {
        "id": "nvidia", "name": "NVIDIA NIM (modelos gratis vía Claude Code)",
        "supported_tiers": ["trivial", "simple", "standard"],
        "default_model": "moonshotai/kimi-k3.1-pro",
        "quota_reset": "none", "cost_weight": 0.0, "priority": 84, "timeout_s": 900,
        "cooldown_s": 300, "max_concurrency": 1,
        "fallback_models": [
            "nvidia/nemotron-3-ultra-550b-a55b",
            "minimaxai/minimax-m3.1-flash",
        ],
    },
    {
        "id": "junie", "name": "JetBrains Junie CLI", "supported_tiers": ["trivial", "simple", "standard"],
        "default_model": "junie-lite", "quota_reset": "none", "cost_weight": 0.0, "priority": 80, "timeout_s": 900,
    },
]


def default_tier_table(provider_ids: set[str]) -> list[TierPolicy]:
    """Tabla inicial que solo referencia providers registrados. Local y barato primero,
    frontier al final; el tier complex prefiere frontier."""
    plan = {
        "trivial": ["ollama", "llamacpp", "lmstudio", "copilot"],
        "simple": ["llamacpp", "ollama", "copilot", "nvidia_nim"],
        "standard": ["copilot", "llamacpp", "deepseek", "anthropic"],
        "complex": ["anthropic", "copilot", "llamacpp"],
    }
    return [
        TierPolicy(tier=tier, targets=[RouteTarget(provider_id=p) for p in ids if p in provider_ids])
        for tier, ids in plan.items()
    ]
