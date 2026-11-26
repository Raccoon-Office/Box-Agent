"""Explicit plugin configuration; credentials are resolved without logging."""

import os
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field

from .models import MemoryType


class SelfEvolveConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool = False
    learn: bool = True
    enable_user_preference_recall: bool = Field(default=False, deprecated=True)
    enable_round_experience_recall: bool = Field(default=False, deprecated=True)
    enable_operation_experience_recall: bool = True
    enable_operation_experience_rewrite: bool = Field(default=False, deprecated=True)
    mode: Literal["observe", "shadow", "assist"] = "observe"
    storage: Literal["memsense"] = "memsense"
    base_url: str = ""
    headers_env: str = "BOX_AGENT_SELF_EVOLVE_HEADERS"
    state_dir: str = ""
    remote_timeout_seconds: float = Field(default=30, gt=0, le=600)
    remote_retries: int = Field(default=2, ge=0, le=5)
    query_timeout_ms: int = Field(default=30000, ge=1, le=600000)
    skill_timeout_ms: int = Field(default=30000, ge=1, le=600000, deprecated=True)
    model_timeout_seconds: float = Field(default=180, gt=0, le=600)
    shutdown_timeout_seconds: float = Field(default=20, gt=0, le=600)
    max_candidates: Literal[3] = Field(default=3, deprecated=True)
    route_candidates: int = Field(default=30, ge=1, le=50, deprecated=True)
    query_token_budget: int = Field(default=4096, ge=1, deprecated=True)
    skill_max_candidates: Literal[3] = Field(default=3, deprecated=True)
    skill_token_budget: int = Field(default=2048, ge=1, deprecated=True)
    # Retired raw-record delivery settings do not affect working memory.
    max_records: int = Field(default=3, ge=1, le=20, deprecated=True)
    max_chars: int = Field(default=3000, ge=300, le=20000, deprecated=True)
    max_recall_pages: int = Field(default=5, ge=1, le=100, deprecated=True)
    consolidation_interval_seconds: float = Field(default=86400, gt=0, allow_inf_nan=False)
    max_extraction_input_chars: int = Field(default=512000, ge=1000)

    @property
    def enabled_recall_types(self) -> tuple[MemoryType, ...]:
        return ('operation_experience',) if self.enable_operation_experience_recall else ()

    @classmethod
    def for_session(cls, context):
        raw = dict(context.config.plugins.get("self_evolve") or {})
        raw.setdefault("base_url", os.environ.get("BOX_AGENT_SELF_EVOLVE_URL", "")
                       or context.config.agent.memory_external.base_url)
        settings = cls.model_validate(raw)
        if context.options.utility:
            return settings.model_copy(update={"enabled": False})
        return settings
