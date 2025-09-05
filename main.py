# main.py
# (Gemini-integrated Pet Rock Care Simulator plus Suggest Name / Backstory endpoint,
#  plus Event logging, /fortune and /summary endpoints)
from __future__ import annotations
from datetime import datetime, timezone
import uuid
import os
import base64
import io
import wave
import json
import random
import re
from typing import Literal, Optional, Tuple

from fastapi import FastAPI, HTTPException, Depends
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from sqlalchemy import (
    create_engine, Column, String, DateTime, Integer, Boolean, ForeignKey
)
from sqlalchemy.orm import sessionmaker, declarative_base, Session, relationship
import requests

# -------------------------
# Config
# -------------------------
DATABASE_URL = "sqlite:///./rocks.db"
ORIGINS = ["*"]  # tighten in prod
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")  # must be set in environment

engine = create_engine(
    DATABASE_URL, connect_args={"check_same_thread": False}
)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()

app = FastAPI(title="Pet Rock Care Simulator", version="1.3.0-with-fortune-summary")
app.add_middleware(
    CORSMiddleware,
    allow_origins=ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# -------------------------
# DB Models
# -------------------------
class User(Base):
    __tablename__ = "users"
    id = Column(String, primary_key=True, index=True)  # UUID
    name = Column(String, nullable=False)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    rock = relationship("Rock", back_populates="owner", uselist=False, cascade="all, delete-orphan")


class Rock(Base):
    __tablename__ = "rocks"
    id = Column(String, primary_key=True, index=True)  # UUID
    owner_id = Column(String, ForeignKey("users.id"), unique=True, nullable=False)
    name = Column(String, nullable=False)

    hunger = Column(Integer, default=20)       # 0 (good) .. 100 (starving)
    happiness = Column(Integer, default=80)    # 0 (sad) .. 100 (ecstatic)
    cleanliness = Column(Integer, default=80)  # 0 (filthy) .. 100 (sparkling)
    is_alive = Column(Boolean, default=True)

    last_updated = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

    owner = relationship("User", back_populates="rock")
    # events relationship (Event defined below)
    events = relationship("Event", back_populates="rock", cascade="all, delete-orphan")

# Event model defined after Rock to avoid forward-ref issues
class Event(Base):
    __tablename__ = "events"
    id = Column(String, primary_key=True, index=True)
    rock_id = Column(String, ForeignKey("rocks.id"), nullable=False, index=True)
    type = Column(String, nullable=False)   # e.g., 'action', 'adopt', 'diary', 'talk', 'reset', 'fortune', 'summary'
    detail = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

    rock = relationship("Rock", back_populates="events")

# Create/upgrade tables (idempotent)
Base.metadata.create_all(bind=engine)

# -------------------------
# Pydantic Schemas
# -------------------------
class AdoptRequest(BaseModel):
    user_name: str = Field(..., min_length=1, max_length=40)
    rock_name: str = Field(..., min_length=1, max_length=40)

class StatusResponse(BaseModel):
    user_id: str
    rock_name: str
    hunger: int
    happiness: int
    cleanliness: int
    is_alive: bool
    last_updated: datetime

class ActionRequest(BaseModel):
    user_id: str
    action: Literal["feed", "clean", "play"]

class ResetRequest(BaseModel):
    user_id: str
    rock_name: Optional[str] = None

# Gemini integration schemas
class TalkRequest(BaseModel):
    user_id: str
    message: str
    personality: Optional[str] = "grumpy"

class TalkResponse(BaseModel):
    reply: str

class DiaryRequest(BaseModel):
    user_id: str
    voice: Optional[str] = "Kore"  # default voice

class DiaryResponse(BaseModel):
    diary_text: str
    audio_data_url: Optional[str] = None

class SuggestNameRequest(BaseModel):
    user_id: Optional[str] = None
    user_name: Optional[str] = None
    seed: Optional[str] = None
    personality: Optional[str] = "whimsical"

class NameBackstoryResponse(BaseModel):
    name: str
    backstory: str

class FortuneResponse(BaseModel):
    fortune: str

class SummaryResponse(BaseModel):
    summary: str

# -------------------------
# Helpers
# -------------------------
def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

def clamp(v: int, lo: int = 0, hi: int = 100) -> int:
    return max(lo, min(hi, v))

def as_aware_utc(dt: datetime) -> datetime:
    """Coerce a datetime to timezone-aware UTC."""
    if dt is None:
        return datetime.now(timezone.utc)
    if dt.tzinfo is None:
        # SQLite often strips tz; treat stored value as UTC
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)

# Event logging helper
def log_event(db: Session, rock: Rock, event_type: str, detail: Optional[str] = None) -> None:
    try:
        ev = Event(id=str(uuid.uuid4()), rock_id=rock.id, type=event_type, detail=(detail or "")[:1000], created_at=datetime.now(timezone.utc))
        db.add(ev)
        db.commit()
    except Exception:
        # Do not fail app flow if logging fails; swallow but you may want to log in real app
        db.rollback()

# Decay model: computed on access using elapsed time (minutes) since last_updated
# Rates per hour (tweak freely):
DECAY_RATES = {
    "hunger_per_hour": 8,       # +8 per hour
    "happiness_per_hour": -5,   # -5 per hour
    "cleanliness_per_hour": -6, # -6 per hour
}

def apply_decay(rock: Rock) -> None:
    now = datetime.now(timezone.utc)
    last = as_aware_utc(rock.last_updated)
    elapsed = (now - last).total_seconds() / 3600.0
    if elapsed <= 0:
        return

    # Apply linear decay
    rock.hunger = clamp(int(round(rock.hunger + DECAY_RATES["hunger_per_hour"] * elapsed)))
    rock.happiness = clamp(int(round(rock.happiness + DECAY_RATES["happiness_per_hour"] * elapsed)))
    rock.cleanliness = clamp(int(round(rock.cleanliness + DECAY_RATES["cleanliness_per_hour"] * elapsed)))

    # Death conditions
    if rock.hunger >= 100 or rock.happiness <= 0 or rock.cleanliness <= 0:
        rock.is_alive = False

    rock.last_updated = now

def get_user_and_rock(db: Session, user_id: str) -> Tuple[User, Rock]:
    user = db.get(User, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found.")
    rock = user.rock
    if not rock:
        raise HTTPException(status_code=404, detail="Rock not found.")
    apply_decay(rock)
    return user, rock

def rock_to_response(user_id: str, rock: Rock) -> StatusResponse:
    return StatusResponse(
        user_id=user_id,
        rock_name=rock.name,
        hunger=rock.hunger,
        happiness=rock.happiness,
        cleanliness=rock.cleanliness,
        is_alive=rock.is_alive,
        last_updated=rock.last_updated,
    )

# -------------------------
# Gemini helpers (REST-based)
# -------------------------
GEMINI_TEXT_MODEL = "gemini-2.5-pro"
GEMINI_TTS_MODEL = "gemini-2.5-flash-preview-tts"
GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"

def _gemini_headers():
    key = GEMINI_API_KEY or os.getenv("GEMINI_API_KEY")
    if not key:
        raise RuntimeError("GEMINI_API_KEY not set in environment")
    return {"x-goog-api-key": key, "Content-Type": "application/json"}

def _extract_text_from_gemini(resp_json: dict) -> str:
    # Try structured path used in many examples
    try:
        candidates = resp_json.get("candidates") or []
        if candidates and len(candidates) > 0:
            parts = candidates[0].get("content", {}).get("parts", [])
            texts = []
            for p in parts:
                t = p.get("text")
                if t:
                    texts.append(t)
            if texts:
                return "".join(texts)
    except Exception:
        pass
    # Fallbacks
    if "text" in resp_json:
        return resp_json["text"]
    return ""

def _extract_audio_base64_from_gemini(resp_json: dict) -> Optional[str]:
    try:
        candidates = resp_json.get("candidates") or []
        if candidates:
            parts = candidates[0].get("content", {}).get("parts", [])
            if parts:
                inline = parts[0].get("inlineData") or parts[0].get("inline_data")
                if inline and "data" in inline:
                    return inline["data"]
    except Exception:
        pass
    return None

def gemini_generate_text(prompt: str, model: str = GEMINI_TEXT_MODEL, timeout: int = 20) -> str:
    url = f"{GEMINI_API_BASE}/{model}:generateContent"
    payload = {"contents": [{"parts": [{"text": prompt}]}]}
    headers = _gemini_headers()
    resp = requests.post(url, json=payload, headers=headers, timeout=timeout)
    if not resp.ok:
        raise HTTPException(status_code=502, detail=f"Gemini text generation failed: {resp.status_code} {resp.text}")
    data = resp.json()
    return _extract_text_from_gemini(data) or ""

def gemini_generate_tts_wav_base64(text: str, voice_name: str = "Kore", model: str = GEMINI_TTS_MODEL, timeout: int = 60) -> str:
    url = f"{GEMINI_API_BASE}/{model}:generateContent"
    payload = {
        "contents": [{"parts": [{"text": text}]}],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {
                "voiceConfig": {
                    "prebuiltVoiceConfig": {
                        "voiceName": voice_name
                    }
                }
            }
        }
    }
    headers = _gemini_headers()
    resp = requests.post(url, json=payload, headers=headers, timeout=timeout)
    if not resp.ok:
        raise HTTPException(status_code=502, detail=f"Gemini TTS failed: {resp.status_code} {resp.text}")
    data = resp.json()
    audio_b64_pcm = _extract_audio_base64_from_gemini(data)
    if not audio_b64_pcm:
        raise HTTPException(status_code=502, detail="Gemini TTS response format unexpected: missing audio data")
    pcm_bytes = base64.b64decode(audio_b64_pcm)
    # Convert PCM (s16le, 24000 Hz, mono) to a WAV container in memory
    with io.BytesIO() as buf:
        wf = wave.open(buf, 'wb')
        wf.setnchannels(1)
        wf.setsampwidth(2)  # 16-bit PCM
        wf.setframerate(24000)
        wf.writeframes(pcm_bytes)
        wf.close()
        wav_bytes = buf.getvalue()
    wav_b64 = base64.b64encode(wav_bytes).decode('ascii')
    return wav_b64

# -------------------------
# Routes (existing + augmented with event logging)
# -------------------------
@app.post("/adopt", response_model=StatusResponse)
def adopt(req: AdoptRequest, db: Session = Depends(get_db)):
    # Create user & rock (one rock per user)
    user_id = str(uuid.uuid4())
    rock_id = str(uuid.uuid4())
    user = User(id=user_id, name=req.user_name)
    rock = Rock(
        id=rock_id,
        owner_id=user_id,
        name=req.rock_name,
        hunger=20,
        happiness=80,
        cleanliness=80,
        is_alive=True,
    )
    user.rock = rock
    db.add(user)
    db.commit()
    db.refresh(user)
    db.refresh(rock)

    # Log adoption event
    log_event(db, rock, "adopt", f"Adopted by {user.name}")

    return rock_to_response(user.id, rock)

@app.get("/status", response_model=StatusResponse)
def status(user_id: str, db: Session = Depends(get_db)):
    _, rock = get_user_and_rock(db, user_id)
    db.commit()
    return rock_to_response(user_id, rock)

@app.post("/action", response_model=StatusResponse)
def action(req: ActionRequest, db: Session = Depends(get_db)):
    _, rock = get_user_and_rock(db, req.user_id)

    if not rock.is_alive:
        raise HTTPException(status_code=400, detail="Your rock has perished 💀. Please /reset to adopt a new one.")

    # preserve old stats
    old_hunger, old_happiness, old_cleanliness = rock.hunger, rock.happiness, rock.cleanliness

    # Apply action effects
    if req.action == "feed":
        rock.hunger = clamp(rock.hunger - 30)
        rock.happiness = clamp(rock.happiness + 5)
        message = "Nom nom. Your rock feels fuller."
    elif req.action == "clean":
        rock.cleanliness = clamp(rock.cleanliness + 40)
        rock.happiness = clamp(rock.happiness - 2)  # rocks hate showers, obviously
        message = "Sparkly! Your rock smells… like a rock."
    elif req.action == "play":
        rock.happiness = clamp(rock.happiness + 25)
        rock.hunger = clamp(rock.hunger + 10)
        rock.cleanliness = clamp(rock.cleanliness - 10)
        message = "Weee! Your rock rolled enthusiastically."
    else:
        raise HTTPException(status_code=400, detail="Invalid action.")

    # Post-action death check
    if rock.hunger >= 100 or rock.happiness <= 0 or rock.cleanliness <= 0:
        rock.is_alive = False
        message = "Oh no! The rock couldn't handle that and has perished 💀."

    rock.last_updated = datetime.now(timezone.utc)
    db.commit()
    db.refresh(rock)

    # Log event with pre/post stats
    detail = (f"{req.action}: hunger {old_hunger}->{rock.hunger}, "
              f"happiness {old_happiness}->{rock.happiness}, "
              f"cleanliness {old_cleanliness}->{rock.cleanliness}")
    log_event(db, rock, "action", detail)

    return rock_to_response(req.user_id, rock)

@app.post("/reset", response_model=StatusResponse)
def reset(req: ResetRequest, db: Session = Depends(get_db)):
    user = db.get(User, req.user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found.")

    if user.rock:
        db.delete(user.rock)
        db.commit()

    rock_id = str(uuid.uuid4())
    rock = Rock(
        id=rock_id,
        owner_id=user.id,
        name=(req.rock_name or "Pebbles"),
        hunger=20,
        happiness=80,
        cleanliness=80,
        is_alive=True,
        last_updated=datetime.now(timezone.utc),
    )
    user.rock = rock
    db.add(rock)
    db.commit()
    db.refresh(rock)

    log_event(db, rock, "reset", f"Reset to {rock.name}")

    return rock_to_response(user.id, rock)

@app.get("/")
def root():
    return {"message": "Pet Rock Care Simulator API is running. Use /adopt, /status, /action, /reset, /talk, /diary, /suggest-name, /fortune, /summary."}

# -------------------------
# talk & diary (Gemini integration)
# -------------------------
@app.post("/talk", response_model=TalkResponse)
def talk(req: TalkRequest, db: Session = Depends(get_db)):
    # fetch rock state to include context
    _, rock = get_user_and_rock(db, req.user_id)
    # build prompt
    prompt = (f"System: You are '{rock.name}', a pet rock with a {req.personality} personality. "
              "Keep replies short (1-3 sentences), playful, and family-friendly. "
              f"Rock stats: hunger={rock.hunger}, happiness={rock.happiness}, cleanliness={rock.cleanliness}.\n"
              f"User: {req.message}\nAssistant:")
    try:
        reply = gemini_generate_text(prompt)
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))

    # Log talk event (store both user message and rock reply truncated)
    try:
        log_event(db, rock, "talk", f"user:{req.message[:200]} | reply:{(reply or '')[:200]}")
    except Exception:
        pass

    return TalkResponse(reply=reply or "...grunts quietly...")

@app.post("/diary", response_model=DiaryResponse)
def diary(req: DiaryRequest, db: Session = Depends(get_db)):
    _, rock = get_user_and_rock(db, req.user_id)
    prompt = (f"You are '{rock.name}', a small pet rock who writes short diary entries in first person. "
              f"Keep entries between 20-60 words and include one sensory detail (sun, rain, soil).\n"
              f"Stats: hunger={rock.hunger}, happiness={rock.happiness}, cleanliness={rock.cleanliness}.\n"
              "Write a single diary entry.")
    diary_text = gemini_generate_text(prompt)
    # Generate TTS WAV base64 via Gemini TTS model
    audio_data_url = None
    try:
        wav_b64 = gemini_generate_tts_wav_base64(diary_text, voice_name=(req.voice or "Kore"))
        audio_data_url = f"data:audio/wav;base64,{wav_b64}"
    except Exception:
        # if TTS fails, still return text
        audio_data_url = None

    # Log diary event
    try:
        log_event(db, rock, "diary", (diary_text or "")[:1000])
    except Exception:
        pass

    return DiaryResponse(diary_text=diary_text or "...", audio_data_url=audio_data_url)

# -------------------------
# Suggest name & backstory (existing)
# -------------------------
@app.post("/suggest-name", response_model=NameBackstoryResponse)
def suggest_name(req: SuggestNameRequest, db: Session = Depends(get_db)):
    seed_text = (req.seed or "").strip()
    if req.user_id:
        user = db.get(User, req.user_id)
        if user:
            seed_text = (seed_text + " " + (user.name or "")).strip()
    elif req.user_name:
        seed_text = (seed_text + " " + req.user_name).strip()

    prompt = (
        f"You are a whimsical rock-namer. Generate a rock name (1-2 words) and a short backstory (1-2 sentences). "
        "Return output in strict JSON only with keys exactly: \"name\" and \"backstory\".\n"
        f"Seed information (may be empty): \"{seed_text}\".\n"
        "Constraints: family-friendly, concise. Example:\n"
        '{"name": "Pebbleton", "backstory": "Pebbleton once sat on a sun-warmed windowsill and dreamt of rolling to the sea."}\n'
        "Now produce the JSON output only."
    )

    try:
        raw = gemini_generate_text(prompt)
    except HTTPException as e:
        raise e
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Name generation failed: {e}")

    name = None
    backstory = None
    s = (raw or "").strip()

    # Try extracting JSON substring
    start = s.find('{')
    end = s.rfind('}')
    if start != -1 and end != -1 and end > start:
        candidate = s[start:end+1]
        try:
            parsed = json.loads(candidate)
            name = parsed.get("name")
            backstory = parsed.get("backstory")
        except Exception:
            pass

    # Fallback parsing heuristics
    if not name:
        lines = [ln.strip() for ln in s.splitlines() if ln.strip()]
        if lines:
            for ln in lines[:3]:
                m = re.search(r'["\']?name["\']?\s*[:\-]\s*["\']?([^"\']+)', ln, re.IGNORECASE)
                if m:
                    name = m.group(1).strip()
                    break
            if not name:
                first = lines[0]
                if ':' in first:
                    name = first.split(':', 1)[1].strip().split('.')[0].strip()
                else:
                    parts = first.split()
                    name = " ".join(parts[:2]).strip()
            if len(lines) > 1:
                backstory = " ".join(lines[1:]).strip()

    if not name:
        fallback_names = ["Pebbles", "Rocky", "Boulder", "Flint", "Gneiss", "Shard", "Pebbleton", "Stoney", "Lode"]
        name = random.choice(fallback_names)
    if not backstory or len(backstory) < 10:
        backstory = f"{name} has a quiet past and enjoys warm sunlight on calm afternoons."

    return NameBackstoryResponse(name=name, backstory=backstory)

# -------------------------
# New endpoints: fortune & summary
# -------------------------
@app.get("/fortune", response_model=FortuneResponse)
def fortune(user_id: str, db: Session = Depends(get_db)):
    """
    Return a single-sentence playful fortune for the user's rock.
    """
    _, rock = get_user_and_rock(db, user_id)
    prompt = (
        f"You are a playful rock fortune-teller. Given the rock named '{rock.name}' with stats "
        f"hunger={rock.hunger}, happiness={rock.happiness}, cleanliness={rock.cleanliness}, "
        "produce exactly one family-friendly, playful sentence as a fortune. Keep it concise and end with an emoji."
    )
    try:
        fortune_text = gemini_generate_text(prompt, timeout=10)
    except Exception as e:
        # return fallback fortune
        fortune_text = f"{rock.name} senses calm weather ahead — maybe a nap in the sun. 🪨"
    # log fortune event
    try:
        log_event(db, rock, "fortune", (fortune_text or "")[:500])
    except Exception:
        pass
    return FortuneResponse(fortune=fortune_text)

@app.get("/summary", response_model=SummaryResponse)
def summary(user_id: str, limit: int = 10, db: Session = Depends(get_db)):
    """
    Summarize recent events for the user's rock into 2-3 concise bullet points (wry tone).
    """
    _, rock = get_user_and_rock(db, user_id)
    # Fetch recent events (most recent first)
    events = db.query(Event).filter(Event.rock_id == rock.id).order_by(Event.created_at.desc()).limit(limit).all()
    if not events:
        return SummaryResponse(summary="No recent events to summarize.")
    # Build chronological text (oldest -> newest)
    lines = []
    for e in reversed(events):
        ts = as_aware_utc(e.created_at).isoformat()
        detail = (e.detail or "").replace("\n", " ").strip()
        lines.append(f"{ts} | {e.type}: {detail}")
    events_text = "\n".join(lines)
    prompt = (
        f"Summarize the following recent events about the rock named '{rock.name}' into 2–3 concise bullet points in a wry tone. "
        "Use past tense. Keep it short (under 80 words).\n\n"
        f"{events_text}"
    )
    try:
        summary_text = gemini_generate_text(prompt, timeout=20)
    except Exception:
        summary_text = "Couldn't generate a summary at the moment. Try again later."
    # Log summary-request event
    try:
        log_event(db, rock, "summary", (summary_text or "")[:1000])
    except Exception:
        pass
    return SummaryResponse(summary=summary_text)
