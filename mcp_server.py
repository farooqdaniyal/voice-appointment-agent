"""
Model Context Protocol (MCP) Server for AI Appointment & Support Agent
Exposes core booking tools to external MCP-compatible AI clients.

All business logic, validation, and database operations are strictly delegated
to `app.tools` with zero duplication.
"""

from typing import Any, Dict

try:
    from mcp.server.fastmcp import FastMCP
except ImportError:
    from mcp.server.mcpserver import MCPServer as FastMCP

from app.tools import (
    book_appointment as _book_appointment,
    cancel_appointment as _cancel_appointment,
    check_available_slots as _check_available_slots,
    reschedule_appointment as _reschedule_appointment,
)

# Initialize MCP Server instance
mcp = FastMCP("appointment-agent")


@mcp.tool()
def check_available_slots(date: str) -> Dict[str, Any]:
    """
    Check available 30-minute appointment slots for a given date (10:00 to 17:30 PKT).
    Filters out booked slots and past slots for today.
    """
    return _check_available_slots(date=date)


@mcp.tool()
def book_appointment(
    customer_name: str,
    customer_phone: str,
    customer_email: str,
    service_type: str,
    date: str,
    time_slot: str,
) -> Dict[str, Any]:
    """
    Book a new appointment with verification reference code.
    Validates name, phone, email, service type, and slot availability.
    """
    return _book_appointment(
        customer_name=customer_name,
        customer_phone=customer_phone,
        customer_email=customer_email,
        service_type=service_type,
        date=date,
        time_slot=time_slot,
    )


@mcp.tool()
def cancel_appointment(reference_code: str, verification_contact: str) -> Dict[str, Any]:
    """
    Cancel an existing appointment by reference code with contact verification.
    """
    return _cancel_appointment(
        reference_code=reference_code,
        verification_contact=verification_contact,
    )


@mcp.tool()
def reschedule_appointment(
    reference_code: str,
    verification_contact: str,
    new_date: str,
    new_time_slot: str,
) -> Dict[str, Any]:
    """
    Atomically reschedule an appointment to a new date and time slot.
    """
    return _reschedule_appointment(
        reference_code=reference_code,
        verification_contact=verification_contact,
        new_date=new_date,
        new_time_slot=new_time_slot,
    )


if __name__ == "__main__":
    mcp.run()
