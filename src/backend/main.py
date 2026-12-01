"""FastAPI application entrypoint for LabSync (HTTP REST + WebSocket + SPA hosting)."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, Optional

import os
import socket
from fastapi import Depends, FastAPI, Header, Query, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from .auth import authenticate_user, logout_user, register_user, require_admin_role, resolve_user_from_token
from .db import Database
from .schemas import (
    EmergencyCreateRequest,
    IdlePostCreateRequest,
    LoginRequest,
    RegisterRequest,
    QuotaUpdateRequest,
    ReservationCreateRequest,
    ReservationRenewRequest,
    ReservationUpdateRequest,
    ResourceCreateRequest,
    ResourceStatusUpdateRequest,
    ResourceUpdateRequest,
    VersionOnlyRequest,
    WaitlistCreateRequest,
    model_to_dict,
)
from .services import (
    approve_emergency_request,
    checkin_reservation,
    claim_idle_post,
    close_idle_post,
    compute_utilization_stats,
    create_emergency_request,
    create_idle_post,
    create_reservation,
    create_resource,
    export_stats_csv,
    get_full_snapshot,
    join_waitlist,
    query_audit_logs,
    reclaim_expired_reservations,
    release_reservation_cas,
    renew_reservation,
    update_quota_rules,
    update_reservation_cas,
    update_resource,
    update_resource_status,
)
from .sync import SyncBroadcaster

FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"


def create_app(db_path: Optional[str] = None, enable_background_reclaimer: bool = True) -> FastAPI:
    db = Database(db_path=db_path)
    broadcaster = SyncBroadcaster()

    @asynccontextmanager
    async def lifespan(app_instance: FastAPI):
        if enable_background_reclaimer:
            async def _loop() -> None:
                while True:
                    await asyncio.sleep(30)
                    try:
                        events = reclaim_expired_reservations(db)
                        if events:
                            await broadcaster.broadcast_many(events)
                    except Exception:
                        pass

            app_instance.state.reclaimer_task = asyncio.create_task(_loop())
        try:
            yield
        finally:
            task = getattr(app_instance.state, "reclaimer_task", None)
            if task:
                task.cancel()

    app = FastAPI(title="LabSync — 课题组算力与实验设备协同调度系统", version="1.2.0", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def no_cache_static(request, call_next):
        response = await call_next(request)
        if request.url.path == "/" or request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        if response.status_code == 409 and request.url.path.startswith("/api/"):
            try:
                await broadcaster.broadcast({"type": "audit_refresh"})
            except Exception:
                pass
        return response

    app.state.db = db
    app.state.broadcaster = broadcaster
    app.state.reclaimer_task = None

    def current_user(authorization: Optional[str] = Header(default=None)) -> Dict[str, Any]:
        return resolve_user_from_token(db, authorization)

    def admin_user(user: Dict[str, Any] = Depends(current_user)) -> Dict[str, Any]:
        return require_admin_role(user)

    # ---------- Auth (Story 1.1) ----------
    @app.post("/api/auth/login")
    async def api_login(req: LoginRequest) -> Dict[str, Any]:
        return authenticate_user(db, req.username, req.password)

    @app.post("/api/auth/register", status_code=201)
    async def api_register(req: RegisterRequest) -> Dict[str, Any]:
        return register_user(db, req.username, req.display_name, req.password)

    @app.post("/api/auth/logout")
    async def api_logout(authorization: Optional[str] = Header(default=None)) -> Dict[str, Any]:
        return logout_user(db, authorization)

    # ---------- State Snapshot & WebSocket (Story 3.1, 3.2, 3.3) ----------
    @app.get("/api/network/info")
    async def api_network_info() -> Dict[str, Any]:
        lan_ip = os.environ.get("LABSYNC_LAN_IP")
        if not lan_ip:
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                try:
                    s.connect(("10.255.255.255", 1))
                    lan_ip = s.getsockname()[0]
                finally:
                    s.close()
            except Exception:
                lan_ip = "127.0.0.1"
        port = os.environ.get("LABSYNC_PORT", "8000")
        return {
            "lan_ip": lan_ip,
            "port": int(port),
            "lan_url": f"http://{lan_ip}:{port}",
            "docs_url": f"http://{lan_ip}:{port}/docs",
            "active_ws_clients": broadcaster.active_count,
        }

    @app.get("/api/state/snapshot")
    async def api_snapshot() -> Dict[str, Any]:
        return get_full_snapshot(db)

    @app.websocket("/ws")
    async def ws_endpoint(websocket: WebSocket) -> None:
        await broadcaster.connect(websocket)
        try:
            while True:
                msg = await websocket.receive_text()
                if msg == "ping":
                    await websocket.send_json({"type": "pong"})
        except WebSocketDisconnect:
            await broadcaster.disconnect(websocket)
        except Exception:
            await broadcaster.disconnect(websocket)

    # ---------- Resources & Quota (Story 1.2, 1.3) ----------
    @app.post("/api/resources", status_code=201)
    async def api_create_resource(
        req: ResourceCreateRequest, user: Dict[str, Any] = Depends(admin_user)
    ) -> Dict[str, Any]:
        result, events = create_resource(db, user, model_to_dict(req))
        await broadcaster.broadcast_many(events)
        return result

    @app.put("/api/resources/{resource_id}")
    async def api_update_resource(
        resource_id: str, req: ResourceUpdateRequest, user: Dict[str, Any] = Depends(admin_user)
    ) -> Dict[str, Any]:
        result, events = update_resource(db, user, resource_id, model_to_dict(req))
        await broadcaster.broadcast_many(events)
        return result

    @app.patch("/api/resources/{resource_id}/status")
    async def api_update_resource_status(
        resource_id: str, req: ResourceStatusUpdateRequest, user: Dict[str, Any] = Depends(admin_user)
    ) -> Dict[str, Any]:
        result, events = update_resource_status(db, user, resource_id, req.status)
        await broadcaster.broadcast_many(events)
        return result

    @app.put("/api/quota")
    async def api_update_quota(
        req: QuotaUpdateRequest, user: Dict[str, Any] = Depends(admin_user)
    ) -> Dict[str, Any]:
        result, events = update_quota_rules(db, user, model_to_dict(req))
        await broadcaster.broadcast_many(events)
        return result

    # ---------- Reservations & Optimistic Lock (Story 2.1, 2.2, 2.4) ----------
    @app.post("/api/reservations", status_code=201)
    async def api_create_reservation(
        req: ReservationCreateRequest,
        user: Dict[str, Any] = Depends(current_user),
        idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    ) -> Dict[str, Any]:
        result, events = create_reservation(db, user, model_to_dict(req), idempotency_key=idempotency_key)
        await broadcaster.broadcast_many(events)
        return result

    @app.patch("/api/reservations/{reservation_id}")
    async def api_update_reservation(
        reservation_id: int,
        req: ReservationUpdateRequest,
        user: Dict[str, Any] = Depends(current_user),
    ) -> Dict[str, Any]:
        result, events = update_reservation_cas(db, user, reservation_id, model_to_dict(req))
        await broadcaster.broadcast_many(events)
        return result

    @app.post("/api/reservations/{reservation_id}/release")
    async def api_release_reservation(
        reservation_id: int,
        req: VersionOnlyRequest,
        user: Dict[str, Any] = Depends(current_user),
    ) -> Dict[str, Any]:
        result, events = release_reservation_cas(db, user, reservation_id, req.expected_version)
        await broadcaster.broadcast_many(events)
        return result

    @app.post("/api/reservations/{reservation_id}/checkin")
    async def api_checkin_reservation(
        reservation_id: int,
        req: VersionOnlyRequest,
        user: Dict[str, Any] = Depends(current_user),
    ) -> Dict[str, Any]:
        result, events = checkin_reservation(db, user, reservation_id, req.expected_version)
        await broadcaster.broadcast_many(events)
        return result

    @app.post("/api/reservations/{reservation_id}/renew")
    async def api_renew_reservation(
        reservation_id: int,
        req: ReservationRenewRequest,
        user: Dict[str, Any] = Depends(current_user),
    ) -> Dict[str, Any]:
        result, events = renew_reservation(db, user, reservation_id, req.expected_version, req.extend_hours)
        await broadcaster.broadcast_many(events)
        return result

    @app.post("/api/admin/reclaim")
    async def api_trigger_reclaim(user: Dict[str, Any] = Depends(admin_user)) -> Dict[str, Any]:
        events = reclaim_expired_reservations(db)
        await broadcaster.broadcast_many(events)
        return {"reclaimed_events": len(events), "events": events}

    # ---------- Waitlist & Emergency Preemption (Story 2.3, 2.5) ----------
    @app.post("/api/waitlist", status_code=201)
    async def api_join_waitlist(
        req: WaitlistCreateRequest, user: Dict[str, Any] = Depends(current_user)
    ) -> Dict[str, Any]:
        result, events = join_waitlist(db, user, model_to_dict(req))
        await broadcaster.broadcast_many(events)
        return result

    @app.post("/api/emergency-requests", status_code=201)
    async def api_create_emergency(
        req: EmergencyCreateRequest, user: Dict[str, Any] = Depends(current_user)
    ) -> Dict[str, Any]:
        result, events = create_emergency_request(db, user, model_to_dict(req))
        await broadcaster.broadcast_many(events)
        return result

    @app.post("/api/emergency-requests/{request_id}/approve")
    async def api_approve_emergency(
        request_id: int, user: Dict[str, Any] = Depends(admin_user)
    ) -> Dict[str, Any]:
        result, events = approve_emergency_request(db, user, request_id)
        await broadcaster.broadcast_many(events)
        return result

    # ---------- Idle Board (Story 4.3 — Experiment A Control, FR-14) ----------
    @app.post("/api/idle-board", status_code=201)
    async def api_create_idle_post(
        req: IdlePostCreateRequest, user: Dict[str, Any] = Depends(current_user)
    ) -> Dict[str, Any]:
        result, events = create_idle_post(db, user, model_to_dict(req))
        await broadcaster.broadcast_many(events)
        return result

    @app.post("/api/idle-board/{post_id}/claim")
    async def api_claim_idle_post(
        post_id: int, user: Dict[str, Any] = Depends(current_user)
    ) -> Dict[str, Any]:
        result, events = claim_idle_post(db, user, post_id)
        await broadcaster.broadcast_many(events)
        return result

    @app.post("/api/idle-board/{post_id}/close")
    async def api_close_idle_post(
        post_id: int, user: Dict[str, Any] = Depends(current_user)
    ) -> Dict[str, Any]:
        result, events = close_idle_post(db, user, post_id)
        await broadcaster.broadcast_many(events)
        return result

    # ---------- Analytics & Audit Logs (Story 4.1, 4.2, FR-12, FR-13) ----------
    @app.get("/api/stats/utilization")
    async def api_stats_utilization(days: int = Query(7, ge=1, le=90)) -> Dict[str, Any]:
        return compute_utilization_stats(db, days=days)

    @app.get("/api/stats/export.csv")
    async def api_stats_export_csv(days: int = Query(7, ge=1, le=90)) -> PlainTextResponse:
        csv_text = export_stats_csv(db, days=days)
        return PlainTextResponse(
            content=csv_text,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f"attachment; filename=labsync_stats_{days}d.csv"},
        )

    @app.get("/api/audit-logs")
    async def api_audit_logs(
        resource_id: Optional[str] = None,
        action: Optional[str] = None,
        user_id: Optional[int] = None,
        actor_name: Optional[str] = None,
        start_time: Optional[str] = None,
        end_time: Optional[str] = None,
        limit: int = Query(100, ge=1, le=500),
    ) -> Dict[str, Any]:
        return {
            "logs": query_audit_logs(
                db,
                resource_id=resource_id,
                action=action,
                user_id=user_id,
                actor_name=actor_name,
                start_time=start_time,
                end_time=end_time,
                limit=limit,
            )
        }

    # ---------- Static SPA Frontend (ADR-004) ----------
    if FRONTEND_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")

        @app.get("/")
        async def serve_index() -> FileResponse:
            return FileResponse(str(FRONTEND_DIR / "index.html"))

    return app


app = create_app()
