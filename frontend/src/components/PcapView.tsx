import { useEffect, useState, type ChangeEvent } from "react";
import type { NetInterface, PcapReport } from "../types";

export default function PcapView() {
  const [report, setReport] = useState<PcapReport | null>(null);
  const [selected, setSelected] = useState(0);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [interfaces, setInterfaces] = useState<NetInterface[]>([]);
  const [ifaceIp, setIfaceIp] = useState("");
  const [targetIp, setTargetIp] = useState("");
  const [targetPort, setTargetPort] = useState("");
  const [rounds, setRounds] = useState("1");
  const [gapMs, setGapMs] = useState("0");
  const [replaying, setReplaying] = useState(false);

  useEffect(() => {
    fetch("/api/net/interfaces")
      .then((r) => r.json())
      .then((j) => {
        const list = (j.interfaces || []) as NetInterface[];
        setInterfaces(list);
        const def = list.find((x) => x.supported && !x.virtual && x.up) || list.find((x) => x.supported);
        if (def) setIfaceIp(def.ip);
      })
      .catch(() => {});
  }, []);

  const notify = (msg: string) => {
    setNotice(msg);
    window.setTimeout(() => setNotice(""), 2500);
  };

  const upload = async (e: ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    e.target.value = "";
    if (!file) return;
    if (file.size > 25 * 1024 * 1024) {
      setError("抓包文件超过 25 MB");
      return;
    }
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const data = await file.arrayBuffer();
      const r = await fetch(`/api/flash/analyze-pcap?name=${encodeURIComponent(file.name)}`, {
        method: "POST",
        headers: { "Content-Type": "application/octet-stream", "X-Filename": file.name },
        body: data,
      });
      const j = (await r.json()) as PcapReport & { detail?: string };
      if (!r.ok) throw new Error(j.detail || `HTTP ${r.status}`);
      setReport(j);
      setSelected(0);
      notify(`已分析 ${file.name}：${j.frames} 帧 / ${j.flow_count} 条流`);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const replay = async () => {
    if (!report) return;
    setBusy(true);
    setError("");
    try {
      const r = await fetch("/api/flash/replay", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          token: report.token,
          flow_index: selected,
          iface_ip: ifaceIp,
          target_ip: targetIp,
          target_port: Number(targetPort) || 0,
          rounds: Number(rounds) || 1,
          gap_ms: Number(gapMs) || 0,
        }),
      });
      const j = (await r.json()) as { detail?: string };
      if (!r.ok) throw new Error(j.detail || `HTTP ${r.status}`);
      setReplaying(true);
      notify("回放已启动，请观察单板响应");
      // 轮询直到回放结束
      for (let i = 0; i < 120; i++) {
        await new Promise((res) => window.setTimeout(res, 300));
        const s = await fetch(`/api/flash/replay/status?token=${encodeURIComponent(report.token)}`).then((x) => x.json());
        if (!s.running) {
          setReplaying(false);
          notify("回放结束");
          break;
        }
      }
      setReplaying(false);
    } catch (err: unknown) {
      setReplaying(false);
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const stopReplay = async () => {
    if (!report) return;
    await fetch("/api/flash/replay/stop", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ token: report.token }),
    }).catch(() => {});
    setReplaying(false);
    notify("已请求停止回放");
  };

  const flow = report?.flows[selected];

  return (
    <div className="history-layout">
      <section className="panel history-panel">
        <div className="panel-head">
          <div>
            <div className="panel-title">冲包抓包分析 · 协议字段提取</div>
            <div className="panel-sub">
              上传内部组播冲包工具的 Wireshark 抓包（.pcap / .pcapng，≤25MB；建议含成功、失败、空发与上电时序），
              纯本地解析，不依赖 Scapy / Npcap，抓包内容不落盘
            </div>
          </div>
          <div className="head-actions">
            <label className="btn primary-ghost upload-btn">
              {busy && !replaying ? "解析中…" : "选择抓包文件"}
              <input type="file" accept=".pcap,.pcapng,.cap" hidden onChange={upload} disabled={busy} />
            </label>
          </div>
        </div>

        {error && <div className="banner error">{error}</div>}
        {notice && <div className="helper-ok">{notice}</div>}

        {!report ? (
          <div className="empty">
            暂无抓包 · 选一份 <code>.pcap</code> 后，这里会列出候选冲包流、目的 MAC/IP/端口、
            payload 公共头、分片序号候选与发送间隔
          </div>
        ) : (
          <>
            <div className="hist-stats">
              <div className="hist-stat"><span className="hs-label">以太网帧</span><span className="hs-value">{report.frames}</span></div>
              <div className="hist-stat"><span className="hs-label">识别流</span><span className="hs-value">{report.flow_count}</span></div>
              <div className="hist-stat ok"><span className="hs-label">二层类型</span><span className="hs-value" style={{ fontSize: 14 }}>{Object.entries(report.l2_kinds).map(([k, v]) => `${k}:${v}`).join(" / ")}</span></div>
              <div className="hist-stat rate"><span className="hs-label">传输层</span><span className="hs-value" style={{ fontSize: 14 }}>{Object.entries(report.protocols).map(([k, v]) => `${k}:${v}`).join(" / ")}</span></div>
            </div>

            <div className="hist-table-wrap" style={{ maxHeight: 300 }}>
              <table className="hist-table">
                <thead>
                  <tr>
                    <th>#</th><th>目的 MAC</th><th>目的 IP:端口</th><th>封装</th>
                    <th>包数</th><th>payload 字节</th><th>中位间隔</th><th>公共头 (hex)</th><th>序号候选</th>
                  </tr>
                </thead>
                <tbody>
                  {report.flows.map((f) => (
                    <tr key={f.index} className={selected === f.index ? "pcap-row active" : "pcap-row"}
                        onClick={() => setSelected(f.index)}>
                      <td className="mono">{f.index}</td>
                      <td className="mono">{f.dst_mac}</td>
                      <td className="mono hist-fw">{f.dst_ip ? `${f.dst_ip}:${f.dst_port}` : "—"}</td>
                      <td className="mono">{f.ethertype}/{f.l4}</td>
                      <td className="mono">{f.packets}</td>
                      <td className="mono">{f.payload_min}~{f.payload_max}</td>
                      <td className="mono">{f.gap_median_ms} ms</td>
                      <td className="mono hist-fw">{f.common_prefix_hex.slice(0, 32) || "—"}</td>
                      <td className="mono">
                        {f.seq_candidates.length
                          ? `off=${f.seq_candidates[0].offset} ×${f.seq_candidates[0].width}B step=${f.seq_candidates[0].step}`
                          : "—"}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>

            {flow && (
              <div className="pcap-detail">
                <div className="detail-cols">
                  <div>
                    <div className="sec-title">首选流 #{flow.index} 首包 payload</div>
                    <pre className="pcap-hex mono">{flow.first_payload_dump || "(空 payload)"}</pre>
                  </div>
                  <div className="detail-side">
                    <div className="sec-title">分片序号候选</div>
                    {flow.seq_candidates.length ? (
                      <div className="port-detail-list">
                        {flow.seq_candidates.map((c, i) => (
                          <div key={i} className="port-detail">
                            <span className="pd-port">off {c.offset}</span>
                            <span className="pd-service">{c.width}B {c.endian}</span>
                            <span className="pd-banner">step≈{c.step} · {c.first}→{c.last} ({c.confidence})</span>
                          </div>
                        ))}
                      </div>
                    ) : (
                      <div className="scan-meta">未发现明显递增字段（可能是整包重复重发或加密）</div>
                    )}
                  </div>
                </div>

                <div className="pcap-replay">
                  <div className="scan-meta">
                    <b>三层 UDP 回放验证</b>（无需 Npcap）：把这条流的 payload 原样发到目标地址，
                    对比单板是否响应；如果是二层原始帧，请改用 Wireshark/Npcap 回放。
                  </div>
                  <div className="helper-row">
                    <span className="helper-label">出口网卡 IP</span>
                    <select className="input helper-input" value={ifaceIp} onChange={(e) => setIfaceIp(e.target.value)} style={{ width: 156 }}>
                      {interfaces.filter((x) => x.up).map((x) => (
                        <option key={x.ip} value={x.ip}>{x.ip} ({x.name})</option>
                      ))}
                    </select>
                    <span className="helper-label">目标</span>
                    <input className="input mono helper-input" placeholder={flow.dst_ip || "224.x.x.x"} value={targetIp} onChange={(e) => setTargetIp(e.target.value)} />
                    <input className="input mono helper-input" style={{ width: 70 }} placeholder={String(flow.dst_port || 9000)} value={targetPort} onChange={(e) => setTargetPort(e.target.value)} />
                    <span className="helper-label">轮数</span>
                    <input className="input mono helper-input" style={{ width: 54 }} value={rounds} onChange={(e) => setRounds(e.target.value)} />
                    <span className="helper-label">间隔 ms</span>
                    <input className="input mono helper-input" style={{ width: 60 }} value={gapMs} onChange={(e) => setGapMs(e.target.value)} />
                    {replaying ? (
                      <button className="btn sm" onClick={stopReplay}>停止回放</button>
                    ) : (
                      <button className="btn sm primary" onClick={replay} disabled={busy}>回放流 #{flow.index}</button>
                    )}
                  </div>
                </div>

                <details className="pcap-md">
                  <summary>查看完整 Markdown 字段报告</summary>
                  <pre className="pcap-hex mono">{report.markdown}</pre>
                </details>
              </div>
            )}
          </>
        )}
      </section>
    </div>
  );
}
