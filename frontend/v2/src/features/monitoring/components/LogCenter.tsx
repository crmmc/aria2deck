import { useState, type FormEvent } from "react";

import { Icon } from "@/shared/components/Icon";
import { SegmentedControl } from "@/shared/components/SegmentedControl";
import type { LogSource } from "@/shared/api/types";

import type { LogFilters } from "../api";
import { LogViewer } from "./LogViewer";

const sources = [
  { value: "app", label: "应用", count: null },
  { value: "aria2", label: "aria2", count: null },
  { value: "nginx", label: "Nginx", count: null },
] as const;

export function LogCenter() {
  const [filters, setFilters] = useState<LogFilters>({ source: "app" });
  const [invalid, setInvalid] = useState(false);
  const [editing, setEditing] = useState(false);

  function apply(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const start = form.get("start") ? Date.parse(String(form.get("start"))) : undefined;
    const end = form.get("end") ? Date.parse(String(form.get("end"))) + 59_999 : undefined;
    if (start !== undefined && end !== undefined && start > end) {
      setInvalid(true);
      return;
    }
    setInvalid(false);
    setEditing(false);
    setFilters({
      source: filters.source,
      level: String(form.get("level")),
      keyword: String(form.get("keyword")).trim(),
      start,
      end,
    });
  }

  function reset() {
    setFilters({ source: filters.source });
    setInvalid(false);
    setEditing(false);
  }

  return (
    <section className="card monitor-logs" aria-label="日志中心">
      <div className="space-between">
        <h2>日志中心</h2>
        <SegmentedControl<LogSource>
          ariaLabel="日志来源"
          options={sources}
          mode="radio"
          value={filters.source}
          onChange={(source) => setFilters({ ...filters, source })}
        />
      </div>
      <form
        className="monitor-filters"
        onSubmit={apply}
        onReset={reset}
        onChange={() => setEditing(true)}
      >
        <label>
          级别
          <select className="input" name="level">
            <option value="">全部级别</option>
            <option value="DEBUG">调试</option>
            <option value="INFO">信息</option>
            <option value="WARNING">警告</option>
            <option value="ERROR">错误</option>
            <option value="CRITICAL">严重</option>
          </select>
        </label>
        <label>
          开始时间
          <input type="datetime-local" className="input" name="start" />
        </label>
        <label>
          结束时间
          <input type="datetime-local" className="input" name="end" aria-invalid={invalid} />
        </label>
        <label className="monitor-keyword">
          关键词
          <input type="search" className="input" name="keyword" maxLength={128} placeholder="任务 ID、错误码或消息" />
        </label>
        <div className="row">
          <button type="submit" className="button"><Icon name="filter" />筛选</button>
          <button type="reset" className="button secondary">重置</button>
        </div>
      </form>
      {invalid && <p role="alert">结束时间不能早于开始时间</p>}
      <LogViewer key={JSON.stringify(filters)} filters={filters} editing={editing} />
    </section>
  );
}
