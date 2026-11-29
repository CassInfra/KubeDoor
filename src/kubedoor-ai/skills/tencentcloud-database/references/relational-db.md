> **执行方式**：本文档里的 `tccli ...` 命令都通过 KubeDoor 的 `diagnostic` 工具执行——`program` 填 `tccli`，`argv` 是去掉 `tccli` 后的部分，`source` 填 `direct`；凭证由管理员在「系统管理 → AI助手 → 腾讯云凭证」里配置。完整说明见 `../SKILL.md` §一。

# 关系型数据库 — MySQL / PostgreSQL / TDSQL-C / SQL Server

覆盖关系型主力产品：云数据库 MySQL（`cdb`，本技能最常见的产品）、
云原生数据库 TDSQL-C MySQL 版（`cynosdb`）、云数据库 PostgreSQL（`postgres`）、
云数据库 SQL Server（`sqlserver`）。四者架构不同（MySQL/SQL Server 为主从架构，TDSQL-C 为存算分离
Serverless 架构），但排障场景高度相似：**连接/白名单、性能与慢查询、主从延迟与切换、备份与回档、参数配置、
扩缩容与只读实例**，故合并一篇，按场景分节、每节标注各产品差异。

## 决策树

```
用户诉求
├─ 连不上 / 外网内网访问异常          → §1（只读排查在前，安全组/白名单为写操作需确认）
├─ 变慢 / CPU高 / 磁盘写满 / 锁等待   → §2（只读排查，先定位再给方案）
├─ 主从延迟 / 主备切换                → §3（切换为高风险写操作）
├─ 备份 / 回档                        → §4（回档为高风险写操作，会覆盖当前数据）
├─ 参数修改                           → §5（多数中风险，个别需重启生效）
├─ 扩缩容 / 规格变配 / 版本升级        → §6（中风险，可能有短暂闪断）
├─ 只读实例 / 只读组                  → §7（创建为中风险，涉费用）
└─ 购买咨询 / 退货退款                → §8（纯咨询 + 规则判断）
```

## 0. 各产品服务缩写与只读起手式

| 产品 | tccli 服务缩写 | 查实例列表 | 查实例详情用主键字段 |
|---|---|---|---|
| 云数据库 MySQL | `cdb` | `tccli cdb DescribeDBInstances --region <r>` | `InstanceId`（如 `cdb-xxxxxxxx`） |
| TDSQL-C MySQL 版 | `cynosdb` | `tccli cynosdb DescribeClusters --region <r>` / `DescribeInstances --region <r>` | `ClusterId`（`cynosdbmysql-xxxxxxxx`）/ `InstanceId` |
| 云数据库 PostgreSQL | `postgres` | `tccli postgres DescribeDBInstances --region <r>` | `DBInstanceId`（`postgres-xxxxxxxx`） |
| 云数据库 SQL Server | `sqlserver` | `tccli sqlserver DescribeDBInstances --region <r>` | `InstanceId`（`mssql-xxxxxxxx`） |

> TDSQL-C 是集群（Cluster）+ 实例（Instance）两层结构，一个集群含一个或多个计算节点实例；MySQL/PostgreSQL/
> SQL Server 是单实例（含只读/灾备实例）结构，排查前先明确用户说的是集群 ID 还是实例 ID。

## 1. 连接失败 / 外网内网访问异常

MySQL「连接登录」（外网无法连接、账户权限、其他访问异常、内网无法连接）；
TDSQL-C「连接登录问题」（程序无法连接、外网无法连接、安全组设置、内网无法连接）；
PostgreSQL「连接登录」；SQL Server「连接问题」。

### 1.1 只读排查（先做，不要一上来就改安全组）

```bash
# MySQL：查实例状态、外网访问开关、安全组绑定
tccli cdb DescribeDBInstances --region ap-guangzhou --InstanceIds '["cdb-xxxxxxxx"]'
tccli cdb DescribeDBSecurityGroups --region ap-guangzhou --InstanceId cdb-xxxxxxxx

# TDSQL-C：查集群/实例状态与安全组
tccli cynosdb DescribeClusters --region ap-guangzhou --ClusterIds '["cynosdbmysql-xxxxxxxx"]'
tccli cynosdb DescribeDBSecurityGroups --region ap-guangzhou --InstanceId cynosdbmysql-xxxxxxxx

# PostgreSQL
tccli postgres DescribeDBInstances --region ap-guangzhou --DBInstanceIdSet '["postgres-xxxxxxxx"]'
tccli postgres DescribeDBInstanceSecurityGroups --region ap-guangzhou --DBInstanceId postgres-xxxxxxxx

# SQL Server
tccli sqlserver DescribeDBInstances --region ap-guangzhou --InstanceIdSet '["mssql-xxxxxxxx"]'
tccli sqlserver DescribeDBSecurityGroups --region ap-guangzhou --InstanceId mssql-xxxxxxxx
```

排查顺序（四个产品通用）：
1. 实例状态是否正常（非欠费隔离/任务执行中）；
2. 是否已开启外网访问（默认关闭，需显式 `OpenWanService` 类接口开启）；
3. 安全组规则是否放通客户端 IP 与对应端口（MySQL 默认 3306、PostgreSQL 默认 5432、SQL Server 默认 1433，
   实际端口以 `DescribeDBInstances` 返回的 `Vport`/`Port` 字段为准，云上支持自定义端口）；
4. 账号权限是否允许来源 Host 登录（`%` 通配 vs 指定 IP/网段）；
5. 用户程序侧连接串/驱动版本问题——TDSQL-C「程序无法连接」多为此类，指导用户自查连接池配置与驱动版本。

### 1.2 开通外网访问 / 修改安全组 — 写操作，中风险

```bash
# MySQL 开通外网访问（开通前实例需已完成初始化）
tccli cdb OpenWanService --region ap-guangzhou --InstanceId cdb-xxxxxxxx

# TDSQL-C 开通外网
tccli cynosdb OpenWan --region ap-guangzhou --ClusterId cynosdbmysql-xxxxxxxx

# MongoDB/Redis 等见 nosql-cache-db.md；安全组绑定/解绑（四产品均支持，Action 名基本一致）
tccli cdb AssociateSecurityGroups --region ap-guangzhou --SecurityGroupId sg-xxxxxxxx --InstanceIds '["cdb-xxxxxxxx"]'
```

- 关闭外网访问：MySQL 用 `CloseWanService`，其余产品同理有对应 `Close*`/`Release*` Action，先 `--help` 或
  查 `references/refs.md` 现查确认，不同产品命名不完全一致。
- 开通外网、修改安全组前需向用户确认："开通外网后实例将可被公网访问，请确认已配置好安全组白名单限制来源 IP"。

## 2. 性能问题（CPU 高 / 慢查询 / 锁等待 / 磁盘写满）

MySQL「性能问题」为该产品单一最大分类：cpu高、性能相关咨询、磁盘写满、主从延迟、
sql执行慢、锁等待、IOPS异常、内存高、读写异常。TDSQL-C「性能问题」；
PostgreSQL「性能问题」结构类似（cpu高、磁盘写满、sql执行慢、锁等待）。

### 2.1 只读排查

```bash
# MySQL 慢查询日志（单次查询建议不超过 1 小时窗口，避免超时）
tccli cdb DescribeSlowLogs --region ap-guangzhou --InstanceId cdb-xxxxxxxx --Limit 20

# 分布式数据库 TDSQL（dcdb）当前连接/线程（定位锁等待、异常连接来源；MySQL/PostgreSQL 无对应只读接口，
# 需指导用户通过 SHOW PROCESSLIST / pg_stat_activity 自查，或走 TAT 只读诊断）
tccli dcdb DescribeProcessList --region ap-guangzhou --InstanceId tdsql-xxxxxxxx

# PostgreSQL 慢查询聚合分析 / 明细
tccli postgres DescribeSlowQueryAnalysis --region ap-guangzhou --DBInstanceId postgres-xxxxxxxx \
  --StartTime "2026-08-16 00:00:00" --EndTime "2026-08-17 00:00:00"
tccli postgres DescribeSlowQueryList --region ap-guangzhou --DBInstanceId postgres-xxxxxxxx \
  --StartTime "2026-08-16 00:00:00" --EndTime "2026-08-17 00:00:00"

# TDSQL-C 只读分析引擎慢 SQL（如用户使用了只读分析引擎）
tccli cynosdb DescribeLibraDBSlowLogs --region ap-guangzhou --ClusterId cynosdbmysql-xxxxxxxx

# 数据库智能管家 DBbrain：健康报告 + 慢日志统计（可跨产品，Product 参数区分 mysql/cynosdb/tdstore 等）
tccli dbbrain DescribeSlowLogTimeSeriesStats --region ap-guangzhou --InstanceId cdb-xxxxxxxx \
  --Product mysql --StartTime "2026-08-16 00:00:00" --EndTime "2026-08-17 00:00:00"
```

排查归因：
- **CPU 高 / IOPS 异常**：先看是否有全表扫描的慢 SQL、是否连接数突增，区分"业务量增长需要升配"还是
  "个别 SQL 缺索引/未走索引"；后者指导用户加索引，不建议无脑升配。
- **磁盘写满**（MySQL，高频故障类场景）：日志类文件（binlog/慢日志）堆积或业务数据量增长，
  `DescribeBackupOverview`/`DescribeDataBackupOverview` 查看备份占用容量，区分是数据盘还是备份空间占满；
  数据盘写满会导致实例只读甚至异常，需要**引导用户尽快扩容磁盘**（见 §6），是紧急程度较高的场景。
- **锁等待**：`dcdb`（分布式数据库 TDSQL）可用 `DescribeProcessList` 查会话再经用户确认后 `KillSession`
  杀会话；MySQL（`cdb`）/PostgreSQL（`postgres`）未提供等价的只读会话查询接口，排查锁等待以指导用户
  自查业务代码事务提交逻辑、或通过 `SHOW PROCESSLIST`/`pg_stat_activity` 自查为主，本技能不代为操作。
- **主从延迟**归入 §3。

## 3. 主从延迟 / 主备切换 — 切换为高风险写操作

MySQL 主从延迟（归入性能问题分类）；MySQL「故障切换」（故障跟因分析、切换异常影响业务）。

### 3.1 只读排查

```bash
# MySQL 查询实例切换记录
tccli cdb DescribeDBSwitchRecords --region ap-guangzhou --InstanceId cdb-xxxxxxxx

# PostgreSQL HA 配置查询（同步/异步复制条件）
tccli postgres DescribeDBInstanceHAConfig --region ap-guangzhou --DBInstanceId postgres-xxxxxxxx
```

- 主从延迟常见原因：大事务/批量写入、备库资源规格不足、网络抖动。先确认延迟秒数与趋势（是否持续增大还是
  已恢复），持续增大需引导升配备库或排查大事务来源。
- 平台侧维护/版本升级触发的自动切换属计划内行为，`DescribeDBSwitchRecords` 可核实切换时间点是否与用户
  反馈的业务异常时间吻合，帮助归因是否为切换导致的短暂闪断。

### 3.2 手动主备切换 — 高风险，双确认

> ⚠️ 主动发起主备切换会造成秒级到分钟级的连接闪断，必须与用户确认业务可承受切换窗口后才执行。

```bash
# MySQL 主动切换（谨慎，需确认影响）
tccli cdb SwitchDBInstanceMasterSlave --region ap-guangzhou --InstanceId cdb-xxxxxxxx

# PostgreSQL 主备切换
tccli postgres SwitchDBInstancePrimary --region ap-guangzhou --DBInstanceId postgres-xxxxxxxx

# 分布式数据库 TDSQL（dcdb）实例级 HA 切换
tccli dcdb SwitchDBInstanceHA --region ap-guangzhou --InstanceId tdsql-xxxxxxxx
```

## 4. 备份与回档

MySQL「备份」（备份相关咨询、备份失败、备份下载）+「回档」（回档相关咨询、
回档慢、回档失败、binlog相关）；TDSQL-C「备份与回档」（咨询类问题、任务失败）；
PostgreSQL「备份与回档」；SQL Server「流程问题」中备份流程问题、回档流程问题。

### 4.1 只读查询

```bash
# MySQL 备份列表 / 备份概览
tccli cdb DescribeBackups --region ap-guangzhou --InstanceId cdb-xxxxxxxx
tccli cdb DescribeBackupOverview --region ap-guangzhou

# MySQL 可回档时间范围
tccli cdb DescribeRollbackRangeTime --region ap-guangzhou --InstanceIds '["cdb-xxxxxxxx"]'

# TDSQL-C 备份列表 / 回档时间范围
tccli cynosdb DescribeBackupList --region ap-guangzhou --ClusterId cynosdbmysql-xxxxxxxx
tccli cynosdb DescribeRollbackTimeRange --region ap-guangzhou --ClusterId cynosdbmysql-xxxxxxxx

# PostgreSQL 备份列表 / 日志备份
tccli postgres DescribeBaseBackups --region ap-guangzhou --DBInstanceId postgres-xxxxxxxx
tccli postgres DescribeLogBackups --region ap-guangzhou --DBInstanceId postgres-xxxxxxxx

# SQL Server 备份列表 / 单库备份明细
tccli sqlserver DescribeBackups --region ap-guangzhou --InstanceId mssql-xxxxxxxx
tccli sqlserver DescribeBackupFiles --region ap-guangzhou --InstanceId mssql-xxxxxxxx --BackupId xxx
```

### 4.2 手动备份 — 中风险（占用备份容量计费）

```bash
tccli cdb CreateBackup --region ap-guangzhou --InstanceId cdb-xxxxxxxx --BackupMethod physical
tccli cynosdb CreateBackup --region ap-guangzhou --ClusterId cynosdbmysql-xxxxxxxx
tccli postgres CreateBaseBackup --region ap-guangzhou --DBInstanceId postgres-xxxxxxxx
tccli sqlserver CreateBackup --region ap-guangzhou --InstanceId mssql-xxxxxxxx
```

### 4.3 回档 — 高风险写操作，双确认

> ⚠️ 回档会影响实例当前数据：MySQL `StartBatchRollback`、TDSQL-C `RollBackCluster`（原地）为**覆盖式**；
> SQL Server `RestoreInstance`/`RollbackInstance` 默认 `Type=1`（重命名方式，不覆盖原库，风险较低，
> 也可显式传 `Type=0` 覆盖）；MySQL/TDSQL-C 均支持"克隆/回档到新实例（集群）"进一步降低风险。执行前必须
> 向用户确认具体覆盖方式与"回档时间点之后写入的数据将丢失"，**优先推荐重命名或克隆到新实例/新集群**。

```bash
# MySQL：克隆到新实例并回档到指定时间/备份集（推荐，不影响源实例）
tccli cdb CreateCloneInstance --region ap-guangzhou --InstanceId cdb-xxxxxxxx \
  --SpecifiedRollbackTime "2026-08-16 03:00:00"   # 或指定 --SpecifiedBackupId <backupId>

# MySQL：直接批量回档库表（覆盖原实例，高风险，需双确认；Instances 为列表，可批量传入多个实例）
tccli cdb StartBatchRollback --region ap-guangzhou --Instances \
  '[{"InstanceId":"cdb-xxxxxxxx","Strategy":"db","RollbackTime":"2026-08-16 03:00:00","Databases":[{"DatabaseName":"testdb"}]}]'

# TDSQL-C：回档到新集群（推荐，Zone/OriginalClusterId 必填，会新建集群，不影响原集群）
tccli cynosdb RollbackToNewCluster --region ap-guangzhou --Zone ap-guangzhou-3 \
  --OriginalClusterId cynosdbmysql-xxxxxxxx --ExpectTime "2026-08-16 03:00:00"

# TDSQL-C：原地按时间点回档（覆盖原集群，高风险，RollbackStrategy 取值为 timeRollback/snapRollback）
tccli cynosdb RollBackCluster --region ap-guangzhou --ClusterId cynosdbmysql-xxxxxxxx \
  --RollbackStrategy timeRollback --ExpectTime "2026-08-16 03:00:00"

# PostgreSQL：按备份集/时间点在原实例恢复指定对象（RestoreObjects 为对象名列表，恢复后原对象重命名为
# <name>_bak_<时间戳>，不会直接覆盖，风险相对可控；BackupSetId 与 RestoreTargetTime 二选一）
tccli postgres RestoreDBInstanceObjects --region ap-guangzhou --DBInstanceId postgres-xxxxxxxx \
  --RestoreObjects '["testdb"]' --BackupSetId <backupSetId>

# SQL Server：按备份集回档（默认 Type=1 重命名恢复，不覆盖原库；显式传 0 才覆盖）
tccli sqlserver RestoreInstance --region ap-guangzhou --InstanceId mssql-xxxxxxxx --BackupId <backupId> --Type 1
# SQL Server：按时间点回档（Type 必填：0 覆盖原库，1 重命名生成）
tccli sqlserver RollbackInstance --region ap-guangzhou --InstanceId mssql-xxxxxxxx --Type 1 --Time "2026-08-16 03:00:00"
```

- "回档慢/回档失败"多为数据量过大或所选时间点存在大事务未提交，优先确认时间点选择是否合理，
  超大实例回档可能耗时数小时属正常现象，提前告知用户预期时长。
- binlog 相关问题（MySQL）常见于用户自行下载 binlog 分析或依赖 binlog 做增量同步，
  `DescribeDBLogFiles`（`dcdb`）/ `DescribeBinlogBackupOverview`（`cdb`）查看日志备份配置与保留时长。

## 5. 参数修改

MySQL「参数修改」（修改参数失败、参数咨询和调优）；TDSQL-C「参数修改」；
PostgreSQL「参数问题」。

```bash
# 查询当前参数 / 可设置参数列表
tccli cdb DescribeInstanceParams --region ap-guangzhou --InstanceId cdb-xxxxxxxx
tccli cynosdb DescribeClusterParams --region ap-guangzhou --ClusterId cynosdbmysql-xxxxxxxx
tccli postgres DescribeDBInstanceParameters --region ap-guangzhou --DBInstanceId postgres-xxxxxxxx

# 修改参数 — 中风险（部分参数修改需重启才生效，务必提前告知）
tccli cdb ModifyInstanceParam --region ap-guangzhou --InstanceIds '["cdb-xxxxxxxx"]' \
  --ParamList '[{"Name":"max_connections","CurrentValue":"2000"}]'
tccli cynosdb ModifyClusterParam --region ap-guangzhou --ClusterId cynosdbmysql-xxxxxxxx \
  --ParamList '[{"ParamName":"max_connections","CurrentValue":"2000"}]' --IsInMaintainPeriod no
tccli postgres ModifyDBInstanceParameters --region ap-guangzhou --DBInstanceId postgres-xxxxxxxx \
  --ParamList '[{"Name":"max_connections","ExpectedValue":"2000"}]'
```

- "修改参数失败"（MySQL，细分场景中最高频）常见原因：参数取值超出该规格允许范围（如 `innodb_buffer_pool_size`
  受实例内存上限约束）、参数间存在依赖冲突、实例正在执行其他异步任务导致互斥。先 `Describe*Params` 确认
  当前值与允许范围，再修改，不要盲目重试。
- 涉及重启生效的参数，`ModifyClusterParam`/`ModifyInstanceParam` 类接口通常有 `IsInMaintainPeriod`/
  `WaitSwitch` 类参数控制"立即重启"还是"维护窗口内生效"，修改前必须让用户明确选择，不能默认立即重启。

## 6. 扩缩容 / 规格变配 / 版本升级 — 中风险

MySQL「升级变更」（磁盘扩缩容、升级版本、维护切换、内存扩缩容）；
TDSQL-C「升级变更」（配置扩缩容、版本升降级）；PostgreSQL「升级变更」。

```bash
# MySQL 变配（内存/磁盘同时指定，避免系统按最小规格生效）
tccli cdb UpgradeDBInstance --region ap-guangzhou --InstanceId cdb-xxxxxxxx --Memory 8192 --Volume 200

# MySQL 升级数据库大版本
tccli cdb UpgradeDBInstanceEngineVersion --region ap-guangzhou --InstanceId cdb-xxxxxxxx --EngineVersion 8.0

# TDSQL-C 实例变配（无 ClusterId 参数，直接指定 InstanceId；Memory 单位为 GB，与 cdb 的 MB 不同）/ 内核小版本升级
tccli cynosdb UpgradeInstance --region ap-guangzhou --InstanceId cynosdbmysql-ins-xxxxxxxx \
  --Cpu 4 --Memory 8 --UpgradeType upgradeInMaintain
tccli cynosdb UpgradeClusterVersion --region ap-guangzhou --ClusterId cynosdbmysql-xxxxxxxx

# PostgreSQL 变配（Memory 单位为 GB）
tccli postgres ModifyDBInstanceSpec --region ap-guangzhou --DBInstanceId postgres-xxxxxxxx \
  --Memory 8 --Storage 200
```

- 变配/升级多数场景为"闪断级"而非长时间停服，但仍需提前告知用户可能有秒级闪断，避免在业务高峰期操作；
  "维护切换"（MySQL）特指大版本升级/架构变更后进入待切换状态，需在维护时间窗内完成切换，
  用户可用 `SwitchForUpgrade`（cdb）主动提前切换。
- "版本升级"前建议先确认目标版本是否兼容用户现有 SQL 语法/驱动，指导用户先在测试环境验证。

## 7. 只读实例 / 只读组

MySQL「只读实例」（其他只读问题、发货问题、延迟）；TDSQL-C「只读实例」/「只读分析引擎」。

```bash
# MySQL 创建只读实例（中风险，涉费用，需确认规格与计费模式）
tccli cdb CreateDBInstance --region ap-guangzhou --Zone ap-guangzhou-3 \
  --Memory 4096 --Volume 100 --InstanceRole ro --MasterInstanceId cdb-xxxxxxxx --Period 1

# PostgreSQL 创建只读实例
tccli postgres CreateReadOnlyDBInstance --region ap-guangzhou --Zone ap-guangzhou-3 \
  --MasterDBInstanceId postgres-xxxxxxxx --SpecCode <specCode> --Storage 100 --InstanceCount 1 --Period 1

# 只读组延迟剔除策略配置（MySQL；RoGroupId 从 DescribeRoGroups 获取，非实例 ID）
tccli cdb ModifyRoGroupInfo --region ap-guangzhou --RoGroupId cdbrg-xxxxxxxx \
  --RoGroupInfo '{"RoOfflineDelay":1,"RoMaxDelayTime":10,"MinRoInGroup":1}'
```

- 只读实例延迟排查方式与 §3 主从延迟一致，只读实例延迟过高会被只读组按策略自动剔除，
  这是保护机制而非故障，需向用户解释清楚。
- "发货问题"（新建只读实例长时间处于创建中）多为目标可用区资源紧张，可尝试更换可用区。

## 8. 购买咨询 / 计费 / 退货退款

MySQL「购买咨询」（如何购买咨询）+「计费问题」 +「退货/退款」（退款金额/策略咨询）。

```bash
tccli cdb DescribeCdbZoneConfig --region ap-guangzhou    # 售卖规格与可用区
tccli cynosdb DescribeInstanceSpecs --region ap-guangzhou
tccli postgres DescribeProductConfig --region ap-guangzhou
```

- 询价/选型为纯咨询，按用户业务量级建议：轻量业务选 MySQL/PostgreSQL 单实例；对弹性伸缩、跨可用区高可用
  要求高的业务可介绍 TDSQL-C Serverless 形态。
- 退货退款按退费规则判断（五天无理由退款、非标退款等），本技能不代用户争取例外规则，规则解释后引导控制台
  自助退款。

> 涉及主备切换、回档（覆盖式）、销毁实例、修改安全组放通公网等操作，严格按 SKILL.md §二 安全边界分级
> 确认后再执行；所有 Action 存在性与参数以 `references/refs.md` 现查结果为准，本文档命令均已核实
> 一次，但版本迭代后请重新核实。
