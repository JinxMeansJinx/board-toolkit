"""抓包分析（纯标准库，支持经典 .pcap 与 .pcapng）。

用途：拿到内部组播冲包工具的 Wireshark 抓包后，自动提取：
  二层/三层封装、目的 MAC/IP/端口、payload 头字段、分片序号候选、发送节奏与间隔，
并生成一份可直接用于实现 Flasher 的字段报告。不依赖 Scapy / Npcap。
"""
import asyncio
import ipaddress
import math
import socket
import struct
import time
from collections import Counter, defaultdict
from typing import Any

MAX_BYTES = 25 * 1024 * 1024


def _mac(b: bytes) -> str:
    return ":".join(f"{x:02X}" for x in b)


def _hexdump(data: bytes, width: int = 16, max_lines: int = 4) -> str:
    lines = []
    for off in range(0, min(len(data), width * max_lines), width):
        chunk = data[off:off + width]
        hexpart = " ".join(f"{x:02x}" for x in chunk).ljust(width * 3 - 1)
        asc = "".join(chr(x) if 32 <= x < 127 else "." for x in chunk)
        lines.append(f"  {off:04x}  {hexpart}  |{asc}|")
    return "\n".join(lines)


def _parse_ethernet(frame: bytes) -> dict | None:
    if len(frame) < 14:
        return None
    dst_mac, src_mac, ethertype = frame[0:6], frame[6:12], struct.unpack_from("!H", frame, 12)[0]
    off = 14
    vlan = None
    if ethertype in (0x8100, 0x88A8):
        if len(frame) < 18:
            return None
        vlan = struct.unpack_from("!H", frame, 14)[0] & 0x0FFF
        ethertype = struct.unpack_from("!H", frame, 16)[0]
        off = 18
    out: dict[str, Any] = {
        "dst_mac": _mac(dst_mac), "src_mac": _mac(src_mac),
        "ethertype": f"0x{ethertype:04x}", "vlan": vlan,
    }
    dst_mac_byte0 = dst_mac[0]
    out["l2_kind"] = ("broadcast" if dst_mac == b"\xff" * 6 else
                      "multicast" if dst_mac_byte0 & 1 else "unicast")
    if ethertype != 0x0800 or len(frame) < off + 20:
        out["payload"] = frame[off:]
        return out
    ver_ihl = frame[off]
    ihl = (ver_ihl & 0x0F) * 4
    if (ver_ihl >> 4) != 4 or ihl < 20 or len(frame) < off + ihl:
        out["payload"] = frame[off:]
        return out
    proto = frame[off + 9]
    src_ip = ".".join(str(x) for x in frame[off + 12:off + 16])
    dst_ip = ".".join(str(x) for x in frame[off + 16:off + 20])
    total_len = struct.unpack_from("!H", frame, off + 2)[0]
    ip_end = min(len(frame), off + total_len if total_len >= ihl else len(frame))
    out.update({"l3": "IPv4", "src_ip": src_ip, "dst_ip": dst_ip, "ip_proto": proto})
    try:
        addr = ipaddress.ip_address(dst_ip)
        out["l3_kind"] = "multicast" if addr.is_multicast else "broadcast" if dst_ip == "255.255.255.255" else "unicast"
    except ValueError:
        out["l3_kind"] = "unicast"
    l4 = off + ihl
    if proto == 17 and ip_end >= l4 + 8:  # UDP
        sport, dport, ulen = struct.unpack_from("!HHH", frame, l4)
        out.update({"l4": "UDP", "src_port": sport, "dst_port": dport,
                    "payload": frame[l4 + 8:ip_end]})
    elif proto == 6 and ip_end >= l4 + 20:  # TCP（只记录头）
        sport, dport = struct.unpack_from("!HH", frame, l4)
        out.update({"l4": "TCP", "src_port": sport, "dst_port": dport,
                    "payload": frame[l4 + 20:ip_end]})
    else:
        out["payload"] = frame[l4:ip_end]
    return out


def _parse_pcap(data: bytes) -> list[tuple[float, bytes]]:
    if len(data) < 24:
        raise ValueError("文件过短，不是合法 pcap")
    magic = data[:4]
    if magic in (b"\xd4\xc3\xb2\xa1", b"\x4d\x3c\xb2\xa1"):
        endian = "<"
    elif magic in (b"\xa1\xb2\xc3\xd4", b"\xa1\xb2\x3c\x4d"):
        endian = ">"
    else:
        raise ValueError("仅支持经典 libpcap（.pcap）与 pcapng，请先在 Wireshark 另存为 pcap")
    nanos = magic in (b"\x4d\x3c\xb2\xa1", b"\xa1\xb2\x3c\x4d")
    _maj, _min, _tz, _sig, snaplen, linktype = struct.unpack_from(endian + "HHIIII", data, 4)
    if linktype != 1:
        raise ValueError(f"仅支持以太网链路类型（linktype=1），当前为 {linktype}")
    div = 1e9 if nanos else 1e6
    pos = 24
    out: list[tuple[float, bytes]] = []
    while pos + 16 <= len(data):
        ts_sec, ts_sub, incl, _orig = struct.unpack_from(endian + "IIII", data, pos)
        pos += 16
        if incl > snaplen or pos + incl > len(data):
            break
        out.append((ts_sec + ts_sub / div, data[pos:pos + incl]))
        pos += incl
    return out


def _parse_pcapng(data: bytes) -> list[tuple[float, bytes]]:
    if data[:4] != b"\x0a\x0d\x0d\x0a":
        raise ValueError("不是 pcapng")
    pos = 0
    linktype = 1
    ts_resol = 1e6
    out: list[tuple[float, bytes]] = []
    while pos + 12 <= len(data):
        btype, blen, _bend = struct.unpack_from("<II I", data, pos)
        if blen < 12 or pos + blen > len(data):
            break
        body = data[pos + 8:pos + blen - 4]
        if btype == 0x0A0D0D0A:  # SHB
            magic = body[8:12]
            if magic == b"\x4d\x3c\xb2\xa1":
                ts_resol = 1e9
        elif btype == 1:  # IDB
            if len(body) >= 8:
                linktype = struct.unpack_from("<H", body, 0)[0]
        elif btype == 6 and linktype == 1:  # EPB
            iface, ts_hi, ts_lo, caplen, _orig = struct.unpack_from("<IIIII", body, 0)
            ts = ((ts_hi << 32) | ts_lo) / ts_resol
            off = 20
            pad = (4 - (caplen % 4)) % 4
            if off + caplen + pad <= len(body):
                out.append((ts, body[off:off + caplen]))
        pos += blen
    if linktype != 1:
        raise ValueError(f"仅支持以太网链路类型（linktype=1），当前为 {linktype}")
    return out


def parse_file(data: bytes) -> list[tuple[float, bytes]]:
    if len(data) > MAX_BYTES:
        raise ValueError(f"文件过大（最大 {MAX_BYTES // 1024 // 1024} MB）")
    if data[:4] == b"\x0a\x0d\x0d\x0a":
        return _parse_pcapng(data)
    return _parse_pcap(data)


def _median(values: list[float]) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    return s[len(s) // 2] if len(s) % 2 else (s[len(s) // 2 - 1] + s[len(s) // 2]) / 2


def _seq_candidates(payloads: list[bytes]) -> list[dict]:
    """在前 32 字节里找可能的 2/4 字节序号字段（单调递增且步长稳定）。"""
    if len(payloads) < 4:
        return []
    cands = []
    min_len = min(len(p) for p in payloads)
    for width in (2, 4):
        for endian, bo in ((">", "big"), ("<", "little")):
            for off in range(0, min(32, max(1, min_len - width + 1))):
                vals = []
                for p in payloads:
                    if len(p) < off + width:
                        break
                    vals.append(int.from_bytes(p[off:off + width], bo))
                if len(vals) != len(payloads) or len(set(vals)) < 3:
                    continue
                diffs = [vals[i + 1] - vals[i] for i in range(len(vals) - 1)]
                if all(0 < d <= 65536 for d in diffs) and len(set(diffs)) <= 2:
                    cands.append({
                        "offset": off, "width": width, "endian": "big" if endian == ">" else "little",
                        "first": vals[0], "last": vals[-1], "step": _median(diffs),
                        "confidence": "high" if len(set(diffs)) == 1 else "medium",
                    })
    # 优先步长 1~2 的窄字段（真正的分片序号），再按 4 字节对齐与字节宽度收敛重叠窗口
    cands.sort(key=lambda c: (
        c["step"] not in (1, 2), c["step"] > 16, c["confidence"] != "high",
        c["offset"] % 4 != 0, c["width"], c["offset"],
    ))
    chosen: list[dict] = []
    for c in cands:
        if any(not (c["offset"] + c["width"] <= x["offset"] or x["offset"] + x["width"] <= c["offset"])
               for x in chosen):
            continue
        chosen.append(c)
        if len(chosen) >= 5:
            break
    return chosen


def analyze(data: bytes, name: str = "") -> dict:
    frames = parse_file(data)
    if not frames:
        raise ValueError("未解析到任何以太网帧")
    groups: dict[tuple, list[dict]] = defaultdict(list)
    l2_kinds: Counter = Counter()
    l3_kinds: Counter = Counter()
    protocols: Counter = Counter()
    ethertypes: Counter = Counter()
    for ts, frame in frames:
        parsed = _parse_ethernet(frame)
        if parsed is None:
            continue
        l2_kinds[parsed["l2_kind"]] += 1
        ethertypes[parsed["ethertype"]] += 1
        if parsed.get("l3_kind"):
            l3_kinds[parsed["l3_kind"]] += 1
        if parsed.get("l4"):
            protocols[parsed["l4"]] += 1
        key = (
            parsed["dst_mac"], parsed.get("dst_ip", ""), parsed.get("dst_port", 0),
            parsed["ethertype"], parsed.get("l4", "raw"),
        )
        parsed["ts"] = ts
        groups[key].append(parsed)

    flow_list = []
    for key, pkts in groups.items():
        pkts.sort(key=lambda p: p["ts"])
        ts_list = [p["ts"] for p in pkts]
        gaps = [round((ts_list[i + 1] - ts_list[i]) * 1000, 3) for i in range(len(ts_list) - 1)]
        payloads = [p.get("payload", b"") for p in pkts]
        sizes = [len(p) for p in payloads]
        common_prefix = payloads[0][:16]
        for p in payloads[1:]:
            n = 0
            for a, b in zip(common_prefix, p):
                if a != b:
                    break
                n += 1
            common_prefix = common_prefix[:n]
            if not common_prefix:
                break
        first = pkts[0]
        flow = {
            "index": len(flow_list),
            "dst_mac": key[0], "dst_ip": key[1], "dst_port": key[2],
            "ethertype": key[3], "l4": key[4],
            "l2_kind": first["l2_kind"], "l3_kind": first.get("l3_kind", ""),
            "vlan": first.get("vlan"),
            "packets": len(pkts), "payload_bytes": sum(sizes),
            "payload_min": min(sizes), "payload_max": max(sizes),
            "duration_ms": round((ts_list[-1] - ts_list[0]) * 1000, 2) if len(ts_list) > 1 else 0.0,
            "gap_median_ms": round(_median(gaps), 3),
            "gap_min_ms": min(gaps) if gaps else 0.0,
            "gap_max_ms": max(gaps) if gaps else 0.0,
            "first_ts": ts_list[0], "last_ts": ts_list[-1],
            "common_prefix_hex": common_prefix.hex().upper(),
            "first_payload_hex": payloads[0][:64].hex().upper(),
            "first_payload_dump": _hexdump(payloads[0][:64]),
            "seq_candidates": _seq_candidates(payloads),
            "_payloads": [p.hex().upper() for p in payloads],
        }
        flow_list.append(flow)

    # 冲包流优先：组播/广播 > 非 23/22 的 UDP > 包数多
    def score(f):
        return (
            f["l3_kind"] == "multicast" or f["l2_kind"] == "multicast",
            f["l4"] == "UDP" and f["dst_port"] not in (23, 22, 53, 67, 68, 69),
            f["packets"],
        )
    flow_list.sort(key=score, reverse=True)
    for i, f in enumerate(flow_list):
        f["index"] = i

    report = {
        "ok": True, "file": name, "frames": len(frames), "flow_count": len(flow_list),
        "l2_kinds": dict(l2_kinds), "l3_kinds": dict(l3_kinds),
        "protocols": dict(protocols), "ethertypes": dict(ethertypes),
        "flows": flow_list,
        "markdown": _markdown(name, len(frames), l2_kinds, l3_kinds, protocols, flow_list),
    }
    return report


def _markdown(name, frames, l2_kinds, l3_kinds, protocols, flows) -> str:
    lines = [
        f"# 抓包分析：{name or '未命名'}",
        "",
        f"- 以太网帧总数：**{frames}** · 识别流数：**{len(flows)}**",
        f"- 二层目的类型：{dict(l2_kinds)}",
        f"- 三层目的类型：{dict(l3_kinds)}",
        f"- 传输层：{dict(protocols)}",
        "",
        "## 候选冲包流（按组播/UDP 特征排序）",
        "",
        "| # | 目的 MAC | 目的 IP:端口 | 封装 | 包数 | payload 字节 | 中位间隔 ms | 公共头 |",
        "|---|---|---|---|---:|---:|---:|---|",
    ]
    for f in flows[:12]:
        target = f"{f['dst_ip']}:{f['dst_port']}" if f["dst_ip"] else "—"
        lines.append(
            f"| {f['index']} | {f['dst_mac']} | {target} | {f['ethertype']}/{f['l4']} | "
            f"{f['packets']} | {f['payload_min']}~{f['payload_max']} | {f['gap_median_ms']} | "
            f"{f['common_prefix_hex'][:32] or '—'} |"
        )
    top = flows[0] if flows else None
    if top:
        lines += ["", "## 首选流的字段线索", ""]
        lines.append(f"- 目的：{top['dst_mac']} / {top['dst_ip']}:{top['dst_port']}（{top['l2_kind']} / {top['l3_kind']}）")
        lines.append(f"- 首包 payload 前 64 字节：")
        lines.append(top["first_payload_dump"])
        if top["seq_candidates"]:
            lines.append("- 序号字段候选：")
            for c in top["seq_candidates"]:
                lines.append(f"  - offset={c['offset']} width={c['width']}B endian={c['endian']} "
                             f"first={c['first']} last={c['last']} step≈{c['step']} ({c['confidence']})")
        else:
            lines.append("- 未发现明显的递增序号字段：可能是整包重复重发，或序号在加密/校验字段中。")
        if top["ethertype"] != "0x0800" or top["l4"] != "UDP":
            lines.append("- ⚠️ 非 IPv4/UDP 封装：回放需要二层原始帧（Windows 需安装 Npcap 并给管理员权限）。")
        else:
            lines.append("- 可尝试三层 UDP 组播回放（无需 Npcap），对比板子响应以确认协议字段。")
    lines += ["", "## 下一步", "",
              "1. 用 `replay_pcap` 回放首选流，确认单板是否响应；",
              "2. 对照「启动 → 板子重新上电 → 板子响应 → 停止」的时序，区分重发与分片；",
              "3. 把确认后的封装/序号/校验实现到 `backend/app/flasher.py` 的 `Flasher` 接口。"]
    return "\n".join(lines)


class PcapStore:
    """在内存中保留最近一次分析的 payload，供 replay 接口引用（不落盘，避免留存私有抓包）。"""

    def __init__(self) -> None:
        self.sessions: dict[str, list[list[str]]] = {}
        self.tasks: dict[str, asyncio.Task] = {}
        self.stop_flags: dict[str, bool] = {}

    def put(self, flows: list[dict]) -> str:
        token = f"pcap-{int(time.time())}-{len(self.sessions) + 1}"
        # 只保留前 20 条流，每条最多 2000 包
        self.sessions[token] = [f.get("_payloads", [])[:2000] for f in flows[:20]]
        if len(self.sessions) > 5:
            oldest = next(iter(self.sessions))
            self.sessions.pop(oldest, None)
        return token

    def stop(self, token: str) -> bool:
        if token not in self.stop_flags:
            return False
        self.stop_flags[token] = True
        return True


async def replay_udp(store: PcapStore, token: str, flow_index: int, iface_ip: str,
                     target_ip: str = "", target_port: int = 0, rounds: int = 1,
                     gap_ms: float = 0.0, bus=None) -> dict:
    """三层 UDP 组播/单播回放（标准库；二层原始帧会明确拒绝）。"""
    flows = store.sessions.get(token)
    if not flows or not (0 <= flow_index < len(flows)):
        raise ValueError("无效的抓包 token 或流序号，请重新分析抓包")
    hexes = flows[flow_index]
    if not hexes:
        raise ValueError("该流没有可回放的 payload")
    iface_ip = str(ipaddress.ip_address(iface_ip))
    target_ip = str(ipaddress.ip_address(target_ip)) if target_ip else ""
    rounds = max(1, min(int(rounds), 20))
    gap_ms = max(0.0, min(float(gap_ms), 1000.0))
    payloads = [bytes.fromhex(h) for h in hexes]

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(iface_ip))
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 4)
    sock.setblocking(False)
    store.stop_flags[token] = False
    loop = asyncio.get_running_loop()
    sent = 0
    try:
        for r in range(rounds):
            for p in payloads:
                if store.stop_flags[token]:
                    return {"ok": True, "stopped": True, "sent": sent, "rounds": r + 1}
                await loop.sock_sendto(sock, p, (target_ip, target_port))
                sent += 1
                if bus and sent % 20 == 0:
                    bus.publish("flash.progress", board_id=None, percent=int(100 * sent / (len(payloads) * rounds)),
                                stage=f"回放抓包（第 {r + 1}/{rounds} 轮）", detail=f"已发 {sent} 包")
                if gap_ms > 0:
                    await asyncio.sleep(gap_ms / 1000)
        return {"ok": True, "stopped": False, "sent": sent, "rounds": rounds}
    finally:
        sock.close()
        store.stop_flags.pop(token, None)
