"""Experiment A control group test: Story 4.3 Idle Compute Board concurrent claim & close (FR-14)."""

from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

import httpx

from src.backend.main import create_app


def make_async_client(app) -> httpx.AsyncClient:
    if hasattr(httpx, "ASGITransport"):
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
    return httpx.AsyncClient(app=app, base_url="http://test")


def iso_offset(hours: float) -> str:
    dt = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0) + timedelta(hours=hours)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


class TestExperimentAIdleBoard(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.app = create_app(db_path=self.tmp.name, enable_background_reclaimer=False)

    def tearDown(self) -> None:
        for ext in ("", "-wal", "-shm"):
            p = self.tmp.name + ext
            if os.path.exists(p):
                os.remove(p)

    def test_story_4_3_idle_board_10_way_concurrent_claim(self) -> None:
        async def _run() -> None:
            async with make_async_client(self.app) as client:
                alice_tok = (await client.post("/api/auth/login", json={"username": "alice", "password": "123456"})).json()["token"]
                bob_tok = (await client.post("/api/auth/login", json={"username": "bob", "password": "123456"})).json()["token"]
                carol_tok = (await client.post("/api/auth/login", json={"username": "carol", "password": "123456"})).json()["token"]

                post_r = await client.post(
                    "/api/idle-board",
                    headers={"Authorization": f"Bearer {alice_tok}"},
                    json={"resource_id": "gpu-4090-1", "note": "Free for 3h", "available_until": iso_offset(4)},
                )
                self.assertEqual(post_r.status_code, 201)
                post_id = post_r.json()["idle_post"]["id"]
                seq_before = post_r.json()["seq"]

                async def claim(idx: int) -> httpx.Response:
                    tok = bob_tok if idx % 2 == 0 else carol_tok
                    return await client.post(
                        f"/api/idle-board/{post_id}/claim",
                        headers={"Authorization": f"Bearer {tok}"},
                    )

                responses = await asyncio.gather(*[claim(i) for i in range(10)])
                ok = [r for r in responses if r.status_code == 200]
                conflicts = [r for r in responses if r.status_code == 409]

                self.assertEqual(len(ok), 1)
                self.assertEqual(len(conflicts), 9)
                self.assertEqual(ok[0].json()["seq"], seq_before + 1)
                for c in conflicts:
                    self.assertEqual(c.json()["detail"]["error_code"], "ALREADY_CLAIMED")

        asyncio.run(_run())

    def test_story_4_3_idle_board_close_permission_and_concurrent_close_vs_claim(self) -> None:
        """FR-14: only poster/admin can close; concurrent close vs claim allows strictly one winner."""
        async def _run() -> None:
            async with make_async_client(self.app) as client:
                alice_tok = (await client.post("/api/auth/login", json={"username": "alice", "password": "123456"})).json()["token"]
                bob_tok = (await client.post("/api/auth/login", json={"username": "bob", "password": "123456"})).json()["token"]
                carol_tok = (await client.post("/api/auth/login", json={"username": "carol", "password": "123456"})).json()["token"]

                post_r = await client.post(
                    "/api/idle-board",
                    headers={"Authorization": f"Bearer {alice_tok}"},
                    json={"resource_id": "gpu-4090-1", "note": "Close race", "available_until": iso_offset(5)},
                )
                post_id = post_r.json()["idle_post"]["id"]

                # Non-poster student trying to close -> 403
                r_forbid = await client.post(
                    f"/api/idle-board/{post_id}/close",
                    headers={"Authorization": f"Bearer {carol_tok}"},
                )
                self.assertEqual(r_forbid.status_code, 403)

                # Concurrent poster close vs Bob claim -> strictly 1 succeeds (200), 1 gets 409
                r_close, r_claim = await asyncio.gather(
                    client.post(f"/api/idle-board/{post_id}/close", headers={"Authorization": f"Bearer {alice_tok}"}),
                    client.post(f"/api/idle-board/{post_id}/claim", headers={"Authorization": f"Bearer {bob_tok}"}),
                )
                codes = sorted([r_close.status_code, r_claim.status_code])
                self.assertEqual(codes, [200, 409])

                snap = (await client.get("/api/state/snapshot")).json()
                post_final = next(p for p in snap["idle_board"] if p["id"] == post_id)
                self.assertIn(post_final["status"], ("CLOSED", "CLAIMED"))

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
