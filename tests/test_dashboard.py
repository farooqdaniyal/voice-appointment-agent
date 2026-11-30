"""
UI Tests for Admin Dashboard (dashboard.py)
Uses streamlit.testing.v1.AppTest to simulate user interactions without a real browser.

Tests:
1. Unauthenticated initial load renders login form only (no metrics, no data tables).
2. Wrong password keeps dashboard locked and displays error message.
3. Empty or .env.example placeholder ADMIN_PASSWORD displays configuration warning and halts.
4. Correct password unlocks sidebar navigation, renders data views, and ensures ZERO raw PII leaks.
"""

from pathlib import Path
import pytest
from streamlit.testing.v1 import AppTest

from app.database import (
    create_appointment,
    create_call_log,
    create_security_event,
    init_db,
)

DASHBOARD_PATH = str(Path(__file__).resolve().parent.parent / "dashboard.py")


@pytest.fixture
def dashboard_db(tmp_path: Path, monkeypatch):
    """Isolated temporary SQLite database populated with appointments, call logs, and security events."""
    db_file = tmp_path / "dashboard_test.db"
    init_db(db_file)
    db_path = str(db_file)

    # 1. Appointments with raw contact details
    create_appointment(
        customer_name="Alice Smith",
        customer_phone="03001234567",
        customer_email="alice@example.com",
        service_type="Custom AI Solutions",
        date="2026-12-10",
        time_slot="10:00",
        db_path=db_path,
    )
    create_appointment(
        customer_name="Bob Jones",
        customer_phone="+923217654321",
        customer_email="bob.jones@corporate.com",
        service_type="RAG Systems",
        date="2026-12-11",
        time_slot="14:30",
        db_path=db_path,
    )

    # 2. Call logs containing contact details in transcript
    create_call_log(
        session_id="dash-call-1",
        interaction_type="voice",
        transcript="User: My phone is 03001234567 and email is alice@example.com\nAssistant: Recorded.",
        summary="Voice booking inquiry",
        escalated=1,
        db_path=db_path,
    )

    # 3. Security events containing attacker contact info
    create_security_event(
        event_type="prompt_injection",
        session_id="dash-sec-1",
        ip="127.0.0.1",
        detail="Blocked injection from attacker@evil.com with phone 03009998888",
        db_path=db_path,
    )

    monkeypatch.setenv("DB_PATH", db_path)
    monkeypatch.setenv("ADMIN_PASSWORD", "SuperSecureAdminPass99!")
    return db_path


def test_unauthenticated_initial_load(dashboard_db: str):
    """Unauthenticated initial load renders login form only; no KPI metrics or appointment tables."""
    at = AppTest.from_file(DASHBOARD_PATH, default_timeout=15)
    at.run()

    # Login form must be present
    assert len(at.text_input) == 1
    assert "Ops Authentication" in at.title[0].value

    # Telemetry and data tables must NOT be rendered
    assert len(at.metric) == 0
    assert len(at.dataframe) == 0
    assert not at.sidebar.radio


def test_wrong_password_keeps_dashboard_locked(dashboard_db: str):
    """Incorrect password keeps dashboard locked and presents an error message."""
    at = AppTest.from_file(DASHBOARD_PATH, default_timeout=15)
    at.run()

    at.text_input[0].input("incorrect_password")
    at.button[0].click().run()

    # Must show error message
    assert len(at.error) > 0
    assert "Invalid administrator password" in at.error[0].value

    # Dashboard data must remain locked
    assert len(at.metric) == 0
    assert len(at.dataframe) == 0


def test_empty_or_placeholder_admin_password_refuses_login(dashboard_db: str, monkeypatch):
    """Placeholder or empty ADMIN_PASSWORD renders configuration warning and stops execution."""
    # Test .env.example placeholder
    monkeypatch.setenv("ADMIN_PASSWORD", "admin_secure_password_change_me")
    at = AppTest.from_file(DASHBOARD_PATH, default_timeout=15)
    at.run()

    assert len(at.error) > 0
    assert "Configuration Warning" in at.error[0].value
    assert len(at.text_input) == 0

    # Test empty string
    monkeypatch.setenv("ADMIN_PASSWORD", "")
    at2 = AppTest.from_file(DASHBOARD_PATH, default_timeout=15)
    at2.run()

    assert len(at2.error) > 0
    assert "Configuration Warning" in at2.error[0].value
    assert len(at2.text_input) == 0


def test_correct_password_renders_navigation_and_masks_pii(dashboard_db: str):
    """Correct password renders sidebar navigation, KPI cards, and masks all PII in data tables."""
    at = AppTest.from_file(DASHBOARD_PATH, default_timeout=15)
    at.run()

    # Enter valid password
    at.text_input[0].input("SuperSecureAdminPass99!")
    at.button[0].click().run()

    # Overview page: 5 KPI metric cards
    assert len(at.metric) == 5
    assert at.sidebar.radio[0].value == "Overview"
    assert len(at.dataframe) >= 2

    # Check Overview dataframes for strict PII masking
    for df_element in at.dataframe:
        df_str = df_element.value.to_string()
        assert "03001234567" not in df_str
        assert "alice@example.com" not in df_str
        assert "+923217654321" not in df_str
        assert "bob.jones@corporate.com" not in df_str
        assert "attacker@evil.com" not in df_str
        assert "03009998888" not in df_str

    # Navigate to Appointments page
    at.sidebar.radio[0].set_value("Appointments").run()
    assert at.sidebar.radio[0].value == "Appointments"
    assert len(at.dataframe) == 1
    df_apts = at.dataframe[0].value.to_string()
    assert "03001234567" not in df_apts
    assert "alice@example.com" not in df_apts
    assert "+923217654321" not in df_apts
    assert "bob.jones@corporate.com" not in df_apts

    # Navigate to Conversations page
    at.sidebar.radio[0].set_value("Conversations").run()
    assert at.sidebar.radio[0].value == "Conversations"
    assert len(at.dataframe) == 1
    df_calls = at.dataframe[0].value.to_string()
    assert "03001234567" not in df_calls
    assert "alice@example.com" not in df_calls

    # Navigate to Security & Activity Logs page
    at.sidebar.radio[0].set_value("Security & Activity Logs").run()
    assert at.sidebar.radio[0].value == "Security & Activity Logs"
    for df_element in at.dataframe:
        df_str = df_element.value.to_string()
        assert "attacker@evil.com" not in df_str
        assert "03009998888" not in df_str

    # Navigate to Settings page
    at.sidebar.radio[0].set_value("Settings").run()
    assert at.sidebar.radio[0].value == "Settings"
    all_rendered_text = " ".join(
        [m.value for m in at.markdown]
        + [s.value for s in at.subheader]
        + [t.value for t in at.title]
    )
    # Password must NEVER be exposed
    assert "SuperSecureAdminPass99!" not in all_rendered_text


def test_xss_escaped_in_call_log_summary(dashboard_db: str):
    """call_log summary containing <script>alert(1)</script> is HTML-escaped in rendered output."""
    create_call_log(
        session_id="dash-xss-1",
        interaction_type="text",
        transcript="User: Hello",
        summary="<script>alert(1)</script>",
        escalated=0,
        db_path=dashboard_db,
    )

    at = AppTest.from_file(DASHBOARD_PATH, default_timeout=15)
    at.run()

    at.text_input[0].input("SuperSecureAdminPass99!")
    at.button[0].click().run()

    rendered_markdown = "\n".join(m.value for m in at.markdown)
    assert "<script>alert(1)</script>" not in rendered_markdown
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in rendered_markdown
