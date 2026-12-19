# Agent 网页安装方案与实现

在「系统管理 → Agent管理」页（`/#/workbench/index`）完成目标 K8S 的接入。常规操作为：**上传 kubeconfig → 确认集群信息 → 安装并等待上线**。安装接口、后台任务、独立 Agent 凭据、共享模板及 vmagent 直连时序库均已实现；使用方式见 [安装说明](../../deploy/README.md)。

实现入口：master 的 `agent_install/`、Web 的 `views/workbench/AgentInstallDialog.vue`。上线需重新构建 master/Web 镜像并应用新版 master 清单；不要求预先安装 Agent 或启用 AI 功能。浏览器操作使用模拟接口验证，尚未对真实目标 K8S 执行安装。

## 1. 页面怎么简化

「系统管理 → Agent管理」页增加管理员可见的「安装 Agent」按钮，打开三步向导。

### 第一步：连接目标集群

- 上传 YAML / JSON kubeconfig。
- 只有一个 context 时自动选中；多个时默认选中 current-context，显示 context 与 API Server，允许切换。
- 点击「检测连接」，显示 Kubernetes 版本、集群身份、所需安装权限及已有安装情况。
- 文件只用于当前安装任务；不要求先有在线 Agent，也不要求开启 AI。

### 第二步：确认安装信息

| 字段 | 默认行为 |
| --- | --- |
| 集群唯一标识 | 根据 context 提供符合规则的建议值，允许修改，检查唯一性。对应现有 `K8S_NAME`，也是集群指标标签的值：安装的 vmagent 在 external_labels 里配置 `<集群指标标签 key>: <集群唯一标识>`，使用已有的 Prometheus / vmagent 时它们的 external_labels 下也要有这个键值对。对话框按通用配置的标签 key 和填写的标识显示实际的键值对，例如 `origin_prometheus: tx-flink-prod` |
| vmagent | 「安装 / 不安装」。安装时把指标写入通用配置里的远程写地址，并一起安装 kube-state-metrics；不安装时用已有的 Prometheus / vmagent 采集。通用配置里没有远程写地址时不能安装 |
| node-exporter | 只有自动检测：每个 Linux 节点上都已经有 node-exporter（用主机网络监听 9100）就不安装，否则安装；不单独选 |
| KubeDoor 连接地址 | 从通用配置的「KubeDoor 访问地址」自动带出，正常情况下不必修改，特殊网络可以直接改 |

集群别名不在安装对话框里填写：装好后在 Agent 列表的「别名」列编辑（会和其它集群的名称、别名查重）。网页安装不会改动已有的别名，重装集群时保留。

采集组件规则：

- kube-state-metrics 跟随 vmagent：装 vmagent 就一起装 `kubedoor/kube-state-metrics`；不装 vmagent 就不装 kube-state-metrics。页面不再单独选择 KSM。
- vmagent 的 `kube-state-metrics` 抓取任务写死 `kubedoor` 命名空间和 `kube-state-metrics` Service，只抓 8080 端口（8081 是它自身的运行指标，不抓）；不再按集群里已有的 KSM 做检测或改抓。
- node-exporter 永远自动检测：看每个 Linux 节点（`kubernetes.io/os=linux`，没有这个标签的也算）上有没有运行中、使用主机网络（`hostNetwork: true`）的 node-exporter。每个节点都有就复用；都没有就安装（DaemonSet，主机网络 9100 端口）；只有部分节点有时检测不通过，并列出是哪几个节点上没有发现，因为再装一份会在这些节点上端口冲突（两套都起不来）。vmagent 都是按「节点 IP:9100」去抓。
- 怎么认「节点上已经有 node-exporter」（只看 Pod 的 spec，预检是控制端经 API Server 做的，到不了节点的网络，没法直接探 9100 有没有人监听）。按顺序：
  1. 使用主机网络，并且声明了 `containerPort: 9100`，或启动参数里 `--web.listen-address` 指向 9100：最可靠，一定是它。
  2. 使用主机网络、什么端口都没声明，并且容器 / Pod / 镜像名里带 `node-exporter`：也认。`hostNetwork` 下不写 `ports` 照样能监听，prometheus-community 的 chart 默认就不暴露 containerPort；以前这种认不出来，会给每个节点再装一份，和原有的抢 9100 端口，两套都起不来（`listen tcp :9100: bind: address already in use`）。
  3. 声明了端口但不是 9100（例如 9101）、或不使用主机网络：不算，照常安装。vmagent 按 9100 抓，认成「已有」会抓不到它。
  预检的「采集组件」说明里会写认出来的节点数，其中几个是按第 2 条认的。按第 2 条认的有可能是别的端口：装了 vmagent 时，安装后会验证节点指标的抓取，抓不到时安装结果显示「指标采集验证未通过」并指出 `k8s-node-exporter`。这时按 [FAQ「节点上已经有 node-exporter（走 HTTPS 或端口不是 9100）」](../FAQ.md) 改 vmagent 的抓取端口。
- 检测看不到节点上直接跑的 node-exporter 进程（不是 Pod，例如云厂商的主机监控）。这种情况下每个节点都没认出来，会照常安装并因为端口被占起不来；需要先处理掉节点上原有的进程，或者按上面的 FAQ 改 vmagent 的抓取端口后手动去掉 KubeDoor 的 node-exporter。
- 「不安装 vmagent」时用已有的 Prometheus / vmagent 采集，不等待本次指标写入。检测会查时序库（通用配置的查询地址）最近一天有没有 `<集群指标标签 key>: <集群唯一标识>` 的数据。有就通过；没有时列出时序库里这个标签已有的值（方便发现拼写不一致），提醒在已有的 Prometheus / vmagent 的 external_labels 下配置这个键值对；没有查询地址、连不上、认证失败时也只是提醒。这几种情况都不挡安装：Agent 本身不依赖指标，可以装好以后再改采集配置。

安装向导第 6 步（在本集群安装）的选项名称和这里一致（集群唯一标识；vmagent「安装 / 不安装」；node-exporter 自动检测）。装 vmagent 会一起安装 kube-state-metrics，不装 vmagent 时也不装 kube-state-metrics。

对话框显示「正在使用的通用配置」：远程写地址、对象存储上传地址（密码显示为 `******`）和镜像仓库，这些都不在对话框里填写。通用配置里还没有某一项时显示提醒「通用配置里还没有……。在系统管理 → 通用配置填写一次，以后安装 Agent 自动使用」；「去通用配置填写」在新标签页打开「系统管理 → 通用配置」，填完回到对话框点「重新读取」。没有远程写地址时不能安装 vmagent（vmagent 的「安装」不可选）；检测之后重新读取到的通用配置变了，要重新检测。

KubeDoor 连接地址、命名空间（固定为 `kubedoor`，不可修改）和 Agent 镜像版本（留空用发布包推荐的版本）直接显示在对话框里，没有折叠的高级设置。版本使用发布包的明确推荐值，不假设 Agent 与 master 的镜像标签总是相同。工作负载资源配额使用发布模板的默认值。

镜像仓库和 vmagent、kube-state-metrics、node-exporter 三个采集组件镜像取通用配置（「Agent 安装」分组，首次安装时由 `deploy/install.sh` 的镜像配置写入）。页面不支持指定镜像拉取 Secret，目标集群要能直接拉取镜像；安装向导第 6 步在本集群安装时，仍沿用引导时 `--image-pull-secret` 指定的 Secret。

「消息通知（可选）」（默认折叠）：IM 类型、机器人地址、默认 @ 人和「发送测试消息」，和「系统管理 → 消息通知」的全局配置是同一套表单。填了就在 Agent 上线后为这个集群加上「按集群单独配置」（已有该集群的单独配置时覆盖，全局配置和其他集群不动），不填就按消息通知现有的配置发送。这个集群已有单独配置时对话框会说明「该集群已有单独配置：企业微信（****a1b2），留空保持不变，填写则覆盖」。

- 检测时按消息通知页的规则校验（IM 类型、机器人地址、@ 人），不合格检测失败并说明是哪一项。
- 机器人地址只放进加密的安装材料，不出现在安装记录、页面、日志和审计里；检测之后页面只显示「已填写」，重新检测时留空沿用（换了 IM 类型要重新填写），点「不配置通知」去掉。
- 「发送测试消息」：填了机器人地址用填的；没填时测这个集群已有的单独配置。只保存在安装任务里的地址测不了，要重新填写。

提交前显示一份简短安装摘要：目标 API Server、集群标识、命名空间、连接地址、将安装/复用的组件、将授予的权限。当前 Agent 模板授予集群管理员级权限；当前 node-exporter 模板需要主机网络、主机进程空间和特权容器，这些应纳入权限与准入预检。

### 第三步：安装与结果

以可恢复的步骤列表显示进度：

1. 验证配置与权限。
2. 创建命名空间和访问凭据。
3. 应用 Agent 与选中的采集组件。
4. 等待工作负载就绪。
5. 等待 Agent 连接 master。
6. 验证新采集指标（安装了 vmagent 时；不装 vmagent 时跳过）。

成功后显示「Agent 已上线」并刷新当前管理列表。Agent 上线但采集失败时显示「Agent 已连接，指标采集异常」，保留可用的管理能力和具体失败原因。不能把 `kubectl apply` 成功或 Pod Ready 等同于完成接入。

Agent 上线后（第 5 步之后）顺带做两件事，结果各显示一行，失败都不影响安装：「AI Kubeconfig」（见下文凭据生命周期）；填了通知配置时的「消息通知」——写进消息通知的按集群单独配置，和页面保存共用一把锁、校验和加密规则相同，记审计 `notification.update`（detail 带 `source: agent-install`），写不进去时提示到「系统管理 → 消息通知」手动配置。

指标验证：Agent 上线后，master 每 3 秒查询一次时序库，要求 vmagent、kube-state-metrics、k8s-node-exporter、k8s-cadvisor 四个抓取任务在开始验证之后都有成功样本（`up == 1`，按集群标签和本次安装标识 `kubedoor_installation` 过滤），2 分钟内没齐就判定为部分成功（`partial`）。查询写成 `max by (job) (timestamp(up{…}) and (up{…} == 1))` 并带 `nocache=1`：

- VictoriaMetrics 对比较运算的结果取 `timestamp()`，得到的是按 5 分钟对齐的计算时刻，不是样本时间，写成 `timestamp(up{…} == 1)` 会让刚上线的集群在下一个 5 分钟整点之前一直验证不过；
- VictoriaMetrics 默认不返回最近 30 秒内写入的数据（`-search.latencyOffset`），`nocache=1` 让刚写入的样本马上可见。Prometheus 会忽略这个参数。

安装标识只打在这四个任务的 `up` 上：vmagent-config 里的 `relabel.yml` 由 vmagent 的 `-remoteWrite.relabelConfig` 在远程写之前加上。`up` 是 vmagent 自动生成的指标，抓取配置里的 `metric_relabel_configs` 对它不起作用；也不放 `external_labels`，那样这个集群的每条样本都会带上安装 UUID。

部分成功时，失败原因列出没采到新指标的抓取任务及已正常的任务；还能连接目标集群时，经 API Server 读取 vmagent 的 `/api/v1/targets`，带上每个抓取任务的目标数和最近一次抓取报错。

关闭弹窗或刷新网页不取消安装。再次打开时恢复任务进度；失败可查看错误步骤并重试，临时凭据过期后重新上传 kubeconfig。

- 部分成功的重试按钮是「重新验证指标采集」：Agent 已经上线，前几步不再执行，只重新查询时序库，不连接目标集群，也不需要安装凭据。
- 其他失败的重试按钮是「核对状态并重试」：用还没过期的临时凭据重新连接集群，复用同一个 Agent 账号。目标集群返回 401 时说明凭据已失效，提示重新上传 kubeconfig。
- 安装向导第 6 步在本集群安装的记录（kubeconfig 的 context 为 `in-cluster`）用的是安装向导签发的临时令牌，安装收尾时安装账号 `kubedoor-agent-installer` 连同令牌一起撤销，不能再用这条记录连接集群（已安装的 Agent 不受影响）。要重装或调整本集群的 Agent，点「安装新集群」上传 kubeconfig，或在 Agent 列表里对这个集群用「修复」。

### 修复 Agent（覆盖安装）

Agent 列表的版本号是一个菜单：更新、重启、修复。「修复」在 Agent 离线时也能用：先弹出检查，看各项是否正常，再从检查弹框的「修复（覆盖安装）」进入安装对话框的修复模式。
勾选多个集群后还可以点「批量修复」：用每个集群保存的 AI Kubeconfig 逐个创建并开始修复任务，没有 AI Kubeconfig 的集群会跳过；目标集群里有脚本安装的 Agent 时，勾选「强制覆盖已有 Agent 资源」后再开始。修复进度和结果直接显示在弹框里，不用再去安装 Agent 对话框看。同时最多执行 5 个集群的安装 / 修复（「重新验证指标采集」也占名额），多出的排队等候。

检查（`GET /api/admin/agent-health?env=`，master `agent_install/health.py`）都是只读的，每一项单独限时、单独兜底，一项出错不影响其他项。经 Agent 的几项用的都是现有接口（和页面经 master 转发一样带 `env`，Agent 的不少接口没有它会报「缺少必要参数」），旧版 Agent 也能检查；Agent 离线时这几项跳过。

| 分组 | 检查 | 怎么查 |
| --- | --- | --- |
| Agent 与连接 | 连接控制端 | 是否在线、最后心跳 |
| | Agent 版本 | 和推荐版本比；旧版说明缺哪些功能（AI 经 Agent 执行、AI 查询数据库 / Redis / ES、运维通知按集群选群） |
| | K8S API 访问 | 经 Agent 列出命名空间 |
| | Pod 管理服务 | 经 Agent 调一次 pod-mgr；没有响应时 Pod 日志下载、删除 / 隔离 Pod、Java 诊断不可用 |
| | 准入控制 | 页面上开着时，核对集群里的 `kubedoor-admis-configuration` 还在；不在时提示把开关关掉再打开 |
| 组件 | kubedoor-agent、vmagent、kube-state-metrics、node-exporter | 经 Agent 全集群列一次 Pod，按名字认出各组件（不管装在哪个命名空间、是不是随 Agent 安装的，例如 `monitoring/prometheus-node-exporter`），说明在哪个命名空间、Pod 就绪数、累计重启次数和卡住的原因（CrashLoopBackOff、ImagePullBackOff、上次退出原因等）。kube-state-metrics、node-exporter 再对照时序库里有没有它的指标：Pod 正常但没有指标，说明采集没抓它或 external_labels 的集群名不对；集群里找不到但时序库有指标，说明在集群外采集。没有 vmagent 时说明采集用的是哪个 Prometheus。Agent 实际所在的命名空间按 kubedoor-agent 的 Pod 定；Pod 太多、全集群列不出来时只查 Agent 的命名空间 |
| 数据上报 | K8S 事件上报 | 数据库里最近 24 小时这个集群最新事件的时间，1 小时内算正常（集群很安静时也可能很久没有事件） |
| | 指标采集 | 时序库最近 10 分钟有没有这个集群的 `kube_pod_info`（kube-state-metrics）、`node_uname_info`（node-exporter）、`container_cpu_usage_seconds_total`（cAdvisor），一次查询，带 `nocache=1` |
| 修复 | AI Kubeconfig | 有没有保存，修复时直接用它连接集群 |

覆盖安装：

- 集群唯一标识固定为这个集群；命名空间固定为 `kubedoor`，页面不能改，服务端也拒绝其它命名空间。预检时服务端也拒绝改了集群标识的请求。
- 集群在「AI Kubeconfig」列保存了 kubeconfig 时（`POST /api/admin/agent-installations/repair`），master 经 kubedoor-ai 的内部接口 `GET /api/ai/internal/connections/{env}/kubeconfig`（nginx 对外一律 404，只认系统管理员身份）取回明文，和上传的一样只放进加密的安装材料，对话框直接进入「确认信息」。每个集群只存一份，不管是安装时自动配置的（Agent 服务账号，集群管理员权限）还是手动上传的都用；权限不够或令牌失效（例如坏的正是 Agent 服务账号）时检测会报错，回到第一步上传另一份。没有保存、kubedoor-ai 连不上或解不开时停在第一步上传（`inspect` 带 `repair_env`）。
- 预填参数沿用这个集群上次网页安装的 vmagent 选择和 KubeDoor 地址，命名空间固定为 `kubedoor`，Agent 版本用推荐版本；KSM 跟随 vmagent，node-exporter 自动检测；脚本装的集群没有记录，用默认值。通用配置里已经没有远程写地址时 vmagent 改为不安装（KSM 也不装）。批量修复弹框默认沿用各集群上次的 vmagent；勾选「补装 vmagent 和 kube-state-metrics」会直接覆盖 vmagent 的默认抓取配置，KSM 的命名空间固定 `kubedoor`。
- 预检不按「这个集群标识已有 Agent 登记」拒绝，改为在目标集群里找集群名为它的 Agent（全集群按名称列出 ConfigMap `kubedoor-agent-config`）：
  - 找到：只接受 `kubedoor` 命名空间；现有 Agent 在其它命名空间时拒绝修复，提示先迁移到 `kubedoor` 或卸载后重装。脚本装的照常要「强制覆盖安装」确认。同名的有两套时要先删掉多余的。
  - 没找到：命名空间里放着别的集群的 Agent 时拒绝；以前在这个集群网页安装过（集群 UID 一致）就按记录重装；都没有时列进强制覆盖清单，确认 kubeconfig 连的确实是这个集群后才继续。
  - 这个集群标识以前装在另一个集群（kube-system UID 不同）上时：旧 Agent 已离线则列进强制覆盖清单（确认后删除旧记录再重装）；旧 Agent 在线时照旧拒绝。
- 之后的检测、安装、等待上线和普通安装一样。开始安装前会再核对一次，Agent 在这期间离开 `kubedoor` 命名空间就停下，要求重新检测。
- 这个集群有正在执行的安装或修复时，点「修复」直接显示那个任务的进度。建修复任务记审计 `agent.repair.start`（detail 带来源 `ai-connection` / `upload`），之后的开始、结束和安装一样记 `agent.install.start` / `agent.install.finish`。

### 旧安装记录冲突：删除旧记录并覆盖安装

预检会核对控制端 `agent_installations` 表里的历史记录（同一个集群标识 `env`，或同一个集群 UID `target_uid`，状态不是 `draft` / `expired`）：

- 同名集群的 Agent **在线**、或已有安装任务正在执行：照旧直接拒绝，不能强制覆盖（另一个集群可能还在使用这个标识）。
- 冲突记录对应的 Agent **已离线**：把旧记录列进强制覆盖清单，确认后删除旧记录再安装。安装开始前会再核对一次；这期间旧 Agent 又上线就停下。
- 删除安装记录只删控制端的历史，不会删除集群里正在运行的 Agent；正在执行的安装任务不会被删除。删除后这个集群的「修复」会按新安装处理。

Agent 管理页版本号菜单里新增「删除安装记录」（仅系统管理员）：删除这个集群标识的全部非 `running` 安装记录，正在执行的任务只提示不删。接口是 `DELETE /api/admin/agent-installations?env=<集群标识>`（按标识删全部）和 `DELETE /api/admin/agent-installations/{id}`（删单条），只有系统管理员能用，记审计 `agent.install.delete`。

### 清理重复组件

「系统管理 → Agent管理」页的「组件」列会标出重复安装的组件，例如 `vmagent ×2`：KubeDoor 装在 `kubedoor` 命名空间的一套，加上集群里原有监控栈的一套，数据会重复采集。勾选集群后点「清理重复组件」，选择范围：

| 范围 | 删除 | 保留 |
| --- | --- | --- |
| 清理 kubedoor 命名空间的重复组件 | KubeDoor 安装的那套 | 其他命名空间里已有的 |
| 清理非 kubedoor 命名空间的重复组件 | 其他命名空间里的那几套 | KubeDoor 安装的 |

先「检查」：逐个集群列出要删的资源，以及跳过的组件和原因。勾选确认后再点「开始清理」，只删检查时列出的资源：按 uid 核对，删除请求带 uid 前置条件，检查之后有变化的跳过。同时最多处理 5 个集群。接口是 `POST /api/admin/agent-installations/components/dedupe`，只有系统管理员能用；`dry_run` 默认为只检查，执行时要带 `confirm`（要删资源的 uid 列表）。连接集群用的是保存的 AI Kubeconfig，先核对连的确实是这个集群；执行时记审计 `agent.components.dedupe`。

- 只处理 vmagent、kube-state-metrics、node-exporter，而且 kubedoor 和其他命名空间两边都有才算重复，永远不删最后一套。以下几种只列出来，需要手动处理：
  - kubedoor-agent 的重复：另一个可能连着别的控制端，删掉后遗留的准入 webhook 配置还可能拦住全集群的 Deployment 变更；
  - Prometheus 服务端；
  - 两套都在同一边的重复。
- 删一套 = 工作负载 + 只有它在用的 Service、ConfigMap。ConfigMap 先备份到同一命名空间（`kubedoor-backup-configmap-<名称>-<时间>`，每个保留 20 份），备份失败就什么都不删。kubedoor 里安装器建的 ServiceAccount 一起删；其他命名空间的 ServiceAccount、RBAC、Secret、PVC 都不动。
- 由 operator（有 ownerReferences）、集群插件管理器（`addonmanager.kubernetes.io/mode: Reconcile`）、Argo CD、Flux 管理的跳过，因为删了会被重建或同步回来。Helm 装的照删，但会提示下次 `helm upgrade` 会装回来，建议用 `helm uninstall`。
- 留下的那套必须能用：
  - 删 kubedoor 里的：另一套要全部就绪。KubeDoor 的 vmagent 还留着时，留下的 kube-state-metrics 要有 vmagent 能抓的 Service（`app.kubernetes.io/name=kube-state-metrics` 标签、8080 端口），留下的 node-exporter 要在所有 Linux 节点上用主机网络监听 9100。
  - 删其他命名空间的：kubedoor 里的 vmagent、kube-state-metrics 要全部就绪。node-exporter 不要求：两套抢 9100 端口时 kubedoor 那套多半起不来，删掉另一套后会自动恢复。
- 删掉 KubeDoor 的 vmagent 后，这个集群的指标只靠另一套采集器写进时序库，检查结果里会醒目提示。
- 清理后对 KubeDoor 自身配置的联动：
  - KubeDoor 的 vmagent 正在抓的那套 kube-state-metrics 被删时，改成抓留下的那套（vmagent-config 先备份），并重启 vmagent；
  - 删了 kubedoor 里的组件时，同步修改这个集群上次安装的采集选项（vmagent 改为不安装，kube-state-metrics 跟随 vmagent 改为不安装，node-exporter 改为自动检测），以后修复不会再装回来。

### 清理非 kubedoor 命名空间的采集组件

组件列弹层里（单个集群）或勾选集群后的「清理非 kubedoor 组件」按钮：删除所有非 kubedoor 命名空间里的 Prometheus、vmagent、kube-state-metrics、node-exporter（Deployment / DaemonSet / StatefulSet），以及只给它们用的 Service、ConfigMap。不要求 kubedoor 里有对应组件；ConfigMap 先备份；ServiceAccount、RBAC、Secret、PVC 不动。operator / 集群插件 / Argo CD / Flux 管理的跳过，Helm 装的照删并提示。清理后 kubedoor 里没有 vmagent / Prometheus 时会提醒监控没有数据。

「仅看非 kubedoor 组件」勾选项：只显示组件列里存在非 kubedoor 命名空间采集组件的集群。

接口同 `POST /api/admin/agent-installations/components/dedupe`，`scope=foreign`；`dry_run` 默认只检查，执行时带 `confirm`（要删资源的 uid 列表）。连接集群用的是保存的 AI Kubeconfig，先核对连的确实是这个集群；记审计 `agent.components.foreign`。

## 2. 只填一个 master 地址

**用户只配置一个 KubeDoor 连接地址，系统即可生成控制连接；vmagent 直连通用配置里的时序库。** VictoriaMetrics 在 `deploy/victoria-metrics/` 独立部署，或使用已有时序库。

地址和凭据的分工（都在「系统管理 → 通用配置」，存控制端数据库，改了下一次安装 / 检测就用新的）：

- 「查询地址」为控制端查询时序库的地址，安装最后一步验证指标采集用它。
- 「远程写地址」为时序库完整写入地址（网页安装向导第 3 步的远程写地址，带账号口令，加密保存），网页安装 Agent 时各集群的 vmagent 直连它，所以它必须能从各业务集群访问。master 只在内部和加密的安装材料里使用，返回给浏览器的一律脱敏。
- 安装时把写入地址里的账号口令拆出来，放进目标集群的 Secret `kubedoor-metrics-credentials`，vmagent 用 `-remoteWrite.basicAuth.username` 和 `passwordFile` 认证，口令不出现在启动参数里。
- 网页安装不能为单个集群覆盖写入地址。脚本安装启用 vmagent 时需要显式填写可达的 `REMOTE_WRITE_URL`。

通用配置的「KubeDoor 访问地址」作为「Agent 可访问的 KubeDoor 地址」的默认值。未配置时可用浏览器当前地址提供建议，但不能认定该地址在目标集群中可达，例如浏览器可能使用本机 port-forward。

假设填写 `https://kubedoor.example.com`、控制端的写入地址为 `http://monit:<口令>@192.0.2.11:8428/api/v1/write`：

| 用途 | 自动生成的地址 |
| --- | --- |
| Agent 控制连接 | `wss://kubedoor.example.com/ws` |
| vmagent 指标写入 | `http://192.0.2.11:8428/api/v1/write`（账号 `monit`，口令在 Secret 里） |

当前 Agent 会自行在 `KUBEDOOR_MASTER` 后追加 `/ws`，所以写入其环境变量的应是 WebSocket 基础地址，避免重复 `/ws`。使用 URL 解析器转换 `http → ws`、`https → wss`，保留显式端口，去掉浏览器 hash、查询参数和登录路径。当前入口按域名根路径部署；若后续支持子路径部署，需要同时配置代理与路径前缀，不能仅在表单里拼接。

指标不经过 KubeDoor：vmagent 直接远程写时序库，不给 Web 入口和 master 增加指标流量和鉴权请求，Web 或 master 重启也不影响指标写入。早期测试版本曾有一个经 Web 入口转发的 `/agent/metrics/write` 指标网关，已删除；用它装过的 Agent 需要重新安装，或手工把 vmagent 的 `-remoteWrite.url` 改成时序库地址。

管理员在首次安装向导中配置时序库及认证（向导把它写进通用配置），之后在「系统管理 → 通用配置」修改；旧配置式部署在 `kubedoor.conf` 中配置 `METRICS_WRITE_URL`（升级时导入通用配置），例如独立单机 VM 使用 `http://monit:<URL编码口令>@<VM宿主机IP>:8428/api/v1/write`。读地址与写地址可能不同，不能互相替代。VM 的镜像、存储、端口和账号由其独立目录的 `.env` 管理。通用配置里没有远程写地址时不能安装 vmagent，不安装 vmagent 时不要求写入地址。已装集群的 vmagent 不会跟着通用配置变：改了远程写地址后，已装的集群要重新安装 Agent 才会改用新地址。

### 对象存储上传地址

jmap dump、jstack、JFR 的诊断文件由 pod-mgr 用 curl 上传到「对象存储上传地址」（通用配置，可选，可带账号密码，加密保存）。网页安装不再把它写进 Agent 的 Secret（`OSS_URL` 为空串），而是由 master 每次转发 `/api/pod/*` 时带上：

1. master 在发给 Agent 的 WebSocket `request` 消息里加顶层字段 `oss_url`（没配置为空串，master 打日志时换成 `***`）；
2. Agent 主进程转给本机 pod-mgr 时，消息里有这个字段（即使是空串）就加请求头 `X-Kubedoor-Oss-Url`，不写进日志；
3. pod-mgr 有请求头就用它（空串表示控制端没有配置：dump、JFR 直接返回「控制端没有配置对象存储上传地址，请在系统管理 → 通用配置填写」，不暂停 JVM、不开飞行记录；jstack 照样返回线程栈，只是不写文件、不上传），没有请求头（旧 master）就用环境变量 `OSS_URL`。上传命令的日志和错误信息里地址的密码显示为 `******`。

所以改了通用配置所有集群马上生效；旧 Agent 不认识这个字段，继续用安装时写入的地址，旧 master 不带这个字段，新 Agent 用环境变量，两种组合都能用。

## 3. 安装由谁执行

```mermaid
flowchart LR
    B[浏览器安装向导] -->|上传 kubeconfig / 查看进度| M[master 安装服务]
    M -->|创建安装资源| K[目标 K8S API Server]
    K --> A[Agent / 采集组件]
    A -->|WebSocket 主动连接| W[Web 统一入口]
    W -->|控制连接| M
    A -->|remote write 直连| V[时序库]
```

安装期间要求 **master 能访问目标集群 API Server**，且 kubeconfig 中的地址和认证能在 master 环境使用；浏览器电脑能够 kubectl 并不代表 master 能访问。运行期间仍然由 Agent 主动访问 KubeDoor，vmagent 直接访问时序库。目标集群到 master、到时序库的连通性必须从目标环境验证，不能由 master 对自身地址的检测代替。

对于 API Server 不向 master 开放的集群，保留 `tools/legacy-install/` 中的脚本安装，后续可以增加「下载安装 YAML」作为同一份安装计划的出口。网页直接安装不会自动穿透目标集群网络。

安装服务放在 master，使用 `/api/admin/agent-installations`，按现有规则限制系统管理员。现有 AI kubeconfig 界面可以复用上传、context 选择与错误提示组件，底层可复用 `kubedoor_tools.config.parse_kubeconfig`；但 AI 连接接口要求集群已登记，不能作为首次安装 API。

master 当前未安装 Kubernetes SDK / kubedoor-tools，落地时需要补齐依赖。使用独立配置的 Kubernetes API 客户端，不改变进程全局 Kubernetes 配置；不将 kubeconfig 内容拼进 shell 命令，也不让安装流程执行上传文件里的 `exec` 认证插件。

## 4. 后端最小接口

| 接口 | 作用 |
| --- | --- |
| `POST /api/admin/agent-installations/inspect` | 上传 kubeconfig，创建有时效的草稿，返回 context 与非敏感摘要；带 `repair_env` 时建修复任务 |
| `POST /api/admin/agent-installations/repair` | 修复：用这个集群的 AI Kubeconfig 建修复任务；正在安装时返回那个任务；没有能用的 kubeconfig 返回 `task: null` 和原因 |
| `GET /api/admin/agent-health?env=` | 修复弹框里的检查 |
| `POST /api/admin/agent-installations/{id}/preflight` | 确认 context/参数，检测权限、冲突，生成安装计划 |
| `POST /api/admin/agent-installations/{id}/start` | 按已确认的计划启动安装；使用幂等键 |
| `GET /api/admin/agent-installations/{id}` | 获取状态、逐步进度和脱敏错误 |
| `POST /api/admin/agent-installations/{id}/retry` | 重新核对当前状态后重试，不能盲目重复执行 |

修改参数或切换 context 后必须重新预检。启动时绑定确认过的配置版本与目标集群身份，防止预检后实际装到另一个目标。

任务及每步结果存 PostgreSQL。至少记录操作者、集群标识、目标集群身份、安装参数摘要、模板版本、资源清单、状态、时间和脱敏错误；临时 kubeconfig 单独加密保存。用目标集群身份和集群标识加锁，避免两个页面并发安装。

master 重启后，未结束任务标记为待核对；重连目标集群检查已存在资源与上线状态，再恢复或报告中断，不自动删除资源、不直接宣布失败后重新创建一套。

## 5. 模板、权限与凭据

### 共用一份安装定义

沿用 `src/kubedoor-master/agent_install/manifests/` 的五份资源定义，不另造一套前端 YAML，也不为网页安装引入 Helm。

将 Agent 参数默认值、校验和渲染抽成可由 master 与脚本共同使用的模块；随 master 镜像打包模板及发布清单。脚本成为同一渲染器的命令行入口，安装目标和安装结果应一致。master 不能假设运行容器里能读到部署机器上的 `deploy/kubedoor.conf`。

发布清单提供推荐 Agent 版本；通用配置提供指标标签键、镜像仓库和采集组件镜像、入口地址、时序库远程写地址和对象存储上传地址，消息通知页提供通知配置。正常安装不让用户逐项抄写这些值。

使用 Kubernetes API 按 Namespace → RBAC/Secret/ConfigMap → Service/工作负载顺序应用。采用 Server-Side Apply，固定 field manager；对外部管理字段发生冲突时明确报告，不默认强制接管。给配置增加摘要 annotation，使配置/Secret 变更能触发所需的滚动更新。

### vmagent 额外抓取任务（采集任务配置）

vmagent 统一安装在 `kubedoor` 命名空间。除安装清单里的 6 个内置抓取任务（vmagent、k8s-node-exporter、k8s-kubelet、k8s-cadvisor、kube-state-metrics、k8s-pods-jvm）外，管理员可以在「系统管理 → 采集任务配置」页管理额外的抓取任务：

- **内置任务**：安装清单里的 6 个任务（vmagent、k8s-node-exporter、k8s-kubelet、k8s-cadvisor、kube-state-metrics、k8s-pods-jvm）在「内置任务」页签只读查看，不能编辑；如果集群里的内置任务被改过，可以点「下发到集群」按当前模板恢复（KSM 跟随 vmagent 固定在 kubedoor 命名空间）。
- **公共任务**：所有集群一样，写进每个集群 `kubedoor/vmagent-jobs` 的 `common.yml`。
- **独立任务**：每个集群独有，写进 `cluster.yml`。下发独立任务时会把公共任务一起写进去（两个文件在同一个 ConfigMap 里）。
- 只管理 `scrape_configs`（抓取任务）：每项至少有 `job_name`，同一个集群里公共任务和独立任务的 `job_name` 不能重复，也不能和内置任务重名；不支持 `global`、`remote_write` 等其他配置。
- 保存只写控制端（`auth_settings` 的 `vmagent_jobs`），点「下发」才经 Agent 更新目标集群的 `vmagent-jobs` ConfigMap。下发公共任务可以选择多个集群；离线的集群会报错，明确「不安装 vmagent」的集群会跳过。
- 安装模板里 `scrape.yml` 通过 `scrape_config_files: [/config/jobs/*.yml]` 加载这两个文件，并给 vmagent 加了 `-promscrape.configCheckInterval=30s`，所以只更新 ConfigMap 时不用重启，约 1 分钟内自动加载。旧安装（模板里还没有这些）第一次下发时，Agent 会自动补上 `scrape_config_files`、挂载和参数，并重启一次 vmagent。
- 如果 vmagent Deployment 里已有同名卷 `vmagent-jobs`，但来源不是 `vmagent-jobs` ConfigMap，Agent 会直接把该卷的来源覆盖为 `vmagent-jobs` ConfigMap（清掉原来的 emptyDir / secret / 其它 ConfigMap 等来源），改好 `/config/jobs` 挂载并重启 vmagent；下发结果里会说明已覆盖。这个卷如果还被别的容器使用，也会一起变成这个 ConfigMap。
- 抓取任务里如果需要账号密码，建议用 `password_file` / `bearer_token_file` 引用集群里的 Secret，不要直接写明文口令；Agent 日志不记录下发的 ConfigMap 原文。
- 「下发状态」按最近一次下发的内容摘要判断是否同步；在集群里直接改过 ConfigMap 时这里看不出来，重新下发即可覆盖。状态页支持勾选多个集群，批量下发内置 / 公共 / 独立任务；单集群的三个操作都是按钮。
- 修复 / 重装 Agent 时会保留集群里已有的 `vmagent-jobs` 内容，不会被模板里的空配置覆盖；清理 vmagent 组件时会一起删除。

### 预检与重复安装

- 检测 API 连通性、实际所需资源权限、ClusterRole/Binding 的授权约束、Pod 安全准入、同名资源和已有采集组件。
- 用 namespace UID 等目标集群身份辅助识别，不只比较 context 名或 API Server URL。
- 既检查 master 侧 `K8S_NAME` 唯一性，也检查目标集群现有 Agent 指向哪个 master、使用哪个标识。
- 网页安装的同一 Agent 支持重试和更新：当前控制端以前给同一个集群（同一集群标识、同一个 kube-system UID）装的资源直接更新。目标命名空间里已有、但不属于这次安装的 Agent 资源（另一项安装留下的，例如重装控制端前装的、安装记录已不在当前控制端；脚本安装的；集群名称不同的），预检一次列出全部资源和原因（`payload.takeover`），检查行带 `forceable: true`，报“目标集群已有 Agent 资源，不会直接覆盖”。管理员在确认框里看过清单后选择“强制覆盖安装”（预检请求带 `force: true`）才接管：安装时服务端应用加 `force=true`、接管其他字段管理器的字段，归属标签改成这次安装；开始安装前会再核对一次，预检之后才出现的资源仍需重新确认。控制端自己记录里的冲突不能强制覆盖：同名集群已在线、同一集群已用别的名称接入、已有安装任务在执行。Agent 清单里的集群级资源都带 `kubedoor-` 前缀，不会覆盖别的监控栈的同名 ClusterRole。
- 权限查询与 server-side dry-run 组合使用。新 Namespace 的 dry-run 不会真正创建它，后续命名空间资源的 dry-run 可能返回 404；应区分这一情况，并在开始安装、创建 Namespace 后完成剩余验证。
- 复用 KSM 时核对 Service 标签及抓取配置；复用 node-exporter 时核对实际抓取地址与可达性。不能只检测「有这个组件」。

### 凭据生命周期

- kubeconfig 仅接受可在服务端独立使用的内嵌凭据。沿用现有解析器对 `exec`、auth-provider、外部证书文件、tokenFile 的限制，返回可操作的中文提示。
- 临时 kubeconfig 加密保存并设置有效期；成功后删除，失败时短时保留以便重试。上传的 kubeconfig 本身不会保存为 AI 的长期连接配置。
- AI Kubeconfig 自动配置：Agent 上线后，master 读取目标集群 Secret `kubedoor-agent`（Agent 清单里 Agent 服务账号的长期令牌，权限与 Agent 相同），集群地址、CA 沿用这次安装的 kubeconfig，凭据换成这个令牌，交给 kubedoor-ai 测试连通后保存为该集群的「AI Kubeconfig」（context 名 `kubedoor-agent`，列里显示「自动配置」）。安装向导第 6 步在本集群安装时同样配置，临时安装令牌收尾时撤销不影响它。已有管理员手动上传的保留不变；重装时更新自动配置的那份。没配上（例如 kubedoor-ai 连不上该集群的 API Server）不影响安装，结果和原因显示在安装记录的「AI Kubeconfig」一行。AI 优先经在线 Agent 执行，Agent 离线或版本不支持时才用它直连。
- Agent 继续使用目标集群的 ServiceAccount，不把上传的管理员 kubeconfig 挂载进 Agent。
- 由安装服务为每个安装生成独立的 Agent 账号和随机口令，沿用现有 Agent 账号鉴权。当前代码允许多个 Agent 账号，但尚无账号与集群绑定；新增绑定记录并在 WebSocket 握手时校验，不能直接复用面向人类账号的集群权限。不得从密码哈希反取口令，也不得通过重置共用内置 Agent 账号影响已有集群。
- 敏感运行值写目标 Secret，保留 Agent 既有环境变量名称，无需增加一批新的 Agent 配置项。Agent 连接地址中的凭据正确 URL 编码；vmagent 认证使用独立的认证参数和 Secret 文件。对象存储地址不写进目标集群（见上文「对象存储上传地址」）。
- 上传接口、预检接口、安装任务日志和审计不得记录 kubeconfig/口令/通知机器人地址原文。特别处理 nginx 日志：当前普通 `/api` 日志包含请求体，新增安装接口必须使用脱敏日志规则。

### 失败处理

记录本次创建/更新的具体资源和归属标记。默认保留已安装部分并给出诊断与重试入口；需要清理时只处理确认属于当前任务的资源，不删除已有共享资源和命名空间。不能直接调用现有脚本卸载作为回滚，因为其资源集合含 Namespace。

更新凭据采用先创建并验证新凭据、确认 Agent 已使用后再撤销旧凭据的顺序。更新失败不得导致已运行 Agent 的凭据先失效。

## 6. 建议首版范围与验收

首版交付完整的管理员网页安装：独立安装 API、临时 kubeconfig、权限和冲突预检、模板共用、后台任务、状态恢复、vmagent 直连时序库、自动地址与凭据，以及 vmagent 安装 / 不安装选择（kube-state-metrics 跟随 vmagent，node-exporter 自动检测）。跨网络集群继续支持脚本；批量安装、云厂商动态登录插件和任意 Helm 管理可后续扩展。

验收重点：

1. 一个全新集群，只上传 kubeconfig 并确认集群标识，即可安装上线；关闭 AI 功能仍可执行。
2. HTTP NodePort / HTTPS 域名均可从同一入口派生正确的控制连接地址；vmagent 使用通用配置里的时序库远程写地址，不要求手填 VM 端口和密码。
3. API 不可达、权限不足、准入拒绝、镜像拉取失败、Agent 认证失败、指标写入失败分别显示准确步骤和原因。
4. 多 context 不会装错目标；标识重名、目标已有安装和重复点击不会产生第二套冲突资源。
5. 刷新网页或 master 重启后可继续查看并核对任务；失败重试不删除已有 namespace/业务资源。
6. 安装了 vmagent 时分别验证工作负载 Ready、专用 Agent 账号的新连接与真实心跳，以及带本次安装标签的新采集指标；不装 vmagent 时不等待新指标，改为检测时查时序库里有没有这个集群的指标。
7. kubeconfig/认证信息不进入响应、普通日志或审计明文；安装结束清理临时凭据。
8. 脚本与网页渲染结果一致；原有脚本安装的 Agent 仍正常连接，现有管理与镜像升级能力不受影响。

参考：

- [Kubernetes API 更新与 Server-Side Apply](https://kubernetes.io/docs/reference/using-api/api-concepts/)
- [vmagent 的 remote-write 认证参数](https://docs.victoriametrics.com/victoriametrics/vmagent/)
