"""组播冲包抽象。

真实环境里这是厂商内部工具的私有协议（大概率是二层原始帧或特定组播封装），
**必须抓包确认后**替换 DemoMulticastFlasher 的传输与编码部分；
上层的 Flasher 接口、进度回调和"发送 → 等待单板上电响应 → Telnet 就绪"的时序保持不变。
"""
import asyncio
import socket
import struct
import zlib
from pathlib import Path
from typing import Callable, Protocol

from . import config
from .board_sim import BoardSimulator


class Flasher(Protocol):
    async def flash(self, board_id: str, filename: str,
                    on_progress: Callable[[int, str, str], None]) -> None: ...


class DemoMulticastFlasher:
    """演示占位协议：UDP 分片（魔数 BFL1 + 序号 + 总数 + CRC32）。"""

    def __init__(self, sim: BoardSimulator, firmware_dir: Path) -> None:
        self.sim = sim
        self.firmware_dir = Path(firmware_dir)

    async def flash(self, board_id: str, filename: str,
                    on_progress: Callable[[int, str, str], None]) -> None:
        data = (self.firmware_dir / filename).read_bytes()
        chunk_size = config.FLASH_CHUNK
        chunks = [data[i:i + chunk_size] for i in range(0, len(data), chunk_size)] or [b""]
        total = len(chunks)
        crc = zlib.crc32(data) & 0xFFFFFFFF

        loop = asyncio.get_running_loop()
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setblocking(False)
        try:
            for seq, chunk in enumerate(chunks):
                packet = struct.pack("!4sHHIH", b"BFL1", seq, total, crc, len(chunk)) + chunk
                await loop.sock_sendto(sock, packet, (config.FLASH_HOST, config.FLASH_PORT))
                if seq % 16 == 0 or seq == total - 1:
                    pct = 5 + int(65 * (seq + 1) / total)
                    on_progress(pct, "正在通过组播通道发送冲包数据（演示占位协议）",
                                f"已发送 {seq + 1}/{total} 分片")
                await asyncio.sleep(0.004)
        finally:
            sock.close()

        on_progress(75, "等待单板上电响应", "单板重新上电后进入恢复模式并接收冲包")
        ok = await self.sim.wait_telnet_up(board_id, timeout=15.0)
        if not ok:
            raise TimeoutError("等待单板 Telnet 就绪超时")
        on_progress(100, "单板已响应", "Telnet 23 端口已就绪，可继续登录")


class ManualFlasher:
    """真机模式默认冲包策略：外部工具完成冲包后由人/AI 确认继续。

    真实内部组播协议抓包后，可替换为 PcapReplayFlasher；本类让整条流程在拿到抓包
    之前就能先在真机环境跑通（尤其适合先人工冲包、再自动登录/TFTP/校验/留痕）。
    """

    def __init__(self, bus, instruction: str = "") -> None:
        self.bus = bus
        self.instruction = instruction or "请用外部组播工具冲包，待 Telnet 恢复后点「已冲包，继续」"
        self._events: dict[str, asyncio.Event] = {}

    def confirm(self, board_id: str) -> bool:
        ev = self._events.get(board_id)
        if ev is None:
            return False
        ev.set()
        return True

    def waiting(self, board_id: str) -> bool:
        return board_id in self._events

    async def flash(self, board_id: str, filename: str,
                    on_progress: Callable[[int, str, str], None]) -> None:
        if self._events.get(board_id) is not None:
            raise RuntimeError("该单板已在等待人工冲包确认")
        ev = asyncio.Event()
        self._events[board_id] = ev
        on_progress(10, "等待人工组播冲包", self.instruction)
        self.bus.publish("flash.manual_wait", board_id=board_id, instruction=self.instruction)
        try:
            await ev.wait()
        finally:
            self._events.pop(board_id, None)
        on_progress(100, "人工冲包已确认", "继续 Telnet 登录与 TFTP 拉取")
