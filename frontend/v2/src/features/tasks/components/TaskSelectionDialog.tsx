import { useEffect, useMemo, useRef, useState } from "react";

import type { TaskResponse, TorrentFilePreviewResponse } from "@/shared/api/types";
import { DialogShell } from "@/shared/components/DialogShell";
import { useToast } from "@/shared/components/toast-context";
import { formatBytes } from "@/shared/lib/format";
import { requestModalClose } from "@/shared/ui/modalClose";
import { cancelTasks } from "../api";
import { buildTorrentTree, fillDirectorySizes, isSelectionPending, selectedFilesOf } from "../model";
import { TorrentFileTree } from "./TorrentFileTree";
import { TorrentSelectionSummary } from "./TorrentSelectionSummary";

type TaskSelectionDialogProps = {
  task: TaskResponse;
  onClose: () => void;
  /** 提交成功后由调用方拿 trigger 走 requestModalClose，与取消、Escape 同一条退出动画。 */
  onConfirmed: (indexes: number[], trigger: Element) => Promise<void>;
};

export function TaskSelectionDialog({
  task,
  onClose,
  onConfirmed,
}: TaskSelectionDialogProps) {
  const readonly = !isSelectionPending(task);
  const files = useMemo<TorrentFilePreviewResponse[]>(
    () =>
      (readonly ? selectedFilesOf(task) : task.files).map((file) => ({
        index: file.index,
        path: file.path,
        size: file.total_bytes,
      })),
    [task, readonly],
  );
  const loading = !readonly && files.length === 0;
  const hasFiles = files.length > 0;
  const [selectedIndexes, setSelectedIndexes] = useState<Set<number>>(
    () => new Set(files.map((file) => file.index)),
  );
  const selectionInitializedRef = useRef(hasFiles);
  const filesRef = useRef(files);
  filesRef.current = files;
  useEffect(() => {
    if (selectionInitializedRef.current || !hasFiles) return;
    selectionInitializedRef.current = true;
    setSelectedIndexes(new Set(filesRef.current.map((file) => file.index)));
  }, [hasFiles]);
  const [searchQuery, setSearchQuery] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const submittingRef = useRef(false);
  const { showToast, showConfirm } = useToast();
  const tree = useMemo(
    () => fillDirectorySizes(buildTorrentTree(files)),
    [files],
  );
  const selectedSize = files
    .filter((file) => selectedIndexes.has(file.index))
    .reduce((sum, file) => sum + file.size, 0);

  const toggleFile = (index: number) => {
    setSelectedIndexes((previous) => {
      const next = new Set(previous);
      if (next.has(index)) next.delete(index);
      else next.add(index);
      return next;
    });
  };

  const toggleDirectory = (indexes: number[]) => {
    setSelectedIndexes((previous) => {
      const next = new Set(previous);
      const allSelected = indexes.every((index) => next.has(index));
      for (const index of indexes) {
        if (allSelected) next.delete(index);
        else next.add(index);
      }
      return next;
    });
  };

  const confirm = async (trigger: Element) => {
    if (readonly || selectedIndexes.size === 0 || submittingRef.current) return;
    submittingRef.current = true;
    setSubmitting(true);
    setError(null);
    try {
      await onConfirmed([...selectedIndexes].sort((a, b) => a - b), trigger);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "文件选择失败");
      submittingRef.current = false;
      setSubmitting(false);
    }
  };

  const requestDelete = async (trigger: Element) => {
    if (submittingRef.current) return;
    const confirmed = await showConfirm({
      title: "删除本任务",
      message: "删除后该任务进入历史页，已选文件不会保留。",
      danger: true,
    });
    if (!confirmed) return;
    submittingRef.current = true;
    setSubmitting(true);
    setError(null);
    try {
      const item = (await cancelTasks([task.id])).items[0];
      if (!item?.accepted) throw new Error(item?.error?.message || "删除任务失败");
      showToast("任务已删除", "success");
      requestModalClose(trigger);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "删除任务失败");
      submittingRef.current = false;
      setSubmitting(false);
    }
  };

  return (
    <DialogShell
      onClose={onClose}
      ariaLabel={readonly ? "查看已选种子文件" : "选择种子文件"}
      className="modal-overlay torrent-wizard-backdrop"
      contentClassName="torrent-wizard"
      closeDisabled={submitting}
    >
      <header className="torrent-wizard-header flex-between">
        <div>
          <h2>{readonly ? "已选文件" : "选择下载文件"}</h2>
          <p>{task.name}</p>
          {task.follow?.source_uri && <p className="muted text-sm">来源 {task.follow.source_uri}</p>}
          {!loading && (
            <p className="muted text-sm">
              {files.length} 个文件，共 {formatBytes(files.reduce((sum, file) => sum + file.size, 0))}
            </p>
          )}
        </div>
        <button
          type="button"
          className="modal-close-btn"
          aria-label="关闭选择弹窗"
          onClick={(event) => requestModalClose(event.currentTarget)}
          disabled={submitting}
        >
          ✕
        </button>
      </header>
      <main className={readonly ? "torrent-wizard-panel torrent-wizard-panel-confirm" : "torrent-wizard-panel torrent-wizard-panel-select"}>
        <TorrentSelectionSummary
          selectedCount={selectedIndexes.size}
          selectedSize={selectedSize}
          totalCount={files.length}
        />
        {!readonly && (
          <div className="torrent-toolbar">
            <input
              className="input torrent-search"
              placeholder="搜索文件"
              aria-label="搜索文件"
              value={searchQuery}
              onChange={(event) => setSearchQuery(event.target.value)}
            />
            <div className="torrent-toolbar-actions">
              <button type="button" className="button secondary shadow-none" onClick={() => setSelectedIndexes(new Set(files.map((file) => file.index)))}>
                全选
              </button>
              <button type="button" className="button secondary shadow-none" onClick={() => setSelectedIndexes(new Set())}>
                清空
              </button>
            </div>
          </div>
        )}
        {loading ? (
          <div className="torrent-tree-frame">
            <div className="torrent-tree-empty" role="status">正在读取文件清单</div>
          </div>
        ) : (
          <TorrentFileTree
            nodes={tree}
            selectedIndexes={selectedIndexes}
            searchQuery={searchQuery}
            readonly={readonly}
            onToggleFile={toggleFile}
            onToggleDirectory={toggleDirectory}
          />
        )}
        {error && <div className="form-error" role="alert">{error}</div>}
        {!readonly && (
          <footer className="torrent-wizard-actions">
            <button
              type="button"
              className="button danger shadow-none"
              onClick={(event) => void requestDelete(event.currentTarget)}
              disabled={submitting}
            >
              删除本任务
            </button>
            <button
              type="button"
              className="button ml-auto shadow-none"
              disabled={selectedIndexes.size === 0 || submitting}
              onClick={(event) => void confirm(event.currentTarget)}
            >
              {submitting ? "提交中" : "确认下载"}
            </button>
          </footer>
        )}
      </main>
    </DialogShell>
  );
}
