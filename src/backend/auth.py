"""Authentication and role-based access control (FR-01)."""

from __future__ import annotations

import secrets
from typing import Any, Dict, Optional
from fastapi import Header, HTTPException

from .db import Database, get_global_seq, hash_password, record_audit, utc_iso


def authenticate_user(db: Database, username: str, password: str) -> Dict[str, Any]:
    with db.write_tx() as conn:
        row = conn.execute(
            "SELECT id, username, display_name, password_hash, role FROM users WHERE username = ?",
            (username,),
        ).fetchone()
        if not row or row["password_hash"] != hash_password(password):
            raise HTTPException(status_code=401, detail={"error_code": "INVALID_CREDENTIALS", "message": "用户名或密码错误"})
        token = secrets.token_hex(24)
        conn.execute(
            "INSERT INTO sessions (token, user_id, created_at) VALUES (?, ?, ?)",
            (token, row["id"], utc_iso()),
        )
        return {
            "token": token,
            "user_id": row["id"],
            "username": row["username"],
            "display_name": row["display_name"],
            "role": row["role"],
        }


def resolve_user_from_token(db: Database, authorization: Optional[str]) -> Dict[str, Any]:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail={"error_code": "UNAUTHORIZED", "message": "请先登录获取访问令牌"})
    token = authorization.split(" ", 1)[1].strip()
    with db.read_conn() as conn:
        row = conn.execute(
            """
            SELECT u.id, u.username, u.display_name, u.role
            FROM sessions s
            JOIN users u ON u.id = s.user_id
            WHERE s.token = ?
            """,
            (token,),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=401, detail={"error_code": "INVALID_TOKEN", "message": "登录会话已失效，请重新登录"})
        return dict(row)


def require_admin_role(user: Dict[str, Any]) -> Dict[str, Any]:
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail={"error_code": "FORBIDDEN", "message": "需要课题组管理员权限"})
    return user


def register_user(db: Database, username: str, display_name: str, password: str) -> Dict[str, Any]:
    uname = username.strip().lower()
    if len(uname) < 3 or not all(c.isalnum() or c == "_" for c in uname):
        raise HTTPException(status_code=400, detail={"error_code": "INVALID_USERNAME", "message": "用户名需为 3-32 位字母、数字或下划线"})
    if len(password) < 6:
        raise HTTPException(status_code=400, detail={"error_code": "WEAK_PASSWORD", "message": "密码长度至少 6 位"})
    now = utc_iso()
    duplicate_exists = False
    with db.write_tx() as conn:
        exists = conn.execute("SELECT id FROM users WHERE username = ?", (uname,)).fetchone()
        if exists:
            duplicate_exists = True
        else:
            cur = conn.execute(
                "INSERT INTO users (username, display_name, password_hash, role, created_at) VALUES (?, ?, ?, 'student', ?)",
                (uname, display_name.strip(), hash_password(password), now),
            )
            uid = cur.lastrowid
            token = secrets.token_hex(24)
            conn.execute("INSERT INTO sessions (token, user_id, created_at) VALUES (?, ?, ?)", (token, uid, now))
            return {
                "token": token,
                "user_id": uid,
                "username": uname,
                "display_name": display_name.strip(),
                "role": "student",
            }

    if duplicate_exists:
        with db.write_tx() as conn:
            seq_now = get_global_seq(conn)
            record_audit(
                conn,
                seq=seq_now,
                actor_id=None,
                actor_name=uname,
                action="AUTH_REGISTER_CONFLICT",
                resource_id=None,
                entity_type="user",
                entity_id=uname,
                outcome="CONFLICT",
                detail={"reason": "USERNAME_EXISTS", "username": uname},
            )
        raise HTTPException(
            status_code=409,
            detail={
                "error_code": "USERNAME_EXISTS",
                "message": f"用户名 {uname} 已被注册",
                "server_seq": seq_now,
            },
        )


def logout_user(db: Database, authorization: Optional[str]) -> Dict[str, Any]:
    if authorization and authorization.startswith("Bearer "):
        token = authorization.split(" ", 1)[1].strip()
        with db.write_tx() as conn:
            conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
    return {"logged_out": True}
