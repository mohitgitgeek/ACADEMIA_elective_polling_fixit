"""SRM Elective Polling Backup — FastAPI backend.

Handles:
  - Magic-link (mocked) auth for students and faculty
  - Submission lifecycle: start (timer) -> preferences -> allocation -> accept/reject
  - Faculty review + CSV/XLSX export
"""
from fastapi import FastAPI, APIRouter, HTTPException, Depends, Header, Query
from fastapi.responses import StreamingResponse
from dotenv import load_dotenv
from starlette.middleware.cors import CORSMiddleware
from motor.motor_asyncio import AsyncIOMotorClient
import os
import io
import uuid
import logging
from pathlib import Path
from pydantic import BaseModel, Field, EmailStr, ConfigDict
from typing import Optional, List, Literal, Dict, Any
from datetime import datetime, timezone, timedelta
from html import escape
import pandas as pd

from srm_academia import import_student, AcademiaError

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / ".env")

mongo_url = os.environ["MONGO_URL"]
client = AsyncIOMotorClient(mongo_url)
db = client[os.environ["DB_NAME"]]

TIMER_MINUTES = int(os.environ.get("TIMER_MINUTES", "30"))
MAGIC_LINK_TTL_MINUTES = int(os.environ.get("MAGIC_LINK_TTL_MINUTES", "15"))
SESSION_TTL_DAYS = int(os.environ.get("SESSION_TTL_DAYS", "7"))
ALLOW_DEV_MAGIC_TOKEN_RESPONSE = os.environ.get("ALLOW_DEV_MAGIC_TOKEN_RESPONSE", "false").lower() == "true"
ENVIRONMENT = os.environ.get("ENVIRONMENT", "production").lower()
APP_BASE_URL = os.environ.get("APP_BASE_URL", "")  # optional, used for magic link display
RESEND_API_KEY = os.environ.get("RESEND_API_KEY", "")
FROM_EMAIL = os.environ.get("FROM_EMAIL", "onboarding@resend.dev")

app = FastAPI(title="SRM Elective Polling Backup API")
api = APIRouter(prefix="/api")

log = logging.getLogger("srm-backup")
logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def make_id() -> str:
    return str(uuid.uuid4())


async def send_email(to: str, subject: str, body: str) -> Dict[str, Any]:
    """Send email via Resend if configured; otherwise log (mocked)."""
    if not RESEND_API_KEY:
        if ENVIRONMENT != "production":
            log.info("[MOCK EMAIL] To: %s | %s\n%s", to, subject, body)
            return {"mocked": True}
        return {"error": "Email delivery is not configured."}
    try:
        import requests
        r = requests.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {RESEND_API_KEY}", "Content-Type": "application/json"},
            json={"from": FROM_EMAIL, "to": [to], "subject": subject, "html": body},
            timeout=8,
        )
        if not r.ok:
            log.warning("Email provider rejected message: status=%s", r.status_code)
            return {"error": f"Email provider returned HTTP {r.status_code}."}
        return {"status": r.status_code}
    except Exception:
        log.exception("Email send failed")
        return {"error": "Email delivery failed."}


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------
class RequestLinkBody(BaseModel):
    email: EmailStr
    role: Literal["student", "faculty"]
    name: Optional[str] = None
    reg_no: Optional[str] = None
    faculty_id: Optional[str] = None
    department: Optional[str] = None


class VerifyBody(BaseModel):
    token: str


class AcademiaImportBody(BaseModel):
    username: str  # SRM email or reg number
    password: str


class UserPublic(BaseModel):
    id: str
    email: str
    role: str
    name: Optional[str] = None
    reg_no: Optional[str] = None
    faculty_id: Optional[str] = None
    department: Optional[str] = None


class PreferenceCategory(BaseModel):
    count: int = Field(ge=0, le=10)
    # Each elective slot has 3 preferences (ranked)
    preferences: List[List[str]] = Field(default_factory=list)


class PreferencesBody(BaseModel):
    elective_status: Literal["both", "partial"]
    professional: Optional[PreferenceCategory] = None
    open: Optional[PreferenceCategory] = None
    notes: Optional[str] = None


class AllocationBody(BaseModel):
    professional: List[str] = Field(default_factory=list)
    open: List[str] = Field(default_factory=list)
    faculty_note: Optional[str] = None


class AllocationResponseBody(BaseModel):
    action: Literal["accept", "reject"]
    reason: Optional[str] = None


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------
async def current_user(authorization: Optional[str] = Header(default=None)) -> Dict[str, Any]:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "Missing bearer token")
    token = authorization.split(" ", 1)[1].strip()
    session = await db.sessions.find_one({"token": token})
    if not session:
        raise HTTPException(401, "Invalid session")
    expires_at = session.get("expires_at")
    if expires_at is None and session.get("created_at"):
        created_at = session["created_at"]
        if isinstance(created_at, str):
            created_at = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        expires_at = created_at + timedelta(days=SESSION_TTL_DAYS)
    if expires_at and datetime.now(timezone.utc) >= expires_at:
        await db.sessions.delete_one({"_id": session["_id"]})
        raise HTTPException(401, "Session expired")
    user = await db.users.find_one({"id": session["user_id"]}, {"_id": 0})
    if not user:
        raise HTTPException(401, "User not found")
    return user


def require_role(role: str):
    async def dep(user=Depends(current_user)):
        if user["role"] != role:
            raise HTTPException(403, f"Only {role} allowed")
        return user
    return dep


# ---------------------------------------------------------------------------
# Auth endpoints
# ---------------------------------------------------------------------------
@api.get("/")
async def root():
    return {"service": "srm-elective-backup", "timer_minutes": TIMER_MINUTES}


@api.post("/auth/request-link")
async def request_link(body: RequestLinkBody):
    email = body.email.lower()
    if body.role == "faculty":
        faculty_departments = {}
        for entry in os.environ.get("FACULTY_EMAIL_DEPARTMENTS", "").split(","):
            if ":" in entry:
                faculty_email, faculty_department = entry.split(":", 1)
                if faculty_email.strip() and faculty_department.strip():
                    faculty_departments[faculty_email.strip().lower()] = faculty_department.strip()
        if email not in faculty_departments:
            raise HTTPException(403, "This email is not authorized for faculty access.")
        if not body.faculty_id:
            raise HTTPException(422, "Faculty ID is required.")
        body.department = faculty_departments[email]
    existing = await db.users.find_one({"email": email, "role": body.role})
    if existing:
        user_id = existing["id"]
        updates = {k: v for k, v in {
            "name": body.name, "reg_no": body.reg_no,
            "faculty_id": body.faculty_id, "department": body.department,
        }.items() if v}
        if updates:
            await db.users.update_one({"id": user_id}, {"$set": updates})
    else:
        user_id = make_id()
        await db.users.insert_one({
            "id": user_id, "email": email, "role": body.role,
            "name": body.name, "reg_no": body.reg_no,
            "faculty_id": body.faculty_id, "department": body.department,
            "created_at": now_iso(),
        })

    token = make_id()
    await db.magic_links.insert_one({
        "token": token, "user_id": user_id, "email": email,
        "role": body.role, "created_at": now_iso(), "used": False,
        "expires_at": datetime.now(timezone.utc) + timedelta(minutes=MAGIC_LINK_TTL_MINUTES),
    })

    link = f"{APP_BASE_URL}/verify?token={token}" if APP_BASE_URL else f"/verify?token={token}"
    delivery = await send_email(
        to=email,
        subject="Your SRM Elective Backup sign-in link",
        body=f"<p>Click below to sign in to SRM Elective Backup:</p><p><a href='{escape(link)}'>Sign in</a></p>",
    )
    if delivery.get("error"):
        await db.magic_links.delete_one({"token": token})
        raise HTTPException(503, "Sign-in email could not be delivered. Please try again later.")
    response = {"ok": True, "email_sent": not delivery.get("mocked", False)}
    if delivery.get("mocked") and ENVIRONMENT != "production" and ALLOW_DEV_MAGIC_TOKEN_RESPONSE:
        response["token"] = token
    return response


@api.post("/auth/verify")
async def verify(body: VerifyBody):
    now = datetime.now(timezone.utc)
    link = await db.magic_links.find_one_and_update(
        {"token": body.token, "used": False, "expires_at": {"$gt": now}},
        {"$set": {"used": True, "used_at": now}},
        return_document=True,
    )
    if not link:
        raise HTTPException(400, "Invalid or expired token")
    session_token = make_id()
    await db.sessions.insert_one({
        "token": session_token, "user_id": link["user_id"],
        "created_at": now,
        "expires_at": now + timedelta(days=SESSION_TTL_DAYS),
    })
    user = await db.users.find_one({"id": link["user_id"]}, {"_id": 0})
    return {"session": session_token, "user": user}


@api.get("/auth/me")
async def me(user=Depends(current_user)):
    return {"user": user}


@api.post("/academia/import")
async def academia_import(body: AcademiaImportBody):
    """Best-effort import of student details from SRM Academia (Zoho).

    Credentials are used in-memory only; never logged or persisted.
    Returns 502 if the scraper fails (Academia's flow has likely changed).
    """
    try:
        details = import_student(body.username, body.password)
    except AcademiaError as e:
        # 400 (not 502) so Cloudflare / ingress doesn't replace our body with their bad-gateway page.
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:  # unexpected
        log.exception("Academia import crashed")
        raise HTTPException(status_code=400, detail=f"Academia import failed: {e}")
    return {"ok": True, "details": details}


# ---------------------------------------------------------------------------
# Student — submissions
# ---------------------------------------------------------------------------
def submission_public(sub: Dict[str, Any]) -> Dict[str, Any]:
    sub = {k: v for k, v in sub.items() if k != "_id"}
    started_at = sub.get("started_at")
    if started_at:
        started = datetime.fromisoformat(started_at)
        unlock_at = started + timedelta(minutes=TIMER_MINUTES)
        sub["unlock_at"] = unlock_at.isoformat()
        sub["unlocked"] = datetime.now(timezone.utc) >= unlock_at
    return sub


@api.post("/submissions/start")
async def start_submission(user=Depends(require_role("student"))):
    # Only allow one active submission per student.
    existing = await db.submissions.find_one({
        "student_id": user["id"],
        "status": {"$in": ["timer", "awaiting_preferences", "submitted", "allocated"]},
    })
    if existing:
        return {"submission": submission_public(existing)}
    doc = {
        "id": make_id(),
        "student_id": user["id"],
        "name": user.get("name"),
        "email": user["email"],
        "reg_no": user.get("reg_no"),
        "department": user.get("department"),
        "started_at": now_iso(),
        "elective_status": None,
        "professional": None,
        "open": None,
        "notes": None,
        "allocations": None,
        "faculty_note": None,
        "student_response": None,
        "status": "timer",
        "created_at": now_iso(),
    }
    await db.submissions.insert_one(doc)
    return {"submission": submission_public(doc)}


@api.get("/submissions/mine")
async def my_submissions(user=Depends(require_role("student"))):
    subs = await db.submissions.find({"student_id": user["id"]}).sort("created_at", -1).to_list(50)
    return {"submissions": [submission_public(s) for s in subs]}


@api.post("/submissions/{sub_id}/preferences")
async def submit_preferences(sub_id: str, body: PreferencesBody, user=Depends(require_role("student"))):
    sub = await db.submissions.find_one({"id": sub_id, "student_id": user["id"]})
    if not sub:
        raise HTTPException(404, "Submission not found")
    started = datetime.fromisoformat(sub["started_at"])
    if datetime.now(timezone.utc) < started + timedelta(minutes=TIMER_MINUTES):
        raise HTTPException(400, "Timer has not elapsed yet")
    if sub["status"] not in ("timer", "awaiting_preferences"):
        raise HTTPException(400, "Submission already submitted")
    def validate_category(category, required):
        if category is None:
            if required:
                raise HTTPException(422, "Preferences are required for each selected elective category")
            return None
        if category.count != len(category.preferences):
            raise HTTPException(422, "Elective count must match the number of preference lists")
        for choices in category.preferences:
            if len(choices) != 3 or any(not str(choice).strip() for choice in choices):
                raise HTTPException(422, "Each elective must have exactly three non-empty ranked preferences")
            if len(set(choices)) != len(choices):
                raise HTTPException(422, "Ranked preferences must be distinct")
        return category.model_dump()
    professional = validate_category(body.professional, body.professional is not None)
    open_category = validate_category(body.open, body.open is not None)
    if body.elective_status == "partial" and professional is None and open_category is None:
        raise HTTPException(422, "Select at least one elective category")

    update: Dict[str, Any] = {
        "elective_status": body.elective_status,
        "notes": body.notes,
        "submitted_at": now_iso(),
    }
    if body.elective_status == "both":
        update["status"] = "completed_no_action"
        update["professional"] = None
        update["open"] = None
    else:
        update["status"] = "submitted"
        update["professional"] = professional
        update["open"] = open_category

    result = await db.submissions.update_one(
        {"id": sub_id, "student_id": user["id"], "status": {"$in": ["timer", "awaiting_preferences"]}},
        {"$set": update},
    )
    if result.modified_count != 1:
        raise HTTPException(409, "Submission was already updated. Refresh and try again.")
    fresh = await db.submissions.find_one({"id": sub_id})
    return {"submission": submission_public(fresh)}


@api.post("/submissions/{sub_id}/allocation-response")
async def allocation_response(sub_id: str, body: AllocationResponseBody, user=Depends(require_role("student"))):
    sub = await db.submissions.find_one({"id": sub_id, "student_id": user["id"]})
    if not sub:
        raise HTTPException(404, "Submission not found")
    if sub["status"] != "allocated":
        raise HTTPException(400, "No allocation to respond to")
    new_status = "accepted" if body.action == "accept" else "rejected"
    result = await db.submissions.update_one(
        {"id": sub_id, "student_id": user["id"], "status": "allocated"},
        {"$set": {
            "status": new_status,
            "student_response": {"action": body.action, "reason": body.reason, "at": now_iso()},
        }},
    )
    if result.modified_count != 1:
        raise HTTPException(409, "Allocation response already recorded. Refresh the page.")
    # If rejected, mark it available for re-allocation (faculty will see status=rejected).
    fresh = await db.submissions.find_one({"id": sub_id})
    return {"submission": submission_public(fresh)}


# ---------------------------------------------------------------------------
# Faculty
# ---------------------------------------------------------------------------
@api.get("/faculty/submissions")
async def faculty_submissions(
    status: Optional[str] = Query(default=None),
    faculty=Depends(require_role("faculty")),
):
    if not faculty.get("department"):
        raise HTTPException(403, "Faculty department is not configured.")
    q: Dict[str, Any] = {"department": faculty["department"]}
    if status:
        q["status"] = status
    subs = await db.submissions.find(q).sort("created_at", -1).to_list(500)
    return {"submissions": [submission_public(s) for s in subs]}


@api.get("/faculty/submissions/export")
async def faculty_export(
    format: Literal["csv", "xlsx"] = "csv",
    faculty=Depends(require_role("faculty")),
):
    if not faculty.get("department"):
        raise HTTPException(403, "Faculty department is not configured.")
    subs = await db.submissions.find({"department": faculty["department"]}).sort("created_at", -1).to_list(1000)
    rows = []
    for s in subs:
        prof = s.get("professional") or {}
        opn = s.get("open") or {}
        alloc = s.get("allocations") or {}

        def flatten_prefs(prefs):
            out = []
            for i, choices in enumerate(prefs or [], start=1):
                out.append(f"Elective {i}: " + " > ".join(choices))
            return "; ".join(out)

        rows.append({
            "submission_id": s["id"],
            "name": s.get("name"),
            "reg_no": s.get("reg_no"),
            "email": s.get("email"),
            "department": s.get("department"),
            "status": s.get("status"),
            "elective_status": s.get("elective_status"),
            "professional_count": prof.get("count"),
            "professional_choices": flatten_prefs(prof.get("preferences")),
            "open_count": opn.get("count"),
            "open_choices": flatten_prefs(opn.get("preferences")),
            "allocated_professional": ", ".join(alloc.get("professional", []) or []),
            "allocated_open": ", ".join(alloc.get("open", []) or []),
            "started_at": s.get("started_at"),
            "submitted_at": s.get("submitted_at"),
            "allocated_at": s.get("allocated_at"),
            "student_response": (s.get("student_response") or {}).get("action"),
            "notes": s.get("notes"),
            "faculty_note": s.get("faculty_note"),
        })

    df = pd.DataFrame(rows)
    buf = io.BytesIO()
    if format == "csv":
        text = df.to_csv(index=False)
        return StreamingResponse(
            iter([text.encode("utf-8")]),
            media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=submissions.csv"},
        )
    df.to_excel(buf, index=False, engine="openpyxl")
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=submissions.xlsx"},
    )


@api.get("/faculty/submissions/{sub_id}")
async def faculty_submission_detail(sub_id: str, faculty=Depends(require_role("faculty"))):
    sub = await db.submissions.find_one({"id": sub_id, "department": faculty.get("department")})
    if not sub:
        raise HTTPException(404, "Not found")
    return {"submission": submission_public(sub)}


@api.post("/faculty/submissions/{sub_id}/allocate")
async def faculty_allocate(sub_id: str, body: AllocationBody, faculty=Depends(require_role("faculty"))):
    sub = await db.submissions.find_one({"id": sub_id, "department": faculty.get("department")})
    if not sub:
        raise HTTPException(404, "Not found")
    if sub["status"] not in ("submitted", "rejected"):
        raise HTTPException(400, "Cannot allocate for this status")
    result = await db.submissions.update_one(
        {"id": sub_id, "department": faculty.get("department"), "status": {"$in": ["submitted", "rejected"]}},
        {"$set": {
            "allocations": {"professional": body.professional, "open": body.open},
            "faculty_note": body.faculty_note,
            "allocated_by": faculty["email"],
            "allocated_at": now_iso(),
            "status": "allocated",
            "student_response": None,
        }},
    )
    if result.modified_count != 1:
        raise HTTPException(409, "Submission was allocated by another faculty member. Refresh the page.")

    # Notify student
    prof = ", ".join(body.professional) or "—"
    opn = ", ".join(body.open) or "—"
    await send_email(
        to=sub["email"],
        subject="Your elective allocation is ready",
        body=(
            f"<p>Hi {escape(str(sub.get('name') or 'Student'))},</p>"
            f"<p>Your electives have been allocated.</p>"
            f"<p><b>Professional:</b> {escape(prof)}<br/><b>Open:</b> {escape(opn)}</p>"
            f"<p>Log in to accept or reject.</p>"
        ),
    )
    fresh = await db.submissions.find_one({"id": sub_id})
    return {"submission": submission_public(fresh)}


app.include_router(api)

app.add_middleware(
    CORSMiddleware,
    allow_credentials=True,
    allow_origins=os.environ.get("CORS_ORIGINS", "*").split(","),
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.on_event("shutdown")
async def shutdown_db_client():
    client.close()
