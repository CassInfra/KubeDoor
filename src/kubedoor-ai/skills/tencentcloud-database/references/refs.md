> **执行方式**：本文档里的 `curl ...` 命令同样通过 KubeDoor 的 `diagnostic` 工具执行（`program` 填 `curl`，`argv` 是去掉 `curl` 后的参数，`source` 填 `direct`）。一次调用只跑一个程序，没有 shell 管道：先取回文本，再自己在返回内容里筛选；不要执行 `grep` 管道或写本地文件。

# 信息库检索步骤与示例

通过 `curl` 检索业务、接口、最佳实践、数据结构（取回文本后自己按关键字筛选），用于在执行 tccli 命令前现查准确的服务缩写、
Action 名称与参数结构——**API 随版本迭代频繁，本文件方法保证查到的永远是当前版本，不要凭记忆或旧文档
背命令**。入口与安全约束见 `SKILL.md` §三「知识来源与文档指引」。

信息库根地址：`https://cloudcache.tencentcs.com/capi/refs/`（腾讯云 API 文档缓存，只读检索，
不会上传任何用户数据）。

## 1. 发现业务（确定 tccli 服务缩写）

```bash
curl -s https://cloudcache.tencentcs.com/capi/refs/services.md
# 取回后按 mysql / redis / mongodb 关键字自己筛选（没有 shell 管道）
```

参考输出：

```
[cdb](service/cdb/index.md) | 云数据库 MySQL | 2017-03-20 | ...
[redis](service/redis/index.md) | 云数据库Redis | 2018-04-12 | ...
[mongodb](service/mongodb/index.md) | 云数据库 MongoDB | 2019-07-25 | ...
```

本技能高频涉及的服务缩写见 `references/tccli-docs.md` §八「本技能常用服务缩写对照表」
（`cdb`/`postgres`/`cynosdb`/`tdcpg`/`mongodb`/`sqlserver`/`dcdb`/`mariadb`/`tdmysql`/`redis`/
`keewidb`/`ctsdb`/`tcaplusdb`/`vdb`/`dbdc`/`dts`/`dbbrain`/`dbs`/`tdai`）；遇到不在表内的新场景，
先用本步骤确认服务缩写是否真实存在，**不要凭产品中文名直接臆造缩写**。

## 2. 检索业务最佳实践（优先看，覆盖典型场景的完整调用示例）

```bash
curl -s https://cloudcache.tencentcs.com/capi/refs/service/cdb/practices.md
# 取回后按「慢查询」「参数修改」关键字自己筛选
```

最佳实践通常包含比单个 Action 文档更完整的场景化调用顺序（如"先建校验任务再启动迁移""先关外网再改安全组"），
比直接拼 Action 更不容易漏参数，**同一场景优先查最佳实践，最佳实践未覆盖再查单个接口**。

## 3. 检索接口（在业务 Action 列表中查找）

若最佳实践未覆盖，在业务接口列表中检索（接口名即 tccli 的 `<Action>`）：

```bash
curl -s https://cloudcache.tencentcs.com/capi/refs/service/cdb/actions.md
# 取回后按「慢查询」「参数」关键字自己筛选
curl -s https://cloudcache.tencentcs.com/capi/refs/service/redis/actions.md
# 取回后按「安全组」「备份」关键字自己筛选
curl -s https://cloudcache.tencentcs.com/capi/refs/service/dts/actions.md
# 取回后按「迁移」「同步」关键字自己筛选
```

## 4. 阅读接口文档（确认参数、地域支持、限制条件）

```bash
curl -s https://cloudcache.tencentcs.com/capi/refs/service/cdb/action/DescribeSlowLogs.md
```

重点确认：必填参数、参数取值范围/枚举、前置状态要求（如"仅支持已开启外网访问的实例"）、是否支持批量、
返回字段命名（数据库类服务各产品字段命名不统一，如实例字段有的叫 `InstanceId`、有的叫 `ResourceId`）。

## 5. 阅读数据结构（复杂嵌套参数）

文档中涉及的数据结构（如 `Parameter`、`InstanceFilter`）可进一步查看字段定义：

```bash
curl -s https://cloudcache.tencentcs.com/capi/refs/service/cdb/model/Parameter.md
```

## 6. 检索方法在本技能中的落地

- 编写/执行任何 references/ 中未覆盖的新场景命令前，先走本文件第 1–5 步现查，再对照
  `SKILL.md` §二 做风险分级与确认，不要把现查结果当成一次性用完即弃——如反复用到的 Action，
  可补充进 `references/tccli-docs.md` §八 的对照表或对应场景文档。
- `--help` 看不到参数时的兜底（SDK 源码检索）见 `references/tccli-docs.md` §4.1。
- 检索过程只读取公开文档缓存，不涉及任何用户数据，无需额外确认即可执行。

## 7. 本技能范围内已核实「不存在独立 tccli 服务」的产品/名称（如实记录，禁止编造）

以下名称在腾讯云产品文档目录（`cloud.tencent.com/document/product`）中确有产品页面，但未在
`cloudcache.tencentcs.com/capi/refs/services.md` 中检索到可独立调用的 tccli 服务缩写，遇到相关问题
**按知识咨询处理，只给腾讯云文档链接，不编造 Action**：

| 产品/名称 | 核实结论 | 建议处理方式 |
|---|---|---|
| 数据库管理（DMC，产品文档 `/document/product/1222`） | 未检索到独立服务缩写 | 引导控制台"数据库管理"入口，知识性问题给腾讯云文档链接 |
| TDSQL PostgreSQL 版（产品文档 `/document/product/1129`） | 未检索到独立服务缩写；`dbbrain` 的 `Product` 枚举中出现的是 `tdstore`（对应 TDSQL Boundless 而非 TDSQL PostgreSQL 版），二者不可混用 | 引导控制台操作，知识性问题给腾讯云文档链接 |
| 数据库专家服务（产品文档 `/document/product/1082`） | 未检索到独立服务缩写，属专家服务而非可编程资源 | 说明该服务需在腾讯云控制台或产品页了解申请方式，不适用 tccli |
| 数据库迁移服务 DBbridge | 腾讯云文档中 "DTS-DBbridge" 是**数据传输服务（DTS）的私有化部署形态**，不是独立产品/服务缩写；DBbridge 场景的 API 操作应使用 `dts` 服务 | 迁移/同步类操作统一走 `dts`；私有化部署场景不在公有云 API 覆盖范围内，说明边界即可 |
| TDSQL Boundless（产品文档 `/document/product/1376`，控制台称"关系型数据库 TDSQL"新技术形态） | 服务缩写 `tdmysql`（已核实存在且可调用，接口数 46 个），但未在 `services.md` 顶层列表直接显示中文别名，注意与 `dcdb`（TDSQL MySQL 版，传统分库分表架构）区分，二者是**两个不同的服务/产品**，不要混用 Action | 按实际用户使用的产品形态选择 `tdmysql` 或 `dcdb` |
| 轻量数据库 / 数据库一体机 TData / TDSQL-H LibraDB（作为独立产品）/ TDSQL 一体化版 / TDSQL 基础版 | 均未检索到独立 tccli 服务缩写 | 知识性问题给腾讯云文档链接，不代查询/代操作 |
