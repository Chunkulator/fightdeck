"""Tiny in-memory pub/sub for live updates. One process only (fine for local dev / single
Railway/Fly instance); swap for Redis pub/sub if we ever scale to multiple backend instances."""
import asyncio
import json
from collections import defaultdict

from fastapi import WebSocket


class WSHub:
    def __init__(self) -> None:
        self.channels: dict[str, set[WebSocket]] = defaultdict(set)
        self.lock = asyncio.Lock()

    async def connect(self, channel: str, ws: WebSocket) -> None:
        await ws.accept()
        async with self.lock:
            self.channels[channel].add(ws)

    async def disconnect(self, channel: str, ws: WebSocket) -> None:
        async with self.lock:
            self.channels[channel].discard(ws)

    async def broadcast(self, channel: str, message: dict) -> None:
        dead = []
        for ws in list(self.channels.get(channel, [])):
            try:
                await ws.send_text(json.dumps(message))
            except Exception:
                dead.append(ws)
        if dead:
            async with self.lock:
                for ws in dead:
                    self.channels[channel].discard(ws)


hub = WSHub()
