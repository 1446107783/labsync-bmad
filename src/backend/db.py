"""SQLite WAL persistence layer with BEGIN IMMEDIATE write transactions and global_seq."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterator, Optional


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_iso(dt: Optional[datetime] = None) -> str:
    value = dt or utc_now()
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc(value: str) -> datetime:
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def hash_password(password: str) -> str:
    return hashlib.sha256(f"labsync-salt::{password}".encode("utf-8")).hexdigest()


class Database:
    """Thread-safe SQLite WAL manager enforcing ADR-001, ADR-002, ADR-003."""

    def __init__(self, db_path: Optional[str] = None) -> None:
        self.db_path = db_path or os.environ.get("LABSYNC_DB_PATH", "labsync.db")
        self._write_lock = threading.RLock()
        self.init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self.db_path,
            timeout=10.0,
            check_same_thread=False,
            isolation_level=None,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    @contextmanager
    def read_conn(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def write_tx(self) -> Iterator[sqlite3.Connection]:
        """Exclusive write transaction using BEGIN IMMEDIATE (RULE-01)."""
        with self._write_lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                yield conn
                if conn.in_transaction:
                    conn.execute("COMMIT;")
            except Exception:
                try:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

    def init_schema(self) -> None:
        with self.write_tx() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta_state (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    global_seq INTEGER NOT NULL DEFAULT 0
                );
                INSERT OR IGNORE INTO meta_state (id, global_seq) VALUES (1, 0);

                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT UNIQUE NOT NULL,
                    display_name TEXT NOT NULL,
                    password_hash TEXT NOT NULL,
                    role TEXT NOT NULL CHECK (role IN ('student', 'admin')),
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS sessions (
                    token TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL REFERENCES users(id),
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS resources (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    category TEXT NOT NULL CHECK (category IN ('GPU', 'EQUIPMENT')),
                    node_host TEXT NOT NULL,
                    spec TEXT NOT NULL,
                    memory_gb INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL CHECK (status IN ('ONLINE', 'MAINTENANCE', 'OFFLINE')) DEFAULT 'ONLINE',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS quota_rules (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    max_concurrent_per_user INTEGER NOT NULL DEFAULT 2,
                    max_duration_hours INTEGER NOT NULL DEFAULT 24,
                    grace_minutes INTEGER NOT NULL DEFAULT 15,
                    night_bonus_slots INTEGER NOT NULL DEFAULT 1,
                    night_start_hour INTEGER NOT NULL DEFAULT 22,
                    night_end_hour INTEGER NOT NULL DEFAULT 8,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS reservations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    resource_id TEXT NOT NULL REFERENCES resources(id),
                    user_id INTEGER NOT NULL REFERENCES users(id),
                    title TEXT NOT NULL,
                    start_time TEXT NOT NULL,
                    end_time TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (
                        status IN ('PENDING', 'ACTIVE', 'RELEASED', 'CANCELLED', 'EXPIRED', 'COMPLETED', 'PREEMPTED')
                    ) DEFAULT 'PENDING',
                    version INTEGER NOT NULL DEFAULT 1,
                    checked_in_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_res_resource_time
                    ON reservations(resource_id, start_time, end_time, status);

                CREATE TABLE IF NOT EXISTS waitlist (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    resource_id TEXT NOT NULL REFERENCES resources(id),
                    user_id INTEGER NOT NULL REFERENCES users(id),
                    title TEXT NOT NULL,
                    start_time TEXT NOT NULL,
                    end_time TEXT NOT NULL,
                    priority INTEGER NOT NULL DEFAULT 1,
                    status TEXT NOT NULL CHECK (status IN ('WAITING', 'PROMOTED', 'CANCELLED')) DEFAULT 'WAITING',
                    promoted_reservation_id INTEGER,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS emergency_requests (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    resource_id TEXT NOT NULL REFERENCES resources(id),
                    requester_id INTEGER NOT NULL REFERENCES users(id),
                    title TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    start_time TEXT NOT NULL,
                    end_time TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('PENDING', 'APPROVED', 'REJECTED')) DEFAULT 'PENDING',
                    reviewed_by INTEGER REFERENCES users(id),
                    created_reservation_id INTEGER,
                    created_at TEXT NOT NULL,
                    reviewed_at TEXT
                );

                CREATE TABLE IF NOT EXISTS idle_board (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    resource_id TEXT NOT NULL REFERENCES resources(id),
                    poster_id INTEGER NOT NULL REFERENCES users(id),
                    note TEXT NOT NULL,
                    available_until TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('OPEN', 'CLAIMED', 'CLOSED')) DEFAULT 'OPEN',
                    claimed_by INTEGER REFERENCES users(id),
                    version INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS audit_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    seq INTEGER NOT NULL,
                    actor_id INTEGER,
                    actor_name TEXT NOT NULL,
                    action TEXT NOT NULL,
                    resource_id TEXT,
                    entity_type TEXT NOT NULL,
                    entity_id TEXT,
                    outcome TEXT NOT NULL,
                    detail_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS event_log (
                    seq INTEGER PRIMARY KEY,
                    event_type TEXT NOT NULL,
                    actor_name TEXT NOT NULL,
                    target_user_id INTEGER,
                    resource_id TEXT,
                    summary TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS idempotency_keys (
                    key TEXT PRIMARY KEY,
                    endpoint TEXT NOT NULL,
                    user_id INTEGER NOT NULL,
                    status_code INTEGER NOT NULL,
                    response_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
            self._seed_if_empty(conn)

    def _seed_if_empty(self, conn: sqlite3.Connection) -> None:
        now = utc_iso()
        user_count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        if user_count == 0:
            demo_users = [
                ("admin", "张教授（管理员）", hash_password("admin123"), "admin", now),
                ("alice", "陈思远", hash_password("123456"), "student", now),
                ("bob", "李明", hash_password("123456"), "student", now),
                ("carol", "王雨桐", hash_password("123456"), "student", now),
                ("dave", "赵子轩", hash_password("123456"), "student", now),
            ]
            conn.executemany(
                "INSERT INTO users (username, display_name, password_hash, role, created_at) VALUES (?, ?, ?, ?, ?)",
                demo_users,
            )

        quota_exists = conn.execute("SELECT COUNT(*) FROM quota_rules").fetchone()[0]
        if quota_exists == 0:
            conn.execute(
                """
                INSERT INTO quota_rules (
                    id, max_concurrent_per_user, max_duration_hours, grace_minutes,
                    night_bonus_slots, night_start_hour, night_end_hour, updated_at
                ) VALUES (1, 2, 24, 15, 1, 22, 8, ?)
                """,
                (now,),
            )

        res_count = conn.execute("SELECT COUNT(*) FROM resources").fetchone()[0]
        if res_count == 0:
            demo_resources = [
                ("gpu-a100-0", "A100-SXM4 #0", "GPU", "node-gpu-01", "NVIDIA A100 80GB · NVLink", 80, "ONLINE", now),
                ("gpu-a100-1", "A100-SXM4 #1", "GPU", "node-gpu-01", "NVIDIA A100 80GB · NVLink", 80, "ONLINE", now),
                ("gpu-4090-0", "RTX 4090 #0", "GPU", "node-gpu-02", "NVIDIA RTX 4090 24GB", 24, "ONLINE", now),
                ("gpu-4090-1", "RTX 4090 #1", "GPU", "node-gpu-02", "NVIDIA RTX 4090 24GB", 24, "ONLINE", now),
                ("inst-osc-01", "Keysight 高速示波器", "EQUIPMENT", "B302-Lab", "DSOX6004A 6GHz 4通道", 0, "ONLINE", now),
                ("inst-sem-01", "场发射扫描电镜", "EQUIPMENT", "A105-Cleanroom", "ZEISS GeminiSEM 300", 0, "ONLINE", now),
            ]
            conn.executemany(
                """
                INSERT INTO resources (id, name, category, node_host, spec, memory_gb, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                demo_resources,
            )

        rsv_count = conn.execute("SELECT COUNT(*) FROM reservations").fetchone()[0]
        if rsv_count == 0:
            alice_id = conn.execute("SELECT id FROM users WHERE username='alice'").fetchone()[0]
            bob_id = conn.execute("SELECT id FROM users WHERE username='bob'").fetchone()[0]
            base = utc_now().replace(minute=0, second=0, microsecond=0)
            s1_start = utc_iso(base)
            s1_end = utc_iso(base + timedelta(hours=3))
            s2_start = utc_iso(base + timedelta(hours=1))
            s2_end = utc_iso(base + timedelta(hours=4))
            conn.execute(
                """
                INSERT INTO reservations (resource_id, user_id, title, start_time, end_time, status, version, checked_in_at, created_at, updated_at)
                VALUES ('gpu-a100-0', ?, 'LLM LoRA 微调实验', ?, ?, 'ACTIVE', 1, ?, ?, ?)
                """,
                (alice_id, s1_start, s1_end, now, now, now),
            )
            conn.execute(
                """
                INSERT INTO reservations (resource_id, user_id, title, start_time, end_time, status, version, checked_in_at, created_at, updated_at)
                VALUES ('gpu-4090-0', ?, 'Diffusion 采样基准测试', ?, ?, 'PENDING', 1, NULL, ?, ?)
                """,
                (bob_id, s2_start, s2_end, now, now),
            )
            conn.execute(
                """
                INSERT INTO idle_board (resource_id, poster_id, note, available_until, status, version, created_at, updated_at)
                VALUES ('gpu-4090-1', ?, '当前批次已跑完，未来 2 小时空闲可临时借用', ?, 'OPEN', 1, ?, ?)
                """,
                (alice_id, utc_iso(base + timedelta(hours=2)), now, now),
            )
            seq = bump_global_seq(conn)
            record_event(
                conn,
                seq=seq,
                event_type="SYSTEM_SEEDED",
                actor_name="System",
                target_user_id=None,
                resource_id=None,
                summary="LabSync 初始化演示资源池与排班快照",
                payload={"seeded": True},
            )


def get_global_seq(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT global_seq FROM meta_state WHERE id = 1").fetchone()
    return int(row["global_seq"]) if row else 0


def bump_global_seq(conn: sqlite3.Connection) -> int:
    """Atomically increment global_seq inside active write transaction (RULE-03)."""
    conn.execute("UPDATE meta_state SET global_seq = global_seq + 1 WHERE id = 1")
    return get_global_seq(conn)


def record_audit(
    conn: sqlite3.Connection,
    *,
    seq: int,
    actor_id: Optional[int],
    actor_name: str,
    action: str,
    resource_id: Optional[str],
    entity_type: str,
    entity_id: Optional[str],
    outcome: str,
    detail: Dict[str, Any],
) -> None:
    """Append-only audit trail writer (RULE-08)."""
    conn.execute(
        """
        INSERT INTO audit_logs (
            seq, actor_id, actor_name, action, resource_id, entity_type, entity_id, outcome, detail_json, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            seq,
            actor_id,
            actor_name,
            action,
            resource_id,
            entity_type,
            str(entity_id) if entity_id is not None else None,
            outcome,
            json.dumps(detail, ensure_ascii=False),
            utc_iso(),
        ),
    )


def record_event(
    conn: sqlite3.Connection,
    *,
    seq: int,
    event_type: str,
    actor_name: str,
    target_user_id: Optional[int],
    resource_id: Optional[str],
    summary: str,
    payload: Dict[str, Any],
) -> Dict[str, Any]:
    created_at = utc_iso()
    conn.execute(
        """
        INSERT INTO event_log (seq, event_type, actor_name, target_user_id, resource_id, summary, payload_json, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            seq,
            event_type,
            actor_name,
            target_user_id,
            resource_id,
            summary,
            json.dumps(payload, ensure_ascii=False),
            created_at,
        ),
    )
    return {
        "seq": seq,
        "event_type": event_type,
        "actor_name": actor_name,
        "target_user_id": target_user_id,
        "resource_id": resource_id,
        "summary": summary,
        "payload": payload,
        "timestamp": created_at,
    }
