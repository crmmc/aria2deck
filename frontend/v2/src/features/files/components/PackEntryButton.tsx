import { useCallback, useEffect, useRef, useState } from "react";

import { Icon } from "@/shared/components/Icon";
import { useToast } from "@/shared/components/toast-context";
import type { PackStatus, PackUpdateFrame, PackViewResponse } from "@/shared/api/types";
import { useTaskWebSocket } from "@/shared/hooks/useTaskWebSocket";
import { triggerFileDownload } from "@/shared/lib/download";
import { cancelPack, clearPackRecords, deletePackRecord, fetchPacks, issueDownloadLinks } from "../api";
import { collectIssuedLinks } from "../model";
import { PackRecordsPopover, type PackOperation } from "./PackRecordsPopover";

type PackEntryButtonProps = {
  /** 最近一次创建成功的任务；属性变化时先登记它的创建时状态，再权威重读。 */
  createdTask?: PackViewResponse | null;
  onTaskComplete?: () => void;
};

export function PackEntryButton({ createdTask = null, onTaskComplete }: PackEntryButtonProps) {
  const { showToast, showConfirm } = useToast();
  const [tasks, setTasks] = useState<PackViewResponse[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [open, setOpen] = useState(false);
  const [closing, setClosing] = useState(false);
  const [nowMs, setNowMs] = useState(() => Date.now());
  const [operation, setOperation] = useState<PackOperation>(null);
  // G5.5：打包产物下载使用独立的进行中状态，不复用 operation（避免同行删除按钮误显示删除中）。
  const [downloadingTaskId, setDownloadingTaskId] = useState<number | null>(null);
  const buttonRef = useRef<HTMLButtonElement>(null);
  const taskStatusRef = useRef<Map<number, PackStatus>>(new Map());
  const onTaskCompleteRef = useRef(onTaskComplete);
  const requestIdRef = useRef(0);
  const mountedRef = useRef(false);

  useEffect(() => {
    onTaskCompleteRef.current = onTaskComplete;
  }, [onTaskComplete]);

  const loadTasks = useCallback(async (showLoading = false): Promise<boolean> => {
    if (!mountedRef.current) return false;
    const requestId = ++requestIdRef.current;
    if (showLoading) setLoading(true);
    try {
      const data = await fetchPacks(50);
      // 丢弃的旧响应不算成功：hook 断线补偿轮询需据此决定是否继续。
      if (!mountedRef.current || requestId !== requestIdRef.current) return false;
      const previousStatuses = taskStatusRef.current;
      const completedFromActive = data.items.some((task) => {
        const previousStatus = previousStatuses.get(task.id);
        return task.status === "done" && (previousStatus === "pending" || previousStatus === "packing");
      });
      previousStatuses.clear();
      data.items.forEach((task) => previousStatuses.set(task.id, task.status));
      setTasks(data.items);
      setError(null);
      if (completedFromActive) onTaskCompleteRef.current?.();
      return true;
    } catch (err) {
      if (!mountedRef.current || requestId !== requestIdRef.current) return false;
      setError((err as Error).message);
      return false;
    } finally {
      if (showLoading && mountedRef.current && requestId === requestIdRef.current) setLoading(false);
    }
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    void loadTasks(true);
    return () => {
      mountedRef.current = false;
      requestIdRef.current += 1;
    };
  }, [loadTasks]);

  useEffect(() => {
    if (!createdTask) return;
    // 先登记创建时状态：随后的权威读取只有看到 pending/packing → done 才算完成。
    taskStatusRef.current.set(createdTask.id, createdTask.status);
    // 创建响应已是 done（B8 挂接）：产物已在，文件页立即刷新，不等读取。
    if (createdTask.status === "done") onTaskCompleteRef.current?.();
    void loadTasks();
  }, [createdTask, loadTasks]);

  const hasActiveTasks = tasks.some((task) => task.status === "pending" || task.status === "packing");

  // 有进行中任务才建连；帧只作信号，列表仍以 REST 为权威（含完成回刷）。
  const { connected } = useTaskWebSocket(
    useCallback(() => undefined, []),
    {
      enabled: hasActiveTasks,
      pollFallback: loadTasks,
      onFrame: useCallback(
        (frame: unknown) => {
          if ((frame as PackUpdateFrame | null)?.type === "pack_update") void loadTasks();
        },
        [loadTasks],
      ),
    },
  );

  useEffect(() => {
    if (!hasActiveTasks || connected) return undefined;
    const interval = setInterval(() => {
      if (!document.hidden) void loadTasks();
    }, 2000);
    return () => clearInterval(interval);
  }, [hasActiveTasks, connected, loadTasks]);

  const hasPackingTasks = tasks.some((task) => task.status === "packing");
  useEffect(() => {
    if (!open || !hasPackingTasks) return undefined;
    setNowMs(Date.now());
    const interval = setInterval(() => setNowMs(Date.now()), 1000);
    return () => clearInterval(interval);
  }, [open, hasPackingTasks]);

  const handleClear = async () => {
    // 清空作用于本人全部已结束记录（不限于浮层已加载的 50 条）且不可恢复：先走危险确认。
    const confirmed = await showConfirm({
      title: "清空打包记录",
      message: "确定要清空全部已结束的打包记录吗？包括未显示在浮层里的记录，此操作不可恢复。",
      confirmText: "清空",
      danger: true,
    });
    if (!confirmed) return;
    setOperation("clear");
    try {
      const result = await clearPackRecords();
      showToast(`已清空 ${result.cleared_count} 条记录`, "success");
      await loadTasks();
    } catch (err) {
      showToast(`清空失败: ${(err as Error).message}`, "error");
    } finally {
      setOperation(null);
    }
  };

  const handleCancel = async (task: PackViewResponse) => {
    const confirmed = await showConfirm({
      title: "取消打包任务",
      message: "确定要取消此打包任务吗？",
      confirmText: "取消任务",
      danger: true,
    });
    if (!confirmed) return;
    setOperation(task.id);
    try {
      await cancelPack(task.id);
      await loadTasks();
    } catch (err) {
      showToast(`取消失败: ${(err as Error).message}`, "error");
    } finally {
      setOperation(null);
    }
  };

  const handleDelete = async (task: PackViewResponse) => {
    const confirmed = await showConfirm({
      title: "删除任务记录",
      message: "确定要删除此任务记录吗？",
      confirmText: "删除",
      danger: true,
    });
    if (!confirmed) return;
    setOperation(task.id);
    try {
      await deletePackRecord(task.id);
      await loadTasks();
    } catch (err) {
      showToast(`删除失败: ${(err as Error).message}`, "error");
    } finally {
      setOperation(null);
    }
  };

  const handleDownload = async (task: PackViewResponse, output: NonNullable<PackViewResponse["output"]>) => {
    // G5.5：签发与触发下载期间防重入，连续点击只执行一次；失败复位后可重试。
    if (downloadingTaskId !== null) return;
    setDownloadingTaskId(task.id);
    try {
      const issued = collectIssuedLinks((await issueDownloadLinks([{ file_id: output.user_file_id }])).links);
      if (issued.urls.length === 0) {
        showToast("未能生成链接：文件不存在或无权访问", "error");
        return;
      }
      triggerFileDownload(issued.urls[0]);
      showToast(`已触发打包文件下载: ${task.output_name}`, "success");
    } catch (err) {
      showToast(`下载失败: ${(err as Error).message}`, "error");
    } finally {
      setDownloadingTaskId(null);
    }
  };

  const activeCount = tasks.filter((task) => task.status === "pending" || task.status === "packing").length;

  // 入口按钮即浮层开关：开着时点击播放收起动画，动画结束才真正卸载。
  const requestClose = () => {
    if (open) setClosing(true);
  };
  const handleClosed = () => {
    setOpen(false);
    setClosing(false);
  };

  return (
    <>
      <button
        ref={buttonRef}
        type="button"
        className="button secondary btn-sm pack-entry-btn"
        onClick={() => (open ? requestClose() : setOpen(true))}
        aria-expanded={open && !closing}
        aria-haspopup="dialog"
      >
        <Icon name="archive" className="icon-sm" />
        打包记录
        <span className="pack-entry-badge" hidden={activeCount === 0}>{activeCount}</span>
      </button>
      {open && (
        <PackRecordsPopover
          tasks={tasks}
          loading={loading}
          error={error}
          nowMs={nowMs}
          operation={operation}
          downloadingTaskId={downloadingTaskId}
          trigger={buttonRef.current}
          closing={closing}
          onRequestClose={requestClose}
          onClosed={handleClosed}
          onRetry={() => { void loadTasks(true); }}
          onClear={() => { void handleClear(); }}
          onCancel={(task) => { void handleCancel(task); }}
          onDelete={(task) => { void handleDelete(task); }}
          onDownload={handleDownload}
        />
      )}
    </>
  );
}
