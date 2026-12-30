import { useEffect, useRef, useState } from "react";
import TerminalView, { type TerminalHandle } from "./TerminalView";
import type { NetHost, NetInterface, NetScanResult, PortInfo, PresetInfo, TermStatus } from "../types";

const TERM_STATUS: Record<string, string> = {
  connecting: "连接中…",
  connected: "已连接",
  closed: "已断开",
  idle: "未连接",
};

const CIDR_RE = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})(?:\/(\d{1,2}))?$/;

interface CidrCheck {
  cidr: string;
  error: string;
}

// 前端校验：只允许 192.168.0.0/16，默认 /24，最大 /22（1024 地址）——与服务端规则一致
function validateCidr(raw: string): CidrCheck {
  const s = (raw || "").trim();
  const m = s.match(CIDR_RE);
  if (!m) return { cidr: "", error: "格式应为 192.168.x.0/24（只支持 192.168.* 网段）" };
  const oct = m.slice(1, 5).map(Number);
  if (oct.some((x) => x > 255)) return { cidr: "", error: "IP 段数字应在 0~255" };
  if (oct[0] !== 192 || oct[1] !== 168) {
    return { cidr: "", error: "只支持 192.168.* 网段（192.168.0.0/16）" };
  }
  const prefix = m[5] ? Number(m[5]) : 24;
  if (prefix < 16 || prefix > 30) return { cidr: "", error: "前缀长度应在 /16 ~ /30" };
  if (2 ** (32 - prefix) > 1024) {
    return { cidr: "", error: "网段过大（最多 /22，约 1024 个地址），建议 /24" };
  }
  return { cidr: `${oct.join(".")}/${prefix}`, error: "" };
}

function ifaceLabel(it: NetInterface): string {
  const tags: string[] = [];
  if (it.virtual) tags.push("虚拟");
  if (!it.up) tags.push("未连接");
  if (!it.supported) tags.push("非 192.168");
  return `${it.name || it.desc || "网卡"} · ${it.ip}/${it.prefix}${tags.length ? `（${tags.join(" · ")}）` : ""}`;
}

/** 给所选网卡建议一个同网段的 PC 地址（末位 .100），供板子 tftp 拉固件时指向 */
function defaultHelperIp(it: NetInterface): string {
  const parts = it.ip.split(".");
  if (parts.length !== 4) return "";
  parts[3] = "100";
  return parts.join(".");
}

const NET_QUICK: [string, string][] = [
  ["主机名", "hostname"],
  ["系统", "uname -a"],
  ["用户", "id"],
  ["地址", "ip -4 addr"],
];

function roleClass(role: string): string {
  if (!role) return "";
  if (role.includes("NAS")) return "nas";
  if (role.includes("光猫") || role.includes("网关")) return "gateway";
  if (role.includes("Telnet")) return "telnet";
  return "";
}

interface PortChipProps {
  p: PortInfo;
  onTelnet?: (() => void) | null;
}

function PortChip({ p, onTelnet }: PortChipProps) {
  const clickable = p.port === 23 && !!onTelnet;
  const cls = `port-chip ${clickable ? "clickable" : ""} ${p.port === 23 ? "telnet" : p.port === 22 ? "ssh" : ""}`;
  if (clickable) {
    return (
      <button className={cls} title={p.banner || p.service} onClick={() => onTelnet?.()}>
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
  const [interfaces, setInterfaces] = useState<NetInterface[]>([]);
  const [ifaceKey, setIfaceKey] = useState("");
  const [cidr, setCidr] = useState("");
  const [scanning, setScanning] = useState(false);
  const [result, setResult] = useState<NetScanResult | null>(null);
  const [error, setError] = useState("");
  const [expanded, setExpanded] = useState<string | null>(null);
  const [term, setTerm] = useState<{ ip: string; port: number } | null>(null);
  const [termStatus, setTermStatus] = useState<TermStatus>("idle");
  const [termKey, setTermKey] = useState(0);
  const [helperIp, setHelperIp] = useState("");
  const [notice, setNotice] = useState("");
  const [globalNotice, setGlobalNotice] = useState("");
  const [presets, setPresets] = useState<PresetInfo[]>([]);
  const [registerIp, setRegisterIp] = useState("");
  const [regForm, setRegForm] = useState({
    name: "", model: "", preset: "dopra_wap", twofa: "none", twofa_value: "",
  });
  const autoScannedRef = useRef(false);
  const termRef = useRef<TerminalHandle | null>(null);

  const notify = (msg: string) => {
    setNotice(msg);
    window.setTimeout(() => setNotice(""), 2200);
  };

  const copy = (text: string, msg: string) => {
    try {
      navigator.clipboard
        ?.writeText(text)
        .then(() => notify(msg))
        .catch(() => {});
    } catch {
      /* ignore */
    }
  };

  const exportNetLog = () => {
    const text = termRef.current?.getText() || "";
    if (!text.trim()) {
      notify("终端暂无内容");
      return;
    }
    const blob = new Blob(
      [`# Telnet ${term?.ip ?? ""}:${term?.port ?? 23}\n# Exported at ${new Date().toLocaleString()}\n\n${text}\n`],
      { type: "text/plain;charset=utf-8" },
    );
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `telnet-${term?.ip || "host"}-${Date.now()}.txt`;
    a.click();
    URL.revokeObjectURL(url);
    notify("已导出终端日志");
  };

  const doScan = async (targetCidr?: string) => {
    const raw = (targetCidr ?? cidr ?? "").trim();
    const v = validateCidr(raw);
    if (v.error) {
      setError(v.error);
      return;
    }
    const c = v.cidr;
    setCidr(c);
    setScanning(true);
    setError("");
    setExpanded(null);
    try {
      const r = await fetch("/api/net/scan", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ cidr: c }),
      });
      const j = (await r.json()) as Partial<NetScanResult> & { detail?: string };
      if (!r.ok) throw new Error(j.detail || `HTTP ${r.status}`);
      setResult(j as NetScanResult);
      setTerm(null);
    } catch (e: unknown) {
      const msg = e instanceof Error ? e.message : String(e);
      setError(`扫描失败：${msg}`);
    } finally {
      setScanning(false);
    }
  };

  useEffect(() => {
    fetch("/api/state")
      .then((r) => r.json())
      .then((j: { presets?: PresetInfo[] }) => setPresets(j.presets || []))
      .catch(() => {});
  }, []);

  useEffect(() => {
    let alive = true;
    fetch("/api/net/interfaces")
      .then((r) => r.json())
      .then((j: { interfaces?: NetInterface[] }) => {
        if (!alive) return;
        const list = j.interfaces || [];
        setInterfaces(list);
        // 默认选 192.168.* 实体网卡；没有可扫网卡时只展示列表，不自动扫大网段
        const def =
          list.find((x) => x.supported && !x.virtual && x.up) ||
          list.find((x) => x.supported) ||
          list[0];
        if (def) {
          setIfaceKey(def.ip);
          setCidr(def.cidr || "");
          if (def.supported && def.cidr && !autoScannedRef.current) {
            autoScannedRef.current = true;
            doScan(def.cidr);
          }
        }
      })
      .catch((e: unknown) => {
        const msg = e instanceof Error ? e.message : String(e);
        setError(`获取本机网卡失败：${msg}`);
      });
    return () => {
      alive = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const onPickIface = (ip: string) => {
    setIfaceKey(ip);
    const it = interfaces.find((x) => x.ip === ip);
    setResult(null);
    setExpanded(null);
    setError("");
    setHelperIp("");
    if (!it) return;
    setCidr(it.cidr || "");
    if (it.supported && it.cidr) doScan(it.cidr);
  };

  const openTelnet = (ip: string, port = 23) => {
    setTerm({ ip, port });
    setTermKey((k) => k + 1);
    setTermStatus("connecting");
  };

  const submitRegister = async (host: NetHost) => {
    setError("");
    try {
      const r = await fetch("/api/boards/from-scan", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          ip: host.ip, mac: host.mac, vendor: host.vendor,
          name: regForm.name || host.ip, model: regForm.model || "unknown",
          preset: regForm.preset, twofa: regForm.twofa, twofa_value: regForm.twofa_value,
        }),
      });
      const j = (await r.json()) as { detail?: string; board?: { name: string } };
      if (!r.ok) throw new Error(j.detail || `HTTP ${r.status}`);
      setRegisterIp("");
      setGlobalNotice(`已加入工作台：${j.board?.name || host.ip}（切回「单板维护」可一键执行）`);
      window.setTimeout(() => setGlobalNotice(""), 4000);
    } catch (e: unknown) {
      setError(`加入工作台失败：${e instanceof Error ? e.message : String(e)}`);
    }
  };

  const hosts = result?.hosts || [];
  const selectedIface = interfaces.find((x) => x.ip === ifaceKey);
  const helperTarget = helperIp || (selectedIface ? defaultHelperIp(selectedIface) : "");

  return (
    <div className="netscan-layout">
      <section className="panel netscan-panel">
        <div className="panel-head">
          <div>
            <div className="panel-title">真实网段扫描 · 扫 IP</div>
            <div className="panel-sub">
              只扫 192.168.0.0/16 内网段（默认 /24 · 最多 /22）· ICMP 扫段 + 禁 ping 设备 TCP 补探 + SendARP 取 MAC + 端口/横幅识别（免管理员权限）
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
            <span className="fw-label">本机网卡（{interfaces.length}）</span>
            <select className="select" value={ifaceKey} onChange={(e) => onPickIface(e.target.value)}>
              {interfaces.map((it) => (
                <option key={it.ip} value={it.ip}>
                  {ifaceLabel(it)}
                </option>
              ))}
            </select>
          </div>
          <div className="scan-field cidr">
            <span className="fw-label">扫描网段</span>
            <input
              className="input mono"
              value={cidr}
              onChange={(e) => {
                setCidr(e.target.value);
                if (error) setError("");
              }}
              onKeyDown={(e) => e.key === "Enter" && !scanning && doScan()}
              placeholder="192.168.1.0/24（只支持 192.168.*）"
              maxLength={18}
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
            {selectedIface.virtual ? " · 虚拟网卡" : ""}
            {selectedIface.up === false ? " · 未连接" : ""}
            {" · 仅扫描 192.168.*，默认 /24（254 台）"}
          </div>
        )}
        {selectedIface?.supported && (
          <div className="net-helper">
            <div className="helper-row">
              <span className="helper-label">板子从 PC 拉固件：给所选网卡加一个同网段地址</span>
              <input
                className="input mono helper-input"
                value={helperTarget}
                onChange={(e) => setHelperIp(e.target.value)}
                maxLength={15}
                spellCheck={false}
                aria-label="PC 辅助 IP"
              />
              <button
                className="mini"
                onClick={() =>
                  copy(
                    `netsh interface ipv4 add address name="${selectedIface.name}" address=${helperTarget} mask=255.255.255.0`,
                    "已复制添加 IP 命令",
                  )
                }
              >
                复制添加命令
              </button>
              <button
                className="mini"
                onClick={() =>
                  copy(
                    `netsh interface ipv4 delete address name="${selectedIface.name}" address=${helperTarget}`,
                    "已复制删除命令",
                  )
                }
              >
                复制删除命令
              </button>
              {notice && <span className="helper-ok">{notice}</span>}
            </div>
            <div className="helper-hint">
              在管理员 CMD / PowerShell 中执行（不会覆盖原有地址，用完可删除）；板子里的 tftp 命令就填这个 IP。
            </div>
          </div>
        )}
        {selectedIface && !selectedIface.supported && (
          <div className="banner warn">
            当前网卡地址 {selectedIface.ip} 不在 192.168.* 网段，已限制扫描：请切换到 192.168.* 的网卡条目，或在上方手动填写 192.168.x.0/24。
          </div>
        )}
        {interfaces.length > 0 && !interfaces.some((x) => x.supported) && (
          <div className="banner warn">
            未发现 192.168.* 网卡；本工具只允许扫描 192.168.0.0/16（最多 /22，建议 /24）。
          </div>
        )}
        {error && <div className="banner error">{error}</div>}
        {globalNotice && <div className="helper-ok">{globalNotice}</div>}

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
                      <div className="host-actions" style={{ gap: 6 }}>
                        {hasTelnet && (
                          <button
                            className="btn sm primary"
                            onClick={(e) => {
                              e.stopPropagation();
                              openTelnet(h.ip);
                            }}
                          >
                            Telnet 连接
                          </button>
                        )}
                        <button
                          className="btn sm"
                          onClick={(e) => {
                            e.stopPropagation();
                            setExpanded(h.ip);
                            setRegisterIp(registerIp === h.ip ? "" : h.ip);
                            setRegForm((f) => ({ ...f, name: h.role.includes("NAS") ? "" : h.ip }));
                          }}
                        >
                          加入工作台
                        </button>
                        {!hasTelnet && <span className="host-noaction">{hasSsh ? "SSH" : ""}</span>}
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
                        {registerIp === h.ip && (
                          <div className="net-helper" style={{ marginTop: 10 }}>
                            <div className="helper-row">
                              <span className="helper-label">登记为工作台单板</span>
                              <input className="input helper-input" placeholder="名称" value={regForm.name} onChange={(e) => setRegForm({ ...regForm, name: e.target.value })} />
                              <input className="input helper-input" placeholder="型号" value={regForm.model} onChange={(e) => setRegForm({ ...regForm, model: e.target.value })} />
                              <span className="helper-label">登录预设</span>
                              <select className="input helper-input" style={{ width: 140 }} value={regForm.preset} onChange={(e) => setRegForm({ ...regForm, preset: e.target.value })}>
                                {(presets.length ? presets : [{ name: "dopra_wap", description: "光猫 WAP 登录链" }, { name: "linux_telnet", description: "标准 Linux" }, { name: "raw_shell", description: "裸 shell" }]).map((p) => (
                                  <option key={p.name} value={p.name}>{p.name}</option>
                                ))}
                              </select>
                              <span className="helper-label">二次验证</span>
                              <select className="input helper-input" style={{ width: 92 }} value={regForm.twofa} onChange={(e) => setRegForm({ ...regForm, twofa: e.target.value })}>
                                <option value="none">无</option>
                                <option value="sn">SN</option>
                                <option value="mac">MAC</option>
                                <option value="code">自定义口令</option>
                              </select>
                              {regForm.twofa === "code" && (
                                <input className="input helper-input" placeholder="口令" value={regForm.twofa_value} onChange={(e) => setRegForm({ ...regForm, twofa_value: e.target.value })} />
                              )}
                              <button className="btn sm primary" onClick={() => submitRegister(h)}>确认登记</button>
                              <button className="btn sm" onClick={() => setRegisterIp("")}>取消</button>
                              {notice && <span className="helper-ok">{notice}</span>}
                            </div>
                            <div className="helper-hint">
                              登记后即可在「单板维护」视图选中它，执行一键流程（自动登录/TFTP/校验）并写入运行台账；
                              默认账号 root/admin，如需自定义可在 config/real.json 中配置。
                            </div>
                          </div>
                        )}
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
          <div className="term-quick">
            <span className="quick-label">只读快捷命令（点击插入输入行，回车执行）</span>
            {NET_QUICK.map(([label, cmd]) => (
              <button key={label} className="quick-chip" title={cmd} onClick={() => termRef.current?.insert(cmd)}>
                {label}
              </button>
            ))}
            <button className="quick-chip export" onClick={exportNetLog}>
              导出日志
            </button>
            {notice && <span className="helper-ok">{notice}</span>}
          </div>
          <div className="terminal-wrap netscan-terminal">
            <TerminalView
              key={`${term.ip}-${term.port}-${termKey}`}
              ref={termRef}
              wsPath={`/ws/net/terminal/${term.ip}?port=${term.port}`}
              onStatus={setTermStatus}
            />
          </div>
        </section>
      )}
    </div>
  );
}
