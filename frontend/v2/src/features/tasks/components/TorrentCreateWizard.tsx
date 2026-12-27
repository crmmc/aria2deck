"use client";

import { useMemo, useState } from "react";

import { ModalOverlay } from "@/shared/components/ModalOverlay";
import { requestModalClose } from "@/shared/ui/modalClose";
import { createTorrent } from "../api";
import type { TaskResponse, TorrentPreviewResponse } from "@/shared/api/types";
import { buildTorrentTree, fillDirectorySizes, type TorrentTreeNode } from "../model";

import { TorrentFileTree } from "./TorrentFileTree";

type TorrentCreateWizardProps = {
  torrentBase64: string;
  preview: TorrentPreviewResponse;
  onCancel: () => void;
  onCreated: (task: TaskResponse) => void;
  onError: (message: string) => void;
};

export function TorrentCreateWizard({
  torrentBase64,
  preview,
  onCancel,
  onCreated,
  onError,
}: TorrentCreateWizardProps) {
  const [isCreating, setIsCreating] = useState(false);
  const [submitError, setSubmitError] = useState<string | null>(null);

  const tree: TorrentTreeNode[] = useMemo(
    () => fillDirectorySizes(buildTorrentTree(preview.files)),
    [preview.files],
  );
  // 单阶段向导只预览种子内容；下载哪些文件由后端按用户「跟随前选择文件」偏好决定。
  const previewIndexes = useMemo(
    () => new Set(preview.files.map((file) => file.index)),
    [preview.files],
  );
  const totalCount = preview.files.length;

  const create = async (trigger: Element) => {
    if (isCreating) return;
    setIsCreating(true);
    setSubmitError(null);
    try {
      const task = await createTorrent(torrentBase64);
      onCreated(task);
      requestModalClose(trigger);
    } catch (err) {
      // 向导是全屏遮罩：错误必须显示在向导内，页面级 error 会被挡住。
      const message = err instanceof Error ? err.message : "创建失败";
      setSubmitError(message);
      onError(message);
      setIsCreating(false);
    }
  };

  return (
    <ModalOverlay
      onClose={onCancel}
      closeDisabled={isCreating}
      ariaLabel="添加 BT 下载任务"
      className="modal-overlay torrent-wizard-backdrop"
      contentClassName="torrent-wizard"
    >
      <header className="torrent-wizard-header flex-between">
        <div>
          <h2>添加 BT 下载任务</h2>
          <p>{preview.name}</p>
        </div>
        <button
          type="button"
          className="modal-close-btn"
          aria-label="关闭创建向导"
          onClick={(event) => requestModalClose(event.currentTarget)}
          disabled={isCreating}
        >
          ✕
        </button>
      </header>
      <main className="torrent-wizard-panel torrent-wizard-panel-confirm">
        <div className="torrent-review-head">
          <h3>确认下载内容</h3>
          <p>{totalCount} 个文件</p>
        </div>
        <TorrentFileTree
          nodes={tree}
          selectedIndexes={previewIndexes}
          searchQuery=""
          readonly
        />
        <footer className="torrent-wizard-actions">
          {submitError ? (
            <div
              className="form-error torrent-submit-error"
              role="alert"
              style={{ flex: "1 1 100%", marginBottom: "0.5rem" }}
            >
              {submitError}
            </div>
          ) : null}
          <button
            type="button"
            className="button secondary shadow-none"
            disabled={isCreating}
            onClick={(event) => requestModalClose(event.currentTarget)}
          >
            取消
          </button>
          <button
            type="button"
            className="button shadow-none"
            disabled={isCreating}
            onClick={(event) => void create(event.currentTarget)}
          >
            {isCreating ? "提交中" : "确认"}
          </button>
        </footer>
      </main>
    </ModalOverlay>
  );
}
