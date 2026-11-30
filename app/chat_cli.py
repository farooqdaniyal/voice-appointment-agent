"""
Interactive Terminal Chat CLI for AI Appointment & Support Agent
Run via: uv run python -m app.chat_cli
"""

import sys
import uuid
from app.agent import Agent
from app.database import init_db


def main():
    """Terminal chat loop for interactive agent testing."""
    print("=" * 65)
    print("  Enterprise AI Appointment & Support Agent - Terminal CLI")
    print("=" * 65)
    print("Initializing database...")
    init_db()

    agent = Agent()
    session_id = f"cli-{uuid.uuid4().hex[:8]}"
    print(f"Session started: {session_id}")
    print("Commands: Type '/exit' or '/quit' to leave, or 'Ctrl+C' to terminate.")
    print("-" * 65)

    while True:
        try:
            user_input = input("\nYou: ").strip()
            if not user_input:
                continue

            if user_input.lower() in ("/exit", "/quit"):
                print("\nEnding session. Goodbye!")
                break

            result = agent.handle_message(
                session_id=session_id,
                user_text=user_input,
                interaction_type="text",
            )

            print(f"\nAgent: {result['reply']}")

            # Display metadata
            if result.get("tool_calls"):
                tools_used = ", ".join(tc["name"] for tc in result["tool_calls"])
                print(f"[Tools executed: {tools_used}]")

            if result.get("escalated"):
                print("[Note: This turn was escalated to human support]")

            print(f"[Latency: {result.get('latency_ms', 0)}ms]")

        except (KeyboardInterrupt, EOFError):
            print("\nSession interrupted. Goodbye!")
            break
        except Exception as err:
            print(f"\n[CLI Error]: {str(err)}")


if __name__ == "__main__":
    main()
