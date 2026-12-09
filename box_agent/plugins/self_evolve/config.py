"""Settings for local, opt-in experience learning."""

from pydantic import BaseModel, ConfigDict, Field


class SelfEvolveConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool = False
    state_dir: str = ""
    skill_sync_interval_seconds: float = Field(default=86_400, gt=0, allow_inf_nan=False)
    model_timeout_seconds: float = Field(default=180, gt=0, le=600)
    shutdown_timeout_seconds: float = Field(default=20, gt=0, le=600)
    max_extraction_input_chars: int = Field(default=512000, ge=1000)

    @classmethod
    def for_session(cls, context):
        settings = cls.model_validate(context.config.plugins.get("self_evolve") or {})
        if context.options.utility:
            return settings.model_copy(update={"enabled": False})
        return settings
