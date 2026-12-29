"""进程内事件总线：核心逻辑 publish，WebSocket 连接 subscribe；日志保留最近历史供 AI/MCP 查询。"""
import asyncio
import time
from collections import deque
from typing import Any


class EventBus:
    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue] = set()
        self._logs: deque[dict] = deque(maxlen=500)

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=500)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subscribers.discard(q)

    def publish(self, type_: str, **payload: Any) -> None:
        event = {"type": type_, "payload": payload, "ts": time.time()}
        if type_ == "log":
            self._logs.append(event)
        for q in list(self._subscribers):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                pass

    def recent_logs(self, limit: int = 50, scope: str | None = None,
                    board_id: str | None = None) -> list[dict]:
        items = list(self._logs)
        if scope:
            items = [e for e in items if e["payload"].get("scope") == scope]
        if board_id:
            items = [e for e in items if e["payload"].get("board_id") == board_id]
        return items[-max(1, min(limit, 500)):]
