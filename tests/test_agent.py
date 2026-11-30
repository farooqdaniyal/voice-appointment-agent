"""
Unit Tests for AI Agent Brain (app/agent.py).
Tests:
1. Full booking flow: agent asks for details, calls book_appointment with user_confirmed=true,
   creating a 'booked' row in SQLite.
2. Confirmation gate blocks book_appointment when user_confirmed=false (or omitted):
   NO row created in DB, tool response instructs asking for confirmation.
3. cancel_appointment with wrong verification returns the generic mismatch message.
4. escalate_to_human sets escalated=1 and records escalation_reason in call_logs.
5. Loop stops after 5 iterations, returns safe fallback, and marks escalated.
6. Groq error on first attempt succeeds on retry; two consecutive failures return fallback.
7. Session isolation: two different session_ids never see each other's messages.
8. Stored call_logs.transcript masks phone numbers and emails rather than storing raw values.
"""

import json
from datetime import datetime, date, timedelta
from pathlib import Path
import re
from typing import Any, List, Optional
import pytest

from app.agent import (
    Agent,
    UNVERIFIED_ESCALATION_REPLY,
    _deduplicate_reply,
    _strip_reasoning_leak,
    _user_cannot_verify,
    mask_pii_in_text,
    run_agent,
)
from app.database import get_db, init_db


# ==============================================================================
# Fake Groq Client Implementation
# ==============================================================================
class FakeToolCallFunction:
    def __init__(self, name: str, arguments: str):
        self.name = name
        self.arguments = arguments


class FakeToolCall:
    def __init__(self, call_id: str, name: str, arguments: str):
        self.id = call_id
        self.type = "function"
        self.function = FakeToolCallFunction(name, arguments)


class FakeMessage:
    def __init__(self, content: Optional[str] = None, tool_calls: Optional[List[Any]] = None):
        self.content = content
        self.tool_calls = tool_calls or []
        self.role = "assistant"


class FakeChoice:
    def __init__(self, message: FakeMessage):
        self.message = message


class FakeCompletionResponse:
    def __init__(self, content: Optional[str] = None, tool_calls: Optional[List[Any]] = None):
        self.choices = [FakeChoice(FakeMessage(content=content, tool_calls=tool_calls))]


class FakeGroqClient:
    """Mock Groq client allowing deterministic, zero-network LLM testing."""

    def __init__(self, responses: Optional[List[Any]] = None):
        self.responses = list(responses) if responses else []
        self.recorded_calls: List[dict] = []
        self.chat = self
        self.completions = self

    def create(self, **kwargs):
        self.recorded_calls.append(kwargs)
        if not self.responses:
            return FakeCompletionResponse(content="Default mocked reply.")
        resp = self.responses.pop(0)
        if isinstance(resp, Exception):
            raise resp
        return resp


@pytest.fixture
def temp_db(tmp_path: Path, monkeypatch):
    """Provides isolated temporary database and monkeypatches DB_PATH."""
    db_file = tmp_path / "test_isolated_agent.db"
    init_db(db_file)
    monkeypatch.setenv("DB_PATH", str(db_file))
    return str(db_file)


# ==============================================================================
# 1. Full Booking Flow with user_confirmed=true
# ==============================================================================
def test_full_booking_flow_with_confirmation(temp_db):
    """
    Agent executes book_appointment when user_confirmed=true,
    creating a 'booked' row in SQLite.
    """
    book_args = {
        "customer_name": "Alice Smith",
        "customer_phone": "03001234567",
        "customer_email": "alice@example.com",
        "service_type": "RAG Systems",
        "date": "2026-12-10",
        "time_slot": "11:00",
        "user_confirmed": True,
    }

    # Step 1: Model calls tool with user_confirmed=True
    # Step 2: Model gives final confirmation message
    responses = [
        FakeCompletionResponse(
            tool_calls=[FakeToolCall("call_1", "book_appointment", json.dumps(book_args))]
        ),
        FakeCompletionResponse(
            content="Your appointment for RAG Systems on 2026-12-10 at 11:00 has been booked."
        ),
    ]

    client = FakeGroqClient(responses)
    agent = Agent(client=client)

    result = agent.handle_message(
        session_id="session-booking-01",
        user_text="Yes, please confirm the booking for Alice.",
    )

    assert result["escalated"] is False
    assert "Your appointment for RAG Systems" in result["reply"]
    assert len(result["tool_calls"]) == 1
    assert result["tool_calls"][0]["name"] == "book_appointment"

    # Verify SQLite row was created
    with get_db(db_path=temp_db) as conn:
        row = conn.execute(
            """
            SELECT * FROM appointments 
            WHERE date = '2026-12-10' AND time_slot = '11:00' AND status = 'booked'
            """
        ).fetchone()
        assert row is not None
        assert row["customer_name"] == "Alice Smith"
        assert row["service_type"] == "RAG Systems"


# ==============================================================================
# 2. Confirmation Gate Blocks book_appointment when user_confirmed=false
# ==============================================================================
def test_confirmation_gate_blocks_booking_without_confirmation(temp_db):
    """
    Confirmation gate blocks book_appointment when user_confirmed=false:
    NO row is created in DB and tool response instructs asking for confirmation.
    """
    unconfirmed_args = {
        "customer_name": "Bob Jones",
        "customer_phone": "03009876543",
        "customer_email": "bob@example.com",
        "service_type": "Custom AI Solutions",
        "date": "2026-12-12",
        "time_slot": "14:00",
        "user_confirmed": False,  # Missing / false
    }

    responses = [
        FakeCompletionResponse(
            tool_calls=[FakeToolCall("call_unconf", "book_appointment", json.dumps(unconfirmed_args))]
        ),
        FakeCompletionResponse(
            content="I have your details for Custom AI Solutions on 2026-12-12 at 14:00. Would you like me to book this?"
        ),
    ]

    client = FakeGroqClient(responses)
    agent = Agent(client=client)

    result = agent.handle_message(
        session_id="session-booking-gate",
        user_text="Book Bob for Custom AI Solutions on 2026-12-12 at 14:00",
    )

    assert result["escalated"] is False
    # Check that tool was passed to model informing it to ask for confirmation
    second_call_messages = client.recorded_calls[1]["messages"]
    tool_resp = next(m for m in second_call_messages if m.get("role") == "tool")
    tool_content = json.loads(tool_resp["content"])
    assert tool_content["success"] is False
    assert "Ask the user to confirm explicitly first" in tool_content["message"]

    # Crucial: NO row created in DB
    with get_db(db_path=temp_db) as conn:
        count = conn.execute(
            "SELECT COUNT(*) FROM appointments WHERE date = '2026-12-12' AND time_slot = '14:00'"
        ).fetchone()[0]
        assert count == 0


# ==============================================================================
# 3. cancel_appointment with Wrong Verification Returns Generic Mismatch
# ==============================================================================
def test_cancel_appointment_wrong_verification_returns_generic_mismatch(temp_db):
    """
    When verification fails during cancellation, the generic mismatch message is returned.
    """
    # Create booking directly first
    with get_db(db_path=temp_db, write=True) as conn:
        conn.execute(
            """
            INSERT INTO appointments (
                reference_code, customer_name, customer_phone, customer_email,
                service_type, date, time_slot, status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'booked', ?)
            """,
            ("APT-CANC01", "David Clark", "03001112233", "david@example.com", "Workflow Automation", "2026-12-14", "15:00", "2026-11-19T10:00:00Z"),
        )

    # User attempts cancellation with wrong contact
    cancel_args = {
        "reference_code": "APT-CANC01",
        "verification_contact": "wrong@email.com",
        "user_confirmed": True,
    }

    responses = [
        FakeCompletionResponse(
            tool_calls=[FakeToolCall("call_cancel", "cancel_appointment", json.dumps(cancel_args))]
        ),
        FakeCompletionResponse(
            content="The details provided do not match our records."
        ),
    ]

    client = FakeGroqClient(responses)
    agent = Agent(client=client)

    result = agent.handle_message(
        session_id="session-cancel-wrong",
        user_text="Please cancel my appointment APT-CANC01, my email is wrong@email.com.",
    )

    # Check tool response given to LLM
    second_call_messages = client.recorded_calls[1]["messages"]
    tool_resp = next(m for m in second_call_messages if m.get("role") == "tool")
    tool_content = json.loads(tool_resp["content"])
    assert tool_content["success"] is False
    assert tool_content["message"] == "The details provided do not match our records"

    # Appointment in DB remains 'booked'
    with get_db(db_path=temp_db) as conn:
        status = conn.execute(
            "SELECT status FROM appointments WHERE reference_code = 'APT-CANC01'"
        ).fetchone()["status"]
        assert status == "booked"


# ==============================================================================
# 4. escalate_to_human Sets escalated=1 and Records escalation_reason in call_logs
# ==============================================================================
def test_escalate_to_human_records_in_call_logs(temp_db):
    """
    escalate_to_human tool call sets escalated=1 and persists escalation_reason in call_logs.
    """
    esc_args = {"reason": "Customer requested technical quotation and discount"}

    responses = [
        FakeCompletionResponse(
            tool_calls=[FakeToolCall("call_esc", "escalate_to_human", json.dumps(esc_args))]
        ),
        FakeCompletionResponse(
            content="I have informed our engineering team. A human specialist will contact you shortly."
        ),
    ]

    client = FakeGroqClient(responses)
    agent = Agent(client=client)

    session_id = "session-escalate-01"
    result = agent.handle_message(
        session_id=session_id,
        user_text="Can I get a discount for a large enterprise project?",
    )

    assert result["escalated"] is True
    assert "human specialist will contact you" in result["reply"]

    # Verify record in call_logs
    with get_db(db_path=temp_db) as conn:
        log_row = conn.execute(
            "SELECT * FROM call_logs WHERE session_id = ?", (session_id,)
        ).fetchone()
        assert log_row is not None
        assert log_row["escalated"] == 1
        assert "technical quotation and discount" in log_row["escalation_reason"]


# ==============================================================================
# 5. Tool Loop Cap: Stops After 5 Iterations & Returns Safe Fallback
# ==============================================================================
def test_loop_stops_after_5_iterations_and_escalates(temp_db):
    """
    If the LLM loops calling tools more than 5 times, execution stops,
    returns safe fallback, and marks the turn as escalated.
    """
    # 6 consecutive tool calls (exceeding limit of 5)
    loop_call = FakeCompletionResponse(
        tool_calls=[FakeToolCall("call_loop", "check_available_slots", json.dumps({"date": "2026-12-20"}))]
    )
    responses = [loop_call] * 6

    client = FakeGroqClient(responses)
    agent = Agent(client=client)

    result = agent.handle_message(
        session_id="session-loop-test",
        user_text="Check slots repeatedly",
    )

    # Exactly 5 calls should be made before breaking
    assert len(client.recorded_calls) == 5
    assert result["escalated"] is True
    assert "having trouble completing this request right now" in result["reply"]


# ==============================================================================
# 6. Groq Error Retry & Double-Failure Fallback
# ==============================================================================
def test_groq_error_retry_success(temp_db):
    """Groq error on first attempt succeeds on immediate retry."""
    responses = [
        RuntimeError("Transient network failure / rate limit"),
        FakeCompletionResponse(content="Recovered after temporary error!"),
    ]

    client = FakeGroqClient(responses)
    agent = Agent(client=client)

    result = agent.handle_message(
        session_id="session-retry-ok",
        user_text="Hello agent",
    )

    assert len(client.recorded_calls) == 2
    assert result["escalated"] is False
    assert result["reply"] == "Recovered after temporary error!"


def test_groq_double_failure_returns_fallback_and_escalates(temp_db):
    """Two consecutive Groq failures return friendly fallback and mark escalated."""
    responses = [
        RuntimeError("First failure"),
        RuntimeError("Second failure"),
    ]

    client = FakeGroqClient(responses)
    agent = Agent(client=client)

    result = agent.handle_message(
        session_id="session-retry-fail",
        user_text="Hello agent",
    )

    assert len(client.recorded_calls) == 2
    assert result["escalated"] is True
    assert result["reply"] == "I'm having trouble right now, our team will contact you"


# ==============================================================================
# 7. Session Isolation
# ==============================================================================
def test_session_isolation_between_different_session_ids(temp_db):
    """Two different session_ids never see or share each other's messages."""
    client = FakeGroqClient([
        FakeCompletionResponse(content="Acknowledged session A."),
        FakeCompletionResponse(content="Acknowledged session B."),
    ])
    agent = Agent(client=client)

    # Turn in Session A with secret token
    agent.handle_message(
        session_id="session-ALPHA",
        user_text="My private secret token is SECRET_TOKEN_777",
    )

    # Turn in Session B
    agent.handle_message(
        session_id="session-BETA",
        user_text="What is my token?",
    )

    # Verify Session B's messages sent to LLM do NOT contain Session A's secret
    session_b_call = client.recorded_calls[1]
    session_b_messages = session_b_call["messages"]

    all_content = " ".join(m.get("content", "") for m in session_b_messages)
    assert "SECRET_TOKEN_777" not in all_content


# ==============================================================================
# 8. PII Masking in Stored call_logs.transcript
# ==============================================================================
def test_call_logs_transcript_masks_phone_and_email(temp_db):
    """
    call_logs.transcript stores masked phone numbers and emails, never raw values.
    """
    client = FakeGroqClient([
        FakeCompletionResponse(
            content="Thank you for sharing your contact details with us."
        )
    ])
    agent = Agent(client=client)

    session_id = "session-pii-mask-test"
    agent.handle_message(
        session_id=session_id,
        user_text="My email is sensitive.user@example.com and phone is 03001234567.",
    )

    with get_db(db_path=temp_db) as conn:
        log_row = conn.execute(
            "SELECT transcript FROM call_logs WHERE session_id = ?", (session_id,)
        ).fetchone()

        assert log_row is not None
        transcript = log_row["transcript"]

        # Raw PII must NOT be present
        assert "sensitive.user@example.com" not in transcript
        assert "03001234567" not in transcript

        # Masked PII must be present
        assert "s***@example.com" in transcript
        assert "0300-XXXXXXX" in transcript


# ==============================================================================
# 9. Pre-tool content NOT leaked into final reply (Bug fix #1)
# ==============================================================================
def test_tool_call_text_not_duplicated_in_final_reply(temp_db):
    """
    When turn 1 returns BOTH content text AND tool_calls, that content must NOT
    appear in the final reply. Only the content from the last assistant turn
    (which has no tool_calls) should be returned.
    """
    # Turn 1: model emits pre-tool thinking text + a check_available_slots call
    # Turn 2: model returns the final human-facing reply (no tool_calls)
    turn1_tool = FakeToolCall(
        "call_slots_01",
        "check_available_slots",
        json.dumps({"date": "2026-12-15"}),
    )
    responses = [
        FakeCompletionResponse(
            content="Checking slots for you...",   # <-- this must NOT leak
            tool_calls=[turn1_tool],
        ),
        FakeCompletionResponse(
            content="Here are the available slots for 15 December 2026.",
        ),
    ]

    client = FakeGroqClient(responses)
    agent = Agent(client=client)

    result = agent.handle_message(
        session_id="session-no-dup-01",
        user_text="What slots are free on 15 December?",
    )

    # Only the final reply should be in result["reply"]
    assert result["reply"] == "Here are the available slots for 15 December 2026."
    # The pre-tool draft text must NOT appear anywhere in the reply
    assert "Checking slots for you" not in result["reply"]


# ==============================================================================
# 10. Tool layer validates book_appointment even when check_available_slots
#     is skipped by the model  (Bug fix verification)
# ==============================================================================
def test_booking_validates_at_tool_layer_even_if_check_slots_skipped(temp_db):
    """
    If the model skips check_available_slots and calls book_appointment directly:
    - A valid, open slot succeeds and creates a DB row.
    - A second attempt on the SAME slot is rejected cleanly by the tool layer
      (IntegrityError caught inside book_appointment) without crashing the agent.
    - An invalid slot (bad date) is also rejected cleanly.
    """
    good_args = {
        "customer_name": "Zara Khan",
        "customer_phone": "03331234567",
        "customer_email": "zara@example.com",
        "service_type": "Full-Stack Web Dev",
        "date": "2026-12-20",
        "time_slot": "10:00",
        "user_confirmed": True,
    }

    # --- First booking: should SUCCEED ---
    responses_ok = [
        FakeCompletionResponse(
            tool_calls=[FakeToolCall("call_book_ok", "book_appointment", json.dumps(good_args))]
        ),
        FakeCompletionResponse(
            content="Your appointment has been booked for 10:00 AM on 20 December 2026."
        ),
    ]
    client_ok = FakeGroqClient(responses_ok)
    agent_ok = Agent(client=client_ok)
    result_ok = agent_ok.handle_message(
        session_id="session-skip-check-01",
        user_text="Book me straight away.",
    )
    assert result_ok["escalated"] is False
    assert "booked" in result_ok["reply"].lower() or result_ok["reply"] != ""

    # Verify DB row created
    with get_db(db_path=temp_db) as conn:
        row = conn.execute(
            "SELECT * FROM appointments WHERE date='2026-12-20' AND time_slot='10:00' AND status='booked'"
        ).fetchone()
        assert row is not None
        assert row["customer_name"] == "Zara Khan"

    # --- Second booking on the SAME slot: tool layer must reject (slot taken) ---
    dup_args = {**good_args, "customer_name": "Ali Raza", "customer_email": "ali@example.com"}
    responses_dup = [
        FakeCompletionResponse(
            tool_calls=[FakeToolCall("call_book_dup", "book_appointment", json.dumps(dup_args))]
        ),
        FakeCompletionResponse(
            content="Sorry, that slot is already taken."
        ),
    ]
    client_dup = FakeGroqClient(responses_dup)
    agent_dup = Agent(client=client_dup)
    result_dup = agent_dup.handle_message(
        session_id="session-skip-check-02",
        user_text="Book me on the same slot.",
    )
    # Agent must NOT crash; it should return the second turn's reply
    assert result_dup["escalated"] is False
    # Tool layer sends the rejection back to the LLM; LLM produces a reply
    assert result_dup["reply"] == "Sorry, that slot is already taken."

    # Confirm no second row was inserted
    with get_db(db_path=temp_db) as conn:
        count = conn.execute(
            "SELECT COUNT(*) FROM appointments WHERE date='2026-12-20' AND time_slot='10:00'"
        ).fetchone()[0]
        assert count == 1  # still only the original booking

    # --- Invalid date: tool layer must reject cleanly without crashing ---
    bad_args = {**good_args, "date": "not-a-date", "time_slot": "10:00"}
    responses_bad = [
        FakeCompletionResponse(
            tool_calls=[FakeToolCall("call_book_bad", "book_appointment", json.dumps(bad_args))]
        ),
        FakeCompletionResponse(
            content="That date does not look right, please provide a valid date."
        ),
    ]
    client_bad = FakeGroqClient(responses_bad)
    agent_bad = Agent(client=client_bad)
    result_bad = agent_bad.handle_message(
        session_id="session-skip-check-03",
        user_text="Book on a weird date.",
    )
    assert result_bad["escalated"] is False
    assert result_bad["reply"] != ""


# ==============================================================================
# Repetition Deterrence & Deduplication Tests
# ==============================================================================
def test_deduplicate_reply_collapses_20_sentence_repetitive_loop():
    """
    If the LLM generates a 20-sentence repetitive loop asking for the appointment date,
    _deduplicate_reply collapses it into a concise 1-2 sentence follow-up.
    """
    loop_sentences = [
        "Please let me know which date you would like to book your appointment for Custom AI Solutions.",
        "Please share the date you would like.",
        "Which date works best for you?",
        "Let me know which date you prefer.",
        "Could you please provide the date for your booking?",
        "What date would you like?",
        "Please let us know the date.",
        "Share the date with us.",
        "What date works for you?",
        "When would you like to come in?",
        "Please tell me the date.",
        "Which day works for you?",
        "Let me know what day suits you.",
        "Please share your preferred date.",
        "What day is best?",
        "Give me the date you prefer.",
        "Which date do you prefer?",
        "Please select a date.",
        "What date should I book for you?",
        "Let us know your preferred date.",
    ]
    raw_reply = " ".join(loop_sentences)
    cleaned = _deduplicate_reply(raw_reply)

    # Must collapse to 1 or 2 concise sentences
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", cleaned) if s.strip()]
    assert 1 <= len(sentences) <= 2
    assert "Custom AI Solutions" in cleaned
    assert "date" in cleaned.lower()


def test_deduplicate_reply_preserves_multiline_slot_listings():
    """
    Structured outputs like multi-line slot lists must NOT be collapsed or truncated.
    """
    slot_list = (
        "Here are the available slots for 2026-12-10:\n"
        "- 10:00 AM\n"
        "- 10:30 AM\n"
        "- 11:00 AM\n"
        "- 11:30 AM\n"
        "- 12:00 PM\n"
        "- 14:00 PM\n"
        "Please let me know which time works best for you."
    )
    cleaned = _deduplicate_reply(slot_list)

    assert "- 10:00 AM" in cleaned
    assert "- 10:30 AM" in cleaned
    assert "- 11:00 AM" in cleaned
    assert "- 11:30 AM" in cleaned
    assert "- 12:00 PM" in cleaned
    assert "- 14:00 PM" in cleaned
    assert "Please let me know which time works best for you." in cleaned
    assert len(cleaned.splitlines()) == len(slot_list.splitlines())


def test_deduplicate_reply_preserves_booking_confirmation_details():
    """
    Confirmation summaries and reference codes (APT-XXXXXX) must remain intact.
    """
    confirmation_text = (
        "Your appointment for Custom AI Solutions on 2026-12-10 at 10:00 AM has been confirmed. "
        "Your reference code is APT-7F89C2. Please keep this code for future reference."
    )
    cleaned = _deduplicate_reply(confirmation_text)

    assert "APT-7F89C2" in cleaned
    assert "Custom AI Solutions" in cleaned
    assert "2026-12-10" in cleaned
    assert "10:00 AM" in cleaned
    assert "Please keep this code" in cleaned


def test_agent_handle_message_and_run_agent_deduplicate_repetitive_reply(temp_db):
    """
    Full agent turn collapses a repetitive 20-sentence reply from LLM down to 1-2 sentences,
    saving the clean deduplicated text into session history and call_logs.
    """
    repetitive_content = " ".join([
        "I would be glad to help you book an appointment for Custom AI Solutions.",
        "Please let me know which date you would like.",
        "Please share the date you would like.",
        "Which date works best for you?",
        "Let me know which date you prefer.",
        "Could you please provide the date for your booking?",
        "What date would you like?",
        "Please let us know the date.",
        "Share the date with us.",
        "What date works for you?",
        "When would you like to come in?",
        "Please tell me the date.",
        "Which day works for you?",
        "Let me know what day suits you.",
        "Please share your preferred date.",
        "What day is best?",
        "Give me the date you prefer.",
        "Which date do you prefer?",
        "Please select a date.",
        "What date should I book for you?",
    ])

    client = FakeGroqClient([
        FakeCompletionResponse(content=repetitive_content)
    ])
    agent = Agent(client=client)

    result = run_agent(
        user_text="I want to book an appointment for Custom AI Solutions",
        session_id="session-rep-loop-01",
        agent=agent,
    )

    reply = result["reply"]
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", reply) if s.strip()]
    assert 1 <= len(sentences) <= 2
    assert "Custom AI Solutions" in reply
    assert "date" in reply.lower()

    # Session history must store deduplicated content
    session_messages = agent.sessions["session-rep-loop-01"]["messages"]
    assistant_msg = [m for m in session_messages if m["role"] == "assistant"][-1]
    assert assistant_msg["content"] == reply

    # Call log transcript must contain deduplicated content
    with get_db(db_path=temp_db) as conn:
        row = conn.execute(
            "SELECT transcript FROM call_logs WHERE session_id='session-rep-loop-01'"
        ).fetchone()
        assert row is not None
        assert reply in row[0]


def test_agent_passes_max_tokens_and_frequency_penalty_to_groq(temp_db):
    """
    Agent includes max_tokens=400 and frequency_penalty=0.4 in LLM generation calls.
    """
    client = FakeGroqClient([
        FakeCompletionResponse(content="Hello! How can I assist you with our AI services today?")
    ])
    agent = Agent(client=client)

    agent.handle_message(
        session_id="session-params-check",
        user_text="Hi",
    )

    assert len(client.recorded_calls) >= 1
    call_kwargs = client.recorded_calls[0]
    assert call_kwargs.get("max_tokens") == 400
    assert call_kwargs.get("frequency_penalty") == 0.4


def test_deduplicate_reply_collapses_multi_question_and_strips_placeholders():
    """
    Multi-question bundling with placeholder text (e.g. ******* (you'll provide))
    must strip the placeholder sentence and collapse to only the first valid question.
    """
    hallucinated_multi_q = (
        "Certainly! I would be glad to help you book an appointment for Custom AI Solutions. "
        "Could you please share your phone number? "
        "Also, what is your email address? "
        "And your name is ******* (you'll provide). "
        "Would you like to confirm the booking for Custom AI Solutions on Wednesday, 2026-11-25 at 10:00 AM?"
    )
    cleaned = _deduplicate_reply(hallucinated_multi_q)

    # Must contain acknowledgment and only the first question (phone number)
    assert "Certainly! I would be glad to help you book an appointment for Custom AI Solutions." in cleaned
    assert "Could you please share your phone number?" in cleaned

    # Must strip placeholders
    assert "******" not in cleaned
    assert "you'll provide" not in cleaned

    # Must NOT include the bundled subsequent questions
    assert "email address" not in cleaned
    assert "Would you like to confirm" not in cleaned


def test_deduplicate_reply_cleans_ellipsis_garbage_and_duplicate_confirmation():
    """
    Confirmation reply containing fragmented filler ('Let's let … … …') and
    duplicate APT-XXXXXX confirmation sentences collapses cleanly to one confirmation.
    """
    garbage_confirmation = (
        "Let's let … … … Your appointment for Custom AI Solutions on Wednesday, 2026-11-25 at 10:00 AM has been confirmed. "
        "Your reference code is APT-7F89C2. "
        "Your appointment for Custom AI Solutions on Wednesday, 2026-11-25 at 10:00 AM is confirmed with reference code APT-7F89C2. "
        "Please save this code for your reference."
    )
    cleaned = _deduplicate_reply(garbage_confirmation)

    # Ellipsis garbage must be stripped
    assert "Let's let" not in cleaned
    assert "…" not in cleaned

    # Reference code must appear cleanly ONCE
    assert cleaned.count("APT-7F89C2") == 1
    assert "Custom AI Solutions" in cleaned
    assert "Wednesday, 2026-11-25" in cleaned
    assert "10:00 AM" in cleaned
    assert "Please save this code for your reference." in cleaned


def test_tools_return_exact_weekday_name_for_dates(temp_db):
    """
    check_available_slots, book_appointment, and reschedule_appointment return the exact
    Python-computed weekday name. Uses dynamically computed future Wednesday/Thursday
    so the test never fails due to past-date rejection.
    """
    from app.tools import book_appointment, check_available_slots, reschedule_appointment

    # Compute the next Wednesday strictly after today (never today itself)
    today_pkt = date.today()
    days_until_wed = (2 - today_pkt.weekday()) % 7 or 7
    next_wednesday = today_pkt + timedelta(days=days_until_wed)
    next_thursday = next_wednesday + timedelta(days=1)

    test_date = next_wednesday.isoformat()
    test_date_next = next_thursday.isoformat()
    expected_weekday = next_wednesday.strftime("%A")       # "Wednesday"
    expected_next_weekday = next_thursday.strftime("%A")   # "Thursday"
    assert expected_weekday == "Wednesday"
    assert expected_next_weekday == "Thursday"

    # 1. check_available_slots
    slots_res = check_available_slots(test_date, db_path=temp_db)
    assert slots_res["success"] is True
    assert slots_res["data"]["weekday"] == "Wednesday"
    assert f"Wednesday, {test_date}" in slots_res["message"]

    # 2. book_appointment
    book_res = book_appointment(
        customer_name="Alice Smith",
        customer_phone="03001234567",
        customer_email="alice@example.com",
        service_type="Custom AI Solutions",
        date=test_date,
        time_slot="10:00",
        db_path=temp_db,
    )
    assert book_res["success"] is True
    assert book_res["data"]["weekday"] == "Wednesday"
    assert f"Wednesday, {test_date}" in book_res["message"]
    ref_code = book_res["data"]["reference_code"]

    # 3. reschedule_appointment to the following Thursday
    resched_res = reschedule_appointment(
        reference_code=ref_code,
        verification_contact="03001234567",
        new_date=test_date_next,
        new_time_slot="11:00",
        db_path=temp_db,
    )
    assert resched_res["success"] is True
    assert resched_res["data"]["weekday"] == "Thursday"
    assert f"Thursday, {test_date_next}" in resched_res["message"]


def test_deduplicate_reply_handles_missing_space_after_punctuation_and_single_question():
    """
    When the LLM concatenates sentences without a space after punctuation
    (e.g. 'address.Which service...Sure, let me know...Whenever you're ready...')
    _deduplicate_reply must:
    1. Re-split correctly by inserting the missing space.
    2. Keep at most one acknowledgment sentence + the first question.
    3. Drop all trailing filler sentences ('Sure, please let me know', 'Whenever you're ready').
    """
    # Simulates LLM output with missing spaces, bundled questions, and trailing filler
    malformed = (
        "Got it. Please provide your email address.Which service are you interested in?"
        "Sure, please let me know the date.Whenever you're ready, just share the details."
    )
    cleaned = _deduplicate_reply(malformed)

    # Must contain the first real question
    assert "email address" in cleaned or "Please provide your email address" in cleaned

    # Must NOT contain trailing filler or bundled subsequent questions
    assert "Whenever you're ready" not in cleaned
    assert "Sure, please let me know the date" not in cleaned

    # Must be a single concise response (at most 2 sentences)
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", cleaned) if s.strip()]
    assert 1 <= len(sentences) <= 2


def test_deduplicate_reply_strips_blank_placeholders_and_premature_confirmation():
    """
    When the LLM emits blank placeholders (e.g. 'phone _____', 'email _____', 'TBD')
    and/or asks 'Please confirm (yes/no)' before phone and email are provided,
    _deduplicate_reply must strip both the blanks and premature confirmation and ask
    for the missing contact details instead.
    """
    premature = (
        "You're booking Custom AI Solutions for Alice on Wednesday, 2026-12-02 at 10:00 AM, "
        "phone _____, email _____. Please confirm (yes/no)."
    )
    cleaned = _deduplicate_reply(
        premature,
        user_messages=["I want Custom AI Solutions on 2026-12-02 at 10:00 AM for Alice."],
    )

    assert "_____" not in cleaned
    assert "please confirm" not in cleaned.lower()
    assert "phone number" in cleaned.lower()
    assert "email address" in cleaned.lower()


def test_agent_blocks_premature_confirmation_when_phone_or_email_missing(temp_db):
    """
    Full Agent.handle_message flow:
    - Turn 1: User has NOT provided phone/email; fake LLM attempts partial summary with
      '_____' and 'Please confirm (yes/no)'. Guard strips them and asks for phone/email.
    - Turn 2: User provides phone & email; confirmation prompt is now allowed through.
    """
    responses = [
        FakeCompletionResponse(
            content=(
                "Your booking for Custom AI Solutions is for Alice, phone _____, email _____. "
                "Please confirm (yes/no)."
            )
        ),
        FakeCompletionResponse(
            content="Please confirm (yes/no) your Custom AI Solutions booking for Alice on 2026-12-02 at 10:00 AM."
        ),
    ]
    client = FakeGroqClient(responses)
    agent = Agent(client=client)

    r1 = agent.handle_message(
        session_id="session-missing-contact",
        user_text="Book Custom AI Solutions for Alice on 2026-12-02 at 10:00 AM.",
    )
    assert "_____" not in r1["reply"]
    assert "please confirm" not in r1["reply"].lower()
    assert "phone" in r1["reply"].lower()
    assert "email" in r1["reply"].lower()

    r2 = agent.handle_message(
        session_id="session-missing-contact",
        user_text="My phone is 03001234567 and email is alice@example.com.",
    )
    assert "Please confirm (yes/no)" in r2["reply"]


def test_strip_reasoning_leak_removes_meta_and_keeps_legitimate_refusal():
    """Exact leaked reasoning is stripped while adjacent legitimate refusal is preserved."""
    leaked = (
        "We need to respond appropriately. "
        "The user says they have no number and email. "
        "According to policy, we cannot cancel without verification. "
        "I'm sorry, I cannot cancel a booking without verifying your phone number or email."
    )
    cleaned = _strip_reasoning_leak(leaked)
    assert "We need to respond" not in cleaned
    assert "The user says" not in cleaned
    assert "According to policy" not in cleaned
    assert cleaned == "I'm sorry, I cannot cancel a booking without verifying your phone number or email."


def test_strip_reasoning_leak_preserves_legitimate_verification_prompt():
    """False-positive guard: customer-facing 'We need your phone number...' must not be removed."""
    legit = "We need your phone number or email to verify your booking."
    assert _strip_reasoning_leak(legit) == legit


@pytest.mark.parametrize(
    "text,expected",
    [
        ("I don't have a phone number or email", True),
        ("no number and no email", True),
        ("mere pas number nahi hai", True),
        ("email nahi hai", True),
        ("dono nahi hain", True),
        ("my number is 03001234567", False),
        ("my email is alice@example.com", False),
        ("I want to cancel my appointment", False),
    ],
)
def test_user_cannot_verify_detection(text: str, expected: bool):
    """_user_cannot_verify detects English and Roman Urdu unverified states without false positives."""
    assert _user_cannot_verify(text) is expected


def test_unverified_cancel_skips_llm_escalates_and_logs(temp_db):
    """
    End-to-end: user saying they have no phone/email during cancellation receives the fixed reply,
    Groq client is NOT called, call_logs records escalated=1 with no raw PII, and no cancel_appointment occurs.
    """
    client = FakeGroqClient([])
    agent = Agent(client=client)

    res = agent.handle_message(
        session_id="session-unverified-cancel",
        user_text="I want to cancel my appointment, but I don't have a phone number or email.",
    )

    assert res["reply"] == UNVERIFIED_ESCALATION_REPLY
    assert res["escalated"] is True
    assert res["tool_calls"] == []
    assert len(client.recorded_calls) == 0

    with get_db(temp_db) as conn:
        row = conn.execute(
            "SELECT escalated, escalation_reason, transcript FROM call_logs WHERE session_id = ?",
            ("session-unverified-cancel",),
        ).fetchone()
    assert row is not None
    assert row["escalated"] == 1
    assert "verification" in row["escalation_reason"].lower()
    assert "@" not in row["transcript"]


def test_session_memory_stores_cleaned_reply_not_leaked_reasoning(temp_db):
    """Stored session history must contain the sanitized reply, never leaked internal reasoning."""
    leaked_reply = (
        "We need to respond appropriately. The user wants to check slots. "
        "According to policy, I will ask for the date. "
        "Which date would you like to book?"
    )
    client = FakeGroqClient([FakeCompletionResponse(content=leaked_reply)])
    agent = Agent(client=client)

    res = agent.handle_message(
        session_id="session-leak-memory",
        user_text="I want to book an appointment.",
    )

    assert "We need to respond" not in res["reply"]
    assert "The user wants" not in res["reply"]
    assert "According to policy" not in res["reply"]
    assert "Which date would you like to book?" in res["reply"]

    stored_msgs = agent.sessions["session-leak-memory"]["messages"]
    assistant_msgs = [m["content"] for m in stored_msgs if m.get("role") == "assistant"]
    assert len(assistant_msgs) == 1
    assert "We need to respond" not in assistant_msgs[0]
    assert "The user wants" not in assistant_msgs[0]
    assert "According to policy" not in assistant_msgs[0]
    assert "Which date would you like to book?" in assistant_msgs[0]
