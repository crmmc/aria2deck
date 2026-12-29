import { memo, useCallback } from "react";
import { Link } from "react-router-dom";

import { formatBytes } from "@/shared/lib/format";
import { copyTargetUri } from "@/shared/lib/uri";
import { Icon } from "@/shared/components/Icon";
import type { HistoryRecordView } from "../model";
import {
  canShowRetry,
  formatFinishedAt,
  historyStatusClass,
  historyStatusText,
  isRetryBlocked,
} from "../model";

interface HistoryCardProps {
  record: HistoryRecordView;
  isSelected: boolean;
  retrying: boolean;
  onToggleSelection: (id: number) => void;
  onCopyUri: (uri: string) => void;
  onRetry: (record: HistoryRecordView) => void;
  onDelete: (record: HistoryRecordView) => void;
}

export const HistoryCard = memo(function HistoryCard({
  record,
  isSelected,
  retrying,
  onToggleSelection,
  onCopyUri,
  onRetry,
  onDelete,
}: HistoryCardProps) {
  const handleCardClick = useCallback(() => {
    if (record.uri) onCopyUri(copyTargetUri(record.uri));
  }, [record.uri, onCopyUri]);
  const handleCheckboxChange = useCallback(() => {
    onToggleSelection(record.id);
  }, [record.id, onToggleSelection]);
  const handleCopyClick = useCallback(() => {
    if (record.uri) onCopyUri(copyTargetUri(record.uri));
  }, [record.uri, onCopyUri]);
  const retryBlocked = isRetryBlocked(record);
  const handleRetryClick = useCallback(() => {
    if (retryBlocked) return;
    onRetry(record);
  }, [record, onRetry, retryBlocked]);

  const interactiveProps = record.uri
    ? {
        role: "button",
        tabIndex: 0,
        onClick: handleCardClick,
        onKeyDown: (event: React.KeyboardEvent<HTMLElement>) => {
          if (event.key === "Enter" || event.key === " ") {
            event.preventDefault();
            handleCardClick();
          }
        },
        "aria-label": `复制历史任务链接 ${record.taskName}`,
      }
    : {};
  const reasonText = record.reason;

  return (
    <article
      className={`task-card-inner record-row${isSelected ? " selected" : ""}`}
    >
      <input
        type="checkbox"
        aria-label={`选择 ${record.taskName}`}
        checked={isSelected}
        onChange={handleCheckboxChange}
        className="checkbox-sm cursor-pointer"
      />
      <div className={`task-main${record.uri ? " cursor-pointer" : ""}`} {...interactiveProps}>
        <span className="file-mark"><Icon name="file" /></span>
        <div className="task-name">
          <h3 className="task-name-heading" title={record.taskName}>{record.taskName}</h3>
          <div className="task-meta muted tabular-nums text-sm">
            <span>{formatBytes(record.totalLength)}</span>
            {record.follow?.state === "followed" && <span>已跟随</span>}
            {record.follow?.state === "not_torrent" && <span>未识别为有效种子，未跟随</span>}
            {record.follow?.state === "failed" && <span>跟随失败</span>}
            {reasonText && (
              <span
                className={`task-status-reason error-code ${record.result === "failed" ? "text-danger" : "muted"}`}
                title={reasonText}
              >
                {reasonText}
              </span>
            )}
          </div>
        </div>
      </div>
      <span className={`task-status status-badge ${historyStatusClass(record.result)}`}>
        <Icon name={record.result === "completed" ? "check" : record.result === "failed" ? "alert" : "x"} className="icon-sm" />
        {historyStatusText(record.result)}
      </span>
      <span className="record-time" suppressHydrationWarning>{formatFinishedAt(record.finishedAtMs)}</span>
      <div className="task-footer-right record-actions">
        {record.follow?.state === "followed" && record.follow.bt_task_id !== null && (
          <Link className="button secondary btn-sm whitespace-nowrap" to={`/tasks?task=${record.follow.bt_task_id}`}>
            查看 BT 任务
          </Link>
        )}
        {record.result === "completed" && (
          record.userFileId === null ? (
            <span className="muted text-sm whitespace-nowrap">文件已移除</span>
          ) : (
            <Link
              className="button secondary btn-sm whitespace-nowrap"
              to={`/files?locate_id=${record.userFileId}&locate_history_id=${record.id}`}
            >
              查看文件
            </Link>
          )
        )}
        {record.uri && (
          <button type="button" className="icon-btn" onClick={handleCopyClick} title="复制链接" aria-label="复制">
            <Icon name="copy" className="icon-sm" />
          </button>
        )}
        {canShowRetry(record) && (
          <button
            type="button"
            className={`icon-btn${retryBlocked || retrying ? " opacity-60" : ""}`}
            onClick={handleRetryClick}
            disabled={retryBlocked || retrying}
            title={retrying ? "重试中..." : "重新下载"}
            aria-label="重试"
          >
            <Icon name="retry" className="icon-sm" />
          </button>
        )}
        <button
          type="button"
          className="icon-btn danger"
          onClick={() => onDelete(record)}
          title="删除这条历史记录"
          aria-label="删除"
        >
          <Icon name="trash" className="icon-sm" />
        </button>
      </div>
    </article>
  );
});
