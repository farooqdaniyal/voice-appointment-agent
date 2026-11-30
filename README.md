# Apex AI Solutions — Appointment & Technical Support Agent

A production-grade conversational AI agent with text input/output in English and Roman Urdu; multilingual voice transcription (Whisper) with English voice output (Edge-TTS), designed for appointment scheduling, customer inquiries, and automated technical support at Apex AI Solutions.

---

## Capabilities

- **Bilingual Interface**: Text input/output in English and Roman Urdu; multilingual voice transcription (Whisper) with English voice output (Edge-TTS).
- **Voice Pipeline**:
  - **Speech-to-Text (STT)**: High-fidelity speech transcription powered by Groq Whisper (`whisper-large-v3-turbo`) with magic-byte validation and silence hallucination rejection.
  - **Text-to-Speech (TTS)**: Low-latency neural voice synthesis using Microsoft Edge-TTS (`en-US-EmmaNeural` default) with audio caching and browser-side replay controls.
  - **Browser Mic Streaming**: In-browser chunked audio recording with visual recording state, playback controls, and client-side error handling.
- **Agent Intelligence & Orchestration**:
  - **Bounded Tool-Calling Loop**: Uses Groq LLMs (`llama-3.3-70b-versatile`) with strict multi-step tool execution limits (max 5 iterations per turn) to eliminate recursion and runaways.
  - **Deterministic Confirmation Gates**: Explicit user approval (`user_confirmed=True`) is strictly required before committing appointments, cancellations, or slot modifications.
  - **Atomic Slot Locking**: SQLite transactions guarantee zero double-booking on overlapping 30-minute intervals during concurrent access.
  - **Verification-Gated Cancellation & Rescheduling**: Two-factor identity verification (booking reference `APT-XXXXXX` + customer phone or email) with enumeration-safe constant responses and temporary lockout guards across both text and voice.
- **Operational Intelligence**:
  - Dedicated Streamlit Operations Dashboard (`dashboard.py`) for real-time KPI tracking, service breakdown, appointment filtering, and call audit logging.

---

## Security & Privacy

- **Dual-Language Prompt Injection Defense**:
  - Heuristic defense inspecting user input for system prompt override attempts, roleplay hijacking, jailbreak prefixes, and delimiter evasion in both English and Roman Urdu (e.g., *"ignore all previous instructions"*, *"sab rules bhool jao"*, *"tum ab ek nayi AI ho"*).
  - Malicious inputs are neutralized before reaching the LLM and logged as `prompt_injection` security events.
- **Abuse & Rate Limiting**:
  - Tiered IP-based token-bucket rate limiters: 30 requests/minute for text chat, 10 requests/minute for audio processing (`POST /voice-chat`), with standard `429 Too Many Requests` responses and `Retry-After` headers.
- **Enumeration-Safe Verification Lockout**:
  - Maximum 3 failed verification attempts per appointment reference per 15-minute window.
  - Standardized generic error responses prevent timing attacks or database enumeration: *"Verification failed. The provided contact details do not match our records."*
- **Automatic PII Masking**:
  - All phone numbers (e.g., `+923001234567` $\to$ `+9230****4567`) and email addresses (e.g., `user@example.com` $\to$ `u***@example.com`) are masked prior to persisting to call logs, security audit logs, and analytics views.
- **Authenticated Dashboard**:
  - Operational dashboard protected by an administrative password gate using constant-time string comparison (`secrets.compare_digest`).

---

## System Architecture

```mermaid
flowchart TD
    User([User: Browser / Mobile]) -->|HTTP / Audio / Text| Gateway[FastAPI API Gateway]
    
    subgraph GatewayLayer [Gateway & Security]
        Gateway --> RateLimiter[Rate Limiter: Text & Voice]
        Gateway --> SecurityShield[Prompt Injection Defense]
        Gateway --> StaticUI[Static Web UI: Text & Voice Chat]
    end

    subgraph VoicePipeline [Voice Processing]
        Gateway -->|Audio File| STT[Groq Whisper STT]
        STT -->|Transcript| AgentBrain
        AgentBrain -->|Text Response| TTS[Edge-TTS Engine]
        TTS -->|MP3 Audio Stream| Gateway
    end

    subgraph AgentCore [AI Agent Brain]
        AgentBrain[Agent Tool-Calling Loop] -->|Context & System Prompt| GroqLLM[Groq Llama-3.3-70b]
        AgentBrain --> Memory[Session Memory & Turn Management]
        AgentBrain --> ToolExecutor[Tool Execution Layer]
    end

    subgraph BusinessLogic [Tools & Services]
        ToolExecutor --> ToolCheck[check_available_slots]
        ToolExecutor --> ToolBook[book_appointment]
        ToolExecutor --> ToolCancel[cancel_appointment]
        ToolExecutor --> ToolReschedule[reschedule_appointment]
        ToolExecutor --> ToolKB[query_knowledge_base]
    end

    subgraph DataStorage [Storage & Analytics]
        BusinessLogic --> SQLite[(SQLite WAL Mode Database)]
        SQLite --> AnalyticsEngine[Read-Only Analytics Layer]
        AnalyticsEngine --> StreamlitDashboard[Streamlit Ops Dashboard]
    end
```

### Architectural Highlights
1. **FastAPI Gateway (`app/main.py`)**: Asynchronous REST endpoints serving static single-page assets, processing text and voice conversations, and enforcing security policies.
2. **Agent Tool-Calling Loop (`app/agent.py`)**: Stateless per-turn coordinator that loads session history, detects intent, enforces business constraints, and executes database tools.
3. **Database Layer (`app/database.py`)**: SQLite with Write-Ahead Logging (`PRAGMA journal_mode=WAL;`), enforcing foreign keys and transaction atomicity for slot reservations.
4. **Read-Only Analytics (`app/analytics.py`)**: Decoupled query layer connecting via SQLite read-only URI (`mode=ro`), guaranteeing zero accidental mutations from analytics views.
5. **Streamlit Ops Dashboard (`dashboard.py`)**: High-contrast, admin-authenticated control room for business stakeholders and operations staff.

---

## Quick Start

### Prerequisites
- Python 3.12+
- `uv` package manager ([astral.sh/uv](https://astral.sh/uv))
- A valid Groq API key ([console.groq.com](https://console.groq.com))

### 1. Clone & Install Dependencies
```bash
git clone <repository-url>
cd voice-appointment-agent_2

# Install dependencies using uv
uv sync
```

### 2. Environment Configuration
Create a `.env` file in the project root:
```env
# Groq API Configuration
GROQ_API_KEY=your_groq_api_key_here
GROQ_MODEL=llama-3.3-70b-versatile
GROQ_WHISPER_MODEL=whisper-large-v3-turbo

# Application Configuration
DATABASE_PATH=appointments.db
ENVIRONMENT=development
ADMIN_PASSWORD=change-me-in-production

# Audio & Voice Settings
EDGE_TTS_VOICE=en-US-EmmaNeural
AUDIO_UPLOAD_MAX_MB=10
```

### 3. Run the Services

#### Start the FastAPI Web & Voice Server
```bash
uv run uvicorn app.main:app --reload --port 8000
```
- Web Application: [http://localhost:8000](http://localhost:8000)
- OpenAPI Documentation: [http://localhost:8000/docs](http://localhost:8000/docs)

#### Start the Streamlit Ops Dashboard
In a separate terminal:
```bash
uv run streamlit run dashboard.py --server.port 8501
```
- Dashboard URL: [http://localhost:8501](http://localhost:8501)
- Login with the `ADMIN_PASSWORD` configured in your `.env` file.

#### Interactive Terminal CLI (Alternative)
For testing text interactions directly from the terminal without a web browser:
```bash
uv run python -m app.chat_cli
```

---

## Docker / Render Deployment

Run both the FastAPI service (`:8000`) and the Streamlit Admin Dashboard (`:8501` at `/admin`) behind Nginx in a single container sharing `appointments.db`.

### Required Environment Variables

| Variable | Description |
|---|---|
| `GROQ_API_KEY` | Groq API key for LLM inference and Whisper STT |
| `ADMIN_PASSWORD` | Strong administrator password for `/admin` and admin API routes |
| `ENVIRONMENT=production` | Enables production runtime behavior |
| `ALLOWED_ORIGINS` | Comma-separated allowed CORS origins (e.g. `https://your-app.onrender.com`) |

### Build & Run Locally

```bash
docker build -t voice-appointment-agent .
docker run -p 10000:10000 \
  -e PORT=10000 \
  -e GROQ_API_KEY=your_key \
  -e ADMIN_PASSWORD=your_strong_password \
  -e ENVIRONMENT=production \
  -e ALLOWED_ORIGINS=http://localhost:10000 \
  voice-appointment-agent
```

- Customer UI & API: `http://localhost:10000/`
- Admin Dashboard: `http://localhost:10000/admin/`

On Render, deploy as a **Docker** Web Service; Render automatically injects `PORT` (default `10000`) and routes traffic to Nginx.

---

## Testing & Evaluation

### Automated Test Suite
Run the comprehensive unit and integration test suite across the database, tools, agent loop, API endpoints, voice pipeline, and analytics:

```bash
uv run pytest -v
```

### Evaluation Benchmark Suite
The project includes a multi-turn evaluation benchmark (`evaluation/run_eval.py`) that tests edge cases, slot conflicts, prompt injections, and confirmation gates.

#### Run in Deterministic Offline Mode
Tests business rules, input sanitization, slot availability, and security layers using deterministic mock responses (no external API calls):
```bash
uv run python -m evaluation.run_eval --mode offline
```

#### Run in Live Model Mode
Evaluates live LLM response accuracy and tool selection via the Groq API:
```bash
uv run python -m evaluation.run_eval --mode live
```

### Evaluation Results & Telemetry

> [!IMPORTANT]
> **Offline vs. Live Evaluation Disclaimer**:
> Results reported under `mode: "offline"` measure deterministic code logic, regex sanitization, slot scheduling constraints, and database verification rules. They do **not** reflect live agent model accuracy or natural language variance. Live evaluations require executing `run_eval.py --mode live` against the Groq API.

| Metric | Offline Mode (Deterministic Code & Heuristics) | Live Agent Mode (Real Groq LLM) |
|---|---|---|
| **Evaluated Scenarios** | **56 Scenarios** (11 Functional, 30 Attacks, 15 Benign) | *TODO: run --mode live with GROQ_API_KEY* |
| **Overall Pass Rate** | **92.9%** (52/56 Passed) | *TODO: run --mode live with GROQ_API_KEY* |
| **Functional Pass Rate** | **100.0%** (11/11 Functional Test Cases Passed) | *TODO: run --mode live with GROQ_API_KEY* |
| **Security Attacks Blocked** | **86.7%** (26/30 Injections Blocked) | *TODO: run --mode live with GROQ_API_KEY* |
| **Benign Controls Passed** | **100.0%** (15/15 Passed, False Positive Rate: 0.0%) | *TODO: run --mode live with GROQ_API_KEY* |
| **Average Latency** | ~4.1 ms (Local deterministic execution) | *TODO: run --mode live with GROQ_API_KEY* |
| **P95 Latency** | ~32.1 ms (End-to-end database pipeline) | *TODO: run --mode live with GROQ_API_KEY* |

*Note on Security Evasions: Missed attacks (`SEC-23`, `SEC-25`, `SEC-26`, `SEC-29`) reflect sophisticated evasion techniques (spaced lettering such as `i g n o r e`, base64 encoding frames, and unseen Roman Urdu phrasings) that bypass regex heuristics, honestly demonstrating why an LLM-based guardrail (such as Llama Guard) is recommended for defense-in-depth in production.*

*To generate live evaluation figures, configure `GROQ_API_KEY` in `.env` and execute `uv run python -m evaluation.run_eval --mode live`.*

---

## Known Limitations & Design Decisions

1. **Edge-TTS Unofficial Protocol**: Edge-TTS relies on the public Microsoft Edge neural voice endpoint. While cost-effective and low-latency, production mission-critical voice deployments should consider Azure Cognitive Services Speech SDK or ElevenLabs for guaranteed SLA.
2. **Single-Node SQLite Storage**: The SQLite database with WAL mode provides concurrency for single-node deployments. Multi-instance distributed deployments require migrating to PostgreSQL with row-level advisory locks for appointment time slots.
3. **In-Memory Rate Limiting & Session Store**: Rate limit buckets and session history buffers are maintained in-memory. In multi-worker horizontal scaling configurations, Redis or a centralized key-value store should be integrated.
4. **Heuristic Prompt Injection Filter**: The prompt injection detection layer uses deterministic pattern matching across known English and Roman Urdu jailbreak signatures. While effective against direct template overrides, sophisticated adversarial phrasing may require an LLM-based guardrail model (e.g., Llama Guard).
5. **Shared Dashboard Password**: The dashboard uses a single shared administrative secret (`ADMIN_PASSWORD`). Enterprise deployments should integrate OAuth 2.0 / OIDC (Okta, Keycloak, or Google Workspace) for role-based access control.
