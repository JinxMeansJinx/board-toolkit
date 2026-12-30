"""Telnet 会话：后台读循环 + 可等待的 expect，供自动流程与交互终端共用。"""
import asyncio
import re
import time
from typing import Callable

from .telnet_codec import TelnetCodec, negotiation_reply


class ExpectTimeout(asyncio.TimeoutError):
    pass


class TelnetSession:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                 on_data: Callable[[str], None] | None = None) -> None:
        self.reader = reader
        self.writer = writer
        self.on_data = on_data
        self.codec = TelnetCodec()
        self.buf = ""
        self.eof = False
        self._err: Exception | None = None
        self._pump_task = asyncio.create_task(self._pump())

    @classmethod
    async def open(cls, host: str, port: int, timeout: float = 3.0,
                   on_data: Callable[[str], None] | None = None) -> "TelnetSession":
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=timeout)
        return cls(reader, writer, on_data=on_data)

    async def _pump(self) -> None:
        try:
            while True:
                data = await self.reader.read(4096)
                if not data:
                    break
                clean, events = self.codec.feed(data)
                if events:
                    reply = negotiation_reply(events)
                    if reply:
                        self.writer.write(reply)
                        try:
                            await self.writer.drain()
                        except Exception:
                            pass
                if clean:
                    text = clean.decode("utf-8", errors="replace")
                    self.buf += text
                    if len(self.buf) > 65536:
                        self.buf = self.buf[-32768:]
                    if self.on_data:
                        self.on_data(text)
        except asyncio.CancelledError:
            pass
        except Exception as exc:  # noqa: BLE001
            self._err = exc
        finally:
            self.eof = True

    async def expect(self, pattern: str, timeout: float = 5.0, consume: bool = True) -> re.Match:
        regex = re.compile(pattern, re.MULTILINE)
        deadline = time.monotonic() + timeout
        while True:
            m = regex.search(self.buf)
            if m:
                if consume:
                    self.buf = self.buf[m.end():]
                return m
            if self.eof:
                raise ConnectionError(f"连接已关闭（等待 /{pattern}/ 时）")
            if time.monotonic() >= deadline:
                raise ExpectTimeout(f"等待 /{pattern}/ 超时，尾部输出: {self.buf[-200:]!r}")
            await asyncio.sleep(0.02)

    async def send_line(self, text: str) -> None:
        self.writer.write(text.encode("utf-8") + b"\r\n")
        await self.writer.drain()

    async def send_raw(self, data: bytes, drain: bool = True) -> None:
        self.writer.write(data)
        if not drain:
            # 交互输入每次按键都 drain 代价高；仅在发送缓冲积压时才等待背压
            transport = getattr(self.writer, "transport", None)
            pending = transport.get_write_buffer_size() if transport else 0
            if pending <= 65536:
                return
        await self.writer.drain()

    async def close(self) -> None:
        self._pump_task.cancel()
        try:
            self.writer.close()
            await self.writer.wait_closed()
        except Exception:
            pass
