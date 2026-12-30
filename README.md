# Board Toolkit DEMO

光猫 / FTTR 单板维护工具的**纯软件演示版**：把「扫 IP → Telnet 连接 → 组播冲包 → TFTP 传固件」四个割裂的动作，
集成到一个以单板为中心的 Web 工作台里。

**没有单板、没有第二个网口、没有外网依赖也能跑**：内置虚拟单板，走**真实 TCP Telnet（含 IAC 协商）**与**真实 UDP TFTP（RRQ / OACK / 分块 ACK）**，
组播冲包是占位协议，协议位置预留给抓包后的真实实现。

## 快速开始

```bash
# 1) 后端依赖（已随仓库创建 .venv 的话可跳过）
py -3 -m venv .venv
.venv/Scripts/python.exe -m pip install -r backend/requirements.txt

# 2) 前端构建（已构建到 frontend/dist 的话可跳过；build 会先做 tsc 类型检查）
cd frontend && npm install && npm run build && cd ..
# 单独类型检查：cd frontend && npm run typecheck

# 3) 启动（默认 demo 模式，自动打开 http://127.0.0.1:8765/）
.venv/Scripts/python.exe start.py
# 或双击 start.bat / 加 --no-browser 不自动开浏览器

# 真机模式（读取 config/real.json，直连真实单板）
.venv/Scripts/python.exe start.py --mode real --no-browser
# 可选：--config <path> 指定配置、--port <n> 指定端口
```

## 建议的演示剧本（3 分钟）

1. 打开页面后自动执行一次**扫描网段**：发现 4 块虚拟单板（左侧卡片）。
2. 选中 **光猫 G3**（状态 `待组播冲包`，二次验证 = MAC）：
   - 「终端」页签此时提示 Telnet 不可达；
   - 点「执行一键恢复流程」→ 自动切到「流程」页签，依次看到：
     **组播冲包（进度条，占位协议）→ 单板重新响应 → Telnet 登录（自动填 MAC 二次验证）→ 下发 `tftp -g ...` → 板子拉取（真实 UDP 进度）→ `md5sum` 校验通过**。
3. 选中 **光猫 G4**（自定义口令）或 **FTTR 从猫 S1**（SN 二次验证），切到「终端」页签手工体验：
   - 输入 `root` → `admin` → 二次验证期望值（终端上方有提示，一键复制）→ 进入 `WAP>`；
   - `su` → `shell` → 进入 `WAP(Dopra Linux) #`；
   - 输入 `tftp -g -l /tmp/manual.bin -r ONT-FTTR_V1.2.3.bin 192.168.1.100` 看「传输」页签出现实时进度；
   - `md5sum /tmp/manual.bin` 核对；`cat /proc/version`、`ls`、`exit` 等均可试。
4. 「重置演示」恢复初始状态（G3 回到待冲包）；运行记录会保留在 SQLite 里，不会因重置清空。

## 批量执行、运行记录与终端效率

针对实际工作台场景补的能力：

- **多板并行**：固件下拉右侧「全部执行」对所有空闲单板并发跑一键流程（`POST /api/run-batch`），`recovery` 板自动先冲包；可重复点，已在运行的板自动跳过。实测 4 块板并行约 6 秒全部完成。
- **持久化台账**（「运行记录」视图）：每次流程（含批量、失败、取消）都写进 `backend/data/board_toolkit.db`（已在 `.gitignore`），记录时间、板卡、型号、IP、MAC、SN、固件、结果、耗时与错误；顶部统计总次数/成功/失败/成功率，可一键导出带 BOM 的 CSV（Excel 直接打开不乱码）。可按 MAC / SN 追溯"这块板刷过哪些固件"。
- **固件上传**：右侧「可服务固件」旁可上传本地 `.bin`（最大 64 MB，文件名白名单校验），上传后自动加入 TFTP 固件列表并计算 MD5。
- **终端快捷命令 + 日志导出**：终端上方提供只读快捷命令（内核版本、板卡信息、版本文件、jffs2 列表、升级包 MD5 等），点击**插入输入行但不自动回车**，确认后再执行；「导出日志」把 xterm 缓冲连同板卡身份信息保存为 `.txt`。
- **真实网络终端同样支持**快捷命令与日志导出；另提供「板子从 PC 拉固件」的辅助 IP 建议（默认所选网卡网段末位 `.100`）与 `netsh interface ipv4 add/delete address` 命令一键复制，方便在管理员终端给网卡加同网段地址而不覆盖原 IP。

相关接口：`POST /api/run-batch`、`GET /api/history?limit=50&board_id=`、`GET /api/history/export.csv`、`PUT /api/firmware/{name}`。

## 真机模式（配置驱动，不改流程代码）

默认 `--mode demo` 是完全虚拟的演示环境；到公司接真板时用 **`start.py --mode real`** 启动，配置层替换即可：

1. **单板清单**：把 `config/real.example.json` 复制为 `config/real.json`（已 gitignore），填单板 `id/name/model/ip/mac/sn/telnet_port/twofa/twofa_value/preset`；也可以在页面上「真实扫 IP → 加入工作台」动态登记（`POST /api/boards/from-scan`），登记后可一键执行、写台账，随时 `DELETE /api/boards/{id}` 移除。
2. **登录预设（`preset`）**：`backend/app/presets.py` 内置 `dopra_wap`（Login/Password → SN/MAC/自定义二次验证 → `WAP>` → `su` → `SU_WAP>` → `shell` → `Dopra Linux #`）、`linux_telnet`（标准 telnetd）、`raw_shell`（裸提示符）；把 `config/presets.example.json` 复制为 `config/presets.json` 可按新型号增改「等什么正则 → 发什么」步骤与 `tftp_cmd`、`md5_cmd`、`local_path`，无需改 Python 代码。
3. **凭据不进界面/模型**：真机模式 `twofa_hint` 与 `password` 不会出现在 `/api/state`；登录账号/口令从本地配置读取。
4. **人工冲包确认**：真实内部组播协议未抓包前，`flash.mode` 默认 `manual`——单板 Telnet 不可达时流程会停在「等待人工组播冲包」，用原工具冲开后点页面上的「已冲包，继续」（`POST /api/boards/{id}/confirm-flash`）或让 AI 调 `confirm_manual_flash`，随后自动续跑登录 → TFTP → MD5 → 台账。
5. **TFTP 关联**：真机模式按客户端源 IP 把 RRQ 关联到对应单板，进度条与日志准确归属；`pc_ip` 与 `tftp.port` 在 `config/real.json` 中配置，配合前面「给网卡加同网段辅助 IP」的命令使用。
6. **台账隔离**：真机模式写 `backend/data/board_toolkit_real.db`，不与演示台账混在一起（均 gitignore）。

## 抓包分析与协议回放（为替换内部冲包协议做准备）

顶部「抓包分析」视图或 MCP `analyze_pcap(path)` 可分析内部组播冲包工具的 Wireshark 抓包（`.pcap`/`.pcapng`，≤25 MB，纯标准库解析，不依赖 Scapy/Npcap，抓包内容不落盘）：

- 自动按目的 MAC / IP:端口 / 封装聚合流，按「组播/广播 > 非标准 UDP > 包数」排出候选冲包流；
- 提取二层/三层类型、payload 公共头、首包 hex dump、**分片序号候选**（2/4 字节大/小端、偏移、步长与置信度）、发送间隔中位数；
- 生成 Markdown 字段报告（可在页面展开或由 AI 直接读）；
- 对三层 IPv4/UDP 流支持 `replay_pcap` / 页面「回放流 #N」原样重放 payload（设置出口网卡 IP、目标、轮数、间隔）用于对照单板响应；若是二层原始帧，会明确提示改用 Wireshark + Npcap。

**推荐抓包方式**：成功一次、失败一次、不接板子空发一次，以及「启动 → 板子重新上电 → 响应 → 停止」的完整时序；分析结论确认后只需替换 `backend/app/flasher.py`，状态机、界面、台账与 MCP 均无需改动。

相关接口：`POST /api/flash/analyze-pcap`、`POST /api/flash/replay`、`GET /api/flash/replay/status`、`POST /api/flash/replay/stop`。

## 真实扫 IP（仅 192.168.* 网段）

顶部切换「真实扫 IP（本机网段）」：

- **多网卡识别**：通过 Windows 原生 `GetAdaptersAddresses + GetIpAddrTable` 枚举本机全部 IPv4 网卡（实体/虚拟、多 IP、未连接都会列出并标注），**不启动 PowerShell**，不受控制台编码影响，实测枚举耗时约 20 ms。
- **只扫 192.168.0.0/16**：每个网卡条目带有 `supported` 标记；默认自动选择 `192.168.*` 的实体网卡并只扫该地址所在的 **/24**（254 台），服务端同样强制校验：非 192.168.* 或大于 /22（1024 地址）直接返回 400；前端也会先拦截并提示。没有 192.168.* 网卡时不会自动扫描。
- **探测链路**：`ICMP(IcmpSendEcho)` 并发扫段（等价 pinginfoview）→ 不响应 ping 的地址用 4 个常见端口的短超时 TCP 补探 → 在线地址 `SendARP` 取 MAC → 开放端口 + 横幅识别（SSH 版本、Telnet、HTTP Server、MySQL/PostgreSQL 等）。
- 实测（局域网内一台绿联 NAS，`/24` 整段约 **1.5–1.9 秒**）：识别为「NAS / Linux（可 Telnet）」，MAC 厂商显示 `Ugreen 绿联`，端口与横幅正确识别 22/23/80/443/445/2222/3000/13306/15432、SSH 版本与 Telnet「IAC 选项协商」；同网段的网关与扫描机本身也一并列出。
- **Telnet 终端**：点击带 23 端口的行（如 NAS）的「Telnet 连接」，右侧打开真实 Telnet 终端（走 `/ws/net/terminal/{ip}?port=23`）；后端 `TelnetCodec` 正确应答 TTYPE/NAWS/ECHO 等协商，能对接标准 Linux telnetd（xinetd + login）。实测登录后 `hostname` / `uname -m` 正常返回。
- 扫描全程免管理员权限，只做只读探测（ARP / ICMP / TCP connect / HTTP HEAD）。

相关接口：`GET /api/net/interfaces`（返回 `ip/prefix/cidr/mac/up/virtual/supported`）、`POST /api/net/scan {"cidr":"192.168.1.0/24"}`、`WS /ws/net/terminal/{ip}?port=23`。

## 终端实现与性能

**终端链路**：xterm.js（浏览器渲染 + 隐藏 textarea 捕获键盘）→ `term.onData` → WebSocket 文本帧 → 后端 `_relay_telnet` → `TelnetSession`（真实 TCP + IAC 协商 / 子协商）→ 单板 telnetd / 标准 login。回显由远端 telnetd 负责（xterm 不做本地回显，因此口令输入时服务端关掉 echo 即天然隐藏）；`TelnetCodec` 负责剥离/应答 IAC，`FitAddon` 随面板尺寸自适应列数。

**做过的性能取舍**：

| 位置 | 原来的问题 | 优化 |
|---|---|---|
| 网卡枚举 | 每次起 PowerShell 子进程（约 1 秒），受编码/环境差异影响容易漏网卡 | 直接调 IP Helper API（ctypes），约 20 ms，完整列出所有网卡 |
| 默认扫描范围 | 按网卡掩码扫，遇到 `/20`、`/16` 会生成上千地址、整页卡住 | 只允许 192.168.0.0/16，默认 /24，最大 /22；前后端双重校验 |
| 扫描并发 | ICMP 192 线程 + 禁 ping 补探 8 端口 × 256 并发 + 逐台探测 | ICMP 256 线程一批打满、补探收敛为 4 端口 × 512 并发 / 150 ms 超时、完整端口探测只对在线主机做；`/24` 约 1.5–1.9 s |
| 单板模拟器回显 | 每个字符一次 `write + drain`（逐字符系统调用） | 输出先写内存缓冲，整块输入处理完统一 flush |
| 终端输出 WS | 每个输出小块一帧文本 | 后端把队列里已到达的块合并为一帧再发 |
| 终端输入 | 每个按键一帧 WS + 后端逐帧 drain | 前端 8 ms 内合并按键（回车/粘贴立即发送），后端小包只写不 drain、缓冲积压才等待 |
| 终端重排 | 每次 ResizeObserver 直接 fit | `requestAnimationFrame` 合并，一帧最多 fit 一次 |

实测（回环）：连续输入 600 字符的回显约 **1 ms** 返回；`/24` 扫描 1.5–1.9 s。

## 目录结构

```
backend/
  app/
    config.py          地址/端口/PC IP 展示值（真机接入只改这一层）
    models.py          Board 模型 + 4 块演示单板
    bus.py             进程内事件总线 + 日志历史
    ai_telnet.py       供 AI/MCP 的可编程 Telnet 会话（expect/send/close + 输出游标）
    telnet_codec.py    最小 Telnet IAC 编解码（RFC 854，支持 TTYPE/NAWS 子协商与标准 telnetd）
    telnet_session.py  Telnet 会话：读循环 + expect（自动流程与交互终端共用）
    netscan.py         真实扫 IP：网卡枚举 + ICMP/TCP 发现 + SendARP + 端口/横幅识别
    board_sim.py       虚拟单板：Telnet 服务端（WAP→su→Dopra Linux、三种二次验证）+ TFTP 客户端
    tftp_server.py     真实 UDP TFTP 服务端（RRQ、OACK blksize/tsize、超时重传、进度事件）
    flasher.py         组播冲包接口 Flasher + 演示占位实现（BFL1 分片 + CRC32）
    workflow.py        一键流程状态机：冲包 → 登录 → TFTP → MD5（结束后写运行记录）
    history.py         SQLite 运行台账：查询、统计、CSV 导出
    presets.py         机型登录预设（内置 WAP / Linux / 裸 shell + JSON 扩展）
    real_config.py     真机模式配置加载与扫 IP 结果登记
    pcap_analyze.py    纯标准库 .pcap/.pcapng 解析、字段报告、三层 UDP 回放
    main.py            FastAPI：REST + /ws/events + /ws/terminal/{id} + /ws/net/terminal/{ip} + /api/telnet/sessions + 静态托管
config/
  real.example.json    真机模式配置模板（复制为 real.json 使用，已 gitignore）
  presets.example.json 自定义登录预设模板（复制为 presets.json 使用）
  firmware/            演示固件 bin（两个）
  tests/
    smoke.py            一键流程端到端测试
    terminal_smoke.py   交互终端端到端测试
    batch_smoke.py      固件上传 + 多板并发 + 运行记录/CSV
    pcap_smoke.py       pcap 字段提取 + 三层 UDP 回放
    real_mode_smoke.py  真机模式端到端（以 demo 的虚拟板作为真实 TCP 对端）
mcp_server/
  server.py            MCP 服务器（stdio，24 工具 + 2 资源 + 2 提示词）
  test_client.py      MCP 客户端端到端冒烟（虚拟单板；设置 BOARD_TOOLKIT_TEST_NAS=1 时加测真实 NAS）
  profiles.example.json / profiles.local.json(本地，gitignore)   telnet_login 凭据档案
frontend/              React 18 + Vite + TypeScript(strict) + @xterm/xterm
  src/types.ts         前端共享类型（与后端模型/接口对齐）
  src/App.tsx          单板维护视图（板卡列表、批量执行、固件上传、人工冲包确认、流程、传输、日志）
  src/components/NetScanView.tsx   真实扫 IP 视图（多网卡、扫描结果、辅助 IP、登记单板、Telnet 终端）
  src/components/TerminalView.tsx  xterm.js 终端封装（WS、输入合并、rAF fit、快捷插入/导出）
  src/components/HistoryView.tsx   运行记录台账（统计、筛选列表、CSV 导出）
  src/components/PcapView.tsx      抓包分析视图（流表、字段线索、UDP 回放）
start.py / start.bat   一键启动
```

## 作为 MCP 提供给 AI

`mcp_server/server.py` 是一个 **stdio MCP 服务器**，把后端能力包装成工具 / 资源 / 提示词，AI 客户端（WorkBuddy、Claude Desktop、Cursor 等）拉起它即可操作：

```text
AI 客户端 ──stdio──> mcp_server/server.py ──HTTP──> Board Toolkit 后端 (127.0.0.1:8765)
                                                      ├─ 真实扫描（ICMP/ARP/TCP）
                                                      ├─ 真实 Telnet 可编程会话
                                                      ├─ 虚拟单板一键流程 / TFTP
                                                      └─ 日志与状态
```

**为什么这样分层**：单板模拟器、TFTP 服务、流程状态机都在后端进程里，MCP 只是薄适配层——同一套能力同时给人（Web 界面）和 AI（MCP）用，不需要两套逻辑；AI 出错时人也看得到同一份日志。

### 让 AI"知道怎么用"的三层设计

1. **Server instructions**（`initialize` 时下发）：一句话说明身份、先调 `toolkit_status`/`list_boards`、真实设备用 `scan_network` + `telnet_*`、虚拟单板用 `run_board_flow`、不确定就读 playbook。
2. **Playbook 资源** `board-toolkit://playbook`：完整操作手册（登录链 `root/admin → 二次验证 → WAP> → su → SU_WAP> → shell → Dopra Linux #`、`tftp -g` 命令、expect 用法与"命令回显陷阱"、冲包仅限 Telnet 不可达、真实/演示边界、安全规则）。`board-toolkit://state` 提供实时状态快照。
3. **工具描述 + 提示词**：每个 `@mcp.tool` 的 description 写明何时用、参数语义、返回值；`recover_board` / `explore_network` 两个 prompt 可直接作为任务模板。

### 工具清单（24 个）

| 类别 | 工具 |
|---|---|
| 状态/发现 | `toolkit_status`、`list_local_interfaces`、`scan_network`、`list_boards`、`list_firmware`、`get_logs` |
| 流程/固件/台账 | `run_board_flow`（阻塞到结束，返回 steps/日志）、`run_batch_flows`（多板并行）、`get_board_flow`、`upload_firmware`（从本地路径上传 .bin）、`get_run_history`（SQLite 运行记录与成功率）、`reset_demo` |
| 真机与抓包 | `add_board_from_scan`、`remove_board`、`confirm_manual_flash`、`analyze_pcap`、`replay_pcap` |
| Telnet 会话 | `telnet_open`（真实主机）、`board_telnet_open`（虚拟单板）、`telnet_expect`、`telnet_send`、`telnet_login`（用 profile，AI 看不到口令）、`telnet_close`、`list_telnet_sessions` |

端到端逻辑：`telnet_open` / `board_telnet_open` → `telnet_expect`（正则，超时返回已收输出）→ `telnet_send` → 循环；`telnet_login(session_id, "<profile>")` 自动完成 `login → Password → shell 提示符`。

### 接入 MCP 客户端

```bash
# 依赖（与后端共用 .venv）
.venv/Scripts/python.exe -m pip install -r mcp_server/requirements.txt   # mcp>=2.0
# 后端必须先启动（MCP 服务器通过 HTTP 调后端）
.venv/Scripts/python.exe start.py --no-browser
```

客户端配置（WorkBuddy 放到 `~/.workbuddy/mcp.json` 的 `mcpServers` 下，然后在连接器管理页「自定义连接器」点 Trust；其他客户端同理）：

```json
{
  "mcpServers": {
    "board-toolkit": {
      "command": "<repo>/.venv/Scripts/python.exe",
      "args": ["<repo>/mcp_server/server.py"],
      "env": {
        "BOARD_TOOLKIT_URL": "http://127.0.0.1:8765",
        "PYTHONIOENCODING": "utf-8"
      }
    }
  }
}
```

### 凭据不进模型：`telnet_login` profiles

`mcp_server/profiles.local.json`（已 gitignore，模板见 `profiles.example.json`）定义 profile 名 → 用户名 + 口令来源（`env_file`+`key` / `env` / 直接 `password`）。AI 只传 `profile` 名，口令由 MCP 服务器在本地读取并发送，**不经过模型上下文**。例如本机实测用一份本地 `profiles.local.json` 配 `nas-watcher`，`env_file` 指向一个受保护的 env 文件、`key` 指定其中的变量名；该文件不入库。

### 验证

```bash
.venv/Scripts/python.exe mcp_server/test_client.py        # 断言式冒烟（虚拟单板；真实 NAS 需 BOARD_TOOLKIT_TEST_NAS=1）
.venv/Scripts/python.exe mcp_server/demo_walkthrough.py   # 真实现场演示（打印全过程，三个场景）
```

用官方 MCP 客户端以 stdio 拉起服务器，实测通过：列出 24 个工具/2 个资源/2 个 prompt → `scan_network` 找到开放 23 端口的 NAS → `telnet_open(...)` → `telnet_login("nas-watcher")` → `hostname; uname -m` 返回主机名与 `aarch64` → `run_board_flow("board-3")` 四步全 done → `board_telnet_open("board-4")` 按 playbook 手工走完登录链、`tftp -g` 拉取、`md5sum` 校验通过 → `upload_firmware` / `run_batch_flows` / `get_run_history` / `add_board_from_scan` / `remove_board` / `analyze_pcap` 通过。

## 真实 vs 演示

| 能力 | 演示实现 | 真机接入时要换什么 |
|---|---|---|
| 扫描 | 真实网段扫描（ICMP + TCP 补探 + SendARP + 端口/横幅）；另有 4 块虚拟单板演示 | 已可直接用；对扫描结果套用单板型号库 / OUI 规则，并点「加入工作台」登记真机 |
| Telnet | 真实 TCP + IAC 协商；按 `preset` 执行登录链；标准 Linux telnetd 实测通过 | 在 `config/presets.json` 按机型新增/调整 expect-send 步骤，无需改代码 |
| 二次验证 | SN / MAC / 自定义口令 三种演示 | 真机模式由 `twofa` + `twofa_value` 或 `config/real.json` 配置，界面不展示期望值与口令 |
| TFTP | **真实 UDP 协议**，PC 做服务端，板子 `tftp -g` 拉取；真机按源 IP 关联进度 | 配合「辅助 IP + `netsh` 命令复制」给网卡加同网段地址，并放行 UDP 69 防火墙 |
| 组播冲包 | demo 为占位协议（BFL1 + CRC32）；真机默认 `manual`（外部冲包后确认继续） | 用「抓包分析」提取字段并回放验证 → 替换 `backend/app/flasher.py` 的实现，上层接口与流程不变 |
| 前端 | React 18 + Vite + TypeScript + xterm.js，事件驱动，demo/real 共用 | 直接复用；真机模式自动隐藏演示提示与二次验证期望值 |

## 测试

```bash
cd backend
../.venv/Scripts/python.exe tests/smoke.py board-3 ONT-FTTR_V1.2.4.bin   # 冲包+MAC二次验证+TFTP+校验
../.venv/Scripts/python.exe tests/terminal_smoke.py board-4              # 交互终端手工登录 + tftp
../.venv/Scripts/python.exe tests/batch_smoke.py                         # 固件上传 + 4 板并发 + 运行历史/CSV
../.venv/Scripts/python.exe tests/pcap_smoke.py                          # pcap 字段提取 + 三层 UDP 回放
../.venv/Scripts/python.exe tests/real_mode_smoke.py                     # 真机模式（以 demo 虚拟板作 TCP 对端）
```

> 冒烟测试需要后端已启动（`start.py --no-browser`）。运行全部板卡前可先 `POST /api/reset`。

## 说明

- 演示环境组播冲包为**占位协议**，仅用于打通交互与流程时序；真实内部工具的协议不在本仓库中，也不做猜测。
- 界面中"二次验证期望值"仅演示环境展示，方便手工在终端里输入；真机版本不展示敏感值。
