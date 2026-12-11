# kubedoor-ai：KubeDoor AI / Skills / MCP 服务

`kubedoor-ai` 是实际运行的 Python 服务，同时提供 Web AI 对话、Skills 接口和外部 MCP。
它复用 DeepAgents SDK、LangGraph PostgreSQL checkpoint 和 KubeDoor 现有接口，支持
多轮对话、新建会话、历史恢复、流式输出、工具调用和人工批准。

[`kubedoor-tools`](../kubedoor-tools/README.md) 是安装到 AI 与 Agent 镜像中的共享
Python 执行库，负责 Kubernetes SDK、CLI 和 Pod exec；它不监听端口，也不需要单独部署。
会话、鉴权、集群边界、审批与审计由本服务及 KubeDoor 网关负责。

完整使用说明、架构图和选型依据见 [AI 助手说明](../../docs/ai-assistant.md)。

## 模型与会话

网页 AI 助手的「模型设置」有两种模型，标题右边的开关切换，选择按登录用户名保存在当前浏览器：

- **企微专用模型**（默认）：管理员在「企微 AI 机器人」里配置的模型（`kubedoor_ai_wecom_config`，加密保存）。
  浏览器在发送、批准后继续、生成标题、总结记忆、测试连接时只传 `provider: {"source": "wecom"}`，
  `Service.provider()` 换成企微配置（`WeComIntegration.shared_settings`，机器人停用时也给），API Key 不经过浏览器；
  没配置好时返回 409 `shared_model_unavailable`。`GET /api/ai/bootstrap` 的 `shared_model` 给只读显示用，
  只有 `api_key_set` 说明有没有 Key（不能叫 `has_api_key`：接口出口的 `redact` 会把 `*_api_key`、`*_token`
  这类键的值打码）。没有手动选择过的账号默认企微专用模型，管理员还没配置、浏览器里又有自定义配置时先用自定义。
- **自定义模型**：用户自己配置 `base_url`、API key 和模型名，按登录用户名保存在当前浏览器。

模型需要支持 OpenAI-compatible Chat Completions
工具调用；服务显式关闭 Responses API。无鉴权的本地模型允许 API key 留空。

`base_url` 填写供应商的 API 基址，例如 `https://api.example.com/v1`，SDK 会自动
追加 `/chat/completions`。若供应商使用 `/api/openai/v1` 等路径前缀，应完整保留；
仅当其 API 位于域名根路径时才只填写域名。填写完整的
`https://api.example.com/v1/chat/completions` 也会自动识别为对应基址。
模型名必须是供应商 API 请求中的准确 `model` ID，且当前 API key 可调用该模型；
页面展示名或自定义别称不一定可用。测试返回 `OpenAIModelNotFoundError` 时，先核对
API 基址与模型 ID，再确认该账号或 API key 的模型使用权限。

连接测试会检查实际工具调用能力；能返回文字但不能调用工具时，界面会显示失败提示。
测试接口返回 HTTP 422 通常表示本服务封装的模型测试失败，不代表供应商也返回了
422。应结合提示与响应中的 `error.code`、`error.details.upstream_status`、
`upstream_code` 和 `upstream_param` 判断网络、鉴权、地址、模型或协议问题。
早期 URL 参数校验失败返回 HTTP 400。供应商的安全错误提示保留在
`error.details.upstream_message`；它不会包含完整响应 body。

排查时复制诊断 ID（响应中的 `error.details.diagnostic_id`），查看同 ID 的日志：

```bash
kubectl -n kubedoor logs deployment/kubedoor-ai --since=15m
```

命名空间与示例不同时替换 `kubedoor`。查找“模型连接测试失败”记录中的
`diagnostic_id`，日志包含失败阶段、异常类型、上游状态、API 主机与路径及模型 ID，
不记录 API key、URL 查询参数、请求 body 或供应商完整响应。

使用 DeepSeek 官方 API 时，可填写 Base URL `https://api.deepseek.com`、模型
`deepseek-flash` 和官方 API key。官方 API 兼容 `/v1` 基址；若使用第三方网关，
地址、模型 ID 和 key 均按网关文档或模型列表填写，不能假定与官方完全相同。
DeepSeek 默认启用思考模式（强度 high）。模型设置里的「思考强度」可改为 low、max 或关闭：关闭时
请求带 `thinking: {"type": "disabled"}`，其他强度传 `reasoning_effort`，保持「默认」时请求里不带
这两个参数；其他模型忽略这项设置。服务使用
`langchain-deepseek==1.2.1`，保留普通及流式响应中的 `reasoning_content`，并补齐
后续工具调用和多轮请求中的回传，避免思考模式的上下文丢失。工具选择采用模型默认
行为，不强制 `tool_choice=required` 或指定工具。当前沿用 Chat Completions，
暂不接入 Responses API；前端仅支持文本输入。各项官方文档核对见
[DeepSeek 配置与兼容性](../../docs/ai-assistant.md#deepseek-配置与兼容性)。

模型 API key 仅在本次运行内存中使用，不作为配置写入数据库、checkpoint、日志或
外部 trace。用户输入、模型输出、工具结果和跨流式片段中回显的本次 key 会在持久化前过滤。
会话历史、运行状态、事件、审批动作与 checkpoint 存入 PostgreSQL，服务重启后仍
可恢复待批准操作。已经派发且没有获得结果的写操作标记为“结果未知”，不会自动重试。

每轮只选择一个 K8S 集群；命名空间、Deployment、Pod 可选具体资源或“全部”。
集群是该轮操作的硬边界，其余选择是上下文与默认参数，模型可查询同集群的关联资源。
后续轮次可以切换集群，历史保留每轮的集群标记；活动运行或待批准动作需先停止或拒绝。

资源选择按集群 → 命名空间 → Deployment → Pod 逐级按需加载；具体父级未选或为
“全部”时不预取下级全集群列表。切换上级清空下级并取消旧请求，各级独立加载。
模型上下文只包含实际已选资源，不包含菜单候选列表或未选字段；“全部”的查询
语义及 AI 自主调用工具查询同集群资源的能力保持不变。

新建会话先打开本地未发送草稿，首次发送时持久化，刷新页面不保留未发送草稿。
已访问会话可先显示页面内的历史缓存，再同步最新运行和审批状态；同步期间可继续
输入或切换，核验完成后才开放发送和审批。切换会话会取消旧读取，刷新或切换登录
账号会清除缓存。服务端核对会话归属后并行读取历史与活动运行状态。
桌面对话窗口加宽、加高并适配可用屏幕，手机保持全屏。

会话列表上方可以搜索：按标题和消息内容匹配本人的网页会话（`GET /api/ai/sessions?q=`，最多 50 个），
结果显示最近一条命中消息的片段。

会话分两种来源（`kubedoor_ai_sessions.origin`）：`chat` 是网页对话（含管理员批量执行的独立会话），`mcp` 是
外部 MCP 客户端调用花折 MCP（`Service.mcp_call`，每次调用一个会话）。列表和搜索都带 `origin` 参数，缺省只返回
`chat`，`origin=mcp` 只返回 MCP 调用（网页左下角「查看 MCP 请求」），在库里过滤、不让前端拿全量再筛；
`all=1`（管理员看所有人）同样按它过滤。升级时第一次加这一列会按任务的 `origin` 把旧的 MCP 会话回填出来（只回填一次）。
列表每项带 `active_status`（running / waiting_approval / null）和 `active_run_id`，前端标「执行中」「待批准」。

几个会话可以同时跑：切走的会话在服务端继续执行，切回来按事件序号接上。前端在有会话切到后台时每 3 秒查
`GET /api/ai/sessions/active`（本人网页会话里进行中的任务，含 MCP 发起的），跑完或等待批准时提示；勾了
「自动批准执行」的，后台会话的待批准操作也由前端读 `GET /api/ai/runs/{id}`（状态和 `pending_actions`）后
批准，外部 MCP 发起的仍然永不自动批准。每个会话同时只有一个进行中的任务（部分唯一索引
`kubedoor_ai_one_active_run`），同时进行的会话数不设上限。

**运行中补充**（类似 Claude Code 执行中按 Enter 排队）：网页对话执行中（或等待批准时）可以继续发消息，
`POST /api/ai/runs/{id}/messages`（`{id: 前端生成的 uuid, message}`，同一个 id 重试原样返回）。只收本人、网页对话、
进行中且没请求停止的任务（否则 409 `run_finished`，前端等这一轮结束后改成正常发送；企微和 MCP 的任务 400
`steer_unsupported`），每个任务最多排队 10 条（409 `too_many_queued`）。补充存在 `kubedoor_ai_messages`
（`kind='steer'`，`steer_state` queued → delivered / dropped，`queued_at` 是发送时间），还没交给 AI 的可以撤回
（`DELETE /api/ai/runs/{id}/messages/{mid}`，已送达 409 `steer_delivered`）。

- 交给 AI 的时机：主 Agent 下一次调模型之前（`runtime.SteeringMiddleware`，这时当前这批工具调用都已结束），
  作为一条用户消息追加进对话：`[用户在你执行过程中补充 · 北京时间 <发送时间>]` + 正文，几条一起到的合成一条、
  块之间空一行，id 是 `steer-<第一条补充的 id>`，不带本轮上下文块。等待批准时发的，批准或拒绝后恢复执行时交给 AI。
  子 Agent 不注入，主 Agent 等子 Agent 返回后就能看到。
- 交出补充时把这之前的输出落成一条助手消息（这段的文字、思考和工具卡片），补充的 `created_at` 改成送达时间、
  排在这条之后，刷新后看到的顺序和当时一致；之后的回答只带后来的工具卡片（`storage.UNASSIGNED_ACTIONS`）。
- 这一轮结束时还没交出去的（模型已经在写最终回答、没有下一次调模型了）：本轮照常结束，服务端用它们**开新的一轮**。
  轮末一个事务（`Store.finish_turn`）：锁住任务行 → 改成 completed → 转成新一轮（`Store._promote`：新任务沿用会话、账号、
  权限、范围、Skills 和提示词版本，`rewindable=true`；第一条补充改成新任务的提问，id 不变，内容是全部补充按发送顺序用空行
  连接，排在旧任务最后一条消息之后，其余补充删除；先改旧任务再 INSERT 新任务，不撞 `kubedoor_ai_one_active_run`）。
  旧任务的 `done` 带 `next_run_id`，本轮清理完后由 `Runtime.followup`（`Service.start_followup`）另起协程启动新任务。
  收补充的接口锁同一行：要么补充先进、被带进新一轮，要么这一轮先完成、补充报 `run_finished`。
- 立即发送：`POST /api/ai/runs/{id}/steer-now`（`{provider}`，和批准一样）打断当前这一轮，马上用排队的补充开新的一轮：
  `Runtime.cancel(keep_steers=True)` 停下旧任务（cancelled，补一条「已打断，改为处理你的补充…」而不是「任务已停止」、动作
  改成已取消，但排队的补充不标 dropped）
  → 锁住旧任务行转成新一轮（`Store.promote_steers`）→ `start_followup`；返回 `{run_id, status, message}`（`message` 是新
  提问那一行）。404 `not_found`、400 `steer_unsupported`、409 `run_finished`（已结束或已请求停止）、409 `nothing_queued`
  （没有排队的补充，不会停止这一轮；停止期间被撤回时旧任务已经停了）、409 `run_active`（会话里已经有别的进行中任务，
  补充标成 dropped）；模型配置有问题时在停止之前报错。旧任务的 done(cancelled) 由停止发出，不额外发事件。
- `start_followup` 和 `new_run` 一样准备本轮上下文（来源能力、网络架构摘要、用户接入的 MCP 目录、生效的 Skills），本轮
  上下文块和检查点里的 `user-<新任务 id>` 由 `run_graph` 按新任务生成，usage、模型调用预算从零算。准备失败（对集群
  没有权限了、master 不可用等）给新任务写一条说明、改成 failed（`error`、`done` 事件），不抛出；准备期间新任务已被停止的不启动。
- 停止和收尾不交错：`Runtime.cancel` 只停 running / waiting_approval 的任务（已经结束的不改写，例如轮末刚改成 completed、
  新一轮正在启动）；协程已经在收尾（`ctx.finalizing`：轮末，或停止 / 失败的处理中）时不再打断、等它写完；轮末收尾之前
  已经请求停止的，`finish_turn` 锁住任务行时发现，按停止结束（最终回答已经保存，不再补「任务已停止」）。
- 停止、失败、步数超限、服务重启时还没交出去的标成 dropped（立即发送停下的除外），先发 `steer_dropped` 再发 status / done。
- SSE 事件：`steer_queued`（`{message}`）、`steer_withdrawn`（`{id}`）、`steer`（`{messages}`，送达；前面如果落了一段
  会先发那段的 `message`）、`steer_dropped`（`{ids}`）。会话详情的消息不含排队中的补充，它们在 `active_run.queued`；
  `active_run.resume_seq` 是最后一个 `steer` 事件的序号，前端恢复时从它之后重放，不重复显示已落库的段。
- 有交给过 AI 的补充的那一轮不能重新生成 / 编辑（409 `turn_has_followups`，重做会丢掉补充）；补充开的新一轮是普通的一轮，
  可以。导出时补充算在它所在的那一轮，内网 / 公网分享只显示交给了 AI 的补充。

外部 MCP 调用的会话不管结果如何都写一条返回：成功（「调用成功」，或结果 `success=false` 时「调用失败：原因」）、
工具报错（「调用失败：原因」，原因也记到任务的 `error`）、建任务前就失败（照样留下请求和原因，不留空会话）；
要批准的由批准 / 拒绝（`finish_mcp`）或停止（`Runtime.cancel`）补写。正文一句话，参数和结果在工具卡片里（本任务的动作
记录，没有动作记录时合成一张）。会话详情的 `last_run`（最近一个任务的 `id`、`status`、`error`、`origin`）给前端说明
升级前那些只有请求的旧记录为什么没有返回。MCP 会话在网页上只读，不能继续提问（AI 没有这些调用的上下文）。
网页对话等待批准时停止（没有在跑的协程），`Runtime.cancel` 同样补一条「任务已停止」（立即发送打断的是「已打断，改为处理
你的补充」，`runtime.STEERED_NOTE`）带上工具卡片。

最后一轮可以「重新生成」（同样的问题、集群范围和引用的记忆再问一次）或「编辑」后重发
（`POST /api/ai/sessions/{id}/runs` 带 `replace_last: true`）。只能替换最后一轮，而且这一轮不能已经
执行过修改操作（AI 会忘掉这次修改、可能重复执行），也不能触发过上下文压缩；升级前的旧轮次不支持。
替换时从那一轮的用户消息（检查点里固定 id `user-<run id>`）起用 `RemoveMessage` 删掉，历史回到上一轮
结束时，前缀和原来逐字节相同，照样命中缓存；被替换的消息在库里标记 `replaced_at`，保留用于追溯、不再显示。

告警详情、K8S 事件、Deployment 和 Pod 的操作菜单里有「问 AI」：打开 AI 助手、新开一个会话、预选集群和
资源（只知道 Pod、不知道所属 Deployment 时选到命名空间），把告警或事件原文整理成问题放进输入框，
由用户确认后再发送。

### 上下文窗口、自动压缩与用量

模型设置（网页的「模型设置」和企微专用模型）有三项上下文配置：上下文窗口、最大输出（界面上按
K token 填写，1K = 1024）和压缩阈值（%）。按模型名自动预填：去掉网关路径前缀、不区分大小写后，
以 `deepseek` 开头为 1024K / 384K，以 `gpt` 开头为 1024K / 128K，其他模型按 1024K / 128K
预填并提示按实际情况填写（`gpt-4o-mini` 等旧型号实际只有 128K，要手动改小）。旧配置没有这些
字段时由服务端推断（同样的名称规则，其他模型优先用 LangChain 内置的模型 profile）。最大输出只用于
展示和校验，请求里不设置 `max_tokens`，沿用厂商默认。

请求输入达到「上下文窗口 × 压缩阈值」（默认 50%，可设 20%–80%）时，DeepAgents 用运维专用提示
摘要较早的消息，原文只保留最近约 10%；摘要分节保留用户目标与进展、资源准确名称、关键证据、
变更记录（已执行 / 已批准 / 被拒绝 / 结果不确定）、未完成事项和用户约束。被替换的原文写入
`/conversation_history/` 下的文件，模型需要时可以读回。模型返回「maximum context length」等超长
报错时会先摘要再重试一次。模型是 DeepSeek 时，自动摘要、会话标题和记忆总结这三类不带工具的
请求关闭思考（`thinking: disabled`），对话本身和「测试连接」按设置的思考强度。

所有模型请求都开启流式用量（`stream_usage`）。每轮结束（完成、失败、停止，以及进入等待审批）时把
用量写入 `kubedoor_ai_runs.usage`，并附在 `done` 事件里：`model`、`model_calls`、`input_tokens`、
`output_tokens`、`cache_read_tokens`（DeepSeek 的 `prompt_cache_hit_tokens`）、
`reasoning_tokens`、`last_input_tokens`（主 Agent 最近一次请求的输入，即当前上下文大小）和
`max_input_tokens`；这一轮触发过自动摘要时还有 `summary_calls`、`summary_input_tokens`、
`summary_output_tokens`（摘要请求不经过 agent 中间件，由回调单独计数，不计入前面几项）。
审批恢复后在原有用量上累加；子 Agent 的调用计入总量。

网页对话框头部显示「上下文 N%」（`last_input_tokens ÷ max_input_tokens`，达到 25% 变成警告色），
悬停显示 token 数和本轮的缓存命中率；打开历史会话时用 `GET /api/ai/sessions/{id}` 返回的
`usage`（最近一轮）。「测试连接」同时检查响应里有没有 token 用量：少数网关不支持
`stream_options`，没有用量时压缩只能按估算触发、用量统计会缺失，测试结果会给出警告。
Grafana 的「KubeDoor-AI助手用量与缓存命中看板」（`src/kubedoor-setup/resources/dashboards/KubeDoor-AI.json`，PostgreSQL
数据源）按渠道统计轮数、输入、缓存命中率、上下文占用分布、压缩次数和估算费用，用来观察缓存效果、
判断压缩阈值是否合适。

模型返回的 `finish_reason` 是 `insufficient_system_resource`（DeepSeek 资源不足）或 `aborted` 时，
原样重发一次（前缀不变，能命中缓存）；重发后仍被打断，或者是 `length`（输出达到上限）、
`content_filter`，在回答末尾追加一句说明。

## 全局记忆库

所有登录用户可查看、引用全局记忆，全局读写用户（或系统管理员、集群管理员）可手动新建、编辑、删除；会话历史
仍按用户隔离。列表分页返回标题等信息，正文按需读取，编辑、删除按版本检查，
避免覆盖其他用户的更新。

所有用户可为本人会话通过独立、无运维工具的模型请求生成可编辑标题与正文草稿；
摘要只读取已完成轮次，需先结束活动或待批准任务，长输入会注明截断范围。保存后才
进入全局库。发送时选择的记忆只为当前轮附加，引用的标题、正文、版本快照进入
用户消息、会话历史与 checkpoint；提交成功清除选择，失败保留。后续轮次沿用
已有对话历史，不重新读取或追加记忆，新会话需重新选择。库中编辑、删除不会
改写原历史或待批准任务的上下文。

每轮最多引用 10 条，正文合计最多 32000 字符；单条标题最多 200 字符、正文最多
20000 字符。HTTP 提交本轮引用使用 `memory_ids`，返回的用户消息 `memories`
包含实际引用快照，原 `content` 保留用户问题正文。

## 工具来源与能力

模型为每次工具调用选择 `source`，同一轮对话可以使用多个来源：

| 来源 | 用途 |
| --- | --- |
| `kubedoor` | 优先复用已有 master、Agent 和数据库目录接口，包括资源、日志、事件、指标，以及立即、定时、周期重启和扩缩容等现有运维操作 |
| `direct` | 通过服务端保存的 kubeconfig，在 AI 服务内执行 Kubernetes SDK、CLI 或 Pod exec；数据查询（mysql / redis / elasticsearch）从 AI 服务直接发起，不需要 kubeconfig |
| `agent` | 通过在线 Agent 的集群内身份执行同一共享工具库，无需上传 kubeconfig |
| `auto` | 已有目录 operation 走 `kubedoor`；通用 operation **Agent 优先**：Agent 在线且 `ai_tools=true` 时走 `agent`，Agent 离线或版本不支持时有 kubeconfig 才走 `direct`（网关自己发起的 K8S 调用和资源下拉菜单同样如此，菜单在主通道失败时换另一条）；数据查询看 Agent 是否在线且 `data_tools=true`。仍需先选对操作名 |

Agent 优先的原因：经 Agent 时 master 复核、Agent 二次校验，`diagnostic` 里的 curl / dig / nc 等也在业务集群里执行；
`direct` 只有网关一道检查，诊断命令在 kubedoor-ai 所在的控制端集群里跑。kubeconfig 的价值是 Agent 掉线或版本旧时 AI 仍能用。
提问、网页对话恢复审批、外部 MCP 批准时都会带上本轮的来源能力；万一没有，沿用旧规则：有 kubeconfig 就 `direct`。

每轮动态注入实际工具目录，`GET /api/ai/tools` 返回同一目录。已有接口符合需求且
可用时，查询和修改都优先使用相应目录操作；没有适合的可用接口再选择通用 K8S
工具，不通过自写 YAML 或 CLI 重做已支持的业务功能。

Deployment 重启和扩缩容均支持三种执行方式：

| 执行方式 | 重启 operation | 扩缩容 operation |
| --- | --- | --- |
| 立即 | `restart_deployment` | `scale_deployment` |
| 定时一次 | `schedule_deployment_restart` | `schedule_deployment_scale` |
| 周期 | `cron_deployment_restart` | `cron_deployment_scale` |

上述接口**只支持 Deployment**，不适用于 Pod、StatefulSet 或 DaemonSet。
参数包含 `namespace`、`deployment`；用户明确目标优先于页面选择，选择可作为默认值。
扩缩容另传非负整数 `replicas`。定时传不带时区的 `run_at`（`YYYY-MM-DDTHH:mm`
或空格分隔，北京时间），周期传五段 `cron`（北京时间）或支持的 K8S 标准宏。
例如每天凌晨 2 点重启 `demo/deploy-demo-order` 应使用
`cron_deployment_restart` + `cron="0 2 * * *"`，复用页面的 `/api/cron`，
由现有 Agent 创建任务；定时一次使用 `schedule_deployment_restart`。

任务注册后优先通过目录内的 `resource_content` 回读 `kubedoor` 命名空间的 CronJob，
核对计划、目标与状态；同名任务先读取，不能默认覆盖。Agent 创建的 CronJob 固定设置
`spec.timeZone: Asia/Shanghai`，按北京时间执行（需 K8S 1.25 及以上，旧版 agent
或更老的集群会忽略该字段，按控制器时区执行）。`run_at` 不接受偏移；单次任务沿用
现有月日时分和执行后删除逻辑，原接口不强制年份，网关只接受该月日时分（北京时间）
下一次到达的年份，未新增跨年绝对时间保证。创建任务成功不等于 Deployment 已执行重启。

目录也接入节点调度、批量 Pod 操作、Service/Ingress 详情、资源 YAML 读写、
StatefulSet/DaemonSet 立即重启、镜像标签、CCI、负载均衡、历史事件与告警等
已有页面接口，以及链路追踪查询（见下文）。工具分类见 [Skill 工具参考](skills/kubedoor-k8s/references/tools.md)，
完整参数以 `/api/ai/tools` 返回为准；接口不支持的类型（如 CRD）使用通用 K8S 工具。

通用能力包括 Kubernetes API 和 CRD、`kubectl`、`istioctl`、Pod exec，以及
`jq`、`yq`、`curl`、`dig`、`openssl`、`rg` 辅助命令和网络、进程、系统诊断命令
（`nc -z`、`nmap`、`tcpdump`、`traceroute`、`mtr`、`ps`、`lsof`、`vmstat`、`iostat` 等，
完整列表与参数限制见 [kubedoor-tools](../kubedoor-tools/README.md)），以及只读查询业务的 MySQL、Redis、
Elasticsearch（见下文「运行配置与数据查询」）。CLI 使用参数数组执行，
不提供后端通用 shell。实际集群的 Istio CRD 与路由可通过通用工具查询或修改；
本版本没有 Istio 共享数据库模板的专用流程。

`resource_inventory` 复用 `/api/db/res/list`，包含 CPU/内存 requests、limits 与
Xms、Xmx、Xss、MaxMetaspace 等已入库 JVM 参数；它表示采集或管控数据，不能当作
实时进程值，`null` 表示未采集。VictoriaMetrics 自由 MetricsQL 查询通过 master
使用现有 `PROM_URL`，保留 tenant 路径并强制限定当前 K8S 标签。普通 Prometheus
继续使用已有指标接口。工具结果标注来源、观测时间、数据类型和截断情况。

### 服务源码分析（`kubedoor-code` Skill）

基于「系统管理 → 获取代码接口」（master `func_manager/code_info.py`），五个目录操作都是查询（集群只读及以上，不进「权限与审批」表）：

| operation | 执行位置 | 作用 |
| --- | --- | --- |
| `code_info` | master `/api/ai/internal/code-info` | 按 Deployment 或 Pod（二选一）查镜像和 `web_url` / `download_url` / `commits_url`；按 Pod 查用 Pod 实际运行的镜像 |
| `code_fetch` | 网关（`code.py`） | 向 master 取下载地址（`purpose=fetch`），下载、解压，返回 `code_id` 和目录概要 |
| `code_search` | 网关（`code.py`） | ripgrep 搜索或列文件，输出有条数和总字符上限 |
| `code_read` | 网关（`code.py`） | 按行读取文本文件，带行号 |
| `code_symbols` | 网关（`code.py`） | universal-ctags 找定义：按名字先用 rg 找出候选文件，只对这些文件跑 ctags（不建全量索引）；或者列出一个文件的大纲。ctags 带 `--options=NONE`，不读代码目录里的选项文件 |

- 没指定 deployment / pod 时用页面选中的，Pod 优先（`Gateway.invoke`）。
- 下载要管理员打开 `ai_download`（默认关闭）。下载地址只从 master 取，模型拿不到也传不进 URL；`code_search` / `code_read` / `code_symbols` 每次先调 master `/api/ai/internal/code-access`，确认用户仍能读这个集群、开关仍然打开；`code_id` 由「集群 + 命名空间 + Deployment + 镜像」算出，只能在所属集群使用。
- `code.py`：httpx 流式下载（不带接口请求头，跟随重定向，沿用配置的「校验 HTTPS 证书」），按魔数识别 tar.gz / zip / tar.bz2 / tar.xz；逐个成员解压（不用 `extractall`），跳过符号链接、硬链接、设备文件和越界路径，按实际写出的字节数限制总量（防压缩炸弹）；先解压到 `.tmp-*` 再改名。上限、缓存目录（`/data/code-cache`，部署清单里挂 emptyDir；不可写时用系统临时目录，`AI_CODE_CACHE_DIR` 可覆盖）、保留时间见模块常量；网关每小时清理一次（`Gateway.code_cleanup_loop`），每次下载完也会清理。
- 结果的键名避开 `files`、`token`、`password` 等：`domain.redact` 会把这些键的值替换成 `[redacted]`。

### 运行配置与数据查询（`kubedoor-config` Skill）

基于「系统管理 → 获取运行配置接口」（master `func_manager/runtime_config.py`，外部接口返回明文密码）：

| operation | 执行位置 | 作用与权限 |
| --- | --- | --- |
| `runtime_config` | master `/api/ai/internal/runtime-config`（`purpose=view`）取原样配置，网关打码（`runtime_config.py`） | 按 Deployment 或 Pod（二选一，没指定时用页面选中的，Pod 优先）取实际运行的配置；参数还有 `container`、`keys`、`detail`、`refresh`。要「查看运行配置」（`config.view`，出厂读写及以上、不审批），管理员还要打开「允许 AI 获取运行配置」 |
| `mysql` / `redis` / `elasticsearch` | `agent`：经 master 交给业务集群里的 Agent（要 `data_tools`）；`direct`：在 kubedoor-ai 本地执行，不需要 kubeconfig | 只读查询业务库（kubedoor-tools 的 `check_data_query` / `run_data_query`）。要「AI 查询数据库 / Redis / ES」（`data.query`，出厂读写及以上、每次审批） |

- **打码**：密码、密钥换成占位符 `<secret:{namespace}/{kind}/{name}[/{container}]:{ref}>`，`kind` / `name` / `container` 就是这次 `runtime_config` 的参数；ref 是 `config:<key>`（Node.js 嵌套配置拍平成 `a.b.c` / `a.b[0].c`）、`other_config:<key>`、`env:<NAME>`、`files:<序号>:L<行号>`，值里 URL 的密码加 `#password`、URL 参数加 `#q:<参数名>`，同一个 ref 重复时加 `#2`…。同一份配置每次打码得到同样的占位符。
- **经得住 `domain.redact`**（`dispatch` 会对结果再跑一遍）：`config` / `other_config` / `env` 用 `[key, value]` 列表，`files` 改名 `config_files`；占位符里的名称、key 把 `:`、`=`、引号、空白等百分号编码，名称以 token / password 这类词结尾时把最后一个字母编码；值里嵌着的 `password=<占位符>` 会被打掉，所以 `secret_refs` 把全部占位符再列一遍。结果约 60_000 字符上限，超过时配置项按 key 排序取前面的、文件内容各自截断，`truncated=true`。
- **数据查询**：建动作前用 `check_data_query` 校验，不合格直接报错、不进审批；占位符只能填在 `password`（Elasticsearch 还有 `api_key`，Redis 还有哨兵自己的 `sentinel_password`）里，写进 SQL、命令、path、body 的拒绝（结果会带出密码的长度、逐个字符）。占位符在执行时（`Gateway.execute_data_query` → `resolve_secrets`）才换成原文：按服务分组，每个服务向 master 取一次全部配置（`purpose=resolve`，不按 keys 过滤），核对连接地址后重新打码得到 {占位符: 原文}。冻结的参数、审批卡片、检查点里只有占位符，管理员关掉「允许 AI 获取运行配置」后已有的占位符也解析不了。
- **连接地址核对**（只在用了占位符时）：配置里的密码只能连这个服务自己配置的地址，防止模型或提示注入把密码发到别处。连接的主机（`runtime_config.connection_host`：mysql / redis 的 `host`，elasticsearch 的 `url` 主机名；小写，IPv6 去掉方括号）要作为完整的主机名出现在每个相关服务的配置原文里（`host_in_config`：config / other_config / env 的值和配置文件内容；不区分大小写、不比较端口；`example.com` 不算 `a.example.com`，`10.0.0.1` 不算 `10.0.0.12`，IP 和域名不能互换），否则不执行，返回 `secret_host_mismatch`。agent、direct 两种来源都在网关执行前核对。Redis 集群的 MOVED / ASK 由 kubedoor-tools 自动跳转；哨兵模式下 `host` / `port` 是配置里的哨兵地址、`sentinel_master` 是主节点名，工具向哨兵查到主节点再连。
- **结果打码**：换出来的原文至少 6 个字符（`MIN_RESULT_SECRET_LENGTH`）的追加进 `ctx.secrets`，结果里出现的由 `dispatch` 打码；更短的不追加（全文替换会把结果里同样的短字符串都打掉，例如密码是 root 时所有的 root），结果里名字像密码的列和字段照样由 kubedoor-tools 打码。
- **来源**：`auto` 时本轮来源能力里 Agent 在线且 `data_tools=true`（master bootstrap 返回、新版 Agent 声明）用 `agent`，否则 `direct`；指定 `agent` 而它不支持时建动作前就拒绝。`direct` 连不上或超时时结果带 `hint`，提示业务库通常只在业务集群里连得通、请升级 Agent。

### 链路追踪（`kubedoor-trace` Skill）

基于「系统管理 → AI助手 → 链路追踪」（master `tracing/`）：master 直连 Jaeger（api_v3，搜索要 2.23 及以上），配了 ClickHouse 加速时列服务 / 接口、搜索、统计查加速表，按 Trace ID 取链路一律走 Jaeger。七个目录操作都是查询（集群只读及以上，不进「权限与审批」表，没有 `TOOL_OPS`），网关 POST 到 master 的 `/api/ai/internal/tracing/{op}`，query 只有 `env`，body 是声明过的参数（`build_request` 原样转发）：

| operation | master `tracing/…` | 作用 |
| --- | --- | --- |
| `trace_services` | `services` | 有链路数据的服务；配了加速表时只列当前集群最近 24 小时有流量的 |
| `trace_operations` | `operations` | 服务的 Span 名和种类，加速表另给路径和 Span 数 |
| `trace_search` | `search` | 按服务、Span 名、状态码、耗时、K8S 和属性条件找链路；条件都能用加速表表达时查加速表，否则 Jaeger 按时间片从新到旧查（`coverage`），`contains` 逐条扫描链路（`scan`） |
| `trace_stats` | `stats` | 用加速表分组统计 Span 数、出错数、4xx / 5xx、耗时分位；没配加速表返回 `not_supported` |
| `trace_get` | `trace` | 按 Trace ID 取整条链路（含其他集群的 Span）并分析：outcome、折叠后的调用树、根因候选、关键路径、N+1 |
| `trace_spans` | `spans` | 指定 Span（或全部出错 Span，最多 20 个）的完整属性、事件和异常堆栈，敏感值由 master 打码 |
| `trace_fields` | `fields` | 按哪个字段、哪些值识别当前集群，字段映射、业务字段；给 service 时附最近链路里实际出现的属性 |

- 参数名、取值范围和错误码以 master 的约定为准，网关按同样的规则先校验（`catalogue._validate_trace`），不合格的直接报错、不调 master。另外拦下几种会被静默丢掉、让结果口径变了的写法：传 `namespace` / `deployment` / `pod`（要用 `k8s_` 前缀的参数）、`trace_stats` 用了加速表没有的条件（route、url、client_ip、exception_type、k8s_deployment、attributes）、`contains` 的键写成 service、namespace 这类名字。
- 按 K8S 过滤的参数带 `k8s_` 前缀：`Gateway.invoke` 会给 kubedoor 来源的操作填上页面选中的命名空间，链路追踪操作跳过这一步（选中的命名空间不是链路的条件），动作记录里也就不会有它。
- 工具描述是静态文本（缓存不变量 I2）：是否启用、有没有 ClickHouse 加速都不进系统提示，由结果的 `source` 和错误码体现（`not_configured`、`version_unsupported`、`not_supported`、`jaeger_unavailable` / `clickhouse_unavailable` 等）。结果原样返回，照常经过 `domain.redact`。

### 集群网络架构说明（`cluster_architecture`）

基于「系统管理 → AI助手 → 网络架构」（master `cluster_architecture.py`）：管理员按集群维护入口、网关、DNS/CLB/WAF、Service 转发关系、各层对应哪个日志源、域名归属 / 例外。一套说明可以绑定多个集群（同一业务的生产 / 测试环境架构一样时共用），一个集群只能属于一套说明。

- 工具 `cluster_architecture` 是只读操作（`GET /api/ai/internal/cluster-architecture?env=`，集群只读及以上，不进「权限与审批」表），返回当前集群的 `summary` + `architecture` + `updated_by/at`；没配置或没启用返回 `not_configured`。每套说明可以单独关闭正文（`architecture_enabled`，默认开启）：关闭后工具只返回摘要（`architecture` 为空、`architecture_enabled: false`）。
- 每轮上下文只放 `summary`（master `/api/ai/internal/bootstrap` 的 `architecture_summary`），全文由工具按需取；系统提示和 `kubedoor-k8s` / `kubedoor-logs` Skill 会提醒模型：排查域名 / 路由时先看它，再用 `istio_routes` / `ingresses` 核对实时路由。说明可能过时，以实时查询为准。摘要可以分行（最多 300 字），多行时上下文块里逐行缩进（`runtime.build_turn_context`），单行的格式不变。正文关闭时 bootstrap 的 `architecture_full_text` 为 false，上下文里不再提示「全文用 cluster_architecture 查看」、也不再让模型先调工具看全文。
- 管理接口：`GET/PUT /api/admin/cluster-architecture`、`PUT/DELETE /api/admin/cluster-architecture/{group_id}`，只有系统管理员；保存记审计 `cluster_architecture.update`。
- 配置页的「AI 优化」和「AI 生成明细」（只有系统管理员，模型固定用公共默认模型，约定见 `.cache-ai-tests/cluster-architecture-draft/SPEC.md`）：
  - `POST /api/ai/cluster-architecture/summary`（`architecture_draft.optimize_summary`）：关思考一次调用，把摘要改写清楚（保留事实、不编造、最多 300 字、纯文本可分行），返回 `{summary, model}`，不保存。
  - `POST /api/ai/cluster-architecture/draft`：SSE（`start` / `status` / `delta` / `done` / `error`，10 秒一次心跳），分析页面传来的集群（适用集群里的第一个）。开始流之前的错误（参数、权限、集群没登记、公共默认模型没配、`cluster_unreachable`）回普通 JSON；同一账号同时 1 个、全站最多 3 个（`too_many_requests` 走 error 事件）；开始读集群时经 master `/api/ai/internal/audit` 记 `cluster_architecture.generate`（只记集群和分析方式）。
  - 读集群（`architecture_inventory.ClusterReader`）：每次只读 GET 都先走排在前面的通道 —— Agent（在线且 `ai_tools`）或 AI Kubeconfig，都经 `Gateway.k8s_call`，不建会话、不记动作；通道出问题（Agent 离线 / 超时 / 拒绝、kubeconfig 失效）时这一次换另一个通道并把它排到后面，K8S 回的 403 / 404 / 410 不换；Agent 单个结果超过 8 MiB 时这一页换直连或减小分页。不读 Secret，ConfigMap 只读 kube-system/coredns；kubeconfig 直连的执行器会接住 CancelledError，所以每次读前后检查任务是否被取消。
  - `quick` 快速分析：按 `KINDS` 固定清单分页采集（Istio Gateway / VirtualService / DestinationRule / ServiceEntry / Sidecar / EnvoyFilter / 认证授权、Gateway API、Ingress / IngressClass、Service、Deployment / StatefulSet / DaemonSet、NetworkPolicy、CoreDNS）→ 整理成紧凑文本（`render_digest`：入口网关对上 LB 地址、路由目标对上 Service 和工作负载，超过 12 万字按 `LEVELS` 逐级减细节）→ 连同摘要（分析重点）、原有正文（参考，保留集群里查不到的人工信息）、这个集群绑定的历史日志源，关思考一次流式撰写。
  - `deep` 深度分析：同样采集后，给模型概览（`render_overview`）和两个只读工具 `k8s_list` / `k8s_get`（`DeepTools`，读到的类型用读到的对象，Endpoints / Node 现查；`k8s_get` 的工作负载给环境变量和启动参数，密码类的值打码），模型自己决定深入看什么（12 轮、40 次调用、结果合计 15 万字、8 分钟上限）；再新开一次调用（不带工具、关思考）把清单和调查记录交给模型流式撰写。不在带工具调用的历史上续写：有的兼容网关不接受没有 tools 定义的工具历史，调查时模型说的话也只进状态行，不进正文。
  - 正文最多 2 万字（超出截断，`done.truncated`）；去掉包住全文的代码块围栏和开头的 `<think>`；流程在后台任务里跑，浏览器断开（停止）时取消，收尾放在单独的任务里做（Starlette 取消作用域后 finally 里的 await 不可靠）。

### 历史日志（`kubedoor-logs` Skill）

基于「系统管理 → AI助手 → 历史日志」（master `logsearch/`）：管理员登记 ClickHouse / Elasticsearch 连接、日志源（时间字段、语义字段、级别取值、关联字段、说明）、各集群的绑定（表 / 索引 + 过滤条件 + 说明）、集群说明。网络架构说明已经移到上面的 `cluster_architecture`。七个目录操作都是查询（集群只读及以上，不进「权限与审批」表，没有 `TOOL_OPS`），网关 POST 到 master 的 `/api/ai/internal/logs/{op}`，query 只有 `env`，body 是声明过的参数：

| operation | master op | 作用 |
| --- | --- | --- |
| `log_sources` | `sources` | 当前集群绑定了的日志源、集群说明、关联字段；带 `source` 时给实时字段表和说明。网络架构用 `cluster_architecture` |
| `log_search` | `search` | 明细；每条带 `@time`，登记了链路 ID 的日志源带 `trace_id` |
| `log_stats` | `stats` | 计数、时间趋势、分组 Top、耗时分位 |
| `log_patterns` | `patterns` | 取最新一批正文在 master 归类（ES basic 许可证不能用 categorize_text） |
| `log_context` | `context` | 锚点前后各 N 条（同一个 Pod） |
| `log_correlate` | `correlate` | 按关联字段在登记了它的日志源里并行查，合成时间线；链路 ID 给出 traceId 和 Jaeger 链接 |
| `log_query` | `query` | 原生查询：CH 的 SQL 里 `$src` 由 master 换成带集群和时间条件的子查询，再用 `EXPLAIN AST` 检查只引用了它；ES 的 DSL 外层再套过滤、ES\|QL 用请求体的 `filter` |

- 参数校验在 `catalogue._validate_log`（每个声明的参数都有校验分支），`namespace` / `pod` / `deployment` 这类误用直接报错并提示 `k8s_` 前缀；`Gateway.invoke` 同样不给日志操作填页面选中的命名空间。
- 工具描述是静态文本：有哪些日志源、字段、集群绑定都不进系统提示，由 `log_sources` 的结果给出。
- 配置页的「AI 生成说明」走 `POST /api/ai/log-sources/describe`（`kubedoor_ai/log_describe.py`，只有系统管理员）：用企微专用模型（`Service.provider({"source": "wecom"})`）、关闭思考，把扫描结果（样本已由 master 打码）压缩后生成草稿，只保留引用了扫描里存在的组、字段、集群的项；输出全部用列表 + name / description，不用字段名做键（出口 `redact` 会把 token、password 这类键的值打码）。

### 腾讯云数据库排障（`tencentcloud-database` Skill）

基于「系统管理 → AI助手 → 腾讯云凭证」：管理员填写 SecretId / SecretKey 并开启后，这个 Skill 才出现在可选列表里（`Service.available_skills`），`tccli` 已在 kubedoor-ai 镜像里预装。凭证用 `AI_ENCRYPTION_KEY` AES-256-GCM 加密存 `kubedoor_ai_tencentcloud`，运行时只注入 tccli 子进程的环境变量（`TENCENTCLOUD_SECRET_ID` / `TENCENTCLOUD_SECRET_KEY`，以及默认地域 `TENCENTCLOUD_REGION`，默认 `ap-guangzhou`），不进模型上下文、工具参数和日志。

- 调用方式固定为 `diagnostic` + `program="tccli"` + `source="direct"`，参数在 `kubedoor-tools` 的 `_tccli_argv` 校验：只放行数据库相关服务（`cdb` / `postgres` / `cynosdb` / `tdcpg` / `mongodb` / `sqlserver` / `dcdb` / `mariadb` / `tdmysql` / `redis` / `keewidb` / `memcached` / `ctsdb` / `tcaplusdb` / `vdb` / `dbdc` / `dts` / `dbbrain` / `dbs` / `tdai` / `vpc`；`sts` 只用于管理员「测试连接」），拒绝 `--secretId`、`--secretKey`、`--profile`、`--endpoint`、`--cli-input-json` 等会覆盖凭证、换接入点或读本地文件的参数。
- 腾讯云在「权限与审批」里是单独一组、两行权限：`tencentcloud.read`「tccli查询」默认只读 / 读写 / 管理员都允许、不审批；`tencentcloud.write`「tccli变更」默认只有管理员、要审批。Action 以 `Describe` / `Inquiry` / `Get` / `List` / `Query` / `Check` / `Fetch` / `Search` / `Preview` 开头按只读，`Create` / `Modify` / `Delete` / `Start` / `Stop` / `Switch` 等按变更。
- tccli 不绑定集群，网关固定 `source="direct"`，不读 kubeconfig，也不会下发到 agent；`HOME` 指向每次调用的临时目录，不读镜像里的 `~/.tccli`。
- 审批卡片和工具事件里，`--Password` 等密码类参数的值会换成 `[redacted]`；冻结的执行参数仍是原值。

### 花折资源管控（准入控制）

集群开启准入控制、命名空间在管控列表里、服务已登记到管控表时，Deployment「受管控」：准入 webhook
会在创建、发布、重启、扩缩容时，把副本数、第一个容器的 requests/limits、JVM 参数（-Xms/-Xmx/-Xss/
-XX:MaxMetaspaceSize）改写成管控表的值。受管控时直接改 K8S 不生效（K8S 照样返回成功），不受管控时
改管控表也不生效。所以这三类修改由网关按管控状态选择执行方式（`kubedoor_ai/control.py`）：

| 操作 | 受管控 | 不受管控 |
| --- | --- | --- |
| `scale_deployment`（`mode` 默认 `persistent`） | 永久：先写管控副本数再扩缩；`temporary`：带 `temp` 临时扩缩，下次发布或重启恢复管控值 | 直接改副本数 |
| `schedule/cron_deployment_scale` | 到点只能临时扩缩（CronJob 写不了管控表），不能传 `mode=persistent` | 同左，一律带 `temp` |
| `update_deployment_resources` | 只能改 limits（requests 由每日高峰期采集决定）：写管控表，`apply_now`（默认 true）再滚动重启 | 直接 patch 第一个容器的 resources |
| `update_deployment_jvm` | 写管控表，`apply_now` 再滚动重启 | 直接替换第一个容器 java args 里已有的选项 |
| `update_deployment_image`、`restart_deployment` | 照常执行，卡片列出准入控制会刷回管控值的副本数、资源、JVM | 照常执行 |
| `resource_config_update`、`resource_pod_count` | 只写管控表，下次发布或重启生效 | 允许，卡片提示保存后不会生效 |
| `resource_control_add` | 登记新服务（已登记的拒绝） | 同左，提示开启准入后才应用 |

管控状态来自 master 的 `/api/ai/internal/deployment-control`（判断规则同准入热路径，agent 在线时再实时
核实 webhook 是否存在、命名空间是否带 `kubedoor-ignore` 标签），目录里对应只读操作 `deployment_control`。
准备阶段把管控状态、在线值和执行步骤冻结进审批预览（不受管控时直接修改的步骤先做 server dry-run，带
resourceVersion 前置条件和 diff）；执行前再查一次管控状态和管控表，审批期间被改过就不执行。执行后回读
Deployment，结果里的 `verification` 写明是否和期望一致，不一致时注明「被准入控制改写成了管控值」。

受管控的 Deployment，用 `kubectl`、`api`、`resource_apply` 直接改副本数、requests/limits 或 JVM 参数会在
审批前被拒绝（结果必然被改回），并提示改用上表的操作；按标签或 `--all` 批量修改时，只要命名空间在准入
控制管辖内就拒绝。改镜像、环境变量等其他字段不受影响。管控表里没有该服务、又没开新服务免确认时，
这个 Deployment 的创建和修改都会被准入拒绝，先用 `resource_control_add` 登记。

`resource_config_update` 仅改 JVM 时先查询并保留必填的 `limit_mem_mb`、`limit_cpu_m`、`pod_count_manual`
当前值；JVM 字段省略保留、显式 `null` 清除。`update_deployment_image` 只换第一个容器镜像的 tag（仓库
地址、端口保留），改 sidecar 镜像或换仓库用通用工具。

旧 Agent 仍可提供原有目录接口；通用工具要求 Agent 在线且声明 `ai_tools` 能力，
未具备该能力时会提示升级。已登记的离线集群仍可查询 PostgreSQL 历史资源、JVM
数据与监控指标，实时操作取决于 Agent 或直连连接是否可用。

## 权限与审批

集群上的 AI 操作统一由网关按 master「人员和AI权限与审批」的配置判定（`kubedoor_ai/permissions.py`），网页 AI、企微 AI 用这张表；
外部 MCP（`/mcp`）按「MCP权限与审批」单独判定（`permissions.mcp_evaluate`），两张表互不影响。规则和默认值见
[AI 助手说明](../../docs/ai-assistant.md#权限与审批)，操作类型的定义见 master `auth/permissions.py`。

- **先算操作类型**：目录工具查 `TOOL_OPS`（`resource_apply` / `resource_delete` 再按目标识别追加 `network.coredns` / `network.istio`，
  `resource_content` 读 Secret 是 `resource.secret`，`runtime_config` 是 `config.view`）；通用工具（api / kubectl / istioctl / diagnostic / pod_exec）由 kubedoor-tools 的
  `classify_operation` 按命令清单分类，数据查询（mysql / redis / elasticsearch）分类为 `data.query`。查询没有操作类型，不查表、不审批。测试保证目录里每个修改工具都登记在 `TOOL_OPS`，新增目录工具时一起加。
- **先权限后审批**（`permissions.evaluate`，只在建动作前判定一次）：账号在该集群的有效权限那一列不允许就抛 403 `permission_denied`，
  不建动作、不准备；允许时任一操作勾了审批或是高危命令（`approval_fixed`，固定审批）就记 `pending`，否则记 `ready` 直接执行。
  动作上记下 `ops`、`approval_fixed`（`kubedoor_ai_actions` 的列）。`read_only` 的含义不变（操作本身不改东西，决定去重、结果未知、
  能否重新生成、是否准备），Pod 内命令只有查看命令算只读。
- **复核**：批准（`Service.decision`）和派发（`dispatch`）前按动作的 `ops` 用当前身份再查一次，审批期间被降权、权限表被改都会拦下；
  拒绝只要求是提问人本人。升级前建的动作没有 `ops`，沿用原来的读写权限检查。用户自己接入的 MCP 与集群权限无关，不走这张表。
- **获取配置**：从 master `GET /api/ai/internal/permission-policy` 取（`PolicyCache`，缓存 5 秒，失败不缓存）；取不到时有操作类型的调用
  一律拒绝，查询不受影响。
- **外部 MCP 的权限**：`mcp_call` 建的运行（`origin=mcp`）只按 master `GET /api/ai/internal/mcp-permission-policy` 判定
  （`permissions.mcp_evaluate`）：工具类别 × 集群有效权限，审批也只看这张表；Skill 按全局角色查技能表（`mcp.py` 读资源时校验）。
  不看「人员和AI权限与审批」；网页 / 企微 AI 也不看 MCP 这张表。
- **经 agent 执行**：`agent-execute` 带上 `ops`；通过网关检查的 Pod 内命令和所有修改都传 `approved=true`（master 据此复核并记
  `ai.agent_execute` 审计），纯查询传 `false`、不带 `ops`。master 再给 agent 下发 `allowed_ops`、`ops`、`commands`，agent 用清单重新给
  Pod 内命令分类、二次校验。direct 来源只有网关这一道检查。
- **不需要批准的修改照样准备**：参数校验、预览、执行计划、冻结 kubeconfig 指纹都和需要批准时一样；`tool_start` 事件给修改类动作带上
  `preview` / `command` / `diff`，没有审批卡片时实时卡片也能看到改了什么。
- **提示词不随配置变**（缓存不变量 I1 / I2）：系统提示和工具描述只写「修改是否需要批准由管理员配置，需要时工具会暂停等待用户决定」，
  权限表不放进本轮上下文块；执行、待批准还是被拒由工具结果体现。

## 人工批准与 kubeconfig

只读查询自动执行；修改（含 Pod 内命令）先冻结目标、参数、预检结果和差异，要不要提问人批准按上一节的「权限与审批」判定，
不需要批准的直接执行。批准与执行使用同一动作 ID 和持久化派发记录，不会在写失败后
自动换来源重试。停止或取消无法撤销 Kubernetes 已接受的修改，应查询实际状态确认结果。
副本数、资源、JVM 这类按管控状态生成计划的操作，审批卡片显示管控状态、执行步骤、「当前 → 目标」
变化表、影响和注意事项，执行后显示回读核验结果。
企业微信的审批卡片只放得下一行摘要，完整说明（管控状态、步骤、变化、影响、命令或差异）写在卡片正上方的回复里；
目标集群用红色写在卡片最上面（模板卡片只有来源行 `source` 能设颜色，`desc_color: 2`），批准前一眼能看清是哪个集群。

在 Web 工作台的 Kubeconfig 列上传自包含 YAML/JSON，选择 context、测试连接后保存。
支持多 context、静态 token 和内嵌证书；仅系统管理员可上传、测试、替换或删除。
kubeconfig 使用 AES-256-GCM 加密后存入 PostgreSQL，原始配置不提供下载，
测试或替换失败会保留旧配置。加密密钥独立保存，必须与数据库一起规划恢复。

网页安装 Agent（「系统管理 → Agent管理」上传 kubeconfig，或安装向导第 6 步在本集群安装）时自动配置，不用再上传：
Agent 上线后，master 读取目标集群 Secret `kubedoor-agent`（Agent 清单里 Agent 服务账号的长期令牌，权限同 Agent），
集群段（API Server 地址、CA、tls-server-name）沿用这次安装的 kubeconfig，context / user 名为 `kubedoor-agent`，
以内部令牌 + 安装人身份调 `PUT /api/ai/connections/{env}`，body 带 `origin: "agent-install"`。
kubedoor-ai 照常先测试连通再保存；`kubedoor_ai_connections.origin` 记来源（`upload` / `agent-install`，升级前的记录算 `upload`），
自动配置只替换自动配置的那份，**不覆盖管理员手动上传的**（返回 `{"skipped": true}`；upsert 带条件，测试期间刚好有人上传也不覆盖）；
手动上传总是替换并改成 `upload`。用户上传的个人 kubeconfig 仍然用完即删；安装向导的临时令牌收尾时撤销，不影响自动配置的这份。
保存失败只记在安装记录的 `ai_connection`（`saved` / `skipped` / `failed` + 说明），不影响安装结果。

共享执行器拒绝外部认证命令、主机文件引用、CLI 集群或凭据覆盖等绕过集群边界的输入。
预检冻结连接 revision 和 fingerprint，批准与执行时再次核对；删除或替换连接会使
原批准失效。K8S Secret 和 CLI files/stdin 在批准卡、事件与会话历史中隐藏，
内部动作保留实际参数以执行已经批准的操作。

## 用户接入的 MCP

网页 AI 助手的「MCP 管理」让每个账号接入自己的 MCP 服务（`kubedoor_ai/user_mcp.py`，前端
`src/components/AI/AIMcpDialog.vue`，使用说明见 [AI 助手说明](../../docs/ai-assistant.md#接入自己的-mcp)）。
连接方式只有 SSE 和 Streamable HTTP（fastmcp 客户端，`mode="auto"`：先探测 `server/discover`，旧版服务回退到
`initialize` 握手），不支持 stdio 和 OAuth。

- **存储**：`kubedoor_ai_mcp_servers`，按用户名隔离。URL 和请求头一起用 `AI_ENCRYPTION_KEY` 加密（关联数据
  `mcp:<id>`，密文不能挪到别的记录上用），接口只回显请求头名称；编辑时请求头的值留空表示沿用。`revision` 只在连接
  配置（连接方式、URL、请求头）变化时加一。
- **工具列表**：保存、测试、「重新连接」时连上去 `tools/list`，缓存在 `tools`（最多 300 个；名字带空白、尖括号或
  控制字符的丢弃，免得冒充上下文块的边界）。提问时（`Service.new_run`，只有网页渠道）只读缓存，`checked_at` 超过
  10 分钟的在后台刷新、下一轮生效，不拖慢提问。
- **缓存不变量**：用户的 MCP 不注册成工具（工具定义会因人而异，违反 I2）。工具定义里只有固定的
  `mcp_tool(server, tool, arguments, describe)`，主 Agent 和子 Agent 都有；本轮可用的服务和工具名写在
  `<kubedoor_turn_context>` 块的「用户接入的 MCP」一行（每个服务最多列 100 个工具名），参数说明由模型
  `describe=true` 按需查看。没有启用 MCP 的提问没有这一行。
- **调用与审批**：走网关 `invoke_mcp`，和集群工具共用动作记录、审批、审计与事件：`source=mcp`，
  `operation=<服务>/<工具>`，预览里冻结 `credential_fingerprint=mcp:<id>:<revision>`（和 kubeconfig 指纹一样不显示）。
  是否要批准看该 MCP 的 `approval`：`readonly`（默认，工具声明了 `readOnlyHint` 才自动执行）、`never`、`always`。
  MCP 与集群权限无关：派发和 `decisions` 都不查「权限与审批」表，会话本人就能批准；批准时和执行前核对 MCP 仍存在、
  已启用、版本没变。审批恢复时按 `call_id` 找到原动作，不再查目录（拒绝照常记下）。
- **结果**：文本（含文本资源）最多 60000 字符，图片、音频、二进制资源只写占位说明；`structuredContent` 只在没有文本
  时使用。请求头的值（含 `Bearer` 后面的 token）和 URL 参数的值在结果和错误提示里替换掉，之后照常过一遍统一脱敏。
- **失败**：还没连上就失败是已知失败（`mcp_unavailable`）；服务端明确拒绝的 JSON-RPC 错误（参数不对、没有这个工具）
  是 `mcp_error`；工具返回 `isError` 是 `mcp_tool_error`；调用发出后超时或断开，修改类调用按结果未知处理、不重放
  （不拦同一轮集群上的修改）。Streamable HTTP 会把 401/404 等报成笼统的错误，HTTP 状态码用响应钩子记下来再给出
  具体原因；日志只记不带查询参数的 URL 和原因。
- 企微和外部 MCP 入口不加载用户的 MCP。

## HTTP、Skills 与外部 MCP

浏览器及共享工具接口统一位于 `/api/ai`：

| 接口 | 说明 |
| --- | --- |
| `GET /api/ai/bootstrap` | 当前用户、集群连接能力、Skills、只读显示用的企微专用模型（`shared_model`，不含 Key），以及管理员是否已配置公网分享（`public_share_configured`） |
| `/api/ai/sessions`、`/api/ai/sessions/{id}/runs` | 会话管理与创建运行；列表 / 搜索带 `origin`（`chat` 或 `mcp`，缺省 `chat`） |
| `GET /api/ai/sessions/active` | 本人网页会话里进行中的任务（后台会话提示、后台自动批准） |
| `PUT /api/ai/sessions/{id}/share`、`GET /api/ai/shares/{code}` | 会话分享：本人开关（`{enabled}`）；任何登录用户凭分享码只读查看，规则见下文「会话分享」 |
| `POST/DELETE /api/ai/sessions/{id}/public-share` | 公网分享：本人把当前会话发布成脱敏静态快照到 Cloudflare Workers / 取消；再次发布换新码 |
| `GET/PUT /api/ai/public-share-config`、`POST /api/ai/public-share-config/test` | 管理员配置 Cloudflare（Account ID、API Token、Worker、KV、公网地址）；保存时自动创建 / 绑定 KV 并部署 Worker |
| `GET /api/ai/public-share-status` | 所有登录用户：管理员是否已配置公网分享（只返回 `configured`，不暴露配置） |
| `GET/POST /api/ai/memories`、`GET/PATCH/DELETE /api/ai/memories/{id}` | 全局记忆分页查询、按需读取正文及版本检查后的管理 |
| `POST /api/ai/sessions/{id}/memory-summary` | 生成本人会话的可编辑记忆草稿，保存前不写入全局库 |
| `GET /api/ai/runs/{id}/events` | 标准 SSE，支持 `after`、`Last-Event-ID` 持久化重放 |
| `GET /api/ai/runs/{id}` | 本人任务的状态和待批准操作（`pending_actions`） |
| `POST /api/ai/runs/{id}/messages`、`DELETE /api/ai/runs/{id}/messages/{mid}` | 运行中补充、撤回还没交给 AI 的补充 |
| `POST /api/ai/runs/{id}/steer-now` | 立即发送：打断当前这一轮，马上用排队的补充开新的一轮 |
| `/api/ai/runs/{id}/decisions`、`/api/ai/runs/{id}/cancel` | 批准、拒绝与停止运行 |
| `GET /api/ai/tools`、`POST /api/ai/tools/execute` | 查询目录与调用统一工具网关 |
| `GET /api/ai/skills`、`GET /api/ai/skills/{id}` | 获取仓库内 Skills |
| `/api/ai/connections`、`/api/ai/provider/test` | 连接管理与模型连通性测试 |
| `/api/ai/mcp-servers`、`/api/ai/mcp-servers/{id}`、`/api/ai/mcp-servers/test`、`/api/ai/mcp-servers/{id}/refresh` | 本人接入的外部 MCP：列表、新增、修改（PUT 全量；PATCH 只改启用和审批方式，不重新连接）、删除、只测试不保存、重新获取工具列表 |
| `GET /health` | 无需身份的健康检查 |

DeepAgents 加载仓库内 `skills/kubedoor-k8s`，Skills 文件只读；会话和运行创建支持
`Idempotency-Key`，流重连或刷新不会自动重复提交工具。

### 会话分享

网页 AI 助手「总结为记忆」左边的「内网分享」开关（`Service.set_share` / `shared_session`，前端分享页
`src/kubedoor-web/src/views/ai-share/`，路由 `/#/ai-share/<分享码>`）：

- 分享码存在 `kubedoor_ai_sessions.share_code`（`token_urlsafe(16)`，128 位随机数，唯一索引），`shared_at` 是开启时间。
  只有会话本人能开关；已经在分享时再开启返回原来的码，关闭清空，再开启是新码；开关不改 `updated_at`。
  列名和接口字段不能带 `token`（出口的 `redact` 会打码）。
- 开启、关闭经 master `POST /api/ai/internal/audit` 记审计 `ai.share` / `ai.unshare`（尽力而为，master 不可用只记日志）；
  查看不记。
- 分享页任何登录用户可看（nginx 的 `/api/ai/` 已要求登录），匿名：不返回会话 id 和账号。实时读 `kubedoor_ai_messages`
  （不显示 `replaced_at` 的轮次），进行中的轮次只返回 `active_run.status`。
- 工具结果按查看人的集群权限：消息 `scope.env` 没有只读权限（或消息没有集群）时 `tools` 清空并标 `tools_hidden`；
  MCP 调用建的会话（`kubedoor_ai_runs.origin='mcp'`）正文本身就是工具参数和结果，一起清空。问答正文所有登录用户都能看。
- 运行中补充只显示交给了 AI 的（`steer_state='delivered'`，消息带 `kind='steer'`），排队中、未送达的不给看分享的人。

### 公网分享（Cloudflare Workers）

「内网分享」是站内的实时链接（要登录）；输入框下方另有「公网分享」开关，把当前会话发布成**脱敏的静态快照**到
Cloudflare Workers（`kubedoor_ai/public_share.py`，`Service.publish_public_share`）：

- 公网链接不需要登录 KubeDoor，地址是 `<公网访问地址>/s/<分享码>`；快照存在 Workers KV，由 AI 服务部署到
  Cloudflare 的 Worker 读取（`WORKER_SCRIPT`），只返回静态 HTML，不连 KubeDoor、不加载外部图片。
- 只包含发布时的内容，之后的新消息不同步；再次发布会生成新分享码、删掉旧快照（旧链接失效），取消公网分享
  会删除 KV 里的快照。删除会话前也会先清理公网快照，清理失败则阻止删除会话。
- 工具调用只保留名称和状态，**不包含参数、结果、集群、命名空间和记忆附件**；页面上点击工具只会提示
  「公网分享不支持查看工具调用明细」。MCP 调用建的会话正文是工具参数 / 结果，公网快照里不展示。
- 正文和标题会脱敏：密码 / token / API Key / Bearer、常见云密钥格式、URL 里的账号密码、IPv4、邮箱、手机号、
  身份证号（`redact_public_text`）；集群名、命名空间等业务标识不自动打码，发布前需人工确认。Markdown 用
  `markdown-it-py` 渲染，原始 HTML 禁用、图片只显示替代文字。
- 管理员没有配置时，分享弹窗会提示并禁止开启公网分享（bootstrap 的 `public_share_configured` 为 `false`；开启前还会调用 `GET /api/ai/public-share-status` 再确认一次，避免旧值挡住刚配置好的账号）。
- 配置在「系统管理 → AI助手 → AI 公网分享」（`/system/ai-assistant?tab=public-share`）：Account ID、API Token、Worker 名称、
  KV Namespace ID（留空自动创建）、公网访问地址。整份配置用 `AI_ENCRYPTION_KEY` 加密存
  `kubedoor_ai_public_share_config`，接口只返回 `api_token_set`；保存时自动创建 / 绑定 KV 并部署 Worker。
- 审计：发布 / 取消记 `ai.public_share.publish` / `ai.public_share.unpublish`，改配置记
  `ai.public_share_config.update`；Cloudflare 删除失败时取消公网分享会报错并保留本地状态，避免留下无法管理的链接。

外部 MCP 使用 `/mcp`（Streamable HTTP），并保留 `/sse`、`/messages` 兼容入口；认证只认用户在右上角
「接入 MCP」里生成的独立 Token（`Authorization: Bearer <token>`），不支持账号口令。
工具只有一个统一入口 `kubedoor_tool(operation, arguments, k8s, source, namespace)`：`operation=clusters`
列出当前账号可访问的集群（不需要 `k8s`），其余 `operation` 按工具目录执行；目录本身通过
`kubedoor://tools` 资源提供，另有 `skills://kubedoor-k8s`、`skills://kubedoor-code`、`skills://kubedoor-config`、
`skills://kubedoor-trace`、`skills://kubedoor-logs`、`skills://tencentcloud-database` 六个 Skill 资源。
外部调用与 Web 共用权限、审批和审计，规则和网页 AI 完全一样；需要批准的调用返回 `pending` 及浏览器会话链接，
在批准前不会执行，不需要批准的直接执行并返回结果。

## 配置、启动与部署

| 环境变量 | 说明 |
| --- | --- |
| `AI_INTERNAL_TOKEN` | nginx、AI 服务与 master 之间的可信内部令牌 |
| `AI_ENCRYPTION_KEY` | 64 位十六进制 AES-256-GCM 密钥；遗失后无法解密已有 kubeconfig |
| `MASTER_URL` | 固定 master 服务地址，默认 `http://kubedoor-master` |
| `PG_HOST`、`PG_PORT`、`PG_USER`、`PG_PASSWORD`、`PG_DATABASE` | 历史、动作、连接与 checkpoint 使用的 PostgreSQL |
| `PORT` | 服务端口，默认 `8000` |
| `RETENTION_AI_CHECKPOINT_DAYS` | 旧版本的企微检查点保留天数，已迁到「系统管理 → 通用配置 · 数据保留」；只在一次都没从 master 取到通用配置时作为后备（见下文企业微信一节） |

### 企业微信智能机器人

系统管理员可在「系统管理 → 企微 AI 机器人」配置企业微信 API 模式的 Bot ID、Secret，以及仅供该机器人使用的模型 Base URL、API Key 和模型名。凭证使用 `AI_ENCRYPTION_KEY` 对应的 AES-256-GCM 密钥加密写入 AI 数据库，不会通过管理接口回显。启用后 AI 服务通过 Python SDK 主动建立企业微信 WebSocket 长连接；无需公网回调地址，运行环境需允许出站访问企业微信长连接服务。

首版只处理机器人单聊文本。每条消息仍由 master 按花折账号实时解析用户状态与集群授权，绑定不会授予权限。首次遇到的成员会出现在「成员与默认集群」列表。企微回调里只有 UserID，没有姓名；机器人不是企业超级管理员创建时，UserID 还是加密的（形如 `woTxSZCQAA...`），所以：

- **自助绑定**：花折用户在 Web 右上角用户菜单「绑定企业微信」生成 6 位绑定码（10 分钟有效，每个账号同时只有一个，用过即删），再在企微里给机器人发「绑定 123456」，这个成员就绑定到他自己的花折账号；弹窗轮询到新绑定会提示成功，也能解除自己账号绑定的成员。接口 `GET /api/ai/wecom/binding`、`POST /api/ai/wecom/binding/code`、`DELETE /api/ai/wecom/binding/{userid}`，任何登录用户都能用，但只能管理自己账号绑定的成员。同一成员 10 分钟内输错 5 次绑定码就暂停 10 分钟；所有成员加起来 10 分钟内输错 30 次时，自助绑定整体暂停 10 分钟并记日志（多个企微账号一起猜码也猜不完）。换绑到别的账号时，原来的默认集群和当前集群清空，被拦下的提问作废。
- **辨认成员**：成员可以发「我是 张三」（「我是」后面要有空格或冒号，名字 1~16 个字、不含空白和标点，免得把「我是不是该扩容」当成名字），列表里显示「张三（自称）」；系统管理员也可以给成员写备注（`PUT /api/ai/wecom/users/{userid}/remark`）。自称和备注只用来辨认，不作为身份依据。
- **管理员绑定**：系统管理员也可以在同一页面把成员绑定到已启用的花折人类账号，并指定默认集群；列表显示绑定人（「自助绑定」或「admin 绑定」）。
- **未绑定成员默认权限**：未绑定的成员默认不能使用机器人；系统管理员可在「未绑定成员默认权限」里选一个花折账号（不能是系统管理员或集群管理员账号，接口 `PUT /api/ai/wecom/unbound`），未绑定的成员就按这个账号的权限（含按集群的单独授权）使用机器人，建议为此单独建一个账号；同时可以给未绑定成员指定默认集群。已绑定的成员仍按各自绑定的账号，解除绑定后回到默认权限；默认权限账号被停用、删除或改成系统管理员、集群管理员时，未绑定的成员不能继续使用。
- **清理成员**：列表里的「清理」（`POST /api/ai/wecom/users/{userid}/purge`）把成员当作新成员：在成员锁里删掉成员记录（绑定、默认集群、当前集群、对话指针、被拦下的提问）和他的待审批，停止他企微对话里进行中的任务，给他所有企微对话打上 `checkpoint_purged_at` 并删除检查点（旧欢迎卡片也回不去），会话和消息记录保留用于审计。成员下次发消息时重新出现在列表里。欢迎卡片由企业微信在成员当天第一次进入单聊时触发，清理不会让它当天再出现。

集群跟着对话走：

- **默认集群**：每个新对话（发「新对话」、空闲超时、欢迎卡片「开始新对话」）从默认集群开始。绑定成员看绑定时选的，未绑定成员看默认权限里的；默认集群不写进成员的当前集群，系统管理员改了立即生效。「继续上次」切回的对话恢复成它最后一次提问用的集群。
- **默认集群为「无」**：每个新对话都要先选集群。提问先存下（`pending_text`，10 分钟内有效，开新对话时作废），推送一张选集群卡片（下拉框最多 10 个集群，默认选中上一个对话用的集群），选好后接着处理刚才的问题，结果主动推送；也可以发「切换集群 名称」，切换后同样接着处理（卡片没发出来时回复里直接列出集群）。
- **查看和切换**：发送「集群」（或「当前集群」「选择集群」「帮助」）回复带序号的可访问集群（带别名），并推送一张选集群卡片；「切换集群 X」的 X 可以是序号、集群名、别名，或能唯一确定的一部分，比较时忽略大小写、空格和 `-_.`。「切换到 beta 集群看一下 nginx 日志」这种去掉集群名后还有别的内容的，当成普通提问（同样切过去再回答）。切换集群、在卡片里选集群、发「集群」时，当前对话如果已经空闲超时，先换成新对话，所以刚选的集群就是下一条提问用的集群，不会又被新对话换回默认集群。
- **提问里说到别的集群**：集群名或别名都算，各段之间的空格和 `-_.` 可有可无、不区分大小写（「cassmall beta kunlun」「CASSMALL_KUNLUN」）；一处写法被另一个更长的写法盖住时只算长的；只认出一个集群时直接切过去。本地认不出的交给 AI：企微提问的本轮上下文块里列出成员可访问的集群和别名（「可切换的集群」），AI 判断用户问的是另一个集群时调用 `kubedoor_tool` 的 `switch_cluster`（只在企微提问里可用，网关只校验并记下目标，不访问任何集群），之后本轮不能再调用工具，模型用一句话说明正在切换，本轮正常结束（检查点完整、只追加）；切换目标在任务改成 completed 之前记进 `kubedoor_ai_runs.switch_env`，企微在那个集群上用新的一轮重新处理这个问题（新的一轮不能再切换）。每一轮仍只在一个集群上执行，写操作照常按「权限与审批」判定。
- **集群别名**在 Web 的「系统管理 → Agent管理」页编辑（master `POST /api/db/agent/aliases`，仅系统管理员；按「去掉空白和 `-_.`、转小写」查重，不能和其它集群的名称或别名重复），经 `/api/ai/internal/bootstrap` 的 `aliases` 字段带给 AI 服务。中文别名没有词边界，在提问里原样出现就算提到了这个集群，不要用「测试」「生产」这类日常用词。
- 每条回答末尾注明所用集群。

K8S 上的操作和网页一样按「权限与审批」判定（企微配置页原来的「只读用户执行权限」开关已删除，由权限表取代）；需要批准的操作推送审批卡片，企微审批卡片仅绑定原始成员、花折账号、运行和冻结的 action，其他成员或过期卡片不能批准。成员也可以直接回复「批准」「同意」或「拒绝」「驳回」，处理自己最近一个还在等待的审批（卡片没发出来时就靠这个），校验和点卡片完全一样，执行结果流式回在这条消息里；没有等待的审批时这些词照常当提问交给 AI。

企微卡片一律主动推送（`aibot_send_msg`）：长连接下，一条消息回复过流式消息后，企微就不再接受对这条消息的模板卡片回复（`aibot_respond_msg` 的 `template_card`），流式 + 卡片的组合消息长连接也不支持。我们对每条消息都先回了流式的进度，所以审批卡片和选集群卡片都推送，推送的卡片排在流式回复下面，照样能点、能更新。要成员操作的卡片（审批、没有集群时选集群）先把说明写进流式消息，卡片推出去后再结束；推送失败时结尾换成文字的办法（回复「批准」「拒绝」，或集群列表加「切换集群 名称」）。推送失败、更新卡片失败的日志都带企微回执的 errcode / errmsg。

企微的模板卡片事件内容在 `event.template_card_event` 里（`event_key`、`task_id`，下拉框选的值在 `selected_items`）。卡片事件只能用来更新被点的那张卡片（`aibot_respond_update_msg`，5 秒内），不能回复消息：按钮处理完就把卡片换成结果（按钮交互卡片，只留一个显示状态的按钮；`text_notice` 卡片必须带跳转链接，不能用）；审批批准或拒绝后的执行结果、选好集群后接着处理的回答用主动推送（`aibot_send_msg`，markdown，执行中再遇到审批也推送审批卡片）。点审批卡片后整个处理限 4 秒：恢复任务前还要问 master 集群状态，master 慢时批准照常生效，卡片先改成「已收到，正在处理」，处理完推送结果；「开始新对话」要停的任务放到后台停。

企微会话单独持久化，不会显示在网页 AI 会话列表中。网页 AI 助手默认也用这里的企微专用模型（用户可以在模型设置里改用自定义模型，见上文「模型与会话」）；不用企微机器人的，可以只填模型部分、不启用机器人。Bot Secret 和模型 API Key 留空保存表示保持原密钥不变；修改 Base URL、模型或 Bot ID 后保存会重建长连接。首次接入建议先测试模型工具调用，保存启用配置后确认连接状态为「已连接」，再绑定测试账号和只读集群做单聊验收。

企微只有一个聊天窗口，会话边界由服务端管理：

- **空闲自动开新对话**：距当前对话最后一条消息超过「对话空闲超时」（企微配置页，默认 120 分钟，0 表示关闭），新消息进入新对话，回复开头提示「距上次对话已超过 2 小时，已开始新对话（发送「继续上次」可回到之前的对话）」。新对话不带上一个对话的摘要，从默认集群开始（和上一个对话用的集群不同时再提示「新对话使用默认集群 X」，没有默认集群时先发选集群卡片）。当前对话有运行中的任务或未过期的待审批操作时不切换。
- **「新对话」**（也认「新会话」「开始新对话」「清空上下文」「重新开始」「/new」「/reset」）：停止当前对话里未完成的任务，开始新对话；没有默认集群时附一张选集群卡片。
- **「继续上次」**（也认「继续上次对话」「回到上次」「/resume」）：和上一个对话互换，集群恢复成那个对话最后一次提问用的集群，并刷新它的最后活跃时间，紧接着的消息不会又被空闲规则切走；上一个对话必须属于同一个花折账号。
- **过期审批不再卡住对话**：收到新消息时，当前对话的任务如果只剩已过期的待审批操作，先自动停止它并提示；审批还没过期时回复「该会话已有任务运行或等待审批」，并提示可以发送「新对话」放弃它。
- **欢迎卡片**：成员当天首次进入单聊时回一张卡片（默认集群、上次对话的时间和轮数），带集群下拉框（新对话用的集群）和「开始新对话」「继续上次对话」按钮。下拉框要问 master，3 秒内拿不到就不放，保证 5 秒内回复。「开始新对话」用下拉框里选的集群（选的就是默认集群时不写进当前集群，系统管理员改默认集群照样生效），「继续上次对话」回到卡片上显示的那个对话。
- **上下文占用提示**：上一轮最后一次请求的输入达到模型窗口的 25% 时，回答末尾的集群标注改为「—— 集群：X · 上下文 31%（发送「新对话」可重新开始）」。

当前对话记在 `kubedoor_ai_wecom_users.session_id`，上一个对话记在 `previous_session_id`，当前对话的集群记在 `current_env`；旧对话保留不删，审计不受影响。同一成员的并发消息在 PostgreSQL advisory lock 内解析当前对话，只会建一个新对话。「继续上次」和卡片上的按钮只用本地记着的花折账号名，不调 master，保证卡片 5 秒内更新；卡片里选的集群在下一次提问时校验，没有权限会再发一张选集群卡片。「新对话」没有默认集群时要问 master 取集群列表来发卡片。切换本身不授予任何权限，下一次提问照常完整校验。

企微里再也不会继续的旧对话（不是任何成员的当前对话或上一个对话，也没有运行中或待审批的任务），最后活跃超过保留天数后删除它的 LangGraph 检查点，会话和消息记录保留用于审计。保留天数是「系统管理 → 通用配置 · 数据保留」的「AI 对话检查点保留天数」（默认 7，0 = 不清理），每轮清理前以系统身份（只带内部令牌、不带 `X-User-Name`）向 master 的 `/api/internal/settings` 取，页面上改了下一轮生效；取不到时沿用上次取到的值，一次都没取到时用旧环境变量 `RETENTION_AI_CHECKPOINT_DAYS`，再没有用 7。AI 服务启动 5 分钟后第一次清理，之后每 6 小时一轮、每批 200 个；每个对话在它成员的锁里再确认一次再删，并记下 `kubedoor_ai_sessions.checkpoint_purged_at`，之后旧欢迎卡片的「继续上次对话」会被拒绝。网页 AI 的会话由用户自己管理，不自动清理。

企微专用模型同样有上下文窗口、最大输出、压缩阈值和思考强度四项设置（见上文），配置页另有「对话空闲超时」。

所有浏览器、Skills、工具与 MCP 入口由可信 nginx 注入 `X-Kubedoor-Token`、
`X-User-Name`、`X-User-Permission`（全局角色 `admin`/`cluster_admin`/`rw`/`read`/`none`）和
`X-User-Clusters`（单独授权的集群 JSON，如 `{"prod":"admin","test":"none"}`）。这些值来自
nginx 对 master `/api/auth/verify` 的 `auth_request` 子请求，客户端自带的同名头会被覆盖。
某个集群的有效权限（`admin`/`rw`/`read`/`none`）：系统管理员一律 `admin`；有单独授权按授权；否则按全局角色（集群管理员兜底为 `admin`）。
集群上的操作与批准按会话所选集群的有效权限查「人员和AI权限与审批」，共享记忆按全局角色校验（`admin`/`cluster_admin`/`rw` 可写），
kubeconfig 管理仅限系统管理员。调用 master 时 master 会按用户名重新计算权限，
不采信 `X-User-Permission`。代理不得记录包含模型 key 或 kubeconfig 的请求 body。缺少有效加密密钥、内部令牌或数据库连接时启动失败；
启动会幂等创建 `kubedoor_ai_*` 表并初始化 PostgreSQL checkpointer。

本服务是必装组件，安装控制端时总会部署；`deploy/kubedoor.conf` 的 `ENABLE_MCP`
（默认 `true`）只控制外部 MCP 暴露。安装脚本生成并保留
内部令牌与加密密钥，存放于配置文件旁的 `*.ai-secrets`（0600）及
`kubedoor-ai-security` Secret，升级时必须保留且不要提交到 Git。
Deployment、Service 和镜像组件均命名为 `kubedoor-ai`，部署清单位于
`src/kubedoor-setup/resources/manifests/master/30-ai.yaml`，镜像版本由 `TAG_AI` 配置。
首次接入需使用匹配的 master、web、AI 版本；通用 Agent 工具还需集群 Agent 支持。
「人员和AI权限与审批」这一版 master、AI、web 必须一起升级（旧 AI 不认集群权限 `admin` 和角色 `cluster_admin`，会返回 401）；
agent 可以之后升级，旧 agent 按 master 给的兼容 `permission` 执行，没有按命令清单的二次校验。
已启用 AI 的环境，本次全局记忆功能只需更新 `kubedoor-ai` 与 `kubedoor-web`，
沿用已有 master、Agent 接口。启动时自动创建记忆表并补充消息引用字段，复用现有 PostgreSQL。
AI 服务保持单副本，使用 `Recreate` 更新策略；更新期间 AI/MCP 会短暂不可用。

AI 与 Agent 镜像的 Dockerfile 都将 `src/kubedoor-tools` 复制到构建环境，
通过 `pip install` 安装共享执行库，并安装 CLI；没有独立的 tools 服务或镜像。
两个镜像均通过 `PIP_INDEX_URL` build arg 和同名环境变量配置 Python 包源，默认使用
清华源 `https://pypi.tuna.tsinghua.edu.cn/simple/`，覆盖共享工具库、其他依赖和
PEP 517 隔离构建时安装的 setuptools 等构建依赖。AI 镜像的 apt 使用阿里云
Debian/debian-security 源，Agent 镜像的 apk 沿用华为云 Alpine 源。
构建必须使用**仓库根目录作为 context**：

```bash
docker build -f src/kubedoor-ai/Dockerfile -t kubedoor-ai:local .
docker build -f src/kubedoor-agent/Dockerfile -t kubedoor-agent:local .
```

如需切换 Python 包源，可在构建命令中追加
`--build-arg PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/`。
运行时的模型 API、Kubernetes 和 VictoriaMetrics 地址仍使用用户配置，与安装源无关。

CLI 版本可通过 `KUBECTL_VERSION`、`ISTIO_VERSION`、`YQ_VERSION` build args
调整，以匹配集群版本。kubectl 从 [GitHub 社区镜像](https://github.com/ChampiYann/kubectl-binaries/releases)
下载，istioctl 和 yq 从各自的 GitHub Releases 下载，都是直连 GitHub；构建机访问
GitHub 不稳定时，可在 `docker build` 时加 `--build-arg HTTPS_PROXY=http://<代理地址>`。
默认 kubectl 版本 `1.37.1` 的 amd64/arm64 二进制均使用脚本内固定的官方 SHA256 校验，
构建时无需访问 `dl.k8s.io`。
修改 kubectl 版本时必须通过 `KUBECTL_SHA256` 传入对应 Linux 架构的官方校验值；
未提供时安装会失败，不会尝试下载官方校验文件。

本地从仓库根目录安装依赖，配置上表环境变量后启动：

服务运行环境为 Linux，建议通过 Docker 容器联调（Windows 主机可使用 Docker
或 WSL）。下面的直接启动方式需要自行安装上述 CLI 工具。

```bash
python -m pip install -i https://pypi.tuna.tsinghua.edu.cn/simple/ ./src/kubedoor-tools -r src/kubedoor-ai/requirements.txt
python src/kubedoor-ai/kubedoor-ai.py
```

## 开发约定：前缀缓存与检查点

DeepSeek 等模型的上下文缓存要求请求从第一个 token 起完整匹配；命中价格只有未命中的几十分之一，
长对话的成本和首 token 延迟都取决于它。改动运行时（系统提示、中间件、消息构造）时必须保持以下
不变量（设计见 [design.md 3.1 节](../../docs/ai-agent-framework-study/conversation-context/design.md#31-缓存不变量)）：

| 编号 | 不变量 |
| --- | --- |
| I1 | 系统消息（包括 DeepAgents 追加的部分）只取决于代码版本和模型的 harness profile，不随时间、用户、会话、渠道、集群、来源能力、权限、Skills 选择而变化 |
| I2 | 工具定义（名称、描述、参数 schema、顺序）只取决于代码版本 |
| I3 | 历史消息一旦进入检查点，之后每次请求的序列化结果逐字节相同；例外只有摘要事件（一次性替换）和异常修复（给悬空的工具调用补结果） |
| I4 | 会变的信息只能放进当轮新增用户消息开头的 `<kubedoor_turn_context>` 块（`runtime.build_turn_context`）；子 Agent 放在它系统提示的末尾，审批恢复时沿用本轮开始时的块 |
| I5 | 同一会话中，请求的 messages 只追加、不修改 |
| I6 | 中间件对请求的改写必须是确定性的，不得读取时间、随机数或外部状态来修改提示或历史 |

- 不启用 DeepAgents 的旧参数截断（`truncate_args_settings=None`）和工具结果清理（`ContextEditingMiddleware`）；不给 DeepSeek 传 `user_id`（会按用户隔离缓存）。
- 中间件的 `before_model` / `after_model` 只返回内容实际改动的消息（按消息 ID 替换），没有改动时返回 `None`。messages 用 DeltaChannel 增量存储，返回整个消息列表会让检查点写入随轮数二次增长。
- 不要每次调用模型都扫描整个历史：消息在产生时处理一次，之后不再改动。key 脱敏就是这样做的：用户消息构造时脱敏，模型输出在 `wrap_model_call`、工具结果在 `wrap_tool_call` 里脱敏（工具结果可能是 `ToolMessage`，也可能装在 `Command` 的状态更新里）。全量扫描的耗时随对话增长，2 MB 历史时每次约 0.2 秒，而且阻塞 event loop。
- 摘要、会话标题、记忆总结这类不带工具的辅助请求用 `models.without_thinking` 关闭思考；摘要请求不经过 agent 中间件，它的用量靠回调（`SummaryUsageCallback`）记录。
- 声明式子 Agent 不继承主 Agent 的中间件覆盖，新增的中间件要同时加进子 Agent 的 `middleware`。
- 用户接入的 MCP 不能按人注册成工具：工具定义里只有固定的 `mcp_tool`，可用的服务和工具名只放本轮上下文块（见上文「用户接入的 MCP」）。
- 「人员和AI权限与审批」的配置（权限表、审批列、命令清单）不进系统提示、工具描述和本轮上下文块：这些地方只写「修改是否需要批准由管理员配置」，
  不写某个工具「需批准」；改相关文字时 `runtime.py` 的系统提示、`gateway.tool_catalog()`、`catalogue.py`、`mcp.py` 一起看。
- 每轮用户消息在检查点里的 id 固定为 `user-<run id>`，重新生成 / 编辑后重发靠它找到要删掉的那一轮，不要改这个格式；只有 `kubedoor_ai_runs.rewindable=true` 的 run 才有。
- 运行中补充（`SteeringMiddleware`）只在 `before_model` 时追加一条 `steer-<id>` 用户消息，不改已有历史、不带本轮上下文块；
  `latest_turn_context` 往前找时跳过它，审批恢复时子 Agent 仍用本轮开头的块。中间件只在 `ctx.steer_pending` 时查库、
  只从末尾往前看到最后一条用户消息；只挂主 Agent。多了这个 `before_model` 节点，主 Agent 每调一次模型约走 5 个图节点，
  `recursion_limit` 相应放宽到 375，保证模型调用预算（60 次）比步数上限先到。
- `kubedoor_ai_messages` 没有 run_id 索引：按任务查消息时同时带上 session_id（走 `kubedoor_ai_messages_session`），
  `storage.UNASSIGNED_ACTIONS` 就是先按任务所在的会话缩小范围；只按 run_id 过滤会全表扫描。
- 新建任务（`Service.new_run`、补充转成的新一轮 `Store._promote`）一定在会话里原来的任务改成终态之后 INSERT
  （部分唯一索引 `kubedoor_ai_one_active_run`），同一事务里先 UPDATE 再 INSERT 可以。补充开的新一轮是另一个任务，
  不要改回在同一个任务里续跑。`Runtime.cancel` 只停进行中的任务，已经在收尾的协程（`ctx.finalizing`）不打断，
  新增的收尾步骤放在设置 `finalizing` 之后。
- 守护测试：`tests/test_cache_stability.py`（按 DeepSeek 实际请求格式录制 payload，检查 system、tools、历史在轮次、会话、渠道、审批恢复、运行中补充之间逐字节稳定）、`tests/test_summarization.py`（摘要只让前缀变化一次）、`tests/test_runtime.py` 的检查点写入用例。这几组测试失败时先修代码，不要改断言。

## 测试

从仓库根目录安装测试依赖并运行：

```bash
python -m pip install -i https://pypi.tuna.tsinghua.edu.cn/simple/ pytest pytest-asyncio aiohttp
python -m pytest -q src/kubedoor-tools/tests
python -m pytest -q src/kubedoor-ai/tests
```

单测使用本地脚本模型、内存 checkpoint 和模拟执行器，不访问真实集群或收费模型。
PostgreSQL 集成测试默认跳过，需显式指定隔离测试库：

```bash
AI_TEST_PG_DATABASE=kubedoor_ai_test \
AI_TEST_PG_HOST=127.0.0.1 AI_TEST_PG_PORT=5432 \
AI_TEST_PG_USER=postgres AI_TEST_PG_PASSWORD=test \
python -m pytest -q src/kubedoor-ai/tests/test_postgres_integration.py
```

集成测试只接受 localhost 与 `kubedoor_ai_test` 前缀数据库，使用模拟模型、master
和本地 Kubernetes HTTP 服务验证会话持久化、SSE 恢复、精确批准、取消/重启不重放、
加密 kubeconfig 和 MCP HTTP/SSE。Docker 构建及真实模型效果需在部署环境验证。

源码分析的搜索和找定义用例（`tests/test_code.py`）要 ripgrep 和 universal-ctags：用
`KUBEDOOR_TEST_RG`、`KUBEDOOR_TEST_CTAGS` 指定可执行文件，或者放在 PATH 里（ctags 要是 Universal Ctags），
都没有时这些用例跳过。
