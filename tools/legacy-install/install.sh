#!/usr/bin/env bash
# =============================================================================
# KubeDoor 安装脚本
#
#   ./install.sh master                安装控制端
#   ./install.sh web                   只启动网页安装向导，无需配置文件
#   ./install.sh agent                 安装集群端
#   ./install.sh render master [-o 目录] 只渲染 YAML 不部署(检查用)
#   ./install.sh status                查看部署状态
#   ./install.sh uninstall master      卸载控制端
#   ./install.sh uninstall agent       卸载集群端
#
# 可选参数:
#   -c, --config FILE   指定配置文件,默认脚本同目录的 kubedoor.conf
#                       (第一次用先 cp kubedoor.conf.example kubedoor.conf 再改)
#   -o, --output DIR    render 的输出目录,默认打到标准输出
#   -y, --yes           跳过确认
#
# 依赖:bash 4+、kubectl、Python 3 + PyYAML。在能直接执行 kubectl 的机器上跑。
# =============================================================================

set -euo pipefail

# bash 5.2 起 patsub_replacement 默认开启,会让 ${var//pat/rep} 里 rep 的 & 展开成
# 匹配到的文本。渲染时替换串是用户配的密码/token,必须关掉,否则密码里的 & 会被吃掉。
shopt -u patsub_replacement 2>/dev/null || true

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/../.." && pwd)"
MANIFEST_DIR="$REPO_ROOT/src/kubedoor-setup/resources/manifests"
AGENT_MANIFEST_DIR="$REPO_ROOT/src/kubedoor-master/agent_install/manifests"
DASHBOARD_DIR="$REPO_ROOT/src/kubedoor-setup/resources/dashboards"
CONFIG_FILE="$SCRIPT_DIR/kubedoor.conf"
OUTPUT_DIR=""
ASSUME_YES="false"

# ---------------------------------------------------------------------------
# 输出
# ---------------------------------------------------------------------------
if [[ -t 1 ]]; then
    C_RED=$'\033[31m'; C_GRN=$'\033[32m'; C_YLW=$'\033[33m'
    C_BLU=$'\033[36m'; C_BLD=$'\033[1m';  C_RST=$'\033[0m'
else
    C_RED=""; C_GRN=""; C_YLW=""; C_BLU=""; C_BLD=""; C_RST=""
fi

info() { printf '%s\n' "${C_BLU}==>${C_RST} $*"; }
ok()   { printf '%s\n' "${C_GRN} ✓ ${C_RST} $*"; }
warn() { printf '%s\n' "${C_YLW} ! ${C_RST} $*" >&2; }
die()  { printf '%s\n' "${C_RED} ✗ ${C_RST} $*" >&2; exit 1; }

title() {
    printf '\n%s\n' "${C_BLD}$*${C_RST}"
    printf '%s\n' "$(printf '─%.0s' $(seq 1 60))"
}

# ---------------------------------------------------------------------------
# 前置依赖
# ---------------------------------------------------------------------------
check_prereq() {
    # 关联数组需要 bash 4
    if (( BASH_VERSINFO[0] < 4 )); then
        die "需要 bash 4 或更高版本,当前是 ${BASH_VERSION}"
    fi
    command -v kubectl >/dev/null 2>&1 || die "找不到 kubectl,请先安装并配置好 kubeconfig"
    command -v base64  >/dev/null 2>&1 || die "找不到 base64 命令"
    PYTHON_BIN="${PYTHON_BIN:-python3}"
    command -v "$PYTHON_BIN" >/dev/null 2>&1 || die "找不到 Python 3，请安装 Python 3 和 PyYAML"
    "$PYTHON_BIN" -c 'import yaml' >/dev/null 2>&1 || die "缺少 PyYAML，请执行 python3 -m pip install PyYAML"
}

# kubectl 包装:统一带上 --context
kc() {
    if [[ -n "${KUBE_CONTEXT:-}" ]]; then
        kubectl --context="$KUBE_CONTEXT" "$@"
    else
        kubectl "$@"
    fi
}

# CronJob 的 spec.timeZone 从 K8S 1.25 起默认可用,更老的集群 kubectl 校验会拒绝这个字段。
# 参数是 gitVersion(如 v1.27.3-eks-xxx);取不到版本时按支持处理
k8s_supports_cron_timezone() {
    local minor
    minor="$(printf '%s' "$1" | sed -nE 's/^v?1\.([0-9]+).*/\1/p')"
    [[ -z "$minor" ]] || (( minor >= 25 ))
}

# ---------------------------------------------------------------------------
# 检查能不能连上 K8S。连不上直接报错,不做任何部署动作。
# ---------------------------------------------------------------------------
check_k8s() {
    local ctx
    if [[ -n "${KUBE_CONTEXT:-}" ]]; then
        ctx="$KUBE_CONTEXT"
        kubectl config get-contexts "$ctx" >/dev/null 2>&1 \
            || die "kubeconfig 里没有名为 ${C_BLD}${ctx}${C_RST} 的 context,可用的有:
$(kubectl config get-contexts -o name 2>/dev/null | sed 's/^/    /')"
    else
        ctx="$(kubectl config current-context 2>/dev/null || true)"
        [[ -n "$ctx" ]] || die "kubeconfig 里没有设置当前 context,请用 kubectl config use-context 选一个,或在配置文件里填 KUBE_CONTEXT"
    fi

    info "检查 K8S 连接(context: ${C_BLD}${ctx}${C_RST})"
    local out
    if ! out="$(kc cluster-info --request-timeout=10s 2>&1)"; then
        printf '%s\n' "$out" | sed 's/^/    /' >&2
        die "连不上 K8S 集群。请确认 kubeconfig、网络和证书都没问题后重试"
    fi

    local server
    server="$(kc config view --minify -o jsonpath='{.clusters[0].cluster.server}' 2>/dev/null || true)"
    ok "已连接:${server:-$ctx}"

    # 版本信息,顺便确认 API Server 真的能应答
    local ver
    ver="$(kc version -o json 2>/dev/null | grep -o '"gitVersion": *"[^"]*"' | tail -1 | cut -d'"' -f4 || true)"
    [[ -n "$ver" ]] && ok "K8S 版本:$ver"
    if ! k8s_supports_cron_timezone "$ver"; then
        CRON_TIMEZONE="false"
        warn "K8S 低于 1.25,CronJob 不支持 timeZone:每日采集和定时/周期任务将按 CronJob 控制器的时区执行(通常是 UTC),不是北京时间"
    fi

    # 权限:装 master/agent 都要能建命名空间级资源
    if ! kc auth can-i create deployments -n "$NAMESPACE" >/dev/null 2>&1; then
        warn "当前账号可能没有在命名空间 ${NAMESPACE} 里创建 Deployment 的权限,安装可能失败"
    fi
}

# PG 连通性。只是从当前机器探一下端口,Pod 能不能连上还取决于集群网络。
check_pg() {
    info "探测 PostgreSQL ${PG_HOST}:${PG_PORT}"
    local reachable="false"
    if command -v nc >/dev/null 2>&1; then
        nc -z -w3 "$PG_HOST" "$PG_PORT" >/dev/null 2>&1 && reachable="true"
    else
        (exec 3<>"/dev/tcp/${PG_HOST}/${PG_PORT}") >/dev/null 2>&1 && reachable="true"
    fi

    if [[ "$reachable" == "true" ]]; then
        ok "端口可达"
    else
        warn "从当前机器连不上 ${PG_HOST}:${PG_PORT}"
        warn "如果这台机器和 K8S 节点不在同一网络,可以忽略;否则请先启动数据库:"
        warn "    cd ${REPO_ROOT}/deploy/postgres && docker compose up -d"
    fi
    # PG_HOST 填 localhost 类地址时,K8S 里的 Pod 一定连不上
    case "$PG_HOST" in
        127.0.0.1|localhost|::1)
            die "PG_HOST 不能填 ${PG_HOST} —— 这是 Pod 自己的回环地址。
    请填 K8S 节点能访问到的地址,比如数据库宿主机的内网 IP" ;;
    esac
}

# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------
load_config() {
    if [[ ! -f "$CONFIG_FILE" ]]; then
        if [[ -f "$SCRIPT_DIR/kubedoor.conf.example" && "$CONFIG_FILE" == "$SCRIPT_DIR/kubedoor.conf" ]]; then
            die "找不到配置文件:$CONFIG_FILE
    第一次安装请先从模板复制一份,按注释修改后再执行:
    cp $SCRIPT_DIR/kubedoor.conf.example $CONFIG_FILE"
        fi
        die "找不到配置文件:$CONFIG_FILE"
    fi
    # 默认值随安装包提供；用户配置最后加载，旧配置与 -c 指定的配置均可覆盖。
    [[ -f "$REPO_ROOT/src/kubedoor-setup/resources/kubedoor.defaults.conf" && -f "$REPO_ROOT/deploy/install.sh" ]] \
        || die "缺少内部默认配置或镜像版本配置，请使用完整仓库"
    source "$REPO_ROOT/src/kubedoor-setup/resources/kubedoor.defaults.conf"
    source <(sed -n '/^# BEGIN KUBEDOOR IMAGE DEFAULTS$/,/^# END KUBEDOOR IMAGE DEFAULTS$/p' "$REPO_ROOT/deploy/install.sh")
    # shellcheck disable=SC1090
    source "$CONFIG_FILE"
    ok "已加载配置:$CONFIG_FILE"

    : "${NAMESPACE:=kubedoor}"
    : "${KUBE_CONTEXT:=}"
}

require_var() {
    local name="$1" hint="${2:-}"
    local val="${!name:-}"
    [[ -n "$val" ]] || die "配置项 ${C_BLD}${name}${C_RST} 不能为空${hint:+ —— $hint}
    请编辑 $CONFIG_FILE"
}

# 模板里凡是会落到 YAML 标量的占位符都用单引号包着 —— 单引号标量是纯字面量,
# 密码里的 \ " $ & # : 都不会被 YAML 解释。唯一的例外是单引号本身,
# 与其做上下文相关的转义,不如直接拦下来给出明确提示。
check_no_quote() {
    local name val
    for name in "$@"; do
        val="${!name:-}"
        if [[ "$val" == *"'"* ]]; then
            die "配置项 ${C_BLD}${name}${C_RST} 里不能包含单引号(')
    当前值:${val}
    请换一个不含单引号的值"
        fi
    done
}

validate_master() {
    [[ "$NAMESPACE" == kubedoor ]] || die '控制端命名空间固定为 kubedoor，请检查配置中的 NAMESPACE'
    require_var PG_HOST     "K8S 里的 Pod 能访问到的数据库地址"
    require_var PG_PORT
    require_var PG_USER
    require_var PG_PASSWORD
    require_var PG_DATABASE
    require_var PROM_K8S_TAG_KEY
    require_var IMAGE_REPO

    [[ "$PROM_K8S_TAG_KEY" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] \
        || die "PROM_K8S_TAG_KEY 只能是字母数字下划线,当前值:$PROM_K8S_TAG_KEY"

    # 渲染进 YAML 的值不能含单引号；写进数据库的配置（时序库类型、远程写地址等）经 JSON 交给 master，不受这个限制
    check_no_quote NAMESPACE IMAGE_REPO PROM_K8S_TAG_KEY \
        TAG_MASTER TAG_WEB TAG_ALARM TAG_AI \
        PG_HOST PG_PORT PG_USER PG_PASSWORD PG_DATABASE \
        PROM_URL \
        GRAFANA_ADMIN_USER GRAFANA_ADMIN_PASSWORD \
        KUBEDOOR_INIT_ADMIN_PASSWORD KUBEDOOR_INIT_AGENT_PASSWORD \
        IMAGE_GRAFANA IMAGE_VMALERT IMAGE_ALERTMANAGER IMAGE_BUSYBOX_CURL

    case "${AGENT_AUTH_REQUIRED:-true}" in
        true|false) ;;
        *) die "AGENT_AUTH_REQUIRED 只能是 true 或 false,当前值:$AGENT_AUTH_REQUIRED" ;;
    esac
    # 旧版 nginx basic auth 的账号配置已经不用了,账号和权限改在 Web 的「系统管理」里维护
    if [[ -n "${WEB_AUTH_USERS:-}" || -n "${WEB_RW_USERS:-}" ]]; then
        warn "WEB_AUTH_USERS / WEB_RW_USERS 已废弃(不再生效):登录账号、LDAP、集群权限都在 Web 的「系统管理」里配置"
    fi

    require_var PROM_URL "请填写独立部署的 VictoriaMetrics 或已有时序库的查询地址"

    note_legacy_notify
}

# 控制端：旧配置里的 MSG_* 在 master 就绪后导入为消息通知的全局配置，只在控制台还没有配置时导入一次
note_legacy_notify() {
    if [[ -n "${MSG_TOKEN:-}" ]]; then
        warn "MSG_TYPE / MSG_TOKEN / DEFAULT_AT 只在控制台还没有消息通知配置时导入一次(作为全局配置);之后请在控制台「系统管理 → 消息通知」修改(可以按集群单独配置),这里的值不再生效"
    fi
}

# 通知改由 master 统一发送,IM 机器人在控制台「系统管理 → 消息通知」配置;旧配置里的 MSG_* / DEFAULT_AT 不再生效
warn_legacy_notify() {
    if [[ -n "${MSG_TOKEN:-}" ]]; then
        warn "MSG_TYPE / MSG_TOKEN / DEFAULT_AT 已不再生效:告警通知改在控制台「系统管理 → 消息通知」配置(可以按集群单独配置),装完请在那里填写机器人地址"
    fi
}

validate_agent() {
    require_var K8S_NAME  "本集群的唯一名字"
    require_var MASTER_WS "master 的 WebSocket 地址"
    require_var PROM_K8S_TAG_KEY
    require_var IMAGE_REPO
    if [[ "${ENABLE_VMAGENT:-true}" == "true" ]]; then
        require_var REMOTE_WRITE_URL "启用 vmagent 时需填写独立时序库的完整写入地址"
    fi

    [[ "$K8S_NAME" =~ ^[A-Za-z0-9_-]+$ ]] \
        || die "K8S_NAME 只能是字母数字下划线中划线,当前值:$K8S_NAME"
    # master 默认要求 agent 带账号口令连接(同集群也一样)
    if [[ "$MASTER_WS" != *@* ]]; then
        warn "MASTER_WS 里没有带账号口令,master 默认会拒绝连接。请写成 ws://<Agent账号>:<口令>@<地址>,"
        warn "    例如 ws://Up4biLko1dNh:<口令>@kubedoor-master.${NAMESPACE};或在 master 端临时设 AGENT_AUTH_REQUIRED=false"
    fi

    check_no_quote NAMESPACE IMAGE_REPO PROM_K8S_TAG_KEY TAG_AGENT \
        K8S_NAME MASTER_WS OSS_URL \
        REMOTE_WRITE_URL \
        IMAGE_VMAGENT IMAGE_KUBE_STATE_METRICS IMAGE_NODE_EXPORTER
    warn_legacy_notify
}

# ---------------------------------------------------------------------------
# 渲染
# ---------------------------------------------------------------------------
declare -A VARS

# 多行文本按块缩进:首行不动(占位符位置已有缩进),后续行补上前缀
indent_block() {
    local prefix="$1" text="$2"
    local out="" line first="true"
    while IFS= read -r line; do
        if [[ "$first" == "true" ]]; then
            out="$line"; first="false"
        else
            out+=$'\n'"${prefix}${line}"
        fi
    done <<< "$text"
    printf '%s' "$out"
}

build_common_vars() {
    VARS=()
    VARS[NAMESPACE]="$NAMESPACE"
    VARS[IMAGE_REPO]="$IMAGE_REPO"
    VARS[PROM_K8S_TAG_KEY]="$PROM_K8S_TAG_KEY"
}

# Persist encryption keys independently of tracked configuration. A render is
# reproducible after first generation; installing from another machine can
# recover the existing cluster Secret before producing a new key.
ensure_ai_secrets() {
    local cache="${AI_SECRET_FILE:-${CONFIG_FILE}.ai-secrets}"
    if [[ -f "$cache" ]]; then
        local saved_token="" saved_key="" name value
        while IFS='=' read -r name value; do
            case "$name" in
                AI_INTERNAL_TOKEN) saved_token="$value" ;;
                AI_ENCRYPTION_KEY) saved_key="$value" ;;
            esac
        done < "$cache"
        : "${AI_INTERNAL_TOKEN:=$saved_token}"
        : "${AI_ENCRYPTION_KEY:=$saved_key}"
    fi
    if [[ "${args[0]:-}" == "master" ]]; then
        local existing deployed_token deployed_key
        if ! existing="$(kc -n "$NAMESPACE" get secret kubedoor-ai-security --ignore-not-found -o jsonpath='{.data.AI_INTERNAL_TOKEN} {.data.AI_ENCRYPTION_KEY}' 2>/dev/null)"; then
            die "无法检查集群中已有 AI 密钥，停止安装以避免覆盖 kubeconfig 加密密钥"
        fi
        if [[ -n "$existing" ]]; then
            deployed_token="$(printf '%s' "${existing%% *}" | base64 -d 2>/dev/null || true)"
            deployed_key="$(printf '%s' "${existing#* }" | base64 -d 2>/dev/null || true)"
            [[ "$deployed_token" =~ ^[a-fA-F0-9]{64}$ && "$deployed_key" =~ ^[a-fA-F0-9]{64}$ ]] \
                || die "集群已有 AI Secret 格式无效，请恢复备份后安装"
            if [[ ( -n "${AI_INTERNAL_TOKEN:-}" && "$AI_INTERNAL_TOKEN" != "$deployed_token" ) || \
                  ( -n "${AI_ENCRYPTION_KEY:-}" && "$AI_ENCRYPTION_KEY" != "$deployed_key" ) ]]; then
                die "本地 AI 密钥与集群已有 Secret 不一致，请恢复对应的 .ai-secrets 备份；不会覆盖已有加密密钥"
            fi
            AI_INTERNAL_TOKEN="$deployed_token"
            AI_ENCRYPTION_KEY="$deployed_key"
        fi
    fi
    if [[ -z "${AI_INTERNAL_TOKEN:-}" ]]; then
        AI_INTERNAL_TOKEN="$(od -An -N32 -tx1 /dev/urandom | tr -d ' \n')"
    fi
    if [[ -z "${AI_ENCRYPTION_KEY:-}" ]]; then
        AI_ENCRYPTION_KEY="$(od -An -N32 -tx1 /dev/urandom | tr -d ' \n')"
    fi
    [[ "$AI_INTERNAL_TOKEN" =~ ^[a-fA-F0-9]{64}$ && "$AI_ENCRYPTION_KEY" =~ ^[a-fA-F0-9]{64}$ ]] \
        || die "AI_INTERNAL_TOKEN 和 AI_ENCRYPTION_KEY 必须为64位十六进制"
    (umask 077; printf 'AI_INTERNAL_TOKEN=%s\nAI_ENCRYPTION_KEY=%s\n' "$AI_INTERNAL_TOKEN" "$AI_ENCRYPTION_KEY" > "$cache")
    chmod 600 "$cache"
}

build_master_vars() {
    build_common_vars
    ensure_ai_secrets
    VARS[AI_INTERNAL_TOKEN]="$AI_INTERNAL_TOKEN"
    VARS[AI_ENCRYPTION_KEY]="$AI_ENCRYPTION_KEY"
    VARS[ENABLE_MCP]="${ENABLE_MCP:-true}"

    VARS[TAG_MASTER]="${TAG_MASTER:-latest}"
    VARS[TAG_WEB]="${TAG_WEB:-latest}"
    VARS[TAG_ALARM]="${TAG_ALARM:-latest}"
    VARS[TAG_AI]="${TAG_AI:-latest}"

    VARS[PG_HOST]="$PG_HOST"
    VARS[PG_PORT]="$PG_PORT"
    VARS[PG_USER]="$PG_USER"
    VARS[PG_PASSWORD]="$PG_PASSWORD"
    VARS[PG_DATABASE]="$PG_DATABASE"
    VARS[PG_POOL_MIN]="${PG_POOL_MIN:-2}"
    VARS[PG_POOL_MAX]="${PG_POOL_MAX:-20}"
    VARS[PG_CMD_TIMEOUT]="${PG_CMD_TIMEOUT:-60}"

    # 时序库独立部署：Grafana 数据源和 vmalert 用查询地址。时序库类型、远程写地址、访问地址等其余配置
    # 不渲染进 ConfigMap，master 就绪后写进数据库（见 migrate_general_settings），之后在控制台「系统管理 → 通用配置」修改
    VARS[PROM_URL]="${PROM_URL:-}"

    # 内置账号的初始口令(只在首次建账号时用,留空=出厂口令)
    VARS[KUBEDOOR_INIT_ADMIN_PASSWORD]="${KUBEDOOR_INIT_ADMIN_PASSWORD:-}"
    VARS[KUBEDOOR_INIT_AGENT_PASSWORD]="${KUBEDOOR_INIT_AGENT_PASSWORD:-}"

    if [[ -n "${WEB_NODEPORT:-}" ]]; then
        VARS[WEB_NODEPORT_LINE]="      nodePort: ${WEB_NODEPORT}"
    else
        VARS[WEB_NODEPORT_LINE]=""
    fi

    VARS[GRAFANA_ADMIN_USER]="${GRAFANA_ADMIN_USER:-admin}"
    VARS[GRAFANA_ADMIN_PASSWORD]="${GRAFANA_ADMIN_PASSWORD:-admin}"

    if [[ -n "${ALERTMANAGER_NODEPORT:-}" ]]; then
        VARS[ALERTMANAGER_NODEPORT_LINE]="      nodePort: ${ALERTMANAGER_NODEPORT}"
    else
        VARS[ALERTMANAGER_NODEPORT_LINE]=""
    fi

    VARS[IMAGE_GRAFANA]="${IMAGE_GRAFANA:-}"
    VARS[IMAGE_VMALERT]="${IMAGE_VMALERT:-}"
    VARS[IMAGE_ALERTMANAGER]="${IMAGE_ALERTMANAGER:-}"
    VARS[IMAGE_BUSYBOX_CURL]="${IMAGE_BUSYBOX_CURL:-}"

    # 网页安装 Agent 的镜像仓库和采集组件镜像同样写进数据库的通用配置（见 general_settings_payload）

    # 看板 ConfigMap 的 projected sources 列表,按 dashboards/ 下的文件动态生成
    local src="" f
    if [[ "${ENABLE_GRAFANA:-true}" == "true" ]]; then
        scan_dashboards
        for f in "${DASHBOARD_FILES[@]}"; do
            src+="- configMap:"$'\n'"    name: $(dashboard_cm_name "$f")"$'\n'
        done
    fi
    VARS[GRAFANA_DASH_SOURCES]="$(indent_block '              ' "${src%$'\n'}")"

    # 配置摘要,写进 Pod 模板的 checksum/config 注解:配置变了,重跑安装脚本时对应组件自动滚动更新。
    # subPath 挂载的配置文件不会随 ConfigMap 更新,envFrom 的环境变量(数据库连接)也要重启才生效;
    # 写进数据库的配置和事件告警规则保存后马上生效,不在摘要里。必须放在最后算:用到的占位符都要先有值
    local d="$MANIFEST_DIR/master"
    VARS[CONFIG_HASH_ENV]="$(render_file "$d/10-config.yaml" | content_hash)"
    VARS[CONFIG_HASH_MASTER]="${VARS[CONFIG_HASH_ENV]}"
    VARS[CONFIG_HASH_WEB]="$(render_file "$d/40-web.yaml" | content_hash)"
    VARS[CONFIG_HASH_GRAFANA]="$(render_file "$d/35-grafana.yaml" | content_hash)"
}

# 内容摘要,只用来判断配置有没有变。去掉 \r:Windows 上检出的 CRLF 文件和 LF 文件算出来一样
content_hash() {
    if command -v sha256sum >/dev/null 2>&1; then
        tr -d '\r' | sha256sum | cut -c1-16
    else
        tr -d '\r' | shasum -a 256 | cut -c1-16
    fi
}

# 看板文件 -> ConfigMap 名字。KubeDoor-Dash.json -> kubedoor-dash-dash
dashboard_cm_name() {
    local base
    base="$(basename "$1" .json | tr '[:upper:]' '[:lower:]')"
    printf 'kubedoor-dash-%s' "${base#kubedoor-}"
}

# 扫描 dashboards/ 目录,结果放进全局数组
declare -a DASHBOARD_FILES=()
scan_dashboards() {
    DASHBOARD_FILES=()
    local f
    while IFS= read -r f; do
        [[ -n "$f" ]] && DASHBOARD_FILES+=("$f")
    done < <(find "$DASHBOARD_DIR" -maxdepth 1 -name '*.json' | sort)
    [[ ${#DASHBOARD_FILES[@]} -gt 0 ]] || die "找不到看板文件:$DASHBOARD_DIR/*.json"
}

build_agent_vars() {
    build_common_vars

    VARS[TAG_AGENT]="${TAG_AGENT:-latest}"
    VARS[K8S_NAME]="$K8S_NAME"
    VARS[MASTER_WS]="$MASTER_WS"
    VARS[OSS_URL]="${OSS_URL:-}"

    VARS[REMOTE_WRITE_URL]="${REMOTE_WRITE_URL:-}"

    VARS[IMAGE_VMAGENT]="${IMAGE_VMAGENT:-}"
    VARS[IMAGE_KUBE_STATE_METRICS]="${IMAGE_KUBE_STATE_METRICS:-}"
    VARS[IMAGE_NODE_EXPORTER]="${IMAGE_NODE_EXPORTER:-}"
}

# NUL 分隔，不把配置当 shell 代码或命令行参数再次解释。
bundle_vars() {
    local key
    for key in "${!VARS[@]}"; do printf '%s\0%s\0' "$key" "${VARS[$key]}"; done
    for key in ENABLE_VMAGENT ENABLE_KUBE_STATE_METRICS ENABLE_NODE_EXPORTER; do
        printf '%s\0%s\0' "$key" "${!key:-true}"
    done
}

# 把模板里的 __VAR__ 换成配置值。用 bash 参数替换,不走 sed,
# 所以密码里有 / & \ 这类字符也不会出问题。
render_file() {
    local src="$1"
    if [[ "$src" == "$AGENT_MANIFEST_DIR/"* ]]; then
        bundle_vars | "$PYTHON_BIN" "$REPO_ROOT/src/kubedoor-master/agent_install/bundle.py" agent --file "$(basename "$src")"
        return
    fi
    local content key
    content="$(cat "$src")"
    for key in "${!VARS[@]}"; do
        content="${content//__${key}__/${VARS[$key]}}"
    done

    # 组件关掉时,把模板里 BEGIN-xxx / END-xxx 包住的块删掉:
    #   GRAFANA / MCP —— nginx 里的反代块,不删的话 nginx 启动时解析不到 service 域名会直接起不来
    #   KSM           —— vmagent 只在本命名空间找 kube-state-metrics 的限制,
    #                    不自带 KSM 时要放开,才能抓到集群里已有的那个
    #   CRON-TZ       —— CronJob 的 timeZone,K8S 低于 1.25 时 check_k8s 会关掉
    if [[ "${ENABLE_GRAFANA:-true}" != "true" ]]; then
        content="$(printf '%s\n' "$content" | sed '/# BEGIN-GRAFANA/,/# END-GRAFANA/d')"
    fi
    if [[ "${ENABLE_MCP:-true}" != "true" ]]; then
        content="$(printf '%s\n' "$content" | sed '/# BEGIN-MCP/,/# END-MCP/d')"
    fi
    if [[ "${ENABLE_KUBE_STATE_METRICS:-true}" != "true" ]]; then
        content="$(printf '%s\n' "$content" | sed '/# BEGIN-KSM/,/# END-KSM/d')"
    fi
    if [[ "${CRON_TIMEZONE:-true}" != "true" ]]; then
        content="$(printf '%s\n' "$content" | sed '/# BEGIN-CRON-TZ/,/# END-CRON-TZ/d')"
    fi

    printf '%s\n' "$content"
}

# 按开关决定要部署哪些文件,顺序即 apply 顺序
master_manifests() {
    local d="$MANIFEST_DIR/master"
    # kubedoor-ai(AI 助手 + MCP)是必装组件
    printf '%s\n' "$d/00-namespace.yaml" "$SCRIPT_DIR/master-rbac.yaml" "$d/05-ai-security.yaml" \
        "$d/10-config.yaml" "$d/20-master.yaml" "$d/25-alarm.yaml" "$d/30-ai.yaml"
    [[ "${ENABLE_GRAFANA:-true}" == "true" ]] && printf '%s\n' "$d/35-grafana.yaml"
    printf '%s\n' "$d/40-web.yaml"
    [[ "${ENABLE_VMALERT:-true}"          == "true" ]] && printf '%s\n' "$d/71-vmalert.yaml"
    [[ "${ENABLE_ALERTMANAGER:-true}"     == "true" ]] && printf '%s\n' "$d/72-alertmanager.yaml"
    return 0
}

agent_manifests() {
    local d="$AGENT_MANIFEST_DIR"
    printf '%s\n' "$d/00-namespace.yaml" "$d/10-agent.yaml"
    [[ "${ENABLE_VMAGENT:-true}"            == "true" ]] && printf '%s\n' "$d/20-vmagent.yaml"
    [[ "${ENABLE_KUBE_STATE_METRICS:-true}" == "true" ]] && printf '%s\n' "$d/21-kube-state-metrics.yaml"
    [[ "${ENABLE_NODE_EXPORTER:-true}"      == "true" ]] && printf '%s\n' "$d/22-node-exporter.yaml"
    return 0
}

# ---------------------------------------------------------------------------
# 从文件建 ConfigMap:先渲染占位符,再交给 kubectl create --from-file
#
# 这里必须用 server-side apply。普通 apply 会把整个对象再存一份到
# last-applied-configuration 注解里,注解总大小上限 256KB,
# KubeDoor-K8S.json 这种 200KB 以上的看板转义后一定超限。
# server-side apply 不写这个注解,只受 ConfigMap 本身 1MB 的限制。
# 用独立的 field-manager,API Server 也不会再去同步那个注解;
# --force-conflicts 让脚本始终以自己为准(包括接管以前用普通 apply 建的同名对象)。
# ---------------------------------------------------------------------------
apply_file_configmap() {
    local cm_name="$1"; shift
    local tmp; tmp="$(mktemp -d)"
    # shellcheck disable=SC2064
    trap "rm -rf '$tmp'" RETURN

    local f
    for f in "$@"; do
        render_file "$f" > "$tmp/$(basename "$f")"
    done

    kc create configmap "$cm_name" -n "$NAMESPACE" \
        --from-file="$tmp" --dry-run=client -o yaml \
        | kc apply --server-side --force-conflicts --field-manager=kubedoor-install -f - >/dev/null
    ok "ConfigMap ${cm_name}($# 个文件)"
}

# ---------------------------------------------------------------------------
# 部署
# ---------------------------------------------------------------------------
confirm() {
    [[ "$ASSUME_YES" == "true" ]] && return 0
    local reply
    read -r -p "$(printf '%s' "${C_BLD}继续?[y/N] ${C_RST}")" reply
    [[ "$reply" =~ ^[Yy]$ ]] || die "已取消"
}

apply_manifests() {
    local f
    while IFS= read -r f; do
        [[ -n "$f" ]] || continue
        render_file "$f" | kc apply -f - | sed 's/^/    /'
    done
}

wait_rollout() {
    local kind_name timeout="${2:-180s}"
    kind_name="$1"
    if kc -n "$NAMESPACE" get "$kind_name" >/dev/null 2>&1; then
        if kc -n "$NAMESPACE" rollout status "$kind_name" --timeout="$timeout" >/dev/null 2>&1; then
            ok "$kind_name 就绪"
        else
            warn "$kind_name 在 ${timeout} 内未就绪,用下面的命令看原因:"
            warn "    kubectl -n $NAMESPACE describe $kind_name"
            warn "    kubectl -n $NAMESPACE logs -l app=${kind_name#deploy/} --tail=50"
        fi
    fi
}

# 旧镜像设置只在升级期间读取一次。迁移前保存受限快照，失败时可直接重试，
# 不再把权限 JSON 或仓库凭据写入新的 ConfigMap。
prepare_image_settings_migration() {
    local previous_config
    if ! previous_config="$(kc -n "$NAMESPACE" get configmap kubedoor-config --ignore-not-found -o json)"; then
        die "无法读取旧镜像设置，尚未修改集群。请确认可以读取 kubedoor-config 后重试"
    fi
    printf '%s\0%s\0%s\0%s\0%s\0' \
        "$previous_config" "${UPDATE_IMAGE_JSON+x}" "${UPDATE_IMAGE_JSON-}" \
        "${REGISTRY_SECRET_JSON+x}" "${REGISTRY_SECRET_JSON-}" \
        | "$PYTHON_BIN" "$SCRIPT_DIR/image-settings-migration.py" prepare --config "$CONFIG_FILE"
}

complete_image_settings_migration() {
    local pending="${CONFIG_FILE}.image-settings-migration.json"
    [[ -f "$pending" ]] || return 0
    info "将旧镜像设置迁入数据库"
    if ! kc -n "$NAMESPACE" exec -i deploy/kubedoor-master -- python -m image_settings import-legacy < "$pending"; then
        die "镜像设置迁移未完成，已保留本地配置及待迁移快照。修复问题后重新执行安装即可继续"
    fi
    "$PYTHON_BIN" "$SCRIPT_DIR/image-settings-migration.py" cleanup --config "$CONFIG_FILE"
}

# 写进数据库「通用配置」和「消息通知」的旧配置项（键名同 master 以前的环境变量）。master 就绪后经
# python3 -m general_settings migrate --env-json - 导入：只导入数据库里还没有的项，控制台改过的以控制台为准，重复执行安全
GENERAL_SETTINGS_VARS=(PROM_TYPE PROM_URL METRICS_WRITE_URL PROM_K8S_TAG_KEY KUBEDOOR_EXTURL ALERTMANAGER_EXTURL OSS_URL
    NODE_SHELL_IMAGE RETENTION_EVENTS_DAYS RETENTION_ALERTS_DAYS RETENTION_RESOURCES_DAYS RETENTION_AUDIT_DAYS
    RETENTION_AI_CHECKPOINT_DAYS AUTH_SESSION_HOURS AUTH_IDLE_HOURS AUTH_REMEMBER_DAYS AUTH_LOGIN_MAX_FAILURES
    AUTH_LOCK_MINUTES AUTH_COOKIE_SECURE AGENT_AUTH_REQUIRED ALERT_DEDUP_WINDOW SILENCE_CACHE_TTL ADMIS_CACHE_TTL
    MSG_TYPE MSG_TOKEN DEFAULT_AT)

# 迁移命令的 stdin：JSON 对象，只带有值的项；网页安装 Agent 的镜像仓库和采集组件镜像
# 按旧格式放进 AGENT_INSTALL_DEFAULTS（JSON 字符串）。值不经 shell 再次解释，也不出现在命令行参数里
general_settings_payload() {
    local key
    {
        for key in "${GENERAL_SETTINGS_VARS[@]}"; do
            if [[ -n "${!key:-}" ]]; then printf '%s\0%s\0' "$key" "${!key}"; fi
        done
        for key in IMAGE_REPO IMAGE_VMAGENT IMAGE_KUBE_STATE_METRICS IMAGE_NODE_EXPORTER; do
            if [[ -n "${!key:-}" ]]; then printf 'AGENT_INSTALL_DEFAULTS.%s\0%s\0' "$key" "${!key}"; fi
        done
    } | "$PYTHON_BIN" -c '
import json, sys
fields = sys.stdin.buffer.read().decode("utf-8").split("\0")
values, images = {}, {}
for name, value in zip(fields[0::2], fields[1::2]):
    if name.startswith("AGENT_INSTALL_DEFAULTS."):
        images[name.split(".", 1)[1].lower()] = value
    else:
        values[name] = value
if images:
    values["AGENT_INSTALL_DEFAULTS"] = json.dumps(images, ensure_ascii=False)
print(json.dumps(values, ensure_ascii=False))
'
}

# 迁移汇总（stdout 最后一行 JSON，只有配置项名称和状态，不含配置值）里没能写进数据库的项
general_settings_problems() {
    "$PYTHON_BIN" -c '
import json, sys
try:
    summary = json.loads(sys.argv[1])
except ValueError:
    summary = None
if not isinstance(summary, dict):
    print(sys.argv[1] or "没有输出汇总")
    raise SystemExit
items = []
invalid = (summary.get("general_settings") or {}).get("invalid") or []
if invalid:
    items.append("通用配置 " + "、".join(map(str, invalid)))
if summary.get("notification") == "invalid":
    items.append("消息通知(MSG_TYPE / MSG_TOKEN / DEFAULT_AT)")
images = summary.get("image_settings") or {}
if images.get("rules") == "invalid":
    items.append("镜像更新规则")
if images.get("registries") == "invalid":
    items.append("镜像仓库凭据")
if summary.get("event_rules") == "invalid":
    items.append("事件告警规则")
print("；".join(items) or json.dumps(summary, ensure_ascii=False))
' "$1"
}

# 旧版本把 K8S 事件告警规则放在 ConfigMap kubedoor-master-file-cfg 挂给 master，新模板不再挂载。
# 部署前先读出来（没有就是全新安装），新 master 就绪后交给它导入数据库（数据库里已有规则时不覆盖）
read_legacy_rules() {
    LEGACY_RULES_JSON=""
    if ! LEGACY_RULES_JSON="$(kc -n "$NAMESPACE" get configmap kubedoor-master-file-cfg --ignore-not-found -o 'jsonpath={.data.alert_rules\.json}')"; then
        die "无法读取旧的事件告警规则(ConfigMap kubedoor-master-file-cfg),尚未修改集群。请确认可以读取该 ConfigMap 后重试"
    fi
}

# master 就绪后：先把旧的事件告警规则放回容器里原来的路径，再把配置写进数据库（同一个迁移命令导入规则）
migrate_general_settings() {
    if [[ -n "${LEGACY_RULES_JSON:-}" ]]; then
        info "将旧的事件告警规则交给 kubedoor-master 导入数据库"
        printf '%s' "$LEGACY_RULES_JSON" | kc -n "$NAMESPACE" exec -i deploy/kubedoor-master -c kubedoor-master -- \
            sh -c 'mkdir -p /k8s_event/rules && cat > /k8s_event/rules/alert_rules.json' \
            || die "无法把旧的事件告警规则交给 kubedoor-master,已保留 ConfigMap kubedoor-master-file-cfg。修复问题后重新执行安装即可继续"
    fi
    info "将配置写入数据库(数据库里已有的不覆盖)"
    local output status=0 summary
    output="$(general_settings_payload | kc -n "$NAMESPACE" exec -i deploy/kubedoor-master -c kubedoor-master -- \
        python3 -m general_settings migrate --env-json -)" || status=$?
    summary="${output##*$'\n'}"
    summary="${summary%$'\r'}"
    case "$status" in
        0)
            ok "配置已写入数据库,之后在控制台「系统管理 → 通用配置」修改,保存后生效"
            if [[ -n "${LEGACY_RULES_JSON:-}" ]]; then
                if kc -n "$NAMESPACE" delete configmap kubedoor-master-file-cfg --ignore-not-found >/dev/null; then
                    ok "旧的事件告警规则已导入数据库,已删除 ConfigMap kubedoor-master-file-cfg"
                else
                    warn "删除旧的 ConfigMap kubedoor-master-file-cfg 失败,规则已在数据库里,可以手动删除"
                fi
            fi
            ;;
        3)
            warn "以下配置格式不对,没有写入数据库:$(general_settings_problems "$summary")"
            warn "    请在控制台「系统管理 → 通用配置 / 消息通知 / 事件告警规则」填写;填好后重新执行安装会清理旧的规则 ConfigMap"
            ;;
        *)
            die "配置写入数据库失败(退出码 ${status})。确认 kubedoor-master 正常运行、kubectl 有 pods/exec 权限后重新执行安装即可继续(数据库里已有的配置不会被覆盖)"
            ;;
    esac
}

install_master() {
    validate_master
    check_k8s
    check_pg

    title "即将部署 KubeDoor 控制端"
    printf '  命名空间      : %s\n' "$NAMESPACE"
    printf '  数据库        : %s@%s:%s/%s\n' "$PG_USER" "$PG_HOST" "$PG_PORT" "$PG_DATABASE"
    printf '  镜像仓库      : %s\n' "$IMAGE_REPO"
    printf '  集群标签 key  : %s\n' "$PROM_K8S_TAG_KEY"
    printf '  组件          : master, alarm, web, ai'
    [[ "${ENABLE_MCP:-true}"              == "true" ]] && printf ', mcp'
    [[ "${ENABLE_GRAFANA:-true}"          == "true" ]] && printf ', grafana'
    [[ "${ENABLE_VMALERT:-true}"          == "true" ]] && printf ', vmalert'
    [[ "${ENABLE_ALERTMANAGER:-true}"     == "true" ]] && printf ', alertmanager'
    printf '\n'
    printf '  外部时序库    : 已配置 PROM_URL\n'
    printf '  其余配置      : master 就绪后写入数据库,之后在控制台「系统管理 → 通用配置」修改\n'
    printf '\n'
    confirm

    build_master_vars
    prepare_image_settings_migration
    read_legacy_rules

    title "部署中"
    # 命名空间要先建好,后面的 ConfigMap 才有地方放
    render_file "$MANIFEST_DIR/master/00-namespace.yaml" | kc apply -f - | sed 's/^/    /'

    # K8S 事件告警规则不再放 ConfigMap:master 内置默认规则,在控制台「系统管理 → 事件告警规则」修改

    # Grafana 看板:一个文件一个 ConfigMap
    if [[ "${ENABLE_GRAFANA:-true}" == "true" ]]; then
        local f
        for f in "${DASHBOARD_FILES[@]}"; do
            apply_file_configmap "$(dashboard_cm_name "$f")" "$f"
        done
    fi

    master_manifests | apply_manifests
    # 旧版 nginx basic auth 的账号文件,认证改由 master 负责后不再使用
    kc -n "$NAMESPACE" delete secret nginx-auth --ignore-not-found >/dev/null 2>&1 || true

    title "等待组件就绪"
    wait_rollout deploy/kubedoor-master 240s
    complete_image_settings_migration
    migrate_general_settings
    wait_rollout deploy/kubedoor-alarm
    wait_rollout deploy/kubedoor-ai
    [[ "${ENABLE_GRAFANA:-true}"          == "true" ]] && wait_rollout deploy/kubedoor-dash
    wait_rollout deploy/kubedoor-web
    [[ "${ENABLE_VMALERT:-true}"          == "true" ]] && wait_rollout deploy/vmalert
    [[ "${ENABLE_ALERTMANAGER:-true}"     == "true" ]] && wait_rollout deploy/alertmanager

    print_master_access
}

install_agent() {
    validate_agent
    check_k8s

    title "即将部署 KubeDoor 集群端"
    printf '  命名空间    : %s\n' "$NAMESPACE"
    printf '  本集群名字  : %s\n' "$K8S_NAME"
    printf '  master 地址 : %s\n' "$MASTER_WS"
    printf '  组件        : agent'
    [[ "${ENABLE_VMAGENT:-true}"            == "true" ]] && printf ', vmagent'
    [[ "${ENABLE_KUBE_STATE_METRICS:-true}" == "true" ]] && printf ', kube-state-metrics'
    [[ "${ENABLE_NODE_EXPORTER:-true}"      == "true" ]] && printf ', node-exporter'
    printf '\n'
    if [[ "${ENABLE_VMAGENT:-true}" == "true" ]]; then
        printf '  远程写地址  : 已配置 REMOTE_WRITE_URL\n'
    fi
    printf '\n'
    warn "agent 会被授予集群管理员级别的权限(ClusterRole: *),用于代理执行扩缩容、改镜像等操作"
    printf '\n'
    confirm

    build_agent_vars

    title "部署中"
    agent_manifests | apply_manifests

    title "等待组件就绪"
    wait_rollout deploy/kubedoor-agent
    [[ "${ENABLE_VMAGENT:-true}"            == "true" ]] && wait_rollout deploy/vmagent
    [[ "${ENABLE_KUBE_STATE_METRICS:-true}" == "true" ]] && wait_rollout deploy/kube-state-metrics

    print_agent_access
}

# ---------------------------------------------------------------------------
# 安装后信息
# ---------------------------------------------------------------------------
node_ip() {
    local ip
    ip="$(kc get nodes -o jsonpath='{.items[0].status.addresses[?(@.type=="ExternalIP")].address}' 2>/dev/null || true)"
    [[ -z "$ip" ]] && ip="$(kc get nodes -o jsonpath='{.items[0].status.addresses[?(@.type=="InternalIP")].address}' 2>/dev/null || true)"
    printf '%s' "${ip:-<节点IP>}"
}

svc_nodeport() {
    kc -n "$NAMESPACE" get svc "$1" -o jsonpath='{.spec.ports[0].nodePort}' 2>/dev/null || true
}

print_master_access() {
    local ip port
    ip="$(node_ip)"
    port="$(svc_nodeport kubedoor-web)"

    local agent_pass="${KUBEDOOR_INIT_AGENT_PASSWORD:-qCa22jDkfc9y}"
    title "控制端安装完成"
    printf '  Web 控制台 : %s\n' "${C_BLD}http://${ip}:${port:-<NodePort>}${C_RST}"
    if [[ -n "${KUBEDOOR_INIT_ADMIN_PASSWORD:-}" ]]; then
        printf '  管理员账号 : kubedoor / <KUBEDOOR_INIT_ADMIN_PASSWORD>\n'
    else
        printf '  管理员账号 : kubedoor / kubedoor(首次登录必须修改口令)\n'
    fi
    printf '  其它账号   : 在 Web 的「系统管理 → 用户管理」里添加本地账号或配置 LDAP,按集群分配权限\n'
    printf '               (内置账号只在首次安装时创建,之后的口令以 Web 上修改的为准)\n'
    if [[ "${ENABLE_GRAFANA:-true}" == "true" ]]; then
        printf '  Grafana    : http://%s:%s/grafana/\n' "$ip" "${port:-<NodePort>}"
    fi
    if [[ "${ENABLE_ALERTMANAGER:-true}" == "true" ]]; then
        printf '  Alertmanager: http://%s:%s\n' "$ip" "$(svc_nodeport alertmanager)"
    fi
    printf '\n  下一步:打开 Web 控制台的「Agent 管理」→「安装 Agent」，上传目标集群 kubeconfig 即可安装。\n'
    printf '  控制端无法访问目标 API Server 时，可在目标环境使用 ./install.sh agent：\n'
    printf '    同集群   MASTER_WS="ws://Up4biLko1dNh:%s@kubedoor-master.%s"\n' "$agent_pass" "$NAMESPACE"
    printf '    跨集群   MASTER_WS="ws://Up4biLko1dNh:%s@%s:%s"\n\n' "$agent_pass" "$ip" "${port:-<NodePort>}"
}

print_agent_access() {
    title "集群端安装完成"
    printf '  集群名字  : %s\n' "$K8S_NAME"
    printf '  连接状态  : kubectl -n %s logs -l app=kubedoor-agent --tail=30\n' "$NAMESPACE"
    printf '\n  到 Web 控制台的「agent 管理」里应该能看到 %s 已上线。\n' "$K8S_NAME"
    printf '  没看到的话检查 MASTER_WS 是否可达、里面的 Agent 账号口令是否正确(master 日志里会有认证失败记录)。\n\n'
}

# ---------------------------------------------------------------------------
# 其它子命令
# ---------------------------------------------------------------------------
do_render() {
    local role="$1"
    case "$role" in
        master) validate_master; build_master_vars ;;
        agent)  validate_agent;  build_agent_vars  ;;
        *) die "render 后面要跟 master 或 agent" ;;
    esac

    local list f
    if [[ "$role" == "master" ]]; then
        list="$(master_manifests)"
    else
        list="$(agent_manifests)"
    fi

    if [[ -n "$OUTPUT_DIR" ]]; then
        mkdir -p "$OUTPUT_DIR"
        while IFS= read -r f; do
            [[ -n "$f" ]] || continue
            render_file "$f" > "$OUTPUT_DIR/$(basename "$f")"
        done <<< "$list"
        ok "已渲染到:$OUTPUT_DIR"
    else
        while IFS= read -r f; do
            [[ -n "$f" ]] || continue
            printf '# ===== %s =====\n' "$(basename "$f")"
            render_file "$f"
            printf -- '---\n'
        done <<< "$list"
    fi
}

do_status() {
    check_k8s
    title "命名空间 $NAMESPACE"
    kc -n "$NAMESPACE" get deploy,ds,sts,svc,cronjob 2>/dev/null || warn "命名空间不存在或没有资源"
    title "Pod"
    kc -n "$NAMESPACE" get pods -o wide 2>/dev/null || true
    printf '\n'
}

do_uninstall() {
    local role="$1"
    local f cms
    check_k8s

    title "即将卸载 KubeDoor ${role} 端"
    printf '  命名空间:%s\n' "$NAMESPACE"
    if [[ "$role" == "master" ]]; then
        warn "独立部署的 PostgreSQL 和 VictoriaMetrics 不会被删除"
    fi
    printf '\n'
    confirm

    if [[ "$role" == "master" ]]; then
        build_master_vars
        master_manifests | while IFS= read -r f; do
            [[ -n "$f" ]] || continue
            render_file "$f" | kc delete -f - --ignore-not-found 2>/dev/null | sed 's/^/    /' || true
        done
        # kubedoor-master-file-cfg 是旧版本的事件告警规则,可能已在升级时删除
        local cms=(kubedoor-master-file-cfg)
        if [[ "${ENABLE_GRAFANA:-true}" == "true" ]]; then
            for f in "${DASHBOARD_FILES[@]}"; do cms+=("$(dashboard_cm_name "$f")"); done
        fi
        kc -n "$NAMESPACE" delete configmap "${cms[@]}" \
            --ignore-not-found 2>/dev/null | sed 's/^/    /' || true
    else
        build_agent_vars
        agent_manifests | while IFS= read -r f; do
            [[ -n "$f" ]] || continue
            render_file "$f" | kc delete -f - --ignore-not-found 2>/dev/null | sed 's/^/    /' || true
        done
    fi

    ok "卸载完成。命名空间 $NAMESPACE 本身保留了,要删的话:"
    printf '    kubectl delete namespace %s\n\n' "$NAMESPACE"
}

usage() {
    sed -n '3,20p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------
main() {
    if [[ "${1:-}" == "web" ]]; then
        shift
        # The bootstrap reads published defaults only. In particular, do not call
        # load_config: a first-time web installation has no PG/VM configuration.
        exec sh "$REPO_ROOT/deploy/install.sh" "$@"
    fi
    local args=()
    while [[ $# -gt 0 ]]; do
        case "$1" in
            -c|--config) CONFIG_FILE="$2"; shift 2 ;;
            -o|--output) OUTPUT_DIR="$2";  shift 2 ;;
            -y|--yes)    ASSUME_YES="true"; shift ;;
            -h|--help)   usage; exit 0 ;;
            -*)          die "未知参数:$1(用 -h 看帮助)" ;;
            *)           args+=("$1"); shift ;;
        esac
    done

    [[ ${#args[@]} -gt 0 ]] || { usage; exit 1; }

    check_prereq
    load_config

    case "${args[0]}" in
        master)    install_master ;;
        agent)     install_agent ;;
        render)    do_render "${args[1]:-}" ;;
        status)    do_status ;;
        uninstall)
            case "${args[1]:-}" in
                master|agent) do_uninstall "${args[1]}" ;;
                *) die "uninstall 后面要跟 master 或 agent" ;;
            esac ;;
        *) die "未知命令:${args[0]}(用 -h 看帮助)" ;;
    esac
}

main "$@"
