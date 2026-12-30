"""真机模式端到端冒烟（无需硬件：以本机 demo 服务的虚拟单板作为真实 TCP 对端）。

前提：demo 后端已在 127.0.0.1:8765 运行（start.py --no-browser）。
本脚本会在临时端口 8766 拉起一个 --mode real 后端，验证：
配置加载 / 二次验证值不泄露 / 扫描结果登记 / 真实 TCP 登录 + TFTP + MD5 / 人工冲包确认 / 运行台账。
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEMO = "http://127.0.0.1:8765"
REAL = "http://127.0.0.1:8766"


def get(base: str, path: str, timeout: float = 10.0):
    with urllib.request.urlopen(base + path, timeout=timeout) as r:
        return r.status, json.loads(r.read().decode())


def post(base: str, path: str, body=None, timeout: float = 60.0):
    data = json.dumps(body or {}).encode()
    req = urllib.request.Request(base + path, data=data, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


def wait_for(base: str, seconds: float = 15.0):
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            return get(base, "/api/state", 2.0)[1]
        except Exception:
            time.sleep(0.2)
    raise RuntimeError(f"后端未就绪: {base}")


def main():
    demo_state = get(DEMO, "/api/state")[1]
    b1 = next(b for b in demo_state["boards"] if b["id"] == "board-1")
    tftp_port = demo_state["tftp"]["port"]
    assert b1["telnet_port"] > 0 and tftp_port > 0, demo_state["tftp"]

    cfg = {
        "pc_ip": "127.0.0.1",
        "tftp": {"port": tftp_port},
        "default_username": "root",
        "default_password": "admin",
        "flash": {"mode": "manual", "instruction": "测试人工冲包确认"},
        "boards": [
            {"id": "real-1", "name": "真机模拟 A", "model": "ONT-REAL", "ip": "127.0.0.1",
             "mac": "AA:BB:CC:00:00:01", "sn": "REAL0001", "preset": "dopra_wap",
             "twofa": "none", "telnet_port": b1["telnet_port"]},
            {"id": "real-2", "name": "待冲包 B", "model": "ONT-REAL", "ip": "127.0.0.1",
             "mac": "AA:BB:CC:00:00:02", "sn": "REAL0002", "preset": "dopra_wap",
             "twofa": "none", "telnet_port": 1, "telnet_down": True},
        ],
    }
    tmp = Path(tempfile.gettempdir()) / "board-toolkit-real-smoke.json"
    tmp.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

    env = {**os.environ, "BOARD_TOOLKIT_MODE": "real", "BOARD_TOOLKIT_CONFIG": str(tmp),
           "BOARD_TOOLKIT_PORT": "8766", "PYTHONIOENCODING": "utf-8"}
    proc = subprocess.Popen(
        [sys.executable, "start.py", "--no-browser"], cwd=ROOT, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    try:
        st = wait_for(REAL)
        assert st["mode"] == "real", st.get("mode")
        assert st["pc_ip"] == "127.0.0.1"
        assert "password" not in st["boards"][0] and st["boards"][0].get("twofa_hint") == ""
        print("REAL CONFIG OK: mode=real, no credential leakage, boards:", len(st["boards"]))

        code, added = post(REAL, "/api/boards/from-scan", {
            "ip": "127.0.0.1", "mac": "AA:BB:CC:00:00:03", "name": "扫描登记板",
            "preset": "linux_telnet", "twofa": "none",
        })
        assert code == 200 and added["board"]["source"] == "real", added
        print("FROM-SCAN REGISTER OK:", added["board"]["id"], "preset=", added["board"]["preset"])

        code, _ = post(REAL, "/api/boards/real-1/run", {"firmware": "ONT-FTTR_V1.2.4.bin"})
        assert code == 200
        for _ in range(100):
            st = get(REAL, "/api/state")[1]
            if not st["flows"]["real-1"]["active"]:
                break
            time.sleep(0.3)
        b = next(x for x in st["boards"] if x["id"] == "real-1")
        assert b["status"] == "done", (b, st["flows"]["real-1"])
        print("REAL FLOW OK:", [(s["key"], s["status"]) for s in st["flows"]["real-1"]["steps"]])

        # 人工冲包确认机制
        code, _ = post(REAL, "/api/boards/real-2/run", {"firmware": "ONT-FTTR_V1.2.3.bin"})
        assert code == 200
        for _ in range(40):
            logs = get(REAL, "/api/logs?limit=20&board_id=real-2")[1]["logs"]
            if any("flash.manual_wait" in str(x) or "等待人工组播冲包" in x["text"] for x in logs):
                break
            time.sleep(0.2)
        st = get(REAL, "/api/state")[1]
        assert st["flows"]["real-2"]["active"], "应停留在等待人工冲包"
        code, cf = post(REAL, "/api/boards/real-2/confirm-flash")
        assert code == 200 and cf["ok"], cf
        for _ in range(40):
            st = get(REAL, "/api/state")[1]
            if not st["flows"]["real-2"]["active"]:
                break
            time.sleep(0.2)
        assert "冲包后单板 Telnet 仍未就绪" in st["flows"]["real-2"]["error"], st["flows"]["real-2"]
        print("MANUAL FLASH CONFIRM OK: 等待→确认→继续判定")

        hist = get(REAL, "/api/history?limit=10")[1]
        assert hist["stats"]["total"] >= 2
        print("REAL HISTORY OK:", hist["stats"])
        print("REAL MODE SMOKE OK")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        tmp.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
