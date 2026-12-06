<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { emitter } from "@/utils/mitt";
import { useNav } from "@/layout/hooks/useNav";
import { useUserStoreHook } from "@/store/modules/user";
import { AIRequestError, aiApi } from "@/api/ai";
import type { TooltipInstance } from "element-plus";
import LogoutCircleRLine from "@iconify-icons/ri/logout-circle-r-line";
import LockPasswordLine from "@iconify-icons/ri/lock-password-line";
import Chat3Line from "@iconify-icons/ri/chat-3-line";
import PlugLine from "@iconify-icons/ri/plug-line";
import {
  PERM_LABELS,
  PERM_TAG,
  summarizeClusterPermissions
} from "@/utils/permission";

defineOptions({
  name: "LayUserMenu"
});

const user = useUserStoreHook();
const { userAvatar, logout, tooltipEffect } = useNav();
const roleTipRef = ref<TooltipInstance>();
const dropdownVisible = ref(false);

/** 打开用户菜单时收起并禁用角色权限提示,避免两个浮层叠在一起 */
const onDropdownVisible = (visible: boolean) => {
  dropdownVisible.value = visible;
  if (visible) roleTipRef.value?.hide();
};

const ROLE_TAG = {
  admin: "danger",
  rw: "warning",
  read: "info",
  none: "info"
} as const;

const tagType = computed(() => ROLE_TAG[user.role] ?? "info");
const displayName = computed(() => user.nickname || user.username);
/** 角色标签悬浮内容:数量最多的权限合并成「其它（N个）」,全部相同显示「全部（N个）」 */
const permissionSummary = computed(() =>
  summarizeClusterPermissions(user.clusterPermissions)
);

/** 启用了 IM 机器人（或已经绑过，方便解除）才显示「绑定 IM 账号」；AI 服务没部署时请求失败，不显示 */
const imBindable = ref(false);
const imBoundCount = ref(0);
const imMenuLabel = computed(() =>
  imBoundCount.value > 0
    ? `绑定 IM 账号（${imBoundCount.value}）`
    : "绑定 IM 账号"
);

const isNotFound = (err: unknown) =>
  (err instanceof AIRequestError && err.status === 404) ||
  (typeof err === "object" &&
    err !== null &&
    "status" in err &&
    (err as { status?: number }).status === 404);

onMounted(() => {
  aiApi
    .imBinding()
    .then(value => {
      imBoundCount.value = value.members.length;
      imBindable.value = value.enabled || !!value.members.length;
    })
    .catch(err => {
      if (!isNotFound(err)) return;
      return aiApi
        .wecomBinding()
        .then(value => {
          imBoundCount.value = value.members.length;
          imBindable.value = value.enabled || !!value.members.length;
        })
        .catch(() => undefined);
    });
});
</script>

<template>
  <el-dropdown trigger="click" @visible-change="onDropdownVisible">
    <span class="kd-user-link navbar-bg-hover select-none">
      <img :src="userAvatar" />
      <p v-if="displayName" class="dark:text-white">{{ displayName }}</p>
      <el-tooltip
        v-if="user.roleLabel"
        ref="roleTipRef"
        :effect="tooltipEffect"
        :disabled="dropdownVisible"
        placement="bottom"
        :show-after="150"
        popper-class="kd-role-perm-popper"
      >
        <template #content>
          <div class="kd-role-perm">
            <div class="kd-role-perm-title">集群权限</div>
            <div
              v-if="permissionSummary.rows.length"
              class="kd-role-perm-list pure-scrollbar"
            >
              <div
                v-for="row in permissionSummary.rows"
                :key="row.label"
                class="kd-role-perm-row"
                :class="{ 'is-aggregated': row.aggregated }"
              >
                <span class="kd-role-perm-name" :title="row.label">
                  {{ row.label }}
                </span>
                <el-tag
                  size="small"
                  :type="PERM_TAG[row.permission]"
                  effect="plain"
                >
                  {{ PERM_LABELS[row.permission] }}
                </el-tag>
              </div>
            </div>
            <div v-else class="kd-role-perm-empty">暂无集群权限</div>
            <div
              v-if="permissionSummary.hiddenCount"
              class="kd-role-perm-hidden"
            >
              另有 {{ permissionSummary.hiddenCount }} 个集群无权限（不可见）
            </div>
          </div>
        </template>
        <el-tag size="small" :type="tagType" effect="plain" class="ml-1">
          {{ user.roleLabel }}
        </el-tag>
      </el-tooltip>
    </span>
    <template #dropdown>
      <el-dropdown-menu class="kd-user-menu">
        <el-dropdown-item disabled>
          {{ user.username }}({{
            user.source === "ldap" ? "LDAP" : "本地"
          }}账号)
        </el-dropdown-item>
        <el-dropdown-item divided @click="emitter.emit('openMcpAccess')">
          <IconifyIconOffline :icon="PlugLine" style="margin: 5px" />
          接入 MCP
        </el-dropdown-item>
        <el-dropdown-item
          v-if="user.canChangePassword"
          @click="emitter.emit('openChangePassword')"
        >
          <IconifyIconOffline :icon="LockPasswordLine" style="margin: 5px" />
          修改口令
        </el-dropdown-item>
        <el-dropdown-item
          v-if="imBindable"
          @click="emitter.emit('openWecomBind')"
        >
          <IconifyIconOffline :icon="Chat3Line" style="margin: 5px" />
          {{ imMenuLabel }}
        </el-dropdown-item>
        <el-dropdown-item divided @click="logout">
          <IconifyIconOffline :icon="LogoutCircleRLine" style="margin: 5px" />
          退出登录
        </el-dropdown-item>
      </el-dropdown-menu>
    </template>
  </el-dropdown>
</template>

<style lang="scss" scoped>
.kd-user-link {
  display: flex;
  align-items: center;
  justify-content: space-around;
  height: 48px;
  padding: 10px;
  color: #000000d9;
  cursor: pointer;

  p {
    margin-left: 8px;
    font-size: 14px;
  }

  img {
    width: 22px;
    height: 22px;
    border-radius: 50%;
  }
}

.kd-user-menu {
  min-width: 140px;
}
</style>

<style lang="scss">
.kd-role-perm-popper {
  max-width: 340px;
}

.kd-role-perm {
  min-width: 200px;
  max-width: 320px;
  font-size: 12px;
  line-height: 20px;

  .kd-role-perm-title {
    margin-bottom: 8px;
    font-size: 13px;
    font-weight: 600;
  }

  .kd-role-perm-list {
    display: flex;
    flex-direction: column;
    gap: 6px;
    max-height: 320px;
    overflow-y: auto;
  }

  /* 全局 .pure-scrollbar 会给一个跟随视口的高度,这里固定为 320px */
  .kd-role-perm-list.pure-scrollbar {
    max-height: 320px;
  }

  .kd-role-perm-row {
    display: flex;
    gap: 16px;
    align-items: center;
    justify-content: space-between;
  }

  .kd-role-perm-row.is-aggregated {
    padding: 4px 6px;
    font-weight: 600;
    background: var(--el-fill-color-light);
    border-radius: 4px;
  }

  .kd-role-perm-name {
    flex: 1;
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .kd-role-perm-empty {
    opacity: 0.65;
  }

  .kd-role-perm-hidden {
    padding-top: 6px;
    margin-top: 8px;
    border-top: 1px solid rgb(128 128 128 / 25%);
    opacity: 0.65;
  }
}
</style>
