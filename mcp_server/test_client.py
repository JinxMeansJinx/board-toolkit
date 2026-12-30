"""MCP 端到端冒烟测试（用官方 MCP 客户端以 stdio 方式拉起 server.py）。

覆盖：
1. initialize / list_tools / list_resources / read_resource(playbook)
2. toolkit_status / list_boards / get_logs
3. 虚拟单板：run_board_flow("board-3") 一键冲包+登录+TFTP+MD5
4. 手工单板会话：board_telnet_open("board-4") 按 playbook 登录链 → tftp → md5sum
5. reset_demo
6. 可选真实 NAS 场景：设置 BOARD_TOOLKIT_TEST_NAS=1、BOARD_TOOLKIT_TEST_NAS_HOST=<ip>、
   BOARD_TOOLKIT_TEST_PROFILE=<profile> 后，会加测 scan_network → telnet_open → telnet_login → 只读命令

运行：.venv/Scripts/python.exe mcp_server/test_client.py
"""
import asyncio
import json
import os
import sys
from pathlib import Path

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

ROOT = Path(__file__).resolve().parent.parent
SERVER = ROOT / "mcp_server" / "server.py"


def unwrap(res) -> dict:
    for attr in ("structuredContent", "structured_content"):
        val = getattr(res, attr, None)
        if isinstance(val, dict) and val:
            return val
    texts = []
    for c in getattr(res, "content", []) or []:
        t = getattr(c, "text", None)
        if t:
            texts.append(t)
    joined = "\n".join(texts)
    try:
        data = json.loads(joined)
        if isinstance(data, dict):
            return data
        return {"result": data}
    except Exception:
        return {"text": joined}


async def main() -> int:
    env = {**os.environ, "BOARD_TOOLKIT_URL": "http://127.0.0.1:8765", "PYTHONIOENCODING": "utf-8"}
    params = StdioServerParameters(command=sys.executable, args=[str(SERVER)], env=env)
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            info = getattr(init, "server_info", None) or getattr(init, "serverInfo", None)
            print("server:", info.name if info else "?", "| instructions len:", len(init.instructions or ""))
            tools = await session.list_tools()
            print("tools:", ", ".join(t.name for t in tools.tools))
            resources = await session.list_resources()
            print("resources:", [str(r.uri) for r in resources.resources])
            prompts = await session.list_prompts()
            print("prompts:", [p.name for p in prompts.prompts])

            pb = await session.read_resource("board-toolkit://playbook")
            pb_text = "".join(getattr(c, "text", "") for c in pb.contents)
            assert "WAP" in pb_text and "Dopra Linux" in pb_text

            async def call(name: str, args: dict | None = None) -> dict:
                res = await session.call_tool(name, args or {})
                data = unwrap(res)
                print(f"  -> {name}{args or ''}: ok={data.get('ok')} keys={list(data.keys())[:6]}")
                return data

            st = await call("toolkit_status")
            assert st.get("ok") and st.get("pc_ip") == "192.168.1.100"
            boards = await call("list_boards")
            assert len(boards.get("boards", [])) == 4
            await call("get_logs", {"limit": 3})

            # 可选：真实网络扫描 + 主机 Telnet 会话（需要本机局域网里有可用主机与已配置的 profile）
            if os.environ.get("BOARD_TOOLKIT_TEST_NAS") == "1":
                nas_ip = os.environ.get("BOARD_TOOLKIT_TEST_NAS_HOST", "")
                profile = os.environ.get("BOARD_TOOLKIT_TEST_PROFILE", "nas-watcher")
                assert nas_ip, "请设置 BOARD_TOOLKIT_TEST_NAS_HOST"
                scan = await call("scan_network", {})
                assert scan.get("ok") and scan.get("alive_count", 0) >= 1
                nas = next((h for h in scan["hosts"] if h["ip"] == nas_ip), None)
                assert nas and any(p["port"] == 23 for p in nas["open_ports"]), f"{nas_ip} 未发现 23 端口"
                to = await call("telnet_open", {"host": nas_ip, "port": 23})
                sid = to["session_id"]
                login = await call("telnet_login", {"session_id": sid, "profile": profile})
                assert login.get("ok"), login
                await call("telnet_send", {"session_id": sid, "text": "hostname; uname -m; echo READY_$((1+1))"})
                ex = await call("telnet_expect", {"session_id": sid, "pattern": r"READY_2[\s\S]*[$#]\s*$", "timeout": 8})
                assert ex.get("matched") and "READY_2" in ex.get("output", ""), ex
                await call("telnet_close", {"session_id": sid})
            else:
                print("  (跳过真实主机 Telnet 场景；设置 BOARD_TOOLKIT_TEST_NAS=1 + BOARD_TOOLKIT_TEST_NAS_HOST 启用)")

            # 一键流程：board-3（recovery + MAC 二次验证）
            await call("reset_demo")
            flow = await call("run_board_flow", {"board_id": "board-3"})
            assert flow.get("ok") and flow.get("board_status") == "done", flow
            print("  flow steps:", [(s["key"], s["status"]) for s in flow["steps"]])

            # 手工会话：board-4（自定义口令），按 playbook 驱动
            bt = await call("board_telnet_open", {"board_id": "board-4"})
            bs = bt["session_id"]
            assert "Login:" in bt.get("initial_output", "")

            async def step(pattern: str, text: str | None = None, timeout: float = 6.0) -> dict:
                r = await call("telnet_expect", {"session_id": bs, "pattern": pattern, "timeout": timeout})
                assert r.get("matched"), (pattern, r)
                if text is not None:
                    await call("telnet_send", {"session_id": bs, "text": text})
                return r

            await step(r"Login:\s*", "root")
            await step(r"Password:\s*", "admin")
            await step(r"Enter verification code:\s*", "Dopra#2026")
            await step(r"WAP>\s*", "su")
            await step(r"SU_WAP>\s*", "shell")
            await step(r"#\s*$", "tftp -g -l /tmp/upgrade.bin -r ONT-FTTR_V1.2.3.bin 192.168.1.100")
            await step(r"Transfer complete\.", "md5sum /tmp/upgrade.bin", timeout=25)
            md5 = await step(r"([0-9a-f]{32})")
            print("  board md5:", md5.get("match"))
            await call("telnet_close", {"session_id": bs})

            # 固件上传（覆盖同名演示固件，避免污染固件目录）
            fw_src = ROOT / "backend" / "firmware" / "ONT-FTTR_V1.2.3.bin"
            tmp_fw = Path(os.environ.get("TEMP", "/tmp")) / "ONT-FTTR_V1.2.3.bin"
            tmp_fw.write_bytes(fw_src.read_bytes())
            up = await call("upload_firmware", {"path": str(tmp_fw)})
            assert up.get("ok") and up.get("size") == fw_src.stat().st_size, up
            tmp_fw.unlink(missing_ok=True)

            # 批量并发 + 运行历史
            await call("reset_demo")
            batch = await call("run_batch_flows", {})
            assert batch.get("ok") and len(batch.get("results", [])) == 4, batch
            hist = await call("get_run_history", {"limit": 10})
            assert hist.get("ok") and hist["stats"]["total"] >= 4, hist
            print("  history stats:", hist["stats"])

            # 扫描登记与移除（不污染演示单板）
            added = await call("add_board_from_scan", {"ip": "192.168.1.99", "name": "临时登记板", "preset": "linux_telnet"})
            assert added.get("ok"), added
            removed = await call("remove_board", {"board_id": added["board"]["id"]})
            assert removed.get("ok"), removed

            # 抓包分析（构造一份最小组播 pcap）
            import socket
            import struct
            dst_mac, src_mac = bytes.fromhex("01005E010203"), bytes.fromhex("A01B2C000111")
            pcap = bytearray(struct.pack("<IHHiIII", 0xA1B2C3D4, 2, 4, 0, 0, 65535, 1))
            for seq in range(6):
                payload = b"BFLX" + struct.pack("!HH", seq, 6) + f"chunk-{seq}-".encode() * 2
                udp = struct.pack("!HHHH", 5000, 9000, 8 + len(payload), 0) + payload
                ip = struct.pack("!BBHHHBBH4s4s", 0x45, 0, 20 + len(udp), seq, 0, 64, 17, 0,
                                 socket.inet_aton("192.168.1.100"), socket.inet_aton("224.1.2.3"))
                frame = dst_mac + src_mac + b"\x08\x00" + ip + udp
                pcap += struct.pack("<IIII", 1700000000 + seq, seq * 10000, len(frame), len(frame)) + frame
            pcap_path = Path(os.environ.get("TEMP", "/tmp")) / "bt-mcp-test.pcap"
            pcap_path.write_bytes(bytes(pcap))
            analyzed = await call("analyze_pcap", {"path": str(pcap_path)})
            assert analyzed.get("ok") and analyzed["flows"][0]["dst_port"] == 9000, analyzed
            assert analyzed["flows"][0]["seq_candidates"][0]["offset"] == 4
            pcap_path.unlink(missing_ok=True)

            await call("reset_demo")
            print("MCP SMOKE OK")
            return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
