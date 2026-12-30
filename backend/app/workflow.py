"""一键流程：组播冲包（必要时）→ Telnet 登录 → TFTP 拉固件 → MD5 校验。"""
import asyncio
import hashlib
import time
from pathlib import Path

from . import config
from .board_sim import BoardSimulator
from .bus import EventBus
from .flasher import Flasher
from .models import Board
from .telnet_session import TelnetSession

STEP_DEFS = [
    ("flash", "组播冲包"),
    ("login", "Telnet 登录"),
    ("tftp", "TFTP 拉取固件"),
    ("verify", "MD5 校验"),
]

BUSY_STATUSES = {"flashing", "login", "uploading", "verifying"}


def _fresh_steps() -> list[dict]:
    return [{"key": k, "label": label, "status": "pending"} for k, label in STEP_DEFS]


async def auto_login(session: TelnetSession, board: Board) -> None:
    """按光猫/FTTR 的 WAP 登录链自动推进：Login → Password → [二次验证] → WAP> → su → SU_WAP> → shell。"""
    await session.expect(r"Login:\s*", timeout=5)
    await session.send_line("root")
    await session.expect(r"Password:\s*", timeout=5)
    await session.send_line("admin")
    if board.twofa != "none":
        await session.expect(
            r"(?:Please enter device (?:SN|MAC)[^\r\n:]*:|Enter verification code:)\s*", timeout=5)
        value = {"sn": board.sn, "mac": board.mac, "code": board.custom_code}[board.twofa]
        await session.send_line(value)
    await session.expect(r"WAP>\s*", timeout=5)
    await session.send_line("su")
    await session.expect(r"SU_WAP>\s*", timeout=5)
    await session.send_line("shell")
    await session.expect(r"WAP\(Dopra Linux\) #\s*", timeout=5)


class WorkflowManager:
    def __init__(self, sim: BoardSimulator, flasher: Flasher, tftp, bus: EventBus,
                 firmware_dir: Path, history=None) -> None:
        self.sim = sim
        self.flasher = flasher
        self.tftp = tftp
        self.bus = bus
        self.firmware_dir = Path(firmware_dir)
        self.history = history
        self.flows: dict[str, dict] = {bid: self._fresh_flow(bid) for bid in sim.order}
        self._tasks: dict[str, asyncio.Task] = {}

    @staticmethod
    def _fresh_flow(board_id: str) -> dict:
        return {"board_id": board_id, "steps": _fresh_steps(), "active": False,
                "error": "", "firmware": ""}

    def is_running(self, board_id: str) -> bool:
        task = self._tasks.get(board_id)
        return bool(task and not task.done())

    def start(self, board_id: str, firmware: str) -> None:
        if board_id not in self.sim.boards:
            raise KeyError(f"未知单板: {board_id}")
        if self.is_running(board_id):
            raise RuntimeError("该单板已有流程正在执行")
        fw_path = self.firmware_dir / firmware
        if not fw_path.is_file():
            raise FileNotFoundError(f"固件不存在: {firmware}")
        flow = self._fresh_flow(board_id)
        flow["active"] = True
        flow["firmware"] = firmware
        self.flows[board_id] = flow
        self.bus.publish("flow.updated", board_id=board_id, flow=flow)
        self._tasks[board_id] = asyncio.create_task(self._run(board_id, firmware, flow))

    async def cancel_all(self) -> None:
        tasks = [t for t in self._tasks.values() if not t.done()]
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self.flows = {bid: self._fresh_flow(bid) for bid in self.sim.order}

    async def _run(self, board_id: str, firmware: str, flow: dict) -> None:
        sim, bus = self.sim, self.bus
        board = sim.boards[board_id]
        fw_path = self.firmware_dir / firmware
        session: TelnetSession | None = None
        started_at = time.time()
        started_monotonic = time.monotonic()
        outcome = "cancelled"

        def set_step(key: str, status: str) -> None:
            for s in flow["steps"]:
                if s["key"] == key:
                    s["status"] = status
            bus.publish("flow.updated", board_id=board_id, flow=flow)

        def set_board(status: str, message: str = "") -> None:
            if board.status == status and board.message == message:
                return
            board.status = status
            board.message = message
            bus.publish("board.updated", board=board.public())

        def log(text: str, level: str = "info") -> None:
            bus.publish("log", scope="flow", board_id=board_id, level=level, text=text)

        try:
            log(f"开始执行一键流程，固件: {firmware}")
            # 1. 组播冲包（仅在 Telnet 不可达时需要）
            if sim.is_telnet_up(board_id):
                set_step("flash", "skipped")
                log("Telnet 可达，跳过组播冲包")
            else:
                set_step("flash", "running")
                set_board("flashing", "准备通过组播通道冲包")
                log("Telnet 不可达，进入组播冲包")

                def on_progress(pct: int, stage: str, detail: str = "") -> None:
                    bus.publish("flash.progress", board_id=board_id, percent=pct,
                                stage=stage, detail=detail)
                    set_board("flashing", stage)

                await self.flasher.flash(board_id, firmware, on_progress)
                if not sim.is_telnet_up(board_id):
                    raise RuntimeError("冲包后单板 Telnet 仍未就绪")
                set_step("flash", "done")
                log("组播冲包完成，单板 Telnet 已就绪")

            # 2. Telnet 登录（自动适配二次验证）
            set_step("login", "running")
            set_board("login", "正在 Telnet 登录")
            session = await TelnetSession.open(config.SIM_HOST, board.telnet_port, timeout=5)
            await auto_login(session, board)
            steps = {"none": "无二次验证", "sn": "SN 验证", "mac": "MAC 验证", "code": "自定义口令"}
            set_step("login", "done")
            log(f"Telnet 登录成功（{steps.get(board.twofa, board.twofa)}）")

            # 3. 通知单板从 PC 拉取固件（TFTP 服务端在 PC 侧）
            set_step("tftp", "running")
            set_board("uploading", f"等待单板从 {config.PC_IP_DISPLAY} 拉取固件")
            cmd = f"tftp -g -l /tmp/upgrade.bin -r {firmware} {config.PC_IP_DISPLAY}"
            log(f"下发命令: {cmd}")
            await session.send_line(cmd)
            m = await session.expect(r"(Transfer complete\.|tftp: [^\r\n]+)", timeout=30)
            if not m.group(1).startswith("Transfer complete"):
                raise RuntimeError(f"TFTP 拉取失败: {m.group(1)}")
            set_step("tftp", "done")
            log("TFTP 拉取完成")

            # 4. 校验
            set_step("verify", "running")
            set_board("verifying", "校验固件 MD5")
            await session.send_line("md5sum /tmp/upgrade.bin")
            m = await session.expect(r"([0-9a-fA-F]{32})", timeout=5)
            got = m.group(1).lower()
            expected = hashlib.md5(fw_path.read_bytes()).hexdigest()
            log(f"单板 md5sum: {got}")
            if got != expected:
                raise RuntimeError(f"MD5 不一致（期望 {expected}）")
            log(f"MD5 校验通过: {got}")
            set_step("verify", "done")
            board.firmware = firmware
            outcome = "success"
            set_board("done", "固件拉取并校验通过")
            log("一键流程执行成功")
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        except Exception as exc:  # noqa: BLE001
            outcome = "failed"
            flow["error"] = str(exc)
            for s in flow["steps"]:
                if s["status"] == "running":
                    s["status"] = "failed"
            set_board("error", f"失败: {exc}")
            log(f"一键流程失败: {exc}", level="error")
        finally:
            flow["active"] = False
            if self.history is not None:
                try:
                    rec = self.history.record(
                        board_id=board.id, board_name=board.name, model=board.model,
                        mac=board.mac, sn=board.sn, ip=board.ip, firmware=firmware,
                        status=outcome, error=flow.get("error", ""),
                        started_at=started_at, finished_at=time.time(),
                    )
                    rec["duration_ms"] = int((time.monotonic() - started_monotonic) * 1000)
                    bus.publish("history.updated", run=rec)
                except Exception as exc:  # noqa: BLE001
                    log(f"写入运行记录失败: {exc}", level="warn")
            bus.publish("flow.updated", board_id=board_id, flow=flow)
            if session is not None:
                await session.close()
            self.bus.publish("board.updated", board=board.public())
