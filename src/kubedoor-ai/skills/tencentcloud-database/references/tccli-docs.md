# tccli 使用文档（速查 + 现查机制）

本文件基于腾讯云文档《使用 TCCLI》（云 API 产品，文档中心：`https://cloud.tencent.com/document/product/1278/46705`）整理，作为本技能执行 tccli 操作的基础参考。

腾讯云文档入口：
- TCCLI 快速开始：https://cloud.tencent.com/document/product/1278/46705
- TCCLI 产品总览：https://cloud.tencent.com/document/product/1278
- 凭证管理：https://cloud.tencent.com/document/product/440/96291

## 一、在 KubeDoor 里怎么执行 tccli

`tccli` 已经安装在 kubedoor-ai 镜像里，凭证由管理员统一配置。**不要安装、升级或配置 tccli**，也不要执行 `tccli configure`、`tccli configure list`，更不要使用 `--secretId` / `--secretKey` / `--profile` / `--endpoint`（这些参数会被工具拒绝，凭证只走平台注入的环境变量）。

所有命令都通过 KubeDoor 的 `diagnostic` 工具执行，写法固定：

```json
{
  "operation": "diagnostic",
  "arguments": {
    "program": "tccli",
    "argv": ["cdb", "DescribeDBInstances", "--region", "ap-guangzhou"]
  },
  "source": "direct"
}
```

- `argv` 是**去掉 `tccli` 之后**的参数：`["<服务缩写>", "<Action>", "--参数名", "值", ...]`。
- 管理员配置的「默认地域」会通过 `TENCENTCLOUD_REGION` 注入：命令没带 `--region` 时 tccli 用它；用户明确指定地域时，在 `argv` 里显式带 `--region`。
- 不要写 shell 管道、重定向、`bash -c`、环境变量或引号；一次调用只跑一条 tccli 命令。需要筛字段时用 tccli 的 `--filter`，或在返回的 JSON 上自己阅读。
- 腾讯云在「权限与审批」里是单独一组、两行权限：只读查询对应 `tencentcloud.read`（默认只读 / 读写 / 管理员都允许，不审批），变更对应 `tencentcloud.write`（默认只有管理员，要审批）。只读 Action（`Describe` / `Inquiry` / `Get` / `List` / `Query` / `Check` / `Fetch` / `Search` / `Preview` 开头）直接执行；`Create` / `Modify` / `Delete` / `Start` / `Stop` / `Restart` / `Scale` / `Upgrade` / `Reset` / `Switch` / `Isolate` / `Offline` 等变更会走平台审批，用户批准后才执行。
- 只开放数据库相关服务（以及查安全组的 `vpc`）：`cdb`、`postgres`、`cynosdb`、`tdcpg`、`mongodb`、`sqlserver`、`dcdb`、`mariadb`、`tdmysql`、`redis`、`keewidb`、`memcached`、`ctsdb`、`tcaplusdb`、`vdb`、`dbdc`、`dts`、`dbbrain`、`dbs`、`tdai`、`vpc`（`sts` 只用于管理员「测试连接」，不开放给模型）。其他服务会被拒绝。

## 二、常见运行时报错

| 报错 | 原因 | 处理 |
|------|------|------|
| `CREDENTIALS_MISSING` | 管理员没有开启腾讯云凭证 | 请管理员在「系统管理 → AI助手 → 腾讯云凭证」里填写 SecretId / SecretKey 并开启 |
| `[TencentCloudSDKException] code:ClientNetworkError message:Invalid URL 'https://': No host supplied requestId:None` | 镜像里的 tccli 配置异常，endpoint 被置空 | 记录现象并联系管理员升级 kubedoor-ai 镜像；不要尝试改配置 |
| `ClientNetworkError` 且 `requestId` 非 None | 请求已到达腾讯云，属真实网络 / 链路问题 | 检查 kubedoor-ai 容器出网、DNS、代理 |
| `AuthFailure.SignatureExpire` / `InvalidSecretId` / `AuthFailure.SecretIdNotFound` | SecretId / SecretKey 无效或已禁用 | 请管理员在「腾讯云凭证」里更新；不要向用户索要密钥 |
| `UnauthorizedOperation` / `AuthFailure.UnauthorizedOperation` | 凭证有效但账号 / 子用户没有该接口权限 | 如实说明缺少 CAM 权限，建议管理员给对应产品的只读或运维策略 |
| `InvalidParameterValue` / `MissingParameter` | 参数拼写或结构错误 | 先用 `references/refs.md` 的方法现查 Action 参数，不要猜 |
| `InstanceNotFound` / `ResourceNotFound.InstanceNotFoundError` | 实例 ID 输入错误、跨地域 / 跨账号查询，或实例已销毁 | 用 `Describe*Instances` 先按账号 / 地域核实实例是否存在 |
| `RequestLimitExceeded` | 触发腾讯云 API 限频 | 串行调用或加间隔，单次查询时间跨度不要太大 |

**关键判读**：`requestId:None` 表示请求**从未发出**，一定是本地配置 / 参数问题，不要往用户数据库或资源方向排查。报错前 tccli 可能顺带打印一段 `usage ...` 帮助文本，那是异常兜底输出，属噪声，真正的信息在最后一行 `[TencentCloudSDKException]`。

## 三、基本调用结构

```text
tccli <产品缩写> <Action> [--参数名 值 ...]
```

在 KubeDoor 里对应：

```json
{"operation": "diagnostic", "arguments": {"program": "tccli", "argv": ["<产品缩写>", "<Action>", "--参数名", "值"]}, "source": "direct"}
```

产品缩写见本文 §六，或用 `references/refs.md` §1 现查 `services.md`。

## 四、信息库检索（现查 Action / 参数）

腾讯云提供可通过 HTTP 访问的 API 文档缓存（`cloudcache.tencentcs.com`），用 `curl` 检索服务缩写、最佳实践、Action 参数、数据结构。**完整的五步检索方法与示例见 `references/refs.md`**，本文件不再重复。

在 KubeDoor 里 `curl` 同样通过 `diagnostic` 工具执行：

```json
{"operation": "diagnostic", "arguments": {"program": "curl", "argv": ["-s", "https://cloudcache.tencentcs.com/capi/refs/services.md"]}, "source": "direct"}
```

一次调用只跑一个程序，没有 shell 管道：先取回文本，再自己在返回内容里筛选（或用 `rg` 的 `stdin` 参数把 curl 输出传进去）。不要试图执行 `bash`、`grep` 管道或写本地文件。

### 4.1 `--help` 看不到参数时的兜底

部分 Action 执行 `tccli <svc> <Action> --help` 只打印通用选项、不列出请求参数。此时不要凭印象猜参数，优先用 `references/refs.md` §4 的 cloudcache 接口文档检索。仍然不够时说明当前无法确认参数，请用户提供腾讯云文档链接或控制台截图，不要编造。

## 五、常用调用参数 / 选项

| 选项 | 说明 |
|------|------|
| `--region` | 地域；不填时用管理员配置的默认地域（`TENCENTCLOUD_REGION`，默认 `ap-guangzhou`），用户明确指定地域时显式带上 |
| `--output` | 输出格式：`json` / `table` / `text`，默认 JSON |
| `--filter` | 用 JMESPath 表达式筛选输出，例如 `--filter "Items[].Status"` |
| `--language` | 返回语言 |
| `--timeout` | 单次请求超时 |
| `--cli-unfold-argument` | 展开聚合参数为扁平形式 |
| `--warning` | 显示命令告警 |

以下 tccli 通用参数**不允许使用**（工具会拒绝）：`--secretId`、`--secretKey`、`--token`、`--role-arn`、`--role-session-name`、`--use-cvm-role`、`--endpoint`、`--profile`、`--version`、`--https-proxy`、`--cli-input-json`、`--generate-cli-skeleton`、`--waiter`。凭证由平台注入，接入点用镜像默认值。

## 六、输出格式与结果处理

- `output` 可设 `json` / `table` / `text`；默认 JSON。
- 用 `--filter` 提取字段（JMESPath），例如只取实例状态：`--filter "Items[].Status"`。
- 典型返回结构：`RequestId`、`TotalCount`、`Items` / `InstanceSet` 等业务字段（各服务命名不完全一致，需现查）。
- 返回内容可能很大：先用 `--Limit` / `--Filters` / `--filter` 收窄，再按需查详情；不要一次拉全量实例列表。
- IM 渠道输出含下划线的字段需用代码块包裹，避免 Markdown 渲染破坏（见 SKILL.md §六）。

## 七、腾讯云 API 效率约束

腾讯云 API 默认限频约 **10 次/秒**（部分接口更低），批量操作时串行调用或加间隔，避免触发 `RequestLimitExceeded`。数据库类接口（如慢日志、监控类查询）单次查询时间跨度过大易超时，建议按 1 小时粒度分段查询。

## 八、本技能常用服务缩写对照表

已通过 `https://cloudcache.tencentcs.com/capi/refs/services.md` 逐一核实存在。

| 缩写 | 产品 | 典型用途 |
|------|------|----------|
| `cdb` | 云数据库 MySQL | 实例生命周期、备份 / 回档、参数、慢查询、账号 / 权限、外网访问 |
| `postgres` | 云数据库 PostgreSQL | 实例管理、只读组、备份、参数模板、慢查询分析 |
| `cynosdb` | TDSQL-C MySQL 版 | 集群 / 实例管理、备份保险箱、参数、只读分析引擎、Serverless |
| `tdcpg` | TDSQL-C PostgreSQL 版 | 集群创建 / 修改 / 删除 / 管理 |
| `mongodb` | 云数据库 MongoDB | 实例管理、备份、参数、安全组、灾备 / 只读实例 |
| `sqlserver` | 云数据库 SQL Server | 实例管理、只读组、备份与恢复、参数模板 |
| `dcdb` | TDSQL MySQL 版（分布式数据库 TDSQL） | 分片实例管理、账号权限、备份、参数、DCN 灾备、在线 DDL |
| `mariadb` | 云数据库 MariaDB | 售卖地域 / 可用区查询、参数查看 |
| `tdmysql` | TDSQL Boundless（新技术形态 / 存算分离架构） | 实例生命周期、参数、SSL、扩缩容 |
| `redis` | 云数据库 Redis（分布式缓存） | 实例管理、备份恢复、参数配置、安全组、慢查询 |
| `keewidb` | 云数据库 KeeWiDB | 实例管理、备份、参数、连接配置 |
| `memcached` | 云数据库 Memcached | 实例列表等基础查询 |
| `ctsdb` | 时序数据库 CTSDB | 实例相关操作（3.0 版本 API） |
| `tcaplusdb` | 游戏数据库 TcaplusDB | 表格组、集群操作 |
| `vdb` | 向量数据库 | 实例创建 / 查询 / 变配 / 安全组 |
| `dbdc` | 云数据库独享集群 | 独享集群 / DB Custom 集群与节点管理 |
| `dts` | 数据传输服务（含迁移 / 同步 / 订阅，DBbridge 为其私有化部署形态） | 迁移任务、同步任务、数据订阅、一致性校验 |
| `dbbrain` | 数据库智能管家 DBbrain | 慢日志分析、健康报告、异常诊断（覆盖 mysql / cynosdb / tdstore 等 `Product` 类型） |
| `dbs` | 数据库备份服务 | 备份计划、连通性检测、预校验 |
| `tdai` | 腾讯云数据库 AI 服务 | 智能体（Agent）实例、值守任务、Memory 管控 |
| `vpc` | 私有网络 | 查安全组规则（`DescribeSecurityGroupPolicies`），数据库白名单排障常用 |
| `sts` | 安全凭证服务 | 仅用于管理员「测试连接」时验证密钥 |

> `dmc`（数据库管理）、`TDSQL PostgreSQL 版`、`数据库专家服务`、`数据库迁移服务 DBbridge` 在
> `cloudcache.tencentcs.com/capi/refs/services.md` 中未检索到独立可调用的 tccli 服务缩写，详见
> `references/refs.md` §7 的核实记录，不要臆造缩写或 Action，涉及这些场景以控制台操作为主，
> 知识性问题按 SKILL.md §三 只给腾讯云文档链接。

腾讯云文档：https://cloud.tencent.com/document/product/1278/46705
