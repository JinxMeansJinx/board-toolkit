"""登录 / 升级命令预设（机型无关的配置驱动）。

每个 preset 用「等待什么 → 发什么」的有序步骤描述登录链，避免把光猫 WAP、
标准 Linux telnetd、不同固件的提示符写死在流程代码里。步骤里的 {username}、
{password}、{twofa}、{pc_ip}、{firmware}、{local}、{mac}、{sn}、{ip} 会在运行时替换。
"""
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .telnet_session import TelnetSession


@dataclass
class LoginPreset:
    name: str
    description: str
    steps: list[dict[str, Any]] = field(default_factory=list)
    tftp_cmd: str = "tftp -g -l {local} -r {firmware} {pc_ip}"
    tftp_done: str = r"(Transfer complete\.|tftp: [^\r\n]+)"
    md5_cmd: str = "md5sum {local}"
    local_path: str = "/tmp/upgrade.bin"

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "steps": self.steps,
            "tftp_cmd": self.tftp_cmd,
            "tftp_done": self.tftp_done,
            "md5_cmd": self.md5_cmd,
            "local_path": self.local_path,
        }


BUILTIN_PRESETS: dict[str, LoginPreset] = {
    "dopra_wap": LoginPreset(
        name="dopra_wap",
        description="光猫 / FTTR 常见链：Login → Password → [SN/MAC/自定义二次验证] → WAP> → su → SU_WAP> → shell → Dopra Linux #",
        steps=[
            {"expect": r"Login:\s*", "send": "{username}", "timeout": 5},
            {"expect": r"Password:\s*", "send": "{password}", "timeout": 5},
            {"expect": r"(?:Please enter device (?:SN|MAC)[^\r\n:]*:|Enter verification code:)\s*",
             "send": "{twofa}", "timeout": 5, "when": "twofa"},
            {"expect": r"WAP>\s*", "send": "su", "timeout": 5},
            {"expect": r"SU_WAP>\s*", "send": "shell", "timeout": 5},
            {"expect": r"WAP\(Dopra Linux\) #\s*|Dopra Linux #\s*", "send": None, "timeout": 5},
        ],
    ),
    "linux_telnet": LoginPreset(
        name="linux_telnet",
        description="标准 Linux telnetd：login: → Password: → shell 提示符",
        steps=[
            {"expect": r"login:\s*", "send": "{username}", "timeout": 8},
            {"expect": r"[Pp]assword:\s*", "send": "{password}", "timeout": 6},
            {"expect": r"[$#]\s*$", "send": None, "timeout": 6},
        ],
    ),
    "raw_shell": LoginPreset(
        name="raw_shell",
        description="无需登录，直接进入 shell（等待 # / $ 提示符）",
        steps=[{"expect": r"[$#>]\s*$", "send": None, "timeout": 6}],
    ),
}


def load_presets(extra_file: Any = None) -> dict[str, LoginPreset]:
    """内置 preset + 可选本地 JSON 扩展（同名覆盖内置）。"""
    presets = {k: LoginPreset(**v.to_dict()) for k, v in BUILTIN_PRESETS.items()}
    if not extra_file:
        return presets
    path = Path(extra_file)
    if not path.is_file():
        return presets
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return presets
    if isinstance(data, dict):
        for name, cfg in data.items():
            if isinstance(cfg, dict) and isinstance(cfg.get("steps"), list):
                cfg.setdefault("name", name)
                cfg.setdefault("description", "自定义 preset")
                presets[str(name)] = LoginPreset(**cfg)
    return presets


def twofa_value(board: Any) -> str:
    kind = getattr(board, "twofa", "none")
    if kind == "sn":
        return getattr(board, "sn", "")
    if kind == "mac":
        return getattr(board, "mac", "")
    if kind == "code":
        return getattr(board, "custom_code", "")
    return ""


def render(text: str, ctx: dict[str, str]) -> str:
    try:
        return text.format(**ctx)
    except (KeyError, ValueError):
        return text


async def run_login(session: TelnetSession, preset: LoginPreset, board: Any,
                    username: str = "root", password: str = "admin",
                    pc_ip: str = "", firmware: str = "") -> None:
    """按 preset 推进登录；返回时已到达可下发命令的 shell 提示符。"""
    ctx = {
        "username": username or getattr(board, "username", "root"),
        "password": password or getattr(board, "password", "admin"),
        "twofa": twofa_value(board),
        "mac": getattr(board, "mac", ""),
        "sn": getattr(board, "sn", ""),
        "ip": getattr(board, "ip", ""),
        "pc_ip": pc_ip,
        "firmware": firmware,
        "local": preset.local_path,
    }
    has_twofa = getattr(board, "twofa", "none") != "none" and bool(ctx["twofa"])
    for step in preset.steps:
        cond = step.get("when")
        if cond == "twofa" and not has_twofa:
            continue
        if cond == "no_twofa" and has_twofa:
            continue
        pattern = render(str(step["expect"]), ctx)
        await session.expect(pattern, timeout=float(step.get("timeout", 5)))
        send = step.get("send")
        if send:
            await session.send_line(render(str(send), ctx))
