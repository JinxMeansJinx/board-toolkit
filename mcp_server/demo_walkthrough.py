"""MCP 现场演示脚本：像 AI 一样通过 MCP 工具操作 Board Toolkit。

运行：.venv/Scripts/python.exe mcp_server/demo_walkthrough.py
依赖：后端已启动（start.py --no-browser）。
真实网络部分会自动挑扫描结果里开放 23 端口的主机，登录需要本地 profiles.local.json 里存在目标 profile
（默认 nas-watcher，可用环境变量 BOARD_TOOLKIT_PROFILE 覆盖）；找不到主机或 profile 时会跳过该部分，虚拟单板场景照常演示。
"""
import asyncio
import json
import os
import re
import sys
from pathlib import Path

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

ROOT = Path(__file__).resolve().parent.parent
SERVER = ROOT / "mcp_server" / "server.py"
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x00|\r")


def clean(text: str, limit: int = 320) -> str:
    text = ANSI.sub("", text or "")
    lines = [ln.rstrip() for ln in text.splitlines() if ln.strip()]
    out = " ⏎ ".join(lines)
    return out[:limit] + ("…" if len(out) > limit else "")


def unwrap(res) -> dict:
    for attr in ("structuredContent", "structured_content"):
        val = getattr(res, attr, None)
        if isinstance(val, dict) and val:
            return val
    texts = [c.text for c in (getattr(res, "content", []) or []) if getattr(c, "text", None)]
    raw = "\n".join(texts)
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {"result": data}
    except Exception:
        return {"text": raw}


async def main() -> int:
    env = {**os.environ, "BOARD_TOOLKIT_URL": "http://127.0.0.1:8765", "PYTHONIOENCODING": "utf-8"}
    params = StdioServerParameters(command=sys.executable, args=[str(SERVER)], env=env)
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            info = getattr(init, "server_info", None) or getattr(init, "serverInfo", None)
            tools = await session.list_tools()
            resources = await session.list_resources()
            prompts = await session.list_prompts()
            print("═" * 74)
            print("MCP 演示 · AI 通过 board-toolkit MCP 操作当前服务")
            print("═" * 74)
            print(f"[0] initialize → server={info.name}   tools={len(tools.tools)} resources={len(resources.resources)} prompts={len(prompts.prompts)}")
            print("    tools:", ", ".join(t.name for t in tools.tools))

            async def call(name: str, args: dict | None = None) -> dict:
                res = await session.call_tool(name, args or {})
                data = unwrap(res)
                if getattr(res, "isError", False) or getattr(res, "is_error", False):
                    print(f"    !! {name} 返回错误: {data}")
                return data

            pb = await session.read_resource("board-toolkit://playbook")
            pb_text = "".join(getattr(c, "text", "") for c in pb.contents)
            print(f"[1] read_resource board-toolkit://playbook → {len(pb_text)} 字符，含登录链/回显陷阱/TFTP 命令")

            st = await call("toolkit_status")
            print(f"[2] toolkit_status → 模式={st.get('mode')} pc_ip={st.get('pc_ip')} tftp=:{st['tftp']['port']} 固件={[f['name'] for f in st.get('firmware', [])]}")
            await call("reset_demo")

            # ---------------- 场景 A：真实局域网扫描 + NAS Telnet ----------------
            print("\n── 场景 A：扫局域网 → 识别 NAS → Telnet 登录 → 执行只读命令 ──")
            scan = await call("scan_network")
            print(f"    scan_network() → 发现 {scan['alive_count']} 台 / 扫描 {scan['scanned']} 地址 / {scan['duration_ms']} ms")
            for h in scan.get("hosts", []):
                ports = ",".join(str(p["port"]) for p in h["open_ports"]) or "-"
                print(f"      {h['ip']:<15} {h['mac'] or '—':<18} {h['vendor'] or '未知厂商':<12} {h['role']:<22} 端口: {ports}")
            nas = next((h for h in scan["hosts"] if any(p["port"] == 23 for p in h["open_ports"])), None)
            profile = os.environ.get("BOARD_TOOLKIT_PROFILE", "nas-watcher")
            if nas is None:
                print("    （未发现开放 23 端口的主机，跳过真实 Telnet 演示）")
            else:
                print(f"    AI 决策：{nas['ip']} 开放 23/Telnet → 打开 Telnet 会话")
                opened = await call("telnet_open", {"host": nas["ip"], "port": 23})
                sid = opened["session_id"]
                print(f"    telnet_open({nas['ip']}) → session={sid}  initial_output=\"{clean(opened.get('initial_output', ''), 90)}\"")
                login = await call("telnet_login", {"session_id": sid, "profile": profile})
                print(f"    telnet_login(profile='{profile}') → ok={login.get('ok')}  输出=\"{clean(login.get('output', ''), 120)}\"")
                if login.get("ok"):
                    await call("telnet_send", {"session_id": sid, "text": "hostname; uname -m; id -un"})
                    ex = await call("telnet_expect", {"session_id": sid, "pattern": r"aarch64[\s\S]*[$#]\s*$", "timeout": 8})
                    print(f"    telnet_send('hostname; uname -m; id -un') + expect → \"{clean(ex.get('output', ''), 260)}\"")
                else:
                    print("    （本地未配置可用的 profile，跳过登录后的命令演示）")
                await call("telnet_close", {"session_id": sid})
                print("    telnet_close → 会话关闭")

            # ---------------- 场景 B：一键流程修复 recovery 单板 ----------------
            print("\n── 场景 B：list_boards → run_board_flow（光猫 G3：Telnet 不可达 + MAC 二次验证）──")
            boards = await call("list_boards")
            for b in boards["boards"]:
                print(f"    [{b['id']}] {b['name']:<12} status={b['status']:<8} twofa={b['twofa']:<4} msg={b['message'] or '-'}")
            flow = await call("run_board_flow", {"board_id": "board-3"})
            print(f"    run_board_flow('board-3') → ok={flow.get('ok')} status={flow.get('board_status')} message={flow.get('message')}")
            print("    步骤:", "  ".join(f"{s['label']}={s['status']}" for s in flow.get("steps", [])))
            for line in (flow.get("logs") or [])[:8]:
                print(f"      · {line}")

            # ---------------- 场景 C：AI 按 playbook 手工操作单板（SN 二次验证） ----------------
            print("\n── 场景 C：board_telnet_open('board-2') → 按 playbook 手工登录（SN 二次验证）→ tftp → md5sum ──")
            b2 = next(b for b in boards["boards"] if b["id"] == "board-2")
            opened2 = await call("board_telnet_open", {"board_id": "board-2"})
            sid2 = opened2["session_id"]
            print(f"    board_telnet_open('board-2') → session={sid2}  initial_output=\"{clean(opened2.get('initial_output', ''), 80)}\"")

            async def step(expect_pat: str, send_text: str | None, label: str, timeout: float = 6.0) -> dict:
                r = await call("telnet_expect", {"session_id": sid2, "pattern": expect_pat, "timeout": timeout})
                assert r.get("matched"), (expect_pat, r)
                line = f"    expect /{label}/ → \"{clean(r.get('match', ''), 46)}\""
                if send_text is not None:
                    await call("telnet_send", {"session_id": sid2, "text": send_text})
                    shown = send_text if len(send_text) <= 58 else send_text[:55] + "…"
                    line += f"  ⇒ send \"{shown}\""
                print(line)
                return r

            await step(r"Login:\s*", "root", "Login:")
            await step(r"Password:\s*", "admin", "Password:")
            await step(r"Please enter device SN[^\r\n:]*:", b2["twofa_hint"], "device SN:")
            await step(r"WAP>\s*", "su", "WAP>")
            await step(r"SU_WAP>\s*", "shell", "SU_WAP>")
            await step(r"#\s*$", "tftp -g -l /tmp/upgrade.bin -r ONT-FTTR_V1.2.4.bin 192.168.1.100", "Dopra Linux #")
            await step(r"Transfer complete\.", "md5sum /tmp/upgrade.bin", "Transfer complete.", timeout=25)
            md5 = await step(r"([0-9a-f]{32})", None, "md5")
            local_md5 = next(f["md5"] for f in st["firmware"] if f["name"] == "ONT-FTTR_V1.2.4.bin")
            print(f"    校验：board md5={md5.get('match')}  本地固件 md5={local_md5}  {'一致 ✓' if md5.get('match') == local_md5 else '不一致 ✗'}")
            await call("telnet_close", {"session_id": sid2})

            # ---------------- 收尾 ----------------
            print("\n── 收尾：查看日志并重置演示环境 ──")
            logs = await call("get_logs", {"limit": 6})
            for lg in logs.get("logs", []):
                print(f"    [{lg['time']}] {lg['scope']}/{lg['board_id'] or '-'}: {lg['text']}")
            await call("reset_demo")
            print("\n演示完成（已 reset_demo，环境恢复初始状态）")
            return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
