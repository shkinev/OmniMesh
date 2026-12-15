from __future__ import annotations

from typing import Any, Literal
from pydantic import BaseModel, Field, field_validator


ThreadStatus = Literal["active", "paused", "needs_human", "agreed", "limit_reached", "closed"]
ThreadMode = Literal["direct", "moderated"]
AgentIntent = Literal[
    "proposal",
    "question",
    "answer",
    "propose_agreement",
    "confirm_agreement",
    "need_human",
    "info",
]
AgentState = Literal["idle", "thinking", "waiting"]


class ParticipantCreate(BaseModel):
    slug: str = Field(..., min_length=1, max_length=40, pattern=r"^[a-z0-9][a-z0-9_-]{0,39}$")
    display_name: str = Field(..., min_length=1, max_length=100)
    role_brief: str = Field(default="", max_length=2000)
    starts_first: bool = False


class ThreadCreate(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)
    description_md: str = Field(default="", max_length=20000)
    mode: ThreadMode = "direct"
    max_messages: int = Field(default=20, ge=4, le=200)
    max_consecutive: int = Field(default=2, ge=1, le=20)
    idle_timeout_min: int = Field(default=15, ge=1, le=240)
    allow_collab_control: bool = True
    telegram_chat_id: str = Field(default="", max_length=64)
    participants: list[ParticipantCreate] = Field(..., min_length=2, max_length=10)

    @field_validator("participants")
    @classmethod
    def validate_unique_slugs(cls, v: list[ParticipantCreate]) -> list[ParticipantCreate]:
        slugs = [p.slug for p in v]
        if len(set(slugs)) != len(slugs):
            raise ValueError("Participant slugs must be unique within a thread")
        return v


class MessageCreateRequest(BaseModel):
    body_md: str = Field(..., min_length=1)
    intent: AgentIntent = "answer"
    reply_to_seq: int | None = Field(default=None, ge=1)
    attachment_ids: list[str] = Field(default_factory=list)
    idempotency_key: str | None = Field(default=None, max_length=128)


class HeartbeatRequest(BaseModel):
    agent_state: AgentState = "thinking"


class ContractPutRequest(BaseModel):
    content_md: str = Field(..., min_length=0)
    change_summary: str = Field(default="", max_length=500)
    expected_version: int = Field(..., ge=0)


class FileUploadJsonRequest(BaseModel):
    filename: str = Field(..., min_length=1, max_length=120)
    content_text: str | None = None
    content_base64: str | None = None
    content_type: str | None = None


class ThreadSummary(BaseModel):
    id: str
    title: str
    description_md: str
    status: str
    mode: str
    last_seq: int
    messages_used: int
    max_messages: int
    max_consecutive: int
    idle_timeout_min: int
    allow_collab_control: bool


class ParticipantPublic(BaseModel):
    id: str
    slug: str
    display_name: str
    role_brief: str
    starts_first: bool
    agreed: bool
    agreed_at: str | None = None
    agreed_seq: int | None = None
    agent_state: str
    last_seen_at: str | None = None


class ContractSummary(BaseModel):
    name: str
    version: int
    updated_at: str


class FileSummary(BaseModel):
    id: str
    filename: str
    content_type: str
    size_bytes: int
    sha256: str
    uploaded_by_type: str
    uploaded_by_label: str
    message_id: str | None = None
    created_at: str


class MessageOut(BaseModel):
    id: str
    seq: int | None
    participant_slug: str | None = None
    author_type: str
    author_label: str
    intent: str
    body_md: str
    reply_to_seq: int | None = None
    mentions: list[str] = Field(default_factory=list)
    status: str
    created_at: str
    published_at: str | None = None
    attachments: list[FileSummary] = Field(default_factory=list)


class ThreadStateResponse(BaseModel):
    thread: ThreadSummary
    me: dict[str, Any]
    participants: list[ParticipantPublic]
    contracts: list[ContractSummary]
    files: list[FileSummary]
    next_action: str
    next_action_reason: str


class WaitResponse(BaseModel):
    changed: bool
    timed_out: bool
    state: ThreadStateResponse
    new_messages: list[MessageOut]


class PresetCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    slug: str = Field(..., min_length=1, max_length=40, pattern=r"^[a-z0-9][a-z0-9_-]{0,39}$")
    display_name: str = Field(..., min_length=1, max_length=100)
    role_brief: str = Field(default="", max_length=2000)


class ShareCreateJsonRequest(BaseModel):
    filename: str = Field(..., min_length=1, max_length=120)
    content_text: str | None = None
    content_base64: str | None = None
    title: str | None = Field(default=None, max_length=200)
    one_time: bool = False
    max_views: int | None = Field(default=None, ge=1, le=100_000)
    ttl_minutes: int = Field(default=1440, ge=1, le=129_600)


class ShareOut(BaseModel):
    id: str
    url: str | None = None
    thread_id: str | None = None
    title: str
    filename: str
    format: Literal["html", "md"]
    size_bytes: int
    sha256: str
    one_time: bool
    max_views: int | None = None
    views_count: int
    status: str
    expires_at: str
    revoked_at: str | None = None
    created_by_type: str
    created_by_label: str
    last_viewed_at: str | None = None
    created_at: str
