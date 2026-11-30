"""
Read-Only Analytics & Data Query Layer
Enterprise Voice & Text-Controlled AI Appointment & Support Agent

Features:
- Pure read-only queries using SQLite URI mode (?mode=ro).
- Graceful error handling: returns zero/empty structures if DB or tables are missing.
- Contact details strictly masked with mask_phone and mask_email.
- Appointment time_slot formatted into 12-hour AM/PM format.
"""

import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Union
from zoneinfo import ZoneInfo

from app.tools import VALID_SERVICES, mask_email, mask_phone

# PII Masking regexes for logs and security event details
EMAIL_REGEX = re.compile(r"\b[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+\b")
PHONE_REGEX = re.compile(
    r"(?:\+?92[\s-]?)?0?3\d{2}[\s-]?\d{7}\b|\b\+?\d{1,4}?[\s-]?(?:\(?\d{2,4}\)?[\s-]?)?\d{3,4}[\s-]?\d{3,4}\b"
)


def mask_pii_in_text(text: str) -> str:
    """Mask email addresses and phone numbers in prose text."""
    if not text:
        return ""
    masked = EMAIL_REGEX.sub(lambda m: mask_email(m.group(0)), text)
    masked = PHONE_REGEX.sub(lambda m: mask_phone(m.group(0)), masked)
    return masked


def format_time_12h(time_str: str) -> str:
    """Convert 24-hour HH:MM string to 12-hour AM/PM display (e.g. 14:30 -> 2:30 PM)."""
    if not time_str or ":" not in str(time_str):
        return str(time_str or "")
    try:
        parts = str(time_str).strip().split(":", 1)
        hour = int(parts[0])
        minute = int(parts[1])
        suffix = "AM" if hour < 12 else "PM"
        h12 = hour % 12
        if h12 == 0:
            h12 = 12
        return f"{h12}:{minute:02d} {suffix}"
    except Exception:
        return str(time_str)


def format_timestamp_pkt(ts_str: Optional[str]) -> str:
    """Convert UTC ISO timestamp or SQLite datetime string to PKT (Asia/Karachi) formatted string."""
    if not ts_str:
        return ""
    try:
        clean_ts = str(ts_str).strip()
        if clean_ts.endswith("Z"):
            dt = datetime.fromisoformat(clean_ts.replace("Z", "+00:00"))
        elif "+" in clean_ts or (len(clean_ts) > 19 and "-" in clean_ts[10:]):
            dt = datetime.fromisoformat(clean_ts)
        else:
            # Assume UTC
            dt = datetime.fromisoformat(clean_ts).replace(tzinfo=timezone.utc)
        dt_pkt = dt.astimezone(ZoneInfo("Asia/Karachi"))
        return dt_pkt.strftime("%Y-%m-%d %I:%M %p PKT")
    except Exception:
        return str(ts_str)


def _get_ro_connection(db_path: Union[str, Path]) -> Optional[sqlite3.Connection]:
    """
    Open SQLite database strictly in read-only mode using URI filename.
    Returns None if file does not exist or cannot be opened.
    """
    path = Path(db_path).resolve()
    if not path.is_file():
        return None

    try:
        uri = f"file:{path.as_posix()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        return conn
    except Exception:
        return None


def check_db_connected(db_path: Union[str, Path]) -> bool:
    """Verify the SQLite database can be opened and queried in read-only mode."""
    conn = _get_ro_connection(db_path)
    if conn is None:
        return False
    try:
        conn.execute("SELECT 1").fetchone()
        return True
    except Exception:
        return False
    finally:
        conn.close()


def get_kpis(db_path: Union[str, Path]) -> Dict[str, Any]:
    """
    Compute operational KPIs:
    - active_bookings: count of appointments with status = 'booked'
    - total_interactions: count of records in call_logs
    - voice_share_pct: percentage of voice interactions
    - text_share_pct: percentage of text interactions
    - escalation_rate_pct: percentage of interactions escalated to human (escalated = 1)
    - blocked_security_events: count of records in security_events
    """
    safe_defaults: Dict[str, Any] = {
        "active_bookings": 0,
        "total_interactions": 0,
        "voice_share_pct": 0.0,
        "text_share_pct": 0.0,
        "escalation_rate_pct": 0.0,
        "blocked_security_events": 0,
    }

    conn = _get_ro_connection(db_path)
    if conn is None:
        return safe_defaults

    try:
        with conn:
            # 1. Active bookings
            try:
                row = conn.execute(
                    "SELECT COUNT(*) as c FROM appointments WHERE status = 'booked'"
                ).fetchone()
                safe_defaults["active_bookings"] = int(row["c"]) if row else 0
            except sqlite3.OperationalError:
                pass

            # 2. Total interactions, channel counts, and escalations
            try:
                rows = conn.execute(
                    """
                    SELECT 
                        interaction_type,
                        COUNT(*) as count,
                        SUM(CASE WHEN escalated = 1 THEN 1 ELSE 0 END) as escalated_count
                    FROM call_logs
                    GROUP BY interaction_type
                    """
                ).fetchall()

                total_interactions = 0
                voice_count = 0
                text_count = 0
                escalated_count = 0

                for r in rows:
                    itype = str(r["interaction_type"]).lower()
                    c = int(r["count"])
                    total_interactions += c
                    escalated_count += int(r["escalated_count"] or 0)
                    if itype == "voice":
                        voice_count += c
                    elif itype == "text":
                        text_count += c

                safe_defaults["total_interactions"] = total_interactions
                if total_interactions > 0:
                    safe_defaults["voice_share_pct"] = round(
                        (voice_count / total_interactions) * 100.0, 1
                    )
                    safe_defaults["text_share_pct"] = round(
                        (text_count / total_interactions) * 100.0, 1
                    )
                    safe_defaults["escalation_rate_pct"] = round(
                        (escalated_count / total_interactions) * 100.0, 1
                    )
            except sqlite3.OperationalError:
                pass

            # 3. Blocked security events
            try:
                row = conn.execute("SELECT COUNT(*) as c FROM security_events").fetchone()
                safe_defaults["blocked_security_events"] = int(row["c"]) if row else 0
            except sqlite3.OperationalError:
                pass

        return safe_defaults
    except Exception:
        return safe_defaults
    finally:
        conn.close()


def get_bookings_by_service(db_path: Union[str, Path]) -> Dict[str, int]:
    """
    Return booking counts grouped by service_type.
    Ensures all 4 VALID_SERVICES are present in the output dictionary.
    """
    result: Dict[str, int] = {svc: 0 for svc in VALID_SERVICES}

    conn = _get_ro_connection(db_path)
    if conn is None:
        return result

    try:
        with conn:
            rows = conn.execute(
                """
                SELECT service_type, COUNT(*) as c 
                FROM appointments 
                GROUP BY service_type
                """
            ).fetchall()
            for r in rows:
                svc = r["service_type"]
                result[svc] = int(r["c"])
        return result
    except Exception:
        return result
    finally:
        conn.close()


def get_channel_breakdown(db_path: Union[str, Path]) -> Dict[str, int]:
    """Return interaction counts grouped by channel ('voice' and 'text')."""
    result: Dict[str, int] = {"voice": 0, "text": 0}

    conn = _get_ro_connection(db_path)
    if conn is None:
        return result

    try:
        with conn:
            rows = conn.execute(
                """
                SELECT interaction_type, COUNT(*) as c 
                FROM call_logs 
                GROUP BY interaction_type
                """
            ).fetchall()
            for r in rows:
                itype = str(r["interaction_type"]).lower()
                if itype in result:
                    result[itype] = int(r["c"])
                else:
                    result[itype] = int(r["c"])
        return result
    except Exception:
        return result
    finally:
        conn.close()


def get_total_appointments(db_path: Union[str, Path]) -> int:
    """Return total count of appointments recorded in the database."""
    conn = _get_ro_connection(db_path)
    if conn is None:
        return 0
    try:
        with conn:
            row = conn.execute("SELECT COUNT(*) as c FROM appointments").fetchone()
            return int(row["c"]) if row else 0
    except Exception:
        return 0
    finally:
        conn.close()


def get_escalation_count(db_path: Union[str, Path]) -> int:
    """Return count of interactions escalated to human support (escalated = 1)."""
    conn = _get_ro_connection(db_path)
    if conn is None:
        return 0
    try:
        with conn:
            row = conn.execute("SELECT COUNT(*) as c FROM call_logs WHERE escalated = 1").fetchone()
            return int(row["c"]) if row else 0
    except Exception:
        return 0
    finally:
        conn.close()


def get_blocked_attacks_count(db_path: Union[str, Path]) -> int:
    """Return count of security events with event_type = 'prompt_injection'."""
    conn = _get_ro_connection(db_path)
    if conn is None:
        return 0
    try:
        with conn:
            row = conn.execute(
                "SELECT COUNT(*) as c FROM security_events WHERE event_type = 'prompt_injection'"
            ).fetchone()
            return int(row["c"]) if row else 0
    except Exception:
        return 0
    finally:
        conn.close()


def get_security_event_breakdown(db_path: Union[str, Path]) -> Dict[str, int]:
    """Return count of security events grouped per event_type."""
    result: Dict[str, int] = {}
    conn = _get_ro_connection(db_path)
    if conn is None:
        return result
    try:
        with conn:
            rows = conn.execute(
                """
                SELECT event_type, COUNT(*) as c 
                FROM security_events 
                GROUP BY event_type 
                ORDER BY c DESC
                """
            ).fetchall()
            for r in rows:
                result[str(r["event_type"])] = int(r["c"])
            return result
    except Exception:
        return result
    finally:
        conn.close()


def get_bookings_per_day(db_path: Union[str, Path]) -> Dict[str, int]:
    """Return appointment booking counts grouped by date (YYYY-MM-DD -> count)."""
    result: Dict[str, int] = {}
    conn = _get_ro_connection(db_path)
    if conn is None:
        return result
    try:
        with conn:
            rows = conn.execute(
                """
                SELECT date, COUNT(*) as c 
                FROM appointments 
                GROUP BY date 
                ORDER BY date ASC
                """
            ).fetchall()
            for r in rows:
                result[str(r["date"])] = int(r["c"])
            return result
    except Exception:
        return result
    finally:
        conn.close()


def get_active_bookings_per_day(db_path: Union[str, Path]) -> Dict[str, int]:
    """Return active (status = 'booked') appointment counts grouped by date (YYYY-MM-DD -> count)."""
    result: Dict[str, int] = {}
    conn = _get_ro_connection(db_path)
    if conn is None:
        return result
    try:
        with conn:
            rows = conn.execute(
                """
                SELECT date, COUNT(*) as c 
                FROM appointments 
                WHERE status = 'booked'
                GROUP BY date 
                ORDER BY date ASC
                """
            ).fetchall()
            for r in rows:
                result[str(r["date"])] = int(r["c"])
            return result
    except Exception:
        return result
    finally:
        conn.close()


def get_filtered_appointments(
    db_path: Union[str, Path],
    status: str = "all",
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    limit: int = 200,
) -> List[Dict[str, Any]]:
    """
    Retrieve appointments matching status and date filters.
    Status options:
    - 'all': returns all records
    - 'booked': active appointments
    - 'canceled': canceled appointments
    - 'moved': rescheduled appointments (rescheduled_from is set)

    Guarantees:
    - time_slot is converted to 12-hour AM/PM format.
    - created_at is converted to Asia/Karachi (PKT).
    - customer_phone and customer_email are masked (never returned raw).
    - Results capped at limit (default 200).
    """
    conn = _get_ro_connection(db_path)
    if conn is None:
        return []

    try:
        query = "SELECT * FROM appointments WHERE 1=1"
        params: List[Any] = []

        status_lower = (status or "all").lower().strip()
        if status_lower == "booked":
            query += " AND status = 'booked'"
        elif status_lower == "canceled":
            query += " AND status = 'canceled'"
        elif status_lower == "moved":
            query += " AND rescheduled_from IS NOT NULL AND rescheduled_from != ''"

        if start_date:
            query += " AND date >= ?"
            params.append(str(start_date).strip())

        if end_date:
            query += " AND date <= ?"
            params.append(str(end_date).strip())

        query += " ORDER BY date DESC, time_slot DESC LIMIT ?"
        params.append(int(limit))

        with conn:
            rows = conn.execute(query, params).fetchall()
            appointments: List[Dict[str, Any]] = []
            for r in rows:
                item = dict(r)
                # Format time slot into 12-hour display
                raw_time = item.get("time_slot", "")
                formatted_time = format_time_12h(raw_time)
                item["time_slot"] = formatted_time
                item["time_slot_12h"] = formatted_time

                # Convert UTC timestamp to PKT
                item["created_at_pkt"] = format_timestamp_pkt(item.get("created_at"))
                item["created_at"] = format_timestamp_pkt(item.get("created_at"))

                # Mask contact PII strictly
                item["customer_phone"] = mask_phone(item.get("customer_phone", ""))
                item["customer_email"] = mask_email(item.get("customer_email", ""))
                appointments.append(item)

            return appointments
    except Exception:
        return []
    finally:
        conn.close()


def get_recent_call_logs(
    db_path: Union[str, Path], limit: int = 200
) -> List[Dict[str, Any]]:
    """Retrieve recent call/chat interaction logs with PII masking and PKT timestamps."""
    conn = _get_ro_connection(db_path)
    if conn is None:
        return []

    try:
        with conn:
            rows = conn.execute(
                """
                SELECT * FROM call_logs 
                ORDER BY id DESC 
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            logs = []
            for r in rows:
                item = dict(r)
                item["transcript"] = mask_pii_in_text(item.get("transcript", ""))
                item["created_at_pkt"] = format_timestamp_pkt(item.get("created_at"))
                item["created_at"] = format_timestamp_pkt(item.get("created_at"))
                logs.append(item)
            return logs
    except Exception:
        return []
    finally:
        conn.close()


def get_recent_security_events(
    db_path: Union[str, Path], limit: int = 200
) -> List[Dict[str, Any]]:
    """Retrieve recent security audit logs with PII masking and PKT timestamps."""
    conn = _get_ro_connection(db_path)
    if conn is None:
        return []

    try:
        with conn:
            rows = conn.execute(
                """
                SELECT * FROM security_events 
                ORDER BY id DESC 
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            events = []
            for r in rows:
                item = dict(r)
                item["detail"] = mask_pii_in_text(item.get("detail", ""))
                item["created_at_pkt"] = format_timestamp_pkt(item.get("created_at"))
                item["created_at"] = format_timestamp_pkt(item.get("created_at"))
                events.append(item)
            return events
    except Exception:
        return []
    finally:
        conn.close()
