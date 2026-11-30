"""ConsultTrail — tamper-evident clinical capture for Indian clinics.

Single doctor workflow: create a consultation, stream audio in
2-second chunks, transcribe in the browser, lock the record, review, e-sign.

Run: uvicorn app.main:app --host 0.0.0.0 --port 3000
"""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

from .stt import LANGUAGES, provider_status
from .summary import (
    FIELD_LABELS,
    SUMMARY_FIELDS,
    final_summary_from,
    generate_draft,
    summary_status,
)

APP_DIR = Path(__file__).resolve().parent
STATIC_DIR = APP_DIR / "static"

DEFAULT_DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))


def _resolve_data_dir() -> Path:
    try:
        DEFAULT_DATA_DIR.mkdir(parents=True, exist_ok=True)
        probe = DEFAULT_DATA_DIR / ".write-test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return DEFAULT_DATA_DIR
    except OSError:
        # Local development without a writable /data mount.
        fallback = Path(os.environ.get("DATA_DIR_FALLBACK", "./data")).resolve()
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


DATA_DIR = _resolve_data_dir()
AUDIO_DIR = DATA_DIR / "audio"
AUDIO_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "consulttrail.db"

ALLOWED_LANGS = list(LANGUAGES.values())
SPEAKERS = ("Doctor", "Patient", "Attendant")
MAX_AUDIO_CHUNK = 200 * 1024 * 1024  # 200 MB — full consultation recording uploaded as one blob
GENESIS = "GENESIS"


# --------------------------------------------------------------------------- #
# Database
# --------------------------------------------------------------------------- #
SCHEMA = """
CREATE TABLE IF NOT EXISTS patient (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    file_no TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS consult (
    id TEXT PRIMARY KEY,
    patient_id TEXT,
    file_no TEXT,
    patient TEXT NOT NULL,
    doctor TEXT NOT NULL,
    lang TEXT NOT NULL,
    status TEXT NOT NULL,
    consent_at TEXT NOT NULL,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    audio_sha TEXT,
    record_hash TEXT,
    draft_json TEXT,
    summary_json TEXT,
    seal TEXT,
    signer TEXT,
    signed_at TEXT,
    signature_image TEXT,
    reg_no TEXT
);
CREATE TABLE IF NOT EXISTS seg (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    consult_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    t REAL NOT NULL,
    speaker TEXT NOT NULL,
    lang TEXT NOT NULL,
    text TEXT NOT NULL,
    reviewed_text TEXT,
    prev_hash TEXT NOT NULL,
    hash TEXT NOT NULL,
    confidence REAL,
    UNIQUE(consult_id, seq)
);
CREATE TABLE IF NOT EXISTS note (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    consult_id TEXT NOT NULL,
    seq INTEGER,
    t REAL,
    note TEXT NOT NULL,
    correction TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    consult_id TEXT NOT NULL,
    ts TEXT NOT NULL,
    what TEXT NOT NULL,
    field TEXT,
    "old" TEXT,
    "new" TEXT
);
CREATE INDEX IF NOT EXISTS idx_seg_consult ON seg(consult_id, seq);
CREATE INDEX IF NOT EXISTS idx_note_consult ON note(consult_id);
CREATE INDEX IF NOT EXISTS idx_audit_consult ON audit(consult_id);
"""


def init_db() -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.executescript(SCHEMA)
        # Existing databases predate the correction column on notes.
        columns = {row[1] for row in conn.execute("PRAGMA table_info(note)")}
        if "correction" not in columns:
            conn.execute("ALTER TABLE note ADD COLUMN correction TEXT")
        consult_columns = {row[1] for row in conn.execute("PRAGMA table_info(consult)")}
        if "record_hash" not in consult_columns:
            conn.execute("ALTER TABLE consult ADD COLUMN record_hash TEXT")
        if "reg_no" not in consult_columns:
            conn.execute("ALTER TABLE consult ADD COLUMN reg_no TEXT")
        if "patient_id" not in consult_columns:
            conn.execute("ALTER TABLE consult ADD COLUMN patient_id TEXT")
        if "file_no" not in consult_columns:
            conn.execute("ALTER TABLE consult ADD COLUMN file_no TEXT")
        patient_columns = {row[1] for row in conn.execute("PRAGMA table_info(patient)")}
        if "file_no" not in patient_columns:
            conn.execute("ALTER TABLE patient ADD COLUMN file_no TEXT")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_patient_file_no ON patient(file_no) "
            "WHERE file_no IS NOT NULL AND file_no != ''"
        )
        backfill_patients(conn)
        conn.commit()


def backfill_patients(conn: sqlite3.Connection) -> None:
    """Give every pre-identity consultation a patient row.

    Old records were grouped by typed name, so those groups are carried over
    once as stable identities; from then on a visit only joins a history when
    it is explicitly linked to that patient.
    """
    rows = conn.execute(
        "SELECT id, patient, started_at FROM consult WHERE patient_id IS NULL ORDER BY started_at"
    ).fetchall()
    if not rows:
        return
    known: dict[str, str] = {}
    for row in rows:
        consult_id, name, started_at = row[0], row[1], row[2]
        key = (name or "").strip().lower()
        patient_id = known.get(key)
        if not patient_id:
            existing = conn.execute(
                "SELECT id FROM patient WHERE lower(trim(name)) = ?", (key,)
            ).fetchone()
            if existing:
                patient_id = existing[0]
            else:
                patient_id = uuid.uuid4().hex
                conn.execute(
                    "INSERT INTO patient (id, name, created_at) VALUES (?, ?, ?)",
                    (patient_id, name, started_at or now_iso()),
                )
            known[key] = patient_id
        conn.execute("UPDATE consult SET patient_id = ? WHERE id = ?", (patient_id, consult_id))


@contextmanager
def db() -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------------- #
# Hashing and integrity
# --------------------------------------------------------------------------- #
def seg_hash(prev_hash: str, seq: int, t: float, speaker: str, text: str) -> str:
    """SHA256(prev_hash + seq + start_time + speaker + text).

    start_time is canonicalised to three decimals so the value the browser
    sends and the value the verifier reads produce the same hash.
    """
    payload = f"{prev_hash}{seq}{float(t):.3f}{speaker}{text}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def file_sha(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def files_sha(paths: list[Path]) -> str:
    if not paths:
        return sha256_bytes(b"")
    digest = hashlib.sha256()
    for path in paths:
        with path.open("rb") as fh:
            for block in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(block)
    return digest.hexdigest()


def record_parts(audio_sha: str | None, segments: list[dict], final_summary: dict) -> dict:
    """The three hashes of a record, plus the digest that ties them together.

    audio_sha covers the retained audio file; transcript_sha covers the stored
    content of every line in order (both the raw and the reviewed text), so a
    changed, removed or reordered line changes it even when the segment hashes
    were rewritten to match; summary_sha covers the canonical final summary.
    record_hash is the single value over those three.
    """
    audio = audio_sha or ""
    transcript_sha = sha256_bytes(
        "".join(
            f"{seg['seq']}\x1f{float(seg['t']):.3f}\x1f{seg['speaker']}\x1f{seg['text']}\x1f{seg['reviewed_text'] or ''}\n"
            for seg in segments
        ).encode("utf-8")
    )
    summary_sha = sha256_bytes(
        json.dumps(final_summary, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    )
    record_hash = sha256_bytes(
        "\n".join(
            ["TRUCARE-RECORD-v1", audio, transcript_sha, summary_sha, str(len(segments))]
        ).encode("utf-8")
    )
    return {
        "audio_sha": audio,
        "transcript_sha": transcript_sha,
        "summary_sha": summary_sha,
        "record_hash": record_hash,
    }


def record_digest(audio_sha: str | None, segments: list[dict], final_summary: dict) -> str:
    return record_parts(audio_sha, segments, final_summary)["record_hash"]


def verify_chain(segments: list[dict]) -> dict:
    """Recompute the chain from GENESIS. Detects edits, deletions and reordering."""
    prev = GENESIS
    expected_seq = 1
    for seg in segments:
        if seg["seq"] != expected_seq:
            return {"intact": False, "broken_at": seg["seq"], "reason": "Segment sequence gap"}
        expected = seg_hash(prev, seg["seq"], seg["t"], seg["speaker"], seg["text"])
        if seg["prev_hash"] != prev:
            return {"intact": False, "broken_at": seg["seq"], "reason": "Previous hash mismatch"}
        if seg["hash"] != expected:
            return {"intact": False, "broken_at": seg["seq"], "reason": "Hash mismatch"}
        prev = seg["hash"]
        expected_seq += 1
    return {"intact": True, "broken_at": None, "reason": None}


def _part_num(path: Path) -> int:
    match = re.search(r"_part(\d+)$", path.stem)
    return int(match.group(1)) if match else 1


def audio_paths(consult_id: str) -> list[Path]:
    # Support both legacy {id}.webm (old append-mode files) and new {id}_partN.webm
    primary = sorted(AUDIO_DIR.glob(f"{consult_id}.*"))
    parts = sorted(AUDIO_DIR.glob(f"{consult_id}_part*.*"), key=_part_num)
    return primary + parts


def audio_path(consult_id: str, part: int = 1) -> Path | None:
    # First try the new naming: {id}_part{N}.ext
    matches = sorted(AUDIO_DIR.glob(f"{consult_id}_part{part}.*"))
    if matches:
        return matches[0]
    # Fall back to legacy naming for part 1: {id}.ext (no _part suffix)
    if part == 1:
        legacy = sorted(AUDIO_DIR.glob(f"{consult_id}.*"))
        if legacy:
            return legacy[0]
    return None


EXTENSIONS = {
    "audio/webm": "webm",
    "audio/ogg": "ogg",
    "audio/mp4": "m4a",
    "audio/mpeg": "mp3",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
}


def extension_for(content_type: str) -> str:
    base = (content_type or "").split(";")[0].strip().lower()
    return EXTENSIONS.get(base, "webm")


# --------------------------------------------------------------------------- #
# Serialisation helpers
# --------------------------------------------------------------------------- #
def row_to_consult(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "patient_id": row["patient_id"],
        "file_no": row["file_no"],
        "patient": row["patient"],
        "doctor": row["doctor"],
        "lang": row["lang"],
        "status": row["status"],
        "consent_at": row["consent_at"],
        "started_at": row["started_at"],
        "ended_at": row["ended_at"],
        "audio_sha": row["audio_sha"],
        "seal": row["seal"],
        "signer": row["signer"],
        "signed_at": row["signed_at"],
        "signature_image": row["signature_image"],
        "reg_no": row["reg_no"],
        "has_audio": len(audio_paths(row["id"])) > 0,
    }


def fetch_segments(conn: sqlite3.Connection, consult_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT seq, t, speaker, lang, text, reviewed_text, prev_hash, hash, confidence "
        "FROM seg WHERE consult_id = ? ORDER BY seq ASC",
        (consult_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def fetch_notes(conn: sqlite3.Connection, consult_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT id, seq, t, note, correction, created_at FROM note WHERE consult_id = ? ORDER BY id ASC",
        (consult_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def fetch_audit(conn: sqlite3.Connection, consult_id: str) -> list[dict]:
    rows = conn.execute(
        'SELECT id, ts, what, field, "old", "new" FROM audit WHERE consult_id = ? ORDER BY id ASC',
        (consult_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def add_audit(conn: sqlite3.Connection, consult_id: str, what: str, field: str, old: Any, new: Any) -> None:
    conn.execute(
        'INSERT INTO audit (consult_id, ts, what, field, "old", "new") VALUES (?, ?, ?, ?, ?, ?)',
        (consult_id, now_iso(), what, field, "" if old is None else str(old), "" if new is None else str(new)),
    )


def get_consult(conn: sqlite3.Connection, consult_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM consult WHERE id = ?", (consult_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Consultation not found.")
    return row


def patient_history(conn: sqlite3.Connection, patient_id: str | None, exclude_id: str) -> list[dict]:
    """Earlier consultations for the same patient identity, newest visit first."""
    if not patient_id:
        return []
    rows = conn.execute(
        "SELECT * FROM consult WHERE patient_id = ? AND id != ? "
        "ORDER BY COALESCE(ended_at, started_at) DESC",
        (patient_id, exclude_id),
    ).fetchall()
    history = []
    for row in rows:
        draft = json.loads(row["draft_json"]) if row["draft_json"] else None
        saved = json.loads(row["summary_json"]) if row["summary_json"] else None
        summary = (final_summary_from(draft, saved).get("summary") or {}).get("value") or ""
        history.append(
            {
                "id": row["id"],
                "patient": row["patient"],
                "doctor": row["signer"] or row["doctor"],
                "status": row["status"],
                "started_at": row["started_at"],
                "ended_at": row["ended_at"],
                "signed_at": row["signed_at"],
                "summary": summary.strip(),
            }
        )
    return history


def detail_payload(conn: sqlite3.Connection, consult_id: str) -> dict:
    row = get_consult(conn, consult_id)
    consult = row_to_consult(row)
    if not consult["file_no"] and row["patient_id"]:
        # Older visits predate file numbers; show the patient's current number.
        prow = conn.execute(
            "SELECT file_no FROM patient WHERE id = ?", (row["patient_id"],)
        ).fetchone()
        if prow and prow["file_no"]:
            consult["file_no"] = prow["file_no"]
    segs = fetch_segments(conn, consult_id)
    draft = json.loads(row["draft_json"]) if row["draft_json"] else None
    summary = json.loads(row["summary_json"]) if row["summary_json"] else None
    final_summary = final_summary_from(draft, summary)
    clips = audio_paths(consult_id)
    consult["audio_bytes"] = sum(p.stat().st_size for p in clips)
    consult["audio_parts"] = [
        {
            "part": _part_num(p),
            "bytes": p.stat().st_size,
            "url": f"/api/consultations/{consult_id}/audio?part={_part_num(p)}",
        }
        for p in clips
    ]
    # Recompute the same three hashes the signing step sealed, including a
    # visit that was ended with no transcript lines.
    parts = record_parts(row["audio_sha"] or sha256_bytes(b""), segs, final_summary) if row["ended_at"] else None
    consult["hashes"] = parts
    consult["record_hash"] = parts["record_hash"] if parts else None
    consult["record_hash_stored"] = row["record_hash"]
    consult["record_hash_ok"] = (
        None if not row["record_hash"] or not parts else parts["record_hash"] == row["record_hash"]
    )
    return {
        "consult": consult,
        "segments": segs,
        "notes": fetch_notes(conn, consult_id),
        "audit": fetch_audit(conn, consult_id),
        "chain": verify_chain(segs),
        "history": patient_history(conn, row["patient_id"], consult_id),
        "draft": draft,
        "summary": summary,
        "final_summary": final_summary,
        "field_labels": FIELD_LABELS,
        "field_order": SUMMARY_FIELDS,
    }


def require_status(row: sqlite3.Row, allowed: tuple[str, ...], action: str) -> None:
    if row["status"] in allowed:
        return
    readable = {"RECORDING": "recording", "IN_REVIEW": "in review", "SIGNED": "signed and locked"}
    raise HTTPException(
        status_code=409,
        detail=(
            f"Cannot {action}: the record is {readable.get(row['status'], row['status'])}. "
            "A signed record can only be changed through an addendum."
        ),
    )


# --------------------------------------------------------------------------- #
# Request models
# --------------------------------------------------------------------------- #
class ConsultIn(BaseModel):
    patient: str = Field(default="", max_length=120)
    file_no: str | None = Field(default=None, max_length=40)
    patient_id: str | None = Field(default=None, max_length=64)
    doctor: str = Field(default="Dr. Isaac", min_length=1, max_length=120)
    lang: str = Field(default="English", min_length=1, max_length=40)

    @field_validator("doctor", "lang")
    @classmethod
    def not_blank(cls, value: str) -> str:
        cleaned = re.sub(r"\s+", " ", value).strip()
        if not cleaned:
            raise ValueError("must not be empty")
        return cleaned

    @field_validator("patient")
    @classmethod
    def clean_patient(cls, value: str) -> str:
        return re.sub(r"\s+", " ", value or "").strip()

    @field_validator("file_no")
    @classmethod
    def clean_file_no(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = re.sub(r"\s+", " ", value).strip()
        return cleaned or None


class PatientLinkIn(BaseModel):
    patient_id: str = Field(min_length=1, max_length=64)


class SegmentIn(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    speaker: str = "Doctor"
    lang: str | None = None
    t: float | None = None
    confidence: float | None = None

    @field_validator("text")
    @classmethod
    def clean_text(cls, value: str) -> str:
        cleaned = re.sub(r"[ \t]+", " ", value).strip()
        if not cleaned:
            raise ValueError("Transcript line cannot be empty.")
        return cleaned


class SegmentEditIn(BaseModel):
    reviewed_text: str = Field(min_length=1, max_length=4000)


class NoteIn(BaseModel):
    """A correction note explains a bad transcription and records the fix."""

    note: str = Field(min_length=1, max_length=2000)
    correction: str | None = Field(default=None, max_length=4000)
    seq: int | None = None
    t: float | None = None

    @field_validator("note")
    @classmethod
    def clean_note(cls, value: str) -> str:
        cleaned = re.sub(r"[ \t]+", " ", value).strip()
        if not cleaned:
            raise ValueError("Say why the transcription was wrong.")
        return cleaned

    @field_validator("correction")
    @classmethod
    def clean_correction(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = re.sub(r"[ \t]+", " ", value).strip()
        return cleaned or None


class SummaryIn(BaseModel):
    summary: str = Field(default="", max_length=8000)


class SignIn(BaseModel):
    signer: str = Field(min_length=1, max_length=120)
    doctor_reg_no: str = Field(min_length=1, max_length=40)


# --------------------------------------------------------------------------- #
# App
# --------------------------------------------------------------------------- #
app = FastAPI(title="ConsultTrail", version="1.0.0", docs_url="/api/docs", redoc_url=None)
init_db()
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.exception_handler(RequestValidationError)
async def validation_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    messages = []
    for err in exc.errors():
        loc = ".".join(str(p) for p in err.get("loc", []) if p not in ("body", "query", "path"))
        messages.append(f"{loc}: {err.get('msg', 'invalid value')}" if loc else err.get("msg", "invalid value"))
    return JSONResponse(status_code=422, content={"detail": "; ".join(messages) or "Invalid request."})


@app.get("/", response_class=HTMLResponse)
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html", media_type="text/html")


@app.get("/api/status")
def status() -> dict:
    payload = provider_status()
    payload.update(summary_status())
    payload.update(
        {
            "languages": ALLOWED_LANGS,
            "speakers": list(SPEAKERS),
            "statuses": ["RECORDING", "IN_REVIEW", "SIGNED"],
        }
    )
    return payload


@app.get("/api/consultations")
def list_consultations() -> dict:
    with db() as conn:
        rows = conn.execute("SELECT * FROM consult ORDER BY started_at DESC").fetchall()
        items = []
        for row in rows:
            segs = fetch_segments(conn, row["id"])
            item = row_to_consult(row)
            item["segment_count"] = len(segs)
            item["chain_intact"] = verify_chain(segs)["intact"]
            items.append(item)
        return {"consultations": items}


@app.post("/api/consultations", status_code=201)
def create_consultation(payload: ConsultIn) -> dict:
    if payload.lang not in ALLOWED_LANGS:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported language. Choose one of: {', '.join(ALLOWED_LANGS)}.",
        )
    if not payload.patient_id and not payload.patient:
        raise HTTPException(
            status_code=400,
            detail="Enter the patient name or choose an existing patient.",
        )

    consult_id = uuid.uuid4().hex
    stamp = now_iso()
    with db() as conn:
        if payload.patient_id:
            prow = conn.execute(
                "SELECT id, name, file_no FROM patient WHERE id = ?", (payload.patient_id,)
            ).fetchone()
            if not prow:
                raise HTTPException(
                    status_code=404, detail="That patient record no longer exists."
                )
            patient_id, patient_name, file_no = prow["id"], prow["name"], prow["file_no"]
            if payload.file_no and not file_no:
                # The first visit that carries a file number for an existing
                # patient adopts it, so later visits find them by number.
                taken = conn.execute(
                    "SELECT 1 FROM patient WHERE lower(trim(file_no)) = lower(trim(?)) AND id != ?",
                    (payload.file_no, patient_id),
                ).fetchone()
                if not taken:
                    file_no = payload.file_no
                    conn.execute(
                        "UPDATE patient SET file_no = ? WHERE id = ?", (file_no, patient_id)
                    )
        elif payload.file_no:
            prow = conn.execute(
                "SELECT id, name, file_no FROM patient WHERE lower(trim(file_no)) = lower(trim(?))",
                (payload.file_no,),
            ).fetchone()
            if prow:
                # A returning patient is recognised by file number, so the new
                # visit joins that patient's earlier history.
                patient_id, patient_name, file_no = prow["id"], prow["name"], prow["file_no"]
            else:
                patient_id, patient_name, file_no = uuid.uuid4().hex, payload.patient, payload.file_no
                conn.execute(
                    "INSERT INTO patient (id, name, file_no, created_at) VALUES (?, ?, ?, ?)",
                    (patient_id, patient_name, file_no, stamp),
                )
        else:
            # No file number and no chosen patient: the typed name starts a new
            # identity, so two people with the same name never share a history.
            patient_id, patient_name, file_no = uuid.uuid4().hex, payload.patient, None
            conn.execute(
                "INSERT INTO patient (id, name, file_no, created_at) VALUES (?, ?, NULL, ?)",
                (patient_id, patient_name, stamp),
            )
        conn.execute(
            "INSERT INTO consult (id, patient_id, file_no, patient, doctor, lang, status, consent_at, started_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 'RECORDING', '', ?)",
            (consult_id, patient_id, file_no, patient_name, payload.doctor, payload.lang, stamp),
        )
        add_audit(conn, consult_id, "Consultation started", "status", "", "RECORDING")
        return detail_payload(conn, consult_id)


@app.get("/api/patients")
def list_patients() -> dict:
    with db() as conn:
        rows = conn.execute(
            "SELECT p.id, p.name, p.file_no, p.created_at, COUNT(c.id) AS visits, "
            "MAX(COALESCE(c.ended_at, c.started_at)) AS last_visit "
            "FROM patient p LEFT JOIN consult c ON c.patient_id = p.id "
            "GROUP BY p.id ORDER BY lower(p.name)"
        ).fetchall()
    return {"patients": [dict(row) for row in rows]}


@app.post("/api/consultations/{consult_id}/patient")
def link_consultation_patient(consult_id: str, payload: PatientLinkIn) -> dict:
    """Attach this (unsigned) visit to an existing patient identity."""
    with db() as conn:
        row = get_consult(conn, consult_id)
        require_status(row, ("RECORDING", "IN_REVIEW"), "link this visit to another patient")
        prow = conn.execute(
            "SELECT id, name, file_no FROM patient WHERE id = ?", (payload.patient_id,)
        ).fetchone()
        if not prow:
            raise HTTPException(status_code=404, detail="That patient record no longer exists.")
        if prow["id"] == row["patient_id"] and prow["file_no"] == row["file_no"]:
            return detail_payload(conn, consult_id)
        conn.execute(
            "UPDATE consult SET patient_id = ?, patient = ?, file_no = ? WHERE id = ?",
            (prow["id"], prow["name"], prow["file_no"], consult_id),
        )
        if prow["id"] != row["patient_id"]:
            add_audit(
                conn,
                consult_id,
                "Patient identity linked",
                "patient_id",
                row["patient_id"] or "",
                prow["id"],
            )
        if (prow["file_no"] or "") != (row["file_no"] or ""):
            add_audit(
                conn,
                consult_id,
                "File number synced",
                "file_no",
                row["file_no"] or "",
                prow["file_no"] or "",
            )
        return detail_payload(conn, consult_id)


@app.get("/api/consultations/{consult_id}")
def read_consultation(consult_id: str) -> dict:
    with db() as conn:
        return detail_payload(conn, consult_id)


@app.post("/api/consultations/{consult_id}/audio")
async def upload_audio(consult_id: str, request: Request, part: int = 1) -> dict:
    if part < 1:
        raise HTTPException(status_code=400, detail="Audio part number must be 1 or greater.")
    body = await request.body()
    if not body:
        raise HTTPException(status_code=400, detail="Empty audio chunk received.")
    if len(body) > MAX_AUDIO_CHUNK:
        raise HTTPException(status_code=413, detail="Audio chunk too large (limit 8 MB).")

    with db() as conn:
        row = get_consult(conn, consult_id)
        require_status(row, ("RECORDING",), "add audio")

    content_type = request.headers.get("content-type", "audio/webm")
    path = audio_path(consult_id, part)
    if path is None:
        ext = extension_for(content_type)
        filename = f"{consult_id}_part{part}.{ext}"
        path = AUDIO_DIR / filename
    try:
        # Overwrite: the frontend sends one complete, contiguous blob per
        # recording session so the file is always a valid, self-contained audio
        # file.  "wb" replaces any previous partial content for this part.
        with path.open("wb") as fh:
            fh.write(body)
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Could not store audio: {exc}") from exc
    return {"part": part, "stored_bytes": len(body), "total_bytes": path.stat().st_size}


@app.get("/api/consultations/{consult_id}/audio")
def download_audio(consult_id: str, part: int = 1) -> FileResponse:
    with db() as conn:
        get_consult(conn, consult_id)
    path = audio_path(consult_id, part)
    if path is None:
        raise HTTPException(status_code=404, detail="No audio was captured for this consultation.")
    media = {
        "webm": "audio/webm",
        "ogg": "audio/ogg",
        "m4a": "audio/mp4",
        "mp3": "audio/mpeg",
        "wav": "audio/wav",
    }.get(path.suffix.lstrip("."), "application/octet-stream")
    suffix = f"-part{part}" if part > 1 else ""
    return FileResponse(path, media_type=media, filename=f"consultation-{consult_id}{suffix}{path.suffix}")


@app.post("/api/consultations/{consult_id}/segments", status_code=201)
def add_segment(consult_id: str, payload: SegmentIn) -> dict:
    with db() as conn:
        row = get_consult(conn, consult_id)
        require_status(row, ("RECORDING",), "add transcript lines")
        if payload.speaker not in SPEAKERS:
            raise HTTPException(status_code=400, detail="Speaker must be Doctor, Patient or Attendant.")
        lang = payload.lang or row["lang"]
        segs = fetch_segments(conn, consult_id)
        seq = (segs[-1]["seq"] + 1) if segs else 1
        prev_hash = segs[-1]["hash"] if segs else GENESIS
        t = payload.t
        if t is None:
            t = round((segs[-1]["t"] + 0.5) if segs else 0.0, 3)
        t = round(max(0.0, float(t)), 3)
        confidence = payload.confidence
        if confidence is not None:
            confidence = round(max(0.0, min(1.0, float(confidence))), 4)
        digest = seg_hash(prev_hash, seq, t, payload.speaker, payload.text)
        conn.execute(
            "INSERT INTO seg (consult_id, seq, t, speaker, lang, text, reviewed_text, prev_hash, hash, confidence) "
            "VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?, ?)",
            (consult_id, seq, t, payload.speaker, lang, payload.text, prev_hash, digest, confidence),
        )
        add_audit(conn, consult_id, "Transcript line added", f"segment {seq}", "", payload.text)
        return {"segment": fetch_segments(conn, consult_id)[-1], "chain": verify_chain(fetch_segments(conn, consult_id))}


@app.put("/api/consultations/{consult_id}/segments/{seq}")
def edit_segment(consult_id: str, seq: int, payload: SegmentEditIn) -> dict:
    with db() as conn:
        row = get_consult(conn, consult_id)
        require_status(row, ("IN_REVIEW",), "edit the transcript")
        seg = conn.execute(
            "SELECT * FROM seg WHERE consult_id = ? AND seq = ?", (consult_id, seq)
        ).fetchone()
        if seg is None:
            raise HTTPException(status_code=404, detail=f"Transcript line {seq} not found.")
        reviewed = re.sub(r"[ \t]+", " ", payload.reviewed_text).strip()
        if not reviewed:
            raise HTTPException(status_code=400, detail="Reviewed text cannot be empty.")
        old_value = seg["reviewed_text"] if seg["reviewed_text"] else seg["text"]
        conn.execute(
            "UPDATE seg SET reviewed_text = ? WHERE consult_id = ? AND seq = ?",
            (reviewed, consult_id, seq),
        )
        add_audit(conn, consult_id, "Transcript edit (reviewed layer)", f"segment {seq}", old_value, reviewed)
        return detail_payload(conn, consult_id)


@app.post("/api/consultations/{consult_id}/notes", status_code=201)
def add_note(consult_id: str, payload: NoteIn) -> dict:
    with db() as conn:
        row = get_consult(conn, consult_id)
        require_status(row, ("IN_REVIEW",), "add a correction note")
        note_text = payload.note.strip()
        if not note_text:
            raise HTTPException(status_code=400, detail="Correction note cannot be empty.")
        seq = payload.seq
        t = payload.t
        seg = None
        if seq is not None:
            seg = conn.execute(
                "SELECT seq, t, text, reviewed_text FROM seg WHERE consult_id = ? AND seq = ?",
                (consult_id, seq),
            ).fetchone()
            if seg is None:
                raise HTTPException(status_code=404, detail=f"Transcript line {seq} not found.")
            t = seg["t"] if t is None else t
        cursor = conn.execute(
            "INSERT INTO note (consult_id, seq, t, note, correction, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (consult_id, seq, t, note_text, payload.correction, now_iso()),
        )
        note_id = cursor.lastrowid
        audit_value = note_text if not payload.correction else f"{note_text} → {payload.correction}"
        add_audit(conn, consult_id, "Correction note added", f"segment {seq}" if seq else "record", "", audit_value)
        if seg is not None and payload.correction:
            old_value = seg["reviewed_text"] if seg["reviewed_text"] else seg["text"]
            conn.execute(
                "UPDATE seg SET reviewed_text = ? WHERE consult_id = ? AND seq = ?",
                (payload.correction, consult_id, seq),
            )
            add_audit(
                conn,
                consult_id,
                "Transcript edit (reviewed layer)",
                f"segment {seq}",
                old_value,
                payload.correction,
            )
            if row["summary_json"] is None:
                refreshed_draft = generate_draft(fetch_segments(conn, consult_id))
                conn.execute(
                    "UPDATE consult SET draft_json = ? WHERE id = ?",
                    (json.dumps(refreshed_draft, ensure_ascii=False), consult_id),
                )
        note = conn.execute(
            "SELECT id, seq, t, note, correction, created_at FROM note WHERE id = ?", (note_id,)
        ).fetchone()
        return {"note": dict(note)}


@app.post("/api/consultations/{consult_id}/end")
async def end_consultation(consult_id: str) -> dict:
    with db() as conn:
        row = get_consult(conn, consult_id)
        require_status(row, ("RECORDING",), "end the consultation")
        segs = fetch_segments(conn, consult_id)

    clips = audio_paths(consult_id)
    audio_sha = files_sha(clips)
    ended_at = now_iso()

    with db() as conn:
        conn.execute(
            "UPDATE consult SET status = 'IN_REVIEW', ended_at = ?, audio_sha = ? WHERE id = ?",
            (ended_at, audio_sha, consult_id),
        )
        add_audit(conn, consult_id, "Consultation ended", "status", "RECORDING", "IN_REVIEW")
        add_audit(
            conn,
            consult_id,
            "Audio sealed" if clips else "No audio captured",
            "audio_sha",
            "",
            audio_sha,
        )
        add_audit(conn, consult_id, "Raw transcript locked", "chain", "", f"{len(segs)} segments")

    draft = generate_draft(segs)

    with db() as conn:
        conn.execute(
            "UPDATE consult SET draft_json = ? WHERE id = ?",
            (json.dumps(draft, ensure_ascii=False), consult_id),
        )
        add_audit(
            conn,
            consult_id,
            "Draft summary generated",
            "summary",
            "",
            draft.get("provider", "local"),
        )
        return detail_payload(conn, consult_id)


@app.put("/api/consultations/{consult_id}/summary")
def update_summary(consult_id: str, payload: SummaryIn) -> dict:
    with db() as conn:
        row = get_consult(conn, consult_id)
        require_status(row, ("IN_REVIEW",), "edit the summary")
        existing = json.loads(row["summary_json"]) if row["summary_json"] else None
        if existing is None:
            draft = json.loads(row["draft_json"]) if row["draft_json"] else None
            existing = final_summary_from(draft, None)
        new_summary = {}
        for name in SUMMARY_FIELDS:
            value = getattr(payload, name, "")
            old_entry = existing.get(name, {})
            old_value = str(old_entry.get("value", "")) if isinstance(old_entry, dict) else str(old_entry)
            evidence = old_entry.get("evidence", []) if isinstance(old_entry, dict) else []
            new_value = re.sub(r"\s+", " ", value).strip()
            new_summary[name] = {"value": new_value, "evidence": evidence}
            if new_value != old_value:
                add_audit(conn, consult_id, "Summary edited", FIELD_LABELS[name], old_value, new_value)
        conn.execute(
            "UPDATE consult SET summary_json = ? WHERE id = ?",
            (json.dumps(new_summary, ensure_ascii=False), consult_id),
        )
        return detail_payload(conn, consult_id)


@app.post("/api/consultations/{consult_id}/sign")
def sign_consultation(consult_id: str, payload: SignIn) -> dict:
    name = payload.signer.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Type your name before signing.")
    reg_no = payload.doctor_reg_no.strip()
    if not reg_no:
        raise HTTPException(
            status_code=400,
            detail="Enter your medical council registration number before signing.",
        )

    with db() as conn:
        row = get_consult(conn, consult_id)
        require_status(row, ("IN_REVIEW",), "sign the record")
        segs = fetch_segments(conn, consult_id)
        if not row["ended_at"]:
            raise HTTPException(status_code=409, detail="End the consultation before signing.")

        draft = json.loads(row["draft_json"]) if row["draft_json"] else None
        saved = json.loads(row["summary_json"]) if row["summary_json"] else None
        final_summary = final_summary_from(draft, saved)
        last_hash = segs[-1]["hash"] if segs else GENESIS
        audio_sha = row["audio_sha"] or sha256_bytes(b"")
        # No drawn signature: the attestation itself is hashed into the seal.
        attest_sha = sha256_bytes(f"{name}|{reg_no}".encode("utf-8"))
        signed_at = now_iso()
        canonical = json.dumps(final_summary, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        seal_input = "\n".join([canonical, last_hash, audio_sha, attest_sha, name, reg_no, signed_at])
        seal = sha256_bytes(seal_input.encode("utf-8"))
        record_hash = record_digest(audio_sha, segs, final_summary)

        conn.execute(
            "UPDATE consult SET status = 'SIGNED', seal = ?, signer = ?, signed_at = ?, "
            "reg_no = ?, summary_json = ?, record_hash = ? WHERE id = ?",
            (
                seal,
                name,
                signed_at,
                reg_no,
                json.dumps(final_summary, ensure_ascii=False),
                record_hash,
                consult_id,
            ),
        )
        add_audit(conn, consult_id, "Record signed", "status", "IN_REVIEW", "SIGNED")
        add_audit(conn, consult_id, "Doctor registration recorded", "reg_no", "", reg_no)
        add_audit(conn, consult_id, "Seal computed", "seal", "", seal)
        add_audit(
            conn,
            consult_id,
            "Record hash computed (audio + transcript + summary)",
            "record_hash",
            "",
            record_hash,
        )
        return detail_payload(conn, consult_id)


# --------------------------------------------------------------------------- #
# Printable report
# --------------------------------------------------------------------------- #
REPORT_CSS = """
  :root { color-scheme: light; }
  * { box-sizing: border-box; }
  body { margin: 0; background: #eef2ef; color: #17241f;
         font: 15px/1.55 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; }
  .sheet { max-width: 880px; margin: 24px auto; background: #fff; padding: 40px 44px;
           border: 1px solid #cdd8d2; border-radius: 6px; }
  h1, h2 { font-family: Charter, Georgia, "Times New Roman", serif; margin: 0 0 6px; }
  h1 { font-size: 28px; letter-spacing: .01em; }
  h2 { font-size: 18px; margin-top: 28px; padding-bottom: 6px; border-bottom: 1px solid #dbe3df; }
  .eyebrow { text-transform: uppercase; letter-spacing: .16em; font-size: 11px; color: #4a6159; }
  .meta { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 10px 24px;
          margin-top: 18px; }
  .meta div span { display: block; font-size: 11px; text-transform: uppercase; letter-spacing: .1em; color: #5a6d66; }
  .meta div strong { font-weight: 600; }
  .badge { display: inline-block; padding: 3px 10px; border-radius: 999px; font-size: 12px;
           font-weight: 600; letter-spacing: .04em; }
  .badge-ok { background: #e2efe9; color: #0c4f46; }
  .badge-warn { background: #fdf1dc; color: #8a5300; }
  .badge-bad { background: #fbe6e4; color: #9c2018; }
  .fields { display: grid; gap: 16px; margin-top: 14px; }
  .field { border-left: 3px solid #dbe3df; padding-left: 12px; }
  .field .label { font-size: 11px; text-transform: uppercase; letter-spacing: .1em; color: #5a6d66; }
  .field .value { white-space: pre-wrap; }
  .field .evidence { font-size: 12px; color: #5a6d66; }
  table { width: 100%; border-collapse: collapse; font-size: 13.5px; margin-top: 10px; }
  th, td { text-align: left; padding: 7px 8px; border-bottom: 1px solid #e4eae7; vertical-align: top; }
  th { font-size: 11px; text-transform: uppercase; letter-spacing: .09em; color: #52665f; }
  .hash { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 11.5px;
          color: #4d625a; word-break: break-all; }
  .note { background: #fdf6e9; border: 1px solid #ecd7ae; padding: 8px 10px; border-radius: 4px;
          margin-top: 6px; font-size: 13px; }
  .reviewed { color: #0c4f46; }
  .original { color: #77857f; text-decoration: line-through; }
  .sig { display: flex; gap: 32px; align-items: flex-end; flex-wrap: wrap; margin-top: 16px; }
  .seal { margin-top: 16px; background: #0c4f46; color: #eaf3ef; padding: 14px 16px; border-radius: 5px; }
  .seal .hash { color: #cfe6dd; }
  .footer { margin-top: 28px; font-size: 12px; color: #5a6d66; }
  .print-btn { position: fixed; top: 16px; right: 16px; background: #0c4f46; color: #fff;
               border: 0; border-radius: 5px; padding: 10px 16px; font-size: 14px; cursor: pointer; }
  @media print {
    body { background: #fff; }
    .sheet { margin: 0; border: 0; border-radius: 0; padding: 0; max-width: none; }
    .print-btn { display: none; }
    .seal { background: #fff; color: #17241f; border: 1px solid #0c4f46; }
    .seal .hash { color: #17241f; }
  }
"""


def esc(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def short_hash(value: str | None) -> str:
    if not value:
        return "—"
    return f"{value[:10]}…{value[-6:]}"


def render_report(payload: dict) -> str:
    consult = payload["consult"]
    segs = payload["segments"]
    notes = payload["notes"]
    audit = payload["audit"]
    chain = payload["chain"]
    summary = payload["final_summary"]
    signed = consult["status"] == "SIGNED"
    notes_by_seq: dict[int, list[dict]] = {}
    for note in notes:
        if note["seq"] is not None:
            notes_by_seq.setdefault(int(note["seq"]), []).append(note)

    status_label = {"RECORDING": "Recording", "IN_REVIEW": "In review", "SIGNED": "Signed"}.get(
        consult["status"], consult["status"]
    )
    chain_badge = (
        '<span class="badge badge-ok">Transcript chain: intact</span>'
        if chain["intact"]
        else '<span class="badge badge-bad">Transcript chain: BROKEN</span>'
    )

    fields_html = []
    for name in SUMMARY_FIELDS:
        entry = summary.get(name, {"value": "", "evidence": []})
        evidence = entry.get("evidence") or []
        ev_text = f"Evidence: segment{'s' if len(evidence) != 1 else ''} {', '.join(str(e) for e in evidence)}" if evidence else "No supporting segment linked"
        fields_html.append(
            f'<div class="field"><div class="label">{esc(FIELD_LABELS[name])}</div>'
            f'<div class="value">{esc(entry.get("value") or "Not captured")}</div>'
            f'<div class="evidence">{esc(ev_text)}</div></div>'
        )

    rows = []
    for seg in segs:
        reviewed = seg.get("reviewed_text")
        if reviewed:
            text_html = (
                f'<div class="original">{esc(seg["text"])}</div>'
                f'<div class="reviewed">{esc(reviewed)}</div>'
            )
        else:
            text_html = f'<div>{esc(seg["text"])}</div>'
        note_html = ""
        for note in notes_by_seq.get(int(seg["seq"]), []):
            fix = note.get("correction")
            note_html += (
                f'<div class="note"><strong>Why the transcription was wrong:</strong> {esc(note["note"])}'
                + (f'<div><strong>Correction:</strong> {esc(fix)}</div>' if fix else "")
                + f'<div class="hash">{esc(note["created_at"])}</div></div>'
            )
        rows.append(
            "<tr>"
            f'<td>{seg["seq"]}</td>'
            f'<td>{esc(seg["speaker"])}<div class="hash">{float(seg["t"]):.1f}s</div></td>'
            f"<td>{text_html}{note_html}</td>"
            f'<td class="hash">{esc(short_hash(seg["hash"]))}</td>'
            "</tr>"
        )

    audit_rows = "".join(
        "<tr>"
        f'<td>{esc(a["ts"])}</td>'
        f'<td>{esc(a["what"])}</td>'
        f'<td>{esc(a["field"] or "")}</td>'
        f'<td class="hash">{esc((a["old"] or "")[:120])}</td>'
        f'<td class="hash">{esc((a["new"] or "")[:120])}</td>'
        "</tr>"
        for a in audit
    )

    seal_html = ""
    if signed:
        seal_html = (
            '<div class="seal"><div class="eyebrow">Seal (SHA-256)</div>'
            f'<div class="hash">{esc(consult["seal"])}</div></div>'
        )

    record_hashes = consult.get("hashes") or {}
    record_check = (
        "Not stored on this record"
        if not consult.get("record_hash_stored")
        else ("Matches the signed value" if consult.get("record_hash_ok") else "DOES NOT MATCH the signed value")
    )

    audio_note = (
        f'{consult.get("audio_bytes", 0):,} bytes of raw audio retained'
        if consult.get("audio_bytes")
        else "No audio was captured (transcript typed manually)"
    )

    file_no_meta = (
        f'<div><span>File number</span><strong>{esc(consult["file_no"])}</strong></div>'
        if consult.get("file_no")
        else ""
    )

    signed_html = "<p>Not signed.</p>"
    if signed:
        reg_text = f' (Reg. No: {esc(consult["reg_no"])})' if consult.get("reg_no") else ""
        signed_html = (
            '<div class="sig"><div>'
            '<div class="eyebrow">Attested &amp; signed by</div>'
            f'<strong>{esc(consult["signer"])}{reg_text}</strong>'
            f'<div class="hash">{esc(consult["signed_at"])}</div>'
            "</div></div>"
            f"{seal_html}"
        )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Consultation record — {esc(consult["patient"])}</title>
<style>{REPORT_CSS}</style>
</head>
<body>
<button class="print-btn" onclick="window.print()">Print / Save PDF</button>
<main class="sheet">
  <div class="eyebrow">TruCare · Clinical record</div>
  <h1>{esc(consult["patient"])}</h1>
  <div style="margin-top:10px">
    <span class="badge {'badge-ok' if signed else 'badge-warn'}">{esc(status_label)}</span>
    {chain_badge}
  </div>

  <div class="meta">
    {file_no_meta}
    <div><span>Doctor</span><strong>{esc(consult["doctor"])}</strong></div>
    <div><span>Consultation language</span><strong>{esc(consult["lang"])}</strong></div>
    <div><span>Started</span><strong>{esc(consult["started_at"])}</strong></div>
    <div><span>Ended</span><strong>{esc(consult["ended_at"] or "—")}</strong></div>
    <div><span>Record ID</span><strong class="hash">{esc(consult["id"])}</strong></div>
  </div>

  <h2>Summary</h2>
  <div class="fields">{"".join(fields_html)}</div>

  <h2>Transcript</h2>
  <table>
    <thead><tr><th>#</th><th>Speaker / time</th><th>Text</th><th>Hash</th></tr></thead>
    <tbody>{"".join(rows) or '<tr><td colspan="4">No transcript captured.</td></tr>'}</tbody>
  </table>

  <h2>Integrity</h2>
  <table>
    <tbody>
      <tr><th>Transcript chain</th><td>{"Intact — every segment hash matches" if chain["intact"] else f'BROKEN at segment {chain.get("broken_at")} ({esc(chain.get("reason"))})'}</td></tr>
      <tr><th>Last segment hash</th><td class="hash">{esc(segs[-1]["hash"] if segs else "—")}</td></tr>
      <tr><th>Audio SHA-256</th><td class="hash">{esc(record_hashes.get("audio_sha") or "—")}</td></tr>
      <tr><th>Transcript SHA-256 (all lines)</th><td class="hash">{esc(record_hashes.get("transcript_sha") or "—")}</td></tr>
      <tr><th>Summary SHA-256</th><td class="hash">{esc(record_hashes.get("summary_sha") or "—")}</td></tr>
      <tr><th>Record hash (the three combined)</th><td class="hash">{esc(consult.get("record_hash") or "—")}</td></tr>
      <tr><th>Record hash check</th><td>{esc(record_check)}</td></tr>
      <tr><th>Raw audio</th><td>{esc(audio_note)}</td></tr>
    </tbody>
  </table>

  <h2>Doctor signature</h2>
  {signed_html}

  <h2>Audit trail</h2>
  <table>
    <thead><tr><th>When</th><th>Event</th><th>Field</th><th>From</th><th>To</th></tr></thead>
    <tbody>{audit_rows or '<tr><td colspan="5">No audit events.</td></tr>'}</tbody>
  </table>

  <div class="footer">
    Generated by TruCare. This record is tamper-evident: the transcript is hash-chained from
    GENESIS and the seal covers the final summary, the last transcript hash, the audio hash and the
    doctor attestation. Any change to a stored segment breaks verification.
  </div>
</main>
</body>
</html>"""


@app.get("/api/consultations/{consult_id}/report", response_class=HTMLResponse)
def consultation_report(consult_id: str) -> HTMLResponse:
    with db() as conn:
        payload = detail_payload(conn, consult_id)
    return HTMLResponse(render_report(payload))


@app.get("/api/consultations/{consult_id}/integrity")
def consultation_integrity(consult_id: str) -> dict:
    """Machine-readable hashes, so anyone holding the record link can verify it."""
    with db() as conn:
        payload = detail_payload(conn, consult_id)
    consult = payload["consult"]
    return {
        "id": consult["id"],
        "patient": consult["patient"],
        "status": consult["status"],
        "segment_count": len(payload["segments"]),
        "chain": payload["chain"],
        "hashes": consult["hashes"],
        "record_hash_stored": consult["record_hash_stored"],
        "record_hash_ok": consult["record_hash_ok"],
        "seal": consult["seal"],
        "signer": consult["signer"],
        "signed_at": consult["signed_at"],
        "summary": payload["final_summary"]["summary"]["value"],
    }


@app.get("/api/consultations/{consult_id}/bundle")
def consultation_bundle(consult_id: str) -> Response:
    """Insurance verification bundle: one JSON file with every hash and seal."""
    with db() as conn:
        row = get_consult(conn, consult_id)
        if row["status"] != "SIGNED":
            raise HTTPException(
                status_code=409, detail="Sign the record before downloading the bundle."
            )
        payload = detail_payload(conn, consult_id)
    consult = payload["consult"]
    hashes = consult["hashes"] or {}
    bundle = {
        "bundle_format": "trucare/insurance-verification/1",
        "consultation_id": consult["id"],
        "patient": consult["patient"],
        "doctor": consult["signer"] or consult["doctor"],
        "doctor_reg_no": consult["reg_no"],
        "consultation_ended_at": consult["ended_at"],
        "signed_at": consult["signed_at"],
        "status": consult["status"],
        "segment_count": len(payload["segments"]),
        "hashes": {
            "audio_sha256": hashes.get("audio_sha"),
            "transcript_sha256": hashes.get("transcript_sha"),
            "clinical_summary_sha256": hashes.get("summary_sha"),
            "master_bundle_sha256": consult["record_hash"],
            "master_bundle_stored": consult["record_hash_stored"],
            "master_bundle_matches": consult["record_hash_ok"],
            "seal_sha256": consult["seal"],
        },
        "chain": payload["chain"],
        "last_segment_hash": payload["segments"][-1]["hash"] if payload["segments"] else GENESIS,
        "clinical_summary": payload["final_summary"]["summary"]["value"],
        "verification": {
            "compare_audio": "sha256 of GET /api/consultations/{id}/audio",
            "compare_record": "GET /api/consultations/{id}/integrity",
        },
    }
    body = json.dumps(bundle, indent=2, ensure_ascii=False)
    return Response(
        content=body,
        media_type="application/json",
        headers={
            "Content-Disposition": f'attachment; filename="trucare-bundle-{consult_id}.json"',
            "Cache-Control": "no-store",
        },
    )
