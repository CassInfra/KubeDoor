# KubeDoor 常见问题（FAQ）

> 首次安装使用[网页向导](../deploy/README.md)。本文中涉及 `kubedoor.conf` 和 `./install.sh master/agent/render/status/uninstall` 的维护方法适用于[旧配置式部署](../tools/legacy-install/README.md)：在 `tools/legacy-install` 目录执行，并用 `-c` 指定原配置。网页入口 `deploy/install.sh` 不再提供这些命令。

排查问题时，先看组件状态和日志（命名空间固定为 `kubedoor`）：

```bash
kubectl -n kubedoor get pods -o wide                         # 也可以执行 ./install.sh status
kubectl -n kubedoor logs deploy/kubedoor-master --tail=100   # 控制端
kubectl -n kubedoor logs deploy/kubedoor-agent --tail=100    # 集群端，在对应的业务集群执行
```

文中尖括号里的内容（如 `<K8S_NAME>`、`<PG_HOST>`、`<控制端节点IP>`、`<Web NodePort>`）请换成自己的值；`origin_prometheus` 是集群指标标签 key（「系统管理 → 通用配置 · 时序数据库」）的出厂值，改过的请换成自己的。

---

## 对象存储（Java 诊断文件上传）

### Q：Java 服务的 Dump、Jstack、JFR 文件上传到哪里？对象存储要怎么配置？

对 Java Pod 执行「Dump」「Jstack」「JFR」时，KubeDoor 会在**业务 Pod 的容器里**用 `curl -T` 把生成的文件直接上传到对象存储，地址为 `<对象存储上传地址>/<K8S_NAME>/<dump|jstack|jfr>/<文件名>`（上传地址在「系统管理 → 通用配置 · 对象存储」配置），上传成功后把这个地址作为下载链接推送到 IM。

Dump、Jstack 的执行结果会显示在页面弹窗里，末尾就是文件的下载地址：

<details>
<summary>🔍点击展开截图 ...</summary>

Dump：对象统计直方图，末尾是 dump 文件的下载地址

![Dump 结果](../screenshot/1.0/6.png)

Jstack：先显示线程栈，下载地址在最末尾（截图未滚动到底）

![Jstack 结果](../screenshot/1.0/7.jpg)

</details>

目前上传**不带账号密码**，对象存储需要允许 Pod 所在的内网免认证直接上传。以华为云 OBS 为例：

1. 创建一个桶，在「系统管理 → 通用配置 · 对象存储」把上传地址填成桶的访问域名，如 `https://<桶名>.obs.<区域>.myhuaweicloud.com`（网页安装时也可以在安装向导第 4 步填）。改了马上对新版 Agent 生效；旧版 Agent 仍用安装时写进去的地址，升级 Agent 镜像后改用通用配置。
2. 给桶加一条内网读写、外网只读的桶策略：点击「编辑桶策略」，选择「JSON视图」，输入以下内容（把 `<桶名>` 换成你的桶名）：

```json
{
    "Statement": [
        {
            "Sid": "内网读写外网只读",
            "Effect": "Allow",
            "Principal": {
                "ID": [
                    "*"
                ]
            },
            "Action": [
                "ListBucket",
                "ListBucketVersions",
                "HeadBucket",
                "GetBucketLocation",
                "PutObject",
                "GetObject",
                "ModifyObjectMetaData",
                "ListBucketMultipartUploads",
                "ListMultipartUploadParts",
                "AbortMultipartUpload",
                "RestoreObject",
                "GetObjectVersion",
                "PutObjectAcl",
                "GetObjectVersionAcl",
                "GetObjectAcl"
            ],
            "Resource": [
                "<桶名>",
                "<桶名>/*"
            ],
            "Condition": {
                "IpAddress": {
                    "SourceIp": [
                        "10.0.0.0/8",
                        "100.0.0.0/8"
                    ]
                }
            }
        }
    ]
}
```

- `SourceIp` 是允许免认证读写的内网网段，示例为 `10.0.0.0/8` 和 `100.0.0.0/8`，请按集群节点 / Pod 访问 OBS 时的实际出口网段调整。
- 这条策略只对 `SourceIp` 里的网段生效。下载链接如果要在这些网段之外（如办公网、公网）打开，还需要给桶额外开放外网只读（匿名读取对象），不要开放外网写入。
- 业务容器里需要有 `curl`：没有时只会在 Alpine 镜像里自动执行 `apk add curl`，其它镜像需要自带 `curl`，否则这几个操作会直接失败。
- 没有配置对象存储上传地址时，Dump、JFR 会直接提示去通用配置填写，Jstack 仍显示线程栈但不上传文件。dump 文件通常较大，建议给桶配置生命周期规则定期清理。

---

## 安装与升级

### Q：部署前需要准备什么？

| 项目 | 要求 |
|---|---|
| 执行机 | 能用 `kubectl` 连上目标集群；bash 4 及以上（macOS 自带的 bash 3.2 不行） |
| K8S | 1.21 及以上（用到 `batch/v1` 的 CronJob）。每日采集任务 `kubedoor-collect` 和 agent 创建的定时/周期任务都带 `timeZone: Asia/Shanghai`，1.25 及以上才按北京时间执行；更老的集群安装脚本会自动去掉该字段，按 kube-controller-manager 的时区执行 |
| metrics-server | **每个纳管集群都要有**（`kubectl top nodes` 能出结果）：「Pods」「Nodes」页和 Deployment 明细里的实时 CPU/内存用量、「节点均衡」都依赖它 |
| 时序库 | 在 `deploy/victoria-metrics` 用 Docker Compose 独立部署单机 VictoriaMetrics，或使用已有的 Prometheus / VictoriaMetrics；各集群可用自带 vmagent 采集。「Deployment」页、「K8S资源总览」和高峰期采集的数据都来自时序库，集群还没有监控数据时这些页面是空的 |
| PostgreSQL | 用 `deploy/postgres` 的 docker compose 起 PostgreSQL 18，或用现成的 PostgreSQL（建议 14 及以上）；K8S 里的 Pod 要能访问到 |
| 存储 | 独立 Compose 部署的 PostgreSQL 和 VictoriaMetrics 各自使用 Docker 数据卷；KubeDoor 安装不再要求为时序库准备 StorageClass |
| CPU 架构 | 官方镜像只有 amd64 |
| 命名空间 | `NAMESPACE` 保持 `kubedoor`：准入 webhook、定时任务、「系统管理 → Agent管理」的「更新」都写死了这个命名空间 |

### Q：精简配置里找不到镜像、组件开关或其他高级参数？

镜像仓库和版本放在 `deploy/install.sh` 顶部，独立执行 `sh install.sh` 或 `bash install.sh` 即可启动网页入口，无需 Python、额外配置文件或完整源码。其余运行默认值属于安装器内部，位于 `src/kubedoor-setup/resources/kubedoor.defaults.conf`。网页安装通过向导填写部署信息。控制端固定安装在 `kubedoor` 命名空间，可以用 `--context` 选择目标集群。旧脚本仍允许在原 `kubedoor.conf` 中覆盖高级参数，并通过 `-c` 加载。

### Q：执行 install.sh 报错怎么处理？

| 报错（节选） | 处理 |
|---|---|
| 「需要 bash 4 或更高版本」 | 换用 bash 4 及以上执行 |
| 「连不上 K8S 集群」「kubeconfig 里没有设置当前 context」「kubeconfig 里没有名为 … 的 context」 | 先确认本机 `kubectl get nodes` 正常；管理多套集群时在 `kubedoor.conf` 中追加 `KUBE_CONTEXT="目标context"` |
| 「配置项 … 不能为空」 | 按提示补全 `kubedoor.conf` |
| 「PG_HOST 不能填 127.0.0.1 —— 这是 Pod 自己的回环地址」 | 填 K8S 里的 Pod 能访问到的地址，通常是数据库宿主机的内网 IP |
| 「从当前机器连不上 …」 | 只是警告：执行机和 K8S 节点不在同一个网络时可以忽略 |
| 「配置项 … 里不能包含单引号(')」 | 换一个不含单引号的值 |
| 「PROM_K8S_TAG_KEY 只能是字母数字下划线」「K8S_NAME 只能是字母数字下划线中划线」 | 按规则修改 |
| 「本地 AI 密钥与集群已有 Secret 不一致」 | 见下一条 |

### Q：网页安装第 5 步「对外入口与登录验证」或「指标写入验证」失败？密码里能有特殊字符吗？

数据库、时序库、管理员密码都**没有特殊字符限制**：`@ : / # ? & = + % $ ' " \`、空格、中文都可以（管理员密码首尾不能是空格），页面和安装服务会自动编码，各组件拿到的都是原样的密码。第 3 步「测试连接」通过，就说明时序库的账号密码是对的。

失败时提示会写明是哪一步、原因是什么：

| 提示 | 原因与处理 |
|---|---|
| 「管理员登录失败（HTTP 401：用户名或口令错误）」 | 控制端里的 kubedoor 账号不是用第 4 步的密码创建的：账号只在控制服务第一次连上数据库时创建，库里已有就不会改。常见于这个数据库以前装过 KubeDoor，而且旧表在和数据库账号同名的 schema 里（旧版安装向导只检查 public，没拦住）。换一个空数据库，或清理旧数据后重装。可以在库里查：`SELECT schemaname FROM pg_tables WHERE tablename = 'auth_users';`、`SELECT created_at FROM auth_users WHERE username = 'kubedoor';`（创建时间早于这次安装就是旧账号） |
| 「管理员账号登录失败次数过多，已被临时锁定」 | 等提示的时间过去再重试 |
| 「管理员登录成功，但随后访问 … 时登录状态没有带上（HTTP 401）」 | 访问地址前面的代理或负载均衡丢掉了 Cookie，或者访问地址是 http:// 却按 https 转发（`X-Forwarded-Proto: https`） |
| 「Grafana 数据源 … 连接验证失败（HTTP 400：…）」 | 冒号后面是 Grafana 给的原因，按它检查第 2 步数据库或第 3 步时序库的连接 |
| 「检测指标已写入，但时序库服务器的时间比本集群快 / 慢约 N 秒」 | 时序库服务器和 K8S 节点的时间没同步，刚写入的数据按时序库的「现在」查不到。同步时间（NTP）后重试；不同步时安装 Agent 的指标验证也通不过（提示「时序库服务器的时间比控制端快 / 慢约 N 秒」） |
| 「检测指标写入成功，但用远程读地址查不到它」 | 写和读不是同一个库：检查 VictoriaMetrics 集群版的租户、vmauth 的路由，以及时序库或中间 vmagent 的 relabel 规则 |
| 「无法连接时序库远程写 / 读地址（…）」「无法连接 kubedoor-master 写入通用配置（…）」 | 括号里是连不上的原因（连接超时、证书验证失败、连接被拒绝等）。这两个地址第 2、3 步刚测试通过，多半是时序库或控制服务临时不可用，稍后点「重试失败服务并复查」 |

#### 「安装服务在集群里访问不到 KubeDoor 访问地址 …」：换一个地址重试，不用重装

「对外入口与登录验证」是由**安装服务（集群里的一个 Pod）**去访问第 4 步填的 KubeDoor 访问地址，浏览器能打开不代表集群里能访问。这一步失败时服务其实都已经装好并通过了健康检查，只是最后的检查没过，所以安装停在「尚未完成」：不会进入「在本集群安装 Agent」，安装入口和临时权限也还没回收。

处理办法不用重装：点页面底部的**「修改连接设置」**（会回到第 2 步），再点左侧步骤栏的**「4 基础设置」**，在「KubeDoor 访问地址」右边点「修改」换一个地址，点「检查并继续」保存（数据库和时序库不用重新测试），再点「重试失败服务并复查」。已部署好的服务不会重装、不会重启，只重跑最后的检查。失败行下面的「查看处理办法」里有同样的步骤和一条可以在集群里执行的验证命令。

| 提示里括号内的原因 | 常见情况 | 怎么处理 |
|---|---|---|
| 连接超时 | 最常见。访问地址填的是 Ingress / SLB / ELB / 负载均衡的地址：KubeDoor 自己就是这个入口的后端，安装服务经它绕回本集群时连不上；或者节点安全组、网络策略没放行 | 换成 `http://<节点IP>:<NodePort>`（`kubectl -n kubedoor get svc kubedoor-web` 查看，节点安全组放行这个端口） |
| 连接被拒绝 | 地址或端口写错；负载均衡刚创建，还没把后端注册上 | 核对端口；稍等一两分钟再重试 |
| TLS 握手失败：对方不支持 HTTPS | 入口是 http:// 的，访问地址却填成了 https:// | 改成 `http://` |
| 证书验证失败 | 访问地址是 https://，证书是自签的或域名对不上，Pod 不信任它 | 先用 http:// 地址完成安装，装完后再到通用配置里改回 https:// 地址 |
| 域名解析失败 | 集群里解析不了这个域名（内网 DNS、没有配 hosts） | 先换成 IP 地址完成安装 |
| 网络不可达 | 集群到这个地址之间没有路由，或被防火墙拦截 | 换成集群内能访问的地址 |

哪个地址都连不上时，可以临时填集群内地址 `http://kubedoor-web.kubedoor.svc:80` 让检查通过（命名空间按实际的改）。**装完后要到「系统管理 → 通用配置」把 KubeDoor 访问地址改成真正的对外地址**，否则其他集群的 Agent 连不上控制端，告警通知里的链接也不对。

如果提示是「管理员登录时 / 确认登录状态时 / 检查 Grafana 数据源时 / 保存告警通知配置时连不上对外入口 …」，说明访问地址刚才是通的、中途连不上了：多半是入口前面的代理或负载均衡不稳定，或者服务正在重启，稍后重试即可；反复失败再换地址。

### Q：install.sh 报「本地 AI 密钥与集群已有 Secret 不一致」，或者重装后已上传的 kubeconfig 用不了？

第一次安装控制端时，脚本会生成 AI 服务的内部令牌和 kubeconfig 加密密钥，同时保存在配置文件旁的 `kubedoor.conf.ai-secrets`（权限 0600）和集群里的 Secret `kubedoor-ai-security`。之后每次执行 `./install.sh master` 都会核对两边，不一致就停止，避免覆盖加密密钥。

- 常见原因：本机这份 `.ai-secrets` 不是这个集群的，例如换了机器或目录执行、而那里留着别的环境的 `.ai-secrets`，或者先执行过 `./install.sh render master` 生成了一份新的；设置了与集群不一致的环境变量 `AI_INTERNAL_TOKEN` / `AI_ENCRYPTION_KEY` 也会这样。本机没有 `.ai-secrets` 时不会报错，脚本会直接沿用集群里的密钥。
- 处理：恢复与集群对应的 `.ai-secrets` 备份；或者删掉（移走）本机这份不一致的 `.ai-secrets`（并去掉上面两个环境变量），脚本会沿用集群里已有的密钥并重新写出该文件。
- 加密密钥一旦丢失或更换，「系统管理 → Agent管理」→「AI Kubeconfig」里保存过的 kubeconfig 都无法解密，只能重新上传。
- 请把 `kubedoor.conf.ai-secrets`、`kubectl -n kubedoor get secret kubedoor-ai-security -o yaml` 的输出和 PostgreSQL 数据一起备份，不要提交到 Git。

### Q：kubedoor-master 一直重启，日志里有「PostgreSQL 初始化失败」？

```bash
kubectl -n kubedoor logs deploy/kubedoor-master --previous --tail=50
```

master 启动时要建连接池并执行建表脚本，连不上数据库就直接退出。逐项检查：

1. `PG_HOST` 是 K8S 里的 Pod 能访问的地址，不能是 `127.0.0.1`、`localhost`。
2. 数据库在监听且端口放通：compose 部署时 `.env` 里的 `PG_BIND_ADDR` 默认是 `0.0.0.0`；再检查宿主机防火墙、安全组是否放通 5432。
3. 账号密码一致：`deploy/postgres/.env` 里的账号密码**只在第一次初始化数据目录时生效**，之后再改 `.env` 不会修改库里的账号；`kubedoor.conf` 的 `PG_USER`、`PG_PASSWORD`、`PG_DATABASE` 要与库里实际的一致。
4. 用现成的 PostgreSQL 时，先建好库，用库的属主账号连接，建议 14 及以上版本。

在集群里直接测一下连通性（离线环境把镜像换成内网仓库里的 postgres 镜像）：

```bash
kubectl -n kubedoor run pg-check --rm -it --restart=Never --image=postgres:18-alpine \
  --env=PGPASSWORD='<PG_PASSWORD>' -- \
  psql -h <PG_HOST> -p <PG_PORT> -U <PG_USER> -d <PG_DATABASE> -c 'select 1'
```

改好 `kubedoor.conf` 后重跑 `./install.sh master`，再重启用到数据库的组件（开了 Grafana 时再加上 `deploy/kubedoor-dash`，看板数据源里也有数据库地址和密码）：

```bash
kubectl -n kubedoor rollout restart deploy/kubedoor-master deploy/kubedoor-alarm deploy/kubedoor-ai
```

### Q：kubedoor-web 一直 CrashLoopBackOff？

```bash
kubectl -n kubedoor logs deploy/kubedoor-web --previous --tail=30
```

Web 里的 nginx 启动时要解析配置中引用的 Service（`kubedoor-master`、`kubedoor-alarm`、`kubedoor-ai`，开了 Grafana 时还有 `kubedoor-dash`），解析不到就退出，日志类似 `host not found in upstream`。

- 刚部署时 Service 可能还没建好，重启一两次会自己恢复。
- 一直失败：用 `kubectl -n kubedoor get svc` 看缺了哪个 Service。通常是手工改过 `nginx-config`，或者配置里还引用着没有部署的组件。执行 `./install.sh master` 重新生成配置，再执行 `kubectl -n kubedoor rollout restart deploy/kubedoor-web`。

### Q：修改了配置，为什么没有生效？

`./install.sh` 只做 `kubectl apply`，ConfigMap 更新后 Pod 不会自动重启。按下表重启对应组件：

| 改了什么 | 执行 `kubectl -n kubedoor rollout restart …` |
|---|---|
| `kubedoor-config` / Secret `kubedoor-connection`（只有数据库连接；时序库、访问地址、数据保留等在「系统管理 → 通用配置」，通知、事件告警规则也在「系统管理」里，改了马上生效，不用重启） | `deploy/kubedoor-master deploy/kubedoor-alarm deploy/kubedoor-ai` |
| `vmalert-config`（指标告警规则和阈值） | `deploy/vmalert` |
| `alertmanager-config`（告警路由、通知地址） | `deploy/alertmanager` |
| `nginx-config` | `deploy/kubedoor-web` |
| `kubedoor-grafana-config`（看板数据源的数据库、时序库地址） | `deploy/kubedoor-dash` |
| 集群端 `kubedoor-agent-config`（`PROM_K8S_TAG_VALUE` 等；连接 master 的地址和账号在 Secret `kubedoor-agent-credentials`） | `deploy/kubedoor-agent`（在该业务集群执行） |
| 集群端 `vmagent-config`（抓取任务） | `deploy/vmagent`（在该业务集群执行） |

- 重跑 `./install.sh` 会用模板覆盖手工 `kubectl edit` 过的 ConfigMap，想长期保留的修改请写进 `kubedoor.conf` 或 `src/kubedoor-setup/resources/manifests/` 下的模板。
- 只改 `kubedoor-config` 里的数据库密码或 `PROM_URL`，不会同步到 Grafana 的数据源（`PROM_URL` 也不会同步到 vmalert 的启动参数）；请改 `kubedoor.conf` 后重跑 `./install.sh master`。
- 把某个 `ENABLE_*` 从 `true` 改成 `false` 后重跑脚本，**不会删除**已经部署的组件，需要手动删除，例如 `kubectl -n kubedoor delete ds/node-exporter`。

### Q：怎么升级？

- 更新完整发布包后，控制端执行 `./install.sh master`，每个业务集群执行 `./install.sh agent`。推荐镜像版本由 `deploy/install.sh` 顶部的镜像配置区提供；如果旧 `kubedoor.conf` 中已有 `TAG_*`，请同步更新或删除覆盖项。需要固定版本时，在自己的配置中追加 `TAG_*`，master、web、ai 请使用相互匹配的版本。
- 所有镜像都是 `imagePullPolicy: Always`，同一个 tag 想重新拉取时执行 `kubectl -n kubedoor rollout restart deploy/<名称>`。
- master 和 kubedoor-ai 使用 Recreate 方式更新，升级期间会短暂不可用，agent 会自动重连。**开启了「准入控制」的集群，在 master 重启期间 Deployment 的创建、发布、扩缩容会被拒绝**，请避开发布时段，或者先关闭准入控制。
- 也可以在「系统管理 → Agent管理」点「更新」只升级某个集群的 agent 镜像。之后请在该集群配置里追加或更新 `TAG_AGENT` 为同一版本，否则下次 `./install.sh agent` 会改回去；新版本改了部署模板（权限、端口等）时仍要重跑 `./install.sh agent`。
- 从 2.0.x 升级到 2.1：外部 MCP 改由 kubedoor-ai 提供，固定 2.1 版本时在 `kubedoor.conf` 中追加 `TAG_AI="2.1.0"`；旧的 `kubedoor-mcp` 不会被脚本删除，可手动删除 `kubectl -n kubedoor delete deploy/kubedoor-mcp svc/kubedoor-mcp --ignore-not-found`；MCP 客户端地址改为 `/mcp`（`/sse` 仍兼容）。
- 升级时保留 `kubedoor.conf.ai-secrets` 和 Secret `kubedoor-ai-security`。

### Q：旧版（Helm + ClickHouse / MySQL）能直接升级到 2.x 吗？

不能原地升级。2.x 改用 `install.sh` 部署，PostgreSQL 是唯一的数据库，旧 Helm chart 注入的 `CK_*` 变量新版不再读取，旧数据也不能直接沿用，请按全新安装处理：

1. 旧环境开了「准入控制」的，先在旧版 Web 的「系统管理 → Agent管理」里关闭，避免切换期间 webhook 拒绝 Deployment 变更。
2. 用 `helm list -A` 找到旧版的 release，`helm uninstall` 卸载。
3. 按[部署文档](../deploy/README.md)起 PostgreSQL，再安装控制端和集群端。

自定义过的 K8S 事件告警规则，装好后在「系统管理 → 事件告警规则」里重新配置（JSON 模式可以直接粘贴原来的规则）。镜像更新规则和仓库凭据改在「系统管理 → 镜像管理」中维护；运行 `./install.sh master` 会将旧配置一次性迁入数据库，确认成功后清理本地旧赋值，已有数据库配置不会被覆盖。详见[镜像更新配置说明](K8S微服务镜像更新配置说明.md#从旧配置升级)。

### Q：卸载要注意什么？

- **先在「系统管理 → Agent管理」关闭各集群的「准入控制」。** 卸载不会删除集群级的 webhook 配置，残留的配置会继续拒绝该集群的 Deployment 变更；已经卸载了就执行 `kubectl delete mutatingwebhookconfiguration kubedoor-admis-configuration`。
- `./install.sh uninstall master` 和 `./install.sh uninstall agent` 都会连同 `kubedoor` 命名空间一起删除：控制端和集群端装在同一个集群时，卸载任一端都会把另一端一起删掉；agent 创建的定时任务、旧版遗留在该命名空间内的 VictoriaMetrics PVC 也会被删除。旧版时序库应先备份、迁移并确认查询和写入正常，再清理旧资源。
- 卸载控制端前，先备份 `kubedoor.conf.ai-secrets` 和 Secret `kubedoor-ai-security`。
- 独立 Compose 部署的 PostgreSQL 和 VictoriaMetrics 在 K8S 外，数据保存在各自的 Docker 卷里，不受 KubeDoor 卸载影响。

### Q：离线 / 内网环境怎么部署？

- 在 `kubedoor.conf` 中追加需要覆盖的 `IMAGE_REPO` 和各个 `IMAGE_*`，填入内网仓库地址（名称和默认值见 `deploy/install.sh` 顶部）；PostgreSQL 镜像在 `deploy/postgres/.env` 的 `PG_IMAGE` 里改（保持 18 大版本），VictoriaMetrics 镜像在 `deploy/victoria-metrics/.env` 的 `VM_IMAGE` 里改。
- 例外：agent 创建的定时/周期任务使用的镜像 `registry.cn-shenzhen.aliyuncs.com/starsl/busybox-curl` 写死在代码里，不受 `IMAGE_BUSYBOX_CURL` 控制，要保证各业务集群的节点能拉到这个镜像（例如在容器运行时里把该仓库映射到内网仓库）。
- 所有组件都是 `imagePullPolicy: Always`，Pod 每次启动都会访问镜像仓库。

---

## Agent 连接

### Q：「系统管理 → Agent管理」里集群一直显示「离线」，或者根本没出现？

agent 装好后会主动用 WebSocket 连接 master，第一次连上时自动登记到「系统管理 → Agent管理」。先在该业务集群看 agent 日志：

```bash
kubectl -n kubedoor logs deploy/kubedoor-agent --tail=50
```

连上会打印「成功连接到服务端」；失败会打印「连接到服务端失败：…」，并每 5 秒重试一次。对照 `MASTER_WS`（集群里是 ConfigMap `kubedoor-agent-config` 的 `KUBEDOOR_MASTER`）检查：

| 部署方式 | `MASTER_WS` 写法 |
|---|---|
| 与控制端在同一个集群 | `ws://<Agent账号>:<口令>@kubedoor-master.kubedoor`（走 Service） |
| 跨集群 | `ws://<Agent账号>:<口令>@<控制端节点IP>:<Web NodePort>`（经 Web 的 nginx） |
| Web 前加了 HTTPS | `wss://<Agent账号>:<口令>@<域名>`（agent 不校验证书） |

- agent 一律要带账号口令（同集群也一样），由 master 校验。内置 Agent 账号是 `Up4biLko1dNh`（出厂口令 `qCa22jDkfc9y`），也可以在「系统管理 → 用户与权限」里另建全局权限为「Agent 账号」的本地账号，给不同集群用不同口令。普通 Web 账号不能注册 agent。
- 从旧版升级、同集群 agent 还没改地址时，可以临时在「系统管理 → 通用配置 · 登录与安全」关掉「Agent 连接必须带账号」过渡（马上生效），改完记得打开。
- 地址后面不要带 `/ws` 之类的路径，agent 会自己拼上 `/ws?env=…`。口令里有 `@`、`:`、`/` 等 URL 特殊字符时要做 URL 编码（如 `@` 写成 `%40`）。
- 口令错误时 master 日志里有 `[鉴权] 拒绝 agent 连接 …`；连续输错 5 次会锁 15 分钟。
- 在业务集群的任一节点上用 curl 验证网络和账号：返回 `400` 表示网络和账号都没问题，`401` 是没带账号或口令错误，`403` 是这个账号不是 Agent 账号，`429` 是输错太多次被临时锁定，超时或拒绝连接说明网络、NodePort 不通。

  ```bash
  curl -s -o /dev/null -w '%{http_code}\n' -u '<Agent账号>:<口令>' http://<控制端节点IP>:<Web NodePort>/ws
  ```

- 每个集群的 `K8S_NAME` 必须唯一：同名集群已经在线时，后连上来的会被 master 拒绝（日志里能看到 409）。
- 修改地址：`kubectl -n kubedoor edit configmap kubedoor-agent-config` 改 `KUBEDOOR_MASTER`，再执行 `kubectl -n kubedoor rollout restart deploy/kubedoor-agent`；也可以改 `kubedoor.conf` 后重跑 `./install.sh agent` 再重启 agent。

「状态」由心跳决定：agent 每 5 秒发一次心跳，master 超过 5 秒没收到就标记为「离线」。

### Q：跨集群部署需要开通哪些网络？

Agent 安装后主动访问控制端，vmagent 直接写时序库；网页安装期间还需要控制端访问目标集群的 API Server：

| 方向 | 用途 | 对应配置 |
|---|---|---|
| kubedoor-agent → 控制端 Web 的 NodePort | agent 与 master 之间的 WebSocket（指令、心跳、事件、日志都走这一条） | `MASTER_WS` |
| 网页安装的 vmagent → 时序库 | 指标远程写（直连时序库，不经过 KubeDoor） | 默认用控制端配置的时序库写入地址（网页安装第 3 步的远程写地址，旧脚本的 `METRICS_WRITE_URL`），账号口令放进目标集群的 Secret；也可在「安装Agent」高级设置里填写本集群专用的写入地址 |
| 脚本安装的 vmagent → 时序库 | 指标远程写 | 显式填写目标集群可达的 `REMOTE_WRITE_URL`，例如 `http://monit:<URL编码口令>@<VM宿主机IP>:8428/api/v1/write` |
| 控制端 → 目标集群 API Server | 网页安装 Agent 的检测和资源部署 | 上传的 kubeconfig 中的 API Server 地址 |

在「AI Kubeconfig」里上传了 kubeconfig 的集群，控制端的 kubedoor-ai 也会直接访问该集群的 API Server。

### Q：网页安装 Agent 提示「Agent 已上线，但……没有采到新指标」，安装记录显示部分成功？

Agent 已经能用，只是在 2 分钟的验证时间里，时序库还没查到 vmagent、kube-state-metrics、k8s-node-exporter、k8s-cadvisor 四个抓取任务的新样本。提示里会列出缺了哪些抓取任务；控制端还能连接目标集群时，会带上 vmagent 抓取目标的报错（例如「3 个目标都抓取失败：…」或「抓取正常，数据可能还没写进时序库，请检查远程写地址」）。

- 抓取失败：按报错检查 kube-state-metrics、node-exporter 的 Pod 和端口，或 kubelet（cadvisor）的权限。
- 抓取正常但查不到：检查 vmagent 日志里的远程写错误、远程写地址和账号，以及控制端的 `PROM_URL` 和远程写地址是不是同一个时序库。
- 处理完后（或者只是数据到得晚），在「系统管理 → Agent管理」打开这条安装记录点「重新验证指标采集」：只重新查询时序库，不连接集群，也不需要重新上传 kubeconfig。

旧版 master 按 `timestamp(up{…} == 1)` 判断新样本，在 VictoriaMetrics 上取到的是按 5 分钟对齐的计算时刻，刚装好的集群经常被误判为没通过；更新 master 镜像后点「重新验证指标采集」即可。

### Q：在「系统管理 → Agent管理」核对或重试安装记录时提示「Kubernetes GET /api/v1/namespaces/kube-system：认证失败（HTTP 401）」？

目标集群的 API Server 拒绝了这条记录保存的凭据，和已经安装好的 Agent 无关（Agent 用自己的 ServiceAccount）。

- 记录来自安装向导第 6 步（在控制端所在集群安装 Agent）：用的是安装向导签发的临时令牌，安装收尾时专用账号 `kubedoor-agent-installer` 已删除，令牌随之失效。这条记录不能再用来连接集群；要重装或调整本集群的 Agent，点「安装新集群」上传 kubeconfig。
- 记录来自上传的 kubeconfig：里面的令牌或客户端证书已过期、被吊销（例如在云厂商控制台重置了集群凭据、删掉了令牌所属的 ServiceAccount）。重新上传一份有效的 kubeconfig。
- 只差指标验证的部分成功记录，重试只重新查询时序库，不会再连接集群，也就不会出现这个错误。

### Q：安装 Agent 时提示「目标集群已有 Agent 资源，不会直接覆盖」（旧版是「目标资源属于另一项安装，不能覆盖」）？

目标命名空间里有不属于这次安装的 Agent 资源。最常见的是重装了控制端（新的数据库里没有原来的安装记录），而业务集群里还留着之前装的 Agent；也可能是脚本安装的 Agent，或者集群名称不同的 Agent。提示里列出了每个资源和原因。

确认这些资源可以接管后，点「强制覆盖安装」：安装向导第 6 步在错误提示下方，「系统管理 → Agent管理」的安装弹窗在检测结果下方。确认框会再列一遍要接管的资源，确认后按这次的配置重新安装，原来的 Agent 改连当前控制端。**如果另一套 KubeDoor 还在使用这个 Agent，那套会失去这个集群**，确认前先核对。

不想接管时，先在目标集群里删掉旧的 Agent 资源再安装。控制端自己记录里的冲突不能强制覆盖：同一个集群名称已被另一个在线的集群使用、同一个集群已用别的名称接入、已有安装任务正在执行。

### Q：改了 `K8S_NAME` 或下线了集群，旧名字一直显示「离线」？

集群在第一次连接时登记，Web 上目前没有删除入口，旧名字会一直显示为「离线」，资源页的集群下拉框里也还能看到它（选中后实时查询会失败）。

改名相当于接入一个新集群：要重跑 `./install.sh agent`（agent 上报的集群名和 vmagent 打的集群标签都来自 `K8S_NAME`），并在「系统管理 → Agent管理」里重新打开「自动采集」「准入控制」等开关；旧名字下的管控表、采集数据、告警和事件不会迁移到新名字。**改名前请先关闭旧名字的「准入控制」**，否则集群里的 webhook 配置仍在生效，而新名字在库里是未开启状态。

---

## 采集、管控表与看板

### Q：「资源管理 → Deployment」页是空的，但「Pods」等页面正常？

「Deployment」页的列表来自时序库：按 `<PROM_K8S_TAG_KEY>="<K8S_NAME>"` 查询 kube-state-metrics 的 `kube_deployment_spec_replicas` 等指标生成；而「Pods」「Service」「StatefulSet」等页面由 agent 直接查 K8S。这一页为空，说明时序库里查不到这个集群的数据：

1. 采集是否正常：在该业务集群执行 `kubectl -n kubedoor get pods`，确认 vmagent、kube-state-metrics（开启了自带组件时）在运行，再看 `kubectl -n kubedoor logs deploy/vmagent --tail=50` 有没有远程写报错。网页安装需检查 KubeDoor 入口及其 `METRICS_WRITE_URL` 后端是否可达；脚本安装需检查 `REMOTE_WRITE_URL` 是否能从业务集群访问。
2. 集群标签是否对得上：在 `/grafana/` 的 Explore 里选数据源 KubeDoor-Prometheus（或用时序库自带的查询页面）执行下面的查询，结果里应该有一行的值等于 `<K8S_NAME>`。查不到这个标签，说明 master 与 agent 的 `PROM_K8S_TAG_KEY` 不一致，或者已有的 Prometheus 没有打集群标签；值不一样，说明 `K8S_NAME` 与时序库里的标签值不一致。

   ```
   count by (origin_prometheus) (kube_deployment_spec_replicas)
   ```

3. 关掉了自带 kube-state-metrics 的，确认已有的 KSM 被抓到（见下文「kube-state-metrics 已经装在其它命名空间」）。

新建的 Deployment 要等被抓取（自带 vmagent 每 30 秒抓取一次）并写入时序库后才会出现。「K8S资源总览」和高峰期采集也都依赖时序库。

### Q：「Pods」「Nodes」页没有 CPU/内存用量，「节点均衡」分析不了？

这些实时用量来自 K8S 的 Metrics API（metrics-server），不是时序库。在该业务集群执行 `kubectl top nodes`、`kubectl top pods -A`，报错就说明没有可用的 metrics-server，装上即可。Deployment 明细里 Pod 的 CPU/内存同理。

### Q：「高峰资源管控」「每日高峰资源」「高峰资源看板📊」没有数据？

这三处的数据都来自高峰期采集（从时序库读取每天高峰时段的用量，写入 PostgreSQL），需要先开启：

1. 「系统管理 → Agent管理」打开该集群的「自动采集」，在「开启自动采集」窗口填写「高峰时段」（格式 `HH:MM:SS-HH:MM:SS`，按北京时间，默认 `10:00:00-11:30:00`）。
2. 点「采集」，在「采集历史数据」窗口设置「采集天数」（默认 10，范围 1~90），立即补采历史数据。没打开「自动采集」时「采集」按钮不可用。
3. 之后 CronJob `kubedoor-collect` 每天北京时间 01:00 对所有开启了「自动采集」的集群采集昨天和今天的数据（今天的高峰时段还没结束就跳过今天）。

想立即执行一次定时采集：

```bash
kubectl -n kubedoor create job --from=cronjob/kubedoor-collect collect-now
kubectl -n kubedoor logs -f job/collect-now    # 每个集群输出一行结果，「执行完成」表示成功
kubectl -n kubedoor delete job collect-now     # 用完删掉，下次才能用同一个名字
```

仍然没有数据：

- 新装的监控在时序库里没有历史数据，当天要等高峰时段结束后才能采到。
- 采集的用量数据来自时序库，「Deployment」页为空时这里也采不到（见上文「Deployment 页是空的」）。
- 失败原因看 master 日志：`kubectl -n kubedoor logs deploy/kubedoor-master`。

### Q：「K8S监控看板📊」「节点监控看板📊」没有数据？

这两个看板直接查时序库（Grafana 数据源 KubeDoor-Prometheus）：

- 先在看板顶部的「K8S」下拉框里选对集群。
- 在业务集群看 vmagent 是否在正常远程写：`kubectl -n kubedoor logs deploy/vmagent --tail=50`。vmagent 直连时序库：网页安装默认写控制端配置的时序库写入地址（第 3 步的远程写地址），确认业务集群能访问这个地址、账号有写入权限；脚本启用 vmagent 时必须显式填写可达的 `REMOTE_WRITE_URL`，留空会在安装前报错。
- 「节点监控看板📊」还需要 node-exporter 的指标（自带的或已有的，见下一条）。
- `ENABLE_GRAFANA="false"` 时三个看板菜单仍然存在，但打开是 404。

### Q：节点上已经有 node-exporter（走 HTTPS 或端口不是 9100），怎么让 KubeDoor 采到？

KubeDoor 自带的 vmagent 用 `role: node` 发现节点，直接按 HTTP 抓每个节点的 `<节点IP>:9100`，与 node-exporter 部署在哪个命名空间无关。

1. 节点上已有 node-exporter 时，在集群端配置里关闭自带的（两者都占用宿主机 9100 端口）：`ENABLE_NODE_EXPORTER="false"`。之前已经装过自带的，要手动删除：`kubectl -n kubedoor delete ds/node-exporter`。已有的是 9100 端口的 HTTP 服务时，到这一步就够了。
2. 已有的是 HTTPS（例如经 kube-rbac-proxy 暴露）或端口不是 9100：修改 `src/kubedoor-master/agent_install/manifests/20-vmagent.yaml` 里的 `k8s-node-exporter` 任务（保持原有缩进）。只是端口不同时，只改 `replacement` 里的端口即可。

   ```yaml
         - job_name: 'k8s-node-exporter'
           scheme: https
           tls_config:
             insecure_skip_verify: true
           bearer_token_file: /var/run/secrets/kubernetes.io/serviceaccount/token
           kubernetes_sd_configs:
           - role: node
           relabel_configs:
           - action: replace
             source_labels: [__address__]
             regex: '(.*):10250'
             replacement: '${1}:9100'      # 端口不是 9100 时改这里
             target_label: __address__
           - action: replace
             regex: (.*)
             replacement: $1
             source_labels: [__meta_kubernetes_node_name]
             target_label: kubernetes_node
   ```

   vmagent 的 ClusterRole 已包含 `/metrics` 的读权限（nonResourceURLs），一般可以通过 kube-rbac-proxy 的鉴权。旧版 FAQ 里给 `role: node` 加的 `namespaces` 和改 `__scheme__` 的 relabel 都不需要。

3. 更新配置并重启 vmagent（vmagent 不会自动重新加载抓取配置），再确认生效：

   ```bash
   ./install.sh agent
   kubectl -n kubedoor rollout restart deploy/vmagent
   kubectl -n kubedoor exec deploy/vmagent -- cat /config/scrape.yml
   kubectl -n kubedoor port-forward deploy/vmagent 8429:8429   # 浏览器打开 http://127.0.0.1:8429/targets 看抓取状态
   ```

直接 `kubectl -n kubedoor edit configmap vmagent-config` 也能改，但下次执行 `./install.sh agent` 会被模板覆盖。

### Q：kube-state-metrics 已经装在其它命名空间，怎么复用？

集群端设 `ENABLE_KUBE_STATE_METRICS="false"`，执行 `./install.sh agent` 后重启 vmagent。脚本会去掉 vmagent 里 `kube-state-metrics` 任务的命名空间限制，改为在全集群按 Service 标签 `app.kubernetes.io/name=kube-state-metrics` 自动发现，按 HTTP 抓取该 Service 的各个端口。

- 已有 KSM 的 Service 没有这个标签时发现不到，可以补上标签，或修改 `20-vmagent.yaml` 里该任务的 relabel 规则：

  ```bash
  kubectl -n <KSM所在命名空间> label svc <KSM的Service名> app.kubernetes.io/name=kube-state-metrics
  ```

- 已有 KSM 只通过 HTTPS（如 kube-rbac-proxy）暴露时，需要参照上一条调整该任务的抓取方式。
- 之前装过自带的 KSM，改成 `false` 后要手动删除，否则会被全集群发现、重复采集：`kubectl -n kubedoor delete deploy/kube-state-metrics svc/kube-state-metrics`。
- 开启自带 KSM 时，vmagent 只在 `kubedoor` 命名空间里找，不会重复采集集群里已有的 KSM。

### Q：已经有 Prometheus / VictoriaMetrics，怎么接入？

网页安装在向导第 3 步填已有时序库的读写地址；装好后在「系统管理 → 通用配置 · 时序数据库」修改（类型选 Prometheus 时 AI 的指标查询不可用）。下面是旧配置式部署（`tools/legacy-install`）的写法：

```bash
# 控制端
PROM_URL="http://<用户>:<密码>@<时序库地址>:<端口>"   # 读地址；VM 集群版填 vmselect 的 .../select/0/prometheus
PROM_TYPE="Prometheus"                               # 或 Victoria-Metrics-Single / Victoria-Metrics-Cluster
METRICS_WRITE_URL="<完整写入URL>"                     # 网页安装 Agent 时安装的 vmagent 使用；已有完整采集链路时可留空
ENABLE_VMALERT="false"                               # 告警规则也用自己的时

# 集群端（已有完整采集时）
ENABLE_VMAGENT="false"
ENABLE_KUBE_STATE_METRICS="false"
ENABLE_NODE_EXPORTER="false"
```

- master 只有一个查询地址：所有集群的数据都要能在这一个地址查到，并且每条序列都带 `<PROM_K8S_TAG_KEY>="<K8S_NAME>"` 标签（key 所有集群相同，value 等于该集群 agent 的 `K8S_NAME`）。
- `METRICS_WRITE_URL` 与查询地址分开配置，单机 VM 的写入路径是 `/api/v1/write`，账号和口令中的特殊字符需 URL 编码。网页安装 Agent 时 vmagent 直连通用配置里的远程写地址，脚本安装启用 vmagent 时则需显式填写 `REMOTE_WRITE_URL`。
- Prometheus 的 `external_labels` 只在远程写、联邦和发送告警时附加，直接查询那台 Prometheus 时看不到。`PROM_URL` 直接指向某个集群自己的 Prometheus 时，要用 relabel 把集群标签打到序列上，或者改为指向汇聚了各集群远程写数据的存储。
- 抓取任务可以参考 `src/kubedoor-master/agent_install/manifests/20-vmagent.yaml`（node-exporter、kubelet、cAdvisor、kube-state-metrics、JVM）；cAdvisor 序列的 `instance` 需要是节点名，否则节点排行等数据为空。
- 内置 vmalert 规则用了 VictoriaMetrics 的专有函数，时序库是 Prometheus 时请设 `ENABLE_VMALERT="false"`，改用自己的告警规则。
- AI 助手的自由指标查询只支持 VictoriaMetrics（按 `PROM_TYPE` 判断）。

### Q：「高峰资源管控」里 JVM 相关的列显示「-」？

- 「P95podHeap%」「P95podG1E%」：需要时序库里有该服务的 JVM 指标（`jvm_memory_used_bytes`、`jvm_memory_max_bytes`、`jvm_memory_committed_bytes`）。自带 vmagent 只抓带注解 `prometheus.io/jvm: "true"` 的 Pod，端口取注解 `prometheus.io/port`，指标路径可用 `prometheus.io/jvmpath` 指定；命名空间为 `nacos`、`apollo` 或以 `kube` 开头的不抓。接入后重新「采集」最近 10 天。
- 「Xms」「Xmx」「Xss」「MaxMeta」：只识别第一个容器的 `args` 且 `args[0]` 为 `java` 的写法，在一次「采集」后补齐（需要 agent 在线）；写在 `JAVA_OPTS` 等环境变量或启动脚本里的不支持。

详见 [JVM 启动参数采集与管控](../docs/jvm-resource-control.md)。

---

## 准入控制

原理、开关和处理规则见 [K8S资源管控功能说明](K8S资源管控功能说明.md)，这里只列最常见的问题。

### Q：开启准入控制后，Deployment 的创建、发布、扩缩容全部被拒绝，怎么紧急恢复？

准入控制是 fail-closed 的：webhook 的失败策略是 `Fail`，每次判断都要经过 agent → master → PostgreSQL（master 会把查询结果缓存 60 秒）。agent 不可用、agent 与 master 断开（例如 master 重启、升级）、master 30 秒内没有响应、查库失败时，**所有没有 `kubedoor-ignore` 标签的命名空间**（不只是管控命名空间）里的 Deployment 变更都会被拒绝，报错类似：

```
failed calling webhook "kubedoor-admis.mutating.webhook": …
admission webhook "kubedoor-admis.mutating.webhook" denied the request: 连接 kubedoor-master 失败
```

应急处理：

```bash
# 立即解除所有拦截（删除 webhook 配置）
kubectl delete mutatingwebhookconfiguration kubedoor-admis-configuration

# 或者只放过某个命名空间
kubectl label namespace <命名空间> kubedoor-ignore=true
```

KubeDoor 恢复后，在「系统管理 → Agent管理」把「准入控制」拨到关闭（会提示「Webhook is already closed!」）来同步状态，需要时再重新开启。排查时看 `kubectl -n kubedoor logs deploy/kubedoor-agent | grep admis`，以及 master、PostgreSQL 是否正常。

### Q：发布时报「…请先新增服务。」？

```
admission webhook "kubedoor-admis.mutating.webhook" denied the request: master(admis)返回:【prod-a】【demo】【deploy-demo-new】部署失败: k8s_res_control表中找不到该服务，且未开启新服务免确认，请先新增服务。
```

该服务不在管控表里，且这个集群没有开「新服务免确认」。二选一：

- 在「高峰资源」→「高峰资源管控」点「新增资源」登记该服务，**「指定Pod」填期望的副本数**（0 表示发布但暂不启动 Pod，新增时不能填 -1）。
- 在「系统管理 → Agent管理」打开该集群的「新服务免确认」：未登记的服务直接放行、不改写。

### Q：新登记的服务被缩成了 0 个副本？

「指定Pod」= -1 表示不指定、退回用「当日Pod」，而手动登记、还没采集过的服务「当日Pod」为 0，准入就会把副本数改成 0；缩到 0 后没有运行中的 Pod，采集也不会再更新「当日Pod」。当前版本已经拦住了这种情况：「新增资源」时「指定Pod」必须填写（≥0），编辑时只有采集过高峰期数据的服务才能设为 -1。旧版本登记的服务如果已经出现这个问题，在「配置」里把「指定Pod」改成期望的副本数，再「保存并扩缩容」。

### Q：开启「准入控制」时，「命名空间」下拉框是空的？

候选命名空间由该集群的 agent 实时从 K8S 读取（已排除 `kube-system`、`kubedoor`；master 会缓存 1 小时），不是来自时序库。下拉框为空并提示「获取命名空间列表失败」，一般是该集群的 agent 不在线，按上文「Agent 连接」排查。刚建的命名空间不在列表里时，先在「Deployment」页点「命名空间」旁的刷新图标，再重新打开。

### Q：`kubectl scale`、`kubectl edit` 或 HPA 设置的副本数被改回、在「配置」里改了却没生效？

都是预期行为：

- 管控命名空间里副本数以管控表为准：`kubectl scale`、HPA，以及用 `kubectl edit/patch/apply` 直接改 `spec.replicas`，都会被改回（直接改 `spec.replicas` 的这种需要新版 agent）。要长期改变副本数请修改「指定Pod」，短时扩容用「临时扩容」；需要 HPA 的服务不要放在管控命名空间里。
- 在「配置」里只「保存」时改动只写入数据库，要「保存并重启」或等下次发布才会应用；删除 Pod 让它重建不会生效。

更多现象见 [K8S资源管控功能说明](K8S资源管控功能说明.md) 的「常见问题」。

---

## AI 助手与 MCP

完整说明见 [AI 助手说明](../docs/ai-assistant.md)。

### Q：AI 助手可以不装或者关闭吗？

不能。AI 助手（kubedoor-ai）是控制端的必装组件，安装控制端时总会部署。模型地址、API Key、模型名由每个用户在自己的浏览器里配置，API Key 不会保存在服务端；没有配置模型的用户不会调用任何模型服务。只想关闭对外的 MCP 入口，见下文「怎么关闭外部 MCP」。

### Q：「测试连接」失败，或者报 `OpenAIModelNotFoundError`？

模型在顶栏「AI 助手」→「模型设置」里配置，只保存在当前浏览器（换浏览器要重新填）。需要兼容 OpenAI Chat Completions 接口、并且**支持工具调用（function/tool calling）**的模型。模型请求由控制端的 kubedoor-ai Pod 发出，不是浏览器，模型地址要能从这个 Pod 访问到。

- 「Base URL」填供应商的 API 基址，KubeDoor 会自动追加 `/chat/completions`：

  | 供应商给的接口地址 | 「Base URL」填写 |
  |---|---|
  | `https://api.example.com/v1/chat/completions` | `https://api.example.com/v1` |
  | `https://api.example.com/api/openai/v1/chat/completions` | `https://api.example.com/api/openai/v1` |

  `/v1`、`/api/openai/v1` 这类前缀要保留，只有 API 位于域名根路径时才只填域名；地址里不能带账号密码、查询参数或 `#` 片段。
- 「模型名（model ID）」填供应商 API 里准确的 model ID，不是页面展示名或自定义别称，并确认该 API Key 有权调用这个模型。
- 报 `OpenAIModelNotFoundError` 或「模型服务返回 HTTP 404…」：先核对 Base URL 和模型 ID，再检查账号或 Key 的模型权限。

其它常见提示：

| 提示（节选） | 处理 |
|---|---|
| 「模型服务鉴权失败…」（HTTP 401 / 403） | API Key 错误，或没有该模型的权限 |
| 「模型服务返回 HTTP 405」 | Base URL 不是 Chat Completions 的 API 基址 |
| 「模型服务限流或额度不足（HTTP 429）」 | 检查额度后重试 |
| 「连接成功，但未返回有效工具调用」「模型服务拒绝工具调用参数」 | 模型或网关不支持工具调用，换一个支持的模型或网关 |
| 「AI 服务无法连接模型地址」「连接模型服务超时」 | 检查 kubedoor-ai Pod 到模型地址的 DNS、代理和出网策略 |
| 对话中「AI 执行失败（…），请检查模型、工具能力和连接。」 | 先用「测试连接」按上面几条排查 |

失败提示末尾带有「诊断 ID」，可以在 AI 服务日志里找到同一条记录（日志不记录 API Key）：

```bash
kubectl -n kubedoor logs deploy/kubedoor-ai --since=15m | grep 模型连接测试失败
```

DeepSeek 等供应商的填写示例见 [AI 助手说明](../docs/ai-assistant.md)。

### Q：AI 提示「此 Agent 版本不支持通用 AI 工具，请升级 Agent 或上传 kubeconfig…」或「Agent 不在线，请使用已配置的 kubeconfig」？

AI 的通用 K8S 工具（K8S API、kubectl、istioctl、Pod 内命令等）要么经支持该能力的 agent 在集群内执行，要么用「AI Kubeconfig」直连。两者都有时优先经 agent（master 复核、agent 二次校验，诊断命令也在业务集群里跑），agent 离线或版本不支持时才用 kubeconfig。任选其一恢复：

- 提示「Agent 不在线」时先让 agent 恢复在线（见上文「Agent 连接」）；提示版本不支持时，把该集群的 agent 升级到与控制端相同的版本（改 `TAG_AGENT` 后 `./install.sh agent`，或在「系统管理 → Agent管理」点「更新」）。
- 网页安装的 Agent（包括安装向导第 6 步在本集群装的）会在安装时用 Agent 服务账号自动配置「AI Kubeconfig」，列里显示「自动配置」，不用再上传。显示「未配置」的（脚本安装、早先安装的，或自动配置没成功的，原因见该集群的安装记录）可以在「系统管理 → Agent管理」的「AI Kubeconfig」列「上传」kubeconfig（仅系统管理员；YAML / JSON，最大 1 MiB），测试通过后保存。只接受自包含的配置：CA 证书只能内嵌、不能引用文件，凭据只能是 token 或内嵌的客户端证书和私钥，不支持 `exec`、`auth-provider` 插件。手动上传的不会被之后的自动配置覆盖。

已入库的历史数据和监控指标等现有接口不受影响。

### Q：AI 提示「自由指标查询需要 VictoriaMetrics；现有 Prometheus 指标接口仍可使用」？

AI 自己写 MetricsQL 查询只在时序库是 VictoriaMetrics 时可用（`PROM_TYPE` 为 `Victoria-Metrics-Single` 或 `Victoria-Metrics-Cluster`）。时序库是 Prometheus 时，AI 仍可使用 KubeDoor 现有的指标接口。

### Q：「系统管理 → Agent管理」的「AI Kubeconfig」列显示「AI 未启用」？

AI 助手没有开关，这个提示表示 Web 暂时连不上 kubedoor-ai（此时「上传」「管理」按钮不可用）。检查：

```bash
kubectl -n kubedoor get pod -l app=kubedoor-ai
kubectl -n kubedoor logs deploy/kubedoor-ai --tail=50
```

kubedoor-ai 启动时要连接 PostgreSQL，并读取 Secret `kubedoor-ai-security` 里的密钥，数据库不通或密钥无效都会导致启动失败。

### Q：「AI Kubeconfig」列的「自动配置」是什么？网页安装的集群为什么没有显示「自动配置」？

「自动配置」表示网页安装 Agent 时，master 读取了该集群 Secret `kubedoor-agent` 里 Agent 服务账号的长期令牌（权限与 Agent 相同），集群地址和 CA 沿用安装时的 kubeconfig，交给 kubedoor-ai 测试连通后保存。上传的个人 kubeconfig 本身不长期保存。

没有显示「自动配置」时，在「系统管理 → Agent管理」→「安装 Agent」打开该集群的安装记录，「AI Kubeconfig」一行写着原因，常见的有：

- kubedoor-ai 连不上该集群的 API Server（测试没通过）：安装时是 master 去连的，kubedoor-ai 和 master 在同一个命名空间，一般网络相同；多半是 API Server 只对安装时的出口放行，或安装后又关了。AI 照样经 Agent 工作，确实需要时再手动上传一份 kubeconfig。
- 该集群已有手动上传的 kubeconfig（列里显示它的 context 名）：自动配置不会覆盖它。
- 早于这个版本安装的集群或脚本安装的集群：重装一次，或手动上传。

### Q：AI 正在回答时，能开新会话、能补充消息吗？

都可以（网页 AI 助手；企微机器人暂不支持补充）。

- 执行中可以新建或切换会话，原来的会话在后台继续执行，会话列表上标「执行中」「待批准」，执行完或需要批准时右下角弹通知，点一下就切过去。勾了「自动批准执行」时，后台会话需要批准的操作也会直接批准（外部 MCP 发起的除外）；这只在浏览器开着时生效。
- 执行中直接在输入框里发消息就是「补充」：AI 在当前这批工具调用结束后读到，并在同一轮里调整方向；AI 正在等你批准时，补充在你批准或拒绝之后交给 AI；AI 已经在写最终回答、来不及读的补充，等这一轮答完后自动作为新的一轮发出，不用再点发送（和 Claude Code、Codex 的做法一样）。
- 还没交给 AI 的补充显示在输入框上方，可以撤回（内容放回输入框），也可以点「立即发送」（或按 Ctrl + Enter）：打断 AI 当前的工作，马上用这些补充开始新的一轮。点「停止」或执行失败时，还没送达的会标「未送达」。
- 在一轮中途交给 AI 的补充算在这一轮里，这一轮不能「重新生成」或「编辑」（重做会丢掉补充），直接继续提问即可。

### Q：怎么让 AI 助手调用我自己的 MCP 服务（地图、工单、知识库等）？

打开 AI 助手，点右上角「MCP 管理」→「添加 MCP」：填名称、选连接方式（Streamable HTTP 或 SSE）、填 URL，需要鉴权的在「请求头」里加（如 `Authorization: Bearer xxx`），也可以把 key 放在 URL 参数里。先「测试连接」，能列出工具再保存。启用后直接在对话里提问，AI 会按需调用。

- 配置按账号隔离，只有自己能看到；URL 和请求头加密保存在服务端，请求头的值不回显，编辑时留空表示不修改。
- 默认「只读工具自动执行」：MCP 服务声明为只读的工具直接调用，其余工具调用前要在对话里批准（对集群只读的账号也能批准自己的 MCP）；可以改成「全部自动执行」或「每次都需批准」。
- 连接失败时列表里会写原因：HTTP 401/403 查请求头里的鉴权信息；HTTP 404、400、405 多半是 URL 路径或连接方式选错了（Streamable HTTP 地址通常以 `/mcp` 结尾，SSE 通常以 `/sse` 结尾）；「无法连接」「无法解析域名」说明 kubedoor-ai 所在的 Pod 访问不到这个地址。
- 不支持本地 stdio 的 MCP 和 OAuth 登录；目前只在网页 AI 助手里可用，企微机器人不会调用。详见 [AI 助手文档](../docs/ai-assistant.md#接入自己的-mcp)。

### Q：AI 能看服务的源码排障吗？提示「没有开启允许 AI 下载并分析源码」？

先由系统管理员在「系统管理 → 获取代码接口」配置并启用接口（Deployment 页「获取代码」用的就是它）。之后网页和企微的 AI 都能按 Deployment 或 Pod 查当前镜像和代码链接。

- 要让 AI 下载源码、按异常搜索和阅读代码，还要在同一页面「AI 助手」卡片里打开「允许 AI 下载并分析源码」（默认关闭）。打开前请确认：AI 读到的源码片段会作为对话内容发给模型服务商。
- 源码由 kubedoor-ai 在服务端下载接口返回的 `download_url`：不带接口请求头，会跟随重定向，地址要能从 kubedoor-ai 的 Pod 访问到。报「下载失败」「无法连接」时先从这个 Pod 访问一下下载地址；报压缩包格式不对时，确认下载链接返回的是 .tar.gz、.zip 等压缩包而不是登录页。
- 下载的源码缓存在 kubedoor-ai 的临时目录，24 小时没用自动删除；关掉开关后已下载的源码也不能再用。详见 [AI 助手文档](../docs/ai-assistant.md#服务源码查询与分析)。

### Q：「获取运行配置」点了没反应或报错？AI 能看服务配置、查数据库吗？

「获取运行配置」（Deployment 页、Deployment 明细里的 Pod、Pods 页的操作菜单）调用的是你们自己提供的接口：系统管理员在「系统管理 → 获取运行配置接口」填写接口地址和请求头并保存，页面右侧写明了入参和返回格式。

- 按钮置灰：账号在这个集群没有「查看运行配置」权限（默认读写及以上），在「系统管理 → 人员和AI权限与审批」调整。接口返回的是明文密码，请只给需要的人开放。
- 提示「还没有配置获取运行配置接口」：接口没配置或没启用。报超时：接口在设定的超时时间内（默认 60 秒，含接口返回 202 后的重试）没有采集完，稍后再点一次，或者调大超时。其他错误会显示接口返回的状态码和原因，可以先在配置页的「测试」卡片里试。
- AI：在同一页面「AI 助手」卡片里打开「允许 AI 获取运行配置」（默认关闭）后，网页和企微的 AI 都能按 Deployment 或 Pod 获取运行配置。AI 看到的密码、密钥是占位符，明文不会发给模型服务商。
- AI 还能用配置里的连接信息只读查询 MySQL、Redis、Elasticsearch（例如核对某条数据、查慢 SQL、看 Redis key），要「AI 查询数据库 / Redis / ES」权限（默认读写及以上），默认每次要提问人批准。查询优先从业务集群里的 agent 发起，提示「此 Agent 版本不支持数据库 / Redis / ES 查询」时升级 agent 镜像。详见 [AI 助手文档](../docs/ai-assistant.md#运行配置与数据查询)。

### Q：外部 MCP 客户端怎么接入？

外部 MCP 由 kubedoor-ai 提供，经 Web 的 nginx 对外开放，`ENABLE_MCP` 默认为 `true`。

| 项 | 值 |
|---|---|
| 地址（推荐） | `http://<节点IP>:<Web NodePort>/mcp`（Streamable HTTP） |
| 兼容地址 | `http://<节点IP>:<Web NodePort>/sse`（SSE，消息走 `/messages`） |
| 认证 | 独立的 MCP Token：右上角用户头像菜单「接入 MCP」生成，请求头 `Authorization: Bearer <token>`；不支持账号口令 |
| 工具 | 只有一个统一入口 `kubedoor_tool`（`operation=clusters` 列集群，其余按工具目录执行）；目录见 `kubedoor://tools`，用法见 6 个 Skill 资源 |

Token 的生成、重新生成和撤销都在右上角用户头像菜单「接入 MCP」里，弹窗里会给出已经填好的客户端配置。明文 Token 只显示一次，请立即保存；重新生成或撤销后旧 Token 立即失效。

- 返回 401 说明没带或带错了 MCP Token（可能已撤销或重新生成）。kubedoor-ai 本身只在集群内（ClusterIP），必须经 Web 地址访问。建议在 Web 前加 HTTPS（见「生产环境需要 HTTPS 吗」）。
- 权限分两层：先看该账号对各集群的权限（设为「无」的集群看不到），再按「系统管理 → MCP权限与审批」的工具类别勾选（默认只读账号只能调用查询类工具，变更 / 通用 / 定时要读写及以上）；本地账号和 LDAP 账号都可以用。
- 需要批准的操作（由「MCP权限与审批」的「审批」列决定，默认包括重启、扩缩容、更新镜像、删除或隔离 Pod、JVM 诊断等写操作）不会直接执行，而是返回 `"pending": true` 和 `browserlink`（形如 `/#/workbench/index?ai_session=…&ai_run=…` 的相对路径）。在浏览器打开 Web 地址加上这段路径，用**同一个账号**登录，在弹出的 AI 对话里点「批准这次操作」或「拒绝」，30 分钟内有效。执行结果不会推回 MCP 客户端，需要再调用查询工具确认。不需要批准的操作直接执行并返回结果。
- 每次 MCP 调用都会在该账号名下记一条「MCP · <操作名>」记录（请求、参数和结果，失败时带原因）。AI 助手的会话列表默认只显示对话，勾选左下角「查看 MCP 请求」才显示这些记录（从批准链接打开时会自动切过去）；MCP 记录只能查看和批准 / 拒绝 / 停止，不能在里面继续提问。

### Q：MCP Token 在哪里生成？能用账号密码吗？

不能。外部 MCP 只认右上角用户头像菜单「接入 MCP」里生成的独立 Token：点「生成 MCP Token」后把明文保存好（只显示一次），填到客户端的 `Authorization: Bearer <token>` 请求头里。Token 继承你的集群权限和「MCP权限与审批」，不能用来登录 Web；重新生成或撤销后旧 Token 立即失效。

### Q：怎么关闭外部 MCP？

在 `kubedoor.conf` 里设 `ENABLE_MCP="false"`，然后：

```bash
./install.sh master
kubectl -n kubedoor rollout restart deploy/kubedoor-web
```

脚本会从 nginx 配置里删掉 `/mcp`、`/sse`、`/messages` 三个入口；nginx 配置以 subPath 方式挂载，要重启 kubedoor-web 才生效。网页里的 AI 助手不受影响。

---

## 账号与权限

### Q：账号和权限是怎么管理的？为什么提示没有权限？

登录、账号、权限都由 KubeDoor 自己管理（nginx 不再做认证），在 Web 的「系统管理」里配置，改完立即生效：

- **账号**：本地账号，以及 LDAP 账号（「系统管理 → LDAP 设置」配置并测试，首次登录自动开通）。登录时先匹配本地账号，本地没有再走 LDAP。
- **全局角色**：系统管理员 / 集群管理员 / 读写 / 只读（默认）/ 无。系统管理员在所有集群都是管理员，另外能管理用户、LDAP、企微机器人、Agent 和「人员和AI权限与审批」；集群管理员在没有单独授权的集群是管理员，但不能做系统管理。「无」表示默认看不到任何集群，只能访问单独授权的集群。
- **集群授权**：在「用户与权限」里给用户指定某个集群「管理员 / 读写 / 只读 / 无」，**优先于全局角色**（系统管理员不能单独授权）；没有单独授权的集群按全局角色兜底。设为「无」的集群在下拉框、告警、事件、AI 助手里都看不到。
- **能做哪些操作**：在「系统管理 → 人员和AI权限与审批」里按操作类型（重启、扩缩容、删除 Pod、编辑 YAML、网页终端、CoreDNS 修改、Istio 修改等）勾选只读 / 读写 / 管理员能不能做，只有系统管理员能改。默认和以往一样读写及以上能做、只读不能做，只有 CoreDNS 修改、Istio 修改默认只有管理员能做。没有权限时会提示「当前账号在集群 xxx 是「只读」权限，不能执行「扩缩容」」，页面上对应的按钮也会置灰。
- 选中只读集群时，集群下拉框旁会显示「只读」；是「管理员」权限的集群显示「管理员」。
- 「系统管理」（含 Agent管理）只有系统管理员能看到。
- 例外：「更新」镜像对没有「更新镜像」权限的只读账号也可能放行，由 master 按「镜像管理 → 镜像更新规则」判断，见 [K8S微服务镜像更新配置说明](K8S微服务镜像更新配置说明.md)。
- 查看 Secret 的 YAML 需要该集群的「查看 Secret 内容」权限，「获取运行配置」需要「查看运行配置」权限（默认都是读写及以上）。
- AI 助手、企微机器人按这张表：没有权限的操作直接拒绝；有权限时按表里的「审批」列决定要不要你批准（默认业务变更和 kubectl 等修改要批准）。AI 的共享记忆属于全局资源，要全局角色是读写、集群管理员或系统管理员才能编辑。
- **MCP 权限与审批**：外部 MCP（Claude Desktop、Cursor 等）不按上表，单独在「系统管理 → MCP权限与审批」里配置：工具按「查询 / 变更 / 通用 / 定时」分类，按账号在该集群的有效权限勾选只读 / 读写 / 管理员，并单独决定要不要审批；Skill 按全局角色勾选。没有集群权限的账号，MCP 连集群都看不到。保存后立即生效（AI 服务最多缓存 5 秒）。
- 所有登录、账号与权限变更（含「人员和AI权限与审批」和「MCP权限与审批」的修改）、写操作（含越权被拒）都记在「系统管理 → 操作审计」。

### Q：怎么让只读账号也能让 AI 在 Pod 里执行查看命令？企微配置页的「只读用户执行权限」开关去哪了？

这个开关已经删除，由「系统管理 → 人员和AI权限与审批」取代，网页 AI、企微 AI 规则一样；MCP 另见「MCP权限与审批」：

- 在「AI 在 Pod 内执行查看命令」这一行勾上「只读」（会联动勾上读写、管理员），保存后立即生效（AI 服务最多缓存 5 秒）。
- 查看命令要整条命令的每个命令都在页面上的「查看命令」清单里，并通过内置参数检查（如 curl 只能 GET / HEAD / OPTIONS、find 不能 `-exec` / `-delete`），否则按「其他命令」或「高危命令」那一行处理。不要把 awk、sed、python 这类能执行任意命令的程序加进查看命令清单。
- 高危命令（rm、kill、dd 等，清单可在同一页面维护）不管怎么配置都要提问人批准。
- 想让某类 AI 操作不用每次都批准（或者反过来都要批准），改这一行的「审批」列即可；网页 AI 里勾选「自动批准执行」后，需要审批的操作（含高危命令）都会自动批准，选择按账号记在当前浏览器（MCP 的审批单独在「MCP权限与审批」里配置）。
- 网页上的 Pod 终端是交互式 shell，不受清单影响，只能按「网页 Pod 终端」整体放开或关闭。

### Q：怎么添加账号、改口令？忘了口令怎么办？

- 系统管理员在「系统管理 → 用户与权限」里新建本地账号或添加 LDAP 账号、改全局角色、分配集群权限、重置口令、禁用或强制下线。系统管理员代设或重置的口令，用户首次登录必须自己修改。
- 每个人在右上角的用户菜单里「修改口令」（只有本地账号可以；LDAP 账号的口令在 LDAP 里改）。改完其它终端的登录会自动退出。
- 内置超级管理员 `kubedoor`（出厂口令 `kubedoor`，首次登录强制修改）只能由它自己改口令，任何人都不能删除、禁用它或改它的权限。
- 内置 Agent 账号 `Up4biLko1dNh` 改了口令后，要同步修改各业务集群的 `MASTER_WS`（集群里是 `kubedoor-agent-config` 的 `KUBEDOOR_MASTER`）并重启 agent。
- 忘了口令（包括 `kubedoor`）：在 master 容器里执行 `kubectl -n kubedoor exec -it deploy/kubedoor-master -- python3 -m auth.reset_password <用户名>`，按提示输入新口令。
- 同一账号同一来源连续输错 5 次会锁定 15 分钟（`AUTH_LOGIN_MAX_FAILURES` / `AUTH_LOCK_MINUTES`）。

### Q：Grafana 怎么访问？只读账号在 Grafana 里有什么权限？

- Grafana（kubedoor-dash）不单独暴露端口，只能经 Web 访问：`http://<节点IP>:<Web NodePort>/grafana/`；「高峰资源看板📊」「K8S监控看板📊」「节点监控看板📊」三个菜单也是内嵌它。登录 Web 后不需要再登录 Grafana，没登录直接打开会跳到 Web 的登录页。
- Grafana 用 auth proxy 方式接入 KubeDoor 的登录：**KubeDoor 系统管理员在 Grafana 里是 Admin，其他账号（包括集群管理员）都是 Viewer**（只能看看板，不能改看板）。
- Grafana 看板做不到按集群隔离，所以**只对能看到全部集群的账号开放**：对任何集群设了「无」的账号看不到这三个看板菜单，直接打开 `/grafana/` 会返回 403。
- Grafana 的 PostgreSQL 数据源用的是 `PG_USER`，Viewer 也能借数据源查询库里的数据（本地账号口令哈希加了 pepper、LDAP 绑定口令加密存储，拿到也用不了）。对此敏感时，给 Grafana 单独建一个只读 PG 账号，只授权看板用到的 `k8s_*` 表。
- 在 Grafana 页面上改的看板，Pod 重启后会丢失（看板由 ConfigMap 下发）；要长期修改请改 `src/kubedoor-setup/resources/dashboards/*.json`，看板随 master 镜像发布，执行 `sh install.sh upgrade` 时下发（会覆盖集群里的 `kubedoor-dash-*` ConfigMap，直接在集群里改过的也会被覆盖，旧内容在升级备份里）；旧脚本部署也可以重跑 `./install.sh master`。

### Q：生产环境需要 HTTPS 吗？

建议加。Web、Grafana、AI 助手和外部 MCP 都走同一个 NodePort，默认是 HTTP：登录口令、会话 Cookie、AI 请求里带的模型 API Key、工具输出都在网络上明文传输；跨集群 agent 用 `ws://` 时，Agent 账号的口令也写在地址里。TLS 在 nginx 前面的负载均衡上终结时，把 `kubedoor-config` 的 `AUTH_COOKIE_SECURE` 设为 `"true"`，让会话 Cookie 只走 HTTPS。

KubeDoor 不提供 Ingress 模板，请在 `kubedoor-web` 这个 Service 前放自己的 Ingress 或负载均衡来终止 TLS，并注意：

- 要支持 WebSocket 升级：`/ws`（agent 连接）、`/ws/pod-logs`、`/ws/workload-status`、`/grafana/api/live/`。
- AI 对话（`/api/ai/`）和 MCP（`/mcp`、`/sse`）是流式长连接：关闭响应缓冲，把读超时调长（Web 自带的 nginx 分别是 1 小时和 24 小时）。
- 换成 HTTPS 地址后：跨集群 agent 的 `MASTER_WS` 改为 `wss://<Agent账号>:<口令>@<域名>`；「系统管理 → 通用配置」里的 KubeDoor 访问地址（IM 告警里【屏蔽】链接的地址）也改成 HTTPS 地址。
- vmagent 直连时序库，不经过 KubeDoor 入口：时序库的写入地址要单独配置各业务集群可达的网络；需要加密时给时序库（或它前面的 vmauth、反向代理）配 HTTPS，写入地址用 `https://`。

---

## 告警与通知

### Q：修改了 K8S 事件告警规则，没有生效？

- 规则在「系统管理 → 事件告警规则」配置（界面配置 / JSON 两种模式），存数据库，**保存后马上生效**，不用重启 master。
- 保存前可以点「试运行」，用最近的真实事件看会忽略多少条、每条规则命中多少条。
- 还没保存过时用的是内置默认规则（页面上有提示）；从旧版本升级时，原来 ConfigMap `kubedoor-master-file-cfg` 里的规则会自动导入（见[部署文档](../deploy/README.md)的升级说明）。
- 保存时会严格校验，写错时会指出是第几条规则的哪个条件；JSON 模式不能写注释、不能有尾逗号。
- 「告警屏蔽」对 K8S 事件告警不起作用，想停掉某类事件告警请改规则。

规则语法见 [K8S事件告警规则配置说明](K8S事件告警规则配置说明.md)。

### Q：想让某些集群不发事件告警，结果反而只有它们在告警？

`global_ignore_rules`（忽略规则）的条件描述的是「哪些事件**不**告警」，在里面用 `not_contains` 是双重否定，很容易写反。`contains`、`not_contains` 都是子串匹配，不区分大小写。

写法 A：`"k8s": {"contains": ["test-a", "test-b"]}` —— 这两个集群不告警，其它集群照常告警。

| 集群名 | 是否忽略 | 是否告警 |
|---|---|---|
| test-a | 是 | 否 |
| test-abc | 是（子串包含 test-a） | 否 |
| prod-k8s | 否 | 是 |

写法 B：`"k8s": {"not_contains": ["prod"]}` —— 名字不含 prod 的集群都不告警，只有名字含 prod 的集群告警。

| 集群名 | 是否忽略 | 是否告警 |
|---|---|---|
| prod-k8s | 否（含 prod） | 是 |
| PROD-BJ | 否（不区分大小写） | 是 |
| preprod | 否（子串包含 prod） | 是 |
| test-k8s | 是 | 否 |

常见错误：想「不告警 test-a、test-b」，却写成 `"k8s": {"not_contains": ["test-a", "test-b"]}`，结果除这两个集群以外全部被忽略，只剩它们告警。出厂规则里的「环境过滤规则」列的是维护者自己的测试集群，对你的环境等于不过滤，请改成自己的集群名。改完同样要重启 master。

### Q：收不到告警或操作通知？

KubeDoor 有四类 IM 通知，机器人配置的位置不同：

| 通知 | 发送方 | 机器人来自 | 修改后 |
|---|---|---|---|
| 指标告警（vmalert → Alertmanager → kubedoor-alarm） | kubedoor-alarm | 「系统管理 → 消息通知」：按告警的集群标签选该集群单独配置的群，没有就用全局配置（Alertmanager 的通知地址固定为 `/msg/kubedoor`，不带 token） | 保存后最多 15 秒生效（kubedoor-alarm 按集群缓存 15 秒），不用重启 |
| K8S 事件告警 | kubedoor-master | 「系统管理 → 消息通知」：**事件所在集群**单独配置的群，没有就用全局配置 | 保存后马上生效，不用重启 |
| 运维操作通知（扩缩容、重启、更新镜像、隔离、准入等） | 各集群 kubedoor-agent 交给 kubedoor-master 发送 | 同上，按通知来自哪个集群选群 | 同上 |
| 采集时发现新服务、自动加入管控表的提示 | kubedoor-master | 同上，按服务所在集群选群 | 同上 |

- 先在「系统管理 → 消息通知」点「发送测试消息」：测试失败时页面会显示 IM 返回的错误（例如 token 错误、关键词不匹配）。全局和该集群都没有配置时，通知不会发送。
- 机器人地址可以粘贴整条 Webhook 地址，也可以只填密钥部分：企业微信是 `key=` 后面的值，钉钉是 `access_token=` 后面的值，飞书是 `/hook/` 后面的值，Slack 是 `/services/` 后面的部分。钉钉的「加签」、飞书的「签名校验」目前不支持，请用「自定义关键词」。
- 钉钉机器人的安全设置请把「自定义关键词」设为「告警」。
- 群机器人有频率限制（企业微信、钉钉约每分钟 20 条），KubeDoor 按机器人排队限速发送；Agent 断线期间的运维操作通知会暂存（最多 200 条、30 分钟），重连后补发，晚到超过 1 分钟的会标注「延迟送达」和产生时间。
- 看日志：指标告警看 `kubectl -n kubedoor logs deploy/kubedoor-alarm`；事件告警、运维操作通知、管控表通知都由 master 发送，看 `kubectl -n kubedoor logs deploy/kubedoor-master`，发送失败会记录 IM 返回的错误码（日志里不含 token）。

### Q：修改了 vmalert 告警阈值，没有生效？

内置的指标告警规则在 ConfigMap `vmalert-config` 里，vmalert 不会自动重新加载，改完要重启：

```bash
kubectl -n kubedoor edit configmap vmalert-config
kubectl -n kubedoor rollout restart deploy/vmalert
```

重跑 `./install.sh master` 会用模板覆盖，长期修改请改 `src/kubedoor-setup/resources/manifests/master/71-vmalert.yaml`。

### Q：「告警面板」「K8S告警详情」里没有记录？

- 只有名字以 `K8S_Pod` 开头的指标告警会入库（Alertmanager 把它们额外发一份到 kubedoor-alarm 的 `/alert/store`）；节点、Deployment 等其它告警只发通知、不入库。命中「告警屏蔽」的告警照常入库，只是不发通知。
- 入库依赖 vmalert → Alertmanager → kubedoor-alarm 这条链路。`ENABLE_ALERTMANAGER="false"` 用自己的 Alertmanager 时，要把 webhook 指到 `http://kubedoor-alarm.kubedoor/alert/store`（入库）和 `http://kubedoor-alarm.kubedoor/msg/kubedoor`（通知，发到哪个群在「系统管理 → 消息通知」里配置；kubedoor-alarm 按每批告警 `commonLabels` / `groupLabels` 里的集群标签选群，所以通知路由的 `group_by` 要带上集群标签，一批告警混了几个集群时用全局配置）。
- K8S 事件告警不在这两个页面里，在「K8S事件详情」按「级别」=「已告警」筛选。

### Q：IM 告警里的【屏蔽】链接打不开？

链接地址按顺序取：「系统管理 → 通用配置 · 访问地址」里填了 KubeDoor 访问地址时，打开 KubeDoor 的「告警屏蔽」页并预填条件；否则用 Alertmanager 外部地址（Alertmanager 页面）；两者都没填时是相对地址，在 IM 里打不开。在通用配置里填上 KubeDoor 访问地址（如 `http://<节点IP>:<Web NodePort>`，加了 HTTPS 就填 HTTPS 地址），保存后不用重启，十几秒内生效。

新建或解除屏蔽规则，最长要等「告警屏蔽规则缓存」的秒数（通用配置 · 高级，默认 15 秒）才生效。规则写法见 [告警屏蔽说明](../docs/alert-silence.md)。

---

没有覆盖到的问题，欢迎到 [GitHub Issues](https://github.com/CassInfra/KubeDoor/issues) 反馈。
