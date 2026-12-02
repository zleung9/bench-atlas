"""Standardized Bench Atlas evaluation upload and query API."""
from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
from datetime import datetime, timezone
from typing import Any

SCHEMA = """
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS evaluation_submissions (
    submission_id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    dataset_id TEXT NOT NULL,
    question_id TEXT NOT NULL,
    model_id TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    received_at TEXT NOT NULL,
    uploader_id TEXT
);
CREATE INDEX IF NOT EXISTS evaluation_question ON evaluation_submissions(dataset_id, question_id);
CREATE INDEX IF NOT EXISTS evaluation_model ON evaluation_submissions(dataset_id, model_id);
"""

MAX_BODY = 10 * 1024 * 1024
REQUIRED_TOP = ("schema_version", "question", "model", "request", "response", "judgment")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def init_db(path: str) -> sqlite3.Connection:
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    db.commit()
    return db


def _string(obj: Any, name: str, *, required: bool = True) -> str | None:
    value = obj.get(name) if isinstance(obj, dict) else None
    if required and (not isinstance(value, str) or not value.strip()):
        raise ValueError(f"{name} must be a non-empty string")
    return value.strip() if isinstance(value, str) else None


def validate_payload(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("JSON body must be an object")
    missing = [key for key in REQUIRED_TOP if key not in payload]
    if missing:
        raise ValueError("Missing required fields: " + ", ".join(missing))
    if payload.get("schema_version") != "bench-atlas.eval.v1":
        raise ValueError("schema_version must be bench-atlas.eval.v1")
    question = payload["question"]
    model = payload["model"]
    judgment = payload["judgment"]
    for name, value in (("question", question), ("model", model), ("request", payload["request"]),
                        ("response", payload["response"]), ("judgment", judgment)):
        if not isinstance(value, dict):
            raise ValueError(f"{name} must be an object")
    dataset_id = _string(question, "dataset_id")
    question_id = _string(question, "question_id")
    _string(model, "model_id")
    _string(judgment, "verdict", required=False)
    if "score" in judgment and judgment["score"] is not None and not isinstance(judgment["score"], (int, float, str, dict, list)):
        raise ValueError("judgment.score must be JSON data")
    idem = payload.get("idempotency_key")
    if not isinstance(idem, str) or not 8 <= len(idem) <= 200:
        raise ValueError("idempotency_key must be 8-200 characters")
    payload["question"]["dataset_id"] = dataset_id
    payload["question"]["question_id"] = question_id
    payload["model"]["model_id"] = _string(model, "model_id")
    return payload


def submission_id(payload: dict[str, Any]) -> str:
    digest = hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return "sub_" + digest[:32]


def bearer_token(headers: Any) -> str | None:
    raw = headers.get("Authorization", "")
    scheme, _, token = raw.partition(" ")
    return token.strip() if scheme.lower() == "bearer" and token.strip() else None


def authorized(headers: Any, expected: str | None) -> bool:
    token = bearer_token(headers)
    return bool(expected and token and hmac.compare_digest(token, expected))


def submit(db: sqlite3.Connection, payload: dict[str, Any], uploader_id: str | None = None) -> tuple[dict[str, Any], bool]:
    payload = validate_payload(payload)
    existing = db.execute("SELECT submission_id, payload_json, received_at, uploader_id FROM evaluation_submissions WHERE idempotency_key=?", (payload["idempotency_key"],)).fetchone()
    if existing:
        old = json.loads(existing["payload_json"])
        if old != payload:
            raise ValueError("idempotency_key already exists with different payload")
        return {"submission_id": existing["submission_id"], "status": "already_received", "received_at": existing["received_at"], "uploader_id": existing["uploader_id"]}, False
    sid = submission_id(payload)
    received = utc_now()
    db.execute("INSERT INTO evaluation_submissions VALUES(?,?,?,?,?,?,?,?)", (sid, payload["idempotency_key"], payload["question"]["dataset_id"], payload["question"]["question_id"], payload["model"]["model_id"], json.dumps(payload, ensure_ascii=False, separators=(",", ":")), received, uploader_id))
    db.commit()
    return {"submission_id": sid, "status": "received", "received_at": received, "uploader_id": uploader_id}, True


def _row(row: sqlite3.Row) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    payload["submission_id"] = row["submission_id"]
    payload["received_at"] = row["received_at"]
    if row["uploader_id"]:
        payload["uploader_id"] = row["uploader_id"]
    return payload


def list_submissions(db: sqlite3.Connection, dataset_id: str, question_id: str | None = None, model_id: str | None = None, limit: int = 100, offset: int = 0) -> dict[str, Any]:
    if not isinstance(dataset_id, str) or not dataset_id.strip():
        raise ValueError("dataset is required")
    if not 1 <= limit <= 100:
        raise ValueError("limit must be between 1 and 100")
    if offset < 0:
        raise ValueError("offset must be non-negative")
    where = ["dataset_id=?"]
    args: list[Any] = [dataset_id]
    for column, value in (("question_id", question_id), ("model_id", model_id)):
        if value:
            where.append(column + "=?")
            args.append(value)
    clause = " WHERE " + " AND ".join(where)
    total = db.execute("SELECT count(*) FROM evaluation_submissions" + clause, args).fetchone()[0]
    rows = db.execute("SELECT * FROM evaluation_submissions" + clause + " ORDER BY received_at, submission_id LIMIT ? OFFSET ?", args + [limit, offset]).fetchall()
    return {"items": [_row(row) for row in rows], "pagination": {"limit": limit, "offset": offset, "total": total, "next_offset": offset + len(rows) if offset + len(rows) < total else None}}


def get_submission(db: sqlite3.Connection, submission_id_value: str) -> dict[str, Any]:
    row = db.execute("SELECT * FROM evaluation_submissions WHERE submission_id=?", (submission_id_value,)).fetchone()
    if row is None:
        raise LookupError("evaluation submission not found")
    return _row(row)
