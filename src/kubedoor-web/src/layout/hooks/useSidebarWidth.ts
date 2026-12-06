import { ref } from "vue";
import { storageLocal } from "@pureadmin/utils";
import { responsiveStorageNameSpace } from "@/config";

/** 侧边栏展开时的默认宽度（原 210px 的一半） */
export const SIDEBAR_DEFAULT_WIDTH = 105;
export const SIDEBAR_MIN_WIDTH = 88;
export const SIDEBAR_MAX_WIDTH = 360;

const width = ref<number | null>(null);
const isResizing = ref(false);

function storageKey() {
  return `${responsiveStorageNameSpace()}sidebar-width`;
}

function readStoredWidth() {
  const value = Number(storageLocal().getItem(storageKey()));
  if (
    Number.isFinite(value) &&
    value >= SIDEBAR_MIN_WIDTH &&
    value <= SIDEBAR_MAX_WIDTH
  ) {
    return Math.round(value);
  }
  return SIDEBAR_DEFAULT_WIDTH;
}

/**
 * 侧边栏宽度（展开状态）。
 * 支持拖拽调节，并持久化到本地存储。
 */
export function useSidebarWidth() {
  if (width.value === null) {
    width.value = readStoredWidth();
  }

  /** persist 为 false 时只改宽度不写本地存储(拖动过程中) */
  function setWidth(value: number, persist = true) {
    width.value = Math.min(
      SIDEBAR_MAX_WIDTH,
      Math.max(SIDEBAR_MIN_WIDTH, Math.round(value))
    );
    if (persist) storageLocal().setItem(storageKey(), width.value);
  }

  function resetWidth() {
    setWidth(SIDEBAR_DEFAULT_WIDTH);
  }

  return { width, isResizing, setWidth, resetWidth };
}
