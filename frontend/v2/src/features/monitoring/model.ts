import type { LogPageResponse, LogRecord } from "@/shared/api/types";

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
  if (!previous?.cursor || !next.available || previous.records.length + next.records.length > 400) return next;
  return {
    ...next,
    before: previous.before,
    records: next.records.length ? previous.records.concat(next.records) : previous.records,
  };
}
