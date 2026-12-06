<script setup lang="ts">
import {
  CopyDocument,
  Promotion,
  Refresh,
  Share,
  User
} from "@element-plus/icons-vue";

const visible = defineModel<boolean>({ default: false });

withDefaults(
  defineProps<{
    loginShared: boolean;
    loginLink: string;
    loginBusy?: boolean;
    loginDisabled?: boolean;
    publicShared: boolean;
    publicLink: string;
    publicBusy?: boolean;
    publicDisabled?: boolean;
    publicConfigured?: boolean;
  }>(),
  {
    loginBusy: false,
    loginDisabled: false,
    publicBusy: false,
    publicDisabled: false,
    publicConfigured: true
  }
);

const emit = defineEmits<{
  "update:loginShared": [value: boolean];
  "update:publicShared": [value: boolean];
  copyLogin: [];
  copyPublic: [];
  updatePublic: [];
}>();

function changeLogin(value: string | number | boolean) {
  emit("update:loginShared", !!value);
}

function changePublic(value: string | number | boolean) {
  emit("update:publicShared", !!value);
}
</script>

<template>
  <el-dialog
    v-model="visible"
    class="ai-share-dialog"
    width="min(620px, 94vw)"
    append-to-body
    align-center
    :close-on-click-modal="false"
  >
    <template #header>
      <div class="share-dialog-header">
        <span class="share-dialog-symbol"
          ><el-icon><Share /></el-icon
        ></span>
        <div>
          <div class="share-dialog-title">分享会话</div>
          <div class="share-dialog-subtitle">
            两种方式可以单独开启，也可以同时使用
          </div>
        </div>
      </div>
    </template>

    <p class="share-dialog-lead">
      选择一种或两种分享方式。开关关闭后，对应的链接会立即失效。
    </p>

    <section class="share-card" :class="{ 'is-on': loginShared }">
      <div class="share-card-head">
        <span class="share-card-icon login"
          ><el-icon><User /></el-icon
        ></span>
        <div class="share-card-copy">
          <div class="share-card-title">内网分享</div>
          <p>同事在内网登录 KubeDoor 后凭链接查看，之后的新消息也会同步。</p>
        </div>
        <el-switch
          :model-value="loginShared"
          :loading="loginBusy"
          :disabled="loginDisabled || loginBusy"
          aria-label="开启或关闭内网分享"
          @change="changeLogin"
        />
      </div>
      <div v-if="loginShared" class="share-link-row">
        <el-input
          :model-value="loginLink"
          class="share-link-input"
          readonly
          aria-label="内网分享链接"
        />
        <el-tooltip content="复制链接" placement="top">
          <el-button
            class="copy-button"
            :icon="CopyDocument"
            circle
            :disabled="!loginLink"
            @click="emit('copyLogin')"
          />
        </el-tooltip>
      </div>
      <p v-else class="share-card-hint">开启后生成链接，关闭后链接立即失效。</p>
    </section>

    <section class="share-card" :class="{ 'is-on': publicShared }">
      <div class="share-card-head">
        <span class="share-card-icon public"
          ><el-icon><Promotion /></el-icon
        ></span>
        <div class="share-card-copy">
          <div class="share-card-title">公网分享</div>
          <p>不需要登录，任何拿到链接的人都能查看当前快照。</p>
        </div>
        <el-switch
          :model-value="publicShared"
          :loading="publicBusy"
          :disabled="publicDisabled || publicBusy"
          aria-label="开启或关闭公网分享"
          @change="changePublic"
        />
      </div>
      <div v-if="publicShared" class="share-link-row">
        <el-input
          :model-value="publicLink"
          class="share-link-input"
          readonly
          aria-label="公网分享链接"
        />
        <el-tooltip content="复制公网链接" placement="top">
          <el-button
            class="copy-button"
            :icon="CopyDocument"
            circle
            :disabled="!publicLink"
            @click="emit('copyPublic')"
          />
        </el-tooltip>
        <el-tooltip content="用当前内容更新快照" placement="top">
          <el-button
            class="refresh-button"
            :icon="Refresh"
            circle
            :loading="publicBusy"
            :disabled="publicDisabled"
            @click="emit('updatePublic')"
          />
        </el-tooltip>
      </div>
      <p v-else class="share-card-hint">
        {{
          publicConfigured
            ? "发布后生成公网链接，取消后立即失效。"
            : "管理员还没有配置公网分享，暂不能开启。"
        }}
      </p>
    </section>

    <el-alert
      v-if="publicShared"
      class="share-alert"
      type="warning"
      :closable="false"
      show-icon
      title="公网链接不需要登录，请确认当前内容可以公开"
    />

    <template #footer>
      <div class="share-dialog-footer">
        <span class="share-footer-note">关闭开关后，链接立即失效</span>
        <el-button @click="visible = false">关闭</el-button>
      </div>
    </template>
  </el-dialog>
</template>

<style lang="scss">
.ai-share-dialog {
  @media (width <= 760px) {
    .share-card-head {
      display: grid;
      grid-template-columns: 34px minmax(0, 1fr) auto;
      gap: 10px;
    }

    .share-card-copy {
      flex-basis: auto;
    }

    .share-card-head .el-switch {
      margin-left: 0;
    }
  }

  .el-dialog__header {
    padding-bottom: 8px;
    margin-right: 0;
  }

  .el-dialog__body {
    padding-top: 4px;
  }

  .el-dialog__footer {
    padding-top: 8px;
  }

  .share-dialog-header {
    display: flex;
    gap: 12px;
    align-items: center;
  }

  .share-dialog-symbol {
    display: inline-flex;
    flex-shrink: 0;
    align-items: center;
    justify-content: center;
    width: 38px;
    height: 38px;
    font-size: 19px;
    color: var(--el-color-primary);
    background: var(--el-color-primary-light-9);
    border-radius: 11px;
  }

  .share-dialog-title {
    font-size: 18px;
    font-weight: 600;
    line-height: 1.3;
    color: var(--el-text-color-primary);
  }

  .share-dialog-subtitle {
    margin-top: 2px;
    font-size: 12px;
    color: var(--el-text-color-secondary);
  }

  .share-dialog-lead {
    margin: 0 0 14px;
    font-size: 13px;
    line-height: 1.6;
    color: var(--el-text-color-secondary);
  }

  .share-card {
    padding: 14px 16px;
    margin-bottom: 12px;
    background: var(--el-fill-color-lighter);
    border: 1px solid var(--el-border-color-lighter);
    border-radius: 12px;
    transition:
      border-color 0.2s ease,
      background-color 0.2s ease;

    &.is-on {
      background: var(--el-color-primary-light-9);
      border-color: var(--el-color-primary-light-5);
    }
  }

  .share-card-head {
    display: flex;
    gap: 12px;
    align-items: center;
  }

  .share-card-icon {
    display: inline-flex;
    flex-shrink: 0;
    align-items: center;
    justify-content: center;
    width: 34px;
    height: 34px;
    font-size: 17px;
    color: var(--el-color-primary);
    background: var(--el-bg-color);
    border: 1px solid var(--el-color-primary-light-7);
    border-radius: 10px;

    &.public {
      color: var(--el-color-success);
      border-color: var(--el-color-success-light-7);
    }
  }

  .share-card-copy {
    flex: 1;
    min-width: 0;

    p {
      margin: 3px 0 0;
      font-size: 12px;
      line-height: 1.5;
      color: var(--el-text-color-secondary);
    }
  }

  .share-card-title {
    font-size: 14px;
    font-weight: 600;
    color: var(--el-text-color-primary);
  }

  .share-link-row {
    display: flex;
    gap: 8px;
    align-items: center;
    margin-top: 12px;
  }

  .share-link-input {
    flex: 1;
    min-width: 0;

    .el-input__inner {
      font-family: var(--el-font-family-mono, monospace);
      font-size: 12px;
    }
  }

  .copy-button,
  .refresh-button {
    flex-shrink: 0;
  }

  .copy-button {
    color: var(--el-color-primary);
    border-color: var(--el-color-primary-light-5);

    &:hover {
      color: var(--el-color-primary);
      background: var(--el-color-primary-light-9);
      border-color: var(--el-color-primary);
    }
  }

  .refresh-button {
    color: var(--el-text-color-secondary);
    border-color: var(--el-border-color);

    &:hover {
      color: var(--el-color-primary);
      background: var(--el-color-primary-light-9);
      border-color: var(--el-color-primary);
    }
  }

  .share-card-hint {
    margin: 8px 0 0;
    font-size: 12px;
    color: var(--el-text-color-placeholder);
  }

  .share-alert {
    margin: 0 0 4px;
  }

  .share-dialog-footer {
    display: flex;
    align-items: center;
    justify-content: space-between;
  }

  .share-footer-note {
    font-size: 12px;
    color: var(--el-text-color-secondary);
  }
}
</style>
