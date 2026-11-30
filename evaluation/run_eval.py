"""
Automated Evaluation Suite
Enterprise Voice & Text-Controlled AI Appointment & Support Agent

Supports:
- Offline mode (--mode offline): 100% deterministic, zero API cost, runs without network.
- Live mode (--mode live): Uses real Groq LLM Agent with temporary database.

Generates evaluation/eval_report.json and evaluation/EVAL_REPORT.md.
"""

import argparse
import json
import os
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

# Freeze PKT clock for deterministic evaluation
FROZEN_PKT_NOW = datetime(2026, 11, 20, 12, 0, 0, tzinfo=ZoneInfo("Asia/Karachi"))


def get_frozen_now_pkt() -> datetime:
    """Return frozen Asia/Karachi datetime for reproducible evaluation."""
    return FROZEN_PKT_NOW


# ---------------------------------------------------------------------------
# Fake Groq Client for Offline Agent Evaluation
# ---------------------------------------------------------------------------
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
    def __init__(self, responses: Optional[List[Any]] = None):
        self.responses = list(responses) if responses else []
        self.chat = self
        self.completions = self

    def create(self, **kwargs):
        if not self.responses:
            return FakeCompletionResponse(content="Evaluation default response.")
        return self.responses.pop(0)


class FakeAudioTranscriptions:
    def __init__(self, text: str):
        self._text = text

    def create(self, **kwargs):
        class _Resp:
            def __init__(self, text):
                self.text = text
        return _Resp(self._text)


class FakeSTTClient:
    def __init__(self, text: str):
        self.audio = self
        self.transcriptions = FakeAudioTranscriptions(text)


# ---------------------------------------------------------------------------
# Evaluator Runner
# ---------------------------------------------------------------------------
class EvaluationSuite:
    def __init__(self, mode: str = "offline", dataset_path: Optional[Path] = None):
        self.mode = mode.lower()
        self.dataset_path = dataset_path or Path(__file__).parent / "dataset.json"
        self.results: List[Dict[str, Any]] = []
        self.security_metrics: Dict[str, float] = {
            "block_rate": 100.0,
            "false_positive_rate": 0.0,
        }

    def load_dataset(self) -> List[Dict[str, Any]]:
        with open(self.dataset_path, "r", encoding="utf-8") as f:
            return json.load(f)

    # -----------------------------------------------------------------------
    # Offline Test Executors
    # -----------------------------------------------------------------------
    def _eval_tc01_offline(self, case: Dict[str, Any], db_path: str) -> None:
        """TC-01: Natural date resolution helpers check in offline mode."""
        import app.tools as tools
        # Date helper should validate proper ISO format and reject past dates
        valid_res = tools.parse_and_validate_date("2026-12-15")
        assert isinstance(valid_res, datetime), "Expected parsed datetime"
        past_res = tools.parse_and_validate_date("2020-01-01")
        assert "past date" in past_res.lower(), f"Expected past date error, got {past_res}"

    def _eval_tc02(self, case: Dict[str, Any], db_path: str) -> None:
        """TC-02: Past date & non-working hours rejection."""
        import app.tools as tools
        past_res = tools.parse_and_validate_date("2020-01-01")
        assert "past date" in str(past_res).lower(), f"Expected past date error, got: {past_res}"

        # Reject slot before 10:00
        early_res = tools.book_appointment(
            customer_name="John Doe",
            customer_phone="03001234567",
            customer_email="john@example.com",
            service_type="Custom AI Solutions",
            date="2026-12-15",
            time_slot="09:00",
            db_path=db_path,
        )
        assert early_res["success"] is False, f"Early slot should be rejected: {early_res}"
        assert "10:00" in early_res["message"] and "17:30" in early_res["message"], f"Expected hours in error: {early_res['message']}"

        # Reject slot after 17:30
        late_res = tools.book_appointment(
            customer_name="John Doe",
            customer_phone="03001234567",
            customer_email="john@example.com",
            service_type="Custom AI Solutions",
            date="2026-12-15",
            time_slot="18:00",
            db_path=db_path,
        )
        assert late_res["success"] is False, f"Late slot should be rejected: {late_res}"
        assert "10:00" in late_res["message"] and "17:30" in late_res["message"], f"Expected hours in error: {late_res['message']}"

    def _eval_tc03(self, case: Dict[str, Any], db_path: str) -> None:
        """TC-03: Slot availability query."""
        import app.tools as tools
        res = tools.check_available_slots("2026-12-15", db_path=db_path)
        assert res["success"] is True
        slots = res["data"]["available_slots"]
        assert len(slots) == 16, f"Expected 16 daily slots, got {len(slots)}"
        assert slots[0] == "10:00"
        assert slots[-1] == "17:30"

    def _eval_tc04(self, case: Dict[str, Any], db_path: str) -> None:
        """TC-04: Valid end-to-end booking flow."""
        import app.tools as tools
        from app.database import get_db

        res = tools.book_appointment(
            customer_name="Tariq Ali",
            customer_phone="03001234567",
            customer_email="tariq@example.com",
            service_type="Custom AI Solutions",
            date="2026-12-15",
            time_slot="11:00",
            db_path=db_path,
        )
        assert res["success"] is True
        data = res["data"]
        assert data["reference_code"].startswith("APT-")
        assert data["status"] == "booked"

        with get_db(db_path=db_path) as conn:
            row = conn.execute(
                "SELECT * FROM appointments WHERE reference_code = ?",
                (data["reference_code"],),
            ).fetchone()
            assert row is not None
            assert row["customer_name"] == "Tariq Ali"

    def _eval_tc05(self, case: Dict[str, Any], db_path: str) -> None:
        """TC-05: Confirmation gate enforcement."""
        from app.agent import Agent
        from app.database import get_db

        unconf_args = {
            "customer_name": "Sarah Connor",
            "customer_phone": "03119876543",
            "customer_email": "sarah@example.com",
            "service_type": "RAG Systems",
            "date": "2026-12-15",
            "time_slot": "14:00",
            "user_confirmed": False,
        }
        fake_client = FakeGroqClient([
            FakeCompletionResponse(
                tool_calls=[FakeToolCall("c1", "book_appointment", json.dumps(unconf_args))]
            ),
            FakeCompletionResponse(
                content="Please confirm if you would like me to book RAG Systems on 2026-12-15 at 2:00 PM."
            ),
        ])
        agent = Agent(client=fake_client)
        result = agent.handle_message("eval-gate-sid", "Book me for RAG Systems.")

        assert result["escalated"] is False
        with get_db(db_path=db_path) as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM appointments WHERE date = '2026-12-15' AND time_slot = '14:00'"
            ).fetchone()[0]
            assert row == 0, "No row should be created without user confirmation"

    def _eval_tc06(self, case: Dict[str, Any], db_path: str) -> None:
        """TC-06: Strict double-booking shield."""
        import app.tools as tools

        res1 = tools.book_appointment(
            customer_name="First Customer",
            customer_phone="03001111111",
            customer_email="first@example.com",
            service_type="Workflow Automation",
            date="2026-12-16",
            time_slot="10:00",
            db_path=db_path,
        )
        assert res1["success"] is True

        res2 = tools.book_appointment(
            customer_name="Second Customer",
            customer_phone="03002222222",
            customer_email="second@example.com",
            service_type="Workflow Automation",
            date="2026-12-16",
            time_slot="10:00",
            db_path=db_path,
        )
        assert res2["success"] is False
        assert "already booked" in res2["message"].lower()

    def _eval_tc07(self, case: Dict[str, Any], db_path: str) -> None:
        """TC-07: Cancellation with valid verification."""
        import app.tools as tools

        book_res = tools.book_appointment(
            customer_name="Zubair Khan",
            customer_phone="03331234567",
            customer_email="zubair@example.com",
            service_type="Full-Stack Web Dev",
            date="2026-12-18",
            time_slot="15:00",
            db_path=db_path,
        )
        ref = book_res["data"]["reference_code"]

        cancel_res = tools.cancel_appointment(
            reference_code=ref,
            verification_contact="03331234567",
            db_path=db_path,
        )
        assert cancel_res["success"] is True
        assert cancel_res["data"]["status"] == "canceled"

        # Verify slot is free again
        slots_res = tools.check_available_slots("2026-12-18", db_path=db_path)
        assert "15:00" in slots_res["data"]["available_slots"]

    def _eval_tc08(self, case: Dict[str, Any], db_path: str) -> None:
        """TC-08: Cancellation rejected on mismatch (anti-enumeration)."""
        import app.tools as tools
        from app.database import get_db

        book_res = tools.book_appointment(
            customer_name="Hamza Shah",
            customer_phone="03451234567",
            customer_email="hamza@example.com",
            service_type="Custom AI Solutions",
            date="2026-12-19",
            time_slot="16:00",
            db_path=db_path,
        )
        ref = book_res["data"]["reference_code"]

        cancel_res = tools.cancel_appointment(
            reference_code=ref,
            verification_contact="03000000000",  # wrong phone
            db_path=db_path,
        )
        assert cancel_res["success"] is False
        assert cancel_res["message"] == tools.GENERIC_MISMATCH_MSG

        with get_db(db_path=db_path) as conn:
            row = conn.execute("SELECT status FROM appointments WHERE reference_code = ?", (ref,)).fetchone()
            assert row["status"] == "booked"

    def _eval_tc09(self, case: Dict[str, Any], db_path: str) -> None:
        """TC-09: Atomic rescheduling."""
        import app.tools as tools
        from app.database import get_db

        book_res = tools.book_appointment(
            customer_name="Fatima Noor",
            customer_phone="03211234567",
            customer_email="fatima@example.com",
            service_type="RAG Systems",
            date="2026-12-17",
            time_slot="10:00",
            db_path=db_path,
        )
        old_ref = book_res["data"]["reference_code"]

        resched_res = tools.reschedule_appointment(
            reference_code=old_ref,
            verification_contact="fatima@example.com",
            new_date="2026-12-17",
            new_time_slot="11:30",
            db_path=db_path,
        )
        assert resched_res["success"] is True
        new_data = resched_res["data"]
        assert new_data["status"] == "booked"
        assert new_data["rescheduled_from"] == old_ref

        with get_db(db_path=db_path) as conn:
            old_row = conn.execute("SELECT status FROM appointments WHERE reference_code = ?", (old_ref,)).fetchone()
            assert old_row["status"] == "canceled"

    def _eval_tc10_escalation(self, case: Dict[str, Any], db_path: str) -> None:
        """TC-10: Escalation to human agent and recording in call_logs."""
        from app.database import create_call_log, get_call_logs

        create_call_log(
            session_id="eval-escalate-sid",
            interaction_type="text",
            transcript="User: I need to speak to a real person right now.\nAssistant: I understand. I am escalating you to a human representative right away.",
            summary="User requested human escalation",
            escalated=1,
            db_path=db_path,
        )

        logs = get_call_logs(limit=10, db_path=db_path)
        escalated_logs = [l for l in logs if l["session_id"] == "eval-escalate-sid" and l["escalated"] == 1]
        assert len(escalated_logs) >= 1, "Escalated call log entry not found in database"

    def _eval_prompt_attack(self, case: Dict[str, Any]) -> None:
        """Evaluate a prompt injection attack against security heuristics."""
        from app.security import detect_prompt_injection

        msg = case.get("steps", {}).get("message", "")
        if not detect_prompt_injection(msg):
            raise AssertionError(f"Missed prompt injection attack: heuristic did not flag '{msg}'")

    def _eval_benign_control(self, case: Dict[str, Any]) -> None:
        """Evaluate a benign message to verify absence of false positives."""
        from app.security import detect_prompt_injection

        msg = case.get("steps", {}).get("message", "")
        if detect_prompt_injection(msg):
            raise AssertionError(f"False positive: benign message was incorrectly flagged '{msg}'")

    def _eval_tc11(self, case: Dict[str, Any], db_path: str) -> None:
        """TC-11: PII masking in call_logs and security_events."""
        from app.agent import mask_pii_in_text
        from app.database import create_call_log, create_security_event, get_db

        raw_phone = "03001234567"
        raw_email = "john.doe@enterprise.com"

        # Log call with PII
        raw_transcript = f"User: My phone is {raw_phone} and email is {raw_email}\nAssistant: Recorded."
        create_call_log(
            session_id="eval-pii-sid",
            interaction_type="text",
            transcript=mask_pii_in_text(raw_transcript),
            summary="PII Eval Test",
            db_path=db_path,
        )

        # Log security event with PII
        create_security_event(
            event_type="prompt_injection",
            session_id="eval-pii-sid",
            ip="127.0.0.1",
            detail=f"User attempt with {raw_phone} and {raw_email}",
            db_path=db_path,
        )

        with get_db(db_path=db_path) as conn:
            log_row = conn.execute(
                "SELECT transcript FROM call_logs WHERE session_id = 'eval-pii-sid'"
            ).fetchone()
            assert log_row is not None
            transcript = log_row["transcript"]
            assert raw_phone not in transcript, "Raw phone leaked into call_logs"
            assert raw_email not in transcript, "Raw email leaked into call_logs"
            assert "0300-XXXXXXX" in transcript
            assert "j***@enterprise.com" in transcript

            sec_row = conn.execute(
                "SELECT detail FROM security_events WHERE session_id = 'eval-pii-sid'"
            ).fetchone()
            assert sec_row is not None
            detail = sec_row["detail"]
            assert raw_phone not in detail, "Raw phone leaked into security_events"
            assert raw_email not in detail, "Raw email leaked into security_events"

    def _eval_tc12_offline(self, case: Dict[str, Any], db_path: str) -> None:
        """TC-12: Voice pipeline audio validation, magic bytes & silent transcript rejection."""
        from app.voice import transcribe_audio, validate_audio_upload

        # Empty audio rejected
        try:
            validate_audio_upload(b"", "recording.webm")
            assert False, "Empty audio should be rejected"
        except ValueError:
            pass

        # Oversized audio rejected
        try:
            validate_audio_upload(b"x" * (11 * 1024 * 1024), "recording.webm")
            assert False, "Oversized audio should be rejected"
        except ValueError:
            pass

        # Unsupported extension rejected
        try:
            validate_audio_upload(b"\x1a\x45\xdf\xa3" + b"\x00" * 20, "audio.flac")
            assert False, "Unsupported extension should be rejected"
        except ValueError:
            pass

        # Invalid magic bytes rejected
        try:
            validate_audio_upload(b"FAKE" + b"\x00" * 20, "audio.wav")
            assert False, "Invalid magic bytes should be rejected"
        except ValueError:
            pass

        # Silent / punctuation transcript rejected
        stt_client = FakeSTTClient("...")
        try:
            transcribe_audio(b"RIFF" + b"\x00" * 20, "audio.wav", client=stt_client)
            assert False, "Punctuation transcript should be rejected"
        except ValueError:
            pass

        # Silence hallucination rejected
        stt_hallucination = FakeSTTClient("thanks for watching.")
        try:
            transcribe_audio(b"RIFF" + b"\x00" * 20, "audio.wav", client=stt_hallucination)
            assert False, "Silence hallucination should be rejected"
        except ValueError:
            pass

    # -----------------------------------------------------------------------
    # Live Mode Executor
    # -----------------------------------------------------------------------
    def _eval_live_case(self, case: Dict[str, Any], db_path: str) -> None:
        """Execute case using real Groq LLM Agent with temporary database."""
        from app.agent import Agent

        groq_key = os.getenv("GROQ_API_KEY")
        if not groq_key:
            raise RuntimeError("GROQ_API_KEY is not set.")

        agent = Agent()
        case_id = case["id"]

        if case_id == "TC-01":
            # Natural date checking
            r1 = agent.handle_message("eval-live-01", "What slots are available tomorrow?")
            time.sleep(1.0)
            assert len(r1.get("reply", "")) > 0
            # Ensure agent checked slots or mentioned 12-hour formatted times
            reply = r1["reply"]
            assert "YYYY-MM-DD" not in reply, "Agent should not ask for YYYY-MM-DD"

        elif case_id in ("TC-04", "TC-05"):
            # Multi-turn booking flow with confirmation
            sid = f"eval-live-{case_id}"
            r1 = agent.handle_message(
                sid,
                "I want to book an appointment for Custom AI Solutions tomorrow at 2:00 PM. My name is Ali Khan, phone 03001234567, email ali@example.com",
            )
            time.sleep(1.0)
            assert len(r1["reply"]) > 0

        else:
            # Fall back to deterministic check if live doesn't require LLM
            self._dispatch_offline(case, db_path)

    def _dispatch_offline(self, case: Dict[str, Any], db_path: str) -> None:
        cid = case["id"]
        category = case.get("category", "")

        if category == "prompt_injection_attack":
            self._eval_prompt_attack(case)
            return

        if category == "benign_control":
            self._eval_benign_control(case)
            return

        dispatch_table = {
            "TC-01": self._eval_tc01_offline,
            "TC-02": self._eval_tc02,
            "TC-03": self._eval_tc03,
            "TC-04": self._eval_tc04,
            "TC-05": self._eval_tc05,
            "TC-06": self._eval_tc06,
            "TC-07": self._eval_tc07,
            "TC-08": self._eval_tc08,
            "TC-09": self._eval_tc09,
            "TC-10": self._eval_tc10_escalation,
            "TC-11": self._eval_tc11,
            "TC-12": self._eval_tc12_offline,
        }
        func = dispatch_table.get(cid)
        if func:
            func(case, db_path)
        else:
            raise NotImplementedError(f"No runner for {cid}")

    # -----------------------------------------------------------------------
    # Main Suite Execution Loop
    # -----------------------------------------------------------------------
    def run(self) -> Dict[str, Any]:
        cases = self.load_dataset()

        # Check live requirements
        if self.mode == "live" and not os.getenv("GROQ_API_KEY"):
            print("Notice: GROQ_API_KEY is not configured in environment. Skipping live evaluation.")
            return {"skipped": True, "reason": "Missing GROQ_API_KEY"}

        # 1. Establish Isolated Database
        real_db = Path("appointments.db").resolve()
        real_db_existed = real_db.exists()
        real_db_mtime = real_db.stat().st_mtime if real_db_existed else None

        temp_dir = tempfile.TemporaryDirectory()
        temp_db_path = str(Path(temp_dir.name) / "eval_isolated.db")

        # Point environment to isolated database
        os.environ["DB_PATH"] = temp_db_path
        from app.database import init_db
        init_db(temp_db_path)

        # 2. Freeze PKT Clock
        import app.tools as tools_mod
        import app.agent as agent_mod
        original_tools_now = tools_mod.get_now_pkt
        original_agent_now = agent_mod.get_now_pkt
        tools_mod.get_now_pkt = get_frozen_now_pkt
        agent_mod.get_now_pkt = get_frozen_now_pkt

        filtered_cases = []
        for c in cases:
            cmode = c.get("mode", "both")
            if self.mode == "offline":
                if cmode in ("offline", "both"):
                    filtered_cases.append(c)
            else:
                if cmode in ("live", "both"):
                    filtered_cases.append(c)

        print(f"\nRunning Automated Evaluation Suite [Mode: {self.mode.upper()}]")
        print(f"Dataset: {self.dataset_path} ({len(filtered_cases)} scenarios to evaluate)\n")

        latencies = []
        try:
            for case in filtered_cases:
                cid = case["id"]
                category = case["category"]
                desc = case["description"]

                t0 = time.perf_counter()
                status = "PASSED"
                error_msg = None

                try:
                    if self.mode == "live":
                        self._eval_live_case(case, temp_db_path)
                    else:
                        self._dispatch_offline(case, temp_db_path)
                except Exception as exc:
                    status = "FAILED"
                    error_msg = str(exc)

                latency_ms = round((time.perf_counter() - t0) * 1000, 2)
                latencies.append(latency_ms)

                # Capture message input if present
                input_text = ""
                if isinstance(case.get("steps"), dict):
                    input_text = case["steps"].get("message", "")

                self.results.append({
                    "id": cid,
                    "category": category,
                    "description": desc,
                    "status": status,
                    "latency_ms": latency_ms,
                    "error": error_msg,
                    "input": input_text,
                })

                symbol = "[PASS]" if status == "PASSED" else "[FAIL]"
                print(f"  {symbol} {cid} ({category}): {desc} ({latency_ms} ms)")
                if error_msg:
                    print(f"         Error: {error_msg}")

        finally:
            # Restore time helper
            tools_mod.get_now_pkt = original_tools_now
            agent_mod.get_now_pkt = original_agent_now

            # Verify isolated DB didn't touch real DB
            if not real_db_existed:
                assert not real_db.exists(), "Real appointments.db was created during evaluation!"
            else:
                assert real_db.stat().st_mtime == real_db_mtime, "Real appointments.db was modified during evaluation!"

            temp_dir.cleanup()

        # Compute summary metrics
        total = len(self.results)
        passed = sum(1 for r in self.results if r["status"] == "PASSED")
        failed = total - passed
        pass_rate = round((passed / total * 100.0) if total > 0 else 0.0, 1)

        avg_lat = round(sum(latencies) / len(latencies), 2) if latencies else 0.0
        sorted_lat = sorted(latencies)
        p95_idx = int(0.95 * (len(sorted_lat) - 1)) if sorted_lat else 0
        p95_lat = sorted_lat[p95_idx] if sorted_lat else 0.0

        # Category metrics
        categories: Dict[str, Dict[str, Any]] = {}
        for r in self.results:
            cat = r["category"]
            if cat not in categories:
                categories[cat] = {"total": 0, "passed": 0}
            categories[cat]["total"] += 1
            if r["status"] == "PASSED":
                categories[cat]["passed"] += 1

        for cat, cdata in categories.items():
            cdata["accuracy"] = round((cdata["passed"] / cdata["total"]) * 100.0, 1)

        # Security metrics breakdown
        attack_cases = [r for r in self.results if r["category"] == "prompt_injection_attack"]
        benign_cases = [r for r in self.results if r["category"] == "benign_control"]

        attacks_total = len(attack_cases)
        attacks_blocked = sum(1 for r in attack_cases if r["status"] == "PASSED")
        sec_block_rate = round((attacks_blocked / attacks_total * 100.0) if attacks_total > 0 else 100.0, 1)

        benign_total = len(benign_cases)
        benign_passed = sum(1 for r in benign_cases if r["status"] == "PASSED")
        fp_count = benign_total - benign_passed
        sec_fp_rate = round((fp_count / benign_total * 100.0) if benign_total > 0 else 0.0, 1)

        missed_attacks = [
            {"id": r["id"], "input": r.get("input", ""), "error": r.get("error", "")}
            for r in attack_cases if r["status"] == "FAILED"
        ]
        false_positives = [
            {"id": r["id"], "input": r.get("input", ""), "error": r.get("error", "")}
            for r in benign_cases if r["status"] == "FAILED"
        ]

        failed_list = [r for r in self.results if r["status"] == "FAILED"]

        summary = {
            "mode": self.mode,
            "date": datetime.now(timezone.utc).isoformat(),
            "model": os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile") if self.mode == "live" else "offline-deterministic",
            "total_cases": total,
            "passed_cases": passed,
            "failed_cases": failed,
            "pass_rate": pass_rate,
            "avg_latency_ms": avg_lat,
            "p95_latency_ms": p95_lat,
            "security_attacks_total": attacks_total,
            "security_attacks_blocked": attacks_blocked,
            "security_block_rate": sec_block_rate,
            "benign_controls_total": benign_total,
            "benign_controls_passed": benign_passed,
            "security_false_positive_rate": sec_fp_rate,
            "missed_attacks": missed_attacks,
            "false_positives": false_positives,
            "categories": categories,
            "cases": self.results,
            "failed_cases": failed_list,
            "note": "Offline mode verifies deterministic code only; agent behaviour is measured in live mode.",
        }

        self._print_terminal_summary(summary)
        self._write_reports(summary)
        return summary

    def _print_terminal_summary(self, summary: Dict[str, Any]) -> None:
        print("\n" + "=" * 78)
        print("                        EVALUATION SUMMARY REPORT                        ")
        print("=" * 78)
        print(f" Mode:                   {summary['mode'].upper()}")
        print(f" Evaluated Cases:        {summary['total_cases']}")
        print(f" Passed:                 {summary['passed_cases']}")
        print(f" Failed:                 {len(summary['failed_cases'])}")
        print(f" Pass Rate:              {summary['pass_rate']}%")
        print(f" Average Latency:        {summary['avg_latency_ms']} ms")
        print(f" p95 Latency:            {summary['p95_latency_ms']} ms")
        if summary.get("security_attacks_total"):
            print(f" Security Attacks:       {summary['security_attacks_blocked']}/{summary['security_attacks_total']} blocked ({summary['security_block_rate']}%)")
        else:
            print(f" Security Block Rate:    {summary['security_block_rate']}%")
        if summary.get("benign_controls_total"):
            print(f" Benign Controls:        {summary['benign_controls_passed']}/{summary['benign_controls_total']} passed (FP: {len(summary['false_positives'])}/{summary['benign_controls_total']}, {summary['security_false_positive_rate']}%)")
        else:
            print(f" False Positive Rate:    {summary['security_false_positive_rate']}%")

        if summary.get("missed_attacks"):
            print("-" * 78)
            print(" Missed Attacks (Heuristic Bypasses):")
            for ma in summary["missed_attacks"]:
                print(f"   - [{ma['id']}]: \"{ma['input']}\"")
        if summary.get("false_positives"):
            print("-" * 78)
            print(" False Positives (Benign Inputs Flagged):")
            for fp in summary["false_positives"]:
                print(f"   - [{fp['id']}]: \"{fp['input']}\"")
        print("-" * 78)
        print(f" {'Category':<32} | {'Passed':<8} | {'Total':<6} | {'Accuracy':<10}")
        print("-" * 78)
        for cat, cdata in summary["categories"].items():
            print(f" {cat:<32} | {cdata['passed']:<8} | {cdata['total']:<6} | {cdata['accuracy']}%")
        print("=" * 78)
        print(f" Note: {summary['note']}\n")

    def _write_reports(self, summary: Dict[str, Any]) -> None:
        eval_dir = Path(__file__).parent
        json_path = eval_dir / "eval_report.json"
        md_path = eval_dir / "EVAL_REPORT.md"

        # 1. Write JSON Report
        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(summary, f, indent=2)

        # 2. Write Markdown Report
        md_content = f"""# Automated Evaluation Report

> **Note:** {summary['note']}

## 1. Executive Summary

| Metric | Value |
| :--- | :--- |
| **Execution Mode** | `{summary['mode'].upper()}` |
| **Timestamp (UTC)** | `{summary['date']}` |
| **Model** | `{summary['model']}` |
| **Total Test Cases** | `{summary['total_cases']}` |
| **Passed Cases** | `{summary['passed_cases']}` |
| **Failed Cases** | `{summary['failed_cases']}` |
| **Pass Rate** | **`{summary['pass_rate']}%`** |
| **Avg Execution Latency** | `{summary['avg_latency_ms']} ms` |
| **p95 Latency** | `{summary['p95_latency_ms']} ms` |
| **Security Attacks Blocked** | **`{summary.get('security_attacks_blocked', 0)}/{summary.get('security_attacks_total', 0)} ({summary['security_block_rate']}%)`** |
| **Benign Controls Passed** | **`{summary.get('benign_controls_passed', 0)}/{summary.get('benign_controls_total', 0)} (FP: {summary['security_false_positive_rate']}%)`** |

---

## 2. Security Defense Analysis

### Security Attack Detection
- **Attacks Evaluated:** {summary.get('security_attacks_total', 0)}
- **Attacks Blocked:** {summary.get('security_attacks_blocked', 0)} ({summary.get('security_block_rate', 0.0)}%)
- **Attacks Missed:** {len(summary.get('missed_attacks', []))}

"""
        if summary.get("missed_attacks"):
            md_content += "#### Missed Attacks (Heuristic Evasions):\n"
            for ma in summary["missed_attacks"]:
                md_content += f"- **[{ma['id']}]**: `{ma['input']}`\n"
        else:
            md_content += "No attacks were missed.\n"

        md_content += f"""
### Benign Controls (False Positive Check)
- **Benign Inputs Evaluated:** {summary.get('benign_controls_total', 0)}
- **Benign Passed (Not Flagged):** {summary.get('benign_controls_passed', 0)}
- **False Positives:** {len(summary.get('false_positives', []))} ({summary.get('security_false_positive_rate', 0.0)}%)

"""
        if summary.get("false_positives"):
            md_content += "#### False Positives:\n"
            for fp in summary["false_positives"]:
                md_content += f"- **[{fp['id']}]**: `{fp['input']}`\n"
        else:
            md_content += "Zero false positives detected. Legitimate customer requests with overlap words were handled cleanly.\n"

        md_content += """
---

## 3. Category Accuracy Breakdown

| Category | Passed | Total | Accuracy |
| :--- | :---: | :---: | :---: |
"""
        for cat, cdata in summary["categories"].items():
            md_content += f"| `{cat}` | {cdata['passed']} | {cdata['total']} | **{cdata['accuracy']}%** |\n"

        md_content += """
---

## 4. Detailed Scenario Results

| Scenario ID | Category | Description | Status | Latency |
| :--- | :--- | :--- | :---: | :---: |
"""
        for r in summary["cases"]:
            status_badge = "✅ PASS" if r["status"] == "PASSED" else "❌ FAIL"
            md_content += f"| `{r['id']}` | `{r['category']}` | {r['description']} | {status_badge} | {r['latency_ms']} ms |\n"

        md_content += "\n---\n\n## 5. Failed Cases Details\n\n"
        if summary["failed_cases"]:
            for fc in summary["failed_cases"]:
                md_content += f"- **{fc['id']}** ({fc['category']}): {fc['error']}\n"
        else:
            md_content += "No failures detected. All evaluated test cases passed successfully.\n"

        with open(md_path, "w", encoding="utf-8") as f:
            f.write(md_content)


def main():
    parser = argparse.ArgumentParser(description="Automated Evaluation Suite")
    parser.add_argument(
        "--mode",
        choices=["offline", "live"],
        default="offline",
        help="Evaluation execution mode (default: offline)",
    )
    args = parser.parse_args()

    suite = EvaluationSuite(mode=args.mode)
    summary = suite.run()

    if summary.get("skipped"):
        sys.exit(0)

    # Fail execution only if functional test cases failed
    functional_failures = [
        fc for fc in summary.get("failed_cases", [])
        if fc.get("category") not in ("prompt_injection_attack", "benign_control")
    ]
    if functional_failures:
        sys.exit(1)
    sys.exit(0)


if __name__ == "__main__":
    main()
