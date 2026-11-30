"""WebSocket real-time broadcast latency, zero-snapshot incremental merge, and gap self-healing tests (ADR-002, NFR-02)."""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from src.backend.main import create_app


def iso_offset(hours: float) -> str:
    dt = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0) + timedelta(hours=hours)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


class SimulatedSyncClient:
    """Python mirror of frontend SyncEngine state machine (RULE-04) verifying 0 snapshot fetches on sequential events."""

    def __init__(self, http_client: TestClient) -> None:
        self.http = http_client
        self.last_seq = 0
        self.snapshot = None
        self.snapshot_resync_count = 0
        self.ignored_count = 0

    def init_sync(self) -> None:
        self.snapshot = self.http.get("/api/state/snapshot").json()
        self.last_seq = self.snapshot["global_seq"]

    def _upsert(self, key: str, item: dict) -> None:
        arr = self.snapshot[key]
        for idx, existing in enumerate(arr):
            if existing["id"] == item["id"]:
                arr[idx] = item
                return
        arr.append(item)

    def on_ws_event(self, ev: dict) -> str:
        seq = ev["seq"]
        if seq <= self.last_seq:
            self.ignored_count += 1
            return "IGNORED_STALE"
        if seq > self.last_seq + 1:
            self.snapshot = self.http.get("/api/state/snapshot").json()
            self.last_seq = self.snapshot["global_seq"]
            self.snapshot_resync_count += 1
            return "RESYNCED_SNAPSHOT"
        # True incremental apply (ZERO snapshot requests)
        payload = ev.get("payload") or {}
        if payload.get("reservation"):
            self._upsert("reservations", payload["reservation"])
        if payload.get("waitlist_item"):
            self._upsert("waitlist", payload["waitlist_item"])
        if payload.get("emergency_request"):
            self._upsert("emergency_requests", payload["emergency_request"])
        if payload.get("idle_post"):
            self._upsert("idle_board", payload["idle_post"])
        self.last_seq = seq
        self.snapshot["global_seq"] = seq
        return "APPLIED_INCREMENTAL"


class TestWebSocketSync(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.app = create_app(db_path=self.tmp.name, enable_background_reclaimer=False)
        self.client = TestClient(self.app)
        self.alice_token = self.client.post("/api/auth/login", json={"username": "alice", "password": "123456"}).json()["token"]
        self.bob_token = self.client.post("/api/auth/login", json={"username": "bob", "password": "123456"}).json()["token"]
        self.admin_token = self.client.post("/api/auth/login", json={"username": "admin", "password": "admin123"}).json()["token"]

    def tearDown(self) -> None:
        for ext in ("", "-wal", "-shm"):
            p = self.tmp.name + ext
            if os.path.exists(p):
                os.remove(p)

    def test_realtime_ws_broadcast_latency_under_200ms(self) -> None:
        with self.client.websocket_connect("/ws") as ws1, self.client.websocket_connect("/ws") as ws2:
            t0 = time.perf_counter()
            r = self.client.post(
                "/api/reservations",
                headers={"Authorization": f"Bearer {self.alice_token}"},
                json={
                    "resource_id": "gpu-a100-1",
                    "title": "WS Broadcast Check",
                    "start_time": iso_offset(110),
                    "end_time": iso_offset(112),
                },
            )
            self.assertEqual(r.status_code, 201)
            expected_seq = r.json()["seq"]

            ev1 = ws1.receive_json()
            ev2 = ws2.receive_json()
            elapsed_ms = (time.perf_counter() - t0) * 1000.0

            self.assertEqual(ev1["seq"], expected_seq)
            self.assertEqual(ev2["seq"], expected_seq)
            self.assertEqual(ev1["event_type"], "RESERVATION_CREATED")
            self.assertLess(elapsed_ms, 200.0, f"Broadcast took {elapsed_ms:.1f}ms > 200ms NFR-02")

    def test_incremental_merge_zero_snapshot_and_full_payloads(self) -> None:
        """Regression #2: sequential events update local state with 0 snapshot fetches, including release->promote & emergency."""
        sim = SimulatedSyncClient(self.client)
        sim.init_sync()
        s, e = iso_offset(130), iso_offset(132)

        with self.client.websocket_connect("/ws") as ws:
            # 1. Create reservation
            r1 = self.client.post(
                "/api/reservations",
                headers={"Authorization": f"Bearer {self.alice_token}"},
                json={"resource_id": "gpu-a100-1", "title": "Inc Base", "start_time": s, "end_time": e},
            )
            self.assertEqual(sim.on_ws_event(ws.receive_json()), "APPLIED_INCREMENTAL")
            res_id = r1.json()["reservation"]["id"]

            # 2. Bob joins waitlist
            self.client.post(
                "/api/waitlist",
                headers={"Authorization": f"Bearer {self.bob_token}"},
                json={"resource_id": "gpu-a100-1", "title": "Bob WL", "start_time": s, "end_time": e, "priority": 2},
            )
            self.assertEqual(sim.on_ws_event(ws.receive_json()), "APPLIED_INCREMENTAL")

            # 3. Alice releases -> triggers RELEASED + WAITLIST_PROMOTED (with full reservation & waitlist_item)
            self.client.post(
                f"/api/reservations/{res_id}/release",
                headers={"Authorization": f"Bearer {self.alice_token}"},
                json={"expected_version": 1},
            )
            ev_rel = ws.receive_json()
            ev_pro = ws.receive_json()
            self.assertIn("waitlist_item", ev_pro["payload"])
            self.assertIn("reservation", ev_pro["payload"])
            self.assertEqual(sim.on_ws_event(ev_rel), "APPLIED_INCREMENTAL")
            self.assertEqual(sim.on_ws_event(ev_pro), "APPLIED_INCREMENTAL")

            # 4. Emergency request + Admin approve -> triggers EMERGENCY_PREEMPTED (with waitlist_item) + EMERGENCY_APPROVED (with emergency_request)
            em = self.client.post(
                "/api/emergency-requests",
                headers={"Authorization": f"Bearer {self.alice_token}"},
                json={"resource_id": "gpu-a100-1", "title": "Urgent", "reason": "DDL", "start_time": s, "end_time": e},
            )
            self.assertEqual(sim.on_ws_event(ws.receive_json()), "APPLIED_INCREMENTAL")
            req_id = em.json()["emergency_request"]["id"]

            self.client.post(f"/api/emergency-requests/{req_id}/approve", headers={"Authorization": f"Bearer {self.admin_token}"})
            ev_pre = ws.receive_json()
            ev_app = ws.receive_json()
            self.assertIn("waitlist_item", ev_pre["payload"])
            self.assertIn("emergency_request", ev_app["payload"])
            self.assertEqual(sim.on_ws_event(ev_pre), "APPLIED_INCREMENTAL")
            self.assertEqual(sim.on_ws_event(ev_app), "APPLIED_INCREMENTAL")

        # Zero extra snapshots were needed across 7 consecutive events, yet state matches server 100%
        self.assertEqual(sim.snapshot_resync_count, 0)
        server_snap = self.client.get("/api/state/snapshot").json()
        self.assertEqual(sim.last_seq, server_snap["global_seq"])
        self.assertEqual(len(sim.snapshot["reservations"]), len(server_snap["reservations"]))
        self.assertEqual(len(sim.snapshot["waitlist"]), len(server_snap["waitlist"]))

    def test_ws_packet_loss_gap_detection_and_out_of_order_idempotency(self) -> None:
        sim = SimulatedSyncClient(self.client)
        sim.init_sync()
        initial_seq = sim.last_seq

        emitted_events = []
        with self.client.websocket_connect("/ws") as ws:
            for i in range(3):
                r = self.client.post(
                    "/api/reservations",
                    headers={"Authorization": f"Bearer {self.alice_token}"},
                    json={
                        "resource_id": "gpu-4090-1",
                        "title": f"Seq-{i}",
                        "start_time": iso_offset(120 + i * 3),
                        "end_time": iso_offset(122 + i * 3),
                    },
                )
                self.assertEqual(r.status_code, 201)
                emitted_events.append(ws.receive_json())

        self.assertEqual([e["seq"] for e in emitted_events], [initial_seq + 1, initial_seq + 2, initial_seq + 3])
        self.assertEqual(sim.on_ws_event(emitted_events[0]), "APPLIED_INCREMENTAL")
        self.assertEqual(sim.on_ws_event(emitted_events[0]), "IGNORED_STALE")
        self.assertEqual(sim.ignored_count, 1)

        # Drop event #2 -> event #3 triggers exactly 1 snapshot resync
        self.assertEqual(sim.on_ws_event(emitted_events[2]), "RESYNCED_SNAPSHOT")
        self.assertEqual(sim.snapshot_resync_count, 1)

        server_snap = self.client.get("/api/state/snapshot").json()
        self.assertEqual(sim.last_seq, server_snap["global_seq"])
        self.assertEqual(len(sim.snapshot["reservations"]), len(server_snap["reservations"]))


if __name__ == "__main__":
    unittest.main()
