from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


class RunStore:
    def __init__(self, directory: Path):
        self.directory = directory.resolve()
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = self.directory / "runs.sqlite3"
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("""CREATE TABLE IF NOT EXISTS runs (
                id TEXT PRIMARY KEY, delivery TEXT UNIQUE NOT NULL,
                project INTEGER NOT NULL, iid INTEGER NOT NULL, payload TEXT NOT NULL,
                status TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                note_id INTEGER, cancelled INTEGER NOT NULL DEFAULT 0,
                stages TEXT NOT NULL DEFAULT '[]', report TEXT, error TEXT
            )""")

    @contextmanager
    def connect(self):
        conn = sqlite3.connect(self.db, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def enqueue(self, payload: dict, capacity: int = 50) -> tuple[dict, bool]:
        project = int(payload["project"]["id"])
        attrs = payload["object_attributes"]
        iid = int(
            (payload.get("merge_request") or {}).get("iid") or attrs.get("noteable_iid")
        )
        if min(project, iid, int(attrs["id"])) <= 0:
            raise ValueError("Project, MR and note IDs must be positive")
        note = str(attrs.get("note") or "")
        if len(note) > 20_000:
            raise ValueError("Review request is too long")
        delivery = hashlib.sha256(
            f"{project}:{iid}:{attrs['id']}:{note}".encode()
        ).hexdigest()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT * FROM runs WHERE delivery=?", (delivery,)
            ).fetchone()
            if existing:
                return self.decode(existing), False
            count = conn.execute(
                "SELECT count(*) FROM runs WHERE status IN ('queued', 'running', 'publishing')"
            ).fetchone()[0]
            if count >= capacity:
                raise OverflowError("Review queue is full; retry later")
            run_id = uuid.uuid4().hex
            timestamp = now()
            conn.execute(
                "INSERT INTO runs (id,delivery,project,iid,payload,status,created_at,updated_at) VALUES (?,?,?,?,?,'queued',?,?)",
                (
                    run_id,
                    delivery,
                    project,
                    iid,
                    json.dumps(payload),
                    timestamp,
                    timestamp,
                ),
            )
        return self.get(run_id), True

    @staticmethod
    def decode(row):
        result = dict(row)
        for field in ("payload", "stages", "report"):
            if result[field] is not None:
                result[field] = json.loads(result[field])
        return result

    def get(self, run_id):
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
            return self.decode(row) if row else None

    def list(self, limit=50):
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM runs ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
            return [
                {
                    k: v
                    for k, v in self.decode(row).items()
                    if k not in {"payload", "delivery", "report"}
                }
                for row in rows
            ]

    def update(self, run_id, **values):
        allowed = {"status", "note_id", "stages", "report", "error"}
        if not values or set(values) - allowed:
            raise ValueError("Invalid run update")
        values["updated_at"] = now()
        for key in ("stages", "report"):
            if key in values:
                values[key] = json.dumps(values[key])
        with self.connect() as conn:
            conn.execute(
                f"UPDATE runs SET {', '.join(k + '=?' for k in values)} WHERE id=?",
                (*values.values(), run_id),
            )

    def claim(self):
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM runs WHERE status='queued' AND cancelled=0 ORDER BY created_at LIMIT 1"
            ).fetchone()
            if not row:
                return None
            conn.execute(
                "UPDATE runs SET status='running',updated_at=? WHERE id=?",
                (now(), row["id"]),
            )
            return self.decode(row)

    def cancel(self, run_id):
        with self.connect() as conn:
            conn.execute(
                "UPDATE runs SET cancelled=1, status=CASE WHEN status='queued' THEN 'cancelled' ELSE status END, updated_at=? WHERE id=? AND status IN ('queued','running','publishing')",
                (now(), run_id),
            )

    def recover(self):
        with self.connect() as conn:
            conn.execute(
                "UPDATE runs SET status='interrupted', error='Service stopped during this run; issue a new /review request.', updated_at=? WHERE status IN ('running','publishing')",
                (now(),),
            )
