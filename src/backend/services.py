"""Core concurrency, optimistic locking, scheduling, sync snapshot, and analytics services."""

from __future__ import annotations

import csv
import io
import json
import sqlite3
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from fastapi import HTTPException

from .db import (
    Database,
    bump_global_seq,
    get_global_seq,
    parse_utc,
    record_audit,
    record_event,
    utc_iso,
    utc_now,
)

ACTIVE_RES_STATUSES = ("PENDING", "ACTIVE")


def _persist_conflict_audit(
    db: Database,
    *,
    actor_id: Optional[int],
    actor_name: str,
    action: str,
    resource_id: Optional[str],
    entity_type: str,
    entity_id: Optional[str],
    detail: Dict[str, Any],
) -> int:
    """Persist rejected/conflict audit record in an independent committed transaction (FR-13, RULE-08)."""
    with db.write_tx() as conn:
        seq_now = get_global_seq(conn)
        record_audit(
            conn,
            seq=seq_now,
            actor_id=actor_id,
            actor_name=actor_name,
            action=action,
            resource_id=resource_id,
            entity_type=entity_type,
            entity_id=entity_id,
            outcome="CONFLICT",
            detail=detail,
        )
        return seq_now


def _fetch_reservation_with_user(conn: sqlite3.Connection, reservation_id: int) -> Optional[Dict[str, Any]]:
    row = conn.execute(
        """
        SELECT r.*, u.username, u.display_name AS user_name, res.name AS resource_name
        FROM reservations r
        JOIN users u ON u.id = r.user_id
        JOIN resources res ON res.id = r.resource_id
        WHERE r.id = ?
        """,
        (reservation_id,),
    ).fetchone()
    return dict(row) if row else None


def _fetch_waitlist_item(conn: sqlite3.Connection, waitlist_id: int) -> Optional[Dict[str, Any]]:
    row = conn.execute(
        """
        SELECT w.*, u.username, u.display_name AS user_name, res.name AS resource_name
        FROM waitlist w
        JOIN users u ON u.id = w.user_id
        JOIN resources res ON res.id = w.resource_id
        WHERE w.id = ?
        """,
        (waitlist_id,),
    ).fetchone()
    return dict(row) if row else None


def _fetch_emergency_request(conn: sqlite3.Connection, request_id: int) -> Optional[Dict[str, Any]]:
    row = conn.execute(
        """
        SELECT e.*, u.display_name AS requester_name, res.name AS resource_name
        FROM emergency_requests e
        JOIN users u ON u.id = e.requester_id
        JOIN resources res ON res.id = e.resource_id
        WHERE e.id = ?
        """,
        (request_id,),
    ).fetchone()
    return dict(row) if row else None


def _fetch_idle_post(conn: sqlite3.Connection, post_id: int) -> Optional[Dict[str, Any]]:
    row = conn.execute(
        """
        SELECT i.*, u1.display_name AS poster_name, u2.display_name AS claimer_name, res.name AS resource_name
        FROM idle_board i
        JOIN users u1 ON u1.id = i.poster_id
        LEFT JOIN users u2 ON u2.id = i.claimed_by
        JOIN resources res ON res.id = i.resource_id
        WHERE i.id = ?
        """,
        (post_id,),
    ).fetchone()
    return dict(row) if row else None


def _is_night_slot(start_dt: datetime, night_start: int, night_end: int) -> bool:
    h = start_dt.astimezone().hour
    if night_start > night_end:
        return h >= night_start or h < night_end
    return night_start <= h < night_end


def _check_overlap(
    conn: sqlite3.Connection,
    resource_id: str,
    start_iso: str,
    end_iso: str,
    exclude_id: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """Half-open interval overlap check [start, end) (RULE-10)."""
    sql = """
        SELECT r.*, u.username, u.display_name AS user_name
        FROM reservations r
        JOIN users u ON u.id = r.user_id
        WHERE r.resource_id = ?
          AND r.status IN ('PENDING', 'ACTIVE')
          AND r.start_time < ?
          AND r.end_time > ?
    """
    params: List[Any] = [resource_id, end_iso, start_iso]
    if exclude_id is not None:
        sql += " AND r.id != ?"
        params.append(exclude_id)
    sql += " ORDER BY r.start_time ASC LIMIT 1"
    row = conn.execute(sql, params).fetchone()
    return dict(row) if row else None


def _check_user_quota(
    conn: sqlite3.Connection,
    user_id: int,
    start_dt: datetime,
    end_dt: datetime,
    exclude_id: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """Check duration and concurrent quota. Returns conflict detail dict on 409 quota exceed, raises 400 on invalid duration."""
    quota = dict(conn.execute("SELECT * FROM quota_rules WHERE id = 1").fetchone())
    duration_hours = (end_dt - start_dt).total_seconds() / 3600.0
    if duration_hours <= 0:
        raise HTTPException(
            status_code=400,
            detail={"error_code": "INVALID_TIME_RANGE", "message": "结束时间必须晚于开始时间"},
        )
    if duration_hours > quota["max_duration_hours"]:
        raise HTTPException(
            status_code=400,
            detail={
                "error_code": "DURATION_EXCEEDED",
                "message": f"单次预约时长 {duration_hours:.1f}h 超过上限 {quota['max_duration_hours']}h",
            },
        )

    limit = int(quota["max_concurrent_per_user"])
    if _is_night_slot(start_dt, int(quota["night_start_hour"]), int(quota["night_end_hour"])):
        limit += int(quota["night_bonus_slots"])

    sql = """
        SELECT start_time, end_time FROM reservations
        WHERE user_id = ?
          AND status IN ('PENDING', 'ACTIVE')
          AND start_time < ?
          AND end_time > ?
    """
    params: List[Any] = [user_id, utc_iso(end_dt), utc_iso(start_dt)]
    if exclude_id is not None:
        sql += " AND id != ?"
        params.append(exclude_id)
    rows = conn.execute(sql, params).fetchall()
    # Exact sweep-line peak concurrency over half-open intervals [start, end)
    events: List[Tuple[datetime, int]] = []
    for row in rows:
        s_clamped = max(parse_utc(row["start_time"]), start_dt)
        e_clamped = min(parse_utc(row["end_time"]), end_dt)
        if e_clamped > s_clamped:
            events.append((s_clamped, 1))
            events.append((e_clamped, -1))
    # On equal timestamps, process end (-1) before start (+1) for half-open [s, e)
    events.sort(key=lambda item: (item[0], item[1]))
    curr = 0
    peak_existing = 0
    for _, delta in events:
        curr += delta
        if curr > peak_existing:
            peak_existing = curr
    if peak_existing >= limit:
        return {
            "error_code": "QUOTA_EXCEEDED",
            "message": f"该时段峰值并行占用将超上限（当前峰值 {peak_existing}/{limit}）",
            "count": peak_existing,
            "limit": limit,
        }
    return None


def _try_promote_waitlist_in_tx(
    conn: sqlite3.Connection,
    resource_id: str,
    actor_name: str,
) -> List[Dict[str, Any]]:
    """Promote highest-priority eligible waitlist entry inside the same transaction (Story 2.3)."""
    events: List[Dict[str, Any]] = []
    candidates = conn.execute(
        """
        SELECT w.*, u.display_name AS user_name
        FROM waitlist w
        JOIN users u ON u.id = w.user_id
        WHERE w.resource_id = ? AND w.status = 'WAITING'
        ORDER BY w.priority DESC, w.id ASC
        """,
        (resource_id,),
    ).fetchall()

    res_row = conn.execute("SELECT name, status FROM resources WHERE id = ?", (resource_id,)).fetchone()
    if not res_row or res_row["status"] != "ONLINE":
        return events

    now_iso = utc_iso()
    for cand in candidates:
        conflict = _check_overlap(conn, resource_id, cand["start_time"], cand["end_time"])
        if conflict is not None:
            continue
        cur = conn.execute(
            """
            INSERT INTO reservations (
                resource_id, user_id, title, start_time, end_time, status, version, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 'PENDING', 1, ?, ?)
            """,
            (resource_id, cand["user_id"], f"[候补递补] {cand['title']}", cand["start_time"], cand["end_time"], now_iso, now_iso),
        )
        new_res_id = cur.lastrowid
        conn.execute(
            "UPDATE waitlist SET status = 'PROMOTED', promoted_reservation_id = ? WHERE id = ?",
            (new_res_id, cand["id"]),
        )
        seq = bump_global_seq(conn)
        promoted_res = _fetch_reservation_with_user(conn, new_res_id)
        updated_wl = _fetch_waitlist_item(conn, cand["id"])
        summary = f"候补自动递补：{cand['user_name']} 已获得 {res_row['name']} ({cand['start_time']}~{cand['end_time']})"
        record_audit(
            conn,
            seq=seq,
            actor_id=cand["user_id"],
            actor_name=actor_name,
            action="WAITLIST_PROMOTED",
            resource_id=resource_id,
            entity_type="reservation",
            entity_id=str(new_res_id),
            outcome="SUCCESS",
            detail={"waitlist_id": cand["id"], "reservation_id": new_res_id, "user_id": cand["user_id"]},
        )
        events.append(
            record_event(
                conn,
                seq=seq,
                event_type="WAITLIST_PROMOTED",
                actor_name=actor_name,
                target_user_id=cand["user_id"],
                resource_id=resource_id,
                summary=summary,
                payload={"reservation": promoted_res, "waitlist_item": updated_wl, "waitlist_id": cand["id"]},
            )
        )
        break
    return events


def get_full_snapshot(db: Database) -> Dict[str, Any]:
    """Return consistent state snapshot with global_seq for initial load & gap auto-heal (ADR-002)."""
    with db.read_conn() as conn:
        seq = get_global_seq(conn)
        resources = [dict(r) for r in conn.execute("SELECT * FROM resources ORDER BY category, id").fetchall()]
        reservations = [
            dict(r)
            for r in conn.execute(
                """
                SELECT r.*, u.username, u.display_name AS user_name, res.name AS resource_name
                FROM reservations r
                JOIN users u ON u.id = r.user_id
                JOIN resources res ON res.id = r.resource_id
                ORDER BY r.start_time ASC, r.id ASC
                """
            ).fetchall()
        ]
        waitlist = [
            dict(r)
            for r in conn.execute(
                """
                SELECT w.*, u.username, u.display_name AS user_name, res.name AS resource_name
                FROM waitlist w
                JOIN users u ON u.id = w.user_id
                JOIN resources res ON res.id = w.resource_id
                ORDER BY w.status ASC, w.priority DESC, w.id ASC
                """
            ).fetchall()
        ]
        emergencies = [
            dict(r)
            for r in conn.execute(
                """
                SELECT e.*, u.display_name AS requester_name, res.name AS resource_name
                FROM emergency_requests e
                JOIN users u ON u.id = e.requester_id
                JOIN resources res ON res.id = e.resource_id
                ORDER BY e.id DESC
                """
            ).fetchall()
        ]
        idle_posts = [
            dict(r)
            for r in conn.execute(
                """
                SELECT i.*, u1.display_name AS poster_name, u2.display_name AS claimer_name, res.name AS resource_name
                FROM idle_board i
                JOIN users u1 ON u1.id = i.poster_id
                LEFT JOIN users u2 ON u2.id = i.claimed_by
                JOIN resources res ON res.id = i.resource_id
                ORDER BY i.id DESC
                """
            ).fetchall()
        ]
        quota = dict(conn.execute("SELECT * FROM quota_rules WHERE id = 1").fetchone())
        raw_events = conn.execute(
            "SELECT * FROM event_log ORDER BY seq DESC LIMIT 50"
        ).fetchall()
        recent_events = [
            {
                "seq": e["seq"],
                "event_type": e["event_type"],
                "actor_name": e["actor_name"],
                "target_user_id": e["target_user_id"],
                "resource_id": e["resource_id"],
                "summary": e["summary"],
                "payload": json.loads(e["payload_json"]),
                "timestamp": e["created_at"],
            }
            for e in raw_events
        ]
        users = [
            dict(u)
            for u in conn.execute("SELECT id, username, display_name, role FROM users ORDER BY id").fetchall()
        ]
        return {
            "global_seq": seq,
            "resources": resources,
            "reservations": reservations,
            "waitlist": waitlist,
            "emergency_requests": emergencies,
            "idle_board": idle_posts,
            "quota": quota,
            "recent_events": recent_events,
            "users": users,
        }


def create_resource(db: Database, user: Dict[str, Any], data: Dict[str, Any]) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    if data["category"] not in ("GPU", "EQUIPMENT"):
        raise HTTPException(status_code=400, detail={"error_code": "INVALID_CATEGORY", "message": "类别必须为 GPU 或 EQUIPMENT"})
    now = utc_iso()
    conflict_detail: Optional[Dict[str, Any]] = None
    with db.write_tx() as conn:
        exists = conn.execute("SELECT id FROM resources WHERE id = ?", (data["id"],)).fetchone()
        if exists:
            conflict_detail = {"error_code": "RESOURCE_EXISTS", "message": "资源 ID 已存在"}
        else:
            conn.execute(
                """
                INSERT INTO resources (id, name, category, node_host, spec, memory_gb, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, 'ONLINE', ?)
                """,
                (data["id"], data["name"], data["category"], data["node_host"], data["spec"], data["memory_gb"], now),
            )
            seq = bump_global_seq(conn)
            resource = dict(conn.execute("SELECT * FROM resources WHERE id = ?", (data["id"],)).fetchone())
            record_audit(
                conn,
                seq=seq,
                actor_id=user["id"],
                actor_name=user["display_name"],
                action="RESOURCE_CREATED",
                resource_id=data["id"],
                entity_type="resource",
                entity_id=data["id"],
                outcome="SUCCESS",
                detail=resource,
            )
            ev = record_event(
                conn,
                seq=seq,
                event_type="RESOURCE_CREATED",
                actor_name=user["display_name"],
                target_user_id=None,
                resource_id=data["id"],
                summary=f"{user['display_name']} 新增资源 {data['name']} ({data['spec']})",
                payload={"resource": resource},
            )
            return {"resource": resource, "seq": seq}, [ev]

    seq_now = _persist_conflict_audit(
        db,
        actor_id=user["id"],
        actor_name=user["display_name"],
        action="RESOURCE_CREATE_CONFLICT",
        resource_id=data["id"],
        entity_type="resource",
        entity_id=data["id"],
        detail={"reason": "RESOURCE_EXISTS"},
    )
    conflict_detail["server_seq"] = seq_now  # type: ignore[index]
    raise HTTPException(status_code=409, detail=conflict_detail)


def update_resource(
    db: Database, user: Dict[str, Any], resource_id: str, data: Dict[str, Any]
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Edit existing resource profile fields (FR-02)."""
    if data.get("category") is not None and data["category"] not in ("GPU", "EQUIPMENT"):
        raise HTTPException(status_code=400, detail={"error_code": "INVALID_CATEGORY", "message": "类别必须为 GPU 或 EQUIPMENT"})
    with db.write_tx() as conn:
        row = conn.execute("SELECT * FROM resources WHERE id = ?", (resource_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail={"error_code": "NOT_FOUND", "message": "资源不存在"})
        new_name = data.get("name") if data.get("name") is not None else row["name"]
        new_cat = data.get("category") if data.get("category") is not None else row["category"]
        new_host = data.get("node_host") if data.get("node_host") is not None else row["node_host"]
        new_spec = data.get("spec") if data.get("spec") is not None else row["spec"]
        new_mem = data.get("memory_gb") if data.get("memory_gb") is not None else row["memory_gb"]
        conn.execute(
            "UPDATE resources SET name = ?, category = ?, node_host = ?, spec = ?, memory_gb = ? WHERE id = ?",
            (new_name, new_cat, new_host, new_spec, new_mem, resource_id),
        )
        seq = bump_global_seq(conn)
        updated = dict(conn.execute("SELECT * FROM resources WHERE id = ?", (resource_id,)).fetchone())
        record_audit(
            conn,
            seq=seq,
            actor_id=user["id"],
            actor_name=user["display_name"],
            action="RESOURCE_UPDATED",
            resource_id=resource_id,
            entity_type="resource",
            entity_id=resource_id,
            outcome="SUCCESS",
            detail={"before": dict(row), "after": updated},
        )
        ev = record_event(
            conn,
            seq=seq,
            event_type="RESOURCE_UPDATED",
            actor_name=user["display_name"],
            target_user_id=None,
            resource_id=resource_id,
            summary=f"{user['display_name']} 更新了资源资料：{updated['name']} ({updated['spec']})",
            payload={"resource": updated},
        )
        return {"resource": updated, "seq": seq}, [ev]


def update_resource_status(
    db: Database, user: Dict[str, Any], resource_id: str, new_status: str
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    if new_status not in ("ONLINE", "MAINTENANCE", "OFFLINE"):
        raise HTTPException(status_code=400, detail={"error_code": "INVALID_STATUS", "message": "状态必须为 ONLINE/MAINTENANCE/OFFLINE"})
    with db.write_tx() as conn:
        row = conn.execute("SELECT * FROM resources WHERE id = ?", (resource_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail={"error_code": "NOT_FOUND", "message": "资源不存在"})
        conn.execute("UPDATE resources SET status = ? WHERE id = ?", (new_status, resource_id))
        seq = bump_global_seq(conn)
        updated = dict(conn.execute("SELECT * FROM resources WHERE id = ?", (resource_id,)).fetchone())
        record_audit(
            conn,
            seq=seq,
            actor_id=user["id"],
            actor_name=user["display_name"],
            action="RESOURCE_STATUS_UPDATED",
            resource_id=resource_id,
            entity_type="resource",
            entity_id=resource_id,
            outcome="SUCCESS",
            detail={"old_status": row["status"], "new_status": new_status},
        )
        ev = record_event(
            conn,
            seq=seq,
            event_type="RESOURCE_STATUS_UPDATED",
            actor_name=user["display_name"],
            target_user_id=None,
            resource_id=resource_id,
            summary=f"{user['display_name']} 将 {updated['name']} 状态调整为 {new_status}",
            payload={"resource": updated},
        )
        return {"resource": updated, "seq": seq}, [ev]


def update_quota_rules(db: Database, user: Dict[str, Any], data: Dict[str, Any]) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    now = utc_iso()
    with db.write_tx() as conn:
        conn.execute(
            """
            UPDATE quota_rules
            SET max_concurrent_per_user = ?, max_duration_hours = ?, grace_minutes = ?,
                night_bonus_slots = ?, night_start_hour = ?, night_end_hour = ?, updated_at = ?
            WHERE id = 1
            """,
            (
                data["max_concurrent_per_user"],
                data["max_duration_hours"],
                data["grace_minutes"],
                data["night_bonus_slots"],
                data["night_start_hour"],
                data["night_end_hour"],
                now,
            ),
        )
        seq = bump_global_seq(conn)
        quota = dict(conn.execute("SELECT * FROM quota_rules WHERE id = 1").fetchone())
        record_audit(
            conn,
            seq=seq,
            actor_id=user["id"],
            actor_name=user["display_name"],
            action="QUOTA_UPDATED",
            resource_id=None,
            entity_type="quota",
            entity_id="1",
            outcome="SUCCESS",
            detail=quota,
        )
        ev = record_event(
            conn,
            seq=seq,
            event_type="QUOTA_UPDATED",
            actor_name=user["display_name"],
            target_user_id=None,
            resource_id=None,
            summary=f"{user['display_name']} 更新课题组配额（最大并行 {quota['max_concurrent_per_user']} 卡，最长 {quota['max_duration_hours']}h）",
            payload={"quota": quota},
        )
        return {"quota": quota, "seq": seq}, [ev]


def create_reservation(
    db: Database,
    user: Dict[str, Any],
    data: Dict[str, Any],
    idempotency_key: Optional[str] = None,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Atomic reservation creation with idempotency key, overlap/quota enforcement, and durable conflict audit (Story 2.1, FR-13)."""
    start_dt = parse_utc(data["start_time"])
    end_dt = parse_utc(data["end_time"])
    start_iso = utc_iso(start_dt)
    end_iso = utc_iso(end_dt)

    conflict_payload: Optional[Tuple[str, Optional[str], Dict[str, Any], Dict[str, Any]]] = None

    with db.write_tx() as conn:
        if idempotency_key:
            cached = conn.execute(
                "SELECT status_code, response_json FROM idempotency_keys WHERE key = ? AND user_id = ?",
                (idempotency_key, user["id"]),
            ).fetchone()
            if cached:
                return json.loads(cached["response_json"]), []

        res_row = conn.execute("SELECT * FROM resources WHERE id = ?", (data["resource_id"],)).fetchone()
        if not res_row:
            raise HTTPException(status_code=404, detail={"error_code": "RESOURCE_NOT_FOUND", "message": "资源不存在"})
        if res_row["status"] != "ONLINE":
            conflict_payload = (
                "RESERVATION_REJECTED",
                None,
                {"reason": "RESOURCE_UNAVAILABLE", "resource_status": res_row["status"]},
                {
                    "error_code": "RESOURCE_UNAVAILABLE",
                    "message": f"资源 {res_row['name']} 当前处于 {res_row['status']} 状态，暂不可预约",
                },
            )
        else:
            quota_err = _check_user_quota(conn, user["id"], start_dt, end_dt)
            if quota_err is not None:
                conflict_payload = (
                    "RESERVATION_REJECTED",
                    None,
                    {"reason": "QUOTA_EXCEEDED", "count": quota_err["count"], "limit": quota_err["limit"]},
                    {"error_code": "QUOTA_EXCEEDED", "message": quota_err["message"]},
                )
            else:
                conflict = _check_overlap(conn, data["resource_id"], start_iso, end_iso)
                if conflict is not None:
                    conflict_payload = (
                        "RESERVATION_CONFLICT",
                        str(conflict["id"]),
                        {
                            "reason": "TIME_CONFLICT",
                            "requested": [start_iso, end_iso],
                            "conflict_holder": conflict["user_name"],
                            "conflict_id": conflict["id"],
                        },
                        {
                            "error_code": "TIME_CONFLICT",
                            "message": f"时段冲突：该资源在 {conflict['start_time']} ~ {conflict['end_time']} 已被 {conflict['user_name']} 占用",
                            "conflict_holder": conflict["user_name"],
                            "latest_snapshot": conflict,
                        },
                    )
                else:
                    now = utc_iso()
                    cur = conn.execute(
                        """
                        INSERT INTO reservations (
                            resource_id, user_id, title, start_time, end_time, status, version, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, 'PENDING', 1, ?, ?)
                        """,
                        (data["resource_id"], user["id"], data["title"], start_iso, end_iso, now, now),
                    )
                    res_id = cur.lastrowid
                    seq = bump_global_seq(conn)
                    created = _fetch_reservation_with_user(conn, res_id)
                    record_audit(
                        conn,
                        seq=seq,
                        actor_id=user["id"],
                        actor_name=user["display_name"],
                        action="RESERVATION_CREATED",
                        resource_id=data["resource_id"],
                        entity_type="reservation",
                        entity_id=str(res_id),
                        outcome="SUCCESS",
                        detail={"title": data["title"], "start_time": start_iso, "end_time": end_iso, "version": 1},
                    )
                    ev = record_event(
                        conn,
                        seq=seq,
                        event_type="RESERVATION_CREATED",
                        actor_name=user["display_name"],
                        target_user_id=user["id"],
                        resource_id=data["resource_id"],
                        summary=f"{user['display_name']} 预约了 {res_row['name']}：{data['title']}",
                        payload={"reservation": created},
                    )
                    response = {"reservation": created, "seq": seq}
                    if idempotency_key:
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO idempotency_keys (key, endpoint, user_id, status_code, response_json, created_at)
                            VALUES (?, 'POST /api/reservations', ?, 201, ?, ?)
                            """,
                            (idempotency_key, user["id"], json.dumps(response, ensure_ascii=False), now),
                        )
                    return response, [ev]

    # Business write tx exited cleanly with zero business mutations; persist conflict audit durably!
    action, entity_id, audit_detail, http_detail = conflict_payload  # type: ignore[misc]
    seq_now = _persist_conflict_audit(
        db,
        actor_id=user["id"],
        actor_name=user["display_name"],
        action=action,
        resource_id=data["resource_id"],
        entity_type="reservation",
        entity_id=entity_id,
        detail=audit_detail,
    )
    http_detail["server_seq"] = seq_now
    raise HTTPException(status_code=409, detail=http_detail)


def update_reservation_cas(
    db: Database, user: Dict[str, Any], reservation_id: int, data: Dict[str, Any]
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Optimistic-lock CAS reservation edit / transfer with durable conflict audit (Story 2.2, ADR-001, RULE-02)."""
    conflict_payload: Optional[Tuple[str, str, Dict[str, Any], Dict[str, Any]]] = None
    resource_id_for_audit: Optional[str] = None

    with db.write_tx() as conn:
        existing = _fetch_reservation_with_user(conn, reservation_id)
        if not existing:
            raise HTTPException(status_code=404, detail={"error_code": "NOT_FOUND", "message": "预约单不存在"})
        resource_id_for_audit = existing["resource_id"]
        is_prev_owner = False
        if user["role"] != "admin" and existing["user_id"] != user["id"]:
            prev_row = conn.execute(
                "SELECT 1 FROM audit_logs WHERE entity_type = 'reservation' AND entity_id = ? AND actor_id = ? AND outcome = 'SUCCESS' LIMIT 1",
                (str(reservation_id), user["id"]),
            ).fetchone()
            is_prev_owner = prev_row is not None
            if not is_prev_owner:
                raise HTTPException(status_code=403, detail={"error_code": "FORBIDDEN", "message": "仅预约持有人或管理员可修改"})
        if existing["version"] != data["expected_version"]:
            conflict_payload = (
                "RESERVATION_VERSION_CONFLICT",
                str(reservation_id),
                {
                    "reason": "VERSION_CONFLICT",
                    "expected_version": data["expected_version"],
                    "actual_version": existing["version"],
                },
                {
                    "error_code": "VERSION_CONFLICT",
                    "message": f"版本冲突：预约单已更新为 v{existing['version']}，您基于 v{data['expected_version']} 的修改已拦截",
                    "latest_snapshot": existing,
                },
            )
        elif is_prev_owner:
            raise HTTPException(status_code=403, detail={"error_code": "FORBIDDEN", "message": "仅预约持有人或管理员可修改"})
        elif existing["status"] not in ACTIVE_RES_STATUSES:
            conflict_payload = (
                "RESERVATION_REJECTED",
                str(reservation_id),
                {"reason": "INVALID_STATE", "status": existing["status"]},
                {
                    "error_code": "INVALID_STATE",
                    "message": f"当前预约状态为 {existing['status']}，不可编辑",
                    "latest_snapshot": existing,
                },
            )
        else:

            new_title = data.get("title") or existing["title"]
            new_start_dt = parse_utc(data["start_time"]) if data.get("start_time") else parse_utc(existing["start_time"])
            new_end_dt = parse_utc(data["end_time"]) if data.get("end_time") else parse_utc(existing["end_time"])
            new_start_iso = utc_iso(new_start_dt)
            new_end_iso = utc_iso(new_end_dt)

            target_user_id = existing["user_id"]
            if data.get("transfer_to_user_id") is not None:
                target_row = conn.execute("SELECT id, display_name FROM users WHERE id = ?", (data["transfer_to_user_id"],)).fetchone()
                if not target_row:
                    raise HTTPException(status_code=404, detail={"error_code": "TARGET_USER_NOT_FOUND", "message": "受让用户不存在"})
                target_user_id = int(target_row["id"])

            quota_err = _check_user_quota(conn, target_user_id, new_start_dt, new_end_dt, exclude_id=reservation_id)
            if quota_err is not None:
                conflict_payload = (
                    "RESERVATION_REJECTED",
                    str(reservation_id),
                    {"reason": "QUOTA_EXCEEDED", "count": quota_err["count"], "limit": quota_err["limit"]},
                    {"error_code": "QUOTA_EXCEEDED", "message": quota_err["message"], "latest_snapshot": existing},
                )
            else:
                conflict = _check_overlap(conn, existing["resource_id"], new_start_iso, new_end_iso, exclude_id=reservation_id)
                if conflict is not None:
                    conflict_payload = (
                        "RESERVATION_CONFLICT",
                        str(reservation_id),
                        {
                            "reason": "TIME_CONFLICT",
                            "conflict_holder": conflict["user_name"],
                            "conflict_id": conflict["id"],
                        },
                        {
                            "error_code": "TIME_CONFLICT",
                            "message": f"调整后的时段与 {conflict['user_name']} 的预约重叠",
                            "conflict_holder": conflict["user_name"],
                            "latest_snapshot": existing,
                        },
                    )
                else:
                    now = utc_iso()
                    cur = conn.execute(
                        """
                        UPDATE reservations
                        SET title = ?, start_time = ?, end_time = ?, user_id = ?, version = version + 1, updated_at = ?
                        WHERE id = ? AND version = ?
                        """,
                        (new_title, new_start_iso, new_end_iso, target_user_id, now, reservation_id, data["expected_version"]),
                    )
                    if cur.rowcount != 1:
                        latest = _fetch_reservation_with_user(conn, reservation_id)
                        conflict_payload = (
                            "RESERVATION_VERSION_CONFLICT",
                            str(reservation_id),
                            {
                                "reason": "VERSION_CONFLICT",
                                "expected_version": data["expected_version"],
                                "actual_version": latest["version"] if latest else None,
                            },
                            {
                                "error_code": "VERSION_CONFLICT",
                                "message": f"版本冲突：预约单已更新为 v{latest['version']}，您基于 v{data['expected_version']} 的修改已拦截",
                                "latest_snapshot": latest,
                            },
                        )
                    else:
                        seq = bump_global_seq(conn)
                        updated = _fetch_reservation_with_user(conn, reservation_id)
                        action_name = "RESERVATION_TRANSFERRED" if target_user_id != existing["user_id"] else "RESERVATION_UPDATED"
                        summary = (
                            f"{user['display_name']} 将 {updated['resource_name']} 预约转让给 {updated['user_name']} (v{updated['version']})"
                            if action_name == "RESERVATION_TRANSFERRED"
                            else f"{user['display_name']} 更新了 {updated['resource_name']} 预约至 v{updated['version']}"
                        )
                        record_audit(
                            conn,
                            seq=seq,
                            actor_id=user["id"],
                            actor_name=user["display_name"],
                            action=action_name,
                            resource_id=updated["resource_id"],
                            entity_type="reservation",
                            entity_id=str(reservation_id),
                            outcome="SUCCESS",
                            detail={"new_version": updated["version"], "user_id": target_user_id},
                        )
                        ev = record_event(
                            conn,
                            seq=seq,
                            event_type=action_name,
                            actor_name=user["display_name"],
                            target_user_id=target_user_id,
                            resource_id=updated["resource_id"],
                            summary=summary,
                            payload={"reservation": updated},
                        )
                        return {"reservation": updated, "seq": seq}, [ev]

    action, entity_id, audit_detail, http_detail = conflict_payload  # type: ignore[misc]
    seq_now = _persist_conflict_audit(
        db,
        actor_id=user["id"],
        actor_name=user["display_name"],
        action=action,
        resource_id=resource_id_for_audit,
        entity_type="reservation",
        entity_id=entity_id,
        detail=audit_detail,
    )
    http_detail["server_seq"] = seq_now
    raise HTTPException(status_code=409, detail=http_detail)


def release_reservation_cas(
    db: Database, user: Dict[str, Any], reservation_id: int, expected_version: int
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Release reservation with CAS and atomically promote waitlist head (Story 2.2 & 2.3)."""
    conflict_payload: Optional[Tuple[str, Dict[str, Any], Dict[str, Any]]] = None
    resource_id_for_audit: Optional[str] = None

    with db.write_tx() as conn:
        existing = _fetch_reservation_with_user(conn, reservation_id)
        if not existing:
            raise HTTPException(status_code=404, detail={"error_code": "NOT_FOUND", "message": "预约单不存在"})
        resource_id_for_audit = existing["resource_id"]
        if user["role"] != "admin" and existing["user_id"] != user["id"]:
            raise HTTPException(status_code=403, detail={"error_code": "FORBIDDEN", "message": "仅预约持有人或管理员可释放"})
        if existing["version"] != expected_version:
            conflict_payload = (
                "RESERVATION_VERSION_CONFLICT",
                {"reason": "VERSION_CONFLICT", "expected_version": expected_version, "actual_version": existing["version"]},
                {
                    "error_code": "VERSION_CONFLICT",
                    "message": f"版本冲突：预约单当前为 v{existing['version']}，您基于 v{expected_version} 的释放已拦截",
                    "latest_snapshot": existing,
                },
            )
        elif existing["status"] not in ACTIVE_RES_STATUSES:
            conflict_payload = (
                "RESERVATION_REJECTED",
                {"reason": "INVALID_STATE", "status": existing["status"]},
                {
                    "error_code": "INVALID_STATE",
                    "message": f"当前预约状态为 {existing['status']}，无需重复释放",
                    "latest_snapshot": existing,
                },
            )
        else:
            now = utc_iso()
            cur = conn.execute(
                """
                UPDATE reservations
                SET status = 'RELEASED', version = version + 1, updated_at = ?
                WHERE id = ? AND version = ?
                """,
                (now, reservation_id, expected_version),
            )
            if cur.rowcount != 1:
                latest = _fetch_reservation_with_user(conn, reservation_id)
                conflict_payload = (
                    "RESERVATION_VERSION_CONFLICT",
                    {"reason": "VERSION_CONFLICT", "expected_version": expected_version, "actual_version": latest["version"] if latest else None},
                    {
                        "error_code": "VERSION_CONFLICT",
                        "message": f"版本冲突：预约单当前为 v{latest['version']}，请刷新后重试",
                        "latest_snapshot": latest,
                    },
                )
            else:
                seq = bump_global_seq(conn)
                released = _fetch_reservation_with_user(conn, reservation_id)
                record_audit(
                    conn,
                    seq=seq,
                    actor_id=user["id"],
                    actor_name=user["display_name"],
                    action="RESERVATION_RELEASED",
                    resource_id=released["resource_id"],
                    entity_type="reservation",
                    entity_id=str(reservation_id),
                    outcome="SUCCESS",
                    detail={"version": released["version"]},
                )
                events = [
                    record_event(
                        conn,
                        seq=seq,
                        event_type="RESERVATION_RELEASED",
                        actor_name=user["display_name"],
                        target_user_id=released["user_id"],
                        resource_id=released["resource_id"],
                        summary=f"{user['display_name']} 提前释放了 {released['resource_name']}",
                        payload={"reservation": released},
                    )
                ]
                promoted_events = _try_promote_waitlist_in_tx(conn, released["resource_id"], actor_name="AutoWaitlist")
                events.extend(promoted_events)
                return {"reservation": released, "seq": get_global_seq(conn), "promoted_count": len(promoted_events)}, events

    action, audit_detail, http_detail = conflict_payload  # type: ignore[misc]
    seq_now = _persist_conflict_audit(
        db,
        actor_id=user["id"],
        actor_name=user["display_name"],
        action=action,
        resource_id=resource_id_for_audit,
        entity_type="reservation",
        entity_id=str(reservation_id),
        detail=audit_detail,
    )
    http_detail["server_seq"] = seq_now
    raise HTTPException(status_code=409, detail=http_detail)


def checkin_reservation(
    db: Database, user: Dict[str, Any], reservation_id: int, expected_version: int
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    conflict_payload: Optional[Tuple[str, Dict[str, Any], Dict[str, Any]]] = None
    resource_id_for_audit: Optional[str] = None

    with db.write_tx() as conn:
        existing = _fetch_reservation_with_user(conn, reservation_id)
        if not existing:
            raise HTTPException(status_code=404, detail={"error_code": "NOT_FOUND", "message": "预约单不存在"})
        resource_id_for_audit = existing["resource_id"]
        if user["role"] != "admin" and existing["user_id"] != user["id"]:
            raise HTTPException(status_code=403, detail={"error_code": "FORBIDDEN", "message": "无权签到此预约"})
        now = utc_iso()
        cur = conn.execute(
            """
            UPDATE reservations
            SET status = 'ACTIVE', checked_in_at = ?, version = version + 1, updated_at = ?
            WHERE id = ? AND version = ? AND status = 'PENDING'
            """,
            (now, now, reservation_id, expected_version),
        )
        if cur.rowcount != 1:
            latest = _fetch_reservation_with_user(conn, reservation_id)
            conflict_payload = (
                "RESERVATION_VERSION_CONFLICT",
                {
                    "reason": "VERSION_CONFLICT",
                    "expected_version": expected_version,
                    "actual_version": latest["version"] if latest else None,
                    "status": latest["status"] if latest else None,
                },
                {
                    "error_code": "VERSION_CONFLICT",
                    "message": "签到失败：版本号已变化或预约已非待签到状态",
                    "latest_snapshot": latest,
                },
            )
        else:
            seq = bump_global_seq(conn)
            updated = _fetch_reservation_with_user(conn, reservation_id)
            record_audit(
                conn,
                seq=seq,
                actor_id=user["id"],
                actor_name=user["display_name"],
                action="RESERVATION_CHECKED_IN",
                resource_id=updated["resource_id"],
                entity_type="reservation",
                entity_id=str(reservation_id),
                outcome="SUCCESS",
                detail={"version": updated["version"]},
            )
            ev = record_event(
                conn,
                seq=seq,
                event_type="RESERVATION_CHECKED_IN",
                actor_name=user["display_name"],
                target_user_id=updated["user_id"],
                resource_id=updated["resource_id"],
                summary=f"{user['display_name']} 已签到上机 {updated['resource_name']}",
                payload={"reservation": updated},
            )
            return {"reservation": updated, "seq": seq}, [ev]

    action, audit_detail, http_detail = conflict_payload  # type: ignore[misc]
    seq_now = _persist_conflict_audit(
        db,
        actor_id=user["id"],
        actor_name=user["display_name"],
        action=action,
        resource_id=resource_id_for_audit,
        entity_type="reservation",
        entity_id=str(reservation_id),
        detail=audit_detail,
    )
    http_detail["server_seq"] = seq_now
    raise HTTPException(status_code=409, detail=http_detail)


def renew_reservation(
    db: Database, user: Dict[str, Any], reservation_id: int, expected_version: int, extend_hours: int
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    conflict_payload: Optional[Tuple[str, Dict[str, Any], Dict[str, Any]]] = None
    resource_id_for_audit: Optional[str] = None

    with db.write_tx() as conn:
        existing = _fetch_reservation_with_user(conn, reservation_id)
        if not existing:
            raise HTTPException(status_code=404, detail={"error_code": "NOT_FOUND", "message": "预约单不存在"})
        resource_id_for_audit = existing["resource_id"]
        if user["role"] != "admin" and existing["user_id"] != user["id"]:
            raise HTTPException(status_code=403, detail={"error_code": "FORBIDDEN", "message": "无权续期此预约"})
        if existing["status"] not in ACTIVE_RES_STATUSES:
            conflict_payload = (
                "RESERVATION_REJECTED",
                {"reason": "INVALID_STATE", "status": existing["status"], "extend_hours": extend_hours},
                {
                    "error_code": "INVALID_STATE",
                    "message": "当前状态不可续期",
                    "latest_snapshot": existing,
                },
            )
        else:
            start_dt = parse_utc(existing["start_time"])
            new_end_dt = parse_utc(existing["end_time"]) + timedelta(hours=extend_hours)
            new_end_iso = utc_iso(new_end_dt)

            quota_err = _check_user_quota(conn, existing["user_id"], start_dt, new_end_dt, exclude_id=reservation_id)
            if quota_err is not None:
                conflict_payload = (
                    "RESERVATION_REJECTED",
                    {"reason": "QUOTA_EXCEEDED", "extend_hours": extend_hours},
                    {"error_code": "QUOTA_EXCEEDED", "message": quota_err["message"], "latest_snapshot": existing},
                )
            else:
                conflict = _check_overlap(conn, existing["resource_id"], existing["start_time"], new_end_iso, exclude_id=reservation_id)
                if conflict is not None:
                    conflict_payload = (
                        "RESERVATION_CONFLICT",
                        {
                            "reason": "RENEW_CONFLICT",
                            "conflict_holder": conflict["user_name"],
                            "conflict_id": conflict["id"],
                            "extend_hours": extend_hours,
                        },
                        {
                            "error_code": "RENEW_CONFLICT",
                            "message": f"续期失败：后续时段已被 {conflict['user_name']} 预约",
                            "conflict_holder": conflict["user_name"],
                            "latest_snapshot": existing,
                        },
                    )
                else:
                    now = utc_iso()
                    cur = conn.execute(
                        """
                        UPDATE reservations
                        SET end_time = ?, version = version + 1, updated_at = ?
                        WHERE id = ? AND version = ?
                        """,
                        (new_end_iso, now, reservation_id, expected_version),
                    )
                    if cur.rowcount != 1:
                        latest = _fetch_reservation_with_user(conn, reservation_id)
                        conflict_payload = (
                            "RESERVATION_VERSION_CONFLICT",
                            {"reason": "VERSION_CONFLICT", "expected_version": expected_version, "actual_version": latest["version"] if latest else None},
                            {
                                "error_code": "VERSION_CONFLICT",
                                "message": "续期失败：预约版本号已过期",
                                "latest_snapshot": latest,
                            },
                        )
                    else:
                        seq = bump_global_seq(conn)
                        updated = _fetch_reservation_with_user(conn, reservation_id)
                        record_audit(
                            conn,
                            seq=seq,
                            actor_id=user["id"],
                            actor_name=user["display_name"],
                            action="RESERVATION_RENEWED",
                            resource_id=updated["resource_id"],
                            entity_type="reservation",
                            entity_id=str(reservation_id),
                            outcome="SUCCESS",
                            detail={"extend_hours": extend_hours, "new_end_time": new_end_iso},
                        )
                        ev = record_event(
                            conn,
                            seq=seq,
                            event_type="RESERVATION_RENEWED",
                            actor_name=user["display_name"],
                            target_user_id=updated["user_id"],
                            resource_id=updated["resource_id"],
                            summary=f"{user['display_name']} 为 {updated['resource_name']} 续期 +{extend_hours}h",
                            payload={"reservation": updated},
                        )
                        return {"reservation": updated, "seq": seq}, [ev]

    action, audit_detail, http_detail = conflict_payload  # type: ignore[misc]
    seq_now = _persist_conflict_audit(
        db,
        actor_id=user["id"],
        actor_name=user["display_name"],
        action=action,
        resource_id=resource_id_for_audit,
        entity_type="reservation",
        entity_id=str(reservation_id),
        detail=audit_detail,
    )
    http_detail["server_seq"] = seq_now
    raise HTTPException(status_code=409, detail=http_detail)


def join_waitlist(db: Database, user: Dict[str, Any], data: Dict[str, Any]) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    start_iso = utc_iso(parse_utc(data["start_time"]))
    end_iso = utc_iso(parse_utc(data["end_time"]))
    now = utc_iso()
    with db.write_tx() as conn:
        res_row = conn.execute("SELECT name FROM resources WHERE id = ?", (data["resource_id"],)).fetchone()
        if not res_row:
            raise HTTPException(status_code=404, detail={"error_code": "NOT_FOUND", "message": "资源不存在"})
        cur = conn.execute(
            """
            INSERT INTO waitlist (resource_id, user_id, title, start_time, end_time, priority, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, 'WAITING', ?)
            """,
            (data["resource_id"], user["id"], data["title"], start_iso, end_iso, data["priority"], now),
        )
        wl_id = cur.lastrowid
        seq = bump_global_seq(conn)
        item = _fetch_waitlist_item(conn, wl_id)
        record_audit(
            conn,
            seq=seq,
            actor_id=user["id"],
            actor_name=user["display_name"],
            action="WAITLIST_JOINED",
            resource_id=data["resource_id"],
            entity_type="waitlist",
            entity_id=str(wl_id),
            outcome="SUCCESS",
            detail={"priority": data["priority"], "start_time": start_iso, "end_time": end_iso},
        )
        ev = record_event(
            conn,
            seq=seq,
            event_type="WAITLIST_JOINED",
            actor_name=user["display_name"],
            target_user_id=user["id"],
            resource_id=data["resource_id"],
            summary=f"{user['display_name']} 加入 {res_row['name']} 候补队列（优先级 P{data['priority']}）",
            payload={"waitlist_item": item},
        )
        return {"waitlist_item": item, "seq": seq}, [ev]


def reclaim_expired_reservations(db: Database, now_dt: Optional[datetime] = None) -> List[Dict[str, Any]]:
    """Background & testable zombie reservation reclaimer (Story 2.4, ADR-005)."""
    now = now_dt or utc_now()
    now_iso = utc_iso(now)
    events: List[Dict[str, Any]] = []
    with db.write_tx() as conn:
        quota = dict(conn.execute("SELECT * FROM quota_rules WHERE id = 1").fetchone())
        grace_cutoff = utc_iso(now - timedelta(minutes=int(quota["grace_minutes"])))

        stale_pending = conn.execute(
            """
            SELECT r.*, res.name AS resource_name, u.display_name AS user_name
            FROM reservations r
            JOIN resources res ON res.id = r.resource_id
            JOIN users u ON u.id = r.user_id
            WHERE r.status = 'PENDING' AND r.start_time <= ?
            """,
            (grace_cutoff,),
        ).fetchall()

        for row in stale_pending:
            conn.execute(
                "UPDATE reservations SET status = 'EXPIRED', version = version + 1, updated_at = ? WHERE id = ?",
                (now_iso, row["id"]),
            )
            seq = bump_global_seq(conn)
            updated = _fetch_reservation_with_user(conn, row["id"])
            record_audit(
                conn,
                seq=seq,
                actor_id=None,
                actor_name="ZombieReclaimer",
                action="RESERVATION_EXPIRED",
                resource_id=row["resource_id"],
                entity_type="reservation",
                entity_id=str(row["id"]),
                outcome="SUCCESS",
                detail={"reason": "NO_CHECKIN_GRACE_EXCEEDED"},
            )
            events.append(
                record_event(
                    conn,
                    seq=seq,
                    event_type="RESERVATION_EXPIRED",
                    actor_name="System",
                    target_user_id=row["user_id"],
                    resource_id=row["resource_id"],
                    summary=f"系统自动回收：{row['user_name']} 超时未签到 {row['resource_name']} 已释放",
                    payload={"reservation": updated},
                )
            )
            events.extend(_try_promote_waitlist_in_tx(conn, row["resource_id"], actor_name="ZombieReclaimer"))

        finished_active = conn.execute(
            """
            SELECT r.*, res.name AS resource_name, u.display_name AS user_name
            FROM reservations r
            JOIN resources res ON res.id = r.resource_id
            JOIN users u ON u.id = r.user_id
            WHERE r.status = 'ACTIVE' AND r.end_time <= ?
            """,
            (now_iso,),
        ).fetchall()
        for row in finished_active:
            conn.execute(
                "UPDATE reservations SET status = 'COMPLETED', version = version + 1, updated_at = ? WHERE id = ?",
                (now_iso, row["id"]),
            )
            seq = bump_global_seq(conn)
            updated = _fetch_reservation_with_user(conn, row["id"])
            record_audit(
                conn,
                seq=seq,
                actor_id=None,
                actor_name="AutoReclaimer",
                action="RESERVATION_COMPLETED",
                resource_id=row["resource_id"],
                entity_type="reservation",
                entity_id=str(row["id"]),
                outcome="SUCCESS",
                detail={"reason": "SCHEDULED_END_REACHED"},
            )
            events.append(
                record_event(
                    conn,
                    seq=seq,
                    event_type="RESERVATION_COMPLETED",
                    actor_name="System",
                    target_user_id=row["user_id"],
                    resource_id=row["resource_id"],
                    summary=f"任务到期完成：{row['user_name']} 的 {row['resource_name']} 已归还",
                    payload={"reservation": updated},
                )
            )
            events.extend(_try_promote_waitlist_in_tx(conn, row["resource_id"], actor_name="AutoReclaimer"))
    return events


def create_emergency_request(
    db: Database, user: Dict[str, Any], data: Dict[str, Any]
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    start_iso = utc_iso(parse_utc(data["start_time"]))
    end_iso = utc_iso(parse_utc(data["end_time"]))
    now = utc_iso()
    with db.write_tx() as conn:
        res_row = conn.execute("SELECT name FROM resources WHERE id = ?", (data["resource_id"],)).fetchone()
        if not res_row:
            raise HTTPException(status_code=404, detail={"error_code": "NOT_FOUND", "message": "资源不存在"})
        cur = conn.execute(
            """
            INSERT INTO emergency_requests (
                resource_id, requester_id, title, reason, start_time, end_time, status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'PENDING', ?)
            """,
            (data["resource_id"], user["id"], data["title"], data["reason"], start_iso, end_iso, now),
        )
        req_id = cur.lastrowid
        seq = bump_global_seq(conn)
        req_item = _fetch_emergency_request(conn, req_id)
        record_audit(
            conn,
            seq=seq,
            actor_id=user["id"],
            actor_name=user["display_name"],
            action="EMERGENCY_REQUESTED",
            resource_id=data["resource_id"],
            entity_type="emergency_request",
            entity_id=str(req_id),
            outcome="SUCCESS",
            detail={"reason": data["reason"]},
        )
        ev = record_event(
            conn,
            seq=seq,
            event_type="EMERGENCY_REQUESTED",
            actor_name=user["display_name"],
            target_user_id=None,
            resource_id=data["resource_id"],
            summary=f"{user['display_name']} 提交紧急插队申请（{res_row['name']}）：{data['reason']}",
            payload={"emergency_request": req_item},
        )
        return {"emergency_request": req_item, "seq": seq}, [ev]


def approve_emergency_request(
    db: Database, admin_user: Dict[str, Any], request_id: int
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Atomically preempt overlapping normal reservations and grant emergency slot (Story 2.5)."""
    now = utc_iso()
    events: List[Dict[str, Any]] = []
    conflict_resource_id: Optional[str] = None
    conflict_detail: Optional[Dict[str, Any]] = None
    with db.write_tx() as conn:
        req = _fetch_emergency_request(conn, request_id)
        if not req:
            raise HTTPException(status_code=404, detail={"error_code": "NOT_FOUND", "message": "紧急申请不存在"})
        if req["status"] != "PENDING":
            conflict_resource_id = req["resource_id"]
            conflict_detail = {
                "error_code": "ALREADY_REVIEWED",
                "message": "该申请已审批",
                "latest_snapshot": req,
            }
        else:
            impacted = conn.execute(
                """
                SELECT r.*, u.display_name AS user_name
                FROM reservations r
                JOIN users u ON u.id = r.user_id
                WHERE r.resource_id = ?
                  AND r.status IN ('PENDING', 'ACTIVE')
                  AND r.start_time < ?
                  AND r.end_time > ?
                """,
                (req["resource_id"], req["end_time"], req["start_time"]),
            ).fetchall()

            preempted_ids: List[int] = []
            for imp in impacted:
                conn.execute(
                    "UPDATE reservations SET status = 'PREEMPTED', version = version + 1, updated_at = ? WHERE id = ?",
                    (now, imp["id"]),
                )
                preempted_ids.append(int(imp["id"]))
                wl_cur = conn.execute(
                    """
                    INSERT INTO waitlist (resource_id, user_id, title, start_time, end_time, priority, status, created_at)
                    VALUES (?, ?, ?, ?, ?, 5, 'WAITING', ?)
                    """,
                    (imp["resource_id"], imp["user_id"], f"[被插队优先候补] {imp['title']}", imp["start_time"], imp["end_time"], now),
                )
                new_wl_item = _fetch_waitlist_item(conn, wl_cur.lastrowid)
                p_seq = bump_global_seq(conn)
                p_res = _fetch_reservation_with_user(conn, imp["id"])
                events.append(
                    record_event(
                        conn,
                        seq=p_seq,
                        event_type="EMERGENCY_PREEMPTED",
                        actor_name=admin_user["display_name"],
                        target_user_id=imp["user_id"],
                        resource_id=imp["resource_id"],
                        summary=f"紧急插队调整：{imp['user_name']} 的 {req['resource_name']} 预约已转为优先候补",
                        payload={
                            "reservation": p_res,
                            "waitlist_item": new_wl_item,
                            "emergency_request_id": request_id,
                        },
                    )
                )

            cur = conn.execute(
                """
                INSERT INTO reservations (
                    resource_id, user_id, title, start_time, end_time, status, version, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'PENDING', 1, ?, ?)
                """,
                (req["resource_id"], req["requester_id"], f"[紧急插队] {req['title']}", req["start_time"], req["end_time"], now, now),
            )
            new_res_id = cur.lastrowid
            conn.execute(
                """
                UPDATE emergency_requests
                SET status = 'APPROVED', reviewed_by = ?, created_reservation_id = ?, reviewed_at = ?
                WHERE id = ?
                """,
                (admin_user["id"], new_res_id, now, request_id),
            )
            seq = bump_global_seq(conn)
            created_res = _fetch_reservation_with_user(conn, new_res_id)
            updated_req = _fetch_emergency_request(conn, request_id)
            record_audit(
                conn,
                seq=seq,
                actor_id=admin_user["id"],
                actor_name=admin_user["display_name"],
                action="EMERGENCY_APPROVED",
                resource_id=req["resource_id"],
                entity_type="emergency_request",
                entity_id=str(request_id),
                outcome="SUCCESS",
                detail={"new_reservation_id": new_res_id, "preempted_ids": preempted_ids},
            )
            events.append(
                record_event(
                    conn,
                    seq=seq,
                    event_type="EMERGENCY_APPROVED",
                    actor_name=admin_user["display_name"],
                    target_user_id=req["requester_id"],
                    resource_id=req["resource_id"],
                    summary=f"{admin_user['display_name']} 批准了 {req['requester_name']} 的紧急插队申请（{req['resource_name']}）",
                    payload={
                        "reservation": created_res,
                        "emergency_request": updated_req,
                        "preempted_ids": preempted_ids,
                    },
                )
            )
            return {"reservation": created_res, "emergency_request": updated_req, "preempted_ids": preempted_ids, "seq": seq}, events

    seq_now = _persist_conflict_audit(
        db,
        actor_id=admin_user["id"],
        actor_name=admin_user["display_name"],
        action="EMERGENCY_REVIEW_CONFLICT",
        resource_id=conflict_resource_id,
        entity_type="emergency_request",
        entity_id=str(request_id),
        detail={"reason": "ALREADY_REVIEWED"},
    )
    conflict_detail["server_seq"] = seq_now  # type: ignore[index]
    raise HTTPException(status_code=409, detail=conflict_detail)


def create_idle_post(db: Database, user: Dict[str, Any], data: Dict[str, Any]) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Story 4.3 (Experiment A control story)."""
    until_iso = utc_iso(parse_utc(data["available_until"]))
    now = utc_iso()
    with db.write_tx() as conn:
        res_row = conn.execute("SELECT name FROM resources WHERE id = ?", (data["resource_id"],)).fetchone()
        if not res_row:
            raise HTTPException(status_code=404, detail={"error_code": "NOT_FOUND", "message": "资源不存在"})
        cur = conn.execute(
            """
            INSERT INTO idle_board (resource_id, poster_id, note, available_until, status, version, created_at, updated_at)
            VALUES (?, ?, ?, ?, 'OPEN', 1, ?, ?)
            """,
            (data["resource_id"], user["id"], data["note"], until_iso, now, now),
        )
        post_id = cur.lastrowid
        seq = bump_global_seq(conn)
        post = _fetch_idle_post(conn, post_id)
        record_audit(
            conn,
            seq=seq,
            actor_id=user["id"],
            actor_name=user["display_name"],
            action="IDLE_POSTED",
            resource_id=data["resource_id"],
            entity_type="idle_board",
            entity_id=str(post_id),
            outcome="SUCCESS",
            detail={"available_until": until_iso},
        )
        ev = record_event(
            conn,
            seq=seq,
            event_type="IDLE_POSTED",
            actor_name=user["display_name"],
            target_user_id=None,
            resource_id=data["resource_id"],
            summary=f"{user['display_name']} 发布闲置算力公告：{res_row['name']}（{data['note']}）",
            payload={"idle_post": post},
        )
        return {"idle_post": post, "seq": seq}, [ev]


def claim_idle_post(db: Database, user: Dict[str, Any], post_id: int) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Atomic CAS claim on idle board post (Story 4.3, FR-14)."""
    now = utc_iso()
    conflict_detail: Optional[Dict[str, Any]] = None
    resource_id_for_audit: Optional[str] = None

    with db.write_tx() as conn:
        existing = conn.execute("SELECT * FROM idle_board WHERE id = ?", (post_id,)).fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail={"error_code": "NOT_FOUND", "message": "闲置公告不存在"})
        resource_id_for_audit = existing["resource_id"]
        cur = conn.execute(
            """
            UPDATE idle_board
            SET status = 'CLAIMED', claimed_by = ?, version = version + 1, updated_at = ?
            WHERE id = ? AND status = 'OPEN' AND version = ?
            """,
            (user["id"], now, post_id, existing["version"]),
        )
        if cur.rowcount != 1:
            latest = _fetch_idle_post(conn, post_id)
            conflict_detail = {
                "error_code": "ALREADY_CLAIMED" if latest and latest["status"] == "CLAIMED" else "POST_NOT_OPEN",
                "message": "该闲置算力公告已被认领或关闭",
                "latest_snapshot": latest,
            }
        else:
            seq = bump_global_seq(conn)
            post = _fetch_idle_post(conn, post_id)
            record_audit(
                conn,
                seq=seq,
                actor_id=user["id"],
                actor_name=user["display_name"],
                action="IDLE_CLAIMED",
                resource_id=post["resource_id"],
                entity_type="idle_board",
                entity_id=str(post_id),
                outcome="SUCCESS",
                detail={"claimed_by": user["id"]},
            )
            ev = record_event(
                conn,
                seq=seq,
                event_type="IDLE_CLAIMED",
                actor_name=user["display_name"],
                target_user_id=post["poster_id"],
                resource_id=post["resource_id"],
                summary=f"{user['display_name']} 认领了 {post['resource_name']} 的闲置算力",
                payload={"idle_post": post},
            )
            return {"idle_post": post, "seq": seq}, [ev]

    seq_now = _persist_conflict_audit(
        db,
        actor_id=user["id"],
        actor_name=user["display_name"],
        action="IDLE_CLAIM_CONFLICT",
        resource_id=resource_id_for_audit,
        entity_type="idle_board",
        entity_id=str(post_id),
        detail={"error_code": conflict_detail["error_code"]},  # type: ignore[index]
    )
    conflict_detail["server_seq"] = seq_now  # type: ignore[index]
    raise HTTPException(status_code=409, detail=conflict_detail)


def close_idle_post(db: Database, user: Dict[str, Any], post_id: int) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Atomic CAS close on an OPEN idle board post by poster or admin (FR-14)."""
    now = utc_iso()
    conflict_detail: Optional[Dict[str, Any]] = None
    resource_id_for_audit: Optional[str] = None

    with db.write_tx() as conn:
        existing = conn.execute("SELECT * FROM idle_board WHERE id = ?", (post_id,)).fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail={"error_code": "NOT_FOUND", "message": "闲置公告不存在"})
        resource_id_for_audit = existing["resource_id"]
        if user["role"] != "admin" and existing["poster_id"] != user["id"]:
            raise HTTPException(status_code=403, detail={"error_code": "FORBIDDEN", "message": "仅发布者或管理员可关闭该闲置公告"})

        cur = conn.execute(
            """
            UPDATE idle_board
            SET status = 'CLOSED', version = version + 1, updated_at = ?
            WHERE id = ? AND status = 'OPEN' AND version = ?
            """,
            (now, post_id, existing["version"]),
        )
        if cur.rowcount != 1:
            latest = _fetch_idle_post(conn, post_id)
            conflict_detail = {
                "error_code": "POST_NOT_OPEN",
                "message": f"关闭失败：公告当前状态为 {latest['status'] if latest else 'UNKNOWN'}",
                "latest_snapshot": latest,
            }
        else:
            seq = bump_global_seq(conn)
            post = _fetch_idle_post(conn, post_id)
            record_audit(
                conn,
                seq=seq,
                actor_id=user["id"],
                actor_name=user["display_name"],
                action="IDLE_CLOSED",
                resource_id=post["resource_id"],
                entity_type="idle_board",
                entity_id=str(post_id),
                outcome="SUCCESS",
                detail={"closed_by": user["id"]},
            )
            ev = record_event(
                conn,
                seq=seq,
                event_type="IDLE_CLOSED",
                actor_name=user["display_name"],
                target_user_id=post["poster_id"],
                resource_id=post["resource_id"],
                summary=f"{user['display_name']} 关闭了 {post['resource_name']} 的闲置算力公告",
                payload={"idle_post": post},
            )
            return {"idle_post": post, "seq": seq}, [ev]

    seq_now = _persist_conflict_audit(
        db,
        actor_id=user["id"],
        actor_name=user["display_name"],
        action="IDLE_CLOSE_CONFLICT",
        resource_id=resource_id_for_audit,
        entity_type="idle_board",
        entity_id=str(post_id),
        detail={"error_code": conflict_detail["error_code"]},  # type: ignore[index]
    )
    conflict_detail["server_seq"] = seq_now  # type: ignore[index]
    raise HTTPException(status_code=409, detail=conflict_detail)


def _compute_effective_overlap_hours(
    row: sqlite3.Row, window_start: datetime, window_end: datetime
) -> float:
    """
    Calculate actual occupied hours intersecting [window_start, window_end] (FR-12):
    - PENDING / CANCELLED / EXPIRED: 0h (not checked in / unused)
    - ACTIVE / COMPLETED: [checked_in_at or start_time, min(end_time, window_end)]
    - RELEASED / PREEMPTED: if checked_in_at exists, [checked_in_at, min(updated_at, end_time, window_end)]; else 0h
    """
    status = row["status"]
    if status in ("PENDING", "CANCELLED", "EXPIRED"):
        return 0.0

    start_dt = parse_utc(row["start_time"])
    end_dt = parse_utc(row["end_time"])
    checked_in_raw = row["checked_in_at"]
    updated_raw = row["updated_at"]

    if status in ("RELEASED", "PREEMPTED"):
        if not checked_in_raw:
            return 0.0
        eff_start = parse_utc(checked_in_raw)
        eff_end = min(parse_utc(updated_raw), end_dt, window_end)
    else:  # ACTIVE or COMPLETED
        eff_start = parse_utc(checked_in_raw) if checked_in_raw else start_dt
        eff_end = min(end_dt, window_end)

    overlap_start = max(eff_start, window_start)
    overlap_end = min(eff_end, window_end)
    if overlap_end <= overlap_start:
        return 0.0
    return (overlap_end - overlap_start).total_seconds() / 3600.0


def compute_utilization_stats(
    db: Database, days: int = 7, now_dt: Optional[datetime] = None
) -> Dict[str, Any]:
    """Compute windowed effective utilization and member no-show rate (FR-12, Story 4.1)."""
    window_end = now_dt or utc_now()
    window_days = max(days, 1)
    window_start = window_end - timedelta(days=window_days)
    window_hours = window_days * 24.0
    window_start_iso = utc_iso(window_start)
    window_end_iso = utc_iso(window_end)

    with db.read_conn() as conn:
        resources = [dict(r) for r in conn.execute("SELECT id, name, category FROM resources ORDER BY id").fetchall()]
        rows = conn.execute(
            """
            SELECT r.*, u.username, u.display_name AS user_name
            FROM reservations r
            JOIN users u ON u.id = r.user_id
            WHERE r.start_time < ? AND r.end_time > ?
            """,
            (window_end_iso, window_start_iso),
        ).fetchall()

        res_hours: Dict[str, float] = {r["id"]: 0.0 for r in resources}
        user_stats: Dict[int, Dict[str, Any]] = {}

        for row in rows:
            eff_hrs = _compute_effective_overlap_hours(row, window_start, window_end)
            uid = int(row["user_id"])
            if uid not in user_stats:
                user_stats[uid] = {
                    "user_id": uid,
                    "username": row["username"],
                    "display_name": row["user_name"],
                    "total_bookings": 0,
                    "expired_count": 0,
                    "effective_hours": 0.0,
                }
            # No-show denominator: bookings whose scheduled start_time falls inside [window_start, window_end]
            row_start = parse_utc(row["start_time"])
            if window_start <= row_start <= window_end:
                user_stats[uid]["total_bookings"] += 1
                if row["status"] == "EXPIRED":
                    user_stats[uid]["expired_count"] += 1

            if eff_hrs > 0.0:
                res_hours[row["resource_id"]] = res_hours.get(row["resource_id"], 0.0) + eff_hrs
                user_stats[uid]["effective_hours"] += eff_hrs

        resource_summary = []
        for r in resources:
            hrs = round(res_hours.get(r["id"], 0.0), 2)
            util_pct = round(min(100.0, (hrs / window_hours) * 100.0), 2)
            resource_summary.append(
                {
                    "resource_id": r["id"],
                    "resource_name": r["name"],
                    "category": r["category"],
                    "booked_hours": hrs,
                    "utilization_pct": util_pct,
                }
            )

        member_summary = []
        for st in user_stats.values():
            total = st["total_bookings"]
            no_show_rate = round((st["expired_count"] / total) * 100.0, 2) if total > 0 else 0.0
            member_summary.append(
                {
                    "user_id": st["user_id"],
                    "username": st["username"],
                    "display_name": st["display_name"],
                    "total_bookings": total,
                    "expired_count": st["expired_count"],
                    "effective_hours": round(st["effective_hours"], 2),
                    "no_show_rate_pct": no_show_rate,
                }
            )

        return {
            "days": window_days,
            "window_start": window_start_iso,
            "window_end": window_end_iso,
            "resources": resource_summary,
            "members": member_summary,
        }


def export_stats_csv(db: Database, days: int = 7, now_dt: Optional[datetime] = None) -> str:
    stats = compute_utilization_stats(db, days=days, now_dt=now_dt)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Section", "ID/Username", "Name", "EffectiveHours", "Util%/NoShow%", "Window/Extra"])
    for r in stats["resources"]:
        writer.writerow([
            "RESOURCE",
            r["resource_id"],
            r["resource_name"],
            r["booked_hours"],
            f"{r['utilization_pct']}%",
            f"{r['category']}|{stats['days']}d",
        ])
    for m in stats["members"]:
        writer.writerow([
            "MEMBER",
            m["username"],
            m["display_name"],
            m["effective_hours"],
            f"{m['no_show_rate_pct']}%",
            f"bookings={m['total_bookings']}|expired={m['expired_count']}",
        ])
    return buf.getvalue()


def query_audit_logs(
    db: Database,
    resource_id: Optional[str] = None,
    action: Optional[str] = None,
    user_id: Optional[int] = None,
    actor_name: Optional[str] = None,
    start_time: Optional[str] = None,
    end_time: Optional[str] = None,
    limit: int = 100,
) -> List[Dict[str, Any]]:
    """Query append-only audit logs with resource, action, user, and time range filters (FR-13)."""
    sql = "SELECT * FROM audit_logs WHERE 1=1"
    params: List[Any] = []
    if resource_id:
        sql += " AND resource_id = ?"
        params.append(resource_id)
    if action:
        sql += " AND action = ?"
        params.append(action)
    if user_id is not None:
        sql += " AND actor_id = ?"
        params.append(user_id)
    if actor_name:
        sql += " AND actor_name LIKE ?"
        params.append(f"%{actor_name}%")
    if start_time:
        sql += " AND created_at >= ?"
        params.append(utc_iso(parse_utc(start_time)))
    if end_time:
        sql += " AND created_at <= ?"
        params.append(utc_iso(parse_utc(end_time)))
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(limit)
    with db.read_conn() as conn:
        rows = conn.execute(sql, params).fetchall()
        return [
            {
                "id": r["id"],
                "seq": r["seq"],
                "actor_id": r["actor_id"],
                "actor_name": r["actor_name"],
                "action": r["action"],
                "resource_id": r["resource_id"],
                "entity_type": r["entity_type"],
                "entity_id": r["entity_id"],
                "outcome": r["outcome"],
                "detail": json.loads(r["detail_json"]),
                "created_at": r["created_at"],
            }
            for r in rows
        ]
