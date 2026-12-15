import { api } from "@/shared/api/client";
import type { LogPageResponse, LogSource, SystemMetricsResponse } from "@/shared/api/types";
import { triggerFileDownload } from "@/shared/lib/download";

export interface LogFilters {
  source: LogSource;
  keyword?: string;
  level?: string;
  start?: number;
  end?: number;
}

const LOG_URL = "/api/v2/system/logs";

export function fetchMetrics(signal: AbortSignal) {
  return api.get<SystemMetricsResponse>("/api/v2/system/metrics", { signal });
}

function logQuery(filters: LogFilters, position: { before?: string; cursor?: string; snapshot?: string }) {
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries({ ...filters, ...position })) {
    if (value !== undefined && value !== "") params.set(key, String(value));
  }
  return params;
}

export function fetchLogs(filters: LogFilters, position: { before?: string; cursor?: string }, signal: AbortSignal) {
  return api.get<LogPageResponse>(`${LOG_URL}?${logQuery(filters, position)}`, { signal });
}

export function downloadLogs(filters: LogFilters, snapshot: string) {
  triggerFileDownload(`${LOG_URL}/download?${logQuery(filters, { snapshot })}`, `${filters.source}.log`);
}
