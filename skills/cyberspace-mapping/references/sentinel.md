# 可选 L1：Cloudflare Workers 哨兵

宿主负责部署、收取观测与入库；Worker 对精选公开 HTTPS 目标做轻量变化探测。
只需 Python 标准库，无需安装 Wrangler。没有 Cloudflare 账户时，先完成本地免费链路。

## Agent 部署步骤

前提：用户已授权创建/更新该账户内的哨兵资源。已有部署授权时直接执行，缺失权限或账户
选择确实不明确时才询问。执行脚本只引用环境变量名，不查看、输出或写入密钥值。

- CF_ACCOUNT_ID：目标账户 ID，也可用 `--account-id` 或配置中的 account_id。
- CF_API_TOKEN：目标账户的 Workers Scripts Edit、Workers KV Storage Edit 权限。
- AWH_DRIVE_KEY：宿主安全凭据环境中提供的高熵密钥；以 secret_text 绑定到 Worker。
- 账户已注册 workers.dev 子域。若未完成注册，报告需要账户初始化，不擅自选择域名。

```bash
python3 /ABS/scripts/sentinel_setup.py --config /ABS/instance/config.json
```

脚本检查同名 Worker、创建或复用两个 KV namespace、上传 ES module、设置 DRIVE_KEY、
启用 workers.dev 路由并设置每 10 分钟 Cron。每创建一个资源就保存非敏感标识，
中断后使用同一配置重试。配置修改前备份到实例根目录 backups/。
首次遇到已有同名 Worker 会停止，改用新 worker_name；已由此配置管理的 Worker 可更新。
部署时不输出 API 响应正文、上传内容或凭据。worker_url 等非敏感信息保留在配置中。

然后按 assets/targets.example.json 格式创建真实目标列表，再执行：

```bash
python3 /ABS/scripts/sentinel_pull.py --config /ABS/instance/config.json --push-targets /ABS/targets.json
python3 /ABS/scripts/sentinel_pull.py --config /ABS/instance/config.json --drive 1
python3 /ABS/scripts/sentinel_pull.py --config /ABS/instance/config.json --pull
python3 /ABS/scripts/clean.py --config /ABS/instance/config.json
python3 /ABS/scripts/query.py --config /ABS/instance/config.json facts --predicate http_status --hours 2
```

KV 最终一致，上传目标或探测后可能需等待后续周期才能读到；缺数据时不要立即宣称失败或成功。
`/health` 只证明 Worker 能响应；端到端验收必须看到真实目标本次的 source/observed_at/http_status 进入本地世界图。
HEAD 和空正文响应不产生内容哈希，哈希仅作为有正文响应的附加验收项。
之后 host.py run 会自动拉取；配置 sentinel.drive_runs_per_cycle 才会额外驱动。
默认依靠云端 Cron，驱动次数为零，避免宿主频繁运行重复花费额度。

## 目标与输出

每个目标需唯一字符串 id 和 HTTPS url，方法只允许 GET/HEAD，头仅允许 Accept 和
Accept-Language。不上传认证头、Cookie 或包含凭据的 URL。
`extract` 项含 name/re，第一捕获组成为 extract:<name>；仅处理正文前 64 KiB。
Worker 不跟随重定向，记录状态码、内容类型、ETag、延迟、内容哈希和提取值。
正则保持简单，复杂语义分析交给宿主的高价值语义测绘任务。

一次调用最多探测 46 个目标，并在约 60 秒的循环时间预算后停止；单目标超时 8 秒。
只有实际完成的最后一个目标推进游标。KV 最终一致及并行触发可能导致重复探测；
它不是严格一次或精确覆盖调度器。拉取保留云端批次，本地按批次身份去重，不发送 DELETE。

## 配额与容量

以 [Workers 限额](https://developers.cloudflare.com/workers/platform/limits/) 和
[KV 限额](https://developers.cloudflare.com/kv/platform/limits/) 为准，部署时按账户核实。
2026-11 查阅：免费 Worker 100,000 请求/日，外部子请求上限 50/次，内部服务子请求单独
上限 1,000/次；KV 免费写入 1,000/日、同 key 每秒最多一次写、存储 1 GB。
代码采用保守的 46 目标上限，不把 KV 操作错误等同于只能剩下 46 个外部子请求。

每次有目标的运行写一个结果批次和一个游标，共两次 KV 写入。
每 10 分钟 Cron 每日约 144 次；额外驱动默认最多 300 次/UTC 日，预算按当天累计，
多次调用不会重置上限。这个配置合计约 888 次 KV 写，需为目标更新及账户其他用途留余量。
账户配额由其他应用共享，本地账不能代表整个账户剩余额度。

理论最高 `(144+300)*46` 次探测/日不等于实测吞吐；慢目标、CPU、最终一致性会降低覆盖。
驱动请求使用串行且留间隔，不用多个宿主同时驱动同一 Worker。
云端 Cron 不经过宿主预算闸。停止云端探测需暂停该 Worker 的 Cron，仅停宿主任务无效。

本版本保留所有云端批次以符合不删除约束，存储和每次拉取的列表页数会增长。
需要维护时先完整归档并规划迁移，不能无限运行后仍宣称容量无成本。

部署 API 依据：
[上传 Worker](https://developers.cloudflare.com/api/resources/workers/subresources/scripts/methods/update/)、
[设置 Cron](https://developers.cloudflare.com/api/resources/workers/subresources/scripts/subresources/schedules/methods/update/)、
[启用子域](https://developers.cloudflare.com/api/resources/workers/subresources/scripts/subresources/subdomain/methods/create/)。
