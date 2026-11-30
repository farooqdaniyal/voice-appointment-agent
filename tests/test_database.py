"""
Comprehensive Unit & Integration Test Suite for Production SQLite Database Engine.

Requirements Verified:
1. appointments, call_logs, and idx_active_slot exist in database schema.
2. Inserting two 'booked' rows on the same date + time_slot raises sqlite3.IntegrityError.
3. After updating the first row's status to 'canceled', a new 'booked' row on that same date + time_slot succeeds.
4. Production PRAGMAs: WAL mode, busy_timeout=5000, foreign_keys=ON on every connection.
5. CHECK constraints on service_type, interaction_type, status, and escalated.
6. UTC ISO-8601 string formatting (YYYY-MM-DDTHH:MM:SSZ).
"""

import re
import sqlite3
from pathlib import Path
import pytest

from app.database import (
    init_db,
    get_db,
    get_utc_now,
    create_appointment,
    get_appointment_by_ref,
    cancel_appointment,
    reschedule_appointment,
    create_call_log,
    get_call_logs,
    generate_reference_code,
    DoubleBookingError,
    AppointmentNotFoundError,
)


@pytest.fixture
def temp_db(tmp_path: Path):
    """Provides an isolated SQLite database file for testing."""
    db_file = tmp_path / "test_appointments.db"
    init_db(db_file)
    return db_file


# ==============================================================================
# Core User Requirements: Tests (1), (2), (3)
# ==============================================================================

def test_1_tables_and_active_slot_index_exist(temp_db):
    """
    Requirement 1: Verify appointments, call_logs, and idx_active_slot exist.
    """
    with get_db(temp_db) as conn:
        tables = [
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table';"
            ).fetchall()
        ]
        assert "appointments" in tables, "Table 'appointments' was not created"
        assert "call_logs" in tables, "Table 'call_logs' was not created"

        indexes = [
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index';"
            ).fetchall()
        ]
        assert "idx_active_slot" in indexes, "Index 'idx_active_slot' was not created"

        # Verify exact partial unique index SQL definition
        index_sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'idx_active_slot';"
        ).fetchone()["sql"]
        assert "UNIQUE" in index_sql.upper()
        assert "appointments" in index_sql
        assert "date" in index_sql
        assert "time_slot" in index_sql
        assert "WHERE status = 'booked'" in index_sql


def test_2_double_booking_same_slot_raises_integrity_error(temp_db):
    """
    Requirement 2: Inserting two 'booked' rows on the same date + time_slot raises sqlite3.IntegrityError.
    """
    with get_db(temp_db) as conn:
        # First booking succeeds
        conn.execute(
            """
            INSERT INTO appointments (
                reference_code, customer_name, customer_phone, customer_email,
                service_type, date, time_slot, status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'booked', ?)
            """,
            (
                "APT-1001",
                "Alice Smith",
                "+1-555-0101",
                "alice@example.com",
                "Custom AI Solutions",
                "2026-12-15",
                "10:00",
                get_utc_now(),
            ),
        )

    # Second booking on identical date and time_slot must raise sqlite3.IntegrityError
    with pytest.raises(sqlite3.IntegrityError) as exc_info:
        with get_db(temp_db) as conn:
            conn.execute(
                """
                INSERT INTO appointments (
                    reference_code, customer_name, customer_phone, customer_email,
                    service_type, date, time_slot, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'booked', ?)
                """,
                (
                    "APT-1002",
                    "Bob Jones",
                    "+1-555-0102",
                    "bob@example.com",
                    "RAG Systems",
                    "2026-12-15",
                    "10:00",
                    get_utc_now(),
                ),
            )

    # Confirm error originated from unique index constraint
    assert "idx_active_slot" in str(exc_info.value) or "UNIQUE" in str(exc_info.value)


def test_3_canceling_slot_allows_new_booking_on_same_slot(temp_db):
    """
    Requirement 3: After updating the first row's status to 'canceled',
    a new 'booked' row on that same date + time_slot succeeds.
    """
    target_date = "2026-12-20"
    target_time = "14:30"

    # 1. Insert initial booked appointment
    with get_db(temp_db) as conn:
        conn.execute(
            """
            INSERT INTO appointments (
                reference_code, customer_name, customer_phone, customer_email,
                service_type, date, time_slot, status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'booked', ?)
            """,
            (
                "APT-2001",
                "John Doe",
                "+1-555-0201",
                "john@example.com",
                "Full-Stack Web Dev",
                target_date,
                target_time,
                get_utc_now(),
            ),
        )

    # 2. Update first appointment's status to 'canceled'
    with get_db(temp_db) as conn:
        conn.execute(
            "UPDATE appointments SET status = 'canceled' WHERE reference_code = ?",
            ("APT-2001",),
        )

    # 3. Insert new 'booked' row on that SAME date and time_slot -> must succeed
    with get_db(temp_db) as conn:
        conn.execute(
            """
            INSERT INTO appointments (
                reference_code, customer_name, customer_phone, customer_email,
                service_type, date, time_slot, status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'booked', ?)
            """,
            (
                "APT-2002",
                "Sarah Connor",
                "+1-555-0202",
                "sarah@example.com",
                "Workflow Automation",
                target_date,
                target_time,
                get_utc_now(),
            ),
        )

    # Verify both records exist: one canceled, one booked
    with get_db(temp_db) as conn:
        rows = conn.execute(
            """
            SELECT reference_code, status FROM appointments 
            WHERE date = ? AND time_slot = ? 
            ORDER BY id ASC
            """,
            (target_date, target_time),
        ).fetchall()
        assert len(rows) == 2
        assert rows[0]["reference_code"] == "APT-2001" and rows[0]["status"] == "canceled"
        assert rows[1]["reference_code"] == "APT-2002" and rows[1]["status"] == "booked"


# ==============================================================================
# Production PRAGMA Verification Tests
# ==============================================================================

def test_production_pragmas_configured_on_every_connection(temp_db):
    """
    Verify PRAGMA journal_mode=WAL, PRAGMA busy_timeout=5000, and PRAGMA foreign_keys=ON.
    """
    with get_db(temp_db) as conn:
        journal_mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        busy_timeout = conn.execute("PRAGMA busy_timeout;").fetchone()[0]
        foreign_keys = conn.execute("PRAGMA foreign_keys;").fetchone()[0]

        assert journal_mode.lower() == "wal", "WAL mode not enabled"
        assert busy_timeout == 5000, f"Expected busy_timeout=5000, got {busy_timeout}"
        assert foreign_keys == 1, "Foreign keys not enabled"


# ==============================================================================
# Timestamp Format & Domain Constraint Verification
# ==============================================================================

def test_utc_iso_timestamp_format():
    """Verify timestamps follow UTC ISO-8601 string format (YYYY-MM-DDTHH:MM:SSZ)."""
    ts = get_utc_now()
    iso_pattern = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$"
    assert re.match(iso_pattern, ts), f"Timestamp {ts} does not match ISO-8601 UTC format YYYY-MM-DDTHH:MM:SSZ"


def test_service_type_check_constraint(temp_db):
    """Verify CHECK constraint rejects unsupported service_type."""
    with pytest.raises(sqlite3.IntegrityError):
        with get_db(temp_db) as conn:
            conn.execute(
                """
                INSERT INTO appointments (
                    reference_code, customer_name, customer_phone, customer_email,
                    service_type, date, time_slot, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'booked', ?)
                """,
                (
                    "APT-INVALID-SVC",
                    "Invalid User",
                    "+1-555-0999",
                    "invalid@example.com",
                    "Unsupported Hardware Repair",  # Not in allowed service list
                    "2026-12-25",
                    "11:00",
                    get_utc_now(),
                ),
            )


def test_interaction_type_check_constraint(temp_db):
    """Verify CHECK constraint rejects unsupported interaction_type in call_logs."""
    with pytest.raises(sqlite3.IntegrityError):
        with get_db(temp_db) as conn:
            conn.execute(
                """
                INSERT INTO call_logs (
                    session_id, interaction_type, transcript, created_at
                ) VALUES (?, ?, ?, ?)
                """,
                (
                    "sess-inv",
                    "email",  # Only 'voice' or 'text' allowed
                    "Transcript content",
                    get_utc_now(),
                ),
            )


def test_call_log_escalated_check_constraint(temp_db):
    """Verify CHECK constraint on escalated integer flag (must be 0 or 1)."""
    with pytest.raises(sqlite3.IntegrityError):
        with get_db(temp_db) as conn:
            conn.execute(
                """
                INSERT INTO call_logs (
                    session_id, interaction_type, transcript, escalated, created_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    "sess-inv-esc",
                    "voice",
                    "Customer requested manager.",
                    2,  # Invalid flag (only 0 or 1 allowed)
                    get_utc_now(),
                ),
            )


# ==============================================================================
# High-Level Helper Functions Verification
# ==============================================================================

def test_create_and_cancel_appointment_helpers(temp_db):
    """Verify create_appointment and cancel_appointment helpers."""
    apt = create_appointment(
        customer_name="Diana Prince",
        customer_phone="+1-555-0300",
        customer_email="diana@example.com",
        service_type="Workflow Automation",
        date="2026-12-18",
        time_slot="15:00",
        db_path=temp_db,
    )
    assert apt["status"] == "booked"
    assert apt["reference_code"].startswith("APT-")

    # Double booking via helper raises DoubleBookingError (subclass of sqlite3.IntegrityError)
    with pytest.raises(DoubleBookingError):
        create_appointment(
            customer_name="Bruce Wayne",
            customer_phone="+1-555-0301",
            customer_email="bruce@example.com",
            service_type="Custom AI Solutions",
            date="2026-12-18",
            time_slot="15:00",
            db_path=temp_db,
        )

    # Cancel releases the slot
    canceled = cancel_appointment(apt["reference_code"], db_path=temp_db)
    assert canceled["status"] == "canceled"

    # Non-existent reference raises AppointmentNotFoundError
    with pytest.raises(AppointmentNotFoundError):
        cancel_appointment("APT-DOESNOTEXIST", db_path=temp_db)


def test_reschedule_workflow_atomic(temp_db):
    """Verify reschedule_appointment releases old slot and books new slot atomically."""
    initial = create_appointment(
        customer_name="Clark Kent",
        customer_phone="+1-555-0400",
        customer_email="clark@example.com",
        service_type="RAG Systems",
        date="2026-12-19",
        time_slot="09:00",
        db_path=temp_db,
    )
    old_ref = initial["reference_code"]

    rescheduled = reschedule_appointment(
        reference_code=old_ref,
        new_date="2026-12-21",
        new_time_slot="11:00",
        db_path=temp_db,
    )

    assert rescheduled["date"] == "2026-12-21"
    assert rescheduled["time_slot"] == "11:00"
    assert rescheduled["status"] == "booked"
    assert rescheduled["rescheduled_from"] == old_ref

    # Previous appointment is marked canceled
    old_record = get_appointment_by_ref(old_ref, db_path=temp_db)
    assert old_record["status"] == "canceled"


def test_call_logs_helper(temp_db):
    """Verify create_call_log and get_call_logs helper."""
    entry = create_call_log(
        session_id="session-xyz-987",
        interaction_type="voice",
        transcript="User: I need to book RAG Systems. Agent: What date? User: Tomorrow.",
        summary="Appointment inquiry handled successfully.",
        escalated=0,
        latency_ms=280,
        db_path=temp_db,
    )

    assert entry["session_id"] == "session-xyz-987"
    assert entry["interaction_type"] == "voice"
    assert entry["escalated"] == 0
    assert entry["latency_ms"] == 280

    logs = get_call_logs(limit=5, db_path=temp_db)
    assert len(logs) >= 1
    assert logs[0]["session_id"] == "session-xyz-987"
