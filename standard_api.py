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


# ---------------------------------------------------------------------------
# Contributions from uploads. The published snapshot stays immutable; the board
# merges these rows at read time so newly uploaded datasets and evaluations are
# visible without rebuilding or republishing it.

CORRECT_VERDICTS = {'正确', '通过', 'correct', 'pass', 'passed', 'true', 'exact_match'}


def _uploaded_question(payload):
    question = payload.get('question') or {}
    raw = question.get('raw_data') if isinstance(question.get('raw_data'), dict) else {}
    prompt = raw.get('prompt') or raw.get('question') or ''
    title = raw.get('title') or raw.get('question') or prompt
    title = ' '.join(str(title).split())
    if len(title) > 120:
        title = title[:117] + '…'
    category = raw.get('category') or raw.get('subject') or raw.get('type') or None
    assets = raw.get('assets') if isinstance(raw.get('assets'), list) else []
    return {
        'dataset_id': question.get('dataset_id'),
        'qid': question.get('question_id'),
        'title': title or None,
        'prompt': prompt or None,
        'reference': raw.get('reference_answer'),
        'solution': raw.get('reference_solution'),
        'assets': assets,
        'category': category,
        'review_criteria': raw.get('review_criteria'),
    }


def _uploaded_answer(payload):
    response = payload.get('response') or {}
    Judgment = payload.get('judgment') or {}
    score = Judgment.get('score')
    if isinstance(score, (dict, list)):
        score = json.dumps(score, ensure_ascii=False)
    elif score is not None:
        score = str(score)
    evaluator = Judgment.get('evaluator') or {}
    basis = Judgment.get('basis')
    if Judgment.get('extracted_answer') is not None:
        basis = (basis or '') + '\n抽取答案 ' + str(Judgment['extracted_answer'])
    if evaluator:
        basis = (basis or '') + '\n评判方式 ' + json.dumps(evaluator, ensure_ascii=False, sort_keys=True)
    return {
        'model': (payload.get('model') or {}).get('model_id'),
        'answer': response.get('content'),
        'reasoning': response.get('reasoning'),
        'verdict': Judgment.get('verdict'),
        'score': score,
        'basis': basis,
        'version': '上传结果 · ' + str(payload.get('received_at') or '')[:10],
    }


def contributions(path):
    """Return merged uploads grouped for the read-only board endpoints.
    Results are cached by the store's size and mtime; callers pass the path."""
    key = (path.stat().st_mtime_ns, path.stat().st_size)
    cached = _CONTRIBUTION_CACHE.get(path)
    if cached and cached[0] == key:
        return cached[1]
    db = init_db(path)
    datasets, models, questions, answers = {}, set(), {}, {}
    counts = {}
    try:
        rows = db.execute('SELECT payload_json FROM evaluation_submissions ORDER BY received_at, submission_id').fetchall()
    finally:
        db.close()
    for row in rows:
        payload = json.loads(row['payload_json'])
        question = _uploaded_question(payload)
        ds, qid = question['dataset_id'], question['qid']
        model = (payload.get('model') or {}).get('model_id')
        if not ds or not qid or not model:
            continue
        datasets.setdefault(ds, {'id': ds, 'name': ds, 'metric': '上传评测结果（按题统计）',
                                 'description': '由标准化上传接口接收的评测结果。', 'n': 0})
        models.add(model)
        counts.setdefault(ds, set()).add(qid)
        questions.setdefault((ds, qid), question)
        answers[(ds, qid, model)] = _uploaded_answer(payload)
    aggregates = {}
    for ds, ids in counts.items():
        datasets[ds]['n'] = len(ids)
        by_model = {}
        for (d, qid, model), answer in answers.items():
            if d == ds:
                by_model.setdefault(model, []).append(answer)
        for model, items in by_model.items():
            values = []
            for item in items:
                try:
                    values.append(float(item['score']))
                except (TypeError, ValueError):
                    pass
            total = len(items)
            numeric = len(values) == total and total > 0
            binary = numeric and all(v in (0.0, 1.0) for v in values)
            if numeric and binary:
                correct = int(sum(values))
                primary = f'正确 {correct}/{total}（{correct / total:.2%}）'
                secondary = f'上传结果 · {total} 题'
                sort_value = correct / total
            elif numeric:
                average = sum(values) / len(values)
                primary = f'平均得分 {average:.4f}（{total} 题）'
                secondary = f'上传结果 · {total} 题'
                sort_value = average
            else:
                primary = f'已上传 {total} 题'
                secondary = '部分记录未提供数值分数'
                sort_value = None
            aggregates[(ds, model)] = {'dataset': ds, 'model': model, 'primary': primary,
                                       'secondary': secondary, 'sort_value': sort_value,
                                       'version': '上传结果 · 合并读取'}
    result = {'datasets': datasets, 'models': models, 'questions': questions,
              'answers': answers, 'scores': aggregates}
    _CONTRIBUTION_CACHE[path] = (key, result)
    return result


_CONTRIBUTION_CACHE = {}
