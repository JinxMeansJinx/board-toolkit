"""一键启动演示：python start.py（默认自动打开浏览器，加 --no-browser 不打开）。"""
import sys
import threading
import time
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "backend"))

import uvicorn  # noqa: E402

from app import config  # noqa: E402
from app.main import app  # noqa: E402


def main() -> None:
    if "--no-browser" not in sys.argv:
        def _open() -> None:
            time.sleep(1.5)
            webbrowser.open(f"http://{config.API_HOST}:{config.API_PORT}/")
        threading.Thread(target=_open, daemon=True).start()
    print(f"Board Toolkit DEMO: http://{config.API_HOST}:{config.API_PORT}/")
    uvicorn.run(app, host=config.API_HOST, port=config.API_PORT, log_level="warning")


if __name__ == "__main__":
    main()
