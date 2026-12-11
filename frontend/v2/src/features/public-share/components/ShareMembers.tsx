import { useEffect, useState } from "react";

import { ApiRequestError, errorMessage } from "@/shared/api/client";
import type { PublicShareMember } from "@/shared/api/types";
import { publicShareDownloadUrl } from "@/shared/api/urls";
import { triggerFormDownload } from "@/shared/lib/download";
import { formatBytes } from "@/shared/lib/format";

import { fetchShareMembers } from "../api";
import { goneCardFor, type ShareGoneCard } from "../model";

type ShareMembersProps = {
  code: string;
  accessToken: string;
  onGone: (card: ShareGoneCard) => void;
  onPasswordRequired: () => void;
};

export function ShareMembers({ code, accessToken, onGone, onPasswordRequired }: ShareMembersProps) {
  const [members, setMembers] = useState<PublicShareMember[] | null>(null);
  const [memberError, setMemberError] = useState("");
  const [memberRetry, setMemberRetry] = useState(0);

  useEffect(() => {
    let current = true;
    fetchShareMembers(code, accessToken)
      .then((result) => {
        if (current) setMembers(result.items);
      })
      .catch((caught: unknown) => {
        if (!current) return;
        const gone = goneCardFor(caught);
        if (gone) {
          onGone(gone);
          return;
        }
        if (caught instanceof ApiRequestError && caught.status === 401) {
          onPasswordRequired();
          return;
        }
        setMemberError(errorMessage(caught, "加载分享文件失败"));
      });
    return () => { current = false; };
  }, [code, accessToken, memberRetry, onGone, onPasswordRequired]);

  return (
    <div className="card share-directory-list-card">
      {memberError && (
        <div className="p-4" role="alert">
          <p>{memberError}</p>
          <button
            type="button"
            className="button secondary"
            onClick={() => {
              setMemberError("");
              setMemberRetry((previous) => previous + 1);
            }}
          >
            重试
          </button>
        </div>
      )}
      {!memberError && members === null && <p className="muted p-4" role="status">加载文件中…</p>}
      {members !== null && (
        <ul className="share-directory-list" aria-label="分享文件">
          {members.map((member) => (
            <li key={member.member_id} className="share-directory-row">
              <span className="share-directory-item-name" title={member.name}>{member.name}</span>
              <div className="share-directory-actions">
                <span className="muted share-directory-size">{formatBytes(member.size)}</span>
                <button
                  type="button"
                  className="button secondary share-directory-download-button"
                  aria-label={`下载 ${member.name}`}
                  onClick={() => triggerFormDownload(publicShareDownloadUrl(code), {
                    token: accessToken || undefined,
                    member_id: member.member_id,
                  })}
                >
                  下载
                </button>
              </div>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
