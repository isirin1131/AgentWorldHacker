---
name: cyberspace-mapping
description: Bootstrap and operate a personal-budget cyberspace mapping pipeline on an Agent's host machine. Initialize configuration and a SQLite world graph, collect passive CT/DNS/IP intelligence, clean and query observations, choose optional urlscan/RIPEstat/Censys/FOFA/ZoomEye lookups, schedule bounded refresh cycles, and optionally provision a Cloudflare Workers change sentinel. Use for setting up or operating network mapping infrastructure, asset discovery, mapping budgets, and watchlist changes. No active port scanning or VPS/home-network coverage filling.
---

# 网络测绘：宿主自举与持续运行

目标：让刚接入仓库的 Agent 能用可追溯的观测回答网络问题，明确未知与下一步证据需求；
以下 Python 链路是可恢复、可查询的默认实现。
免费来源提供基础覆盖，精选目标的变化触发深入理解；VPS、家宽等长期资源留给
语义测绘等高价值工作，本 skill 不做主动端口扫描或自建扫描补洞。

## Agent 应如何行动

收到“搭建/初始化测绘”请求时，直接完成已获授权范围内的初始化、诊断、一次运行和验收。
先使用宿主现有 Python；基础链路只依赖 Python 3.9+ 标准库及 SQLite 3.24+，
不需要 Docker、数据库服务器、SQLite CLI 或全局 npm 包。
若 Python 缺失，使用宿主支持的包管理器安装，遵循宿主权限规则。

1. 定位本 skill 的绝对路径，选定用户的实例目录。代码目录与实例数据目录可分离。
2. 从用户任务或已有配置确定种子域名；没有目标时先完成空库初始化，报告需要目标，
   不把示例域名当成生产目标。只查看任务所需配置，凭据只引用环境变量名。
3. 执行下方 `init`、`doctor`。已有配置保持原样，按诊断补缺；更改现有配置前先备份
   到实例根目录 `backups/`。`data_root` 相对于配置文件，不相对于调用者的工作目录。
4. 执行 `run`，检查退出码与阶段状态，再用 `query.py domains` 核对目标证据。
   节点数量只说明数据规模；回答必须遵循下方“证据解释”，不能把候选数当在线资产数。
5. 用户要求持续运行时，生成适合宿主的任务文件并安装，检查调度器状态。
   已有持续运行授权无需再次询问。没有持续运行要求时保持一次性运行。
6. 用户需要 L1 且已有 Cloudflare 条件时，按 [sentinel.md](references/sentinel.md)
   自行部署并验收。缺少账户/凭据时报告具体环境变量名，免费本地链路照常可用。

## 最短启动路径

以下变量是占位，执行前替换成宿主真实绝对路径；不要覆盖 HOME 等系统变量。

```bash
AWH_SCRIPTS=/absolute/path/to/skills/cyberspace-mapping/scripts
AWH_CONFIG=/absolute/path/to/instance/config.json
python3 "$AWH_SCRIPTS/host.py" init --config "$AWH_CONFIG" --domain example.com
python3 "$AWH_SCRIPTS/host.py" doctor --config "$AWH_CONFIG"
python3 "$AWH_SCRIPTS/host.py" run --config "$AWH_CONFIG"
python3 "$AWH_SCRIPTS/query.py" --config "$AWH_CONFIG" stats
python3 "$AWH_SCRIPTS/query.py" --config "$AWH_CONFIG" domains --domain example.com --hours 24
```

`init` 创建配置、inbox/processed 目录和 SQLite 表。重复执行不重置配置、不覆盖种子。
`doctor` 不创建配置或数据库，不联网；返回依赖、表结构、配置、目录权限、未完成批次和
可选哨兵凭据的存在状态。`base_ok: true` 表示本地条件就绪；`ok` 还包含已启用的可选阶段条件，均不代表已采集或已验证云服务。
哨兵条件不齐不会阻断本地采集；运行报告将对应阶段记为 blocked，整体返回非零。
仅拉取时只需账户、结果命名空间和 API 环境变量；驱动 URL/密钥只在需要驱动时检查。

`run` 的流程是：

```text
恢复已完成的 inbox → CT → 清洗 → DNS → 清洗 → InternetDB → 清洗
                                      可选：哨兵驱动/拉取 → 清洗
                                                       ↓
                            SQLite 世界图 + data/runs/<run-id>.json
```

自动链路只使用配置种子及其子域，默认每项 24 小时刷新；每周期最多处理 100 个域名、
100 个 IP。IP 富化取范围内近期解析结果；已尝试项目轮转，失败不会形成紧密重试。
调整 `pipeline` 的上限、刷新周期和单次阶段超时来匹配宿主容量。
完整周期耗时受目标数量影响，`stage_timeout_seconds` 是每个子进程的超时。
调度运行由 host 控制请求间隔，采集子进程关闭内部等待；直接运行采集命令时由采集器限速。
运行锁阻止同一实例重叠运行；单个来源失败会标记失败并继续可独立执行的阶段，
清洗失败则停止本周期。非零退出码必须报告，不能因部分有数据就宣称全部成功。

原始批次先写 `.pending`，关闭并同步磁盘后发布为 `.jsonl`；清洗事务同时登记文件名，
再移动到 processed/。中断恢复不重复入库，不删除原始观测。

## 证据解释

回答网络问题时，用 `domains --domain DOMAIN --hours 24` 获取根域及子域的 CT 证据和
各来源最近 DNS 结果；hours 是“近期”的判断阈值，不过滤历史候选。`has_more=true` 时使用
`--offset` 翻页，不能把当前页说成完整清单。需要原始上下文时再读目标 history。
`ct`、`dns` 均为证据数组：CT 按来源取最近记录，DNS 按来源和 resolver 分组。
`dns_status=no_observation` 表示 DNS 数组为空；多个视角不合并成单一结论，冲突需明确报告。

- **CT 是历史线索。** `ct_seen.observed_at` 是本次读取 CT 的时间，证书有效期在
  `not_before/not_after`。新采到的过期证书仍是历史线索；证书未过期也不证明服务在线。
- **DNS 是当次系统解析器的结果。** `resolved` 附带当次地址；`no_address` 表示未返回地址，
  不足以断言权威 NXDOMAIN；`temporary_error/error` 是检查失败，不能当作目标不存在。
  `filtered_addresses` 表示按配置省略的非公网地址，不等同于未解析。
- **未知保持未知。** `no_observation` 表示库里没有 DNS 结果证据，可能从未查过、旧版本未记录，
  或尝试中断；refresh_state 仅用于调度，不能证明结果。`stale` 表示最近结果已超出所选时间窗。
- **关系有历史性。** `neighbors` 保留旧解析关系；当前地址以最近 `dns_result` 为准。
  新的失败结果不能用旧成功关系代替，也不删除旧证据。默认自动富化只使用本地 dns 来源的近期最近结果，且该结果必须成功；外部视角不会覆盖本地失败。
- **IP 元数据有归属边界。** InternetDB 的采集时间不等于其底层扫描时间；共享 CDN IP 的端口、
  标签和漏洞条目不能直接归为该域名的专属服务或漏洞，也不能据此断言可利用。

最终回答包含：已观察事实及来源/时间、仍未知的部分、下一步最小取证动作（若需要）。
仅在缺口会改变当前判断时继续采集；历史候选或失败不自动触发扩大扫描。

## 运行与查询

- `host.py serve --config PATH --interval 3600`：前台循环，适合已有进程管理器托管。
- `host.py schedule --config PATH --kind launchd|systemd|windows --interval 3600`：
  生成实例内任务文件，并返回 `install_argv` / `enable_argv`。执行返回的参数数组完成安装；
  该命令自身不安装、不更改系统调度器。详情及停止方法见 [operations.md](references/operations.md)。
- `query.py history --type … --value …`：按目标读事实；`facts --predicate … --hours …`：跨目标查询。
- `query.py budget`：UTC 日预算；月预算使用 `--period YYYY-MM`。这是本地限额账，
  不是供应商实际余额，也不是 Token 自足经营账。
- 变化分析：读取 URL 的 `history`，比较最近两条同谓词事实；发现当前变化后再请求语义测绘。
  本 skill 不自动提供完整业务语义解析。

## 按问题选择渠道

先查库，明确当前判断缺哪条证据，再选择对应渠道；证据足够就停止。按需命令不进入自动循环：

| 缺口 | 渠道与命令（均接 `collect.py --config PATH`） |
|---|---|
| 历史子域名 / 当次解析 / 已有 IP 暴露资料 | 现有 CT → DNS → InternetDB 基础链路 |
| 某页面曾联系哪些服务、最终到了哪里 | `urlscan --query 'page.domain:example.com' --size 10`，选有价值的 scan_id 再 `urlscan --result UUID` |
| IP 所在路由前缀及宣告 ASN | `ripestat --ip 8.8.8.8` |
| 已知主机、证书或站点需要另一份详细证据 | `censys --type host IP`、`--type certificate SHA256`、`--type webproperty example.com:443` |
| 已知指纹需要寻找更多候选 | `fofa QUERY --size 20` 或 `zoomeye QUERY --size 20 --page 1` |

执行后 `clean.py --config PATH` 入库，使用 history/facts 查询；按需渠道不会替代 DNS/CT 证据。
urlscan 只查询已有扫描，返回 scan_ids、游标和历史范围限制，不自动提交扫描或翻页。
RIPEstat 的 ASN 是路由宣告关系，不是网站业务所有权。Censys 查询单资产，不自动扩大搜索。
FOFA/ZoomEye 将站点、IP、端口、标题、来源时间保存在同一条 service_observation；
urlscan 使用 web_observation，Censys 使用 asset_lookup，RIPEstat 使用 network_info。
旧库中独立的 IP 标题、端口不能反向拼成确定的站点关联。

凭据仅通过环境变量：`FOFA_KEY`、`ZOOMEYE_API_KEY`、`CENSYS_PAT`、`URLSCAN_API_KEY`、
`CF_API_TOKEN`、`AWH_DRIVE_KEY`。urlscan 可不带密钥，但限额更少。所有采集器仅依赖标准库。
新渠道和付费源默认请求上限为零。启用前阅读 [sources.md](references/sources.md)，
根据任务授权、账户权限和实际计费设置 `budget.<source>`；单次大小与后续分页分别受控。
本地 budget 记录请求尝试数，不代表供应商积分、余额或账单。旧 point/credit 配置会拒绝执行；
先备份并重新校准为 request。同一计费周期已有旧单位记录时，不重标旧账、不清零；
保留旧实例并新建实例，或等待下一计费周期后切换。失败请求也占用本地限额。

## 按需读取

| 文件 | 何时读取 |
|---|---|
| [operations.md](references/operations.md) | 调度安装、故障恢复、备份与验收 |
| [sentinel.md](references/sentinel.md) | Cloudflare 创建资源、部署、拉取及容量选择 |
| [protocol.md](references/protocol.md) | 修改采集协议、清洗规则或添加来源 |
| [sources.md](references/sources.md) | 选择来源、校准额度、启用付费查询 |
| `assets/config.example.json` | 配置结构；由 init 复制，无需手工建立目录 |
| `assets/targets.example.json` | 编写真实精选目标列表时参考，勿自动上传示例 |
| `scripts/test_host.py` | 修改基础设施代码后运行离线链路回归测试 |

采集仅使用公开只读 API、DNS 及精选目标的普通 HTTP GET/HEAD；不做认证绕过、漏洞利用或扫描。
报告完成状态时明确区分：本地初始化完成、真实采集完成、云端部署完成、持续调度启用。
