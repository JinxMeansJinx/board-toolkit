"""真实局域网扫描（仅允许 192.168.0.0/16 内的网段）。

Windows 下不依赖管理员权限：
- 网卡枚举：直接调用 IP Helper API（GetAdaptersAddresses + GetIpAddrTable），
  不启动 PowerShell、不受控制台编码影响，毫秒级返回，支持多网卡 / 多 IP / 虚拟网卡标记
- 地址发现：ICMP(IcmpSendEcho) 并发扫段 + 对禁 ping 设备做少量 TCP 补探
- MAC：SendARP
- 端口/横幅：asyncio 并发 TCP connect（SSH / Telnet / HTTP / MySQL 等）

扫描策略：只扫 192.168.0.0/16；默认只扫地址所在 /24（254 台），最大 /22（约 1024 个地址）。
"""
import asyncio
import ctypes
import ipaddress
import os
import socket
import struct
import time
from concurrent.futures import ThreadPoolExecutor

from .telnet_codec import IAC, TelnetCodec

IS_WIN = os.name == "nt"

ALLOWED_SUPERNET = ipaddress.ip_network("192.168.0.0/16")
MAX_SCAN_ADDRESSES = 1024          # 最大 /22
DEFAULT_PREFIX = 24                # 默认按 /24 扫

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

    _iphlpapi.GetAdaptersAddresses.argtypes = [wintypes.ULONG, wintypes.ULONG, ctypes.c_void_p,
                                               ctypes.c_void_p, ctypes.POINTER(wintypes.ULONG)]
    _iphlpapi.GetAdaptersAddresses.restype = wintypes.DWORD
    _iphlpapi.GetIpAddrTable.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.ULONG),
                                         wintypes.BOOL]
    _iphlpapi.GetIpAddrTable.restype = wintypes.DWORD

    class _SOCKET_ADDRESS(ctypes.Structure):
        _fields_ = [("lpSockaddr", ctypes.c_void_p), ("iSockaddrLength", ctypes.c_int)]

    class _IP_ADAPTER_UNICAST_ADDRESS(ctypes.Structure):
        pass

    _IP_ADAPTER_UNICAST_ADDRESS._fields_ = [
        ("Length", wintypes.ULONG),
        ("Flags", wintypes.DWORD),
        ("Next", ctypes.POINTER(_IP_ADAPTER_UNICAST_ADDRESS)),
        ("Address", _SOCKET_ADDRESS),
    ]

    class _IP_ADAPTER_ADDRESSES(ctypes.Structure):
        pass

    _IP_ADAPTER_ADDRESSES._fields_ = [
        ("Length", wintypes.ULONG),
        ("IfIndex", wintypes.DWORD),
        ("Next", ctypes.POINTER(_IP_ADAPTER_ADDRESSES)),
        ("AdapterName", ctypes.c_char_p),
        ("FirstUnicastAddress", ctypes.POINTER(_IP_ADAPTER_UNICAST_ADDRESS)),
        ("FirstAnycastAddress", ctypes.c_void_p),
        ("FirstMulticastAddress", ctypes.c_void_p),
        ("FirstDnsServerAddress", ctypes.c_void_p),
        ("DnsSuffix", ctypes.c_wchar_p),
        ("Description", ctypes.c_wchar_p),
        ("FriendlyName", ctypes.c_wchar_p),
        ("PhysicalAddress", ctypes.c_ubyte * 8),
        ("PhysicalAddressLength", wintypes.ULONG),
        ("Flags", wintypes.ULONG),
        ("Mtu", wintypes.ULONG),
        ("IfType", wintypes.ULONG),
        ("OperStatus", ctypes.c_int),
    ]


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

VIRTUAL_KEYWORDS = (
    "virtual", "hyper-v", "vethernet", "vmware", "virtualbox", "vbox", "wsl", "loopback",
    "vpn", "wireguard", "wintun", "tailscale", "zerotier", "tap", "tun", "docker",
    "bluetooth", "teredo", "isatap", "sangfor", "easyconnect", "npcap", "clash", "mihomo",
    "anyconnect",
)

PORT_SERVICES = {
    22: "SSH", 23: "Telnet", 80: "HTTP", 443: "HTTPS", 445: "SMB", 554: "RTSP",
    1883: "MQTT", 2222: "SSH(2222)", 3000: "HTTP(3000)", 3306: "MySQL",
    3389: "RDP", 5000: "HTTP(5000)", 5432: "PostgreSQL", 7547: "TR-069",
    8080: "HTTP(8080)", 8443: "HTTPS(8443)", 13306: "MySQL(13306)",
    15432: "PostgreSQL(15432)",
}
DEFAULT_PORTS = sorted(PORT_SERVICES.keys())
HTTP_PLAIN_PORTS = {80, 3000, 5000, 8000, 8080}
DISCOVERY_PORTS = [22, 23, 80, 443]        # 只给禁 ping 设备补探这几个端口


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


def icmp_ping(ip: str, timeout_ms: int = 250) -> float | None:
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


# --------------------------------------------------------------------------- #
# 网卡枚举（原生 API，多网卡 / 多 IP / 快）
# --------------------------------------------------------------------------- #
def _ip_masks() -> dict[str, str]:
    """IP -> 子网掩码字符串（来自 GetIpAddrTable，不依赖 PowerShell）。"""
    if not IS_WIN:
        return {}
    size = wintypes.ULONG(0)
    try:
        _iphlpapi.GetIpAddrTable(None, ctypes.byref(size), False)
        if size.value <= 4:
            return {}
        raw = (ctypes.c_ubyte * size.value)()
        if _iphlpapi.GetIpAddrTable(ctypes.cast(raw, ctypes.c_void_p), ctypes.byref(size), False) != 0:
            return {}
        data = bytes(raw)
        count = struct.unpack_from("<I", data, 0)[0]
        masks: dict[str, str] = {}
        off = 4
        for _ in range(count):
            if off + 24 > len(data):
                break
            addr, _idx, mask = struct.unpack_from("<III", data, off)
            ip = socket.inet_ntoa(struct.pack("<I", addr))
            masks[ip] = socket.inet_ntoa(struct.pack("<I", mask))
            off += 24
        return masks
    except Exception:
        return {}


def _enum_windows_interfaces() -> list[dict]:
    if not IS_WIN:
        return []
    # AF_INET=2；跳过 anycast / multicast / dns server（0x2|0x4|0x8）
    flags = 0x2 | 0x4 | 0x8
    size = wintypes.ULONG(15000)
    buf = None
    ret = 1
    for _ in range(4):
        n_bytes = max(int(size.value), 4096)
        buf = (ctypes.c_uint64 * ((n_bytes + 7) // 8))()
        size = wintypes.ULONG(n_bytes)
        ret = _iphlpapi.GetAdaptersAddresses(2, flags, None,
                                             ctypes.cast(buf, ctypes.c_void_p), ctypes.byref(size))
        if ret == 0:
            break
        if ret != 111:          # ERROR_BUFFER_OVERFLOW
            return []
    if ret != 0 or buf is None:
        return []

    masks = _ip_masks()
    out: list[dict] = []
    node = ctypes.cast(buf, ctypes.POINTER(_IP_ADAPTER_ADDRESSES))
    guard = 0
    while node and guard < 256:
        guard += 1
        a = node.contents
        name = a.FriendlyName or ""
        desc = a.Description or ""
        mac_len = min(int(a.PhysicalAddressLength), 8)
        mac = ":".join(f"{a.PhysicalAddress[i]:02X}" for i in range(mac_len)) if mac_len >= 6 else ""
        up = a.OperStatus == 1
        if_type = int(a.IfType)

        unicast = a.FirstUnicastAddress
        u_guard = 0
        while unicast and u_guard < 32:
            u_guard += 1
            uc = unicast.contents
            sa = uc.Address
            if sa.lpSockaddr and sa.iSockaddrLength >= 8:
                raw = ctypes.string_at(sa.lpSockaddr, sa.iSockaddrLength)
                family = struct.unpack_from("<H", raw, 0)[0]
                if family == socket.AF_INET:
                    ip = socket.inet_ntoa(raw[4:8])
                    if not ip.startswith("127."):
                        mask = masks.get(ip, "255.255.255.0")
                        try:
                            prefix = ipaddress.IPv4Network(f"0.0.0.0/{mask}").prefixlen
                        except ValueError:
                            prefix = 24
                        out.append({
                            "name": name, "desc": desc, "mac": mac, "ip": ip,
                            "prefix": prefix, "up": up, "if_type": if_type,
                        })
            unicast = uc.Next
        node = a.Next
    return out


def _enum_powershell_interfaces() -> list[dict]:
    """兜底：原生枚举失败时才用（Windows PowerShell）。"""
    if not IS_WIN:
        return []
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
        import json
        import subprocess
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15)
        raw = (proc.stdout or "").strip()
        if not raw:
            return []
        data = json.loads(raw)
        if isinstance(data, dict):
            data = [data]
        return [{
            "name": d.get("name") or "", "desc": d.get("desc") or "",
            "mac": (d.get("mac") or "").replace("-", ":").upper(),
            "ip": d.get("ip"), "prefix": int(d.get("prefix") or 24),
            "up": True, "if_type": 6,
        } for d in data if d.get("ip")]
    except Exception:
        return []


def default_scan_network(ip: str, prefix: int) -> ipaddress.IPv4Network:
    """默认扫描范围：地址所在的 /24 切片（掩码比 /24 更小时才用更小的网段）。"""
    if prefix and prefix > DEFAULT_PREFIX:
        net = ipaddress.ip_network(f"{ip}/{prefix}", strict=False)
    else:
        net = ipaddress.ip_network(f"{ip}/{DEFAULT_PREFIX}", strict=False)
    if net.num_addresses > MAX_SCAN_ADDRESSES:
        net = ipaddress.ip_network(f"{ip}/{DEFAULT_PREFIX}", strict=False)
    return net


def list_interfaces() -> list[dict]:
    """枚举本机所有 IPv4 网卡（含多 IP 的网卡、虚拟网卡），标记 192.168 网段是否可扫。"""
    raw = _enum_windows_interfaces() if IS_WIN else []
    if not raw:
        raw = _enum_powershell_interfaces()
    if not raw:
        try:
            ip = socket.gethostbyname(socket.gethostname())
            raw = [{"name": "default", "desc": "", "mac": "", "ip": ip, "prefix": 24, "up": True, "if_type": 6}]
        except Exception:
            raw = []

    items: list[dict] = []
    seen: set[str] = set()
    for r in raw:
        ip = r.get("ip")
        if not ip or ip in seen:
            continue
        try:
            ip_obj = ipaddress.ip_address(ip)
        except ValueError:
            continue
        if ip_obj.version != 4:
            continue
        seen.add(ip)
        prefix = int(r.get("prefix") or 24)
        supported = ip_obj in ALLOWED_SUPERNET
        cidr = str(default_scan_network(ip, prefix)) if supported else ""
        blob = f"{r.get('name', '')} {r.get('desc', '')}".lower()
        virtual = any(k in blob for k in VIRTUAL_KEYWORDS) or int(r.get("if_type") or 0) in (24, 131)
        items.append({
            "name": r.get("name") or "",
            "desc": r.get("desc") or "",
            "mac": r.get("mac") or "",
            "ip": ip,
            "prefix": prefix,
            "cidr": cidr,
            "virtual": virtual,
            "up": bool(r.get("up", True)),
            "supported": supported,
        })
    items.sort(key=lambda x: (not x["supported"], not x["up"], x["virtual"],
                              ipaddress.ip_address(x["ip"])))
    return items


# --------------------------------------------------------------------------- #
# 扫描策略校验
# --------------------------------------------------------------------------- #
def normalize_target(cidr: str) -> ipaddress.IPv4Network:
    text = (cidr or "").strip()
    if not text:
        raise ValueError("网段不能为空")
    try:
        net = ipaddress.ip_network(text, strict=False)
    except ValueError:
        raise ValueError(f"非法网段: {cidr}") from None
    if net.version != 4:
        raise ValueError("仅支持 IPv4 网段")
    if not net.subnet_of(ALLOWED_SUPERNET):
        raise ValueError("只允许扫描 192.168.0.0/16 内的网段（例如 192.168.1.0/24）")
    if net.num_addresses > MAX_SCAN_ADDRESSES:
        raise ValueError("网段过大（最多 /22，约 1024 个地址），建议扫描 /24")
    return net


# --------------------------------------------------------------------------- #
# 端口/横幅探测
# --------------------------------------------------------------------------- #
def _clean_banner(text: str) -> str:
    """去掉二进制/控制字符，只保留可读文本；可读内容太少就当作无横幅。"""
    cleaned = "".join(ch if 32 <= ord(ch) < 127 or ch == "\t" else " " for ch in text)
    cleaned = " ".join(cleaned.split()).strip()
    if len(cleaned) < 3 or sum(ch.isalnum() for ch in cleaned) < 2:
        return ""
    return cleaned[:160]


async def _probe_port(ip: str, port: int, timeout: float = 0.5) -> dict | None:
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
            data = await asyncio.wait_for(r.read(512), 0.9)
            text = data.decode("latin-1", "replace")
            first = text.splitlines()[0].strip() if text else ""
            server = ""
            for line in text.splitlines():
                if line.lower().startswith("server:"):
                    server = line.split(":", 1)[1].strip()
                    break
            banner = f"{first} · Server: {server}" if server else first
        else:
            data = await asyncio.wait_for(r.read(256), 0.7)
            if service == "Telnet" or (data and data[0] == IAC):
                codec = TelnetCodec()
                clean, events = codec.feed(data)
                txt = clean.decode("utf-8", "replace").strip().replace("\r", " ").replace("\n", " ")
                if txt:
                    banner = txt[:160]
                elif events or (data and data[0] == IAC):
                    banner = "Telnet 服务（IAC 选项协商）"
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


async def _tcp_discover(ip: str, ports: list[int], timeout: float = 0.15) -> bool:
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


async def scan_subnet(cidr: str, ports: list[int] | None = None, timeout_ms: int = 250) -> dict:
    t0 = time.perf_counter()
    net = normalize_target(cidr)
    hosts = [str(h) for h in net.hosts()]
    scan_ports = ports or DEFAULT_PORTS
    loop = asyncio.get_running_loop()

    # 阶段 1：ICMP ping 扫（等价 pinginfoview）；254 台一批打满
    def ping_only(ip: str) -> tuple[str, float | None]:
        return ip, icmp_ping(ip, timeout_ms)

    ping_workers = min(256, max(16, len(hosts)))
    with ThreadPoolExecutor(max_workers=ping_workers) as ex:
        pings = dict(await asyncio.gather(*(loop.run_in_executor(ex, ping_only, ip) for ip in hosts)))
    alive_ips = {ip for ip, rtt in pings.items() if rtt is not None}

    # 阶段 2：不响应 ICMP 的地址用少量 TCP 端口补探（发现禁 ping 的设备），高并发 + 短超时
    non_ping = [ip for ip in hosts if ip not in alive_ips]
    if non_ping:
        sem = asyncio.Semaphore(512)

        async def tcp_probe(ip: str) -> tuple[str, bool]:
            async with sem:
                return ip, await _tcp_discover(ip, DISCOVERY_PORTS)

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
    sem2 = asyncio.Semaphore(64)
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
