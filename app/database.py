"""
Production SQLite Database Engine
Enterprise Voice & Text-Controlled AI Appointment & Support Agent

Features:
- SQLite WAL (Write-Ahead Logging) mode for high-concurrency read/write operations.
- 5000ms busy timeout to handle concurrent transactional access without immediate locking errors.
- Foreign key constraints enabled per connection to maintain referential integrity.
- Row factory configured to sqlite3.Row for dictionary-like access.
- Context manager `get_db()` with automatic commit, rollback, and connection cleanup.
- Strict double-booking shield via partial unique index `idx_active_slot`.
- CHECK constraints enforcing valid service types, interaction types, and escalation flags.
- Cryptographically secure reference codes generated via `secrets` module without ambiguous characters (O, 0, I, 1).
- `BEGIN IMMEDIATE` transaction locking ensuring concurrent writers queue cleanly.
- UTC ISO-8601 timestamping (YYYY-MM-DDTHH:MM:SSZ).
"""

import os
import secrets
import sqlite3
import string
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Generator, List, Optional, Union
from dotenv import load_dotenv

# Load environment variables from .env file
load_dotenv()

# Configurable database path from environment
DEFAULT_DB_PATH = os.getenv("DB_PATH", "appointments.db")

# Supported service catalog and domain constraints
VALID_SERVICE_TYPES = (
    "Custom AI Solutions",
    "RAG Systems",
    "Agentic Workflows",
    "Full-Stack Web Dev",
    "Workflow Automation",
)

VALID_STATUSES = ("booked", "canceled")
VALID_INTERACTION_TYPES = ("voice", "text")

# 32 unambiguous alphanumeric characters (omits confusing O, 0, I, 1)
REF_CODE_ALPHABET = "".join(
    c for c in (string.ascii_uppercase + string.digits) if c not in "O0I1"
)


# ==============================================================================
# Helper Functions
# ==============================================================================
def get_utc_now() -> str:
    """Return the current UTC timestamp formatted as ISO-8601 (YYYY-MM-DDTHH:MM:SSZ)."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def get_db_path() -> str:
    """Load and return DB_PATH from environment (.env) or fallback default."""
    load_dotenv()
    return os.getenv("DB_PATH", DEFAULT_DB_PATH)


# ==============================================================================
# Domain Exceptions
# ==============================================================================
class DatabaseError(Exception):
    """Base exception for database engine errors."""
    pass


class DoubleBookingError(sqlite3.IntegrityError, DatabaseError):
    """Raised when an attempt is made to book an already occupied active slot."""
    pass


class AppointmentNotFoundError(DatabaseError):
    """Raised when an appointment reference code cannot be located."""
    pass


class SlotUnavailableError(DatabaseError):
    """Raised when the requested slot is unavailable or invalid."""
    pass


# ==============================================================================
# Database Configuration & Context Manager
# ==============================================================================
@contextmanager
def get_db(
    db_path: Optional[Union[str, Path]] = None,
    write: bool = False,
) -> Generator[sqlite3.Connection, None, None]:
    """
    Clean context manager yielding a configured SQLite connection.
    
    PRAGMA Configurations Applied on Every Connection:
    --------------------------------------------------
    1. PRAGMA journal_mode=WAL;
       - Write-Ahead Logging replaces traditional rollback journals.
       - Allows multiple concurrent readers without blocking writers, and writers
         do not block readers. This maximizes throughput for web and voice agents.
    
    2. PRAGMA busy_timeout=5000;
       - Instructs SQLite to sleep and retry for up to 5000ms (5 seconds) when a 
         table lock is temporarily held by another thread or process.
       - Eliminates transient SQLITE_BUSY / database locked errors during peak bursts.
       
    3. PRAGMA foreign_keys=ON;
       - SQLite disables foreign key enforcement by default for historical reasons.
       - Explicitly enabling it on every connection enforces relational constraints.
       
    4. PRAGMA synchronous=NORMAL;
       - In WAL mode, synchronous=NORMAL provides full durability against application
         crashes and power loss while minimizing synchronous disk flushes.
         
    Concurrency & Write Transactions (BEGIN IMMEDIATE):
    ---------------------------------------------------
    - When `write=True`, `BEGIN IMMEDIATE;` is executed before any DML.
    - Educational note: By default, SQLite deferred transactions start as shared readers.
      If two transactions start as readers and both later attempt an INSERT/UPDATE,
      both attempt to upgrade to a RESERVED lock, creating a deadlock that causes
      immediate 'database is locked' errors.
    - `BEGIN IMMEDIATE` acquires the RESERVED lock up-front, queuing up other writers
      gracefully behind the 5000ms busy_timeout.

    Lifecycle:
    ----------
    - Commits on normal block exit.
    - Rolls back on unhandled exception.
    - Always closes connection in `finally`.
    """
    target_path = str(db_path) if db_path is not None else get_db_path()

    # Ensure parent directory exists if a path with subfolders was specified
    if target_path != ":memory:":
        parent_dir = Path(target_path).parent
        if parent_dir and not parent_dir.exists():
            parent_dir.mkdir(parents=True, exist_ok=True)

    # Establish connection with 5-second connection timeout
    conn = sqlite3.connect(target_path, timeout=5)
    conn.row_factory = sqlite3.Row

    try:
        # Execute production PRAGMAs
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA synchronous=NORMAL;")

        if write:
            conn.execute("BEGIN IMMEDIATE;")

        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_db_session(
    db_path: Optional[Union[str, Path]] = None,
    write: bool = False,
) -> Generator[sqlite3.Connection, None, None]:
    """
    FastAPI dependency adapter for get_db().
    Can be used with Depends(get_db_session) in route definitions.
    """
    with get_db(db_path=db_path, write=write) as conn:
        yield conn


# ==============================================================================
# Database Initialization & Schema DDL
# ==============================================================================
SCHEMA_SQL = """
-- =============================================================================
-- Appointments Table
-- Stores appointment records with customer info, service category, and status.
-- =============================================================================
CREATE TABLE IF NOT EXISTS appointments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    reference_code TEXT UNIQUE NOT NULL,
    customer_name TEXT NOT NULL,
    customer_phone TEXT NOT NULL,
    customer_email TEXT NOT NULL,
    service_type TEXT NOT NULL CHECK (
        service_type IN (
            'Custom AI Solutions',
            'RAG Systems',
            'Agentic Workflows',
            'Full-Stack Web Dev',
            'Workflow Automation'
        )
    ),
    date TEXT NOT NULL,
    time_slot TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'booked' CHECK (status IN ('booked', 'canceled')),
    rescheduled_from TEXT NULL,
    created_at TEXT NOT NULL
);

-- =============================================================================
-- Strict Double-Booking Shield (Partial Unique Index)
-- =============================================================================
-- Educational Context:
-- A standard UNIQUE(date, time_slot) constraint would permanently forbid any 
-- canceled appointment's time slot from ever being re-booked.
-- The partial unique index below specifies `WHERE status = 'booked'`.
-- This guarantees:
--   1. Only ONE row with status = 'booked' can exist for a given date and time_slot.
--   2. Attempting to insert or update a second appointment to 'booked' on the 
--      same (date, time_slot) immediately triggers a sqlite3.IntegrityError.
--   3. When an appointment is canceled (status changed to 'canceled'), it is 
--      automatically excluded from the index filter, immediately freeing up the
--      slot for new bookings while preserving full audit history.
-- =============================================================================
CREATE UNIQUE INDEX IF NOT EXISTS idx_active_slot 
ON appointments(date, time_slot) 
WHERE status = 'booked';

-- Query optimization indexes
CREATE INDEX IF NOT EXISTS idx_appointments_ref 
ON appointments(reference_code);

CREATE INDEX IF NOT EXISTS idx_appointments_date 
ON appointments(date);

CREATE INDEX IF NOT EXISTS idx_appointments_email 
ON appointments(customer_email);

-- =============================================================================
-- Call Logs Table
-- Captures telephony / voice session and text support interaction traces.
-- =============================================================================
CREATE TABLE IF NOT EXISTS call_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    interaction_type TEXT NOT NULL CHECK (interaction_type IN ('voice', 'text')),
    transcript TEXT NOT NULL,
    summary TEXT,
    escalated INTEGER NOT NULL DEFAULT 0 CHECK (escalated IN (0, 1)),
    escalation_reason TEXT,
    latency_ms INTEGER,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_call_logs_session 
ON call_logs(session_id);

CREATE INDEX IF NOT EXISTS idx_call_logs_created 
ON call_logs(created_at);

-- =============================================================================
-- Security Events Table
-- Tracks security events: prompt injections, rate limits, lockouts, auth failures.
-- =============================================================================
CREATE TABLE IF NOT EXISTS security_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT,
    ip TEXT,
    event_type TEXT NOT NULL CHECK (
        event_type IN (
            'prompt_injection',
            'rate_limited',
            'verification_lockout',
            'auth_failure',
            'invalid_input'
        )
    ),
    detail TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_security_events_session 
ON security_events(session_id);

CREATE INDEX IF NOT EXISTS idx_security_events_ip 
ON security_events(ip);

CREATE INDEX IF NOT EXISTS idx_security_events_created 
ON security_events(created_at);
"""


def init_db(db_path: Optional[Union[str, Path]] = None) -> None:
    """
    Idempotent schema initialization:
    - Loads DB_PATH from .env via python-dotenv.
    - Connects to SQLite and executes DDL statements creating appointments, 
      call_logs, and idx_active_slot.
    """
    load_dotenv()
    target_path = str(db_path) if db_path is not None else get_db_path()
    with get_db(db_path=target_path, write=True) as conn:
        conn.executescript(SCHEMA_SQL)
        # Idempotent migration: if an existing appointments table lacks 'Agentic Workflows'
        # in its CHECK constraint, rebuild it safely while preserving all rows.
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='appointments'"
        ).fetchone()
        if row and row["sql"] and "Agentic Workflows" not in row["sql"]:
            conn.executescript(
                """
                CREATE TABLE appointments_migrated (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    reference_code TEXT UNIQUE NOT NULL,
                    customer_name TEXT NOT NULL,
                    customer_phone TEXT NOT NULL,
                    customer_email TEXT NOT NULL,
                    service_type TEXT NOT NULL CHECK (
                        service_type IN (
                            'Custom AI Solutions',
                            'RAG Systems',
                            'Agentic Workflows',
                            'Full-Stack Web Dev',
                            'Workflow Automation'
                        )
                    ),
                    date TEXT NOT NULL,
                    time_slot TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'booked' CHECK (status IN ('booked', 'canceled')),
                    rescheduled_from TEXT NULL,
                    created_at TEXT NOT NULL
                );
                INSERT INTO appointments_migrated (
                    id, reference_code, customer_name, customer_phone, customer_email,
                    service_type, date, time_slot, status, rescheduled_from, created_at
                )
                SELECT
                    id, reference_code, customer_name, customer_phone, customer_email,
                    service_type, date, time_slot, status, rescheduled_from, created_at
                FROM appointments;
                DROP TABLE appointments;
                ALTER TABLE appointments_migrated RENAME TO appointments;
                CREATE UNIQUE INDEX IF NOT EXISTS idx_active_slot
                    ON appointments(date, time_slot) WHERE status = 'booked';
                CREATE INDEX IF NOT EXISTS idx_appointments_ref ON appointments(reference_code);
                CREATE INDEX IF NOT EXISTS idx_appointments_date ON appointments(date);
                CREATE INDEX IF NOT EXISTS idx_appointments_email ON appointments(customer_email);
                """
            )


# ==============================================================================
# Cryptographically Secure Reference Code Generator
# ==============================================================================
def generate_reference_code(
    conn: Optional[sqlite3.Connection] = None,
    prefix: str = "APT",
    length: int = 6,
) -> str:
    """
    Generate an enterprise-grade confirmation reference code:
    - Format: APT-XXXXXX (e.g., APT-H7K9X2)
    - 6 characters selected from uppercase letters and digits, excluding
      ambiguous characters: 'O', '0', 'I', '1' (32-character alphabet).
    - Uses Python's cryptographically strong `secrets` module.
    - Automatically checks for and retries on database collision if connection provided.
    """
    for _ in range(100):
        suffix = "".join(secrets.choice(REF_CODE_ALPHABET) for _ in range(length))
        code = f"{prefix}-{suffix}"
        if conn is not None:
            existing = conn.execute(
                "SELECT 1 FROM appointments WHERE reference_code = ?", (code,)
            ).fetchone()
            if not existing:
                return code
        else:
            return code
    
    # Extended fallback on high density
    extended_suffix = "".join(secrets.choice(REF_CODE_ALPHABET) for _ in range(length + 2))
    return f"{prefix}-{extended_suffix}"


# ==============================================================================
# High-Level Production Operations
# ==============================================================================
def is_slot_available(date: str, time_slot: str, db_path: Optional[Union[str, Path]] = None) -> bool:
    """Check if a specific date and time slot is open for booking."""
    with get_db(db_path=db_path) as conn:
        row = conn.execute(
            """
            SELECT id FROM appointments 
            WHERE date = ? AND time_slot = ? AND status = 'booked'
            """,
            (date.strip(), time_slot.strip()),
        ).fetchone()
        return row is None


def get_booked_slots(date: str, db_path: Optional[Union[str, Path]] = None) -> List[str]:
    """Retrieve all currently booked time slots for a given date."""
    with get_db(db_path=db_path) as conn:
        rows = conn.execute(
            """
            SELECT time_slot FROM appointments 
            WHERE date = ? AND status = 'booked'
            ORDER BY time_slot ASC
            """,
            (date.strip(),),
        ).fetchall()
        return [row["time_slot"] for row in rows]


def create_appointment(
    customer_name: str,
    customer_phone: str,
    customer_email: str,
    service_type: str,
    date: str,
    time_slot: str,
    rescheduled_from: Optional[str] = None,
    reference_code: Optional[str] = None,
    created_at: Optional[str] = None,
    db_path: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """
    Create a new appointment with strict double-booking protection.
    Uses BEGIN IMMEDIATE to serialize concurrent bookings.
    Raises DoubleBookingError (subclass of sqlite3.IntegrityError) if slot is booked.
    """
    if created_at is None:
        created_at = get_utc_now()

    with get_db(db_path=db_path, write=True) as conn:
        ref_code = reference_code or generate_reference_code(conn)
        try:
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
                    customer_name.strip(),
                    customer_phone.strip(),
                    customer_email.strip(),
                    service_type.strip(),
                    date.strip(),
                    time_slot.strip(),
                    rescheduled_from,
                    created_at,
                ),
            )
            appointment_id = cursor.lastrowid
            row = conn.execute(
                "SELECT * FROM appointments WHERE id = ?", (appointment_id,)
            ).fetchone()
            return dict(row) if row else {}
        except sqlite3.IntegrityError as err:
            err_msg = str(err).lower()
            if "idx_active_slot" in err_msg or "appointments.date" in err_msg:
                raise DoubleBookingError(
                    f"Slot on {date} at {time_slot} is already booked."
                ) from err
            if "appointments.reference_code" in err_msg:
                return create_appointment(
                    customer_name=customer_name,
                    customer_phone=customer_phone,
                    customer_email=customer_email,
                    service_type=service_type,
                    date=date,
                    time_slot=time_slot,
                    rescheduled_from=rescheduled_from,
                    reference_code=None,
                    created_at=created_at,
                    db_path=db_path,
                )
            raise


def get_appointment_by_ref(
    reference_code: str, db_path: Optional[Union[str, Path]] = None
) -> Optional[Dict[str, Any]]:
    """Retrieve an appointment by its unique reference code."""
    with get_db(db_path=db_path) as conn:
        row = conn.execute(
            "SELECT * FROM appointments WHERE reference_code = ?",
            (reference_code.strip().upper(),),
        ).fetchone()
        return dict(row) if row else None


def cancel_appointment(
    reference_code: str, db_path: Optional[Union[str, Path]] = None
) -> Dict[str, Any]:
    """
    Cancel an existing appointment by reference code.
    Uses BEGIN IMMEDIATE for atomic concurrency.
    Releases the slot for new bookings.
    """
    with get_db(db_path=db_path, write=True) as conn:
        ref = reference_code.strip().upper()
        existing = conn.execute(
            "SELECT * FROM appointments WHERE reference_code = ?", (ref,)
        ).fetchone()
        if not existing:
            raise AppointmentNotFoundError(f"Appointment with reference '{ref}' not found.")
        
        conn.execute(
            "UPDATE appointments SET status = 'canceled' WHERE reference_code = ?",
            (ref,),
        )
        updated = conn.execute(
            "SELECT * FROM appointments WHERE reference_code = ?", (ref,)
        ).fetchone()
        return dict(updated) if updated else {}


def reschedule_appointment(
    reference_code: str,
    new_date: str,
    new_time_slot: str,
    db_path: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """
    Atomically reschedule an appointment using BEGIN IMMEDIATE:
    1. Locates existing active booking.
    2. Checks target slot availability.
    3. Marks existing booking as 'canceled' to release its slot.
    4. Books a new appointment with rescheduled_from referencing previous code.
    All inside one atomic immediate transaction.
    """
    ref = reference_code.strip().upper()
    with get_db(db_path=db_path, write=True) as conn:
        existing = conn.execute(
            "SELECT * FROM appointments WHERE reference_code = ? AND status = 'booked'",
            (ref,),
        ).fetchone()
        if not existing:
            raise AppointmentNotFoundError(
                f"Active appointment with reference '{ref}' not found."
            )

        conflict = conn.execute(
            """
            SELECT id FROM appointments 
            WHERE date = ? AND time_slot = ? AND status = 'booked'
            """,
            (new_date.strip(), new_time_slot.strip()),
        ).fetchone()
        if conflict:
            raise DoubleBookingError(
                f"Target slot on {new_date} at {new_time_slot} is already booked."
            )

        conn.execute(
            "UPDATE appointments SET status = 'canceled' WHERE reference_code = ?",
            (ref,),
        )

        new_ref = generate_reference_code(conn)
        now_utc = get_utc_now()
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
                existing["customer_name"],
                existing["customer_phone"],
                existing["customer_email"],
                existing["service_type"],
                new_date.strip(),
                new_time_slot.strip(),
                ref,
                now_utc,
            ),
        )
        new_id = cursor.lastrowid
        new_row = conn.execute(
            "SELECT * FROM appointments WHERE id = ?", (new_id,)
        ).fetchone()
        return dict(new_row) if new_row else {}


def create_call_log(
    session_id: str,
    interaction_type: str,
    transcript: str,
    summary: Optional[str] = None,
    escalated: int = 0,
    escalation_reason: Optional[str] = None,
    latency_ms: Optional[int] = None,
    created_at: Optional[str] = None,
    db_path: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Insert a call or text interaction log record using BEGIN IMMEDIATE."""
    if created_at is None:
        created_at = get_utc_now()

    with get_db(db_path=db_path, write=True) as conn:
        cursor = conn.execute(
            """
            INSERT INTO call_logs (
                session_id,
                interaction_type,
                transcript,
                summary,
                escalated,
                escalation_reason,
                latency_ms,
                created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                session_id,
                interaction_type,
                transcript,
                summary,
                1 if escalated else 0,
                escalation_reason,
                latency_ms,
                created_at,
            ),
        )
        log_id = cursor.lastrowid
        row = conn.execute("SELECT * FROM call_logs WHERE id = ?", (log_id,)).fetchone()
        return dict(row) if row else {}


def get_call_logs(
    limit: int = 50, db_path: Optional[Union[str, Path]] = None
) -> List[Dict[str, Any]]:
    """Retrieve the most recent call logs."""
    with get_db(db_path=db_path) as conn:
        rows = conn.execute(
            """
            SELECT * FROM call_logs 
            ORDER BY id DESC 
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]


def create_security_event(
    event_type: str,
    session_id: Optional[str] = None,
    ip: Optional[str] = None,
    detail: Optional[str] = None,
    created_at: Optional[str] = None,
    db_path: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Record a security event (e.g. prompt_injection, rate_limited, etc.)."""
    if created_at is None:
        created_at = get_utc_now()

    if detail:
        import re
        from app.tools import mask_email, mask_phone
        detail = re.sub(r"\b[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+\b", lambda m: mask_email(m.group(0)), detail)
        detail = re.sub(r"(?:\+?92[\s-]?)?0?3\d{2}[\s-]?\d{7}\b|\b\+?\d{1,4}?[\s-]?(?:\(?\d{2,4}\)?[\s-]?)?\d{3,4}[\s-]?\d{3,4}\b", lambda m: mask_phone(m.group(0)), detail)

    with get_db(db_path=db_path, write=True) as conn:
        cursor = conn.execute(
            """
            INSERT INTO security_events (
                session_id,
                ip,
                event_type,
                detail,
                created_at
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (
                session_id,
                ip,
                event_type,
                detail,
                created_at,
            ),
        )
        event_id = cursor.lastrowid
        row = conn.execute("SELECT * FROM security_events WHERE id = ?", (event_id,)).fetchone()
        return dict(row) if row else {}


def get_security_events(
    limit: int = 100, db_path: Optional[Union[str, Path]] = None
) -> List[Dict[str, Any]]:
    """Retrieve the most recent security events."""
    with get_db(db_path=db_path) as conn:
        rows = conn.execute(
            """
            SELECT * FROM security_events 
            ORDER BY id DESC 
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]


def get_all_appointments(
    limit: int = 200, db_path: Optional[Union[str, Path]] = None
) -> List[Dict[str, Any]]:
    """Retrieve all appointments ordered by id DESC."""
    with get_db(db_path=db_path) as conn:
        rows = conn.execute(
            """
            SELECT * FROM appointments 
            ORDER BY id DESC 
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]


def get_admin_stats(
    today_date: str, db_path: Optional[Union[str, Path]] = None
) -> Dict[str, Any]:
    """
    Compute aggregate operational stats:
    - total_bookings
    - available_slots_today (16 minus booked slots for today_date)
    - text_sessions vs voice_sessions
    - escalated_count
    - blocked_attacks_count
    - avg_latency_ms
    """
    with get_db(db_path=db_path) as conn:
        # Total active bookings
        total_bookings = conn.execute(
            "SELECT COUNT(*) FROM appointments WHERE status = 'booked'"
        ).fetchone()[0]

        # Booked slots today
        booked_today = conn.execute(
            "SELECT COUNT(*) FROM appointments WHERE date = ? AND status = 'booked'",
            (today_date,),
        ).fetchone()[0]
        available_slots_today = max(0, 16 - booked_today)

        # Call logs metrics
        text_sessions = conn.execute(
            "SELECT COUNT(*) FROM call_logs WHERE interaction_type = 'text'"
        ).fetchone()[0]
        voice_sessions = conn.execute(
            "SELECT COUNT(*) FROM call_logs WHERE interaction_type = 'voice'"
        ).fetchone()[0]
        escalated_count = conn.execute(
            "SELECT COUNT(*) FROM call_logs WHERE escalated = 1"
        ).fetchone()[0]
        
        avg_row = conn.execute(
            "SELECT AVG(latency_ms) FROM call_logs WHERE latency_ms IS NOT NULL"
        ).fetchone()[0]
        avg_latency_ms = round(float(avg_row), 1) if avg_row is not None else 0

        # Blocked security events count
        blocked_attacks_count = conn.execute(
            """
            SELECT COUNT(*) FROM security_events 
            WHERE event_type IN ('prompt_injection', 'rate_limited', 'verification_lockout', 'auth_failure')
            """
        ).fetchone()[0]

        return {
            "total_bookings": total_bookings,
            "available_slots_today": available_slots_today,
            "text_sessions": text_sessions,
            "voice_sessions": voice_sessions,
            "escalated_count": escalated_count,
            "blocked_attacks_count": blocked_attacks_count,
            "avg_latency_ms": avg_latency_ms,
        }
