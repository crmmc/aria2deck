import { memo, useCallback, useLayoutEffect, useMemo, useRef, useState } from "react";

import type { LogPageResponse, LogRecord } from "@/shared/api/types";
import { Icon } from "@/shared/components/Icon";
import { useClipboard } from "@/shared/hooks/useClipboard";

import { downloadLogs, fetchLogs, type LogFilters } from "../api";
import { appendLogPage, logText } from "../model";
import { useMonitoringPoll } from "../useMonitoringPoll";

const LogLines = memo(function LogLines({ records, history }: { records: LogRecord[]; history: boolean }) {
  const copy = useClipboard();
  const viewport = useRef<HTMLDivElement>(null);
  const clock = useMemo(() => new Intl.DateTimeFormat("zh-CN", {
    dateStyle: "short", timeStyle: "medium", hourCycle: "h23",
  }), []);
  useLayoutEffect(() => {
    const element = viewport.current!;
    element.scrollTop = history ? 0 : element.scrollHeight;
  }, [records, history]);

  return (
    <div className="monitor-lines" ref={viewport} tabIndex={0} role="region" aria-label="日志记录">
      {records.length === 0 && <p role="status">没有匹配的日志</p>}
      {records.map((record, index) => (
        <div className="monitor-line" key={index}>
          <span>{record.timestamp === null ? "时间未知" : clock.format(record.timestamp)}</span>
          <strong data-level={record.level}>{record.level}</strong>
          <code>{record.message}</code>
          <button
            className="icon-btn"
            type="button"
            aria-label={`复制第 ${index + 1} 条日志`}
            title="复制日志"
            onClick={() => void copy(logText(record), { successMessage: "日志已复制" })}
          >
            <Icon name="copy" />
          </button>
        </div>
      ))}
    </div>
  );
});

type LogView = {
  live: LogPageResponse;
  page: LogPageResponse;
  before: string | null;
};

export function LogViewer({ filters, editing }: { filters: LogFilters; editing: boolean }) {
  const [paused, setPaused] = useState(false);
  const [before, setBefore] = useState<string | null>(null);
  const load = useCallback(async (signal: AbortSignal, previous?: LogView) => {
    if (before && previous) {
      const page = await fetchLogs(filters, { before }, signal);
      return { live: previous.live, page, before };
    }
    const position = { cursor: previous?.live.cursor ?? undefined };
    const next = await fetchLogs(filters, position, signal);
    const page = appendLogPage(previous?.live, next);
    return { live: page, page, before: null };
  }, [filters, before]);

  const mode = before ? "once" : paused ? "paused" : "live";
  const { data, error, retry } = useMonitoringPoll(load, mode);
  if (error) {
    return (
      <div className="row" role="alert">
        {error}
        <button
          type="button"
          className="button secondary"
          onClick={() => {
            setBefore(null);
            setPaused(false);
            retry();
          }}
        >重新查询</button>
      </div>
    );
  }
  if (!data || data.before !== before) return <p role="status">正在读取日志…</p>;
  const { page, live } = data;
  const snapshot = live.snapshot;
  if (!page.available) return <p role="status">该日志来源未接入</p>;

  return (
    <>
      <div className="monitor-tools">
        <button
          type="button"
          className="button secondary"
          onClick={() => {
            setPaused(mode === "live");
            setBefore(null);
          }}
        >
          <span className="monitor-dot" data-live={mode === "live"} />
          {mode === "live" ? "暂停跟随" : "恢复跟随"}
        </button>
        {page.before && (
          <button type="button" className="button secondary" onClick={() => setBefore(page.before)}>
            更早日志
          </button>
        )}
        {snapshot && (
          <div className="row">
            <button
              type="button"
              className="button secondary"
              disabled={editing}
              onClick={() => downloadLogs(filters, snapshot)}
            >
              <Icon name="download" />下载筛选结果
            </button>
            <button
              type="button"
              className="button secondary"
              onClick={() => downloadLogs({ source: filters.source }, snapshot)}
            >
              <Icon name="download" />下载全部
            </button>
          </div>
        )}
      </div>
      {live.dropped > 0 && <p role="alert">日志队列已丢弃 {live.dropped} 条记录</p>}
      <LogLines records={page.records} history={Boolean(before)} />
    </>
  );
}
