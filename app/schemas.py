"""
Pydantic v2 Request & Response Schemas
Enterprise Voice & Text-Controlled AI Appointment & Support Agent
"""

import re
import uuid
from typing import Any, Dict, List, Optional
from pydantic import BaseModel, Field, field_validator

UUID4_PATTERN = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$",
    re.IGNORECASE,
)


class ChatRequest(BaseModel):
    """
    Chat request schema:
    - session_id: optional client-provided UUID4. If provided, must match UUID4 format.
      If missing or None, server generates a new UUID4.
    - message: user dialogue input, 1 to 1000 characters.
    """
    session_id: Optional[str] = None
    message: str = Field(..., min_length=1, max_length=1000)

    @field_validator("session_id", mode="before")
    @classmethod
    def validate_session_id(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        clean_v = str(v).strip()
        if not clean_v:
            return None
        if not UUID4_PATTERN.match(clean_v):
            raise ValueError("session_id must be a valid UUID4 string")
        return clean_v.lower()

    @field_validator("message", mode="before")
    @classmethod
    def validate_message(cls, v: Any) -> str:
        if not isinstance(v, str):
            raise ValueError("message must be a string")
        cleaned = v.strip()
        if len(cleaned) < 1:
            raise ValueError("message cannot be empty or only whitespace")
        if len(cleaned) > 1000:
            raise ValueError("message cannot exceed 1000 characters")
        return cleaned


class BookingSummary(BaseModel):
    """Card summary extracted when an appointment is successfully booked or rescheduled."""
    reference_code: str
    date: str
    time_slot: str
    service_type: str
    customer_name: Optional[str] = None
    customer_phone_masked: Optional[str] = None
    customer_email_masked: Optional[str] = None
    status: str = "booked"
    rescheduled_from: Optional[str] = None


class ChatResponse(BaseModel):
    """Chat response payload returned to client."""
    session_id: str
    reply: str
    escalated: bool = False
    booking: Optional[Dict[str, Any]] = None


class SlotsResponse(BaseModel):
    """Response schema for public slot availability endpoint."""
    success: bool
    date: str
    available_slots: List[str]
    total_available: int
    message: Optional[str] = None


class HealthResponse(BaseModel):
    """Health check payload."""
    status: str
    database: str
    timestamp: str
