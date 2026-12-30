"""pcap 分析器测试：构造一份模拟组播冲包抓包，验证字段提取、序号候选与报告。"""
import asyncio
import json
import socket
import struct
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import pcap_analyze

BASE = "http://127.0.0.1:8765"


def make_pcap(path: Path, count: int = 20) -> None:
    dst_mac = bytes.fromhex("01005E010203")
    src_mac = bytes.fromhex("A01B2C000111")
    dst_ip = socket.inet_aton("224.1.2.3")
    src_ip = socket.inet_aton("192.168.1.100")
    buf = bytearray(struct.pack("<IHHiIII", 0xA1B2C3D4, 2, 4, 0, 0, 65535, 1))
    t0 = 1700000000
    for seq in range(count):
        payload = b"BFLX" + struct.pack("!HH", seq, count) + (f"chunk-{seq:03d}-".encode() * 4)
        udp = struct.pack("!HHHH", 5000, 9000, 8 + len(payload), 0) + payload
        ip = struct.pack("!BBHHHBBH4s4s", 0x45, 0, 20 + len(udp), seq, 0, 64, 17, 0, src_ip, dst_ip)
        frame = dst_mac + src_mac + b"\x08\x00" + ip + udp
        ts = t0 + seq * 0.012
        buf += struct.pack("<IIII", int(ts), int((ts % 1) * 1e6), len(frame), len(frame)) + frame
    path.write_bytes(bytes(buf))


def main():
    p = Path(__file__).resolve().parents[1] / "data" / "test-flash.pcap"
    p.parent.mkdir(parents=True, exist_ok=True)
    make_pcap(p)
    data = p.read_bytes()
    report = pcap_analyze.analyze(data, p.name)
    assert report["frames"] == 20 and report["flow_count"] == 1, report["flow_count"]
    flow = report["flows"][0]
    assert flow["dst_mac"] == "01:00:5E:01:02:03", flow["dst_mac"]
    assert flow["dst_ip"] == "224.1.2.3" and flow["dst_port"] == 9000, flow
    assert flow["l3_kind"] == "multicast" and flow["l4"] == "UDP"
    assert flow["common_prefix_hex"].startswith("42464C58"), flow["common_prefix_hex"]
    assert any(c["offset"] == 4 and c["width"] == 2 and c["endian"] == "big"
               for c in flow["seq_candidates"]), flow["seq_candidates"]
    assert "BFLX" in report["markdown"]
    print("PCAP ANALYZE OK:", flow["packets"], "packets,", flow["payload_bytes"], "bytes,",
          "gap", flow["gap_median_ms"], "ms, seq:", flow["seq_candidates"][0])

    # HTTP 上传分析 + 回放（三层 UDP 组播，发到本机回环）
    req = urllib.request.Request(BASE + "/api/flash/analyze-pcap?name=test-flash.pcap", data=data,
                                 headers={"Content-Type": "application/octet-stream", "X-Filename": "test-flash.pcap"},
                                 method="POST")
    with urllib.request.urlopen(req, timeout=20) as r:
        api_report = json.loads(r.read().decode())
    assert api_report["ok"] and api_report["token"] and api_report["flows"][0]["dst_port"] == 9000
    token = api_report["token"]
    print("HTTP ANALYZE OK: token=", token)

    payload = json.dumps({
        "token": token, "flow_index": 0, "iface_ip": "127.0.0.1",
        "target_ip": "239.255.0.1", "target_port": 19000, "rounds": 1, "gap_ms": 0,
    }).encode()
    req = urllib.request.Request(BASE + "/api/flash/replay", data=payload,
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=20) as r:
        rep = json.loads(r.read().decode())
    assert rep["ok"], rep
    time.sleep(0.5)
    with urllib.request.urlopen(BASE + "/api/flash/replay/status?token=" + token, timeout=5) as r:
        status = json.loads(r.read().decode())
    assert not status["running"], status
    print("UDP REPLAY OK:", rep)
    p.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
