"""
Unit Tests for MCP Server Tool Bridge (mcp_server.py).
Ensures that all 4 MCP tools delegate cleanly to app.tools without error.
"""

from datetime import timedelta
from pathlib import Path
import pytest

from app.database import init_db
from app.tools import get_now_pkt
import mcp_server


@pytest.fixture
def temp_db(tmp_path: Path, monkeypatch):
    """Provides isolated DB and monkeypatches DB_PATH."""
    db_file = tmp_path / "test_mcp.db"
    init_db(db_file)
    monkeypatch.setenv("DB_PATH", str(db_file))
    return str(db_file)


def test_mcp_tools_delegation(temp_db):
    """Verify that MCP tool functions delegate cleanly to app.tools."""
    future_date = (get_now_pkt() + timedelta(days=8)).strftime("%Y-%m-%d")

    # 1. check_available_slots via MCP
    slots_res = mcp_server.check_available_slots(future_date)
    assert slots_res["success"] is True
    assert slots_res["data"]["total_available"] == 16

    # 2. book_appointment via MCP
    book_res = mcp_server.book_appointment(
        customer_name="Peter Parker",
        customer_phone="03001239876",
        customer_email="peter@dailybugle.com",
        service_type="Custom AI Solutions",
        date=future_date,
        time_slot="10:30",
    )
    assert book_res["success"] is True
    ref = book_res["data"]["reference_code"]
    assert ref.startswith("APT-")

    # 3. reschedule_appointment via MCP
    new_date = (get_now_pkt() + timedelta(days=9)).strftime("%Y-%m-%d")
    resched_res = mcp_server.reschedule_appointment(
        reference_code=ref,
        verification_contact="03001239876",
        new_date=new_date,
        new_time_slot="14:00",
    )
    assert resched_res["success"] is True
    new_ref = resched_res["data"]["new_reference_code"]

    # 4. cancel_appointment via MCP
    cancel_res = mcp_server.cancel_appointment(
        reference_code=new_ref,
        verification_contact="peter@dailybugle.com",
    )
    assert cancel_res["success"] is True
    assert cancel_res["data"]["status"] == "canceled"
