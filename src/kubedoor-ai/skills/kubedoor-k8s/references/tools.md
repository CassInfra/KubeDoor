# 工具选择与调用参考

主 Agent、子 Agent、HTTP 调用方和外部 MCP 客户端统一使用 `kubedoor_tool(operation, arguments, k8s, source="auto", namespace=None)`。本轮系统会注入实际 `tool_catalog()`；外部 MCP 客户端读 `kubedoor://tools` 资源（`operation=clusters` 列出可访问的集群，不需要 `k8s`）。操作名、必填字段和参数类型以当前目录为准，不猜测 URL 或接口 body。

先匹配用户需求，再选择来源：

- `kubedoor`：已有 master、Agent、数据库和监控接口。适合的接口可用时优先使用，**既包括查询，也包括重启、扩缩容、定时和周期执行等业务操作**。
- `direct`：通过已配置 kubeconfig 调用实时 K8S SDK/CLI。
- `agent`：通过在线且支持通用工具的 Agent 执行 K8S API/CLI/Pod 命令，无需上传 kubeconfig。
- `auto`：目录 operation 优先使用 KubeDoor；通用 operation 在有 kubeconfig 时选择 direct，否则选择 agent。该选项不会把通用 `api`/`kubectl` 自动改写为业务 operation，因此仍须先选对 operation。

目录没有合适接口、资源类型不适用，或需要接口未提供的实时细节时，才用通用工具。失败的写操作不换通道重试，先读实际状态；用户指定的目标优先于页面默认值，当前集群不可覆盖。

## Deployment 重启、扩缩容与调度

下列重启和扩缩容操作均只支持 **Deployment**；`namespace`、`deployment` 可由明确的页面选择补全，用户在本轮参数中明确指定时采用用户目标。它们不支持 Pod、StatefulSet 或 DaemonSet。Pod 排障和删除使用相应 Pod 工具；不能把 Pod 名传给 Deployment 重启接口。

| 用户需求 | operation | 主要参数 |
| --- | --- | --- |
| 立即滚动重启 | `restart_deployment` | `namespace`、`deployment` |
| 指定日期时间重启一次 | `schedule_deployment_restart` | `namespace`、`deployment`、`run_at` |
| 每天、每周或按 Cron 周期重启 | `cron_deployment_restart` | `namespace`、`deployment`、`cron` |
| 立即扩缩容 | `scale_deployment` | `namespace`、`deployment`、`replicas`、`mode`（默认 `persistent` 永久，`temporary` 临时，见「花折资源管控」） |
| 指定日期时间扩缩容一次 | `schedule_deployment_scale` | `namespace`、`deployment`、`replicas`、`run_at` |
| 按 Cron 周期扩缩容 | `cron_deployment_scale` | `namespace`、`deployment`、`replicas`、`cron` |

`replicas` 为非负整数。`run_at` 是不带时区的 `YYYY-MM-DDTHH:mm`（也可用空格分隔日期和时间），表示北京时间（Asia/Shanghai）；不接受 `Z` 或 `+08:00` 等偏移。`cron` 使用五段表达式，顺序为分、时、日、月、星期，同样按北京时间解释，也支持目录允许的 K8S 标准宏。

定时和周期操作复用页面已有的 `POST /api/cron`，由服务构造与现有 Agent 匹配的请求，再由 Agent 创建任务。不要另行手写 CronJob、ServiceAccount/RBAC 或应用 YAML 来替代。

- Agent 创建的 CronJob 固定 `spec.timeZone: Asia/Shanghai`，按北京时间执行，与 Web 页面一致；用户给其它时区的时间先换算成北京时间。
- 该字段需要 K8S 1.25 及以上，旧版 Agent 或更老的集群会忽略它，此时按 CronJob 控制器的时区执行，所以注册后要回读核对。
- 单次任务的年份不由原接口强制执行，网关会拒绝已过去或不是该月日时分下一次到达的年份；沿用月日时分调度，不宣称跨年绝对时间保证。

例：“帮我每天凌晨2点重启 demo 的 deploy-demo-order”属于周期重启：

```json
{"operation":"cron_deployment_restart","arguments":{"namespace":"demo","deployment":"deploy-demo-order","cron":"0 2 * * *"},"source":"kubedoor"}
```

这里的 2 点是北京时间。“某日 2 点只重启一次”则使用 `schedule_deployment_restart` 和明确日期的 `run_at`，不要把它转成每日 Cron。

执行前确认目标 Deployment 和同名任务：`restart-cron-<deployment>`、`restart-once-<deployment>`、`scale-cron-<deployment>`、`scale-once-<deployment>`，都在 `kubedoor` 命名空间；同名任务先读现状，不能默认删除或覆盖。注册后用 `resource_content`（`namespace="kubedoor"`、`resource_type="cronjob"`、`resource_name` 为实际任务名）回读；没有此读取能力时用通用 API：

```json
{"operation":"api","arguments":{"method":"GET","path":"/apis/batch/v1/namespaces/kubedoor/cronjobs/restart-cron-deploy-demo-order"}}
```

核对 `spec.schedule`、`spec.suspend`、`spec.timeZone`（应为 `Asia/Shanghai`；缺少时提醒用户任务按 CronJob 控制器时区执行）和运行记录。注册成功不等于已重启，到点后仍需通过 Deployment 状态、Pod 或任务记录确认；无法回读时说明核验缺失。

## 花折资源管控（准入控制）

集群开启了准入控制、命名空间在管控列表里、并且服务已登记到管控表时，Deployment「受管控」：准入 webhook 会在创建、发布、重启、扩缩容时，把**副本数、第一个容器的 requests/limits、JVM 参数（-Xms/-Xmx/-Xss/-XX:MaxMetaspaceSize）**改写成管控表的值。所以受管控时直接改 K8S 不生效（K8S 照样返回成功），只能经管控表；不受管控时改管控表也不生效，只能直接改 Deployment。

修改这三类字段一律用下表的操作。网关先查管控状态再选执行方式，执行计划写明管控状态、当前值 → 目标值和副作用（需要批准时显示在审批卡片上）：

| 需求 | operation | 受管控时 | 不受管控时 |
| --- | --- | --- | --- |
| 扩缩容（默认永久） | `scale_deployment`，`mode=persistent` 或省略 | 先写管控副本数再扩缩，以后每次发布都按这个数 | 直接改副本数 |
| 临时扩缩容 | `scale_deployment`，`mode=temporary` | 只临时扩缩，下次发布或重启恢复为管控值 | 和永久一样 |
| 调整 requests/limits | `update_deployment_resources` | 只能改 limits（requests 由每日高峰期采集决定）；写管控表后立即滚动重启生效，`apply_now=false` 只保存 | 直接修改 Deployment，触发滚动更新 |
| 调整 JVM 参数 | `update_deployment_jvm` | 写管控表后立即滚动重启生效，`apply_now=false` 只保存 | 直接修改第一个容器的 args |
| 查是否受管控 | `deployment_control` | 返回状态、原因和管控值 | 同左 |

- 用户没说临时还是永久时按永久（省略 `mode`）。定时 / 周期扩缩容到点只能临时扩缩（CronJob 写不了管控表），受管控时不能传 `mode=persistent`；要长期改副本数用 `scale_deployment` 或 `resource_pod_count`。
- JVM 参数只能改第一个容器 args 以 `java` 开头、并且已经写明的选项；写在环境变量（如 `JAVA_OPTS`）或启动脚本里的，网关会拒绝并说明原因。
- 受管控时用 `kubectl`、`api`、`resource_apply` 直接改副本数、资源或 JVM 会被网关拒绝（结果必然被改回），不要换个工具再试。改镜像、环境变量等其他字段照常，但只要 Pod 模板变了，准入控制就会把副本数、资源、JVM 刷回管控值。
- 更新镜像、重启同样会刷回管控值：之前临时扩过的副本，发布或重启后会恢复，执行计划会列出，执行前要提醒用户。
- 管控表里没有该服务、集群又没开新服务免确认时，这个 Deployment 的创建和修改都会被准入控制拒绝，先用 `resource_control_add` 登记。已登记的服务用 `resource_config_update` 改管控配置（只保存，下次发布或重启生效），用 `resource_pod_count` 只改管控副本数。
- 写操作结果里的 `verification` 是执行后回读：`matched=false` 时如实告诉用户实际值和原因（例如「被准入控制改写成了管控值」），不能报告成已生效。

## KubeDoor 目录操作

先用目录找到已有能力，参数细节查本轮实际 schema。下表覆盖当前接入的业务工具：

| 需求 | operation 与含义 |
| --- | --- |
| 入库资源与历史 | `resource_inventory`：已采集 CPU/内存 requests、limits 与 JVM；`resource_history`：指定 `date` 的每日高峰快照；`resource_max_day`：采集记录最多的日期；`stored_namespaces`、`stored_deployments`：已入库名称列表，Agent 离线仍可查询 |
| 资源管控 | `deployment_control`：是否受管控、原因和管控值；`update_deployment_resources`、`update_deployment_jvm`：按管控状态调整资源和 JVM；`resource_config_update`、`resource_pod_count`、`resource_control_add`：只改管控表（修改已登记服务的配置、只改管控副本数、登记新服务）。生效规则见「花折资源管控」 |
| 监控 | `deployment_metrics`：工作负载资源指标；`metrics`：自由 MetricsQL/PromQL；`node_resource_rank`：节点 CPU、内存、Pod 与峰值排名 |
| 集群资源列表 | `namespaces`、`services`、`configmaps`、`ingresses`（仅 K8S Ingress 摘要，不含 Istio）、`statefulsets`、`daemonsets`、`jvm_configs`：对应页面的资源或 JVM 配置查询 |
| 节点管理 | `nodes`：现有节点查询；`node_list`：详细节点列表（`simple=true` 仅名称）；`cordon_nodes`、`uncordon_nodes`：传 `node_names` 批量禁止或恢复新调度，不会驱逐已有 Pod |
| Pod 列表 | `pods`：指定 Deployment 的 Pod 明细；`pod_list`：集群 Pod、容器状态与资源，支持 `namespaces` 多选和 `node_name`；`statefulset_pods`、`daemonset_pods`：各自工作负载的 Pod 明细 |
| 服务与入口排障 | `service_endpoints`、`service_first_port`：指定 Service 的后端或第一个端口；`ingress_rules`：指定 Ingress 的域名、路径及后端规则；`istio_routes`：按 host 查 Istio VirtualService 路由摘要。Istio 详见下一节 |
| 网络连通性 | `net_resolve`：从 agent Pod 解析域名（IP、耗时、失败原因）；`net_tcp`：从 agent Pod 测 TCP 端口（每个地址的结果、耗时、源地址）。排查 DNS / 连通性优先用这两个，不要用 `diagnostic` 的 dig / nc |
| 资源 YAML 编辑 | `resource_content`：按 `namespace`、`resource_type`、`resource_name` 读取接口支持的资源，含 Job/CronJob；`resource_apply`：传 `yaml_content` 和可选 `method=apply/replace/create`；`resource_delete`：删除接口支持的资源。CRD 不由这些接口支持，使用通用 K8S API；Deployment 重启调度仍使用前节专用工具 |
| 其他工作负载变更 | `restart_statefulset`、`scale_statefulset`：立即重启或扩缩容 StatefulSet（参数 `statefulset`，扩缩容另传 `replicas`）；`restart_daemonset`：立即重启 DaemonSet（参数 `daemonset`）。这些工具不提供 Deployment 的定时、周期模式 |
| Deployment 镜像 | `image_tags`：按现有仓库配置查询可用及当前镜像标签；`update_deployment_image`：传 `image_tag`，按「权限与审批」执行（不使用网页只读用户的额外白名单），只换第一个容器镜像的 tag（仓库地址不变）；改 sidecar 镜像或换仓库用通用工具 |
| Pod 变更 | `delete_pod`：单个删除；`delete_pods`：批量传 `pods=[{namespace,pod}]`；`isolate_pod`：沿用现有隔离操作 |
| 日志与 JVM 诊断 | `logs`、`previous_logs`：当前或上次退出容器日志，参数 `namespace`、`pod`、`lines`（最多 5000），指定容器时用通用 Pod/log API；`jvm_mem`、`jvm_dump`、`jvm_jstack`、`jvm_jfr`：执行现有 JVM 诊断流程（在 Pod 内执行，属于修改操作），可能生成或上传文件 |
| 当前与历史事件 | `events`：实时事件，可按 `namespace`；`event_history`：入库历史事件，`start_time`、`end_time` 为包含边界的日期，可按 Kind、名称、原因、级别和消息过滤，无需在线 Agent |
| 历史告警 | `alert_total`：按告警名聚合；`alert_detail`：分页详情；`alert_detail_total`：相同条件的总数。过滤字段及 `startTime` 查实际 schema，不修改告警状态 |
| 负载均衡 | `load_balance_analyze`：读取既有配置并生成待执行计划，会保存计划，属于修改操作；`load_balance_execute`：执行经过审阅的 `migrations`；`load_balance_isolated`：查询隔离旧 Pod；`load_balance_check_pods`：核验新 Pod Ready；`load_balance_cleanup`：确认新 Pod 正常后删除指定旧 Pod；`load_balance_node_cpu`：节点 CPU、内存和 Pod 状态 |
| 华为 CCI | `cci_schedule_profile`：查询 Deployment 的 ScheduleProfile 和 maxNum |
| 运行配置 | `runtime_config`：按 Deployment 或 Pod 取实际运行的配置（配置中心、环境变量、配置文件合并后的生效值），密码、密钥是占位符；先用 `keys` 缩小范围，用法见 `/skills/kubedoor-config/SKILL.md` |
| 链路追踪 | `trace_services`、`trace_operations`：有链路数据的服务和接口；`trace_search`：按服务、接口、状态码、耗时等找链路；`trace_stats`：统计数量、错误和耗时分位（要管理员配置 ClickHouse 加速）；`trace_get`：按 Trace ID 取链路并分析根因、关键路径、N+1；`trace_spans`：看 Span 的完整属性和异常堆栈；`trace_fields`：链路里的字段和集群取值。都是只读查询，按 K8S 过滤的参数是 `k8s_namespace`、`k8s_pod`、`k8s_deployment`，用法见 `/skills/kubedoor-trace/SKILL.md` |
| 历史日志 | `log_sources`：当前集群能查的日志源（ClickHouse / ES 里的访问日志、应用日志）、网络架构说明和关联字段，查之前先调用；`log_search`：明细；`log_stats`：数量、趋势、分组、耗时分位；`log_patterns`：报错归类；`log_context`：某条日志前后；`log_correlate`：按请求 ID 串起各层日志；`log_query`：原生 SQL / DSL / ES\|QL 兜底。都是只读查询，按 K8S 过滤的参数同样是 `k8s_` 前缀，用法见 `/skills/kubedoor-logs/SKILL.md` |

`resource_inventory` 中 CPU 单位为 milliCPU、内存为 MB；`jvm_xms_bytes`、`jvm_xmx_bytes`、`jvm_xss_bytes`、`jvm_max_metaspace_bytes` 为字节，`update` 说明采集时间。历史样本不是实时状态。`metrics` 传 `query`，`start/end` 同时提供为区间查询，另可传 `step`；服务端强制当前集群标签过滤。

`resource_config_update` 复用 `/api/db/res/edit`，只保存数据库管控配置，**下次发布或滚动重启时应用，不自动重启，也不立即修改在线资源**；要立即生效用 `update_deployment_resources` / `update_deployment_jvm`。如果只修改 JVM，先用 `resource_inventory` 取得目标当前的 `limit_mem_mb`、`limit_cpu_m`、`pod_count_manual`，原样传入这三个必填字段；不得用默认值或 0 替代未取得的当前值。仅传用户要修改的 JVM 字段：省略表示保留，显式 `null` 表示清除，数字以字节计。保存后回读配置，并说明尚待后续发布或重启生效，不能报告在线 JVM 已改变。

`resource_pod_count` 复用 `/api/db/res/pod_count`，仅更新数据库里的 `pod_count_manual`，不会立即改变 Deployment 副本数。要立即扩缩容用 `scale_deployment`：`mode=persistent` 会同时写管控副本数，不要自己分两步拼。

资源修改、工作负载变更、节点调度和负载均衡写操作都经网关按账号权限执行，是否需要批准由管理员配置。不要把 `load_balance_analyze` 当成完全无写入的查询，它会改变 master 的待执行计划。迁移清理参数从实际隔离查询结果取得，先检查替代 Pod Ready；不修改全局负载均衡配置或共享 Istio 模板。

## 入口与路由（Ingress / Istio）

先判断集群用的是哪种入口，判断一次就够，不要 Ingress 和 Istio 各查一遍。

| 线索 | 判断 | 下一步 |
| --- | --- | --- |
| `namespaces` 有 `istio-system`，或 `kubectl get crd virtualservices.networking.istio.io` 有结果 | Istio | 读 VirtualService 规则定义，用 `istioctl` 看网关实际路由 |
| 没有 Istio，`ingresses {}` 有数据 | K8S Ingress | `ingresses {}` 看列表，`ingress_rules` 看单个规则 |
| `ingresses {}` 为空，也没有 Istio | 集群内没有入口 | 查 Service / Endpoints、外部负载均衡，或链路里的 `host`、`peer` |

先查路由摘要（服务端按 host / namespace / name 过滤，只返回 gateways、hosts、match 和 destination）：

```json
{"operation":"istio_routes","arguments":{"host":"beta-wms.casstime.com"}}
{"operation":"istio_routes","arguments":{"namespace":"istio-system","name":"wms-int"}}
```

需要完整对象、或 agent 版本旧没有这个接口时，才退回 kubectl：

```json
{"operation":"kubectl","arguments":{"argv":["get","virtualservice","-A","-o","wide"]}}
{"operation":"kubectl","arguments":{"argv":["get","virtualservice","wms-int","-n","istio-system","-o","yaml"]}}
{"operation":"istioctl","arguments":{"argv":["proxy-config","routes","istio-ingressgateway-5d9b7c8f4-abcde","-n","istio-system","-o","json"]}}
```

- `istio_routes` 优先：服务端按 host / namespace / name 过滤，只返回摘要，不用把整个集群的 VS 拉回来；返回 404 或提示接口不存在时说明 agent 版本旧，再退回 kubectl。
- 退回 kubectl 时列表只用 `-o wide`（命名空间、名称、hosts），几十 KB；**不要**对全集群用 `-o yaml` / `-o json`，一次就是上百 KB，几乎全是无关规则。先 `-o wide` 定位，再按名称取单个。
- `istioctl` 没有 `get virtualservice`：规则定义只能读 CRD（kubectl / K8S API）。`istioctl proxy-config routes` 读的是某个网关 Pod 里 Envoy **实际生效**的路由，用来确认「这个域名到底进哪个 Service」，和 CRD 互补；先用 `kubectl get pods -n istio-system` 找名字含 `ingressgateway` 的网关 Pod。
- VirtualService 的 hosts 不等于用户访问的域名时（ELB 或另一层网关转发、Host 改写），以链路 Span 里的 `host`、`peer` 和网关实际路由为准。
- `ingresses {}` 已覆盖全集群，空就是没有，不要再按 namespace 重复查；`ingress_class` 取的是旧注解，用 `spec.ingressClassName` 的会显示为空，不要据此判断没有配置。

## DNS 与端口连通性

- 用 `net_resolve` 解析域名、`net_tcp` 测端口：都从 kubedoor-agent 所在 Pod 发起，和业务 Pod 同一套解析器（`/etc/resolv.conf`），5 秒超时，返回结构化结果（IP、耗时、每个地址的连接结果和源地址）。
- 不要用 `diagnostic` 的 `dig` / `nc` 代替：`nc -z` 连接失败时退出码是 1，网关会按 `outcome_unknown` 报成工具错误，模型容易误判成执行失败并重试；`net_tcp` 把「连不上」当作正常结果（`ok=false` 加原因），语义清楚。
- `diagnostic` 的退出码本身是结果：`nc -z` 连不上退出 1、`rg` 没匹配退出 1、`jq` 解析失败退出 2。程序跑完就是一次完成的探测，看 `exit_code` 和 `stderr` 解读，不要当成工具执行失败。
- `net_tcp` 需要账号在目标集群有「端口测试」权限；没有时如实告诉用户，不要换 `nc` 绕过。

## 查询代价（先窄后宽）

- 全集群列表先看概要再取详情：`-o wide`、`simple=true`、`namespaces` 先定位，命中后再 `-o yaml`、`resource_content`。
- `pod_list {}`、`kubectl get pods -A`、`kubectl get svc -A` 是全集群扫描，结果动辄几百 KB；先用命名空间、`node_name` 或已知服务名缩小范围。
- 事件、日志先取小窗口和少量行定位，确认时间点后再放大 `lines` / 时间范围。
- 同一轮不要重复相同的查询（例如 `ingresses {}` 之后又 `ingresses {namespace}`）；结果为空时先换判断依据，不要原样重试。

## 通用操作（direct / agent）

```json
{"operation":"api","arguments":{"method":"GET","path":"/apis/apps/v1/namespaces/default/deployments","query":{"limit":1000}}}
{"operation":"kubectl","arguments":{"argv":["explain","pods.spec.containers.resources"]}}
{"operation":"istioctl","arguments":{"argv":["proxy-status"]}}
{"operation":"pod_exec","arguments":{"namespace":"default","pod":"example","container":"app","argv":["cat","/etc/resolv.conf"]}}
{"operation":"diagnostic","arguments":{"program":"dig","argv":["kubernetes.default.svc.cluster.local"]}}
```

`mysql`、`redis`、`elasticsearch` 只读查询业务的数据库、缓存和 ES（`source=agent` 从业务集群里发起，`direct` 从 KubeDoor 发起），连接信息从 `runtime_config` 找，参数和写法见 `/skills/kubedoor-config/SKILL.md`。

API 支持已发现的资源组、资源类型与 CRD，不确定时先做 discovery。CLI 参数使用数组，不传 shell 字符串；文件通过 `files={basename:text}`、标准输入通过 `stdin` 提供。只读查询自动执行；修改、未知 CLI 和 Pod 内命令由网关冻结参数，是否需要批准由管理员配置，需要时暂停等待用户决定，页面开启自动批准时仍沿用同一网关流程；账号没有权限时返回 `permission_denied`，如实告诉用户，不要换工具或来源重试。结果包含 success/data/error、source、observed_at、truncated，命令结果还可能包含 exit_code。
