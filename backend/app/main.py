"""FastAPI 入口：REST + 事件 WebSocket + 终端 WebSocket + 静态前端托管。"""
import asyncio
import hashlib
import ipaddress
import os
import re
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import config, netscan
from .ai_telnet import AiTelnetSession
from .board_sim import BoardSimulator
from .history import HistoryStore
from .bus import EventBus
from .flasher import DemoMulticastFlasher, ManualFlasher
from .models import demo_boards
from .pcap_analyze import PcapStore, analyze as analyze_pcap, replay_udp
from .presets import load_presets
from .real_config import board_from_scan, load_real_config
from .telnet_session import TelnetSession
from .tftp_server import TftpServer
from .workflow import WorkflowManager

DIST_DIR = config.PROJECT_DIR / "frontend" / "dist"


class Ctx:
    def __init__(self, bus, boards, tftp, sim, flasher, wf, history,
                 mode="demo", real_config=None, presets=None):
        self.bus = bus
        self.boards = boards
        self.tftp = tftp
        self.sim = sim
        self.flasher = flasher
        self.wf = wf
        self.history = history
        self.mode = mode
        self.real_config = real_config
        self.presets = presets or {}
        self.pcap_store = PcapStore()
        self.ai_sessions: dict[str, AiTelnetSession] = {}


async def close_ai_sessions(c: Ctx) -> None:
    sessions = list(c.ai_sessions.values())
    c.ai_sessions.clear()
    for s in sessions:
        try:
            await s.close()
        except Exception:
            pass


def list_firmware() -> list[dict]:
    out = []
    if config.FIRMWARE_DIR.exists():
        for p in sorted(config.FIRMWARE_DIR.glob("*.bin")):
            out.append({"name": p.name, "size": p.stat().st_size,
                        "md5": hashlib.md5(p.read_bytes()).hexdigest()})
    return out


def snapshot(ctx: Ctx) -> dict:
    return {
        "boards": [b.public() for b in ctx.boards],
        "flows": ctx.wf.flows,
        "tftp": {**ctx.tftp.info(), "pc_ip": config.PC_IP_DISPLAY},
        "firmware": list_firmware(),
        "pc_ip": config.PC_IP_DISPLAY,
        "mode": ctx.mode,
        "presets": [{"name": p.name, "description": p.description} for p in ctx.presets.values()],
        "flash": {
            "mode": getattr(ctx.flasher, "flash_mode",
                            "manual" if ctx.mode == "real" else "demo"),
            "instruction": getattr(ctx.flasher, "instruction", ""),
        },
        "sim": {
            "mode": ctx.mode,
            "note": ("当前为纯软件演示环境：单板为虚拟 Telnet/TFTP 对端，"
                     "组播冲包为占位协议（BFL1），真实协议抓包后替换 flasher。")
            if ctx.mode == "demo" else "真机模式：直连配置文件/扫描登记的真实单板，二次验证值不展示到界面。",
        },
    }


@asynccontextmanager
async def lifespan(app: FastAPI):
    mode = os.environ.get("BOARD_TOOLKIT_MODE", "demo").strip().lower()
    if mode not in ("demo", "real"):
        raise ValueError(f"非法运行模式: {mode}（应为 demo 或 real）")
    config.MODE = mode
    config.SHOW_2FA_HINTS = (mode == "demo")

    real_cfg = None
    presets = load_presets(config.PRESETS_CONFIG_PATH if config.PRESETS_CONFIG_PATH.is_file() else None)
    if mode == "real":
        cfg_path = os.environ.get("BOARD_TOOLKIT_CONFIG") or config.REAL_CONFIG_PATH
        real_cfg = load_real_config(cfg_path)
        config.PC_IP_DISPLAY = real_cfg.pc_ip
        if real_cfg.presets_file:
            presets = load_presets(real_cfg.presets_file if Path(real_cfg.presets_file).is_absolute()
                                   else config.PROJECT_DIR / real_cfg.presets_file)
        boards = real_cfg.boards
        tftp_port = real_cfg.tftp_port
    else:
        boards = demo_boards()
        tftp_port = config.TFTP_PREFERRED_PORT

    bus = EventBus()
    tftp = TftpServer(bus, config.FIRMWARE_DIR, tftp_port, config.TFTP_FALLBACK_PORT)
    sim = BoardSimulator(boards, bus, tftp, demo_mode=(mode == "demo"))
    tftp.resolve_board = sim.resolve_tftp_board if mode == "demo" else sim.resolve_real_tftp_board
    await tftp.start()
    await sim.start()
    if mode == "real":
        flasher = ManualFlasher(bus, real_cfg.flash_instruction)
        flasher.flash_mode = real_cfg.flash_mode
        flasher.instruction = real_cfg.flash_instruction
    else:
        flasher = DemoMulticastFlasher(sim, config.FIRMWARE_DIR)
    db_name = "board_toolkit_real.db" if mode == "real" else "board_toolkit.db"
    history = HistoryStore(config.BACKEND_DIR / "data" / db_name)
    wf = WorkflowManager(sim, flasher, tftp, bus, config.FIRMWARE_DIR, history=history,
                         presets=presets, real_config=real_cfg)
    ctx = Ctx(bus, boards, tftp, sim, flasher, wf, history,
              mode=mode, real_config=real_cfg, presets=presets)
    app.state.ctx = ctx
    bus.publish("log", scope="system", board_id=None, level="info",
                text=f"{'真机' if mode == 'real' else '演示'}环境已启动：TFTP 监听 {tftp_port} 端口"
                     f"（实际 {tftp.port}），{len(boards)} 块单板已注册")
    yield
    await close_ai_sessions(ctx)
    await wf.cancel_all()
    await sim.stop()
    await tftp.stop()
    history.close()


app = FastAPI(title="Board Toolkit DEMO", lifespan=lifespan)


def ctx() -> Ctx:
    return app.state.ctx


class RunRequest(BaseModel):
    firmware: str


async def probe_tcp(host: str, port: int, timeout: float = 0.25) -> bool:
    try:
        _, w = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
        w.close()
        try:
            await w.wait_closed()
        except Exception:
            pass
        return True
    except Exception:
        return False


@app.get("/api/state")
async def api_state():
    return JSONResponse(snapshot(ctx()))


@app.post("/api/scan")
async def api_scan():
    c = ctx()
    await asyncio.sleep(0.35)
    results = []
    for b in c.boards:
        t0 = time.perf_counter()
        host, port = c.wf.target(b)
        up = await probe_tcp(host, port, 0.25)
        rtt = round(b.ping_ms + (time.perf_counter() - t0) * 1000 * 0.05, 1)
        results.append({
            "id": b.id, "ip": b.ip, "mac": b.mac, "sn": b.sn, "model": b.model,
            "vendor": b.vendor, "twofa": b.twofa, "telnet_open": up, "ping_ms": rtt,
        })
    c.bus.publish("log", scope="scan", board_id=None, level="info",
                  text=f"扫描 192.168.1.0/24 完成：发现 {len(results)} 台单板（按 MAC OUI 过滤 {results[0]['vendor']}）")
    c.bus.publish("scan.done", boards=results)
    return {"ok": True, "boards": results, "count": len(results), "scan_ms": 412}


@app.post("/api/boards/{board_id}/run")
async def api_run(board_id: str, req: RunRequest):
    c = ctx()
    try:
        c.wf.start(board_id, req.firmware)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except FileNotFoundError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return {"ok": True}


@app.post("/api/reset")
async def api_reset():
    c = ctx()
    await close_ai_sessions(c)
    await c.wf.cancel_all()
    for bid in c.sim.order:
        c.tftp.cancel_if_board_reset(bid)
    await c.sim.reset_all()
    payload = snapshot(c)
    c.bus.publish("snapshot", **payload)
    c.bus.publish("log", scope="system", board_id=None, level="info", text="工作台环境已重置")
    return {"ok": True}


class AddBoardRequest(BaseModel):
    ip: str
    mac: str = ""
    sn: str = ""
    vendor: str = ""
    name: str = ""
    model: str = ""
    preset: str = "dopra_wap"
    twofa: str = "none"
    twofa_value: str = ""
    username: str = "root"
    password: str = "admin"
    board_id: str = ""


@app.post("/api/boards/from-scan")
async def api_add_board_from_scan(req: AddBoardRequest):
    """把真实扫 IP 发现的一台设备登记为工作台单板（真机模式使用）。"""
    c = ctx()
    bid = req.board_id.strip() or f"real-{uuid.uuid4().hex[:8]}"
    try:
        board = board_from_scan(
            req.model_dump(), board_id=bid, name=req.name, model=req.model,
            preset=req.preset, twofa=req.twofa, twofa_value=req.twofa_value,
            username=req.username, password=req.password,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    try:
        c.sim.add_board(board)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    c.wf.flows[bid] = c.wf._fresh_flow(bid)
    c.bus.publish("board.updated", board=board.public())
    c.bus.publish("log", scope="system", board_id=bid, level="info",
                  text=f"已登记真实单板 {board.name}（{board.ip} · preset={board.preset} · 2FA={board.twofa}）")
    return {"ok": True, "board": board.public()}


@app.delete("/api/boards/{board_id}")
async def api_remove_board(board_id: str):
    """移除扫描登记的真机单板；演示内置单板不可删除。"""
    c = ctx()
    if board_id not in c.sim.boards:
        raise HTTPException(status_code=404, detail=f"未知单板: {board_id}")
    if c.wf.is_running(board_id):
        raise HTTPException(status_code=409, detail="该单板流程正在运行，无法移除")
    try:
        c.sim.remove_board(board_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    c.wf.flows.pop(board_id, None)
    c.bus.publish("snapshot", **snapshot(c))
    c.bus.publish("log", scope="system", board_id=None, level="info", text=f"已移除登记单板 {board_id}")
    return {"ok": True, "removed": board_id}


@app.post("/api/boards/{board_id}/confirm-flash")
async def api_confirm_flash(board_id: str):
    """人工组播冲包完成后放行等待中的一键流程（真机模式 manual 冲包）。"""
    c = ctx()
    if board_id not in c.sim.boards:
        raise HTTPException(status_code=404, detail=f"未知单板: {board_id}")
    flasher = c.flasher
    if not hasattr(flasher, "confirm") or not flasher.confirm(board_id):
        raise HTTPException(status_code=409, detail="该单板当前不在等待人工冲包确认")
    c.bus.publish("log", scope="flow", board_id=board_id, level="info", text="已确认人工组播冲包完成")
    return {"ok": True, "board_id": board_id}


@app.get("/api/logs")
async def api_logs(limit: int = 50, scope: str | None = None, board_id: str | None = None):
    c = ctx()
    items = c.bus.recent_logs(limit, scope or None, board_id or None)
    return {"ok": True, "logs": [{"ts": e["ts"], **e["payload"]} for e in items]}


@app.get("/api/history")
async def api_history(limit: int = 50, board_id: str | None = None):
    c = ctx()
    return {"ok": True, "runs": c.history.list(limit, board_id or None), "stats": c.history.stats()}


@app.get("/api/history/export.csv")
async def api_history_csv():
    c = ctx()
    csv_text = c.history.csv_text()
    return Response(
        content=csv_text.encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="board-toolkit-history.csv"'},
    )


class BatchRunRequest(BaseModel):
    board_ids: list[str] | None = None
    firmware: str = ""


@app.post("/api/run-batch")
async def api_run_batch(req: BatchRunRequest):
    """批量启动流程：不传 board_ids 则对所有空闲单板并发执行（多板并行）。"""
    c = ctx()
    firmware = req.firmware.strip()
    if not firmware:
        fws = list_firmware()
        if not fws:
            raise HTTPException(status_code=400, detail="没有可用固件，请先上传")
        firmware = fws[-1]["name"]
    if not (config.FIRMWARE_DIR / firmware).is_file():
        raise HTTPException(status_code=400, detail=f"固件不存在: {firmware}")
    target_ids = req.board_ids or [b.id for b in c.boards]
    started: list[str] = []
    skipped: list[dict] = []
    for bid in target_ids:
        if bid not in c.sim.boards:
            skipped.append({"board_id": bid, "reason": "未知单板"})
            continue
        if c.wf.is_running(bid):
            skipped.append({"board_id": bid, "reason": "已有流程在运行"})
            continue
        try:
            c.wf.start(bid, firmware)
            started.append(bid)
        except Exception as exc:  # noqa: BLE001
            skipped.append({"board_id": bid, "reason": str(exc)})
    c.bus.publish("log", scope="flow", board_id=None, level="info",
                  text=f"批量执行：固件 {firmware} · 启动 {len(started)} 块 · 跳过 {len(skipped)} 块")
    return {"ok": True, "firmware": firmware, "started": started, "skipped": skipped}


@app.put("/api/firmware/{name}")
async def api_firmware_upload(name: str, request: Request):
    """上传固件（原始二进制 body，最大 64 MB），落盘到 backend/firmware 并返回新列表。"""
    c = ctx()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._\-]{0,79}\.bin", name):
        raise HTTPException(status_code=400, detail="文件名只能包含字母/数字/._-，且以 .bin 结尾")
    data = await request.body()
    if not data:
        raise HTTPException(status_code=400, detail="空文件")
    if len(data) > 64 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="文件过大（最大 64 MB）")
    config.FIRMWARE_DIR.mkdir(parents=True, exist_ok=True)
    target = config.FIRMWARE_DIR / name
    tmp = target.with_suffix(".bin.uploading")
    tmp.write_bytes(data)
    tmp.replace(target)
    md5 = hashlib.md5(data).hexdigest()
    fws = list_firmware()
    c.bus.publish("firmware.updated", firmware=fws)
    c.bus.publish("log", scope="system", board_id=None, level="info",
                  text=f"固件已上传: {name}（{len(data)} 字节 · MD5 {md5}）")
    return {"ok": True, "name": name, "size": len(data), "md5": md5, "firmware": fws}


@app.post("/api/flash/analyze-pcap")
async def api_analyze_pcap(request: Request):
    """上传 Wireshark 抓包（.pcap / .pcapng，≤25MB），返回协议字段分析与回放 token。"""
    data = await request.body()
    if not data:
        raise HTTPException(status_code=400, detail="空的抓包文件")
    name = request.headers.get("X-Filename", request.query_params.get("name", "capture.pcap"))
    try:
        report = analyze_pcap(data, name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"抓包解析失败: {exc}") from None
    token = ctx().pcap_store.put(report["flows"])
    report["token"] = token
    for f in report["flows"]:
        f.pop("_payloads", None)
    ctx().bus.publish("log", scope="scan", board_id=None, level="info",
                      text=f"分析抓包 {name}：{report['frames']} 帧 / {report['flow_count']} 条流 · token={token}")
    return report


class PcapReplayRequest(BaseModel):
    token: str
    flow_index: int = 0
    iface_ip: str
    target_ip: str = ""
    target_port: int = 0
    rounds: int = 1
    gap_ms: float = 0.0


@app.post("/api/flash/replay")
async def api_flash_replay(req: PcapReplayRequest):
    """从已分析的抓包里回放指定流的 UDP payload（三层；二层原始帧需 Npcap，不支持）。"""
    c = ctx()
    flows = c.pcap_store.sessions.get(req.token)
    if not flows or not (0 <= req.flow_index < len(flows)):
        raise HTTPException(status_code=400, detail="无效的 token 或流序号，请先重新分析抓包")
    if c.pcap_store.tasks.get(req.token) and not c.pcap_store.tasks[req.token].done():
        raise HTTPException(status_code=409, detail="该抓包正在回放中")
    try:
        ipaddress.ip_address(req.iface_ip)
        if req.target_ip:
            ipaddress.ip_address(req.target_ip)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="iface_ip / target_ip 非法") from None
    task = asyncio.create_task(replay_udp(
        c.pcap_store, req.token, req.flow_index, req.iface_ip, req.target_ip,
        req.target_port, req.rounds, req.gap_ms, c.bus))
    c.pcap_store.tasks[req.token] = task
    c.bus.publish("log", scope="scan", board_id=None, level="info",
                  text=f"开始回放抓包流 #{req.flow_index}（{req.rounds} 轮 · 出口 {req.iface_ip}）")
    return {"ok": True, "token": req.token, "flow_index": req.flow_index}


@app.get("/api/flash/replay/status")
async def api_flash_replay_status(token: str = ""):
    tasks = ctx().pcap_store.tasks
    if token:
        t = tasks.get(token)
        return {"ok": True, "running": bool(t and not t.done()), "token": token}
    return {"ok": True, "running": [k for k, t in tasks.items() if not t.done()]}


@app.post("/api/flash/replay/stop")
async def api_flash_replay_stop(token: str):
    ok = ctx().pcap_store.stop(token)
    if not ok:
        raise HTTPException(status_code=409, detail="该 token 当前没有正在进行的回放")
    return {"ok": True, "stopped": token}


class TelnetSessionOpenRequest(BaseModel):
    board_id: str | None = None
    host: str | None = None
    port: int = 23


class TelnetExpectRequest(BaseModel):
    pattern: str
    timeout: float = 5.0
    consume: bool = True


class TelnetSendRequest(BaseModel):
    text: str
    newline: bool = True


@app.post("/api/telnet/sessions")
async def api_telnet_open(req: TelnetSessionOpenRequest):
    """为 AI / MCP 打开一条可编程 Telnet 会话（虚拟单板用 board_id，真实主机用 host+port）。"""
    c = ctx()
    board = None
    display_host = ""
    if req.board_id:
        board = c.sim.boards.get(req.board_id)
        if board is None:
            raise HTTPException(status_code=404, detail=f"未知单板: {req.board_id}")
        if not (await c.wf.reachable(board)):
            raise HTTPException(status_code=409,
                                detail=f"{board.name} 的 Telnet 当前不可达，请先执行一键流程（组播冲包）")
        host, port = c.wf.target(board)
        display_host = board.ip
    else:
        if not req.host:
            raise HTTPException(status_code=400, detail="需要 board_id 或 host")
        host = req.host.strip()
        try:
            ipaddress.ip_address(host)
        except ValueError:
            if not re.fullmatch(r"[A-Za-z0-9.\-]{1,253}", host):
                raise HTTPException(status_code=400, detail="非法 host") from None
        port = int(req.port)
        if not (1 <= port <= 65535):
            raise HTTPException(status_code=400, detail="非法端口")
        display_host = host
    try:
        inst = await AiTelnetSession.open(host, port, board_id=req.board_id, timeout=5)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"连接 {display_host}:{port} 失败: {exc}") from None
    initial = await inst.wait_initial(1.0)
    c.ai_sessions[inst.id] = inst
    c.bus.publish("log", scope="ai", board_id=req.board_id, level="info",
                  text=f"AI 打开 Telnet 会话 → {display_host}:{port}（session {inst.id}）")
    return {"ok": True, "session_id": inst.id, "host": display_host, "port": port,
            "board_id": req.board_id, "initial_output": initial}


@app.get("/api/telnet/sessions")
async def api_telnet_sessions():
    c = ctx()
    return {"ok": True, "sessions": [s.info() for s in c.ai_sessions.values() if not s.closed]}


@app.post("/api/telnet/sessions/{session_id}/expect")
async def api_telnet_expect(session_id: str, req: TelnetExpectRequest):
    c = ctx()
    inst = c.ai_sessions.get(session_id)
    if inst is None:
        raise HTTPException(status_code=404, detail="未知会话（可能已关闭）")
    try:
        res = await inst.expect(req.pattern, timeout=req.timeout, consume=req.consume)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return {"ok": True, "session_id": session_id, **res}


@app.post("/api/telnet/sessions/{session_id}/send")
async def api_telnet_send(session_id: str, req: TelnetSendRequest):
    c = ctx()
    inst = c.ai_sessions.get(session_id)
    if inst is None:
        raise HTTPException(status_code=404, detail="未知会话（可能已关闭）")
    try:
        res = await inst.send(req.text, newline=req.newline)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return {"ok": True, "session_id": session_id, **res}


@app.delete("/api/telnet/sessions/{session_id}")
async def api_telnet_close(session_id: str):
    c = ctx()
    inst = c.ai_sessions.pop(session_id, None)
    if inst is None:
        raise HTTPException(status_code=404, detail="未知会话（可能已关闭）")
    await inst.close()
    return {"ok": True, "closed": session_id}


class NetScanRequest(BaseModel):
    cidr: str


@app.get("/api/net/interfaces")
async def api_net_interfaces():
    return {"ok": True, "interfaces": netscan.list_interfaces()}


@app.post("/api/net/scan")
async def api_net_scan(req: NetScanRequest):
    c = ctx()
    cidr = req.cidr.strip()
    try:
        net = netscan.normalize_target(cidr)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    c.bus.publish("log", scope="scan", board_id=None, level="info",
                  text=f"开始真实扫描 {net}（仅 192.168.* · 默认 /24）")
    try:
        result = await netscan.scan_subnet(str(net))
    except Exception as exc:  # noqa: BLE001
        c.bus.publish("log", scope="scan", board_id=None, level="error", text=f"扫描失败: {exc}")
        raise HTTPException(status_code=500, detail=f"扫描失败: {exc}") from exc
    c.bus.publish(
        "log", scope="scan", board_id=None, level="info",
        text=f"真实扫描完成：{result['cidr']} 发现 {result['alive_count']} 台设备（{result['duration_ms']} ms）")
    c.bus.publish("net.scan.result", **result)
    return {"ok": True, **result}


@app.websocket("/ws/net/terminal/{ip}")
async def ws_net_terminal(ws: WebSocket, ip: str):
    """真实主机的 Telnet 终端（默认 23 端口，可用 ?port= 覆盖）。"""
    await ws.accept()
    try:
        ipaddress.ip_address(ip)
    except ValueError:
        await ws.send_text("\r\n[错误] 非法 IP 地址\r\n")
        await ws.close()
        return
    port = ws.query_params.get("port")
    try:
        port_num = int(port) if port else 23
        if not (1 <= port_num <= 65535):
            raise ValueError
    except ValueError:
        await ws.send_text("\r\n[错误] 非法端口\r\n")
        await ws.close()
        return
    await _relay_telnet(ws, ip, port_num, label=f"{ip}:{port_num}")


@app.websocket("/ws/events")
async def ws_events(ws: WebSocket):
    await ws.accept()
    c = ctx()
    q = c.bus.subscribe()
    await ws.send_json({"type": "init", "payload": snapshot(c), "ts": time.time()})

    async def recv_loop() -> None:
        while True:
            msg = await ws.receive()
            if msg.get("type") == "websocket.disconnect":
                return

    recv_task = asyncio.create_task(recv_loop())
    try:
        while True:
            get_task = asyncio.create_task(q.get())
            done, pending = await asyncio.wait({get_task, recv_task}, return_when=asyncio.FIRST_COMPLETED)
            if recv_task in done:
                get_task.cancel()
                break
            ev = get_task.result()
            await ws.send_json(ev)
    except (WebSocketDisconnect, RuntimeError, asyncio.CancelledError, ConnectionError):
        pass
    finally:
        recv_task.cancel()
        c.bus.unsubscribe(q)
        try:
            await ws.close()
        except Exception:
            pass


@app.websocket("/ws/terminal/{board_id}")
async def ws_terminal(ws: WebSocket, board_id: str):
    await ws.accept()
    c = ctx()
    board = c.sim.boards.get(board_id)
    if board is None:
        await ws.send_text("\r\n[错误] 未知单板\r\n")
        await ws.close()
        return
    if not (await c.wf.reachable(board)):
        await ws.send_text(f"\r\n\x1b[33m[提示] {board.name} 的 Telnet 端口不可达，"
                           f"请先执行「组播冲包」或一键恢复流程。\x1b[0m\r\n")
        await ws.close()
        return

    host, port = c.wf.target(board)
    await _relay_telnet(ws, host, port, label=board.name)


async def _relay_telnet(ws: WebSocket, host: str, port: int, label: str = "") -> None:
    """把一条 Telnet 会话（字节流经 TelnetCodec 协商/剥离）桥接到浏览器 xterm.js。"""
    rx: asyncio.Queue[str] = asyncio.Queue()
    try:
        session = await TelnetSession.open(host, port, timeout=5, on_data=rx.put_nowait)
    except Exception as exc:  # noqa: BLE001
        await ws.send_text(f"\r\n\x1b[31m[错误] 无法连接 {label or host}:{port}：{exc}\x1b[0m\r\n")
        try:
            await ws.close()
        except Exception:
            pass
        return

    async def to_ws() -> None:
        while True:
            text = await rx.get()
            # 合并已到达的输出块，显著减少 WebSocket 帧数与 xterm.write 次数
            while True:
                try:
                    text += rx.get_nowait()
                except asyncio.QueueEmpty:
                    break
            await ws.send_text(text)

    async def from_ws() -> None:
        while True:
            data = await ws.receive_text()
            # 小包不逐个 drain（write 缓冲 + 背压检查在 send_raw 内处理）
            await session.send_raw(data.encode("utf-8"), drain=False)

    tasks = [asyncio.create_task(to_ws()), asyncio.create_task(from_ws())]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    except (WebSocketDisconnect, RuntimeError, asyncio.CancelledError):
        pass
    finally:
        for t in tasks:
            t.cancel()
        await session.close()
        try:
            await ws.close()
        except Exception:
            pass


if DIST_DIR.exists():
    assets = DIST_DIR / "assets"
    if assets.exists():
        app.mount("/assets", StaticFiles(directory=str(assets)), name="assets")


@app.get("/")
async def index():
    index_file = DIST_DIR / "index.html"
    if index_file.exists():
        return FileResponse(str(index_file))
    return JSONResponse({
        "message": "前端尚未构建：请在 frontend 目录执行 npm install && npm run build，"
                   "或使用 vite dev server (5173) 开发。",
        "api": "/api/state",
    })
