// 屏蔽页的剩余时间、进度文案:当前时间由调用方传入(页面上每秒走动的那个),都是纯函数
import type { InjectionKey, Ref } from "vue";
import dayjs from "dayjs";
import type { SilenceRule } from "@/api/silence";

/**
 * 屏蔽页共享的当前时间(毫秒,每秒走动)。由页面 provide,剩余时间单元格(SilenceRemain)在自己里面读,
 * 时间走动时只重渲染这些小组件,不重渲染整张表
 */
export const SILENCE_NOW: InjectionKey<Ref<number>> = Symbol("silence-now");

export const humanize = (seconds: number) => {
  const abs = Math.max(0, Math.floor(seconds));
  const d = Math.floor(abs / 86400);
  const h = Math.floor((abs % 86400) / 3600);
  const m = Math.floor((abs % 3600) / 60);
  const s = abs % 60;
  if (d > 0) return `${d}天${h}小时`;
  if (h > 0) return `${h}小时${m}分`;
  if (m > 0) return `${m}分${s}秒`;
  return `${s}秒`;
};

export const remainText = (row: SilenceRule, now: number) => {
  if (!row.ends_at) return "长期有效";
  const remain = (dayjs(row.ends_at).valueOf() - now) / 1000;
  return remain <= 0 ? "即将过期" : `还剩 ${humanize(remain)}`;
};

export const pendingText = (row: SilenceRule, now: number) =>
  humanize((dayjs(row.starts_at).valueOf() - now) / 1000);

/** 已解除的文案和时间无关(不用读每秒走动的时间) */
export const revokedText = (row: SilenceRule) => {
  const by = row.revoked_by ? `由 ${row.revoked_by} ` : "";
  return `${by}已解除`;
};

/** 已过期多久 */
export const expiredText = (row: SilenceRule, now: number) => {
  if (!row.ends_at) return "已结束";
  return `已过期 ${humanize((now - dayjs(row.ends_at).valueOf()) / 1000)}`;
};

export const endedText = (row: SilenceRule, now: number) =>
  row.status === "revoked" ? revokedText(row) : expiredText(row, now);

export const elapsedPercent = (row: SilenceRule, now: number) => {
  if (!row.ends_at) return 0;
  const start = dayjs(row.starts_at).valueOf();
  const end = dayjs(row.ends_at).valueOf();
  if (end <= start) return 100;
  const pct = ((now - start) / (end - start)) * 100;
  return Math.min(100, Math.max(0, Math.round(pct)));
};

// 越接近结束越醒目，提醒运维该规则快要失效
export const elapsedColor = (pct: number) => {
  if (pct >= 90) return "#F56C6C";
  if (pct >= 70) return "#E6A23C";
  return "#67C23A";
};
