<script setup lang="ts">
import { computed } from "vue";
import {
  HTML_CSP,
  SVG_CSP,
  VISUAL_BASE_CSS,
  VISUAL_MAX_BYTES,
  renderAIMarkdownBlocks,
  renderNetworkPathSvg,
  sanitizeSvg,
  svgViewBoxHeight,
  type AIBlock
} from "@/utils/aiMarkdown";

const props = withDefaults(defineProps<{ content: string }>(), { content: "" });
const blocks = computed(() => renderAIMarkdownBlocks(props.content));

function svgDocument(code: string): string {
  return (
    '<!doctype html><html><head><meta charset="utf-8">' +
    `<meta http-equiv="Content-Security-Policy" content="${SVG_CSP}">` +
    `<style>${VISUAL_BASE_CSS}</style></head><body>${sanitizeSvg(code)}</body></html>`
  );
}

function htmlDocument(code: string): string {
  return (
    '<!doctype html><html><head><meta charset="utf-8">' +
    `<meta http-equiv="Content-Security-Policy" content="${HTML_CSP}">` +
    `<style>${VISUAL_BASE_CSS}</style></head><body>${code}</body></html>`
  );
}

function visualDocument(spec: unknown): string | null {
  const svg = renderNetworkPathSvg(spec);
  return svg ? svgDocument(svg) : null;
}

function frameStyle(code: string): Record<string, string> {
  const height = svgViewBoxHeight(code);
  return height ? { aspectRatio: `680 / ${height}` } : { height: "320px" };
}

function byteSize(value: string): number {
  return new TextEncoder().encode(value).length;
}

function tooLarge(block: AIBlock): boolean {
  const value =
    block.kind === "visual"
      ? JSON.stringify(block.spec)
      : "code" in block
        ? block.code
        : "";
  return byteSize(value) > VISUAL_MAX_BYTES;
}

function downloadBlock(block: AIBlock, index: number): void {
  let payload = "";
  let extension = "svg";
  let mime = "image/svg+xml;charset=utf-8";
  if (block.kind === "svg") {
    payload = block.code;
  } else if (block.kind === "html") {
    payload = block.code;
    extension = "html";
    mime = "text/html;charset=utf-8";
  } else if (block.kind === "visual") {
    const svg = renderNetworkPathSvg(block.spec);
    if (svg) {
      payload = svg;
    } else {
      payload = JSON.stringify(block.spec, null, 2);
      extension = "json";
      mime = "application/json;charset=utf-8";
    }
  } else {
    return;
  }
  if (!payload) return;
  const blob = new Blob([payload], { type: mime });
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = `huazhe-visual-${index + 1}.${extension}`;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

async function copyBlock(block: AIBlock): Promise<void> {
  const value =
    block.kind === "visual"
      ? JSON.stringify(block.spec, null, 2)
      : block.kind === "markdown"
        ? ""
        : block.code;
  try {
    await navigator.clipboard.writeText(value);
    return;
  } catch {
    // Clipboard API can be unavailable in an iframe or on a non-secure origin.
  }
  const area = document.createElement("textarea");
  area.value = value;
  area.style.position = "fixed";
  area.style.opacity = "0";
  document.body.appendChild(area);
  area.select();
  document.execCommand("copy");
  area.remove();
}
</script>

<template>
  <div v-if="blocks.length" class="ai-markdown">
    <template v-for="(block, index) in blocks" :key="index">
      <div
        v-if="block.kind === 'markdown'"
        class="ai-markdown-block"
        v-html="block.html"
      />
      <div
        v-else-if="
          block.kind === 'svg' ||
          block.kind === 'html' ||
          block.kind === 'visual'
        "
        class="ai-visual"
      >
        <div class="ai-visual-bar">
          <span class="ai-visual-kind">
            {{
              block.kind === "svg"
                ? "SVG"
                : block.kind === "html"
                  ? "HTML"
                  : "图表"
            }}
          </span>
          <button
            type="button"
            class="ai-visual-btn"
            @click="downloadBlock(block, index)"
          >
            下载
          </button>
          <button type="button" class="ai-visual-btn" @click="copyBlock(block)">
            复制代码
          </button>
        </div>
        <p v-if="tooLarge(block)" class="ai-visual-limit">
          该可视化内容超过 64KB，已停止渲染。
        </p>
        <iframe
          v-else-if="block.kind === 'svg'"
          class="ai-visual-frame"
          :srcdoc="svgDocument(block.code)"
          :style="frameStyle(block.code)"
          sandbox=""
          title="SVG 图示"
        />
        <iframe
          v-else-if="block.kind === 'html'"
          class="ai-visual-frame ai-visual-frame-html"
          :srcdoc="htmlDocument(block.code)"
          style="height: 360px"
          sandbox="allow-scripts"
          title="HTML 图示"
        />
        <iframe
          v-else-if="visualDocument(block.spec)"
          class="ai-visual-frame"
          :srcdoc="visualDocument(block.spec) || ''"
          :style="frameStyle(visualDocument(block.spec) || '')"
          sandbox=""
          title="结构化图表"
        />
        <div v-else class="ai-visual-unsupported">
          <p>暂不支持的图表类型</p>
          <pre><code>{{ JSON.stringify(block.spec, null, 2) }}</code></pre>
        </div>
      </div>
      <pre
        v-else
      ><code :class="block.lang ? 'language-' + block.lang : ''">{{ block.code }}</code></pre>
    </template>
  </div>
  <div v-else class="ai-markdown" />
</template>

<style scoped lang="scss">
.ai-markdown {
  min-width: 0;
  font-size: 14px;
  line-height: 1.7;
  color: var(--el-text-color-primary);
  overflow-wrap: anywhere;
  white-space: normal;

  :deep(> :first-child) {
    margin-top: 0;
  }

  :deep(> :last-child) {
    margin-bottom: 0;
  }

  :deep(.ai-markdown-block > :first-child) {
    margin-top: 0;
  }

  :deep(.ai-markdown-block > :last-child) {
    margin-bottom: 0;
  }

  :deep(p) {
    margin: 0 0 12px;
  }

  :deep(h1),
  :deep(h2),
  :deep(h3),
  :deep(h4),
  :deep(h5),
  :deep(h6) {
    margin: 20px 0 10px;
    font-weight: 600;
    line-height: 1.4;
  }

  :deep(h1) {
    font-size: 1.5em;
  }

  :deep(h2) {
    font-size: 1.3em;
  }

  :deep(h3) {
    font-size: 1.15em;
  }

  :deep(h4),
  :deep(h5),
  :deep(h6) {
    font-size: 1em;
  }

  :deep(ul),
  :deep(ol) {
    padding-left: 1.5em;
    margin: 0 0 12px;
  }

  :deep(ul) {
    list-style: disc;
  }

  :deep(ol) {
    list-style: decimal;
  }

  :deep(li + li) {
    margin-top: 4px;
  }

  :deep(li > p) {
    margin-bottom: 6px;
  }

  :deep(a) {
    color: var(--el-color-primary);
    text-decoration: underline;
    text-underline-offset: 3px;
  }

  :deep(a:focus-visible),
  :deep(.ai-markdown-table:focus-visible) {
    outline: 2px solid var(--el-color-primary);
    outline-offset: 2px;
  }

  :deep(code) {
    padding: 2px 5px;
    font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
    font-size: 0.9em;
    background: var(--el-fill-color);
    border-radius: 4px;
  }

  :deep(pre) {
    max-width: 100%;
    padding: 12px;
    margin: 0 0 12px;
    overflow: auto;
    line-height: 1.5;
    white-space: pre;
    background: var(--el-fill-color-light);
    border: 1px solid var(--el-border-color-lighter);
    border-radius: 6px;
  }

  :deep(pre code) {
    padding: 0;
    font-size: 12px;
    overflow-wrap: normal;
    background: transparent;
    border-radius: 0;
  }

  :deep(blockquote) {
    padding: 2px 12px;
    margin: 0 0 12px;
    color: var(--el-text-color-secondary);
    border-left: 3px solid var(--el-border-color);
  }

  :deep(blockquote > :last-child) {
    margin-bottom: 0;
  }

  :deep(hr) {
    margin: 16px 0;
    border: 0;
    border-top: 1px solid var(--el-border-color);
  }

  :deep(.ai-markdown-table) {
    max-width: 100%;
    margin-bottom: 12px;
    overflow-x: auto;
    border: 1px solid var(--el-border-color-lighter);
    border-radius: 6px;
  }

  :deep(table) {
    width: 100%;
    border-spacing: 0;
    border-collapse: collapse;
  }

  :deep(th),
  :deep(td) {
    min-width: 6em;
    padding: 8px 12px;
    text-align: left;
    vertical-align: top;
    border-bottom: 1px solid var(--el-border-color-lighter);
  }

  :deep(th) {
    font-weight: 600;
    white-space: nowrap;
    background: var(--el-fill-color-light);
  }

  :deep(tbody tr:last-child td) {
    border-bottom: 0;
  }
}

.ai-visual {
  position: relative;
  /* 设计系统的画布固定 680 宽：容器不限宽会把 SVG 拉到整条消息那么宽 */
  max-width: 680px;
  margin: 12px 0;
  overflow: hidden;
  background: #fff;
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 8px;
}

.ai-visual-frame {
  display: block;
  width: 100%;
  background: #fff;
  border: 0;
}

.ai-visual-frame-html {
  height: 360px;
}

.ai-visual-bar {
  position: absolute;
  top: 6px;
  right: 6px;
  z-index: 1;
  display: flex;
  gap: 4px;
  align-items: center;
  padding: 2px 4px;
  background: rgb(255 255 255 / 86%);
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 6px;
  box-shadow: 0 1px 3px rgb(0 0 0 / 8%);
}

.ai-visual-kind {
  padding: 0 4px;
  font-size: 11px;
  color: var(--el-text-color-secondary);
}

.ai-visual-btn {
  padding: 2px 7px;
  font-size: 12px;
  color: var(--el-text-color-regular);
  cursor: pointer;
  background: transparent;
  border: 0;
  border-radius: 4px;

  &:hover {
    color: var(--el-color-primary);
    background: var(--el-fill-color-light);
  }
}

.ai-visual-limit,
.ai-visual-unsupported {
  margin: 12px;
  padding: 10px 12px;
  font-size: 13px;
  color: var(--el-text-color-secondary);
  background: var(--el-fill-color-light);
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 6px;
}

.ai-visual-unsupported p {
  margin: 0 0 8px;
  font-weight: 500;
}

.ai-visual-unsupported pre {
  margin: 0;
}
</style>
