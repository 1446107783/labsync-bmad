"""Pydantic v1/v2 compatible request and response schemas."""

from __future__ import annotations

from typing import Any, Dict, Optional
from pydantic import BaseModel, Field


def model_to_dict(model: BaseModel) -> Dict[str, Any]:
    if hasattr(model, "model_dump"):
        return model.model_dump()
    return model.dict()


class LoginRequest(BaseModel):
    username: str
    password: str


class RegisterRequest(BaseModel):
    username: str = Field(..., min_length=3, max_length=32)
    display_name: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=6, max_length=128)


class ResourceCreateRequest(BaseModel):
    id: str = Field(..., min_length=2, max_length=64)
    name: str = Field(..., min_length=2, max_length=120)
    category: str = Field(..., description="GPU or EQUIPMENT")
    node_host: str = Field(..., min_length=1, max_length=80)
    spec: str = Field(..., min_length=1, max_length=200)
    memory_gb: int = Field(0, ge=0)


class ResourceUpdateRequest(BaseModel):
    name: Optional[str] = Field(None, min_length=2, max_length=120)
    category: Optional[str] = Field(None, description="GPU or EQUIPMENT")
    node_host: Optional[str] = Field(None, min_length=1, max_length=80)
    spec: Optional[str] = Field(None, min_length=1, max_length=200)
    memory_gb: Optional[int] = Field(None, ge=0)


class ResourceStatusUpdateRequest(BaseModel):
    status: str = Field(..., description="ONLINE | MAINTENANCE | OFFLINE")


class QuotaUpdateRequest(BaseModel):
    max_concurrent_per_user: int = Field(..., ge=1, le=16)
    max_duration_hours: int = Field(..., ge=1, le=168)
    grace_minutes: int = Field(..., ge=1, le=120)
    night_bonus_slots: int = Field(1, ge=0, le=8)
    night_start_hour: int = Field(22, ge=0, le=23)
    night_end_hour: int = Field(8, ge=0, le=23)


class ReservationCreateRequest(BaseModel):
    resource_id: str
    title: str = Field(..., min_length=1, max_length=160)
    start_time: str
    end_time: str


class ReservationUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    title: Optional[str] = None
    start_time: Optional[str] = None
    end_time: Optional[str] = None
    transfer_to_user_id: Optional[int] = None


class VersionOnlyRequest(BaseModel):
    expected_version: int = Field(..., ge=1)


class ReservationRenewRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    extend_hours: int = Field(2, ge=1, le=12)


class WaitlistCreateRequest(BaseModel):
    resource_id: str
    title: str = Field(..., min_length=1, max_length=160)
    start_time: str
    end_time: str
    priority: int = Field(1, ge=1, le=5)


class EmergencyCreateRequest(BaseModel):
    resource_id: str
    title: str = Field(..., min_length=1, max_length=160)
    reason: str = Field(..., min_length=2, max_length=300)
    start_time: str
    end_time: str


class IdlePostCreateRequest(BaseModel):
    resource_id: str
    note: str = Field(..., min_length=2, max_length=240)
    available_until: str
