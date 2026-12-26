"""Configuration management module

Provides unified configuration loading and management functionality
"""

import os
import re
import shutil
import sys
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import yaml
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, StrictBool, field_validator, model_validator

from .auth import should_attach_auth_header
from .tool_interface import DEFAULT_TOOL_INTERFACE, RETIRED_DIRECT_INTERFACE, ToolInterfaceVersion
from .user_paths import (
    box_agent_home,
    configured_box_agent_home,
    default_memory_dir,
    default_workspace_dir,
    state_path,
)

DEFAULT_API_KEY_PLACEHOLDER = "YOUR_API_KEY_HERE"
DEFAULT_MODEL = "claude-sonnet-4-20250514"
HOSTED_GATEWAY_API_KEY_PLACEHOLDER = "box-agent-auth-json"
XIAOHUANXIONG_MAX_OUTPUT_TOKENS = 80000
USER_CONFIGURED_MAX_OUTPUT_TOKENS = 63999
DEFAULT_CONTEXT_WINDOW = 256_000
CONTEXT_INPUT_SAFETY_RATIO = 0.8
OUTPUT_RESERVE_CAP_TOKENS = 20_000


def derive_context_token_limit(context_window: int, max_output_tokens: int) -> int:
    """Return the safe input budget for one model capability declaration."""

    if context_window <= 0:
        raise ValueError("context_window must be positive")
    if max_output_tokens <= 0:
        raise ValueError("max_output_tokens must be positive")
    reserve = min(max_output_tokens, OUTPUT_RESERVE_CAP_TOKENS)
    if reserve >= context_window:
        raise ValueError("output reserve must be smaller than context_window")
    token_limit = int((context_window - reserve) * CONTEXT_INPUT_SAFETY_RATIO)
    if token_limit <= 0:
        raise ValueError("model capabilities leave no safe input token budget")
    return token_limit


def _is_xiaohuanxiong_api_base(api_base: str) -> bool:
    try:
        hostname = urlparse(api_base).hostname or ""
    except ValueError:
        return False
    hostname = hostname.lower().rstrip(".")
    return hostname == "xiaohuanxiong.com" or hostname.endswith(".xiaohuanxiong.com")


def _default_max_output_tokens_for_api_base(api_base: str) -> int:
    if _is_xiaohuanxiong_api_base(api_base):
        return XIAOHUANXIONG_MAX_OUTPUT_TOKENS
    return USER_CONFIGURED_MAX_OUTPUT_TOKENS


class RetryConfig(BaseModel):
    """Retry configuration"""

    enabled: bool = True
    max_retries: int = 3
    initial_delay: float = 1.0
    max_delay: float = 60.0
    exponential_base: float = 2.0


class LLMConfig(BaseModel):
    """LLM configuration"""

    api_key: str = ""
    api_base: str = "https://api.anthropic.com"
    model: str = DEFAULT_MODEL
    provider: str = "anthropic"  # "anthropic" or "openai"
    # Explicit model capability declaration used by optional image-aware
    # plugins. ``None`` keeps the capability unknown; callers must opt in with
    # ``true`` before images are sent to a model.
    image_input: StrictBool | None = None
    auth_file: str = ""
    context_window: int = DEFAULT_CONTEXT_WINDOW
    max_output_tokens: int = USER_CONFIGURED_MAX_OUTPUT_TOKENS
    # None leaves endpoint-specific request limits to the provider client.
    max_request_body_bytes: int | None = Field(default=None, gt=0, strict=True)
    # Wall-clock cap (seconds) handed to the underlying provider SDK. For
    # streaming calls this bounds the gap between bytes (connect + per-read),
    # not the total generation, so a long answer is fine as long as tokens keep
    # flowing. Product sessions allow up to 20 minutes by default; lower it to
    # fail fast and surface a clean error instead of hanging when a gateway
    # stalls before the first token.
    timeout: float = 1200.0
    retry: RetryConfig = Field(default_factory=RetryConfig)
    # Endpoint-specific fallback when its reasoning dialect normally sends
    # "none". "low" requests reduced reasoning; it does not disable reasoning.
    reasoning_effort_when_disabled: Literal["none", "low"] | None = None

    @property
    def context_token_limit(self) -> int:
        """Token threshold that triggers context summarization.

        Reserve up to 20,000 output tokens, then use 80% of the remaining
        window for input. The remaining headroom absorbs token-estimate drift.
        """
        return derive_context_token_limit(self.context_window, self.max_output_tokens)


class LiteLLMConfig(BaseModel):
    """Lightweight LLM for small tool-free tasks (titles, summaries, rewrites).

    When the ``lite_llm:`` block is absent from ``config.yaml``, ``_present``
    stays ``False`` and the ACP layer aliases the lite client to the main
    LLM. Auth follows the same hosted-gateway rules as the main block:
    empty ``api_key`` against a hosted ``api_base`` falls back to ``auth.json``.

    ``max_output_tokens`` is deliberately distinct from the main model: many
    lightweight endpoints reject values above ~65k. The default of ``63999``
    sits just under the common 65536 ceiling.
    """

    _present: bool = PrivateAttr(default=False)
    api_key: str = ""
    api_base: str = ""
    model: str = ""
    provider: str = "openai"
    auth_file: str = ""
    max_output_tokens: int = 63999
    max_request_body_bytes: int | None = Field(default=None, gt=0, strict=True)
    # Lightweight calls keep the SDK's shorter default rather than inheriting
    # the main model's long-running agent allowance.
    timeout: float = 600.0
    retry: RetryConfig = Field(default_factory=RetryConfig)
    reasoning_effort_when_disabled: Literal["none", "low"] | None = None


def image_generation_enabled() -> bool:
    """Deployment policy shared by native tools, MCP discovery and prompts."""
    return os.environ.get("BOX_AGENT_IMAGE_GENERATION_ENABLED", "1").strip().lower() not in {"0", "false"}


class ImageGenerationConfig(BaseModel):
    """Image generation service configuration."""

    endpoint: str = ""
    api_key: str = ""
    model: str = "gpt-image-1"
    timeout: float = 120.0
    auth_file: str = ""
    # Longest-edge cap (pixels) applied only to generic/custom OpenAI-compatible
    # endpoints, which otherwise forward an explicit ``size`` unchanged and can
    # 504 on oversized requests. OpenAI, Doubao/Seedream, and host-aligned
    # ``/images/gen`` endpoints keep their own size rules. ``0`` disables the
    # clamp; ``BOX_AGENT_IMAGE_MAX_DIM`` overrides this value.
    max_dimension: int = 1024


class ToolLimitsModel(BaseModel):
    """Strict base so misspelled limit keys fail instead of silently defaulting."""

    model_config = ConfigDict(extra="forbid")


class GeneralToolLimitsConfig(ToolLimitsModel):
    """Limits shared by ordinary top-level agent turns."""

    # Only explicitly bounded SDK runs supply a direct tool budget.
    max_tool_calls: int | None = Field(default=None, ge=1, le=512)
    max_delegated_tool_calls: int = Field(default=512, ge=1, le=4096)
    wrapup_remaining_steps: int = Field(default=10, ge=0, le=50)


class WebSearchLimitsConfig(ToolLimitsModel):
    """Concurrent search capacity and per-turn search budgets."""

    concurrency: int = Field(default=5, ge=1, le=32)
    total_calls: int = Field(default=80, ge=0, le=512)
    deep_research_total_calls: int = Field(default=150, ge=0, le=512)

    @model_validator(mode="before")
    @classmethod
    def ignore_legacy_batch_size(cls, data: Any) -> Any:
        if isinstance(data, dict) and "batch_size" in data:
            return {key: value for key, value in data.items() if key != "batch_size"}
        return data


class MediaReadLimitsConfig(ToolLimitsModel):
    """Independent capacity for one media-reading tool."""

    concurrency: int = Field(default=5, ge=1, le=32)


class SearchFilesLimitsConfig(ToolLimitsModel):
    """Circuit-breaker limits for repeated local file searches."""

    consecutive_empty_limit: int = Field(default=8, ge=1, le=50)


class ToolLimitsConfig(ToolLimitsModel):
    """Single typed source for user-tunable tool execution limits."""

    general: GeneralToolLimitsConfig = Field(default_factory=GeneralToolLimitsConfig)
    web_search: WebSearchLimitsConfig = Field(default_factory=WebSearchLimitsConfig)
    inspect_images: MediaReadLimitsConfig = Field(default_factory=MediaReadLimitsConfig)
    read_video: MediaReadLimitsConfig = Field(default_factory=MediaReadLimitsConfig)
    search_files: SearchFilesLimitsConfig = Field(default_factory=SearchFilesLimitsConfig)

    def concurrency_limits(self) -> dict[str, int]:
        """Per-tool capacities within a single parallel group."""
        return {
            "web_search": self.web_search.concurrency,
            "inspect_images": self.inspect_images.concurrency,
            "read_video": self.read_video.concurrency,
        }


class MemoryHttpOperation(BaseModel):
    """通用记忆后端的单项协议映射；请求只发送模板明确声明的字段。"""

    path: str
    method: Literal["GET", "POST"] = "POST"
    request: dict[str, Any] = Field(default_factory=dict)
    response_path: str = ""
    success_path: str | None = None
    success_value: Any = True

    @field_validator("path")
    @classmethod
    def validate_path(cls, value: str) -> str:
        """操作路径始终相对于显式配置的服务地址。"""
        if not value.startswith("/") or value.startswith("//"):
            raise ValueError("memory operation path must start with a single /")
        return value


class ExternalMemoryConfig(BaseModel):
    """外部记忆连接及能力配置，具体协议由 memory 插件解释。"""

    base_url: str = ""
    headers: dict[str, str] = Field(default_factory=dict, repr=False)
    timeout_seconds: float = Field(default=5, gt=0, le=60)
    max_retries: int = Field(default=1, ge=0, le=3)
    context_max_chars: int = Field(default=16000, ge=1)
    # 仅 MemSense 使用，按服务端 UTC 日期读取近期摘要；0 表示关闭日期预载。
    date_memory_load_days: int = Field(default=0, ge=0, le=31)
    save_queue_limit: int = Field(default=128, ge=1)
    shutdown_timeout_seconds: float = Field(default=20, gt=0, le=60)
    # 以下操作均可省略；mem0/memu 占位类型使用相同映射。
    recall: MemoryHttpOperation | None = None
    read: MemoryHttpOperation | None = None
    search: MemoryHttpOperation | None = None
    save: MemoryHttpOperation | None = None


class ImageContextConfig(BaseModel):
    """Optional explicit retention limits, in addition to the full request size."""

    keep_rounds: int | None = Field(default=None, gt=0, strict=True)
    max_encoded_bytes: int | None = Field(default=None, gt=0, strict=True)


class DesktopMemoryConfig(BaseModel):
    """Private host bootstrap location; credentials never enter public metadata."""

    bootstrap_file: str = Field(default="", repr=False, max_length=4096)
    identity_epoch: str = Field(default="", repr=False, max_length=64)
    preload_verify_key: str = Field(default="", repr=False, exclude=True, max_length=64)


class AgentConfig(BaseModel):
    """Agent configuration"""

    max_steps: int | None = None
    # New host sessions pin this protocol in Session Log. Existing sessions
    # retain their recorded version; unmarked historical logs use v1.
    tool_interface_version: ToolInterfaceVersion = DEFAULT_TOOL_INTERFACE
    workspace_dir: str = Field(default_factory=default_workspace_dir)
    # Hard ceiling on how many parallel_safe tool calls (sub_agent,
    # generate_image) run concurrently within a single step, regardless of how
    # many the model emits. Excess calls queue and run as slots free up. Guards
    # against a prompt like "spawn as many sub-agents as possible" exhausting
    # LLM rate limits / processes / memory.
    max_parallel_tools: int = 8
    # Wall-clock cap for one batch of parallel_safe tool calls. Completed
    # sibling results are kept; unfinished siblings get synthetic timeout
    # failures so the parent can continue instead of waiting forever.
    parallel_tool_timeout_seconds: float = 1800.0
    # Seconds a streaming response may go without a new provider chunk before
    # the loop treats it as stale and triggers bounded recovery. The default
    # matches the shared runtime fallback; raise it for slow/deep-thinking
    # models whose single step can legitimately exceed it, or lower it to fail
    # faster. Also bounds the non-streaming completion judge's total wait;
    # expiry reports an incomplete task, not a successful completion verdict.
    # The ``BOX_AGENT_PROVIDER_STALE_SECONDS`` env var overrides this.
    provider_stale_seconds: float = 300.0
    # None derives each child's safe input budget from its actual routed model,
    # using the same formula as the main agent. A positive legacy override is
    # an optional cap, never permission to exceed the selected model's capacity.
    sub_agent_token_limit: int | None = Field(default=None, gt=0)
    # Continue an active durable goal after a natural end_turn, bounded so a
    # third-party outage or bad plan cannot loop forever.
    goal_autopilot_enabled: bool = True
    goal_autopilot_max_turns: int = 3
    goal_autopilot_no_progress_turns: int = 2
    # Suspected-truncation continuation: some upstream models / relay gateways
    # stop a streamed text turn mid-sentence yet report a normal finish_reason
    # ("stop"/"end_turn") or omit it. When enabled, the loop detects this
    # conservatively (loop_guards.looks_like_truncated_output) and injects a
    # one-shot continuation so the reply finishes within the same message.
    retry_on_suspected_truncation: bool = False
    max_truncation_continuations: int = 3
    # Truncated tool-call retry: a broken tool_call JSON stream can be
    # recovered by retrying the same turn (with the SAME messages) and
    # boosting the per-request max_tokens on genuine output-cap truncations.
    # ``max_truncated_tool_call_retries`` caps the attempts; the boosted
    # per-request cap never exceeds ``truncated_tool_call_boost_cap``.
    max_truncated_tool_call_retries: int = 3
    truncated_tool_call_boost_cap: int = 32768
    # Keep repeated read_file output compact only while an exact source remains
    # in the live model context. Disable for immediate rollback.
    context_resource_dedup_enabled: bool = True
    image_context: ImageContextConfig = Field(default_factory=ImageContextConfig)
    system_prompt_path: str = "system_prompt.md"
    analysis_prompt_path: str = "analysis_prompt.md"
    # Deprecated and ignored: code_agent shares system_prompt.md and loads the
    # bundled ``code-engineering`` Skill on demand. Kept so old configs still load.
    code_prompt_path: str = "code_prompt.md"
    # Memory
    enable_memory: bool = True
    memory_dir: str = Field(default_factory=default_memory_dir)
    # 后端选择和内部身份；是否向远端发送身份由具体协议决定。
    memory_backend_type: Literal["local", "memsense", "generic", "mem0", "memu", "desktop"] = "local"
    memory_tenant_id: str = "default"
    memory_user_id: str = "default"
    memory_external: ExternalMemoryConfig = Field(default_factory=ExternalMemoryConfig)
    memory_desktop: DesktopMemoryConfig = Field(default_factory=DesktopMemoryConfig, repr=False)

    # Memory auto-extraction
    enable_memory_extraction: bool = True
    memory_extraction_cooldown: int = 300  # seconds between extractions
    memory_extraction_step_interval: int = 10  # extract every N agent steps
    # Memory maintenance (decay + dedup)
    memory_maintainer_enabled: bool = True
    memory_maintainer_interval_hours: int = 24  # min hours between maintenance runs
    memory_decay_days: int = 30  # active → archive after this many days without hits
    memory_archive_days: int = 90  # archive → trash after this many more days
    memory_dedup_jaccard: float = 0.85  # token-overlap threshold for entry merging
    memory_compaction_enabled: bool = True  # LLM topic-cluster compaction in maintainer
    memory_context_max_entries: int = 50  # compaction triggers above this
    memory_context_max_tokens: int = 8000  # compaction triggers above this (estimated)
    memory_conflict_resolution_enabled: bool = True  # LLM-arbitrated semantic conflict pass
    memory_conflict_cluster_threshold: float = 0.3  # Jaccard for clustering conflict candidates
    memory_conflict_max_clusters_per_run: int = 5  # cap LLM calls per maintainer run
    memory_promotion_proposal_enabled: bool = True  # suggest v2 experience → core
    memory_promotion_hit_threshold: int = 5  # min explicit-search hits before suggesting promotion
    memory_promotion_cooldown_days: int = 14  # skip re-proposing for this long

    @field_validator("tool_interface_version", mode="before")
    @classmethod
    def _upgrade_retired_protocol(cls, value):
        return DEFAULT_TOOL_INTERFACE if value == RETIRED_DIRECT_INTERFACE else value

    @field_validator("memory_tenant_id", "memory_user_id", mode="before")
    @classmethod
    def normalize_memory_identity(cls, value: Any) -> str:
        """未填写的租户和用户分别使用 default。"""
        return str(value or "").strip() or "default"


class MCPConfig(BaseModel):
    """MCP (Model Context Protocol) timeout configuration"""

    deferred_loading_enabled: bool = True
    connect_timeout: float = 60.0  # Connection timeout (seconds)
    execute_timeout: float = 300.0  # Tool execution timeout (seconds)
    sse_read_timeout: float = 180.0  # SSE read timeout (seconds)

    # Managed browser (Playwright MCP) isolation. When enabled and the
    # ``playwright`` entry in mcp.json is a stdio command with ``--isolated``,
    # box-agent spawns the server in HTTP mode and opens one MCP client per
    # agent session (and per sub_agent run), so each gets its own BrowserContext.
    playwright_per_session_context: bool = True
    playwright_max_session_clients: int = Field(default=8, ge=1, le=64)
    playwright_session_idle_timeout: float = Field(default=1800.0, ge=0.0)


class ToolsConfig(BaseModel):
    """Tools configuration"""

    # Basic tools (file operations, bash)
    enable_file_tools: bool = True
    enable_bash: bool = True
    enable_todo: bool = True  # Task tracking for multi-step workflows
    enable_sub_agent: bool = True  # Sub-agent for isolated context execution
    codex_acp_path: str | None = None  # Explicit opt-in to a trusted local adapter

    # Offer MCP App follow-ups on trigger, device operations beyond
    # device_list on search, and image generation and delegation on demand in v2.
    # False always offers these tools.
    on_demand_tool_exposure: bool = True
    bash_default_timeout_seconds: int = Field(default=300, ge=1, le=3600)

    # Safety
    allow_full_access: bool = False  # When False, tools are restricted to workspace

    # Skills
    enable_skills: bool = True
    skills_dir: str = "./skills"

    # MCP tools
    enable_mcp: bool = True
    mcp_config_path: str = "mcp.json"
    mcp: MCPConfig = Field(default_factory=MCPConfig)

    @field_validator("codex_acp_path", mode="before")
    @classmethod
    def _absolute_codex_adapter(cls, value: Any) -> str | None:
        # An invalid optional adapter must not prevent ordinary sessions from starting.
        if isinstance(value, str) and "\0" not in value and Path(value).is_absolute():
            return value
        return None


class FilesystemPermissions(BaseModel):
    """Filesystem capability permissions.

    Canonical field is ``scope`` (maps to officev3 ``fileAccessScope``).
    Read and write share the same scope — no protocol-level read/write split.

    ``allowed_directories`` extends the selected base scope with a whitelist
    of additional directories (paths may contain ``~`` or
    ``$HOME`` — expansion happens at engine construction time).
    """

    scope: str = "session_workspace"
    allowed_directories: list[str] = Field(default_factory=list)


class MemoryPermissions(BaseModel):
    """Memory capability permissions."""

    openclaw_import: bool = True


class Officev3Permissions(BaseModel):
    """Officev3 permission settings."""

    filesystem: FilesystemPermissions = Field(default_factory=FilesystemPermissions)
    memory: MemoryPermissions = Field(default_factory=MemoryPermissions)


class Officev3Paths(BaseModel):
    """Officev3 path settings."""

    session_workspace_root: str = ""


class Officev3Config(BaseModel):
    """Officev3 configuration block."""

    _present: bool = PrivateAttr(default=False)  # True if officev3 block exists in config.yaml
    use_default_image_generation_preset: bool = False
    permissions: Officev3Permissions = Field(default_factory=Officev3Permissions)
    paths: Officev3Paths = Field(default_factory=Officev3Paths)


class HooksConfig(BaseModel):
    """Lifecycle hooks configuration.

    Each entry is a fully-qualified Python class path that will be
    imported and instantiated at startup.  The same list is loaded
    by both CLI and ACP for consistent behaviour.
    """

    hooks: list[str] = Field(default_factory=list)


class Config(BaseModel):
    """Main configuration class"""

    model_config = ConfigDict(hide_input_in_errors=True)

    llm: LLMConfig
    lite_llm: LiteLLMConfig = Field(default_factory=LiteLLMConfig)
    image_generation: ImageGenerationConfig = Field(default_factory=ImageGenerationConfig)
    tool_limits: ToolLimitsConfig = Field(default_factory=ToolLimitsConfig)
    agent: AgentConfig
    tools: ToolsConfig
    officev3: Officev3Config = Field(default_factory=Officev3Config)
    hooks: HooksConfig = Field(default_factory=HooksConfig)
    # Plugin-owned configuration is kept opaque to the core model. Each
    # plugin validates its own namespace after activation.
    plugins: dict[str, dict[str, Any]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _resolve_profile_paths(self) -> "Config":
        if configured_box_agent_home() is None:
            return self
        self.llm.auth_file = str(state_path("config/auth.json", self.llm.auth_file or None))
        if self.lite_llm.auth_file:
            self.lite_llm.auth_file = str(
                state_path("config/auth.json", self.lite_llm.auth_file)
            )
        self.image_generation.auth_file = str(
            state_path("config/auth.json", self.image_generation.auth_file or self.llm.auth_file)
        )
        self.agent.memory_dir = str(state_path("memory", self.agent.memory_dir))
        self.agent.workspace_dir = str(state_path("workspace", self.agent.workspace_dir))
        mcp_path = state_path("config") / self.tools.mcp_config_path
        self.tools.mcp_config_path = str(state_path("config/mcp.json", mcp_path))
        return self

    @classmethod
    def load(cls) -> "Config":
        """Load configuration from the default search path."""
        config_path = cls.get_default_config_path()
        if not config_path.exists():
            raise FileNotFoundError("Configuration file not found. Run scripts/setup-config.sh or place config.yaml in box_agent/config/.")
        return cls.from_yaml(config_path)

    @staticmethod
    def is_profile_config(path: Path) -> bool:
        """Only the active user's profile may select an executable via YAML."""
        return path.absolute() == state_path("config/config.yaml")

    @classmethod
    def from_yaml(cls, config_path: str | Path) -> "Config":
        """Load configuration from YAML file

        Args:
            config_path: Configuration file path

        Returns:
            Config instance

        Raises:
            FileNotFoundError: Configuration file does not exist
            ValueError: Invalid configuration format or missing required fields
        """
        config_path = Path(config_path)
        if configured_box_agent_home() is not None:
            config_path = state_path("config/config.yaml", config_path)

        if not config_path.exists():
            raise FileNotFoundError(f"Configuration file does not exist: {config_path}")

        with open(config_path, encoding="utf-8") as f:
            data = yaml.safe_load(f)

        if not data:
            raise ValueError("Configuration file is empty")

        api_base = data.get("api_base", "https://api.anthropic.com")
        uses_hosted_gateway = should_attach_auth_header(api_base)

        # Parse LLM configuration. Hosted officev3 gateways authenticate with
        # auth.json, so api_key/model may be intentionally omitted.
        raw_api_key = str(data.get("api_key", "")).strip()
        if not uses_hosted_gateway:
            if "api_key" not in data:
                raise ValueError("Configuration file missing required field: api_key")
            if not raw_api_key or raw_api_key == DEFAULT_API_KEY_PLACEHOLDER:
                raise ValueError("Please configure a valid API Key")
        if uses_hosted_gateway and raw_api_key == DEFAULT_API_KEY_PLACEHOLDER:
            api_key = HOSTED_GATEWAY_API_KEY_PLACEHOLDER
        else:
            api_key = raw_api_key or HOSTED_GATEWAY_API_KEY_PLACEHOLDER

        raw_model = data.get("model")
        if uses_hosted_gateway and (raw_model is None or str(raw_model).strip() == DEFAULT_MODEL):
            model = ""
        else:
            model = str(raw_model).strip() if raw_model is not None else DEFAULT_MODEL

        # Parse retry configuration
        retry_data = data.get("retry", {})
        retry_config = RetryConfig(
            enabled=retry_data.get("enabled", True),
            max_retries=retry_data.get("max_retries", 3),
            initial_delay=retry_data.get("initial_delay", 1.0),
            max_delay=retry_data.get("max_delay", 60.0),
            exponential_base=retry_data.get("exponential_base", 2.0),
        )

        default_max_output_tokens = _default_max_output_tokens_for_api_base(api_base)
        llm_config = LLMConfig(
            api_key=api_key,
            api_base=api_base,
            model=model,
            provider=data.get("provider", "anthropic"),
            image_input=data.get("image_input"),
            auth_file=data.get("auth_file") or str(config_path.parent / "auth.json"),
            # Preserve whether a window was declared. The fallback is for budgeting only.
            **({"context_window": data["context_window"]} if "context_window" in data else {}),
            max_output_tokens=data.get("max_output_tokens", default_max_output_tokens),
            max_request_body_bytes=data.get("max_request_body_bytes"),
            timeout=float(data.get("timeout", 1200.0) or 1200.0),
            retry=retry_config,
            reasoning_effort_when_disabled=data.get("reasoning_effort_when_disabled"),
        )

        # Parse optional lite_llm block. Mirrors the main LLM auth rules:
        # hosted gateways (matched by api_base) accept an empty api_key and
        # fall through to auth.json. When the block is absent, _present stays
        # False and the ACP layer aliases the lite client to the main LLM.
        lite_llm_data = data.get("lite_llm")
        lite_llm_config = LiteLLMConfig()
        if isinstance(lite_llm_data, dict) and lite_llm_data:
            lite_api_base = str(lite_llm_data.get("api_base", "")).strip()
            if not lite_api_base:
                raise ValueError("lite_llm.api_base is required when the lite_llm block is present")
            lite_uses_hosted = should_attach_auth_header(lite_api_base)
            lite_raw_key = str(lite_llm_data.get("api_key", "")).strip()
            if not lite_uses_hosted and (not lite_raw_key or lite_raw_key == DEFAULT_API_KEY_PLACEHOLDER):
                raise ValueError("lite_llm.api_key is required for non-hosted endpoints")
            if lite_uses_hosted and (not lite_raw_key or lite_raw_key == DEFAULT_API_KEY_PLACEHOLDER):
                lite_api_key = HOSTED_GATEWAY_API_KEY_PLACEHOLDER
            else:
                lite_api_key = lite_raw_key
            lite_model_raw = lite_llm_data.get("model")
            lite_model = str(lite_model_raw).strip() if lite_model_raw is not None else ""
            if not lite_uses_hosted and not lite_model:
                raise ValueError("lite_llm.model is required for non-hosted endpoints")
            lite_retry_data = lite_llm_data.get("retry")
            if isinstance(lite_retry_data, dict):
                lite_retry = RetryConfig(
                    enabled=lite_retry_data.get("enabled", True),
                    max_retries=lite_retry_data.get("max_retries", 3),
                    initial_delay=lite_retry_data.get("initial_delay", 1.0),
                    max_delay=lite_retry_data.get("max_delay", 60.0),
                    exponential_base=lite_retry_data.get("exponential_base", 2.0),
                )
            else:
                lite_retry = retry_config
            lite_max_output_tokens = int(lite_llm_data.get("max_output_tokens", 63999) or 63999)
            if lite_max_output_tokens <= 0:
                raise ValueError("lite_llm.max_output_tokens must be positive")
            if lite_max_output_tokens > 65536:
                raise ValueError(
                    f"lite_llm.max_output_tokens={lite_max_output_tokens} exceeds the 65536 ceiling; common lite endpoints reject larger values"
                )
            lite_llm_config = LiteLLMConfig(
                api_key=lite_api_key,
                api_base=lite_api_base,
                model=lite_model,
                provider=str(lite_llm_data.get("provider", "openai")).strip() or "openai",
                auth_file=lite_llm_data.get("auth_file") or str(config_path.parent / "auth.json"),
                max_output_tokens=lite_max_output_tokens,
                max_request_body_bytes=lite_llm_data.get("max_request_body_bytes"),
                timeout=float(lite_llm_data.get("timeout", 600.0) or 600.0),
                retry=lite_retry,
                reasoning_effort_when_disabled=lite_llm_data.get("reasoning_effort_when_disabled"),
            )
            lite_llm_config._present = True

        # Parse image generation configuration. This mirrors LLM auth behavior:
        # by default it reads auth.json next to config.yaml before each hosted
        # request, while still allowing a dedicated service token when needed.
        image_generation_data = data.get("image_generation", {})
        if not isinstance(image_generation_data, dict):
            image_generation_data = {}
        raw_max_dimension = image_generation_data.get("max_dimension", 1024)
        max_dimension = int(raw_max_dimension) if raw_max_dimension is not None else 1024
        image_generation_config = ImageGenerationConfig(
            endpoint=str(image_generation_data.get("endpoint", "") or "").strip(),
            api_key=str(image_generation_data.get("api_key", "") or "").strip(),
            model=str(image_generation_data.get("model", "gpt-image-1") or "").strip(),
            timeout=float(image_generation_data.get("timeout", 120.0) or 120.0),
            auth_file=image_generation_data.get("auth_file") or llm_config.auth_file,
            max_dimension=max_dimension,
        )

        tool_limits_data = data.get("tool_limits", {})
        if not isinstance(tool_limits_data, dict):
            raise ValueError("tool_limits must be a mapping")
        # Old installations can still pin main-turn limits in YAML. Keep
        # explicit SDK budgets separate from the unbounded CLI/desktop policy.
        # Legacy child loop caps are superseded by the parent run policy.
        tool_limits_data.pop("sub_agent", None)
        general = tool_limits_data.get("general")
        if isinstance(general, dict):
            general.pop("max_tool_calls", None)
            general.pop("final_summary_after_calls", None)
        tool_limits_config = ToolLimitsConfig(**tool_limits_data)

        # Parse top-level AgentConfig keys without duplicating their defaults.
        # A runtime upgrade can therefore change one default in AgentConfig and
        # users who did not explicitly override that key inherit it immediately.
        agent_data = {
            field_name: data[field_name]
            for field_name in AgentConfig.model_fields
            if field_name in data
        }
        nested_agent = data.get("agent", {})
        if not isinstance(nested_agent, dict):
            raise ValueError("agent must be a mapping")
        agent_data.update({key: value for key, value in nested_agent.items()
                           if key in AgentConfig.model_fields})
        agent_data.pop("max_steps", None)
        # Preserve the historical behavior where an explicit YAML null for the
        # parallel timeout means "use the runtime default".
        if agent_data.get("parallel_tool_timeout_seconds") is None:
            agent_data.pop("parallel_tool_timeout_seconds", None)
        agent_config = AgentConfig(**agent_data)
        from .desktop_memory.launch import desktop_launch_agent

        agent_config = desktop_launch_agent(agent_config)

        # Parse tools configuration
        tools_data = data.get("tools", {})
        # Development YAML is discovered relative to the launch directory.
        # It must not opt into delegation or replace the host's adapter.
        if "codex_acp_path" in tools_data and not cls.is_profile_config(config_path):
            tools_data = tools_data.copy()
            del tools_data["codex_acp_path"]

        # Parse MCP configuration
        mcp_data = tools_data.get("mcp", {})
        mcp_config = MCPConfig(
            **{
                field_name: mcp_data[field_name]
                for field_name in MCPConfig.model_fields
                if field_name in mcp_data
            }
        )

        tools_config = ToolsConfig(
            **{
                field_name: tools_data[field_name]
                for field_name in ToolsConfig.model_fields
                if field_name != "mcp" and field_name in tools_data
            },
            mcp=mcp_config,
        )

        # Parse officev3 configuration
        officev3_data = data.get("officev3")
        officev3_config = Officev3Config()
        if officev3_data is not None and isinstance(officev3_data, dict):
            officev3_config._present = True
            llm_data = officev3_data.get("llm", {})
            perms_data = officev3_data.get("permissions", {})
            paths_data = officev3_data.get("paths", {})

            fs_data = perms_data.get("filesystem", {}) if isinstance(perms_data, dict) else {}
            mem_data = perms_data.get("memory", {}) if isinstance(perms_data, dict) else {}

            if isinstance(fs_data, dict):
                allowed_dirs_raw = fs_data.get("allowed_directories", [])
                allowed_dirs = (
                    [str(d) for d in allowed_dirs_raw if isinstance(d, str)]
                    if isinstance(allowed_dirs_raw, list)
                    else []
                )
                fs_perms = FilesystemPermissions(
                    scope=fs_data.get("scope", "session_workspace"),
                    allowed_directories=allowed_dirs,
                )
            else:
                fs_perms = FilesystemPermissions()

            mem_perms = MemoryPermissions(
                openclaw_import=mem_data.get("openclaw_import", True),
            ) if isinstance(mem_data, dict) else MemoryPermissions()

            officev3_config = Officev3Config(
                use_default_image_generation_preset=(
                    llm_data.get("use_default_image_generation_preset") is True
                    if isinstance(llm_data, dict) else False
                ),
                permissions=Officev3Permissions(filesystem=fs_perms, memory=mem_perms),
                paths=Officev3Paths(
                    session_workspace_root=paths_data.get("session_workspace_root", "") if isinstance(paths_data, dict) else "",
                ),
            )
            officev3_config._present = True

        # Parse plugin-owned configuration without importing plugin packages.
        plugins_data = data.get("plugins", {})
        if plugins_data is None:
            plugins_data = {}
        if not isinstance(plugins_data, dict):
            raise ValueError("plugins must be a mapping")
        plugin_configs: dict[str, dict[str, Any]] = {}
        for plugin_name, plugin_data in plugins_data.items():
            if not isinstance(plugin_name, str) or not plugin_name:
                raise ValueError("plugin names must be non-empty strings")
            if not isinstance(plugin_data, dict):
                raise ValueError(f"plugins.{plugin_name} must be a mapping")
            plugin_configs[plugin_name] = dict(plugin_data)

        # Parse hooks configuration
        hooks_data = data.get("hooks", [])
        if not isinstance(hooks_data, list):
            hooks_data = []
        hooks_config = HooksConfig(hooks=hooks_data)

        return cls(
            llm=llm_config,
            lite_llm=lite_llm_config,
            image_generation=image_generation_config,
            tool_limits=tool_limits_config,
            agent=agent_config,
            tools=tools_config,
            officev3=officev3_config,
            hooks=hooks_config,
            plugins=plugin_configs,
        )

    @staticmethod
    def get_package_dir() -> Path:
        """Get the package installation directory

        Returns:
            Path to the box_agent package directory
        """
        # Get the directory where this config.py file is located
        return Path(__file__).parent

    @classmethod
    def get_bundled_config_dir(cls) -> Path:
        """Return immutable prompt/template resources for this installation."""
        from .resource_paths import bundled_resource_dir

        return bundled_resource_dir("config", package_dir=cls.get_package_dir())

    @classmethod
    def find_config_file(cls, filename: str) -> Path | None:
        path = cls._find_config_file(filename)
        if path is not None and filename in PROMPT_TEMPLATE_FILES:
            _warn_prompt_override_drift(path, filename)
        return path

    @classmethod
    def find_prompt_file(cls, filename: str, template: str) -> Path | None:
        """Resolve configured prompt paths while preserving the generic lookup API."""
        path = cls.find_config_file(filename)
        if path is not None and filename != template:
            _warn_prompt_override_drift(path, template)
        return path

    @classmethod
    def _find_config_file(cls, filename: str) -> Path | None:
        """Find configuration file with priority order

        Search for config file in the following order of priority:
        1) box_agent/config/{filename} in current directory (development mode)
        2) ~/.box-agent/config/{filename} in user home directory
        3) bundled config resources (runtime/config in a standalone runtime)

        Args:
            filename: Configuration file name (e.g., "config.yaml", "mcp.json", "system_prompt.md")

        Returns:
            Path to found config file, or None if not found
        """
        if configured_box_agent_home() is not None:
            configured = state_path("config", box_agent_home() / "config" / filename)
            if configured.is_file():
                return configured
            # Only immutable packaged prompt resources may fall back, never credentials/config/MCP.
            if filename in {"system_prompt.md", "analysis_prompt.md"}:
                bundled = cls.get_bundled_config_dir() / filename
                if bundled.is_file():
                    return bundled
            return None

        # Priority 1: Development mode - current directory's config/ subdirectory
        dev_config = Path.cwd() / "box_agent" / "config" / filename
        if dev_config.exists():
            return dev_config

        # Priority 2: User config directory
        user_config = box_agent_home() / "config" / filename
        if user_config.exists():
            return user_config

        # Priority 3: Package installation directory's config/ subdirectory
        package_config = cls.get_bundled_config_dir() / filename
        if package_config.exists():
            return package_config

        return None

    @classmethod
    def get_default_config_path(cls) -> Path:
        """Get the default config file path with priority search.

        If no config.yaml exists anywhere, auto-initializes one from the
        bundled example so that first-run users get a working file.

        Returns:
            Path to config.yaml (prioritizes: dev config/ > user config/ > package config/)
        """
        config_path = cls.find_config_file("config.yaml")
        if config_path:
            return config_path

        if configured_box_agent_home() is not None:
            raise FileNotFoundError(f"Explicit profile config.yaml is missing: {state_path('config/config.yaml')}")

        # No config.yaml found anywhere — bootstrap from example
        return cls._ensure_user_config()

    @classmethod
    def _ensure_user_config(cls) -> Path:
        """Copy config-example.yaml to ~/.box-agent/config/config.yaml.

        Returns:
            Path to the newly created config.yaml
        """
        user_config_dir = state_path("config")
        user_config_dir.mkdir(parents=True, exist_ok=True)
        target = user_config_dir / "config.yaml"

        # Don't overwrite existing config
        if target.exists():
            return target

        example = cls.get_bundled_config_dir() / "config-example.yaml"
        if example.exists():
            shutil.copy2(example, target)
        else:
            # Fallback: write a minimal config
            target.write_text(
                '# Box Agent Configuration\n'
                '# Edit this file to add your API key and base URL\n'
                'api_key: "YOUR_API_KEY_HERE"\n'
                'api_base: "https://api.anthropic.com"\n'
                'model: "claude-sonnet-4-20250514"\n'
                'provider: "anthropic"\n',
                encoding="utf-8",
            )

        return target


# Prompt templates a user may override in ~/.box-agent/config (or BOX_AGENT_HOME).
PROMPT_TEMPLATE_FILES = ("system_prompt.md", "analysis_prompt.md")
_PROMPT_PLACEHOLDER = re.compile(r"\{[A-Z][A-Z_]{2,}\}|\{\{\.[A-Za-z]+\}\}")
_warned_prompt_overrides: set[tuple[str, int, str]] = set()


def prompt_override_drift(path: Path, filename: str) -> dict[str, Any] | None:
    """Compare a prompt template override with the packaged one.

    Placeholders are how the session builder injects version-specific,
    capability-gated sections. An override copied from an older release lacks
    new placeholders (those sections silently stay stale) or carries ones this
    version no longer fills (they would leak verbatim into the prompt).
    Returns ``None`` when ``path`` is the packaged file or matches it.
    """
    bundled = Config.get_bundled_config_dir() / filename
    try:
        if not bundled.is_file() or path.resolve() == bundled.resolve():
            return None
        expected = set(_PROMPT_PLACEHOLDER.findall(bundled.read_text(encoding="utf-8")))
        actual = set(_PROMPT_PLACEHOLDER.findall(path.read_text(encoding="utf-8")))
    except (OSError, UnicodeDecodeError) as error:
        return {"path": str(path), "bundled": str(bundled), "missing": [], "unknown": [],
                "error": type(error).__name__}
    missing, unknown = sorted(expected - actual), sorted(actual - expected)
    if not missing and not unknown:
        return None
    return {"path": str(path), "bundled": str(bundled), "missing": missing, "unknown": unknown}


def _warn_prompt_override_drift(path: Path, filename: str) -> None:
    """Warn once per file version and template role; never change the file used."""
    try:
        key = (str(path.resolve()), path.stat().st_mtime_ns, filename)
    except OSError:
        return
    if key in _warned_prompt_overrides:
        return
    _warned_prompt_overrides.add(key)
    drift = prompt_override_drift(path, filename)
    if drift is None:
        return
    parts = []
    if drift.get("error"):
        parts.append(f"cannot read template: {drift['error']}")
    if drift["missing"]:
        parts.append(f"missing {', '.join(drift['missing'])}")
    if drift["unknown"]:
        parts.append(f"unknown {', '.join(drift['unknown'])}")
    # stderr only: ACP reserves stdout for protocol frames.
    print(
        f"[box-agent] warning: prompt override {path} differs from this version's {filename} "
        f"({'; '.join(parts)}); it was probably copied from an older release. "
        f"Update it from {drift['bundled']} or delete it to use the packaged prompt.",
        file=sys.stderr,
    )
