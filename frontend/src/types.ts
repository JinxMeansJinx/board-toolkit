/** 前端共享类型：与 backend/app/models.py、main.py、netscan.py 的返回结构保持一致。 */

export type TabKey = "terminal" | "flow" | "transfer" | "logs";
export type ViewKey = "demo" | "netscan" | "history" | "pcap";
export type RunMode = "demo" | "real";
export type TermStatus = "idle" | "connecting" | "connected" | "closed";

export interface RunRecord {
  id: number;
  board_id: string;
  board_name: string;
  model: string;
  mac: string;
  sn: string;
  ip: string;
  firmware: string;
  status: string;
  error: string;
  started_at: number;
  finished_at: number;
  duration_ms: number;
}

export interface HistoryStats {
  total: number;
  success: number;
  failed: number;
  success_rate: number;
}

/* ---------------- 虚拟单板 / 流程 ---------------- */
export type BoardStatus =
  | "ready"
  | "recovery"
  | "flashing"
  | "login"
  | "uploading"
  | "verifying"
  | "done"
  | "error";

export type TwoFaKind = "none" | "sn" | "mac" | "code";

export interface Board {
  id: string;
  name: string;
  model: string;
  ip: string;
  mac: string;
  sn: string;
  vendor: string;
  twofa: TwoFaKind;
  telnet_port: number;
  firmware: string;
  status: BoardStatus;
  message: string;
  ping_ms: number;
  /** 仅演示环境返回：界面用来提示手工输入时的期望值 */
  twofa_hint: string;
  /** demo 虚拟单板 / real 扫描登记的真机 */
  source?: RunMode;
  preset?: string;
}

export type FlowStepKey = "flash" | "login" | "tftp" | "verify";
export type FlowStepStatus = "pending" | "running" | "done" | "skipped" | "failed";

export interface FlowStep {
  key: FlowStepKey;
  label: string;
  status: FlowStepStatus;
}

export interface BoardFlow {
  board_id: string;
  steps: FlowStep[];
  active: boolean;
  error: string;
  firmware: string;
}

export interface TftpInfo {
  host?: string;
  port?: number | null;
  root?: string;
  pc_ip?: string;
}

export interface FirmwareInfo {
  name: string;
  size: number;
  md5: string;
}

export interface SimInfo {
  mode?: string;
  note?: string;
}

/* ---------------- WebSocket 事件 ---------------- */
export interface LogPayload {
  scope: string;
  board_id: string | null;
  level?: string;
  text: string;
}

export type UiLog = LogPayload & { ts: number };

export interface FlashProgress {
  board_id: string;
  percent: number;
  stage: string;
  detail?: string;
}

export interface TftpProgress {
  board_id: string | null;
  filename: string;
  sent: number;
  total: number;
  percent: number;
  done: boolean;
  ok: boolean;
}

export interface WsEvent {
  type: string;
  // 各事件 payload 结构不同，在 switch 分支里按具体类型收窄
  payload?: unknown;
  ts?: number;
}

export interface PresetInfo {
  name: string;
  description: string;
}

export interface FlashInfo {
  mode?: string;
  instruction?: string;
}

export interface SnapshotPayload {
  boards?: Board[];
  flows?: Record<string, BoardFlow>;
  tftp?: TftpInfo;
  firmware?: FirmwareInfo[];
  pc_ip?: string;
  sim?: SimInfo;
  mode?: RunMode;
  presets?: PresetInfo[];
  flash?: FlashInfo;
}

/* ---------------- 真实扫 IP ---------------- */
export interface NetInterface {
  name: string;
  desc: string;
  mac: string;
  ip: string;
  prefix: number;
  /** 仅 192.168.* 网卡有值（默认 /24 切片）；否则为空串 */
  cidr: string;
  virtual: boolean;
  up: boolean;
  supported: boolean;
}

export interface PortInfo {
  port: number;
  service: string;
  banner: string;
}

export interface NetHost {
  ip: string;
  mac: string;
  vendor: string;
  alive: boolean;
  ping_ms: number | null;
  open_ports: PortInfo[];
  role: string;
}

export interface NetScanResult {
  ok?: boolean;
  cidr: string;
  hosts: NetHost[];
  scanned: number;
  alive_count: number;
  duration_ms: number;
  methods: string;
  ports: number[];
  scanned_at: number;
}

/* ---------------- 抓包分析 ---------------- */
export interface SeqCandidate {
  offset: number;
  width: number;
  endian: string;
  first: number;
  last: number;
  step: number;
  confidence: string;
}

export interface PcapFlow {
  index: number;
  dst_mac: string;
  dst_ip: string;
  dst_port: number;
  ethertype: string;
  l4: string;
  l2_kind: string;
  l3_kind: string;
  vlan: number | null;
  packets: number;
  payload_bytes: number;
  payload_min: number;
  payload_max: number;
  duration_ms: number;
  gap_median_ms: number;
  gap_min_ms: number;
  gap_max_ms: number;
  common_prefix_hex: string;
  first_payload_hex: string;
  first_payload_dump: string;
  seq_candidates: SeqCandidate[];
}

export interface PcapReport {
  ok?: boolean;
  file: string;
  frames: number;
  flow_count: number;
  l2_kinds: Record<string, number>;
  l3_kinds: Record<string, number>;
  protocols: Record<string, number>;
  ethertypes: Record<string, number>;
  flows: PcapFlow[];
  markdown: string;
  token: string;
  error?: string;
}
