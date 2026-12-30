"""一键启动：python start.py（默认 demo 模式并打开浏览器）。

参数：
  --no-browser          不自动打开浏览器
  --mode real|demo      运行模式（也可用环境变量 BOARD_TOOLKIT_MODE）
  --config <path>       真机模式配置文件（默认 config/real.json）
  --port <n>            监听端口（默认 8765，可用 BOARD_TOOLKIT_PORT）
"""
import os
import sys
import threading
import time
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "backend"))


def _arg_value(flag: str) -> str | None:
    if flag in sys.argv:
        i = sys.argv.index(flag)
        if i + 1 < len(sys.argv):
            return sys.argv[i + 1]
    return None


if _arg_value("--mode"):
    os.environ["BOARD_TOOLKIT_MODE"] = _arg_value("--mode") or "demo"
if _arg_value("--config"):
    os.environ["BOARD_TOOLKIT_CONFIG"] = _arg_value("--config") or ""
if _arg_value("--port"):
    os.environ["BOARD_TOOLKIT_PORT"] = _arg_value("--port") or "8765"

import uvicorn  # noqa: E402

from app import config  # noqa: E402
from app.main import app  # noqa: E402


def main() -> None:
    if "--no-browser" not in sys.argv:
        def _open() -> None:
            time.sleep(1.5)
            webbrowser.open(f"http://{config.API_HOST}:{config.API_PORT}/")
        threading.Thread(target=_open, daemon=True).start()
    print(f"Board Toolkit ({config.MODE or os.environ.get('BOARD_TOOLKIT_MODE', 'demo')}): "
          f"http://{config.API_HOST}:{config.API_PORT}/")
    uvicorn.run(app, host=config.API_HOST, port=config.API_PORT, log_level="warning")


if __name__ == "__main__":
    main()
