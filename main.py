"""SupleMix backend: account + onboarding (FastAPI).
Run:  pip install -r requirements.txt && uvicorn main:app --reload
Open: http://localhost:8000
Database: SQLite by default; set DATABASE_URL=postgresql+psycopg2://user:pw@192.168.1.2:5432/suplemix for PostgreSQL.
"""
import os, math, time, hmac, hashlib, secrets, datetime as dt
from typing import Literal
import re, bcrypt, jwt
from fastapi import FastAPI, Depends, HTTPException
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator
from fastapi import Request, Response, Header
from mailer import send_otp_email
from vision import analyze, VisionError
from chat_ai import reply as ai_reply
from sqlalchemy import create_engine, String, Float, Date, ForeignKey, select, delete, update, inspect, text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker, Session

SECRET = os.getenv("SECRET_KEY", "change-me-in-production")
DB_URL = os.getenv("DATABASE_URL", "sqlite:///suplemix.db")
if DB_URL.startswith(("postgres://", "postgresql://")):      # Render gives postgres://
    DB_URL = "postgresql+psycopg2://" + DB_URL.split("://", 1)[1]
ADMIN_EMAIL = os.getenv("ADMIN_EMAIL", "").lower()           # this email becomes admin when it registers
TERMS_VERSION = "2026-12-01"                                 # bump this when terms.html / privacy.html change: everyone is asked to accept again
engine = create_engine(DB_URL)
SessionLocal = sessionmaker(engine)

class Base(DeclarativeBase): pass

class User(Base):                      # tbl_user
    __tablename__ = "tbl_user"
    user_id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(500), unique=True)
    password: Mapped[str] = mapped_column(String(100))   # bcrypt hash is 60 chars, so the dictionary's Varchar(8) must grow
    email: Mapped[str] = mapped_column(String(500), unique=True)
    role: Mapped[str] = mapped_column(String(10), default="user")  # RBAC: user / admin
    email_verified: Mapped[bool] = mapped_column(default=False)   # set True after the email OTP
    gender: Mapped[str | None] = mapped_column(String(6))
    weight: Mapped[float] = mapped_column(Float, default=0.0)
    height: Mapped[float] = mapped_column(Float, default=0.0)
    birth_date: Mapped[dt.date | None] = mapped_column(Date)
    workout_routine: Mapped[str | None] = mapped_column(String(500))
    goal: Mapped[str | None] = mapped_column(String(100))
    terms_version: Mapped[str | None] = mapped_column(String(20), default=None)      # Terms + Privacy version the user accepted
    terms_accepted_at: Mapped[dt.datetime | None] = mapped_column(default=None)
    consent_health_at: Mapped[dt.datetime | None] = mapped_column(default=None)      # explicit consent to process health data

class NutritionTarget(Base):           # NutritionTarget_tbl (Fat added: the UI shows it)
    __tablename__ = "nutrition_target_tbl"
    nutrition_target_id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("tbl_user.user_id"), unique=True)
    calories: Mapped[float] = mapped_column(Float)
    protein: Mapped[float] = mapped_column(Float)
    carbs: Mapped[float] = mapped_column(Float)
    fat: Mapped[float] = mapped_column(Float)

class NutritionLog(Base):              # NutritionLog_tbl
    __tablename__ = "nutrition_log_tbl"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("tbl_user.user_id"), index=True)
    meal_name: Mapped[str] = mapped_column(String(200))
    log_date: Mapped[dt.date] = mapped_column(Date)
    log_time: Mapped[str] = mapped_column(String(5))
    calories: Mapped[float] = mapped_column(Float, default=0.0)
    protein: Mapped[float] = mapped_column(Float, default=0.0)
    carbs: Mapped[float] = mapped_column(Float, default=0.0)
    fat: Mapped[float] = mapped_column(Float, default=0.0)

class Mix(Base):                       # mix_tbl (scheduled supplement mixes)
    __tablename__ = "mix_tbl"
    mix_id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("tbl_user.user_id"), index=True)
    mix_name: Mapped[str] = mapped_column(String(200))   # the dictionary says int8, but a name must be text
    mix_date: Mapped[dt.date] = mapped_column(Date)
    mix_time: Mapped[str] = mapped_column(String(5))
    whey_protein: Mapped[float] = mapped_column(Float, default=0.0)   # grams, max 60
    creatine: Mapped[float] = mapped_column(Float, default=0.0)       # grams, max 10
    preworkout: Mapped[float] = mapped_column(Float, default=0.0)     # legacy (grams), no longer used
    powder_scoops: Mapped[int] = mapped_column(default=0)             # what the ESP32 dispenses: scoops (max 6)
    capsules: Mapped[int] = mapped_column(default=0)                  # capsules (max 4)
    auto_dispense: Mapped[bool] = mapped_column(default=True)
    dispensed: Mapped[bool] = mapped_column(default=False)             # already sent to the dispenser (automatic or manual)

Base.metadata.create_all(engine)

def db():
    with SessionLocal() as s: yield s

# ---------- TDEE and targets (Mifflin-St Jeor, section 3.4.1) ----------
ACTIVITY = {"Sedentary": 1.2, "Lightly Active": 1.375, "Moderately Active": 1.55, "Very Active": 1.725}
GOALS = {  # kcal adjustment, protein g per kg
    "Lose weight": (-500, 1.8), "Lose weight + build muscle": (-300, 2.2),
    "Maintain fitness": (0, 1.6), "Gain weight": (400, 1.6), "Gain weight + build muscle": (250, 2.0)}

def age_of(b: dt.date) -> int:
    t = dt.date.today()
    return t.year - b.year - ((t.month, t.day) < (b.month, b.day))

def compute_targets(u: User) -> dict:
    s = 5 if u.gender == "Male" else -161
    bmr = 10 * u.weight + 6.25 * u.height - 5 * age_of(u.birth_date) + s
    tdee = bmr * ACTIVITY[u.workout_routine]
    adj, per_kg = GOALS[u.goal]
    kcal = min(max(tdee + adj, 1200), 4500)             # capped at safe limits
    protein = round(u.weight * per_kg)
    fat = round(kcal * 0.25 / 9)
    carbs = round(max(kcal - protein * 4 - fat * 9, 0) / 4)
    return {"tdee": round(tdee), "calories": round(kcal), "protein": protein, "carbs": carbs, "fat": fat}

# ---------- Auth ----------
bearer = HTTPBearer(auto_error=False)

def token_for(u: User) -> str:
    exp = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=2 if u.role == "admin" else 12)   # admin sessions are short
    return jwt.encode({"sub": str(u.user_id), "role": u.role, "exp": exp}, SECRET, "HS256")

def current_user(c: HTTPAuthorizationCredentials | None = Depends(bearer), s: Session = Depends(db)) -> User:
    try:
        uid = int(jwt.decode(c.credentials, SECRET, ["HS256"])["sub"])
    except Exception:
        raise HTTPException(401, "Your session expired. Log in again.")
    u = s.get(User, uid)
    if not u: raise HTTPException(401, "Account not found. Log in again.")
    return u

def require_admin(u: User = Depends(current_user)) -> User:
    if u.role != "admin": raise HTTPException(403, "Admins only.")
    return u

# ---------- Schemas ----------
class Register(BaseModel):
    username: str = Field(min_length=3, max_length=50, pattern=r"^[A-Za-z0-9_.]+$")
    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$", max_length=200)
    password: str = Field(min_length=8, max_length=72)
    accept_terms: bool = False          # Terms and Conditions + User Agreement + Privacy Policy
    consent_health: bool = False        # explicit consent to process health / body data (Data Privacy Act)

    @field_validator("password")
    @classmethod
    def strong(cls, v):
        if not (re.search(r"[A-Za-z]", v) and re.search(r"\d", v)): raise ValueError("Password needs a letter and a number.")
        if len(v.encode()) > 72: raise ValueError("Password is too long.")
        return v

class Login(BaseModel):
    identifier: str   # username or email
    password: str

class Onboarding(BaseModel):
    gender: str = Field(pattern="^(Male|Female)$")
    weight: float = Field(ge=30, le=350)      # kg
    height: float = Field(ge=100, le=250)     # cm
    birth_date: dt.date
    workout_routine: str
    goal: str

app = FastAPI(title="SupleMix API")

def public(u: User) -> dict:
    return {"user_id": u.user_id, "username": u.username, "email": u.email, "role": u.role,
            "onboarded": u.birth_date is not None, "needs_consent": u.terms_version != TERMS_VERSION}

@app.post("/api/auth/register", status_code=201)
def register(d: Register, req: Request, s: Session = Depends(db)):
    reg_limit((req.headers.get("x-forwarded-for", "").split(",")[0].strip() or (req.client.host if req.client else "?")))
    if not (d.accept_terms and d.consent_health):
        raise HTTPException(422, "Please accept the Terms and Privacy Policy and give your consent to continue.")
    email = d.email.lower()
    for old in s.scalars(select(User).where((User.username == d.username) | (User.email == email), User.email_verified == False)).all():  # noqa: E712
        s.execute(delete(OTP).where(OTP.user_id == old.user_id)); s.delete(old)       # abandoned, never-verified sign-ups
    s.commit()
    if s.scalar(select(User).where((User.username == d.username) | (User.email == email))):
        raise HTTPException(409, "That username or email is already registered.")
    u = User(username=d.username, email=email, email_verified=False,
             password=bcrypt.hashpw(d.password.encode(), bcrypt.gensalt()).decode(),
             role="admin" if email == ADMIN_EMAIL else "user",
             terms_version=TERMS_VERSION, terms_accepted_at=utcnow(), consent_health_at=utcnow())
    s.add(u); s.commit(); s.refresh(u)
    issue_otp(s, u)
    return {"verify": True, "email": email}

FAILS: dict = {}                                  # brute-force protection: 5 misses = 5 min lock
DUMMY = bcrypt.hashpw(b"x", bcrypt.gensalt()).decode()

@app.post("/api/auth/login")
def login(d: Login, req: Request, s: Session = Depends(db)):
    key = f"{req.client.host if req.client else '?'}|{d.identifier.lower()[:100]}"
    n, until = FAILS.get(key, (0, 0))
    if until > time.time(): raise HTTPException(429, f"Too many attempts. Try again in {int(until - time.time()) // 60 + 1} min.")
    u = s.scalar(select(User).where((User.username == d.identifier) | (User.email == d.identifier.lower())))
    ok = bcrypt.checkpw(d.password.encode()[:72], (u.password if u else DUMMY).encode())   # same work either way
    if not (u and ok) or u.role == "admin":          # admins must use /api/admin/login (admin.html); same error, so admin accounts are not revealed
        FAILS[key] = (0, time.time() + 300) if n + 1 >= 5 else (n + 1, 0)
        raise HTTPException(401, "Wrong username or password.")
    FAILS.pop(key, None)
    if not u.email_verified:                         # correct password but email not confirmed yet: send a fresh code
        try: issue_otp(s, u)
        except HTTPException: pass
        raise HTTPException(403, "EMAIL_NOT_VERIFIED:" + u.email)
    return {"token": token_for(u), "user": public(u)}

@app.get("/api/me")
def me(u: User = Depends(current_user), s: Session = Depends(db)):
    t = s.scalar(select(NutritionTarget).where(NutritionTarget.user_id == u.user_id))
    return {**public(u), "gender": u.gender, "weight": u.weight, "height": u.height,
            "birth_date": u.birth_date, "workout_routine": u.workout_routine, "goal": u.goal,
            "terms_accepted_at": u.terms_accepted_at,
            "tdee": compute_targets(u)["tdee"] if u.birth_date and u.workout_routine in ACTIVITY and u.goal in GOALS else None,
            "targets": t and {"calories": t.calories, "protein": t.protein, "carbs": t.carbs, "fat": t.fat}}

@app.put("/api/me/onboarding")
def onboarding(d: Onboarding, u: User = Depends(current_user), s: Session = Depends(db)):
    if d.workout_routine not in ACTIVITY: raise HTTPException(422, "Pick one of the workout options.")
    if d.goal not in GOALS: raise HTTPException(422, "Pick one of the goals.")
    if not 13 <= age_of(d.birth_date) <= 100: raise HTTPException(422, "Enter a valid date of birth (age 13 to 100).")
    u.gender, u.weight, u.height, u.birth_date = d.gender, d.weight, d.height, d.birth_date
    u.workout_routine, u.goal = d.workout_routine, d.goal
    t = compute_targets(u)
    row = s.scalar(select(NutritionTarget).where(NutritionTarget.user_id == u.user_id)) or NutritionTarget(user_id=u.user_id)
    row.calories, row.protein, row.carbs, row.fat = t["calories"], t["protein"], t["carbs"], t["fat"]
    s.add(row); s.commit()
    return t

@app.get("/api/admin/users")          # first admin endpoint, to be expanded in the admin module
def list_users(a: User = Depends(require_admin), s: Session = Depends(db)):
    audit(s, a, "list_customers")
    return [public(u) for u in s.scalars(select(User))]

class LogIn(BaseModel):
    meal_name: str = Field(min_length=1, max_length=200)
    day: dt.date
    log_time: str = Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    calories: float = Field(ge=0, le=5000)      # intake cannot be negative (3.4.2)
    protein: float = Field(ge=0, le=500)
    carbs: float = Field(ge=0, le=1000)
    fat: float = Field(ge=0, le=500)

def day_logs(s: Session, uid: int, day: dt.date) -> dict:
    rows = s.scalars(select(NutritionLog).where(NutritionLog.user_id == uid, NutritionLog.log_date == day)
                     .order_by(NutritionLog.log_time)).all()
    items = [{k: getattr(r, k) for k in ("id", "meal_name", "log_time", "calories", "protein", "carbs", "fat")} for r in rows]
    return {"items": items, "totals": {k: sum(i[k] for i in items) for k in ("calories", "protein", "carbs", "fat")}}

@app.get("/api/logs")
def get_logs(day: dt.date, u: User = Depends(current_user), s: Session = Depends(db)):
    return day_logs(s, u.user_id, day)

@app.post("/api/logs", status_code=201)
def add_log(d: LogIn, u: User = Depends(current_user), s: Session = Depends(db)):
    s.add(NutritionLog(user_id=u.user_id, meal_name=d.meal_name, log_date=d.day, log_time=d.log_time,
                       calories=d.calories, protein=d.protein, carbs=d.carbs, fat=d.fat))
    s.commit(); return {"ok": True}

@app.delete("/api/logs/{log_id}")
def del_log(log_id: int, u: User = Depends(current_user), s: Session = Depends(db)):
    r = s.get(NutritionLog, log_id)
    if not r or r.user_id != u.user_id: raise HTTPException(404, "Meal not found.")
    s.delete(r); s.commit(); return {"ok": True}

@app.get("/api/admin/users/{uid}")    # admin monitors only: read-only view of a customer
def admin_user(uid: int, a: User = Depends(require_admin), s: Session = Depends(db)):
    u = s.get(User, uid)
    if not u: raise HTTPException(404, "Customer not found.")
    audit(s, a, "view_customer", uid)
    t = s.scalar(select(NutritionTarget).where(NutritionTarget.user_id == uid))
    return {**public(u), "gender": u.gender, "weight": u.weight, "height": u.height, "birth_date": u.birth_date,
            "workout_routine": u.workout_routine, "goal": u.goal,
            "targets": t and {"calories": t.calories, "protein": t.protein, "carbs": t.carbs, "fat": t.fat},
            "today": day_logs(s, uid, dt.date.today())}

# ---------- Security headers ----------
@app.middleware("http")
async def secure_headers(req: Request, call_next):
    r = await call_next(req)
    r.headers.update({
        "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer",
        "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
        "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
        "Content-Security-Policy": "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
                                   "font-src https://fonts.gstatic.com; img-src 'self' data:; connect-src 'self' https://world.openfoodfacts.org; "
                                   "frame-ancestors 'none'; base-uri 'self'; form-action 'self'"})
    if req.url.path.startswith(("/docs", "/redoc")): del r.headers["Content-Security-Policy"]   # Swagger UI needs its CDN
    if req.url.path.startswith("/api/"): r.headers["Cache-Control"] = "no-store"
    return r

if SECRET == "change-me-in-production": print("WARNING: set SECRET_KEY before deploying.")

# ---------- Device + dispensing log (simulated until the ESP32 is connected) ----------
class Device(Base):
    __tablename__ = "device_tbl"
    user_id: Mapped[int] = mapped_column(ForeignKey("tbl_user.user_id"), primary_key=True)
    whey_level: Mapped[float] = mapped_column(Float, default=80.0)
    creatine_level: Mapped[float] = mapped_column(Float, default=65.0)
    preworkout_level: Mapped[float] = mapped_column(Float, default=70.0)
    online: Mapped[bool] = mapped_column(default=True)                # simulator switch (used when no ESP32 is connected)
    last_seen: Mapped[dt.datetime | None] = mapped_column(default=None)   # last time the ESP32 contacted the server
    device_key: Mapped[str | None] = mapped_column(String(40), default=None)

class DispenseLog(Base):
    __tablename__ = "dispense_log_tbl"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("tbl_user.user_id"), index=True)
    mix_name: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(10))
    message: Mapped[str] = mapped_column(String(200), default="")
    powder: Mapped[int] = mapped_column(default=0)
    capsules: Mapped[int] = mapped_column(default=0)
    created_at: Mapped[dt.datetime] = mapped_column(default=lambda: dt.datetime.now(dt.timezone.utc).replace(tzinfo=None))

# ---------- Email OTP ----------
class OTP(Base):
    __tablename__ = "otp_tbl"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("tbl_user.user_id"), index=True)
    code_hash: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[dt.datetime]
    created_at: Mapped[dt.datetime]
    attempts: Mapped[int] = mapped_column(default=0)

def migrate():                                        # existing accounts stay verified; only new sign-ups need the OTP
    if "email_verified" not in [c["name"] for c in inspect(engine).get_columns("tbl_user")]:
        with engine.begin() as c: c.execute(text("ALTER TABLE tbl_user ADD COLUMN email_verified BOOLEAN NOT NULL DEFAULT TRUE"))

utcnow = lambda: dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
hashc = lambda uid, code: hmac.new(SECRET.encode(), f"{uid}:{code}".encode(), hashlib.sha256).hexdigest()   # codes are never stored in plain text
REG: dict = {}

def reg_limit(ip: str):
    t = [x for x in REG.get(ip, []) if x > time.time() - 3600]
    if len(t) >= 10: raise HTTPException(429, "Too many sign-ups from this network. Try again later.")
    REG[ip] = t + [time.time()]

def issue_otp(s: Session, u: User, reset: bool = False):
    last = s.scalar(select(OTP).where(OTP.user_id == u.user_id).order_by(OTP.id.desc()))
    if last and (utcnow() - last.created_at).total_seconds() < 60: raise HTTPException(429, "Please wait a minute before asking for another code.")
    s.execute(delete(OTP).where(OTP.user_id == u.user_id))
    code = f"{secrets.randbelow(10**6):06d}"
    s.add(OTP(user_id=u.user_id, code_hash=hashc(u.user_id, code), expires_at=utcnow() + dt.timedelta(minutes=10), created_at=utcnow())); s.commit()
    try: send_otp_email(u.email, u.username, code, reset)
    except Exception as e:
        print("Email failed:", e); raise HTTPException(502, "We could not send the email. Please try again.")

class Verify(BaseModel):
    email: str
    code: str = Field(pattern=r"^\d{6}$")

class Resend(BaseModel):
    email: str

@app.post("/api/auth/verify")
def verify(d: Verify, s: Session = Depends(db)):
    u = s.scalar(select(User).where(User.email == d.email.lower()))
    o = u and s.scalar(select(OTP).where(OTP.user_id == u.user_id).order_by(OTP.id.desc()))
    if not o or o.expires_at < utcnow() or o.attempts >= 5 or (u.role == "admin" and u.email_verified):   # a verified admin can only sign in through /api/admin/login
        raise HTTPException(400, "That code is invalid or expired. Request a new one.")
    if not hmac.compare_digest(o.code_hash, hashc(u.user_id, d.code)):
        o.attempts += 1; s.commit(); raise HTTPException(400, f"Wrong code. {max(5 - o.attempts, 0)} tries left.")
    u.email_verified = True; s.execute(delete(OTP).where(OTP.user_id == u.user_id)); s.commit()
    return {"token": token_for(u), "user": public(u)}

@app.post("/api/auth/resend")
def resend(d: Resend, s: Session = Depends(db)):
    u = s.scalar(select(User).where(User.email == d.email.lower()))
    if u and not u.email_verified: issue_otp(s, u)
    return {"ok": True}                                # same answer for unknown emails, so accounts cannot be guessed

# ---------- Forgot password: emailed 6-digit code, then a new password ----------
RESET: dict = {}

class Forgot(BaseModel):
    email: str = Field(max_length=200)

class ResetPw(BaseModel):
    email: str = Field(max_length=200)
    code: str = Field(pattern=r"^\d{6}$")
    password: str = Field(min_length=8, max_length=72)

    @field_validator("password")
    @classmethod
    def strong(cls, v):
        if not (re.search(r"[A-Za-z]", v) and re.search(r"\d", v)): raise ValueError("Password needs a letter and a number.")
        if len(v.encode()) > 72: raise ValueError("Password is too long.")
        return v

@app.post("/api/auth/forgot")
def forgot(d: Forgot, req: Request, s: Session = Depends(db)):
    ip = req.headers.get("x-forwarded-for", "").split(",")[0].strip() or (req.client.host if req.client else "?")
    t = [x for x in RESET.get(ip, []) if x > time.time() - 3600]
    if len(t) >= 10: raise HTTPException(429, "Too many reset requests from this network. Try again later.")
    RESET[ip] = t + [time.time()]
    u = s.scalar(select(User).where(User.email == d.email.strip().lower()))
    if u:
        try: issue_otp(s, u, reset=True)
        except HTTPException: pass                      # cool-down or mail failure: answer the same, so accounts cannot be guessed
    return {"ok": True}

@app.post("/api/auth/reset")
def reset_password(d: ResetPw, s: Session = Depends(db)):
    u = s.scalar(select(User).where(User.email == d.email.strip().lower()))
    o = u and s.scalar(select(OTP).where(OTP.user_id == u.user_id).order_by(OTP.id.desc()))
    if not o or o.expires_at < utcnow() or o.attempts >= 5: raise HTTPException(400, "That code is invalid or expired. Request a new one.")
    if not hmac.compare_digest(o.code_hash, hashc(u.user_id, d.code)):
        o.attempts += 1; s.commit(); raise HTTPException(400, f"Wrong code. {max(5 - o.attempts, 0)} tries left.")
    u.password = bcrypt.hashpw(d.password.encode(), bcrypt.gensalt()).decode()
    u.email_verified = True                             # they proved they own the email
    s.execute(delete(TrustedDevice).where(TrustedDevice.user_id == u.user_id))   # a password reset also cancels every trusted browser
    s.execute(delete(OTP).where(OTP.user_id == u.user_id)); s.commit()
    return {"ok": True}                                 # no token: they log in with the new password

def addcol(table, col, ddl):
    if col in [c["name"] for c in inspect(engine).get_columns(table)]: return False
    with engine.begin() as c: c.execute(text(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}"))
    return True

def migrate2():                                       # units change: grams -> scoops and capsules
    a = addcol("mix_tbl", "powder_scoops", "INTEGER NOT NULL DEFAULT 0"); b = addcol("mix_tbl", "capsules", "INTEGER NOT NULL DEFAULT 0")
    if a or b:                                        # convert old mixes once: 10 g = 1 scoop
        with engine.begin() as c:
            c.execute(text("UPDATE mix_tbl SET powder_scoops = CASE WHEN whey_protein >= 60 THEN 6 ELSE CAST(ROUND(whey_protein / 10.0) AS INTEGER) END"))
            c.execute(text("UPDATE mix_tbl SET capsules = CASE WHEN creatine > 0 OR preworkout > 0 THEN 1 ELSE 0 END"))
    addcol("mix_tbl", "dispensed", "BOOLEAN NOT NULL DEFAULT TRUE")      # old mixes count as done, so they do not fire now
    addcol("device_tbl", "last_seen", "TIMESTAMP"); addcol("device_tbl", "device_key", "VARCHAR(40)")
    addcol("dispense_log_tbl", "powder", "INTEGER NOT NULL DEFAULT 0"); addcol("dispense_log_tbl", "capsules", "INTEGER NOT NULL DEFAULT 0")

class ChatMessage(Base):               # support chat: one thread per customer
    __tablename__ = "chat_message_tbl"
    id: Mapped[int] = mapped_column(primary_key=True)
    customer_id: Mapped[int] = mapped_column(ForeignKey("tbl_user.user_id"), index=True)
    sender: Mapped[str] = mapped_column(String(10))                # customer / admin / ai
    body: Mapped[str] = mapped_column(String(2000))
    created_at: Mapped[dt.datetime] = mapped_column(default=lambda: dt.datetime.now(dt.timezone.utc).replace(tzinfo=None))

class AdminPresence(Base):             # an admin counts as online while their browser keeps sending a heartbeat
    __tablename__ = "admin_presence_tbl"
    user_id: Mapped[int] = mapped_column(ForeignKey("tbl_user.user_id"), primary_key=True)
    last_seen: Mapped[dt.datetime]

class AuditLog(Base):                  # which admin looked at which customer's data, and when
    __tablename__ = "audit_log_tbl"
    id: Mapped[int] = mapped_column(primary_key=True)
    admin_id: Mapped[int] = mapped_column(ForeignKey("tbl_user.user_id"), index=True)
    action: Mapped[str] = mapped_column(String(40))
    target_id: Mapped[int | None] = mapped_column(default=None)
    created_at: Mapped[dt.datetime] = mapped_column(default=lambda: dt.datetime.now(dt.timezone.utc).replace(tzinfo=None))

TRUST_DAYS, TRUST_COOKIE = 7, "sm_trust"

class TrustedDevice(Base):             # a browser the admin chose to trust for 7 days (only a hash of its secret is stored)
    __tablename__ = "trusted_device_tbl"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("tbl_user.user_id"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[dt.datetime] = mapped_column(default=lambda: dt.datetime.now(dt.timezone.utc).replace(tzinfo=None))
    expires_at: Mapped[dt.datetime]

def audit(s: Session, a: User, action: str, target: int | None = None):
    s.add(AuditLog(admin_id=a.user_id, action=action, target_id=target)); s.commit()

Base.metadata.create_all(engine)
def migrate3():                                       # consent records; existing users have none, so they are asked once at next login
    for col, ddl in (("terms_version", "VARCHAR(20)"), ("terms_accepted_at", "TIMESTAMP"), ("consent_health_at", "TIMESTAMP")):
        addcol("tbl_user", col, ddl)

migrate()
migrate2()
migrate3()
CAP = {"powder": 100, "capsule": 60}                  # scoops / capsules per full container (the ESP32 has no level sensor)
SCOOP_G, SCOOP_PROTEIN = 10, 8                        # firmware: 1 scoop = 10 g of powder, about 8 g protein
TIME = r"^([01]\d|2[0-3]):[0-5]\d$"
mins = lambda t: int(t[:2]) * 60 + int(t[3:])

def get_dev(s: Session, uid: int) -> Device:
    d = s.get(Device, uid)
    if not d: d = Device(user_id=uid); s.add(d); s.commit(); s.refresh(d)
    if not d.device_key: d.device_key = secrets.token_urlsafe(18); s.commit()
    return d

# ---------- Mixes (3.4.3: safety limits + 15-minute collision rule) ----------
class MixIn(BaseModel):
    mix_name: str = Field(min_length=1, max_length=200)
    mix_date: dt.date
    mix_time: str = Field(pattern=TIME)
    powder_scoops: int = Field(ge=0, le=6)
    capsules: int = Field(ge=0, le=4)
    auto_dispense: bool = True

MIX_KEYS = ("mix_id", "mix_name", "mix_date", "mix_time", "powder_scoops", "capsules", "auto_dispense", "dispensed")

@app.get("/api/mixes")
def get_mixes(u: User = Depends(current_user), s: Session = Depends(db)):
    rows = s.scalars(select(Mix).where(Mix.user_id == u.user_id).order_by(Mix.mix_date, Mix.mix_time)).all()
    return [{k: getattr(r, k) for k in MIX_KEYS} for r in rows]

@app.post("/api/mixes", status_code=201)
def add_mix(d: MixIn, u: User = Depends(current_user), s: Session = Depends(db)):
    if d.powder_scoops + d.capsules <= 0: raise HTTPException(422, "Add at least one ingredient.")
    if d.auto_dispense:
        same = s.scalars(select(Mix).where(Mix.user_id == u.user_id, Mix.mix_date == d.mix_date, Mix.auto_dispense == True)).all()  # noqa: E712
        if any(abs(mins(m.mix_time) - mins(d.mix_time)) < 15 for m in same):
            raise HTTPException(409, "Another automatic mix is scheduled within 15 minutes of that time.")
    s.add(Mix(user_id=u.user_id, **d.model_dump())); s.commit(); return {"ok": True}

@app.delete("/api/mixes/{mix_id}")
def del_mix(mix_id: int, u: User = Depends(current_user), s: Session = Depends(db)):
    m = s.get(Mix, mix_id)
    if not m or m.user_id != u.user_id: raise HTTPException(404, "Mix not found.")
    s.delete(m); s.commit(); return {"ok": True}

# ---------- Device endpoints (3.4.4 ready checks) ----------
esp_online = lambda d: bool(d.last_seen and (utcnow() - d.last_seen).total_seconds() < 30)

def dev_out(d):                                       # whey_level / creatine_level columns now hold powder / capsule levels
    live = esp_online(d)
    return {"powder_level": d.whey_level, "capsule_level": d.creatine_level, "online": live or d.online, "live": live, "key": d.device_key}

def consume(d, powder, caps):
    d.whey_level = max(0.0, round(d.whey_level - powder / CAP["powder"] * 100, 1))
    d.creatine_level = max(0.0, round(d.creatine_level - caps / CAP["capsule"] * 100, 1))

def expire(s, uid=None):                              # a command nobody picked up in 2 minutes has failed
    q = update(DispenseLog).where(DispenseLog.status.in_(("pending", "sent")), DispenseLog.created_at < utcnow() - dt.timedelta(minutes=2))
    if uid: q = q.where(DispenseLog.user_id == uid)
    s.execute(q.values(status="failed", message="The device did not respond.")); s.commit()

@app.get("/api/device")
def device(u: User = Depends(current_user), s: Session = Depends(db)):
    return dev_out(get_dev(s, u.user_id))

@app.post("/api/device/refill")
def refill(u: User = Depends(current_user), s: Session = Depends(db)):
    d = get_dev(s, u.user_id); d.whey_level = d.creatine_level = 100.0; s.commit(); return {"ok": True}

class Online(BaseModel): online: bool

@app.put("/api/device/online")
def set_online(b: Online, u: User = Depends(current_user), s: Session = Depends(db)):
    get_dev(s, u.user_id).online = b.online; s.commit(); return {"ok": True}

class Dispense(BaseModel): mix_id: int

@app.post("/api/device/dispense")
def dispense(b: Dispense, u: User = Depends(current_user), s: Session = Depends(db)):
    m = s.get(Mix, b.mix_id)
    if not m or m.user_id != u.user_id: raise HTTPException(404, "Mix not found.")
    expire(s, u.user_id); d = get_dev(s, u.user_id); live = esp_online(d)
    waiting = live and s.scalar(select(DispenseLog).where(DispenseLog.user_id == u.user_id, DispenseLog.status.in_(("pending", "sent"))))
    fail = ("The device is offline." if not (live or d.online) else
            "Another dispense is still waiting for the device." if waiting else
            "Stock is below 10% for an ingredient in this mix." if (m.powder_scoops > 0 and d.whey_level < 10) or (m.capsules > 0 and d.creatine_level < 10) else
            "Not enough powder or capsules left for this mix." if d.whey_level - m.powder_scoops / CAP["powder"] * 100 < 0 or d.creatine_level - m.capsules / CAP["capsule"] * 100 < 0 else None)
    s.add(DispenseLog(user_id=u.user_id, mix_name=m.mix_name, powder=m.powder_scoops, capsules=m.capsules,
                      status="failed" if fail else ("pending" if live else "success"), message=fail or ""))
    if not fail:
        m.dispensed = True                            # a manual "Mix now" also stops the automatic run of the same mix
        if not live: consume(d, m.powder_scoops, m.capsules)      # simulator mode
    s.commit()
    if fail: raise HTTPException(409, fail)
    return {"ok": True, "queued": live}

# ---------- ESP32 endpoints: the dispenser asks "any command for me?" and reports back (device key, no user login) ----------
def esp_device(key: str, s: Session) -> Device:
    d = s.scalar(select(Device).where(Device.device_key == key)) if key else None
    if not d: raise HTTPException(401, "Unknown device key.")
    return d

TZ_HOURS = float(os.getenv("TZ_HOURS", "8"))           # mix times are local time; Philippines = UTC+8

def run_due(s: Session, d: Device):
    """AUTOMATIC DISPENSING: each time the ESP32 polls, queue the automatic mixes whose time has come (up to 30 min late)."""
    now = utcnow() + dt.timedelta(hours=TZ_HOURS)
    due = s.scalars(select(Mix).where(Mix.user_id == d.user_id, Mix.auto_dispense == True, Mix.dispensed == False,       # noqa: E712
                                      Mix.mix_date <= now.date()).order_by(Mix.mix_date, Mix.mix_time)).all()
    for m in due:
        when = dt.datetime.combine(m.mix_date, dt.time(int(m.mix_time[:2]), int(m.mix_time[3:])))
        if when > now: continue
        m.dispensed = True
        fail = ("Missed: the device was offline at the scheduled time." if (now - when).total_seconds() > 1800 else
                "Stock is below 10% for an ingredient in this mix." if (m.powder_scoops > 0 and d.whey_level < 10) or (m.capsules > 0 and d.creatine_level < 10) else None)
        s.add(DispenseLog(user_id=d.user_id, mix_name=m.mix_name + " (auto)", powder=m.powder_scoops, capsules=m.capsules,
                          status="failed" if fail else "pending", message=fail or ""))
    s.commit()

@app.get("/api/esp/poll")
def esp_poll(x_device_key: str = Header(default=""), s: Session = Depends(db)):
    d = esp_device(x_device_key, s); d.last_seen = utcnow(); s.commit(); expire(s, d.user_id); run_due(s, d)
    log = s.scalar(select(DispenseLog).where(DispenseLog.user_id == d.user_id, DispenseLog.status == "pending").order_by(DispenseLog.id))
    if log: log.status = "sent"; s.commit()
    return {"command": {"id": log.id, "powder": log.powder, "capsules": log.capsules} if log else None}

class Report(BaseModel):
    id: int = Field(default=0, ge=0)                  # 0 = the physical button was pressed on the device
    status: Literal["success", "failed"]
    message: str = Field(default="", max_length=200)
    powder: int = Field(default=0, ge=0, le=6)
    capsules: int = Field(default=0, ge=0, le=4)

@app.post("/api/esp/report")
def esp_report(b: Report, x_device_key: str = Header(default=""), s: Session = Depends(db)):
    d = esp_device(x_device_key, s); d.last_seen = utcnow()
    if b.id:
        log = s.get(DispenseLog, b.id)
        if not log or log.user_id != d.user_id: raise HTTPException(404, "Unknown command.")
        if log.status in ("pending", "sent"):
            log.status, log.message = b.status, b.message
            if b.status == "success": consume(d, log.powder, log.capsules)
    else:
        s.add(DispenseLog(user_id=d.user_id, mix_name="Dispenser button", status=b.status, message=b.message, powder=b.powder, capsules=b.capsules))
        if b.status == "success": consume(d, b.powder, b.capsules)
    s.commit(); return {"ok": True}

@app.get("/api/device/logs")
def device_logs(u: User = Depends(current_user), s: Session = Depends(db)):
    rows = s.scalars(select(DispenseLog).where(DispenseLog.user_id == u.user_id).order_by(DispenseLog.id.desc()).limit(10)).all()
    return [{"mix_name": r.mix_name, "status": r.status, "message": r.message, "created_at": r.created_at.isoformat()} for r in rows]

# ---------- Suggestion, alerts, report, food search ----------
@app.get("/api/suggestion")
def suggestion(day: dt.date, u: User = Depends(current_user), s: Session = Depends(db)):
    t = s.scalar(select(NutritionTarget).where(NutritionTarget.user_id == u.user_id)); l = day_logs(s, u.user_id, day)
    if not t or not l["items"]: return {"needed": False}
    short = t.protein - l["totals"]["protein"]
    if short < 10: return {"needed": False}
    scoops = min(6, math.ceil(short / SCOOP_PROTEIN))          # one scoop (10 g) is about 8 g of protein
    return {"needed": True, "scoops": scoops, "message": f"You are {round(short)} g short of your protein target. About {scoops} scoop{'s' if scoops > 1 else ''} of powder would close the gap. This is only a suggestion; nothing is dispensed until you confirm."}

@app.get("/api/alerts")
def alerts(day: dt.date, u: User = Depends(current_user), s: Session = Depends(db)):
    d, out = get_dev(s, u.user_id), []
    if not d.online: out.append("Your dispenser is offline. Only its physical buttons work.")
    for name, k in (("Protein powder", "whey_level"), ("Capsules", "creatine_level")):
        if getattr(d, k) < 20: out.append(f"{name} is running low ({round(getattr(d, k))}%).")
    n = len(s.scalars(select(Mix).where(Mix.user_id == u.user_id, Mix.mix_date == day, Mix.auto_dispense == True)).all())  # noqa: E712
    if n: out.append(f"{n} automatic mix{'es' if n > 1 else ''} scheduled today.")
    return [{"text": t} for t in out]

@app.get("/api/report")
def report(end: dt.date, days: int = 7, u: User = Depends(current_user), s: Session = Depends(db)):
    days = max(1, min(days, 31)); out = []
    for i in range(days):
        day = end - dt.timedelta(days=days - 1 - i); l = day_logs(s, u.user_id, day)
        out.append({"day": day.isoformat(), **l["totals"], "meals": len(l["items"])})
    return out

# ---------- Food photo (Google Gemini via vision.py) ----------
class FoodPhoto(BaseModel):
    image: str = Field(min_length=100, max_length=14_000_000)       # base64, about 10 MB at most (3.4.2)
    mime: str = Field(pattern=r"^image/(jpeg|png)$")

PHOTO: dict = {}

@app.post("/api/food/analyze")
def food_analyze(d: FoodPhoto, u: User = Depends(current_user)):
    t = [x for x in PHOTO.get(u.user_id, []) if x > time.time() - 3600]
    if len(t) >= 20: raise HTTPException(429, "Photo limit reached for this hour. Use food search for now.")
    PHOTO[u.user_id] = t + [time.time()]
    try: items = analyze(d.image, d.mime)
    except VisionError as e: raise HTTPException(e.status, str(e))
    return {"items": items, "low_confidence": (not items) or any(i["confidence"] < 0.6 for i in items)}   # below 60%: ask for manual search (3.4.2)

FOODS = [("White rice, cooked", "1 cup", 205, 4.3, 45, .4), ("Chicken breast, grilled", "100 g", 165, 31, 0, 3.6), ("Egg, boiled", "1 large", 78, 6.3, .6, 5.3),
         ("Banana", "1 medium", 105, 1.3, 27, .4), ("Oatmeal, cooked", "1 cup", 154, 6, 27, 2.6), ("Whole milk", "1 cup", 149, 8, 12, 8),
         ("Whey protein shake", "1 scoop (30 g)", 120, 24, 3, 1.5), ("Bread, whole wheat", "1 slice", 81, 4, 14, 1.1), ("Tuna, canned", "100 g", 116, 26, 0, .8),
         ("Sweet potato, baked", "1 medium", 112, 2, 26, .1), ("Apple", "1 medium", 95, .5, 25, .3), ("Peanut butter", "1 tbsp", 94, 4, 3, 8),
         ("Salmon, baked", "100 g", 206, 22, 0, 12), ("Greek yogurt, plain", "1 cup", 130, 23, 9, 0.7), ("Adobo, chicken", "1 cup", 290, 26, 6, 17)]

@app.get("/api/foods")
def foods(q: str = "", _: User = Depends(current_user)):
    q = q.strip().lower()[:50]
    return [dict(zip(("name", "serving", "calories", "protein", "carbs", "fat"), f)) for f in FOODS if q and q in f[0].lower()][:8]

# ---------- Support chat: customer <-> admin, AI answers when no admin is online ----------
class ChatIn(BaseModel):
    body: str = Field(min_length=1, max_length=1000)

CHAT: dict = {}
AI_BUSY: set = set()

def admin_is_online(s: Session) -> bool:
    ts = [t for t in s.scalars(select(AdminPresence.last_seen)) if t]
    return bool(ts) and (utcnow() - max(ts)).total_seconds() < 60

def beat(s: Session, a: User):
    p = s.get(AdminPresence, a.user_id) or AdminPresence(user_id=a.user_id)
    p.last_seen = utcnow(); s.add(p); s.commit()

def chat_thread(s: Session, uid: int) -> list:
    rows = s.scalars(select(ChatMessage).where(ChatMessage.customer_id == uid).order_by(ChatMessage.id.desc()).limit(100)).all()[::-1]
    return [{"sender": r.sender, "body": r.body, "created_at": r.created_at.isoformat()} for r in rows]

def device_note(s: Session, uid: int) -> str:
    d = s.get(Device, uid)
    if not d: return "No dispenser data yet."
    o = dev_out(d)
    bad = s.scalar(select(DispenseLog).where(DispenseLog.user_id == uid, DispenseLog.status == "failed").order_by(DispenseLog.id.desc()))
    return (f"{'Online' if o['online'] else 'Offline'} ({'real ESP32 connected' if o['live'] else 'simulator'}). Powder {o['powder_level']:g}%, capsules {o['capsule_level']:g}%."
            + (f" Last failed dispense: {bad.message or 'no message'} ({bad.mix_name})." if bad else ""))

def ai_answer(s: Session, uid: int):
    if uid in AI_BUSY: return                        # one AI reply at a time per customer
    AI_BUSY.add(uid)
    try:
        rows = s.scalars(select(ChatMessage).where(ChatMessage.customer_id == uid).order_by(ChatMessage.id.desc()).limit(12)).all()[::-1]
        text = ai_reply([(m.sender, m.body) for m in rows], device_note(s, uid))
        s.add(ChatMessage(customer_id=uid, sender="ai", body=text[:1900])); s.commit()
    finally: AI_BUSY.discard(uid)

@app.get("/api/chat")
def chat_get(u: User = Depends(current_user), s: Session = Depends(db)):
    last = s.scalar(select(ChatMessage).where(ChatMessage.customer_id == u.user_id).order_by(ChatMessage.id.desc()))
    if last and last.sender == "customer" and (utcnow() - last.created_at).total_seconds() > 180:
        ai_answer(s, u.user_id)                      # an admin is online but has not replied in 3 minutes: the AI helps meanwhile
    return {"admin_online": admin_is_online(s), "messages": chat_thread(s, u.user_id)}

@app.post("/api/chat")
def chat_send(d: ChatIn, u: User = Depends(current_user), s: Session = Depends(db)):
    if u.role == "admin": raise HTTPException(403, "Admins reply from the Messages page.")
    t = [x for x in CHAT.get(u.user_id, []) if x > time.time() - 600]
    if len(t) >= 20: raise HTTPException(429, "You are sending messages too quickly. Please wait a few minutes.")
    CHAT[u.user_id] = t + [time.time()]
    s.add(ChatMessage(customer_id=u.user_id, sender="customer", body=d.body.strip())); s.commit()
    online = admin_is_online(s)
    if not online: ai_answer(s, u.user_id)
    return {"admin_online": online, "messages": chat_thread(s, u.user_id)}

@app.post("/api/admin/presence")
def presence(a: User = Depends(require_admin), s: Session = Depends(db)):
    beat(s, a); return {"ok": True}

@app.get("/api/admin/chats")
def admin_chats(a: User = Depends(require_admin), s: Session = Depends(db)):
    beat(s, a); seen: dict = {}
    for m in s.scalars(select(ChatMessage).order_by(ChatMessage.id.desc()).limit(600)):
        c = seen.setdefault(m.customer_id, {"user_id": m.customer_id, "last": m.body[:80], "waiting": 0, "open": True})
        if c["open"]:
            if m.sender == "customer": c["waiting"] += 1      # customer messages since the last admin reply
            elif m.sender == "admin": c["open"] = False
    names = {x.user_id: x.username for x in s.scalars(select(User).where(User.user_id.in_(list(seen))))}
    return [{"user_id": k, "username": names.get(k, "?"), "last": c["last"], "waiting": c["waiting"]} for k, c in seen.items()]

@app.get("/api/admin/chats/{uid}")
def admin_thread(uid: int, a: User = Depends(require_admin), s: Session = Depends(db)):
    beat(s, a); cu = s.get(User, uid)
    if not cu: raise HTTPException(404, "Customer not found.")
    audit(s, a, "view_chat", uid)
    return {"username": cu.username, "messages": chat_thread(s, uid), "device": device_note(s, uid)}

@app.post("/api/admin/chats/{uid}")
def admin_reply(uid: int, d: ChatIn, a: User = Depends(require_admin), s: Session = Depends(db)):
    if not s.get(User, uid): raise HTTPException(404, "Customer not found.")
    beat(s, a); s.add(ChatMessage(customer_id=uid, sender="admin", body=d.body.strip())); s.commit()
    return {"messages": chat_thread(s, uid)}

# ---------- Admin sign-in: separate from the customer login, password + emailed code ----------
class AdminLogin(BaseModel):
    identifier: str = Field(min_length=1, max_length=200)
    password: str = Field(min_length=1, max_length=72)
    code: str | None = Field(default=None, pattern=r"^\d{6}$")      # empty on step 1, the emailed code on step 2
    trust: bool = False                                                 # step 2: remember this browser for 7 days

@app.post("/api/admin/login")
def admin_login(d: AdminLogin, req: Request, res: Response, s: Session = Depends(db)):
    key = f"adm|{req.client.host if req.client else '?'}|{d.identifier.lower()[:100]}"
    n, until = FAILS.get(key, (0, 0))
    if until > time.time(): raise HTTPException(429, f"Too many attempts. Try again in {int(until - time.time()) // 60 + 1} min.")
    u = s.scalar(select(User).where((User.username == d.identifier) | (User.email == d.identifier.lower())))
    ok = bcrypt.checkpw(d.password.encode()[:72], (u.password if u else DUMMY).encode())
    if not (u and ok and u.role == "admin" and u.email_verified):      # customers get the same error, so nobody learns which accounts are admins
        FAILS[key] = (0, time.time() + 300) if n + 1 >= 5 else (n + 1, 0)
        raise HTTPException(401, "Wrong username or password.")
    if not d.code:                                                      # step 1: password is right
        tok = req.cookies.get(TRUST_COOKIE)
        row = tok and s.scalar(select(TrustedDevice).where(TrustedDevice.token_hash == hashlib.sha256(tok.encode()).hexdigest()))
        if row and row.user_id == u.user_id and row.expires_at > utcnow():      # trusted browser: password alone is enough
            FAILS.pop(key, None); audit(s, u, "admin_login_trusted")
            return {"token": token_for(u), "user": public(u)}
        issue_otp(s, u)                                                 # otherwise email a 6-digit code
        return {"code_sent": True}
    o = s.scalar(select(OTP).where(OTP.user_id == u.user_id).order_by(OTP.id.desc()))      # step 2: password AND code
    if not o or o.expires_at < utcnow() or o.attempts >= 5: raise HTTPException(400, "That code is invalid or expired. Sign in again.")
    if not hmac.compare_digest(o.code_hash, hashc(u.user_id, d.code)):
        o.attempts += 1; s.commit(); raise HTTPException(400, f"Wrong code. {max(5 - o.attempts, 0)} tries left.")
    FAILS.pop(key, None); s.execute(delete(OTP).where(OTP.user_id == u.user_id)); s.commit()
    if d.trust:                                                         # remember this browser: random secret in an HttpOnly cookie, only its hash in the database
        s.execute(delete(TrustedDevice).where(TrustedDevice.user_id == u.user_id, TrustedDevice.expires_at < utcnow()))
        old = s.scalars(select(TrustedDevice).where(TrustedDevice.user_id == u.user_id).order_by(TrustedDevice.id.desc())).all()
        for r in old[4:]: s.delete(r)                                   # keep at most 5 trusted browsers
        tok = secrets.token_urlsafe(32)
        s.add(TrustedDevice(user_id=u.user_id, token_hash=hashlib.sha256(tok.encode()).hexdigest(), expires_at=utcnow() + dt.timedelta(days=TRUST_DAYS))); s.commit()
        res.set_cookie(TRUST_COOKIE, tok, max_age=TRUST_DAYS * 86400, httponly=True, samesite="strict",
                       secure=req.headers.get("x-forwarded-proto") == "https" or req.url.scheme == "https", path="/api/admin/login")
    audit(s, u, "admin_login")
    return {"token": token_for(u), "user": public(u)}

# ---------- Privacy controls: consent, data export, delete chat, delete account (Data Privacy Act of 2012) ----------
# These routes must stay above the StaticFiles mount below, which answers every path that is not matched earlier.
class Consent(BaseModel):
    accept_terms: bool
    consent_health: bool

@app.post("/api/me/consent")                           # existing users (or a new Terms version) accept again here
def give_consent(d: Consent, u: User = Depends(current_user), s: Session = Depends(db)):
    if not (d.accept_terms and d.consent_health):
        raise HTTPException(422, "Please accept the Terms and Privacy Policy and give your consent to continue.")
    u.terms_version, u.terms_accepted_at, u.consent_health_at = TERMS_VERSION, utcnow(), utcnow()
    s.commit(); return public(u)

@app.get("/api/me/export")                             # right to data portability / access: everything we hold about you
def export_me(u: User = Depends(current_user), s: Session = Depends(db)):
    def rows(M, col, skip=()):
        return [{c.name: getattr(r, c.name) for c in M.__table__.columns if c.name not in skip}
                for r in s.scalars(select(M).where(col == u.user_id))]
    return {"exported_at": utcnow(), "terms_version": u.terms_version,
            "account": {k: getattr(u, k) for k in ("user_id", "username", "email", "role", "gender", "weight", "height", "birth_date",
                                                   "workout_routine", "goal", "terms_version", "terms_accepted_at", "consent_health_at")},
            "nutrition_targets": rows(NutritionTarget, NutritionTarget.user_id, ("user_id",)),
            "meal_logs": rows(NutritionLog, NutritionLog.user_id, ("user_id",)),
            "mixes": rows(Mix, Mix.user_id, ("user_id",)),
            "dispenser": rows(Device, Device.user_id, ("user_id", "device_key")),          # the device key is a secret, so it is left out
            "dispense_history": rows(DispenseLog, DispenseLog.user_id, ("user_id",)),
            "support_chat": rows(ChatMessage, ChatMessage.customer_id, ("customer_id",))}

@app.delete("/api/chat")                               # the customer deletes their own support conversation
def chat_clear(u: User = Depends(current_user), s: Session = Depends(db)):
    s.execute(delete(ChatMessage).where(ChatMessage.customer_id == u.user_id)); s.commit()
    return {"messages": []}

class DeleteAccount(BaseModel):
    password: str = Field(min_length=1, max_length=72)

@app.post("/api/me/delete")                            # permanent: removes the account and everything linked to it
def delete_account(d: DeleteAccount, u: User = Depends(current_user), s: Session = Depends(db)):
    if u.role == "admin": raise HTTPException(403, "Admin accounts cannot be deleted from the app.")
    key = f"del|{u.user_id}"; n, until = FAILS.get(key, (0, 0))
    if until > time.time(): raise HTTPException(429, f"Too many attempts. Try again in {int(until - time.time()) // 60 + 1} min.")
    if not bcrypt.checkpw(d.password.encode()[:72], u.password.encode()):          # re-check the password so a stolen session cannot erase the account
        FAILS[key] = (0, time.time() + 300) if n + 1 >= 5 else (n + 1, 0)
        raise HTTPException(403, "That password is not correct.")
    FAILS.pop(key, None); uid = u.user_id
    for M, col in ((ChatMessage, ChatMessage.customer_id), (AdminPresence, AdminPresence.user_id), (OTP, OTP.user_id),
                   (DispenseLog, DispenseLog.user_id), (Device, Device.user_id), (Mix, Mix.user_id),
                   (NutritionLog, NutritionLog.user_id), (NutritionTarget, NutritionTarget.user_id)):
        s.execute(delete(M).where(col == uid))
    s.execute(delete(User).where(User.user_id == uid)); s.commit()
    CHAT.pop(uid, None); PHOTO.pop(uid, None)
    return {"ok": True}

app.mount("/", StaticFiles(directory=os.path.join(os.path.dirname(__file__), "static"), html=True))
