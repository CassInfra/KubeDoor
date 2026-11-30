---
name: kubedoor-visual
description: 画网络路径图、拓扑图、调用链、时序图、ERD 时使用；用户问「为什么连不上 / 走的哪条路 / 谁挡住了 / 整体结构」，或要求把排查结果画出来时，用 SVG、HTML 或 kubedoor-visual 结构化图表说清楚；IM 渠道不画，改用文字和表格。含画布、色板、字号和复杂度预算规范。
---

# 可视化图示

## 先判断要不要画

**画：**

- 用户明确要图、要"画出来"、要"看看整体结构"。
- 需要表达空间或顺序关系：网络路径、调用链、拓扑、流程、因果、时序、ERD。
- 文字要绕很多层才能说清，图能一眼看出"谁在谁前面 / 谁挡住了"。

**不画：**

- 企微 / 飞书 / 其他 IM 渠道：这些渠道渲染不了图，改用文字和表格。
- 一句话、一个数字、一个命令能说清。
- 用户要的是 YAML、SQL、配置片段或可执行命令。
- 没有工具返回的数据，只有记忆或猜测：先查；查不到就在正文里说明，不要画一张"看起来像"的图。

解释、结论和下一步写在正文里；图里只放标签、数值和状态，不要把大段解释塞进图。

## 选哪种输出

| 要表达的东西 | 用什么 | 说明 |
| --- | --- | --- |
| 网络路径：源 → 若干跳 → 目标，判断哪里通 / 哪里断 | ```kubedoor-visual | 只写 JSON，不算坐标；网页按固定模板渲染 |
| 拓扑、架构、流程、因果、调用关系 | ```svg | 自己算坐标，按下面的画布规则 |
| 时序图、ERD | mermaid（可选） | 用户明确要 mermaid 源码时才用；网页当前按代码块显示，不渲染 |
| 简单对比、少量枚举 | Markdown 表格 | 不要为了"有图"而画图 |

三种 fence 都必须闭合；一张图一个 fence，不要把多张图塞进同一个块。未闭合的 fence 会被当成普通代码块。

## 核心规则（画 SVG 时）

- 画布固定 `viewBox="0 0 680 H"`，根节点 `width="100%"`；680 不能改，所有坐标按它算。
- 安全区 x=40–640，y=40–(H-40)；背景透明。
- H = 最下面元素的底边 + 20，不要猜。
- 只用两个字重：正文 400、标题/强调 500；字号不小于 11px，正文 13px。
- 不用渐变、阴影、模糊、发光、emoji、注释；不用 `position: fixed`；不旋转文字。
- 每张图最多 2 个色系；横向最多 4 个框；框内副标题最多 5 个词（中文约 10 个字）。
- 连线（`<path>` / `<polyline>`）必须 `fill="none"`；边框和连线用 0.5–1.5px。
- 根节点写 `role="img"`，`<title>` 和 `<desc>` 作为前两个子元素。
- **图上的文字必须来自工具返回的数据**（资源名、IP、端口、规则、状态），不要凭记忆改写或补全；不确定的值不要写进图里。
- 一张图只表达一个结论；元素太多就拆成两张，或回到正文用表格。

详细画法见 [references/svg.md](references/svg.md)，颜色见 [references/palette.md](references/palette.md)。

## ```svg

输出一个独立的 SVG 片段，不要 `<!doctype>`、`<html>`、`<head>`、`<body>`。渲染时会注入设计系统的 token 和类：`.t` / `.ts` / `.th` / `.box` / `.node` / `.arr` / `.leader` / `.c-{ramp}`。颜色优先用这些类或色板里的十六进制，不要引入外部字体、图片或脚本。

## ```html

输出内容片段，不要整页文档。运行环境是 `sandbox="allow-scripts"` 的 iframe：没有 same-origin，不能读主站 cookie / localStorage，不能跳转主站、弹窗或提交表单；脚本只能从 `cdnjs.cloudflare.com`、`cdn.jsdelivr.net`、`unpkg.com`、`esm.sh` 加载，`connect-src` 关闭，不能 fetch。外部图片也只能用 `data:`。需要解释的内容放在正文，不要只写在 widget 里。

## ```kubedoor-visual

只输出 JSON（不要注释、不要尾逗号），一个 fence 一张图。v1 只支持 `network-path`：source → hops → target，每个节点带 `tone`（ok / warn / danger / neutral），每一跳带 `verdict`（pass / blocked / unknown）。未知 `type` 会显示"暂不支持的图表类型"和原始 JSON；JSON 解析失败按代码块显示。字段见 [references/visual-schema.md](references/visual-schema.md)。

## 什么时候读哪个参考

- 画 SVG 前：`references/svg.md`
- 选颜色：`references/palette.md`
- 写 kubedoor-visual JSON：`references/visual-schema.md`
