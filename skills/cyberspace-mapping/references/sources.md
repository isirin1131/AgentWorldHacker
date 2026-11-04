# 渠道选择与额度

官方文档核对日期：2026-11-04。账户权限、余额、价格仍须按实际账户确认。
选择标准是补充会改变判断的证据；不因为来源免费就扩大采集。
所有命令为 `python3 collect.py --config /absolute/path/config.json <子命令>`，
随后执行 clean.py，再用 query.py history/facts 读取证据。

## 本地限额与供应商账单

- CT/InternetDB 按请求尝试计数，DNS 按解析尝试计数。
- FOFA、ZoomEye、urlscan、RIPEstat、Censys 配置必须为 `unit: request`，默认 cap=0。
  每个命令只发一个请求；无隐藏重试、自动翻页或自动二次富化。失败也占用本地请求额度。
- `period` 为 day 或 month，按 UTC 计。Censys 默认 month，其余按配置。
- 请求数量不等于供应商积分数量。FOFA/ZoomEye 的真实消耗需依据当前账户套餐、
  返回条数、字段权限等校准；没有验证的换算不能称为费用上限。
- 旧 point/credit 配置必须先备份，再重新设置 request 上限。若当前周期账本已有另一单位，
  程序拒绝混记；保留旧实例新建实例，或下一周期再改。禁止清空、重标已有账本。
- 供应商 429/权限错误应停止并报告；若需要重试，按供应商等待要求另行执行，仍经过预算闸。
  本地限额不能替代供应商分钟/小时限流。

## 基础来源

- **crt.sh**：`ct example.com`，证书历史候选，预算键 crtsh。默认域间隔 5 秒。
  证书查询不承诺穷尽全部子域名；证书有效期不证明服务在线。
  [查询入口](https://crt.sh/)。
- **DNS**：`dns --domain example.com`，系统解析器的当次结果；预算键 dns。
  默认间隔 0.2 秒。状态解释见 SKILL.md，不把 EAI_NONAME 当权威 NXDOMAIN。
- **Shodan InternetDB**：`internetdb --ip 8.8.8.8`，已有 IP 暴露情报；
  默认间隔 1.2 秒。端口/漏洞属于 IP 观测，不自动属于同 IP 的每个域名。
  [官方接口](https://internetdb.shodan.io/)。

## FOFA：按指纹找候选

`fofa 'domain="example.com"' --size 20`，凭据环境变量 FOFA_KEY。
读取 ip、port、host、title；同一行保存在 service_observation 中，不拆散站点关联。
目前接口请求未索取上游时间字段，因此 source_observed_at 为 null，不能用采集时间代替。
返回 possibly_truncated；默认仅首批，不能称为完整资产清单。
账户费用与权限以 [FOFA API](https://fofa.info/api) 为准；本次未用真实账户校准扣费。

## ZoomEye：按指纹找候选

`zoomeye 'domain="example.com"' --size 20 --page 1`，环境变量 ZOOMEYE_API_KEY。
直接使用标准库调用 `POST https://api.zoomeye.ai/v2/search`，无需 SDK。
校验 code=60000、data 数组，保留 URL、域名、端口、标题和 update_time。
格式错误为失败，合法空数组才是零结果。每页 1–100 条，返回 next_page；翻页需另一次明确调用。
字段权限不足不会自动购买或升级。
[官方 API 与响应格式](https://github.com/zoomeye-ai/ZoomEye-python/blob/master/api.md)。

## urlscan：网页关系证据

- 搜索：`urlscan --query 'page.domain:example.com' --size 10`。
- 翻页：把 next_search_after 传给 `--search-after`；possibly_more=true 时不得宣称完整。
- 精查：`urlscan --result UUID`；搜索不会自动拉取所有结果详情。
- URLSCAN_API_KEY 可选；未登录额度较少，免费账户还可能受历史时间范围限制。
- 保存扫描 ID、扫描时间、页面地址、标题、IP、ASN，以及详情中的联系域名/IP/资源 URL。
  URL 去掉 query/fragment，不能据此区分同一路径不同参数的页面；以 scan_id 回溯原观测。
  不存 cookies、storage、identifiers、完整响应正文，不访问扫描结果中的目标链接。
- 只读既有扫描，不提交新扫描。联系某域名只证明该次页面加载涉及它，不证明业务归属。

[搜索接口](https://docs.urlscan.io/apis/urlscan-openapi/search/searchdatasource) ·
[结果字段](https://docs.urlscan.io/pages/result-api-reference) ·
[额度与限流](https://docs.urlscan.io/pages/api-rate-limits)。
额度按动作分别设分钟/小时/日窗口；供应商只计成功请求，本地保守计所有尝试。

## RIPEstat：网络关系

`ripestat --ip 8.8.8.8`，无需密钥。调用 network-info，保存包含该 IP 的路由前缀、
宣告 ASN 和查询时间。前缀为空/ASN 空数组是无对应路由观测，不能当作 IP 不存在。
路由数据有更新时间差，不等于本地实时探测，更不等于网站所有权。
[官方接口](https://stat-ui.stat.ripe.net/docs/data-api/api-endpoints/network-info.html)。
当前只实现 IP 网络查询，ASN 批量枚举和路由历史尚未接入。

## Censys：单资产精查

环境变量 CENSYS_PAT；支持：

```text
censys --type host 8.8.8.8
censys --type certificate <64位SHA256>
censys --type webproperty example.com:443
```

调用 Platform v3 的 host/certificate/webproperty 单资产查询，固定 v1 响应版本。
保存选定结构化元数据和来源时间，不保存原始服务 banner/HTTP 正文。
403/404 是此次查询未获得记录，不证明目标不存在。当前使用 PAT 的个人默认账户，
不自动选择付费组织或做全局搜索。

核对时官方说明：免费用户每月 100 credits，另有每天 5 次免费动作；
单实体查询和搜索每次 1 credit，批量查询按返回实体计。额度与接口权限分开判断：
免费 API 权限包括三类单资产 lookup，不等于拥有全局搜索 API。
本地只计单次请求，不模拟每日赠送抵扣；以账户实际余额为准。

[API 权限与响应示例](https://docs.censys.com/reference/get-started) ·
[当前计费规则](https://docs.censys.com/docs/platform-credits-free-starter)。
