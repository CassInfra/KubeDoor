> **执行方式**：本文档里的 `tccli ...` 命令都通过 KubeDoor 的 `diagnostic` 工具执行——`program` 填 `tccli`，`argv` 是去掉 `tccli` 后的部分，`source` 填 `direct`；凭证由管理员在「系统管理 → AI助手 → 腾讯云凭证」里配置。完整说明见 `../SKILL.md` §一。

# 国产分布式数据库 — TDSQL / 分布式数据库 TDSQL / TDSQL-PG 版 / MariaDB / TDSQL Boundless

覆盖国产分布式数据库产品：**腾讯云TDSQL**（控制台侧的"信创总控/赤兔管理台"视角）、**分布式数据库
TDSQL**（`dcdb` 服务，用户可编程调用的分片实例）、**腾讯云TDSQL-PG版**（无独立 tccli 服务）、
**云数据库 MariaDB**（`mariadb`）。这四个在控制台中呈现为不同产品，但产品/技术底座高度重叠——
"腾讯云TDSQL"与"分布式数据库 TDSQL"实际是**同一套 TDSQL MySQL 版内核**在不同用户群体/控制台视角下的呼叫
分类（前者含大量"TDSQL原理相关"知识咨询与信创项目专属支持，后者是标准公有云控制台自助购买场景），本篇统一
按技术操作场景组织，知识咨询与标准操作分开处理。

## 决策树

```
用户诉求
├─ TDSQL 原理/架构/信创合规咨询（不涉及具体实例操作） → §1（纯知识咨询）
├─ 分片实例连接/性能/慢查询/主从延迟           → §2（只读排查在前）
├─ 备份/回档                                    → §3（回档为高风险）
├─ 扩容（新增分片/纵向扩容）/ 参数修改           → §4（中风险，扩容耗时较长）
├─ 数据迁移/同步任务异常                        → §5（多为配合 DTS 使用，见 db-migration-toolkit.md）
├─ TDSQL-PG 版安装部署/集群管理                  → §6（无独立 tccli 服务，以控制台指引为主）
└─ MariaDB 场景                                 → §7（Action 与 dcdb 高度对称，独立服务 mariadb）
```

## 0. 服务缩写与实例 ID 前缀

| 产品 | tccli 服务缩写 | 查实例列表 | 实例 ID 前缀 |
|---|---|---|---|
| 分布式数据库 TDSQL（MySQL 版，分库分表架构） | `dcdb` | `tccli dcdb DescribeDCDBInstances --region <r>` | `dcdbt-xxxxxxxx` |
| TDSQL Boundless（存算分离新架构，控制台称"关系型数据库 TDSQL"下的新技术形态） | `tdmysql` | `tccli tdmysql DescribeDBInstances --region <r>` | `tdsql3-xxxxxxxx` |
| 云数据库 MariaDB | `mariadb` | `tccli mariadb DescribeDBInstances --region <r>` | `tdsql-xxxxxxxx`（与 dcdb 同源内核，实例 ID 格式沿用 `tdsql-` 前缀） |
| 腾讯云TDSQL-PG版 | 无独立服务缩写（见 §6） | — | — |

> ⚠️ **`dcdb`（TDSQL MySQL 版）与 `tdmysql`（TDSQL Boundless）是两个独立产品/服务，Action 不通用**，
> 排障前先确认用户实例属于哪种架构（可从实例 ID 前缀或控制台产品名判断），不要把 `dcdb` 的 Action 套到
> `tdmysql` 实例上，反之亦然。"腾讯云TDSQL"/"分布式数据库 TDSQL"的用户绝大多数
> 使用的是 `dcdb`（分库分表架构，历史存量最大），`tdmysql` 占比较小，接口存在性务必现查确认。

## 1. TDSQL 原理 / 架构咨询（腾讯云TDSQL 最常见的问题类型，纯知识咨询）

"腾讯云TDSQL"分类中「咨询」里「TDSQL原理相关」占，是全部四个国产数据库产品里最大的单一
细分场景，需要与"分布式数据库 TDSQL"里的具体操作场景区分对待。

- 常见问题：分片路由原理、全局表/广播表机制、DCN（灾备同步）原理、与开源分库分表中间件的差异、
  信创国产化适配范围（CPU/OS 兼容清单）。
- 处理原则：**知识性问题严格按 SKILL.md §三只引用腾讯云文档链接**，不要用开源 MySQL 分库分表方案
  的通用知识替代产品文档中的原理说明，TDSQL 内核（TXSQL）与分片治理层是腾讯自研，细节以腾讯云文档为准。
- "赤兔管理台"、"数据库高级专家服务"为信创项目定制交付场景，
  超出本技能只读查询与标准 API 操作范围的，如实说明边界，不代下结论。
- "TDSQL-H LibraDB"是 TDSQL 的 HTAP 分析引擎组件，与 TDSQL-C 的"只读分析引擎"是不同产品线下的
  同类概念，不要混淆两者的腾讯云文档链接。

## 2. 连接 / 性能 / 慢查询 / 主从延迟（分布式数据库 TDSQL：性能/功能问题）

分布式数据库 TDSQL「性能/功能问题」：慢查询、实例cpu 100%、查询结果异常、实例连接异常、
主从延迟高、连接数打满。

### 2.1 只读排查

```bash
# 实例详情 / 分片信息
tccli dcdb DescribeDCDBInstances --region ap-guangzhou --InstanceIds '["dcdbt-xxxxxxxx"]'
tccli dcdb DescribeDCDBShards --region ap-guangzhou --InstanceId dcdbt-xxxxxxxx

# 慢查询日志
tccli dcdb DescribeDBSlowLogs --region ap-guangzhou --InstanceId dcdbt-xxxxxxxx

# 当前连接/线程（分布式产品原生支持，关系型 MySQL/PostgreSQL 无此接口）
tccli dcdb DescribeProcessList --region ap-guangzhou --InstanceId dcdbt-xxxxxxxx

# 安全组
tccli dcdb DescribeDBSecurityGroups --region ap-guangzhou --InstanceId dcdbt-xxxxxxxx
```

排查归因：
- **"查询结果异常"**（分布式产品特有的高频场景）：多为用户跨分片查询/事务未正确处理分布式事务
  语义（如跨分片 JOIN、全局唯一序列号、分布式事务隔离级别差异），需先确认是否为业务 SQL 未适配分库分表
  架构，而不是数据库返回结果错误；引导用户核对 SQL 是否涉及跨分片操作。
- **"连接数打满"**：`DescribeDCDBInstanceNodeInfo` 查看各分片节点连接数分布，判断是否某个分片单点热点。
- **CPU 100% / 慢查询**：定位思路与 MySQL 一致（见 `relational-db.md` §2），但需额外确认是否为某个分片
  数据倾斜导致单分片过载，而非整体资源不足——分布式架构下"整体 CPU 均值不高但单分片打满"是常见假象。
- **主从延迟高**：`SwitchDBInstanceHA` 可主动发起主备切换（高风险，见 §2.2），排查前先确认延迟是否集中在
  某个分片还是全部分片。

### 2.2 主备切换 — 高风险，双确认

```bash
tccli dcdb SwitchDBInstanceHA --region ap-guangzhou --InstanceId dcdbt-xxxxxxxx

# MariaDB 同名 Action
tccli mariadb SwitchDBInstanceHA --region ap-guangzhou --InstanceId <instanceId>
```

## 3. 备份与回档

分布式数据库 TDSQL「控制台流程异常」中备份/回档流程异常；「功能使用咨询」中流程相关咨询
（备份/回档/升级）。

```bash
# 备份配置 / 备份文件列表
tccli dcdb DescribeBackupConfigs --region ap-guangzhou --InstanceId dcdbt-xxxxxxxx
tccli dcdb DescribeBackupFiles --region ap-guangzhou --InstanceId dcdbt-xxxxxxxx

# 可回档时间范围（基于 binlog）
tccli dcdb DescribeDCDBBinlogTime --region ap-guangzhou --InstanceId dcdbt-xxxxxxxx
```

### 3.1 回档到临时实例 — 高风险但相对可控（不覆盖原实例）

```bash
tccli dcdb CreateTmpDCDBInstance --region ap-guangzhou --InstanceId dcdbt-xxxxxxxx \
  --RollbackTime "2026-08-16 03:00:00"

# 查询回档生成的临时实例列表
tccli dcdb DescribeDBTmpInstances --region ap-guangzhou --InstanceId dcdbt-xxxxxxxx
```

> ⚠️ `dcdb` 目前只提供"回档到临时实例"路径（`CreateTmpDCDBInstance`），**没有覆盖式原地回档 Action**，
> 这一点与 MySQL（`cdb`，同时提供两种路径）不同，是天然更安全的设计。若用户希望恢复到原实例，需要引导
> 先在临时实例核对数据，再由用户业务侧完成手工切换/导入，不要假设存在"一键覆盖原实例"的操作。

## 4. 扩容（新增分片/纵向扩容）/ 参数修改

分布式数据库 TDSQL「购买咨询」为纯咨询；「非标支持」中参数修改申请、proxy升级申请、降配申请。

```bash
# 查询参数 / 修改参数
tccli dcdb DescribeDBParameters --region ap-guangzhou --InstanceId dcdbt-xxxxxxxx
tccli dcdb ModifyDBParameters --region ap-guangzhou --InstanceId dcdbt-xxxxxxxx \
  --Params '[{"Param":"max_connections","Value":"4000"}]'

# 纵向扩容已有分片（中风险，耗时可能较长，需提前告知用户预期时长）
tccli dcdb UpgradeDCDBInstance --region ap-guangzhou --InstanceId dcdbt-xxxxxxxx \
  --UpgradeType EXPAND --ExpandShardConfig '{"ShardInstanceIds":["dcdbt-xxxxxxxx-0"],"ShardMemory":8,"ShardStorage":200}'

# 新增分片（中风险）
tccli dcdb UpgradeDCDBInstance --region ap-guangzhou --InstanceId dcdbt-xxxxxxxx \
  --UpgradeType ADD --AddShardConfig '{"ShardCount":1,"ShardMemory":8,"ShardStorage":200}'
```

- **"降配申请"/"参数修改申请"归入"非标支持"**：说明这些操作在标准控制台/API 层面存在限制条件（如降配
  需先确认当前用量、部分内核参数不允许通过标准接口修改），遇到此类需求先尝试标准 API，标准路径行不通再
  如实说明需走非标申请，不要为了满足用户诉求而绕过接口限制强行操作。
- **在线 DDL**（避免大表加索引/改字段锁表，分布式产品特有能力）：

```bash
tccli dcdb CreateOnlineDDLJob --region ap-guangzhou --InstanceId dcdbt-xxxxxxxx \
  --DbName testdb --Table test_tbl --Alter "ADD COLUMN new_col VARCHAR(32)"
tccli dcdb DescribeOnlineDDLJob --region ap-guangzhou --InstanceId dcdbt-xxxxxxxx --FlowId <flowId>
```

## 5. 数据迁移和同步（分布式数据库 TDSQL：）

「数据迁移和同步」（迁移/同步任务异常、源和目标延迟高、源和目标数据不一致）。TDSQL 的迁移/
同步任务本身通过 **数据传输服务（DTS）** 承载，`dcdb` 服务自身只提供 DCN（跨实例灾备同步）取消能力：

```bash
# 取消 TDSQL 到灾备实例的 DCN 同步（高风险，取消后灾备关系断开）
tccli dcdb CancelDcnJob --region ap-guangzhou --InstanceId dcdbt-xxxxxxxx

# 查询 DCN 灾备详情
tccli dcdb DescribeDcnDetail --region ap-guangzhou --InstanceId dcdbt-xxxxxxxx
```

迁移/同步任务本身的排障（任务状态、延迟、一致性校验）见 `db-migration-toolkit.md`，源/目标为 TDSQL 时
在 `dts` 服务的 `SrcDatabaseType`/`DstDatabaseType` 枚举中对应 `tdsqlmysql`。

## 6. TDSQL-PG 版（安装部署 + 集群管理，无独立 tccli 服务）

「安装部署类问题」是该产品单一最大分类，「集群管理」（其他、健康检查、集群停止与启动）。

> ⚠️ 已按 `references/refs.md` §7 核实：TDSQL-PG 版（产品文档 `/document/product/1129`）**未检索到
> 独立可调用的 tccli 服务缩写**，本技能不能通过 tccli 代用户操作该产品实例。

处理原则：
- **安装部署类问题**（占比最高）：多为私有化部署/信创交付场景下的环境搭建、依赖组件安装问题，
  超出公有云标准 API 覆盖范围，需由私有化环境的运维方处理，不要凭 PostgreSQL
  通用知识代为诊断部署环境问题（TDSQL-PG 版的分布式路由层、协调节点部署方式是腾讯自研，非标准 PG）。
- **集群管理"其他"**：需先向用户确认具体诉求再判断是否为控制台可自助操作的场景，若用户描述的
  是控制台上的按钮操作，引导按控制台指引处理；涉及集群启停等状态变更，因无 API 层校验与二次确认机制，
  更需要提醒用户操作前评估业务影响。
- **健康检查**：多为用户想了解集群健康状态指标含义，按腾讯云文档解释监控指标口径。
- 不要臆造 `tdpg`/`tdsqlpg` 等服务缩写去尝试调用，如需最新进展请重新按 `references/refs.md` 第 1
  步核实 `services.md` 是否已新增该服务。

## 7. MariaDB（Action 与 dcdb 高度对称，服务缩写 `mariadb`）

MariaDB「控制台流程异常」（控制台展示异常、配置/版本变更流程异常、发货流程异常）；
「性能/功能问题」（慢查询、实例cpu 100%、查询结果异常、主从延迟高）；
「功能使用咨询」（产品兼容性/使用咨询）。

```bash
# 实例列表 / 详情
tccli mariadb DescribeDBInstances --region ap-guangzhou --InstanceIds '["<instanceId>"]'
tccli mariadb DescribeDBInstanceDetail --region ap-guangzhou --InstanceId <instanceId>

# 慢查询 / 参数 / 备份
tccli mariadb DescribeDBSlowLogs --region ap-guangzhou --InstanceId <instanceId>
tccli mariadb DescribeDBParameters --region ap-guangzhou --InstanceId <instanceId>
tccli mariadb DescribeBackupFiles --region ap-guangzhou --InstanceId <instanceId>

# 重启（MariaDB 独有于 dcdb 的便捷 Action，dcdb 无对应重启接口，只能靠主备切换间接达到效果）
tccli mariadb RestartDBInstances --region ap-guangzhou --InstanceIds '["<instanceId>"]'

# 扩容（纵向变配，MariaDB 是单实例扩容，不同于 dcdb 的分片级扩容）
tccli mariadb UpgradeDBInstance --region ap-guangzhou --InstanceId <instanceId> --Memory 8 --Storage 200

# 主备切换 — 高风险
tccli mariadb SwitchDBInstanceHA --region ap-guangzhou --InstanceId <instanceId>
```

- **"产品兼容性/使用咨询"**：用户常问 MariaDB 与 MySQL 的兼容差异、能否直接从自建 MariaDB 迁移
  上云，前者按腾讯云文档口径回答，后者引导使用 DTS（`SrcDatabaseType=mariadb`）迁移。
- **"控制台展示异常"**：先确认是否为浏览器缓存/权限问题（子账号看不到某些实例），再考虑上报控制台缺陷，
  不要直接假设是数据一致性问题。

> 涉及主备切换、扩容、回档到临时实例、取消 DCN 同步等写操作，严格按 SKILL.md §二 安全边界分级确认后再
> 执行；所有 Action 存在性与参数以 `references/refs.md` 现查结果为准，TDSQL-PG 版相关操作因无独立
> API，如实说明边界并引导控制台/文档，不代查询/代操作。
