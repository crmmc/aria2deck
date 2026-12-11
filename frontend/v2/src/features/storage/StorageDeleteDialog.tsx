import { useEffect, useState } from "react";

import { errorMessage } from "@/shared/api/client";
import type { StorageReclaimPreviewResponse, StorageReclaimStatus } from "@/shared/api/types";
import { DialogShell } from "@/shared/components/DialogShell";
import { Icon } from "@/shared/components/Icon";
import { formatAdminBytes } from "@/shared/lib/format";
import { requestModalClose } from "@/shared/ui/modalClose";

import { previewStorageDelete } from "./api";
import { storageDeleteTarget, type StorageFileView } from "./model";

const STATUS_LABELS: Record<StorageReclaimStatus, string> = {
  reclaimable: "可回收",
  referenced: "仍有引用",
  in_use: "内容正在使用",
  deleting: "已在删除流程中",
  missing_on_disk: "磁盘文件已缺失",
  missing: "记录已移除",
  changed: "内容已变化",
  unknown: "暂无法确认磁盘状态",
};

type Preview = { result: StorageReclaimPreviewResponse } | { error: string };

type Props = {
  files: StorageFileView[];
  deleting: boolean;
  onClose: () => void;
  onConfirm: (trigger: Element) => void;
};

export function StorageDeleteDialog({ files, deleting, onClose, onConfirm }: Props) {
  const [preview, setPreview] = useState<Preview | null>(null);
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    let current = true;
    void previewStorageDelete(files.map(storageDeleteTarget)).then(
      (result) => { if (current) setPreview({ result }); },
      (caught: unknown) => {
        if (current) setPreview({ error: errorMessage(caught, "暂无法预估可回收空间") });
      },
    );
    return () => { current = false; };
  }, [attempt, files]);

  const nameById = new Map(files.map((file) => [file.id, file.namesText]));

  return (
    <DialogShell
      onClose={onClose}
      ariaLabel="删除存储文件"
      contentClassName="modal-content admin-dialog-content"
      closeDisabled={deleting}
    >
      <div className="dialog-shell">
        <div className="dialog-head">
          <h2>删除存储文件</h2>
          <button
            className="icon-btn"
            type="button"
            aria-label="关闭对话框"
            disabled={deleting}
            onClick={(event) => requestModalClose(event.currentTarget)}
          >
            <Icon name="x" />
          </button>
        </div>
        <div className="dialog-body">
          <p className="dialog-message">确定删除当前筛选结果中选中的 {files.length} 个文件吗？</p>
          {preview === null && <p role="status" className="dialog-message">正在预估可回收空间…</p>}
          {preview && "error" in preview && (
            <div className="admin-reclaim-summary">
              <p role="alert">暂无法预估可回收空间。{preview.error !== "暂无法预估可回收空间" && ` ${preview.error}`}</p>
              <button
                type="button"
                className="button secondary btn-sm"
                disabled={deleting}
                onClick={() => { setPreview(null); setAttempt((previous) => previous + 1); }}
              >
                重试预估
              </button>
            </div>
          )}
          {preview && "result" in preview && (
            <div className="admin-reclaim-summary">
              <p role="status"><strong>预计可回收 {formatAdminBytes(preview.result.estimated_reclaimable_bytes).replace(/([KMGT])B$/, "$1iB")}</strong></p>
              <ul className="admin-reclaim-items" aria-label="回收预估明细">
                {preview.result.items.map((item) => (
                  <li key={item.content_id}>
                    <span>{nameById.get(item.content_id) || `内容 ${item.content_id}`}</span>
                    <span className="muted">{STATUS_LABELS[item.status]}</span>
                  </li>
                ))}
              </ul>
            </div>
          )}
        </div>
        <div className="dialog-actions">
          <button
            type="button"
            className="button secondary"
            data-modal-initial-focus
            disabled={deleting}
            onClick={(event) => requestModalClose(event.currentTarget)}
          >
            返回
          </button>
          <button
            type="button"
            className="button danger"
            disabled={deleting || preview === null}
            onClick={(event) => onConfirm(event.currentTarget)}
          >
            {deleting ? "删除中..." : "删除文件"}
          </button>
        </div>
      </div>
    </DialogShell>
  );
}
