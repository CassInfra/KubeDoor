const assert = require("node:assert/strict");
const { test } = require("node:test");
const fs = require("node:fs");
const path = require("node:path");
const Module = require("node:module");
const { createSSRApp, h } = require("vue");
const { renderToString } = require("vue/server-renderer");
const { parse, compileScript } = require("vue/compiler-sfc");
const { transformSync } = Module.createRequire(
  require.resolve("vite/package.json")
)("esbuild");

function loadTypeScript(source, filename, overrides = {}) {
  const loaded = new Module(filename, module);
  loaded.paths = Module._nodeModulePaths(path.dirname(filename));
  const originalRequire = loaded.require.bind(loaded);
  loaded.require = name => overrides[name] || originalRequire(name);
  loaded._compile(
    transformSync(source, { loader: "ts", target: "es2020", format: "cjs" })
      .code,
    filename
  );
  return loaded.exports;
}

const utilityPath = path.resolve(__dirname, "../src/utils/aiMarkdown.ts");
const markdown = loadTypeScript(
  fs.readFileSync(utilityPath, "utf8"),
  utilityPath
);
const componentPath = path.resolve(
  __dirname,
  "../src/components/AI/AIMarkdown.vue"
);
const { descriptor } = parse(fs.readFileSync(componentPath, "utf8"));
const script = compileScript(descriptor, {
  id: "ai-markdown-test",
  inlineTemplate: true
});
const AIMarkdown = loadTypeScript(script.content, componentPath, {
  "@/utils/aiMarkdown": markdown
}).default;

async function render(content) {
  return renderToString(
    createSSRApp({ render: () => h(AIMarkdown, { content }) })
  );
}

test("the actual Vue component renders a Markdown table, headings, lists and fenced code", async () => {
  const html = await render(
    [
      "## 集群检查",
      "",
      "| 命名空间 | Deployment | CPU |",
      "| --- | --- | ---: |",
      "| production | **web** | 250m |",
      "",
      "1. 查看 `requests`",
      "2. 核对日志",
      "",
      "```yaml",
      "replicas: 3",
      "```"
    ].join("\n")
  );
  assert.match(html, /<h2>集群检查<\/h2>/);
  assert.match(html, /class="ai-markdown-table"[^>]*tabindex="0"[^>]*><table>/);
  assert.match(html, /<thead>[\s\S]*<th>命名空间<\/th>/);
  assert.match(html, /<td><strong>web<\/strong><\/td>/);
  assert.match(html, /<td style="text-align:right">250m<\/td>/);
  assert.match(html, /<ol>[\s\S]*<li>查看 <code>requests<\/code><\/li>/);
  assert.match(
    html,
    /<pre><code class="language-yaml">replicas: 3\n<\/code><\/pre>/
  );
});

test("raw HTML, SVG handlers and executable links cannot become active markup", async () => {
  const html = await render(
    [
      '<script>globalThis.compromised = true</script><img src=x onerror="alert(1)">',
      '<svg onload="alert(1)"><foreignObject>test</foreignObject></svg>',
      "[JS](javascript:alert%281%29) [mixed](JaVaScRiPt:alert%281%29)",
      "[entity](javascript&#58;alert%281%29) [control](java&#x0a;script:alert%281%29)",
      "[data](data:text/html,hello) [file](file:///etc/passwd)",
      '![remote](https://example.com/tracking.svg "image")'
    ].join("\n\n")
  );
  assert.doesNotMatch(html, /<(?:script|img|svg|iframe|object|embed)\b/i);
  assert.doesNotMatch(html, /\bhref=/i);
  assert.match(html, /&lt;script&gt;/);
  assert.match(html, /remote/);
});

test("safe links have escaped attributes and cannot control the opener", async () => {
  const html = await render(
    '[Kubernetes](https://kubernetes.io/docs/?a=1&b=2 "docs") ' +
      "[邮箱](mailto:ops@example.com) [位置](#pods) " +
      "https://kubernetes.io"
  );
  assert.match(html, /href="https:\/\/kubernetes.io\/docs\/\?a=1&amp;b=2"/);
  assert.match(html, /href="mailto:ops@example.com"/);
  assert.match(html, /href="#pods"/);
  const links = html.match(/<a\b[^>]*>/g);
  assert.equal(links.length, 4);
  for (const link of links) {
    assert.match(link, /target="_blank"/);
    assert.match(link, /rel="noopener noreferrer"/);
  }
  assert.equal(markdown.isSafeMarkdownLink("https://x\u0000.test"), false);
  assert.equal(markdown.isSafeMarkdownLink("https:\\evil.test"), false);
  assert.equal(markdown.isSafeMarkdownLink("//evil.test"), false);
});

test("streaming partial fences, tables and attack fragments remain safe on every update", async () => {
  const source =
    "| 资源 | 状态 |\n| --- | --- |\n| web | 就绪 |\n\n```yaml\n<script>x</script>\n```\n\n[危险](javascript:alert%281%29)";
  for (let end = 1; end <= source.length; end++) {
    const html = await render(source.slice(0, end));
    assert.doesNotMatch(html, /<(?:script|img|svg)\b/i);
    assert.doesNotMatch(html, /href="javascript:/i);
  }
  const complete = await render(source);
  assert.match(complete, /<table>/);
  assert.match(complete, /&lt;script&gt;x&lt;\/script&gt;/);
  assert.equal(await render(""), '<div class="ai-markdown"></div>');
});

test("svg fences render in a sandboxed iframe with a strict CSP and viewBox height", async () => {
  const html = await render(
    [
      "先看路径：",
      "",
      "```svg",
      '<svg viewBox="0 0 680 330" role="img"><title>访问链路</title><desc>源到目标</desc><rect x="40" y="40" width="120" height="44" fill="#E6F1FB"/><text x="100" y="68" text-anchor="middle">10.114.8.88</text></svg>',
      "```",
      "",
      "结论如下。"
    ].join("\n")
  );
  assert.match(html, /<iframe[^>]*sandbox(?:="")?[^>]*>/);
  assert.match(html, /srcdoc="/);
  assert.match(html, /default-src &#39;none&#39;/);
  assert.match(html, /style-src &#39;unsafe-inline&#39;/);
  assert.match(html, /aspect-ratio:\s*680\s*\/\s*330/);
  assert.match(html, /&lt;svg viewBox=/);
  // 外层只允许出现下载按钮的图标，模型给的 SVG 只能留在 srcdoc 里
  assert.doesNotMatch(html, /<svg[^>]*viewBox="0 0 680 330"/);
  assert.doesNotMatch(html, /<script\b/);
  // 工具栏只保留一个下载图标
  assert.match(html, /aria-label="下载"/);
  assert.doesNotMatch(html, /复制代码/);
  assert.doesNotMatch(html, /ai-visual-kind/);
  // SVG 文档自身不产生横向滚动条，也不保留行内元素的基线空隙
  const decoded = html
    .replaceAll("&lt;", "<")
    .replaceAll("&gt;", ">")
    .replaceAll("&quot;", '"')
    .replaceAll("&#39;", "'");
  assert.match(decoded, /overflow-x:\s*hidden/);
  assert.match(
    decoded,
    /body > svg \{ display: block; width: 100%; height: auto; \}/
  );
});

test("svg frames use the real viewBox width and height for the aspect ratio", async () => {
  const html = await render('```svg\n<svg viewBox="0 0 1000 400"></svg>\n```');
  assert.match(html, /aspect-ratio:\s*1000\s*\/\s*400/);
  assert.deepEqual(
    markdown.svgViewBoxSize('<svg viewBox="0 0 1000 400"></svg>'),
    {
      width: 1000,
      height: 400
    }
  );
  assert.equal(markdown.svgViewBoxSize("<svg></svg>"), null);
  assert.equal(markdown.svgViewBoxSize('<svg viewBox="0 0 0 10"></svg>'), null);
});

test("html fences run in a sandbox with CDN-only scripts and no network", async () => {
  const html = await render('```html\n<div>hi</div>\n```');
  assert.match(html, /sandbox="allow-scripts"/);
  assert.match(
    html,
    /script-src https:\/\/cdnjs\.cloudflare\.com https:\/\/cdn\.jsdelivr\.net https:\/\/unpkg\.com https:\/\/esm\.sh/
  );
  assert.match(html, /connect-src &#39;none&#39;/);
  assert.match(html, /height:\s*360px/);
  assert.doesNotMatch(html, /allow-same-origin|allow-top-navigation|allow-popups/);
});

test("kubedoor-visual renders the network path template from a JSON fence", async () => {
  const spec = {
    type: "network-path",
    title: "10.114 网段访问 cdbro-6o4lj3xd",
    summary: "同 VPC 可达，阻断在安全组",
    source: { label: "10.114.0.0/16", sub: "12 个测试子网", tone: "neutral" },
    hops: [
      { label: "10.114.8.88", sub: "已放通", tone: "ok", verdict: "pass" },
      { label: "安全组 sg-hoslautp", sub: "26 条入站 · 仅 3306", tone: "danger", verdict: "blocked" }
    ],
    target: { label: "CDB 只读", sub: "10.112.0.88:3306", tone: "ok" },
    verdict: { state: "blocked", text: "网络层同 VPC 互通，唯一阻断点在安全组" }
  };
  const html = await render(
    "```kubedoor-visual\n" + JSON.stringify(spec, null, 2) + "\n```"
  );
  assert.match(html, /<iframe[^>]*sandbox(?:="")?[^>]*>/);
  assert.match(html, /aspect-ratio:\s*680\s*\/\s*274/);
  assert.match(html, /&lt;title&gt;10\.114/);
  assert.match(html, /&lt;desc&gt;同 VPC 可达/);
  assert.doesNotMatch(html, /language-kubedoor-visual/);
  assert.doesNotMatch(html, /<script\b/);
});

test("kubedoor-visual draws scope as an outer container and grows the canvas", async () => {
  const spec = {
    type: "network-path",
    title: "访问链路",
    summary: "同 VPC 可达",
    scope: { label: "VPC vpc-frxurxfx", sub: "10.112.0.0/14" },
    source: { label: "10.114.25.22", tone: "neutral" },
    hops: [{ label: "安全组", tone: "danger", verdict: "blocked" }],
    target: { label: "CDB 只读库", tone: "ok" },
    verdict: { state: "blocked", text: "唯一阻断点在安全组" }
  };
  const html = await render(
    "```kubedoor-visual\n" + JSON.stringify(spec, null, 2) + "\n```"
  );
  // srcdoc 是 HTML 转义过的，先还原再断言
  const decoded = html
    .replaceAll("&lt;", "<")
    .replaceAll("&gt;", ">")
    .replaceAll("&quot;", '"')
    .replaceAll("&#39;", "'");
  assert.match(decoded, /VPC vpc-frxurxfx/);
  assert.match(decoded, /x="40" y="70" width="600" height="134"/);
  assert.match(decoded, /y="116"/);
  assert.match(decoded, /y="222"/);
  // 高度跟着 viewBox 变，不再写死 274
  assert.match(html, /aspect-ratio:\s*680\s*\/\s*310/);
  assert.equal((decoded.match(/height="76"/g) || []).length, 3);
});

test("visual templates escape model-provided labels", async () => {
  const spec = {
    type: "network-path",
    title: '<script>alert(1)</script>',
    source: { label: '<img src=x onerror=alert(1)>' },
    hops: [],
    target: { label: "ok" }
  };
  const html = await render(
    "```kubedoor-visual\n" + JSON.stringify(spec) + "\n```"
  );
  assert.doesNotMatch(html, /<script>alert/);
  assert.doesNotMatch(html, /<img /);
  // srcdoc 属性里再转义一层：浏览器解码后看到的是纯文本 &lt;script&gt;
  assert.match(html, /&amp;lt;script&amp;gt;/);
  assert.match(html, /&amp;lt;img src/);
});

test("invalid kubedoor-visual JSON falls back to a code block", async () => {
  const html = await render("```kubedoor-visual\n{not json\n```");
  assert.match(
    html,
    /<pre><code class="language-kubedoor-visual">\{not json\n<\/code><\/pre>/
  );
  assert.doesNotMatch(html, /<iframe/);
});

test("unknown visual types show the raw JSON instead of a blank widget", async () => {
  const html = await render(
    '```kubedoor-visual\n{"type":"radar","title":"x"}\n```'
  );
  assert.match(html, /暂不支持的图表类型/);
  assert.match(html, /&quot;type&quot;:\s*&quot;radar&quot;/);
  assert.doesNotMatch(html, /<iframe/);
});

test("unclosed visual fences stay inert code blocks while streaming", async () => {
  const svg = await render('```svg\n<svg onload="alert(1)"></svg>');
  assert.doesNotMatch(svg, /<iframe/);
  assert.doesNotMatch(svg, /<svg\b/);
  assert.match(svg, /&lt;svg onload=/);

  const visual = await render('```kubedoor-visual\n{"type":"network-path"');
  assert.doesNotMatch(visual, /<iframe/);
  assert.match(visual, /language-kubedoor-visual/);

  // 结束栅栏字符不同（``` 开头、~~~ 结尾）在 Markdown 里不算闭合
  const mismatched = await render("```svg\n<svg/>\n~~~");
  assert.doesNotMatch(mismatched, /<iframe/);
  assert.match(mismatched, /language-svg/);
});

test("visual blocks over 64KB show a limit notice instead of an iframe", async () => {
  const html = await render(
    "```svg\n<svg>" + "x".repeat(70 * 1024) + "</svg>\n```"
  );
  assert.match(html, /超过 64KB/);
  assert.doesNotMatch(html, /<iframe/);
});

test("renderAIMarkdownBlocks splits markdown and visual fences in order", () => {
  const blocks = markdown.renderAIMarkdownBlocks(
    'a\n\n```svg\n<svg/>\n```\n\nb\n\n```html\n<p>x</p>\n```\n\n```json\n{}\n```'
  );
  assert.deepEqual(
    blocks.map(block => block.kind),
    ["markdown", "svg", "markdown", "html", "markdown"]
  );
  assert.equal(blocks[2].html, "<p>b</p>\n");
  assert.match(
    blocks[4].html,
    /<pre><code class="language-json">\{\}\n<\/code><\/pre>/
  );
});

test("renderAIMarkdown keeps visual fences inert for existing callers", () => {
  const html = markdown.renderAIMarkdown(
    '```svg\n<svg onload="x"/>\n```'
  );
  assert.doesNotMatch(html, /<svg\b/);
  assert.match(html, /&lt;svg onload=/);
});
