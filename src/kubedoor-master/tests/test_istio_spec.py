"""istio_route/spec.py 的纯逻辑测试:采集 → 下发无损、归一化、规则对齐对比、名称规范、状态与组矩阵。"""
import copy
import pathlib
import re
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from istio_route import spec as S  # noqa: E402


def route(prefix, port, name=None, rewrite=None, timeout='7s', **extra):
    entry = {}
    if name:
        entry['name'] = name
    entry['match'] = [{'uri': {'prefix': prefix}}]
    if rewrite:
        entry['rewrite'] = {'uri': rewrite}
    entry['route'] = [{'destination': {'host': f'svc{port}.ns.svc.cluster.local', 'port': {'number': port}}}]
    if timeout:
        entry['timeout'] = timeout
    entry.update(extra)
    return entry


DEFAULT = {
    'route': [{'destination': {'host': 'web.ns.svc.cluster.local', 'port': {'number': 80}},
               'headers': {'request': {'set': {'X-Forwarded-Proto': 'https'}}}}],
    'timeout': '30s',
}


def vs_spec(hosts=('a.example.com',), routes=None, default=DEFAULT, **extra):
    http = list(routes if routes is not None else [
        route('/user-service/', 6602, name='/user-service', rewrite='/'),
        route('/user-api/', 6001),
    ])
    if default:
        http.append(copy.deepcopy(default))
    spec = {'hosts': list(hosts), 'gateways': ['istio-system/internal'], 'http': http}
    spec.update(extra)
    return spec


# ---------------------------------------------------------------- 解析 / 渲染
def test_parse_splits_shared_parts_hosts_and_default_route():
    parsed = S.parse_spec(vs_spec())
    assert parsed['hosts'] == ['a.example.com']
    assert parsed['vs']['gateways'] == ['istio-system/internal']
    assert parsed['vs']['df_forward_type'] == 'route' and parsed['vs']['df_forward_timeout'] == '30s'
    assert parsed['vs']['df_extra'] is None and parsed['vs']['extra_spec'] is None
    assert [r['priority'] for r in parsed['routes']] == [10, 20]
    first, second = parsed['routes']
    assert first['name'] == '/user-service' and first['rewrite_rules'] == {'uri': '/'}
    assert second['name'] is None and second['rewrite_rules'] is None and second['extra'] is None


def test_round_trip_keeps_fields_that_are_not_modelled():
    """采集到的字段原样保存、原样渲染:下发组标准不会冲掉 retries、corsPolicy、redirect 这类配置。"""
    spec = vs_spec(
        routes=[
            route('/a/', 1, name='/a', rewrite='/', retries={'attempts': 3, 'perTryTimeout': '2s'}),
            {'match': [{'uri': {'exact': '/old'}}], 'redirect': {'uri': '/new'}},  # 没有 route / delegate
            {'route': [{'destination': {'host': 'mid'}}]},  # 中间没有 match 的规则保持原位
            route('/b/', 2, corsPolicy={'allowOrigins': [{'exact': '*'}]}),
        ],
        default={'redirect': {'uri': '/index'}, 'name': 'fallback'},
        exportTo=['.'],
        tcp=[{'route': [{'destination': {'host': 'db'}}]}],
    )
    parsed = S.parse_spec(spec)
    routes = parsed['routes']
    assert routes[0]['extra'] == {'retries': {'attempts': 3, 'perTryTimeout': '2s'}}
    assert routes[1]['forward_type'] is None and routes[1]['extra'] == {'redirect': {'uri': '/new'}}
    assert routes[2]['match_rules'] is None and routes[2]['forward_type'] == 'route'
    assert parsed['vs']['df_forward_type'] is None
    assert parsed['vs']['df_extra'] == {'redirect': {'uri': '/index'}, 'name': 'fallback'}
    assert parsed['vs']['extra_spec'] == {'exportTo': ['.'], 'tcp': spec['tcp']}

    rendered = S.render_spec(parsed['vs'], parsed['routes'], parsed['hosts'])
    assert S.spec_hash(rendered) == S.spec_hash(spec)
    assert S.canonical(rendered) == S.canonical(spec)


def test_round_trip_without_default_route():
    spec = vs_spec(default=None)
    parsed = S.parse_spec(spec)
    assert parsed['vs']['df_forward_type'] is None and S.render_default(parsed['vs']) is None
    assert S.spec_hash(S.render_spec(parsed['vs'], parsed['routes'], parsed['hosts'])) == S.spec_hash(spec)


def test_render_orders_routes_by_priority_and_puts_default_last():
    vs = {'gateways': ['g'], 'df_forward_type': 'route', 'df_forward_detail': [{'destination': {'host': 'd'}}],
          'df_forward_timeout': None, 'df_extra': None, 'extra_spec': None}
    routes = [
        {'id': 2, 'priority': 20, 'name': None, 'match_rules': [{'uri': {'prefix': '/b'}}],
         'forward_type': 'route', 'forward_detail': [{'destination': {'host': 'b'}}]},
        {'id': 1, 'priority': 10, 'name': None, 'match_rules': [{'uri': {'prefix': '/a'}}],
         'forward_type': 'delegate', 'forward_detail': {'name': 'a', 'namespace': 'x'}},
    ]
    spec = S.render_spec(vs, routes, ['h'])
    assert [e.get('match') for e in spec['http']] == [[{'uri': {'prefix': '/a'}}], [{'uri': {'prefix': '/b'}}], None]
    assert spec['http'][0] == {'match': [{'uri': {'prefix': '/a'}}], 'delegate': {'name': 'a', 'namespace': 'x'}}
    assert spec['http'][-1] == {'route': [{'destination': {'host': 'd'}}]}
    manifest = S.manifest('istio-system', 'demo', spec)
    assert manifest['apiVersion'] == 'networking.istio.io/v1beta1' and manifest['metadata']['name'] == 'demo'


def test_clean_live_drops_managed_fields_and_last_applied():
    live = {'apiVersion': 'networking.istio.io/v1', 'kind': 'VirtualService',
            'metadata': {'name': 'demo', 'namespace': 'istio-system', 'resourceVersion': '42',
                         'managedFields': [{'manager': 'kubectl-client-side-apply'}],
                         'annotations': {S.LAST_APPLIED_ANNOTATION: '{"spec":{}}', 'owner': 'ops'}},
            'spec': {'hosts': ['a.example.com']}}
    cleaned = S.clean_live(live)
    assert cleaned['metadata'] == {'name': 'demo', 'namespace': 'istio-system', 'resourceVersion': '42',
                                   'annotations': {'owner': 'ops'}}
    assert cleaned['spec'] == live['spec'] and 'managedFields' in live['metadata']  # 不改传入的对象
    # 只有 last-applied 一个注解:annotations 整个去掉
    live['metadata']['annotations'].pop('owner')
    assert 'annotations' not in S.clean_live(live)['metadata']
    assert S.clean_live({'kind': 'VirtualService'}) == {'kind': 'VirtualService'}


# ---------------------------------------------------------------- 规则的 headers(请求头 / 响应头修改)
HEADERS = {
    'request': {'set': {'X-Forwarded-Proto': 'https'}},
    'response': {'remove': ['x-frame-options'],
                 'set': {'content-security-policy': "frame-ancestors 'self' https://a.example.com"}},
}


def test_rule_headers_round_trip_through_extra():
    """规则级 headers 和多个 uri 条件、authority + uri、超时一起:采集 → 组标准 → 下发不丢,headers 在 extra 里。"""
    rules = [
        {'headers': copy.deepcopy(HEADERS),
         'match': [{'uri': {'prefix': '/h5/wecom/'}}, {'uri': {'prefix': '/bff/web'}}, {'uri': {'prefix': '/bff/auth'}}],
         'route': [{'destination': {'host': 'web-agent.infra.svc.cluster.local', 'port': {'number': 10000}}}],
         'timeout': '30s'},
        {'headers': copy.deepcopy(HEADERS),
         'match': [{'authority': {'exact': 'a.example.com'}, 'uri': {'prefix': '/api/proxy/web'}}],
         'route': [{'destination': {'host': 'agent.infra.svc.cluster.local', 'port': {'number': 10000}}}],
         'timeout': '30s'},
    ]
    spec = vs_spec(routes=rules)
    parsed = S.parse_spec(spec)
    first, second = parsed['routes']
    assert first['extra'] == {'headers': HEADERS} and first['timeout'] == '30s'
    assert second['match_rules'] == [{'uri': {'prefix': '/api/proxy/web'}, S.DOMAIN_KEY: True}]
    assert S.split_extra(first['extra']) == (HEADERS, None)
    second['domains'] = {'k': second['domain_lists']}
    rendered = S.render_spec(parsed['vs'], parsed['routes'], parsed['hosts'], 'k')
    assert S.canonical(rendered) == S.canonical(spec)


def test_clean_headers_normalizes_and_keeps_unknown_fields():
    assert S.clean_headers(None) is None
    assert S.clean_headers({}) is None
    assert S.clean_headers({'request': {'set': {}, 'remove': []}, 'response': None}) is None
    assert S.clean_headers(copy.deepcopy(HEADERS)) == HEADERS
    cleaned = S.clean_headers({
        'request': {'set': {' X-A ': 'a b', 'Host': 'new.example.com'}, 'add': {':authority': 'x', 'X-B': '100%%'},
                    'remove': ['x-c', 'X-C', ' x-d ']},
        'response': {'set': {'x-e': '%HOSTNAME%', 'x-f': 'prefix %REQ(x-id)% suffix'}, 'future': {'k': 1}},
        'other': True,
    })
    assert cleaned == {
        'request': {'set': {'X-A': 'a b', 'Host': 'new.example.com'}, 'add': {':authority': 'x', 'X-B': '100%%'},
                    'remove': ['x-c', 'x-d']},  # 删两次和删一次一样,去重不报错
        'response': {'set': {'x-e': '%HOSTNAME%', 'x-f': 'prefix %REQ(x-id)% suffix'}, 'future': {'k': 1}},
        'other': True,
    }


@pytest.mark.parametrize('headers,message', [
    ('x', 'headers 必须是对象'),
    ({'request': ['x']}, '请求头必须是对象'),
    ({'request': {'set': ['x']}}, '请求头 set 必须是「头名: 值」'),
    ({'response': {'remove': 'x'}}, '响应头 remove 必须是头名的列表'),
    ({'request': {'set': {' ': 'v'}}}, '请求头 set 里有空的头名'),
    ({'request': {'set': {'X A': 'v'}}}, '请求头 set 的 X A 只能用字母、数字'),
    ({'request': {'set': {':path': '/x'}}}, '请求头 set 的 :path 是冒号开头的伪头部'),
    ({'request': {'remove': ['Host']}}, '请求头 remove 的 Host 只能在请求头的 set / add 里修改'),
    ({'response': {'set': {':authority': 'x'}}}, '响应头 set 的 :authority 只能在请求头的 set / add 里修改'),
    ({'request': {'set': {'X-A': 1}}}, '请求头 set 的 X-A 的值必须是字符串'),
    ({'request': {'set': {'X-A': 'a\nb'}}}, '请求头 set 的 X-A 的值不能有换行等控制字符'),
    ({'response': {'add': {'X-A': '50%'}}}, '响应头 add 的 X-A 的值里有单独的 %'),
    ({'response': {'set': {'X-A': '%START_TIME%%'}}}, '的值里有单独的 %'),
    ({'response': {'set': {'X-A': 'a', 'x-a': 'b'}}}, '响应头 set 里 x-a 重复了'),
])
def test_clean_headers_rejects_what_istio_rejects(headers, message):
    with pytest.raises(ValueError, match=re.escape(message)):
        S.clean_headers(headers)


def test_header_value_issue():
    for value in ('', 'plain', '100%%', '%HOSTNAME%', 'a %REQ(x)% b %%', "frame-ancestors 'self'", 'tab\there'):
        assert S.header_value_issue(value) is None, value
    for value in ('abc%123', '%', '%START_TIME%%', 'a\rb', 'del\x7f'):
        assert S.header_value_issue(value), value


def test_split_and_merge_extra_keep_other_fields():
    retries = {'retries': {'attempts': 3}}
    assert S.split_extra(None) == (None, None)
    assert S.split_extra({'headers': HEADERS, **retries}) == (HEADERS, retries)
    assert S.split_extra({'headers': {}}) == (None, None)
    assert S.merge_extra(None, None) is None
    assert S.merge_extra(None, HEADERS) == {'headers': HEADERS}
    assert S.merge_extra({'headers': {'request': {}}, **retries}, HEADERS) == {**retries, 'headers': HEADERS}
    assert S.merge_extra({'headers': HEADERS, **retries}, None) == retries
    assert S.merge_extra({'headers': HEADERS}, None) is None


def test_hash_ignores_key_order_and_empty_values():
    a = {'hosts': ['x'], 'http': [{'match': [], 'route': [{'destination': {'host': 'd'}}], 'timeout': None}]}
    b = {'http': [{'route': [{'destination': {'host': 'd'}}]}], 'gateways': [], 'hosts': ['x']}
    assert S.spec_hash(a) == S.spec_hash(b)
    assert S.spec_hash({'hosts': ['x', 'y']}) != S.spec_hash({'hosts': ['y', 'x']})  # 顺序有意义


def test_shared_hash_ignores_hosts_only():
    assert S.shared_hash(vs_spec(hosts=['a'])) == S.shared_hash(vs_spec(hosts=['b', 'c']))
    assert S.shared_hash(vs_spec()) != S.shared_hash(vs_spec(default=None))


# ---------------------------------------------------------------- 名称规范
@pytest.mark.parametrize('name,rewrite,issue', [
    ('/a', {'uri': '/'}, None),
    (None, None, None),
    (None, {'uri': '/'}, '用了重写但没有名称'),
    ('/boss', None, '没用重写却设置了名称'),
])
def test_route_name_follows_rewrite(name, rewrite, issue):
    assert S.route_issue(name, rewrite) == issue


def test_lint_reports_position_and_label():
    http = [route('/a/', 1, name='/a', rewrite='/'), route('/boss/', 2, name='/boss'), route('/c/', 3, rewrite='/')]
    assert S.lint_http(http) == [
        '第 2 条规则(/boss)没用重写却设置了名称',
        '第 3 条规则(uri prefix /c/)用了重写但没有名称',
    ]


def test_describe_match():
    match = [{'uri': {'prefix': '/a/'}, 'headers': {'x-env': {'exact': 'gray'}}}, {'authority': {'exact': 'h'}}]
    assert S.describe_match(match) == 'uri prefix /a/ & header x-env exact gray | authority exact h'
    assert S.describe_match(None) == '无匹配条件'


# ---------------------------------------------------------------- 对比
def test_diff_aligns_rules_by_match_conditions():
    left = [route('/a/', 1), route('/b/', 2, name='/b', rewrite='/'), route('/c/', 3), route('/d/', 4)]
    right = [route('/a/', 1), route('/b/', 2, name='/b', rewrite='/', timeout='9s'), route('/x/', 9), route('/d/', 4)]
    rows = S.diff_http(left, right)
    ops = [(r['op'], r['label']) for r in rows]
    assert ops == [
        ('same', 'uri prefix /a/'),
        ('changed', '/b'),
        ('left_only', 'uri prefix /c/'),
        ('right_only', 'uri prefix /x/'),
        ('same', 'uri prefix /d/'),
    ]


def test_diff_marks_reordered_rules_as_moved():
    left = [route('/a/', 1), route('/b/', 2), route('/c/', 3)]
    right = [route('/c/', 3), route('/a/', 1), route('/b/', 2, timeout='1s')]
    rows = S.diff_http(left, right)
    assert len(rows) == 3
    moved = [r for r in rows if r['moved']]
    assert [r['label'] for r in moved] == ['uri prefix /c/'] and moved[0]['op'] == 'same'
    assert next(r for r in rows if r['label'] == 'uri prefix /b/')['op'] == 'changed'


def test_diff_specs_summary():
    left = vs_spec(hosts=['a', 'b'])
    right = vs_spec(hosts=['b', 'c'], routes=[route('/user-api/', 6001)], default=None)
    diff = S.diff_specs(left, right)
    assert not diff['same'] and not diff['shared_same']
    assert diff['hosts'] == {'same': False, 'left_only': ['a'], 'right_only': ['c']}
    assert diff['gateways']['same'] and not diff['default']['same'] and diff['default']['right'] is None
    assert diff['summary'] == {'left_only': 1, 'right_only': 0, 'changed': 0, 'domains': 0, 'moved': 0}
    same = S.diff_specs(left, vs_spec(hosts=['x']))
    assert same['shared_same'] and not same['same'] and same['summary']['left_only'] == 0


# ---------------------------------------------------------------- 状态 / 版本 / 组矩阵
def test_binding_status():
    rendered = vs_spec()
    changed = vs_spec(routes=[route('/a/', 1)])
    assert S.binding_status(rendered, None, None, collected=False) == S.UNKNOWN
    assert S.binding_status(rendered, None, None, collected=True) == S.MISSING
    assert S.binding_status(rendered, None, copy.deepcopy(rendered), True) == S.SYNCED
    # 集群里仍是上次下发的内容:组标准改了还没下发
    assert S.binding_status(rendered, S.spec_hash(changed), changed, True) == S.PENDING
    # 集群里不是上次下发的内容:被直接改过
    assert S.binding_status(rendered, S.spec_hash(rendered), changed, True) == S.DIFF
    assert S.binding_status(rendered, None, changed, True) == S.DIFF


def test_version_labels_rank_by_cluster_count():
    a, b = vs_spec(hosts=['1']), vs_spec(routes=[route('/a/', 1)])
    specs = {'beta-k': b, 'beta-p': a, 'prod-k': vs_spec(hosts=['2'])}
    labels, versions = S.version_labels(specs, ['beta-k', 'beta-p', 'prod-k', 'prod-p'])
    assert labels == {'beta-p': 'A', 'prod-k': 'A', 'beta-k': 'B'}
    assert [(v['label'], v['clusters']) for v in versions] == [('A', ['beta-p', 'prod-k']), ('B', ['beta-k'])]


def make_standard(spec, bindings, vs_id=1, namespace='istio-system', name='demo'):
    parsed = S.parse_spec(spec)
    return {'id': vs_id, 'namespace': namespace, 'name': name, **parsed['vs'], 'routes': parsed['routes'],
            'bindings': bindings, 'updated_at': None, 'updated_by': 'admin'}


CLUSTERS = [
    {'k8s_name': 'beta-k', 'env_type': 'test', 'collected_at': 'x'},
    {'k8s_name': 'beta-p', 'env_type': 'test', 'collected_at': 'x'},
    {'k8s_name': 'prod-a', 'env_type': 'prod', 'collected_at': 'x'},
    {'k8s_name': 'prod-b', 'env_type': 'prod', 'collected_at': None},
]


def test_matrix_unmanaged_rows_show_versions_and_coverage():
    snapshots = {
        ('beta-k', 'istio-system', 'only-test'): vs_spec(hosts=['t1']),
        ('beta-p', 'istio-system', 'only-test'): vs_spec(hosts=['t2'], routes=[route('/a/', 1)]),
        ('prod-a', 'istio-system', 'shared'): vs_spec(hosts=['p']),
        ('beta-k', 'istio-system', 'shared'): vs_spec(hosts=['t']),
    }
    rows = {r['name']: r for r in S.build_matrix(CLUSTERS, [], snapshots)}
    only_test = rows['only-test']
    assert only_test['vs_id'] is None and only_test['coverage'] == 'test_only'
    assert [v['label'] for v in only_test['versions']] == ['A', 'B']
    assert only_test['cells']['beta-k'] == {'in_cluster': True, 'version': 'A', 'bound': False,
                                           'hosts': ['t1'], 'status': S.UNMANAGED}
    assert only_test['cells']['prod-a']['status'] == S.NONE
    shared = rows['shared']
    assert shared['coverage'] == '' and len(shared['versions']) == 1 and shared['route_count'] == 2
    assert shared['has_default'] and shared['lint'] == []


def test_matrix_managed_row_statuses():
    standard_spec = vs_spec()
    pending_live = vs_spec(hosts=['p'], routes=[route('/a/', 1)])
    drifted_live = vs_spec(hosts=['k'], routes=[route('/z/', 9)])
    standard = make_standard(standard_spec, {
        'beta-k': {'hosts': ['a.example.com'], 'applied_hash': None, 'applied_at': None, 'applied_by': ''},
        'beta-p': {'hosts': ['p'], 'applied_hash': S.spec_hash(pending_live), 'applied_at': None, 'applied_by': ''},
        'prod-a': {'hosts': ['k'], 'applied_hash': S.spec_hash(vs_spec(hosts=['k'])), 'applied_at': None,
                   'applied_by': ''},
        'prod-b': {'hosts': ['q'], 'applied_hash': None, 'applied_at': None, 'applied_by': ''},
    })
    snapshots = {
        ('beta-k', 'istio-system', 'demo'): copy.deepcopy(standard_spec),
        ('beta-p', 'istio-system', 'demo'): pending_live,
        ('prod-a', 'istio-system', 'demo'): drifted_live,
    }
    row = S.build_matrix(CLUSTERS, [standard], snapshots)[0]
    assert row['vs_id'] == 1 and row['standard_version'] == 'A' and row['route_count'] == 2
    statuses = {k: c['status'] for k, c in row['cells'].items()}
    assert statuses == {'beta-k': S.SYNCED, 'beta-p': S.PENDING, 'prod-a': S.DIFF, 'prod-b': S.UNKNOWN}
    assert row['cells']['beta-p']['hosts'] == ['p'] and row['status_count'][S.SYNCED] == 1


def test_matrix_bound_and_unbound_cells():
    standard = make_standard(vs_spec(), {
        'beta-k': {'hosts': ['h'], 'applied_hash': None, 'applied_at': None, 'applied_by': ''},
    })
    snapshots = {('prod-a', 'istio-system', 'demo'): vs_spec(hosts=['x'])}
    row = S.build_matrix(CLUSTERS[:3], [standard], snapshots)[0]
    assert row['cells']['beta-k']['status'] == S.MISSING
    assert row['cells']['beta-p']['status'] == S.NONE
    assert row['cells']['prod-a']['status'] == S.UNBOUND and row['cells']['prod-a']['hosts'] == ['x']
    assert row['coverage'] == ''


# ---------------------------------------------------------------- 域名条件按集群
def host_rule(site=None, shared='svc.intra.example.com', service='svc', **extra):
    """按域名转发的规则:本集群专属域名(svc-<site>)+ 共用域名,各集群只差域名。"""
    match = []
    if site:
        match.append({'authority': {'exact': f'svc-{site}.intra.example.com'}})
    match.append({'authority': {'exact': shared}})
    entry = {'match': match, 'route': [{'destination': {'host': f'{service}.ns.svc.cluster.local'}}]}
    entry.update(extra)
    return entry


def site_spec(site, routes=None):
    hosts = [f'svc-{site}.intra.example.com', 'svc.intra.example.com', f'other-{site}.intra.example.com']
    http = routes if routes is not None else [host_rule(site), route('/api/', 1)]
    return {'hosts': hosts, 'gateways': ['istio-system/internal'], 'http': http}


# 线上测试集群里见过的几种写法:authority 和 headers.host 混用、多个域名都带同一个 uri、两组条件
MIXED = [{'headers': {'host': {'exact': 'svc-beta-p.example.com'}}}, {'authority': {'exact': 'svc-beta.example.com'}}]
SAME_URI = [{'headers': {'host': {'exact': f'f-{s}.example.com'}}, 'uri': {'prefix': '/passport'}} for s in 'abc'] + [
    {'authority': {'exact': f'f-{s}.example.com'}, 'uri': {'prefix': '/passport'}} for s in 'de']
TWO_BLOCKS = [{'headers': {'host': {'exact': 'passport.example.com'}}},
              {'headers': {'host': {'exact': 'api.example.com'}}, 'uri': {'prefix': '/passport'}},
              {'authority': {'exact': 'api-k.example.com'}, 'uri': {'prefix': '/passport'}}]


@pytest.mark.parametrize('match,blocks,sizes', [
    (MIXED, [{S.DOMAIN_KEY: True}], [2]),
    (SAME_URI, [{'uri': {'prefix': '/passport'}, S.DOMAIN_KEY: True}], [5]),
    (TWO_BLOCKS, [{S.DOMAIN_KEY: True}, {'uri': {'prefix': '/passport'}, S.DOMAIN_KEY: True}], [1, 2]),
])
def test_split_and_render_domain_conditions_round_trip(match, blocks, sizes):
    template, lists = S.split_match(match)
    assert template == blocks and [len(items) for items in lists] == sizes
    assert S.canonical(S.render_match(template, lists)) == S.canonical(match)
    assert lists[0][0]['field'] == 'host' and lists[0][0]['op'] == 'exact'


def test_domain_conditions_that_stay_literal():
    both = {'authority': {'exact': 'a'}, 'headers': {'host': {'exact': 'b'}}}
    two_ops = {'authority': {'exact': 'a', 'prefix': 'b'}}
    uri_only = {'uri': {'prefix': '/x'}}
    template, lists = S.split_match([uri_only, both, two_ops])
    assert template == [uri_only, both, two_ops] and lists == []
    # headers 里除了 host 还有别的 header:host 拆出去,其他 header 留在模板里
    template, lists = S.split_match([{'headers': {'host': {'exact': 'a'}, 'x-env': {'exact': 'gray'}}}])
    assert template == [{'headers': {'x-env': {'exact': 'gray'}}, S.DOMAIN_KEY: True}]
    assert S.render_match(template, lists) == [{'headers': {'x-env': {'exact': 'gray'}, 'host': {'exact': 'a'}}}]


def test_parse_keeps_template_and_cluster_domains():
    parsed = S.parse_spec(site_spec('p'))
    domain_route, plain_route = parsed['routes']
    assert domain_route['match_rules'] == [{S.DOMAIN_KEY: True}]
    assert [i['value'] for i in domain_route['domain_lists'][0]] == ['svc-p.intra.example.com', 'svc.intra.example.com']
    assert plain_route['match_rules'] == [{'uri': {'prefix': '/api/'}}] and plain_route['domain_lists'] == []


def make_domain_standard(clusters=('p', 'k'), bound=None):
    """以 p 的现状生成组标准,各集群的域名取各自的现状。"""
    parsed = S.parse_spec(site_spec('p'))
    routes = parsed['routes']
    for index, r in enumerate(routes):
        r['id'], r['domains'] = index + 1, {}
        for site in clusters:
            lists = S.parse_spec(site_spec(site))['routes'][index]['domain_lists']
            if lists:
                r['domains'][site] = lists
    bindings = {site: {'hosts': site_spec(site)['hosts'], 'applied_hash': None} for site in (bound or clusters)}
    return {'id': 1, 'namespace': 'istio-system', 'name': 'demo', **parsed['vs'], 'routes': routes,
            'bindings': bindings, 'updated_at': None, 'updated_by': ''}


def test_render_uses_each_clusters_own_domains():
    standard = make_domain_standard()
    for site in ('p', 'k'):
        rendered = S.standard_spec(standard, site_spec(site)['hosts'], site)
        assert S.spec_hash(rendered) == S.spec_hash(site_spec(site))
    shared = S.standard_spec(standard)
    assert shared['http'][0]['match'] == [{'authority': {'exact': S.DOMAIN_PLACEHOLDER}}]
    assert S.describe_match(shared['http'][0]['match']) == '域名按集群'
    assert S.describe_match(standard['routes'][0]['match_rules']) == '域名按集群'


def test_rule_digest_and_versions_ignore_domain_values():
    p, k = site_spec('p'), site_spec('k')
    assert S.spec_hash(p) != S.spec_hash(k) and S.shared_hash(p) != S.shared_hash(k)
    assert S.rule_digest(p) == S.rule_digest(k)
    assert S.rule_digest(p) == S.rule_digest(S.standard_spec(make_domain_standard()))
    # 规则真的不一样(转发目标不同)还是不同版本
    other = site_spec('k', routes=[host_rule('k', service='other'), route('/api/', 1)])
    labels, versions = S.version_labels({'p': p, 'k': k, 'x': other}, ['p', 'k', 'x'])
    assert labels == {'p': 'A', 'k': 'A', 'x': 'B'}


def test_missing_domains_make_cluster_incomplete():
    standard = make_domain_standard(clusters=('p',), bound=('p', 'k'))
    assert S.missing_domains(standard, 'p') == []
    assert S.missing_domains(standard, 'k') == ['第 1 条规则(域名按集群 → svc.ns)']
    status, _ = S.cluster_status(standard, standard['bindings']['k'], 'k', site_spec('k'), True)
    assert status == S.INCOMPLETE
    status, _ = S.cluster_status(standard, standard['bindings']['p'], 'p', site_spec('p'), True)
    assert status == S.SYNCED
    # 设置了但一个域名都没有:规则会变成匹配所有请求,同样不能下发
    standard['routes'][0]['domains']['k'] = [[]]
    assert S.missing_domains(standard, 'k') == ['第 1 条规则(域名按集群 → svc.ns)']


def test_bind_live_takes_hosts_and_domains_from_the_cluster():
    """纳入集群里已有的同名 VS:hosts 和规则里的域名取现状,现状记为「上次下发」;规则一样的一致,
    不一样的待下发,按域名转发的规则对不上的缺少域名。"""
    standard = make_domain_standard(clusters=('p',), bound=('p',))
    k = site_spec('k')
    binding, domains, status = S.bind_live(standard, 'k', k)
    assert binding == {'hosts': k['hosts'], 'applied_hash': S.spec_hash(k)} and status == S.SYNCED
    assert {i: [[d['value'] for d in block] for block in lists] for i, lists in domains.items()} == {
        1: [['svc-k.intra.example.com', 'svc.intra.example.com']]}
    assert S.live_domains(standard, 'k', k) == domains
    assert 'k' not in standard['bindings'] and 'k' not in standard['routes'][0]['domains']  # 不改传进来的组标准
    # 规则不一样(端口不同):纳入后待下发,下发时用组标准覆盖
    _, _, status = S.bind_live(standard, 'k', site_spec('k', routes=[host_rule('k'), route('/api/', 2)]))
    assert status == S.PENDING
    # 按域名转发的规则转发目标不同:对不上,域名留空,缺少域名
    other = site_spec('k', routes=[host_rule('k', service='other'), route('/api/', 1)])
    _, domains, status = S.bind_live(standard, 'k', other)
    assert domains == {} and status == S.INCOMPLETE


def test_diff_marks_rules_that_only_differ_in_domains():
    diff = S.diff_specs(site_spec('p'), site_spec('k'))
    assert not diff['shared_same'] and diff['rules_same']
    assert [r['op'] for r in diff['routes']] == ['domains', 'same']
    assert diff['summary']['domains'] == 1 and diff['summary']['changed'] == 0


def test_align_rules_with_identical_templates():
    """一个 VS 里多条「按域名转发到不同服务」的规则去掉域名后一模一样,新增一条不能把后面的都对错位。"""
    def rule(name, suffix=''):
        return {'match': [{'headers': {'host': {'exact': f'{name}{suffix}.example.com'}}}],
                'route': [{'destination': {'host': name}}]}

    left = [rule('a'), rule('b'), rule('c')]
    right = [rule('a'), rule('new'), rule('b'), rule('c')]
    assert [r['op'] for r in S.diff_http(left, right)] == ['same', 'right_only', 'same', 'same']
    # 两个集群各自的域名:按位置一一对上,标「只是域名不同」
    kunlun = [rule(name, '-k') for name in 'abc']
    assert [(r['op'], r['left_index'], r['right_index']) for r in S.diff_http(left, kunlun)] == [
        ('domains', 0, 0), ('domains', 1, 1), ('domains', 2, 2)]


def test_align_domain_only_rules_by_forward_target():
    """只有域名条件的几条规则去掉域名后一样:某个集群少一条时按转发目标对上,域名不能按位置套到别的规则上。"""
    def rule(service, port, *domains, field='authority'):
        match = [{'headers': {'host': {'exact': d}}} if field == 'host' else {'authority': {'exact': d}}
                 for d in domains]
        return {'match': match, 'route': [{'destination': {'host': f'{service}.ns.svc.cluster.local',
                                                           'port': {'number': port}}}]}

    prod = [rule('gateway', 10001, 'cap.example.com', field='host'), rule('job', 10089, 'job.example.com'),
            rule('nacos', 8848, 'nacos.example.com')]
    beta = [rule('gateway', 10001, 'cap-p.beta.example.com', 'cap.beta.example.com', field='host'),
            rule('nacos', 8848, 'nacos-alpha.example.com')]
    assert [(r['op'], r['left_index'], r['right_index']) for r in S.diff_http(prod, beta)] == [
        ('domains', 0, 0), ('left_only', 1, None), ('domains', 2, 1)]
    found = S.aligned_domains(prod, {'http': beta})
    assert {i: [d['value'] for d in lists[0]] for i, lists in found.items()} == {
        0: ['cap-p.beta.example.com', 'cap.beta.example.com'], 2: ['nacos-alpha.example.com']}
    # 转发目标不算权重、不分先后;端口不同、委托的下级 VS 不同都算不同目标
    weighted = {'route': [{'destination': {'host': 'v1'}, 'weight': 90}, {'destination': {'host': 'v2'}, 'weight': 10}]}
    swapped = {'route': [{'destination': {'host': 'v2'}, 'weight': 50}, {'destination': {'host': 'v1'}, 'weight': 50}]}
    assert S.forward_key(weighted) == S.forward_key(swapped)
    assert S.forward_key(prod[2]) != S.forward_key({**prod[2], 'route': [{'destination': {
        'host': 'nacos.ns.svc.cluster.local', 'port': {'number': 9848}}}]})
    assert S.forward_key({'delegate': {'name': 'a', 'namespace': 'ns'}}) != S.forward_key(
        {'delegate': {'name': 'b', 'namespace': 'ns'}})


def test_aligned_domains_takes_values_from_matching_rules():
    base = site_spec('p')['http']
    other = site_spec('k', routes=[route('/new/', 2), host_rule('k'), route('/api/', 1)])
    found = S.aligned_domains(base, other)
    assert list(found) == [0]
    assert [i['value'] for i in found[0][0]] == ['svc-k.intra.example.com', 'svc.intra.example.com']
    # 结构不同(多了一组条件)对不上,不取
    extra_block = {**host_rule('k'), 'match': host_rule('k')['match'] + [{'uri': {'exact': '/x'}}]}
    assert S.aligned_domains(base, site_spec('k', routes=[extra_block])) == {}
    assert S.aligned_domains(base, None) == {}


# ---------------------------------------------------------------- 从集群现状同步到组标准
NO_CHANGE = {'added': 0, 'replaced': 0, 'deleted': 0, 'moved': 0}


def test_sync_plan_replaces_adds_and_deletes_whole_rules():
    a, b, c, d, x = route('/a/', 1), route('/b/', 2), route('/c/', 3), route('/d/', 4), route('/x/', 9)
    # 只有现状有的按现状里的位置加入,两边都有的原位替换
    plan, counts = S.sync_plan([a, b, c], [a, route('/b/', 2, timeout='9s'), d, c], [(1, 1), (None, 2)])
    assert plan == [('keep', 0), ('take', 1), ('take', 2), ('keep', 2)]
    assert counts == {**NO_CHANGE, 'added': 1, 'replaced': 1}
    # 只有组标准有的选了就删掉;没选的不动
    assert S.sync_plan([a, x, c], [a, c], [(1, None)]) == ([('keep', 0), ('keep', 2)], {**NO_CHANGE, 'deleted': 1})
    assert S.sync_plan([a, x, c], [a, c], [])[0] == [('keep', 0), ('keep', 1), ('keep', 2)]
    # 两边一样的选了也不变
    assert S.sync_plan([a, b], [a, b], [(0, 0)]) == ([('keep', 0), ('keep', 1)], NO_CHANGE)


def test_sync_plan_moves_reordered_rules_to_live_position():
    a, b, c = route('/a/', 1), route('/b/', 2), route('/c/', 3)
    moved = [r for r in S.diff_http([a, b, c], [c, a, b]) if r['moved']]
    assert [(r['left_index'], r['right_index']) for r in moved] == [(2, 0)]
    assert S.sync_plan([a, b, c], [c, a, b], [(2, 0)]) == ([('take', 0), ('keep', 0), ('keep', 1)],
                                                         {**NO_CHANGE, 'moved': 1})
    assert S.sync_plan([a, b, c], [c, a, b], [])[0] == [('keep', 0), ('keep', 1), ('keep', 2)]
    # 顺序不同、内容也不同:替换并调整顺序
    plan, counts = S.sync_plan([a, b, c], [route('/c/', 3, timeout='1s'), a, b], [(2, 0)])
    assert plan == [('take', 0), ('keep', 0), ('keep', 1)] and counts == {**NO_CHANGE, 'replaced': 1, 'moved': 1}
    with pytest.raises(ValueError):  # 不是对齐出来的行(对比之后两边变了)
        S.sync_plan([a, b, c], [c, a, b], [(0, 0)])


def test_sync_standard_keeps_domains_of_other_clusters():
    """以 p 纳管的组标准,从 k 的现状同步:改了的规则 p 保持原来的域名,新加的规则 p 缺少域名。"""
    standard = make_domain_standard()
    live = site_spec('k', routes=[host_rule('k', timeout='3s'), host_rule('k', shared='new.intra.example.com', service='new'),
                                  route('/api/', 1, timeout='9s'), route('/r/', 5, rewrite='/')])
    live['gateways'] = ['istio-system/external']
    picks = [(0, 0), (None, 1), (1, 2), (None, 3)]
    vs, routes, summary = S.sync_standard(standard, None, 'k', live, {'p': site_spec('p'), 'k': live}, picks,
                                          gateways=True)
    assert [r['priority'] for r in routes] == [10, 20, 30, 40]
    assert [r['timeout'] for r in routes] == ['3s', None, '9s', '7s']

    def values(lists):
        return [[item['value'] for item in block] for block in lists]

    assert values(routes[0]['domains']['k']) == [['svc-k.intra.example.com', 'svc.intra.example.com']]
    assert values(routes[0]['domains']['p']) == [['svc-p.intra.example.com', 'svc.intra.example.com']]
    assert values(routes[1]['domains']['k']) == [['svc-k.intra.example.com', 'new.intra.example.com']]
    assert 'p' not in routes[1]['domains'] and routes[2]['domains'] == {}
    assert vs['gateways'] == ['istio-system/external'] and vs['df_forward_type'] == standard['df_forward_type']
    assert summary == {**NO_CHANGE, 'added': 2, 'replaced': 2, 'gateways': True, 'default': False, 'extra': False,
                       'lint': ['第 4 条规则(uri prefix /r/)用了重写但没有名称']}
    draft = {**standard, **vs, 'routes': routes}
    assert S.missing_domains(draft, 'p') == ['第 2 条规则(域名按集群 → new.ns)'] and S.missing_domains(draft, 'k') == []
    # 全部同步过来:组标准按 k 渲染就是 k 的现状
    assert S.spec_hash(S.standard_spec(draft, live['hosts'], 'k')) == S.spec_hash(live)
    # 组标准按 k 的域名显示时对齐结果不同:域名不同的那条规则两边对得上
    rows = S.diff_http(S.split_http(S.standard_spec(standard, None, 'k')['http'])[0], live['http'])
    assert [(r['op'], r['left_index'], r['right_index']) for r in rows][0] == ('changed', 0, 0)


def test_sync_standard_default_route_and_other_fields():
    parsed = S.parse_spec(vs_spec())
    standard = {'id': 1, **parsed['vs'], 'routes': [{**r, 'id': n + 1, 'domains': {}} for n, r in enumerate(parsed['routes'])],
                'bindings': {}}
    live = vs_spec(default=None, exportTo=['.'])
    vs, routes, summary = S.sync_standard(standard, None, 'k', live, {}, [], default=True, extra=True)
    assert vs['df_forward_type'] is None and vs['extra_spec'] == {'exportTo': ['.']} and len(routes) == 2
    assert S.spec_hash(S.standard_spec({**standard, **vs, 'routes': routes}, live['hosts'])) == S.spec_hash(live)
    assert summary['default'] and summary['extra'] and not summary['gateways']


def test_merge_adjacent_domain_blocks():
    template = [{S.DOMAIN_KEY: True}, {S.DOMAIN_KEY: True}, {'uri': {'prefix': '/x'}}, {S.DOMAIN_KEY: True}]
    item = {'field': 'authority', 'op': 'exact'}
    lists = {'p': [[{**item, 'value': 'a'}], [{**item, 'value': 'b'}], [{**item, 'value': 'c'}]]}
    merged, domains = S.merge_domain_blocks(template, lists)
    assert merged == [{S.DOMAIN_KEY: True}, {'uri': {'prefix': '/x'}}, {S.DOMAIN_KEY: True}]
    assert [[i['value'] for i in block] for block in domains['p']] == [['a', 'b'], ['c']]
    assert S.split_match(S.render_match(merged, domains['p']))[0] == merged


def test_lint_domains_requires_values_in_hosts():
    spec = {'hosts': ['a.example.com', '*.wild.example.com'],
            'http': [{'match': [{'authority': {'exact': 'a.example.com:8080'}},
                                {'headers': {'host': {'exact': 'x.wild.example.com'}}},
                                {'authority': {'exact': 'gone.example.com'}},
                                {'authority': {'prefix': 'anything'}}],
                      'route': [{'destination': {'host': 'a'}}]}]}
    issues = S.lint_domains(spec, 'beta-k:')
    assert len(issues) == 1 and issues[0].startswith('beta-k:第 1 条规则(')
    assert '域名 gone.example.com 不在 hosts 里' in issues[0]
    assert S.lint_domains(site_spec('p')) == []


def test_matrix_domain_only_difference_is_one_version():
    clusters = [{'k8s_name': 'p', 'env_type': 'prod', 'collected_at': 'x'},
                {'k8s_name': 'k', 'env_type': 'prod', 'collected_at': 'x'}]
    snapshots = {('p', 'istio-system', 'demo'): site_spec('p'), ('k', 'istio-system', 'demo'): site_spec('k')}
    row = S.build_matrix(clusters, [], snapshots)[0]
    assert len(row['versions']) == 1 and row['lint'] == []

    standard = make_domain_standard()
    row = S.build_matrix(clusters, [standard], snapshots)[0]
    assert {k: c['status'] for k, c in row['cells'].items()} == {'p': S.SYNCED, 'k': S.SYNCED}
    assert row['standard_version'] == 'A'
    standard['routes'][0]['domains'].pop('k')
    row = S.build_matrix(clusters, [standard], snapshots)[0]
    assert row['cells']['k']['status'] == S.INCOMPLETE


# ---------------------------------------------------------------- 域名冲突
def domain_rule(*domains, uri=None, service='gw', field='authority'):
    """按域名转发的规则;每个域名一个 match 条目,给了 uri 就每个条目都带上。"""
    match = []
    for value in domains:
        cond = {'headers': {'host': {'exact': value}}} if field == 'host' else {'authority': {'exact': value}}
        if uri:
            cond['uri'] = {'prefix': uri}
        match.append(cond)
    return {'match': match, 'route': [{'destination': {'host': f'{service}.ns.svc.cluster.local'}}]}


def match_rule(*match, service='gw'):
    return {'match': list(match), 'route': [{'destination': {'host': f'{service}.ns.svc.cluster.local'}}]}


def shadowed(http):
    """[(被挡住的规则序号, 域名, [挡住它的规则序号])],序号从 1 开始。"""
    return [(item['rule'] + 1, item['domain'], [i + 1 for i in item['by']])
            for item in S.shadowed_rules({'http': http})[1]]


def test_shadowed_rules_same_domain_without_other_conditions():
    """同一个域名的两条规则都没有别的条件:后面的被挡住、不会生效。authority 和 headers.host 是同一个东西;
    域名的值区分大小写(Envoy 按原值比较),不一样的不算。"""
    spec = {'hosts': ['api.example.com'], 'http': [
        domain_rule('api.example.com'),
        domain_rule('api.example.com', field='host', service='b'),
        domain_rule('API.example.com', service='c'),
        domain_rule('other.example.com', service='other'),
    ]}
    assert shadowed(spec['http']) == [(2, 'api.example.com', [1])]
    assert S.domain_issues(spec, {}, 'k', ('ns', 'a')) == [
        '域名 api.example.com:第 2 条(→ b.ns)被第 1 条(→ gw.ns)挡住,不会生效']


def test_shadowed_rules_by_path_is_normal():
    """同一个域名按路径分到几条规则、兜底放在最后,是正常写法,不报;兜底放在前面,后面按路径的都不会生效;
    条件一样的第二条也不会生效。一条规则里还有条目能命中(路径不同),这条规则就不算。"""
    by_path = [domain_rule('f.example.com', uri='/pay/', service='pay'),
               domain_rule('f.example.com', uri='/passport', service='passport'),
               domain_rule('f.example.com', service='gateway')]
    assert shadowed(by_path) == []
    assert shadowed([by_path[2], by_path[0], by_path[1]]) == [(2, 'f.example.com', [1]), (3, 'f.example.com', [1])]
    assert shadowed([by_path[0], by_path[1], by_path[1]]) == [(3, 'f.example.com', [2])]
    mixed = domain_rule('f.example.com', uri='/pay/')
    mixed['match'].append({'authority': {'exact': 'f.example.com'}, 'uri': {'prefix': '/refund/'}})
    assert shadowed([by_path[0], mixed]) == []


def test_shadowed_rules_wider_conditions_first():
    """前面的条件更宽也会挡住后面的:uri 前缀更短、条件更少、域名前缀更短,或者前面不按域名区分(对 hosts 里的
    域名都生效)。拿不准的(正则不一样、头部的值不同、只有后面不分大小写)不算。"""
    api = {'authority': {'exact': 'a.example.com'}, 'uri': {'prefix': '/api'}}
    v1 = {'authority': {'exact': 'a.example.com'}, 'uri': {'prefix': '/api/v1'}}
    assert shadowed([match_rule(api), match_rule(v1, service='v1')]) == [(2, 'a.example.com', [1])]
    assert shadowed([match_rule(v1, service='v1'), match_rule(api)]) == []  # 顺序对了
    exact = {'authority': {'exact': 'a.example.com'}, 'uri': {'exact': '/api/v1/x'}}
    assert shadowed([match_rule(api), match_rule(exact, service='x')]) == [(2, 'a.example.com', [1])]
    canary = {**api, 'headers': {'x-canary': {'exact': '1'}}}
    assert shadowed([match_rule(api), match_rule(canary, service='canary')]) == [(2, 'a.example.com', [1])]
    assert shadowed([match_rule(canary, service='canary'), match_rule(api)]) == []
    other = {**api, 'headers': {'x-canary': {'exact': '2'}}}
    assert shadowed([match_rule(canary, service='canary'), match_rule(other, service='b')]) == []
    # 正则只认一模一样的
    regex = {'authority': {'exact': 'a.example.com'}, 'uri': {'regex': '/api/.*'}}
    assert shadowed([match_rule(regex), match_rule(v1, service='v1')]) == []
    assert shadowed([match_rule(regex), match_rule(regex, service='b')]) == [(2, 'a.example.com', [1])]
    # ignoreUriCase:前面不分大小写能接住后面的;只有后面不分大小写时,大小写不同的请求前面接不住
    nocase = {**api, 'uri': {'prefix': '/API'}, 'ignoreUriCase': True}
    assert shadowed([match_rule(nocase), match_rule(v1, service='v1')]) == [(2, 'a.example.com', [1])]
    assert shadowed([match_rule(api), match_rule({**v1, 'ignoreUriCase': True}, service='v1')]) == []
    # 域名前缀更短
    assert shadowed([match_rule({'authority': {'prefix': 'a.'}}), match_rule(v1, service='v1')]) == [
        (2, 'a.example.com', [1])]
    # 前面不按域名区分的规则(只按路径的,中间没有 match 的)对 hosts 里的域名都生效
    assert shadowed([match_rule({'uri': {'prefix': '/api'}}), match_rule(v1, service='v1')]) == [
        (2, 'a.example.com', [1])]
    no_match = {'route': [{'destination': {'host': 'all.ns.svc.cluster.local'}}]}
    assert shadowed([no_match, match_rule(v1, service='v1'), DEFAULT]) == [(2, 'a.example.com', [1])]
    # 同时写了 authority 和 headers.host 的条目拿不准,不拿来挡后面的
    both = {'authority': {'exact': 'a.example.com'}, 'headers': {'host': {'exact': 'a.example.com'}}}
    assert shadowed([match_rule(both), match_rule(v1, service='v1')]) == []


def test_shadowed_rules_skip_placeholders_and_same_rule():
    """组标准共用部分里的域名是占位,不算;同一条规则里的条目之间不算。"""
    two = {'hosts': ['a.example.com'], 'http': [domain_rule('a.example.com'), domain_rule('a.example.com', service='b')]}
    assert shadowed(two['http']) == [(2, 'a.example.com', [1])]
    assert S.shadowed_rules(S.standard_spec(make_standard(two, {})))[1] == []
    one = domain_rule('a.example.com', 'a.example.com', uri='/x')
    one['match'].append({'authority': {'exact': 'a.example.com'}})
    assert shadowed([one, DEFAULT]) == []


def test_duplicate_hosts_only_with_the_same_gateway():
    """同一个集群里绑定同一个 gateway 的多个 VS 的 hosts 不能重复(不分大小写);gateway 不同的不算
    (网格内部 mesh 也是一个 gateway),不同集群的也不算。"""
    live = {
        ('k', 'istio-system', 'a'): {'hosts': ['x.example.com', 'y.example.com'], 'gateways': ['istio-system/internal']},
        ('k', 'istio-system', 'b'): {'hosts': ['X.example.com'], 'gateways': ['internal']},  # 省略了命名空间,同一个
        ('k', 'istio-system', 'c'): {'hosts': ['y.example.com'], 'gateways': ['istio-system/internal-1080']},
        ('k', 'mesh-ns', 'd'): {'hosts': ['y.example.com']},  # 没写 gateways:网格内部
        ('k', 'mesh-ns', 'e'): {'hosts': ['y.example.com'], 'gateways': ['mesh']},
        ('p', 'istio-system', 'f'): {'hosts': ['x.example.com'], 'gateways': ['istio-system/internal']},
    }
    a = ('istio-system', 'a')
    index = S.hosts_index(live)
    assert S.duplicate_hosts(index, 'k', a, ['x.example.com', 'y.example.com']) == {
        'x.example.com': [('istio-system', 'b')]}
    assert S.domain_issues(live[('k', *a)], index, 'k', a) == ['host x.example.com 也在 istio-system/b 里']
    assert S.duplicate_hosts(index, 'k', ('mesh-ns', 'd'), ['y.example.com']) == {'y.example.com': [('mesh-ns', 'e')]}
    assert S.duplicate_hosts(index, 'p', ('istio-system', 'f'), ['x.example.com']) == {}
    # 以要下发的为准:b 部署后 hosts 改成 z,a 的 x 就不重复了;c 改绑 internal,y 就重复了
    planned = {('k', 'istio-system', 'b'): {'hosts': ['z.example.com'], 'gateways': ['istio-system/internal']},
               ('k', 'istio-system', 'c'): {'hosts': ['y.example.com'], 'gateways': ['istio-system/internal']}}
    index = S.hosts_index(live, planned)
    assert S.duplicate_hosts(index, 'k', a, ['x.example.com', 'y.example.com']) == {
        'y.example.com': [('istio-system', 'c')]}


def test_apply_domain_issues_mark_what_this_apply_brings():
    """下发预览 / 下发前:这批都下发之后的域名冲突,集群里原来没有的标为这次下发带来的(同一批里一起加的、
    换绑到同一个 gateway 的也算),这样的不能下发;原来就有的只提示。被挡住的规则按「域名 + 匹配条件」认。"""
    live = {
        ('k', 'ns', 'a'): {'hosts': ['x.example.com', 'w.example.com'], 'gateways': ['ns/gw'],
                           'http': [domain_rule('d.example.com'), domain_rule('d.example.com', service='other')]},
        ('k', 'ns', 'b'): {'hosts': ['x.example.com'], 'gateways': ['ns/gw']},
        ('k', 'ns', 'c'): {'hosts': ['y.example.com'], 'gateways': ['ns/gw']},
        ('k', 'ns', 'g'): {'hosts': ['w.example.com'], 'gateways': ['ns/other-gw']},
    }
    a = {'hosts': ['x.example.com', 'y.example.com', 'z.example.com', 'w.example.com'], 'gateways': ['ns/gw'],
         'http': [domain_rule('d.example.com'), {**domain_rule('d.example.com', service='other'), 'timeout': '9s'},
                  domain_rule('e.example.com'), domain_rule('e.example.com', uri='/e', service='e')]}
    b = {'hosts': ['x.example.com', 'z.example.com'], 'gateways': ['ns/gw']}
    before = S.hosts_index(live)
    after = S.hosts_index(live, {('k', 'ns', 'a'): a, ('k', 'ns', 'b'): b})
    issues = S.apply_domain_issues(a, live[('k', 'ns', 'a')], after, before, 'k', ('ns', 'a'))
    assert [(i['text'], i['new']) for i in issues] == [
        ('host x.example.com 也在 ns/b 里', False),
        ('host y.example.com 也在 ns/c 里', True),
        ('host z.example.com 也在 ns/b 里', True),
        ('域名 d.example.com:第 2 条(→ other.ns)被第 1 条(→ gw.ns)挡住,不会生效', False),  # 原来就有,只改了超时
        ('域名 e.example.com:第 4 条(→ e.ns)被第 3 条(→ gw.ns)挡住,不会生效', True)]
    g = {'hosts': ['w.example.com'], 'gateways': ['ns/gw']}
    after = S.hosts_index(live, {('k', 'ns', 'g'): g})
    assert S.apply_domain_issues(g, live[('k', 'ns', 'g')], after, before, 'k', ('ns', 'g')) == [
        {'text': 'host w.example.com 也在 ns/a 里', 'new': True}]
    # 集群里还没有这个 VS:都是这次带来的
    fresh = {'hosts': ['x.example.com'], 'gateways': ['ns/gw']}
    after = S.hosts_index(live, {('k', 'ns', 'n'): fresh})
    assert S.apply_domain_issues(fresh, None, after, before, 'k', ('ns', 'n')) == [
        {'text': 'host x.example.com 也在 ns/a、ns/b 里', 'new': True}]


def test_matrix_domain_issues_use_planned_hosts_and_other_vs():
    """矩阵:部署了的按组标准要下发的 hosts 和规则查,集群里不在本组的 VS 也算;未纳管的按现状查;
    各集群一样的提示合成一条。"""
    clusters = [{'k8s_name': 'k', 'env_type': 'test', 'collected_at': 'x'},
                {'k8s_name': 'p', 'env_type': 'prod', 'collected_at': 'x'}]
    standard = make_standard(vs_spec(hosts=['old.example.com']), {
        'k': {'hosts': ['dup.example.com'], 'applied_hash': None, 'applied_at': None, 'applied_by': ''}})
    unmanaged = {'hosts': ['u.example.com'], 'gateways': ['istio-system/internal'],
                 'http': [domain_rule('u.example.com'), domain_rule('u.example.com', service='b')]}
    snapshots = {('k', 'istio-system', 'demo'): vs_spec(hosts=['old.example.com']),
                 ('k', 'istio-system', 'u'): unmanaged, ('p', 'istio-system', 'u'): unmanaged,
                 ('k', 'other-ns', 'theirs'): vs_spec(hosts=['dup.example.com', 'old.example.com'])}  # 别的组的
    shown = {k: v for k, v in snapshots.items() if k[2] != 'theirs'}
    hosts = S.hosts_index(snapshots, S.planned_hosts([standard]))
    rows = {r['name']: r for r in S.build_matrix(clusters, [standard], shown, hosts)}
    assert set(rows) == {'demo', 'u'}
    assert rows['demo']['domain_issues'] == ['k:host dup.example.com 也在 other-ns/theirs 里']
    assert rows['u']['domain_issues'] == ['k、p:域名 u.example.com:第 2 条(→ b.ns)被第 1 条(→ gw.ns)挡住,不会生效']
    # 没给 hosts:只查规则
    assert S.build_matrix(clusters, [standard], shown)[0]['domain_issues'] == []
    assert S.by_cluster([('k', 'a'), ('p', 'b'), ('p', 'a'), ('p', 'a')]) == ['k、p:a', 'p:b']


# ---------------------------------------------------------------- 矩阵搜索
def test_search_lines_flatten_fields_with_paths():
    spec = vs_spec(
        routes=[route('/a/', 8080, name='/a', rewrite='/', retries={'attempts': 3, 'perTryTimeout': '2s'})],
        exportTo=['.'],
        tcp=[{'match': [{'port': 3306}], 'route': [{'destination': {'host': 'db'}}]}],
    )
    assert S.search_lines([spec]) == [
        'gateways: istio-system/internal',
        'name: /a',
        'match.uri.prefix: /a/',
        'rewrite.uri: /',
        'route.destination.host: svc8080.ns.svc.cluster.local',
        'route.destination.port.number: 8080',
        'timeout: 7s',
        'retries.attempts: 3',
        'retries.perTryTimeout: 2s',
        'route.destination.host: web.ns.svc.cluster.local',
        'route.destination.port.number: 80',
        'route.headers.request.set.X-Forwarded-Proto: https',
        'timeout: 30s',
        'exportTo: .',
        'tcp.match.port: 3306',
        'tcp.route.destination.host: db',
    ]


def test_search_lines_dedup_and_value_forms():
    long_body = 'x' * (S.SEARCH_VALUE_MAX + 50)
    spec = {'hosts': ['only-in-hosts.example.com'], 'http': [
        {'match': [{'uri': {'exact': '/x'}, 'ignoreUriCase': True}], 'timeout': '7s',
         'directResponse': {'status': 200, 'body': {'string': long_body}}},
        {'match': [{'uri': {'regex': '/a\n  /b'}}], 'timeout': '7s', 'fault': None},
    ]}
    lines = S.search_lines([spec, copy.deepcopy(spec), None])
    assert lines == [
        'match.uri.exact: /x',
        'match.ignoreUriCase: true',
        'timeout: 7s',
        'directResponse.status: 200',
        f"directResponse.body.string: {'x' * S.SEARCH_VALUE_MAX}…",
        'match.uri.regex: /a /b',
    ]
    assert not any('only-in-hosts' in line for line in lines)


def test_matrix_search_lines_cover_standard_and_live_of_visible_clusters():
    clusters = [{'k8s_name': 'p', 'env_type': 'prod', 'collected_at': 'x'},
                {'k8s_name': 'k', 'env_type': 'prod', 'collected_at': 'x'}]
    drifted = site_spec('k', routes=[host_rule('k', timeout='9s'), route('/api/', 1)])
    snapshots = {('p', 'istio-system', 'demo'): site_spec('p'), ('k', 'istio-system', 'demo'): drifted}
    row = S.build_matrix(clusters, [make_domain_standard()], snapshots)[0]
    lines = row['search_lines']
    # 组标准按各集群展开的域名、集群现状里组标准没有的内容都在;域名占位、hosts 不在
    assert {'match.authority.exact: svc-p.intra.example.com', 'match.authority.exact: svc-k.intra.example.com',
            'match.uri.prefix: /api/', 'route.destination.port.number: 1', 'timeout: 9s'} <= set(lines)
    assert not any(S.DOMAIN_PLACEHOLDER in line or 'other-p' in line for line in lines)
    assert len(lines) == len(set(lines))

    # 只能看到 p:k 的域名和 k 的现状都不出现
    row = S.build_matrix(clusters[:1], [make_domain_standard()], {('p', 'istio-system', 'demo'): site_spec('p')})[0]
    assert not any('svc-k' in line or '9s' in line for line in row['search_lines'])
    assert 'match.authority.exact: svc-p.intra.example.com' in row['search_lines']

    # 未纳管:各集群现状的内容都在
    row = S.build_matrix(clusters, [], snapshots)[0]
    assert {'match.authority.exact: svc-k.intra.example.com', 'timeout: 9s'} <= set(row['search_lines'])


# ---------------------------------------------------------------- 组的 VS 范围与冲突
def glob(pattern):
    return {'type': 'glob', 'pattern': pattern}


def regex(pattern):
    return {'type': 'regex', 'pattern': pattern}


@pytest.mark.parametrize('item,namespace,name,matched', [
    (glob('b2c-*'), 'istio-system', 'b2c-int', True),
    (glob('b2c-*'), 'istio-system', 'b2c.courier-int', False),  # . 是普通字符
    (glob('b2c?courier-int'), 'istio-system', 'b2c.courier-int', True),
    (glob('b2c'), 'istio-system', 'b2c-int', False),  # 全匹配
    (glob('istio-system/*-ext'), 'istio-system', 'cis-ext', True),  # 有 / 时匹配「命名空间/名称」
    (glob('istio-system/*-ext'), 'other', 'cis-ext', False),
    (regex('b2c[-.].*'), 'istio-system', 'b2c.job-int', True),
    (regex('b2c'), 'istio-system', 'b2c-int', False),  # 正则也是全匹配
    (regex('.*-(ext|int)'), 'istio-system', 'infra-int', True),
])
def test_pattern_matching(item, namespace, name, matched):
    assert S.pattern_matches(item, S.compile_pattern(item), namespace, name) is matched


def test_scope_order_overrides_then_ignore_then_include():
    scope = S.VSScope(include=[glob('b2c-*'), regex('infra.*')], ignore=[glob('*-ext')],
                      overrides={('istio-system', 'b2c-old'): 'ignore', ('istio-system', 'kmw-int'): 'include'})
    ns = 'istio-system'
    assert scope.classify(ns, 'b2c-int') == {'visible': True, 'reason': S.SCOPE_RULE, 'pattern': 'b2c-*'}
    assert scope.classify(ns, 'b2c-ext') == {'visible': False, 'reason': S.SCOPE_IGNORE_RULE, 'pattern': '*-ext'}
    assert scope.classify(ns, 'cis-int') == {'visible': False, 'reason': S.SCOPE_NOT_INCLUDED, 'pattern': None}
    assert scope.classify(ns, 'b2c-old')['reason'] == S.SCOPE_MANUAL
    assert scope.classify(ns, 'kmw-int') == {'visible': True, 'reason': S.SCOPE_INCLUDED, 'pattern': None}
    assert scope.rule(ns, 'kmw-int')['reason'] == S.SCOPE_NOT_INCLUDED  # rule 不看手动决定
    everything = S.VSScope()  # 包含规则为空 = 全部
    assert everything.visible(ns, 'anything') and everything.classify(ns, 'x')['pattern'] is None
    with pytest.raises(re.error):
        S.VSScope(include=[regex('a(b')])


def test_find_conflicts_only_with_groups_sharing_clusters():
    present = {'beta': {('ns', 'a'), ('ns', 'b'), ('ns', 'x')}, 'prod-b': {('ns', 'b')}, 'other': {('ns', 'a')}}
    others = [
        {'id': 2, 'name': 'B', 'clusters': ['beta', 'prod-b'], 'scope': S.VSScope(include=[glob('b'), glob('x')]),
         'standards': set()},
        {'id': 3, 'name': 'C', 'clusters': ['other'], 'scope': S.VSScope(), 'standards': {('ns', 'a')}},  # 不共用集群
        {'id': 4, 'name': 'D', 'clusters': ['beta'], 'scope': S.VSScope(overrides={('ns', 'x'): 'ignore'}),
         'standards': set()},
        {'id': 1, 'name': 'self', 'clusters': ['beta'], 'scope': S.VSScope(), 'standards': set()},  # 本组跳过
    ]
    conflicts = S.find_conflicts(1, ['beta', 'prod-a'], [('ns', 'a'), ('ns', 'x'), ('ns', 'only-mine')], others,
                                 present)
    assert conflicts == {
        ('ns', 'a'): [{'group_id': 4, 'group': 'D', 'clusters': ['beta']}],
        ('ns', 'x'): [{'group_id': 2, 'group': 'B', 'clusters': ['beta']}],
    }
    # 其他组只有组标准(还没部署)也算
    others[0]['standards'] = {('ns', 'only-mine')}
    others[0]['scope'] = S.VSScope()
    assert S.find_conflicts(1, ['beta'], [('ns', 'only-mine')], others[:1], present)[('ns', 'only-mine')][0]['group'] == 'B'


# ---------------------------------------------------------------- 集群变量
VARS = {'beta-k': {'origins': 'https://t.example.com https://d.example.com', 'env': 'beta'},
        'prod-a': {'origins': 'https://m.example.com', 'env': 'prod'}}


def csp_rule(origins='${origins}', env='${env}', timeout='30s'):
    """规则上的 CSP 和转发目标上的请求头都按集群不同;默认写法是组标准里的 ${名称}。"""
    return {'headers': {'response': {'remove': ['x-frame-options'],
                                      'set': {'content-security-policy': f"frame-ancestors 'self' {origins}"}}},
            'match': [{'uri': {'prefix': '/h5/'}}],
            'route': [{'destination': {'host': 'agent.infra.svc.cluster.local', 'port': {'number': 10000}},
                       'headers': {'request': {'set': {'X-Env': env}}}}],
            'timeout': timeout}


def var_default(env='${env}'):
    return {'route': [{'destination': {'host': 'web.ns.svc.cluster.local', 'port': {'number': 80}},
                       'headers': {'request': {'set': {'X-Env': env}}}}]}


def var_live(site, **kw):
    """组标准代入 site 的变量后的样子(集群现状)。"""
    values = VARS[site]
    rules = [csp_rule(values['origins'], values['env'], **kw), route('/${raw}/', 1)]
    return vs_spec(hosts=[f'{site}.example.com'], routes=rules, default=var_default(values['env']))


def var_standard():
    spec = vs_spec(routes=[csp_rule(), route('/${raw}/', 1)], default=var_default())
    bindings = {site: {'hosts': [f'{site}.example.com'], 'applied_hash': None, 'applied_at': None,
                       'applied_by': ''} for site in ('beta-k', 'beta-p', 'prod-a')}
    return {**make_standard(spec, bindings), 'variables': copy.deepcopy(VARS)}


def test_render_substitutes_each_clusters_variables():
    standard = var_standard()
    shared = S.standard_spec(standard)
    # 只认 Header 修改的值(规则上的、转发目标上的,默认路由也算);uri 里的 ${raw} 原样不动
    assert S.spec_var_refs(shared) == ['origins', 'env']
    csp = shared['http'][0]['headers']['response']['set']['content-security-policy']
    assert csp == "frame-ancestors 'self' ${origins}"
    for site in ('beta-k', 'prod-a'):
        rendered = S.standard_spec(standard, [f'{site}.example.com'], site)
        assert S.canonical(rendered) == S.canonical(var_live(site))
        assert S.missing_vars(standard, site) == []
    assert S.missing_vars(standard, 'beta-p') == ['origins', 'env']
    standard['variables']['beta-p'] = {'env': 'beta'}
    assert S.missing_vars(standard, 'beta-p') == ['origins']
    # 渲染不改组标准本身
    assert standard['routes'][0]['extra']['headers']['response']['set']['content-security-policy'] == csp


def test_status_and_versions_with_variables():
    standard = var_standard()
    standard['bindings']['beta-k']['applied_hash'] = S.spec_hash(var_live('beta-k'))
    snapshots = {('beta-k', 'istio-system', 'demo'): var_live('beta-k'),
                 ('prod-a', 'istio-system', 'demo'): var_live('prod-a'),
                 ('beta-p', 'istio-system', 'demo'): var_live('beta-k')}
    row = S.build_matrix(CLUSTERS[:3], [standard], snapshots)[0]
    assert {k: c['status'] for k, c in row['cells'].items()} == {
        'beta-k': S.SYNCED, 'beta-p': S.NOVARS, 'prod-a': S.SYNCED}
    # 只是变量值不同的算同一个版本,和组标准一样(beta-p 没有变量,按 beta-k 的值配的,和组标准对不上)
    assert [v['clusters'] for v in row['versions']] == [['beta-k', 'prod-a'], ['beta-p']]
    assert row['standard_version'] == 'A' and row['var_refs'] == ['origins', 'env']
    assert "headers.response.set.content-security-policy: frame-ancestors 'self' ${origins}" in row['search_lines']
    # 集群里的值被人改过:不再是同一个版本
    changed = var_live('prod-a')
    changed['http'][0]['route'][0]['headers']['request']['set']['X-Env'] = 'x'
    snapshots[('prod-a', 'istio-system', 'demo')] = changed
    row = S.build_matrix(CLUSTERS[:3], [standard], snapshots)[0]
    assert [v['clusters'] for v in row['versions']] == [['beta-k'], ['beta-p'], ['prod-a']]
    assert row['cells']['prod-a']['status'] == S.DIFF
    status, _ = S.cluster_status(standard, standard['bindings']['beta-p'], 'beta-p', None, True)
    assert status == S.NOVARS


@pytest.mark.parametrize('value,message', [
    ('x', '集群 k 的变量必须是「名称: 值」'),
    ({'1a': 'v'}, '集群 k 的变量名 1a 只能用字母、数字和下划线'),
    ({'a-b': 'v'}, '变量名 a-b 只能用字母'),
    ({'a': 1}, '集群 k 的变量 a 的值必须是字符串'),
    ({'a': 'x ${b}'}, '集群 k 的变量 a 的值里不能再引用变量'),
    ({'a': '50%'}, '集群 k 的变量 a 的值里有单独的 %'),
    ({'a': 'x\ny'}, '集群 k 的变量 a 的值不能有换行等控制字符'),
    ({'a': 'x' * (S.VAR_VALUE_MAX + 1)}, '值太长'),
])
def test_clean_variables_rejects(value, message):
    with pytest.raises(ValueError, match=re.escape(message)):
        S.clean_variables(value, 'k')


def test_clean_variables_trims_and_drops_empty():
    assert S.clean_variables(None) == {}
    assert S.clean_variables({' a ': ' v ', 'b': '  ', '_c1': '100%%'}) == {'a': 'v', '_c1': '100%%'}


def test_header_value_variable_syntax():
    for value in ('${a}', "frame-ancestors 'self' ${origins}", '${a}${b_2}', '$ {a}', '$a'):
        assert S.header_value_issue(value) is None, value
    for value in ('${a-b}', '${1a}', 'x ${', '${}'):
        assert '${名称}' in S.header_value_issue(value), value
    with pytest.raises(ValueError, match='变量要写成'):
        S.clean_headers({'response': {'set': {'x': '${a.b}'}}})


def test_sync_and_reset_keep_variables():
    """从集群现状更新组标准:值正好等于代入该集群变量后的值的保留 ${名称},被人改过的用现状里的值。"""
    standard = var_standard()
    live = var_live('beta-k', timeout='60s')
    live['http'][-1]['timeout'] = '9s'  # 默认路由也改一下
    for render_k8s in ('beta-k', None):  # 对比时组标准一侧按集群显示,或者显示 ${名称}
        vs, routes, summary = S.sync_standard(standard, render_k8s, 'beta-k', live, {}, [(0, 0)], default=True)
        assert routes[0]['timeout'] == '60s' and summary['replaced'] == 1
        assert routes[0]['extra']['headers'] == standard['routes'][0]['extra']['headers']
        assert routes[0]['forward_detail'][0]['headers'] == {'request': {'set': {'X-Env': '${env}'}}}
        assert vs['df_forward_detail'][0]['headers'] == {'request': {'set': {'X-Env': '${env}'}}}
        assert vs['df_forward_timeout'] == '9s'
    # 以集群现状更新组标准(整份)同样保留;集群里被人改过的值不保留
    live['http'][0]['headers']['response']['set']['content-security-policy'] = "frame-ancestors 'self'"
    parsed = S.parse_spec(S.keep_variables(standard, 'beta-k', live))
    assert parsed['routes'][0]['extra']['headers']['response']['set']['content-security-policy'] == \
        "frame-ancestors 'self'"
    assert parsed['routes'][0]['forward_detail'][0]['headers']['request']['set']['X-Env'] == '${env}'
    assert live['http'][0]['route'][0]['headers']['request']['set']['X-Env'] == 'beta'  # 不改传入的
    # 组标准没用变量:原样返回
    plain = make_standard(vs_spec(), {})
    assert S.keep_variables(plain, 'beta-k', vs_spec()) == vs_spec()
