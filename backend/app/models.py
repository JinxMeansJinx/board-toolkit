"""板卡模型。Demo 用虚拟单板；真机上这些字段来自扫描/型号库。"""
from dataclasses import asdict, dataclass, field

from . import config


@dataclass
class Board:
    id: str
    name: str
    model: str
    ip: str
    mac: str
    sn: str
    vendor: str
    twofa: str = "none"          # none | sn | mac | code
    custom_code: str = ""        # twofa == code 时的自定义口令
    telnet_port: int = 23
    firmware: str = ""           # 最近一次校验通过的固件
    status: str = "ready"        # ready | recovery | flashing | login | uploading | verifying | done | error
    message: str = ""
    ping_ms: float = 0.0
    source: str = "demo"         # demo | real
    preset: str = "dopra_wap"    # 登录预设名（见 presets.py）
    username: str = "root"
    password: str = "admin"

    def public(self) -> dict:
        d = asdict(self)
        d.pop("custom_code", None)
        d.pop("password", None)
        # 仅演示环境：把期望的二次验证值暴露给界面，方便手工在终端里输入；真机模式绝不泄露
        if config.SHOW_2FA_HINTS:
            if self.twofa == "sn":
                d["twofa_hint"] = self.sn
            elif self.twofa == "mac":
                d["twofa_hint"] = self.mac
            elif self.twofa == "code":
                d["twofa_hint"] = self.custom_code
            else:
                d["twofa_hint"] = ""
        else:
            d["twofa_hint"] = ""
        return d


def demo_boards() -> list[Board]:
    # telnet_port=0：模拟器启动时由系统分配 127.0.0.1 上的临时端口并回填，避免固定端口被主机其他程序占用
    return [
        Board(
            id="board-1", name="FTTR 主猫 M1", model="FTTR-M1", ip="192.168.1.11",
            mac="A0:1B:2C:00:01:11", sn="FTRR2026A0001", vendor="DEMO-COMM",
            twofa="none", telnet_port=0, status="ready",
            ping_ms=0.8,
        ),
        Board(
            id="board-2", name="FTTR 从猫 S1", model="FTTR-S1", ip="192.168.1.12",
            mac="A0:1B:2C:00:01:12", sn="FTRR2026A0002", vendor="DEMO-COMM",
            twofa="sn", telnet_port=0, status="ready",
            ping_ms=1.1,
        ),
        Board(
            id="board-3", name="光猫 G3", model="ONT-G3", ip="192.168.1.13",
            mac="A0:1B:2C:00:01:13", sn="FTRR2026A0003", vendor="DEMO-COMM",
            twofa="mac", telnet_port=0, status="recovery",
            message="Telnet 23 端口不可达，等待组播冲包", ping_ms=0.9,
        ),
        Board(
            id="board-4", name="光猫 G4", model="ONT-G4", ip="192.168.1.14",
            mac="A0:1B:2C:00:01:14", sn="FTRR2026A0004", vendor="DEMO-COMM",
            twofa="code", custom_code="Dopra#2026",
            telnet_port=0, status="ready",
            ping_ms=1.3,
        ),
    ]
