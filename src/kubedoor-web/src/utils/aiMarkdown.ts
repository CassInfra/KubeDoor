import MarkdownIt from "markdown-it";

/** Markdown URLs never inherit executable or local-file protocols. */
export function isSafeMarkdownLink(value: string): boolean {
  if (!value || /[\u0000-\u0020\u007f\\]/.test(value)) return false;
  return /^(?:https?:\/\/|mailto:)/i.test(value) || value.startsWith("#");
}

// Keep HTML disabled and avoid plugins that introduce arbitrary HTML. The only
// custom markup below is static; user-controlled text is escaped by markdown-it.
const markdown = new MarkdownIt({
  html: false,
  linkify: true,
  breaks: true,
  typographer: false
});

markdown.validateLink = isSafeMarkdownLink;

markdown.renderer.rules.link_open = (tokens, index, options, env, self) => {
  tokens[index].attrSet("target", "_blank");
  tokens[index].attrSet("rel", "noopener noreferrer");
  return self.renderToken(tokens, index, options);
};

// An AI reply cannot load an external image and silently disclose the reader's
// address or conversation metadata. Preserve its alt text as ordinary text.
markdown.renderer.rules.image = (tokens, index) =>
  markdown.utils.escapeHtml(tokens[index].content);

markdown.renderer.rules.table_open = (tokens, index, options, env, self) =>
  '<div class="ai-markdown-table" role="region" aria-label="表格，可横向滚动" tabindex="0">' +
  self.renderToken(tokens, index, options);
markdown.renderer.rules.table_close = (tokens, index, options, env, self) =>
  self.renderToken(tokens, index, options) + "</div>";

type MarkdownToken = ReturnType<typeof markdown.parse>[number];

export type AIBlock =
  | { kind: "markdown"; html: string }
  | { kind: "svg"; code: string }
  | { kind: "html"; code: string }
  | { kind: "visual"; spec: unknown }
  | { kind: "code"; lang: string; code: string };

export const VISUAL_MAX_BYTES = 64 * 1024;

/** SVG runs without scripts: inline styles are enough for the design system. */
export const SVG_CSP = "default-src 'none'; style-src 'unsafe-inline'";

/** HTML widgets may run CDN scripts, but cannot fetch, connect or load remote images. */
export const HTML_CSP =
  "default-src 'none'; script-src https://cdnjs.cloudflare.com https://cdn.jsdelivr.net https://unpkg.com https://esm.sh; " +
  "style-src 'unsafe-inline'; img-src data:; connect-src 'none'";

export const FONT_SANS =
  "-apple-system, BlinkMacSystemFont, 'Segoe UI', 'PingFang SC', 'Hiragino Sans GB', 'Microsoft YaHei', 'Noto Sans CJK SC', sans-serif";

/** Tokens and helper classes shared by SVG and HTML widgets (same values as the Python share page). */
export const VISUAL_BASE_CSS = `
:root {
  --font-sans: ${FONT_SANS};
  --font-serif: Georgia, "Times New Roman", "Songti SC", SimSun, serif;
  --font-mono: ui-monospace, SFMono-Regular, Menlo, Consolas, "Liberation Mono", monospace;
  --color-background-primary: #ffffff;
  --color-background-secondary: #f1efe8;
  --color-background-tertiary: #f8f7f3;
  --color-background-info: #e6f1fb;
  --color-background-success: #eaf3de;
  --color-background-warning: #faeeda;
  --color-background-danger: #fcebeb;
  --color-text-primary: #2c2c2a;
  --color-text-secondary: #5f5e5a;
  --color-text-tertiary: #888780;
  --color-text-info: #0c447c;
  --color-text-success: #27500a;
  --color-text-warning: #633806;
  --color-text-danger: #791f1f;
  --color-border-tertiary: #b4b2a9;
  --color-border-secondary: #888780;
  --color-border-primary: #5f5e5a;
  --color-border-info: #185fa5;
  --color-border-success: #3b6d11;
  --color-border-warning: #854f0b;
  --color-border-danger: #a32d2d;
  --border-radius-md: 8px;
  --border-radius-lg: 12px;
  --border-radius-xl: 16px;
}
html, body { margin: 0; padding: 0; background: transparent; }
body { color: var(--color-text-primary); font-family: var(--font-sans); }
.t { font-family: var(--font-sans); font-size: 14px; font-weight: 400; fill: var(--color-text-primary); }
.ts { font-family: var(--font-sans); font-size: 12px; font-weight: 400; fill: var(--color-text-secondary); }
.th { font-family: var(--font-sans); font-size: 14px; font-weight: 500; fill: var(--color-text-primary); }
.box { fill: var(--color-background-secondary); stroke: var(--color-border-tertiary); stroke-width: 0.5; }
.node { cursor: pointer; }
.node:hover { opacity: 0.85; }
.arr { fill: none; stroke: var(--color-text-tertiary); stroke-width: 1.5; marker-end: url(#arrow); }
.leader { fill: none; stroke: var(--color-border-tertiary); stroke-width: 0.5; stroke-dasharray: 3 3; }
.c-purple { fill: #eeedfe; stroke: #534ab7; }
.c-teal { fill: #e1f5ee; stroke: #0f6e56; }
.c-coral { fill: #faece7; stroke: #993c1d; }
.c-pink { fill: #fbeaf0; stroke: #993556; }
.c-gray { fill: #f1efe8; stroke: #5f5e5a; }
.c-blue { fill: #e6f1fb; stroke: #185fa5; }
.c-green { fill: #eaf3de; stroke: #3b6d11; }
.c-amber { fill: #faeeda; stroke: #854f0b; }
.c-red { fill: #fcebeb; stroke: #a32d2d; }
`;

const VISUAL_FENCE = "kubedoor-visual";
const SPECIAL_FENCES = new Set(["svg", "html", VISUAL_FENCE]);

function fenceLanguage(info: string): string {
  return (info || "").trim().split(/\s+/)[0].toLowerCase();
}

/** A fence only becomes a live widget after its closing marker exists (streaming safety). */
function isClosedFence(
  source: string,
  map: [number, number] | null,
  markup: string
): boolean {
  if (!map) return false;
  const lines = source.replace(/\r\n?/g, "\n").split("\n");
  const lastLine = (lines[map[1] - 1] ?? "").trim();
  const marker = markup || "```";
  return (
    lastLine.length >= marker.length &&
    lastLine[0] === marker[0] &&
    Array.from(lastLine).every(char => char === marker[0])
  );
}

function parseVisualSpec(code: string): unknown | undefined {
  try {
    const parsed: unknown = JSON.parse(code);
    return parsed !== null &&
      typeof parsed === "object" &&
      !Array.isArray(parsed)
      ? parsed
      : undefined;
  } catch {
    return undefined;
  }
}

/** Split an AI reply into Markdown and visual blocks without changing the Markdown rules. */
export function renderAIMarkdownBlocks(content: string): AIBlock[] {
  const source = content || "";
  const tokens = markdown.parse(source, {});
  const blocks: AIBlock[] = [];
  let pending: MarkdownToken[] = [];

  const flush = () => {
    if (!pending.length) return;
    blocks.push({
      kind: "markdown",
      html: markdown.renderer.render(pending, markdown.options, {})
    });
    pending = [];
  };

  for (const token of tokens) {
    if (token.type === "fence") {
      const lang = fenceLanguage(token.info);
      if (
        SPECIAL_FENCES.has(lang) &&
        isClosedFence(source, token.map, token.markup)
      ) {
        flush();
        if (lang === VISUAL_FENCE) {
          const spec = parseVisualSpec(token.content);
          blocks.push(
            spec === undefined
              ? { kind: "code", lang, code: token.content }
              : { kind: "visual", spec }
          );
        } else if (lang === "svg") {
          blocks.push({ kind: "svg", code: token.content });
        } else {
          blocks.push({ kind: "html", code: token.content });
        }
        continue;
      }
    }
    pending.push(token);
  }

  flush();
  return blocks;
}

function escapeHtml(value: string): string {
  return markdown.utils.escapeHtml(value);
}

function codeBlockHtml(lang: string, code: string): string {
  const language = escapeHtml((lang || "").trim());
  return `<pre><code${language ? ` class="language-${language}"` : ""}>${escapeHtml(code)}</code></pre>`;
}

/** Backward-compatible helper: Markdown HTML with visual fences kept as inert code blocks. */
export function renderAIMarkdown(content: string): string {
  return renderAIMarkdownBlocks(content)
    .map(block => {
      if (block.kind === "markdown") return block.html;
      if (block.kind === "visual") {
        return codeBlockHtml("json", JSON.stringify(block.spec, null, 2));
      }
      if (block.kind === "code") {
        return codeBlockHtml(block.lang, block.code);
      }
      return codeBlockHtml(block.kind, block.code);
    })
    .join("");
}

/** Parse W/H in viewBox="0 0 680 H"; returns null when the SVG has no usable viewBox. */
export function svgViewBoxSize(
  code: string
): { width: number; height: number } | null {
  const match =
    /viewBox\s*=\s*["']\s*([-+]?[\d.]+)[\s,]+([-+]?[\d.]+)[\s,]+([-+]?[\d.]+)[\s,]+([-+]?[\d.]+)/i.exec(
      code || ""
    );
  if (!match) return null;
  const width = Number(match[3]);
  const height = Number(match[4]);
  if (
    !Number.isFinite(width) ||
    !Number.isFinite(height) ||
    width <= 0 ||
    height <= 0
  ) {
    return null;
  }
  return {
    width: Math.min(4000, Math.max(80, width)),
    height: Math.min(4000, Math.max(80, height))
  };
}

/** Defense in depth for SVG: scripts, foreign content, handlers and javascript: URLs never render. */
export function sanitizeSvg(code: string): string {
  let value = code || "";
  value = value.replace(
    /<\s*(script|foreignObject|iframe|object|embed|animate|set|animateTransform)\b[^>]*>.*?<\s*\/\s*\1\s*>/gis,
    ""
  );
  value = value.replace(
    /<\s*(script|foreignObject|iframe|object|embed|meta|link|base|animate|set|animateTransform)\b[^>]*\/?>/gis,
    ""
  );
  value = value.replace(
    /\s+on[a-z][\w:-]*\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+)/gi,
    ""
  );
  value = value.replace(
    /\s+(?:xlink:)?href\s*=\s*(?:"\s*javascript:[^"]*"|'\s*javascript:[^']*'|\s*javascript:[^\s>]*)/gi,
    ""
  );
  value = value.replace(/@\s*import\b[^;]*;/gi, "");
  return value;
}

export interface NetworkPathSpec {
  type: "network-path";
  title?: unknown;
  summary?: unknown;
  /** VPC / 集群 / 命名空间这类容器，画成外框，不占路径上的一跳 */
  scope?: unknown;
  source?: unknown;
  hops?: unknown;
  target?: unknown;
  verdict?: unknown;
}

type Tone = "ok" | "warn" | "danger" | "neutral";
type Verdict = "pass" | "blocked" | "unknown";

interface ToneColors {
  fill: string;
  stroke: string;
  text: string;
  sub: string;
  arrow: string;
}

const TONES: Record<Tone, ToneColors> = {
  ok: {
    fill: "#EAF3DE",
    stroke: "#3B6D11",
    text: "#173404",
    sub: "#27500A",
    arrow: "#5F5E5A"
  },
  warn: {
    fill: "#FAEEDA",
    stroke: "#854F0B",
    text: "#412402",
    sub: "#633806",
    arrow: "#854F0B"
  },
  danger: {
    fill: "#FCEBEB",
    stroke: "#A32D2D",
    text: "#501313",
    sub: "#791F1F",
    arrow: "#A32D2D"
  },
  neutral: {
    fill: "#F1EFE8",
    stroke: "#5F5E5A",
    text: "#2C2C2A",
    sub: "#444441",
    arrow: "#888780"
  }
};

const VERDICT_LABELS: Record<Verdict, string> = {
  pass: "可达",
  blocked: "阻断",
  unknown: "待确认"
};

const VERDICT_TONES: Record<Verdict, Tone> = {
  pass: "ok",
  blocked: "danger",
  unknown: "warn"
};

const VERDICT_ARROWS: Record<Verdict, string> = {
  pass: "#5F5E5A",
  blocked: "#A32D2D",
  unknown: "#854F0B"
};

function asRecord(value: unknown): Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
}

function toneOf(value: unknown): Tone {
  return value === "ok" ||
    value === "warn" ||
    value === "danger" ||
    value === "neutral"
    ? value
    : "neutral";
}

function verdictOf(value: unknown): Verdict {
  return value === "pass" || value === "blocked" || value === "unknown"
    ? value
    : "unknown";
}

function clipText(value: unknown, limit: number): string {
  const chars = Array.from(
    String(value ?? "")
      .replace(/\s+/g, " ")
      .trim()
  );
  if (chars.length <= limit) return chars.join("");
  return chars.slice(0, Math.max(0, limit - 1)).join("") + "…";
}

function text(value: unknown, limit: number): string {
  return escapeHtml(clipText(value, limit));
}

function textStyle(size: number, weight: 400 | 500, fill: string): string {
  return `font-family:${FONT_SANS};font-size:${size}px;font-weight:${weight};fill:${fill}`;
}

interface PathNode {
  label: string;
  sub: string;
  tone: Tone;
  verdict: Verdict;
}

function pathNode(value: unknown, fallback: string): PathNode {
  const raw = asRecord(value);
  return {
    label: clipText(raw.label ?? raw.name, 40) || fallback,
    sub: clipText(raw.sub ?? raw.subtitle, 60),
    tone: toneOf(raw.tone),
    verdict: verdictOf(raw.verdict)
  };
}

function charPx(ch: string, size: number): number {
  const code = ch.codePointAt(0) ?? 0;
  return code >= 0x2e80 ? size : size * 0.55;
}

function wrapText(
  value: string,
  widthPx: number,
  size: number,
  maxLines: number
): string[] {
  const lines: string[] = [];
  let current = "";
  let currentPx = 0;
  let truncated = false;
  for (const ch of Array.from(value)) {
    const px = charPx(ch, size);
    if (current && currentPx + px > widthPx) {
      const cut = current.lastIndexOf(" ");
      let carried = "";
      if (cut > 0) {
        lines.push(current.slice(0, cut));
        carried = current.slice(cut + 1);
      } else {
        lines.push(current);
      }
      if (lines.length >= maxLines) {
        truncated = true;
        break;
      }
      current = carried;
      currentPx = Array.from(carried).reduce(
        (sum, item) => sum + charPx(item, size),
        0
      );
    }
    current += ch;
    currentPx += px;
  }
  if (!truncated && current) lines.push(current);
  if (truncated && lines.length) {
    const last = lines[lines.length - 1];
    lines[lines.length - 1] =
      last.length > 1 ? `${last.slice(0, -1)}…` : "…";
  }
  return lines.length ? lines : [""];
}

function splitLines(value: string, limit: number): string[] {
  const chars = Array.from(value);
  const lines: string[] = [];
  for (
    let index = 0;
    index < chars.length && lines.length < 2;
    index += limit
  ) {
    lines.push(chars.slice(index, index + limit).join(""));
  }
  if (lines.length === 2 && chars.length > limit * 2) {
    lines[1] =
      Array.from(lines[1])
        .slice(0, limit - 1)
        .join("") + "…";
  }
  return lines;
}

export function isNetworkPathSpec(spec: unknown): spec is NetworkPathSpec {
  return asRecord(spec).type === "network-path";
}

/**
 * Fixed left-to-right network path template. The model supplies labels only;
 * coordinates, colors and truncation are decided here so web and share page agree.
 */
function pathScope(value: unknown): { label: string; sub: string } | null {
  const record = asRecord(value);
  const label = clipText(record.label, 40);
  if (!label) return null;
  return { label, sub: clipText(record.sub, 60) };
}

export function renderNetworkPathSvg(spec: unknown): string | null {
  if (!isNetworkPathSpec(spec)) return null;
  const raw = spec;
  const title = clipText(raw.title, 34) || "网络路径";
  const summary = clipText(raw.summary, 46);
  const scope = pathScope(raw.scope);
  const nodes: PathNode[] = [pathNode(raw.source, "起点")];
  if (Array.isArray(raw.hops)) {
    for (const hop of raw.hops) nodes.push(pathNode(hop, "节点"));
  }
  nodes.push(pathNode(raw.target, "终点"));
  const shown = nodes.slice(0, 6);
  const count = shown.length;
  const gap = 16;
  const width = Math.max(
    48,
    Math.min(150, Math.floor((600 - gap * (count - 1)) / count))
  );
  const total = count * width + gap * (count - 1);
  const startX = 40 + (600 - total) / 2;
  // 有 scope 时节点整体下移，外面套一层容器；结论条跟着下移
  const top = scope ? 116 : 92;
  const verdictTop = scope ? 222 : 186;
  const height = scope ? 310 : 274;

  const parts: string[] = [
    `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 680 ${height}" width="100%" role="img">`,
    `<title>${text(title, 60)}</title>`,
    `<desc>${text(summary || "从起点经若干跳到达终点的网络路径", 80)}</desc>`,
    `<text x="40" y="34" style="${textStyle(16, 500, "#2C2C2A")}">${text(title, 60)}</text>`
  ];
  if (summary) {
    parts.push(
      `<text x="40" y="56" style="${textStyle(12, 400, "#5F5E5A")}">${text(summary, 80)}</text>`
    );
  }

  if (scope) {
    parts.push(
      `<rect x="40" y="70" width="600" height="134" rx="14" fill="#E6F1FB" stroke="#85B7EB" stroke-width="0.5"/>`
    );
    parts.push(
      `<text x="56" y="88" style="${textStyle(13, 500, "#0C447C")}">${escapeHtml(scope.label)}</text>`
    );
    if (scope.sub) {
      parts.push(
        `<text x="56" y="106" style="${textStyle(12, 400, "#185FA5")}">${escapeHtml(scope.sub)}</text>`
      );
    }
  }

  shown.forEach((node, index) => {
    const x = startX + index * (width + gap);
    const colors = TONES[node.tone];
    const dashed = node.verdict === "blocked" ? ' stroke-dasharray="4 3"' : "";
    const labelPx = Math.max(20, width - 10);
    const subPx = Math.max(20, width - 6);
    const center = x + width / 2;
    let labelLines = wrapText(node.label, labelPx, 14, 2);
    let labelSize = 14;
    if (labelLines.length > 1) {
      // 14px 放不下时先试 12px：IP、短英文常常刚好能回到一行
      const smaller = wrapText(node.label, labelPx, 12, 2);
      if (smaller.length < labelLines.length) {
        labelLines = smaller;
        labelSize = 12;
      }
    }
    const labelYs = labelLines.length > 1 ? [top + 18, top + 33] : [top + 26];
    parts.push(
      `<g><rect x="${x.toFixed(1)}" y="${top}" width="${width}" height="76" rx="8" fill="${colors.fill}" stroke="${colors.stroke}" stroke-width="0.5"${dashed}/>`
    );
    labelLines.forEach((line, lineIndex) => {
      parts.push(
        `<text x="${center.toFixed(1)}" y="${labelYs[lineIndex]}" text-anchor="middle" dominant-baseline="central" style="${textStyle(labelSize, 500, colors.text)}">${escapeHtml(line)}</text>`
      );
    });
    if (node.sub) {
      const subLines = wrapText(node.sub, subPx, 11, 2);
      const subYs = subLines.length > 1 ? [top + 52, top + 65] : [top + 56];
      subLines.forEach((subLine, subIndex) => {
        parts.push(
          `<text x="${center.toFixed(1)}" y="${subYs[subIndex]}" text-anchor="middle" dominant-baseline="central" style="${textStyle(11, 400, colors.sub)}">${escapeHtml(subLine)}</text>`
        );
      });
    }
    parts.push("</g>");

    if (index < count - 1) {
      const nextX = startX + (index + 1) * (width + gap);
      const arrow = index === 0 ? "#888780" : VERDICT_ARROWS[node.verdict];
      const middle = top + 38;
      parts.push(
        `<line x1="${(x + width).toFixed(1)}" y1="${middle}" x2="${nextX.toFixed(1)}" y2="${middle}" stroke="${arrow}" stroke-width="1.5"/>`
      );
      parts.push(
        `<path d="M ${(nextX - 7).toFixed(1)} ${middle - 4} L ${nextX.toFixed(1)} ${middle} L ${(nextX - 7).toFixed(1)} ${middle + 4}" fill="none" stroke="${arrow}" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/>`
      );
    }
  });

  const verdictRaw = asRecord(raw.verdict);
  const verdict = verdictOf(verdictRaw.state);
  const verdictColors = TONES[VERDICT_TONES[verdict]];
  const verdictText = clipText(verdictRaw.text, 88);
  const lines = splitLines(verdictText, 44);
  parts.push(
    `<rect x="40" y="${verdictTop}" width="600" height="68" rx="8" fill="${verdictColors.fill}" stroke="${verdictColors.stroke}" stroke-width="0.5"/>`
  );
  parts.push(
    `<text x="56" y="${verdictTop + 24}" style="${textStyle(12, 500, verdictColors.text)}">${VERDICT_LABELS[verdict]}</text>`
  );
  (lines.length ? lines : [""]).forEach((line, index) => {
    parts.push(
      `<text x="56" y="${verdictTop + 46 + index * 18}" style="${textStyle(13, 400, "#2C2C2A")}">${text(line, 48)}</text>`
    );
  });
  parts.push("</svg>");
  return parts.join("");
}
