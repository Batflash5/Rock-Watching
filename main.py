from __future__ import annotations
from datetime import datetime, timezone
import uuid
from typing import Literal, Optional

from fastapi import FastAPI, HTTPException, Depends
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from sqlalchemy import (
    create_engine, Column, String, DateTime, Integer, Boolean, ForeignKey
)
from sqlalchemy.orm import sessionmaker, declarative_base, Session, relationship
from datetime import datetime, timezone

# -------------------------
# Config
# -------------------------
DATABASE_URL = "sqlite:///./rocks.db"
ORIGINS = ["*"]  # tighten in prod

engine = create_engine(
    DATABASE_URL, connect_args={"check_same_thread": False}
)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()

app = FastAPI(title="Pet Rock Care Simulator", version="1.0.0")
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

# Decay model: computed on access using elapsed time (minutes) since last_updated
# Rates per hour (tweak freely):
DECAY_RATES = {
    "hunger_per_hour": 8,       # +8 per hour
    "happiness_per_hour": -5,   # -5 per hour
    "cleanliness_per_hour": -6, # -6 per hour
}

def apply_decay(rock: Rock) -> None:
    now = datetime.now(timezone.utc)
    last = as_aware_utc(rock.last_updated)   # <-- ensure aware UTC
    elapsed = (now - last).total_seconds() / 3600.0
    if elapsed <= 0:
        return

    rock.hunger = clamp(int(round(rock.hunger + DECAY_RATES["hunger_per_hour"] * elapsed)))
    rock.happiness = clamp(int(round(rock.happiness + DECAY_RATES["happiness_per_hour"] * elapsed)))
    rock.cleanliness = clamp(int(round(rock.cleanliness + DECAY_RATES["cleanliness_per_hour"] * elapsed)))

    if rock.hunger >= 100 or rock.happiness <= 0 or rock.cleanliness <= 0:
        rock.is_alive = False

    rock.last_updated = now

def get_user_and_rock(db: Session, user_id: str) -> tuple[User, Rock]:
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
# Routes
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

    # Apply action effects
    if req.action == "feed":
        rock.hunger = clamp(rock.hunger - 30)
        rock.happiness = clamp(rock.happiness + 5)
        # cleanliness unchanged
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

    # Optionally include message in a header? Keeping response minimal & deterministic.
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
    return rock_to_response(user.id, rock)

@app.get("/")
def root():
    return {"message": "Pet Rock Care Simulator API is running. Use /adopt, /status, /action, /reset."}
