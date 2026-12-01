"""Unit & regression tests covering Epic 1, Epic 2 (2.2-2.5), Epic 4 (4.1-4.2), conflict audit persistence, stats windowing, and FR-13 filters."""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from src.backend.db import utc_iso, utc_now
from src.backend.main import create_app
from src.backend.services import reclaim_expired_reservations


def iso_offset(hours: float) -> str:
    dt = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0) + timedelta(hours=hours)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


class TestCoreStories(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.app = create_app(db_path=self.tmp.name, enable_background_reclaimer=False)
        self.client = TestClient(self.app)
        self.admin_token = self._login("admin", "admin123")
        self.alice_token = self._login("alice", "123456")
        self.bob_token = self._login("bob", "123456")
        self.carol_token = self._login("carol", "123456")

    def tearDown(self) -> None:
        for ext in ("", "-wal", "-shm"):
            p = self.tmp.name + ext
            if os.path.exists(p):
                os.remove(p)

    def _login(self, username: str, password: str) -> str:
        r = self.client.post("/api/auth/login", json={"username": username, "password": password})
        self.assertEqual(r.status_code, 200)
        return r.json()["token"]

    def _headers(self, token: str) -> dict:
        return {"Authorization": f"Bearer {token}"}

    def test_story_1_1_auth_and_rbac(self) -> None:
        r = self.client.post(
            "/api/reservations",
            json={"resource_id": "gpu-a100-1", "title": "no auth", "start_time": iso_offset(10), "end_time": iso_offset(12)},
        )
        self.assertEqual(r.status_code, 401)

        r2 = self.client.post(
            "/api/resources",
            headers=self._headers(self.alice_token),
            json={"id": "gpu-h800-0", "name": "H800 #0", "category": "GPU", "node_host": "node-03", "spec": "80GB", "memory_gb": 80},
        )
        self.assertEqual(r2.status_code, 403)

    def test_story_1_2_resource_and_maintenance_block(self) -> None:
        r = self.client.post(
            "/api/resources",
            headers=self._headers(self.admin_token),
            json={"id": "gpu-h800-0", "name": "H800 #0", "category": "GPU", "node_host": "node-03", "spec": "80GB", "memory_gb": 80},
        )
        self.assertEqual(r.status_code, 201)

        r_maint = self.client.patch(
            "/api/resources/gpu-h800-0/status",
            headers=self._headers(self.admin_token),
            json={"status": "MAINTENANCE"},
        )
        self.assertEqual(r_maint.status_code, 200)

        r_book = self.client.post(
            "/api/reservations",
            headers=self._headers(self.alice_token),
            json={"resource_id": "gpu-h800-0", "title": "blocked", "start_time": iso_offset(20), "end_time": iso_offset(22)},
        )
        self.assertEqual(r_book.status_code, 409)
        self.assertEqual(r_book.json()["detail"]["error_code"], "RESOURCE_UNAVAILABLE")

        # Verify rejected audit persisted
        aud = self.client.get("/api/audit-logs?resource_id=gpu-h800-0&action=RESERVATION_REJECTED").json()["logs"]
        self.assertGreaterEqual(len(aud), 1)
        self.assertEqual(aud[0]["outcome"], "CONFLICT")

    def test_story_1_3_quota_enforcement(self) -> None:
        r_q = self.client.put(
            "/api/quota",
            headers=self._headers(self.admin_token),
            json={
                "max_concurrent_per_user": 2,
                "max_duration_hours": 10,
                "grace_minutes": 15,
                "night_bonus_slots": 0,
                "night_start_hour": 22,
                "night_end_hour": 8,
            },
        )
        self.assertEqual(r_q.status_code, 200)

        r_dur = self.client.post(
            "/api/reservations",
            headers=self._headers(self.carol_token),
            json={"resource_id": "gpu-a100-1", "title": "too long", "start_time": iso_offset(30), "end_time": iso_offset(42)},
        )
        self.assertEqual(r_dur.status_code, 400)
        self.assertEqual(r_dur.json()["detail"]["error_code"], "DURATION_EXCEEDED")

        for res_id in ("gpu-a100-1", "gpu-4090-1"):
            ok = self.client.post(
                "/api/reservations",
                headers=self._headers(self.carol_token),
                json={"resource_id": res_id, "title": "exp", "start_time": iso_offset(30), "end_time": iso_offset(32)},
            )
            self.assertEqual(ok.status_code, 201)

        r_3rd = self.client.post(
            "/api/reservations",
            headers=self._headers(self.carol_token),
            json={"resource_id": "inst-osc-01", "title": "3rd", "start_time": iso_offset(30), "end_time": iso_offset(32)},
        )
        self.assertEqual(r_3rd.status_code, 409)
        self.assertEqual(r_3rd.json()["detail"]["error_code"], "QUOTA_EXCEEDED")

    def test_conflict_audit_persistence_time_version_and_renew(self) -> None:
        """Regression #1: 409 conflicts must not mutate business state AND must durably commit audit records."""
        s, e = iso_offset(40), iso_offset(42)
        r1 = self.client.post(
            "/api/reservations",
            headers=self._headers(self.alice_token),
            json={"resource_id": "gpu-a100-1", "title": "Alice Slot", "start_time": s, "end_time": e},
        )
        self.assertEqual(r1.status_code, 201)
        res_id = r1.json()["reservation"]["id"]

        # 1. Overlapping booking -> 409 TIME_CONFLICT + persisted RESERVATION_CONFLICT audit
        r_conflict = self.client.post(
            "/api/reservations",
            headers=self._headers(self.bob_token),
            json={"resource_id": "gpu-a100-1", "title": "Bob Overlap", "start_time": s, "end_time": e},
        )
        self.assertEqual(r_conflict.status_code, 409)
        self.assertEqual(r_conflict.json()["detail"]["error_code"], "TIME_CONFLICT")

        snap = self.client.get("/api/state/snapshot").json()
        live_on_slot = [x for x in snap["reservations"] if x["resource_id"] == "gpu-a100-1" and x["start_time"] == s and x["status"] in ("PENDING", "ACTIVE")]
        self.assertEqual(len(live_on_slot), 1)
        self.assertEqual(live_on_slot[0]["id"], res_id)

        aud_time = self.client.get("/api/audit-logs?resource_id=gpu-a100-1&action=RESERVATION_CONFLICT").json()["logs"]
        self.assertEqual(len(aud_time), 1)
        self.assertEqual(aud_time[0]["actor_name"], "李明")
        self.assertEqual(aud_time[0]["outcome"], "CONFLICT")
        self.assertEqual(aud_time[0]["detail"]["reason"], "TIME_CONFLICT")

        # 2. Stale-version update -> 409 VERSION_CONFLICT + version stays at v2 + persisted RESERVATION_VERSION_CONFLICT audit
        upd_ok = self.client.patch(
            f"/api/reservations/{res_id}",
            headers=self._headers(self.alice_token),
            json={"expected_version": 1, "title": "Alice Slot v2"},
        )
        self.assertEqual(upd_ok.status_code, 200)
        self.assertEqual(upd_ok.json()["reservation"]["version"], 2)

        upd_stale = self.client.patch(
            f"/api/reservations/{res_id}",
            headers=self._headers(self.alice_token),
            json={"expected_version": 1, "title": "Stale Overwrite"},
        )
        self.assertEqual(upd_stale.status_code, 409)
        self.assertEqual(upd_stale.json()["detail"]["error_code"], "VERSION_CONFLICT")

        snap2 = self.client.get("/api/state/snapshot").json()
        curr = next(x for x in snap2["reservations"] if x["id"] == res_id)
        self.assertEqual(curr["version"], 2)
        self.assertEqual(curr["title"], "Alice Slot v2")

        aud_ver = self.client.get("/api/audit-logs?resource_id=gpu-a100-1&action=RESERVATION_VERSION_CONFLICT").json()["logs"]
        self.assertEqual(len(aud_ver), 1)
        self.assertEqual(aud_ver[0]["detail"]["expected_version"], 1)
        self.assertEqual(aud_ver[0]["detail"]["actual_version"], 2)

        # 3. Renew conflict -> 409 RENEW_CONFLICT + persisted audit + version unchanged
        self.client.post(
            "/api/reservations",
            headers=self._headers(self.bob_token),
            json={"resource_id": "gpu-a100-1", "title": "Next Slot", "start_time": iso_offset(42), "end_time": iso_offset(44)},
        )
        ren_bad = self.client.post(
            f"/api/reservations/{res_id}/renew",
            headers=self._headers(self.alice_token),
            json={"expected_version": 2, "extend_hours": 2},
        )
        self.assertEqual(ren_bad.status_code, 409)
        self.assertEqual(ren_bad.json()["detail"]["error_code"], "RENEW_CONFLICT")
        aud_all_conflicts = self.client.get("/api/audit-logs?resource_id=gpu-a100-1&action=RESERVATION_CONFLICT").json()["logs"]
        self.assertTrue(any(a["detail"].get("reason") == "RENEW_CONFLICT" for a in aud_all_conflicts))

        # 4. Stale checkin -> 409 VERSION_CONFLICT + persisted audit
        chk_bad = self.client.post(
            f"/api/reservations/{res_id}/checkin",
            headers=self._headers(self.alice_token),
            json={"expected_version": 1},
        )
        self.assertEqual(chk_bad.status_code, 409)
        self.assertEqual(chk_bad.json()["detail"]["error_code"], "VERSION_CONFLICT")
        aud_ver2 = self.client.get("/api/audit-logs?resource_id=gpu-a100-1&action=RESERVATION_VERSION_CONFLICT").json()["logs"]
        self.assertEqual(len(aud_ver2), 2)

        # 5. Renew after release -> 409 INVALID_STATE + persisted audit
        rel_ok = self.client.post(
            f"/api/reservations/{res_id}/release",
            headers=self._headers(self.alice_token),
            json={"expected_version": 2},
        )
        self.assertEqual(rel_ok.status_code, 200)
        ren_state = self.client.post(
            f"/api/reservations/{res_id}/renew",
            headers=self._headers(self.alice_token),
            json={"expected_version": 3, "extend_hours": 2},
        )
        self.assertEqual(ren_state.status_code, 409)
        self.assertEqual(ren_state.json()["detail"]["error_code"], "INVALID_STATE")
        aud_rej = self.client.get("/api/audit-logs?resource_id=gpu-a100-1&action=RESERVATION_REJECTED").json()["logs"]
        self.assertTrue(any(a["detail"].get("reason") == "INVALID_STATE" for a in aud_rej))

        # 6. Duplicate emergency approve -> 409 ALREADY_REVIEWED + persisted audit
        em = self.client.post(
            "/api/emergency-requests",
            headers=self._headers(self.bob_token),
            json={"resource_id": "gpu-a100-1", "title": "EmAudit", "reason": "DDL", "start_time": iso_offset(46), "end_time": iso_offset(48)},
        ).json()["emergency_request"]
        self.assertEqual(
            self.client.post(f"/api/emergency-requests/{em['id']}/approve", headers=self._headers(self.admin_token)).status_code,
            200,
        )
        em_dup = self.client.post(f"/api/emergency-requests/{em['id']}/approve", headers=self._headers(self.admin_token))
        self.assertEqual(em_dup.status_code, 409)
        self.assertEqual(em_dup.json()["detail"]["error_code"], "ALREADY_REVIEWED")
        aud_em = self.client.get("/api/audit-logs?resource_id=gpu-a100-1&action=EMERGENCY_REVIEW_CONFLICT").json()["logs"]
        self.assertEqual(len(aud_em), 1)

    def test_story_2_3_waitlist_priority_auto_promotion(self) -> None:
        s, e = iso_offset(50), iso_offset(53)
        r1 = self.client.post(
            "/api/reservations",
            headers=self._headers(self.alice_token),
            json={"resource_id": "gpu-a100-1", "title": "Alice job", "start_time": s, "end_time": e},
        )
        self.assertEqual(r1.status_code, 201)
        res_id = r1.json()["reservation"]["id"]

        self.client.post(
            "/api/waitlist",
            headers=self._headers(self.bob_token),
            json={"resource_id": "gpu-a100-1", "title": "Bob wait", "start_time": s, "end_time": e, "priority": 1},
        )
        self.client.post(
            "/api/waitlist",
            headers=self._headers(self.carol_token),
            json={"resource_id": "gpu-a100-1", "title": "Carol high-pri", "start_time": s, "end_time": e, "priority": 3},
        )

        rel = self.client.post(
            f"/api/reservations/{res_id}/release",
            headers=self._headers(self.alice_token),
            json={"expected_version": 1},
        )
        self.assertEqual(rel.status_code, 200)
        self.assertEqual(rel.json()["promoted_count"], 1)

        snap = self.client.get("/api/state/snapshot").json()
        promoted = [x for x in snap["reservations"] if "[候补递补]" in x["title"] and x["username"] == "carol"]
        self.assertEqual(len(promoted), 1)

    def test_story_2_4_checkin_renew_and_zombie_reclaim(self) -> None:
        past_start = iso_offset(-2)
        past_end = iso_offset(2)
        r = self.client.post(
            "/api/reservations",
            headers=self._headers(self.carol_token),
            json={"resource_id": "inst-sem-01", "title": "No show", "start_time": past_start, "end_time": past_end},
        )
        self.assertEqual(r.status_code, 201)
        zombie_id = r.json()["reservation"]["id"]

        events = reclaim_expired_reservations(self.app.state.db)
        self.assertTrue(any(ev["event_type"] == "RESERVATION_EXPIRED" for ev in events))

        snap = self.client.get("/api/state/snapshot").json()
        zombie = next(x for x in snap["reservations"] if x["id"] == zombie_id)
        self.assertEqual(zombie["status"], "EXPIRED")

        r2 = self.client.post(
            "/api/reservations",
            headers=self._headers(self.bob_token),
            json={"resource_id": "inst-sem-01", "title": "Active job", "start_time": iso_offset(60), "end_time": iso_offset(62)},
        )
        rid = r2.json()["reservation"]["id"]
        c_resp = self.client.post(f"/api/reservations/{rid}/checkin", headers=self._headers(self.bob_token), json={"expected_version": 1})
        self.assertEqual(c_resp.status_code, 200)
        self.assertEqual(c_resp.json()["reservation"]["version"], 2)

        ren = self.client.post(
            f"/api/reservations/{rid}/renew",
            headers=self._headers(self.bob_token),
            json={"expected_version": 2, "extend_hours": 2},
        )
        self.assertEqual(ren.status_code, 200)
        self.assertEqual(ren.json()["reservation"]["version"], 3)

    def test_story_2_5_emergency_preemption(self) -> None:
        s, e = iso_offset(70), iso_offset(74)
        normal = self.client.post(
            "/api/reservations",
            headers=self._headers(self.bob_token),
            json={"resource_id": "gpu-a100-1", "title": "Routine run", "start_time": s, "end_time": e},
        ).json()["reservation"]

        em = self.client.post(
            "/api/emergency-requests",
            headers=self._headers(self.carol_token),
            json={"resource_id": "gpu-a100-1", "title": "NeurIPS Rebuttal", "reason": "Rebuttal DDL in 6h", "start_time": s, "end_time": e},
        )
        self.assertEqual(em.status_code, 201)
        req_id = em.json()["emergency_request"]["id"]

        ap = self.client.post(f"/api/emergency-requests/{req_id}/approve", headers=self._headers(self.admin_token))
        self.assertEqual(ap.status_code, 200)
        self.assertIn(normal["id"], ap.json()["preempted_ids"])

    def test_story_4_1_effective_hours_window_and_csv_parity(self) -> None:
        """Regression #3: future booking=0h, cross-window counts overlap only, early release counts actual used only, API==CSV."""
        now = utc_now().replace(microsecond=0)
        with self.app.state.db.write_tx() as conn:
            # Clear seeded reservations so calculations are exact
            conn.execute("DELETE FROM reservations")
            alice_id = conn.execute("SELECT id FROM users WHERE username='alice'").fetchone()[0]
            bob_id = conn.execute("SELECT id FROM users WHERE username='bob'").fetchone()[0]

            # 1. Future PENDING booking 9 days ahead -> must contribute 0.0h to 7d stats
            conn.execute(
                """
                INSERT INTO reservations (resource_id, user_id, title, start_time, end_time, status, version, checked_in_at, created_at, updated_at)
                VALUES ('gpu-a100-1', ?, 'Future 9d', ?, ?, 'PENDING', 1, NULL, ?, ?)
                """,
                (alice_id, utc_iso(now + timedelta(days=9)), utc_iso(now + timedelta(days=9, hours=2)), utc_iso(now), utc_iso(now)),
            )
            # 2. Cross-window COMPLETED booking: [now-8d, now-6d] -> overlap with [now-7d, now] is exactly 24.0h
            conn.execute(
                """
                INSERT INTO reservations (resource_id, user_id, title, start_time, end_time, status, version, checked_in_at, created_at, updated_at)
                VALUES ('gpu-4090-1', ?, 'Cross Window', ?, ?, 'COMPLETED', 2, ?, ?, ?)
                """,
                (alice_id, utc_iso(now - timedelta(days=8)), utc_iso(now - timedelta(days=6)), utc_iso(now - timedelta(days=8)), utc_iso(now - timedelta(days=8)), utc_iso(now - timedelta(days=6))),
            )
            # 3. Early RELEASED booking: booked 6h [now-4h, now+2h], checked in at now-4h, released at now-3h -> actual used = 1.0h
            conn.execute(
                """
                INSERT INTO reservations (resource_id, user_id, title, start_time, end_time, status, version, checked_in_at, created_at, updated_at)
                VALUES ('inst-osc-01', ?, 'Early Release', ?, ?, 'RELEASED', 2, ?, ?, ?)
                """,
                (bob_id, utc_iso(now - timedelta(hours=4)), utc_iso(now + timedelta(hours=2)), utc_iso(now - timedelta(hours=4)), utc_iso(now - timedelta(hours=5)), utc_iso(now - timedelta(hours=3))),
            )
            # 4. EXPIRED booking inside 7d window -> 0h effective, counts toward Bob's no-show rate (1/2 = 50%)
            conn.execute(
                """
                INSERT INTO reservations (resource_id, user_id, title, start_time, end_time, status, version, checked_in_at, created_at, updated_at)
                VALUES ('inst-sem-01', ?, 'Expired', ?, ?, 'EXPIRED', 2, NULL, ?, ?)
                """,
                (bob_id, utc_iso(now - timedelta(days=1)), utc_iso(now - timedelta(days=1) + timedelta(hours=2)), utc_iso(now - timedelta(days=2)), utc_iso(now - timedelta(days=1))),
            )

        st = self.client.get("/api/stats/utilization?days=7").json()
        res_map = {r["resource_id"]: r for r in st["resources"]}
        self.assertEqual(res_map["gpu-a100-1"]["booked_hours"], 0.0)
        self.assertAlmostEqual(res_map["gpu-4090-1"]["booked_hours"], 24.0, delta=0.1)
        self.assertAlmostEqual(res_map["inst-osc-01"]["booked_hours"], 1.0, delta=0.1)

        mem_map = {m["username"]: m for m in st["members"]}
        self.assertAlmostEqual(mem_map["bob"]["effective_hours"], 1.0, delta=0.1)
        self.assertEqual(mem_map["bob"]["no_show_rate_pct"], 50.0)

        # CSV export matches API figures for the same window
        csv_r = self.client.get("/api/stats/export.csv?days=7")
        self.assertEqual(csv_r.status_code, 200)
        self.assertIn("text/csv", csv_r.headers["content-type"])
        self.assertIn(f"RESOURCE,gpu-4090-1,RTX 4090 #1,{res_map['gpu-4090-1']['booked_hours']}", csv_r.text)
        self.assertIn(f"MEMBER,bob,李明,{mem_map['bob']['effective_hours']},50.0%", csv_r.text)

    def test_story_4_2_audit_combined_filters_fr13(self) -> None:
        """FR-13: combined filter by resource_id, action, user_id, start_time, end_time."""
        t_before = utc_iso(utc_now() - timedelta(minutes=1))
        r = self.client.post(
            "/api/reservations",
            headers=self._headers(self.bob_token),
            json={"resource_id": "inst-osc-01", "title": "Filter Test", "start_time": iso_offset(45), "end_time": iso_offset(46)},
        )
        self.assertEqual(r.status_code, 201)
        bob_id = r.json()["reservation"]["user_id"]
        t_after = utc_iso(utc_now() + timedelta(minutes=1))

        filtered = self.client.get(
            f"/api/audit-logs?resource_id=inst-osc-01&action=RESERVATION_CREATED&user_id={bob_id}&start_time={t_before}&end_time={t_after}"
        ).json()["logs"]
        self.assertEqual(len(filtered), 1)
        self.assertEqual(filtered[0]["actor_id"], bob_id)
        self.assertEqual(filtered[0]["resource_id"], "inst-osc-01")

        # Out-of-range time filter returns empty
        future_start = utc_iso(utc_now() + timedelta(hours=1))
        empty = self.client.get(f"/api/audit-logs?resource_id=inst-osc-01&start_time={future_start}").json()["logs"]
        self.assertEqual(len(empty), 0)



    def test_story_1_1_register_login_and_logout(self) -> None:
        reg = self.client.post(
            "/api/auth/register",
            json={"username": "zhangwei", "display_name": "张伟", "password": "password123"},
        )
        self.assertEqual(reg.status_code, 201)
        new_tok = reg.json()["token"]
        self.assertEqual(reg.json()["role"], "student")

        # Duplicate username -> 409
        dup = self.client.post(
            "/api/auth/register",
            json={"username": "zhangwei", "display_name": "张伟2", "password": "password123"},
        )
        self.assertEqual(dup.status_code, 409)

        # New user can book
        ok = self.client.post(
            "/api/reservations",
            headers=self._headers(new_tok),
            json={"resource_id": "inst-sem-01", "title": "New User Run", "start_time": iso_offset(48), "end_time": iso_offset(49)},
        )
        self.assertEqual(ok.status_code, 201)

        # Logout revokes token -> 401
        lo = self.client.post("/api/auth/logout", headers=self._headers(new_tok))
        self.assertEqual(lo.status_code, 200)
        after = self.client.post(
            "/api/reservations",
            headers=self._headers(new_tok),
            json={"resource_id": "inst-sem-01", "title": "After Logout", "start_time": iso_offset(49), "end_time": iso_offset(50)},
        )
        self.assertEqual(after.status_code, 401)



    def test_lan_network_info_endpoint(self) -> None:
        r = self.client.get("/api/network/info")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertIn("lan_url", body)
        self.assertIn("docs_url", body)
        self.assertIn("active_ws_clients", body)



    def test_quota_spanning_non_overlapping_bookings_peak_concurrency(self) -> None:
        """Regression: two non-overlapping slots + one spanning slot has peak concurrency 2 (allowed when limit=2)."""
        self.client.put(
            "/api/quota",
            headers=self._headers(self.admin_token),
            json={"max_concurrent_per_user": 2, "max_duration_hours": 24, "grace_minutes": 15, "night_bonus_slots": 0, "night_start_hour": 22, "night_end_hour": 8},
        )
        # Slot A: [100h, 101h), Slot B: [102h, 103h) on gpu-a100-1 (non-overlapping)
        r1 = self.client.post("/api/reservations", headers=self._headers(self.carol_token), json={"resource_id": "gpu-a100-1", "title": "A", "start_time": iso_offset(100), "end_time": iso_offset(101)})
        r2 = self.client.post("/api/reservations", headers=self._headers(self.carol_token), json={"resource_id": "gpu-a100-1", "title": "B", "start_time": iso_offset(102), "end_time": iso_offset(103)})
        self.assertEqual(r1.status_code, 201)
        self.assertEqual(r2.status_code, 201)
        # Spanning slot C: [99h, 104h) on gpu-4090-1 -> peak concurrent is 2 (A+C or B+C), must succeed!
        r3 = self.client.post("/api/reservations", headers=self._headers(self.carol_token), json={"resource_id": "gpu-4090-1", "title": "Span", "start_time": iso_offset(99), "end_time": iso_offset(104)})
        self.assertEqual(r3.status_code, 201)
        # 4th slot D: [100h, 101h) on inst-osc-01 -> peak concurrent becomes 3 (A+C+D) > 2 -> 409 QUOTA_EXCEEDED
        r4 = self.client.post("/api/reservations", headers=self._headers(self.carol_token), json={"resource_id": "inst-osc-01", "title": "Exceed", "start_time": iso_offset(100), "end_time": iso_offset(101)})
        self.assertEqual(r4.status_code, 409)
        self.assertEqual(r4.json()["detail"]["error_code"], "QUOTA_EXCEEDED")



    def test_story_1_2_edit_existing_resource_profile(self) -> None:
        """FR-02: admin can edit existing resource name/spec/host/memory_gb and broadcast global_seq."""
        seq_before = self.client.get("/api/state/snapshot").json()["global_seq"]
        r = self.client.put(
            "/api/resources/gpu-4090-1",
            headers=self._headers(self.admin_token),
            json={"name": "RTX 4090 #1 (Upgraded)", "node_host": "node-gpu-02-rackB", "spec": "NVIDIA RTX 4090 24GB · WaterCooled", "memory_gb": 24},
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["resource"]["name"], "RTX 4090 #1 (Upgraded)")
        self.assertEqual(r.json()["seq"], seq_before + 1)

        # Student cannot edit -> 403
        r_forbid = self.client.put(
            "/api/resources/gpu-4090-1",
            headers=self._headers(self.alice_token),
            json={"name": "Illegal Edit"},
        )
        self.assertEqual(r_forbid.status_code, 403)

    def test_story_2_4_completed_reservation_triggers_waitlist_promotion(self) -> None:
        """FR-06/07: when an ACTIVE reservation reaches end_time and completes, eligible waitlist entry is auto-promoted."""
        s_old, e_old = iso_offset(-3), iso_offset(-1)
        r = self.client.post(
            "/api/reservations",
            headers=self._headers(self.alice_token),
            json={"resource_id": "inst-osc-01", "title": "Finishing Run", "start_time": s_old, "end_time": e_old},
        )
        self.assertEqual(r.status_code, 201)
        rid = r.json()["reservation"]["id"]
        self.client.post(f"/api/reservations/{rid}/checkin", headers=self._headers(self.alice_token), json={"expected_version": 1})

        # Bob is waiting on an overlapping slot that is freed once Alice's run completes
        w = self.client.post(
            "/api/waitlist",
            headers=self._headers(self.bob_token),
            json={"resource_id": "inst-osc-01", "title": "After Completion", "start_time": iso_offset(-2), "end_time": iso_offset(1), "priority": 2},
        )
        self.assertEqual(w.status_code, 201)

        events = reclaim_expired_reservations(self.app.state.db)
        ev_types = [ev["event_type"] for ev in events]
        self.assertIn("RESERVATION_COMPLETED", ev_types)
        self.assertIn("WAITLIST_PROMOTED", ev_types)


if __name__ == "__main__":
    unittest.main()
