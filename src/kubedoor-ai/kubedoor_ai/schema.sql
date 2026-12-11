CREATE TABLE IF NOT EXISTS kubedoor_ai_connections (
    env text PRIMARY KEY, encrypted_config bytea NOT NULL, context text NOT NULL,
    revision integer NOT NULL DEFAULT 1, test_status text NOT NULL DEFAULT 'success',
    tested_at timestamptz NOT NULL DEFAULT now(), updated_by text NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);
-- 来源：upload = 管理员在「AI Kubeconfig」列上传；agent-install = 网页安装 Agent 时 master 用 Agent 服务账号自动配置
ALTER TABLE kubedoor_ai_connections ADD COLUMN IF NOT EXISTS origin text NOT NULL DEFAULT 'upload';
CREATE TABLE IF NOT EXISTS kubedoor_ai_sessions (
    id uuid PRIMARY KEY, username text NOT NULL, title text NOT NULL,
    idempotency_key text, created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(), UNIQUE(username, idempotency_key),
    channel text NOT NULL DEFAULT 'web', channel_key text
);
ALTER TABLE kubedoor_ai_sessions ADD COLUMN IF NOT EXISTS channel text NOT NULL DEFAULT 'web';
ALTER TABLE kubedoor_ai_sessions ADD COLUMN IF NOT EXISTS channel_key text;
CREATE INDEX IF NOT EXISTS kubedoor_ai_sessions_channel ON kubedoor_ai_sessions(channel, updated_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS kubedoor_ai_sessions_channel_key ON kubedoor_ai_sessions(channel, channel_key) WHERE channel_key IS NOT NULL;
-- 已删除 LangGraph 检查点的时间(企微里再也不会继续的旧对话,wecom.py 定期清理);会话和消息记录保留,不能再继续
ALTER TABLE kubedoor_ai_sessions ADD COLUMN IF NOT EXISTS checkpoint_purged_at timestamptz;
-- 会话分享(网页 AI 助手的「分享」勾选框,service.set_share):share_code 是分享链接里的随机码(128 位),为空 = 没有分享,
-- 关闭后再开启换新码;shared_at 是这次开启的时间。列名不能带 token(接口出口的 redact 会把 *_token 的值打码)
ALTER TABLE kubedoor_ai_sessions ADD COLUMN IF NOT EXISTS share_code text;
ALTER TABLE kubedoor_ai_sessions ADD COLUMN IF NOT EXISTS shared_at timestamptz;
CREATE UNIQUE INDEX IF NOT EXISTS kubedoor_ai_sessions_share_code ON kubedoor_ai_sessions(share_code) WHERE share_code IS NOT NULL;
-- 公网分享（Cloudflare Workers）：public_share_code 是 Worker 路径 /s/<code> 里的随机码，public_share_url 是发布时
-- 拼好的公网地址，public_shared_at 是这次发布的时间。内容是发布时的静态快照，不随会话更新；再次发布会换新码。
ALTER TABLE kubedoor_ai_sessions ADD COLUMN IF NOT EXISTS public_share_code text;
ALTER TABLE kubedoor_ai_sessions ADD COLUMN IF NOT EXISTS public_shared_at timestamptz;
ALTER TABLE kubedoor_ai_sessions ADD COLUMN IF NOT EXISTS public_share_url text;
CREATE UNIQUE INDEX IF NOT EXISTS kubedoor_ai_sessions_public_share_code ON kubedoor_ai_sessions(public_share_code) WHERE public_share_code IS NOT NULL;
-- 公网分享的 Cloudflare 配置（Account ID、API Token、Worker 名称、KV Namespace、公网地址）：整份用 AI_ENCRYPTION_KEY
-- 加密，接口只返回是否设置了 Token。保存时自动创建 / 绑定 KV Namespace 并部署 Worker。
CREATE TABLE IF NOT EXISTS kubedoor_ai_public_share_config (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    encrypted_config bytea NOT NULL,
    updated_by text NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS kubedoor_ai_runs (
    id uuid PRIMARY KEY, session_id uuid NOT NULL REFERENCES kubedoor_ai_sessions(id) ON DELETE CASCADE,
    username text NOT NULL, permission text NOT NULL, status text NOT NULL,
    scope jsonb NOT NULL, skill_ids jsonb NOT NULL DEFAULT '[]', origin text NOT NULL DEFAULT 'chat',
    idempotency_key text, cancel_requested boolean NOT NULL DEFAULT false,
    event_seq bigint NOT NULL DEFAULT 0, error text,
    created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE(session_id, idempotency_key)
);
CREATE UNIQUE INDEX IF NOT EXISTS kubedoor_ai_one_active_run ON kubedoor_ai_runs(session_id)
    WHERE status IN ('running', 'waiting_approval');
-- 本轮模型用量（runtime.UsageMiddleware）：调用次数、输入/输出/缓存命中/推理 token、最近一次输入和模型窗口
ALTER TABLE kubedoor_ai_runs ADD COLUMN IF NOT EXISTS usage jsonb;
-- 本轮从发送（任务创建）到结束的耗时（毫秒）：只有已结束的任务有值，前端在回答下方显示「回复耗时」
ALTER TABLE kubedoor_ai_runs ADD COLUMN IF NOT EXISTS elapsed_ms integer;
-- 这一轮的用户消息在检查点里的 id 是 user-<run id>，重新生成 / 编辑后重发靠它找到要删掉的那一轮；之前的旧 run 没有
ALTER TABLE kubedoor_ai_runs ADD COLUMN IF NOT EXISTS rewindable boolean NOT NULL DEFAULT false;
-- 企微提问里 AI 判断用户问的是另一个集群：这一轮结束时记下目标，wecom.py 在那个集群上重新处理这个问题
ALTER TABLE kubedoor_ai_runs ADD COLUMN IF NOT EXISTS switch_env text;
CREATE TABLE IF NOT EXISTS kubedoor_ai_messages (
    id uuid PRIMARY KEY, session_id uuid NOT NULL REFERENCES kubedoor_ai_sessions(id) ON DELETE CASCADE,
    run_id uuid REFERENCES kubedoor_ai_runs(id) ON DELETE SET NULL,
    role text NOT NULL, content text NOT NULL, scope jsonb, tools jsonb,
    created_at timestamptz NOT NULL DEFAULT now()
);
-- 被重新生成 / 编辑后重发替换掉的那一轮消息：保留用于追溯，不再显示
ALTER TABLE kubedoor_ai_messages ADD COLUMN IF NOT EXISTS replaced_at timestamptz;
CREATE TABLE IF NOT EXISTS kubedoor_ai_events (
    run_id uuid NOT NULL REFERENCES kubedoor_ai_runs(id) ON DELETE CASCADE,
    seq bigint NOT NULL, type text NOT NULL, data jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY(run_id, seq)
);
CREATE TABLE IF NOT EXISTS kubedoor_ai_actions (
    id uuid PRIMARY KEY, run_id uuid NOT NULL REFERENCES kubedoor_ai_runs(id) ON DELETE CASCADE,
    call_id text NOT NULL UNIQUE, operation text NOT NULL, source text NOT NULL,
    arguments jsonb NOT NULL, preview jsonb NOT NULL, read_only boolean NOT NULL,
    connection_revision integer, state text NOT NULL, interrupt_id text,
    result jsonb, created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL DEFAULT now() + interval '30 minutes',
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS kubedoor_ai_sessions_owner ON kubedoor_ai_sessions(username, updated_at DESC);
CREATE INDEX IF NOT EXISTS kubedoor_ai_messages_session ON kubedoor_ai_messages(session_id, created_at);
CREATE INDEX IF NOT EXISTS kubedoor_ai_actions_run ON kubedoor_ai_actions(run_id, created_at);
-- 权限与审批(permissions.py):动作涉及的操作类型,批准和执行前按它用当前身份复核;升级前建的动作和用户接入的 MCP 为 NULL
ALTER TABLE kubedoor_ai_actions ADD COLUMN IF NOT EXISTS ops jsonb;
-- 高危命令固定要批准,不能在权限表里取消
ALTER TABLE kubedoor_ai_actions ADD COLUMN IF NOT EXISTS approval_fixed boolean NOT NULL DEFAULT false;

CREATE TABLE IF NOT EXISTS kubedoor_ai_memories (
    id uuid PRIMARY KEY, title text NOT NULL, content text NOT NULL,
    version integer NOT NULL DEFAULT 1 CHECK (version > 0),
    created_by text NOT NULL, updated_by text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
    CHECK (char_length(title) BETWEEN 1 AND 200),
    CHECK (char_length(content) BETWEEN 1 AND 20000)
);
CREATE INDEX IF NOT EXISTS kubedoor_ai_memories_updated ON kubedoor_ai_memories(updated_at DESC,id);
ALTER TABLE kubedoor_ai_messages ADD COLUMN IF NOT EXISTS memories jsonb NOT NULL DEFAULT '[]';
-- 本轮模型的思考（DeepSeek reasoning_content），按输出顺序和工具调用对齐；没有思考的模型和旧消息是空数组
ALTER TABLE kubedoor_ai_messages ADD COLUMN IF NOT EXISTS reasoning jsonb NOT NULL DEFAULT '[]';


CREATE TABLE IF NOT EXISTS kubedoor_ai_wecom_config (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    enabled boolean NOT NULL DEFAULT false,
    encrypted_config bytea NOT NULL,
    updated_by text NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);
-- 未绑定的企微成员按这个花折账号的权限使用机器人;为空时必须先绑定
ALTER TABLE kubedoor_ai_wecom_config ADD COLUMN IF NOT EXISTS unbound_username text
    CHECK (unbound_username IS NULL OR char_length(unbound_username) BETWEEN 1 AND 200);
-- 未绑定成员的默认集群;为空 = 「无」,成员要先切换集群才能提问
ALTER TABLE kubedoor_ai_wecom_config ADD COLUMN IF NOT EXISTS unbound_default_env text
    CHECK (unbound_default_env IS NULL OR char_length(unbound_default_env) BETWEEN 1 AND 255);
-- 企微对话空闲多少分钟后，新消息自动进入新对话;0 = 关闭
ALTER TABLE kubedoor_ai_wecom_config ADD COLUMN IF NOT EXISTS session_idle_minutes integer NOT NULL DEFAULT 120
    CHECK (session_idle_minutes BETWEEN 0 AND 10080);
-- 原来的「只读用户执行权限」开关:已由 master「权限与审批」页面取代
ALTER TABLE kubedoor_ai_wecom_config DROP COLUMN IF EXISTS read_only_can_exec;
CREATE TABLE IF NOT EXISTS kubedoor_ai_wecom_users (
    wecom_userid text PRIMARY KEY,
    username text,
    default_env text,
    current_env text,
    session_id uuid REFERENCES kubedoor_ai_sessions(id) ON DELETE SET NULL,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CHECK (char_length(wecom_userid) BETWEEN 1 AND 256),
    CHECK (username IS NULL OR char_length(username) BETWEEN 1 AND 200)
);
CREATE INDEX IF NOT EXISTS kubedoor_ai_wecom_users_username ON kubedoor_ai_wecom_users(username);
-- session_id 是成员的当前对话;previous_session_id 是上一个对话,「继续上次」切回去
ALTER TABLE kubedoor_ai_wecom_users ADD COLUMN IF NOT EXISTS previous_session_id uuid
    REFERENCES kubedoor_ai_sessions(id) ON DELETE SET NULL;
-- 管理员写的备注、成员在企微里发「我是 张三」自报的名字:企微只给加密的 UserID,这两项帮管理员认出是谁,不作为身份依据
ALTER TABLE kubedoor_ai_wecom_users ADD COLUMN IF NOT EXISTS remark text
    CHECK (remark IS NULL OR char_length(remark) BETWEEN 1 AND 100);
ALTER TABLE kubedoor_ai_wecom_users ADD COLUMN IF NOT EXISTS self_name text
    CHECK (self_name IS NULL OR char_length(self_name) BETWEEN 1 AND 16);
-- 谁、什么时候绑定的花折账号:管理员绑定记管理员账号,成员用绑定码自助绑定记他本人的账号
ALTER TABLE kubedoor_ai_wecom_users ADD COLUMN IF NOT EXISTS bound_by text;
ALTER TABLE kubedoor_ai_wecom_users ADD COLUMN IF NOT EXISTS bound_at timestamptz;
-- 还没选集群而被拦下的提问:成员选好集群后接着处理(wecom.PENDING_MINUTES 分钟内有效)
ALTER TABLE kubedoor_ai_wecom_users ADD COLUMN IF NOT EXISTS pending_text text;
ALTER TABLE kubedoor_ai_wecom_users ADD COLUMN IF NOT EXISTS pending_at timestamptz;
-- 绑定码输错的次数和最近一次输错的时间:短时间内输错太多次就暂停一会儿
ALTER TABLE kubedoor_ai_wecom_users ADD COLUMN IF NOT EXISTS bind_failures integer NOT NULL DEFAULT 0;
ALTER TABLE kubedoor_ai_wecom_users ADD COLUMN IF NOT EXISTS bind_failed_at timestamptz;
-- 自助绑定码:花折用户在 Web 右上角菜单生成,几分钟内在企微里发「绑定 码」;每个账号同时只有一个,用过即删
CREATE TABLE IF NOT EXISTS kubedoor_ai_wecom_bind_codes (
    code text PRIMARY KEY,
    username text NOT NULL UNIQUE,
    expires_at timestamptz NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS kubedoor_ai_wecom_inbox (
    msgid text PRIMARY KEY,
    wecom_userid text NOT NULL,
    kind text NOT NULL,
    received_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS kubedoor_ai_wecom_approvals (
    task_id text PRIMARY KEY,
    action_id uuid NOT NULL REFERENCES kubedoor_ai_actions(id) ON DELETE CASCADE,
    run_id uuid NOT NULL REFERENCES kubedoor_ai_runs(id) ON DELETE CASCADE,
    wecom_userid text NOT NULL,
    username text NOT NULL,
    session_id uuid NOT NULL REFERENCES kubedoor_ai_sessions(id) ON DELETE CASCADE,
    resume_after_seq bigint NOT NULL,
    expires_at timestamptz NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE(action_id)
);

-- 用户在网页 AI 助手「MCP 管理」里接入的外部 MCP 服务（user_mcp.py）：按 KubeDoor 账号隔离；地址和请求头用
-- AI_ENCRYPTION_KEY 加密（关联数据是 mcp:<id>），接口只回显请求头名称。revision 在连接配置变化时加一，
-- 审批中的调用冻结它；tools 是缓存的工具列表，checked_at 是最近一次连接的时间，过期后在后台刷新
CREATE TABLE IF NOT EXISTS kubedoor_ai_mcp_servers (
    id uuid PRIMARY KEY,
    username text NOT NULL,
    name text NOT NULL,
    transport text NOT NULL,
    encrypted_config bytea NOT NULL,
    enabled boolean NOT NULL DEFAULT true,
    approval text NOT NULL DEFAULT 'readonly',
    revision integer NOT NULL DEFAULT 1,
    tools jsonb NOT NULL DEFAULT '[]',
    server_info jsonb,
    tools_at timestamptz,
    checked_at timestamptz,
    last_error text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CHECK (transport IN ('streamable_http', 'sse')),
    CHECK (approval IN ('readonly', 'never', 'always')),
    CHECK (char_length(name) BETWEEN 1 AND 40)
);
CREATE UNIQUE INDEX IF NOT EXISTS kubedoor_ai_mcp_servers_name ON kubedoor_ai_mcp_servers(username, lower(name));

-- 公共默认模型配置（独立于具体 IM 机器人：供网页 AI 助手、历史日志生成说明与未覆盖模型的 IM 机器人共用）
CREATE TABLE IF NOT EXISTS kubedoor_ai_shared_model (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    encrypted_config bytea NOT NULL,
    updated_by text NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);

-- 腾讯云凭证：管理员在「系统管理 → AI助手 → 腾讯云凭证」里填写 SecretId / SecretKey；
-- 开启后 AI 助手才能使用腾讯云数据库排障 Skill（凭证只注入 kubedoor-ai 的 tccli 子进程）
CREATE TABLE IF NOT EXISTS kubedoor_ai_tencentcloud (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    enabled boolean NOT NULL DEFAULT false,
    encrypted_config bytea NOT NULL,
    updated_by text NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);

-- 通用多平台 / 多实例 IM 机器人配置表
CREATE TABLE IF NOT EXISTS kubedoor_ai_im_bots (
    id uuid PRIMARY KEY,
    platform text NOT NULL CHECK (platform IN ('wecom', 'feishu', 'dingtalk', 'slack')),
    name text NOT NULL CHECK (char_length(name) BETWEEN 1 AND 80),
    enabled boolean NOT NULL DEFAULT false,
    encrypted_config bytea NOT NULL,
    unbound_username text CHECK (unbound_username IS NULL OR char_length(unbound_username) BETWEEN 1 AND 200),
    unbound_default_env text CHECK (unbound_default_env IS NULL OR char_length(unbound_default_env) BETWEEN 1 AND 255),
    session_idle_minutes integer NOT NULL DEFAULT 120 CHECK (session_idle_minutes BETWEEN 0 AND 10080),
    group_policy text NOT NULL DEFAULT 'disabled' CHECK (group_policy IN ('disabled', 'mention', 'allowlist')),
    allowed_chat_ids jsonb NOT NULL DEFAULT '[]',
    updated_by text NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);

-- 通用 IM 成员绑定与对话状态表
CREATE TABLE IF NOT EXISTS kubedoor_ai_im_users (
    bot_id uuid NOT NULL REFERENCES kubedoor_ai_im_bots(id) ON DELETE CASCADE,
    external_user_id text NOT NULL CHECK (char_length(external_user_id) BETWEEN 1 AND 256),
    platform text NOT NULL,
    username text CHECK (username IS NULL OR char_length(username) BETWEEN 1 AND 200),
    default_env text,
    current_env text,
    session_id uuid REFERENCES kubedoor_ai_sessions(id) ON DELETE SET NULL,
    previous_session_id uuid REFERENCES kubedoor_ai_sessions(id) ON DELETE SET NULL,
    remark text CHECK (remark IS NULL OR char_length(remark) BETWEEN 1 AND 100),
    self_name text CHECK (self_name IS NULL OR char_length(self_name) BETWEEN 1 AND 16),
    bound_by text,
    bound_at timestamptz,
    pending_text text,
    pending_at timestamptz,
    bind_failures integer NOT NULL DEFAULT 0,
    bind_failed_at timestamptz,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (bot_id, external_user_id)
);
CREATE INDEX IF NOT EXISTS kubedoor_ai_im_users_username ON kubedoor_ai_im_users(username);
CREATE INDEX IF NOT EXISTS kubedoor_ai_im_users_platform_uid ON kubedoor_ai_im_users(platform, external_user_id);

-- 跨平台通用 6 位自助绑定码
CREATE TABLE IF NOT EXISTS kubedoor_ai_im_bind_codes (
    code text PRIMARY KEY,
    username text NOT NULL UNIQUE,
    expires_at timestamptz NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

-- 按 (bot_id, msgid) 幂等去重入站事件与卡片回调
CREATE TABLE IF NOT EXISTS kubedoor_ai_im_inbox (
    bot_id uuid NOT NULL REFERENCES kubedoor_ai_im_bots(id) ON DELETE CASCADE,
    msgid text NOT NULL,
    external_user_id text NOT NULL,
    kind text NOT NULL,
    received_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (bot_id, msgid)
);

-- 通用交互卡片审批追踪表
CREATE TABLE IF NOT EXISTS kubedoor_ai_im_approvals (
    bot_id uuid NOT NULL REFERENCES kubedoor_ai_im_bots(id) ON DELETE CASCADE,
    card_ref text NOT NULL,
    action_id uuid NOT NULL UNIQUE REFERENCES kubedoor_ai_actions(id) ON DELETE CASCADE,
    run_id uuid NOT NULL REFERENCES kubedoor_ai_runs(id) ON DELETE CASCADE,
    external_user_id text NOT NULL,
    username text NOT NULL,
    session_id uuid NOT NULL REFERENCES kubedoor_ai_sessions(id) ON DELETE CASCADE,
    resume_after_seq bigint NOT NULL,
    expires_at timestamptz NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (bot_id, card_ref)
);


-- AI 自进化：会话软删除（普通用户删除只是隐藏，管理员仍可看到；管理员才能彻底删除）
ALTER TABLE kubedoor_ai_sessions ADD COLUMN IF NOT EXISTS deleted_at timestamptz;
ALTER TABLE kubedoor_ai_sessions ADD COLUMN IF NOT EXISTS deleted_by text;
CREATE INDEX IF NOT EXISTS kubedoor_ai_sessions_deleted ON kubedoor_ai_sessions(deleted_at);

-- AI 自进化：提示词版本（系统提示词 + 工具目录 + Skills 的快照，按 hash 去重）
ALTER TABLE kubedoor_ai_runs ADD COLUMN IF NOT EXISTS prompt_hash text;
CREATE INDEX IF NOT EXISTS kubedoor_ai_runs_prompt_hash ON kubedoor_ai_runs(prompt_hash);
CREATE TABLE IF NOT EXISTS kubedoor_ai_prompt_snapshots (
    hash text PRIMARY KEY,
    created_at timestamptz NOT NULL DEFAULT now(),
    system_prompt text NOT NULL,
    tool_catalog jsonb NOT NULL,
    skills jsonb NOT NULL
);

-- AI 自进化：助手消息的 👍/👎 反馈（本人标注，分享页不显示）
CREATE TABLE IF NOT EXISTS kubedoor_ai_feedback (
    id uuid PRIMARY KEY,
    session_id uuid NOT NULL REFERENCES kubedoor_ai_sessions(id) ON DELETE CASCADE,
    message_id uuid NOT NULL REFERENCES kubedoor_ai_messages(id) ON DELETE CASCADE,
    username text NOT NULL,
    rating integer NOT NULL CHECK (rating IN (-1, 1)),
    reason text CHECK (reason IS NULL OR reason IN
        ('wrong_answer','wrong_tool','too_slow','not_useful','missing_tool','other')),
    comment text CHECK (comment IS NULL OR char_length(comment) BETWEEN 1 AND 2000),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE(message_id, username)
);
CREATE INDEX IF NOT EXISTS kubedoor_ai_feedback_session ON kubedoor_ai_feedback(session_id);

-- AI 自进化：会话故障类型标签（user 确认的进指标；model/rule 是建议）
CREATE TABLE IF NOT EXISTS kubedoor_ai_session_tags (
    session_id uuid NOT NULL REFERENCES kubedoor_ai_sessions(id) ON DELETE CASCADE,
    tag text NOT NULL,
    source text NOT NULL CHECK (source IN ('user','model','rule')),
    confidence real CHECK (confidence IS NULL OR confidence BETWEEN 0 AND 1),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (session_id, tag)
);
CREATE INDEX IF NOT EXISTS kubedoor_ai_session_tags_tag ON kubedoor_ai_session_tags(tag);

-- 会话来源：chat = 网页对话（含批量执行的独立会话），mcp = 外部 MCP 客户端调用（Service.mcp_call 每次调用建一个）。
-- 会话列表和搜索按它过滤（网页左下角「查看 MCP 请求」）。第一次加列时按任务的 origin 回填旧数据，只执行一次
DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                 AND table_name = 'kubedoor_ai_sessions' AND column_name = 'origin') THEN
    ALTER TABLE kubedoor_ai_sessions ADD COLUMN origin text NOT NULL DEFAULT 'chat';
    UPDATE kubedoor_ai_sessions s SET origin = 'mcp'
     WHERE EXISTS (SELECT 1 FROM kubedoor_ai_runs r WHERE r.session_id = s.id AND r.origin = 'mcp');
  END IF;
END $$;
-- 运行中补充（网页 AI 执行中发的消息）：kind='steer'；steer_state queued=排队中 / delivered=已交给 AI /
-- dropped=未送达（停止、失败、服务重启）；queued_at 是发送时间。送达时 created_at 改成送达时间：消息按 created_at
-- 排序，送达后的位置就是 AI 看到它的位置。领取按 session_id + run_id 查，走 kubedoor_ai_messages_session，不另建索引
ALTER TABLE kubedoor_ai_messages ADD COLUMN IF NOT EXISTS kind text;
ALTER TABLE kubedoor_ai_messages ADD COLUMN IF NOT EXISTS steer_state text;
ALTER TABLE kubedoor_ai_messages ADD COLUMN IF NOT EXISTS queued_at timestamptz;
