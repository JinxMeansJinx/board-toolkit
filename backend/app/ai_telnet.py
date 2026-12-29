"""供 AI / MCP 使用的可编程 Telnet 会话：expect(pattern, timeout) / send / close。

与 Web 终端复用同一个 TelnetSession（真实 TCP + IAC 协商），额外提供：
- 带游标的输出缓冲（每次成功 expect 后可取回"自上次以来"的输出）
- 每会话一把锁，串行化 expect/send
- 超时返回已累积输出，方便 AI 看到提示符后调整正则
"""
import asyncio
import re
import time
import uuid

from .telnet_session import TelnetSession


class AiTelnetSession:
    def __init__(self) -> None:
        self.id = ""
        self.host = ""
        self.port = 0
        self.board_id: str | None = None
        self.session: TelnetSession | None = None
        self.lock = asyncio.Lock()
        self._text = ""
        self._cursor = 0
        self.closed = False
        self.created = time.time()

    @classmethod
    async def open(cls, host: str, port: int, board_id: str | None = None,
                   timeout: float = 5.0) -> "AiTelnetSession":
        inst = cls()
        inst.id = uuid.uuid4().hex[:10]
        inst.host = host
        inst.port = port
        inst.board_id = board_id
        inst.session = await TelnetSession.open(host, port, timeout=timeout, on_data=inst._append)
        return inst

    def _append(self, text: str) -> None:
        self._text += text
        if len(self._text) > 200_000:
            cut = len(self._text) - 100_000
            self._text = self._text[cut:]
            self._cursor = max(0, self._cursor - cut)

    def _since_cursor(self) -> str:
        out = self._text[self._cursor:]
        return out[-4000:]

    def _consume_all(self) -> str:
        out = self._since_cursor()
        self._cursor = len(self._text)
        return out

    def peek_tail(self, limit: int = 2000) -> str:
        return self._text[-limit:]

    async def wait_initial(self, wait: float = 1.0) -> str:
        """连接建立后稍等，尽量把服务端欢迎/协商后的首个提示带回给调用方。"""
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline and not self._text:
            await asyncio.sleep(0.05)
        return self._consume_all()

    async def expect(self, pattern: str, timeout: float = 5.0, consume: bool = True) -> dict:
        try:
            regex = re.compile(pattern, re.MULTILINE)
        except re.error as exc:
            raise ValueError(f"非法正则表达式: {exc}") from exc
        async with self.lock:
            if self.closed or self.session is None:
                return {"matched": False, "eof": True, "timeout": False, "output": "", "error": "会话已关闭"}
            deadline = time.monotonic() + max(0.05, timeout)
            while True:
                m = regex.search(self.session.buf)
                if m:
                    if consume:
                        self.session.buf = self.session.buf[m.end():]
                    out = self._consume_all() if consume else self._since_cursor()
                    return {"matched": True, "match": m.group(0), "timeout": False,
                            "output": out[-4000:]}
                if self.session.eof:
                    return {"matched": False, "eof": True, "timeout": False, "output": self._since_cursor()}
                if time.monotonic() >= deadline:
                    out = self._since_cursor()[-4000:]
                    return {"matched": False, "timeout": True, "eof": False, "output": out,
                            "hint": "pattern 未匹配；可查看 output 中的实际提示符，换用更宽松的正则后重试"}
                await asyncio.sleep(0.02)

    async def send(self, text: str, newline: bool = True) -> dict:
        async with self.lock:
            if self.closed or self.session is None:
                raise RuntimeError("会话已关闭")
            if newline:
                await self.session.send_line(text)
            else:
                await self.session.send_raw(text.encode("utf-8"))
            return {"sent": True, "bytes": len(text.encode("utf-8")) + (2 if newline else 0)}

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        if self.session is not None:
            await self.session.close()

    def info(self) -> dict:
        return {"session_id": self.id, "host": self.host, "port": self.port,
                "board_id": self.board_id, "closed": self.closed,
                "created": self.created}
