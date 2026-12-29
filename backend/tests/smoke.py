"""端到端冒烟测试：连事件 WS，触发一键流程，验证完成状态与关键事件。

用法: python tests/smoke.py [board_id] [firmware]
默认对 board-3（Telnet 不可达、MAC 二次验证）跑完整：冲包 → 登录 → TFTP → MD5。
"""
import asyncio
import json
import sys
import urllib.request

try:
    from websockets.asyncio.client import connect
except ImportError:  # 兼容老版本
    from websockets import connect  # type: ignore

BASE = "http://127.0.0.1:8765"


async def main() -> int:
    board_id = sys.argv[1] if len(sys.argv) > 1 else "board-3"
    firmware = sys.argv[2] if len(sys.argv) > 2 else "ONT-FTTR_V1.2.4.bin"
    async with connect("ws://127.0.0.1:8765/ws/events", max_size=2 ** 22) as ws:
        init = json.loads(await ws.recv())
        assert init["type"] == "init", init["type"]

        req = urllib.request.Request(
            f"{BASE}/api/boards/{board_id}/run",
            data=json.dumps({"firmware": firmware}).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        resp = json.loads(urllib.request.urlopen(req, timeout=5).read())
        print("run ->", resp)

        saw_tftp = False
        saw_flash = False
        done_board = None
        deadline = asyncio.get_event_loop().time() + 40
        while asyncio.get_event_loop().time() < deadline:
            raw = await asyncio.wait_for(ws.recv(), 5)
            ev = json.loads(raw)
            t, p = ev["type"], ev["payload"]
            if t == "log":
                mark = {"info": " ", "warn": "!", "error": "x"}.get(p.get("level"), " ")
                print(f"  [{mark}] {p.get('scope')}/{p.get('board_id')}: {p.get('text')}")
            elif t == "flow.updated" and p["board_id"] == board_id:
                statuses = [f"{s['key']}={s['status']}" for s in p["flow"]["steps"]]
                print("  flow:", " ".join(statuses), "active=", p["flow"]["active"])
                if not p["flow"]["active"] and all(s["status"] in ("done", "skipped") for s in p["flow"]["steps"]):
                    done_board = board_id
                if not p["flow"]["active"] and p["flow"].get("error"):
                    break
            elif t == "board.updated" and p["board"]["id"] == board_id:
                print("  board:", p["board"]["status"], "-", p["board"]["message"])
            elif t == "tftp.progress" and p.get("board_id") == board_id:
                saw_tftp = True
                if p["done"]:
                    print(f"  tftp: {p['filename']} {p['percent']}% ok={p['ok']} sent={p['sent']}/{p['total']}")
            elif t == "flash.progress" and p.get("board_id") == board_id:
                saw_flash = True
                if p["percent"] >= 100:
                    print(f"  flash: {p['percent']}% {p['stage']}")
            if done_board:
                # 读取最终状态
                state = json.loads(urllib.request.urlopen(f"{BASE}/api/state", timeout=5).read())
                b = next(x for x in state["boards"] if x["id"] == board_id)
                print("FINAL:", json.dumps({k: b[k] for k in ("id", "status", "firmware", "message")}, ensure_ascii=False))
                assert b["status"] == "done", b["status"]
                assert b["firmware"] == firmware
                assert saw_tftp
                assert saw_flash == (board_id == "board-3")
                print("SMOKE OK")
                return 0
        print("SMOKE FAILED: timeout")
        return 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
