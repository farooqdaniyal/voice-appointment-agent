"""
Unit & Concurrency Tests for Core Booking Business Logic & Tools
Validates:
1. check_available_slots: 16 slots for future date, filters past slots for today, rejects past dates.
2. book_appointment: succeeds with APT-XXXXXX (no O/0/I/1), masks PII, rejects invalid service/phone/slot.
3. cancel_appointment: exact generic mismatch message when ref or contact wrong, succeeds when matching.
4. reschedule_appointment: atomic move, sets rescheduled_from, rolls back if target slot occupied.
5. Concurrency (ThreadPoolExecutor):
   - 20 threads book same slot -> strictly 1 succeeds, 19 fail gracefully, exactly 1 'booked' row in DB.
   - 20 threads book 20 different slots -> all 20 succeed with zero 'database is locked' errors.
"""

import concurrent.futures
from datetime import datetime, timedelta
from pathlib import Path
import pytest

from app.database import (
    REF_CODE_ALPHABET,
    get_appointment_by_ref,
    get_db,
    init_db,
)
from app.tools import (
    DAILY_SLOTS,
    GENERIC_MISMATCH_MSG,
    VALID_SERVICES,
    book_appointment,
    cancel_appointment,
    check_available_slots,
    get_now_pkt,
    mask_email,
    mask_phone,
    reschedule_appointment,
)


@pytest.fixture
def temp_db(tmp_path: Path, monkeypatch):
    """
    Provides an isolated temporary database for testing.
    Monkeypatches DB_PATH so tests never interact with appointments.db.
    """
    db_file = tmp_path / "test_isolated_tools.db"
    init_db(db_file)
    monkeypatch.setenv("DB_PATH", str(db_file))
    return str(db_file)


# ==============================================================================
# 1. check_available_slots Tests
# ==============================================================================
def test_check_available_slots_future_date_returns_16_slots(temp_db):
    """Future dates must return all 16 slots (10:00 to 17:30)."""
    future_date = (get_now_pkt() + timedelta(days=7)).strftime("%Y-%m-%d")
    res = check_available_slots(future_date, db_path=temp_db)

    assert res["success"] is True
    assert res["data"]["date"] == future_date
    assert res["data"]["total_available"] == 16
    assert res["data"]["available_slots"] == DAILY_SLOTS


def test_check_available_slots_rejects_past_date(temp_db):
    """Past dates must be rejected with an appropriate error."""
    past_date = (get_now_pkt() - timedelta(days=1)).strftime("%Y-%m-%d")
    res = check_available_slots(past_date, db_path=temp_db)

    assert res["success"] is False
    assert "past date" in res["message"].lower()
    assert res["data"] is None


def test_check_available_slots_filters_past_time_for_today(temp_db, monkeypatch):
    """For today's date in PKT, slots that have already passed must be excluded (clock frozen to 14:15 PKT)."""
    from app.tools import PKT_ZONE
    frozen_now = datetime(2026, 12, 1, 14, 15, tzinfo=PKT_ZONE)
    monkeypatch.setattr("app.tools.get_now_pkt", lambda: frozen_now)

    today_str = "2026-12-01"
    res = check_available_slots(today_str, db_path=temp_db)
    assert res["success"] is True

    # At 14:15 PKT, slots 10:00 through 14:00 are passed; remaining are 14:30 through 17:30 (7 slots)
    expected_slots = ["14:30", "15:00", "15:30", "16:00", "16:30", "17:00", "17:30"]
    assert res["data"]["available_slots"] == expected_slots
    assert res["data"]["total_available"] == 7
    for slot in res["data"]["available_slots"]:
        assert slot > "14:15"


def test_check_available_slots_excludes_booked_slots(temp_db):
    """Booked slots must not appear in available slots."""
    future_date = (get_now_pkt() + timedelta(days=5)).strftime("%Y-%m-%d")
    
    # Book 10:00 and 14:30
    b1 = book_appointment(
        customer_name="Alice",
        customer_phone="03001234567",
        customer_email="alice@example.com",
        service_type="RAG Systems",
        date=future_date,
        time_slot="10:00",
        db_path=temp_db,
    )
    b2 = book_appointment(
        customer_name="Bob",
        customer_phone="03009876543",
        customer_email="bob@example.com",
        service_type="Custom AI Solutions",
        date=future_date,
        time_slot="14:30",
        db_path=temp_db,
    )
    assert b1["success"] is True
    assert b2["success"] is True

    res = check_available_slots(future_date, db_path=temp_db)
    assert res["success"] is True
    assert res["data"]["total_available"] == 14
    assert "10:00" not in res["data"]["available_slots"]
    assert "14:30" not in res["data"]["available_slots"]


# ==============================================================================
# 2. book_appointment, PII Masking, & Validation Tests
# ==============================================================================
def test_book_appointment_success_and_reference_code_format(temp_db):
    """
    Successful booking must return APT-XXXXXX with valid characters
    (no O, 0, I, 1) and correctly masked PII.
    """
    future_date = (get_now_pkt() + timedelta(days=10)).strftime("%Y-%m-%d")
    res = book_appointment(
        customer_name="John Alexander Doe",
        customer_phone="03001234567",
        customer_email="john.doe@example.com",
        service_type="Full-Stack Web Dev",
        date=future_date,
        time_slot="11:30",
        db_path=temp_db,
    )

    assert res["success"] is True
    data = res["data"]
    ref = data["reference_code"]
    assert ref.startswith("APT-")

    suffix = ref.split("-")[1]
    assert len(suffix) == 6
    # Verify no ambiguous characters exist
    assert all(c in REF_CODE_ALPHABET for c in suffix)
    assert not any(c in "O0I1" for c in suffix)

    # Verify PII masking
    assert data["customer_phone_masked"] == "0300-XXXXXXX"
    assert data["customer_email_masked"] == "j***@example.com"
    assert data["status"] == "booked"


def test_pii_masking_helpers():
    """Verify mask_phone and mask_email helper functions."""
    assert mask_phone("03001234567") == "0300-XXXXXXX"
    assert mask_phone("+92-300-1234567") == "0300-XXXXXXX"
    assert mask_phone("+923001234567") == "0300-XXXXXXX"
    assert mask_email("alice@gmail.com") == "a***@gmail.com"
    assert mask_email("info@corporate.org") == "i***@corporate.org"


def test_book_appointment_validations(temp_db):
    """Verify input validation rejections."""
    future_date = (get_now_pkt() + timedelta(days=3)).strftime("%Y-%m-%d")

    # 1. Invalid Service Type
    res1 = book_appointment(
        customer_name="Test",
        customer_phone="03001234567",
        customer_email="test@test.com",
        service_type="Invalid Service Name",
        date=future_date,
        time_slot="10:00",
        db_path=temp_db,
    )
    assert res1["success"] is False
    assert "invalid service type" in res1["message"].lower()

    # 2. Invalid Phone (too short)
    res2 = book_appointment(
        customer_name="Test",
        customer_phone="12345",  # Under 7 digits
        customer_email="test@test.com",
        service_type="Custom AI Solutions",
        date=future_date,
        time_slot="10:00",
        db_path=temp_db,
    )
    assert res2["success"] is False
    assert "phone" in res2["message"].lower()

    # 3. Invalid Time Slot
    res3 = book_appointment(
        customer_name="Test",
        customer_phone="03001234567",
        customer_email="test@test.com",
        service_type="Workflow Automation",
        date=future_date,
        time_slot="09:00",  # Outside 10:00 - 17:30
        db_path=temp_db,
    )
    assert res3["success"] is False
    assert "invalid time slot" in res3["message"].lower()

    # 4. Invalid Email
    res4 = book_appointment(
        customer_name="Test",
        customer_phone="03001234567",
        customer_email="not-an-email",
        service_type="Workflow Automation",
        date=future_date,
        time_slot="10:00",
        db_path=temp_db,
    )
    assert res4["success"] is False
    assert "email" in res4["message"].lower()

    # 5. Name exceeds 100 characters
    res5 = book_appointment(
        customer_name="A" * 105,
        customer_phone="03001234567",
        customer_email="test@test.com",
        service_type="Custom AI Solutions",
        date=future_date,
        time_slot="10:00",
        db_path=temp_db,
    )
    assert res5["success"] is False
    assert "100 characters" in res5["message"]

    # 6. Phone exceeds 20 characters
    res6 = book_appointment(
        customer_name="Test User",
        customer_phone="0" * 25,
        customer_email="test@test.com",
        service_type="Custom AI Solutions",
        date=future_date,
        time_slot="10:00",
        db_path=temp_db,
    )
    assert res6["success"] is False
    assert "20 characters" in res6["message"]

    # 7. Email exceeds 254 characters
    res7 = book_appointment(
        customer_name="Test User",
        customer_phone="03001234567",
        customer_email="a" * 250 + "@example.com",
        service_type="Custom AI Solutions",
        date=future_date,
        time_slot="10:00",
        db_path=temp_db,
    )
    assert res7["success"] is False
    assert "254 characters" in res7["message"]


# ==============================================================================
# 3. cancel_appointment Tests
# ==============================================================================
def test_cancel_appointment_enumeration_safe_verification(temp_db):
    """
    cancel_appointment must return exact generic mismatch message when either
    reference_code or contact is wrong, and succeed only when both match.
    """
    future_date = (get_now_pkt() + timedelta(days=4)).strftime("%Y-%m-%d")
    book_res = book_appointment(
        customer_name="Sarah Connor",
        customer_phone="03001112233",
        customer_email="sarah@resistance.org",
        service_type="Custom AI Solutions",
        date=future_date,
        time_slot="12:00",
        db_path=temp_db,
    )
    assert book_res["success"] is True
    ref = book_res["data"]["reference_code"]

    # 1. Non-existent reference code + valid contact
    res_fake_ref = cancel_appointment("APT-FAKE99", "03001112233", db_path=temp_db)
    assert res_fake_ref["success"] is False
    assert res_fake_ref["message"] == GENERIC_MISMATCH_MSG

    # 2. Valid reference code + wrong contact phone
    res_wrong_phone = cancel_appointment(ref, "03009998877", db_path=temp_db)
    assert res_wrong_phone["success"] is False
    assert res_wrong_phone["message"] == GENERIC_MISMATCH_MSG

    # 3. Valid reference code + wrong contact email
    res_wrong_email = cancel_appointment(ref, "wrong@email.com", db_path=temp_db)
    assert res_wrong_email["success"] is False
    assert res_wrong_email["message"] == GENERIC_MISMATCH_MSG

    # 4. Valid reference code + matching phone (with formatting variations)
    res_valid_cancel = cancel_appointment(ref, "+92-300-111-2233", db_path=temp_db)
    assert res_valid_cancel["success"] is True
    assert res_valid_cancel["data"]["status"] == "canceled"

    # 5. Attempting to cancel an already canceled appointment must return generic mismatch
    res_re_cancel = cancel_appointment(ref, "sarah@resistance.org", db_path=temp_db)
    assert res_re_cancel["success"] is False
    assert res_re_cancel["message"] == GENERIC_MISMATCH_MSG


# ==============================================================================
# 4. reschedule_appointment Tests
# ==============================================================================
def test_reschedule_appointment_atomic_and_rollback(temp_db):
    """
    Atomically reschedules appointment and preserves data on conflict rollback.
    """
    date1 = (get_now_pkt() + timedelta(days=6)).strftime("%Y-%m-%d")
    date2 = (get_now_pkt() + timedelta(days=7)).strftime("%Y-%m-%d")

    # 1. Initial appointment
    b1 = book_appointment(
        customer_name="Bruce Wayne",
        customer_phone="03009991111",
        customer_email="bruce@waynecorp.com",
        service_type="Custom AI Solutions",
        date=date1,
        time_slot="10:00",
        db_path=temp_db,
    )
    ref1 = b1["data"]["reference_code"]

    # 2. Book a conflicting appointment for another customer on date2 at 14:00
    book_appointment(
        customer_name="Clark Kent",
        customer_phone="03008882222",
        customer_email="clark@dailyplanet.com",
        service_type="RAG Systems",
        date=date2,
        time_slot="14:00",
        db_path=temp_db,
    )

    # 3. Try to reschedule Bruce to the already booked slot -> must fail & rollback
    res_fail = reschedule_appointment(
        reference_code=ref1,
        verification_contact="bruce@waynecorp.com",
        new_date=date2,
        new_time_slot="14:00",
        db_path=temp_db,
    )
    assert res_fail["success"] is False
    assert "already booked" in res_fail["message"].lower()

    # Crucial rollback check: original appointment ref1 MUST still be 'booked'
    orig_check = get_appointment_by_ref(ref1, db_path=temp_db)
    assert orig_check["status"] == "booked"
    assert orig_check["date"] == date1
    assert orig_check["time_slot"] == "10:00"

    # 4. Now reschedule Bruce to an available slot on date2 at 15:30 -> must succeed
    res_success = reschedule_appointment(
        reference_code=ref1,
        verification_contact="03009991111",
        new_date=date2,
        new_time_slot="15:30",
        db_path=temp_db,
    )
    assert res_success["success"] is True
    ref2 = res_success["data"]["new_reference_code"]
    assert res_success["data"]["rescheduled_from"] == ref1
    assert res_success["data"]["date"] == date2
    assert res_success["data"]["time_slot"] == "15:30"

    # Verify old appointment is now canceled and slot on date1 is freed
    old_row = get_appointment_by_ref(ref1, db_path=temp_db)
    assert old_row["status"] == "canceled"

    # Free slot test
    slots_d1 = check_available_slots(date1, db_path=temp_db)
    assert "10:00" in slots_d1["data"]["available_slots"]


# ==============================================================================
# 5. Concurrency Tests (ThreadPoolExecutor)
# ==============================================================================
def test_concurrency_same_slot_strictly_single_winner(temp_db):
    """
    Requirement 5a:
    20 concurrent threads attempt to book the exact same date + time_slot.
    Strictly 1 must succeed, 19 must fail gracefully with 'already booked',
    and only 1 'booked' row must exist in the database.
    """
    target_date = (get_now_pkt() + timedelta(days=12)).strftime("%Y-%m-%d")
    target_slot = "14:00"

    def attempt_booking(worker_id: int):
        return book_appointment(
            customer_name=f"Concurrent Client {worker_id}",
            customer_phone=f"+9230012345{worker_id:02d}",
            customer_email=f"client{worker_id}@concurrency.test",
            service_type="Custom AI Solutions",
            date=target_date,
            time_slot=target_slot,
            db_path=temp_db,
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=20) as executor:
        futures = [executor.submit(attempt_booking, i) for i in range(20)]
        results = [f.result() for f in concurrent.futures.as_completed(futures)]

    successes = [r for r in results if r["success"] is True]
    failures = [r for r in results if r["success"] is False]

    assert len(successes) == 1, f"Expected strictly 1 booking success, got {len(successes)}"
    assert len(failures) == 19, f"Expected 19 booking failures, got {len(failures)}"

    for failure in failures:
        assert "already booked" in failure["message"].lower()

    # Query DB to ensure only 1 active booking exists for that slot
    with get_db(db_path=temp_db) as conn:
        rows = conn.execute(
            """
            SELECT * FROM appointments 
            WHERE date = ? AND time_slot = ? AND status = 'booked'
            """,
            (target_date, target_slot),
        ).fetchall()
        assert len(rows) == 1
        assert rows[0]["reference_code"] == successes[0]["data"]["reference_code"]


def test_concurrency_different_slots_all_20_succeed(temp_db):
    """
    Requirement 5b:
    20 concurrent threads book 20 different slots.
    All 20 must succeed with zero 'database is locked' errors under BEGIN IMMEDIATE.
    """
    target_date_1 = (get_now_pkt() + timedelta(days=14)).strftime("%Y-%m-%d")
    target_date_2 = (get_now_pkt() + timedelta(days=15)).strftime("%Y-%m-%d")

    # Form 20 distinct (date, time_slot) pairs
    distinct_slots = [
        (target_date_1, DAILY_SLOTS[i]) for i in range(16)
    ] + [
        (target_date_2, DAILY_SLOTS[i]) for i in range(4)
    ]
    assert len(distinct_slots) == 20

    def attempt_distinct_booking(args):
        worker_id, (date_val, slot_val) = args
        return book_appointment(
            customer_name=f"Distinct Worker {worker_id}",
            customer_phone=f"+9231198765{worker_id:02d}",
            customer_email=f"distinct{worker_id}@concurrency.test",
            service_type="Workflow Automation",
            date=date_val,
            time_slot=slot_val,
            db_path=temp_db,
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=20) as executor:
        futures = [executor.submit(attempt_distinct_booking, (i, distinct_slots[i])) for i in range(20)]
        results = [f.result() for f in concurrent.futures.as_completed(futures)]

    successes = [r for r in results if r["success"] is True]
    failed = [r for r in results if r["success"] is False]

    assert len(successes) == 20, (
        f"Expected all 20 bookings to succeed, but {len(failed)} failed. "
        f"Errors: {[f['message'] for f in failed]}"
    )

    # Verify 20 rows are recorded in the database
    with get_db(db_path=temp_db) as conn:
        count = conn.execute(
            """
            SELECT COUNT(*) FROM appointments 
            WHERE status = 'booked' AND (date = ? OR date = ?)
            """,
            (target_date_1, target_date_2),
        ).fetchone()[0]
        assert count == 20
