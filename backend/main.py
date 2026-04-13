from fastapi import FastAPI, HTTPException, UploadFile, File, Form, Header, Request, Depends
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel
import uuid
import asyncio
import time
import re as _re
from collections import defaultdict
from langchain_core.messages import HumanMessage, AIMessage
from typing import Any

from models.schemas import SessionCreate, ChatTurn
from graph.builder import interview_graph
from services.supabase_client import get_supabase_client, log_session, save_assessment, update_session_status, get_session as db_get_session
from services.pdf_parser import extract_text_from_pdf
import httpx
import os

SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
# Cost-optimized default for development.
# For higher quality in production, set OPENAI_REALTIME_MODEL to "gpt-realtime-1.5".
OPENAI_REALTIME_MODEL = os.getenv("OPENAI_REALTIME_MODEL", "gpt-realtime-mini")
OPENAI_REALTIME_VOICE = os.getenv("OPENAI_REALTIME_VOICE", "alloy")
EXAM_FINISH_MARKER = "[[END_EXAM]]"

# ─── Constants ────────────────────────────────────────────────────────────────
MAX_PDF_SIZE = 10 * 1024 * 1024  # 10 MB
_NAME_SANITIZE_RE = _re.compile(r'[^a-zA-Z0-9\s\-\'.]+')  # Allow letters, digits, spaces, hyphens, apostrophes

app = FastAPI(title="AI Tutor Screener API")

# ─── CORS ─────────────────────────────────────────────────────────────────────
ALLOWED_ORIGINS = [
    "http://localhost:5173",
    "http://localhost:3000",
    "http://localhost:5174",
    "http://localhost:8080",
    "https://jigyasa-ai-wheat.vercel.app",
    "https://asa-ai-wheat.vercel.app",
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

supabase = get_supabase_client()

# ─── Per-Session Locking ──────────────────────────────────────────────────────
# Prevents concurrent /respond calls corrupting the same session's graph state
_session_locks: dict[str, tuple[asyncio.Lock, float]] = {}  # session_id -> (lock, last_used_timestamp)
_session_locks_mutex = asyncio.Lock()
_SESSION_LOCK_TTL = 3600  # purge locks unused for 1 hour

async def get_session_lock(session_id: str) -> asyncio.Lock:
    async with _session_locks_mutex:
        entry = _session_locks.get(session_id)
        if entry:
            lock, _ = entry
            _session_locks[session_id] = (lock, time.time())
            return lock
        lock = asyncio.Lock()
        _session_locks[session_id] = (lock, time.time())
        # Opportunistic cleanup: purge stale locks periodically
        if len(_session_locks) > 100:
            cutoff = time.time() - _SESSION_LOCK_TTL
            stale = [k for k, (lk, ts) in _session_locks.items() if ts < cutoff and not lk.locked()]
            for k in stale:
                del _session_locks[k]
        return lock

# ─── Rate Limiting ────────────────────────────────────────────────────────────
# Async-safe in-memory rate limiter: max 30 requests per IP per minute
_rate_limit_store: dict[str, list[float]] = defaultdict(list)
_rate_limit_lock = asyncio.Lock()
RATE_LIMIT = 30
RATE_WINDOW = 60  # seconds
_RATE_CLEANUP_THRESHOLD = 500  # purge dead IPs when store exceeds this size

async def check_rate_limit(ip: str):
    async with _rate_limit_lock:
        now = time.time()
        window_start = now - RATE_WINDOW
        _rate_limit_store[ip] = [t for t in _rate_limit_store[ip] if t > window_start]
        if len(_rate_limit_store[ip]) >= RATE_LIMIT:
            raise HTTPException(status_code=429, detail="Too many requests. Please slow down.")
        _rate_limit_store[ip].append(now)
        # Periodic cleanup of dead IPs
        if len(_rate_limit_store) > _RATE_CLEANUP_THRESHOLD:
            dead = [k for k, v in _rate_limit_store.items() if not v]
            for k in dead:
                del _rate_limit_store[k]

# ─── Auth Dependency (Fix #2) ─────────────────────────────────────────────────
# Validates Supabase JWT bearer token and returns user data
async def get_current_user(authorization: str = Header(None)):
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing or invalid Authorization header. Please sign in.")
    token = authorization.split(" ", 1)[1]
    try:
        resp = httpx.get(
            f"{SUPABASE_URL}/auth/v1/user",
            headers={
                "apikey": SUPABASE_KEY,
                "Authorization": f"Bearer {token}",
            },
            timeout=8,
        )
        if resp.status_code != 200:
            raise HTTPException(status_code=401, detail="Invalid or expired session. Please sign in again.")
        return resp.json()
    except httpx.TimeoutException:
        raise HTTPException(status_code=503, detail="Auth service timeout. Please try again.")


# ─── Helpers ──────────────────────────────────────────────────────────────────

def _sanitize_name(name: str) -> str:
    """Strip dangerous chars to prevent prompt injection via candidate_name."""
    return _NAME_SANITIZE_RE.sub('', name).strip()[:60] or "Candidate"

async def _validate_pdf(file: UploadFile) -> bytes:
    """Read and validate an uploaded PDF. Returns bytes or raises HTTPException."""
    file_bytes = await file.read()
    if len(file_bytes) > MAX_PDF_SIZE:
        raise HTTPException(status_code=413, detail=f"File too large. Max {MAX_PDF_SIZE // (1024*1024)}MB.")
    return file_bytes

def _verify_session_owner(session_id: str, user_id: str):
    """Check if the authenticated user owns this session. Raises 403 if not."""
    rows = db_get_session(session_id)
    if not rows:
        raise HTTPException(status_code=404, detail="Session not found in database.")
    if rows[0].get("user_id") != user_id:
        raise HTTPException(status_code=403, detail="You do not own this session.")

def _run_graph_sync(input_state, config):
    """Run the synchronous LangGraph stream in a blocking call (for use with to_thread)."""
    for event in interview_graph.stream(input_state, config):
        pass
    return interview_graph.get_state(config)


# ─── /session ────────────────────────────────────────────────────────────────
VALID_MODES = {"exam", "hr", "technical", "gd"}

@app.post("/session")
async def create_session(
    request: Request,
    user_id: str = Form(...),
    candidate_name: str = Form(...),
    interview_mode: str = Form("exam"),
    file: UploadFile = File(None),
    current_user: dict = Depends(get_current_user),
):
    await check_rate_limit(request.client.host)
    if current_user.get("id") != user_id:
        raise HTTPException(status_code=403, detail="user_id does not match authenticated user.")
    if interview_mode not in VALID_MODES:
        interview_mode = "exam"  # safe fallback

    # Sanitize candidate name to prevent prompt injection
    safe_name = _sanitize_name(candidate_name)

    session_id = str(uuid.uuid4())
    log_session(session_id, safe_name, user_id)

    resume_text = ""
    if file:
        file_bytes = await _validate_pdf(file)
        if file.filename and file.filename.endswith(".pdf"):
            resume_text = extract_text_from_pdf(file_bytes)

    config = {"configurable": {"thread_id": session_id}}
    initial_state = {
        "session_id": session_id,
        "candidate_name": safe_name,
        "resume_text": resume_text,
        "interview_mode": interview_mode,
        "messages": [],
        "current_phase": "start",
        "questions_asked": [],
        "answers_given": [],
        "followup_count": 0,
        "turn_count": 0
    }

    try:
        state = await asyncio.to_thread(_run_graph_sync, initial_state, config)
    except Exception as e:
        print(f"[ERROR] Graph stream failed during session create: {e}")
        raise HTTPException(status_code=500, detail="Failed to initialize interview session. Please try again.")

    last_message = state.values.get("messages", [])[-1].content if state.values.get("messages") else ""

    return {"session_id": session_id, "message": last_message}


class RealtimeSessionRequest(BaseModel):
    session_id: str


def _build_exam_realtime_instructions(candidate_name: str, resume_text: str) -> str:
    safe_resume = (resume_text or "")[:2500]
    return (
        f"You are a warm, human-like Cuemath tutor screener interviewing {candidate_name}. "
        "Run a short voice screening focused only on soft skills: communication clarity, warmth, "
        "patience, ability to simplify for kids, and English fluency. Keep questions natural and conversational. "
        "Ask follow-ups when answers are vague or too short. Avoid technical coding questions. "
        "Primary question themes: explain simple concepts to children, handle confused students patiently, "
        "encouragement tone, and classroom temperament. "
        "Keep your spoken turns concise (1-2 sentences), empathetic, and professional. "
        "After 4-5 meaningful candidate answers, conclude naturally. "
        f"When you decide the interview is complete, include the exact token {EXAM_FINISH_MARKER} at the very end of your final response exactly once. "
        "If candidate goes off-topic, gently steer back. "
        f"Candidate resume context (optional): {safe_resume}"
    )


@app.post("/realtime/session")
async def create_realtime_session(
    request: Request,
    payload: RealtimeSessionRequest,
    current_user: dict = Depends(get_current_user),
):
    await check_rate_limit(request.client.host)
    _verify_session_owner(payload.session_id, current_user.get("id"))

    if not OPENAI_API_KEY:
        raise HTTPException(status_code=500, detail="OPENAI_API_KEY is not configured on the server.")

    config = {"configurable": {"thread_id": payload.session_id}}
    state = interview_graph.get_state(config)
    candidate_name = "Candidate"
    resume_text = ""
    if state and state.values:
        candidate_name = state.values.get("candidate_name", "Candidate")
        resume_text = state.values.get("resume_text", "")
    else:
        rows = db_get_session(payload.session_id)
        if rows:
            candidate_name = rows[0].get("name", "Candidate")

    instructions = _build_exam_realtime_instructions(candidate_name, resume_text)

    try:
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.post(
                "https://api.openai.com/v1/realtime/sessions",
                headers={
                    "Authorization": f"Bearer {OPENAI_API_KEY}",
                    "Content-Type": "application/json",
                    "OpenAI-Beta": "realtime=v1",
                },
                json={
                    "model": OPENAI_REALTIME_MODEL,
                    "voice": OPENAI_REALTIME_VOICE,
                    "modalities": ["audio", "text"],
                    "instructions": instructions,
                    "input_audio_transcription": {"model": "whisper-1"},
                    "turn_detection": {
                        "type": "server_vad",
                        "silence_duration_ms": 700,
                    },
                },
            )
        if resp.status_code >= 400:
            raise HTTPException(status_code=502, detail=f"Realtime session creation failed: {resp.text}")
        data = resp.json()
        client_secret = (data.get("client_secret") or {}).get("value")
        if not client_secret:
            raise HTTPException(status_code=502, detail="OpenAI realtime response missing client_secret.")

        return {
            "session_id": payload.session_id,
            "client_secret": client_secret,
            "model": data.get("model", OPENAI_REALTIME_MODEL),
            "voice": data.get("voice", OPENAI_REALTIME_VOICE),
            "expires_at": data.get("expires_at"),
            "instructions": "exam_mode",
        }
    except httpx.HTTPError as e:
        raise HTTPException(status_code=503, detail=f"Realtime upstream error: {str(e)}")


# ─── /respond ────────────────────────────────────────────────────────────────
@app.post("/respond")
async def respond(
    request: Request,
    turn: ChatTurn,
    current_user: dict = Depends(get_current_user),
):
    await check_rate_limit(request.client.host)

    # Ownership check: verify the caller owns this session
    _verify_session_owner(turn.session_id, current_user.get("id"))

    config = {"configurable": {"thread_id": turn.session_id}}
    state = interview_graph.get_state(config)

    if not state.values:
        raise HTTPException(status_code=404, detail="Session not found or expired. The server may have restarted. Please start a new session.")

    # Atomic try-acquire: raise 409 immediately if already locked
    lock = await get_session_lock(turn.session_id)
    if lock.locked():
        raise HTTPException(status_code=409, detail="A response is already being processed for this session. Please wait.")
    
    await lock.acquire()

    try:
        turn_count = state.values.get("turn_count", 0) + 1
        new_input = {
            "messages": [HumanMessage(content=turn.message)],
            "turn_count": turn_count
        }

        try:
            state = await asyncio.to_thread(_run_graph_sync, new_input, config)
        except Exception as e:
            print(f"[ERROR] Graph stream failed during respond: {e}")
            raise HTTPException(status_code=500, detail="AI response generation failed. Please try again.")

        last_message = state.values.get("messages", [])[-1].content
        status = state.values.get("current_phase")

        if status == "finished":
            assessment = state.values.get("assessment", {})
            save_assessment(turn.session_id, assessment.get("scores", {}), assessment.get("quotes", {}))
            update_session_status(turn.session_id, "finished")
    finally:
        lock.release()

    return {"message": last_message, "status": status}


# ─── /report/{session_id} ────────────────────────────────────────────────────
@app.get("/report/{session_id}")
async def get_report(
    session_id: str,
    current_user: dict = Depends(get_current_user),
):
    # Ownership check
    _verify_session_owner(session_id, current_user.get("id"))

    config = {"configurable": {"thread_id": session_id}}
    state = interview_graph.get_state(config)

    if not state.values:
        raise HTTPException(status_code=404, detail="Session state not found. The server may have restarted.")

    if state.values.get("current_phase") != "finished":
        return {"status": "in_progress"}

    return state.values.get("assessment")


# ─── /session/{session_id} ───────────────────────────────────────────────────
@app.get("/session/{session_id}")
async def get_session(
    session_id: str,
    current_user: dict = Depends(get_current_user),
):
    # Ownership check
    _verify_session_owner(session_id, current_user.get("id"))

    config = {"configurable": {"thread_id": session_id}}
    state = interview_graph.get_state(config)

    if not state.values:
        # Graph state wiped (server restart / MemorySaver). Fall back to DB metadata so
        # the frontend can show a meaningful message instead of a blank 404 crash.
        rows = db_get_session(session_id)
        db_row = rows[0] if rows else {}
        return {
            "candidate_name": db_row.get("name", "Candidate"),
            "history": [],
            "status": db_row.get("status", "active"),
            "interview_mode": "exam",
            "restarted": True  # Frontend uses this to redirect to a fresh start
        }

    messages = state.values.get("messages", [])
    history = []
    for m in messages:
        if isinstance(m, HumanMessage):
            history.append({"role": "user", "content": m.content})
        elif isinstance(m, AIMessage):
            history.append({"role": "ai", "content": m.content})

    return {
        "candidate_name": state.values.get("candidate_name", "Candidate"),
        "history": history,
        "status": state.values.get("current_phase"),
        "interview_mode": state.values.get("interview_mode", "exam")
    }


# ─── /session/{session_id}/discontinue ──────────────────────────────────────
@app.post("/session/{session_id}/discontinue")
async def discontinue_session(
    session_id: str,
    current_user: dict = Depends(get_current_user),
):
    # Ownership check
    _verify_session_owner(session_id, current_user.get("id"))
    update_session_status(session_id, "discontinued")
    return {"status": "success"}


# ─── /prep/generate ─────────────────────────────────────────────────────────
# PUBLIC endpoint — no auth required. Complimentary access for all users.
@app.post("/prep/generate")
async def generate_prep(
    request: Request,
    file: UploadFile = File(...),
):
    await check_rate_limit(request.client.host)
    import json
    from langchain_core.messages import HumanMessage
    from services.groq_client import get_json_llm
    from services.pdf_parser import extract_text_from_pdf

    try:
        file_bytes = await _validate_pdf(file)
        resume_text = extract_text_from_pdf(file_bytes)

        safe_resume = resume_text[:6000].replace("{", "{{").replace("}", "}}")

        prompt = f"""You are an elite technical interviewer and career coach.
Based on the following candidate's resume, thoughtfully generate exactly 15 likely interview questions (both technical deep-dives and behavioral).
For every question, provide a suggested high-quality answer demonstrating their specific expertise.

Resume Data:
{safe_resume}

You MUST output strictly in JSON format. The root must be a JSON object with a single key \"qa_pairs\" containing an array of exactly 15 objects. Each object must have a \"question\" (string) and \"suggested_answer\" (string). Output nothing else but the JSON."""

        json_llm = get_json_llm()
        response = json_llm.invoke([HumanMessage(content=prompt)])

        raw_content = response.content
        import re
        match = re.search(r'\{.*\}', raw_content, re.DOTALL)
        if match:
            json_str = match.group(0)
            data = json.loads(json_str)
        else:
            data = json.loads(raw_content.replace("```json", "").replace("```", "").strip())

        if "qa_pairs" in data and isinstance(data["qa_pairs"], list):
            data["qa_pairs"] = data["qa_pairs"][:15]

        return data
    except Exception as e:
        print("Prep Route Error:", str(e))
        raise HTTPException(status_code=500, detail="Failed to parse resume or generate questions.")


# ─── /ats/check ─────────────────────────────────────────────────────────────
# PUBLIC endpoint — no auth required. Max value on landing page.
@app.post("/ats/check")
async def ats_check(
    request: Request,
    file: UploadFile = File(...),
):
    await check_rate_limit(request.client.host)
    import json, re
    from langchain_core.messages import HumanMessage
    from services.groq_client import get_json_llm
    from services.pdf_parser import extract_text_from_pdf

    try:
        file_bytes = await _validate_pdf(file)
        resume_text = extract_text_from_pdf(file_bytes)
        safe_resume = resume_text[:6000].replace("{", "{{").replace("}", "}}")

        prompt = f"""You are an elite ATS (Applicant Tracking System) expert and resume coach. Analyse the following resume and produce a detailed ATS compatibility report.

Resume:
{safe_resume}

Evaluate across these criteria and return ONLY valid JSON:
{{
  "ats_score": <integer 0-100>,
  "grade": <"A" | "B" | "C" | "D" | "F">,
  "sections_found": [<list of section headings detected>],
  "sections_missing": [<important sections that are absent, e.g. "Professional Summary", "LinkedIn URL", "Certifications">],
  "keyword_gaps": [<3-6 specific things missing, e.g. "Quantified achievements (numbers/metrics)", "Strong action verbs", "Industry keywords">],
  "formatting_issues": [<2-4 formatting problems that hurt ATS parsing, e.g. "Tables detected — ATS cannot parse tables", "No clear section dividers">],
  "quick_wins": [<exactly 4 specific, actionable one-sentence improvements the candidate can make TODAY>],
  "ats_verdict": <one sentence honest verdict on ATS pass likelihood>
}}

Output nothing but the JSON."""

        json_llm = get_json_llm()
        response = json_llm.invoke([HumanMessage(content=prompt)])
        raw = response.content

        match = re.search(r'\{.*\}', raw, re.DOTALL)
        if match:
            data = json.loads(match.group(0))
        else:
            data = json.loads(raw.replace("```json", "").replace("```", "").strip())

        return data
    except Exception as e:
        print("ATS Check Error:", str(e))
        raise HTTPException(status_code=500, detail="Failed to analyse resume. Please try again.")


# ─── /tts ────────────────────────────────────────────────────────────────────
class TTSRequest(BaseModel):
    text: str

@app.post("/tts")
async def generate_tts(
    req: TTSRequest,
    current_user: dict = Depends(get_current_user),
):
    from fastapi.responses import Response
    import io

    text = req.text.strip()
    if not text:
        return Response(status_code=204)

    # ── Strategy 1: gTTS (Google) — reliable on cloud IPs ─────────────────────
    try:
        from gtts import gTTS
        print("[TTS] Trying gTTS (Google)...")
        tts = gTTS(text=text, lang='en', tld='com', slow=False)
        buf = io.BytesIO()
        tts.write_to_fp(buf)
        audio_bytes = buf.getvalue()
        if audio_bytes and len(audio_bytes) > 100:
            print(f"[TTS] gTTS success — {len(audio_bytes)} bytes")
            return Response(content=audio_bytes, media_type="audio/mpeg")
        print("[TTS] gTTS returned empty audio.")
    except Exception as e:
        print(f"[TTS] gTTS failed: {e}")

    # ── Strategy 2: edge-tts fallback ─────────────────────────────────────────
    try:
        import edge_tts, io as _io, asyncio as _asyncio
        print("[TTS] Falling back to edge-tts...")
        VOICES = ["en-US-JennyNeural", "en-US-GuyNeural"]
        for voice in VOICES:
            try:
                communicate = edge_tts.Communicate(text, voice)
                buf2 = _io.BytesIO()
                async for chunk in communicate.stream():
                    if chunk["type"] == "audio":
                        buf2.write(chunk["data"])
                audio_bytes2 = buf2.getvalue()
                if audio_bytes2 and len(audio_bytes2) > 100:
                    print(f"[TTS] edge-tts success with {voice} — {len(audio_bytes2)} bytes")
                    return Response(content=audio_bytes2, media_type="audio/mpeg")
                print(f"[TTS] edge-tts {voice} returned no audio.")
            except Exception as ve:
                print(f"[TTS] edge-tts {voice} error: {ve}")
    except Exception as e:
        print(f"[TTS] edge-tts import/setup failed: {e}")

    # ── Strategy 3: 204 — tells the frontend to use native browser TTS ─────────
    print("[TTS] All strategies failed. Returning 204 for native TTS fallback.")
    return Response(status_code=204)


# ─── /analytics/guidance ─────────────────────────────────────────────────────
class AnalyticsRequest(BaseModel):
    history: list[dict]


class ExamCompleteRequest(BaseModel):
    session_id: str
    transcript: list[dict[str, Any]]
    interaction_metrics: dict[str, Any] = {}


def _format_exam_transcript(items: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for item in items:
        role = (item.get("role") or "").strip().lower()
        text = (item.get("content") or "").strip()
        if not text:
            continue
        if role == "user":
            lines.append(f"Candidate: {text}")
        elif role == "ai":
            lines.append(f"Interviewer: {text}")
    return "\n".join(lines)[:25000]


def _safe_float(v: Any, fallback: float = 0.0) -> float:
    try:
        return float(v)
    except Exception:
        return fallback


def _looks_like_static_exam_template(assessment: dict[str, Any]) -> bool:
    scores = assessment.get("scores", {}) or {}
    quotes = assessment.get("quotes", {}) or {}
    rec = (assessment.get("recommendation", {}) or {}).get("reason", "")

    expected_scores = {
        "communication_clarity": 4,
        "warmth": 4,
        "patience": 3,
        "ability_to_simplify": 4,
        "english_fluency": 4,
    }

    score_match = all(_safe_float(scores.get(k), -1) == v for k, v in expected_scores.items())
    quote_markers = [
        "pizza into equal slices",
        "it's okay to feel stuck",
        "check after each one",
        "rephrase and ask the child",
    ]
    quote_blob = " ".join(str(v).lower() for v in quotes.values())
    has_template_quotes = any(m in quote_blob for m in quote_markers)
    has_template_reason = "strong clarity and simplification" in str(rec).lower()
    return score_match or has_template_quotes or has_template_reason


def _extract_candidate_lines(transcript_text: str) -> list[str]:
    lines = []
    for line in transcript_text.splitlines():
        if line.lower().startswith("candidate:"):
            content = line.split(":", 1)[1].strip()
            if content:
                lines.append(content)
    return lines


def _heuristic_exam_assessment(transcript_text: str, interaction_metrics: dict[str, Any]) -> dict[str, Any]:
    turns = int(_safe_float(interaction_metrics.get("total_user_turns"), 0))
    avg_words = _safe_float(interaction_metrics.get("avg_user_words"), 0.0)
    one_word = int(_safe_float(interaction_metrics.get("one_word_answers"), 0))
    tangents = int(_safe_float(interaction_metrics.get("long_tangent_answers"), 0))
    followup = _safe_float(interaction_metrics.get("followup_compliance"), 0.5)

    base = 2.6
    base += 0.4 if turns >= 5 else (-0.6 if turns <= 2 else 0.0)
    base += max(-0.6, min(0.8, (avg_words - 10.0) / 18.0))
    base -= min(0.8, one_word * 0.18)
    base -= min(0.7, tangents * 0.2)
    base += (followup - 0.5) * 0.8

    def clamp(v: float) -> float:
        return round(max(1.0, min(5.0, v)), 1)

    scores = {
        "communication_clarity": clamp(base - 0.1),
        "warmth": clamp(base - 0.2),
        "patience": clamp(base - 0.1 - (0.2 if one_word > 1 else 0.0)),
        "ability_to_simplify": clamp(base),
        "english_fluency": clamp(base + 0.1),
    }

    weights = {
        "communication_clarity": 0.25,
        "warmth": 0.15,
        "patience": 0.20,
        "ability_to_simplify": 0.25,
        "english_fluency": 0.15,
    }

    weighted_overall = round(sum(scores[k] * weights[k] for k in weights), 2)
    min_core = min(scores.values()) if scores else 1.0

    if turns < 3:
        decision = "fail"
        reason = "Insufficient candidate evidence in transcript to validate tutoring readiness."
    elif weighted_overall >= 3.6 and min_core >= 3.0:
        decision = "pass"
        reason = "Consistent soft-skill signals for child tutoring across clarity, simplification, and communication."
    elif weighted_overall >= 2.8:
        decision = "borderline"
        reason = "Some tutoring signals present, but performance was inconsistent and needs improvement before next round."
    else:
        decision = "fail"
        reason = "Current interview responses did not demonstrate sufficient tutoring soft-skill readiness."

    candidate_lines = _extract_candidate_lines(transcript_text)
    fallback_quote = candidate_lines[0] if candidate_lines else "Insufficient verbal evidence from candidate."
    quotes = {
        "communication_clarity": candidate_lines[0] if len(candidate_lines) > 0 else fallback_quote,
        "warmth": candidate_lines[1] if len(candidate_lines) > 1 else fallback_quote,
        "patience": candidate_lines[2] if len(candidate_lines) > 2 else fallback_quote,
        "ability_to_simplify": candidate_lines[3] if len(candidate_lines) > 3 else fallback_quote,
        "english_fluency": candidate_lines[4] if len(candidate_lines) > 4 else fallback_quote,
    }

    weak = []
    if scores["ability_to_simplify"] < 3.0:
        weak.append({
            "question": "Concept explanation prompt",
            "candidate_answer": quotes["ability_to_simplify"],
            "reason": "Explanation lacked child-friendly simplification.",
        })
    if scores["patience"] < 3.0:
        weak.append({
            "question": "Student frustration handling",
            "candidate_answer": quotes["patience"],
            "reason": "Responses did not show strong patience scaffolding strategies.",
        })

    return {
        "scores": scores,
        "quotes": quotes,
        "weights": weights,
        "weighted_overall": weighted_overall,
        "recommendation": {"decision": decision, "reason": reason},
        "interaction_metrics": interaction_metrics,
        "wrong_answers": weak,
    }


@app.post("/exam/complete")
async def complete_exam_session(
    request: Request,
    payload: ExamCompleteRequest,
    current_user: dict = Depends(get_current_user),
):
    await check_rate_limit(request.client.host)
    _verify_session_owner(payload.session_id, current_user.get("id"))

    from langchain_core.messages import HumanMessage
    from services.groq_client import get_json_llm
    from prompts.rubric import get_rubric_prompt
    import json
    import re

    transcript_text = _format_exam_transcript(payload.transcript)
    interaction_json = json.dumps(payload.interaction_metrics or {}, ensure_ascii=True)
    rubric_prompt = get_rubric_prompt("exam")
    prompt = rubric_prompt.format(transcript=transcript_text, interaction_metrics=interaction_json)

    assessment: dict[str, Any]
    raw_content = ""
    try:
        json_llm = get_json_llm()
        response = json_llm.invoke([HumanMessage(content=prompt)])
        raw_content = response.content
        match = re.search(r"\{.*\}", raw_content, re.DOTALL)
        if match:
            assessment = json.loads(match.group(0))
        else:
            assessment = json.loads(raw_content.replace("```json", "").replace("```", "").strip())
    except Exception as e:
        assessment = {
            "error": f"Exam assessment parse error: {str(e)}",
            "scores": {},
            "quotes": {},
            "weights": {},
            "weighted_overall": 0,
            "recommendation": {"decision": "hold", "reason": "Assessment generation failed."},
            "interaction_metrics": payload.interaction_metrics or {},
        }

    scores = assessment.get("scores", {}) or {}
    quotes = assessment.get("quotes", {}) or {}
    weights = assessment.get("weights", {}) or {}
    weighted_overall = _safe_float(assessment.get("weighted_overall"), 0.0)

    if not weighted_overall and scores:
        weighted_sum = 0.0
        total_weight = 0.0
        for k, v in scores.items():
            w = _safe_float(weights.get(k), 0.0)
            if w <= 0:
                continue
            weighted_sum += _safe_float(v, 0.0) * w
            total_weight += w
        if total_weight > 0:
            weighted_overall = round(weighted_sum / total_weight, 2)

    recommendation = assessment.get("recommendation", {"decision": "hold", "reason": "No recommendation generated."})
    wrong_answers = assessment.get("wrong_answers", [])
    interaction_metrics = assessment.get("interaction_metrics", payload.interaction_metrics or {})

    if _looks_like_static_exam_template(assessment):
        assessment = _heuristic_exam_assessment(transcript_text, payload.interaction_metrics or {})
        scores = assessment.get("scores", {}) or {}
        quotes = assessment.get("quotes", {}) or {}
        weights = assessment.get("weights", {}) or {}
        weighted_overall = _safe_float(assessment.get("weighted_overall"), 0.0)
        recommendation = assessment.get("recommendation", {"decision": "hold", "reason": "No recommendation generated."})
        wrong_answers = assessment.get("wrong_answers", [])
        interaction_metrics = assessment.get("interaction_metrics", payload.interaction_metrics or {})

    metadata = {
        "quotes": quotes,
        "weights": weights,
        "weighted_overall": weighted_overall,
        "recommendation": recommendation,
        "interaction_metrics": interaction_metrics,
        "wrong_answers": wrong_answers,
        "mode": "exam",
    }

    save_assessment(payload.session_id, scores, metadata)
    update_session_status(payload.session_id, "finished")

    return {
        "status": "finished",
        "assessment": {
            "scores": scores,
            "quotes": quotes,
            "weights": weights,
            "weighted_overall": weighted_overall,
            "recommendation": recommendation,
            "interaction_metrics": interaction_metrics,
            "wrong_answers": wrong_answers,
        },
    }

@app.post("/analytics/guidance")
async def generate_analytics_guidance(
    req: AnalyticsRequest,
    current_user: dict = Depends(get_current_user),
):
    import json, re
    from langchain_core.messages import HumanMessage, SystemMessage
    from services.groq_client import get_json_llm

    key_totals: dict[str, float] = {}
    key_counts: dict[str, int] = {}
    session_context = []

    for item in req.history:
        if not isinstance(item, dict):
            continue
        scores = item.get("scores", item)
        name = item.get("session_name", "Unknown Interview")
        date = item.get("date", "")

        if not isinstance(scores, dict):
            continue

        session_lines = []
        for k, v in scores.items():
            try:
                val = float(v)
                key_totals[k] = key_totals.get(k, 0.0) + val
                key_counts[k] = key_counts.get(k, 0) + 1
                session_lines.append(f"  {k}: {val}/5")
            except (ValueError, TypeError):
                continue

        if session_lines:
            session_context.append(f"- {name} ({date}):\n" + "\n".join(session_lines))

    if not key_totals:
        return {
            "overview": "No completed interview data found yet. Complete at least one interview session to receive your personalised coaching report.",
            "action_items": [
                "Complete your first Jigyasa interview session to unlock AI coaching.",
                "Use the Resume-to-Prep Matrix tool on the home page to generate practice questions.",
                "Review the interview guidance articles in your dashboard."
            ]
        }

    averages = {k: round(key_totals[k] / key_counts[k], 2) for k in key_totals if key_counts[k] > 0}
    sorted_scores = sorted(averages.items(), key=lambda x: x[1])
    weakest = sorted_scores[:2]
    strongest = sorted(averages.items(), key=lambda x: x[1], reverse=True)[:2]

    sessions_text = "\n".join(session_context) if session_context else "Score data provided."
    averages_text = "\n".join([f"  {k}: {v}/5" for k, v in averages.items()])

    system_msg = "You are a senior engineering manager and expert interview coach. You provide highly personalised, data-driven feedback to candidates based on their actual interview performance data. Always respond in JSON."

    user_msg = f"""A candidate has completed {len(session_context)} interview session(s) on the Jigyasa AI Interview Platform. Here is their full performance history:

{sessions_text}

Their CALCULATED AVERAGE scores across all sessions (out of 5):
{averages_text}

Their STRONGEST areas: {', '.join([f"{k} ({v}/5)" for k, v in strongest])}
Their WEAKEST areas (needs most improvement): {', '.join([f"{k} ({v}/5)" for k, v in weakest])}

Write a personalised 2-paragraph coaching report:
- Paragraph 1: Acknowledge their strengths with the exact scores, be specific and encouraging.
- Paragraph 2: Clearly identify their 1-2 weakest areas by name and exact average score, explain what this means practically, and tell them to use Jigyasa's complimentary Resume-to-Prep Matrix question generator (on the landing page) to get a custom question bank for targeted practice.

Then provide exactly 3 specific, actionable improvement steps tailored to their WEAKEST areas. At least one step must mention using the Resume-to-Prep Matrix question generator.

Respond ONLY with this JSON structure:
{{
  "overview": "paragraph 1 text\\n\\nparagraph 2 text",
  "action_items": ["step 1", "step 2", "step 3"]
}}"""

    try:
        json_llm = get_json_llm()
        response = json_llm.invoke([
            SystemMessage(content=system_msg),
            HumanMessage(content=user_msg)
        ])
        raw_content = response.content
        try:
            data = json.loads(raw_content)
        except json.JSONDecodeError:
            match = re.search(r'\{.*\}', raw_content, re.DOTALL)
            if match:
                data = json.loads(match.group(0))
            else:
                raise ValueError("No JSON found in response")

        if "overview" not in data or "action_items" not in data:
            raise ValueError("Missing required keys in response")

        return data

    except Exception as e:
        import traceback
        traceback.print_exc()
        print("Analytics Route Error:", str(e))
        weak_names = [k for k, v in weakest]
        return {
            "overview": f"Based on your {len(session_context)} completed interview(s), your average scores show strengths in {strongest[0][0]} ({strongest[0][1]}/5). Your primary area for growth is {weakest[0][0]} ({weakest[0][1]}/5) — a very common gap that can be closed with consistent, targeted practice.\n\nWe recommend using Jigyasa's complimentary Resume-to-Prep Matrix on the home page to generate a custom question bank focused specifically on {', '.join(weak_names)}.",
            "action_items": [
                f"Use the Resume-to-Prep Matrix question generator on the Jigyasa home page to get practice questions targeting your weakest area: {weakest[0][0]}.",
                f"For each upcoming interview, prepare 2-3 strong examples that demonstrate {weakest[0][0]} using the STAR method (Situation, Task, Action, Result).",
                "Complete a mock interview session weekly and track your scores in this Analytics dashboard to measure improvement over time."
            ]
        }
