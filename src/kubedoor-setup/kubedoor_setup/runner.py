"""Durable first-install execution. Only observed service health can finish a task."""
from __future__ import annotations

import asyncio
import copy
import errno
import json
import os
import secrets
import struct
import time
from urllib.parse import quote

import aiohttp

from .agent import CONCLUDED, installer_available, new_agent_state, unavailable_agent_state
from .config import metrics_endpoints, redact_token, selected_components, url_credentials
from .errors import SetupError
from .kubernetes import OWNER, resource, resource_path, workload_ready
from .probes import basic_auth, check_postgres, check_metrics, metrics_query_base, query_metrics, reserve_database
from .render import general_settings_values, render_master, load_defaults
from .repository import utcnow

SERVICES = (
    ('web', 'Web 控制台', 'kubedoor-web'),
    ('master', '控制服务', 'kubedoor-master'),
    ('ai', 'AI 助手', 'kubedoor-ai'),
    ('alarm', '告警服务', 'kubedoor-alarm'),
    ('grafana', 'Grafana 看板', 'kubedoor-dash'),
    ('vmalert', '告警规则计算', 'vmalert'),
    ('alertmanager', '告警路由', 'alertmanager'),
)
FINALIZE_JOB = 'kubedoor-setup-finalize'
# 控制服务、AI 助手、告警服务的安装健康接口（Service 名、端口、路径）和它检查的依赖：
# 要带本次安装的内部令牌访问，并返回本次安装的 id
HEALTH_ENDPOINTS = {
    'master': ('kubedoor-master', 80, '/api/internal/setup-health'),
    'ai': ('kubedoor-ai', 8000, '/api/ai/internal/setup-health'),
    'alarm': ('kubedoor-alarm', 80, '/internal/setup-health'),
}
HEALTH_DEPENDS = {'master': '数据库或时序库', 'ai': '数据库', 'alarm': '数据库'}
# master 的通用配置接口：控制服务就绪后、健康检查之前，安装服务把时序库、访问地址等写进数据库
GENERAL_SETTINGS_PATH = '/api/admin/general-settings'
# 失败详情里最多列出的 Pod 数
DETAIL_PODS = 5
# 安装服务发 HTTP 请求的总超时和连接超时（秒）
REQUEST_TIMEOUT = 20
CONNECT_TIMEOUT = 8
# 时序库服务器和本集群的时间相差超过这么多秒，就判定为没同步（刚写入的数据按时序库的「现在」查不到）
CLOCK_SKEW_LIMIT = 30


class ServiceCheckError(SetupError):
    """服务接口检查失败：http_status 是对方返回的 HTTP 状态（连不上时为空），probe 记下请求和结果，放进失败详情。

    status 为 422 表示对方明确拒绝了提交的内容，重试没有用，不再等到超时。
    连不上时（http_status 为空）另有：
      cause  一句话的原因（证书验证失败、连接超时、域名解析失败、连接被拒绝……）
      hints  按这个原因给的处理办法（几行文字）
    """

    def __init__(self, message, *, http_status=None, probe='', status=502, reason='', details=None,
                 cause='', hints=None):
        super().__init__(message, status, details=details)
        # reason：对方返回的原因（master 的 message、Grafana 的 message），没有就是空串
        self.http_status, self.probe, self.reason = http_status, probe, reason
        self.cause, self.hints = cause, list(hints or [])


# TLS 握手失败的处理办法：证书类错误和协议不匹配都适用
TLS_HINTS = ['检查 KubeDoor 访问地址的协议：对方是 http:// 的入口却填成 https:// 时就会这样；'
             '确实是 HTTPS 时，检查 TLS 版本和加密套件；临时可以先用 http:// 地址完成安装']
# OpenSSL 在对方回的不是 TLS 报文（明文 HTTP 服务）时给的 SSLError.reason
PLAINTEXT_SSL_REASONS = ('WRONG_VERSION_NUMBER', 'UNKNOWN_PROTOCOL', 'UNSUPPORTED_PROTOCOL', 'NO_START_LINE')


def connect_failure(error, *, connect_timeout=None, total_timeout=None):
    """请求没拿到 HTTP 响应就失败了：按异常类型分出原因，返回（一句话的原因，处理办法）。

    以前统一报「服务连接超时或证书验证失败」，证书、超时、域名解析不了、连接被拒混在一起，用户没法照着处理。
    各类异常的样子都是用 aiohttp 真实抛出来的结果对过的（见 tests/test_runner.py）。
    errno 按系统调用名比较：连接被拒在 Linux 是 111，在 Windows（开发机跑测试）是 10061。
    超时秒数取这次会话实际设的值，没给时用默认值。
    """
    connect_timeout = CONNECT_TIMEOUT if connect_timeout is None else connect_timeout
    total_timeout = REQUEST_TIMEOUT if total_timeout is None else total_timeout
    # 证书类异常同时是 ClientConnectorError，要先判断
    if isinstance(error, aiohttp.ClientConnectorCertificateError):
        return (f'证书验证失败：{error.certificate_error}',
                ['对方返回的 HTTPS 证书不被信任（自签名、已过期，或者证书里没有这个域名）；'
                 '临时可以先用 http:// 地址完成安装'])
    if isinstance(error, aiohttp.ClientSSLError):
        # 地址填成了 https://、对方却是明文 HTTP 服务时，Web 服务器（nginx 这类）回的不是 TLS，
        # OpenSSL 报 WRONG_VERSION_NUMBER / UNKNOWN_PROTOCOL；其他才是真的 TLS 版本、加密套件协商不了。
        # 标记同时看 SSLError.reason 和错误文字（形如「[SSL: WRONG_VERSION_NUMBER] …」；
        # reason 只有 OpenSSL 真正抛出的错误才有）
        reason = getattr(error.os_error, 'reason', None)
        text = str(error.os_error)
        if reason in PLAINTEXT_SSL_REASONS or any(f'[SSL: {name}]' in text for name in PLAINTEXT_SSL_REASONS):
            return ('TLS 握手失败：对方不支持 HTTPS', TLS_HINTS)
        return (f'TLS 握手失败：{error.os_error}', TLS_HINTS)
    if isinstance(error, aiohttp.ConnectionTimeoutError):
        return (f'连接超时：{connect_timeout:g} 秒内没有连上',
                ['地址、端口写错了，或者中间有防火墙、安全组、网络策略拦截；'
                 '经负载均衡 / Ingress 回到本集群时，从集群里访问常常不通（KubeDoor 自己就是这个入口的后端），换成节点 IP + NodePort 试试'])
    if isinstance(error, (aiohttp.ServerTimeoutError, asyncio.TimeoutError)):
        return (f'响应超时：{total_timeout:g} 秒内没有返回',
                ['已经连上对方，但它迟迟不响应：查看它的日志，或者稍后重试'])
    if isinstance(error, aiohttp.ClientConnectorDNSError):
        return (f'域名解析失败：集群里解析不了 {error.host}',
                ['在集群里确认这个域名能解析（CoreDNS、上游 DNS、hosts 解析）；解析不通时可以先换成 IP 地址'])
    if isinstance(error, aiohttp.ClientProxyConnectionError):
        return ('连接代理失败', ['访问这个地址要经过的代理连不上，请检查代理地址'])
    if isinstance(error, aiohttp.ClientConnectorError):
        # Windows 上系统调用名带 WSA 前缀（WSAECONNREFUSED），去掉后两边一致
        code = errno.errorcode.get(error.errno, '').removeprefix('WSA')
        target = f'{error.host}:{error.port}'
        # 同样是「地址填成了 https://、对方却是明文服务」：对方在握手阶段直接重置连接时
        # （不是回 TLS 报文），抛的是普通的 ClientConnectorError，连接键是 SSL 才算这一种。
        # 只认实测到的两种：连接被重置，或者没有 errno 的 ConnectionResetError；别的 errno 不硬套这个结论
        if error.ssl and (code == 'ECONNRESET' or (code == 'EINVAL' and isinstance(error.os_error, ConnectionResetError))
                          or (error.errno is None and isinstance(error.os_error, ConnectionResetError))):
            return ('TLS 握手失败：对方不支持 HTTPS', TLS_HINTS)
        if code == 'ECONNREFUSED':
            return (f'连接被拒绝：{target} 没有接受连接',
                    ['这个地址和端口上没有服务在监听：核对端口号；地址是负载均衡 / Ingress 时，'
                     '它可能还没把后端注册上，稍等后重试'])
        if code in ('ECONNRESET', 'EPIPE', 'ECONNABORTED'):
            return (f'连接被重置：连 {target} 时被断开', ['多半是中间的防火墙、安全策略或负载均衡断开了连接，检查它们是否放行这个地址和端口'])
        if code in ('EHOSTUNREACH', 'ENETUNREACH', 'ENETDOWN'):
            return (f'网络不可达：连不上 {target}',
                    ['集群到这个地址之间没有路由，或者被防火墙、安全组、网络策略拦截；'
                     '节点 IP + NodePort 的地址要在节点安全组里放行这个端口'])
    if isinstance(error, aiohttp.ServerDisconnectedError):
        return ('连接被对方断开：对方在响应前关闭了连接',
                ['通常是中间的代理或负载均衡转发失败，查看它们的日志；'
                 '对方是 HTTPS 服务而这个地址写成了 http:// 时也会这样'])
    if isinstance(error, aiohttp.ClientPayloadError):
        return ('对方在返回响应内容时中断了连接', ['服务可能正在重启，稍后重试；仍不行时查看它的日志'])
    if isinstance(error, aiohttp.ClientResponseError):
        # 对方的响应不是合法的 HTTP：message 里带着原因短语和一小段原始内容，压成一行并截短
        reason = ' '.join(str(error.message or '').split())[:120]
        return (f'对方的响应不是合法的 HTTP（{reason}）',
                ['访问地址前面的代理 / 负载均衡返回了别的东西，检查它是不是把请求转给了 KubeDoor'])
    if isinstance(error, aiohttp.ClientOSError):
        # 优先用系统给的原因短语（人话），没有时才给 errno
        return (f'连接异常中断（{error.strerror or errno.errorcode.get(error.errno, "") or error.errno or "网络错误"}）',
                ['集群到这个地址的网络不稳定，或者被中间设备重置'])
    return (f'连接失败（{type(error).__name__}）', [])


def error_reason(raw):
    """对方返回的 JSON 里说明原因的文字（master 的 message / error.message，Grafana 的 message）；不是 JSON 就不带"""
    try:
        body = json.loads(raw)
    except (ValueError, TypeError):
        return ''
    if not isinstance(body, dict):
        return ''
    error = body.get('error')
    value = body.get('message') or (error.get('message') if isinstance(error, dict) else error)
    return ' '.join(str(value).split())[:200] if value else ''


def _with_reason(status, reason):
    return f'HTTP {status}' + (f'：{reason}' if reason else '')


def login_failure(error):
    """安装服务用第 4 步的密码登录被拒：按 master 给的原因说明"""
    status, reason = error.http_status, error.reason
    if status == 401:
        return (f'管理员登录失败（{_with_reason(401, reason or "用户名或口令错误")}）：控制端里的 kubedoor 账号和第 4 步设置的密码对不上。'
                'kubedoor 账号只在控制服务第一次连上数据库时创建，库里已经有这个账号时不会改成这次设置的密码；'
                '常见原因是这个数据库以前装过 KubeDoor（例如旧表在和数据库账号同名的 schema 里），请换一个空数据库，或清理旧数据后重新安装')
    if status == 429:
        return f'管理员账号登录失败次数过多，已被临时锁定（{_with_reason(429, reason)}），请稍后再重试'
    if status:
        return f'管理员登录失败（{_with_reason(status, reason)}），请查看 kubedoor-master 日志'
    return error.message


def session_failure(error, base, target):
    """登录成功后，带着登录 Cookie 的请求又被拒"""
    status, reason = error.http_status, error.reason
    if status == 401:
        return (f'管理员登录成功，但随后访问 {target} 时登录状态没有带上（HTTP 401）。'
                f'请检查访问地址 {base} 前面的代理或负载均衡是否丢掉了 Set-Cookie / Cookie 请求头，'
                '或者访问地址是 http:// 但代理按 https 转发（X-Forwarded-Proto: https 会让登录 Cookie 只能经 https 发送）')
    if status:
        return f'访问 {target} 失败（{_with_reason(status, reason)}）'
    return error.message


def readdress_how_to():
    """换 KubeDoor 访问地址重试的办法（几行文字，页面按「N. 」渲染成有序列表）。"""
    return [
        '换一个地址重试：点本页底部的「修改连接设置」，再点左侧步骤栏的「4 基础设置」，在「KubeDoor 访问地址」右边点「修改」，'
        '改完点「检查并继续」保存，再点「重试失败服务并复查」。数据库和时序库不用重新测试；已部署好的服务不会重装、不会重启，'
        '只重跑最终检查，不用重装。',
        '地址怎么选：优先 http://<节点IP>:<NodePort>（kubectl -n <命名空间> get svc kubedoor-web 查看，节点安全组放行这个端口）。'
        '填的是 Ingress / 负载均衡地址时，从集群里访问它常常不通：KubeDoor 自己就是这个入口的后端，流量绕回本集群时连不上。',
        '兜底用 http://kubedoor-web.<命名空间>.svc:80（集群内地址，一定能访问）。用它装完后，要到「系统管理 → 通用配置」'
        '把 KubeDoor 访问地址改成真正的对外地址，否则其他集群的 Agent 连不上控制端。',
    ]


def probe_command(base):
    """在集群里确认访问地址通不通的命令：返回带 installation_id 的 JSON 说明地址可用。"""
    return ('kubectl -n <命名空间> run kd-probe --rm -it --restart=Never --image=curlimages/curl -- '
            'curl -sS -m 5 ' + base.rstrip('/') + '/setup-status.json')


def endpoint_how_to(base, *, reached):
    """对外入口验证连不上时的处理办法。

    reached：这个地址前面的步骤是否已经通过。通过说明集群里访问得到它，连不上多半是入口不稳定；
    没通过说明集群里就访问不到，先在集群里确认，再换一个。
    地址用第 4 步填的对外地址（配置校验已保证里面没有账号、密码、查询参数）。
    """
    steps = []
    if reached:
        steps.append('这个地址前面的检查刚刚通过，说明集群里访问得到它，现在连不上了多半是入口前面的代理 / 负载均衡不稳定'
                     '（或者服务正在重启）：稍等后重试；反复失败就换一个地址。')
    else:
        steps.append('这一步是安装服务（集群里的 Pod）去访问 KubeDoor 访问地址，浏览器能打开不代表集群里能访问。'
                     '先在集群里执行下面的命令确认（命名空间按实际的改），返回带 installation_id 的 JSON 说明地址可用，'
                     '报错就是集群里访问不到：\n    ' + probe_command(base))
    return steps + readdress_how_to()


def numbered(steps):
    """给每条办法编上号：页面按「N. 」开头的行渲染成有序列表，以空格开头的行是上一条的续行（命令）。"""
    return [f'{index}. {text}' for index, text in enumerate(steps, 1)]


def endpoint_failure(base, error, *, step, reached):
    """对外入口验证的某一步连不上：说清是哪一步、访问的哪个地址、连不上的原因，并带上处理办法。

    step 是这一步的名字（确认访问地址、管理员登录……）；reached 见 endpoint_how_to。
    """
    cause = error.cause or '连接失败'
    if reached:
        message = (f'{step}时连不上对外入口 {base}（{cause}）。这个地址前面的检查刚刚通过，'
                   '请检查入口前面的代理 / 负载均衡后重试；也可以点「修改连接设置」换一个地址，不用重装')
    else:
        message = (f'安装服务在集群里访问不到 KubeDoor 访问地址 {base}（{cause}）。'
                   '可以点「修改连接设置」换一个集群里能访问的地址后重试，不用重装')
    # 第一行是到底哪一步没通，后面是按原因给的办法和换地址的办法
    steps = [*(error.hints or []), *endpoint_how_to(base, reached=reached)]
    return SetupError(message, 502, details=[f'失败的那一步：{error.probe}', *numbered(steps)])


def grafana_failure(uid, error, base):
    status, reason = error.http_status, error.reason
    if status == 401:
        return session_failure(error, base, f'Grafana（数据源 {uid} 健康检查）')
    source = '第 3 步的远程读地址和账号' if uid == 'KubeDoor-Prometheus' else '第 2 步的数据库连接'
    if status:
        return f'Grafana 数据源 {uid} 连接验证失败（{_with_reason(status, reason)}），Grafana 用的是{source}，请查看 kubedoor-dash 日志'
    return error.message


def pod_summary(pod):
    """一个 Pod 的状态摘要：阶段、就绪容器数、重启次数、等待原因和实际运行的镜像。"""
    metadata, status = pod.get('metadata') or {}, pod.get('status') or {}
    containers = status.get('containerStatuses') or []
    parts = ['删除中' if metadata.get('deletionTimestamp') else status.get('phase') or '状态未知',
             f"就绪 {sum(1 for c in containers if c.get('ready'))}/{len(containers)}",
             f"重启 {sum(int(c.get('restartCount') or 0) for c in containers)} 次"]
    for container in containers:
        reason = ((container.get('state') or {}).get('waiting') or {}).get('reason')
        if reason:
            parts.append(f'等待原因 {reason}')
    images = sorted({c['image'] for c in containers if c.get('image')})
    if images:
        parts.append('运行镜像 ' + '、'.join(images))
    return (f"Pod {metadata.get('name', '')}：" + '，'.join(parts))[:300]


def _varint(value):
    result = bytearray()
    while value > 127:
        result.append((value & 127) | 128)
        value >>= 7
    result.append(value)
    return bytes(result)


def _field(number, value):
    return _varint(number << 3 | 2) + _varint(len(value)) + value


def probe_write(installation_id, timestamp):
    """One Prometheus WriteRequest in a Snappy raw block (literal, no compressor)."""
    series = b''
    for key, value in (('__name__', 'kubedoor_install_probe'), ('installation_id', installation_id)):
        series += _field(1, _field(1, key.encode()) + _field(2, value.encode()))
    series += _field(2, b'\x09' + struct.pack('<d', float(timestamp)) + b'\x10' + _varint(timestamp))
    payload = _field(1, series)
    length = len(payload) - 1
    if length < 60:
        literal = bytes([length << 2])
    else:
        count = (length.bit_length() + 7) // 8
        literal = bytes([(59 + count) << 2]) + length.to_bytes(count, 'little')
    return _varint(len(payload)) + literal + payload


def probe_visible(data, timestamp):
    """查询结果（Prometheus 查询接口的 data 部分）里有没有本次写入的那个检测样本。"""
    for row in (data or {}).get('result') or []:
        try:
            if float(row['value'][1]) == timestamp:
                return True
        except (KeyError, IndexError, TypeError, ValueError):
            continue
    return False


def finalizer_job(setup, namespace, installation_id):
    """收尾 Job 沿用安装服务自己的镜像和拉取凭据。"""
    pod = setup['spec']['template']['spec']
    image = pod['containers'][0]['image']
    return {
        'apiVersion': 'batch/v1', 'kind': 'Job',
        'metadata': {'name': FINALIZE_JOB, 'namespace': namespace,
                     'annotations': {OWNER: installation_id}},
        'spec': {'backoffLimit': 6, 'activeDeadlineSeconds': 600, 'template': {'metadata': {'labels': {'app': FINALIZE_JOB}},
                 'spec': {'restartPolicy': 'OnFailure', 'serviceAccountName': 'kubedoor-setup-finalizer',
                          'containers': [{'name': 'finalize', 'image': image,
                                          'command': ['python', '-m', 'kubedoor_setup.finalize'],
                                          'env': [{'name': 'SETUP_INSTALLATION_ID', 'value': installation_id}]}],
                          **({'imagePullSecrets': pod['imagePullSecrets']} if pod.get('imagePullSecrets') else {})}}}}


async def start_finalizer(k8s, namespace, installation_id, update, *, poll_interval=3):
    """创建收尾 Job。

    update(**fields) 由调用方在锁内核对安装阶段后写入状态：不带参数时只刷新 updated_at，
    phase='finalizing' 表示开始收尾；Job 创建失败时改为 failed 并重新抛出异常。
    执行器（running 阶段）和 Agent 步骤（agent 阶段）共用这一段，各自传入自己的 update。
    """
    setup = await k8s.get(resource('Deployment', 'kubedoor-setup', namespace, 'apps/v1'))
    if not setup:
        raise SetupError('无法读取安装服务的收尾配置', 503)
    job = finalizer_job(setup, namespace, installation_id)
    existing = await k8s.get(job)
    if existing:
        if existing.get('metadata', {}).get('annotations', {}).get(OWNER) != installation_id:
            raise SetupError(f"发现不属于本次安装的 Job {FINALIZE_JOB}，已停止以保护现有部署", 409)
        failed = any(c.get('type') == 'Failed' and c.get('status') == 'True'
                     for c in existing.get('status', {}).get('conditions', []))
        if not failed:
            raise SetupError('收尾任务已在运行，请等待其完成', 409)
        await k8s.delete(job)
        for _ in range(20):
            if await k8s.get(job) is None:
                break
            await update()
            await asyncio.sleep(poll_interval)
        else:
            raise SetupError('旧收尾任务尚未清理，请稍后重试', 409)
    await update(phase='finalizing')
    try:
        await k8s.create(job)
    except Exception:
        await update(phase='failed', error='无法创建安装收尾任务，请检查 Job 部署权限后重试')
        raise


class InstallRunner:
    def __init__(self, repo, k8s):
        self.repo, self.k8s = repo, k8s
        self.namespace = k8s.namespace
        self.timeout = 300
        self.poll_interval = 3
        self.health_timeout = 60
        self.http = None
        self.objects = []
        # 发布默认值（含 install.sh 传来的镜像仓库和采集组件镜像），run() 里加载
        self.defaults = {}

    async def update(self, *, service=None, check=None, status=None, message=None, details=None, **fields):
        async with self.repo.lock:
            state = await self.repo.load()
            if state['phase'] not in ('running', 'finalizing'):
                raise SetupError('安装任务状态已改变，停止当前执行器', 409)
            if hasattr(self, 'run_id') and state.get('run_id') != self.run_id:
                raise SetupError('此执行器已被新的重试任务替代', 409)
            if service or check:
                rows = state.setdefault('services' if service else 'checks', [])
                key, identifier = ('id', service) if service else ('name', check)
                row = next((r for r in rows if r.get(key) == identifier), None)
                if row is None:
                    row = {key: identifier}
                    rows.append(row)
                row.update(status=status, message=message or '', updated_at=utcnow())
                # 详情只属于这一次结果：没有新详情时清掉上次失败留下的
                if details:
                    row['details'] = details
                else:
                    row.pop('details', None)
            state.update(fields)
            await self.repo.save(state)
            return state

    async def run(self):
        state = await self.repo.load()
        self.installation_id = state['id']
        self.run_id = state.get('run_id')
        private = await self.repo.load_private(state)
        self.config, self.secrets = private['config'], private['secrets']
        # Web、控制服务、AI 和 Grafana 必装；告警组件按第 4 步的开关一起装或一起不装
        self.selected = {'web': True, 'master': True, 'ai': True, **selected_components(self.config.get('components'))}
        rows = [{'id': sid, 'name': title, 'resource': deployment,
                 'status': 'pending' if self.selected[sid] else 'skipped',
                 'message': '等待部署' if self.selected[sid] else '未选择',
                 'updated_at': utcnow()} for sid, title, deployment in SERVICES]
        await self.update(services=rows, public_url=self.config['public_url'],
                          selected_services=[row['id'] for row in rows if row['status'] != 'skipped'],
                          metrics_write_required=bool(self.config['metrics'].get('write_url')))
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT, connect=CONNECT_TIMEOUT),
                                         cookie_jar=aiohttp.CookieJar(unsafe=True), trust_env=False) as session:
            self.http = session
            await self.update(check='postgres', status='running', message='复查数据库连接及所属安装')
            await check_postgres(self.config['postgres'], self.installation_id)
            await reserve_database(self.config['postgres'], self.installation_id)
            await self.update(check='postgres', status='success', message='数据库连接和安装归属验证通过')
            await self.update(check='metrics', status='running', message='复查时序库查询连接')
            await check_metrics(self.config['metrics'])
            await self.update(check='metrics', status='success', message='时序库查询验证通过')
            defaults = self.defaults = load_defaults(json.loads(os.environ.get('SETUP_DEFAULTS', '{}')))
            web_service = await self.k8s.get(resource('Service', 'kubedoor-web', self.namespace))
            if web_service:
                defaults['WEB_NODEPORT'] = str(web_service['spec']['ports'][0].get('nodePort', ''))
            version = await self.k8s.request('GET', '/version')
            try:
                defaults['CRON_TIMEZONE'] = 'true' if int(version['minor'].rstrip('+')) >= 25 else 'false'
            except (KeyError, ValueError):
                defaults['CRON_TIMEZONE'] = 'false'
            self.objects = render_master(self.config, self.secrets, self.namespace, defaults)
            self.prepare_objects()
            # Preflight all names before any application: do not take over unrelated resources.
            await self.preflight()
            for obj in self.objects:
                if obj['kind'] not in ('Deployment', 'CronJob') and not self.is_web_config(obj):
                    await self.apply_owned(obj)
                    await self.update()
            # 各服务之间没有启动依赖：都只连外部 PG / 时序库（AI 建自己的表，告警服务的健康检查只做 SELECT 1），
            # vmalert 的通知地址是 Service 名、启动时不检查连通。所以一起部署，镜像拉取、调度、启动同时进行；
            # 只有 Web 的正式配置要等全部就绪后最后切换
            await self.update(service='web', status='waiting', message='引导入口可用，等待其他服务就绪后切换正式配置')
            await self.all_done(self.deploy(sid) for sid, _, _ in SERVICES if sid != 'web' and self.selected[sid])
            state = await self.repo.load()
            if any(row['status'] not in ('ready', 'skipped') for row in state['services'] if row['id'] != 'web'):
                await self.update(service='web', status='waiting', message='引导入口可用，等待全部控制端服务就绪后切换')
                await self.fail('控制服务未就绪，请修复后重试' if self.row(state, 'master')['status'] != 'ready'
                                else '部分服务尚未就绪，请查看服务状态并重试')
                return
            # Only switch the live nginx configuration once all its upstreams exist and are healthy.
            for obj in self.objects:
                if self.is_web_config(obj):
                    await self.apply_owned(obj)
            await self.deploy('web')
            state = await self.repo.load()
            if self.row(state, 'web')['status'] != 'ready':
                await self.fail('Web 正式入口未就绪，安装进度已保存')
                return
            for obj in self.objects:
                if obj['kind'] == 'CronJob':
                    await self.apply_owned(obj)
            # 对外入口（登录、Grafana、保存通知）和时序库写入互不依赖，一起检查，各自出结果
            problem = await self.final_checks()
            if problem:
                await self.fail(problem)
                return
            # Recheck every current generation, including components that passed on a previous retry.
            outcomes = await self.all_done(self.recheck(sid) for sid, _, _ in SERVICES if self.selected[sid])
            problem = next((item for item in outcomes if item), '')
            if problem:
                await self.fail(problem)
                return
            await self.conclude()

    @staticmethod
    async def all_done(coroutines):
        """一起执行，等全部结束后再抛出第一个意外异常：不留下还在后台改安装状态的任务。"""
        outcomes = await asyncio.gather(*coroutines, return_exceptions=True)
        for outcome in outcomes:
            if isinstance(outcome, BaseException):
                raise outcome
        return outcomes

    async def final_checks(self):
        """并发执行对外入口验证和时序库写入验证；返回第一个失败原因，都通过返回空串。"""
        await self.update(check='endpoints', status='running', message='验证对外入口、管理员登录和 Grafana 数据源')
        checks = [self.check_endpoints()]
        if self.config['metrics'].get('write_url'):
            checks.append(self.verify_metrics())
        else:
            await self.update(check='write', status='skipped', message='使用已有采集链路，仅验证查询')
        outcomes = await asyncio.gather(*checks, return_exceptions=True)
        for outcome in outcomes:
            if isinstance(outcome, BaseException) and not isinstance(outcome, SetupError):
                raise outcome
        return next((outcome.message for outcome in outcomes if isinstance(outcome, SetupError)), '')

    async def check_endpoints(self):
        try:
            await self.verify_endpoints()
        except SetupError as error:
            # 失败原因下面带处理办法（换访问地址、从集群里确认地址通不通），页面展开显示
            await self.update(check='endpoints', status='error', message=error.message,
                              details=list(error.details) or None)
            raise
        await self.update(check='endpoints', status='success', message='对外入口、管理员登录和 Grafana 数据源验证通过' +
                          ('，告警通知已保存为全局配置' if self.notification_configured() else ''))

    async def recheck(self, sid):
        """最终复查一个服务：副本仍就绪、健康接口仍通过；返回失败原因，通过返回空串。"""
        await self.update(service=sid, status='checking', message='复查当前副本与服务健康状态')
        obj = self.deployment(sid)
        if not workload_ready(await self.k8s.get(obj), obj):
            await self.update(service=sid, status='failed', message='最终复查时服务不再就绪',
                              details=await self.failure_details(sid))
            return '服务健康状态发生变化，请重试'
        try:
            await self.service_health(sid)
        except SetupError as error:
            await self.update(service=sid, status='failed', message=error.message,
                              details=await self.failure_details(sid, error))
            return '服务健康复查未通过，请重试'
        await self.update(service=sid, status='ready', message='副本就绪及健康检查通过')
        return ''

    async def agent_installer_available(self):
        return await installer_available(self.k8s)

    async def conclude(self):
        """最终检查已通过：能在本集群安装 Agent 时先询问用户，否则直接收尾。

        之前已有结论（装好、部分成功或选择不装，例如收尾失败后重试）时不再询问。
        """
        state = await self.repo.load()
        if (state.get('agent') or {}).get('status') not in CONCLUDED:
            if await self.agent_installer_available():
                await self.update(phase='agent', step=6, agent=new_agent_state(self.config),
                                  check='cleanup', status='pending', message='等待选择是否在本集群安装 Agent')
                return
            await self.update(agent=unavailable_agent_state())
        await self.update(check='cleanup', status='running', message='关闭初始化入口并回收临时安装权限')
        await self.start_finalizer()

    @staticmethod
    def row(state, sid):
        return next(row for row in state['services'] if row['id'] == sid)

    @staticmethod
    def is_web_config(obj):
        return obj['kind'] == 'ConfigMap' and obj['metadata']['name'] == 'nginx-config'

    def deployment(self, sid):
        name = next(name for service, _, name in SERVICES if service == sid)
        return next(obj for obj in self.objects if obj['kind'] == 'Deployment' and obj['metadata']['name'] == name)

    def prepare_objects(self):
        for obj in self.objects:
            obj['metadata'].setdefault('annotations', {})[OWNER] = self.installation_id
            if obj['kind'] in ('Deployment', 'CronJob'):
                template = obj['spec']['template'] if obj['kind'] == 'Deployment' else obj['spec']['jobTemplate']['spec']['template']
                template.setdefault('metadata', {}).setdefault('annotations', {})[OWNER] = self.installation_id
                for container in template['spec']['containers']:
                    container.setdefault('env', []).append({'name': 'KUBEDOOR_SETUP_ID', 'value': self.installation_id})

    async def preflight(self):
        await self.update(check='resources', status='running', message='检查资源归属与集群准入要求')
        for obj in self.objects:
            old = await self.k8s.get(obj)
            if old:
                self.assert_owned(old)
                desired = self.for_replace(obj, old)
                await self.k8s.request('PUT', resource_path(desired), body=desired, params={'dryRun': 'All'})
            else:
                await self.k8s.request('POST', resource_path(obj).rsplit('/', 1)[0], body=obj, params={'dryRun': 'All'})
            await self.update()
        await self.update(check='resources', status='success', message='资源归属与准入检查通过')

    def assert_owned(self, obj):
        if obj.get('metadata', {}).get('annotations', {}).get(OWNER) != self.installation_id:
            raise SetupError(f"发现不属于本次安装的 {obj['kind']} {obj['metadata']['name']}，已停止以保护现有部署", 409)

    @staticmethod
    def for_replace(obj, old):
        result = copy.deepcopy(obj)
        result['metadata']['resourceVersion'] = old['metadata']['resourceVersion']
        if obj['kind'] == 'Service':
            for key in ('clusterIP', 'clusterIPs', 'ipFamilies', 'ipFamilyPolicy', 'healthCheckNodePort'):
                if key in old['spec']:
                    result['spec'][key] = old['spec'][key]
            if result['spec'].get('type') in ('NodePort', 'LoadBalancer'):
                for port in result['spec']['ports']:
                    previous = next((p for p in old['spec']['ports'] if p.get('name') == port.get('name')), {})
                    if previous.get('nodePort'):
                        port['nodePort'] = previous['nodePort']
        return result

    async def apply_owned(self, obj):
        old = await self.k8s.get(obj)
        if old:
            self.assert_owned(old)
            return await self.k8s.replace(self.for_replace(obj, old))
        return await self.k8s.create(obj)

    async def deploy(self, sid):
        obj = self.deployment(sid)
        try:
            await self.update(service=sid, status='deploying', message='创建或核对部署资源')
            current = await self.k8s.get(obj)
            # Preserve already deployed healthy objects on retry when configuration did not change.
            wanted = obj['spec']['template']['metadata']['annotations']['checksum/config']
            existing = (current or {}).get('spec', {}).get('template', {}).get('metadata', {}).get('annotations', {})
            desired_images = [(c['name'], c['image']) for c in obj['spec']['template']['spec']['containers']]
            actual_images = [(c['name'], c['image']) for c in (current or {}).get('spec', {}).get('template', {}).get('spec', {}).get('containers', [])]
            if current is None or existing.get('checksum/config') != wanted or desired_images != actual_images:
                await self.apply_owned(obj)
            else:
                self.assert_owned(current)
            deadline = time.monotonic() + self.timeout
            while time.monotonic() < deadline:
                current = await self.k8s.get(obj)
                if workload_ready(current, obj):
                    break
                status, message = await self.diagnose(obj, current)
                await self.update(service=sid, status=status, message=message)
                await asyncio.sleep(self.poll_interval)
            else:
                raise SetupError('等待副本就绪超时：' + message, 504)
            deadline = time.monotonic() + self.health_timeout
            # 刚就绪时依赖可能还没连上（滚动更新时旧副本也可能还在响应），在 health_timeout 内重试；
            # 重试期间把上次没通过的原因显示出来，不用等到超时才知道卡在哪。
            # 控制服务先写通用配置再做健康检查：健康检查要用到时序库地址，重试时重新写一遍（幂等）
            action = '写入通用配置并验证服务接口和依赖连接' if sid == 'master' else '验证服务接口和依赖连接'
            last = ''
            while True:
                await self.update(service=sid, status='checking',
                                  message=f'副本已就绪，正在{action}' + (f'；上次未通过：{last}' if last else ''))
                try:
                    if sid == 'master':
                        await self.save_general_settings()
                    await self.service_health(sid)
                    break
                except SetupError as error:
                    if error.status == 422 or time.monotonic() >= deadline:
                        raise
                    last = error.message
                    await asyncio.sleep(self.poll_interval)
            await self.update(service=sid, status='ready', message='本次部署副本及健康检查均已通过')
        except SetupError as error:
            await self.update(service=sid, status='timeout' if error.status == 504 else 'failed', message=error.message,
                              details=await self.failure_details(sid, error))

    def image_of(self, sid):
        """本次部署期望的镜像；副本就绪时 workload_ready 已核对过模板镜像，实际运行的就是它。"""
        try:
            containers = self.deployment(sid)['spec']['template']['spec']['containers']
            return '、'.join(container['image'] for container in containers) or '（未知）'
        except (StopIteration, KeyError, TypeError):
            return '（未知）'

    async def failure_details(self, sid, error=None):
        """失败服务的详情（页面可展开）：Deployment、期望镜像、健康检查请求，以及各 Pod 的实际状态和运行镜像。

        只用于展示，任何读取失败都不影响安装结果。
        """
        try:
            obj = self.deployment(sid)
            lines = [f"Deployment：{self.namespace}/{obj['metadata']['name']}",
                     *(f"期望镜像：{container['image']}" for container in obj['spec']['template']['spec']['containers'])]
            selector = ','.join(k + '=' + v for k, v in obj['spec']['selector']['matchLabels'].items())
        except (StopIteration, KeyError, TypeError, AttributeError):
            return []
        if getattr(error, 'probe', ''):
            lines.append(f"{'写入通用配置' if error.probe.startswith('PUT ') else '健康检查'}：{error.probe}")
        # 连不上时按原因给的处理办法
        lines += [f'处理：{hint}' for hint in getattr(error, 'hints', ()) or ()]
        try:
            pods = await self.k8s.list('/api/v1/namespaces/' + quote(self.namespace, safe='') + '/pods', {'labelSelector': selector})
            lines += [pod_summary(pod) for pod in pods[:DETAIL_PODS]] or [f'Pod：没有找到（{selector}）']
            if len(pods) > DETAIL_PODS:
                lines.append(f'另有 {len(pods) - DETAIL_PODS} 个 Pod 未列出')
        except Exception:
            lines.append('Pod：读取 Pod 状态失败')
        return lines

    async def diagnose(self, obj, current):
        if not current:
            return 'deploying', '等待 Deployment 创建'
        selector = ','.join(k + '=' + v for k, v in obj['spec']['selector']['matchLabels'].items())
        pods = await self.k8s.list('/api/v1/namespaces/' + quote(self.namespace, safe='') + '/pods', {'labelSelector': selector})
        for pod in pods:
            if pod.get('metadata', {}).get('deletionTimestamp'):
                continue
            state = pod.get('status', {})
            for container in state.get('initContainerStatuses', []) + state.get('containerStatuses', []):
                waiting = container.get('state', {}).get('waiting', {}).get('reason', '')
                if waiting in ('ImagePullBackOff', 'ErrImagePull', 'InvalidImageName'):
                    return 'pulling', f'镜像拉取未成功（{waiting}），正在等待；请检查仓库连接及拉取凭据'
                if waiting in ('CrashLoopBackOff', 'CreateContainerConfigError', 'CreateContainerError'):
                    return 'starting', f'容器尚未正常启动（{waiting}）'
            if any(c.get('type') == 'PodScheduled' and c.get('status') == 'False' for c in state.get('conditions', [])):
                return 'waiting', 'Pod 等待调度，请检查节点资源、污点和调度约束'
        return 'starting', '等待本次部署的全部副本通过就绪探测'

    async def request(self, method, url, *, expected=(200,), **options):
        probe = f'{method} {url}'
        try:
            async with self.http.request(method, url, allow_redirects=False, **options) as response:
                if response.status not in expected:
                    # 带上对方给的原因（例如 master 登录接口的「用户名或口令错误」），只读一小段
                    reason = error_reason(await response.content.read(64 * 1024))
                    raise ServiceCheckError(f'服务连接或健康验证失败（{_with_reason(response.status, reason)}）',
                                            http_status=response.status, probe=f'{probe} → HTTP {response.status}',
                                            reason=reason)
                chunks, size = [], 0
                async for chunk in response.content.iter_chunked(65536):
                    size += len(chunk)
                    if size > 2 * 1024 * 1024:
                        raise SetupError('健康检查响应过大', 502)
                    chunks.append(chunk)
                raw = b''.join(chunks)
                if not raw:
                    return {}
                try:
                    return json.loads(raw)
                except ValueError:
                    return {'text': raw.decode(errors='replace')}
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            cause, hints = self.explain_connect_failure(error, self.http)
            raise ServiceCheckError(f'{cause}，请检查网络与服务状态', probe=f'{probe} → {cause}',
                                    cause=cause, hints=hints) from None

    @staticmethod
    def explain_connect_failure(error, session):
        """请求没拿到响应就失败时，按异常类型分出原因和处理办法；报错里的秒数用这个会话实际设的超时。"""
        timeout = getattr(session, 'timeout', None)
        return connect_failure(error, connect_timeout=getattr(timeout, 'connect', None),
                               total_timeout=getattr(timeout, 'total', None))

    def url(self, name, port=80):
        return f'http://{name}.{self.namespace}:{port}'

    def health_hint(self, sid, error):
        """把接口检查失败换成能照着处理的说明：哪个服务、哪个镜像、哪个接口、怎么处理。"""
        name = next((deployment for service, _, deployment in SERVICES if service == sid), sid)
        status = error.http_status
        if sid in HEALTH_ENDPOINTS:
            path = HEALTH_ENDPOINTS[sid][2]
            if status == 404:
                return (f'{name} 镜像 {self.image_of(sid)} 没有安装向导健康接口（{path} 返回 HTTP 404），'
                        '镜像版本过旧；请换用包含安装向导的新版镜像后重试')
            if status in (401, 403):
                return (f'{name} 健康接口拒绝了安装服务的内部令牌（HTTP {status}），'
                        '请确认 Secret kubedoor-ai-security 没有被手动修改后重试')
            if status == 503:
                return f'{name} 已启动，但{HEALTH_DEPENDS[sid]}连接检查失败（健康接口返回 HTTP 503），请查看 {name} 日志'
        if status:
            return f'{name} 健康检查未通过（{error.probe}），请查看 {name} 日志'
        # 连不上：说具体原因（证书、超时、连接被拒……），不重复整条请求；按原因给的办法在「查看详情」里
        return f'无法连接 {name}（{error.cause or "连接失败"}），请检查 Service、网络策略和 {name} 日志'

    async def service_health(self, sid):
        try:
            await self._service_health(sid)
        except ServiceCheckError as error:
            # 连不上的原因和处理办法（cause / hints）要带过去：状态行用原因，详情里列处理办法
            raise ServiceCheckError(self.health_hint(sid, error), http_status=error.http_status, probe=error.probe,
                                    cause=error.cause, hints=error.hints) from None

    async def _service_health(self, sid):
        headers = {'X-Kubedoor-Token': self.secrets['internal_token'], 'X-User-Name': 'kubedoor', 'X-User-Permission': 'admin'}
        if sid in HEALTH_ENDPOINTS:
            name, port, path = HEALTH_ENDPOINTS[sid]
            result = await self.request('GET', self.url(name, port) + path, headers=headers)
            if result.get('ok') is not True or result.get('installation_id') != self.installation_id:
                raise SetupError(f'{name} 健康接口没有确认本次安装（安装标识不一致），'
                                 f'请确认镜像 {self.image_of(sid)} 为包含安装向导的新版本', 502)
        elif sid == 'grafana':
            result = await self.request('GET', self.url('kubedoor-dash', 3000) + '/grafana/api/health')
            if result.get('database') != 'ok':
                raise SetupError('Grafana 数据库健康检查未通过', 502)
        elif sid == 'vmalert':
            await self.request('GET', self.url('vmalert', 8080) + '/health')
            data = await self.request('GET', self.url('vmalert', 8080) + '/api/v1/rules')
            if data.get('status') != 'success':
                raise SetupError('vmalert 规则加载检查失败', 502)
            rules = [rule for group in data.get('data', {}).get('groups', []) for rule in group.get('rules', [])]
            if not rules or any(rule.get('lastError') or rule.get('health') != 'ok' for rule in rules):
                raise SetupError('vmalert 规则尚未正常执行，请检查时序库类型、规则表达式与查询连接', 502)
        elif sid == 'alertmanager':
            await self.request('GET', self.url('alertmanager', 9093) + '/-/ready')
            await self.request('GET', self.url('alertmanager', 9093) + '/api/v2/status')
        elif sid == 'web':
            data = await self.request('GET', self.url('kubedoor-web') + '/setup-status.json')
            if data.get('installation_id') != self.installation_id:
                raise SetupError('Web 入口未返回本次安装标识', 502)
            await self.request('GET', self.url('kubedoor-web') + '/')

    def settings_scrub(self, text, values, limit=300):
        """去掉文字里的地址和其中的账号密码、令牌，再截短：写进安装状态的内容所有人都能读到。"""
        text = str(text or '')
        hidden = [self.secrets.get('internal_token', '')]
        for value in values.values():
            if isinstance(value, str) and '://' in value:
                password = url_credentials(value)[2]
                hidden += [value, password, quote(password, safe='')]
        for secret in sorted({item for item in hidden if item and len(item) >= 4}, key=len, reverse=True):
            text = text.replace(secret, '***')
        text = ' '.join(text.split())
        return text if len(text) <= limit else text[:limit - 1] + '…'

    async def save_general_settings(self):
        """以内置管理员身份（内部令牌 + X-User-Name: kubedoor）调用集群内 master 的 PUT /api/admin/general-settings，
        把第 3、4 步的时序库、访问地址、对象存储和发布默认的 Agent 镜像写进「系统管理 → 通用配置」。

        幂等：重试时重新写一遍。失败原因里不带地址、密码和令牌；配置被拒绝（HTTP 400 / 422）时不再重试。
        """
        values = general_settings_values(self.config, self.defaults)
        url = self.url('kubedoor-master') + GENERAL_SETTINGS_PATH
        probe = f'PUT {url}'
        headers = {'X-Kubedoor-Token': self.secrets['internal_token'], 'X-User-Name': 'kubedoor'}
        try:
            async with self.http.request('PUT', url, json={'values': values}, headers=headers,
                                         allow_redirects=False) as response:
                status = response.status
                raw = await response.content.read(256 * 1024)
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            # 带上具体原因（证书、超时、连接被拒……）
            cause, _ = self.explain_connect_failure(error, self.http)
            raise ServiceCheckError(f'无法连接 kubedoor-master 写入通用配置（{cause}），请检查服务状态和 kubedoor-master 日志',
                                    probe=f'{probe} → {cause}', cause=cause) from None
        try:
            data = json.loads(raw) if raw else {}
        except (ValueError, UnicodeError):
            data = {}
        data = data if isinstance(data, dict) else {}
        if status == 200 and data.get('success') is True:
            return
        reason = self.settings_scrub(data.get('message') or data.get('error') or '', values)
        probe = f'{probe} → HTTP {status}'
        if status == 404:
            raise ServiceCheckError(f'kubedoor-master 镜像 {self.image_of("master")} 没有通用配置接口'
                                    f'（{GENERAL_SETTINGS_PATH} 返回 HTTP 404），镜像版本过旧；请换用新版镜像后重试',
                                    http_status=status, probe=probe)
        if status in (401, 403):
            raise ServiceCheckError(f'kubedoor-master 拒绝了安装服务的内部令牌（HTTP {status}），'
                                    '请确认 Secret kubedoor-ai-security 没有被手动修改后重试', http_status=status, probe=probe)
        if status in (400, 422):
            raise ServiceCheckError(f'kubedoor-master 没有接受通用配置（HTTP {status}）：{reason or "没有给出原因"}；'
                                    '请回到第 3、4 步检查时序库和对象存储地址后重试', http_status=status, probe=probe, status=422)
        raise ServiceCheckError(f'kubedoor-master 暂时无法保存通用配置（HTTP {status}）'
                                + (f'：{reason}' if reason else '，请查看 kubedoor-master 日志'), http_status=status, probe=probe)

    async def verify_endpoints(self):
        base = self.config['public_url']
        # Confirm ownership of the external URL before sending administrator credentials.
        # 连不上时也说清是访问地址的问题、怎么换地址：以前这一步直接把「服务连接超时或证书验证失败」原样抛出
        try:
            marker = await self.request('GET', base + '/setup-status.json')
        except ServiceCheckError as error:
            raise endpoint_failure(base, error, step='确认访问地址', reached=False) from None
        if marker.get('installation_id') != self.installation_id:
            raise SetupError(f'填写的 KubeDoor 访问地址 {base} 没有指向本次安装，请换一个地址后重试，不用重装', 409,
                             details=[f'访问 {base}/setup-status.json 返回的安装标识不是本次安装的：这个地址的前面可能是别的服务、'
                                      '另一套 KubeDoor，或者代理 / 负载均衡还没有把后端指到本集群',
                                      *numbered(readdress_how_to())])
        admin = self.config['admin']
        # 每一步失败都说清楚是哪一步、对方给的原因，不再只有一句「服务连接或健康验证失败（HTTP 401）」。
        # 连不上（没有 HTTP 状态）的每一步都换成带访问地址和处理办法的说明：到这里访问地址已经确认过了，所以 reached=True
        def explained(error, step, message):
            if not error.http_status:
                return endpoint_failure(base, error, step=step, reached=True)
            return SetupError(self.scrub(message), 502)

        try:
            result = await self.request('POST', base + '/api/auth/login', json={
                'username': admin['username'], 'password': admin['password'], 'remember': False})
        except ServiceCheckError as error:
            raise explained(error, '管理员登录', login_failure(error)) from None
        if result.get('success') is not True:
            raise SetupError('管理员登录验证失败', 502)
        try:
            try:
                me = await self.request('GET', base + '/api/auth/me')
            except ServiceCheckError as error:
                raise explained(error, '确认登录状态', session_failure(error, base, '/api/auth/me')) from None
            if me.get('success') is not True:
                raise SetupError('管理员登录会话验证失败', 502)
            for uid in ('KubeDoor-Postgres', 'KubeDoor-Prometheus'):
                try:
                    check = await self.request('GET', base + '/grafana/api/datasources/uid/' + uid + '/health')
                except ServiceCheckError as error:
                    raise explained(error, '检查 Grafana 数据源', grafana_failure(uid, error, base)) from None
                if str(check.get('status', '')).lower() != 'ok':
                    reason = ' '.join(str(check.get('message') or '').split())[:200]
                    raise SetupError(self.scrub(f'Grafana 数据源 {uid} 连接验证失败' + (f'：{reason}' if reason else '')), 502)
            await self.save_notification(base)
        finally:
            try:
                await self.request('POST', base + '/api/auth/logout', expected=(200, 204), json={})
            except SetupError:
                pass    # 退出登录只是收尾：失败了也不能盖住上面真正的原因

    def notification_configured(self):
        return bool((self.config.get('notification') or {}).get('token'))

    async def save_notification(self, base):
        """第 4 步填了告警通知时，用刚登录的管理员会话保存为控制台「系统管理 → 消息通知」的全局配置。

        保存失败按对外入口检查失败处理；失败原因里不带 token。
        """
        if not self.notification_configured():
            return
        channel = self.config['notification']
        await self.update(check='endpoints', status='running', message='保存告警通知配置（系统管理 → 消息通知）')
        # 不带 clusters：控制服务沿用已保存的按集群配置，重试时不会清掉有人已在控制台配好的集群群
        body = {'default': {'type': channel['type'], 'token': channel['token'], 'at': channel.get('at') or ''}}
        try:
            # 400 / 401 / 403 / 409 / 422 / 429 / 503 是控制服务给出原因的拒绝，从返回内容取原因
            result = await self.request('PUT', base + '/api/admin/notification', json=body,
                                        expected=(200, 400, 401, 403, 409, 422, 429, 503))
        except ServiceCheckError as error:
            if error.http_status == 404:
                reason = (f'kubedoor-master 镜像 {self.image_of("master")} 没有消息通知接口（HTTP 404），镜像版本过旧；'
                          '请换用新版镜像后重试，或回到第 4 步清除告警通知')
                raise SetupError(f'保存告警通知配置失败：{reason}', 502) from None
            if error.http_status:
                raise SetupError(f'保存告警通知配置失败：控制服务返回 HTTP {error.http_status}，'
                                 '请查看 kubedoor-master 日志后重试', 502) from None
            # 前面几步都通了、只有这一步连不上：多半是对外入口在检查过程中变得不可用，处理办法和前面一样
            failed = endpoint_failure(base, error, step='保存告警通知配置', reached=True)
            raise failed from None
        if result.get('success') is not True:
            reason = str(result.get('message') or result.get('error') or '控制服务没有给出原因，请查看 kubedoor-master 日志').strip()
            raise SetupError(f'保存告警通知配置失败：{redact_token(reason, channel["token"])}；'
                             '可回到第 4 步修改告警通知后重试', 502)

    async def verify_metrics(self):
        """直接向第 3 步的远程写地址写一条安装检测指标，再用远程读地址查回来。

        各集群的 vmagent 也直连这个写地址：这里验证地址、账号和写入到查询的链路。
        用单独的会话，不带 KubeDoor 的登录 Cookie。
        """
        await self.update(check='write', status='running', message='向时序库远程写地址写入一条安装检测指标并查询确认')
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20, connect=8), trust_env=False) as session:
                timestamp = int(time.time() * 1000)
                await self.write_probe(session, timestamp)
                await self.wait_probe(session, timestamp)
        except SetupError as error:
            await self.update(check='write', status='error', message=error.message)
            raise
        await self.update(check='write', status='success', message='时序库写入及查询验证通过')

    async def write_probe(self, session, timestamp):
        _, write_url = metrics_endpoints(self.config['metrics'])
        target, user, password = url_credentials(write_url)
        try:
            async with session.post(target, data=probe_write(self.installation_id, timestamp),
                                    auth=basic_auth(user, password) if user else None,
                                    headers={'Content-Type': 'application/x-protobuf', 'Content-Encoding': 'snappy',
                                             'X-Prometheus-Remote-Write-Version': '0.1.0'},
                                    allow_redirects=False) as response:
                if response.status in (401, 403):
                    raise SetupError(f'时序库拒绝写入（HTTP {response.status}），请检查第 3 步远程写地址里的账号、密码和写入权限', 502)
                if response.status not in (200, 204):
                    raise SetupError(f'时序库写入验证失败（HTTP {response.status}），请检查第 3 步的远程写地址', 502)
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            # 原因里只有主机和端口（来自连接键），不带地址里的账号密码
            cause, _ = self.explain_connect_failure(error, session)
            raise SetupError(f'无法连接时序库远程写地址（{cause}），请检查集群到时序库的网络和证书', 502) from None

    async def wait_probe(self, session, timestamp):
        query_base, auth = metrics_query_base(self.config['metrics'])
        query = 'kubedoor_install_probe{installation_id="' + self.installation_id + '"}'
        deadline = time.monotonic() + self.health_timeout
        while True:
            try:
                # nocache=1：不等 VictoriaMetrics 默认隐藏的最近 30 秒，写入后几秒内就能查到
                data = await query_metrics(session, query_base, auth, query, {'nocache': '1'})
            except (aiohttp.ClientError, asyncio.TimeoutError) as error:
                # 原因里只有主机和端口（来自连接键），不带地址里的账号密码
                cause, _ = self.explain_connect_failure(error, session)
                raise SetupError(f'无法连接时序库远程读地址（{cause}），请检查集群到时序库的网络和证书', 502) from None
            if probe_visible(data, timestamp):
                return
            if time.monotonic() >= deadline:
                raise SetupError(await self.probe_diagnosis(session, query_base, auth, query, timestamp), 504)
            await self.update(check='write', status='running', message='已写入检测指标，等待查询可见')
            await asyncio.sleep(self.poll_interval)

    async def probe_diagnosis(self, session, base, auth, query, timestamp):
        """检测指标在等待时间内按当前时间查不到：分清是时间没同步、数据在库里但查不到，还是根本没进这个库。

        时序库的「现在」用 vector(time()) 问（带 nocache=1，VictoriaMetrics 不再往前挪 30 秒）。
        """
        try:
            data = await query_metrics(session, base, auth, 'vector(time())', {'nocache': '1'})
            skew = float(data['result'][0]['value'][1]) - time.time()
        except Exception:
            skew = None
        if skew is not None and abs(skew) > CLOCK_SKEW_LIMIT:
            return (f'检测指标已写入，但时序库服务器的时间比本集群{"快" if skew > 0 else "慢"}约 {abs(skew):.0f} 秒，'
                    '按时序库的当前时间查不到刚写入的数据。请先同步时序库服务器和 K8S 节点的时间（NTP）后重试；'
                    '时间不同步时各集群的监控数据也会错位，安装 Agent 时的指标验证同样通不过')
        try:
            data = await query_metrics(session, base, auth, query, {'time': f'{timestamp / 1000:.3f}', 'nocache': '1'})
            stored = probe_visible(data, timestamp)
        except Exception:
            stored = False
        if stored:
            return ('检测指标已经写进时序库，但按当前时间一直查不到：时序库的查询延迟可能设得较大'
                    '（例如 VictoriaMetrics 的 -search.latencyOffset），请检查时序库的查询参数后重试')
        return ('检测指标写入成功，但用远程读地址查不到它：请检查远程写地址和远程读地址是否指向同一个时序库'
                '（VictoriaMetrics 集群版的租户要一致；经过 vmauth 等代理时，写和读要路由到同一个存储），'
                '以及时序库或中间的 vmagent 有没有 relabel 规则丢掉了这条数据')

    def scrub(self, text):
        """报错文字里去掉各个密码（Grafana 等给的原因里可能带着地址）"""
        secrets = [(self.config.get('admin') or {}).get('password', ''), (self.config.get('postgres') or {}).get('password', '')]
        secrets += [url_credentials(url)[2] for url in metrics_endpoints(self.config.get('metrics') or {}) if url]
        for secret in secrets:
            if secret and len(secret) >= 4:
                text = text.replace(secret, '***').replace(quote(secret, safe=''), '***')
        return text

    async def fail(self, message):
        await self.update(phase='failed', error=message)

    async def start_finalizer(self):
        await start_finalizer(self.k8s, self.namespace, self.installation_id, self.update,
                              poll_interval=self.poll_interval)
