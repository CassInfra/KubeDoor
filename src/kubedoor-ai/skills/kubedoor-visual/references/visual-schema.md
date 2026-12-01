# kubedoor-visual JSON

一个 ```kubedoor-visual fence 里只放一个 JSON 对象。不要注释、不要尾逗号、不要包 Markdown。

## network-path

用于"源 → 若干跳 → 目标"的路径判断：同 VPC 是否可达、哪一跳被安全组 / 路由 / ACL 挡住。

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `type` | string | 是 | 固定 `network-path` |
| `title` | string | 否 | 图标题，≤34 字 |
| `summary` | string | 否 | 一句话结论，≤46 字 |
| `scope` | object | 否 | 容器（VPC / 集群 / 命名空间），画成外框 |
| `source` | object | 是 | 起点 |
| `hops` | array | 否 | 中间跳，按顺序排列 |
| `target` | object | 是 | 终点 |
| `verdict` | object | 否 | 总体结论 |

容器字段（`scope`）：

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `label` | string | 是 | 容器名，≤40 字，例如 `VPC vpc-frxurxfx` |
| `sub` | string | 否 | 补充，≤60 字，例如 `10.112.0.0/14 · 10.114 属于该 VPC` |

节点字段：

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `label` | string | 是 | 节点名，≤40 字 |
| `sub` | string | 否 | 补充说明，≤60 字 |
| `tone` | string | 否 | `ok` / `warn` / `danger` / `neutral`，默认 `neutral` |
| `verdict` | string | 跳才有 | `pass` / `blocked` / `unknown`，默认 `unknown` |

总体结论：

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `state` | string | 否 | `pass` / `blocked` / `unknown` |
| `text` | string | 否 | 结论文字，≤88 字 |

规则：

- 所有 `label` / `sub` / `title` / `summary` / `text` 都必须来自工具返回的数据；不要凭记忆补 IP、端口、规则。
- VPC / 集群 / 命名空间这类"容器"写进 `scope`，**不要**当成 `hops` 里的一跳；`hops` 只放流量真正经过的节点（子网、网关、安全组、负载均衡、服务）。
- `hops` 建议不超过 4 个（含起点、终点共 6 个节点）：再多每个框就只有几十像素，字会被截断；节点多时拆成两张图或改用表格。
- 节点 `label` 控制在 12 个字符以内（IP / 短名），`sub` 控制在 10 个字符以内，避免被折行或截断。
- 不要写坐标、颜色、字号；模板固定左 → 右布局，模型只提供文字和状态。
- JSON 解析失败按代码块显示；未知 `type` 会显示"暂不支持的图表类型"和原始 JSON。

## 示例

```json
{
  "type": "network-path",
  "title": "10.114 网段访问 cdbro-6o4lj3xd",
  "summary": "同 VPC 可达，阻断在安全组",
  "source": { "label": "10.114.0.0/16", "sub": "12 个测试子网", "tone": "neutral" },
  "hops": [
    { "label": "10.114.8.88", "sub": "已放通", "tone": "ok", "verdict": "pass" },
    { "label": "10.114.x.x 其他", "sub": "未放通", "tone": "danger", "verdict": "blocked" },
    { "label": "安全组 sg-hoslautp", "sub": "26 条入站 · 仅 3306", "tone": "warn", "verdict": "blocked" }
  ],
  "target": { "label": "CDB 只读", "sub": "10.112.0.88:3306", "tone": "ok" },
  "verdict": { "state": "blocked", "text": "网络层同 VPC 互通，唯一阻断点在安全组" }
}
```

## JSON Schema（便于校验）

```json
{
  "type": "object",
  "required": ["type", "source", "target"],
  "properties": {
    "type": { "const": "network-path" },
    "title": { "type": "string", "maxLength": 34 },
    "summary": { "type": "string", "maxLength": 46 },
    "source": { "$ref": "#/$defs/node" },
    "hops": { "type": "array", "items": { "$ref": "#/$defs/hop" } },
    "target": { "$ref": "#/$defs/node" },
    "verdict": {
      "type": "object",
      "properties": {
        "state": { "enum": ["pass", "blocked", "unknown"] },
        "text": { "type": "string", "maxLength": 88 }
      }
    }
  },
  "$defs": {
    "node": {
      "type": "object",
      "required": ["label"],
      "properties": {
        "label": { "type": "string", "maxLength": 40 },
        "sub": { "type": "string", "maxLength": 60 },
        "tone": { "enum": ["ok", "warn", "danger", "neutral"] }
      }
    },
    "hop": {
      "type": "object",
      "required": ["label"],
      "properties": {
        "label": { "type": "string", "maxLength": 40 },
        "sub": { "type": "string", "maxLength": 60 },
        "tone": { "enum": ["ok", "warn", "danger", "neutral"] },
        "verdict": { "enum": ["pass", "blocked", "unknown"] }
      }
    }
  }
}
```
