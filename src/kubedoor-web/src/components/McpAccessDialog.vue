<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from "vue";
import dayjs from "dayjs";
import { ElMessage, ElMessageBox } from "element-plus";
import { Close } from "@element-plus/icons-vue";
import { copyTextToClipboard } from "@pureadmin/utils";
import PlugLine from "@iconify-icons/ri/plug-line";
import { emitter } from "@/utils/mitt";
import {
  createMcpTokenApi,
  fetchMcpTokenApi,
  revokeMcpTokenApi,
  type McpTokenStatus
} from "@/api/auth";

defineOptions({ name: "McpAccessDialog" });

const visible = ref(false);
const loading = ref(false);
const generating = ref(false);
const revoking = ref(false);
const status = ref<McpTokenStatus | null>(null);
/** 明文 Token 只在生成/轮换后的这一次展示,关掉弹窗就没了 */
const token = ref("");
const createdJustNow = ref(false);
const activeTab = ref("json");

const origin = window.location.origin;
const baseUrl = `${origin}/mcp`;
const tokenOrPlaceholder = computed(() => token.value || "<你的 MCP Token>");

const statusText = computed(() => {
  if (!status.value?.exists) return "尚未生成";
  return `已启用 · ${formatTime(status.value.created_at)}`;
});
const lastUsedText = computed(() =>
  status.value?.last_used_at
    ? formatTime(status.value.last_used_at)
    : "还没使用过"
);

const jsonConfig = computed(() =>
  JSON.stringify(
    {
      mcpServers: {
        kubedoor: {
          url: baseUrl,
          headers: { Authorization: `Bearer ${tokenOrPlaceholder.value}` }
        }
      }
    },
    null,
    2
  )
);

const claudeCommand = computed(
  () =>
    `claude mcp add --transport http kubedoor ${baseUrl} \\\n  --header "Authorization: Bearer ${tokenOrPlaceholder.value}"`
);

const curlCommand = computed(
  () =>
    `curl -N ${baseUrl} \\\n  -H "Authorization: Bearer ${tokenOrPlaceholder.value}" \\\n  -H "Content-Type: application/json" \\\n  -H "Accept: application/json, text/event-stream" \\\n  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"curl","version":"1"}}}'`
);

const currentSnippet = computed(() => {
  if (activeTab.value === "claude") return claudeCommand.value;
  if (activeTab.value === "curl") return curlCommand.value;
  return jsonConfig.value;
});

function formatTime(value: string | null | undefined) {
  return value ? dayjs(value).format("YYYY-MM-DD HH:mm") : "—";
}

async function copy(text: string, label = "已复制") {
  try {
    await copyTextToClipboard(text);
    ElMessage.success(label);
  } catch {
    ElMessage.error("复制失败，请手动选择");
  }
}

function open() {
  token.value = "";
  createdJustNow.value = false;
  activeTab.value = "json";
  visible.value = true;
  void load();
}

async function load() {
  loading.value = true;
  try {
    const res = await fetchMcpTokenApi();
    status.value = res?.data ?? null;
  } catch {
    status.value = null;
  } finally {
    loading.value = false;
  }
}

async function generate() {
  if (status.value?.exists) {
    try {
      await ElMessageBox.confirm(
        "重新生成后旧 Token 立即失效，正在使用旧 Token 的客户端需要更新。",
        "重新生成 MCP Token",
        {
          type: "warning",
          confirmButtonText: "重新生成",
          cancelButtonText: "取消"
        }
      );
    } catch {
      return;
    }
  }
  generating.value = true;
  try {
    const res = await createMcpTokenApi();
    token.value = res?.data?.token ?? "";
    createdJustNow.value = true;
    status.value = {
      exists: true,
      created_at: res?.data?.created_at ?? new Date().toISOString(),
      last_used_at: null
    };
    ElMessage.success("MCP Token 已生成");
  } catch {
    // 错误提示由 http 统一弹出
  } finally {
    generating.value = false;
  }
}

async function revoke() {
  try {
    await ElMessageBox.confirm(
      "撤销后所有使用这个 Token 的 MCP 客户端会立即无法访问。",
      "撤销 MCP Token",
      { type: "warning", confirmButtonText: "撤销", cancelButtonText: "取消" }
    );
  } catch {
    return;
  }
  revoking.value = true;
  try {
    await revokeMcpTokenApi();
    token.value = "";
    createdJustNow.value = false;
    status.value = { exists: false, created_at: null, last_used_at: null };
    ElMessage.success("MCP Token 已撤销");
  } catch {
    // 错误提示由 http 统一弹出
  } finally {
    revoking.value = false;
  }
}

emitter.on("openMcpAccess", open);
onBeforeUnmount(() => emitter.off("openMcpAccess", open));
</script>

<template>
  <el-dialog
    v-model="visible"
    width="min(960px, 94vw)"
    align-center
    append-to-body
    destroy-on-close
    :show-close="false"
    class="mcp-access-dialog"
  >
    <template #header>
      <div class="mcp-hero">
        <div class="mcp-hero-orb mcp-hero-orb-a" />
        <div class="mcp-hero-orb mcp-hero-orb-b" />
        <div class="mcp-hero-main">
          <div class="mcp-hero-icon">
            <IconifyIconOffline :icon="PlugLine" />
          </div>
          <div class="mcp-hero-copy">
            <div class="mcp-eyebrow">MCP · KUBE DOOR</div>
            <h3>接入 MCP</h3>
            <p>
              用你自己的独立 Token，把花折 AI 接到 Claude Desktop、Cursor
              等客户端。
            </p>
          </div>
          <el-tag class="mcp-hero-tag" effect="dark" round>独立 Token</el-tag>
        </div>
        <button
          class="mcp-hero-close"
          type="button"
          aria-label="关闭"
          @click="visible = false"
        >
          <el-icon><Close /></el-icon>
        </button>
      </div>
    </template>

    <div v-loading="loading" class="mcp-body">
      <!-- Token -->
      <section class="mcp-card mcp-token-card">
        <div class="mcp-card-head">
          <div>
            <div class="mcp-card-title">你的 MCP Token</div>
            <div class="mcp-card-sub">
              只用于 MCP 客户端，不能用来登录 Web；随时可以重新生成或撤销。
            </div>
          </div>
          <el-tag
            :type="status?.exists ? 'success' : 'info'"
            effect="plain"
            round
          >
            {{ status?.exists ? "已启用" : "未生成" }}
          </el-tag>
        </div>

        <div v-if="createdJustNow && token" class="mcp-token-reveal">
          <div class="mcp-reveal-label">
            <span>新生成的 Token（只显示这一次）</span>
            <el-button
              size="small"
              type="primary"
              plain
              @click="copy(token, 'Token 已复制')"
            >
              复制
            </el-button>
          </div>
          <code class="mcp-token-code">{{ token }}</code>
          <div class="mcp-reveal-warning">
            请立即保存到密码管理器；关闭弹窗后无法再查看，只能重新生成。
          </div>
        </div>

        <div v-else-if="status?.exists" class="mcp-token-status">
          <div class="mcp-status-line">
            <span class="mcp-live-dot" />
            <span>Token 已启用</span>
          </div>
          <div class="mcp-meta">
            <span>{{ statusText }}</span>
            <span>最近使用：{{ lastUsedText }}</span>
          </div>
          <div class="mcp-actions">
            <el-button :loading="generating" @click="generate">
              重新生成
            </el-button>
            <el-button type="danger" plain :loading="revoking" @click="revoke">
              撤销
            </el-button>
          </div>
        </div>

        <div v-else class="mcp-token-empty">
          <div class="mcp-empty-icon">🔑</div>
          <div class="mcp-empty-copy">
            <div class="mcp-empty-title">还没有 MCP Token</div>
            <div class="mcp-empty-sub">
              生成后把 Token 填到客户端的 Authorization 头里。
            </div>
          </div>
          <el-button type="primary" :loading="generating" @click="generate">
            生成 MCP Token
          </el-button>
        </div>
      </section>

      <!-- 地址 + 请求头 -->
      <div class="mcp-grid">
        <section class="mcp-card">
          <div class="mcp-step">01</div>
          <div class="mcp-card-title">接入地址</div>
          <div class="mcp-endpoint">
            <code>{{ baseUrl }}</code>
            <el-button link type="primary" @click="copy(baseUrl, '地址已复制')">
              复制
            </el-button>
          </div>
          <div class="mcp-card-sub">
            推荐 Streamable HTTP；旧客户端可把 <code>/mcp</code> 换成
            <code>/sse</code>。
          </div>
        </section>

        <section class="mcp-card">
          <div class="mcp-step">02</div>
          <div class="mcp-card-title">请求头</div>
          <div class="mcp-endpoint">
            <code>Authorization: Bearer {{ tokenOrPlaceholder }}</code>
          </div>
          <div class="mcp-card-sub">
            Token 会继承你的集群权限，并受「MCP权限与审批」约束。
          </div>
        </section>
      </div>

      <!-- 客户端配置 -->
      <section class="mcp-card">
        <div class="mcp-card-head">
          <div>
            <div class="mcp-card-title">客户端配置</div>
            <div class="mcp-card-sub">
              已经填好你的接入地址；生成 Token 后会自动填入，复制即可使用。
            </div>
          </div>
          <el-radio-group v-model="activeTab" size="small">
            <el-radio-button value="json">JSON 配置</el-radio-button>
            <el-radio-button value="claude">Claude Code</el-radio-button>
            <el-radio-button value="curl">curl 测试</el-radio-button>
          </el-radio-group>
        </div>
        <el-alert
          v-if="status?.exists && !token"
          type="info"
          :closable="false"
          show-icon
          title="当前 Token 的明文不可查看；需要填入客户端时请点「重新生成」，新 Token 会显示在这里。"
          class="mcp-config-hint"
        />
        <div class="mcp-code-block">
          <el-button
            class="mcp-copy"
            size="small"
            type="primary"
            plain
            @click="copy(currentSnippet, '配置已复制')"
          >
            复制
          </el-button>
          <pre><code>{{ currentSnippet }}</code></pre>
        </div>
      </section>

      <!-- 说明 -->
      <div class="mcp-notes">
        <div class="mcp-note">
          <div class="mcp-note-icon">🛡️</div>
          <div>
            <b>继承你的权限</b>
            <span>没有权限的集群，MCP 里完全看不到。</span>
          </div>
        </div>
        <div class="mcp-note">
          <div class="mcp-note-icon">🧾</div>
          <div>
            <b>受 MCP 权限约束</b>
            <span>工具类别、读写和审批由「MCP权限与审批」决定。</span>
          </div>
        </div>
        <div class="mcp-note">
          <div class="mcp-note-icon">🔁</div>
          <div>
            <b>随时撤销</b>
            <span>重新生成或撤销后，旧 Token 立即失效。</span>
          </div>
        </div>
      </div>
    </div>

    <template #footer>
      <div class="mcp-footer">
        <span>Token 只用于 MCP，不会授予 Web 登录能力。</span>
        <el-button @click="visible = false">关闭</el-button>
      </div>
    </template>
  </el-dialog>
</template>

<style lang="scss">
.mcp-access-dialog {
  overflow: hidden;
  border-radius: 18px;

  .el-dialog__header {
    padding: 0;
    margin: 0;
  }

  .el-dialog__body {
    padding: 0;
  }

  .el-dialog__footer {
    padding: 0;
  }
}
</style>

<style lang="scss" scoped>
.mcp-hero {
  position: relative;
  display: flex;
  align-items: center;
  padding: 22px 26px;
  overflow: hidden;
  color: #fff;
  background:
    radial-gradient(
      circle at 85% 20%,
      rgb(255 255 255 / 18%) 0,
      transparent 35%
    ),
    linear-gradient(135deg, #4f46e5 0%, #7c3aed 45%, #db2777 100%);
}

.mcp-hero-orb {
  position: absolute;
  border-radius: 50%;
  filter: blur(2px);
  pointer-events: none;
}

.mcp-hero-orb-a {
  top: -40px;
  right: 80px;
  width: 160px;
  height: 160px;
  background: rgb(255 255 255 / 10%);
}

.mcp-hero-orb-b {
  right: -30px;
  bottom: -60px;
  width: 130px;
  height: 130px;
  background: rgb(255 255 255 / 8%);
}

.mcp-hero-main {
  position: relative;
  z-index: 1;
  display: flex;
  flex: 1;
  gap: 14px;
  align-items: center;
  min-width: 0;
}

.mcp-hero-icon {
  display: flex;
  flex: none;
  align-items: center;
  justify-content: center;
  width: 46px;
  height: 46px;
  font-size: 24px;
  color: #fff;
  background: rgb(255 255 255 / 16%);
  border: 1px solid rgb(255 255 255 / 22%);
  border-radius: 14px;
  backdrop-filter: blur(8px);
}

.mcp-hero-copy {
  min-width: 0;

  h3 {
    margin: 2px 0 3px;
    font-size: 22px;
    font-weight: 700;
    letter-spacing: 0.2px;
  }

  p {
    margin: 0;
    font-size: 13px;
    line-height: 1.6;
    color: rgb(255 255 255 / 82%);
  }
}

.mcp-eyebrow {
  font-size: 10px;
  font-weight: 700;
  letter-spacing: 2px;
  color: rgb(255 255 255 / 62%);
}

.mcp-hero-tag {
  flex: none;
  margin-left: auto;
  color: #fff;
  background: rgb(255 255 255 / 14%);
  border-color: rgb(255 255 255 / 22%);
}

.mcp-hero-close {
  position: relative;
  z-index: 2;
  display: flex;
  flex: none;
  align-items: center;
  justify-content: center;
  width: 30px;
  height: 30px;
  margin-left: 12px;
  color: rgb(255 255 255 / 82%);
  cursor: pointer;
  background: rgb(255 255 255 / 12%);
  border: 0;
  border-radius: 50%;
  transition: background 0.2s ease;

  &:hover {
    color: #fff;
    background: rgb(255 255 255 / 22%);
  }
}

.mcp-body {
  display: flex;
  flex-direction: column;
  gap: 14px;
  max-height: min(68vh, 760px);
  padding: 18px 22px 20px;
  overflow-y: auto;
  background: var(--el-fill-color-lighter);
}

.mcp-card {
  position: relative;
  padding: 16px 18px;
  background: var(--el-bg-color);
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 14px;
  box-shadow: 0 6px 20px rgb(15 23 42 / 4%);
}

.mcp-card-head {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  align-items: flex-start;
  justify-content: space-between;
}

.mcp-card-title {
  font-size: 14px;
  font-weight: 700;
  color: var(--el-text-color-primary);
}

.mcp-card-sub {
  margin-top: 4px;
  font-size: 12px;
  line-height: 1.6;
  color: var(--el-text-color-secondary);

  code {
    padding: 1px 5px;
    font-family: var(--el-font-family-mono, monospace);
    font-size: 11px;
    color: var(--el-color-primary);
    background: var(--el-color-primary-light-9);
    border-radius: 4px;
  }
}

.mcp-token-reveal {
  position: relative;
  padding: 14px 16px;
  margin-top: 14px;
  overflow: hidden;
  background: linear-gradient(135deg, #0f172a, #1e1b4b);
  border: 1px solid rgb(129 140 248 / 35%);
  border-radius: 12px;
  animation: mcp-fade-up 0.35s ease;
}

.mcp-reveal-label {
  display: flex;
  gap: 10px;
  align-items: center;
  justify-content: space-between;
  font-size: 12px;
  color: #c7d2fe;
}

.mcp-token-code {
  display: block;
  margin: 10px 0 8px;
  font-family: var(--el-font-family-mono, monospace);
  font-size: 13px;
  line-height: 1.7;
  color: #f8fafc;
  word-break: break-all;
  user-select: all;
}

.mcp-reveal-warning {
  font-size: 11px;
  line-height: 1.6;
  color: #fbbf24;
}

.mcp-token-status {
  display: flex;
  flex-wrap: wrap;
  gap: 10px 16px;
  align-items: center;
  margin-top: 14px;
  padding: 14px 16px;
  background: var(--el-color-success-light-9);
  border: 1px solid var(--el-color-success-light-7);
  border-radius: 12px;
}

.mcp-status-line {
  display: flex;
  gap: 8px;
  align-items: center;
  font-size: 13px;
  font-weight: 700;
  color: var(--el-color-success);
}

.mcp-live-dot {
  width: 8px;
  height: 8px;
  background: var(--el-color-success);
  border-radius: 50%;
  box-shadow: 0 0 0 4px var(--el-color-success-light-8);
  animation: mcp-pulse 2s ease-in-out infinite;
}

.mcp-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 16px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.mcp-actions {
  display: flex;
  gap: 8px;
  margin-left: auto;
}

.mcp-token-empty {
  display: flex;
  flex-wrap: wrap;
  gap: 12px;
  align-items: center;
  margin-top: 14px;
  padding: 16px;
  background: var(--el-fill-color-light);
  border: 1px dashed var(--el-border-color);
  border-radius: 12px;
}

.mcp-empty-icon {
  display: flex;
  flex: none;
  align-items: center;
  justify-content: center;
  width: 40px;
  height: 40px;
  font-size: 20px;
  background: var(--el-color-primary-light-9);
  border-radius: 12px;
}

.mcp-empty-copy {
  flex: 1;
  min-width: 160px;
}

.mcp-empty-title {
  font-size: 13px;
  font-weight: 700;
  color: var(--el-text-color-primary);
}

.mcp-empty-sub {
  margin-top: 2px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.mcp-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 14px;
}

.mcp-step {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  height: 20px;
  padding: 0 7px;
  margin-bottom: 8px;
  font-family: var(--el-font-family-mono, monospace);
  font-size: 10px;
  font-weight: 700;
  color: var(--el-color-primary);
  background: var(--el-color-primary-light-9);
  border-radius: 6px;
}

.mcp-endpoint {
  display: flex;
  gap: 8px;
  align-items: center;
  justify-content: space-between;
  margin-top: 8px;
  padding: 8px 10px;
  overflow: hidden;
  background: var(--el-fill-color-light);
  border-radius: 8px;

  code {
    overflow: hidden;
    font-family: var(--el-font-family-mono, monospace);
    font-size: 12px;
    color: var(--el-text-color-primary);
    text-overflow: ellipsis;
    white-space: nowrap;
  }
}

.mcp-config-hint {
  margin-top: 10px;
}

.mcp-code-block {
  position: relative;
  margin-top: 12px;
  overflow: hidden;
  background: #0f172a;
  border-radius: 12px;

  pre {
    max-height: 260px;
    margin: 0;
    padding: 38px 18px 16px;
    overflow: auto;
  }

  code {
    font-family: var(--el-font-family-mono, monospace);
    font-size: 12px;
    line-height: 1.7;
    color: #e2e8f0;
    white-space: pre;
  }
}

.mcp-copy {
  position: absolute;
  top: 10px;
  right: 10px;
  z-index: 1;
}

.mcp-notes {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 10px;
}

.mcp-note {
  display: flex;
  gap: 10px;
  align-items: flex-start;
  padding: 12px 14px;
  background: var(--el-bg-color);
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 12px;

  b {
    display: block;
    font-size: 12px;
    color: var(--el-text-color-primary);
  }

  span {
    display: block;
    margin-top: 2px;
    font-size: 11px;
    line-height: 1.6;
    color: var(--el-text-color-secondary);
  }
}

.mcp-note-icon {
  flex: none;
  font-size: 16px;
  line-height: 1.4;
}

.mcp-footer {
  display: flex;
  gap: 12px;
  align-items: center;
  justify-content: space-between;
  padding: 12px 22px;
  background: var(--el-bg-color);
  border-top: 1px solid var(--el-border-color-lighter);

  span {
    font-size: 12px;
    color: var(--el-text-color-secondary);
  }
}

@keyframes mcp-fade-up {
  from {
    opacity: 0;
    transform: translateY(6px);
  }

  to {
    opacity: 1;
    transform: none;
  }
}

@keyframes mcp-pulse {
  0%,
  100% {
    opacity: 1;
  }

  50% {
    opacity: 0.55;
  }
}

@media (max-width: 768px) {
  .mcp-hero {
    padding: 18px;
  }

  .mcp-hero-main {
    gap: 10px;
  }

  .mcp-hero-icon {
    width: 38px;
    height: 38px;
    font-size: 20px;
  }

  .mcp-hero-copy h3 {
    font-size: 18px;
  }

  .mcp-hero-copy p {
    font-size: 12px;
  }

  .mcp-hero-tag {
    display: none;
  }

  .mcp-body {
    max-height: 70vh;
    padding: 14px;
  }

  .mcp-grid,
  .mcp-notes {
    grid-template-columns: 1fr;
  }

  .mcp-actions {
    width: 100%;
    margin-left: 0;
  }

  .mcp-token-empty {
    align-items: flex-start;
  }

  .mcp-token-empty .el-button {
    width: 100%;
  }

  .mcp-footer {
    padding: 12px 14px;
  }
}
</style>
