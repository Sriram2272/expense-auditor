"""SQLite persistence: schema, seed data, and the hash-chained audit log.

SQLite keeps deployment to one process and one file. Every write that matters
goes through a transaction, and duplicate receipts are refused by a UNIQUE
index, not only by application code.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY,
    username      TEXT NOT NULL UNIQUE,
    full_name     TEXT NOT NULL,
    role          TEXT NOT NULL CHECK (role IN ('employee','manager','finance','admin')),
    manager_id    INTEGER REFERENCES users(id),
    password_hash TEXT NOT NULL,
    ai_budget_usd REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(id),
    expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS policies (
    id                 INTEGER PRIMARY KEY,
    version            TEXT NOT NULL UNIQUE,
    category_limits    TEXT NOT NULL,     -- JSON {category: max INR per item}
    manager_threshold  REAL NOT NULL,     -- claim total above this needs a manager
    finance_threshold  REAL NOT NULL,     -- claim total above this also needs finance
    monthly_cap        REAL NOT NULL,     -- approved INR per employee per month
    max_age_days       INTEGER NOT NULL,
    receipt_required_above REAL NOT NULL,
    policy_text        TEXT NOT NULL,
    active             INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS claims (
    id               INTEGER PRIMARY KEY,
    employee_id      INTEGER NOT NULL REFERENCES users(id),
    status           TEXT NOT NULL,
    raw_text         TEXT NOT NULL,
    clarifications   TEXT NOT NULL DEFAULT '[]',
    reference_date   TEXT NOT NULL,
    idempotency_key  TEXT,
    extraction       TEXT,
    verification     TEXT,
    comparison       TEXT,
    rule_results     TEXT,
    questions        TEXT,
    workflow         TEXT NOT NULL DEFAULT '[]',
    decision_reason  TEXT,
    total_amount     REAL,
    ai_recommendation TEXT,
    ai_overridden    INTEGER NOT NULL DEFAULT 0,
    injection_flag   INTEGER NOT NULL DEFAULT 0,
    policy_version   TEXT,
    ai_mode          TEXT NOT NULL DEFAULT 'multi',
    rounds           INTEGER NOT NULL DEFAULT 0,
    version          INTEGER NOT NULL DEFAULT 1,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    UNIQUE (employee_id, idempotency_key)
);

CREATE TABLE IF NOT EXISTS claim_items (
    id          INTEGER PRIMARY KEY,
    claim_id    INTEGER NOT NULL REFERENCES claims(id),
    description TEXT NOT NULL,
    amount      REAL NOT NULL,
    currency    TEXT NOT NULL,
    expense_date TEXT NOT NULL,
    category    TEXT NOT NULL,
    vendor      TEXT,
    receipt_id  TEXT,
    fingerprint TEXT NOT NULL,
    receipt_key TEXT,
    active      INTEGER NOT NULL DEFAULT 1
);
-- The database itself refuses a second live copy of the same expense.
CREATE UNIQUE INDEX IF NOT EXISTS claim_items_live_fingerprint
    ON claim_items (fingerprint) WHERE active = 1;
CREATE UNIQUE INDEX IF NOT EXISTS claim_items_live_receipt
    ON claim_items (receipt_key) WHERE active = 1 AND receipt_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS approvals (
    id          INTEGER PRIMARY KEY,
    claim_id    INTEGER NOT NULL REFERENCES claims(id),
    approver_id INTEGER NOT NULL REFERENCES users(id),
    approver_role TEXT NOT NULL,
    decision    TEXT NOT NULL CHECK (decision IN ('approve','reject')),
    comment     TEXT,
    created_at  TEXT NOT NULL,
    UNIQUE (claim_id, approver_role)
);

CREATE TABLE IF NOT EXISTS llm_calls (
    id              INTEGER PRIMARY KEY,
    claim_id        INTEGER,
    user_id         INTEGER,
    task            TEXT NOT NULL,
    provider        TEXT NOT NULL,
    model           TEXT NOT NULL,
    prompt_version  TEXT NOT NULL,
    status          TEXT NOT NULL,      -- ok | error | cached
    input_tokens    INTEGER NOT NULL DEFAULT 0,
    output_tokens   INTEGER NOT NULL DEFAULT 0,
    cost_usd        REAL NOT NULL DEFAULT 0,
    latency_ms      INTEGER NOT NULL DEFAULT 0,
    attempt         INTEGER NOT NULL DEFAULT 1,
    selection_reason TEXT,
    error           TEXT,
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS llm_cache (
    cache_key  TEXT PRIMARY KEY,
    provider   TEXT NOT NULL,
    model      TEXT NOT NULL,
    response   TEXT NOT NULL,
    input_tokens  INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_log (
    id         INTEGER PRIMARY KEY,
    claim_id   INTEGER,
    actor_id   INTEGER,
    stage      TEXT NOT NULL,
    event      TEXT NOT NULL,
    detail     TEXT NOT NULL,
    created_at TEXT NOT NULL,
    prev_hash  TEXT NOT NULL,
    hash       TEXT NOT NULL
);
-- The audit log is append-only: no UPDATE, no DELETE.
CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;
"""

POLICY_TEXT = """Acme Corp Travel & Expense Policy v2026.1 (INR)
1. Meals (own meals while travelling): up to INR 2,000 per item.
2. Client entertainment (meals or events with clients): up to INR 5,000 per item.
3. Local travel (cab, auto, metro, fuel, parking, train): up to INR 5,000 per item.
4. Lodging: up to INR 6,000 per night.
5. Office supplies: up to INR 3,000 per item.
6. Training and certification: up to INR 15,000 per item.
7. Anything else: up to INR 1,000 per item.
8. Expenses must be in INR, dated, not in the future, and no older than 90 days.
9. A receipt number is required for any item above INR 2,000.
10. A claim whose total exceeds INR 10,000 needs the manager's approval;
    above INR 50,000 it also needs Finance.
11. Approved claims may not exceed INR 25,000 per employee per calendar month.
12. The same expense may never be claimed twice.
"""

DEFAULT_LIMITS = {
    "meals": 2000, "client_entertainment": 5000, "travel": 5000, "lodging": 6000,
    "office_supplies": 3000, "training": 15000, "other": 1000,
}

_lock = threading.RLock()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Database:
    """A thin wrapper giving one connection per call and serialised writes."""

    def __init__(self, path: str):
        self.path = path
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self._memory_conn = sqlite3.connect(path, check_same_thread=False) if path == ":memory:" else None

    def _connect(self) -> sqlite3.Connection:
        if self._memory_conn is not None:
            conn = self._memory_conn
        else:
            conn = sqlite3.connect(self.path, timeout=10, check_same_thread=False)
            conn.execute("PRAGMA journal_mode=WAL")
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """A write transaction: commit on success, roll back on any error."""
        with _lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                if self._memory_conn is None:
                    conn.close()

    def query(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        with _lock:
            conn = self._connect()
            try:
                return [dict(r) for r in conn.execute(sql, params).fetchall()]
            finally:
                if self._memory_conn is None:
                    conn.close()

    def one(self, sql: str, params: tuple = ()) -> dict[str, Any] | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def init(self, demo_password: str) -> None:
        from .auth import hash_password  # local import: avoids a cycle

        with _lock:
            conn = self._connect()
            try:
                conn.executescript(SCHEMA)
                cols = {r[1] for r in conn.execute("PRAGMA table_info(claims)")}
                if "ai_mode" not in cols:  # a database made before the AI mode existed
                    conn.execute("ALTER TABLE claims ADD COLUMN ai_mode TEXT NOT NULL DEFAULT 'multi'")
                conn.commit()
            finally:
                if self._memory_conn is None:
                    conn.close()
        with self.tx() as c:
            if c.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0:
                pw = hash_password(demo_password)
                seed = [
                    (1, "admin", "Platform Admin", "admin", None, 2.00),
                    (2, "ravi", "Ravi Kumar (Manager)", "manager", None, 0.50),
                    (3, "meera", "Meera Iyer (Finance)", "finance", None, 0.50),
                    (4, "asha", "Asha Reddy", "employee", 2, 1.00),
                    (5, "vikram", "Vikram Singh", "employee", 2, 1.00),
                    (6, "tiny", "Budget Test User", "employee", 2, 0.0002),
                ]
                c.executemany(
                    "INSERT INTO users (id, username, full_name, role, manager_id, password_hash, ai_budget_usd)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?)",
                    [(i, u, n, r, m, pw, b) for i, u, n, r, m, b in seed],
                )
            if c.execute("SELECT COUNT(*) FROM policies").fetchone()[0] == 0:
                c.execute(
                    "INSERT INTO policies (version, category_limits, manager_threshold, finance_threshold,"
                    " monthly_cap, max_age_days, receipt_required_above, policy_text)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    ("2026.1", json.dumps(DEFAULT_LIMITS), 10000, 50000, 25000, 90, 2000, POLICY_TEXT),
                )

    def active_policy(self) -> dict[str, Any]:
        row = self.one("SELECT * FROM policies WHERE active = 1 ORDER BY id DESC LIMIT 1")
        assert row is not None, "db: no active policy"
        row["category_limits"] = json.loads(row["category_limits"])
        return row


def audit(conn: sqlite3.Connection, *, claim_id: int | None, actor_id: int | None,
          stage: str, event: str, detail: dict[str, Any] | None = None) -> None:
    """Append one hash-chained audit row inside the caller's transaction."""
    prev = conn.execute("SELECT hash FROM audit_log ORDER BY id DESC LIMIT 1").fetchone()
    prev_hash = prev[0] if prev else "0" * 64
    created = now_iso()
    body = json.dumps(detail or {}, sort_keys=True, default=str)
    digest = hashlib.sha256(
        "|".join([prev_hash, str(claim_id), str(actor_id), stage, event, body, created]).encode()
    ).hexdigest()
    conn.execute(
        "INSERT INTO audit_log (claim_id, actor_id, stage, event, detail, created_at, prev_hash, hash)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (claim_id, actor_id, stage, event, body, created, prev_hash, digest),
    )


def verify_audit_chain(db: Database) -> dict[str, Any]:
    """Recompute every hash; report the first row that does not link."""
    prev_hash = "0" * 64
    rows = db.query("SELECT * FROM audit_log ORDER BY id")
    for r in rows:
        digest = hashlib.sha256(
            "|".join([prev_hash, str(r["claim_id"]), str(r["actor_id"]), r["stage"], r["event"],
                      r["detail"], r["created_at"]]).encode()
        ).hexdigest()
        if r["prev_hash"] != prev_hash or r["hash"] != digest:
            return {"intact": False, "broken_at": r["id"], "rows": len(rows)}
        prev_hash = r["hash"]
    return {"intact": True, "rows": len(rows)}
