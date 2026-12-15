import { Navigate } from "react-router-dom";

import { useAuth } from "@/shared/auth/hooks";
import { Icon } from "@/shared/components/Icon";
import { PageHeader } from "@/shared/components/PageHeader";
import { formatAdminBytes } from "@/shared/lib/format";

import { fetchMetrics } from "./api";
import { LogCenter } from "./components/LogCenter";
import { uptime } from "./model";
import { useMonitoringPoll } from "./useMonitoringPoll";

function Metrics() {
  const { data, error, retry } = useMonitoringPoll(fetchMetrics);
  if (error) {
    return (
      <div className="card row mb-4" role="alert">
        指标不可用，{error}
        <button type="button" className="button secondary" onClick={retry}>重试</button>
      </div>
    );
  }
  if (!data) return <p className="card mb-4" role="status">正在读取指标…</p>;

  const online = data.download_backend.status === "ok";
  const failed = data.workers.filter((worker) => worker.state !== "running");
  const total = data.workers.length;
  const healthy = total > 0 && failed.length === 0;
  return (
    <section className="panel monitor-metrics mb-4" aria-label="性能与服务状态">
      <dl className="monitor-values">
        <div>
          <dt>应用 CPU</dt>
          <dd>{data.cpu_percent === null ? "不可用" : `${data.cpu_percent.toFixed(1)}%`}</dd>
          <span>单核满载为 100%</span>
        </div>
        <div>
          <dt>应用内存</dt>
          <dd>{data.rss_bytes === null ? "不可用" : formatAdminBytes(data.rss_bytes)}</dd>
          <span>进程常驻内存</span>
        </div>
        <div>
          <dt>下载磁盘可用</dt>
          <dd>{data.disk_free_bytes === null ? "不可用" : formatAdminBytes(data.disk_free_bytes)}</dd>
          <span>{data.disk_total_bytes === null ? "总容量不可用" : `共 ${formatAdminBytes(data.disk_total_bytes)}`}</span>
        </div>
        <div>
          <dt>应用运行时长</dt>
          <dd>{uptime(data.uptime_seconds)}</dd>
          <span>自本次启动</span>
        </div>
      </dl>
      <div className="monitor-services">
        <span className="monitor-state" data-health={online}>
          <Icon name={online ? "check" : "alert"} />
          aria2 {online ? "在线" : "连接异常"}
        </span>
        <span className="monitor-state" data-health={healthy}>
          <Icon name={healthy ? "check" : "alert"} />
          后台任务 {total ? `${total - failed.length}/${total} 运行中` : "不可用"}
        </span>
        <span className="muted">
          更新于 {new Date(data.sampled_at_ms).toLocaleTimeString("zh-CN", { hourCycle: "h23" })}
        </span>
      </div>
      {!online && <p role="alert">{data.download_backend.message}</p>}
      {failed.map((worker) => (
        <p key={worker.name} role="alert">
          {worker.required ? "必要任务" : "可选任务"} {worker.name} 未运行（{worker.error_type ?? worker.state}）
        </p>
      ))}
    </section>
  );
}

export function MonitoringPage() {
  const { user } = useAuth();
  if (!user?.is_admin) return <Navigate to="/tasks" replace />;
  return (
    <div className="glass-frame full-height animate-in">
      <PageHeader title="系统监控" description="每 5 秒更新一次" />
      <Metrics />
      <LogCenter />
    </div>
  );
}
