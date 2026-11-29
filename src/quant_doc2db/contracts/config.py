"""Application configuration schema with strict data-egress and env-only credential guards."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

EnvironmentName = Annotated[str, StringConstraints(pattern=r"^[A-Z][A-Z0-9_]*$")]
LocalDirectory = Annotated[
    str, StringConstraints(min_length=1, max_length=4096, pattern=r"^[^:\x00\r\n]+$")
]


class StrictConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class StorageConfig(StrictConfig):
    backend: Literal["local", "sqlite"] = "local"
    object_root: LocalDirectory
    database_dsn_env: EnvironmentName = "QUANT_DOC2DB_DATABASE_DSN"
    sqlite_path: LocalDirectory | None = None


class RuntimeConfig(StrictConfig):
    processing_mode: Literal["manual_fixture", "pdf", "structured_anchored"] = "manual_fixture"
    mode: Literal["shadow", "publish"] = "shadow"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    worker_count: Annotated[int, Field(ge=1, le=1)] = 1


class RetryConfig(StrictConfig):
    max_attempts: Annotated[int, Field(ge=1, le=10)] = 3
    timeout_seconds: Annotated[int, Field(ge=1, le=3600)] = 60


class ExtractionConfig(StrictConfig):
    data_egress_policy: Literal["external_allowed", "local_only"] = "external_allowed"
    base_url: Annotated[str, StringConstraints(min_length=1, max_length=2048)] | None = None
    model_name: Annotated[str, StringConstraints(min_length=1, max_length=256)] | None = None
    vision_model_name: Annotated[str, StringConstraints(min_length=1, max_length=256)] | None = None
    api_key_env: EnvironmentName | None = None
    extraction_passes: Annotated[int, Field(ge=1, le=5)] = 2
    enable_visual_judge: bool = True
    max_repair_attempts: Annotated[int, Field(ge=0, le=5)] = 3


class AppConfig(StrictConfig):
    schema_version: Literal["config.v1"]
    storage: StorageConfig
    runtime: RuntimeConfig = Field(default_factory=RuntimeConfig)
    retry: RetryConfig = Field(default_factory=RetryConfig)
    extraction: ExtractionConfig = Field(default_factory=ExtractionConfig)
