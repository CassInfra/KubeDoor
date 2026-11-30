# SVG 画法

## 画布与坐标

- 根元素固定 `viewBox="0 0 680 H"`、`width="100%"`，不要写死像素宽度；680 是所有坐标计算的基准。
- 可用区域是 x=40–640；上下各留 40，最下面元素的下边缘再留 20，所以 `H = 最底部 y + 高度 + 20`。
- 背景透明，外层容器不要加底色；画布之外不要放元素。
- 不旋转文字。水平对齐用 `text-anchor="start|middle|end"`，垂直对齐用 `dominant-baseline="central"`。
- 一张图只表达一个结论。横向超过 4 个框时，拆成两张图或改用表格。

## 结构与顺序

- 输出顺序：`<defs>`（箭头 marker）→ 形状 → 文字。`<style>` 控制在 15 行以内，避免流式重绘时闪烁。
- 流程图尽量单向。环状流程不要画成一个圈：改用 HTML stepper，或在线性 SVG 里用一条回头箭头，且只用于"一个输入、一个输出"的场景。
- 同类节点保持同高：单行 44px，双行 56px；节点之间至少 60px，框内留 24px，文字距边至少 12px。
- 表达"包含"关系时用嵌套矩形：外层 rx 20–24、最浅填充；内层 rx 8–12、稍深一级；最多 2–3 层，每层至少 20px 内边距。
- 表达"直觉/空间隐喻"时可以画简化剖面或抽象图形，但颜色只表示强度，不表示类别；标签放在图形外面，用细引线连接。

## 预置类

渲染时会注入下面这些类，优先使用，不要重复定义：

| 类 | 用途 |
| --- | --- |
| `.t` | 14px、字重 400 的主文字 |
| `.ts` | 12px、字重 400 的次文字 |
| `.th` | 14px、字重 500 的节点标题 |
| `.box` | 中性矩形：浅填充 + 细边框 |
| `.node` | 可点击的节点分组（带 hover 反馈） |
| `.arr` | 箭头连线，1.5px，末端箭头 |
| `.leader` | 虚线引线，0.5px |
| `.c-{ramp}` | 色系节点，可用在 `<g>` / `<rect>` / `<circle>` / `<ellipse>` 上 |

色系名：`c-purple`、`c-teal`、`c-coral`、`c-pink`、`c-gray`、`c-blue`、`c-green`、`c-amber`、`c-red`。

每个用到箭头的 SVG 都在 `<defs>` 里放同一个 marker：

```svg
<defs>
  <marker id="arrow" viewBox="0 0 10 10" refX="8" refY="5"
    markerWidth="6" markerHeight="6" orient="auto-start-reverse">
    <path d="M2 1L8 5L2 9" fill="none" stroke="context-stroke"
      stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/>
  </marker>
</defs>
```

连线用 `<line class="arr" marker-end="url(#arrow)" .../>`；如果画 `<path>` 或 `<polyline>`，必须写 `fill="none"`。

## 字号与框宽

| 用途 | 字号 | 字重 |
| --- | --- | --- |
| 图标题 | 15–16px | 500 |
| 节点标题 | 14px | 500 |
| 正文 / 节点副标题 | 12–13px | 400 |
| 图例 / 说明 | 12px | 400 |

- 只用 400 和 500 两个字重；不要用 600 / 700。
- 任何文字都不小于 11px。
- 框宽估算：`rect_width = max(标题字数 × 7, 副标题字数 × 6) + 24`。中文一个字按一个字符估，实际渲染可能更宽，宁可多留一点。
- 框内副标题最多 5 个词（中文约 10 个字），放不下就删字，不要缩到 11px 以下。

## 颜色

- 每张图最多 2 个色系；关键路径用主色系，中性节点用 `c-gray`。
- 浅色模式：50 级填充 + 600 级描边 + 800/600 级文字；深色模式：800 级填充 + 200 级描边 + 100/200 级文字。
- 不要只靠颜色表达状态：同时写"已放通 / 阻断 / 待确认"这类文字。
- 具体十六进制见 [palette.md](palette.md)。

## 可访问性

- 根节点 `role="img"`；`<title>` 用一句话说明这张图回答什么问题，`<desc>` 说明结构和关键结论。
- `<title>` 和 `<desc>` 必须是根节点的前两个子元素。
- 文字和背景保持足够对比度；不要用颜色作为唯一区分手段。

## 一个双行节点

```svg
<g class="node c-blue">
  <rect x="100" y="40" width="180" height="56" rx="8" stroke-width="0.5"/>
  <text class="th" x="190" y="58" text-anchor="middle" dominant-baseline="central">API Server</text>
  <text class="ts" x="190" y="78" text-anchor="middle" dominant-baseline="central">443 · 已放通</text>
</g>
```

## 一个三步流程

```svg
<svg viewBox="0 0 680 200" width="100%" role="img">
  <title>发布流程</title>
  <desc>提交、构建、发布三步依次执行，前一步失败就停止。</desc>
  <defs>
    <marker id="arrow" viewBox="0 0 10 10" refX="8" refY="5"
      markerWidth="6" markerHeight="6" orient="auto-start-reverse">
      <path d="M2 1L8 5L2 9" fill="none" stroke="context-stroke"
        stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/>
    </marker>
  </defs>
  <g class="box">
    <rect x="40" y="72" width="160" height="56" rx="8"/>
    <text class="th" x="120" y="100" text-anchor="middle" dominant-baseline="central">提交</text>
  </g>
  <line class="arr" x1="200" y1="100" x2="260" y2="100" marker-end="url(#arrow)"/>
  <g class="box">
    <rect x="260" y="72" width="160" height="56" rx="8"/>
    <text class="th" x="340" y="100" text-anchor="middle" dominant-baseline="central">构建</text>
  </g>
  <line class="arr" x1="420" y1="100" x2="480" y2="100" marker-end="url(#arrow)"/>
  <g class="box">
    <rect x="480" y="72" width="160" height="56" rx="8"/>
    <text class="th" x="560" y="100" text-anchor="middle" dominant-baseline="central">发布</text>
  </g>
</svg>
```
