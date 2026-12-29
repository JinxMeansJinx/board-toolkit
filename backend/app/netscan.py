"""真实局域网扫描：网卡枚举 → ARP + ICMP 发现 → TCP 端口/横幅识别。

Windows 下不依赖管理员权限：
- SendARP（iphlpapi）拿 MAC —— 比 ping 更接近"有几台设备"的事实
- IcmpSendEcho（iphlpapi）拿 RTT —— 等价于 pinginfoview 的探测
- asyncio 并发 TCP connect + banner 抓取（SSH / Telnet / HTTP 等）
"""
import asyncio
import ctypes
import ipaddress
import json
import os
import socket
import struct
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor

from .telnet_codec import IAC, TelnetCodec

IS_WIN = os.name == "nt"

if IS_WIN:
    from ctypes import wintypes

    _iphlpapi = ctypes.WinDLL("iphlpapi", use_last_error=True)
    _iphlpapi.SendARP.argtypes = [wintypes.ULONG, wintypes.ULONG, ctypes.c_void_p,
                                  ctypes.POINTER(wintypes.ULONG)]
    _iphlpapi.SendARP.restype = wintypes.DWORD
    _iphlpapi.IcmpCreateFile.restype = wintypes.HANDLE
    _iphlpapi.IcmpCloseHandle.argtypes = [wintypes.HANDLE]
    _iphlpapi.IcmpSendEcho.argtypes = [wintypes.HANDLE, wintypes.ULONG, ctypes.c_void_p,
                                       wintypes.WORD, ctypes.c_void_p, ctypes.c_void_p,
                                       wintypes.DWORD, wintypes.DWORD]
    _iphlpapi.IcmpSendEcho.restype = wintypes.DWORD

# 常见 OUI（只收确定无疑的；未命中就显示"未知厂商"）
OUI_VENDORS = {
    "6C:1F:F7": "Ugreen 绿联",
    "00:15:5D": "Microsoft (Hyper-V)",
    "52:54:00": "QEMU / KVM",
    "00:0C:29": "VMware",
    "B8:27:EB": "Raspberry Pi",
    "DC:A6:32": "Raspberry Pi",
    "00:E0:FC": "Huawei 华为",
    "A0:1B:2C": "DEMO-COMM",
}

PORT_SERVICES = {
    22: "SSH", 23: "Telnet", 80: "HTTP", 443: "HTTPS", 445: "SMB", 554: "RTSP",
    1883: "MQTT", 2222: "SSH(2222)", 3000: "HTTP(3000)", 3306: "MySQL",
    3389: "RDP", 5000: "HTTP(5000)", 5432: "PostgreSQL", 7547: "TR-069",
    8080: "HTTP(8080)", 8443: "HTTPS(8443)", 13306: "MySQL(13306)",
    15432: "PostgreSQL(15432)",
}
DEFAULT_PORTS = sorted(PORT_SERVICES.keys())
HTTP_PLAIN_PORTS = {80, 3000, 5000, 8000, 8080}


def _ip_to_ulong(ip: str) -> int:
    return struct.unpack("=I", socket.inet_aton(ip))[0]


def arp_lookup(ip: str) -> str | None:
    if not IS_WIN:
        return None
    mac = (ctypes.c_ubyte * 6)()
    size = wintypes.ULONG(6)
    try:
        ret = _iphlpapi.SendARP(_ip_to_ulong(ip), 0, ctypes.byref(mac), ctypes.byref(size))
    except Exception:
        return None
    if ret != 0 or size.value < 6 or not any(mac[i] for i in range(6)):
        return None
    return ":".join(f"{mac[i]:02X}" for i in range(6))


def icmp_ping(ip: str, timeout_ms: int = 300) -> float | None:
    if not IS_WIN:
        return None
    handle = _iphlpapi.IcmpCreateFile()
    if not handle:
        return None
    try:
        payload = b"board-toolkit"
        reply = (ctypes.c_ubyte * 128)()
        n = _iphlpapi.IcmpSendEcho(handle, _ip_to_ulong(ip), payload, len(payload),
                                   None, reply, 128, timeout_ms)
        if n == 0:
            return None
        raw = bytes(reply)
        # ICMP_ECHO_REPLY: Address(4) + Status(4) + RoundTripTime(4) + ...
        status, rtt = struct.unpack_from("<II", raw, 4)
        if status != 0:
            return None
        return round(float(rtt), 1) if rtt > 0 else 0.5
    finally:
        _iphlpapi.IcmpCloseHandle(handle)


def vendor_of(mac: str | None) -> str:
    if not mac:
        return ""
    prefix = ":".join(mac.split(":")[:3]).upper()
    return OUI_VENDORS.get(prefix, "未知厂商")


def list_interfaces() -> list[dict]:
    """枚举本机活动 IPv4 网卡（Windows 用 PowerShell，失败则退回 socket）。"""
    items: list[dict] = []
    if IS_WIN:
        ps = (
            "[Console]::OutputEncoding=[Text.Encoding]::UTF8; $out=@(); "
            "foreach ($a in Get-NetAdapter | Where-Object Status -eq 'Up') { "
            "foreach ($ip in Get-NetIPAddress -InterfaceIndex $a.ifIndex -AddressFamily IPv4 "
            "-ErrorAction SilentlyContinue) { if ($ip.IPAddress -like '127.*') { continue }; "
            "$out += [pscustomobject]@{ name=$a.Name; desc=$a.InterfaceDescription; "
            "mac=$a.MacAddress; ip=$ip.IPAddress; prefix=$ip.PrefixLength } } }; "
            "$out | ConvertTo-Json -Compress"
        )
        try:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15)
            raw = (proc.stdout or "").strip()
            if raw:
                data = json.loads(raw)
                if isinstance(data, dict):
                    data = [data]
                for d in data:
                    ip, prefix = d.get("ip"), int(d.get("prefix") or 24)
                    try:
                        net = ipaddress.ip_network(f"{ip}/{prefix}", strict=False)
                        cidr = str(net)
                    except ValueError:
                        cidr = f"{ip}/24"
                    items.append({
                        "name": d.get("name") or "",
                        "desc": d.get("desc") or "",
                        "mac": (d.get("mac") or "").replace("-", ":").upper(),
                        "ip": ip,
                        "prefix": prefix,
                        "cidr": cidr,
                        "virtual": any(k in ((d.get("desc") or "") + (d.get("name") or "")).lower()
                                       for k in ("virtual", "hyper-v", "vethernet", "wsl", "vmware", "loopback")),
                    })
        except Exception:
            items = []
    if not items:
        ip = socket.gethostbyname(socket.gethostname())
        items.append({"name": "default", "desc": "", "mac": "", "ip": ip, "prefix": 24,
                      "cidr": str(ipaddress.ip_network(f"{ip}/24", strict=False)), "virtual": False})
    # 实体网卡排前面
    items.sort(key=lambda x: (1 if x["virtual"] else 0, x["ip"]))
    return items


def _clean_banner(text: str) -> str:
    """去掉二进制/控制字符，只保留可读文本；可读内容太少就当作无横幅。"""
    cleaned = "".join(ch if 32 <= ord(ch) < 127 or ch == "\t" else " " for ch in text)
    cleaned = " ".join(cleaned.split()).strip()
    if len(cleaned) < 3 or sum(ch.isalnum() for ch in cleaned) < 2:
        return ""
    return cleaned[:160]


async def _probe_port(ip: str, port: int, timeout: float = 0.55) -> dict | None:
    try:
        r, w = await asyncio.wait_for(asyncio.open_connection(ip, port), timeout)
    except Exception:
        return None
    service = PORT_SERVICES.get(port, "TCP")
    banner = ""
    try:
        if port in HTTP_PLAIN_PORTS:
            w.write(f"HEAD / HTTP/1.0\r\nHost: {ip}\r\nUser-Agent: board-toolkit-demo\r\n\r\n".encode())
            await w.drain()
            data = await asyncio.wait_for(r.read(512), 1.0)
            text = data.decode("latin-1", "replace")
            first = text.splitlines()[0].strip() if text else ""
            server = ""
            for line in text.splitlines():
                if line.lower().startswith("server:"):
                    server = line.split(":", 1)[1].strip()
                    break
            banner = f"{first} · Server: {server}" if server else first
        else:
            data = await asyncio.wait_for(r.read(256), 0.8)
            if service == "Telnet" or (data and data[0] == IAC):
                codec = TelnetCodec()
                clean, events = codec.feed(data)
                txt = clean.decode("utf-8", "replace").strip().replace("\r", " ").replace("\n", " ")
                if txt:
                    banner = txt[:160]
                elif events or (data and data[0] == IAC):
                    banner = "Telnet 服务（IAC 选项协商）"
                else:
                    banner = ""
            elif data:
                line = data.decode("utf-8", "replace").strip().splitlines()[0]
                banner = _clean_banner(line)
    except Exception:
        pass
    finally:
        try:
            w.close()
        except Exception:
            pass
    return {"port": port, "service": service, "banner": banner}


async def _probe_host_ports(ip: str, ports: list[int], sem: asyncio.Semaphore) -> list[dict]:
    async with sem:
        tasks = [_probe_port(ip, p) for p in ports]
        res = await asyncio.gather(*tasks)
    open_ports = [x for x in res if x]
    open_ports.sort(key=lambda x: x["port"])
    return open_ports


def _classify(open_ports: list[dict], alive_arp: bool) -> str:
    p = {x["port"] for x in open_ports}
    if 7547 in p:
        return "光猫 / 网关（TR-069）"
    if 23 in p and 22 in p:
        return "NAS / Linux（可 Telnet）"
    if 23 in p:
        return "设备（Telnet 可登录）"
    if 22 in p:
        return "SSH 主机"
    if 3389 in p:
        return "Windows 主机"
    if p:
        return "网络设备 / 主机"
    return "仅 ARP/ICMP 响应" if alive_arp else "未知设备"


async def _tcp_discover(ip: str, ports: list[int], timeout: float = 0.22) -> bool:
    """对不响应 ICMP 的地址做一次轻量 TCP 探测（任一端口开放即视为在线）。"""

    async def one(port: int) -> int | None:
        try:
            _, w = await asyncio.wait_for(asyncio.open_connection(ip, port), timeout)
            w.close()
            return port
        except Exception:
            return None

    tasks = [asyncio.create_task(one(p)) for p in ports]
    try:
        for fut in asyncio.as_completed(tasks):
            if await fut:
                return True
        return False
    finally:
        for t in tasks:
            t.cancel()


DISCOVERY_PORTS = [22, 23, 80, 443, 445, 7547, 3389, 8080]


async def scan_subnet(cidr: str, ports: list[int] | None = None, timeout_ms: int = 300) -> dict:
    t0 = time.perf_counter()
    net = ipaddress.ip_network(cidr, strict=False)
    if net.num_addresses > 2048:
        raise ValueError("网段过大（最多 /21，约 2046 个地址）")
    hosts = [str(h) for h in net.hosts()]
    scan_ports = ports or DEFAULT_PORTS
    loop = asyncio.get_running_loop()

    # 阶段 1：ICMP ping 扫（等价 pinginfoview），并发 192 线程快速覆盖 /24
    def ping_only(ip: str) -> tuple[str, float | None]:
        return ip, icmp_ping(ip, timeout_ms)

    ping_workers = min(192, max(16, len(hosts)))
    with ThreadPoolExecutor(max_workers=ping_workers) as ex:
        pings = dict(await asyncio.gather(*(loop.run_in_executor(ex, ping_only, ip) for ip in hosts)))
    alive_ips = {ip for ip, rtt in pings.items() if rtt is not None}

    # 阶段 2：不响应 ICMP 的地址用少量 TCP 端口补探（发现禁 ping 的设备）
    if len(hosts) <= 512:
        sem = asyncio.Semaphore(256)

        async def tcp_probe(ip: str) -> tuple[str, bool]:
            async with sem:
                return ip, await _tcp_discover(ip, DISCOVERY_PORTS)

        non_ping = [ip for ip in hosts if ip not in alive_ips]
        if non_ping:
            extra = await asyncio.gather(*(tcp_probe(ip) for ip in non_ping))
            alive_ips |= {ip for ip, ok in extra if ok}

    # 阶段 3：只对在线地址做 SendARP 取 MAC（对不在线地址调用会各自卡约 4 秒）
    alive_list = [ip for ip in hosts if ip in alive_ips]

    def arp_only(ip: str) -> tuple[str, str | None]:
        return ip, arp_lookup(ip)

    if alive_list and IS_WIN:
        with ThreadPoolExecutor(max_workers=min(64, len(alive_list))) as ex:
            macs = dict(await asyncio.gather(*(loop.run_in_executor(ex, arp_only, ip) for ip in alive_list)))
    else:
        macs = {}

    # 阶段 4：在线主机做完整端口/横幅探测
    sem2 = asyncio.Semaphore(48)
    probe_results = await asyncio.gather(
        *(_probe_host_ports(ip, scan_ports, sem2) for ip in alive_list))

    result_hosts = []
    for ip, open_ports in zip(alive_list, probe_results):
        mac = macs.get(ip)
        result_hosts.append({
            "ip": ip,
            "mac": mac or "",
            "vendor": vendor_of(mac),
            "alive": True,
            "ping_ms": pings.get(ip),
            "open_ports": open_ports,
            "role": _classify(open_ports, bool(mac)),
        })
    result_hosts.sort(key=lambda h: ipaddress.ip_address(h["ip"]))
    return {
        "cidr": str(net),
        "hosts": result_hosts,
        "scanned": len(hosts),
        "alive_count": len(result_hosts),
        "duration_ms": int((time.perf_counter() - t0) * 1000),
        "methods": "ICMP(IcmpSendEcho) 扫段 + 禁 ping 设备 TCP 补探 + ARP(SendARP) 取 MAC + TCP 端口/横幅探测",
        "ports": scan_ports,
        "scanned_at": time.time(),
    }
