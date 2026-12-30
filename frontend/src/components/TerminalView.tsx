import { useEffect, useRef } from "react";
import { Terminal } from "@xterm/xterm";
import { FitAddon } from "@xterm/addon-fit";
import "@xterm/xterm/css/xterm.css";
import type { TermStatus } from "../types";

interface TerminalViewProps {
  /** 演示单板 id（拼 /ws/terminal/{boardId}） */
  boardId?: string;
  /** 真实主机等自定义 WS 路径（优先于 boardId） */
  wsPath?: string;
  onStatus?: (status: TermStatus) => void;
}

export default function TerminalView({ boardId, wsPath, onStatus }: TerminalViewProps) {
  const hostRef = useRef<HTMLDivElement | null>(null);
  const onStatusRef = useRef(onStatus);
  onStatusRef.current = onStatus;
  const path = wsPath || (boardId ? `/ws/terminal/${boardId}` : "");

  useEffect(() => {
    const host = hostRef.current;
    if (!host || !path) return undefined;
    let disposed = false;
    let ws: WebSocket | null = null;

    const term = new Terminal({
      cursorBlink: true,
      fontSize: 13,
      lineHeight: 1.25,
      fontFamily: '"Cascadia Mono", "JetBrains Mono", Consolas, "Courier New", monospace',
      scrollback: 3000,
      convertEol: false,
      theme: {
        background: "#0a0e13",
        foreground: "#d7e3f0",
        cursor: "#4da3ff",
        cursorAccent: "#0a0e13",
        selectionBackground: "rgba(77, 163, 255, 0.32)",
        black: "#0a0e13",
        red: "#ff6b6b",
        green: "#3ddc97",
        yellow: "#ffb454",
        blue: "#4da3ff",
        magenta: "#b388ff",
        cyan: "#4dd0e1",
        white: "#d7e3f0",
        brightBlack: "#5a6b7d",
      },
    });
    const fit = new FitAddon();
    term.loadAddon(fit);
    term.open(host);
    let fitRaf = 0;
    const doFit = () => {
      cancelAnimationFrame(fitRaf);
      fitRaf = requestAnimationFrame(() => {
        try {
          if (hostRef.current && hostRef.current.clientWidth > 0) fit.fit();
        } catch {
          /* ignore */
        }
      });
    };
    doFit();
    const ro = new ResizeObserver(doFit);
    ro.observe(host);

    onStatusRef.current?.("connecting");
    const proto = location.protocol === "https:" ? "wss" : "ws";
    const socket = new WebSocket(`${proto}://${location.host}${path}`);
    ws = socket;
    socket.onopen = () => {
      if (!disposed) onStatusRef.current?.("connected");
    };
    socket.onmessage = (e: MessageEvent) => {
      if (typeof e.data === "string") term.write(e.data);
    };
    socket.onerror = () => {};
    socket.onclose = () => {
      if (disposed) return;
      onStatusRef.current?.("closed");
      term.write("\r\n\x1b[33m[连接已断开，点击右上角「重连 / 清屏」重新打开终端]\x1b[0m\r\n");
    };

    // 输入合并：普通按键 8ms 合并成一帧；回车或粘贴大块立即发送（粘贴几十个字符从几十帧降到 1 帧）
    let pending = "";
    let flushTimer: number | null = null;
    const flushInput = () => {
      if (flushTimer !== null) {
        clearTimeout(flushTimer);
        flushTimer = null;
      }
      if (pending && socket.readyState === WebSocket.OPEN) socket.send(pending);
      pending = "";
    };
    const dataDisp = term.onData((data: string) => {
      if (socket.readyState !== WebSocket.OPEN) return;
      pending += data;
      if (/[\r\n]/.test(data) || pending.length > 256) {
        flushInput();
      } else if (flushTimer === null) {
        flushTimer = window.setTimeout(flushInput, 8);
      }
    });
    term.focus();

    return () => {
      disposed = true;
      flushInput();
      if (flushTimer !== null) clearTimeout(flushTimer);
      cancelAnimationFrame(fitRaf);
      dataDisp.dispose();
      ro.disconnect();
      try {
        ws?.close();
      } catch {
        /* ignore */
      }
      term.dispose();
    };
  }, [path]);

  return <div className="terminal-host" ref={hostRef} />;
}
