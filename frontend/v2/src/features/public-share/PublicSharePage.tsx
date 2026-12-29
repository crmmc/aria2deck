import { useCallback, useEffect, useRef, useState } from "react";
import { useParams } from "react-router-dom";

import { ApiRequestError, errorMessage } from "@/shared/api/client";
import { publicShareDownloadUrl } from "@/shared/api/urls";
import { PaginationControls } from "@/shared/components/PaginationControls";
import { triggerFormDownload } from "@/shared/lib/download";
import { useSiteTitle } from "@/shared/lib/siteTitle";

import { BROWSE_PAGE_SIZE, browseShare, fetchShareInfo, verifyShare } from "./api";
import {
  goneCardFor,
  toShareEntryView,
  toShareInfoView,
  type ShareEntryView,
  type ShareGoneCard,
  type ShareInfoView,
} from "./model";
import { ShareDirectoryView } from "./components/ShareDirectoryView";
import { ShareDownloadActions } from "./components/ShareDownloadActions";
import { ShareMembers } from "./components/ShareMembers";
import { ShareHeader } from "./components/ShareHeader";
import { SharePasswordForm } from "./components/SharePasswordForm";

export function PublicSharePage() {
  const { code = "" } = useParams<{ code: string }>();
  return <ShareContent key={code} code={code} />;
}

function ShareContent({ code }: { code: string }) {
  const siteTitle = useSiteTitle();
  const [shareInfo, setShareInfo] = useState<ShareInfoView | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  // 410 失效分支：V2 用错误码表达 归档参考实现的 is_expired/is_exhausted 标志。
  const [goneCard, setGoneCard] = useState<ShareGoneCard | null>(null);
  // 访问令牌只存组件内存：不写 URL、localStorage 或控制台。
  const [accessToken, setAccessToken] = useState("");
  // 旧分享链接的 ?password= 只在首次渲染读一次并预填表单，不自动验密；挂载后立即从地址栏摘掉。
  const [password, setPassword] = useState(
    () => new URLSearchParams(window.location.search).get("password") ?? "",
  );
  const [passwordError, setPasswordError] = useState("");
  const [verifying, setVerifying] = useState(false);
  const verifyingRef = useRef(false);
  const [downloading, setDownloading] = useState(false);
  const [isGroup, setIsGroup] = useState(false);
  const [currentPath, setCurrentPath] = useState("");
  const [dirItems, setDirItems] = useState<ShareEntryView[]>([]);
  const [dirPage, setDirPage] = useState(1);
  const [dirTotal, setDirTotal] = useState(0);
  const [loadingDir, setLoadingDir] = useState(false);
  const [dirError, setDirError] = useState("");
  const browseRequestIdRef = useRef(0);
  const codeRef = useRef("");
  const mountedRef = useRef(true);
  const downloadTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const requirePassword = useCallback(() => {
    setAccessToken("");
    setPassword("");
    setPasswordError("请重新输入提取码");
  }, []);

  // requestId 守卫丢弃过期响应：并发导航/翻页时旧响应不得覆盖新数据
  const loadDirectory = useCallback(
    async (shareCode: string, token: string, path: string, page: number) => {
      const requestId = ++browseRequestIdRef.current;
      setLoadingDir(true);
      setDirError("");
      try {
        const result = await browseShare(shareCode, token, path, page);
        if (!mountedRef.current || requestId !== browseRequestIdRef.current) return;
        setDirItems(result.items.map(toShareEntryView));
        setDirTotal(result.total);
        setDirPage(page);
        setCurrentPath(path);
      } catch (err: unknown) {
        if (!mountedRef.current || requestId !== browseRequestIdRef.current) return;
        const card = goneCardFor(err);
        if (card !== null) {
          setGoneCard(card);
          return;
        }
        if (err instanceof ApiRequestError && err.status === 401) {
          requirePassword();
          return;
        }
        setDirError(errorMessage(err, "加载目录失败"));
      } finally {
        if (mountedRef.current && requestId === browseRequestIdRef.current) {
          setLoadingDir(false);
        }
      }
    },
    [requirePassword],
  );

  useEffect(() => {
    mountedRef.current = true;
    // 只能清掉前端这侧的地址栏、历史记录与复制链接；首个 GET 已携带的查询串无法由前端撤回。
    // 保留其它查询参数与 history.state（React Router 把路由状态放在里面）。
    const url = new URL(window.location.href);
    if (url.searchParams.has("password")) {
      url.searchParams.delete("password");
      window.history.replaceState(window.history.state, "", url);
    }
    const urlCode = code;
    // 分享码变化时清掉上一份分享的展示状态，避免残留内容与旧令牌串页。
    setShareInfo(null);
    setGoneCard(null);
    setError("");
    setAccessToken("");
    setPasswordError("");
    setDirItems([]);
    setDirTotal(0);
    setCurrentPath("");
    if (!urlCode || urlCode === "_") {
      setError("无效的分享链接");
      setLoading(false);
      return;
    }
    setLoading(true);
    codeRef.current = urlCode;
    fetchShareInfo(urlCode)
      .then((info) => {
        if (!mountedRef.current) return;
        setIsGroup(info.file_kind === "group");
        const view = toShareInfoView(info);
        setShareInfo(view);
        if (view.is_directory && !view.has_password) {
          void loadDirectory(urlCode, "", "", 1);
        }
      })
      .catch((err: unknown) => {
        if (!mountedRef.current) return;
        const card = goneCardFor(err);
        if (card !== null) {
          setGoneCard(card);
          return;
        }
        setError(errorMessage(err, "获取分享信息失败"));
      })
      .finally(() => {
        if (mountedRef.current) setLoading(false);
      });
    return () => {
      mountedRef.current = false;
      if (downloadTimerRef.current) clearTimeout(downloadTimerRef.current);
    };
  }, [code, loadDirectory]);

  // 标签页标题「文件名 - 站点标题」：站点标题晚到时随 store 更新重算。
  useEffect(() => {
    if (shareInfo === null) return;
    document.title = `${shareInfo.file_name} - ${siteTitle}`;
  }, [shareInfo, siteTitle]);

  const handlePasswordSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    // 在途守卫：首个验证请求未返回前，重复提交在入口同步拦住（F9）。
    if (verifyingRef.current) return;
    if (!password) return;
    verifyingRef.current = true;
    setVerifying(true);
    setPasswordError("");
    try {
      const res = await verifyShare(codeRef.current, password);
      if (!mountedRef.current) return;
      setAccessToken(res.access_token);
      // token 始终只留在内存；password 参数已在挂载时摘掉。
      if (shareInfo?.is_directory) {
        void loadDirectory(codeRef.current, res.access_token, "", 1);
      }
    } catch (err: unknown) {
      if (!mountedRef.current) return;
      // 410（过期、次数用尽、撤销、文件已删）与 info / 目录浏览同口径：转失效卡，不留在密码表单。
      const card = goneCardFor(err);
      if (card !== null) {
        setGoneCard(card);
        return;
      }
      setPasswordError(errorMessage(err, "密码错误"));
    } finally {
      verifyingRef.current = false;
      if (mountedRef.current) setVerifying(false);
    }
  };

  const handleDownload = () => {
    setDownloading(true);
    if (downloadTimerRef.current) clearTimeout(downloadTimerRef.current);
    downloadTimerRef.current = setTimeout(() => setDownloading(false), 2000);
    triggerFormDownload(publicShareDownloadUrl(codeRef.current), {
      token: accessToken || undefined,
    });
  };

  const handleItemDownload = (itemPath: string) => {
    triggerFormDownload(publicShareDownloadUrl(codeRef.current), {
      token: accessToken || undefined,
      path: itemPath,
    });
  };

  // 进入子目录/返回上级在事件处理器内同步重置页码，只发一笔「第 1 页」请求
  const handleDirClick = (itemPath: string) => {
    void loadDirectory(codeRef.current, accessToken, itemPath, 1);
  };

  const handleGoBack = () => {
    if (!currentPath) return;
    const parts = currentPath.split("/").filter(Boolean);
    parts.pop();
    void loadDirectory(codeRef.current, accessToken, parts.join("/"), 1);
  };

  const handleDirPageChange = (page: number) => {
    void loadDirectory(codeRef.current, accessToken, currentPath, page);
  };

  if (loading) {
    return (
      <div className="fixed inset-0 flex-center p-4">
        <div className="glass-frame animate-in max-w-400 w-full text-center py-12">
          <p className="muted">加载中...</p>
        </div>
      </div>
    );
  }

  if (error) {
    return (
      <div className="fixed inset-0 flex-center p-4">
        <div className="glass-frame animate-in max-w-400 w-full text-center py-12">
          <div className="text-4xl mb-4">😕</div>
          <h2 className="text-lg mb-2 text-danger">访问出错</h2>
          <p className="muted">{error}</p>
        </div>
      </div>
    );
  }

  if (goneCard !== null) {
    return (
      <div className="fixed inset-0 flex-center p-4">
        <div className="glass-frame animate-in max-w-400 w-full text-center py-12">
          <div className="text-4xl mb-4">{goneCard.icon}</div>
          <h2 className="text-lg mb-2">{goneCard.title}</h2>
          <p className="muted">{goneCard.hint}</p>
        </div>
      </div>
    );
  }

  if (!shareInfo) return null;

  if (shareInfo.has_password && !accessToken) {
    return (
      <SharePasswordForm
        shareInfo={shareInfo}
        password={password}
        passwordError={passwordError}
        verifying={verifying}
        onPasswordChange={setPassword}
        onSubmit={handlePasswordSubmit}
      />
    );
  }

  return (
    <div className="fixed inset-0 flex-center p-4">
      <div className="glass-frame animate-in w-full public-share-card">
        <ShareHeader shareInfo={shareInfo} isGroup={isGroup} />

        {!shareInfo.is_directory && !isGroup && (
          <ShareDownloadActions downloading={downloading} onDownload={handleDownload} />
        )}

        {isGroup && (
          <ShareMembers
            code={code}
            accessToken={accessToken}
            onGone={setGoneCard}
            onPasswordRequired={requirePassword}
          />
        )}

        {shareInfo.is_directory && (
          <>
            <ShareDirectoryView
              currentPath={currentPath}
              dirItems={dirItems}
              loadingDir={loadingDir}
              dirError={dirError}
              onGoBack={handleGoBack}
              onDirClick={handleDirClick}
              onItemDownload={handleItemDownload}
            />
            {!loadingDir && dirTotal > BROWSE_PAGE_SIZE && (
              <PaginationControls
                currentPage={dirPage}
                pageSize={BROWSE_PAGE_SIZE}
                totalFiles={dirTotal}
                onPageChange={handleDirPageChange}
              />
            )}
          </>
        )}
      </div>
    </div>
  );
}
