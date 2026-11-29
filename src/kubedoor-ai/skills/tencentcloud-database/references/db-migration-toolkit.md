> **执行方式**：本文档里的 `tccli ...` 命令都通过 KubeDoor 的 `diagnostic` 工具执行——`program` 填 `tccli`，`argv` 是去掉 `tccli` 后的部分，`source` 填 `direct`；凭证由管理员在「系统管理 → AI助手 → 腾讯云凭证」里配置。完整说明见 `../SKILL.md` §一。

# 数据库迁移与管理工具链 — DTS / DBbridge / DBbrain / 数据库管理 / 备份服务 / 审计服务 / AI 服务

覆盖数据库工具类产品：**数据传输服务**（`dts`，本类最大）、**数据库迁移服务 DBbridge**
（定位为 DTS 的私有化部署形态，无独立服务缩写）、**数据库智能管家 DBbrain**（`dbbrain`，
同时承载"数据库审计服务"）、**数据库管理**（未检索到独立服务缩写）、**数据库备份服务**（`dbs`）、**数据库审计服务**（实为 `dbbrain` 的审计能力子集）、**腾讯云数据库AI服务**（`tdai`）。
这几个产品是"工具/平台类"而非"数据库实例类"，排障场景围绕**任务/计划的生命周期管理**（创建、校验、启动、
监控、报错排查），与前三篇的"实例本身"排障视角不同。

## 决策树

```
用户诉求
├─ 数据迁移/同步/订阅任务创建、报错、延迟          → §1 走 dts
├─ DBbridge 相关（安装部署/集群故障/任务报错）      → §2（本质是 dts 私有化部署，无独立 API）
├─ 慢日志分析/健康报告/异常诊断（DBbrain 核心能力）  → §3 走 dbbrain
├─ TDSQL/MariaDB 数据库审计（开通/查询审计日志）    → §4 走 dbbrain 的审计 Action
├─ 数据库管理平台（跨实例管理台）咨询/报错          → §5（无独立 API，以控制台指引为主）
├─ 数据库备份服务（独立于各数据库自身备份的统一备份） → §6 走 dbs
└─ 数据库AI服务（智能体/Agent 实例管控）              → §7 走 tdai
```

## 1. 数据传输服务 DTS（本技能第二大单产品）

DTS 承载迁移（Migration）、同步（Sync）、订阅（Subscribe）三类任务，细分场景以**报错/咨询**为主：
"数据同步_其他"报错_任务运行中报错、"数据迁移_其他"报错_任务运行中报错、
"数据迁移_MySQL链路"咨询_迁移方案推荐的咨询 50，说明用户既需要**方案选型咨询**又需要**运行中报错排障**。

### 1.1 只读排查（先做）

```bash
# 迁移任务列表 / 详情
tccli dts DescribeMigrationJobs --region ap-guangzhou --JobId dts-xxxxxxxx
tccli dts DescribeMigrationDetail --region ap-guangzhou --JobId dts-xxxxxxxx

# 同步任务列表
tccli dts DescribeSyncJobs --region ap-guangzhou --JobId sync-xxxxxxxx

# 订阅任务详情
tccli dts DescribeSubscribeDetail --region ap-guangzhou --SubscribeId subs-xxxxxxxx

# 校验任务结果（判断迁移能否启动/为何卡在校验阶段）
tccli dts DescribeMigrationCheckJob --region ap-guangzhou --JobId dts-xxxxxxxx

# 一致性校验报告（判断源和目标数据是否一致）
tccli dts CreateCompareTask --region ap-guangzhou --JobId dts-xxxxxxxx
tccli dts DescribeCompareReport --region ap-guangzhou --CompareTaskId dts-xxxxxxxx-cmp-xxxxxxxx
```

排查归因：
- **"报错_任务运行中报错"**（同步+迁移，最高频）：先查任务详情中的具体报错阶段
  （全量导出/全量导入/增量同步），常见原因是源端权限不足（缺少 `REPLICATION SLAVE` 等复制权限）、
  源端网络不通、源端存在 DTS 不支持的字段类型/DDL 语句。
- **"延迟"**（同步）：多为源端写入量突增超过增量同步速率，可用 `ModifyMigrateRateLimit`/
  `ModifySyncRateLimit` 调整传输速率上限（注意：调高速率会增加对源库的压力，需与用户确认源库能承受）。
- **"咨询_迁移方案推荐的咨询"**（MySQL 链路，最高频咨询类）：用户在事前咨询该用迁移还是
  同步、是否支持不停服迁移、支持的源/目标数据库组合，按 `SrcDatabaseType`/`DstDatabaseType` 枚举
  （见 §1.3）现查确认是否支持，不要凭经验假设支持某组合。
- **"准备阶段提示_任务配置校验项问题提示"**：`CreateMigrateCheckJob` 未通过，先看 `DescribeMigrationCheckJob`
  返回的具体检查项失败原因（权限/连通性/版本兼容性等），逐项修正后重新校验，不能跳过校验强行启动
  （`SkipCheckItem` 仅用于文档标注为"可跳过"的检查项，绝大多数检查项不应跳过）。

### 1.2 创建迁移任务的标准流程（写操作，中风险，需确认费用与源库影响）

```bash
# 第一步：购买迁移任务
tccli dts CreateMigrationService --region ap-guangzhou --SrcDatabaseType mysql --DstDatabaseType mysql \
  --SrcRegion ap-guangzhou --DstRegion ap-guangzhou --InstanceClass small --Count 1 --PayMode PostPay

# 第二步：配置迁移任务（源/目标连接信息、迁移对象等，参数结构较复杂，务必现查确认）
tccli dts ModifyMigrationJob --region ap-guangzhou --JobId dts-xxxxxxxx --SrcInfo '{...}' --DstInfo '{...}'

# 第三步：创建并等待校验通过
tccli dts CreateMigrateCheckJob --region ap-guangzhou --JobId dts-xxxxxxxx
tccli dts DescribeMigrationCheckJob --region ap-guangzhou --JobId dts-xxxxxxxx

# 第四步：校验通过后启动（中风险：全量迁移期间会占用源库一定 IO/带宽资源）
tccli dts StartMigrateJob --region ap-guangzhou --JobId dts-xxxxxxxx

# 增量迁移场景：业务切换完成后停止增量同步
tccli dts CompleteMigrateJob --region ap-guangzhou --JobId dts-xxxxxxxx
```

> ⚠️ 迁移任务购买成功后**源/目标数据库类型、源/目标地域不可修改**（`CreateMigrationService` 文档说明），
> 执行前必须与用户核实清楚这几项参数，不要在购买后才发现选错类型需要重新购买。

### 1.3 常见 `SrcDatabaseType`/`DstDatabaseType` 枚举（现查务必以最新版为准）

`mysql`、`redis`、`percona`、`mongodb`、`postgresql`、`sqlserver`、`mariadb`、
`cynosdbmysql`（TDSQL-C MySQL 版）、`tdsqlmysql`（TDSQL MySQL 版/分布式数据库 TDSQL）、
`tdpg`（TDSQL PostgreSQL 版）、`tdstore`（TDSQL TDStore 版，对应控制台"TDSQL Boundless"）、
`keewidb`、`tendis`、`kafka`（部分链路仅支持作为目标端）。**该枚举随版本迭代会新增/调整，任何问题涉及
不确定的源/目标组合，先按 `references/refs.md` 现查 `CreateMigrationService`/`CreateSyncJob` 最新
参数文档确认是否支持，不要凭本文档已列出的枚举断言"肯定支持"或"肯定不支持"。**

### 1.4 隔离与销毁 — 高风险

```bash
# 隔离迁移任务（按量计费任务停止计费，包年包月任务自动退费；隔离后可解隔离恢复）
tccli dts IsolateMigrateJob --region ap-guangzhou --JobId dts-xxxxxxxx

# 销毁（不可逆，隔离状态下才能调用）
tccli dts DestroyMigrateJob --region ap-guangzhou --JobId dts-xxxxxxxx
```

## 2. 数据库迁移服务 DBbridge（DTS 私有化部署形态，无独立 API）

> ⚠️ 已按 `references/refs.md` §7 核实：腾讯云文档中 **"DTS-DBbridge" 是数据传输服务的私有化部署版本**，
> 不是独立产品/服务，不存在独立 tccli 服务缩写。所有可编程操作应使用 `dts` 服务（见 §1）。

常见问题类型：产品咨询（功能咨询）、技术支持（技术方案、安装部署）、使用问题
（页面异常、任务报错、集群故障）。

处理原则：
- **"功能咨询"/"技术方案"**：多为用户评估异构数据库迁移能力（尤其 Oracle 迁移到 MySQL/TDSQL/PostgreSQL），
  严格按腾讯云文档口径回答支持范围，私有化部署的具体网络架构评估超出本技能范围，不代评估。
- **"安装部署"/"集群故障"**：私有化部署环境的安装、组件故障排查超出公有云 API 覆盖范围，
  需由私有化环境的运维方处理，**不要用公有云 `dts` 服务的 API 去诊断私有化部署环境**，
  两者是不同的运行环境。
- **"任务报错"**：若用户的 DBbridge 私有化环境本身封装了与公有云 DTS 一致的任务模型，报错排查
  思路可参考 §1.1，但具体接口调用方式（私有化环境通常是独立部署的管理台，不走公网 `dts.tencentcloudapi.com`）
  需先与用户确认其环境的实际访问方式，不要假设可以直接用本技能的 tccli 凭证访问用户私有化部署环境。

## 3. 数据库智能管家 DBbrain（服务缩写 `dbbrain`）

「咨询问题」（功能咨询）、「控制台问题」（页面显示问题、数据不准确问题）、
「产品咨询」（功能咨询）、「性能问题」。DBbrain 本身是**跨产品的诊断平台**，通过 `Product`
参数区分底层数据库类型（`mysql`/`cynosdb`/`tdstore` 等，现查确认当前版本支持的取值），不是独立数据库实例。

```bash
# 健康报告（核心能力，跨产品统一入口）
tccli dbbrain CreateDBDiagReportTask --region ap-guangzhou --InstanceId cdb-xxxxxxxx \
  --StartTime "2026-08-16T00:00:00+08:00" --EndTime "2026-08-17T00:00:00+08:00" --SendMailFlag 0

# 查询诊断事件 / 健康分
tccli dbbrain DescribeDBDiagEvents --region ap-guangzhou --Product mysql \
  --StartTime "2026-08-16 00:00:00" --EndTime "2026-08-17 00:00:00"
tccli dbbrain DescribeHealthScore --region ap-guangzhou --InstanceId cdb-xxxxxxxx --Product mysql

# 慢日志 Top SQL 分析
tccli dbbrain DescribeSlowLogTimeSeriesStats --region ap-guangzhou --InstanceId cdb-xxxxxxxx \
  --Product mysql --StartTime "2026-08-16 00:00:00" --EndTime "2026-08-17 00:00:00"
```

- **"数据不准确问题"**：多为控制台展示的诊断结论与用户实际观察不一致，先用只读 API 复核数据源
  （健康分、诊断事件的原始返回），区分是展示层缓存问题还是底层数据采集问题，疑似采集逻辑缺陷时如实说明，
  不代下最终结论。
- **"页面显示问题"**：多为前端渲染/权限问题，先确认子账号权限范围，非 API 层问题。
- DBbrain 覆盖的实例范围需先 `DescribeDiagDBInstances` 确认该实例是否已接入 DBbrain 诊断（部分实例
  可能未开通或不在支持范围）。

## 4. 数据库审计服务（TDSQL & MariaDB，实为 `dbbrain` 的审计能力）

"tdsql&mariadb数据库审计"（功能咨询、其他审计问题、审计报错）。经核实，腾讯云文档中的
"数据库审计服务"针对 TDSQL/MariaDB 场景，其开通与查询能力实际由 `dbbrain` 服务的审计类 Action 提供
（`Product` 参数取值为 `dcdb` 或 `mariadb`），并非独立服务缩写。

```bash
# 开通审计（写操作，中风险：会产生审计日志存储费用）
tccli dbbrain OpenAuditService --region ap-guangzhou --Product dcdb --NodeRequestType dcdb \
  --InstanceId dcdbt-xxxxxxxx --LogExpireDay 30 --HotLogExpireDay 7

# 查询已开通审计的实例列表
tccli dbbrain DescribeAuditInstanceList --region ap-guangzhou --Product dcdb --NodeRequestType dcdb

# 关闭审计
tccli dbbrain CloseAuditService --region ap-guangzhou --Product dcdb --InstanceId dcdbt-xxxxxxxx

# 审计日志 Top SQL 统计
tccli dbbrain DescribeDBAuditLogTopSqls --region ap-guangzhou --Product dcdb \
  --StartTime "2026-08-16 00:00:00" --EndTime "2026-08-17 00:00:00"
```

> `Product`/`NodeRequestType` 两个参数必须保持一致（均为 `dcdb` 或均为 `mariadb`），不要混用；MySQL
> （`cdb`）的数据库审计走 `cdb` 服务自身的 `OpenAuditService`/`DescribeAuditLogs` 等 Action（`cdb` 与
> `dbbrain` 是两套独立的审计接口体系，字段结构不同，不要混淆调用）。

## 5. 数据库管理（未检索到独立服务缩写）

「咨询类」（功能咨询、操作咨询）、「报错类」（数据库连接、数据变更问题）。

> ⚠️ 已按 `references/refs.md` §7 核实：数据库管理（DMC，产品文档 `/document/product/1222`）
> **未检索到独立可调用的 tccli 服务缩写**。

处理原则：
- 该产品定位为**跨实例、跨产品的统一 SQL 管理/操作台**（在控制台内直接执行 SQL、管理数据库对象），
  用户咨询的"操作咨询""数据变更问题"多指向控制台内 SQL 窗口的使用方式，引导控制台内操作指引，
  不代用户在生产库执行 SQL 变更。
- "数据库连接"报错：需先确认用户尝试连接的是哪个具体数据库实例，回到该实例所属产品的
  `relational-db.md`/`nosql-cache-db.md` §1 连接排障流程，DMC 层面的连接失败本质仍是底层实例的
  网络/权限问题。

## 6. 数据库备份服务（服务缩写 `dbs`）

「咨询类」（功能咨询、操作咨询）、「备份报错」。该产品是**独立于各数据库自身备份能力的
统一备份服务**（可对接自建数据库或云数据库实例做统一备份计划管理）。

```bash
# 创建连通性检测任务（创建备份计划前必做；Endpoint 为嵌套对象，含数据库类型/接入方式/账号密码/地域等
# 敏感字段，务必现查 BackupEndpoint 数据结构，不要在日志/对话中回显账号密码）
tccli dbs CreateConnectTestJob --region ap-guangzhou \
  --Endpoint '{"DatabaseType":"mysql","AccessType":"cdb","UserName":"<user>","Password":"<pwd>","Region":"ap-guangzhou","Supplier":"others","InstanceId":"cdb-xxxxxxxx"}'
tccli dbs DescribeConnectTestResult --region ap-guangzhou --TaskIds '[<connTaskId>]'

# 创建备份计划
tccli dbs CreateBackupPlan --region ap-guangzhou --DatabaseType mysql --BackupMethod logical \
  --InstanceClass small --Period 1 --PayType prepay --Count 1

# 预校验通过后启动（参数名为 BackupPlanId，不是 PlanId）
tccli dbs StartBackupCheckJob --region ap-guangzhou --BackupPlanId <backupPlanId>
tccli dbs DescribeBackupCheckJob --region ap-guangzhou --BackupPlanId <backupPlanId>
tccli dbs StartBackupPlan --region ap-guangzhou --BackupPlanId <backupPlanId>

# 查询备份计划列表
tccli dbs DescribeBackupPlans --region ap-guangzhou
```

- "备份报错"排查思路与 §1.1 的 DTS 校验类似：先看连通性检测/预校验结果，绝大多数报错在校验阶段即可
  定位（权限不足、网络不通、源端数据库类型暂不支持）。
- 该产品当前支持的 `DatabaseType` 有限（`mysql`/`cynosdbmysql`/`percona`/`mariadb`/`tdsqlmysql` 等，
  现查确认最新支持范围），用户咨询的源端类型不在列表内时如实告知不支持，不要凭空承诺后续支持时间。

## 7. 腾讯云数据库AI服务（服务缩写 `tdai`）

该产品面向"智能体（Agent）实例"的管控操作（如智能体值守任务、会话/Memory 管理），是数据库场景下的
AI Agent 平台，与传统"数据库实例管理"概念不同，属新兴产品，相对低频，知识性咨询为主。

```bash
# 智能体实例列表 / 详情
tccli tdai DescribeAgentInstances --region ap-guangzhou
tccli tdai DescribeAgentInstance --region ap-guangzhou --InstanceId <instanceId>

# 智能体值守任务查询
tccli tdai DescribeAgentDutyTasks --region ap-guangzhou --InstanceId <instanceId>
```

- 因产品较新，遇到相关问题优先按 `references/refs.md` 现查最新 Action 与
  参数，不要依赖本文档的历史印象，产品能力边界问题严格按腾讯云文档口径回答。
- 隔离/下线智能体实例（`IsolateAgentInstance`/`TerminateAgentInstance`）为高风险写操作，销毁 Memory
  实例（`DestroyMemoryPlusSpace`）不可逆，均按 SKILL.md §二 双确认后才执行。

> 涉及开通/关闭审计服务、启动迁移/备份任务、隔离/销毁任务等写操作，严格按 SKILL.md §二 安全边界分级
> 确认后再执行；DBbridge 私有化部署环境、数据库管理（DMC）无独立 API 覆盖的场景，如实说明边界并引导控制台/文档，
> 不代查询/代操作、不编造不存在的服务缩写或 Action。
