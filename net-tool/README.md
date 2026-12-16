# Net Tool 0.3.0

在本机检查 Clash / Mihomo 节点的稳定性、下载速度与全天网络变化。工具单独启动 Mihomo，使用你选择的节点，不切换日常使用的代理。

| 想了解什么 | 选择 | 建议从这里开始 |
| --- | --- | --- |
| 网页是否经常超时，慢在哪里 | 稳定性测试 | 快速档 10 分钟。先看成功率和 P95，再看失败明细 |
| 下载慢是否与目标站有关 | 多源测速 | 先跑一轮，最多读取 6 MiB 正文。比较各源的有效速率 |
| 晚高峰是否更慢 | 长期监控 | 24 小时，勾选「仅轻量探测」可跳过大文件下载 |

![桌面操作界面](previews/web-desktop-preview.png)

[手机宽度预览](previews/web-mobile-preview.png) · [配置示例](node.example.yaml) · [版本变更](REMARK.md) · [隐私说明](SECURITY.md)

截图均为合成数据或空白界面，不代表实际测速结果。手机预览演示窄屏布局，服务默认仅在运行它的电脑上访问。

## 运行要求

- Python 3.10+，依赖只有 `requirements.txt` 中的 PyYAML。
- 与当前操作系统、CPU 架构匹配的 Mihomo 核心。项目不捆绑、不自动下载核心。
- macOS 用系统 `/usr/sbin/lsof` 检查端口归属；Windows 用系统 TCP 表；Linux 用 `/proc/<pid>/fd` 与 `/proc/<pid>/net/tcp`。
- 运行账号需要能查看自己启动的进程与监听端口。通常无需管理员权限；Linux 禁用或限制 procfs 的容器环境不能保证可用。端口归属无法确认时会拒绝测试。
- Node.js 仅用于前端离线检查，不是运行工具的依赖。

## 安装和启动

先进入本项目目录。以下路径仅为示例，请替换为自己的实际路径。

### macOS

```bash
cd /path/to/net-tool
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python app.py
```

依赖安装后，可双击 `start-web.command`。脚本优先使用 `.venv/bin/python`，否则用 `python3`。脚本缺少执行权限时，在项目目录运行 `chmod +x start-web.command`。

已安装 Clash Verge 时，可直接复用其内置核心。若未自动识别，可在高级设置中指定核心路径。Apple Silicon 使用 arm64 核心，Intel Mac 使用 amd64 核心；Windows `.exe` 不能在 Mac 直接使用。

### Windows

在 PowerShell 中运行：

```powershell
Set-Location "D:\tools\net-tool"
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe app.py
```

如果没有 `py` 命令，可用 `python` 代替 `py -3`。依赖安装后，可双击 `start-web.cmd`，优先使用项目虚拟环境，其次使用 `py -3` / `python`。无需改变 PowerShell 执行策略或激活虚拟环境。

### Linux

```bash
cd /path/to/net-tool
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
sh start-web.sh
```

如果发行版未提供 `venv`，先通过该发行版的软件包管理器安装 Python venv 支持。Mihomo 文件需要执行权限，例如 `chmod +x bin/mihomo`；不要用 Windows 核心。

### 核心查找与共用参数

页面高级设置中填写的核心完整路径优先；其次是 `MIHOMO_PATH` 环境变量、项目 `bin/`、`PATH` 和平台常见位置：

| 平台 | 自动查找补充位置 / 名称 |
| --- | --- |
| macOS | `/opt/homebrew/bin`、`/usr/local/bin`；`/Applications`、`~/Applications` 的 `Clash*.app/Contents/MacOS` 或 `Contents/Resources`，支持一层分类子目录（如“工具”） |
| Windows | Clash Verge 常见 Program Files / LOCALAPPDATA 路径；找不到时只查询已运行核心的可执行文件路径，不读取进程命令行 |
| Linux | `/usr/local/bin`、`/usr/bin`、`~/.local/bin`、`/opt/mihomo/bin` |

原生核心名称包括 `mihomo`、`verge-mihomo`、`clash-meta`；Windows 另查相应 `.exe`。版本号文件名、AppImage 内部或其他安装目录可手动指定。自动查找的 Unix 核心须有执行权限；手动指定仍需确保权限和架构正确。

默认网页地址为 `http://127.0.0.1:8766`，占用时自动尝试后续端口，以启动窗口输出为准。`app.py --no-browser` 关闭自动打开浏览器，`--port 9000` 改首选端口。Ctrl+C 停止服务。

## 首次使用

1. 选择或拖入包含 `proxies` 的 YAML 文件，工具会自动读取。也可点击「粘贴配置文本」，粘贴后点「读取节点」。多节点配置需要手动选择一条。读取成功后原文会收起。
2. 填写预期公网出口 IP。出口 IP 不一定等于 `server` 地址；动态出口必须注意本工具的精确匹配约束。
3. 选择「稳定性测试」，再选择快速（10 分钟）、标准（30 分钟）或长时（120 分钟），也可调整测试时间和地址。
4. 在「测试地址与内容校验」编辑目标，在「专项诊断与高级设置」选择附加探测。检查预计轮数和流量上限，点击「开始测试」。默认不开启专项。
5. 程序校验出口，运行初始专项，专项后再次校验出口，再开始基础观察计时。
6. 先看直观评价及观察充分程度，再查看原始指标、分站结果、异常记录，最后下载 JSON/CSV。

页面支持 1–10 个公网 HTTPS 目标、1–1440 分钟基础观察、1–300 秒轮次开始间隔、1–60 秒基础请求超时、60–3600 秒出口复核间隔。

## 多源下载对照

在首页读取 YAML、选择节点并填写预期公网出口 IP，然后点「多源下载对照」中的「开始对照」。无需启动持续测试。默认只跑一轮，可勾选反序复测。网页关闭后需保持 Web 服务运行。也可从 net-tool 目录单独执行，省略 `--rounds 2` 即单轮。多个节点用 `--node` 选择，中转场景用 `--expected-ip` 指定公网出口。

```sh
.venv/bin/python -m clash_health.multisource local/node.yaml --rounds 2
```

- 复用本机隔离核心和严格 HTTPS 传输，每轮开始前核验出口。Vultr 东京、OVHcloud 新加坡、Cloudflare 依次使用独立单连接，间隔 5 秒。Cloudflare 的实际接入地点取决于路由。固定目标，不跟随重定向。前两个源校验 Range 和总长度。每次最多读取 2 MiB 正文或 3 秒，单轮最多 6 MiB，两轮最多 12 MiB，协议开销、在途数据及重传另计。独立计量，不占用或改写长期监控的任务预算。
- 只在当前工作区的长期监控本轮成功结束至少 15 秒后开始，并给下轮预留至少 45 秒。时间不足、当轮有异常或已触发监控延迟保护时跳过。空闲探针超过 300 ms、负载探针失败、单次超过 700 ms 或连续两次超过 400 ms 会停止后续下载。可随时按「停止对照」或在命令行按 Ctrl+C。请避免同时运行其他测速或大流量业务。
- 报告写入 `../net-tool-reports/multisource/<任务编号>/result.json`，不含节点配置或出口 IP。时间按北京时间。有效速率含建连和首字节等待，正文速率从响应头结束起算。限时样本记录实收字节及结束原因，失败样本不计入中位数。空闲和负载延迟来自独立的复用 HTTPS 小请求。多源同时变慢可提示共用链路问题，仍需结合分段测量定位。来源的区域、CDN 选路、缓存和时段也会影响结果。

![多源对照结果示例](previews/web-result-preview.png)

## 长期监控与日报

在首页读取 YAML，选择节点，填写预期出口 IP。展开「长期监控」设定 1～168 小时和滚动 24 小时预算，再点「启动长期监控」。该模式使用自动发现的 Mihomo 和固定检测目标，不沿用短测的自定义诊断选项。网页任务可以关闭浏览器，需保留启动 Web 服务的进程。首页也能查看和停止同一个工作区内从命令行启动的任务。

在 net-tool 目录也可以单独启动监控。多个节点时用 `--node` 指定名称。默认以所选节点的 server 核验出口，中转或多出口场景需用 `--expected-ip` 指定预期公网 IP。

```sh
.venv/bin/python -m clash_health.monitor local/node.yaml --hours 24 --budget-mib 160
```

- 每 5 分钟启动隔离核心并校验出口。出口不匹配时终止任务，出口服务不可用时跳过该轮。每轮测一次节点 TCP 建连、四个固定 HTTPS 地址、两次 UDP DNS，每小时测 8 秒 WebSocket 心跳。每轮结束即清理核心。TCP 建连仅适合使用 TCP 的节点。
- 默认每两小时尝试一次东京 Vultr 单连接 HTTPS Range 下载，正文至多 2 MiB 或 3 秒。含建连的短时有效速率受测试源和链路波动影响。可指定 `--light-only` 完全跳过下载。基础探测异常或复用探针超过 500 ms 时跳过本次下载。负载探针失败、超过 1000 ms 或连续两次超过 700 ms 时取消本次及后续下载。
- 每轮保守预留 384 KiB，每次下载另预留 2 MiB。按单个任务过去 24 小时检查，预算不足会跳过下载或该轮。默认 288 轮、12 次下载至多预留 132 MiB，其中下载正文最多 24 MiB。预算用来约束探测次数和正文，实际云端计费还包含协议、重传与其他业务。新任务重新计预算。
- 按真实时间运行，休眠错过的时间段计入漏调度，唤醒后不会集中补测。关机、注销或退出进程会中断任务，历史保留。用首页「停止长期监控」、前台 Ctrl+C 或在任务目录创建空文件 `STOP` 结束，等待当前探针退出。每个工作区只允许一个长期监控任务。
- 在首页「监控历史」或 `../net-tool-reports/monitor/index.html` 查看各任务。任务目录内有趋势报告 `report.html`、按北京时间自然日分开的 `YYYY-MM-DD.html`、逐轮 `samples.csv` 和 `state.json`。报告不保存 YAML、出口 IP 或凭据。比较时按任务开始时间识别节点，HTTPS 分位数仅计算成功请求，失败、缺测和跳过分开记录。样本较少时不宜据此判断整天的稳定性。

![长期监控趋势示例](previews/monitor-preview.png)

**不同副本的报告目录相互独立。** 工具只识别同一工作区内的监控。迁移期间请从原目录查看已有任务，不要在新副本里重复启动监控或测速。停止监控需确认，切换页面不会停止采样。若由网页启动，关闭本机 Web 服务会停止该任务。

## 分流、时段和多节点对比

进入项目目录后使用虚拟环境中的 Python。以下命令均无需改变系统代理。

- `python -m clash_health.routes https://chatgpt.com https://www.apple.com` 通过已运行的本机客户端建立 TLS 隧道，按本机源地址、源端口和主机名匹配控制接口连接，只输出测试目标的规则、路径和建连耗时。实际客户端规则可能直连。可用 `--config` 指向客户端运行配置。未匹配时不推断路径。此入口独立于 Web 隔离测试。
- `python -m clash_health.compare morning.json evening.json` 按本地小时、报告和目标汇总成功次数与成功请求 P50/P95。比较相同目标、网络及设置。长时观察可在 Web 设置 1440 分钟，结束后导出 JSON。
- `python -m clash_health.compare --node local/a.yaml A 192.0.2.15 --node local/b.yaml B 198.51.100.24 --minutes 10 --out new-results` 同期启动 2–4 个独立实例，每 5 秒一轮，分别校验出口。替换示例节点名称和预期出口地址。启动与出口核验时间可能不同。仅测轻量 HTTPS，避免大流量任务互相争抢带宽。输出目录必须是新目录，原始报告含出口 IP，请妥善保管。

## 基础稳定性如何采样

默认目标为 Google、Cloudflare、Apple、Mozilla 的轻量 HTTPS 地址，含状态码和已知响应内容校验。每次客户端请求都新建 CONNECT/TLS 连接，不代表浏览器 HTTP/2 复用或同一长连接的表现。

- 每轮并行请求所有目标；最多 10 个请求。轮次按单调时钟的固定开始时间调度，轮次之间不重叠。
- 来不及执行的时间槽跳过，记录 `scheduling.missed_slots`；不会补发一串请求掩盖采样空窗。
- 记录最长轮间隔、超过配置间隔三倍的明显空窗。系统休眠、负载或超时都可能影响采样。周期 UDP 独立运行，观察结束时停止未完成的复查。
- 到达基础时长后不再开始新轮次；在途请求按原超时结束，不缩短末轮超时制造人为失败。停止操作也需要等待在途请求结束，最多受配置超时约束。
- 每次请求先保存，再检查核心存活。核心退出会停止任务，并保存已完成样本和异常记录；此时评价显示“测试异常结束”，不会用先前的好样本给出完整成功结论。
- 初始出口失败 / 不匹配不启动基础观察；周期请求失败会标记出口校验空窗并继续记录，出口不匹配立即停止。

**请求成功率不是时间可用率。** 整轮全部目标失败才计整体失败轮；部分目标失败单独显示。某站能访问不能抹掉其他站失败：评价同时使用总请求成功率和最差目标成功率。故障窗口、恢复时间都是采样估计，短于采样间隔的故障仍可能漏检。

## 直观评价：新增解释层，保留所有原始指标

页面顶部展示整体结论、观察充分程度和九项分级：访问稳定性、响应体验、下载、上传、UDP、WebSocket、持续响应、IPv6、并发访问。未测项目显示“未测试”，中断、失败、短样本均有明确提示，不会按通过计入。

下图仅为模拟数据的界面示例，不代表真实节点结果：

![节点直观评价（模拟数据）](previews/assessment-preview.png)

评价规则版本为 `1.0`，随报告保存，属于可解释的经验阈值：

| 项目 | 分级依据 |
| --- | --- |
| 观察较充分 | 测试正常结束，观察至少 600 秒、至少 60 次请求、至少 3 个不同主机且每目标至少 10 次；没有漏调度、明显轮间空窗或出口复核失败 |
| 样本稳定 | 总请求成功率 ≥ 99.5%，最差目标 ≥ 99%，且没有整轮全失败故障区间 |
| 有少量失败 | 总请求成功率 ≥ 98%，最差目标 ≥ 95%；达不到时显示失败较多 |
| 响应体验 | 成功请求 P95 ≤ 800 ms 较流畅；≤ 1500 ms 一般；≤ 3000 ms 偏慢；其余明显偏慢 |
| 下载 | 中位数 < 5 Mbps 较慢；5–<15 一般；15–<50 日常够用；≥50 较快 |
| 上传 | 中位数 < 1 Mbps 较慢；1–<3 一般；3–<10 日常够用；≥10 较快 |
| 吞吐样本条件 | 至少两次有效样本且整组完成无失败；少于 3 秒的样本标记为短样本，降低分项等级 |
| 协议专项 | 按所测组是否通过展示；周期 UDP 任一组失败会保留失败提示 |

整体结论还会考虑测试异常、提前停止、出口复核、观察充分程度、慢速传输或专项失败。比如“本次访问稳定、响应较流畅”“已有观察结果，样本仍有限”“基础访问已测，专项出现失败”。整体“访问稳定”描述基础 HTTPS，不代表所有专项通过；带宽和协议分项独立列示。

原始 P95/P99 只统计成功请求，超时继续作为失败记录。全局值混合了不同目标，比较节点时也应看相同目标的分站数据。成功样本少于 1000 次时提醒 P99 仅作粗略参考，不提供伪精确的置信区间或认证分数。

## 可选性能与协议专项

除节点端口 TCP 建连外，专项使用同一隔离代理，不进入基础成功率和基础耗时分位。大流量、长连接、并发专项放在基础计时前，避免与基础结果混算；UDP 可在观察期间周期复查，并将产生的采样延迟如实记录。

| 专项 | 新实现 / 默认值 | 边界 |
| --- | --- | --- |
| 节点 TCP 建连 | 向已核验节点的公网 IPv4 和端口建连 15 次，不发应用数据 | 仅适用于 TCP 节点。P50、P95、最大值、相邻成功样本绝对差中位数均以毫秒计 |
| 新建与复用连接 | 10 对 gstatic 204 请求，每对只用一个 HTTPS 隧道，第二次请求要求原连接仍然有效 | 仅 HTTP/1.1，节省值是每对耗时差的中位数。关闭连接或超时保留失败 |
| 下载负载延迟 | 每轮复用同一条已预热的 gstatic 连接，下载前 5 次、下载响应体传输中连续采样、结束 0.6 秒后再测 3 次 | 仅收录完全落在下载窗口内的请求，跨边界值单列。每轮至少 3 个负载样本才计入；增量取各有效轮中位差的中位数。单连接无法保证达到带宽上限 |
| 下载 | 3 次，每次至多 32 MiB，响应体读取至多 10 秒；展示每次、最小、中位数、最大速率 | 单连接有界传输，不代表持续或峰值带宽；先到流量上限会产生短样本 |
| 上传 | 3 次，每次 4 MiB 合成字节，完整发送并取得成功 HTTP 响应才算成功 | 不上传用户文件；不是长时上传或最大上行带宽 |
| UDP | 初始 10 次 SOCKS5 UDP DNS 查询，之后每组结束 60 秒后再复查最多 3 次 | 展示查询失败率、RTT 中位数和 P95，不声称通用 UDP 丢包率或游戏抖动 |
| WebSocket | 同一 WSS 连接持续心跳和 echo，默认观察 30 秒 | 能发现观察期间断线，不代表数小时或任意 WebSocket 应用 |
| 持续响应 | 按持续连接设置测试 5–10 秒，httpbin 限制最长 10 秒；WebSocket 仍按原时长运行，校验收到的数据片段及接收跨度 | 是所选 HTTP 流式目标的观测，不代表所有 SSE / 视频协议 |
| IPv6 | IPv6-only 目标的公网 IPv6 返回值 | 不和预期 IPv6 精确比较，不是系统 IPv6 泄漏检测 |
| 并发访问 | 默认并发 4 个连接，共 20 次轻量请求，展示成功率及 P95 | 有界小请求批次，不是最大并发容量或满带宽时延迟 |

多次下载与下载负载延迟各自按重复次数及下载上限执行。默认每项至多 96 MiB，两项合计 192 MiB，上传至多 12 MiB（只对勾选项目产生流量，协议开销另计）。上传/下载重复次数 2–5；下载上限 1–128 MiB；读取时间 3–30 秒；上传 1–32 MiB；连接观察 5–120 秒；初始 UDP 3–30 次；复查间隔 30–3600 秒；并发 2–8。配置上限越大，耗时和流量可能越大。

上传 / 下载单样本总传输期限为基础请求超时加读取时长上限；因此慢握手、慢上传也会超时。速率使用成功有效载荷除以完整样本耗时，包含连接、TLS、服务端等待，未剔除慢启动。报告 `bytes_total` 只累计成功样本字节，失败的部分传输和协议开销不在此数内。Mbps ÷ 8 约为 MB/s。

吞吐端点来自 [Cloudflare 官方测速组件](https://github.com/cloudflare/speedtest) 的下载 GET `/__down` 与上传 POST `/__up` 接口。公共服务限流、故障或协议变化都可能导致失败，HTTP 错误会保留状态码，请留意限流或拒绝访问。

## 报告口径与兼容

JSON 的 `meta.schema_version` 为 `2`，记录平台、架构、Python / 核心版本（能获取时）、测试设置与实际观察时间。

- `results`、`summary`、`per_target`、`rounds`、`path`、`content_checks`、`diagnostics` 保留。
- `request_metrics`：逐请求的成功率、失败 / 超时计数、成功请求耗时等；`not_successful_within_1500ms` 为“失败或成功但超过 1.5 秒”的请求数。
- `round_metrics`：整轮全部失败的故障指标，及每轮成功请求平均耗时的分位。
- `stability`：保留整体故障字段，`avg_ms` / `p50_ms` / `p95_ms` / `p99_ms` 统一为逐次成功请求，与页面顶部一致；旧版本的轮均值分位改从 `round_metrics` 读取。
- `assessment`：直观结论、分项、证据、规则版本及具体阈值；新增而不替代原始指标。
- `scheduling`：调度方式、漏调度、长间隔；`runtime_events`：异常记录。
- CSV 保留原有记录类型，并新增 `assessment`、`metrics`、`runtime_event` 行；复杂对象以 JSON 字段存储。专项结果包含每次上传 / 下载样本和阶段标记。

阶段计时仍为 `proxy_connect`、`tls`、`response_headers`、`response_body`。目标 DNS 与远端建连由 Mihomo 执行，可能延续至 TLS 阶段，无法单独拆分；响应头阶段也不等于独立的网络首字节时间。

## 节点格式与安全边界

YAML 必须提供 `proxies`，支持 VLESS、VMess、SS、Trojan、Hysteria2、TUIC、SOCKS5、HTTP。当前要求所有节点的 `server` 是公网 IPv4；不接受服务器域名、IPv6、YAML 别名或重复键，不直接解析订阅链接。使用代理提供器的配置需先导出具体节点。

参考 [node.example.yaml](node.example.yaml)，复制到 `local/node.yaml` 后填写自己的配置。示例中的保留地址无法通过公网地址校验，这是预期行为。

示例中的地址、UUID 和协议字段需换为自己的真实参数。程序仅复制支持的节点字段，忽略原规则、代理组、TUN、订阅，禁止链式代理配置。服务只监听 `127.0.0.1`，不修改原 YAML、系统代理或当前 Clash 的配置；临时配置限制权限，测试结束清理进程与凭据。

报告不保存原 YAML、UUID、密码、Reality 公钥或自定义预期文本。上传使用合成字节，不上传配置或个人文件。现有系统级 TUN / VPN 仍可能影响核心的底层路由，本工具不自动修改系统路由，也未实现排除额外上游的证明；出口一致只能证明该次目标看到的出口一致。

系统 DNS / WebRTC / Torrent 泄漏、ICMP 丢包与抖动、MTU、路径追踪、多地区探测、游戏体验、流媒体解锁等仍未覆盖。比较节点时尽量使用同一电脑、网络、目标、核心、配置和相近时段，结合晚高峰等不同时间重复观察。

## 兼容命令行入口

命令行用于已有的 Clash/Mihomo 实例，保留原有统计；新增直观评价和增强专项适用于 Web 隔离测试。

```bash
python -m clash_health --help
python -m clash_health test --proxy http://127.0.0.1:7890 --rounds 10 --interval 5
python -m clash_health status --controller http://127.0.0.1:9097
python -m clash_health nodes --group PROXY --controller http://127.0.0.1:9097
```

`python` 请换成当前系统虚拟环境解释器。`--config` 可指定配置；自动查找 Windows APPDATA、macOS Application Support、Linux XDG 配置目录，或通过 `CLASH_CONFIG_PATH` 指定。控制接口端口、认证 secret 需与实际配置一致；带认证的控制接口可用 `--config` 提供 secret。已有代理端口的路径由客户端规则和节点选择决定。

## 离线验证

以下使用已安装依赖的 Python，不连接真实节点：

```bash
python -m unittest discover -s tests -q
python -m compileall -q app.py clash_health tests
node --check clash_health/web/app.js
node tests/test_web_contract.js
node tests/test_web_behavior.js
```

测试使用 loopback 模拟服务器、TLS shim、模拟核心 / 系统表和合成数据；另检查当前系统中自有进程的临时监听端口。它们不证明真实 Mihomo 协议链路或公网服务在线可用。

独立目录的离线工作流为 `.github/workflows/offline-tests.yml`。在 Raymond Tools 仓库中，工作流位于仓库根目录的 `.github/workflows/net-tool.yml`，工作目录为 `net-tool/`。本地已在 macOS 验证，Windows 和 Linux 尚未进行原生验证。仓库自有代码采用 MIT 许可，第三方依赖保留各自许可。
