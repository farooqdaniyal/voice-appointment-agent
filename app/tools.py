"""
Core Booking Business Logic & Tool Definitions
Enterprise Voice & Text-Controlled AI Appointment & Support Agent

Features:
- Pure, deterministic tools returning structured responses: `{"success": bool, "message": str, "data": Any}`.
- Never raises uncaught exceptions for user validation errors.
- Strict working hours: 10:00 to 17:30 PKT (Asia/Karachi) in 30-minute slots (16 slots daily).
- Date and time validation against PKT current time; rejects past dates and expired slots today.
- Normalized phone (7-15 digits) and regex email validation.
- PII masking helpers for secure logging and display (`mask_phone`, `mask_email`).
- Enumeration-safe contact verification for cancel & reschedule actions.
- Atomic rescheduling with rollback protection under `BEGIN IMMEDIATE`.
- OpenAI/Groq-compatible JSON tool schemas (`BOOKING_TOOLS_SCHEMA`).
"""

import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

# Timezone resolution: Asia/Karachi (PKT, UTC+5)
try:
    from zoneinfo import ZoneInfo
    PKT_ZONE = ZoneInfo("Asia/Karachi")
except Exception:
    from datetime import timedelta
    PKT_ZONE = timezone(timedelta(hours=5), name="PKT")

from app.database import (
    DoubleBookingError,
    generate_reference_code,
    get_db,
    get_utc_now,
)

# ==============================================================================
# Domain Constants
# ==============================================================================
VALID_SERVICES = (
    "Custom AI Solutions",
    "RAG Systems",
    "Agentic Workflows",
    "Full-Stack Web Dev",
    "Workflow Automation",
)

# 16 daily 30-minute appointment slots from 10:00 to 17:30
DAILY_SLOTS: List[str] = [
    "10:00", "10:30",
    "11:00", "11:30",
    "12:00", "12:30",
    "13:00", "13:30",
    "14:00", "14:30",
    "15:00", "15:30",
    "16:00", "16:30",
    "17:00", "17:30",
]

# Generic security error message to prevent enumeration attacks
GENERIC_MISMATCH_MSG = "The details provided do not match our records"

EMAIL_REGEX = re.compile(r"^[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+$")


# ==============================================================================
# Time & Validation Helpers
# ==============================================================================
def get_now_pkt() -> datetime:
    """Return the current datetime localized to Asia/Karachi (PKT)."""
    return datetime.now(PKT_ZONE)


def normalize_phone(phone: str) -> str:
    """
    Normalize phone number by stripping spaces, dashes, parentheses, dots,
    and leading '+' characters.
    """
    if not phone:
        return ""
    clean = re.sub(r"[\s\-\(\)\.]", "", str(phone).strip())
    return clean.lstrip("+")


def phones_match(p1: str, p2: str) -> bool:
    """
    Compare two phone numbers accommodating national and international formats
    (e.g., 03001234567 vs +92-300-1234567).
    """
    c1 = normalize_phone(p1)
    c2 = normalize_phone(p2)
    if not c1 or not c2:
        return False
    if c1 == c2:
        return True
    
    # Handle Pakistan country code 92 vs leading 0 (e.g. 923001234567 vs 03001234567)
    if c1.startswith("92") and len(c1) == 12 and c2.startswith("0") and len(c2) == 11:
        return c1[2:] == c2[1:]
    if c2.startswith("92") and len(c2) == 12 and c1.startswith("0") and len(c1) == 11:
        return c2[2:] == c1[1:]
    
    # Check if last 10 digits match when length >= 10
    if len(c1) >= 10 and len(c2) >= 10:
        return c1[-10:] == c2[-10:]
    return False


def mask_phone(phone: str) -> str:
    """
    Mask phone number for safe display/logging.
    Example: '03001234567' -> '0300-XXXXXXX'
             '+92-300-1234567' -> '0300-XXXXXXX'
    """
    if not phone:
        return "***"
    raw = str(phone).strip()
    clean = re.sub(r"[\s\-\(\)\.]", "", raw)
    
    # Normalize Pakistani numbers starting with +92 or 92 to 0XXX-XXXXXXX
    if clean.startswith("+92") and len(clean) >= 6:
        national = "0" + clean[3:]
        prefix = national[:4]
        masked = "X" * (len(national) - 4)
        return f"{prefix}-{masked}"
    elif clean.startswith("92") and len(clean) >= 5 and not raw.startswith("+"):
        national = "0" + clean[2:]
        prefix = national[:4]
        masked = "X" * (len(national) - 4)
        return f"{prefix}-{masked}"

    # General standard formatting
    digits_only = clean.lstrip("+")
    if len(digits_only) < 4:
        return "***"
    prefix = digits_only[:4]
    masked = "X" * (len(digits_only) - 4)
    has_plus = clean.startswith("+")
    return f"{'+' if has_plus else ''}{prefix}-{masked}"


def mask_email(email: str) -> str:
    """
    Mask email address for safe display/logging.
    Example: 'alice@gmail.com' -> 'a***@gmail.com'
    """
    if not email or "@" not in email:
        return "***"
    parts = email.strip().split("@", 1)
    username, domain = parts[0], parts[1]
    if not username:
        return f"***@{domain}"
    return f"{username[0]}***@{domain}"


def is_valid_email(email: str) -> bool:
    """Verify email against standard regex."""
    if not email or not isinstance(email, str):
        return False
    return bool(EMAIL_REGEX.match(email.strip()))


def is_valid_phone(phone: str) -> bool:
    """Verify phone contains between 7 and 15 digits."""
    clean = normalize_phone(phone)
    return clean.isdigit() and (7 <= len(clean) <= 15)


def parse_and_validate_date(date_str: str) -> Union[datetime, str]:
    """
    Parse YYYY-MM-DD date and validate against PKT current date.
    Returns datetime object on success or error message string on failure.
    """
    if not date_str or not isinstance(date_str, str):
        return "Date string is required."
    try:
        parsed_date = datetime.strptime(date_str.strip(), "%Y-%m-%d")
    except ValueError:
        return "Invalid date format. Expected YYYY-MM-DD."

    now_pkt = get_now_pkt()
    if parsed_date.date() < now_pkt.date():
        return "Cannot check or book slots for a past date."

    return parsed_date


# ==============================================================================
# Core Booking Tools
# ==============================================================================
def check_available_slots(date: str, db_path: Optional[Union[str, Path]] = None) -> Dict[str, Any]:
    """
    Check available 30-minute appointment slots for a given date (10:00 to 17:30 PKT).
    
    Filters:
    - Rejects invalid date format or past dates.
    - If date is today in PKT, filters out slots that have already passed.
    - Queries SQLite for active ('booked') slots and returns only unbooked slots.
    """
    date_val = parse_and_validate_date(date)
    if isinstance(date_val, str):
        return {"success": False, "message": date_val, "data": None}

    clean_date = date.strip()
    now_pkt = get_now_pkt()
    is_today = (date_val.date() == now_pkt.date())
    current_time_str = now_pkt.strftime("%H:%M")

    # Fetch currently booked active slots
    with get_db(db_path=db_path) as conn:
        rows = conn.execute(
            """
            SELECT time_slot FROM appointments 
            WHERE date = ? AND status = 'booked'
            """,
            (clean_date,),
        ).fetchall()
        booked_slots = {row["time_slot"] for row in rows}

    # Filter out booked slots, and past slots if booking for today
    available_slots: List[str] = []
    for slot in DAILY_SLOTS:
        if slot in booked_slots:
            continue
        if is_today and slot <= current_time_str:
            continue
        available_slots.append(slot)

    weekday_name = date_val.strftime("%A")
    formatted_date = f"{weekday_name}, {clean_date}"

    return {
        "success": True,
        "message": f"Found {len(available_slots)} available slot(s) for {formatted_date}.",
        "data": {
            "date": clean_date,
            "weekday": weekday_name,
            "formatted_date": formatted_date,
            "available_slots": available_slots,
            "total_available": len(available_slots),
        },
    }


def book_appointment(
    customer_name: str,
    customer_phone: str,
    customer_email: str,
    service_type: str,
    date: str,
    time_slot: str,
    rescheduled_from: Optional[str] = None,
    db_path: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """
    Book a new appointment with strict double-booking protection and validation.
    
    Concurrency Protection:
    - Uses `with get_db(write=True)` which issues `BEGIN IMMEDIATE;`.
    - Guarantees serialized slot locking and avoids "database is locked" deadlocks.
    - Catches sqlite3.IntegrityError / DoubleBookingError gracefully on slot collision.
    """
    # 1. Input Validation
    if not customer_name or not customer_name.strip():
        return {"success": False, "message": "Customer name is required.", "data": None}

    clean_name = customer_name.strip()
    if len(clean_name) > 100:
        return {
            "success": False,
            "message": "Customer name exceeds maximum allowed length of 100 characters.",
            "data": None,
        }

    clean_service = service_type.strip() if service_type else ""

    if clean_service not in VALID_SERVICES:
        return {
            "success": False,
            "message": f"Invalid service type '{service_type}'. Must be one of: {', '.join(VALID_SERVICES)}.",
            "data": None,
        }

    raw_phone = customer_phone.strip() if customer_phone else ""
    if len(raw_phone) > 20 or not is_valid_phone(raw_phone):
        return {
            "success": False,
            "message": "Invalid phone number. Must contain 7 to 15 digits (max 20 characters).",
            "data": None,
        }

    raw_email = customer_email.strip() if customer_email else ""
    if len(raw_email) > 254 or not is_valid_email(raw_email):
        return {
            "success": False,
            "message": "Invalid email address format (max 254 characters).",
            "data": None,
        }

    date_val = parse_and_validate_date(date)
    if isinstance(date_val, str):
        return {"success": False, "message": date_val, "data": None}

    clean_date = date.strip()
    clean_slot = time_slot.strip() if time_slot else ""

    if clean_slot not in DAILY_SLOTS:
        return {
            "success": False,
            "message": f"Invalid time slot '{time_slot}'. Available slots are between 10:00 and 17:30 in 30-minute intervals.",
            "data": None,
        }

    now_pkt = get_now_pkt()
    if date_val.date() == now_pkt.date() and clean_slot <= now_pkt.strftime("%H:%M"):
        return {
            "success": False,
            "message": f"Time slot {clean_slot} has already passed for today.",
            "data": None,
        }

    # 2. Database Insertion under BEGIN IMMEDIATE
    try:
        with get_db(db_path=db_path, write=True) as conn:
            ref_code = generate_reference_code(conn)
            created_at = get_utc_now()
            cursor = conn.execute(
                """
                INSERT INTO appointments (
                    reference_code,
                    customer_name,
                    customer_phone,
                    customer_email,
                    service_type,
                    date,
                    time_slot,
                    status,
                    rescheduled_from,
                    created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'booked', ?, ?)
                """,
                (
                    ref_code,
                    clean_name,
                    customer_phone.strip(),
                    customer_email.strip().lower(),
                    clean_service,
                    clean_date,
                    clean_slot,
                    rescheduled_from,
                    created_at,
                ),
            )
            row_id = cursor.lastrowid
            row = conn.execute("SELECT * FROM appointments WHERE id = ?", (row_id,)).fetchone()

            weekday_name = date_val.strftime("%A")
            formatted_date = f"{weekday_name}, {clean_date}"

            return {
                "success": True,
                "message": f"Appointment successfully booked for {formatted_date} at {clean_slot} with reference {ref_code}.",
                "data": {
                    "id": row["id"],
                    "reference_code": ref_code,
                    "customer_name": row["customer_name"],
                    "customer_phone_masked": mask_phone(row["customer_phone"]),
                    "customer_email_masked": mask_email(row["customer_email"]),
                    "service_type": row["service_type"],
                    "date": row["date"],
                    "weekday": weekday_name,
                    "formatted_date": formatted_date,
                    "time_slot": row["time_slot"],
                    "status": row["status"],
                    "rescheduled_from": row["rescheduled_from"],
                    "created_at": row["created_at"],
                },
            }
    except (sqlite3.IntegrityError, DoubleBookingError):
        weekday_name = date_val.strftime("%A")
        return {
            "success": False,
            "message": f"Slot {weekday_name}, {clean_date} at {clean_slot} is already booked. Please choose another time.",
            "data": None,
        }
    except Exception as exc:
        return {
            "success": False,
            "message": f"Booking failed due to an unexpected database error: {str(exc)}",
            "data": None,
        }


def cancel_appointment(
    reference_code: str,
    verification_contact: str,
    db_path: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """
    Cancel an existing appointment by reference code with enumeration-safe verification.
    
    Security & Anti-Enumeration:
    - If reference_code does not exist or status is not 'booked', returns GENERIC_MISMATCH_MSG.
    - If verification_contact does not match the customer's phone or email, returns GENERIC_MISMATCH_MSG.
    - Prevents attackers from probing which reference codes are valid.
    """
    if not reference_code or not verification_contact:
        return {"success": False, "message": GENERIC_MISMATCH_MSG, "data": None}

    clean_ref = reference_code.strip().upper()
    contact_input = verification_contact.strip()
    norm_contact_email = contact_input.lower()

    try:
        with get_db(db_path=db_path, write=True) as conn:
            row = conn.execute(
                """
                SELECT * FROM appointments 
                WHERE reference_code = ? AND status = 'booked'
                """,
                (clean_ref,),
            ).fetchone()

            if not row:
                return {"success": False, "message": GENERIC_MISMATCH_MSG, "data": None}

            phone_matches = phones_match(contact_input, row["customer_phone"])
            email_matches = bool(norm_contact_email == row["customer_email"].strip().lower())

            if not (phone_matches or email_matches):
                return {"success": False, "message": GENERIC_MISMATCH_MSG, "data": None}

            conn.execute(
                "UPDATE appointments SET status = 'canceled' WHERE id = ?",
                (row["id"],),
            )

            return {
                "success": True,
                "message": f"Appointment {clean_ref} has been successfully canceled.",
                "data": {
                    "reference_code": clean_ref,
                    "status": "canceled",
                    "date": row["date"],
                    "time_slot": row["time_slot"],
                },
            }
    except Exception as exc:
        return {
            "success": False,
            "message": f"Cancellation failed due to an internal error: {str(exc)}",
            "data": None,
        }


def reschedule_appointment(
    reference_code: str,
    verification_contact: str,
    new_date: str,
    new_time_slot: str,
    db_path: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """
    Atomically reschedule an appointment to a new date and time slot.
    
    Transactional Guarantees:
    - Verified under the same enumeration-safe check.
    - Inside a single `BEGIN IMMEDIATE;` transaction:
      1. Validates new slot and checks availability.
      2. Marks old appointment as 'canceled'.
      3. Inserts new appointment with `rescheduled_from = reference_code`.
    - If the target slot is taken or an error occurs, the transaction rolls back
      completely, keeping the original appointment intact.
    """
    if not reference_code or not verification_contact:
        return {"success": False, "message": GENERIC_MISMATCH_MSG, "data": None}

    # Validate target date and slot
    date_val = parse_and_validate_date(new_date)
    if isinstance(date_val, str):
        return {"success": False, "message": date_val, "data": None}

    clean_new_date = new_date.strip()
    clean_new_slot = new_time_slot.strip() if new_time_slot else ""

    if clean_new_slot not in DAILY_SLOTS:
        return {
            "success": False,
            "message": f"Invalid time slot '{new_time_slot}'. Available slots are between 10:00 and 17:30 in 30-minute intervals.",
            "data": None,
        }

    now_pkt = get_now_pkt()
    if date_val.date() == now_pkt.date() and clean_new_slot <= now_pkt.strftime("%H:%M"):
        return {
            "success": False,
            "message": f"Time slot {clean_new_slot} has already passed for today.",
            "data": None,
        }

    clean_ref = reference_code.strip().upper()
    contact_input = verification_contact.strip()
    norm_contact_email = contact_input.lower()

    try:
        with get_db(db_path=db_path, write=True) as conn:
            # 1. Verify existing active booking
            row = conn.execute(
                """
                SELECT * FROM appointments 
                WHERE reference_code = ? AND status = 'booked'
                """,
                (clean_ref,),
            ).fetchone()

            if not row:
                return {"success": False, "message": GENERIC_MISMATCH_MSG, "data": None}

            phone_matches = phones_match(contact_input, row["customer_phone"])
            email_matches = bool(norm_contact_email == row["customer_email"].strip().lower())

            if not (phone_matches or email_matches):
                return {"success": False, "message": GENERIC_MISMATCH_MSG, "data": None}

            # 2. Check if target slot is already occupied
            conflict = conn.execute(
                """
                SELECT id FROM appointments 
                WHERE date = ? AND time_slot = ? AND status = 'booked'
                """,
                (clean_new_date, clean_new_slot),
            ).fetchone()

            if conflict:
                return {
                    "success": False,
                    "message": f"Target slot {clean_new_date} at {clean_new_slot} is already booked.",
                    "data": None,
                }

            # 3. Mark old appointment canceled
            conn.execute(
                "UPDATE appointments SET status = 'canceled' WHERE id = ?",
                (row["id"],),
            )

            # 4. Insert new appointment
            new_ref = generate_reference_code(conn)
            created_at = get_utc_now()
            cursor = conn.execute(
                """
                INSERT INTO appointments (
                    reference_code,
                    customer_name,
                    customer_phone,
                    customer_email,
                    service_type,
                    date,
                    time_slot,
                    status,
                    rescheduled_from,
                    created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'booked', ?, ?)
                """,
                (
                    new_ref,
                    row["customer_name"],
                    row["customer_phone"],
                    row["customer_email"],
                    row["service_type"],
                    clean_new_date,
                    clean_new_slot,
                    clean_ref,
                    created_at,
                ),
            )
            new_id = cursor.lastrowid
            new_row = conn.execute("SELECT * FROM appointments WHERE id = ?", (new_id,)).fetchone()

            weekday_name = date_val.strftime("%A")
            formatted_date = f"{weekday_name}, {clean_new_date}"

            return {
                "success": True,
                "message": f"Appointment successfully rescheduled to {formatted_date} at {clean_new_slot}. New reference code: {new_ref}.",
                "data": {
                    "previous_reference_code": clean_ref,
                    "new_reference_code": new_ref,
                    "customer_name": new_row["customer_name"],
                    "customer_phone_masked": mask_phone(new_row["customer_phone"]),
                    "customer_email_masked": mask_email(new_row["customer_email"]),
                    "service_type": new_row["service_type"],
                    "date": new_row["date"],
                    "weekday": weekday_name,
                    "formatted_date": formatted_date,
                    "time_slot": new_row["time_slot"],
                    "status": new_row["status"],
                    "rescheduled_from": clean_ref,
                    "created_at": new_row["created_at"],
                },
            }
    except (sqlite3.IntegrityError, DoubleBookingError):
        weekday_name = date_val.strftime("%A")
        return {
            "success": False,
            "message": f"Target slot {weekday_name}, {clean_new_date} at {clean_new_slot} is already booked.",
            "data": None,
        }
    except Exception as exc:
        return {
            "success": False,
            "message": f"Rescheduling failed due to an internal error: {str(exc)}",
            "data": None,
        }


# ==============================================================================
# OpenAI / Groq Compatible Tool Schemas
# ==============================================================================
# Note: `rescheduled_from` is intentionally NOT exposed in `book_appointment` schema.
# It is exclusively set internally by `reschedule_appointment`.
BOOKING_TOOLS_SCHEMA: List[Dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "check_available_slots",
            "description": "Check available 30-minute appointment slots for a given date (10:00 to 17:30 PKT).",
            "parameters": {
                "type": "object",
                "properties": {
                    "date": {
                        "type": "string",
                        "description": "The appointment date in YYYY-MM-DD format.",
                    }
                },
                "required": ["date"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "book_appointment",
            "description": "Book a new appointment for a client with confirmation reference code.",
            "parameters": {
                "type": "object",
                "properties": {
                    "customer_name": {
                        "type": "string",
                        "description": "Full name of the customer.",
                    },
                    "customer_phone": {
                        "type": "string",
                        "description": "Customer phone number (7 to 15 digits).",
                    },
                    "customer_email": {
                        "type": "string",
                        "description": "Customer email address.",
                    },
                    "service_type": {
                        "type": "string",
                        "enum": list(VALID_SERVICES),
                        "description": "Type of service requested.",
                    },
                    "date": {
                        "type": "string",
                        "description": "Date of appointment in YYYY-MM-DD format.",
                    },
                    "time_slot": {
                        "type": "string",
                        "description": "Time slot in HH:MM format between 10:00 and 17:30.",
                    },
                },
                "required": [
                    "customer_name",
                    "customer_phone",
                    "customer_email",
                    "service_type",
                    "date",
                    "time_slot",
                ],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "cancel_appointment",
            "description": "Cancel an existing appointment by reference code and contact verification.",
            "parameters": {
                "type": "object",
                "properties": {
                    "reference_code": {
                        "type": "string",
                        "description": "Appointment reference code (e.g., APT-H7K9X2).",
                    },
                    "verification_contact": {
                        "type": "string",
                        "description": "Customer email or phone number used when booking to verify ownership.",
                    },
                },
                "required": ["reference_code", "verification_contact"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "reschedule_appointment",
            "description": "Reschedule an existing appointment to a new date and time slot.",
            "parameters": {
                "type": "object",
                "properties": {
                    "reference_code": {
                        "type": "string",
                        "description": "Existing appointment reference code (e.g., APT-H7K9X2).",
                    },
                    "verification_contact": {
                        "type": "string",
                        "description": "Customer email or phone number used when booking to verify ownership.",
                    },
                    "new_date": {
                        "type": "string",
                        "description": "New appointment date in YYYY-MM-DD format.",
                    },
                    "new_time_slot": {
                        "type": "string",
                        "description": "New appointment time slot in HH:MM format between 10:00 and 17:30.",
                    },
                },
                "required": [
                    "reference_code",
                    "verification_contact",
                    "new_date",
                    "new_time_slot",
                ],
            },
        },
    },
]
