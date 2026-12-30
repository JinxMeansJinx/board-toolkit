import { useEffect, useState } from "react";
import type { HistoryStats, RunRecord } from "../types";

interface HistoryViewProps {
  /** 后端推送 history.updated 时自增，触发刷新 */
  refreshKey: number;
}

interface HistoryResponse {
  ok?: boolean;
  runs?: RunRecord[];
  stats?: HistoryStats;
}

const RESULT_META: Record<string, { label: string; cls: string }> = {
  success: { label: "成功", cls: "badge green" },
  failed: { label: "失败", cls: "badge red" },
  cancelled: { label: "已取消", cls: "badge amber" },
};

function fmtTime(ts: number): string {
  const d = new Date(ts * 1000);
  const p = (n: number) => String(n).padStart(2, "0");
  return `${d.getMonth() + 1}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

export default function HistoryView({ refreshKey }: HistoryViewProps) {
  const [runs, setRuns] = useState<RunRecord[]>([]);
  const [stats, setStats] = useState<HistoryStats>({ total: 0, success: 0, failed: 0, success_rate: 0 });
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");

  const load = async () => {
    setLoading(true);
    setError("");
    try {
      const r = await fetch("/api/history?limit=200");
      const j = (await r.json()) as HistoryResponse;
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      setRuns(j.runs || []);
      if (j.stats) setStats(j.stats);
    } catch (e: unknown) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    void load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [refreshKey]);

  return (
    <div className="history-layout">
      <section className="panel history-panel">
        <div className="panel-head">
          <div>
            <div className="panel-title">运行记录 · 持久化台账</div>
            <div className="panel-sub">
              每次一键流程 / 批量流程的结果都会写入 SQLite（<code>backend/data/board_toolkit.db</code>），重启不丢；可按 MAC / SN 追溯板卡刷过哪些固件
            </div>
          </div>
          <div className="head-actions">
            <button className="btn ghost" onClick={() => void load()} disabled={loading}>
              {loading ? "刷新中…" : "刷新"}
            </button>
            <a className="btn primary-ghost" href="/api/history/export.csv" download>
              导出 CSV
            </a>
          </div>
        </div>

        <div className="hist-stats">
          <div className="hist-stat">
            <span className="hs-label">总运行次数</span>
            <span className="hs-value">{stats.total}</span>
          </div>
          <div className="hist-stat ok">
            <span className="hs-label">成功</span>
            <span className="hs-value">{stats.success}</span>
          </div>
          <div className="hist-stat bad">
            <span className="hs-label">失败 / 取消</span>
            <span className="hs-value">{stats.failed}</span>
          </div>
          <div className="hist-stat rate">
            <span className="hs-label">成功率</span>
            <span className="hs-value">{stats.success_rate}%</span>
          </div>
        </div>

        {error && <div className="banner error">加载失败：{error}</div>}

        <div className="hist-table-wrap">
          {!runs.length && !loading ? (
            <div className="empty">
              暂无运行记录 · 到「单板维护」执行一次一键流程或批量执行后，这里会出现留痕
            </div>
          ) : (
            <table className="hist-table">
              <thead>
                <tr>
                  <th>时间</th>
                  <th>板卡</th>
                  <th>MAC / SN</th>
                  <th>固件</th>
                  <th>结果</th>
                  <th>耗时</th>
                  <th>错误 / 备注</th>
                </tr>
              </thead>
              <tbody>
                {runs.map((r) => {
                  const meta = RESULT_META[r.status] || { label: r.status, cls: "badge" };
                  return (
                    <tr key={r.id}>
                      <td className="mono hist-time">{fmtTime(r.finished_at)}</td>
                      <td>
                        <div className="hist-board">{r.board_name}</div>
                        <div className="hist-sub mono">
                          {r.model} · {r.ip}
                        </div>
                      </td>
                      <td className="mono hist-id">
                        <div>{r.mac}</div>
                        <div className="hist-sub">{r.sn}</div>
                      </td>
                      <td className="mono hist-fw">{r.firmware}</td>
                      <td>
                        <span className={meta.cls}>{meta.label}</span>
                      </td>
                      <td className="mono hist-dur">{r.duration_ms} ms</td>
                      <td className="hist-err">{r.error || <span className="hist-ok-text">—</span>}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          )}
        </div>
      </section>
    </div>
  );
}
