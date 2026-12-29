import type { ShareRecordView } from "../model";
import { EmptyState } from "@/shared/components/EmptyState";
import { ShareCard } from "./ShareCard";

type SharesListProps = {
  loading: boolean;
  filteredRecords: ShareRecordView[];
  selectedIds: Set<number>;
  /** G5.8：单条操作进行中的分享 id，对应卡片操作禁用。 */
  pendingIds: Set<number>;
  /** G5.9：当前时间，与页面计数/筛选共用同一个 now。 */
  nowMs: number;
  onToggleSelection: (id: number) => void;
  onCopyLink: (record: ShareRecordView) => void;
  onRevoke: (id: number) => void;
  onDelete: (id: number) => void;
};

export function SharesList({
  loading,
  filteredRecords,
  selectedIds,
  pendingIds,
  nowMs,
  onToggleSelection,
  onCopyLink,
  onRevoke,
  onDelete,
}: SharesListProps) {
  if (loading) {
    return (
      <div className="empty-state">
        <p className="muted">加载中...</p>
      </div>
    );
  }

  if (filteredRecords.length === 0) {
    return (
      <EmptyState
        icon={
          <svg
            width="48"
            height="48"
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            strokeWidth="1.5"
            strokeLinecap="round"
            strokeLinejoin="round"
          >
            <circle cx="18" cy="5" r="3" />
            <circle cx="6" cy="12" r="3" />
            <circle cx="18" cy="19" r="3" />
            <line x1="8.59" y1="13.51" x2="15.42" y2="17.49" />
            <line x1="15.41" y1="6.51" x2="8.59" y2="10.49" />
          </svg>
        }
        title="暂无分享记录"
        description="你创建的文件分享链接将显示在这里"
      />
    );
  }

  return (
    <div className="card task-card-container">
      {filteredRecords.map((record) => (
        <ShareCard
          key={record.id}
          record={record}
          isSelected={selectedIds.has(record.id)}
          isPending={pendingIds.has(record.id)}
          nowMs={nowMs}
          onToggleSelection={onToggleSelection}
          onCopyLink={onCopyLink}
          onRevoke={onRevoke}
          onDelete={onDelete}
        />
      ))}
    </div>
  );
}
