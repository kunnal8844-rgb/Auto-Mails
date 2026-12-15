"""FastAPI backend for HUNTER — Personalized Multi-Sender Gmail Outreach."""

from __future__ import annotations

import base64
import csv
import hashlib
import hmac
import io
import json
import logging
import os
import random
import re
import secrets
import smtplib
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime
from email.message import EmailMessage
from email.utils import formataddr
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

import requests
from dotenv import load_dotenv, set_key
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from pypdf import PdfReader

# ---------------------------------------------------------------------------
# Cross-platform paths (pathlib.Path)
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent.parent
ENV_PATH = BASE_DIR / ".env"

if ENV_PATH.exists():
    load_dotenv(ENV_PATH, override=False)

data_dir_value = os.getenv("HUNTER_DATA_DIR", "").strip()
DATA_DIR = Path(data_dir_value).expanduser() if data_dir_value else BASE_DIR / "data"
if not DATA_DIR.is_absolute():
    DATA_DIR = BASE_DIR / DATA_DIR
DATA_DIR = DATA_DIR.resolve()
UPLOADS_DIR = DATA_DIR / "uploads"
LEADS_CSV_PATH = DATA_DIR / "leads.csv"
DRAFTS_JSON_PATH = DATA_DIR / "drafts.json"
RESUME_PROFILE_PATH = DATA_DIR / "resume_profile.json"
SENDERS_JSON_PATH = DATA_DIR / "senders.json"
DB_PATH = DATA_DIR / "outreach.db"
ARCHIVE_JSON_PATH = DATA_DIR / "outreach_archive.json"
ARCHIVE_AUTH_PATH = DATA_DIR / "outreach_archive_auth.json"
FRONTEND_DIR = BASE_DIR / "frontend"
logger = logging.getLogger(__name__)

DATA_DIR.mkdir(parents=True, exist_ok=True)
UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
logger.info("Using HUNTER data directory: %s", DATA_DIR)

VALID_STATUSES = {
    "DRAFTED",
    "TEST_SENT",
    "SENT",
    "DELIVERED",
    "OPENED",
    "REPLIED",
    "FAILED",
}
SENT_COUNT_STATUSES = ("TEST_SENT", "SENT", "DELIVERED", "OPENED", "REPLIED")
ARCHIVE_DEFAULT_PASSWORD = os.getenv("ARCHIVE_DEFAULT_PASSWORD", "").strip()
ARCHIVE_ALERT_EMAIL = os.getenv("ARCHIVE_ALERT_EMAIL", "").strip()
ARCHIVE_HASH_ITERATIONS = 310_000
ARCHIVE_FAILED_ATTEMPT_ALERT_THRESHOLD = 4
LEAD_COLUMNS = ["company", "role", "recruiter_name", "recruiter_email", "notes"]
EMAIL_REGEX = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
EMAIL_IN_TEXT_REGEX = re.compile(
    r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"
)
MAX_SENDER_SLOTS = 5
ALLOWED_DELAY_PRESETS = {(60, 80), (60, 100), (60, 120)}

KNOWN_SKILLS = [
    "Python",
    "FastAPI",
    "Django",
    "Flask",
    "JavaScript",
    "TypeScript",
    "React",
    "Next.js",
    "Vue",
    "Node.js",
    "Express",
    "HTML",
    "CSS",
    "Tailwind CSS",
    "SQL",
    "PostgreSQL",
    "MySQL",
    "SQLite",
    "MongoDB",
    "Redis",
    "Docker",
    "Kubernetes",
    "AWS",
    "GCP",
    "Azure",
    "Git",
    "GitHub Actions",
    "CI/CD",
    "Linux",
    "REST APIs",
    "GraphQL",
    "Microservices",
    "PyTorch",
    "TensorFlow",
    "Scikit-learn",
    "Pandas",
    "NumPy",
    "Machine Learning",
    "LLM",
    "LangChain",
    "Java",
    "Spring Boot",
    "C++",
    "C#",
    "Go",
    "Rust",
    "Terraform",
    "Playwright",
    "Pytest",
]

# Thread-safe in-memory store for background live send jobs
_JOBS_LOCK = threading.Lock()
_SEND_JOBS: dict[str, dict[str, Any]] = {}
_SENDERS_LOCK = threading.Lock()
_ARCHIVE_LOCK = threading.Lock()
_ARCHIVE_AUTH_LOCK = threading.Lock()
_ARCHIVE_FAILURE_LOCK = threading.Lock()
_ARCHIVE_FAILED_ATTEMPTS = 0
_ARCHIVE_FAILURE_ALERT_SENT = False

# ---------------------------------------------------------------------------
# FastAPI app
# ---------------------------------------------------------------------------
app = FastAPI(
    title="HUNTER — Rise Again Outreach",
    description="Multi-sender Gmail SMTP outreach with instant Test Mode and selectable Live Mode lag.",
    version="2.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://127.0.0.1:8000",
        "http://localhost:8000",
        "https://auto-mails.onrender.com",
    ],
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------
class ConfigUpdate(BaseModel):
    outreach_phase: str | None = None
    target_role: str | None = None
    sender_name: str | None = None
    gmail_user: str | None = None
    gmail_app_password: str | None = None
    your_test_gmail: str | None = None
    min_delay_sec: int | None = None
    max_delay_sec: int | None = None
    llm_provider: str | None = None
    ollama_model: str | None = None
    ollama_url: str | None = None
    llm_api_key: str | None = None
    llm_api_url: str | None = None
    llm_api_model: str | None = None


class SenderSlotUpdate(BaseModel):
    slot: int = Field(..., ge=1, le=MAX_SENDER_SLOTS)
    enabled: bool | None = None
    display_name: str | None = None
    gmail_user: str | None = None
    app_password: str | None = None
    clear_password: bool = False
    subject: str | None = None
    body: str | None = None


class SendersBatchUpdate(BaseModel):
    senders: list[SenderSlotUpdate]
    your_test_gmail: str | None = None


class RecipientInput(BaseModel):
    email: str
    name: str | None = None


class DirectSendRequest(BaseModel):
    phase: str = "test"
    test_receiver_email: str | None = None
    delay_min_sec: int = 60
    delay_max_sec: int = 80
    recipients: list[RecipientInput | str] = Field(default_factory=list)
    senders: list[SenderSlotUpdate] | None = None


class ResumeProfileUpdate(BaseModel):
    filename: str | None = None
    summary: str | None = None
    skills: list[str] | None = None
    highlights: list[str] | None = None
    target_role: str | None = None


class LeadCreate(BaseModel):
    company: str = Field(..., min_length=1)
    role: str = Field(..., min_length=1)
    recruiter_name: str = Field("", max_length=120)
    recruiter_email: str = Field(..., min_length=3)
    notes: str = Field("", max_length=1000)


class GenerateDraftsRequest(BaseModel):
    target_role: str | None = None
    summary: str | None = None
    skills: list[str] | None = None
    highlights: list[str] | None = None
    lead_ids: list[str] | None = None


class DraftUpdate(BaseModel):
    subject: str | None = None
    body: str | None = None
    selected: bool | None = None


class SendRequest(BaseModel):
    draft_ids: list[str] | None = None
    phase: str | None = None


class LogStatusUpdate(BaseModel):
    status: str


class LogIdsRequest(BaseModel):
    ids: list[int] = Field(..., min_length=1)


class ArchiveUnlockRequest(BaseModel):
    password: str = Field(..., min_length=1, max_length=128)


class ArchivePasswordUpdate(BaseModel):
    current_password: str = Field(..., min_length=1, max_length=128)
    new_password: str = Field(..., min_length=4, max_length=128)


# ---------------------------------------------------------------------------
# Configuration helpers
# ---------------------------------------------------------------------------
def _safe_int(value: str | None, default: int) -> int:
    try:
        return int(value) if value is not None and str(value).strip() != "" else default
    except ValueError:
        return default


def get_settings() -> dict[str, Any]:
    phase = os.getenv("OUTREACH_PHASE", "test").strip().lower()
    if phase not in ("test", "live"):
        phase = "test"

    provider = os.getenv("LLM_PROVIDER", "ollama").strip().lower()
    if provider not in ("ollama", "api"):
        provider = "ollama"

    min_delay = max(0, _safe_int(os.getenv("MIN_DELAY_SEC"), 60))
    max_delay = max(min_delay, _safe_int(os.getenv("MAX_DELAY_SEC"), 80))

    return {
        "outreach_phase": phase,
        "target_role": os.getenv("TARGET_ROLE", "Software Engineer").strip(),
        "sender_name": os.getenv("SENDER_NAME", "").strip(),
        "gmail_user": os.getenv("GMAIL_USER", "").strip(),
        "gmail_app_password": os.getenv("GMAIL_APP_PASSWORD", "").strip(),
        "your_test_gmail": os.getenv("YOUR_TEST_GMAIL", "").strip(),
        "min_delay_sec": min_delay,
        "max_delay_sec": max_delay,
        "llm_provider": provider,
        "ollama_model": os.getenv("OLLAMA_MODEL", "qwen2.5:3b").strip(),
        "ollama_url": os.getenv("OLLAMA_URL", "http://localhost:11434/api/chat").strip(),
        "llm_api_key": os.getenv("LLM_API_KEY", "").strip(),
        "llm_api_url": os.getenv(
            "LLM_API_URL", "https://api.openai.com/v1/chat/completions"
        ).strip(),
        "llm_api_model": os.getenv("LLM_API_MODEL", "gpt-4o-mini").strip(),
    }


def sanitize_config(cfg: dict[str, Any]) -> dict[str, Any]:
    """Return frontend-safe configuration without exposing secrets."""
    return {
        "outreach_phase": cfg["outreach_phase"],
        "target_role": cfg["target_role"],
        "sender_name": cfg["sender_name"],
        "gmail_user": cfg["gmail_user"],
        "has_gmail_app_password": bool(cfg["gmail_app_password"]),
        "your_test_gmail": cfg["your_test_gmail"],
        "min_delay_sec": cfg["min_delay_sec"],
        "max_delay_sec": cfg["max_delay_sec"],
        "llm_provider": cfg["llm_provider"],
        "ollama_model": cfg["ollama_model"],
        "ollama_url": cfg["ollama_url"],
        "has_llm_api_key": bool(cfg["llm_api_key"]),
        "llm_api_url": cfg["llm_api_url"],
        "llm_api_model": cfg["llm_api_model"],
    }


def persist_env_updates(updates: dict[str, str]) -> None:
    """Persist updated configuration keys into .env and os.environ."""
    if not ENV_PATH.exists():
        ENV_PATH.write_text("", encoding="utf-8")
    for key, val in updates.items():
        os.environ[key] = val
        set_key(str(ENV_PATH), key, val, quote_mode="auto")


# ---------------------------------------------------------------------------
# SQLite database helpers (connections are closed cleanly on every platform)
# ---------------------------------------------------------------------------
@contextmanager
def get_db_connection():
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def init_db() -> None:
    with get_db_connection() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS outreach_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                lead_id TEXT NOT NULL,
                company TEXT NOT NULL,
                role TEXT NOT NULL,
                recruiter_name TEXT NOT NULL,
                recruiter_email TEXT NOT NULL,
                recipient_email TEXT NOT NULL,
                phase TEXT NOT NULL,
                status TEXT NOT NULL,
                subject TEXT NOT NULL,
                body TEXT NOT NULL,
                provider TEXT NOT NULL,
                error_message TEXT DEFAULT '',
                sent_date TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                sender_slot INTEGER DEFAULT 1,
                sender_email TEXT DEFAULT '',
                sender_name TEXT DEFAULT ''
            )
            """
        )
        existing_cols = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(outreach_logs)").fetchall()
        }
        if "sender_slot" not in existing_cols:
            conn.execute("ALTER TABLE outreach_logs ADD COLUMN sender_slot INTEGER DEFAULT 1")
        if "sender_email" not in existing_cols:
            conn.execute("ALTER TABLE outreach_logs ADD COLUMN sender_email TEXT DEFAULT ''")
        if "sender_name" not in existing_cols:
            conn.execute("ALTER TABLE outreach_logs ADD COLUMN sender_name TEXT DEFAULT ''")
        conn.commit()


def local_today_str() -> str:
    return datetime.now().date().isoformat()


def get_live_sent_today_count() -> int:
    """Count successful test and live sends for today's local date."""
    today = local_today_str()
    placeholders = ",".join("?" for _ in SENT_COUNT_STATUSES)
    query = (
        f"SELECT COUNT(*) AS cnt FROM outreach_logs "
        f"WHERE sent_date = ? AND status IN ({placeholders})"
    )
    with get_db_connection() as conn:
        row = conn.execute(query, (today, *SENT_COUNT_STATUSES)).fetchone()
    return int(row["cnt"]) if row else 0


def get_sender_sent_today_map() -> dict[str, int]:
    """Return today's successful test and live sends grouped by sender email."""
    today = local_today_str()
    placeholders = ",".join("?" for _ in SENT_COUNT_STATUSES)
    query = (
        f"SELECT LOWER(sender_email) AS email_key, COUNT(*) AS cnt FROM outreach_logs "
        f"WHERE sent_date = ? AND sender_email != '' "
        f"AND status IN ({placeholders}) GROUP BY LOWER(sender_email)"
    )
    with get_db_connection() as conn:
        rows = conn.execute(query, (today, *SENT_COUNT_STATUSES)).fetchall()
    return {str(row["email_key"]): int(row["cnt"]) for row in rows if row["email_key"]}


def insert_log(
    *,
    lead_id: str,
    company: str,
    role: str,
    recruiter_name: str,
    recruiter_email: str,
    recipient_email: str,
    phase: str,
    status: str,
    subject: str,
    body: str,
    provider: str,
    error_message: str = "",
    sender_slot: int = 1,
    sender_email: str = "",
    sender_name: str = "",
) -> int:
    now_iso = datetime.now().isoformat(timespec="seconds")
    sent_date = local_today_str()
    with get_db_connection() as conn:
        cursor = conn.execute(
            """
            INSERT INTO outreach_logs (
                lead_id, company, role, recruiter_name, recruiter_email,
                recipient_email, phase, status, subject, body, provider,
                error_message, sent_date, created_at, updated_at,
                sender_slot, sender_email, sender_name
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                lead_id,
                company,
                role,
                recruiter_name,
                recruiter_email,
                recipient_email,
                phase,
                status,
                subject,
                body,
                provider,
                error_message,
                sent_date,
                now_iso,
                now_iso,
                sender_slot,
                sender_email,
                sender_name,
            ),
        )
        conn.commit()
        return int(cursor.lastrowid)


init_db()


# ---------------------------------------------------------------------------
# Multi-sender pool helpers (1 to 5 Gmail accounts, uncapped sending)
# ---------------------------------------------------------------------------
def _normalize_app_password(password: str) -> str:
    return re.sub(r"\s+", "", password)


def _default_sender_slots() -> list[dict[str, Any]]:
    cfg = get_settings()
    slots: list[dict[str, Any]] = []
    for slot_num in range(1, MAX_SENDER_SLOTS + 1):
        if slot_num == 1:
            seed_email = cfg["gmail_user"] if EMAIL_REGEX.match(cfg["gmail_user"]) else ""
            slots.append(
                {
                    "slot": 1,
                    "enabled": True,
                    "display_name": cfg["sender_name"],
                    "gmail_user": seed_email,
                    "app_password": cfg["gmail_app_password"] if seed_email else "",
                    "subject": "",
                    "body": "",
                }
            )
        else:
            slots.append(
                {
                    "slot": slot_num,
                    "enabled": False,
                    "display_name": "",
                    "gmail_user": "",
                    "app_password": "",
                    "subject": "",
                    "body": "",
                }
            )
    return slots


def load_senders_raw() -> list[dict[str, Any]]:
    with _SENDERS_LOCK:
        if not SENDERS_JSON_PATH.exists():
            defaults = _default_sender_slots()
            write_json_file(SENDERS_JSON_PATH, defaults)
            return defaults

        raw = read_json_file(SENDERS_JSON_PATH, None)
        if not isinstance(raw, list) or any(not isinstance(item, dict) for item in raw):
            raise HTTPException(
                status_code=500,
                detail="Saved sender configuration is invalid; restore data/senders.json.",
            )

        normalized: list[dict[str, Any]] = []
        try:
            by_slot = {int(item.get("slot", 0)): item for item in raw}
        except (TypeError, ValueError) as exc:
            raise HTTPException(
                status_code=500,
                detail="Saved sender configuration has an invalid slot number.",
            ) from exc
        for slot_num in range(1, MAX_SENDER_SLOTS + 1):
            item = by_slot.get(slot_num, {})
            normalized.append(
                {
                    "slot": slot_num,
                    "enabled": bool(item.get("enabled", slot_num == 1)),
                    "display_name": str(item.get("display_name", "")).strip(),
                    "gmail_user": str(item.get("gmail_user", "")).strip(),
                    "app_password": _normalize_app_password(str(item.get("app_password", ""))),
                    "subject": str(item.get("subject", "")),
                    "body": str(item.get("body", "")),
                }
            )
        return normalized


def save_senders_updates(updates: list[SenderSlotUpdate]) -> list[dict[str, Any]]:
    current = load_senders_raw()
    by_slot = {s["slot"]: s for s in current}

    for upd in updates:
        slot_data = by_slot.get(upd.slot)
        if not slot_data:
            raise HTTPException(status_code=400, detail=f"Invalid sender slot {upd.slot}.")

        if upd.enabled is not None:
            slot_data["enabled"] = upd.enabled
        if upd.display_name is not None:
            slot_data["display_name"] = upd.display_name.strip()
        if upd.gmail_user is not None:
            email = upd.gmail_user.strip()
            if email and not EMAIL_REGEX.match(email):
                raise HTTPException(
                    status_code=400,
                    detail=f"Sender #{upd.slot} has an invalid Gmail address: {email}",
                )
            slot_data["gmail_user"] = email
        if upd.clear_password:
            slot_data["app_password"] = ""
        elif upd.app_password is not None and upd.app_password.strip():
            app_password = _normalize_app_password(upd.app_password)
            if len(app_password) != 16:
                raise HTTPException(
                    status_code=400,
                    detail=f"Sender #{upd.slot} App Password must contain 16 characters.",
                )
            slot_data["app_password"] = app_password
        if upd.subject is not None:
            slot_data["subject"] = upd.subject.strip()
        if upd.body is not None:
            slot_data["body"] = upd.body

    ordered = [by_slot[n] for n in range(1, MAX_SENDER_SLOTS + 1)]
    with _SENDERS_LOCK:
        write_json_file(SENDERS_JSON_PATH, ordered)
    return ordered


def sanitize_senders(raw_senders: list[dict[str, Any]]) -> dict[str, Any]:
    """Return frontend-safe sender slots with today's send counts."""
    sent_map = get_sender_sent_today_map()
    sanitized: list[dict[str, Any]] = []
    pool_sent_today = get_live_sent_today_count()
    active_ready_count = 0

    for sender in raw_senders:
        email_key = sender["gmail_user"].lower()
        sent_today = sent_map.get(email_key, 0) if email_key else 0
        has_pw = len(_normalize_app_password(sender.get("app_password", ""))) == 16
        is_ready = bool(sender["enabled"] and EMAIL_REGEX.match(sender["gmail_user"]) and has_pw)

        if is_ready:
            active_ready_count += 1

        sanitized.append(
            {
                "slot": sender["slot"],
                "enabled": sender["enabled"],
                "display_name": sender["display_name"],
                "gmail_user": sender["gmail_user"],
                "has_app_password": has_pw,
                "is_ready": is_ready,
                "sent_today": sent_today,
                "subject": sender["subject"],
                "body": sender["body"],
            }
        )

    return {
        "senders": sanitized,
        "active_ready_count": active_ready_count,
        "pool_sent_today": pool_sent_today,
    }


# ---------------------------------------------------------------------------
# CSV / JSON persistence helpers
# ---------------------------------------------------------------------------
def ensure_leads_csv() -> None:
    if not LEADS_CSV_PATH.exists():
        with LEADS_CSV_PATH.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=LEAD_COLUMNS)
            writer.writeheader()


def read_leads() -> list[dict[str, str]]:
    ensure_leads_csv()
    leads: list[dict[str, str]] = []
    with LEADS_CSV_PATH.open("r", newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        for idx, row in enumerate(reader, start=1):
            email = (row.get("recruiter_email") or "").strip()
            company = (row.get("company") or "").strip()
            if not company and not email:
                continue
            leads.append(
                {
                    "id": f"lead-{idx}",
                    "company": company,
                    "role": (row.get("role") or "").strip(),
                    "recruiter_name": (row.get("recruiter_name") or "").strip(),
                    "recruiter_email": email,
                    "notes": (row.get("notes") or "").strip(),
                }
            )
    return leads


def append_lead(lead: LeadCreate) -> dict[str, str]:
    ensure_leads_csv()
    existing = read_leads()
    new_row = {
        "company": lead.company.strip(),
        "role": lead.role.strip(),
        "recruiter_name": lead.recruiter_name.strip(),
        "recruiter_email": lead.recruiter_email.strip(),
        "notes": lead.notes.strip(),
    }
    with LEADS_CSV_PATH.open("a", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=LEAD_COLUMNS)
        writer.writerow(new_row)
    return {"id": f"lead-{len(existing) + 1}", **new_row}


def read_json_file(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Stored data file {path.name} contains invalid JSON.",
        ) from exc
    except OSError as exc:
        logger.exception("Unable to read stored data file %s.", path.name)
        raise HTTPException(
            status_code=500,
            detail=f"Unable to read stored data file {path.name}.",
        ) from exc


def write_json_file(path: Path, payload: Any) -> None:
    _write_json_atomic(path, payload)


def _write_json_atomic(path: Path, payload: Any) -> None:
    temp_path = path.with_suffix(path.suffix + ".tmp")
    try:
        temp_path.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        os.replace(temp_path, path)
    finally:
        if temp_path.exists():
            temp_path.unlink()


def _new_archive_password_record(password: str) -> dict[str, Any]:
    salt = secrets.token_bytes(16)
    password_hash = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, ARCHIVE_HASH_ITERATIONS
    )
    return {
        "salt": base64.b64encode(salt).decode("ascii"),
        "password_hash": base64.b64encode(password_hash).decode("ascii"),
        "iterations": ARCHIVE_HASH_ITERATIONS,
    }


def _load_archive_password_record() -> dict[str, Any]:
    with _ARCHIVE_AUTH_LOCK:
        if not ARCHIVE_AUTH_PATH.exists():
            if not ARCHIVE_DEFAULT_PASSWORD:
                raise HTTPException(
                    status_code=500,
                    detail="Configure ARCHIVE_DEFAULT_PASSWORD in the service environment before initializing the archive.",
                )
            record = _new_archive_password_record(ARCHIVE_DEFAULT_PASSWORD)
            _write_json_atomic(ARCHIVE_AUTH_PATH, record)
            return record

        try:
            record = json.loads(ARCHIVE_AUTH_PATH.read_text(encoding="utf-8"))
            salt = base64.b64decode(record["salt"], validate=True)
            base64.b64decode(record["password_hash"], validate=True)
            iterations = int(record["iterations"])
            if not salt or iterations < 100_000 or iterations > 1_000_000:
                raise ValueError("Invalid archive password hash parameters.")
            return record
        except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            raise HTTPException(
                status_code=500,
                detail="Archive password data is invalid; restore or remove data/outreach_archive_auth.json to reset it.",
            ) from exc


def _verify_archive_password(password: str) -> bool:
    record = _load_archive_password_record()
    salt = base64.b64decode(record["salt"], validate=True)
    expected_hash = base64.b64decode(record["password_hash"], validate=True)
    candidate_hash = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, int(record["iterations"])
    )
    return hmac.compare_digest(candidate_hash, expected_hash)


def _record_archive_auth_failure() -> bool:
    global _ARCHIVE_FAILED_ATTEMPTS, _ARCHIVE_FAILURE_ALERT_SENT
    with _ARCHIVE_FAILURE_LOCK:
        if _ARCHIVE_FAILURE_ALERT_SENT:
            return False
        _ARCHIVE_FAILED_ATTEMPTS += 1
        if _ARCHIVE_FAILED_ATTEMPTS < ARCHIVE_FAILED_ATTEMPT_ALERT_THRESHOLD:
            return False
        _ARCHIVE_FAILURE_ALERT_SENT = True
        return True


def _reset_archive_auth_failures() -> None:
    global _ARCHIVE_FAILED_ATTEMPTS, _ARCHIVE_FAILURE_ALERT_SENT
    with _ARCHIVE_FAILURE_LOCK:
        _ARCHIVE_FAILED_ATTEMPTS = 0
        _ARCHIVE_FAILURE_ALERT_SENT = False


def _read_archive_records() -> list[dict[str, Any]]:
    if not ARCHIVE_JSON_PATH.exists():
        return []
    try:
        records = json.loads(ARCHIVE_JSON_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=500, detail="Unable to read the outreach archive.") from exc
    if not isinstance(records, list) or any(not isinstance(record, dict) for record in records):
        raise HTTPException(status_code=500, detail="The outreach archive has an invalid format.")
    return records


def _require_allowed_page_origin(request: Request) -> None:
    origin = request.headers.get("origin")
    if not origin:
        return
    try:
        parsed_origin = urlsplit(origin)
    except ValueError as exc:
        raise HTTPException(
            status_code=403,
            detail="This operation is only allowed from the local HUNTER page.",
        ) from exc
    request_host = request.headers.get("host", "").lower()
    hostname = (parsed_origin.hostname or "").lower()
    is_local_page = hostname in ("localhost", "127.0.0.1", "::1")
    is_render_page = (
        parsed_origin.scheme == "https"
        and hostname == "auto-mails.onrender.com"
    )
    if (
        parsed_origin.scheme not in ("http", "https")
        or parsed_origin.netloc.lower() != request_host
        or not (is_local_page or is_render_page)
    ):
        raise HTTPException(
            status_code=403,
            detail="This operation is only allowed from the local HUNTER page.",
        )


# ---------------------------------------------------------------------------
# Resume parsing helpers (kept for backward compatibility)
# ---------------------------------------------------------------------------
def extract_skills_from_text(text: str) -> list[str]:
    found: list[str] = []
    seen_lower: set[str] = set()

    for skill in KNOWN_SKILLS:
        escaped = re.escape(skill)
        pattern = rf"(?<![A-Za-z0-9]){escaped}(?![A-Za-z0-9])"
        if re.search(pattern, text, flags=re.IGNORECASE):
            low = skill.lower()
            if low not in seen_lower:
                seen_lower.add(low)
                found.append(skill)

    for line in text.splitlines():
        if re.match(r"^\s*(technical\s+)?skills\s*[:\-]", line, flags=re.IGNORECASE):
            after_colon = line.split(":", 1)[-1]
            for token in re.split(r"[,|•;/]+", after_colon):
                cleaned = token.strip()
                if 2 <= len(cleaned) <= 30 and cleaned.lower() not in seen_lower:
                    seen_lower.add(cleaned.lower())
                    found.append(cleaned)

    return found[:18]


def extract_highlights_from_text(text: str) -> list[str]:
    highlights: list[str] = []
    for raw_line in text.splitlines():
        line = re.sub(r"\s+", " ", raw_line).strip()
        if not line:
            continue
        is_bullet = line[0] in ("•", "-", "*", "▪", "–")
        cleaned = line.lstrip("•-*▪– ").strip()
        if is_bullet and 25 <= len(cleaned) <= 220:
            highlights.append(cleaned)
        elif 40 <= len(cleaned) <= 180 and any(
            verb in cleaned.lower()
            for verb in ("built", "developed", "designed", "led", "reduced", "improved", "launched", "created")
        ):
            highlights.append(cleaned)
        if len(highlights) >= 5:
            break
    return highlights


def build_candidate_summary(text: str, skills: list[str], highlights: list[str]) -> str:
    clean_lines = [re.sub(r"\s+", " ", ln).strip() for ln in text.splitlines() if ln.strip()]
    snippet = " ".join(clean_lines[:5])[:260].strip()
    top_skills = ", ".join(skills[:6]) if skills else "software engineering and product delivery"
    if highlights:
        return f"Candidate experienced in {top_skills}. Key highlight: {highlights[0]}"
    if snippet:
        return f"Candidate skilled in {top_skills}. Resume excerpt: {snippet}"
    return f"Candidate with hands-on experience in {top_skills}."


# ---------------------------------------------------------------------------
# Optional LLM helpers (kept for backward compatibility; not required to send)
# ---------------------------------------------------------------------------
def _parse_llm_json(raw_text: str) -> dict[str, str] | None:
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned)

    match = re.search(r"\{[\s\S]*\}", cleaned)
    candidate = match.group(0) if match else cleaned
    try:
        parsed = json.loads(candidate)
    except json.JSONDecodeError:
        return None

    if not isinstance(parsed, dict):
        return None
    subject = str(parsed.get("subject", "")).strip()
    body = str(parsed.get("body", "")).strip()
    if not subject or not body:
        return None
    return {"subject": subject, "body": body}


def _fallback_email_template(
    *,
    lead: dict[str, str],
    target_role: str,
    summary: str,
    skills: list[str],
    highlights: list[str],
    sender_name: str,
) -> dict[str, str]:
    recruiter_first = (lead.get("recruiter_name") or "").split(" ")[0].strip()
    greeting = f"Hi {recruiter_first}," if recruiter_first else "Hello,"
    role = lead.get("role") or target_role or "Software Engineer"
    company = lead["company"]
    notes = lead.get("notes", "").strip()
    top_skills = ", ".join(skills[:4]) if skills else "backend systems and full-stack development"

    context_line = (
        f"I noticed your team's work around {notes.rstrip('.')} and wanted to reach out."
        if notes
        else f"I have been following {company}'s engineering work and wanted to introduce myself."
    )
    highlight_line = (
        f"Recently, I {highlights[0][0].lower() + highlights[0][1:].rstrip('.')}."
        if highlights
        else (summary.rstrip(".") + "." if summary else f"I bring hands-on experience with {top_skills}.")
    )
    sign_off = sender_name or "Best regards"

    subject = f"{role} interest at {company} — {top_skills.split(',')[0].strip()}"
    body = (
        f"{greeting}\n\n"
        f"{context_line} I'm exploring {role} opportunities and bring experience in {top_skills}.\n\n"
        f"{highlight_line}\n\n"
        f"If your team is looking for someone with this background, I'd appreciate a quick 10-minute chat.\n\n"
        f"Best,\n{sign_off}"
    )
    return {"subject": subject, "body": body}


def generate_single_draft(
    *,
    cfg: dict[str, Any],
    lead: dict[str, str],
    target_role: str,
    summary: str,
    skills: list[str],
    highlights: list[str],
) -> dict[str, Any]:
    recruiter = lead.get("recruiter_name") or "Hiring Team"
    role = lead.get("role") or target_role
    skill_str = ", ".join(skills[:7]) if skills else "relevant technical skills"
    highlight_str = "; ".join(highlights[:2]) if highlights else summary
    sign_off = cfg["sender_name"] or "Best regards"
    system_prompt = (
        "You write concise, warm, authentic cold outreach emails for job seekers. "
        "Keep emails under 125 words and respond strictly with JSON keys \"subject\" and \"body\"."
    )
    user_prompt = (
        f"Recruiter: {recruiter}\nCompany: {lead['company']}\nRole: {role}\n"
        f"Notes: {lead.get('notes') or 'N/A'}\nSummary: {summary}\n"
        f"Skills: {skill_str}\nHighlights: {highlight_str}\nSign-off: {sign_off}"
    )
    provider_used = cfg["llm_provider"]
    fallback_used = False
    fallback_reason = ""

    try:
        if cfg["llm_provider"] == "api":
            if not cfg["llm_api_key"]:
                raise ValueError("LLM_API_KEY is not configured.")
            url = cfg["llm_api_url"] or "https://api.openai.com/v1/chat/completions"
            if not url.rstrip("/").endswith("/chat/completions"):
                url = url.rstrip("/") + "/chat/completions"
            resp = requests.post(
                url,
                headers={
                    "Authorization": f"Bearer {cfg['llm_api_key']}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": cfg["llm_api_model"],
                    "temperature": 0.6,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                },
                timeout=25,
            )
            resp.raise_for_status()
            choices = resp.json().get("choices") or []
            content = ((choices[0].get("message") or {}).get("content", "")) if choices else ""
        else:
            url = cfg["ollama_url"] or "http://localhost:11434/api/chat"
            resp = requests.post(
                url,
                json={
                    "model": cfg["ollama_model"],
                    "stream": False,
                    "format": "json",
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                },
                timeout=25,
            )
            resp.raise_for_status()
            content = (resp.json().get("message") or {}).get("content", "")

        email_content = _parse_llm_json(content)
        if not email_content:
            raise ValueError("Invalid JSON email output.")
    except (requests.RequestException, ValueError, KeyError, IndexError) as exc:
        fallback_used = True
        fallback_reason = str(exc)
        provider_used = f"{cfg['llm_provider']}-fallback"
        email_content = _fallback_email_template(
            lead=lead,
            target_role=target_role,
            summary=summary,
            skills=skills,
            highlights=highlights,
            sender_name=cfg["sender_name"],
        )

    return {
        "draft_id": f"draft-{uuid.uuid4().hex[:8]}",
        "lead_id": lead["id"],
        "company": lead["company"],
        "role": lead.get("role") or target_role,
        "recruiter_name": lead.get("recruiter_name") or "",
        "recruiter_email": lead["recruiter_email"],
        "notes": lead.get("notes") or "",
        "subject": email_content["subject"],
        "body": email_content["body"],
        "selected": True,
        "provider_used": provider_used,
        "fallback_used": fallback_used,
        "fallback_reason": fallback_reason,
    }


# ---------------------------------------------------------------------------
# Gmail SMTP & Direct Multi-Sender Execution
# ---------------------------------------------------------------------------
def _safe_send_error(exc: Exception, app_password: str) -> str:
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        response = exc.smtp_error
        if isinstance(response, bytes):
            response = response.decode("utf-8", errors="replace")
        message = f"Gmail SMTP authentication failed (code {exc.smtp_code}): {response}"
    elif isinstance(exc, smtplib.SMTPServerDisconnected):
        message = "Gmail SMTP server disconnected before completing the send."
    elif isinstance(exc, smtplib.SMTPRecipientsRefused):
        codes = sorted({str(reply[0]) for reply in exc.recipients.values()})
        message = f"Gmail rejected the recipient (SMTP code(s): {', '.join(codes)})."
    elif isinstance(exc, smtplib.SMTPResponseException):
        response = exc.smtp_error
        if isinstance(response, bytes):
            response = response.decode("utf-8", errors="replace")
        message = f"Gmail SMTP rejected the request (code {exc.smtp_code}): {response}"
    elif isinstance(exc, OSError):
        detail = str(exc).strip()
        message = f"SMTP network error ({type(exc).__name__})"
        if detail:
            message = f"{message}: {detail}"
    elif isinstance(exc, smtplib.SMTPException):
        detail = str(exc).strip() or "SMTP protocol error."
        message = f"Gmail SMTP error ({type(exc).__name__}): {detail}"
    else:
        detail = str(exc).strip() or "No additional details were provided."
        message = f"Email send failed ({type(exc).__name__}): {detail}"

    for secret in {app_password, _normalize_app_password(app_password)}:
        if secret:
            message = message.replace(secret, "[redacted]")
    return message


def _log_send_failure(
    *,
    sender_slot: int,
    sender_email: str,
    recipient_email: str,
    error: str,
) -> None:
    logger.error(
        "Email send failed for sender #%s (%s) to %s: %s",
        sender_slot,
        sender_email,
        recipient_email,
        error,
    )


def send_via_gmail_smtp(
    *,
    gmail_user: str,
    app_password: str,
    sender_name: str,
    to_email: str,
    subject: str,
    body: str,
) -> None:
    msg = EmailMessage()
    msg["From"] = formataddr((sender_name, gmail_user)) if sender_name else gmail_user
    msg["To"] = to_email
    msg["Subject"] = subject
    msg.set_content(body)

    cleaned_password = _normalize_app_password(app_password)
    with smtplib.SMTP("smtp.gmail.com", 587, timeout=25) as server:
        server.ehlo()
        server.starttls()
        server.ehlo()
        server.login(gmail_user, cleaned_password)
        server.send_message(msg)


def _send_archive_security_alert() -> None:
    settings = get_settings()
    if (
        not EMAIL_REGEX.fullmatch(ARCHIVE_ALERT_EMAIL)
        or not settings["gmail_user"]
        or not settings["gmail_app_password"]
    ):
        logger.error(
            "Archive security alert not sent; configure ARCHIVE_ALERT_EMAIL, "
            "GMAIL_USER, and GMAIL_APP_PASSWORD in .env."
        )
        return

    timestamp = datetime.now().astimezone().isoformat(timespec="seconds")
    try:
        send_via_gmail_smtp(
            gmail_user=settings["gmail_user"],
            app_password=settings["gmail_app_password"],
            sender_name=settings["sender_name"] or "HUNTER Security Alert",
            to_email=ARCHIVE_ALERT_EMAIL,
            subject="Security alert: repeated archive password failures",
            body=(
                f"The archive received {ARCHIVE_FAILED_ATTEMPT_ALERT_THRESHOLD} "
                f"consecutive incorrect password attempts at {timestamp}."
            ),
        )
    except (OSError, smtplib.SMTPException) as exc:
        error = _safe_send_error(exc, settings["gmail_app_password"])
        logger.error("Archive security alert email failed: %s", error)


def _extract_first_name(email: str, explicit_name: str = "") -> str:
    if explicit_name:
        name_tokens = re.findall(r"[^\W\d_]+(?:['’-][^\W\d_]+)*", explicit_name)
        if name_tokens:
            return name_tokens[0].capitalize()

    local_part = email.split("@", 1)[0]
    generic_usernames = {
        "admin",
        "careers",
        "contact",
        "hello",
        "hr",
        "info",
        "jobs",
        "noreply",
        "notifications",
        "office",
        "recruiting",
        "sales",
        "support",
        "team",
    }
    for token in re.split(r"[._-]+", local_part):
        candidate = re.sub(r"\d+$", "", token)
        if candidate.isalpha() and candidate.lower() not in generic_usernames:
            return candidate.capitalize()
    return "there"


def _personalize_email_text(text: str, first_name: str) -> str:
    personalized = re.sub(
        r"\{(?:first_name|name)\}",
        lambda _match: first_name,
        text,
        flags=re.IGNORECASE,
    )
    return re.sub(
        r"\b(?:hi|hello)\s+everyone\b",
        lambda _match: f"hi {first_name}",
        personalized,
        flags=re.IGNORECASE,
    )


def _normalize_recipients(
    raw_recipients: list[RecipientInput | str],
) -> list[dict[str, str]]:
    unique: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw_recipients:
        if isinstance(item, RecipientInput):
            email = item.email.strip()
            full_name = re.sub(r"\s+", " ", (item.name or "").strip())
        else:
            raw_line = item.strip()
            match = EMAIL_IN_TEXT_REGEX.search(raw_line)
            email = match.group(0) if match else raw_line
            full_name = raw_line[: match.start()].strip(" \t,<>\"'") if match else ""
            full_name = re.sub(r"\s+", " ", full_name)

        if not email or not EMAIL_REGEX.match(email):
            continue
        low = email.lower()
        if low not in seen:
            seen.add(low)
            first_name = _extract_first_name(email, full_name)
            unique.append(
                {
                    "email": email,
                    "name": first_name,
                    "first_name": first_name,
                }
            )
    return unique


def _validate_direct_send_inputs(
    payload: DirectSendRequest,
) -> tuple[str, list[dict[str, str]], list[dict[str, Any]], int, int]:
    phase = payload.phase.strip().lower()
    if phase not in ("test", "live"):
        raise HTTPException(status_code=400, detail="phase must be 'test' or 'live'.")

    if payload.senders:
        save_senders_updates(payload.senders)

    raw_senders = load_senders_raw()
    active_senders = [
        s
        for s in raw_senders
        if s["enabled"]
        and EMAIL_REGEX.match(s["gmail_user"])
        and len(_normalize_app_password(s["app_password"])) == 16
        and bool(s["subject"].strip())
        and bool(s["body"].strip())
    ]

    if not active_senders:
        raise HTTPException(
            status_code=400,
            detail="Enable at least 1 sender with a valid Gmail address, App Password, Subject, and Body.",
        )

    recipients = _normalize_recipients(payload.recipients)
    if not recipients:
        raise HTTPException(
            status_code=400,
            detail="Enter at least 1 valid recipient email address (one per line).",
        )

    if phase == "test":
        return phase, recipients, active_senders, 0, 0

    # Live Mode validation
    delay_min = int(payload.delay_min_sec)
    delay_max = int(payload.delay_max_sec)
    if (delay_min, delay_max) not in ALLOWED_DELAY_PRESETS:
        raise HTTPException(
            status_code=400,
            detail="Live Mode delay must be one of: 60-80s, 60-100s, or 60-120s.",
        )

    return phase, recipients, active_senders, delay_min, delay_max


def _sleep_interruptible(seconds: float, stop_event: threading.Event | None) -> bool:
    """Sleep in short slices so stop requests cancel promptly. Returns True if stopped."""
    if seconds <= 0:
        return False
    if stop_event is None:
        time.sleep(seconds)
        return False
    return stop_event.wait(timeout=seconds)


def _execute_send_batch(
    *,
    phase: str,
    recipients: list[dict[str, str]],
    active_senders: list[dict[str, Any]],
    delay_min: int,
    delay_max: int,
    progress_cb: Callable[[dict[str, Any]], None] | None = None,
    stop_event: threading.Event | None = None,
) -> dict[str, Any]:
    # Build work queue
    if phase == "test":
        tasks = [
            (active_senders[idx % len(active_senders)], recipient)
            for idx, recipient in enumerate(recipients)
        ]
    else:
        tasks = [(None, recipient) for recipient in recipients]

    results: list[dict[str, Any]] = []
    stopped = False
    rr_cursor = 0

    for idx, (preset_sender, recipient) in enumerate(tasks):
        intended_email = recipient["email"]
        if stop_event is not None and stop_event.is_set():
            stopped = True
            break

        if phase == "live":
            chosen_sender = active_senders[rr_cursor % len(active_senders)]
            rr_cursor = (rr_cursor + 1) % len(active_senders)

            if idx > 0 and delay_max > 0:
                wait_sec = round(random.uniform(delay_min, delay_max), 1)
                if progress_cb:
                    progress_cb(
                        {
                            "stage": "waiting",
                            "completed": idx,
                            "total": len(tasks),
                            "wait_sec": wait_sec,
                            "next_recipient": intended_email,
                            "next_sender": chosen_sender["gmail_user"],
                        }
                    )
                if _sleep_interruptible(wait_sec, stop_event):
                    stopped = True
                    break
        else:
            chosen_sender = preset_sender

        assert chosen_sender is not None
        sender_slot = chosen_sender["slot"]
        sender_email = chosen_sender["gmail_user"]
        sender_name = chosen_sender["display_name"]
        base_subject = chosen_sender["subject"].strip()
        base_body = chosen_sender["body"]
        first_name = recipient["first_name"]
        personalized_subject = _personalize_email_text(base_subject, first_name)
        personalized_body = _personalize_email_text(base_body, first_name)

        if phase == "test":
            actual_to = intended_email
            subject = f"[TEST] {personalized_subject}"
            body = personalized_body
            success_status = "TEST_SENT"
        else:
            actual_to = intended_email
            subject = personalized_subject
            body = personalized_body
            success_status = "SENT"

        if progress_cb:
            progress_cb(
                {
                    "stage": "sending",
                    "completed": idx,
                    "total": len(tasks),
                    "wait_sec": 0,
                    "current_recipient": actual_to,
                    "current_sender": sender_email,
                }
            )

        error_msg = ""
        try:
            send_via_gmail_smtp(
                gmail_user=sender_email,
                app_password=chosen_sender["app_password"],
                sender_name=sender_name,
                to_email=actual_to,
                subject=subject,
                body=body,
            )
            status = success_status
        except Exception as exc:
            status = "FAILED"
            error_msg = _safe_send_error(exc, chosen_sender["app_password"])
            _log_send_failure(
                sender_slot=sender_slot,
                sender_email=sender_email,
                recipient_email=actual_to,
                error=error_msg,
            )

        domain = intended_email.split("@")[-1] if "@" in intended_email else "direct"
        log_id = insert_log(
            lead_id=f"slot-{sender_slot}",
            company=domain,
            role="Direct Outreach",
            recruiter_name="",
            recruiter_email=intended_email,
            recipient_email=actual_to,
            phase=phase,
            status=status,
            subject=subject,
            body=body,
            provider="smtp-direct",
            error_message=error_msg,
            sender_slot=sender_slot,
            sender_email=sender_email,
            sender_name=sender_name,
        )

        item_result = {
            "log_id": log_id,
            "sender_slot": sender_slot,
            "sender_email": sender_email,
            "recipient_email": actual_to,
            "intended_email": intended_email,
            "phase": phase,
            "status": status,
            "error": error_msg,
        }
        results.append(item_result)
        if progress_cb:
            progress_cb(
                {
                    "stage": "sent_one",
                    "completed": len(results),
                    "total": len(tasks),
                    "last_result": item_result,
                }
            )

    pool_summary = sanitize_senders(load_senders_raw())
    return {
        "phase": phase,
        "results": results,
        "sent_count": sum(1 for r in results if r["status"] in ("SENT", "TEST_SENT")),
        "failed_count": sum(1 for r in results if r["status"] == "FAILED"),
        "stopped": stopped,
        **pool_summary,
    }


# ---------------------------------------------------------------------------
# API Routes
# ---------------------------------------------------------------------------
@app.get("/", include_in_schema=False)
def serve_index() -> FileResponse:
    index_path = FRONTEND_DIR / "index.html"
    if not index_path.exists():
        raise HTTPException(status_code=404, detail="Frontend index.html not found.")
    return FileResponse(index_path)


@app.get("/api/health")
def health_check() -> dict[str, Any]:
    cfg = get_settings()
    pool = sanitize_senders(load_senders_raw())
    return {
        "status": "ok",
        "app": "HUNTER",
        "outreach_phase": cfg["outreach_phase"],
        "active_ready_senders": pool["active_ready_count"],
        "sent_today": pool["pool_sent_today"],
    }


@app.get("/api/senders")
def get_senders() -> dict[str, Any]:
    cfg = get_settings()
    pool = sanitize_senders(load_senders_raw())
    return {
        **pool,
        "your_test_gmail": cfg["your_test_gmail"],
    }


@app.put("/api/senders")
def update_senders(payload: SendersBatchUpdate) -> dict[str, Any]:
    updated = save_senders_updates(payload.senders)
    if payload.your_test_gmail is not None:
        val = payload.your_test_gmail.strip()
        if val and not EMAIL_REGEX.match(val):
            raise HTTPException(status_code=400, detail="Invalid Test Receiver Email address.")
        persist_env_updates({"YOUR_TEST_GMAIL": val})

    cfg = get_settings()
    pool = sanitize_senders(updated)
    return {
        "saved": True,
        "your_test_gmail": cfg["your_test_gmail"],
        **pool,
    }


@app.post("/api/send-direct")
def send_direct(payload: DirectSendRequest) -> dict[str, Any]:
    phase, recipients, active_senders, delay_min, delay_max = _validate_direct_send_inputs(payload)
    return _execute_send_batch(
        phase=phase,
        recipients=recipients,
        active_senders=active_senders,
        delay_min=delay_min,
        delay_max=delay_max,
    )


@app.post("/api/jobs/send")
def start_send_job(payload: DirectSendRequest) -> dict[str, Any]:
    phase, recipients, active_senders, delay_min, delay_max = _validate_direct_send_inputs(payload)

    # Test Mode is instant (0 delay), so run immediately without background polling
    if phase == "test":
        summary = _execute_send_batch(
            phase="test",
            recipients=recipients,
            active_senders=active_senders,
            delay_min=0,
            delay_max=0,
        )
        return {"job_id": None, "status": "completed", "summary": summary}

    job_id = f"job-{uuid.uuid4().hex[:10]}"
    stop_event = threading.Event()
    job_state: dict[str, Any] = {
        "job_id": job_id,
        "status": "running",
        "phase": phase,
        "stage": "starting",
        "completed": 0,
        "total": len(recipients),
        "wait_sec": 0,
        "current_recipient": "",
        "current_sender": "",
        "next_recipient": "",
        "next_sender": "",
        "results": [],
        "summary": None,
        "error": "",
        "stop_event": stop_event,
    }
    with _JOBS_LOCK:
        _SEND_JOBS[job_id] = job_state

    def on_progress(update: dict[str, Any]) -> None:
        with _JOBS_LOCK:
            job = _SEND_JOBS.get(job_id)
            if not job:
                return
            for key, val in update.items():
                if key == "last_result":
                    job["results"].append(val)
                else:
                    job[key] = val

    def runner() -> None:
        try:
            summary = _execute_send_batch(
                phase=phase,
                recipients=recipients,
                active_senders=active_senders,
                delay_min=delay_min,
                delay_max=delay_max,
                progress_cb=on_progress,
                stop_event=stop_event,
            )
            with _JOBS_LOCK:
                job = _SEND_JOBS.get(job_id)
                if job:
                    job["status"] = "stopped" if summary.get("stopped") else "completed"
                    job["stage"] = job["status"]
                    job["wait_sec"] = 0
                    job["summary"] = summary
        except Exception as exc:
            with _JOBS_LOCK:
                job = _SEND_JOBS.get(job_id)
                if job:
                    job["status"] = "failed"
                    job["stage"] = "failed"
                    job["error"] = str(exc)

    thread = threading.Thread(target=runner, daemon=True)
    thread.start()
    return {"job_id": job_id, "status": "running", "total": len(recipients)}


@app.get("/api/jobs/{job_id}")
def get_send_job(job_id: str) -> dict[str, Any]:
    with _JOBS_LOCK:
        job = _SEND_JOBS.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Send job not found.")
        return {k: v for k, v in job.items() if k != "stop_event"}


@app.post("/api/jobs/{job_id}/stop")
def stop_send_job(job_id: str) -> dict[str, Any]:
    with _JOBS_LOCK:
        job = _SEND_JOBS.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Send job not found.")
        job["stop_event"].set()
        return {"stopping": True, "job_id": job_id}


# ---------------------------------------------------------------------------
# Existing endpoints preserved for compatibility
# ---------------------------------------------------------------------------
@app.get("/api/config")
def get_config() -> dict[str, Any]:
    cfg = get_settings()
    return {
        **sanitize_config(cfg),
        "sent_today": get_live_sent_today_count(),
    }


@app.post("/api/config")
def update_config(payload: ConfigUpdate) -> dict[str, Any]:
    env_updates: dict[str, str] = {}

    if payload.outreach_phase is not None:
        phase = payload.outreach_phase.strip().lower()
        if phase not in ("test", "live"):
            raise HTTPException(status_code=400, detail="outreach_phase must be 'test' or 'live'.")
        env_updates["OUTREACH_PHASE"] = phase

    if payload.llm_provider is not None:
        provider = payload.llm_provider.strip().lower()
        if provider not in ("ollama", "api"):
            raise HTTPException(status_code=400, detail="llm_provider must be 'ollama' or 'api'.")
        env_updates["LLM_PROVIDER"] = provider

    if payload.target_role is not None:
        env_updates["TARGET_ROLE"] = payload.target_role.strip()
    if payload.sender_name is not None:
        env_updates["SENDER_NAME"] = payload.sender_name.strip()
    if payload.gmail_user is not None:
        val = payload.gmail_user.strip()
        if val and not EMAIL_REGEX.match(val):
            raise HTTPException(status_code=400, detail="Invalid GMAIL_USER email address.")
        env_updates["GMAIL_USER"] = val
    if payload.gmail_app_password is not None and payload.gmail_app_password.strip():
        app_password = _normalize_app_password(payload.gmail_app_password)
        if len(app_password) != 16:
            raise HTTPException(
                status_code=400,
                detail="GMAIL_APP_PASSWORD must contain 16 characters.",
            )
        env_updates["GMAIL_APP_PASSWORD"] = app_password
    if payload.your_test_gmail is not None:
        val = payload.your_test_gmail.strip()
        if val and not EMAIL_REGEX.match(val):
            raise HTTPException(status_code=400, detail="Invalid YOUR_TEST_GMAIL email address.")
        env_updates["YOUR_TEST_GMAIL"] = val

    current = get_settings()
    new_min = payload.min_delay_sec if payload.min_delay_sec is not None else current["min_delay_sec"]
    new_max = payload.max_delay_sec if payload.max_delay_sec is not None else current["max_delay_sec"]
    if new_min < 0 or new_max < new_min:
        raise HTTPException(status_code=400, detail="Delay bounds invalid: require 0 <= min_delay_sec <= max_delay_sec.")
    if payload.min_delay_sec is not None:
        env_updates["MIN_DELAY_SEC"] = str(new_min)
    if payload.max_delay_sec is not None:
        env_updates["MAX_DELAY_SEC"] = str(new_max)

    if payload.ollama_model is not None:
        env_updates["OLLAMA_MODEL"] = payload.ollama_model.strip()
    if payload.ollama_url is not None:
        env_updates["OLLAMA_URL"] = payload.ollama_url.strip()
    if payload.llm_api_key is not None and payload.llm_api_key.strip():
        env_updates["LLM_API_KEY"] = payload.llm_api_key.strip()
    if payload.llm_api_url is not None:
        env_updates["LLM_API_URL"] = payload.llm_api_url.strip()
    if payload.llm_api_model is not None:
        env_updates["LLM_API_MODEL"] = payload.llm_api_model.strip()

    if env_updates:
        persist_env_updates(env_updates)

    refreshed = get_settings()
    return {
        "saved": True,
        "config": sanitize_config(refreshed),
        "sent_today": get_live_sent_today_count(),
    }


@app.get("/api/resume")
def get_resume_profile() -> dict[str, Any]:
    profile = read_json_file(RESUME_PROFILE_PATH, None)
    if not profile:
        return {"uploaded": False}
    return {"uploaded": True, **profile}


@app.put("/api/resume")
def update_resume_profile(payload: ResumeProfileUpdate) -> dict[str, Any]:
    profile = read_json_file(RESUME_PROFILE_PATH, {})
    if payload.filename is not None:
        profile["filename"] = payload.filename
    if payload.summary is not None:
        profile["summary"] = payload.summary.strip()
    if payload.skills is not None:
        profile["skills"] = [s.strip() for s in payload.skills if s.strip()]
    if payload.highlights is not None:
        profile["highlights"] = [h.strip() for h in payload.highlights if h.strip()]
    if payload.target_role is not None:
        profile["target_role"] = payload.target_role.strip()
        persist_env_updates({"TARGET_ROLE": profile["target_role"]})

    write_json_file(RESUME_PROFILE_PATH, profile)
    return {"uploaded": bool(profile.get("filename")), **profile}


@app.post("/api/upload-resume")
async def upload_resume(request: Request) -> dict[str, Any]:
    content_type = request.headers.get("content-type", "")
    filename = "resume.pdf"
    file_bytes = b""

    if "multipart/form-data" in content_type:
        form = await request.form()
        upload = form.get("file")
        if upload is None or not hasattr(upload, "read"):
            raise HTTPException(status_code=400, detail="Missing 'file' field in multipart upload.")
        filename = Path(getattr(upload, "filename", "resume.pdf") or "resume.pdf").name
        file_bytes = await upload.read()
    elif "application/pdf" in content_type:
        file_bytes = await request.body()
    else:
        raise HTTPException(status_code=400, detail="Upload a .pdf file using multipart/form-data.")

    if not filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only .pdf resume files are supported.")
    if not file_bytes:
        raise HTTPException(status_code=400, detail="Uploaded PDF file is empty.")
    if len(file_bytes) > 10 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="PDF exceeds the 10 MB size limit.")

    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", filename)
    saved_path = UPLOADS_DIR / safe_name
    saved_path.write_bytes(file_bytes)

    try:
        reader = PdfReader(io.BytesIO(file_bytes))
        pages_text = [(page.extract_text() or "") for page in reader.pages]
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Failed to read PDF: {exc}") from exc

    full_text = "\n".join(pages_text).strip()
    if not full_text:
        raise HTTPException(
            status_code=400,
            detail="No selectable text found in PDF. Please upload a text-based PDF resume.",
        )

    skills = extract_skills_from_text(full_text)
    highlights = extract_highlights_from_text(full_text)
    summary = build_candidate_summary(full_text, skills, highlights)
    cfg = get_settings()

    profile = {
        "filename": safe_name,
        "size_bytes": len(file_bytes),
        "page_count": len(reader.pages),
        "text_preview": full_text[:1200],
        "summary": summary,
        "skills": skills,
        "highlights": highlights,
        "target_role": cfg["target_role"],
        "uploaded_at": datetime.now().isoformat(timespec="seconds"),
    }
    write_json_file(RESUME_PROFILE_PATH, profile)
    return {"uploaded": True, **profile}


@app.get("/api/leads")
def list_leads() -> dict[str, Any]:
    leads = read_leads()
    return {"leads": leads, "count": len(leads)}


@app.post("/api/leads")
def create_lead(payload: LeadCreate) -> dict[str, Any]:
    if not EMAIL_REGEX.match(payload.recruiter_email.strip()):
        raise HTTPException(status_code=400, detail="Please enter a valid recruiter email address.")
    created = append_lead(payload)
    return {"created": True, "lead": created}


@app.get("/api/drafts")
def get_drafts() -> dict[str, Any]:
    drafts = read_json_file(DRAFTS_JSON_PATH, [])
    return {"drafts": drafts}


@app.put("/api/drafts/{draft_id}")
def update_draft(draft_id: str, payload: DraftUpdate) -> dict[str, Any]:
    drafts = read_json_file(DRAFTS_JSON_PATH, [])
    for draft in drafts:
        if draft.get("draft_id") == draft_id:
            if payload.subject is not None:
                draft["subject"] = payload.subject.strip()
            if payload.body is not None:
                draft["body"] = payload.body.strip()
            if payload.selected is not None:
                draft["selected"] = payload.selected
            write_json_file(DRAFTS_JSON_PATH, drafts)
            return {"updated": True, "draft": draft}
    raise HTTPException(status_code=404, detail="Draft not found.")


@app.post("/api/generate-drafts")
def generate_drafts(payload: GenerateDraftsRequest | None = None) -> dict[str, Any]:
    cfg = get_settings()
    profile = read_json_file(RESUME_PROFILE_PATH, {})
    leads = read_leads()

    if not leads:
        raise HTTPException(status_code=400, detail="No leads found in data/leads.csv.")

    body = payload or GenerateDraftsRequest()
    target_role = (body.target_role or profile.get("target_role") or cfg["target_role"]).strip()
    summary = (body.summary or profile.get("summary") or "").strip()
    skills = body.skills if body.skills is not None else profile.get("skills", [])
    highlights = body.highlights if body.highlights is not None else profile.get("highlights", [])

    if body.lead_ids:
        wanted = set(body.lead_ids)
        selected_leads = [lead for lead in leads if lead["id"] in wanted]
    else:
        selected_leads = leads

    if not selected_leads:
        raise HTTPException(status_code=400, detail="No matching leads selected for draft generation.")

    drafts = [
        generate_single_draft(
            cfg=cfg,
            lead=lead,
            target_role=target_role,
            summary=summary,
            skills=skills,
            highlights=highlights,
        )
        for lead in selected_leads
    ]

    write_json_file(DRAFTS_JSON_PATH, drafts)
    fallback_count = sum(1 for d in drafts if d["fallback_used"])
    return {
        "drafts": drafts,
        "provider": cfg["llm_provider"],
        "fallback_count": fallback_count,
    }


@app.post("/api/send")
def send_emails(payload: SendRequest | None = None) -> dict[str, Any]:
    cfg = get_settings()
    req = payload or SendRequest()
    phase = (req.phase or cfg["outreach_phase"]).strip().lower()
    if phase not in ("test", "live"):
        raise HTTPException(status_code=400, detail="phase must be 'test' or 'live'.")

    if not cfg["gmail_user"] or not cfg["gmail_app_password"]:
        raise HTTPException(
            status_code=400,
            detail="GMAIL_USER and GMAIL_APP_PASSWORD must be configured before sending.",
        )

    if phase == "test" and not EMAIL_REGEX.match(cfg["your_test_gmail"] or ""):
        raise HTTPException(
            status_code=400,
            detail="YOUR_TEST_GMAIL must be a valid email address before running Test Mode sends.",
        )

    drafts = read_json_file(DRAFTS_JSON_PATH, [])
    if not drafts:
        raise HTTPException(status_code=400, detail="No drafts found.")

    if req.draft_ids:
        wanted = set(req.draft_ids)
        queue = [d for d in drafts if d.get("draft_id") in wanted]
    else:
        queue = [d for d in drafts if d.get("selected", True)]

    if not queue:
        raise HTTPException(status_code=400, detail="No drafts selected to send.")

    results: list[dict[str, Any]] = []
    for index, draft in enumerate(queue):
        if phase == "live" and index > 0:
            delay = random.uniform(cfg["min_delay_sec"], cfg["max_delay_sec"])
            if delay > 0:
                time.sleep(delay)

        intended_email = draft["recruiter_email"]
        company = draft["company"]
        role = draft["role"]
        recruiter_name = draft.get("recruiter_name") or "Hiring Team"

        if phase == "test":
            recipient = cfg["your_test_gmail"]
            subject = f"[TEST -> {intended_email}] {draft['subject']}"
            body = (
                f"[TEST PREVIEW | Company: {company} | Role: {role} | "
                f"Intended Recipient: {recruiter_name} <{intended_email}>]\n\n"
                f"{draft['body']}"
            )
            success_status = "TEST_SENT"
        else:
            recipient = intended_email
            subject = draft["subject"]
            body = draft["body"]
            success_status = "SENT"

        error_msg = ""
        try:
            send_via_gmail_smtp(
                gmail_user=cfg["gmail_user"],
                app_password=cfg["gmail_app_password"],
                sender_name=cfg["sender_name"],
                to_email=recipient,
                subject=subject,
                body=body,
            )
            status = success_status
        except Exception as exc:
            status = "FAILED"
            error_msg = _safe_send_error(exc, cfg["gmail_app_password"])
            _log_send_failure(
                sender_slot=1,
                sender_email=cfg["gmail_user"],
                recipient_email=recipient,
                error=error_msg,
            )

        log_id = insert_log(
            lead_id=draft.get("lead_id", ""),
            company=company,
            role=role,
            recruiter_name=recruiter_name,
            recruiter_email=intended_email,
            recipient_email=recipient,
            phase=phase,
            status=status,
            subject=subject,
            body=body,
            provider=draft.get("provider_used", cfg["llm_provider"]),
            error_message=error_msg,
            sender_slot=1,
            sender_email=cfg["gmail_user"],
            sender_name=cfg["sender_name"],
        )
        results.append(
            {
                "log_id": log_id,
                "draft_id": draft.get("draft_id"),
                "company": company,
                "recipient_email": recipient,
                "intended_email": intended_email,
                "phase": phase,
                "status": status,
                "error": error_msg,
            }
        )

    updated_sent_today = get_live_sent_today_count()
    return {
        "phase": phase,
        "results": results,
        "sent_today": updated_sent_today,
    }


@app.get("/api/logs")
def list_logs() -> dict[str, Any]:
    pool = sanitize_senders(load_senders_raw())
    with get_db_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM outreach_logs ORDER BY id DESC LIMIT 200"
        ).fetchall()
    return {
        "logs": [dict(row) for row in rows],
        "sent_today": pool["pool_sent_today"],
    }


@app.post("/api/logs/delete")
def delete_logs(payload: LogIdsRequest, request: Request) -> dict[str, Any]:
    _require_allowed_page_origin(request)
    ids = list(dict.fromkeys(payload.ids))
    if any(log_id <= 0 for log_id in ids):
        raise HTTPException(status_code=400, detail="Log IDs must be positive integers.")
    placeholders = ",".join("?" for _ in ids)
    with get_db_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.execute(
            f"DELETE FROM outreach_logs WHERE id IN ({placeholders})",
            ids,
        )
        conn.commit()
    return {"deleted_count": cursor.rowcount}


@app.post("/api/archive/save")
def archive_logs(payload: LogIdsRequest, request: Request) -> dict[str, Any]:
    _require_allowed_page_origin(request)
    ids = list(dict.fromkeys(payload.ids))
    if any(log_id <= 0 for log_id in ids):
        raise HTTPException(status_code=400, detail="Log IDs must be positive integers.")

    placeholders = ",".join("?" for _ in ids)
    with _ARCHIVE_LOCK:
        archived_records = _read_archive_records()
        with get_db_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                f"SELECT * FROM outreach_logs WHERE id IN ({placeholders}) ORDER BY id DESC",
                ids,
            ).fetchall()
            if not rows:
                conn.rollback()
                return {"archived_count": 0}

            archived_at = datetime.now().isoformat(timespec="seconds")
            records_to_archive = []
            for row in rows:
                record = dict(row)
                record["archived_at"] = archived_at
                records_to_archive.append(record)

            _write_json_atomic(
                ARCHIVE_JSON_PATH,
                records_to_archive + archived_records,
            )
            conn.execute(
                f"DELETE FROM outreach_logs WHERE id IN ({placeholders})",
                ids,
            )
            conn.commit()

    return {"archived_count": len(records_to_archive)}


@app.post("/api/archive/unlock", response_model=None)
def unlock_archive(
    payload: ArchiveUnlockRequest,
    request: Request,
    background_tasks: BackgroundTasks,
) -> dict[str, Any] | JSONResponse:
    _require_allowed_page_origin(request)
    if not _verify_archive_password(payload.password):
        if _record_archive_auth_failure():
            background_tasks.add_task(_send_archive_security_alert)
        return JSONResponse(
            status_code=401,
            content={"detail": "Wrong password."},
            background=background_tasks,
        )
    _reset_archive_auth_failures()
    with _ARCHIVE_LOCK:
        records = _read_archive_records()
    return {"records": records, "count": len(records)}


@app.post("/api/archive/password")
def update_archive_password(payload: ArchivePasswordUpdate, request: Request) -> dict[str, Any]:
    _require_allowed_page_origin(request)
    if not _verify_archive_password(payload.current_password):
        raise HTTPException(status_code=401, detail="Current archive password is incorrect.")
    with _ARCHIVE_AUTH_LOCK:
        _write_json_atomic(
            ARCHIVE_AUTH_PATH,
            _new_archive_password_record(payload.new_password),
        )
    return {"updated": True}


@app.patch("/api/logs/{log_id}/status")
def update_log_status(log_id: int, payload: LogStatusUpdate) -> dict[str, Any]:
    new_status = payload.status.strip().upper()
    if new_status not in VALID_STATUSES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid status. Allowed: {', '.join(sorted(VALID_STATUSES))}",
        )

    now_iso = datetime.now().isoformat(timespec="seconds")
    with get_db_connection() as conn:
        cursor = conn.execute(
            "UPDATE outreach_logs SET status = ?, updated_at = ? WHERE id = ?",
            (new_status, now_iso, log_id),
        )
        conn.commit()
        if cursor.rowcount == 0:
            raise HTTPException(status_code=404, detail="Log entry not found.")
        row = conn.execute("SELECT * FROM outreach_logs WHERE id = ?", (log_id,)).fetchone()

    pool = sanitize_senders(load_senders_raw())
    return {
        "updated": True,
        "log": dict(row),
        "sent_today": pool["pool_sent_today"],
    }


if FRONTEND_DIR.exists():
    app.mount("/", StaticFiles(directory=str(FRONTEND_DIR), html=True), name="frontend")
