import { useEffect, useRef, useState } from "react";
import TerminalView from "./TerminalView.jsx";

const TERM_STATUS = { connecting: "连接中…", connected: "已连接", closed: "已断开", idle: "未连接" };

function roleClass(role) {
  if (!role) return "";
  if (role.includes("NAS")) return "nas";
  if (role.includes("光猫") || role.includes("网关")) return "gateway";
  if (role.includes("Telnet")) return "telnet";
  return "";
}

function PortChip({ p, onTelnet }) {
  const clickable = p.port === 23 && onTelnet;
  const cls = `port-chip ${clickable ? "clickable" : ""} ${p.port === 23 ? "telnet" : p.port === 22 ? "ssh" : ""}`;
  if (clickable) {
    return (
      <button className={cls} title={p.banner || p.service} onClick={() => onTelnet()}>
        {p.port} {p.service}
      </button>
    );
  }
  return (
    <span className={cls} title={p.banner || p.service}>
      {p.port} {p.service}
    </span>
  );
}

export default function NetScanView() {
  const [interfaces, setInterfaces] = useState([]);
  const [ifaceKey, setIfaceKey] = useState("");
  const [cidr, setCidr] = useState("");
  const [scanning, setScanning] = useState(false);
  const [result, setResult] = useState(null);
  const [error, setError] = useState("");
  const [expanded, setExpanded] = useState(null);
  const [term, setTerm] = useState(null); // { ip, port }
  const [termStatus, setTermStatus] = useState("idle");
  const [termKey, setTermKey] = useState(0);
  const autoScannedRef = useRef(false);

  const doScan = async (targetCidr) => {
    const c = (targetCidr || cidr || "").trim();
    if (!c) {
      setError("请先选择网卡或填写网段");
      return;
    }
    setScanning(true);
    setError("");
    setExpanded(null);
    try {
      const r = await fetch("/api/net/scan", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ cidr: c }),
      });
      const j = await r.json();
      if (!r.ok) throw new Error(j.detail || `HTTP ${r.status}`);
      setResult(j);
      setTerm(null);
    } catch (e) {
      setError(`扫描失败：${e.message || e}`);
    } finally {
      setScanning(false);
    }
  };

  useEffect(() => {
    let alive = true;
    fetch("/api/net/interfaces")
      .then((r) => r.json())
      .then((j) => {
        if (!alive) return;
        const list = j.interfaces || [];
        setInterfaces(list);
        const def = list.find((x) => !x.virtual) || list[0];
        if (def) {
          setIfaceKey(def.ip);
          setCidr(def.cidr);
          if (!autoScannedRef.current) {
            autoScannedRef.current = true;
            doScan(def.cidr);
          }
        }
      })
      .catch((e) => setError(`获取本机网卡失败：${e.message || e}`));
    return () => {
      alive = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const onPickIface = (ip) => {
    setIfaceKey(ip);
    const it = interfaces.find((x) => x.ip === ip);
    if (it) setCidr(it.cidr);
  };

  const openTelnet = (ip, port = 23) => {
    setTerm({ ip, port });
    setTermKey((k) => k + 1);
    setTermStatus("connecting");
  };

  const hosts = result?.hosts || [];
  const selectedIface = interfaces.find((x) => x.ip === ifaceKey);

  return (
    <div className="netscan-layout">
      <section className="panel netscan-panel">
        <div className="panel-head">
          <div>
            <div className="panel-title">真实网段扫描 · 扫 IP</div>
            <div className="panel-sub">
              对本机所在局域网做 ICMP 扫段 + 禁 ping 设备 TCP 补探 + SendARP 取 MAC + 端口/横幅识别（免管理员权限）
            </div>
          </div>
          <div className="scan-summary">
            {result && (
              <>
                <span className="scan-stat">
                  发现 <b>{result.alive_count}</b> 台设备
                </span>
                <span className="scan-stat">扫描 {result.scanned} 个地址</span>
                <span className="scan-stat">耗时 {result.duration_ms} ms</span>
              </>
            )}
          </div>
        </div>

        <div className="scan-toolbar">
          <div className="scan-field">
            <span className="fw-label">本机网卡</span>
            <select className="select" value={ifaceKey} onChange={(e) => onPickIface(e.target.value)}>
              {interfaces.map((it) => (
                <option key={it.ip} value={it.ip}>
                  {it.name} · {it.ip}/{it.prefix} {it.virtual ? "（虚拟）" : ""}
                </option>
              ))}
            </select>
          </div>
          <div className="scan-field cidr">
            <span className="fw-label">扫描网段</span>
            <input
              className="input mono"
              value={cidr}
              onChange={(e) => setCidr(e.target.value)}
              onKeyDown={(e) => e.key === "Enter" && !scanning && doScan()}
              placeholder="192.168.1.0/24"
              spellCheck={false}
            />
          </div>
          <button className="btn primary scan-btn" onClick={() => doScan()} disabled={scanning}>
            {scanning ? (
              <>
                <span className="spinner" /> 扫描中…
              </>
            ) : (
              "开始扫描"
            )}
          </button>
        </div>
        {selectedIface && (
          <div className="scan-meta">
            本机地址 <code>{selectedIface.ip}</code> · 网卡 {selectedIface.desc || selectedIface.name}
            {selectedIface.mac ? (
              <>
                {" "}
                · MAC <code>{selectedIface.mac}</code>
              </>
            ) : null}
          </div>
        )}
        {error && <div className="banner error">{error}</div>}

        <div className="host-list">
          {!result && !scanning && <div className="empty">点击「开始扫描」发现网段内的设备</div>}
          {scanning && !result && (
            <div className="empty">
              <span className="spinner" /> 正在扫描 {cidr} …
            </div>
          )}
          {result && (
            <>
              <div className="host-table-head">
                <span>IP 地址</span>
                <span>MAC / 厂商</span>
                <span>延迟</span>
                <span>识别结果</span>
                <span>开放端口</span>
                <span />
              </div>
              {hosts.map((h) => {
                const isOpen = expanded === h.ip;
                const hasTelnet = h.open_ports.some((p) => p.port === 23);
                const hasSsh = h.open_ports.some((p) => p.port === 22);
                return (
                  <div className={`host-item ${isOpen ? "open" : ""} ${roleClass(h.role)}`} key={h.ip}>
                    <div className="host-row" onClick={() => setExpanded(isOpen ? null : h.ip)}>
                      <div className="host-ip mono">
                        <span className="ip-text">{h.ip}</span>
                      </div>
                      <div className="host-mac">
                        <div className="mono">{h.mac || "—"}</div>
                        <div className="host-vendor">{h.vendor || ""}</div>
                      </div>
                      <div className="host-ping mono">{h.ping_ms != null ? `${h.ping_ms} ms` : "—"}</div>
                      <div className="host-role">
                        <span className={`role-badge ${roleClass(h.role)}`}>{h.role}</span>
                      </div>
                      <div className="host-ports">
                        {h.open_ports.length ? (
                          h.open_ports.slice(0, 5).map((p) => (
                            <PortChip key={p.port} p={p} onTelnet={hasTelnet ? () => openTelnet(h.ip) : null} />
                          ))
                        ) : (
                          <span className="no-ports">无开放端口</span>
                        )}
                        {h.open_ports.length > 5 && <span className="more-ports">+{h.open_ports.length - 5}</span>}
                      </div>
                      <div className="host-actions">
                        {hasTelnet ? (
                          <button
                            className="btn sm primary"
                            onClick={(e) => {
                              e.stopPropagation();
                              openTelnet(h.ip);
                            }}
                          >
                            Telnet 连接
                          </button>
                        ) : (
                          <span className="host-noaction">{hasSsh ? "SSH" : ""}</span>
                        )}
                      </div>
                    </div>
                    {isOpen && (
                      <div className="host-detail">
                        <div className="detail-cols">
                          <div>
                            <div className="info-label">端口与横幅</div>
                            <div className="port-detail-list">
                              {h.open_ports.length === 0 && <span className="no-ports">无开放端口（仅 ICMP/ARP 响应）</span>}
                              {h.open_ports.map((p) => (
                                <div className="port-detail" key={p.port}>
                                  <span className="pd-port mono">{p.port}</span>
                                  <span className="pd-service">{p.service}</span>
                                  <span className="pd-banner mono">{p.banner || "—"}</span>
                                </div>
                              ))}
                            </div>
                          </div>
                          <div className="detail-side">
                            <div className="info-card">
                              <div className="info-label">MAC 地址</div>
                              <div className="info-value mono small">{h.mac || "未获取到（可能跨网段或禁 ping）"}</div>
                              <div className="info-hint">厂商：{h.vendor || "—"} · 延迟：{h.ping_ms != null ? `${h.ping_ms} ms` : "—"}</div>
                            </div>
                            {hasSsh && (
                              <div className="info-card">
                                <div className="info-label">SSH 提示</div>
                                <div className="info-hint">
                                  {h.open_ports.find((p) => p.port === 22)?.banner || "22 端口开放"}
                                </div>
                              </div>
                            )}
                            {hasTelnet && (
                              <button className="btn primary" onClick={() => openTelnet(h.ip)}>
                                用 Telnet 打开终端（{h.ip}:23）
                              </button>
                            )}
                          </div>
                        </div>
                      </div>
                    )}
                  </div>
                );
              })}
              <div className="scan-foot">
                探测方法：{result.methods} · 扫描时间 {new Date(result.scanned_at * 1000).toLocaleTimeString()}
              </div>
            </>
          )}
        </div>
      </section>

      {term && (
        <section className="panel netscan-term-panel">
          <div className="term-panel-head">
            <div>
              <div className="panel-title">
                Telnet · <span className="mono">{term.ip}:{term.port}</span>
              </div>
              <div className="panel-sub">真实 TCP 连接 · 浏览器内交互（输入用户名 / 口令登录）</div>
            </div>
            <div className="term-actions">
              <span className={`sdot ${termStatus}`} />
              <span className="term-status">{TERM_STATUS[termStatus] || "未连接"}</span>
              <button className="btn xs" onClick={() => setTermKey((k) => k + 1)}>
                重连 / 清屏
              </button>
              <button
                className="btn xs"
                onClick={() => {
                  setTerm(null);
                  setTermStatus("idle");
                }}
              >
                关闭
              </button>
            </div>
          </div>
          <div className="terminal-wrap netscan-terminal">
            <TerminalView key={`${term.ip}-${term.port}-${termKey}`} wsPath={`/ws/net/terminal/${term.ip}?port=${term.port}`} onStatus={setTermStatus} />
          </div>
        </section>
      )}
    </div>
  );
}
