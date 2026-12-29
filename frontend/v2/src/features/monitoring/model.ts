import type { LogPageResponse, LogRecord } from "@/shared/api/types";

/** G5.12：实时预览合并后只保留最近 400 条。 */
const LOG_PREVIEW_LIMIT = 400;

export function uptime(seconds: number) {
  if (seconds < 60) return `${seconds} 秒`;
  const hours = Math.floor(seconds / 3600);
  if (hours >= 24) return `${Math.floor(hours / 24)} 天 ${hours % 24} 小时`;
  return `${hours} 小时 ${Math.floor(seconds / 60) % 60} 分`;
}

export function logText(record: LogRecord) {
  const time = record.timestamp === null ? "?" : new Date(record.timestamp).toISOString();
  return `${time} ${record.level} ${record.message}`;
}

export function appendLogPage(previous: LogPageResponse | undefined, next: LogPageResponse) {
  if (!previous?.cursor || !next.available) return next;
  const records = next.records.length ? previous.records.concat(next.records) : previous.records;
  if (records.length <= LOG_PREVIEW_LIMIT) {
    return { ...next, before: previous.before, records };
  }
  // G5.12：截断到最近 400 条。首条被裁记录的精确位置前端不可得，
  // 用下一页的 before（= 上一页末尾锚点）作为更早日志的起点：紧邻截断点的记录可找回，跳失为 0。
  return { ...next, before: next.before, records: records.slice(-LOG_PREVIEW_LIMIT) };
}
