"""Settings for local, opt-in experience learning."""

from pydantic import BaseModel, ConfigDict, Field, model_validator


class SelfEvolveConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool = False
    learn: bool = False
    use_experience: bool = False
    state_dir: str = ""
    skill_sync_interval_seconds: float = Field(default=86_400, gt=0, allow_inf_nan=False)
    model_timeout_seconds: float = Field(default=180, gt=0, le=600)
    shutdown_timeout_seconds: float = Field(default=20, gt=0, le=600)
    max_extraction_input_chars: int = Field(default=512000, ge=1000)

    @model_validator(mode="before")
    @classmethod
    def inherit_legacy_enabled(cls, values):
        if isinstance(values, dict) and "enabled" in values:
            return {"learn": values["enabled"], "use_experience": values["enabled"], **values}
        return values

    @classmethod
    def for_session(cls, context, *, learn: bool | None = None,
                    use_experience: bool | None = None) -> "SelfEvolveConfig":
        settings = dict(context.config.plugins.get("self_evolve") or {})
        if learn is not None:
            settings["learn"] = learn
        if use_experience is not None:
            settings["use_experience"] = use_experience
        if context.options.utility:
            settings.update(enabled=False, learn=False, use_experience=False)
        return cls.model_validate(settings)
