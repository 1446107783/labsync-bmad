"""High-concurrency race tests: 20-way slot contention, Idempotency-Key, and 10-way CAS update (ADR-001, ADR-006)."""

from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

import httpx

from src.backend.main import create_app


def make_async_client(app) -> httpx.AsyncClient:
    """Compatible with both httpx < 0.28 (app=app) and httpx >= 0.28 (ASGITransport)."""
    if hasattr(httpx, "ASGITransport"):
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
    return httpx.AsyncClient(app=app, base_url="http://test")


def iso_offset(hours: float) -> str:
    dt = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0) + timedelta(hours=hours)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


class TestConcurrencyControl(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.app = create_app(db_path=self.tmp.name, enable_background_reclaimer=False)

    def tearDown(self) -> None:
        for ext in ("", "-wal", "-shm"):
            p = self.tmp.name + ext
            if os.path.exists(p):
                os.remove(p)

    def test_20_way_concurrent_booking_zero_double_spend(self) -> None:
        async def _run() -> None:
            async with make_async_client(self.app) as client:
                tokens = []
                for uname in ("alice", "bob", "carol", "dave"):
                    r = await client.post("/api/auth/login", json={"username": uname, "password": "123456"})
                    tokens.append(r.json()["token"])

                start_iso, end_iso = iso_offset(80), iso_offset(83)

                async def attempt(idx: int) -> httpx.Response:
                    tok = tokens[idx % len(tokens)]
                    return await client.post(
                        "/api/reservations",
                        headers={"Authorization": f"Bearer {tok}"},
                        json={
                            "resource_id": "gpu-a100-1",
                            "title": f"Race-{idx}",
                            "start_time": start_iso,
                            "end_time": end_iso,
                        },
                    )

                responses = await asyncio.gather(*[attempt(i) for i in range(20)])
                created = [r for r in responses if r.status_code == 201]
                conflicts = [r for r in responses if r.status_code == 409]

                self.assertEqual(len(created), 1, f"Expected strictly 1 winner, got {len(created)}")
                self.assertEqual(len(conflicts), 19, f"Expected strictly 19 conflicts, got {len(conflicts)}")
                for c in conflicts:
                    detail = c.json()["detail"]
                    self.assertEqual(detail["error_code"], "TIME_CONFLICT")
                    self.assertIn("conflict_holder", detail)

                # Verify all 19 rejected conflict audits persisted
                aud = (await client.get("/api/audit-logs?resource_id=gpu-a100-1&action=RESERVATION_CONFLICT")).json()["logs"]
                self.assertEqual(len(aud), 19)

        asyncio.run(_run())

    def test_idempotency_key_prevents_duplicate_booking(self) -> None:
        async def _run() -> None:
            async with make_async_client(self.app) as client:
                tok = (await client.post("/api/auth/login", json={"username": "alice", "password": "123456"})).json()["token"]
                payload = {
                    "resource_id": "gpu-4090-1",
                    "title": "Idempotent Job",
                    "start_time": iso_offset(90),
                    "end_time": iso_offset(92),
                }
                headers = {"Authorization": f"Bearer {tok}", "Idempotency-Key": "idem-unique-001"}
                r1 = await client.post("/api/reservations", headers=headers, json=payload)
                r2 = await client.post("/api/reservations", headers=headers, json=payload)
                self.assertEqual(r1.status_code, 201)
                self.assertEqual(r2.status_code, 201)
                self.assertEqual(r1.json()["reservation"]["id"], r2.json()["reservation"]["id"])

        asyncio.run(_run())

    def test_10_way_concurrent_cas_update_zero_lost_update(self) -> None:
        """Story 2.2 (Experiment A Treatment): 10 concurrent edits on version=1 -> 1 wins, 9 get 409 VERSION_CONFLICT."""
        async def _run() -> None:
            async with make_async_client(self.app) as client:
                admin_tok = (await client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})).json()["token"]
                alice_tok = (await client.post("/api/auth/login", json={"username": "alice", "password": "123456"})).json()["token"]
                create_r = await client.post(
                    "/api/reservations",
                    headers={"Authorization": f"Bearer {alice_tok}"},
                    json={
                        "resource_id": "gpu-a100-1",
                        "title": "Initial Title",
                        "start_time": iso_offset(100),
                        "end_time": iso_offset(102),
                    },
                )
                self.assertEqual(create_r.status_code, 201)
                res_id = create_r.json()["reservation"]["id"]

                async def edit(idx: int) -> httpx.Response:
                    tok = alice_tok if idx % 2 == 0 else admin_tok
                    return await client.patch(
                        f"/api/reservations/{res_id}",
                        headers={"Authorization": f"Bearer {tok}"},
                        json={"expected_version": 1, "title": f"Concurrent Edit {idx}"},
                    )

                responses = await asyncio.gather(*[edit(i) for i in range(10)])
                ok = [r for r in responses if r.status_code == 200]
                conflicts = [r for r in responses if r.status_code == 409]

                self.assertEqual(len(ok), 1)
                self.assertEqual(ok[0].json()["reservation"]["version"], 2)
                self.assertEqual(len(conflicts), 9)
                for c in conflicts:
                    detail = c.json()["detail"]
                    self.assertEqual(detail["error_code"], "VERSION_CONFLICT")
                    self.assertEqual(detail["latest_snapshot"]["version"], 2)

                aud = (await client.get("/api/audit-logs?resource_id=gpu-a100-1&action=RESERVATION_VERSION_CONFLICT")).json()["logs"]
                self.assertEqual(len(aud), 9)

        asyncio.run(_run())



    def test_10_way_concurrent_owner_transfer_and_release_cas(self) -> None:
        """Regression: owner 10-way concurrent transfer & release both yield 1x200 + 9x409 VERSION_CONFLICT + 9 persisted audits."""
        async def _run() -> None:
            async with make_async_client(self.app) as client:
                alice_tok = (await client.post("/api/auth/login", json={"username": "alice", "password": "123456"})).json()["token"]
                bob_id = (await client.post("/api/auth/login", json={"username": "bob", "password": "123456"})).json()["user_id"]

                # A. 10-way concurrent owner transfer
                c1 = await client.post(
                    "/api/reservations",
                    headers={"Authorization": f"Bearer {alice_tok}"},
                    json={"resource_id": "gpu-a100-1", "title": "Transfer Race", "start_time": iso_offset(110), "end_time": iso_offset(112)},
                )
                rid1 = c1.json()["reservation"]["id"]
                t_resps = await asyncio.gather(*[
                    client.patch(
                        f"/api/reservations/{rid1}",
                        headers={"Authorization": f"Bearer {alice_tok}"},
                        json={"expected_version": 1, "transfer_to_user_id": bob_id},
                    )
                    for _ in range(10)
                ])
                t_ok = [r for r in t_resps if r.status_code == 200]
                t_409 = [r for r in t_resps if r.status_code == 409]
                self.assertEqual(len(t_ok), 1)
                self.assertEqual(len(t_409), 9)
                for r in t_409:
                    self.assertEqual(r.json()["detail"]["error_code"], "VERSION_CONFLICT")
                    self.assertEqual(r.json()["detail"]["latest_snapshot"]["version"], 2)

                # B. 10-way concurrent release
                c2 = await client.post(
                    "/api/reservations",
                    headers={"Authorization": f"Bearer {alice_tok}"},
                    json={"resource_id": "gpu-4090-1", "title": "Release Race", "start_time": iso_offset(115), "end_time": iso_offset(117)},
                )
                rid2 = c2.json()["reservation"]["id"]
                r_resps = await asyncio.gather(*[
                    client.post(
                        f"/api/reservations/{rid2}/release",
                        headers={"Authorization": f"Bearer {alice_tok}"},
                        json={"expected_version": 1},
                    )
                    for _ in range(10)
                ])
                r_ok = [r for r in r_resps if r.status_code == 200]
                r_409 = [r for r in r_resps if r.status_code == 409]
                self.assertEqual(len(r_ok), 1)
                self.assertEqual(len(r_409), 9)
                for r in r_409:
                    self.assertEqual(r.json()["detail"]["error_code"], "VERSION_CONFLICT")
                    self.assertEqual(r.json()["detail"]["latest_snapshot"]["version"], 2)

                aud_rel = (await client.get("/api/audit-logs?resource_id=gpu-4090-1&action=RESERVATION_VERSION_CONFLICT")).json()["logs"]
                self.assertEqual(len(aud_rel), 9)

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
