"""真机模式配置：从 config/real.json 加载单板清单、登录预设、TFTP 与冲包策略。

演示模式（默认）完全不读这个文件；把 BOARD_TOOLKIT_MODE=real 或 start.py --mode real
即可切换到真机工作台，无需修改流程代码。
"""
import ipaddress
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import config
from .models import Board


@dataclass
class RealConfig:
    mode: str = "real"
    pc_ip: str = "192.168.1.100"
    tftp_port: int = 69
    flash_mode: str = "manual"        # manual（外部冲包后确认）| udp_multicast（抓包回放）
    flash_instruction: str = "请在外部组播冲包工具中完成冲包，待单板 Telnet 恢复后点「已冲包，继续」"
    presets_file: str = ""
    default_username: str = "root"
    default_password: str = "admin"
    boards: list[Board] = field(default_factory=list)
    raw: dict = field(default_factory=dict)


def _validate_ip(value: str, field_name: str) -> str:
    try:
        return str(ipaddress.ip_address(value))
    except ValueError as exc:
        raise ValueError(f"{field_name} 不是合法 IP: {value}") from exc


def load_real_config(path: Path | str | None = None) -> RealConfig:
    p = Path(path) if path else config.REAL_CONFIG_PATH
    if not p.is_file():
        return RealConfig()
    data = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("真机配置必须是 JSON 对象")
    cfg = RealConfig(raw=data)
    cfg.pc_ip = _validate_ip(str(data.get("pc_ip", cfg.pc_ip)), "pc_ip")
    cfg.tftp_port = int(data.get("tftp", {}).get("port", cfg.tftp_port))
    flash = data.get("flash") or {}
    cfg.flash_mode = str(flash.get("mode", cfg.flash_mode))
    cfg.flash_instruction = str(flash.get("instruction", cfg.flash_instruction))
    cfg.presets_file = str(data.get("presets_file", ""))
    cfg.default_username = str(data.get("default_username", "root"))
    cfg.default_password = str(data.get("default_password", "admin"))

    seen: set[str] = set()
    for i, item in enumerate(data.get("boards") or []):
        bid = str(item.get("id") or f"board-{i + 1}")
        if bid in seen:
            raise ValueError(f"单板 id 重复: {bid}")
        seen.add(bid)
        ip = _validate_ip(str(item["ip"]), f"boards[{i}].ip")
        twofa = str(item.get("twofa", "none"))
        if twofa not in ("none", "sn", "mac", "code"):
            raise ValueError(f"boards[{i}].twofa 非法: {twofa}")
        cfg.boards.append(Board(
            id=bid,
            name=str(item.get("name", bid)),
            model=str(item.get("model", "unknown")),
            ip=ip,
            mac=str(item.get("mac", "")),
            sn=str(item.get("sn", "")),
            vendor=str(item.get("vendor", "")),
            twofa=twofa,
            custom_code=str(item.get("twofa_value") or item.get("custom_code") or ""),
            telnet_port=int(item.get("telnet_port", 23)),
            status="recovery" if item.get("telnet_down") else "ready",
            message="Telnet 不可达，等待组播冲包" if item.get("telnet_down") else "",
            source="real",
            preset=str(item.get("preset", "dopra_wap")),
            username=str(item.get("username", cfg.default_username)),
            password=str(item.get("password", cfg.default_password)),
        ))
    return cfg


def board_from_scan(payload: dict, *, board_id: str, name: str = "", model: str = "",
                    preset: str = "dopra_wap", twofa: str = "none",
                    twofa_value: str = "", username: str = "root",
                    password: str = "admin") -> Board:
    """把真实扫 IP 的一条结果注册成工作台单板。"""
    ip = _validate_ip(str(payload["ip"]), "ip")
    return Board(
        id=board_id,
        name=name or ip,
        model=model or "unknown",
        ip=ip,
        mac=str(payload.get("mac") or ""),
        sn=str(payload.get("sn") or ""),
        vendor=str(payload.get("vendor") or ""),
        twofa=twofa,
        custom_code=twofa_value,
        telnet_port=23,
        status="ready",
        source="real",
        preset=preset,
        username=username,
        password=password,
    )
