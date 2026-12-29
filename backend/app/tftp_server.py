"""真实可用的 TFTP 服务端（UDP，RRQ + blksize/tsize OACK + 进度回调）。

PC 做服务端，单板执行 `tftp -g -l ... -r ... <PC_IP>` 来拉取固件。
"""
import asyncio
import struct
from pathlib import Path
from typing import Callable

from .bus import EventBus

OP_RRQ, OP_WRQ, OP_DATA, OP_ACK, OP_ERROR, OP_OACK = 1, 2, 3, 4, 5, 6


class TftpServer:
    def __init__(self, bus: EventBus, root_dir: Path, preferred_port: int, fallback_port: int,
                 bind_host: str = "0.0.0.0", host: str = "127.0.0.1",
                 resolve_board: Callable[[tuple[str, int]], str | None] | None = None) -> None:
        self.bus = bus
        self.root_dir = Path(root_dir).resolve()
        self.preferred_port = preferred_port
        self.fallback_port = fallback_port
        self.bind_host = bind_host
        self.host = host
        self.resolve_board = resolve_board or (lambda _addr: None)
        self.port: int | None = None
        self.transport: asyncio.DatagramTransport | None = None
        self._transfers: dict[int, "_Transfer"] = {}
        self.error = ""

    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        last_err: Exception | None = None
        for port in (self.preferred_port, self.fallback_port):
            try:
                transport, _ = await loop.create_datagram_endpoint(
                    lambda: _TftpListener(self), local_addr=(self.bind_host, port))
                self.transport = transport
                self.port = port
                return
            except OSError as exc:
                last_err = exc
        self.error = f"TFTP 端口绑定失败: {last_err}"
        raise OSError(self.error)

    async def stop(self) -> None:
        for t in list(self._transfers.values()):
            t.cancel()
        self._transfers.clear()
        if self.transport:
            self.transport.close()
            self.transport = None

    # ---- 协议入口 ----
    def on_datagram(self, data: bytes, addr: tuple[str, int], transport: asyncio.DatagramTransport) -> None:
        if len(data) < 4:
            return
        opcode = struct.unpack("!H", data[:2])[0]
        if opcode == OP_WRQ:
            self._send_error(transport, addr, 2, "WRQ not supported in demo")
            return
        if opcode != OP_RRQ:
            self._send_error(transport, addr, 4, "Illegal TFTP operation")
            return
        parts = data[2:].split(b"\x00")
        filename = parts[0].decode("utf-8", errors="replace").replace("\\", "/")
        name = Path(filename).name
        if not name or ".." in filename.split("/"):
            self._send_error(transport, addr, 2, "Access violation")
            return
        path = (self.root_dir / name).resolve()
        if path.parent != self.root_dir or not path.is_file():
            self._send_error(transport, addr, 1, "File not found")
            return
        opts: dict[str, str] = {}
        i = 2
        while i + 1 < len(parts):
            key = parts[i].decode("ascii", errors="ignore").lower()
            val = parts[i + 1].decode("ascii", errors="ignore")
            if not key:
                break
            opts[key] = val
            i += 2
        data_bytes = path.read_bytes()
        board_id = self.resolve_board(addr)
        self._emit_progress(board_id, name, 0, len(data_bytes), False, True)
        self._log(board_id, f"收到 RRQ 请求: {name}（来自 {addr[0]}:{addr[1]}，{len(data_bytes)} 字节）")
        asyncio.create_task(self._spawn_transfer(name, data_bytes, addr, opts, board_id))

    async def _spawn_transfer(self, filename: str, data: bytes, addr: tuple[str, int],
                              opts: dict[str, str], board_id: str | None) -> None:
        loop = asyncio.get_running_loop()
        holder: dict[str, "_Transfer"] = {}

        def factory() -> "_Transfer":
            t = _Transfer(self, filename, data, addr, board_id, opts)
            holder["t"] = t
            return t

        try:
            transport, _ = await loop.create_datagram_endpoint(factory, local_addr=("0.0.0.0", 0))
        except OSError:
            self._emit_progress(board_id, filename, 0, len(data), True, False)
            return
        t = holder["t"]
        self._transfers[id(t)] = t

    def _send_error(self, transport: asyncio.DatagramTransport, addr: tuple[str, int], code: int, msg: str) -> None:
        transport.sendto(struct.pack("!HH", OP_ERROR, code) + msg.encode("utf-8") + b"\x00", addr)

    def _emit_progress(self, board_id: str | None, filename: str, sent: int, total: int,
                       done: bool, ok: bool) -> None:
        percent = 100 if (done and ok) else (0 if total <= 0 else int(sent * 100 / total))
        self.bus.publish("tftp.progress", board_id=board_id, filename=filename, sent=sent,
                         total=total, percent=percent, done=done, ok=ok)
        if done:
            if ok:
                self._log(board_id, f"TFTP 传输完成: {filename}（{total} 字节）")
            else:
                self._log(board_id, f"TFTP 传输失败: {filename}", level="error")

    def _log(self, board_id: str | None, text: str, level: str = "info") -> None:
        self.bus.publish("log", scope="tftp", board_id=board_id, level=level, text=text)

    def _transfer_done(self, transfer: "_Transfer") -> None:
        self._transfers.pop(id(transfer), None)

    def cancel_if_board_reset(self, board_id: str) -> None:
        for t in list(self._transfers.values()):
            if t.board_id == board_id:
                t.cancel()

    def info(self) -> dict:
        return {"host": self.host, "port": self.port, "root": str(self.root_dir)}


class _TftpListener(asyncio.DatagramProtocol):
    def __init__(self, server: TftpServer) -> None:
        self.server = server
        self.transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport: asyncio.DatagramTransport) -> None:
        self.transport = transport

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        if self.transport:
            self.server.on_datagram(data, addr, self.transport)


class _Transfer(asyncio.DatagramProtocol):
    RETRIES = 5

    def __init__(self, server: TftpServer, filename: str, data: bytes,
                 client_addr: tuple[str, int], board_id: str | None, opts: dict[str, str]) -> None:
        self.server = server
        self.filename = filename
        self.data = data
        self.total = len(data)
        self.client_addr = client_addr
        self.board_id = board_id
        self.transport: asyncio.DatagramTransport | None = None
        self.oack_parts: list[bytes] = []
        self.blksize = 512
        if "blksize" in opts:
            try:
                self.blksize = max(8, min(1468, int(opts["blksize"])))
            except ValueError:
                self.blksize = 1468
            self.oack_parts += [b"blksize", str(self.blksize).encode()]
        if "tsize" in opts:
            self.oack_parts += [b"tsize", str(self.total).encode()]
        self.oack_pending = bool(self.oack_parts)
        self.block = 0
        self.last_len = 0
        self.last_packet = b""
        self.finished = False
        self.retries = 0
        self._timer: asyncio.TimerHandle | None = None

    def _send(self, pkt: bytes, retransmit: bool = False) -> None:
        if self.transport is None or self.finished:
            return
        self.last_packet = pkt
        if not retransmit:
            self.retries = 0
        self.transport.sendto(pkt, self.client_addr)
        if self._timer:
            self._timer.cancel()
        self._timer = asyncio.get_running_loop().call_later(1.0, self._on_timeout)

    def _on_timeout(self) -> None:
        if self.finished:
            return
        self.retries += 1
        if self.retries > self.RETRIES:
            self._finish(False)
            return
        self._send(self.last_packet, retransmit=True)

    def _send_data(self, block: int) -> None:
        start = (block - 1) * self.blksize
        chunk = self.data[start:start + self.blksize]
        self.block = block
        self.last_len = len(chunk)
        self._send(struct.pack("!HH", OP_DATA, block & 0xFFFF) + chunk)

    def _send_oack(self) -> None:
        pkt = struct.pack("!H", OP_OACK) + b"".join(p + b"\x00" for p in self.oack_parts)
        self.oack_pending = True
        self._send(pkt)

    def connection_made(self, transport) -> None:  # type: ignore[override]
        self.transport = transport
        if self.oack_parts:
            self._send_oack()
        else:
            self._send_data(1)

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        if self.finished or len(data) < 4:
            return
        op = struct.unpack("!H", data[:2])[0]
        if op == OP_ERROR:
            self._finish(False)
            return
        if op != OP_ACK:
            return
        ack = struct.unpack("!H", data[2:4])[0]
        if self._timer:
            self._timer.cancel()
            self._timer = None
        if self.oack_pending:
            if ack == 0:
                self.oack_pending = False
                self._send_data(1)
            return
        if ack != (self.block & 0xFFFF):
            return
        done = self.last_len < self.blksize
        acked = self.total if done else min(self.block * self.blksize, self.total)
        self.server._emit_progress(self.board_id, self.filename, acked, self.total, done, True)
        if done:
            self._finish(True)
            return
        self._send_data(self.block + 1)

    def _finish(self, ok: bool) -> None:
        if self.finished:
            return
        self.finished = True
        if self._timer:
            self._timer.cancel()
            self._timer = None
        if not ok:
            self.server._emit_progress(self.board_id, self.filename, 0, self.total, True, False)
        self.server._transfer_done(self)
        if self.transport:
            try:
                self.transport.close()
            except Exception:
                pass

    def cancel(self) -> None:
        self._finish(False)
