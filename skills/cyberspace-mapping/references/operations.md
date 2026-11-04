# 宿主运行、调度与恢复

## 实例约定

代码保留在 skill 目录，实例根目录放 config.json。data_root 默认 data，始终相对
配置文件解析。所有自动任务使用 Python、host.py 和 config.json 的绝对路径。
不要将令牌、口令、Cookie 写入配置、任务文件、日志或命令行参数。

首次验收依次检查：

1. `host.py init --config PATH` 成功创建数据结构；重复 init 保持配置和已有数据。
2. `host.py doctor --config PATH` 基础检查返回 base_ok=true；ok 还要求已启用的可选阶段就绪。没有种子时会给出说明，不启动任意目标。
3. 配置 pipeline.domains 后运行 `host.py run --config PATH`，退出码为零、所有阶段成功。
4. `query.py --config PATH domains --domain TARGET` 按域名范围核对 CT 与最近 DNS 结果；
   证据含义与回答边界统一见 SKILL.md 的“证据解释”。需要追溯时再用 history/邻接查询。
5. 验证 runs/ 中的运行报告。网络失败、超时、预算耗尽不能用“空结果”掩盖。

## 持续运行

已有进程管理器时可托管 `host.py serve --config PATH --interval 3600`。
否则生成宿主任务：

```bash
python3 /ABS/scripts/host.py schedule --config /ABS/instance/config.json --kind launchd --interval 3600
```

macOS 使用 launchd，Linux 使用 systemd，Windows 使用 windows。
命令返回 JSON 中的 install_argv/enable_argv 是参数数组，使用进程 API 原样执行，
不要未经转义拼成 shell。生成文件位于 data/scheduler/；再次生成不改变已安装任务，
修改调度后需重新加载。标识由实例配置路径生成，不同实例不会共享任务名。

- macOS：执行返回的 `launchctl bootstrap gui/UID FILE`；用
  `launchctl print gui/UID/LABEL` 检查状态。停止用 `launchctl bootout gui/UID/LABEL`。
  这是用户登录会话任务，登出/关机后不运行。
- Linux：依次执行返回的 `systemctl --user link …` 和 `enable --now …timer`；用
  `systemctl --user status LABEL.timer`、`journalctl --user -u LABEL.service` 检查。
  停止用 `systemctl --user disable --now LABEL.timer`。用户管理器是否在登出后存活由
  宿主配置决定；不要默默更改系统 linger 设置。
- Windows：执行返回的 schtasks 创建命令，用 `schtasks /Query /TN LABEL /V` 检查；
  停止用 `schtasks /Change /TN LABEL /DISABLE`。任务依赖当前用户可执行环境。

先用免费链路完成调度验收。启用哨兵或付费来源后，任务进程也必须获得对应环境变量；
交互终端的环境不会自动出现在服务里。通过宿主已有凭据管理方式注入，不输出值。
宿主休眠时不保证准点采集；恢复后按刷新状态继续，不自动补跑所有错过时段。

## 故障恢复

- config 不存在：运行 init。已有旧配置：先备份，再补 pipeline 字段；init 只升级数据库表，
  不覆盖旧配置。可依据 config.example.json 添加字段，不覆盖未知现有字段。
- domains 的 ct/dns 改为按来源（DNS 还按 resolver）分组的数组；旧调用方需更新读取方式。
- 旧库没有 dns_result 时，domains 的 dns_status 显示 no_observation；不从旧解析关系或 refresh_state
  补造成功/失败结果。等待正常刷新，或在明确需要时对指定域名单次 DNS 采集并清洗。
- 非零退出码：先看 doctor 与 data/runs/ 的 stage/status/exit_code。报告刻意不保留可能
  含密钥的原始 HTTP 错误正文。按对应采集器单步重跑，仍受同一预算闸约束。
- 哨兵配置/凭据缺失：基础采集继续，哨兵相应阶段记为 blocked；整体非零。仅 pull 不要求 drive 密钥。
- 来源失败：其他独立阶段继续；失败目标等待配置刷新周期。确认需要立即重试时用 collect.py
  对该目标单次执行，再 clean.py；不要重置整个预算账或扩大目标集合。
- `.pending` 文件：可能仍有采集器写入。确认进程已停止后只检查该批次，完整 JSONL 可改名为
  唯一 `.jsonl` 后清洗；不完整文件移至实例回收目录，保留原件。不要直接删除。
- 已提交但未移动的 JSONL：重新运行 clean.py；processed_files 会防止重复入库。
- Cloudflare 拉取：云端批次保留，按账户/namespace/key 派生本地文件名；保留 processed/
  才能在后续拉取时跳过旧批次。KV 是最终一致，探测后立即拉取可能暂时看不到数据，稍后重试。
- 数据库恢复：先停止调度，保留原库及 WAL/SHM 到 backups/。使用 SQLite backup API 创建一致
  备份；不要在写入时仅复制 worldgraph.db。重建图时在新的数据目录中重新导入 processed/，
  保留原预算账和 refresh_state，避免重建后绕过限额。不要把旧批次重放到已有 facts 的库。

预算采用 UTC 周期；运行报告、观测时间也使用 UTC。节点/关系 first_seen/last_seen 使用
观测时间，不使用清洗时间。边目前仅保留首末时间，完整关系历史需从原始批次重放。
磁盘空间与 runs/、processed/、KV 存储会增长；仅在需要维护时按宿主规则移动到归档/回收区。

## 开发验证

```bash
python3 -B /ABS/scripts/test_host.py -v
```

离线模拟来源与 Cloudflare API，不查询真实目标，不读取真实凭据，不创建云资源。
测试工作区在结束时移至 OS 回收目录。此测试不证明真实网络可达、Cloudflare 权限有效，
也不替代实际目标的一次运行和调度器状态检查。
