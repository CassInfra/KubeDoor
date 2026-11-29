<script setup lang="ts">
import { computed, onMounted, reactive, ref } from "vue";
import { ElMessage } from "element-plus";
import dayjs from "dayjs";
import {
  aiApi,
  type TencentCloudConfig,
  type TencentCloudInput
} from "@/api/ai";

const loading = ref(false);
const saving = ref(false);
const testing = ref(false);
const loaded = ref(false);
const config = ref<TencentCloudConfig | null>(null);
const testResult = ref("");
const form = reactive({
  enabled: false,
  secret_id: "",
  secret_key: "",
  region: "ap-guangzhou"
});

const formatTime = (value: string | null | undefined) =>
  value ? dayjs(value).format("YYYY-MM-DD HH:mm") : "";

const configured = computed(
  () => !!config.value?.secret_id_set && !!config.value?.secret_key_set
);
const statusType = computed(() =>
  config.value?.enabled ? "success" : configured.value ? "info" : "warning"
);
const statusText = computed(() => {
  if (config.value?.enabled) return "已启用";
  if (configured.value) return "已保存，未启用";
  return "尚未配置";
});

function fill(value: TencentCloudConfig) {
  config.value = value;
  form.enabled = value.enabled;
  form.secret_id = "";
  form.secret_key = "";
  form.region = value.region || "ap-guangzhou";
  loaded.value = true;
}

function payload(): TencentCloudInput {
  const data: TencentCloudInput = { enabled: form.enabled };
  if (form.secret_id.trim()) data.secret_id = form.secret_id.trim();
  if (form.secret_key.trim()) data.secret_key = form.secret_key.trim();
  data.region = form.region.trim() || "ap-guangzhou";
  return data;
}

function canSubmit(): boolean {
  if (!loaded.value) {
    ElMessage.warning("配置还没读取成功，请刷新后重试。");
    return false;
  }
  if (
    form.enabled &&
    !configured.value &&
    (!form.secret_id.trim() || !form.secret_key.trim())
  ) {
    ElMessage.warning(
      "开启腾讯云数据库 Skill 需要填写 SecretId 和 SecretKey。"
    );
    return false;
  }
  return true;
}

async function load() {
  loading.value = true;
  testResult.value = "";
  try {
    fill(await aiApi.tencentCloudConfig());
  } catch (error) {
    ElMessage.error(
      error instanceof Error ? error.message : "读取腾讯云凭证失败"
    );
  } finally {
    loading.value = false;
  }
}

async function save() {
  if (!canSubmit()) return;
  saving.value = true;
  try {
    fill(await aiApi.saveTencentCloud(payload()));
    testResult.value = "";
    ElMessage.success("腾讯云凭证已保存，已立即生效。");
  } catch (error) {
    ElMessage.error(
      error instanceof Error ? error.message : "保存腾讯云凭证失败"
    );
  } finally {
    saving.value = false;
  }
}

async function test() {
  if (!canSubmit()) return;
  testing.value = true;
  testResult.value = "";
  try {
    const result = await aiApi.testTencentCloud(payload());
    const detail = [
      result.account_id ? `账号 ${result.account_id}` : "",
      result.user_id ? `身份 ${result.user_id}` : ""
    ].filter(Boolean);
    testResult.value = `${result.message || "连接成功"}${
      detail.length ? `：${detail.join("，")}` : ""
    }`;
    ElMessage.success("腾讯云连接成功。");
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : "测试失败");
  } finally {
    testing.value = false;
  }
}

onMounted(load);
</script>

<template>
  <div v-loading="loading" class="tencent-cloud">
    <div class="panel-heading">
      <div>
        <h3>腾讯云凭证</h3>
        <p>
          管理员填写腾讯云 API 的 SecretId / SecretKey，开启后 AI
          助手可以使用「腾讯云数据库排障」Skill：通过 tccli 查询和排查云数据库
          MySQL、PostgreSQL、TDSQL-C、SQL Server、Redis、MongoDB、TDSQL 等，以及
          DTS 迁移、DBbrain 诊断和备份审计。
        </p>
      </div>
      <el-tag :type="statusType" effect="plain">{{ statusText }}</el-tag>
    </div>

    <el-alert
      type="info"
      :closable="false"
      show-icon
      class="panel-alert"
      title="凭证用 AES-GCM 加密后存入数据库，只在 kubedoor-ai 容器内以环境变量传给 tccli；不会写入日志、不会回显，也不会进入模型上下文。关闭开关后立即失效。"
    />
    <el-alert
      v-if="testResult"
      type="success"
      :closable="false"
      show-icon
      class="panel-alert"
      :title="testResult"
    />

    <section class="settings-section">
      <div class="section-heading">
        <div>
          <h4>API 密钥</h4>
          <p>
            在腾讯云「访问管理 → API
            密钥管理」里创建，建议使用只有数据库产品权限的子账号密钥。
            <span v-if="config?.updated_at">
              最近更新：{{ formatTime(config.updated_at) }}
            </span>
            <span v-if="config?.updated_by">（{{ config.updated_by }}）</span>
          </p>
        </div>
      </div>

      <el-form label-width="150px" class="config-form">
        <el-form-item label="启用腾讯云 Skill">
          <el-switch
            v-model="form.enabled"
            active-text="开启"
            inactive-text="关闭"
          />
          <div class="field-tip">
            开启后 AI 助手会看到「腾讯云数据库排障」Skill；关闭后该 Skill
            立即不可用，已保存的密钥保留，下次开启不用重新填写。
          </div>
        </el-form-item>

        <el-form-item label="SecretId" required>
          <el-input
            v-model="form.secret_id"
            autocomplete="off"
            :placeholder="
              configured
                ? '已保存，留空保持不变'
                : '请输入 SecretId，例如 AKID...'
            "
          />
        </el-form-item>

        <el-form-item label="SecretKey" required>
          <el-input
            v-model="form.secret_key"
            type="password"
            show-password
            autocomplete="new-password"
            :placeholder="
              configured ? '已保存，留空保持不变' : '请输入 SecretKey'
            "
          />
        </el-form-item>

        <el-form-item label="默认地域">
          <el-input
            v-model="form.region"
            placeholder="ap-guangzhou"
            autocomplete="off"
          />
          <div class="field-tip">
            tccli 命令不带 --region
            时使用这个地域；用户在对话里明确指定地域时以用户为准。
          </div>
        </el-form-item>

        <div class="form-actions">
          <el-button :loading="testing" :disabled="saving" @click="test"
            >测试连接</el-button
          >
          <el-button
            type="primary"
            :loading="saving"
            :disabled="testing"
            @click="save"
            >保存</el-button
          >
        </div>
      </el-form>
    </section>

    <section class="settings-section">
      <div class="section-heading">
        <div>
          <h4>开启后能做什么</h4>
          <p>
            权限在「权限与审批 →
            腾讯云」里单独配置：只读查询默认所有权限级别都能用、不审批；变更默认只有管理员、要审批。
          </p>
        </div>
      </div>
      <ul class="rule-list">
        <li>
          🐬 关系型数据库：MySQL / PostgreSQL / TDSQL-C / SQL Server / MariaDB
          的连接、性能、慢查询、备份回档、参数、扩缩容、只读实例。
        </li>
        <li>
          🧠 NoSQL / 缓存：Redis / MongoDB / 向量数据库 / KeeWiDB
          的连接、性能、扩缩容。
        </li>
        <li>🇨🇳 国产分布式数据库：TDSQL / TDSQL Boundless / MariaDB。</li>
        <li>
          🔄 数据库工具链：DTS 迁移同步、DBbrain 诊断、备份服务、审计服务。
        </li>
        <li>
          安全边界：只开放数据库相关 tccli 服务；凭证不能在对话里使用，也不能被
          tccli 参数覆盖。
        </li>
      </ul>
    </section>
  </div>
</template>

<style scoped>
.tencent-cloud {
  display: grid;
  gap: 16px;
}

.panel-heading {
  display: flex;
  gap: 16px;
  align-items: flex-start;
  justify-content: space-between;
}

.panel-heading h3 {
  margin: 0;
  font-size: 18px;
  font-weight: 600;
}

.panel-heading p {
  max-width: 960px;
  margin: 6px 0 0;
  line-height: 1.7;
  color: var(--el-text-color-secondary);
}

.panel-alert {
  border-radius: 10px;
}

.settings-section {
  padding: 16px 18px;
  background: var(--el-bg-color);
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 14px;
}

.section-heading {
  margin-bottom: 14px;
}

.section-heading h4 {
  margin: 0;
  font-size: 15px;
  font-weight: 600;
}

.section-heading p {
  margin: 5px 0 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--el-text-color-secondary);
}

.config-form {
  max-width: 780px;
}

.field-tip {
  margin-top: 4px;
  font-size: 12px;
  line-height: 1.6;
  color: var(--el-text-color-secondary);
}

.form-actions {
  display: flex;
  gap: 8px;
  justify-content: flex-end;
}

.rule-list {
  padding-left: 20px;
  margin: 0;
  font-size: 13px;
  line-height: 1.9;
  color: var(--el-text-color-regular);
}

@media (width <= 640px) {
  .panel-heading {
    flex-direction: column;
  }

  .settings-section {
    padding: 14px;
  }

  :deep(.el-form-item) {
    display: block;
  }

  :deep(.el-form-item__label) {
    width: 100% !important;
    text-align: left;
  }
}
</style>
