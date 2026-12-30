"""全局配置。所有"演示硬件"的地址/端口都在这里，真机接入时只改这一层。"""
import os
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
PROJECT_DIR = BACKEND_DIR.parent
FIRMWARE_DIR = BACKEND_DIR / "firmware"
CONFIG_DIR = PROJECT_DIR / "config"

# 运行模式：demo（虚拟单板，默认）| real（真机，由 config/real.json 驱动）
MODE = "demo"
SHOW_2FA_HINTS = True
REAL_CONFIG_PATH = CONFIG_DIR / "real.json"
PRESETS_CONFIG_PATH = CONFIG_DIR / "presets.json"

# HTTP / WebSocket 服务
API_HOST = "127.0.0.1"
API_PORT = int(os.environ.get("BOARD_TOOLKIT_PORT", "8765"))

# 模拟单板：监听在 127.0.0.1，端口由系统动态分配（见 models.demo_boards 的 telnet_port=0）
SIM_HOST = "127.0.0.1"

# TFTP 服务端（PC 侧），板子从 PC 拉文件
TFTP_PREFERRED_PORT = 69
TFTP_FALLBACK_PORT = 6969

# 展示给板子的"PC IP"（单板执行 tftp 命令时填写的地址）
PC_IP_DISPLAY = "192.168.1.100"

# 演示用的组播冲包通道（占位协议，真实协议需抓包后替换 flasher）
FLASH_HOST = "127.0.0.1"
FLASH_PORT = 17777
FLASH_CHUNK = 1024
