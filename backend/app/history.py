"""运行记录（SQLite 持久化）：每次一键流程/批量流程的执行结果、耗时、固件、板卡身份。

表结构刻意保留 MAC/SN，方便按单板追溯"这块板子刷过哪些固件、成功率多少"。
"""
import csv
import io
import sqlite3
import threading
import time
from pathlib import Path

from . import config

DB_PATH = config.BACKEND_DIR / "data" / "board_toolkit.db"

_COLUMNS = [
    "id", "board_id", "board_name", "model", "mac", "sn", "ip", "firmware",
    "status", "error", "started_at", "finished_at", "duration_ms",
]


class HistoryStore:
    def __init__(self, path: Path | str = DB_PATH) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init()

    def _init(self) -> None:
        with self._lock:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    board_id TEXT NOT NULL,
                    board_name TEXT,
                    model TEXT,
                    mac TEXT,
                    sn TEXT,
                    ip TEXT,
                    firmware TEXT,
                    status TEXT NOT NULL,
                    error TEXT,
                    started_at REAL NOT NULL,
                    finished_at REAL NOT NULL,
                    duration_ms INTEGER NOT NULL
                )
                """
            )
            self._conn.commit()

    def record(self, *, board_id: str, board_name: str, model: str, mac: str, sn: str, ip: str,
               firmware: str, status: str, error: str, started_at: float,
               finished_at: float) -> dict:
        row = {
            "board_id": board_id, "board_name": board_name, "model": model, "mac": mac,
            "sn": sn, "ip": ip, "firmware": firmware, "status": status, "error": error or "",
            "started_at": started_at, "finished_at": finished_at,
            "duration_ms": max(0, int((finished_at - started_at) * 1000)),
        }
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO runs (board_id, board_name, model, mac, sn, ip, firmware, status, error, "
                "started_at, finished_at, duration_ms) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (row["board_id"], row["board_name"], row["model"], row["mac"], row["sn"], row["ip"],
                 row["firmware"], row["status"], row["error"], row["started_at"],
                 row["finished_at"], row["duration_ms"]),
            )
            self._conn.commit()
            row["id"] = cur.lastrowid
        return row

    def list(self, limit: int = 50, board_id: str | None = None) -> list[dict]:
        limit = max(1, min(int(limit), 500))
        sql = f"SELECT {', '.join(_COLUMNS)} FROM runs"
        params: list = []
        if board_id:
            sql += " WHERE board_id = ?"
            params.append(board_id)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def stats(self) -> dict:
        with self._lock:
            total = self._conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
            ok = self._conn.execute("SELECT COUNT(*) FROM runs WHERE status='success'").fetchone()[0]
        return {"total": total, "success": ok, "failed": total - ok,
                "success_rate": round(ok * 100.0 / total, 1) if total else 0.0}

    def csv_text(self) -> str:
        rows = self.list(limit=500)
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["时间", "板卡", "型号", "IP", "MAC", "SN", "固件", "结果", "耗时(ms)", "错误"])
        for r in rows:
            t = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r["finished_at"]))
            status = {"success": "成功", "failed": "失败", "cancelled": "已取消"}.get(r["status"], r["status"])
            writer.writerow([t, r["board_name"], r["model"], r["ip"], r["mac"], r["sn"],
                             r["firmware"], status, r["duration_ms"], r["error"]])
        # BOM 让 Excel 正确识别 UTF-8 中文
        return "\ufeff" + buf.getvalue()

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass
