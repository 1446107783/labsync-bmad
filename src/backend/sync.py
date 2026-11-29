"""WebSocket connection pool and global_seq broadcaster (ADR-002)."""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Set
from fastapi import WebSocket


class SyncBroadcaster:
    """Manages active WebSocket clients and broadcasts post-commit global_seq events."""

    def __init__(self) -> None:
        self._connections: Set[WebSocket] = set()
        self._lock = asyncio.Lock()

    async def connect(self, websocket: WebSocket) -> None:
        await websocket.accept()
        async with self._lock:
            self._connections.add(websocket)

    async def disconnect(self, websocket: WebSocket) -> None:
        async with self._lock:
            self._connections.discard(websocket)

    async def broadcast(self, event: Dict[str, Any]) -> None:
        """Broadcast a single committed event with its monotonic seq."""
        async with self._lock:
            targets = list(self._connections)

        stale: List[WebSocket] = []
        for ws in targets:
            try:
                await ws.send_json(event)
            except Exception:
                stale.append(ws)

        if stale:
            async with self._lock:
                for ws in stale:
                    self._connections.discard(ws)

    async def broadcast_many(self, events: List[Dict[str, Any]]) -> None:
        for ev in events:
            await self.broadcast(ev)

    @property
    def active_count(self) -> int:
        return len(self._connections)
