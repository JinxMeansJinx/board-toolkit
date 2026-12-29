"""最小 Telnet 协议编解码（RFC 854 的 IAC 处理）。

支持：
- IAC 选项协商（WILL / WONT / DO / DONT）
- 子协商（SB ... SE），例如 TTYPE SEND / NAWS / NEW-ENVIRON
- 跨 TCP 分片的序列缓冲

`negotiation_reply` 实现一个规矩的客户端：拒绝 AUTH / ENCRYPT，接受 TTYPE / NAWS / SGA，
于是既能对接路由器/光猫的简化 telnetd，也能对接 NAS 上的标准 telnetd（xinetd + login）。
"""

IAC = 255
DONT = 254
DO = 253
WONT = 252
WILL = 251
SB = 250
SE = 240

OPT_ECHO = 1
OPT_SGA = 3
OPT_TTYPE = 24
OPT_NAWS = 31

_CMD_NAMES = {WILL: "WILL", WONT: "WONT", DO: "DO", DONT: "DONT"}

Event = tuple  # ("WILL"|"WONT"|"DO"|"DONT", opt) 或 ("SB", bytes)


class TelnetCodec:
    """把带 IAC 的字节流拆成 (净数据, 事件列表)，可跨 chunk 安全使用。"""

    def __init__(self) -> None:
        self._buf = bytearray()
        self._in_sub = False
        self._sb = bytearray()

    def feed(self, data: bytes) -> tuple[bytes, list[Event]]:
        raw = bytes(self._buf) + bytes(data)
        self._buf.clear()
        out = bytearray()
        events: list[Event] = []
        i, n = 0, len(raw)
        while i < n:
            b = raw[i]
            if self._in_sub:
                if b != IAC:
                    self._sb.append(b)
                    i += 1
                    continue
                if i + 1 >= n:
                    self._buf += raw[i:]
                    break
                cmd = raw[i + 1]
                if cmd == SE:
                    self._in_sub = False
                    events.append(("SB", bytes(self._sb)))
                    self._sb.clear()
                    i += 2
                elif cmd == IAC:
                    self._sb.append(IAC)
                    i += 2
                else:
                    # 非预期的 IAC 命令：结束子协商并继续解析该命令
                    self._in_sub = False
                    self._sb.clear()
                continue
            if b != IAC:
                out.append(b)
                i += 1
                continue
            # b == IAC
            if i + 1 >= n:
                self._buf += raw[i:]
                break
            cmd = raw[i + 1]
            if cmd == IAC:               # 转义的字面量 0xFF
                out.append(IAC)
                i += 2
            elif cmd in _CMD_NAMES:
                if i + 2 >= n:
                    self._buf += raw[i:]
                    break
                events.append((_CMD_NAMES[cmd], raw[i + 2]))
                i += 3
            elif cmd == SB:
                self._in_sub = True
                self._sb.clear()
                i += 2
            else:
                i += 2
        return bytes(out), events


def negotiation_reply(events: list[Event], cols: int = 120, rows: int = 36,
                      term: str = "xterm-256color") -> bytes:
    """客户端侧的协商应答。"""
    out = bytearray()
    for ev in events:
        if ev[0] == "SB":
            payload: bytes = ev[1]
            # TTYPE SEND (IAC SB 24 1 IAC SE) -> 回复终端类型
            if len(payload) >= 2 and payload[0] == OPT_TTYPE and payload[1] == 1:
                out += bytes([IAC, SB, OPT_TTYPE, 0]) + term.encode("ascii", "replace") + bytes([IAC, SE])
            continue
        cmd, opt = ev
        if cmd == "WILL":
            if opt in (OPT_ECHO, OPT_SGA):
                out += bytes([IAC, DO, opt])
            else:
                out += bytes([IAC, DONT, opt])
        elif cmd == "WONT":
            out += bytes([IAC, DONT, opt])
        elif cmd == "DO":
            if opt in (OPT_SGA, OPT_TTYPE, OPT_NAWS):
                out += bytes([IAC, WILL, opt])
                if opt == OPT_NAWS:
                    out += bytes([IAC, SB, OPT_NAWS,
                                  (cols >> 8) & 0xFF, cols & 0xFF,
                                  (rows >> 8) & 0xFF, rows & 0xFF, IAC, SE])
            else:
                out += bytes([IAC, WONT, opt])
        elif cmd == "DONT":
            out += bytes([IAC, WONT, opt])
    return bytes(out)
