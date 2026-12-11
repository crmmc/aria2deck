"use client";

import { useState } from "react";

import { useToast } from "@/shared/components/toast-context";
import { useClipboard } from "@/shared/hooks/useClipboard";
import { DialogShell } from "@/shared/components/DialogShell";
import { requestModalClose } from "@/shared/ui/modalClose";
import { createShare } from "../api";
import type { ShareItemResponse } from "@/shared/api/types";

export type ShareSelection =
  | { userFileId: number; fileName: string; userFileIds?: never }
  | { userFileIds: number[]; userFileId?: never; fileName?: never };

type CreateShareDialogProps = ShareSelection & {
  onClose: () => void;
  onCreated?: (share: ShareItemResponse) => void;
};

const EXPIRE_OPTIONS = [
  { label: "1 小时", value: 3600 },
  { label: "1 天", value: 86400 },
  { label: "7 天", value: 604800 },
  { label: "30 天", value: 2592000 },
  { label: "永久", value: 0 },
];

export function CreateShareDialog({
  userFileId,
  userFileIds,
  fileName,
  onClose,
  onCreated,
}: CreateShareDialogProps) {
  const { showToast } = useToast();
  const [password, setPassword] = useState("");
  const [expiresIn, setExpiresIn] = useState(604800); // 默认7天
  const [maxDownloads, setMaxDownloads] = useState("");
  const [creating, setCreating] = useState(false);
  const [createdShare, setCreatedShare] = useState<ShareItemResponse | null>(null);
  const handleCreate = async () => {
    setCreating(true);
    try {
      const share = await createShare(userFileIds === undefined ? userFileId : userFileIds, {
        password: password || null,
        expires_in_seconds: expiresIn || null,
        max_downloads: maxDownloads ? parseInt(maxDownloads, 10) : null,
      });
      setCreatedShare(share);
      onCreated?.(share);
      showToast("分享创建成功", "success");
    } catch (err) {
      showToast(`创建失败: ${(err as Error).message}`, "error");
    } finally {
      setCreating(false);
    }
  };
  const shareUrl = createdShare && typeof window !== "undefined"
    ? `${window.location.origin}/s/${createdShare.code}`
    : "";
  const copy = useClipboard();
  const copyLink = () => { void copy(shareUrl); };

  return (
    <DialogShell
      onClose={onClose}
      ariaLabel="创建分享"
      contentClassName="modal-content max-w-400"
    >
        <div className="modal-header">
          <h3 className="modal-title">创建分享</h3>
          <button
            type="button"
            className="modal-close-btn"
            aria-label="关闭创建分享"
            onClick={(event) => requestModalClose(event.currentTarget)}
          >
            ✕
          </button>
        </div>
        <div className="modal-body">
          <p className="text-sm muted mb-3">{userFileIds ? `已选 ${userFileIds.length} 个文件` : `文件：${fileName}`}</p>
          {createdShare ? (
            <div>
              <div className="mb-3">
                <label className="label" htmlFor="share-link">分享链接</label>
                <div className="flex gap-2">
                  <input
                    id="share-link"
                    aria-label="分享链接"
                    type="text"
                    className="input flex-1"
                    value={shareUrl}
                    readOnly
                  />
                  <button
                    type="button"
                    className="button primary"
                    onClick={copyLink}
                  >
                    复制
                  </button>
                </div>
              </div>
              {createdShare.has_password && (
                <p className="text-sm muted">密码: {password}</p>
              )}
              <button
                type="button"
                className="button secondary mt-3"
                style={{ width: "100%" }}
                onClick={(event) => requestModalClose(event.currentTarget)}
              >
                关闭
              </button>
            </div>
          ) : (
            <div>
              <div className="mb-3">
                <label className="label" htmlFor="share-expires">有效期</label>
                <select
                  id="share-expires"
                  className="select"
                  style={{ width: "100%" }}
                  value={expiresIn}
                  onChange={(e) => setExpiresIn(Number(e.target.value))}
                >
                  {EXPIRE_OPTIONS.map((opt) => (
                    <option key={opt.value} value={opt.value}>
                      {opt.label}
                    </option>
                  ))}
                </select>
              </div>
              <div className="mb-3">
                <label className="label" htmlFor="share-password">密码（可选）</label>
                <input
                  id="share-password"
                  aria-label="密码"
                  type="text"
                  className="input"
                  style={{ width: "100%" }}
                  placeholder="留空则无需密码"
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                  maxLength={100}
                />
              </div>
              {!userFileIds && (
                <div className="mb-3">
                  <label className="label" htmlFor="share-max-downloads">下载次数限制（可选）</label>
                  <input
                    id="share-max-downloads"
                    aria-label="下载次数限制"
                    type="number"
                    className="input"
                    style={{ width: "100%" }}
                    placeholder="留空则不限"
                    value={maxDownloads}
                    onChange={(e) => {
                      const val = e.target.value;
                      if (val === "") {
                        setMaxDownloads(val);
                        return;
                      }
                      const num = Number(val);
                      if (Number.isInteger(num) && num >= 1 && num <= 10000) {
                        setMaxDownloads(val);
                      }
                    }}
                    min={1}
                    max={10000}
                  />
                </div>
              )}
              <button
                type="button"
                className={`button primary${creating ? " opacity-60" : ""}`}
                style={{ width: "100%" }}
                onClick={handleCreate}
                disabled={creating}
              >
                {creating ? "创建中..." : "创建分享"}
              </button>
            </div>
          )}
        </div>
    </DialogShell>
  );
}
