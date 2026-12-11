# 旧配置式部署工具

此目录保留已有脚本部署的安装、升级、渲染和卸载入口。首次安装推荐使用[网页安装向导](../../deploy/README.md)，不需要本目录的配置文件。以下命令除另有说明外均在 `tools/legacy-install` 目录执行，并沿用原部署的配置。

```bash
cd tools/legacy-install
./install.sh master -c /path/to/original/kubedoor.conf
```

`master` 和 `render master` 固定使用 `kubedoor` 命名空间。配置中的 `NAMESPACE` 填写其他值会报错。

新建测试配置时可复制本目录的 `kubedoor.conf.example`。旧配置中如有相邻 `.ai-secrets`，请一并保留。旧配置可备份到仓库内忽略目录 `.local/kubedoor/legacy-deploy/`；若使用该位置，可用 `-c ../../.local/kubedoor/legacy-deploy/kubedoor.conf` 指定。网页安装入口不读取此目录。

运行默认值来自 `src/kubedoor-setup/resources/kubedoor.defaults.conf`；镜像版本来自 [deploy/install.sh](../../deploy/install.sh) 顶部的镜像配置区；用户配置最后加载并覆盖默认值。模板由网页安装器和旧脚本共用，不在此目录复制。

## 架构

KubeDoor 分控制端(master)和集群端(agent)两部分:

- **控制端**装一套,包含 kubedoor-master、web 控制台、告警服务、kubedoor-ai,以及可选的 Grafana、vmalert、Alertmanager。
- **集群端**在每个要纳管的 K8S 集群各装一套,包含 kubedoor-agent 和采集组件。agent 主动用 WebSocket 连到 master。
- **PostgreSQL** 存管控配置、高峰期资源数据、K8S 事件、告警记录与告警屏蔽规则、Istio 路由,以及 AI 助手的会话、记忆和加密保存的 kubeconfig。全部是原生表,不依赖任何扩展。早期版本用的 ClickHouse 和 MySQL 已经全部不再需要。
- **时序库** 存各集群监控指标。单机 VictoriaMetrics 在 `deploy/victoria-metrics/` 独立安装、升级与备份，KubeDoor 通过连接地址使用它；也支持已有 Prometheus / VictoriaMetrics。

控制端和集群端可以装在同一个 K8S 集群里(那就是单集群场景),也可以分开。

---

## 前置条件

| 项目 | 要求 |
|---|---|
| 执行机器 | 能直接跑 `kubectl` 并连上目标集群,bash 4 以上、Python 3 和 PyYAML（`python3 -m pip install PyYAML`）。使用完整仓库，Agent 渲染模块位于 `src/kubedoor-master/agent_install/` |
| K8S | 1.21+(用到了 `batch/v1` 的 CronJob)。每日采集和 agent 建的定时/周期任务按北京时间执行,这需要 1.25+(CronJob 的 `timeZone` 字段);更老的集群安装脚本会自动去掉该字段并提示,按 kube-controller-manager 的时区执行 |
| metrics-server | 每个纳管集群都要装:Pods、Nodes、Deployment 明细里的实时 CPU/内存用量都靠它,"节点均衡"离不开它 |
| CPU 架构 | KubeDoor 的镜像和 `deploy/install.sh` 里默认的第三方镜像都只有 amd64,ARM 节点需要自己构建 KubeDoor 镜像,并把第三方镜像换成官方的多架构镜像 |
| 数据库 | 一台装了 docker compose 的机器,K8S 节点能访问到它的 5432 端口;或者直接用现成的 PostgreSQL |
| 时序库 | 独立部署 VictoriaMetrics，或使用已有 Prometheus / VictoriaMetrics；控制端能访问其查询和写入地址，独立 VM 默认端口为 8428 |

脚本在做任何变更前会先检查 kubectl 能不能连上集群,连不上直接报错退出。

Web 上 Deployment 页的列表来自时序库(靠指标上 `PROM_K8S_TAG_KEY`=`K8S_NAME` 这个标签区分集群),集群还没有监控数据时这一页是空的;Pod、Service 等其它资源页由 agent 直接查 K8S,不受影响。

---

## 安装

### 第一步:起数据库

在一台 K8S 节点能访问到的机器上，从仓库根目录执行:

```bash
cd deploy/postgres
cp .env.example .env
vi .env                 # 至少改掉 PG_PASSWORD
docker compose up -d
docker compose logs -f postgres    # 看到 database system is ready 就行
```

默认镜像是 `registry.cn-shenzhen.aliyuncs.com/starsl/postgres:18-alpine`(官方 `postgres:18-alpine` 的国内同步,只有 amd64),海外或 ARM 机器在 `.env` 里设 `PG_IMAGE=postgres:18-alpine` 即可。数据放在名为 `kubedoor-pgdata` 的 docker 卷里。

**不用手动建表** —— kubedoor-master 启动时会自动执行 [db.sql](../../src/kubedoor-master/db.sql) 把表建好,kubedoor-ai 启动时也会自动建好自己的会话、记忆等表。

**也可以不用 compose**,直接用现成的 PostgreSQL(包括云上托管版)。不需要装任何扩展,也不需要超级用户,建一个库、用库的属主账号连就行。建表脚本用到了 PG 11 起才支持的语法,建议用 14 及以上版本。

### 第二步:起时序库

在控制端能访问到的机器上，从仓库根目录执行：

```bash
cd deploy/victoria-metrics
cp .env.example .env
vi .env                 # 至少改掉 VM_PASSWORD
docker compose up -d
```

默认镜像为 `registry.cn-shenzhen.aliyuncs.com/starsl/victoria-metrics:stable`。镜像、账号口令、数据保留时间和端口等都在此目录的 `.env` 中配置，详见 [VictoriaMetrics 独立部署](../../deploy/victoria-metrics/README.md)。使用已有时序库时跳过这一步。

### 第三步:装控制端

从仓库根目录执行：

```bash
cd tools/legacy-install
cp kubedoor.conf.example kubedoor.conf   # 第一次安装时从模板复制一份
vi kubedoor.conf        # 改 PG_HOST / PG_PASSWORD / PROM_URL / METRICS_WRITE_URL 等
./install.sh master
```

告警通知（IM 机器人）不在 `kubedoor.conf` 里配置：装完后在控制台「系统管理 → 消息通知」填写，可以按集群单独配置，保存后立即生效。旧配置里的 `MSG_TYPE` / `MSG_TOKEN` / `DEFAULT_AT` 只在控制台还没有消息通知配置时导入一次（作为全局配置），之后以控制台为准；脚本发现 `MSG_TOKEN` 有值时会提示。

`PG_HOST` 要填 **K8S 里的 Pod 能访问到的地址**,通常是数据库宿主机的内网 IP。填 `127.0.0.1` 脚本会直接拒绝,因为那是 Pod 自己的回环地址。

在 `kubedoor.conf` 中填写时序库的连接信息，例如（账号、口令含特殊字符时需 URL 编码）：

```bash
PROM_URL="http://monit:<URL编码口令>@<VM宿主机IP>:8428"
PROM_TYPE="Victoria-Metrics-Single"
METRICS_WRITE_URL="http://monit:<URL编码口令>@<VM宿主机IP>:8428/api/v1/write"
```

`PROM_URL` 用于查询，须能从控制端访问；`METRICS_WRITE_URL` 是网页安装 Agent 时各集群 vmagent 默认直连的完整写入地址，须能从各业务集群访问。两者都不能填写 Docker Compose 内部服务名。已有时序库也按其实际接口配置这两项。

**配置写进数据库。** `kubedoor.conf` 里只有数据库连接（`PG_*`）渲染进 ConfigMap `kubedoor-config`，`PROM_URL` 另外给 vmalert 和 Grafana 数据源用。时序库类型和地址、`PROM_K8S_TAG_KEY`、`KUBEDOOR_EXTURL`、`ALERTMANAGER_EXTURL`、`OSS_URL`、网页安装 Agent 用的镜像（`IMAGE_REPO`、`IMAGE_VMAGENT`、`IMAGE_KUBE_STATE_METRICS`、`IMAGE_NODE_EXPORTER`）、`AGENT_AUTH_REQUIRED` 等其余配置，在 master 就绪后由脚本写进数据库的「系统管理 → 通用配置」：

```bash
kubectl -n kubedoor exec -i deploy/kubedoor-master -c kubedoor-master -- python3 -m general_settings migrate --env-json -
```

stdin 是这些配置组成的 JSON（不出现在命令行参数里），执行脚本的身份需要 `pods/exec` 权限。之后在控制台修改，保存后生效、不用重启。K8S 事件告警规则用 master 内置的默认规则，在「系统管理 → 事件告警规则」修改；脚本不再创建 ConfigMap `kubedoor-master-file-cfg`。

**重复执行安装脚本时，数据库里已有的配置不会被覆盖，以控制台为准**：改了 `kubedoor.conf` 里的这些值再执行不会生效，请到控制台修改。格式不对、写不进去的项脚本会列出来（安装照常完成），在控制台填好即可；写入失败（master 未就绪、没有 `pods/exec` 权限等）时脚本停止，修复后重新执行即可继续。

#### 配置集群指标标签（重要）

在 `kubedoor.conf` 中配置 `PROM_K8S_TAG_KEY`，它是区分集群的**指标标签名**。新部署保持下面的默认值即可：

```bash
PROM_K8S_TAG_KEY="origin_prometheus"
```

接入已有 Prometheus / VictoriaMetrics 时，填写指标实际使用的集群标签名。例如已有标签是 `cluster="prod-k8s"`，就改为 `PROM_K8S_TAG_KEY="cluster"`。

例如 `origin_prometheus="prod-k8s"` 中，`origin_prometheus` 是所有集群共用的标签名，`prod-k8s` 是该集群的 `K8S_NAME`。master 和每个脚本安装的 Agent 都要在各自的 `kubedoor.conf` 中填相同的 `PROM_K8S_TAG_KEY`；网页新安装的 Agent 会自动继承 master 的设置，无需重复填写。KubeDoor 用这个标签查找对应集群的监控数据，标签名不一致、缺少标签或标签值与 `K8S_NAME` 不符，都会导致监控列表查不到数据。

已有采集链路还需要确保上报的指标包含这个标签，详见下文“已经有 Prometheus / VictoriaMetrics”。运行中修改标签名时，要同步调整已有采集配置，并重新应用 master 和各 Agent 配置；历史指标上的标签不会自动改写。

装完会打印 Web 控制台地址和内置超级管理员账号(`kubedoor` / `kubedoor`),首次登录会强制修改口令。之后在 Web 的「系统管理」里添加账号、配置 LDAP、按集群分配权限,见[账号与权限](#账号与权限)。

镜像更新的只读例外规则和镜像仓库凭据在「系统管理 → 镜像管理」中配置，保存到 PostgreSQL 后立即生效，无需修改安装配置或重启 master。升级时旧配置由安装脚本一次性迁移，详见[迁移说明](../../help/K8S微服务镜像更新配置说明.md#从旧配置升级)。

### 第四步:在网页安装集群端（推荐）

已有部署启用此功能时，需要更新 master 和 Web 镜像，并重新执行 `./install.sh master` 应用新增的安装配置（`METRICS_WRITE_URL` 会写进数据库的通用配置，已有的不覆盖）；master 启动时自动创建安装任务表。master 镜像现在从仓库根目录构建（`build.sh` 已处理）；本地运行 master 时还需在仓库根目录执行 `pip install -e src/kubedoor-tools` 安装共享库。

管理员打开「系统管理 → Agent管理」→「安装 Agent」，上传 kubeconfig、选择目标 context，确认集群标识后检测并安装。默认「完整安装」包含 Agent 和指标采集；已有完整监控链路时可选择「仅安装 kubedoor-agent」，vmagent、kube-state-metrics、node-exporter 也可以单独选装不装。安装进度和失败原因都显示在页面，关闭弹窗不取消后台安装。

控制端需能访问 kubeconfig 中的 API Server；目标集群需能访问 KubeDoor 和时序库。通用配置里的 KubeDoor 访问地址（首次安装时来自 `KUBEDOOR_EXTURL`）会预填这个外部连接地址。安装的 vmagent 默认直连通用配置里的远程写地址（首次安装时来自 `METRICS_WRITE_URL`；完整写入路径，不能用查询用的 `PROM_URL` 代替），账号口令放进目标集群的 Secret。

kubeconfig 仅在本次安装期间加密保存，成功后清理。只支持内嵌 token 或证书，不执行 kubeconfig 的 `exec` 插件或读取其中引用的本地文件；这种配置需要先导出可在控制端使用的版本。Agent 本身仍用集群内 ServiceAccount。

### 脚本安装集群端

目标 API Server 不向控制端开放时，仍可在能访问目标集群的机器上使用脚本。

到每个业务集群上(或者就在同一个集群):

```bash
vi kubedoor.conf        # 改 K8S_NAME / MASTER_WS / REMOTE_WRITE_URL(换机器时先从模板复制)
./install.sh agent
```

- `K8S_NAME` 是这个集群的唯一标识,会作为指标标签出现在 Web 上,每个集群必须不同。
- `MASTER_WS` 必须带 Agent 账号口令:同集群填 `ws://Up4biLko1dNh:<口令>@kubedoor-master.kubedoor`,跨集群填 `ws://Up4biLko1dNh:<口令>@<控制端节点IP>:<Web的NodePort>`。`Up4biLko1dNh` 是内置的 Agent 账号(出厂口令 `qCa22jDkfc9y`),只能用来连 agent、不能登录 Web;装控制端时脚本会把两种写法打印出来。在 Web 上改过它的口令,就要同步改这里。
- 启用 vmagent 时必须显式填写 `REMOTE_WRITE_URL`，例如 `http://monit:<URL编码口令>@<VM宿主机IP>:8428/api/v1/write`，地址需能从目标集群访问。网页安装默认使用通用配置里的远程写地址，不必在每个集群配置。

几十秒后在 Web 控制台的"系统管理 → Agent管理"里就能看到这个集群上线了。

---

## 其它命令

```bash
./install.sh status                      # 看部署状态
./install.sh render master -o /tmp/out   # 只渲染 YAML 不部署,用来 review
./install.sh uninstall master            # 卸载控制端
./install.sh uninstall agent             # 卸载集群端

./install.sh master -c /path/other.conf  # 用别的配置文件
./install.sh master -y                   # 跳过确认,适合脚本里调用
```

`render` 特别适合在改了 `kubedoor.conf` 之后先看看生成的 YAML 对不对,再真正部署。

卸载前先看[安全建议](#安全建议):要先在 Web 上关掉"准入控制",而且 `uninstall` 会连同 `kubedoor` 命名空间一起删除。

---

## 常见场景

### 高级配置与版本升级

需要调整默认行为时，把相应配置追加到自己的 `kubedoor.conf`，例如：

```bash
KUBE_CONTEXT="production"   # 指定目标 context，默认使用当前 context
ENABLE_MCP="false"          # 关闭外部 MCP 入口
```

升级时更新完整发布包（包含 `deploy/install.sh` 和安装器资源）并重新执行安装脚本，即可使用随包推荐的镜像版本。如果旧配置里已有 `TAG_*`，这些值仍会覆盖新默认值；请同步更新，或删除这些覆盖项以跟随发布包。需要固定版本时，也可在 `kubedoor.conf` 中追加对应 `TAG_*`。已有 Kubernetes 控制端也可以用 [deploy/install.sh](../../deploy/install.sh) 的 `upgrade` 升级，不需要 `kubedoor.conf`（见[部署文档](../../deploy/README.md#更新已有控制端包括-230)）。

从 2.6.0 之前的版本重新执行 `./install.sh master` 时：集群里旧版本的事件告警规则（ConfigMap `kubedoor-master-file-cfg`）会在部署前读出来，新 master 就绪后交给它导入数据库（数据库里已有规则时不覆盖），导入成功后删除这个 ConfigMap；`kubedoor-config` 被新模板覆盖，只剩数据库连接，其余配置按 `kubedoor.conf` 写进数据库。在集群里手工 `kubectl edit` 过、但没写进 `kubedoor.conf` 的配置不会被带过去，这种情况请用 `deploy/install.sh upgrade`，它直接从集群里的 ConfigMap 迁移。

### 已经有 Prometheus / VictoriaMetrics

控制端:
```bash
PROM_URL="http://user:pass@<host>:8428"        # 你的时序库读地址
PROM_TYPE="Prometheus"                          # VictoriaMetrics 填 Victoria-Metrics-Single 或 Victoria-Metrics-Cluster
METRICS_WRITE_URL="http://user:pass@<host>:8428/api/v1/write" # 网页安装 Agent 时各集群 vmagent 直连；按实际写入接口修改
ENABLE_VMALERT="false"                          # 如果告警规则也用你自己的
```

集群端:
```bash
ENABLE_VMAGENT="false"              # 你的 Prometheus 已经在采集了
ENABLE_KUBE_STATE_METRICS="false"   # 前提是已经装过 kube-state-metrics
ENABLE_NODE_EXPORTER="false"
```

这种情况下,`PROM_URL` 这一个地址要能查到所有集群的指标,而且每条序列都要带 `<PROM_K8S_TAG_KEY>="<K8S_NAME>"` 标签(key 各集群相同,value 是该集群的 `K8S_NAME`)—— KubeDoor 全靠这个标签区分集群。各集群的 Prometheus 远程写到同一个时序库时,可以用 `external_labels` 打这个标签;但 `external_labels` 只在远程写、联邦和发告警时附加,`PROM_URL` 直接指向某个集群自己的 Prometheus 时查不到它,要用 relabel 把标签打到序列上。已有完整采集链路、只用网页安装 Agent 时，`METRICS_WRITE_URL` 可留空。更多细节见 [FAQ](../../help/FAQ.md)。

### 从旧版内置 VictoriaMetrics 迁移

新版安装包不再创建或管理 Kubernetes 中的 VictoriaMetrics。已有实例和 PVC 不会在重新安装 master 时自动迁移或删除：先备份并迁移指标数据到独立时序库，更新 `PROM_URL`、`METRICS_WRITE_URL` 及已有脚本部署 vmagent 的 `REMOTE_WRITE_URL`，确认查询和写入正常后，再手动清理旧资源。删除旧 PVC 前务必确认备份与迁移完成。

### AI 助手与外部 MCP

`kubedoor-ai` 是 AI 助手和外部 MCP 共用的后端服务,属于**必装组件,不能关闭**。Deployment、Service 和镜像都使用这个名称,部署模板是 `manifests/master/30-ai.yaml`，默认镜像版本随发布包提供；需要固定版本时，在 `kubedoor.conf` 中追加 `TAG_AI` 覆盖。

外部 MCP 默认开启；需要关闭时，在 `kubedoor.conf` 中追加 `ENABLE_MCP="false"`。

`ENABLE_MCP` 只控制 Web 是否对外开放 `/mcp`、`/sse`、`/messages` 代理;设为 `false` 时网页里的 AI 助手不受影响。

外部 MCP 客户端连 `http://<节点IP>:<Web的NodePort>/mcp`(Streamable HTTP,`/sse` 仍兼容),请求头带独立 MCP Token(`Authorization: Bearer <token>`,在右上角用户菜单「接入 MCP」生成;本地账号和 LDAP 账号都可以),工具按该账号的集群权限和「MCP权限与审批」执行(和网页 AI 的「人员和AI权限与审批」相互独立),详见 [AI 助手说明](../../docs/ai-assistant.md)。

`src/kubedoor-tools` 是共享 Python 库,不是独立服务。构建 `kubedoor-agent` 和 `kubedoor-ai` 镜像时会把它安装进镜像,并通过 `src/kubedoor-tools/install-ai-tools.sh` 安装 kubectl、istioctl 和 yq;jq、curl、dig、openssl、rg 等诊断工具由镜像的系统包管理器安装。

请将 `kubedoor.conf.ai-secrets` 文件、`kubedoor-ai-security` Secret 与 PostgreSQL 数据一起备份,升级时保留这些密钥与数据。更换加密密钥会使已有 kubeconfig 无法解密。

AI 服务保持单副本,使用 `Recreate` 更新策略,升级时先退出旧 Pod 再启动新 Pod;更新期间 AI/MCP 会短暂不可用。

### 不想要 Grafana / 外部 MCP

```bash
ENABLE_GRAFANA="false"
ENABLE_MCP="false"
```

脚本会自动把 nginx 里对应的反向代理段删掉,不会留下指向空服务的配置导致 nginx 起不来。关掉 Grafana 后,Web 上的"…看板📊"菜单(包括系统管理下的「AI 用量看板📊」)仍然显示,打开是 404。之前已经装过的组件不会因为开关改成 `false` 而被删除,要手动删(如 `kubectl -n kubedoor delete deploy/kubedoor-dash svc/kubedoor-dash`)。AI 助手是必装组件,没有开关。

### 离线 / 内网环境

在 `kubedoor.conf` 中追加 `IMAGE_REPO` 和需要覆盖的 `IMAGE_*`，填入内网仓库地址即可；完整名称和默认镜像见 `deploy/install.sh` 顶部。PostgreSQL 镜像在 `deploy/postgres/.env` 的 `PG_IMAGE` 里改，VictoriaMetrics 镜像在 `deploy/victoria-metrics/.env` 的 `VM_IMAGE` 里改。

例外:agent 建的定时/周期任务用的镜像 `registry.cn-shenzhen.aliyuncs.com/starsl/busybox-curl` 写死在代码里,不受 `IMAGE_BUSYBOX_CURL` 控制,要让各集群节点能拉到这个镜像(比如在容器运行时里把这个仓库地址映射到内网仓库)。

### 账号与权限

登录、账号和权限都由 KubeDoor 自己管理(nginx 不再做认证),在 Web 的「系统管理」里配置,改完立即生效,不用重启:

- **账号来源**:本地账号和 LDAP 账号。登录时先匹配本地账号,本地没有再走 LDAP;LDAP 用户首次登录自动开通(默认全局权限「只读」,可在「LDAP 设置」里改成「无」或关闭自动开通)。
- **全局角色**(没有单独授权的集群按它兜底):
  | 全局角色 | 能做什么 |
  |---|---|
  | 系统管理员 | 所有集群都是管理员,并且能做系统管理:用户、LDAP、企微 AI 机器人、Agent管理、权限与审批;不能再单独指定集群权限 |
  | 集群管理员 | 没单独授权的集群都是管理员(CoreDNS、Istio 的修改默认只有管理员能做),可以按集群单独授权降低;不能做系统管理 |
  | 读写 | 所有集群读写(K8S 操作、数据库写入、AI 助手执行修改),不能做系统管理 |
  | 只读(默认) | 所有集群只读,不能修改 K8S 和数据库,AI 助手也只能查询 |
  | 无 | 默认看不到任何集群,只能访问单独授权的集群;新接入的集群也不会自动可见 |
- **集群授权**:给某个用户指定某个集群「管理员 / 读写 / 只读 / 无」,**优先于全局角色**。例如全局只读 + A 集群读写 = A 集群读写、其它集群只读;设成「无」的集群在所有页面、下拉框、告警和 AI 助手里都看不到。
- **权限与审批**:每一级集群权限具体能做哪些操作,在「系统管理 → 权限与审批」里按操作类型配置(重启、扩缩容、删除 Pod、编辑 YAML、网页终端、CoreDNS 修改、Istio 修改、AI 在 Pod 内执行命令等),同一页面配置 AI 做这类操作前要不要提问人批准,以及 AI 在 Pod 内执行命令用的查看命令、高危命令清单。只有系统管理员能改,配置和具体集群无关,保存立即生效并记入操作审计。默认值和以往一样(读写及以上能做、只读不能做),只有 CoreDNS 修改、Istio 修改默认只有管理员能做;「管理员」列也可以取消,取消后谁都不能做(相当于全站关闭)。网页、AI 助手、企微机器人共用这张表;外部 MCP 另见「MCP权限与审批」。
- **内置账号**:`kubedoor` 是内置超级管理员(系统管理员),只有它自己登录后能改口令,不能被删除、禁用、改权限或重置口令;`Up4biLko1dNh` 是内置 Agent 账号,只能用于 agent 连接 master,系统管理员可以重置它的口令(要同步改各集群 agent 的 `MASTER_WS`)。
- 首次安装想直接用自己的口令,在 `kubedoor.conf` 里填 `KUBEDOOR_INIT_ADMIN_PASSWORD` / `KUBEDOOR_INIT_AGENT_PASSWORD`(只在首次建账号时生效)。
- 改镜像有个例外：没有「更新镜像」权限的只读用户，可按「系统管理 → 镜像管理 → 镜像更新规则」设置的集群、时段和账号在网页上更新镜像（AI 不走该例外规则）。仓库查询凭据也在「镜像管理」中配置，保存到数据库并立即生效，见[镜像更新配置说明](../../help/K8S微服务镜像更新配置说明.md)。
- 查看 Secret 内容需要该集群的「查看 Secret 内容」权限(默认读写及以上;和 K8S 内置的 view 角色一样,只读不含 Secret)。
- Grafana 看板做不到按集群隔离,所以**只对能看到全部集群的账号开放**(对任何集群设了「无」的账号看不到看板菜单,直接访问 `/grafana/` 返回 403;「AI 用量看板📊」在系统管理下,只有系统管理员能看到);KubeDoor 系统管理员在 Grafana 里是 Admin,其他人(包括集群管理员)是 Viewer。Grafana 的 PostgreSQL 数据源用的是 `PG_USER`,Viewer 也能借数据源查询库里的数据;对此敏感时可以给 Grafana 单独建一个只读 PG 账号(只授权看板用到的 `k8s_*` 表,AI 用量看板另外要 `kubedoor_ai_runs`、`kubedoor_ai_sessions`),改 `src/kubedoor-setup/resources/manifests/master/35-grafana.yaml` 里的数据源账号。
- 本地账号的口令用 scrypt 哈希并加了 pepper(由 `AI_ENCRYPTION_KEY` 派生,不在数据库里),LDAP 绑定口令也用这个密钥加密存储:数据库泄露也无法离线破解口令。**`AI_ENCRYPTION_KEY` 要和数据库一起备份**,丢了本地账号的口令就对不上了,只能用下面的命令重置。
- 登录、账号与权限变更、所有写操作(含越权被拒)都记在「系统管理 → 操作审计」里,默认保留 180 天(在「系统管理 → 通用配置」的数据保留里修改)。
- 登录有效期:不勾「7 天内免登录」时 12 小时、空闲 4 小时自动退出;勾选时 7 天。同一账号 + 来源 IP 连续 5 次口令错误锁定 15 分钟。这些参数在「系统管理 → 通用配置」的登录与安全里修改。
- 忘了口令(包括 `kubedoor`):在 master 容器里用命令行重置,重置后下次登录要先改口令:
  ```bash
  kubectl -n kubedoor exec -it deploy/kubedoor-master -- python3 -m auth.reset_password kubedoor
  ```

**从 nginx basic auth 的旧版升级:**

1. `kubedoor.conf` 里的 `WEB_AUTH_USERS` / `WEB_RW_USERS` 不再生效(安装时会提示),原来的读写账号请到「用户与权限」里重新建,或接入 LDAP 后按需授权。内置的 `kubedoor` 和 `Up4biLko1dNh` 会自动创建,口令沿用旧版的出厂值,已经部署的跨集群 agent 不用改。
2. agent 现在**一律要带账号口令**(同集群也一样)。同集群 agent 原来写的 `ws://kubedoor-master.kubedoor` 要改成 `ws://Up4biLko1dNh:<口令>@kubedoor-master.kubedoor`,重跑 `./install.sh agent` 并重启 agent。来不及一起改时,可以先在「系统管理 → 通用配置」的登录与安全里关掉「Agent 连接必须带账号」过渡,全部改完再打开(保存后生效)。全新安装前也可以在 `kubedoor.conf` 里设 `AGENT_AUTH_REQUIRED="false"`,它只在数据库里还没有这一项时写入,之后以控制台为准。
3. nginx 配置随 `./install.sh master` 一起更新,不用手动改:集群里的 `nginx-config` 会被模板 `src/kubedoor-setup/resources/manifests/master/40-web.yaml` 覆盖(以前手工改过的也一样),web 自动滚动更新用上新配置。新配置里没有 `auth_basic` / `auth_ldap` 和读写映射,`/api/`、`/ws` 直接转给 master;AI 助手、MCP、Grafana、自定义告警用 `auth_request` 问 master 的 `/api/auth/verify`。web 镜像的底包从自编译的 nginx-ldap 换成了官方 `nginx:alpine`(自带 `ngx_http_auth_request_module`),**web 镜像要重新构建**。自己另外维护 nginx 的,照这个文件里的 `server` 段改。
4. Grafana 改成了 auth proxy:KubeDoor 系统管理员在 Grafana 里是 Admin,其他人是 Viewer,不再是匿名 Admin;并且只对能看到全部集群的账号开放。

---

## 改配置

数据库连接(`PG_*`)、组件开关、镜像版本等部署配置:改 `kubedoor.conf` 后重跑 `./install.sh master` 即可。master、alarm、ai、web、Grafana 的 Pod 模板上有配置摘要注解(`checksum/config`),哪个组件的配置变了就自动滚动更新哪个,没变的不会重启。直接在集群里 `kubectl edit` 的改动,下次重跑安装脚本时会被模板覆盖。

运行配置都在控制台修改,保存后生效,不用重启,重跑安装脚本也不会覆盖:

| 配置 | 位置 |
|---|---|
| 时序库类型和地址、集群标签名、KubeDoor 访问地址、Alertmanager 外部地址、对象存储上传地址、网页安装 Agent 的镜像、节点终端镜像、数据保留天数、登录与安全、告警去重窗口等 | 「系统管理 → 通用配置」 |
| K8S 事件告警规则 | 「系统管理 → 事件告警规则」 |
| 告警通知(IM 机器人) | 「系统管理 → 消息通知」 |
| 镜像更新规则、镜像仓库凭据 | 「系统管理 → 镜像管理」 |

通用配置只管 KubeDoor 自己。改了时序库地址后,vmalert 和 Grafana 数据源要改 `kubedoor.conf` 的 `PROM_URL` 后重跑 `./install.sh master`;已安装 Agent 的集群里的 vmagent 见[部署文档](../../deploy/README.md#控制端配置通用配置)。

临时改参数也可以不重跑安装脚本:

```bash
# 改数据库连接(只在启动时读取,改完要重启)
kubectl -n kubedoor edit configmap kubedoor-config
kubectl -n kubedoor rollout restart deploy/kubedoor-master deploy/kubedoor-alarm deploy/kubedoor-ai

# 改 vmalert 告警阈值(vmalert 不会自动重载规则,改完要重启)
kubectl -n kubedoor edit configmap vmalert-config
kubectl -n kubedoor rollout restart deploy/vmalert
```

数据库里三张大表的过期数据由 master 每天清理一次,保留天数在「系统管理 → 通用配置」的数据保留里调:

| 配置项 | 表 | 默认 |
|---|---|---|
| K8S 事件保留天数 | K8S 事件 `k8s_events` | 90 天 |
| 指标告警保留天数 | 告警记录 `k8s_pod_alert_days` | 365 天 |
| 高峰期资源保留天数 | 高峰期资源快照 `k8s_resources` | 365 天 |
| 审计日志保留天数 | 操作审计 `audit_logs` | 180 天 |

设为 `0` 表示不清理。另外「AI 对话检查点保留天数」(默认 7 天)由 kubedoor-ai 每 6 小时清理一次:企微里再也不会继续的旧 AI 对话删除它的检查点(LangGraph checkpoint),会话和消息记录保留。

节点终端(Nodes 页的「终端」)会在该节点所在集群的 `kubedoor` 命名空间临时起一个特权 pod,默认镜像 `registry.cn-shenzhen.aliyuncs.com/starsl/alpine:3` 已内置在 agent 里。集群拉不到这个镜像时,在「系统管理 → 通用配置」设置节点终端镜像(需含 `nsenter`,比如内网仓库里的 alpine),之后开终端时由 master 下发给 agent,不用改各集群的 agent。

当然,改 `kubedoor.conf` 后重新跑 `./install.sh master` 也可以,是幂等的。但重跑会用模板覆盖上面手工 `kubectl edit` 过的 ConfigMap,想长期保留的改动要同时写进 `kubedoor.conf` 或 `src/kubedoor-setup/resources/manifests/` 下对应的模板;而且只改配置、镜像 tag 没变时 Pod 不会自动重启,仍要按上面的命令重启对应组件。

---

## 安全建议

- **上线前改掉内置账号的出厂口令。** `kubedoor`(出厂口令 `kubedoor`)首次登录会被强制改密;内置 Agent 账号 `Up4biLko1dNh` 的出厂口令 `qCa22jDkfc9y` 是公开的,请在「系统管理 → 用户与权限」里重置,再同步改各集群 agent 的 `MASTER_WS`,重跑 `./install.sh agent` 后执行 `kubectl -n kubedoor rollout restart deploy/kubedoor-agent`。还在用出厂口令的账号在用户列表里会标「出厂口令」。
- **生产环境在 Web 前面加 HTTPS。** 默认是 HTTP,登录口令、会话 Cookie、AI 请求里的模型 Key 都是明文传输。脚本不带 Ingress,请自己用 Ingress 或负载均衡终结 TLS;`/ws` 开头的几个路径是 WebSocket,AI 助手和 MCP 是长连接,代理要支持 Upgrade 并放宽读超时。TLS 在 nginx 前面的负载均衡上终结时,在「系统管理 → 通用配置」的登录与安全里把 Cookie Secure 设为 `true`,让会话 Cookie 只走 HTTPS。跨集群 agent 的 `MASTER_WS` 带着 Agent 账号口令,加了 HTTPS 后改用 `wss://`。
- **准入控制是 fail-closed 的。** 某个集群在 Web 上开了"准入控制"后,只要 agent、master 或数据库有一个不可用(包括升级重启期间),这个集群里没打 `kubedoor-ignore` 标签的命名空间(默认只有 `kube-system`、`kubedoor` 打了),Deployment 的创建、更新、扩缩容都会被拒绝。紧急情况下先删掉 webhook 恢复发布,事后再到 Web 上把"准入控制"关掉,让状态同步:
  ```bash
  kubectl delete mutatingwebhookconfiguration kubedoor-admis-configuration
  ```
- **卸载前先在 Web 上关闭各集群的"准入控制"。** `./install.sh uninstall agent` 不会删除上面这个 webhook,残留下来会继续拒绝该集群的 Deployment 变更。另外 `uninstall` 会连同 `kubedoor` 命名空间一起删除:单集群部署时卸载任一端都会把另一端一起删掉，旧版本遗留在该命名空间中的资源和 PVC 也会被删除；独立 Compose 部署的 PostgreSQL 和 VictoriaMetrics 不受影响。卸载控制端前先备份 Secret `kubedoor-ai-security` 和 `kubedoor.conf.ai-secrets`。

---

## 排查

**agent 连不上 master**

```bash
kubectl -n kubedoor logs -l app=kubedoor-agent --tail=50
```
重点看 `MASTER_WS` 地址通不通、里面的 Agent 账号口令对不对。口令错误或没带账号时 master 日志里会有 `[鉴权] 拒绝 agent 连接` 的提示;连续输错 5 次会锁 15 分钟,改对后等锁定过期即可。只有 Agent 账号(或系统管理员账号)能注册 agent,普通 Web 账号(包括集群管理员)会被拒绝。

**master 起不来**

```bash
kubectl -n kubedoor logs -l app=kubedoor-master --tail=50
```
最常见的是连不上数据库。master 启动时会建连接池并建表,连不上会直接退出。确认 `PG_HOST` 是 Pod 能访问的地址,以及数据库确实在监听 `0.0.0.0`。

**web 一直 CrashLoopBackOff**

```bash
kubectl -n kubedoor logs -l app=kubedoor-web --tail=30
```
nginx 启动时要解析上游 service 的域名。如果是刚部署的瞬间 service 还没建好,重启一两次会自己恢复;如果持续失败,看看是不是关了某个组件但 nginx 配置里还留着对它的引用。

**看板没数据**

- KubeDoor-Dash 查的是 PostgreSQL。高峰期数据由每天北京时间 01:00 的 `kubedoor-collect` CronJob 采集,新装的当天没有数据是正常的。想立刻采一次:
  ```bash
  kubectl -n kubedoor create job --from=cronjob/kubedoor-collect collect-now
  ```
  前提是在 Web 的"系统管理 → Agent管理"里给这个集群开了"自动采集"并设置了高峰时段。
- KubeDoor-K8S 和 KubeDoor-Node 查的是 Prometheus,没数据就去查 vmagent 有没有正常远程写。
- KubeDoor-AI(AI 用量看板)查的是 PostgreSQL 里 AI 助手每轮记录的用量(`kubedoor_ai_runs.usage`),升级到带这个看板的版本之后的对话才有数据。

---

## 从 2.0.x 升级到 2.1

2.1 把外部 MCP 并进了必装的 `kubedoor-ai`(它同时提供网页里的 AI 助手),升级时注意:

- `kubedoor.conf` 里的 `TAG_MCP` 不再使用；按 2.1 版本升级时，追加或更新 `TAG_AI="2.1.0"`，并同步其他 `TAG_*`。当前发布包的默认版本见 `deploy/install.sh` 顶部。`ENABLE_MCP` 在 2.0.x 里决定是否部署独立的 `kubedoor-mcp`,现在只控制 Web 是否对外开放 `/mcp`、`/sse`、`/messages`,默认 `true`。
- 改好 `TAG_*` 后重跑 `./install.sh master`,再到各集群重跑 `./install.sh agent`。脚本第一次装 2.1 时会生成 AI 密钥(`kubedoor.conf.ai-secrets` 和 Secret `kubedoor-ai-security`),记得和 PostgreSQL 数据一起备份。
- 脚本只做 `kubectl apply`,不会删除 2.0.x 留下的 `kubedoor-mcp`,装完手动删掉:
  ```bash
  kubectl -n kubedoor delete deploy/kubedoor-mcp svc/kubedoor-mcp
  ```
- 外部 MCP 客户端的地址改为 `http://<节点IP>:<Web的NodePort>/mcp`(Streamable HTTP),原来的 `/sse` 仍然兼容。需要批准的操作会返回待批准动作和 Web 链接,在 Web 上批准后才执行。

## 从 2.1.x 升级到 2.2

2.2 把登录与权限从 nginx basic auth 改为由 master 统一管理（本地账号 + LDAP，按 K8S 集群授权）。

1. 切到 `2.2.0` 标签的代码（`git checkout 2.2.0`，当时的旧脚本在 `deploy/` 目录），在 `kubedoor.conf` 中追加或更新 `TAG_MASTER`、`TAG_AGENT`、`TAG_WEB`、`TAG_AI` 为 `2.2.0`（告警服务这一版没有变化，`TAG_ALARM` 保持 `2.1.0`）。
2. 原 `WEB_AUTH_USERS` / `WEB_RW_USERS` 不再生效（安装时会提示）。执行 `./install.sh master` 后用内置管理员 `kubedoor` 登录，在「系统管理 → 用户与权限」重新建账号，或在「LDAP 设置」接入 LDAP 后按集群授权。
3. agent 一律要带内置 Agent 账号 `Up4biLko1dNh`：同集群 agent 的 `MASTER_WS` 改成 `ws://Up4biLko1dNh:<口令>@kubedoor-master.kubedoor`，再到各集群执行 `./install.sh agent`。跨集群 agent 如果沿用出厂口令，`MASTER_WS` 不用改；以前改过这个账号口令的，升级前在 `kubedoor.conf` 里把 `KUBEDOOR_INIT_AGENT_PASSWORD` 设为原口令（只在首次创建账号时生效）。来不及一起改时，可先设 `AGENT_AUTH_REQUIRED="false"` 过渡，改完再改回 `true` 并重跑 `./install.sh master`。
4. Grafana 改为 auth proxy 接入：KubeDoor 系统管理员是 Admin、其他人是 Viewer，并且只对能看到全部集群的账号开放。

详见上文[账号与权限](#账号与权限)。

## 从 2.2.x 升级到 2.3

2.3 新增 CoreDNS 管理和企微智能机器人，重构了 Istio VirtualService 管理，并增强了 AI 助手；`kubedoor.conf` 不需要新增配置。

1. 切到 `2.3.0` 标签的代码（`git checkout 2.3.0`，当时的旧脚本在 `deploy/` 目录），在 `kubedoor.conf` 中追加或更新 `TAG_MASTER`、`TAG_AGENT`、`TAG_WEB`、`TAG_AI` 为 `2.3.0`（告警服务没有变化，`TAG_ALARM` 保持 `2.1.0`），执行 `./install.sh master`。master、web 和 AI 这一版要一起升级（新的 AI 依赖 master 的新接口），这一步会一起完成；同时会在 `kubedoor-config` 里加上 `RETENTION_AI_CHECKPOINT_DAYS`（企微旧对话的检查点保留天数，默认 7），并给 Grafana 导入「KubeDoor-AI」用量看板。
2. agent 只需更换镜像：在「系统管理 → Agent管理」勾选集群「批量更新」到 `2.3.0`，或到各集群重跑 `./install.sh agent`。CoreDNS 管理与网络测试、Istio 的从集群删除 VirtualService 和查看完整现状都需要新版 agent（旧版会提示先升级）；定时 / 周期执行的「临时扩容」、准入控制对直接改副本数的改写也需要新版 agent（旧版不会提示：定时任务到点按普通扩缩容处理，直接改副本数仍会放行）。
3. Istio VirtualService 管理改为按「Istio组」管理：master 启动时会删除 2.2 试用版的旧表（`vs_global`、`vs_http_routes`、`k8s_cluster`），集群里的 VirtualService 不受影响；升级后在「资源管理 → ISTIO管理」菜单的全局 VirtualService 管理页建组，「刷新现状」后重新纳管即可。
4. 企微智能机器人由 kubedoor-ai 主动连接企业微信，需要能出站访问企业微信；不配置不影响其他功能。
5. **准入控制的行为变化**：管控命名空间里用 `kubectl edit/patch/apply` 直接改受管控服务的 `spec.replicas`，以前按请求的值放行、到下次发布或重启才恢复，升级 agent 后会立即改回管控值（和 `kubectl scale` 一样）。要长期改副本数请修改「指定Pod」，短时扩容用「临时扩容」。
6. AI 助手的系统提示和工具有变化，升级后每个已有会话的下一次请求不会命中模型的前缀缓存（只发生一次）。

从 2.3 起，已有 Kubernetes 控制端可以直接用 [deploy/install.sh](../../deploy/install.sh) 的 `upgrade` 升级（见[部署文档](../../deploy/README.md#更新已有控制端包括-230)）。

---

## 和旧版 Helm 安装的区别

如果你见过老的 `helm-kubedoor`,这些地方变了:

| | 旧版 Helm | 现在 |
|---|---|---|
| 数据库 | ClickHouse(装在 K8S 里)+ MySQL | PostgreSQL 18,独立 docker compose,也可用现成的 PG |
| 注入给 master 的变量 | `CK_*` / `DB_*` | `PG_*` |
| Grafana 数据源 | ClickHouse 插件 + Prometheus | PostgreSQL(内置)+ Prometheus,不再需要装插件 |
| 部署方式 | `helm install` | `./install.sh master` |
| MCP 暴露 | NodePort 直连,无认证 | ClusterIP,经 Web 由 master 校验独立 MCP Token(Bearer)并按集群授权 |

旧版 Helm chart 注入的还是 `CK_*` 变量,而现在的代码只读 `PG_*`,**用旧 chart 装出来的 master 连不上数据库**,不要混用。

因为数据库换了,旧数据不能直接沿用,这套部署是按全新安装设计的。
