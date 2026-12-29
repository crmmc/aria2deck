import { DialogShell } from "@/shared/components/DialogShell";
import { useClipboard } from "@/shared/hooks/useClipboard";
import { requestModalClose } from "@/shared/ui/modalClose";

export type DownloadLinksDialogState =
  | { status: "issuing"; count: number }
  | { status: "ready"; links: string[]; failedCount: number };

type DownloadLinksDialogProps = {
  state: DownloadLinksDialogState;
  onClose: () => void;
};

/** 链接列表弹窗：只读文本 + 复制全部；只能点右上角叉关闭（重开等于重新签发一批令牌）。 */
export function DownloadLinksDialog({ state, onClose }: DownloadLinksDialogProps) {
  const copy = useClipboard();
  const issuing = state.status === "issuing";
  const text = state.status === "ready" ? state.links.join("\n") : "";

  return (
    <DialogShell
      onClose={onClose}
      ariaLabel="下载链接"
      contentClassName="batch-modal-content"
      closeDisabled
    >
      <div className="modal-header">
        <h2 className="m-0">下载链接</h2>
        <button
          type="button"
          className="modal-close-btn"
          aria-label="关闭下载链接"
          onClick={(event) => requestModalClose(event.currentTarget)}
        >
          ×
        </button>
      </div>
      <p className="muted text-sm mb-3">
        {issuing ? `正在生成 ${state.count} 个链接…` : "每行一个链接，可直接粘贴到 IDM、FDM 或 aria2"}
      </p>
      {state.status === "ready" && (
        <p className="muted text-sm mb-3" role="note">
          链接连续 30 分钟未使用会失效，且最迟在签发 12 小时后失效
        </p>
      )}
      <textarea
        className="batch-textarea"
        readOnly
        spellCheck={false}
        aria-label="下载链接列表"
        value={text}
      />
      {state.status === "ready" && state.failedCount > 0 && (
        <p className="text-danger text-sm mb-3">
          {state.failedCount} 个文件未能生成链接：文件不存在或无权访问
        </p>
      )}
      <div className="modal-footer">
        <button
          type="button"
          className="button btn-task"
          disabled={issuing || text === ""}
          onClick={() => {
            void copy(text, { successMessage: "已复制全部链接" });
          }}
        >
          复制全部链接
        </button>
      </div>
    </DialogShell>
  );
}
