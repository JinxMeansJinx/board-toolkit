import { useEffect, useMemo, useRef, useState, type ChangeEvent } from "react";
import TerminalView, { type TerminalHandle } from "./components/TerminalView";
import NetScanView from "./components/NetScanView";
import HistoryView from "./components/HistoryView";
import PcapView from "./components/PcapView";
import type {
  Board,
  BoardFlow,
  FlashInfo,
  RunMode,
  BoardStatus,
  FirmwareInfo,
  FlashProgress,
  FlowStep,
  FlowStepKey,
  FlowStepStatus,
  LogPayload,
  SimInfo,
  SnapshotPayload,
  TabKey,
  TermStatus,
  TftpInfo,
  TftpProgress,
  TwoFaKind,
  UiLog,
  ViewKey,
  WsEvent,
} from "./types";

const STATUS_META: Record<BoardStatus, { label: string; cls: string }> = {
  ready: { label: "Telnet 可连", cls: "badge green" },
  recovery: { label: "待组播冲包", cls: "badge amber" },
  flashing: { label: "组播冲包中", cls: "badge blue pulse" },
  login: { label: "Telnet 登录中", cls: "badge cyan pulse" },
  uploading: { label: "TFTP 拉取中", cls: "badge purple pulse" },
  verifying: { label: "MD5 校验中", cls: "badge cyan pulse" },
  done: { label: "已完成", cls: "badge green" },
  error: { label: "失败", cls: "badge red" },
};

const TWOFA_META: Record<TwoFaKind, string> = {
  none: "无二次验证",
  sn: "SN 验证",
  mac: "MAC 验证",
  code: "自定义口令",
};
const BUSY: ReadonlySet<BoardStatus> = new Set<BoardStatus>(["flashing", "login", "uploading", "verifying"]);
const STEP_DEFS: { key: FlowStepKey; label: string; sub: string }[] = [
  { key: "flash", label: "组播冲包", sub: "Telnet 不可达时，通过组播通道把单板冲开" },
  { key: "login", label: "Telnet 登录", sub: "root / admin → 二次验证 → WAP> → su → shell" },
  { key: "tftp", label: "TFTP 拉取固件", sub: "单板从 PC 拉取固件（PC 为服务端）" },
  { key: "verify", label: "MD5 校验", sub: "在单板上执行 md5sum 与本地固件比对" },
];
const STEP_TEXT: Record<FlowStepStatus, string> = {
  pending: "待执行",
  running: "进行中",
  done: "完成",
  skipped: "已跳过",
  failed: "失败",
};
const STEP_ICON: Record<FlowStepStatus, string> = { done: "✓", skipped: "–", running: "●", failed: "✕", pending: "" };
const SCOPE_LABEL: Record<string, string> = {
  scan: "扫描",
  tftp: "TFTP",
  flow: "流程",
  sim: "单板",
  system: "系统",
  ai: "AI",
};
const TABS: [TabKey, string][] = [
  ["terminal", "终端"],
  ["flow", "流程"],
  ["transfer", "传输"],
  ["logs", "日志"],
];
const TERM_STATUS: Record<string, string> = {
  connecting: "连接中…",
  connected: "已连接",
  closed: "已断开",
  idle: "未连接",
};

// 常用只读命令：点击插入终端输入行（不自动回车，用户确认后再执行）
const QUICK_CMDS: { label: string; cmd: string }[] = [
  { label: "内核版本", cmd: "cat /proc/version" },
  { label: "板卡信息", cmd: "cat /mnt/jffs2/hw_boardinfo" },
  { label: "版本文件", cmd: "cat /etc/version" },
  { label: "jffs2 列表", cmd: "ls /mnt/jffs2" },
  { label: "升级包 MD5", cmd: "md5sum /tmp/upgrade.bin" },
  { label: "帮助", cmd: "help" },
];

function errMsg(e: unknown): string {
  return e instanceof Error ? e.message : String(e);
}

function fmtSize(n: number | null | undefined): string {
  if (n == null) return "—";
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / 1024 / 1024).toFixed(2)} MB`;
}

function fmtTime(sec?: number): string {
  const d = new Date((sec || Date.now() / 1000) * 1000);
  return d.toTimeString().slice(0, 8);
}

function wsUrl(path: string): string {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  return `${proto}://${location.host}${path}`;
}

interface BoardCardProps {
  board: Board;
  selected: boolean;
  onSelect: () => void;
  onRun: (id: string) => void;
  busy: boolean;
  flash?: FlashProgress;
  tftp?: TftpProgress;
}

function BoardCard({ board, selected, onSelect, onRun, busy, flash, tftp }: BoardCardProps) {
  const meta = STATUS_META[board.status] || STATUS_META.ready;
  const isBusy = BUSY.has(board.status) || busy;
  const flashing = board.status === "flashing" && !!flash;
  const uploading = board.status === "uploading" && !!tftp && !tftp.done;
  const pct = flashing && flash ? flash.percent : uploading && tftp ? tftp.percent : null;
  const btnLabel = isBusy
    ? "执行中…"
    : board.status === "recovery"
      ? "组播冲包并修复"
      : board.status === "done" || board.firmware
        ? "重新执行流程"
        : "一键执行流程";
  return (
    <div className={`board-card ${selected ? "selected" : ""}`} onClick={onSelect}>
      <div className="bc-top">
        <div className="bc-name-wrap">
          <span className={`sdot ${meta.cls}`} />
          <span className="bc-name">{board.name}</span>
          <span className="chip subtle">{board.model}</span>
        </div>
        <span className={meta.cls}>{meta.label}</span>
      </div>
      <div className="bc-row mono bc-net">
        <span>{board.ip}</span>
        <span className="sep">·</span>
        <span>{board.mac}</span>
      </div>
      <div className="bc-row bc-tags">
        <span className="bc-sn">
          <em>SN</em>
          <b className="mono">{board.sn}</b>
        </span>
        <span className={`chip twofa ${board.twofa}`}>{TWOFA_META[board.twofa]}</span>
        {board.firmware && <span className="chip fw">{board.firmware.replace("ONT-FTTR_", "")}</span>}
      </div>
      {board.message && <div className="bc-msg">{board.message}</div>}
      {pct !== null && (
        <div className="bc-progress">
          <div className={`bc-bar ${flashing ? "blue" : "purple"}`} style={{ width: `${Math.max(2, pct)}%` }} />
        </div>
      )}
      <div className="bc-bottom">
        <span className="bc-ping">ping {board.ping_ms} ms</span>
        <button
          className="btn sm primary"
          disabled={isBusy}
          onClick={(e) => {
            e.stopPropagation();
            onRun(board.id);
          }}
        >
          {btnLabel}
        </button>
      </div>
    </div>
  );
}

interface MetaState {
  tftp: TftpInfo;
  firmware: FirmwareInfo[];
  pc_ip: string;
  sim: SimInfo;
}

interface ScanInfo {
  count: number;
  scan_ms: number;
}

export default function App() {
  const [boards, setBoards] = useState<Board[]>([]);
  const [flows, setFlows] = useState<Record<string, BoardFlow>>({});
  const [meta, setMeta] = useState<MetaState>({ tftp: {}, firmware: [], pc_ip: "", sim: {} });
  const [logs, setLogs] = useState<UiLog[]>([]);
  const [flashProg, setFlashProg] = useState<Record<string, FlashProgress>>({});
  const [tftpProg, setTftpProg] = useState<Record<string, TftpProgress>>({});
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [tab, setTab] = useState<TabKey>("terminal");
  const [firmware, setFirmware] = useState("");
  const [wsOk, setWsOk] = useState(false);
  const [scanning, setScanning] = useState(false);
  const [scanInfo, setScanInfo] = useState<ScanInfo | null>(null);
  const [toast, setToast] = useState("");
  const [reconnectKey, setReconnectKey] = useState(0);
  const [termStatus, setTermStatus] = useState<TermStatus>("idle");
  const [view, setView] = useState<ViewKey>("demo");
  const [historyVersion, setHistoryVersion] = useState(0);
  const [uploading, setUploading] = useState(false);
  const [mode, setMode] = useState<RunMode>("demo");
  const [flashInfo, setFlashInfo] = useState<FlashInfo>({});
  const [manualWait, setManualWait] = useState<Record<string, string>>({});

  const firstInitRef = useRef(false);
  const scanningRef = useRef(false);
  const scanRef = useRef<(() => void) | null>(null);
  const logEndRef = useRef<HTMLDivElement | null>(null);
  const termRef = useRef<TerminalHandle | null>(null);
  const firmwareInputRef = useRef<HTMLInputElement | null>(null);

  const applySnapshot = (p: SnapshotPayload) => {
    const list = p.boards || [];
    setBoards(list);
    setFlows(p.flows || {});
    setMeta({ tftp: p.tftp || {}, firmware: p.firmware || [], pc_ip: p.pc_ip || "", sim: p.sim || {} });
    if (p.mode) setMode(p.mode);
    if (p.flash) setFlashInfo(p.flash);
    setFlashProg({});
    setTftpProg({});
    setSelectedId((prev) => (prev && list.some((b) => b.id === prev) ? prev : list[0]?.id || null));
    setFirmware((prev) => {
      const fws = p.firmware || [];
      if (prev && fws.some((f) => f.name === prev)) return prev;
      return fws.length ? fws[fws.length - 1].name : "";
    });
  };

  useEffect(() => {
    let alive = true;
    let ws: WebSocket | null = null;
    let timer: number | null = null;
    const connect = () => {
      ws = new WebSocket(wsUrl("/ws/events"));
      ws.onopen = () => setWsOk(true);
      ws.onclose = () => {
        if (!alive) return;
        setWsOk(false);
        timer = window.setTimeout(connect, 1500);
      };
      ws.onerror = () => {
        try {
          ws?.close();
        } catch {
          /* ignore */
        }
      };
      ws.onmessage = (e: MessageEvent<string>) => {
        let ev: WsEvent;
        try {
          ev = JSON.parse(e.data) as WsEvent;
        } catch {
          return;
        }
        if (ev.type === "init") {
          applySnapshot((ev.payload || {}) as SnapshotPayload);
          if (!firstInitRef.current) {
            firstInitRef.current = true;
            window.setTimeout(() => scanRef.current && scanRef.current(), 500);
          }
        } else if (ev.type === "snapshot") {
          applySnapshot((ev.payload || {}) as SnapshotPayload);
        } else if (ev.type === "board.updated") {
          const board = (ev.payload as { board: Board }).board;
          setBoards((prev) => prev.some((b) => b.id === board.id)
            ? prev.map((b) => (b.id === board.id ? board : b))
            : [...prev, board]);
          if (board.status !== "flashing") {
            setManualWait((prev) => {
              if (!(board.id in prev)) return prev;
              const next = { ...prev };
              delete next[board.id];
              return next;
            });
          }
        } else if (ev.type === "flash.manual_wait") {
          const data = ev.payload as { board_id: string; instruction?: string };
          setManualWait((prev) => ({ ...prev, [data.board_id]: data.instruction || flashInfo.instruction || "请用外部冲包工具完成后继续" }));
        } else if (ev.type === "flow.updated") {
          const data = ev.payload as { board_id: string; flow: BoardFlow };
          setFlows((prev) => ({ ...prev, [data.board_id]: data.flow }));
        } else if (ev.type === "log") {
          const log = ev.payload as LogPayload;
          setLogs((prev) => [...prev.slice(-399), { ...log, ts: ev.ts ?? Date.now() / 1000 }]);
        } else if (ev.type === "flash.progress") {
          const fp = ev.payload as FlashProgress;
          setFlashProg((prev) => ({ ...prev, [fp.board_id]: fp }));
        } else if (ev.type === "tftp.progress") {
          const tp = ev.payload as TftpProgress;
          if (tp.board_id) setTftpProg((prev) => ({ ...prev, [tp.board_id as string]: tp }));
        } else if (ev.type === "firmware.updated") {
          const fws = (ev.payload as { firmware?: FirmwareInfo[] }).firmware || [];
          setMeta((prev) => ({ ...prev, firmware: fws }));
          setFirmware((prev) => (prev && fws.some((f) => f.name === prev) ? prev : fws.length ? fws[fws.length - 1].name : ""));
        } else if (ev.type === "history.updated") {
          setHistoryVersion((v) => v + 1);
        }
      };
    };
    connect();
    return () => {
      alive = false;
      if (timer !== null) clearTimeout(timer);
      try {
        ws?.close();
      } catch {
        /* ignore */
      }
    };
  }, []);

  useEffect(() => {
    if (!toast) return undefined;
    const t = setTimeout(() => setToast(""), 3200);
    return () => clearTimeout(t);
  }, [toast]);

  useEffect(() => {
    if (tab === "logs") logEndRef.current?.scrollIntoView({ block: "end" });
  }, [logs, tab]);

  useEffect(() => {
    setTermStatus("connecting");
  }, [selectedId, reconnectKey]);

  async function triggerScan() {
    if (scanningRef.current) return;
    scanningRef.current = true;
    setScanning(true);
    try {
      const r = await fetch("/api/scan", { method: "POST" });
      const j = (await r.json()) as { ok?: boolean; count?: number; scan_ms?: number };
      if (j.ok) setScanInfo({ count: j.count ?? 0, scan_ms: j.scan_ms ?? 0 });
    } catch (e: unknown) {
      setToast(`扫描失败: ${errMsg(e)}`);
    } finally {
      scanningRef.current = false;
      setScanning(false);
    }
  }
  scanRef.current = triggerScan;

  async function handleRun(boardId: string) {
    if (!firmware) {
      setToast("请先选择目标固件");
      return;
    }
    try {
      const r = await fetch(`/api/boards/${boardId}/run`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ firmware }),
      });
      if (!r.ok) {
        const j = (await r.json().catch(() => ({}))) as { detail?: string };
        throw new Error(j.detail || `HTTP ${r.status}`);
      }
      setSelectedId(boardId);
      setTab("flow");
    } catch (e: unknown) {
      setToast(`启动流程失败: ${errMsg(e)}`);
    }
  }

  async function resetDemo() {
    try {
      const r = await fetch("/api/reset", { method: "POST" });
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      setTab("terminal");
      setReconnectKey((k) => k + 1);
      setToast("已重置为初始演示状态");
    } catch (e: unknown) {
      setToast(`重置失败: ${errMsg(e)}`);
    }
  }

  function copyText(text: string, msg = "已复制") {
    try {
      navigator.clipboard?.writeText(text).then(() => setToast(msg)).catch(() => {});
    } catch {
      /* ignore */
    }
  }

  async function handleRunAll() {
    if (!firmware) {
      setToast("请先选择目标固件");
      return;
    }
    try {
      const r = await fetch("/api/run-batch", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ firmware }),
      });
      const j = (await r.json()) as {
        detail?: string;
        started?: string[];
        skipped?: { board_id: string; reason: string }[];
      };
      if (!r.ok) throw new Error(j.detail || `HTTP ${r.status}`);
      setTab("flow");
      setToast(`已并发启动 ${j.started?.length ?? 0} 块单板${j.skipped?.length ? `（跳过 ${j.skipped.length} 块）` : ""}`);
    } catch (e: unknown) {
      setToast(`批量启动失败: ${errMsg(e)}`);
    }
  }

  async function confirmFlash(boardId: string) {
    try {
      const r = await fetch(`/api/boards/${boardId}/confirm-flash`, { method: "POST" });
      const j = (await r.json()) as { detail?: string };
      if (!r.ok) throw new Error(j.detail || `HTTP ${r.status}`);
      setToast("已放行：正在继续 Telnet 登录与 TFTP 流程");
    } catch (e: unknown) {
      setToast(`确认失败: ${errMsg(e)}`);
    }
  }

  async function uploadFirmware(e: ChangeEvent<HTMLInputElement>) {
    const file = e.target.files?.[0];
    e.target.value = ""; // 允许重复上传同名文件
    if (!file) return;
    if (!/^[A-Za-z0-9][A-Za-z0-9._-]{0,79}\.bin$/.test(file.name)) {
      setToast("文件名只能包含字母/数字/._-，且以 .bin 结尾");
      return;
    }
    if (file.size > 64 * 1024 * 1024) {
      setToast("文件过大（最大 64 MB）");
      return;
    }
    setUploading(true);
    try {
      const body = await file.arrayBuffer();
      const r = await fetch(`/api/firmware/${encodeURIComponent(file.name)}`, {
        method: "PUT",
        headers: { "Content-Type": "application/octet-stream" },
        body,
      });
      const j = (await r.json()) as { detail?: string; firmware?: FirmwareInfo[] };
      if (!r.ok) throw new Error(j.detail || `HTTP ${r.status}`);
      if (j.firmware) setMeta((prev) => ({ ...prev, firmware: j.firmware || prev.firmware }));
      setFirmware(file.name);
      setToast(`固件已上传: ${file.name}（${fmtSize(file.size)}）`);
    } catch (err: unknown) {
      setToast(`上传失败: ${errMsg(err)}`);
    } finally {
      setUploading(false);
    }
  }

  function exportTerminalLog() {
    const text = termRef.current?.getText() || "";
    if (!text.trim()) {
      setToast("终端暂无内容");
      return;
    }
    const info = selected ? `# Board ${selected.name} (${selected.model}) ${selected.ip} MAC ${selected.mac} SN ${selected.sn}` : "# Board";
    const blob = new Blob([`${info}\n# Exported at ${new Date().toLocaleString()}\n\n${text}\n`], {
      type: "text/plain;charset=utf-8",
    });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `terminal-${selected?.model || "board"}-${Date.now()}.txt`;
    a.click();
    URL.revokeObjectURL(url);
    setToast("已导出终端日志");
  }

  const anyActive = Object.values(flows).some((f) => f.active);

  const selected: Board | null = useMemo(
    () => boards.find((b) => b.id === selectedId) || boards[0] || null,
    [boards, selectedId],
  );
  const boardName = (id: string | null | undefined): string => boards.find((b) => b.id === id)?.name || id || "系统";
  const flow: BoardFlow | undefined = selected ? flows[selected.id] : undefined;
  const steps: FlowStep[] =
    flow?.steps || STEP_DEFS.map((s) => ({ key: s.key, label: s.label, status: "pending" as FlowStepStatus }));
  const selFlash = selected ? flashProg[selected.id] : undefined;
  const selTftp = selected ? tftpProg[selected.id] : undefined;
  const selBusy = selected ? BUSY.has(selected.status) || !!flow?.active : false;
  const telnetDown = !!selected && (selected.status === "recovery" || selected.status === "flashing");
  const transfers: [string, TftpProgress][] = Object.entries(tftpProg).filter(([id]) => boards.some((b) => b.id === id));

  return (
    <div className="app">
      <header className="topbar">
        <div className="brand">
          <div className="brand-mark">BT</div>
          <div>
            <div className="brand-title">Board Toolkit</div>
            <div className="brand-sub">光猫 / FTTR 单板维护台{mode === "real" ? " · 真机模式" : " · DEMO"}</div>
          </div>
        </div>
        <nav className="view-switch">
          <button className={`vs-btn ${view === "demo" ? "active" : ""}`} onClick={() => setView("demo")}>
            {mode === "real" ? "单板工作台" : "单板维护（演示）"}
          </button>
          <button className={`vs-btn ${view === "netscan" ? "active" : ""}`} onClick={() => setView("netscan")}>
            真实扫 IP（本机网段）
          </button>
          <button className={`vs-btn ${view === "history" ? "active" : ""}`} onClick={() => setView("history")}>
            运行记录
          </button>
          <button className={`vs-btn ${view === "pcap" ? "active" : ""}`} onClick={() => setView("pcap")}>
            抓包分析
          </button>
        </nav>
        <div className="top-pills">
          <span className={`pill ${mode === "real" ? "green" : "amber"}`}>
            {mode === "real" ? "真机模式 · 直连单板" : "演示模式 · 虚拟单板"}
          </span>
          <span className="pill">TFTP :{meta.tftp.port ?? "—"}</span>
          <span className="pill">PC IP {meta.pc_ip || "—"}</span>
          <span className={`pill ${wsOk ? "green" : "red"}`}>
            <span className={`sdot ${wsOk ? "green" : "red"}`} />
            {wsOk ? "事件通道已连接" : "事件通道重连中"}
          </span>
        </div>
      </header>

      {view === "netscan" ? (
        <NetScanView />
      ) : view === "history" ? (
        <HistoryView refreshKey={historyVersion} />
      ) : view === "pcap" ? (
        <PcapView />
      ) : (
      <main className="layout">
        <section className="panel board-panel">
          <div className="panel-head">
            <div>
              <div className="panel-title">单板列表</div>
              <div className="panel-sub">
                {scanning
                  ? "正在扫描 192.168.1.0/24 …"
                  : scanInfo
                    ? `扫描完成 · 发现 ${scanInfo.count} 台单板 · ${scanInfo.scan_ms} ms`
                    : "尚未扫描（演示环境已内置虚拟单板）"}
              </div>
            </div>
            <div className="head-actions">
              <button className="btn ghost" onClick={resetDemo}>
                重置演示
              </button>
              <button className="btn primary-ghost" onClick={triggerScan} disabled={scanning}>
                {scanning ? <span className="spinner" /> : "扫描网段"}
              </button>
            </div>
          </div>

          <div className="fw-row">
            <span className="fw-label">目标固件</span>
            <select className="select" value={firmware} onChange={(e) => setFirmware(e.target.value)}>
              {meta.firmware.map((f) => (
                <option key={f.name} value={f.name}>
                  {f.name} · {fmtSize(f.size)}
                </option>
              ))}
            </select>
            <button className="btn sm primary batch-btn" onClick={handleRunAll} disabled={anyActive || !firmware} title="对所有空闲单板并发执行一键流程">
              {anyActive ? "执行中…" : "全部执行"}
            </button>
          </div>

          <div className="board-list">
            {boards.map((b) => (
              <BoardCard
                key={b.id}
                board={b}
                selected={selected?.id === b.id}
                onSelect={() => setSelectedId(b.id)}
                onRun={handleRun}
                busy={!!flows[b.id]?.active}
                flash={flashProg[b.id]}
                tftp={tftpProg[b.id]}
              />
            ))}
            {!boards.length && <div className="empty">等待扫描结果…</div>}
          </div>

          <div className="sim-note">
            提示：虚拟单板走真实 TCP Telnet 与 UDP TFTP 协议；组播冲包为占位协议（BFL1），抓包确认后替换 flasher 即可。
          </div>
        </section>

        <section className="panel detail-panel">
          {!selected ? (
            <div className="empty">等待单板信息…</div>
          ) : (
            <>
              <div className="detail-head">
                <div>
                  <div className="detail-title">
                    {selected.name}
                    <span className="chip subtle">{selected.model}</span>
                  </div>
                  <div className="detail-sub mono">
                    {selected.ip} · {selected.mac} · SN {selected.sn}
                  </div>
                </div>
                <div className="detail-right">
                  <span className={STATUS_META[selected.status]?.cls || "badge"}>
                    {STATUS_META[selected.status]?.label || selected.status}
                  </span>
                  <span className="chip">{TWOFA_META[selected.twofa]}</span>
                </div>
              </div>

              {manualWait[selected.id] && (
                <div className="banner warn manual-flash-banner">
                  <div>
                    <b>等待人工组播冲包</b>：{manualWait[selected.id]}
                  </div>
                  <button className="btn sm primary" onClick={() => confirmFlash(selected.id)}>
                    已冲包，继续
                  </button>
                </div>
              )}

              <div className="tabs">
                {TABS.map(([key, label]) => (
                  <button key={key} className={`tab ${tab === key ? "active" : ""}`} onClick={() => setTab(key)}>
                    {label}
                    {key === "flow" && flow?.active && <span className="tab-dot" />}
                  </button>
                ))}
              </div>

              <div className="tab-body">
                {tab === "terminal" && (
                  <div className="tab-pane terminal-pane">
                    <div className="term-bar">
                      <div className="term-hint">
                        登录链路 <code>root / admin</code> →{" "}
                        {selected.twofa !== "none" ? (
                          <>
                            二次验证 <code>{TWOFA_META[selected.twofa]}</code> · 演示期望值{" "}
                            <code className="hl">{selected.twofa_hint}</code>
                            <button className="mini" onClick={() => copyText(selected.twofa_hint, "已复制二次验证值")}>
                              复制
                            </button>
                          </>
                        ) : (
                          "无二次验证"
                        )}{" "}
                        → <code>WAP&gt;</code> → <code>su</code> → <code>shell</code> → <code>Dopra Linux #</code>
                      </div>
                      <div className="term-actions">
                        <span className={`sdot ${termStatus}`} />
                        <span className="term-status">{TERM_STATUS[termStatus] || "未连接"}</span>
                        <button className="btn xs" onClick={() => setReconnectKey((k) => k + 1)}>
                          重连 / 清屏
                        </button>
                      </div>
                    </div>
                    <div className="term-quick">
                      <span className="quick-label">只读快捷命令（点击插入输入行，回车执行）</span>
                      {QUICK_CMDS.map((q) => (
                        <button key={q.label} className="quick-chip" title={q.cmd} onClick={() => termRef.current?.insert(q.cmd)}>
                          {q.label}
                        </button>
                      ))}
                      <button className="quick-chip export" onClick={exportTerminalLog}>
                        导出日志
                      </button>
                    </div>
                    {telnetDown ? (
                      <div className="term-offline">
                        <div className="offline-title">该单板 Telnet 不可达</div>
                        <div className="offline-sub">
                          {selected.message || "需要先通过组播冲包把单板冲开，再建立 Telnet 会话。"}
                        </div>
                        <button className="btn primary" disabled={selBusy} onClick={() => handleRun(selected.id)}>
                          {selBusy ? "执行中…" : "执行一键恢复流程"}
                        </button>
                      </div>
                    ) : (
                      <div className="terminal-wrap">
                        <TerminalView
                          key={`${selected.id}-${reconnectKey}`}
                          ref={termRef}
                          boardId={selected.id}
                          onStatus={setTermStatus}
                        />
                      </div>
                    )}
                  </div>
                )}

                {tab === "flow" && (
                  <div className="tab-pane flow-pane">
                    {flow?.active && (
                      <div className="banner running">
                        <span className="spinner" /> 正在执行一键流程 · 固件 <code>{flow.firmware}</code>
                      </div>
                    )}
                    {!flow?.active && flow?.error && <div className="banner error">流程失败：{flow.error}</div>}
                    {!flow?.active && !flow?.error && selected.status === "done" && (
                      <div className="banner ok">
                        流程已完成 · 固件 <code>{selected.firmware}</code> 已通过 MD5 校验
                      </div>
                    )}

                    <div className="steps">
                      {steps.map((s, i) => {
                        const def = STEP_DEFS.find((d) => d.key === s.key) ?? STEP_DEFS[0];
                        return (
                          <div className={`step ${s.status}`} key={s.key}>
                            <div className="step-rail">
                              <div className="step-dot">{STEP_ICON[s.status] || i + 1}</div>
                              {i < steps.length - 1 && <div className="step-line" />}
                            </div>
                            <div className="step-body">
                              <div className="step-title">
                                {s.label}
                                <span className={`step-tag ${s.status}`}>{STEP_TEXT[s.status]}</span>
                              </div>
                              <div className="step-sub">
                                {s.key === "flash" && s.status === "skipped" && "Telnet 可达，无需组播冲包"}
                                {s.key === "flash" && s.status === "pending" && def.sub}
                                {s.key === "flash" && (s.status === "running" || s.status === "done") && (
                                  <>
                                    {selFlash ? (
                                      <>
                                        <div className="prog">
                                          <div
                                            className="prog-bar blue"
                                            style={{ width: `${Math.max(2, selFlash.percent)}%` }}
                                          />
                                        </div>
                                        <span className="prog-text">
                                          {selFlash.stage}
                                          {selFlash.detail ? ` · ${selFlash.detail}` : ""}
                                        </span>
                                      </>
                                    ) : (
                                      "等待冲包进度…"
                                    )}
                                  </>
                                )}
                                {s.key === "login" && (
                                  <>
                                    root / admin
                                    {selected.twofa !== "none" ? ` → ${TWOFA_META[selected.twofa]}（自动填入）` : ""}
                                    {" → "}WAP&gt; → su → shell
                                  </>
                                )}
                                {s.key === "tftp" && s.status !== "pending" && (
                                  <>
                                    <code className="cmd">
                                      tftp -g -l /tmp/upgrade.bin -r {flow?.firmware || firmware} {meta.pc_ip}
                                    </code>
                                    {selTftp && (s.status === "running" || s.status === "done") && (
                                      <>
                                        <div className="prog">
                                          <div
                                            className={`prog-bar ${selTftp.done && !selTftp.ok ? "red" : "purple"}`}
                                            style={{ width: `${Math.max(2, selTftp.percent)}%` }}
                                          />
                                        </div>
                                        <span className="prog-text">
                                          {selTftp.filename} · {fmtSize(selTftp.sent)} / {fmtSize(selTftp.total)} ·{" "}
                                          {selTftp.percent}%
                                        </span>
                                      </>
                                    )}
                                  </>
                                )}
                                {s.key === "tftp" && s.status === "pending" && def.sub}
                                {s.key === "verify" && def.sub}
                              </div>
                            </div>
                          </div>
                        );
                      })}
                    </div>

                    {!flow?.active && (
                      <button className="btn primary block" disabled={selBusy} onClick={() => handleRun(selected.id)}>
                        {selected.status === "recovery" ? "执行一键恢复流程" : "执行一键流程"} · 固件 {firmware}
                      </button>
                    )}
                  </div>
                )}

                {tab === "transfer" && (
                  <div className="tab-pane transfer-pane">
                    <div className="info-grid">
                      <div className="info-card">
                        <div className="info-label">TFTP 服务端（PC 侧）</div>
                        <div className="info-value">
                          {meta.tftp.port ? (
                            <>
                              <span className="sdot green" /> 运行中 · UDP {meta.tftp.port}
                            </>
                          ) : (
                            "未启动"
                          )}
                        </div>
                        <div className="info-hint">blksize 1468 · tsize OACK · 板子主动来拉</div>
                      </div>
                      <div className="info-card">
                        <div className="info-label">板子该填的 PC IP</div>
                        <div className="info-value mono">{meta.pc_ip || "—"}</div>
                        <div className="info-hint">真机时由工具自动配置对应网卡静态 IP</div>
                      </div>
                      <div className="info-card wide">
                        <div className="info-label">固件目录</div>
                        <div className="info-value mono small">{meta.tftp.root || "—"}</div>
                      </div>
                    </div>

                    <div className="cmd-card">
                      <div className="cmd-label">板子拉取命令示例（在 Telnet shell 里执行）</div>
                      <div className="cmd-line">
                        <code>
                          tftp -g -l /tmp/upgrade.bin -r {meta.firmware[0]?.name || "<固件>"} {meta.pc_ip}
                        </code>
                        <button
                          className="mini"
                          onClick={() =>
                            copyText(
                              `tftp -g -l /tmp/upgrade.bin -r ${meta.firmware[0]?.name || ""} ${meta.pc_ip}`,
                            )
                          }
                        >
                          复制
                        </button>
                      </div>
                    </div>

                    <div className="sec-title">传输记录</div>
                    <div className="transfer-list">
                      {transfers.length === 0 && (
                        <div className="empty small">暂无传输记录 · 执行一键流程或在终端里手动 tftp 后在此显示进度</div>
                      )}
                      {transfers.map(([bid, t]) => (
                        <div className="transfer-row" key={bid}>
                          <div className="transfer-top">
                            <span className="transfer-board">{boardName(bid)}</span>
                            <span className="mono transfer-file">{t.filename}</span>
                            <span className={`badge ${t.done ? (t.ok ? "green" : "red") : "purple pulse"}`}>
                              {t.done ? (t.ok ? "完成" : "失败") : "传输中"}
                            </span>
                          </div>
                          <div className="prog">
                            <div
                              className={`prog-bar ${t.done && !t.ok ? "red" : "purple"}`}
                              style={{ width: `${Math.max(2, t.percent)}%` }}
                            />
                          </div>
                          <div className="prog-text">
                            {fmtSize(t.sent)} / {fmtSize(t.total)} · {t.percent}%
                          </div>
                        </div>
                      ))}
                    </div>

                    <div className="sec-row">
                      <div className="sec-title">可服务固件</div>
                      <label className={`btn xs upload-btn ${uploading ? "disabled" : ""}`}>
                        {uploading ? "上传中…" : "上传固件"}
                        <input
                          ref={firmwareInputRef}
                          type="file"
                          accept=".bin"
                          hidden
                          onChange={uploadFirmware}
                          disabled={uploading}
                        />
                      </label>
                    </div>
                    <div className="fw-table">
                      {meta.firmware.map((f) => (
                        <div className="fw-item" key={f.name}>
                          <div className="fw-item-name mono">{f.name}</div>
                          <div className="fw-item-meta">
                            {fmtSize(f.size)} · MD5 <code>{f.md5}</code>
                          </div>
                        </div>
                      ))}
                    </div>
                  </div>
                )}

                {tab === "logs" && (
                  <div className="tab-pane logs-pane">
                    <div className="logs-head">
                      <span>共 {logs.length} 条事件</span>
                      <button className="btn xs" onClick={() => setLogs([])}>
                        清空
                      </button>
                    </div>
                    <div className="log-list">
                      {logs.map((l, i) => (
                        <div className={`log-line ${l.level || "info"}`} key={i}>
                          <span className="log-time">{fmtTime(l.ts)}</span>
                          <span className={`log-scope scope-${l.scope}`}>{SCOPE_LABEL[l.scope] || l.scope}</span>
                          {l.board_id && <span className="log-board">{boardName(l.board_id)}</span>}
                          <span className="log-text">{l.text}</span>
                        </div>
                      ))}
                      <div ref={logEndRef} />
                    </div>
                  </div>
                )}
              </div>
            </>
          )}
        </section>
      </main>
      )}

      {toast && <div className="toast">{toast}</div>}
    </div>
  );
}
