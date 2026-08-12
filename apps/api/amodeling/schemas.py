from __future__ import annotations

from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationInfo, field_validator, model_validator

from .templates import COMPETITIONS, normalize_template_params


class WorkflowStatus(StrEnum):
    pending = "pending"
    running = "running"
    paused = "paused"
    stalled = "stalled"
    completed = "completed"
    failed = "failed"


class StepStatus(StrEnum):
    pending = "pending"
    running = "running"
    waiting_checkpoint = "waiting_checkpoint"
    completed = "completed"
    failed = "failed"
    stalled = "stalled"
    skipped = "skipped"


class WorkflowCreate(BaseModel):
    template: str
    title: str = Field(min_length=1, max_length=200)
    params: dict[str, Any] = Field(default_factory=dict)
    enable_checkpoints: bool = False
    provider_group: Literal["openai", "claude"] = "openai"
    agent_runtime: Literal["codex_sdk", "claude_sdk"] = "codex_sdk"

    @model_validator(mode="after")
    def validate_provider_runtime(self) -> "WorkflowCreate":
        expected = "claude_sdk" if self.provider_group == "claude" else "codex_sdk"
        if self.agent_runtime != expected:
            raise ValueError(f"{self.provider_group} provider requires {expected}")
        return self

    @model_validator(mode="after")
    def validate_template_params(self, info: ValidationInfo) -> "WorkflowCreate":
        # Unknown templates keep the established router-level 400 response.
        # Known templates are canonicalized before the engine persists them.
        if self.template in COMPETITIONS:
            preserve = bool((info.context or {}).get("preserve_document_contract"))
            self.params = normalize_template_params(
                self.template,
                self.params,
                for_new_workflow=not preserve,
            )
        return self


class CheckpointResponse(BaseModel):
    action: Literal["approve", "revise", "feedback", "retry", "skip", "stop"]
    data: dict[str, Any] = Field(default_factory=dict)


class ArtifactUpdateBody(BaseModel):
    content: str


class ConnectionProfileCreate(BaseModel):
    kind: Literal["user"] = "user"
    provider_group: Literal["openai", "claude"] = "openai"
    name: str = Field(min_length=1, max_length=80)
    base_url: str
    api_key: str = ""
    default_model: str = Field(min_length=1)
    custom_headers: dict[str, str] = Field(default_factory=dict)
    timeout: int = Field(default=300, ge=10, le=1800)
    context_window: int | None = Field(default=None, ge=16384, le=2_000_000)
    context_window_source: Literal["group_default", "detected", "user", "learned"] = "group_default"
    tool_reserve_tokens: int = Field(default=16384, ge=1024, le=262144)
    max_concurrency: int = Field(default=4, ge=1, le=16)
    requests_per_minute: int = Field(default=0, ge=0, le=60_000)
    tokens_per_minute: int = Field(default=0, ge=0, le=100_000_000)
    protocol_mode: Literal[
        "auto",
        "chat_native_parallel",
        "chat_native_serial",
        "responses_http",
        "legacy_functions",
        "json_text",
        "pure_text",
    ] = "auto"

    @field_validator("base_url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        value = value.strip()
        if not value.startswith(("http://", "https://")):
            raise ValueError("Base URL 必须以 http:// 或 https:// 开头")
        return value.rstrip("/")


class ConnectionProfileUpdate(BaseModel):
    kind: Literal["user"] | None = None
    provider_group: Literal["openai", "claude"] | None = None
    name: str | None = None
    base_url: str | None = None
    api_key: str | None = None
    default_model: str | None = None
    custom_headers: dict[str, str] | None = None
    timeout: int | None = Field(default=None, ge=10, le=1800)
    context_window: int | None = Field(default=None, ge=16384, le=2_000_000)
    context_window_source: Literal["group_default", "detected", "user", "learned"] | None = None
    tool_reserve_tokens: int | None = Field(default=None, ge=1024, le=262144)
    max_concurrency: int | None = Field(default=None, ge=1, le=16)
    requests_per_minute: int | None = Field(default=None, ge=0, le=60_000)
    tokens_per_minute: int | None = Field(default=None, ge=0, le=100_000_000)
    protocol_mode: Literal[
        "auto",
        "chat_native_parallel",
        "chat_native_serial",
        "responses_http",
        "legacy_functions",
        "json_text",
        "pure_text",
    ] | None = None


class ConnectionTestRequest(BaseModel):
    model_id: str | None = None


class StepModelBinding(BaseModel):
    skill_name: str
    connection_id: str
    model_id: str | None = None
    temperature: float = Field(default=0.2, ge=0, le=2)
    max_output_tokens: int = Field(default=16384, ge=512, le=131072)


class AgentModelBinding(StepModelBinding):
    role: str = Field(default="default", min_length=1, max_length=40)


class SettingsUpdate(BaseModel):
    settings: dict[str, str]


class ResourceProfileUpdate(BaseModel):
    profile: Literal["auto", "compat_8gb", "performance_16gb"]


class EditorFileBody(BaseModel):
    path: str
    content: str = ""
    original_hash: str | None = Field(default=None, min_length=64, max_length=64)


class EditorRunBody(BaseModel):
    path: str = "code/main.py"
    args: list[str] = Field(default_factory=list)


class LatexPackageInstallBody(BaseModel):
    request_ids: list[str] = Field(min_length=1, max_length=20)
    confirmed: Literal[True]


class EditorAIRequest(BaseModel):
    path: str
    instruction: str = Field(min_length=1, max_length=20_000)
    mode: Literal["ask", "explain", "selection", "rewrite", "compile_fix", "code_fix", "citation_fix"] = "ask"
    selection_start: int | None = Field(default=None, ge=0)
    selection_end: int | None = Field(default=None, ge=0)


class CitationResolveBody(BaseModel):
    action: Literal["confirm", "delete", "retry"]
