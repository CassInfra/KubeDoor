> **执行方式**：本文档里的 `tccli ...` 命令都通过 KubeDoor 的 `diagnostic` 工具执行——`program` 填 `tccli`，`argv` 是去掉 `tccli` 后的部分，`source` 填 `direct`；凭证由管理员在「系统管理 → AI助手 → 腾讯云凭证」里配置。完整说明见 `../SKILL.md` §一。

# NoSQL / 分布式缓存 — Redis / MongoDB / 向量数据库 / KeeWiDB / CTSDB / TcaplusDB

覆盖 NoSQL 数据库产品：腾讯云分布式缓存数据库 Redis（`redis`，本类最大）、云数据库 MongoDB
（`mongodb`）、向量数据库（`vdb`）、云数据库 KeeWiDB（`keewidb`）、时序数据库 CTSDB
（`ctsdb`）、游戏数据库 TcaplusDB（`tcaplusdb`）、云数据库 Memcached（`memcached`）。
Redis/MongoDB/KeeWiDB 排障场景高度相似（连接/性能/备份/参数/扩缩容），向量数据库以使用咨询为主（新兴产品，
无历史积累的成熟运维模式），CTSDB/TcaplusDB/Memcached 相对低频、API 也简单，合并放在本篇末尾。

## 决策树

```
用户诉求
├─ 连不上 / 外网访问 / 安全组                 → §1
├─ 性能问题（CPU高/慢查询/大key热key/带宽）    → §2
├─ 主从延迟 / 切换 / 实例故障                  → §3
├─ 备份 / 回档                                → §4（回档为高风险）
├─ 参数修改 / 命令开通                         → §5
├─ 扩缩容 / 规格变配                          → §6
├─ 向量数据库使用咨询                          → §7（新产品，多为纯知识咨询）
└─ KeeWiDB / CTSDB / TcaplusDB / Memcached     → §8
```

## 0. 服务缩写与只读起手式

| 产品 | tccli 服务缩写 | 查实例列表 | 实例 ID 前缀 |
|---|---|---|---|
| 分布式缓存 Redis | `redis` | `tccli redis DescribeInstances --region <r>` | `crs-xxxxxxxx` |
| MongoDB | `mongodb` | `tccli mongodb DescribeDBInstances --region <r>` | `cmgo-xxxxxxxx` |
| 向量数据库 | `vdb` | `tccli vdb DescribeInstances --region <r>` | 现查 `DescribeInstances` 返回结构确认 |
| KeeWiDB | `keewidb` | `tccli keewidb DescribeInstances --region <r>` | 现查确认 |
| CTSDB | `ctsdb` | `tccli ctsdb DescribeClusters --region <r>` | `ctsdbi-xxxxxxxx` |
| TcaplusDB | `tcaplusdb` | `tccli tcaplusdb DescribeClusters --region <r>` | 现查确认 |
| Memcached | `memcached` | `tccli memcached DescribeInstances --region <r>` | 现查确认 |

## 1. 连接失败 / 外网访问 / 安全组

Redis「连接失败或实例故障」（业务访问报错、连接失败）+「用户业务使用相关咨询」中连接登录咨询、
外网连接需求；MongoDB「连接登录问题」（其他连接问题、连接报错）。

### 1.1 只读排查

```bash
# Redis：实例状态、网络信息、安全组
tccli redis DescribeInstances --region ap-guangzhou --InstanceId crs-xxxxxxxx
tccli redis DescribeInstanceSecurityGroup --region ap-guangzhou --InstanceId crs-xxxxxxxx

# MongoDB：实例状态、安全组
tccli mongodb DescribeDBInstances --region ap-guangzhou --InstanceIds '["cmgo-xxxxxxxx"]'
tccli mongodb DescribeSecurityGroup --region ap-guangzhou --InstanceId cmgo-xxxxxxxx
```

排查顺序：
1. 实例状态是否正常（欠费隔离/任务中）；
2. 是否已开通外网访问（Redis/MongoDB 默认仅支持私有网络内访问，外网访问需显式开通并单独计费流量）；
3. 安全组/白名单是否放通来源 IP；Redis 默认端口 6379、MongoDB 默认 27017，云上支持自定义；
4. 客户端命令是否被禁用（Redis 部分高危命令默认禁用，如 `FLUSHALL`/`KEYS`，属安全策略非故障）；
5. "连接从库"（MongoDB）需确认用户使用的是只读地址还是主地址，只读地址不支持写操作是预期行为。

### 1.2 开通外网 / 安全组 — 中风险写操作

```bash
# Redis 开通外网访问
tccli redis AllocateWanAddress --region ap-guangzhou --InstanceId crs-xxxxxxxx
# Redis 关闭外网
tccli redis ReleaseWanAddress --region ap-guangzhou --InstanceId crs-xxxxxxxx

# MongoDB 开通外网访问
tccli mongodb EnableWanService --region ap-guangzhou --InstanceId cmgo-xxxxxxxx

# 安全组绑定（Redis 需额外指定 Product=redis；MongoDB/KeeWiDB/vdb 无需 Product，Action 名一致）
tccli redis AssociateSecurityGroups --region ap-guangzhou --Product redis \
  --SecurityGroupId sg-xxxxxxxx --InstanceIds '["crs-xxxxxxxx"]'
```

## 2. 性能问题（CPU 高 / 慢查询 / 大 key 热 key / 带宽）

Redis「性能问题」为最大分类（其他性能咨询、cpu100%、慢查询、带宽上限、内存/容量、
大key热key问题、接口机问题）；MongoDB「性能问题」（cpu相关、内存相关、连接数、慢查询）。

```bash
# Redis 慢查询 / 代理慢查询
tccli redis DescribeSlowLog --region ap-guangzhou --InstanceId crs-xxxxxxxx --BeginTime "2026-08-16 00:00:00" --EndTime "2026-08-17 00:00:00"
tccli redis DescribeProxySlowLog --region ap-guangzhou --InstanceId crs-xxxxxxxx --BeginTime "2026-08-16 00:00:00" --EndTime "2026-08-17 00:00:00"

# Redis 带宽/规格信息（判断是否带宽打满）
tccli redis DescribeInstanceSpecBandwidth --region ap-guangzhou --InstanceId crs-xxxxxxxx

# MongoDB 无独立慢查询 Action，性能问题以 DescribeDBInstances 查看规格 + 引导用户通过 db.currentOp()/
# 慢查询日志（Mongo 自身机制）自查，或走 dbbrain（Product=mongodb，如支持，现查确认）
```

排查归因：
- **CPU 100% / cpu 相关**：先看是否为大 key/热 key 导致单线程/单分片过载（Redis 标准架构为多线程但单个
  bigkey 操作仍会阻塞），`大key热key问题` 需指导用户拆分 key 或迁移到集群架构分散负载。
- **慢查询**：Redis 慢查询阈值默认较高（毫秒级），若用户反馈"慢"但未触发慢查询记录，多为用户侧命令本身
  是 O(n) 复杂度命令（如未加 `LIMIT`/`COUNT` 的 `KEYS`/`SORT`），指导优化命令用法而非归因平台问题。
- **带宽上限**：`DescribeInstanceSpecBandwidth` 核实当前规格带宽上限，超限需引导升配规格
  （见 §6），带宽限速是保护机制不是故障。
- **接口机问题**（Redis，代理层故障）：Redis 集群架构有独立代理（Proxy）层，代理故障与后端数据节点
  故障需分开排查，代理故障通常影响面更广（多个客户端同时报错），需升级到平台侧核实。

## 3. 主从延迟 / 切换 / 实例故障

MongoDB「实例故障」（实例切从、其他故障、历史异常分析）；MongoDB 性能问题中主从延迟；
Redis「Redis平台组件」多为代理/切换相关流程展示问题。

```bash
# MongoDB 查询节点/复制集状态（判断是否发生过自动切主）
tccli mongodb DescribeDBInstances --region ap-guangzhou --InstanceIds '["cmgo-xxxxxxxx"]'

# Redis 主动切换 VIP（跨可用区灾备场景，配合 DTS 使用，高风险写操作）
tccli redis SwitchInstanceVip --region ap-guangzhou --SrcInstanceId crs-xxxxxxxx --DstInstanceId crs-yyyyyyyy
```

- "实例切从"（MongoDB）多为复制集自动故障转移（Primary 异常触发 Secondary 自动选主），属高可用
  保护机制自动触发，需向用户说明切换原因（如原 Primary 节点资源异常/网络抖动）而非当作故障未处理。
- 主从延迟排查思路与关系型数据库一致（大写入量/资源不足/网络抖动），见 `relational-db.md` §3。
- `SwitchInstanceVip` 属高风险操作，会导致源和目标实例 VIP 互换、DTS 同步任务断开，仅在用户明确要求
  灾备切换且已知悉影响后执行。

## 4. 备份与回档

Redis「备份&回档」；MongoDB「备份」+「回档」；KeeWiDB 涉及备份的场景在咨询类问题中。

```bash
# Redis 备份列表 / 自动备份配置 / 手动备份
tccli redis DescribeInstanceBackups --region ap-guangzhou --InstanceId crs-xxxxxxxx
tccli redis DescribeAutoBackupConfig --region ap-guangzhou --InstanceId crs-xxxxxxxx
tccli redis ManualBackupInstance --region ap-guangzhou --InstanceId crs-xxxxxxxx

# MongoDB 备份列表 / 手动备份
tccli mongodb DescribeDBBackups --region ap-guangzhou --InstanceId cmgo-xxxxxxxx
tccli mongodb CreateBackupDBInstance --region ap-guangzhou --InstanceId cmgo-xxxxxxxx --BackupMethod 0
```

### 4.1 克隆恢复 — 高风险（生成新实例，不覆盖原实例，推荐路径）

```bash
# Redis：基于备份文件克隆完整新实例（还需 ZoneId/BillingMode/Period/SecurityGroupIdList/BackupId 等
# 必填参数，具体取值现查 references/refs.md，此处仅示意核心参数）
tccli redis CloneInstances --region ap-guangzhou --InstanceId crs-xxxxxxxx --GoodsNum 1 \
  --ZoneId <zoneId> --BillingMode 0 --Period 1 --SecurityGroupIdList '["sg-xxxxxxxx"]' --BackupId <backupId>
```

> ⚠️ MongoDB/Redis 均未提供"原实例覆盖式一键回档"的通用 Action（与 MySQL/TDSQL-C 不同），恢复历史数据的
> 标准路径是**先克隆出新实例，再由用户业务侧完成数据比对/切换**，风险天然低于覆盖式回档，但仍需向用户
> 确认新实例的规格与计费。若用户坚持要在原实例做覆盖式恢复，需引导用户在控制台评估，不代
> 用户执行未经核实存在的高危 Action。

- "实例长时间处于备份中"（Redis）多为大容量实例全量备份耗时较长，属正常现象，可通过
  `DescribeInstanceBackups` 查看备份任务状态判断是否仍在推进还是已卡死。

## 5. 参数修改 / 命令开通

Redis「参数修改&命令开通」（相关命令开通、参数修改、连接数调整、流量调整）。

```bash
# Redis 查询参数列表 / 修改参数
tccli redis DescribeInstanceParams --region ap-guangzhou --InstanceId crs-xxxxxxxx
tccli redis ModifyInstanceParams --region ap-guangzhou --InstanceId crs-xxxxxxxx \
  --InstanceParams '[{"Key":"timeout","Value":"300"}]'

# MongoDB 查询参数列表 / 修改参数
tccli mongodb DescribeInstanceParams --region ap-guangzhou --InstanceId cmgo-xxxxxxxx
tccli mongodb ModifyInstanceParams --region ap-guangzhou --InstanceId cmgo-xxxxxxxx \
  --InstanceParams '[{"Key":"slowOpThresholdMs","Value":"200"}]'
```

- "相关命令开通"：Redis 部分命令（如 `FLUSHALL`、`KEYS`）出于安全考虑默认在生产架构下禁用/限流，
  用户需要使用时应确认业务场景后再引导通过控制台命令管理开通，并提示风险（如 `FLUSHALL` 会清空全部数据）。
- 连接数/流量调整多与规格挂钩，规格不支持的调整需引导升配（见 §6），不是纯参数问题。

## 6. 扩缩容 / 规格变配

Redis「扩缩容」（扩缩容其他咨询、扩缩容流程异常、是否跨机迁移、资源不足）；
MongoDB「配置变更&版本升级」（配置咨询、进度确认、升级变更失败）。

```bash
# Redis 变配（每次仅能改 MemSize / RedisShardNum / RedisReplicasNum 三者之一）
tccli redis UpgradeInstance --region ap-guangzhou --InstanceId crs-xxxxxxxx --MemSize 8192

# MongoDB 变配（Memory 与 Volume 必须同时指定，二者同升同降）
tccli mongodb ModifyDBInstanceSpec --region ap-guangzhou --InstanceId cmgo-xxxxxxxx --Memory 8 --Volume 200
```

- "扩缩容流程异常"（Redis）常见原因：变配期间叠加了其他异步任务（如同时有备份任务在跑），需先
  `DescribeInstances` 确认实例当前 `Status` 是否空闲。
- "是否跨机迁移"：扩缩容可能触发底层迁移（尤其是缩容或架构变更类），会有一次连接闪断，需提前告知业务方
  确保客户端支持重连。
- MongoDB 缩容磁盘要求变更后容量 ≥ 已用容量的 1.2 倍，未达标会导致变更失败，需先确认当前用量。

## 7. 向量数据库使用咨询（新兴产品）

「使用咨询」（产品功能咨询、用户自身使用问题）+「控制台问题」，问题结构上以**产品能力
边界咨询**为主（如支持的向量维度、索引类型、与自建开源向量库的差异），性能/连接类问题占比很低，说明用户
群体还在评估/接入阶段。

```bash
tccli vdb DescribeInstances --region ap-guangzhou
tccli vdb DescribeInstanceNodes --region ap-guangzhou --InstanceId <instanceId>
tccli vdb DescribePriceCreateInstance --region ap-guangzhou   # 询价，纯咨询场景常用
```

- 知识性问题（向量维度上限、索引算法支持范围、计费方式）严格按 SKILL.md §三 只引用腾讯云文档链接，
  不要用其他厂商向量数据库的知识去类比回答，产品细节以腾讯云文档 + `references/refs.md` 现查为准。
- 变配（`ScaleUpInstance`/`ScaleOutInstance`）、销毁（`DestroyInstances`）为写操作，按标准风险分级确认。

## 8. KeeWiDB / CTSDB / TcaplusDB / Memcached（长尾产品）

### 8.1 KeeWiDB（使用咨询、功能咨询、计费相关）

KeeWiDB 是兼容 Redis 协议的大容量存储型数据库（缓存与存储分层架构），排障场景与 Redis 类似但 API 独立：

```bash
tccli keewidb DescribeInstances --region ap-guangzhou
tccli keewidb DescribeInstanceParams --region ap-guangzhou --InstanceId <instanceId>
tccli keewidb DescribeConnectionConfig --region ap-guangzhou --InstanceId <instanceId>
tccli keewidb ModifyConnectionConfig --region ap-guangzhou --InstanceId <instanceId> --Bandwidth 100
```

### 8.2 CTSDB（时序数据库，接口极简，仅 3 个只读 Action）

```bash
tccli ctsdb DescribeClusters --region ap-guangzhou
tccli ctsdb DescribeClusterDetail --region ap-guangzhou --ClusterId <clusterId>
tccli ctsdb DescribeDatabases --region ap-guangzhou --Database '{"ClusterID":"<clusterId>"}'
```

> CTSDB 目前 tccli 层几乎没有写操作 Action，绝大多数配置变更需走控制台，遇到写操作类需求先确认
> `references/refs.md` 现查是否已新增 Action，未新增则引导用户通过控制台处理。

### 8.3 TcaplusDB（游戏数据库，表格/集群为核心概念）

```bash
tccli tcaplusdb DescribeClusters --region ap-guangzhou
tccli tcaplusdb DescribeTableGroups --region ap-guangzhou --ClusterId <clusterId>
tccli tcaplusdb DescribeBackupRecords --region ap-guangzhou --ClusterId <clusterId> --TableGroupId -1 --TableName -1
```

- 删除表格（`DeleteTables`）需调用两次才彻底删除（第一次移入回收站，第二次才是永久删除），是该产品特有
  的双重保护机制，执行前需向用户说明这一行为，避免"删了怎么还在"的误解。

### 8.4 Memcached（接口仅 1 个只读查询）

```bash
tccli memcached DescribeInstances --region ap-guangzhou
```

> Memcached 只提供实例列表查询，几乎所有操作（创建、变配、销毁）均无独立 tccli Action，以控制台
> 操作指引为主，不要臆造该产品的写操作 Action。

> 涉及主动切换 VIP、变配、命令开通、覆盖式恢复的写操作，严格按 SKILL.md §二 安全边界分级确认后再执行；
> 所有 Action 存在性与参数以 `references/refs.md` 现查结果为准。
