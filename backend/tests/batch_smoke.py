"""后端增强能力冒烟：固件上传、批量并发流程、运行历史与 CSV 导出。

运行：cd backend && ../.venv/Scripts/python.exe tests/batch_smoke.py
"""
import hashlib
import json
import time
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:8765"


def req(method: str, path: str, body=None, headers=None):
    data = body if isinstance(body, (bytes, type(None))) else json.dumps(body).encode()
    h = {"Content-Type": "application/json"} if isinstance(body, dict) else {}
    if headers:
        h.update(headers)
    r = urllib.request.Request(BASE + path, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(r, timeout=60) as resp:
            raw = resp.read()
            try:
                return resp.status, json.loads(raw.decode())
            except Exception:
                return resp.status, raw
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw.decode())
        except Exception:
            return e.code, raw


def main():
    code, _ = req("POST", "/api/reset", {})
    assert code == 200, "后端未启动？先执行 start.py --no-browser"

    fw = b"DEMO-FIRMWARE batch-smoke.bin (simulated)\n" + (b"QK" * 4096)
    code, up = req("PUT", "/api/firmware/batch-smoke.bin", fw, {"Content-Type": "application/octet-stream"})
    assert code == 200 and up.get("md5") == hashlib.md5(fw).hexdigest(), up

    code, bad = req("PUT", "/api/firmware/illegal%20name.bin", b"x", {"Content-Type": "application/octet-stream"})
    assert code == 400, bad

    t0 = time.perf_counter()
    code, batch = req("POST", "/api/run-batch", {"firmware": "batch-smoke.bin"})
    assert code == 200 and len(batch["started"]) == 4, batch
    for _ in range(120):
        st = req("GET", "/api/state")[1]
        if not any(f["active"] for f in st["flows"].values()):
            break
        time.sleep(0.3)
    else:
        raise AssertionError("批量流程超时")
    assert all(b["status"] == "done" for b in st["boards"]), [(b["id"], b["status"]) for b in st["boards"]]
    wall = time.perf_counter() - t0
    print(f"BATCH OK: 4 boards in {wall:.2f}s")

    code, hist = req("GET", "/api/history?limit=10")
    assert code == 200 and hist["stats"]["total"] >= 4, hist
    assert hist["runs"][0]["firmware"] == "batch-smoke.bin"
    code, csv = req("GET", "/api/history/export.csv")
    assert code == 200 and csv.decode("utf-8").startswith("\ufeff"), "CSV 缺 BOM"
    print("HISTORY OK:", hist["stats"], "CSV bytes:", len(csv))

    # 清理演示固件，避免污染仓库工作区
    import pathlib
    pathlib.Path(__file__).resolve().parents[1].joinpath("firmware", "batch-smoke.bin").unlink(missing_ok=True)
    req("POST", "/api/reset", {})
    print("BATCH SMOKE OK")


if __name__ == "__main__":
    main()
