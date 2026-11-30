"""
Unit Tests for Read-Only Analytics Layer (app/analytics.py)
Tests:
1. Missing database file returns safe zero/empty structures without exceptions.
2. Empty tables return safe zero/empty structures without exceptions.
3. Populated database calculates accurate KPIs, channel breakdowns, and service counts.
4. Contact details (phone and email) are strictly masked and never returned raw.
5. Appointment time slots are converted to 12-hour AM/PM format.
6. Status filtering accurately supports 'all', 'booked', 'canceled', and 'moved'.
7. Call logs and security events have PII masked.
"""

from pathlib import Path
import pytest

from app.analytics import (
    format_time_12h,
    format_timestamp_pkt,
    get_blocked_attacks_count,
    get_bookings_by_service,
    get_bookings_per_day,
    get_channel_breakdown,
    get_escalation_count,
    get_filtered_appointments,
    get_kpis,
    get_recent_call_logs,
    get_recent_security_events,
    get_security_event_breakdown,
    get_total_appointments,
)
from app.database import (
    create_appointment,
    create_call_log,
    create_security_event,
    get_db,
    init_db,
)


@pytest.fixture
def empty_db(tmp_path: Path):
    """Temporary initialized SQLite database with empty tables."""
    db_file = tmp_path / "empty_analytics.db"
    init_db(db_file)
    return str(db_file)


@pytest.fixture
def populated_db(tmp_path: Path):
    """Temporary SQLite database populated with appointments, call logs, and security events."""
    db_file = tmp_path / "populated_analytics.db"
    init_db(db_file)
    db_path = str(db_file)

    # 1. Appointments
    # - Booked 1
    create_appointment(
        customer_name="Alice Smith",
        customer_phone="03001234567",
        customer_email="alice@example.com",
        service_type="Custom AI Solutions",
        date="2026-12-10",
        time_slot="10:00",
        db_path=db_path,
    )
    # - Booked 2
    create_appointment(
        customer_name="Bob Jones",
        customer_phone="+92-321-7654321",
        customer_email="bob@corp.com",
        service_type="RAG Systems",
        date="2026-12-10",
        time_slot="14:30",
        db_path=db_path,
    )
    # - Canceled appointment
    apt_cancel = create_appointment(
        customer_name="Charlie Brown",
        customer_phone="03119998888",
        customer_email="charlie@example.com",
        service_type="Full-Stack Web Dev",
        date="2026-12-11",
        time_slot="11:00",
        db_path=db_path,
    )
    with get_db(db_path=db_path, write=True) as conn:
        conn.execute(
            "UPDATE appointments SET status = 'canceled' WHERE reference_code = ?",
            (apt_cancel["reference_code"],),
        )

    # - Rescheduled appointment (moved: has rescheduled_from)
    with get_db(db_path=db_path, write=True) as conn:
        conn.execute(
            """
            INSERT INTO appointments (
                reference_code, customer_name, customer_phone, customer_email,
                service_type, date, time_slot, status, rescheduled_from, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'booked', ?, datetime('now'))
            """,
            (
                "APT-MOVED1",
                "David Miller",
                "03335554444",
                "david@test.com",
                "Workflow Automation",
                "2026-12-12",
                "16:00",
                "APT-ORIG1",
            ),
        )

    # 2. Call Logs
    # - Voice interaction (normal)
    create_call_log(
        session_id="sess-voice-1",
        interaction_type="voice",
        transcript="User: My phone is 03001234567\nAssistant: Hello.",
        escalated=0,
        db_path=db_path,
    )
    # - Voice interaction (escalated)
    create_call_log(
        session_id="sess-voice-2",
        interaction_type="voice",
        transcript="User: Talk to human\nAssistant: Transferring.",
        escalated=1,
        escalation_reason="Requested human support",
        db_path=db_path,
    )
    # - Text interaction
    create_call_log(
        session_id="sess-text-1",
        interaction_type="text",
        transcript="User: Help with custom quote\nAssistant: Sure.",
        escalated=0,
        db_path=db_path,
    )

    # 3. Security Events
    create_security_event(
        event_type="prompt_injection",
        session_id="sess-sec-1",
        ip="127.0.0.1",
        detail="Blocked prompt injection attempt with email test@attacker.com",
        db_path=db_path,
    )
    create_security_event(
        event_type="rate_limited",
        session_id="sess-sec-2",
        ip="127.0.0.1",
        detail="Rate limit exceeded",
        db_path=db_path,
    )

    return db_path


# ==============================================================================
# 1. Missing Database File
# ==============================================================================
def test_missing_database_returns_safe_defaults(tmp_path: Path):
    missing_path = tmp_path / "non_existent_db.db"

    kpis = get_kpis(missing_path)
    assert kpis["active_bookings"] == 0
    assert kpis["total_interactions"] == 0
    assert kpis["voice_share_pct"] == 0.0
    assert kpis["text_share_pct"] == 0.0
    assert kpis["escalation_rate_pct"] == 0.0
    assert kpis["blocked_security_events"] == 0

    services = get_bookings_by_service(missing_path)
    assert isinstance(services, dict)
    assert all(count == 0 for count in services.values())

    channels = get_channel_breakdown(missing_path)
    assert channels == {"voice": 0, "text": 0}

    apts = get_filtered_appointments(missing_path)
    assert apts == []

    logs = get_recent_call_logs(missing_path)
    assert logs == []

    sec = get_recent_security_events(missing_path)
    assert sec == []

    # New helpers on missing DB
    assert get_total_appointments(missing_path) == 0
    assert get_escalation_count(missing_path) == 0
    assert get_blocked_attacks_count(missing_path) == 0
    assert get_security_event_breakdown(missing_path) == {}
    assert get_bookings_per_day(missing_path) == {}


# ==============================================================================
# 2. Empty Database Tables
# ==============================================================================
def test_empty_database_returns_safe_defaults(empty_db: str):
    kpis = get_kpis(empty_db)
    assert kpis["active_bookings"] == 0
    assert kpis["total_interactions"] == 0
    assert kpis["voice_share_pct"] == 0.0
    assert kpis["text_share_pct"] == 0.0
    assert kpis["escalation_rate_pct"] == 0.0
    assert kpis["blocked_security_events"] == 0

    services = get_bookings_by_service(empty_db)
    assert all(count == 0 for count in services.values())

    channels = get_channel_breakdown(empty_db)
    assert channels == {"voice": 0, "text": 0}

    apts = get_filtered_appointments(empty_db)
    assert apts == []

    logs = get_recent_call_logs(empty_db)
    assert logs == []

    sec = get_recent_security_events(empty_db)
    assert sec == []

    # New helpers on empty DB
    assert get_total_appointments(empty_db) == 0
    assert get_escalation_count(empty_db) == 0
    assert get_blocked_attacks_count(empty_db) == 0
    assert get_security_event_breakdown(empty_db) == {}
    assert get_bookings_per_day(empty_db) == {}


# ==============================================================================
# 3. Populated Database KPI & Aggregation Queries
# ==============================================================================
def test_populated_database_kpis(populated_db: str):
    kpis = get_kpis(populated_db)
    # Active bookings: Alice (booked), Bob (booked), David (booked) = 3
    assert kpis["active_bookings"] == 3
    # Total interactions: 2 voice + 1 text = 3
    assert kpis["total_interactions"] == 3
    # Voice share: 2/3 = 66.7%
    assert kpis["voice_share_pct"] == 66.7
    # Text share: 1/3 = 33.3%
    assert kpis["text_share_pct"] == 33.3
    # Escalation rate: 1 escalated out of 3 = 33.3%
    assert kpis["escalation_rate_pct"] == 33.3
    # Blocked security events: 2
    assert kpis["blocked_security_events"] == 2


def test_bookings_by_service(populated_db: str):
    by_svc = get_bookings_by_service(populated_db)
    assert by_svc["Custom AI Solutions"] >= 1
    assert by_svc["RAG Systems"] >= 1
    assert by_svc["Full-Stack Web Dev"] >= 1
    assert by_svc["Workflow Automation"] >= 1


def test_channel_breakdown(populated_db: str):
    channels = get_channel_breakdown(populated_db)
    assert channels["voice"] == 2
    assert channels["text"] == 1


# ==============================================================================
# 4. Filtered Appointments (Status & Date Filters, AM/PM Format, Masking)
# ==============================================================================
def test_filtered_appointments_status_and_pii_masking(populated_db: str):
    # 'all' status: should return 4 appointments
    all_apts = get_filtered_appointments(populated_db, status="all")
    assert len(all_apts) == 4

    # Verify PII masking on every record (never raw)
    for apt in all_apts:
        phone = apt["customer_phone"]
        email = apt["customer_email"]
        assert "03001234567" not in phone
        assert "alice@example.com" not in email
        assert "bob@corp.com" not in email
        assert "XXXX" in phone or "***" in phone
        assert "***" in email

    # 'booked' status: Alice, Bob, David = 3
    booked_apts = get_filtered_appointments(populated_db, status="booked")
    assert len(booked_apts) == 3
    assert all(a["status"] == "booked" for a in booked_apts)

    # 'canceled' status: Charlie = 1
    canceled_apts = get_filtered_appointments(populated_db, status="canceled")
    assert len(canceled_apts) == 1
    assert canceled_apts[0]["customer_name"] == "Charlie Brown"
    assert canceled_apts[0]["status"] == "canceled"

    # 'moved' status: David (rescheduled_from='APT-ORIG1') = 1
    moved_apts = get_filtered_appointments(populated_db, status="moved")
    assert len(moved_apts) == 1
    assert moved_apts[0]["reference_code"] == "APT-MOVED1"
    assert moved_apts[0]["rescheduled_from"] == "APT-ORIG1"


def test_filtered_appointments_time_format_12h(populated_db: str):
    apts = get_filtered_appointments(populated_db, status="all")
    # Verify 12-hour AM/PM formatting
    time_slots = [a["time_slot"] for a in apts]
    assert "10:00 AM" in time_slots
    assert "2:30 PM" in time_slots
    assert "11:00 AM" in time_slots
    assert "4:00 PM" in time_slots


def test_filtered_appointments_date_range(populated_db: str):
    # Date filtering between 2026-12-10 and 2026-12-11
    apts_range = get_filtered_appointments(
        populated_db,
        status="all",
        start_date="2026-12-10",
        end_date="2026-12-11",
    )
    # Alice (12-10), Bob (12-10), Charlie (12-11)
    assert len(apts_range) == 3
    assert all("2026-12-10" <= a["date"] <= "2026-12-11" for a in apts_range)


# ==============================================================================
# 5. Call Logs & Security Events PII Masking
# ==============================================================================
def test_call_logs_and_security_events_pii_masked(populated_db: str):
    logs = get_recent_call_logs(populated_db, limit=10)
    assert len(logs) == 3
    for log in logs:
        assert "03001234567" not in log["transcript"]

    sec = get_recent_security_events(populated_db, limit=10)
    assert len(sec) == 2
    for s in sec:
        assert "test@attacker.com" not in s["detail"]


# ==============================================================================
# 6. format_time_12h Helper
# ==============================================================================
def test_format_time_12h_helper():
    assert format_time_12h("10:00") == "10:00 AM"
    assert format_time_12h("14:30") == "2:30 PM"
    assert format_time_12h("00:00") == "12:00 AM"
    assert format_time_12h("12:00") == "12:00 PM"
    assert format_time_12h("17:30") == "5:30 PM"
    assert format_time_12h("invalid") == "invalid"


# ==============================================================================
# 7. format_timestamp_pkt Helper
# ==============================================================================
def test_format_timestamp_pkt_helper():
    # UTC ISO 8601 string: 10:00 UTC -> 15:00 (3:00 PM) PKT
    res_iso = format_timestamp_pkt("2026-12-10T10:00:00Z")
    assert "2026-12-10" in res_iso
    assert "03:00 PM PKT" in res_iso

    # Standard SQLite string without timezone assumes UTC
    res_sql = format_timestamp_pkt("2026-12-10 10:00:00")
    assert "2026-12-10" in res_sql
    assert "03:00 PM PKT" in res_sql

    # Empty / None handling
    assert format_timestamp_pkt("") == ""
    assert format_timestamp_pkt(None) == ""


# ==============================================================================
# 8. New Read-Only Query Helpers on Populated Data
# ==============================================================================
def test_new_helpers_populated_db(populated_db: str):
    # Total appointments: Alice, Bob, Charlie, David = 4
    total = get_total_appointments(populated_db)
    assert total == 4

    # Escalations: sess-voice-2 was escalated (escalated=1) = 1
    escalated = get_escalation_count(populated_db)
    assert escalated == 1

    # Blocked prompt injection attacks: 1 (sess-sec-1)
    blocked_attacks = get_blocked_attacks_count(populated_db)
    assert blocked_attacks == 1

    # Security event breakdown: {"prompt_injection": 1, "rate_limited": 1}
    breakdown = get_security_event_breakdown(populated_db)
    assert breakdown.get("prompt_injection") == 1
    assert breakdown.get("rate_limited") == 1

    # Bookings per day: 2026-12-10: 2, 2026-12-11: 1, 2026-12-12: 1
    per_day = get_bookings_per_day(populated_db)
    assert per_day["2026-12-10"] == 2
    assert per_day["2026-12-11"] == 1
    assert per_day["2026-12-12"] == 1


# ==============================================================================
# 9. Table Queries PKT Timestamps and Limit
# ==============================================================================
def test_table_queries_pkt_and_limit(populated_db: str):
    apts = get_filtered_appointments(populated_db, limit=2)
    assert len(apts) <= 2
    assert all("PKT" in a["created_at"] for a in apts)

    logs = get_recent_call_logs(populated_db, limit=2)
    assert len(logs) <= 2
    assert all("PKT" in l["created_at"] for l in logs)

    sec = get_recent_security_events(populated_db, limit=2)
    assert len(sec) <= 2
    assert all("PKT" in s["created_at"] for s in sec)
