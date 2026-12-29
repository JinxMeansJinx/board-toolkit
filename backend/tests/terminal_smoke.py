"""交互终端冒烟测试：模拟 xterm.js 通过 /ws/terminal 手工登录（含二次验证）并执行 tftp 命令。"""
import asyncio
import hashlib
import json
import sys
import urllib.request
from pathlib import Path

try:
    from websockets.asyncio.client import connect
except ImportError:
    from websockets import connect  # type: ignore

ROOT = Path(__file__).resolve().parent.parent
WS = "ws://127.0.0.1:8765/ws/terminal/{board_id}"


async def main() -> int:
    board_id = sys.argv[1] if len(sys.argv) > 1 else "board-4"
    state = json.loads(urllib.request.urlopen("http://127.0.0.1:8765/api/state", timeout=5).read())
    board = next(b for b in state["boards"] if b["id"] == board_id)
    hint = board["twofa_hint"]
    fw = "ONT-FTTR_V1.2.3.bin"
    expect_md5 = hashlib.md5((ROOT / "firmware" / fw).read_bytes()).hexdigest()
    buf = ""

    async def expect(ws, needle: str, timeout: float = 6.0) -> str:
        nonlocal buf
        deadline = asyncio.get_event_loop().time() + timeout
        while True:
            if needle in buf:
                idx = buf.index(needle) + len(needle)
                out, buf = buf[:idx], buf[idx:]
                return out
            remaining = deadline - asyncio.get_event_loop().time()
            if remaining <= 0:
                raise TimeoutError(f"等待 {needle!r} 超时，已收到: {buf[-200:]!r}")
            buf += await asyncio.wait_for(ws.recv(), remaining)

    async with connect(WS.format(board_id=board_id)) as ws:
        await expect(ws, "Login:")
        await ws.send("root\r")
        await expect(ws, "Password:")
        await ws.send("admin\r")
        if board["twofa"] != "none":
            await expect(ws, ": ")
            await ws.send(hint + "\r")
        await expect(ws, "WAP>")
        await ws.send("su\r")
        await expect(ws, "SU_WAP>")
        await ws.send("shell\r")
        await expect(ws, "# ")
        await ws.send(f"tftp -g -l /tmp/manual.bin -r {fw} 192.168.1.100\r")
        await expect(ws, "Transfer complete.", timeout=20)
        await expect(ws, "# ")
        await ws.send("md5sum /tmp/manual.bin\r")
        await expect(ws, expect_md5, timeout=5)
        print("TERMINAL SMOKE OK:", board_id, "md5", expect_md5)
        return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
