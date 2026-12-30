#!/usr/bin/env python
"""Board Toolkit MCP Server（stdio）。

把 Board Toolkit 后端（http://127.0.0.1:8765）的能力包装成 MCP 工具、资源与提示词，
让 AI 能：扫描局域网 → 识别设备 → 打开真实 Telnet 会话（expect/send）→
对虚拟单板执行一键恢复流程（组播冲包 → 登录 → TFTP → MD5）→ 查看日志。

用法（由 MCP 客户端拉起）：
    .venv/Scripts/python.exe mcp_server/server.py
环境变量：
    BOARD_TOOLKIT_URL       后端地址，默认 http://127.0.0.1:8765
    BOARD_TOOLKIT_PROFILES  telnet_login 的凭据配置，默认 mcp_server/profiles.local.json
"""
import asyncio
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer

BASE_URL = os.environ.get("BOARD_TOOLKIT_URL", "http://127.0.0.1:8765").rstrip("/")
SERVER_DIR = Path(__file__).resolve().parent
PROFILES_PATH = Path(os.environ.get("BOARD_TOOLKIT_PROFILES", SERVER_DIR / "profiles.local.json"))

PLAYBOOK = """# Board Toolkit 操作手册（给 AI 的 playbook）

你通过一组工具操作一台"单板维护工作台"。它有两类对象：
1. **真实局域网设备**（本机网卡所在网段，如 NAS / 光猫 / 路由器）：用 `scan_network` 发现，`telnet_open` + `telnet_expect` / `telnet_send` 交互。
2. **演示用虚拟单板**（4 块，覆盖无验证 / SN / MAC / 自定义口令四种二次验证）：用 `list_boards` 查看，`run_board_flow` 一键执行，或 `board_telnet_open` 手工操作。

## 一、先了解环境
- `toolkit_status`：后端状态、TFTP 端口、PC IP、固件列表、单板摘要、当前模式。
- `list_boards`：虚拟单板完整信息（ip、mac、sn、twofa、twofa_hint、status、firmware）。`twofa_hint` 仅演示环境提供，真实设备没有。
- `list_local_interfaces`：本机活动网卡及网段（默认取非虚拟网卡）。
- `list_firmware`：可用固件（名称/大小/MD5）。
- `get_logs`：最近事件日志（可按 scope=scan/tftp/flow/sim/system/ai、board_id 过滤）。

## 二、扫描真实局域网
1. 调 `scan_network(cidr="")`：不传 cidr 时自动选本机 192.168.* 实体网卡的 /24 网段；只允许 192.168.0.0/16 内网段、最多 /22（/24 约 1~3 秒）。
2. 结果每台设备包含：ip、mac、vendor、ping_ms、role、open_ports（port/service/banner）。
3. 识别要点：
   - 23 端口开放 → 可用 `telnet_open(host=ip, port=23)` 打开真实 Telnet 会话；
   - 22 端口开放 → banner 里常带 SSH 版本与系统信息（本工具不提供 SSH 终端）；
   - 7547 → 光猫/网关（TR-069）；3000/2222/15432/13306 等组合常见于 NAS。
4. 真实主机登录：优先用 `telnet_login(session_id, profile)`（凭据由后端配置提供，你不会看到明文密码）；没有可用 profile 时，向用户确认账号口令，**不要把口令写进日志或回复**。

## 三、手工 Telnet 交互（真实设备 & 虚拟单板通用）
- `telnet_open(host, port=23)` 打开真实主机；`board_telnet_open(board_id)` 打开虚拟单板（免填内部端口）。
- 会话是有状态的：返回 `session_id` 和 `initial_output`。
- `telnet_expect(session_id, pattern, timeout=5.0, consume=True)`：
  - pattern 是 Python 正则；匹配成功返回 `matched=true, match, output`（自上次消费以来的输出）；
  - 超时返回 `matched=false, timeout=true, output`（已收到的输出），据此调整更宽松的正则再试；
  - 失败时不要盲目重发命令，先看 output 里实际的提示符。
- **回显陷阱**：shell 会把你发送的命令原样回显，pattern 若选命令里包含的字样，会先匹配到回显而不是命令结果。用只出现在结果里的标记（如结果中的 `aarch64`、`Transfer complete.`）或等提示符 `# $`；必要时再 expect 一次提示符确认命令结束。
- `telnet_send(session_id, text, newline=True)`：发送一行（自动追加 CRLF）。回显会出现在下一次 expect 的 output 里。
- `telnet_close(session_id)` 结束会话；`list_telnet_sessions` 查看现存会话。

### 光猫 / FTTR 虚拟单板的登录链（WAP → su → Dopra Linux）
依次 expect / send（每步先看输出再发下一行）：
1. expect `login:` → send `root`
2. expect `Password:` → send `admin`
3. 若 `list_boards` 显示 `twofa != "none"`：expect 提示符（`SN|MAC` 或 `verification code`）→ send `twofa_hint`
4. expect `WAP>` → send `su`
5. expect `SU_WAP>` → send `shell`
6. expect `WAP\\(Dopra Linux\\) #` 或 `#` → 进入 BusyBox shell
### 在 shell 里用 TFTP 拉固件（方向：板子从 PC 拉）
- `tftp -g -l /tmp/upgrade.bin -r <固件名> <PC_IP>`（PC_IP 用 `toolkit_status` 里的 pc_ip，例如 192.168.1.100；虚拟单板会真实发起 UDP TFTP RRQ）。
- 完成后 shell 输出 `Transfer complete.`，TFTP 进度见 `get_logs(scope="tftp")`。
- `md5sum /tmp/upgrade.bin` 校验，与 `list_firmware` 的 MD5 对比。
- 其他可用命令：`ls`、`cat /proc/version`、`cat /mnt/jffs2/hw_boardinfo`、`exit`、`help`。

## 四、虚拟单板一键流程
- `run_board_flow(board_id, firmware="")`：阻塞直到流程结束（默认取最新固件），内部顺序：
  `组播冲包（仅 Telnet 不可达时，如光猫 G3） → Telnet 登录（自动处理 SN/MAC/口令二次验证） → 下发 tftp -g 并等待板子拉取 → md5sum 校验`。
- 返回每步状态（steps）、最终 board 状态、错误与本次日志。`recovery` 状态的板子会自动先冲包。
- 组播冲包在演示里是**占位协议**（BFL1 分片 + CRC32）；真实内部工具的协议未知，需要抓包确认后替换 flasher，AI 不应假设真实网络里可以直接冲包成功。
- 流程中途查询用 `get_board_flow(board_id)`；重置演示环境用 `reset_demo()`。
- 批量：`run_batch_flows()` 并发处理全部空闲单板（recovery 板自动先冲包，多板并行）；`run_batch_flows(board_ids="board-1,board-2")` 指定子集。
- 运行记录：每次流程结束都会持久化到 SQLite（板卡/型号/MAC/SN/固件/结果/耗时/错误），用 `get_run_history()` 查询，支持按 `board_id` 过滤与统计成功率；网页「运行记录」页可导出 CSV。
- 固件：`upload_firmware(path)` 把本地 .bin 上传到 TFTP 固件目录，再用 `list_firmware` 查看 MD5；`run_board_flow` / `run_batch_flows` 用 firmware 参数指定它。

## 五、边界与安全
- 真实设备上只做用户要求的操作；不要擅自 `reboot`、擦写 flash、修改配置或断开他人会话。
- 优先只读命令（`hostname`、`uname -a`、`id`、`cat /proc/version`）。
- 密码、token 不写进工具参数/回复/日志；用 `telnet_login(profile)` 或让用户自己输入。
- Telnet 是明文协议，仅实验/内网环境使用。
- 若工具返回"无法连接后端"，提示用户先运行 `python start.py --no-browser`。

## 六、推荐工作流模板
A. 探索局域网：`scan_network()` → 找到 23 端口开放的主机 → `telnet_open(ip)` → expect `login:` → `telnet_login(session_id, "nas-watcher")` → 执行只读命令 → `telnet_close`。
B. 修复虚拟单板：`list_boards()` → 选 `status=recovery` 的板子 → `run_board_flow(board_id)` → 确认 `status=done` 且 steps 全部 done/skipped。
C. 手工体验单板：`board_telnet_open(board_id)` → 按"三"的登录链 → `tftp -g ...` → `md5sum ...` → `exit` → `telnet_close`。
D. 分析内部冲包协议（拿到合法抓包后）：`analyze_pcap(path)` 读字段表与序号候选 → `replay_pcap(token, iface_ip=...)` 验证响应 → 把结论落到 flasher。
E. 真机模式：先把 `scan_network` 发现的主机用 `add_board_from_scan` 登记（选 preset/2FA）→ `run_board_flow`；若冲包为人工步骤，流程会停在等待确认，外部冲包完成后调 `confirm_manual_flash(board_id)` 放行。
"""

INSTRUCTIONS = (
    "你通过 board-toolkit MCP 操作一套单板维护工作台（真实局域网扫描 + 真实 Telnet 会话 + 单板一键恢复流程 + 抓包分析）。"
    "先调用 toolkit_status 或 list_boards 了解环境（mode=demo/real）；真实设备用 scan_network 发现，再 telnet_open / telnet_expect / telnet_send 交互，"
    "或用 add_board_from_scan 登记后跑 run_board_flow；虚拟单板优先用 run_board_flow / run_batch_flows。"
    "拿到冲包抓包时用 analyze_pcap 提取协议字段，必要时 replay_pcap 验证。不确定流程时读取资源 board-toolkit://playbook。"
    "绝不把密码写进回复或日志；真实设备上不要执行破坏性命令。"
)

mcp = MCPServer(
    name="board-toolkit",
    instructions=INSTRUCTIONS,
    description="Board Toolkit：扫 IP、Telnet 会话、TFTP 固件传输、单板一键恢复流程",
)


# --------------------------------------------------------------------------- #
# HTTP helpers（纯标准库，避免额外依赖）
# --------------------------------------------------------------------------- #
def _http_sync(method: str, path: str, body: dict | None, timeout: float) -> tuple[dict | None, dict | None]:
    url = f"{BASE_URL}{path}"
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return (json.loads(raw) if raw else {}), None
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        detail: Any = raw[:300]
        try:
            detail = json.loads(raw).get("detail", detail)
        except Exception:
            pass
        return None, {"ok": False, "error": detail, "status": exc.code}
    except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
        reason = getattr(exc, "reason", exc)
        return None, {
            "ok": False,
            "error": f"无法连接 Board Toolkit 后端（{BASE_URL}）：{reason}。请先运行 start.py --no-browser。",
        }


async def _http(method: str, path: str, body: dict | None = None, timeout: float = 20.0) -> tuple[dict | None, dict | None]:
    return await asyncio.to_thread(_http_sync, method, path, body, timeout)


async def _get(path: str, timeout: float = 15.0) -> tuple[dict | None, dict | None]:
    return await _http("GET", path, None, timeout)


async def _post(path: str, body: dict | None = None, timeout: float = 20.0) -> tuple[dict | None, dict | None]:
    return await _http("POST", path, body or {}, timeout)


async def _delete(path: str, timeout: float = 10.0) -> tuple[dict | None, dict | None]:
    return await _http("DELETE", path, None, timeout)


def _put_raw_sync(path: str, data: bytes, timeout: float = 120.0) -> tuple[dict | None, dict | None]:
    req = urllib.request.Request(
        f"{BASE_URL}{path}", data=data,
        headers={"Content-Type": "application/octet-stream", "Accept": "application/json"},
        method="PUT",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace")), None
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        detail: Any = raw[:300]
        try:
            detail = json.loads(raw).get("detail", detail)
        except Exception:
            pass
        return None, {"ok": False, "error": f"HTTP {exc.code}: {detail}"}
    except Exception as exc:  # noqa: BLE001
        return None, {"ok": False, "error": f"请求后端失败: {exc}"}


async def _put_raw(path: str, data: bytes, timeout: float = 120.0) -> tuple[dict | None, dict | None]:
    return await asyncio.to_thread(_put_raw_sync, path, data, timeout)


def _post_raw_sync(path: str, data: bytes, headers: dict | None = None,
                   timeout: float = 120.0) -> tuple[dict | None, dict | None]:
    h = {"Content-Type": "application/octet-stream", "Accept": "application/json"}
    if headers:
        h.update(headers)
    req = urllib.request.Request(f"{BASE_URL}{path}", data=data, headers=h, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace")), None
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        detail: Any = raw[:300]
        try:
            detail = json.loads(raw).get("detail", detail)
        except Exception:
            pass
        return None, {"ok": False, "error": f"HTTP {exc.code}: {detail}"}
    except Exception as exc:  # noqa: BLE001
        return None, {"ok": False, "error": f"请求后端失败: {exc}"}


async def _post_raw(path: str, data: bytes, headers: dict | None = None,
                    timeout: float = 120.0) -> tuple[dict | None, dict | None]:
    return await asyncio.to_thread(_post_raw_sync, path, data, headers, timeout)


# --------------------------------------------------------------------------- #
# Tools：状态与发现
# --------------------------------------------------------------------------- #
@mcp.tool(description="查看 Board Toolkit 后端状态：模式、TFTP 端口、PC IP、固件列表和虚拟单板摘要。")
async def toolkit_status() -> dict:
    data, err = await _get("/api/state")
    if err:
        return err
    return {
        "ok": True,
        "mode": data.get("sim", {}).get("mode", "demo"),
        "note": data.get("sim", {}).get("note", ""),
        "pc_ip": data.get("pc_ip"),
        "tftp": data.get("tftp"),
        "firmware": data.get("firmware", []),
        "boards": [
            {k: b.get(k) for k in ("id", "name", "ip", "mac", "sn", "twofa", "twofa_hint",
                                   "status", "message", "firmware")}
            for b in data.get("boards", [])
        ],
    }


@mcp.tool(description="列出本机活动 IPv4 网卡（名称、描述、IP/掩码、CIDR、是否虚拟网卡），用于确定 scan_network 的网段。")
async def list_local_interfaces() -> dict:
    data, err = await _get("/api/net/interfaces")
    if err:
        return err
    return {"ok": True, "interfaces": data.get("interfaces", [])}


@mcp.tool(description=(
    "扫描真实局域网（只允许 192.168.0.0/16 内网段，默认 /24，最大 /22）：ICMP 扫段 + 禁 ping 设备 TCP 补探 + SendARP 取 MAC + 常见端口与横幅识别（免管理员）。"
    "cidr 留空时自动选本机 192.168.* 实体网卡的 /24。返回在线主机列表（ip/mac/vendor/ping_ms/role/open_ports）。"
    "发现 23 端口开放的主机后可用 telnet_open 连接。"
))
async def scan_network(cidr: str = "") -> dict:
    target = (cidr or "").strip()
    if not target:
        ifs, err = await _get("/api/net/interfaces")
        if err:
            return err
        active = ifs.get("interfaces", [])
        if not active:
            return {"ok": False, "error": "未找到可用网卡，请显式传入 cidr（仅 192.168.*）"}
        pick = (
            next((x for x in active if x.get("supported") and not x.get("virtual") and x.get("up", True)), None)
            or next((x for x in active if x.get("supported")), None)
        )
        if pick is None or not pick.get("cidr"):
            return {"ok": False, "error": "本机没有 192.168.* 网卡；只允许扫描 192.168.0.0/16 内的网段，请显式传入如 192.168.1.0/24"}
        target = pick["cidr"]
    data, err = await _post("/api/net/scan", {"cidr": target}, timeout=90.0)
    if err:
        return err
    return {
        "ok": True,
        "cidr": data.get("cidr"),
        "alive_count": data.get("alive_count"),
        "scanned": data.get("scanned"),
        "duration_ms": data.get("duration_ms"),
        "methods": data.get("methods"),
        "hosts": data.get("hosts", []),
        "tip": "若某主机有 23/Telnet 端口，可用 telnet_open(host=ip, port=23) 建立交互会话；演示单板请用 list_boards + board_telnet_open / run_board_flow。",
    }


@mcp.tool(description="列出 4 块虚拟演示单板（光猫/FTTR 模拟）：状态、IP、MAC、SN、二次验证类型与演示期望值、当前固件。status 为 recovery 表示 Telnet 不可达、需要组播冲包。")
async def list_boards() -> dict:
    data, err = await _get("/api/state")
    if err:
        return err
    return {"ok": True, "pc_ip": data.get("pc_ip"), "boards": data.get("boards", [])}


@mcp.tool(description="列出可用的固件文件（后端 firmware 目录）：名称、大小、MD5。")
async def list_firmware() -> dict:
    data, err = await _get("/api/state")
    if err:
        return err
    return {"ok": True, "firmware": data.get("firmware", [])}


# --------------------------------------------------------------------------- #
# Tools：一键流程
# --------------------------------------------------------------------------- #
def _log_lines(items: list[dict]) -> list[str]:
    return [f"{i.get('scope')}/{i.get('board_id') or '-'}: {i.get('text')}" for i in items]


@mcp.tool(description=(
    "对虚拟单板执行一键恢复流程并等待结束：组播冲包（仅 Telnet 不可达时）→ Telnet 登录（自动处理 SN/MAC/口令二次验证）→ "
    "下发 tftp -g 让板子拉取固件 → md5sum 校验。firmware 留空取最新固件；返回流程步骤状态、最终 board 状态与本次日志。"
))
async def run_board_flow(board_id: str, firmware: str = "", timeout_s: float = 60.0) -> dict:
    state, err = await _get("/api/state")
    if err:
        return err
    boards = state.get("boards", [])
    board = next((b for b in boards if b["id"] == board_id), None)
    if board is None:
        return {"ok": False, "error": f"未知单板 {board_id}", "available": [b["id"] for b in boards]}
    if not firmware:
        fws = state.get("firmware", [])
        if not fws:
            return {"ok": False, "error": "没有可用固件"}
        firmware = fws[-1]["name"]
    started = time.time()
    data, err = await _post(f"/api/boards/{board_id}/run", {"firmware": firmware})
    if err:
        return err
    deadline = time.monotonic() + max(5.0, min(float(timeout_s), 180.0))
    while True:
        st, e2 = await _get("/api/state")
        if e2:
            return e2
        b = next((x for x in st.get("boards", []) if x["id"] == board_id), None)
        flow = (st.get("flows") or {}).get(board_id) or {}
        if b is not None and flow and not flow.get("active"):
            logs, _ = await _get(f"/api/logs?limit=30&board_id={urllib.parse.quote(board_id)}")
            lines = _log_lines([x for x in (logs or {}).get("logs", []) if x.get("ts", 0) >= started - 1])
            return {
                "ok": b.get("status") == "done",
                "board_id": board_id,
                "firmware": firmware,
                "board_status": b.get("status"),
                "message": b.get("message"),
                "steps": flow.get("steps", []),
                "error": flow.get("error") or None,
                "logs": lines,
            }
        if time.monotonic() >= deadline:
            return {
                "ok": False,
                "error": f"等待流程结束超时（{timeout_s}s）",
                "board_status": (b or {}).get("status"),
                "flow": flow,
            }
        await asyncio.sleep(0.5)


@mcp.tool(description="查询某块虚拟单板的当前状态与流程进度（非阻塞）：board + flow.steps。")
async def get_board_flow(board_id: str) -> dict:
    st, err = await _get("/api/state")
    if err:
        return err
    b = next((x for x in st.get("boards", []) if x["id"] == board_id), None)
    if b is None:
        return {"ok": False, "error": f"未知单板 {board_id}", "available": [x["id"] for x in st.get("boards", [])]}
    flow = (st.get("flows") or {}).get(board_id) or {}
    return {"ok": True, "board": b, "flow": flow}


@mcp.tool(description=(
    "批量并发执行一键流程：board_ids 留空表示对全部空闲单板并行执行（recovery 单板自动先组播冲包）；"
    "也可传逗号分隔的单板 id。阻塞直到全部结束或超时，返回每块单板的最终状态、固件与步骤。"
))
async def run_batch_flows(board_ids: str = "", firmware: str = "", timeout_s: float = 90.0) -> dict:
    ids = [x.strip() for x in board_ids.split(",") if x.strip()] or None
    data, err = await _post("/api/run-batch", {"board_ids": ids, "firmware": firmware})
    if err:
        return err
    started = data.get("started", [])
    firmware_used = data.get("firmware")
    if not started:
        return {"ok": False, "error": "没有可执行的单板", "skipped": data.get("skipped", [])}
    deadline = time.monotonic() + max(10.0, min(float(timeout_s), 240.0))
    while True:
        st, e2 = await _get("/api/state")
        if e2:
            return e2
        flows = st.get("flows") or {}
        boards = {b["id"]: b for b in st.get("boards", [])}
        if all(not (flows.get(bid) or {}).get("active") for bid in started):
            results = [
                {
                    "board_id": bid,
                    "name": boards[bid]["name"],
                    "status": boards[bid]["status"],
                    "firmware": boards[bid].get("firmware"),
                    "message": boards[bid].get("message"),
                    "steps": [f"{s['key']}={s['status']}" for s in (flows.get(bid) or {}).get("steps", [])],
                }
                for bid in started if bid in boards
            ]
            return {
                "ok": all(r["status"] == "done" for r in results),
                "firmware": firmware_used,
                "started": started,
                "skipped": data.get("skipped", []),
                "results": results,
            }
        if time.monotonic() >= deadline:
            return {"ok": False, "error": f"等待批量流程超时（{timeout_s}s）", "started": started}
        await asyncio.sleep(0.5)


@mcp.tool(description=(
    "读取持久化的运行历史（一键流程 / 批量的成功与失败记录）：时间、板卡、型号、MAC、SN、固件、结果、耗时、错误；"
    "返回统计（总次数、成功、失败、成功率）。可按 board_id 过滤。"
))
async def get_run_history(limit: int = 20, board_id: str = "") -> dict:
    params = {"limit": max(1, min(int(limit), 200))}
    if board_id:
        params["board_id"] = board_id
    data, err = await _get("/api/history?" + urllib.parse.urlencode(params))
    if err:
        return err
    return {"ok": True, "stats": data.get("stats", {}), "runs": data.get("runs", [])}


@mcp.tool(description=(
    "把本机一个 .bin 固件文件上传到工作台的 TFTP 固件目录，供批量/一键流程使用。"
    "path 为本地绝对路径或相对路径，文件名沿用原文件名（只允许字母/数字/._-，最大 64 MB）；返回 size 与 md5。"
))
async def upload_firmware(path: str) -> dict:
    src = Path(path).expanduser()
    if not src.is_file():
        return {"ok": False, "error": f"文件不存在: {src}"}
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._\-]{0,79}\.bin", src.name):
        return {"ok": False, "error": "文件名只能包含字母/数字/._-，且以 .bin 结尾"}
    data = src.read_bytes()
    if not data or len(data) > 64 * 1024 * 1024:
        return {"ok": False, "error": "文件为空或超过 64 MB"}
    return await _put_raw("/api/firmware/" + urllib.parse.quote(src.name), data)


@mcp.tool(description=(
    "分析内部组播冲包工具的 Wireshark 抓包（.pcap / .pcapng，≤25MB）：提取目的 MAC/IP/端口、"
    "二层/三层封装、payload 公共头、分片序号候选、发送间隔，并给出字段表（Markdown）与回放 token。"
    "抓包应包含「启动 → 板子重新上电 → 响应 → 停止」完整时序，最好另抓成功/失败/空发各一份。"
))
async def analyze_pcap(path: str) -> dict:
    src = Path(path).expanduser()
    if not src.is_file():
        return {"ok": False, "error": f"文件不存在: {src}"}
    data = src.read_bytes()
    if len(data) > 25 * 1024 * 1024:
        return {"ok": False, "error": "抓包文件超过 25 MB"}
    return await _post_raw("/api/flash/analyze-pcap?name=" + urllib.parse.quote(src.name), data)


@mcp.tool(description=(
    "把已分析抓包中的某条 UDP 流原样回放（三层组播/单播，无需 Npcap），用于验证协议字段与板子响应。"
    "token 来自 analyze_pcap；iface_ip 是连接单板的本机网卡 IP；rounds 1~20；二层原始帧请使用 Wireshark/Npcap。"
))
async def replay_pcap(token: str, flow_index: int = 0, iface_ip: str = "",
                      target_ip: str = "", target_port: int = 0,
                      rounds: int = 1, gap_ms: float = 0.0) -> dict:
    if not iface_ip:
        ifs, err = await _get("/api/net/interfaces")
        if err:
            return err
        pick = next((x for x in ifs.get("interfaces", []) if x.get("supported") and not x.get("virtual")), None)
        if not pick:
            return {"ok": False, "error": "未找到 192.168 网卡，请显式传入 iface_ip"}
        iface_ip = pick["ip"]
    return await _post("/api/flash/replay", {
        "token": token, "flow_index": flow_index, "iface_ip": iface_ip,
        "target_ip": target_ip, "target_port": target_port,
        "rounds": rounds, "gap_ms": gap_ms,
    })


@mcp.tool(description="把真实扫 IP 发现的一台主机登记为工作台单板（真机模式）；返回新单板信息。")
async def add_board_from_scan(ip: str, mac: str = "", sn: str = "", name: str = "",
                              model: str = "", preset: str = "dopra_wap",
                              twofa: str = "none", twofa_value: str = "") -> dict:
    return await _post("/api/boards/from-scan", {
        "ip": ip, "mac": mac, "sn": sn, "name": name, "model": model,
        "preset": preset, "twofa": twofa, "twofa_value": twofa_value,
    })


@mcp.tool(description="移除由 add_board_from_scan 登记的真机单板（内置演示单板不可删除）。")
async def remove_board(board_id: str) -> dict:
    return await _delete(f"/api/boards/{board_id}")


@mcp.tool(description="真机模式人工组播冲包完成后放行等待中的一键流程（board_id 为单板 id）。")
async def confirm_manual_flash(board_id: str) -> dict:
    return await _post(f"/api/boards/{board_id}/confirm-flash", {})


@mcp.tool(description="重置演示环境：停止所有流程/会话，单板恢复初始状态（光猫 G3 回到待组播冲包）。")
async def reset_demo() -> dict:
    data, err = await _post("/api/reset")
    if err:
        return err
    return {"ok": True, "message": "演示环境已重置"}


# --------------------------------------------------------------------------- #
# Tools：Telnet 会话
# --------------------------------------------------------------------------- #
@mcp.tool(description=(
    "打开一条到真实主机的 Telnet 会话（默认 23 端口），返回 session_id 与 initial_output。"
    "随后用 telnet_expect 等待提示符、telnet_send 发送输入；真实 NAS 登录可用 telnet_login(session_id, profile)。"
))
async def telnet_open(host: str, port: int = 23) -> dict:
    data, err = await _post("/api/telnet/sessions", {"host": host, "port": port}, timeout=15.0)
    if err:
        return err
    return {
        "ok": True,
        "session_id": data.get("session_id"),
        "host": data.get("host"),
        "port": data.get("port"),
        "initial_output": data.get("initial_output", ""),
        "next": "用 telnet_expect(session_id, pattern) 匹配提示符（如 login:），再用 telnet_send 输入。",
    }


@mcp.tool(description=(
    "打开一条到虚拟单板的可编程 Telnet 会话（免填内部端口）。若单板处于 recovery（Telnet 不可达）会返回错误，"
    "此时先用 run_board_flow 触发组播冲包。返回 session_id 与 initial_output。"
))
async def board_telnet_open(board_id: str) -> dict:
    data, err = await _post("/api/telnet/sessions", {"board_id": board_id}, timeout=15.0)
    if err:
        return err
    return {
        "ok": True,
        "session_id": data.get("session_id"),
        "board_id": board_id,
        "host": data.get("host"),
        "initial_output": data.get("initial_output", ""),
        "next": "用 telnet_expect / telnet_send 按 board-toolkit://playbook 的登录链操作（root / admin / 二次验证 → WAP> → su → shell）。",
    }


@mcp.tool(description=(
    "在 Telnet 会话中等待正则 pattern 出现。返回 matched/match/output（自上次成功消费以来的输出）；"
    "超时返回 matched=false, timeout=true, output 为已收到的输出，可据此调整更宽松的正则后重试。"
    "pattern 是 Python 正则，例如 \"login:\\\\s*\"、\"Password:\\\\s*\"、\"WAP>\\\\s*\"、\"Transfer complete\\\\.\"。"
))
async def telnet_expect(session_id: str, pattern: str, timeout: float = 5.0, consume: bool = True) -> dict:
    data, err = await _post(f"/api/telnet/sessions/{urllib.parse.quote(session_id)}/expect",
                            {"pattern": pattern, "timeout": timeout, "consume": consume},
                            timeout=max(10.0, timeout + 10.0))
    if err:
        return err
    return {
        "ok": True,
        "session_id": session_id,
        "matched": data.get("matched"),
        "match": data.get("match", ""),
        "timeout": data.get("timeout", False),
        "eof": data.get("eof", False),
        "output": data.get("output", ""),
        "hint": data.get("hint", ""),
    }


@mcp.tool(description="向 Telnet 会话发送文本；newline=True（默认）时追加 CRLF 作为一行命令/输入。")
async def telnet_send(session_id: str, text: str, newline: bool = True) -> dict:
    data, err = await _post(f"/api/telnet/sessions/{urllib.parse.quote(session_id)}/send",
                            {"text": text, "newline": newline})
    if err:
        return err
    return {"ok": True, "session_id": session_id, "sent": True}


@mcp.tool(description=(
    "用预置凭据配置（profile）登录 Telnet 会话：自动等待 login 提示 → 发送用户名 → 等待 Password 提示 → 发送口令 → 等待 shell 提示符。"
    "口令只存在于服务端配置中，不会返回给模型。profile 名称见 profiles.local.json（例如 nas-watcher）。"
))
async def telnet_login(session_id: str, profile: str) -> dict:
    profiles = _load_profiles()
    if not profiles:
        return {"ok": False, "error": f"未找到凭据配置 {PROFILES_PATH}（可参考 profiles.example.json）"}
    cfg = profiles.get(profile)
    if not isinstance(cfg, dict):
        return {"ok": False, "error": f"未知 profile: {profile}", "available": sorted(profiles.keys())}
    username = str(cfg.get("username", ""))
    password = _resolve_secret(cfg)
    if not username or password is None:
        return {"ok": False, "error": f"profile {profile} 配置不完整（需要 username 与 password/env_file+key）"}
    sid = urllib.parse.quote(session_id)
    login_pat = cfg.get("login_prompt", r"login:\s*")
    pw_pat = cfg.get("password_prompt", r"[Pp]assword:\s*")
    success_pat = cfg.get("success_pattern", r"[$#]\s*$")
    tmo = float(cfg.get("timeout", 8.0))

    r1, err = await _post(f"/api/telnet/sessions/{sid}/expect",
                          {"pattern": login_pat, "timeout": tmo, "consume": True}, timeout=tmo + 10)
    if err:
        return err
    if not r1.get("matched"):
        return {"ok": False, "stage": "wait_login_prompt", "output": r1.get("output", ""),
                "hint": "未等到登录提示符；可先 telnet_expect 查看当前输出。"}
    await _post(f"/api/telnet/sessions/{sid}/send", {"text": username, "newline": True})
    r2, err = await _post(f"/api/telnet/sessions/{sid}/expect",
                          {"pattern": pw_pat, "timeout": tmo, "consume": True}, timeout=tmo + 10)
    if err:
        return err
    if not r2.get("matched"):
        return {"ok": False, "stage": "wait_password_prompt", "output": r2.get("output", ""),
                "hint": "未等到口令提示符；用户名可能不对或该设备没有口令提示。"}
    await _post(f"/api/telnet/sessions/{sid}/send", {"text": password, "newline": True})
    r3, err = await _post(f"/api/telnet/sessions/{sid}/expect",
                          {"pattern": success_pat, "timeout": tmo + 2, "consume": True}, timeout=tmo + 12)
    if err:
        return err
    if r3.get("matched"):
        return {"ok": True, "profile": profile, "session_id": session_id,
                "output": r3.get("output", ""), "mfa_required": False}
    return {"ok": False, "stage": "after_password", "session_id": session_id,
            "output": r3.get("output", ""),
            "hint": "口令已发送但未匹配到 shell 提示符；可能需要二次验证或口令错误，查看 output 继续交互。"}


@mcp.tool(description="关闭一条 Telnet 会话。")
async def telnet_close(session_id: str) -> dict:
    data, err = await _delete(f"/api/telnet/sessions/{urllib.parse.quote(session_id)}")
    if err:
        return err
    return {"ok": True, "closed": session_id}


@mcp.tool(description="列出当前仍打开的 Telnet 会话（session_id、host、port、board_id）。")
async def list_telnet_sessions() -> dict:
    data, err = await _get("/api/telnet/sessions")
    if err:
        return err
    return {"ok": True, "sessions": data.get("sessions", [])}


@mcp.tool(description="读取最近事件日志（可按 scope=scan/tftp/flow/sim/system/ai 或 board_id 过滤），用于排障与确认执行结果。")
async def get_logs(limit: int = 30, scope: str = "", board_id: str = "") -> dict:
    params = {"limit": max(1, min(int(limit), 200))}
    if scope:
        params["scope"] = scope
    if board_id:
        params["board_id"] = board_id
    data, err = await _get("/api/logs?" + urllib.parse.urlencode(params))
    if err:
        return err
    return {"ok": True, "logs": [
        {"time": time.strftime("%H:%M:%S", time.localtime(x.get("ts", 0))),
         "scope": x.get("scope"), "board_id": x.get("board_id"),
         "level": x.get("level", "info"), "text": x.get("text", "")}
        for x in data.get("logs", [])
    ]}


# --------------------------------------------------------------------------- #
# 凭据配置（AI 永远看不到口令值）
# --------------------------------------------------------------------------- #
def _load_profiles() -> dict:
    try:
        if not PROFILES_PATH.is_file():
            return {}
        data = json.loads(PROFILES_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _resolve_secret(cfg: dict) -> str | None:
    if cfg.get("password"):
        return str(cfg["password"])
    if cfg.get("env_file") and cfg.get("key"):
        try:
            for ln in Path(cfg["env_file"]).read_text(encoding="utf-8", errors="ignore").splitlines():
                ln = ln.strip()
                if ln.startswith("#") or "=" not in ln:
                    continue
                k, v = ln.split("=", 1)
                if k.strip() == cfg["key"]:
                    return v.strip().strip('"').strip("'")
        except Exception:
            return None
    if cfg.get("env"):
        return os.environ.get(str(cfg["env"]))
    return None


# --------------------------------------------------------------------------- #
# Resources & prompts
# --------------------------------------------------------------------------- #
@mcp.resource("board-toolkit://playbook", name="playbook",
              description="操作手册：工具能力、扫描 → 连接 → 登录 → TFTP → 校验的完整流程与安全边界",
              mime_type="text/markdown")
def playbook() -> str:
    return PLAYBOOK


@mcp.resource("board-toolkit://state", name="state",
              description="当前工作台状态快照（单板、固件、TFTP、PC IP），JSON 文本",
              mime_type="application/json")
async def state_resource() -> str:
    data, err = await _get("/api/state")
    if err:
        return json.dumps(err, ensure_ascii=False)
    return json.dumps(data, ensure_ascii=False, indent=2)


@mcp.prompt(name="recover_board", description="引导 AI 用一键流程修复一块虚拟单板并验证结果")
def recover_board_prompt(board_id: str = "board-3") -> str:
    return (
        f"请先调用 toolkit_status 与 list_boards 了解环境，然后对单板 {board_id} 调用 run_board_flow 执行一键恢复流程，"
        "逐步说明每一步（组播冲包 / Telnet 登录 / TFTP 拉取 / MD5 校验）的结果；若失败，用 get_logs 定位原因并给出后续建议。"
    )


@mcp.prompt(name="explore_network", description="引导 AI 扫描局域网、解释每台设备并尝试 Telnet 连接")
def explore_network_prompt(cidr: str = "") -> str:
    extra = f"（网段 {cidr}）" if cidr else ""
    return (
        f"请调用 scan_network{extra} 扫描本机所在局域网，用表格列出在线设备的 IP、MAC、厂商、识别结果和开放端口；"
        "挑出开放 23 端口的主机，用 telnet_open 打开终端并等待 login 提示，说明下一步如何登录（有 profile 用 telnet_login，否则请我提供账号）。"
        "全程只做只读探测。"
    )


if __name__ == "__main__":
    # stdio 传输：日志走 stderr，不能污染 stdout（JSON-RPC 通道）
    mcp.run(transport="stdio")
