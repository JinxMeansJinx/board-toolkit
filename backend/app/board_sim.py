"""虚拟单板：真 TCP Telnet 服务端（走真实 IAC 协商与帧格式）+ 真实 UDP TFTP 客户端。

没有单板也能把整条链路跑通：扫描 → Telnet 登录（WAP → su → Dopra Linux）
→ 二次验证（SN / MAC / 自定义口令）→ tftp -g 拉固件（真实 UDP）→ md5sum 校验。
"""
import asyncio
import hashlib
import posixpath
import re
import socket
import struct
import time
import zlib

from . import config
from .bus import EventBus
from .models import Board
from .telnet_codec import IAC, OPT_ECHO, OPT_SGA, WILL, TelnetCodec
from .tftp_server import OP_ACK, OP_DATA, OP_ERROR, OP_OACK, OP_RRQ

VERSION_TEXT = (
    "Linux WAP 4.19.152 #1 SMP PREEMPT Wed Dec 20 10:00:00 CST 2026 armv7l GNU/Linux\n"
    "Dopra Linux (DEMO board simulator)"
)

WAP_HELP = (
    "  su                 switch to SU_WAP mode\r\n"
    "  shell              enter Dopra Linux shell\r\n"
    "  display version    show board version\r\n"
    "  exit               close session\r\n"
)

SHELL_HELP = (
    "  ls                 list directories\r\n"
    "  cat <file>         show file content\r\n"
    "  md5sum <file>      print md5 of file\r\n"
    "  tftp -g -l <local> -r <remote> <server>   pull file from tftp server\r\n"
    "  reboot             reboot board\r\n"
    "  exit               back to WAP\r\n"
)

TFTP_RE = re.compile(r"^tftp\s+-g\b.*\s-l\s+(\S+).*\s-r\s+(\S+).*\s(\S+)$")


def _norm2fa(kind: str, value: str) -> str:
    value = value.strip()
    if kind == "mac":
        return re.sub(r"[^0-9A-Fa-f]", "", value).upper()
    if kind == "sn":
        return value.upper()
    return value


def _normalize_path(path: str) -> str:
    if not path.startswith("/"):
        path = "/" + path
    return posixpath.normpath(path)


def _seed_fs(board: Board) -> dict[str, bytes]:
    return {
        "/proc/version": VERSION_TEXT.encode(),
        "/etc/version": f"{board.model} V5R021C00S160\nbuild: Dec 20 2026\n".encode(),
        "/mnt/jffs2/hw_boardinfo": (
            f'obj.id = "0x0000001b" ; obj.value = "{board.model}" ;\n'
            f"SN  = {board.sn}\nMAC = {board.mac}\n"
        ).encode(),
    }


class BoardSimulator:
    def __init__(self, boards: list[Board], bus: EventBus, tftp, demo_mode: bool = True) -> None:
        self.demo_mode = demo_mode
        self.boards = {b.id: b for b in boards}
        self.order = [b.id for b in boards]
        self.bus = bus
        self.tftp = tftp
        self.initial = {b.id: (b.status, b.firmware, b.message) for b in boards}
        self.runtimes: dict[str, dict] = {}
        self.tftp_addr_map: dict[tuple[str, int], str] = {}
        self._up_events = {b.id: asyncio.Event() for b in boards}
        self._flash_buf: dict = {}
        self._flash_transport = None
        for b in boards:
            if b.status != "recovery":
                self._up_events[b.id].set()
            self.runtimes[b.id] = {"fs": _seed_fs(b), "server": None, "writers": set(), "up": False}

    # ---------- 生命周期 ----------
    async def start(self) -> None:
        if not self.demo_mode:
            return
        for bid in self.order:
            if self.boards[bid].status != "recovery":
                await self.start_telnet(bid)
        loop = asyncio.get_running_loop()
        self._flash_transport, _ = await loop.create_datagram_endpoint(
            lambda: _RecoveryProtocol(self), local_addr=(config.FLASH_HOST, config.FLASH_PORT))

    async def stop(self) -> None:
        if self._flash_transport:
            self._flash_transport.close()
            self._flash_transport = None
        for bid in list(self.runtimes):
            await self.stop_telnet(bid)

    async def reset_all(self) -> None:
        for bid in self.order:
            await self.stop_telnet(bid)
            rt = self.runtimes[bid]
            b = self.boards[bid]
            rt["fs"] = _seed_fs(b)
            status, firmware, message = self.initial[bid]
            b.status, b.firmware, b.message = status, firmware, message
        self._flash_buf.clear()
        self.tftp_addr_map.clear()
        if self.demo_mode:
            for bid in self.order:
                b = self.boards[bid]
                if b.status != "recovery":
                    await self.start_telnet(bid)

    def add_board(self, board: Board) -> None:
        """运行时登记一块真机单板（来自配置或扫 IP 结果）。"""
        if board.id in self.boards:
            raise ValueError(f"单板 id 已存在: {board.id}")
        self.boards[board.id] = board
        self.order.append(board.id)
        self.initial[board.id] = (board.status, board.firmware, board.message)
        self.runtimes[board.id] = {"fs": _seed_fs(board), "server": None, "writers": set(), "up": False}
        self._up_events[board.id] = asyncio.Event()
        if board.status != "recovery":
            self._up_events[board.id].set()

    def remove_board(self, board_id: str) -> None:
        """移除运行时登记的真机单板（演示内置板不可移除）。"""
        b = self.boards.get(board_id)
        if b is None or b.source != "real":
            raise ValueError("只能移除运行时登记的真机单板")
        self.boards.pop(board_id, None)
        self.order.remove(board_id)
        self.runtimes.pop(board_id, None)
        self.initial.pop(board_id, None)
        self._up_events.pop(board_id, None)
        self.tftp_addr_map = {k: v for k, v in self.tftp_addr_map.items() if v != board_id}

    def resolve_real_tftp_board(self, addr: tuple[str, int]) -> str | None:
        """真机模式：按 TFTP 客户端源 IP 关联到已登记单板。"""
        for bid in self.order:
            b = self.boards[bid]
            if b.source == "real" and b.ip == addr[0]:
                return bid
        return None

    def snapshot_payload(self) -> dict:
        return {"boards": [self.boards[bid].public() for bid in self.order]}

    async def start_telnet(self, board_id: str) -> None:
        if not self.demo_mode:
            return
        rt = self.runtimes[board_id]
        b = self.boards[board_id]
        if rt.get("server") is not None:
            rt["up"] = True
            self._up_events[board_id].set()
            return
        # 端口交给系统分配（127.0.0.1:0）：避免与主机上其他程序占用固定端口冲突（Windows 会报 WinError 10013）
        server = await asyncio.start_server(
            lambda r, w: self._handle_telnet(b, r, w), config.SIM_HOST, 0)
        b.telnet_port = server.sockets[0].getsockname()[1]
        rt["server"] = server
        rt["up"] = True
        self._up_events[board_id].set()
        self.bus.publish("log", scope="sim", board_id=board_id, level="info",
                         text=f"单板 Telnet 服务已监听 {config.SIM_HOST}:{b.telnet_port}")

    async def stop_telnet(self, board_id: str) -> None:
        if not self.demo_mode:
            return
        rt = self.runtimes[board_id]
        self._up_events[board_id].clear()
        rt["up"] = False
        self.boards[board_id].telnet_port = 0
        server = rt.get("server")
        rt["server"] = None
        for w in list(rt["writers"]):
            try:
                w.close()
            except Exception:
                pass
        rt["writers"].clear()
        if server is not None:
            server.close()
            try:
                await server.wait_closed()
            except Exception:
                pass

    def is_telnet_up(self, board_id: str) -> bool:
        if not self.demo_mode:
            # 真机：轻量同步 TCP 探测（workflow 里用异步版本避免阻塞事件循环）
            b = self.boards.get(board_id)
            if b is None:
                return False
            try:
                s = socket.create_connection((b.ip, b.telnet_port), timeout=0.3)
                s.close()
                return True
            except OSError:
                return False
        rt = self.runtimes.get(board_id)
        return bool(rt and rt.get("server") is not None and rt["up"])

    async def wait_telnet_up(self, board_id: str, timeout: float = 15.0) -> bool:
        if self.is_telnet_up(board_id):
            return True
        try:
            await asyncio.wait_for(self._up_events[board_id].wait(), timeout)
        except asyncio.TimeoutError:
            return False
        return self.is_telnet_up(board_id)

    def resolve_tftp_board(self, addr: tuple[str, int]) -> str | None:
        return self.tftp_addr_map.get((addr[0], addr[1]))

    # ---------- 组播冲包（占位协议：BFL1 分片 + CRC32） ----------
    def on_flash_packet(self, data: bytes, addr: tuple[str, int]) -> None:
        if len(data) < 14:
            return
        magic, seq, total, crc, clen = struct.unpack("!4sHHIH", data[:14])
        if magic != b"BFL1" or total <= 0 or seq >= total:
            return
        buf = self._flash_buf
        if seq == 0:
            buf.clear()
            buf.update({"total": total, "crc": crc, "chunks": {}})
        if buf.get("total") != total:
            return
        buf["chunks"][seq] = data[14:14 + clen]
        if len(buf["chunks"]) != total:
            return
        full = b"".join(buf["chunks"][i] for i in range(total))
        valid = (zlib.crc32(full) & 0xFFFFFFFF) == crc
        buf.clear()
        if valid:
            asyncio.create_task(self._on_flash_complete())

    async def _on_flash_complete(self) -> None:
        targets = [bid for bid in self.order if not self.is_telnet_up(bid)]
        if not targets:
            self.bus.publish("log", scope="sim", board_id=None, level="warn",
                             text="收到组播冲包数据，但没有处于待恢复状态的单板")
            return
        for bid in targets:
            b = self.boards[bid]
            self.bus.publish("log", scope="sim", board_id=bid, level="info",
                             text=f"单板 {b.name} 收到完整冲包数据（CRC32 校验通过），正在写入并重启...")
        await asyncio.sleep(0.5)
        for bid in targets:
            try:
                await self.start_telnet(bid)
            except Exception as exc:  # noqa: BLE001
                self.bus.publish("log", scope="sim", board_id=bid, level="error",
                                 text=f"单板 {self.boards[bid].name} 重启失败，Telnet 无法监听: {exc}")
                continue
            self.bus.publish("board.updated", board=self.boards[bid].public())

    # ---------- Telnet 服务端（虚拟单板侧的 telnetd） ----------
    async def _handle_telnet(self, board: Board, reader: asyncio.StreamReader,
                             writer: asyncio.StreamWriter) -> None:
        rt = self.runtimes[board.id]
        rt["writers"].add(writer)
        codec = TelnetCodec()
        writer.write(bytes([IAC, WILL, OPT_ECHO, IAC, WILL, OPT_SGA]))
        await writer.drain()

        st = {"stage": "login", "mode": "wap", "echo": True, "line": bytearray(),
              "last_cr": False, "closed": False}

        outbuf = bytearray()

        async def send(text: str) -> None:
            # 只追加到输出缓冲，整块输入处理完再统一 flush，避免每个字符一次 write+drain
            outbuf.extend(text.encode("utf-8", errors="replace"))

        async def flush() -> None:
            if outbuf:
                writer.write(bytes(outbuf))
                outbuf.clear()
                await writer.drain()

        def prompt() -> str:
            if st["mode"] == "su":
                return "SU_WAP> "
            if st["mode"] == "shell":
                return "WAP(Dopra Linux) # "
            return "WAP> "

        async def handle_line(line: str) -> None:
            text = line.strip()
            stage = st["stage"]
            if stage == "login":
                if text == "root":
                    st["stage"] = "password"
                    st["echo"] = False
                    await send("Password: ")
                else:
                    await send("Login incorrect\r\nLogin: ")
                return
            if stage == "password":
                if text == "admin":
                    if board.twofa != "none":
                        st["stage"] = "twofa"
                        if board.twofa == "sn":
                            await send("Please enter device SN for secondary verification: ")
                        elif board.twofa == "mac":
                            await send("Please enter device MAC for secondary verification: ")
                        else:
                            await send("Enter verification code: ")
                    else:
                        st["stage"] = "wap"
                        st["echo"] = True
                        await send(f"\r\nWelcome to Dopra Linux (DEMO) - {board.model}\r\n")
                        await send(prompt())
                else:
                    st["stage"] = "login"
                    st["echo"] = True
                    await send("Login incorrect\r\nLogin: ")
                return
            if stage == "twofa":
                expected = {"sn": board.sn, "mac": board.mac, "code": board.custom_code}[board.twofa]
                if _norm2fa(board.twofa, text) == _norm2fa(board.twofa, expected):
                    st["stage"] = "wap"
                    st["echo"] = True
                    await send(f"\r\nWelcome to Dopra Linux (DEMO) - {board.model}\r\n")
                    await send(prompt())
                else:
                    await send("Verification failed, please retry: ")
                return

            # WAP / SU_WAP / shell
            if st["mode"] == "shell":
                await shell_command(text)
                return
            if not text:
                await send(prompt())
                return
            if text == "su":
                st["mode"] = "su"
                await send("SU_WAP> ")
                return
            if text in ("shell", "sh"):
                st["mode"] = "shell"
                await send("Launching shell...\r\n")
                await send(prompt())
                return
            if text in ("exit", "logout", "quit"):
                st["closed"] = True
                await send("Connection closed by foreign host.\r\n")
                return
            if text in ("help", "?"):
                await send(WAP_HELP + "\r\n" + prompt())
                return
            if text == "display version":
                await send(f"VERSION : {board.model} V5R021C00S160 (DEMO)\r\nSN      : {board.sn}\r\n{prompt()}")
                return
            await send("Unknown command. Type 'help'.\r\n" + prompt())

        async def shell_command(text: str) -> None:
            if not text:
                await send(prompt())
                return
            parts = text.split()
            cmd = parts[0]
            if cmd in ("exit", "logout"):
                st["mode"] = "wap"
                await send(prompt())
                return
            if cmd in ("help", "?"):
                await send(SHELL_HELP + "\r\n" + prompt())
                return
            if cmd == "ls":
                await send(" /mnt   /proc   /tmp\r\n" + prompt())
                return
            if cmd == "cat" and len(parts) > 1:
                key = self._find_fs(rt, parts[1])
                if key is None:
                    await send(f"cat: {parts[1]}: No such file or directory\r\n" + prompt())
                else:
                    await send(rt["fs"][key].decode("utf-8", "replace").rstrip("\n") + "\r\n" + prompt())
                return
            if cmd == "md5sum" and len(parts) > 1:
                key = self._find_fs(rt, parts[1])
                if key is None:
                    await send(f"md5sum: {parts[1]}: No such file or directory\r\n" + prompt())
                else:
                    digest = hashlib.md5(rt["fs"][key]).hexdigest()
                    await send(f"{digest}  {parts[1]}\r\n" + prompt())
                return
            if cmd == "tftp":
                m = TFTP_RE.match(text)
                if not m:
                    await send("tftp: invalid usage. try: tftp -g -l <local> -r <remote> <server>\r\n" + prompt())
                    return
                local, remote, server = m.group(1), m.group(2), m.group(3)
                ok, msg = await self._pull_tftp(board, rt, local, remote, server)
                await send(msg + "\r\n" + prompt())
                return
            if cmd == "reboot":
                st["closed"] = True
                await send("System is rebooting...\r\n")
                return
            await send(f"sh: {cmd}: not found\r\n" + prompt())

        await send("\r\nDopra Linux (DEMO) login service\r\nLogin: ")
        try:
            while not st["closed"]:
                await flush()
                chunk = await reader.read(1024)
                if not chunk:
                    break
                clean, _ = codec.feed(chunk)
                for byte in clean:
                    if st["closed"]:
                        break
                    if byte in (13, 10):
                        if byte == 10 and st["last_cr"]:
                            st["last_cr"] = False
                            continue
                        st["last_cr"] = byte == 13
                        line = st["line"].decode("utf-8", errors="replace")
                        st["line"].clear()
                        if st["echo"]:
                            await send("\r\n")
                        await handle_line(line)
                        continue
                    st["last_cr"] = False
                    if byte in (8, 127):
                        if st["line"]:
                            st["line"].pop()
                            if st["echo"]:
                                await send("\b \b")
                        continue
                    if byte == 3:
                        st["line"].clear()
                        await send("^C\r\n" + prompt())
                        continue
                    if byte < 32 and byte != 9:
                        continue
                    st["line"].append(byte)
                    if st["echo"]:
                        await send(chr(byte))
                await flush()
        except (ConnectionResetError, BrokenPipeError, asyncio.CancelledError, OSError):
            pass
        finally:
            try:
                await flush()
            except Exception:
                pass
            rt["writers"].discard(writer)
            try:
                writer.close()
            except Exception:
                pass

    @staticmethod
    def _find_fs(rt: dict, path: str) -> str | None:
        key = _normalize_path(path)
        if key in rt["fs"]:
            return key
        base = posixpath.basename(key)
        for k in rt["fs"]:
            if posixpath.basename(k) == base:
                return k
        return None

    # ---------- 虚拟板侧的 TFTP 客户端（真实 UDP RRQ 交互） ----------
    async def _pull_tftp(self, board: Board, rt: dict, local: str, remote: str,
                         server: str) -> tuple[bool, str]:
        if server not in (config.PC_IP_DISPLAY, "127.0.0.1"):
            return False, f"tftp: can't connect to remote host ({server}): No route to host"
        client = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        client.setblocking(False)
        client.bind(("127.0.0.1", 0))
        src = client.getsockname()
        self.tftp_addr_map[(src[0], src[1])] = board.id
        try:
            data = await self._tftp_get(client, ("127.0.0.1", self.tftp.port), remote)
        except Exception as exc:  # noqa: BLE001
            self.bus.publish("log", scope="sim", board_id=board.id, level="error",
                             text=f"单板 TFTP 拉取失败: {exc}")
            return False, f"tftp: transfer failed ({exc})"
        finally:
            self.tftp_addr_map.pop((src[0], src[1]), None)
            client.close()
        rt["fs"][_normalize_path(local)] = data
        self.bus.publish("log", scope="sim", board_id=board.id, level="info",
                         text=f"单板已将 {remote} 写入 {local}（{len(data)} 字节）")
        return True, "Transfer complete."

    async def _tftp_get(self, sock: socket.socket, server_addr: tuple[str, int], filename: str) -> bytes:
        loop = asyncio.get_running_loop()

        async def recv(timeout: float = 3.0) -> tuple[bytes, tuple[str, int]]:
            try:
                return await asyncio.wait_for(loop.sock_recvfrom(sock, 4096), timeout)
            except asyncio.TimeoutError:
                raise RuntimeError("timeout waiting for server") from None

        req = (struct.pack("!H", OP_RRQ) + filename.encode("utf-8") + b"\x00octet\x00"
               b"blksize\x001468\x00tsize\x000\x00")
        await loop.sock_sendto(sock, req, server_addr)
        packet, tid = await recv()
        op = struct.unpack("!H", packet[:2])[0]
        if op == OP_ERROR:
            raise RuntimeError(packet[4:].split(b"\x00")[0].decode("utf-8", "replace"))
        if op == OP_OACK:
            opts = self._parse_opts(packet[2:])
            blksize = int(opts.get("blksize", 512))
            await loop.sock_sendto(sock, struct.pack("!HH", OP_ACK, 0), tid)
            packet, _ = await recv()
            op = struct.unpack("!H", packet[:2])[0]
        else:
            blksize = 512
        if op != OP_DATA:
            raise RuntimeError("unexpected response from server")

        buf = bytearray()
        expected = 1
        while True:
            op, block = struct.unpack("!HH", packet[:4])
            if op == OP_ERROR:
                raise RuntimeError(packet[4:].split(b"\x00")[0].decode("utf-8", "replace"))
            if op == OP_DATA and block == (expected & 0xFFFF):
                payload = packet[4:]
                buf += payload
                await loop.sock_sendto(sock, struct.pack("!HH", OP_ACK, block), tid)
                if len(payload) < blksize:
                    break
                expected += 1
            packet, _ = await recv()
        return bytes(buf)

    @staticmethod
    def _parse_opts(blob: bytes) -> dict[str, str]:
        parts = blob.split(b"\x00")
        opts: dict[str, str] = {}
        i = 0
        while i + 1 < len(parts):
            key = parts[i].decode("ascii", errors="ignore").lower()
            if not key:
                break
            opts[key] = parts[i + 1].decode("ascii", errors="ignore")
            i += 2
        return opts


class _RecoveryProtocol(asyncio.DatagramProtocol):
    def __init__(self, sim: BoardSimulator) -> None:
        self.sim = sim

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        self.sim.on_flash_packet(data, addr)
