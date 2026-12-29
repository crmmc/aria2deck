import { useCallback, useEffect, useMemo, useReducer, useRef, useState } from "react";

import { useToast } from "@/shared/components/toast-context";
import { useClipboard } from "@/shared/hooks/useClipboard";
import { PageHeader } from "@/shared/components/PageHeader";
import { deleteShares, fetchSharesAll, revokeAllShares, revokeShares, shareCopyText } from "./api";
import {
  filterRecords,
  getEffectiveStatus,
  initialSharesState,
  sharesReducer,
  sortShareRecords,
  toShareRecordView,
  type ShareFilterStatus,
  type ShareRecordView,
} from "./model";
import { SharesToolbar } from "./components/SharesToolbar";
import { SharesList } from "./components/SharesList";

export function SharesPage() {
  const { showToast, showConfirm } = useToast();
  const [state, dispatch] = useReducer(sharesReducer, initialSharesState);
  const mountedRef = useRef(true);
  const requestIdRef = useRef(0);
  const sharesAbortRef = useRef<AbortController | null>(null);
  const selectAllRef = useRef<HTMLInputElement>(null);
  // G5.8：单条失效/删除的进行中 id 集合，在途期间禁用对应操作并防重入。
  const [pendingIds, setPendingIds] = useState<Set<number>>(new Set());
  // G5.9：页面维护的当前时间，按最近到期时间推进；计数、筛选与卡片状态共用同一个 now。
  const [nowMs, setNowMs] = useState(() => Date.now());

  useEffect(() => {
    const upcoming = state.records
      .filter(
        (record) =>
          record.status === "active" && record.expiresAtMs !== null && record.expiresAtMs > nowMs,
      )
      .map((record) => record.expiresAtMs as number);
    if (upcoming.length === 0) return undefined;
    const timer = window.setTimeout(() => setNowMs(Date.now()), Math.min(...upcoming) - nowMs);
    return () => window.clearTimeout(timer);
  }, [state.records, nowMs]);

  const loadShares = useCallback(async () => {
    // G4.7：新一轮加载替代在途加载，卸载时统一中止，剩余分页不再发出。
    sharesAbortRef.current?.abort();
    const controller = new AbortController();
    sharesAbortRef.current = controller;
    const requestId = ++requestIdRef.current;
    dispatch({ type: "load_start" });
    try {
      // C21：顺序聚合全部 V2 页后再交给 reducer，保持 归档参考 无分页界面。
      const items = await fetchSharesAll(controller.signal);
      if (!mountedRef.current || requestId !== requestIdRef.current) return;
      dispatch({
        type: "load_success",
        records: sortShareRecords(items.map(toShareRecordView)),
      });
    } catch {
      if (!mountedRef.current || requestId !== requestIdRef.current) return;
      showToast("加载分享记录失败", "error");
    } finally {
      if (mountedRef.current && requestId === requestIdRef.current) {
        dispatch({ type: "load_finish" });
      }
    }
  }, [showToast]);

  useEffect(() => {
    mountedRef.current = true;
    loadShares();
    return () => {
      mountedRef.current = false;
      sharesAbortRef.current?.abort();
    };
  }, [loadShares]);

  const copy = useClipboard();
  const copyLink = useCallback(
    (record: ShareRecordView) => {
      // C01：V2 不回传明文密码，有密码分享复制走 V2 安全格式（密码行占位提示）。
      void copy(shareCopyText({ code: record.shareCode, has_password: record.hasPassword }, null));
    },
    [copy],
  );

  const revokeShare = useCallback(
    async (id: number) => {
      // 单条失效与一键失效一样不可恢复：先走危险确认，取消不发请求。
      const confirmed = await showConfirm({
        title: "失效分享",
        message: "确定要让这条分享链接失效吗？此操作不可恢复。",
        confirmText: "确定失效",
        danger: true,
      });
      if (!confirmed) return;
      // G5.8：在途期间禁用该行操作，重复点击不发出第二个请求。
      if (pendingIds.has(id)) return;
      setPendingIds((prev) => new Set(prev).add(id));
      try {
        const result = await revokeShares([id]);
        const first = result.results[0];
        if (result.rejected_count > 0 || !first?.ok) {
          showToast("操作失败：" + (first?.error?.message ?? "未知错误"), "error");
          return;
        }
        showToast("分享已失效", "success");
        if (mountedRef.current) loadShares();
      } catch (err) {
        showToast("操作失败：" + (err as Error).message, "error");
      } finally {
        setPendingIds((prev) => {
          const next = new Set(prev);
          next.delete(id);
          return next;
        });
      }
    },
    [showConfirm, showToast, loadShares, pendingIds],
  );

  const deleteShare = useCallback(
    async (id: number) => {
      const confirmed = await showConfirm({
        title: "删除分享",
        message: "确定要删除这条分享记录吗？",
        confirmText: "删除",
        danger: true,
      });
      if (!confirmed) return;
      // G5.8：在途期间禁用该行操作，重复点击不发出第二个请求。
      if (pendingIds.has(id)) return;
      setPendingIds((prev) => new Set(prev).add(id));
      try {
        const result = await deleteShares([id]);
        if (result.rejected_count > 0) {
          showToast("删除失败：" + (result.results[0]?.error?.message ?? "未知错误"), "error");
        } else {
          showToast("分享已删除", "success");
        }
        if (mountedRef.current) loadShares();
      } catch (err) {
        showToast("删除失败：" + (err as Error).message, "error");
      } finally {
        setPendingIds((prev) => {
          const next = new Set(prev);
          next.delete(id);
          return next;
        });
      }
    },
    [showToast, showConfirm, loadShares, pendingIds],
  );

  const revokeAllSharesHandler = useCallback(async () => {
    // 界面不可达的 归档参考 防御分支：工具栏只在 hasRecords 时渲染该按钮，故豁免覆盖率。
    /* v8 ignore next 4 */
    if (state.records.length === 0) {
      showToast("没有分享记录", "warning");
      return;
    }

    const confirmed = await showConfirm({
      title: "一键失效全部",
      message: "确定要让所有活跃的分享链接失效吗？此操作不可恢复。",
      confirmText: "确定失效",
      danger: true,
    });
    if (!confirmed) return;

    dispatch({ type: "set_operating", operating: true });
    try {
      await revokeAllShares();
      showToast("已让所有分享失效", "success");
      if (mountedRef.current) loadShares();
    } catch (err) {
      showToast("操作失败：" + (err as Error).message, "error");
    } finally {
      if (mountedRef.current) dispatch({ type: "set_operating", operating: false });
    }
  }, [state.records.length, showToast, showConfirm, loadShares]);

  const toggleRecordSelection = useCallback((id: number) => {
    dispatch({ type: "toggle_selected", id });
  }, []);

  const filterCounts = useMemo<Record<ShareFilterStatus, number>>(() => {
    const counts = { all: state.records.length, active: 0, expired: 0, revoked: 0 };
    state.records.forEach((record) => {
      counts[getEffectiveStatus(record, nowMs)] += 1;
    });
    return counts;
  }, [state.records, nowMs]);

  const filteredRecords = useMemo(
    () => filterRecords(state.records, state.searchKeyword, state.filterStatus, nowMs),
    [state.records, state.searchKeyword, state.filterStatus, nowMs],
  );

  const allVisibleSelected =
    filteredRecords.length > 0 && filteredRecords.every((r) => state.selectedIds.has(r.id));
  const someVisibleSelected = filteredRecords.some((r) => state.selectedIds.has(r.id));

  useEffect(() => {
    if (selectAllRef.current) {
      selectAllRef.current.indeterminate = someVisibleSelected && !allVisibleSelected;
    }
  }, [someVisibleSelected, allVisibleSelected]);

  const toggleSelectAll = useCallback(() => {
    if (allVisibleSelected) {
      dispatch({ type: "clear_selected" });
    } else {
      dispatch({ type: "set_selected", ids: filteredRecords.map((r) => r.id) });
    }
  }, [allVisibleSelected, filteredRecords]);

  const batchDeleteShares = useCallback(async () => {
    const selectedList = state.records.filter((r) => state.selectedIds.has(r.id));
    if (selectedList.length === 0) {
      showToast("请先选择要删除的记录", "warning");
      return;
    }

    const confirmed = await showConfirm({
      title: "删除分享",
      message: `确定要删除选中的 ${selectedList.length} 条分享记录吗？`,
      confirmText: "删除",
      danger: true,
    });
    if (!confirmed) return;

    dispatch({ type: "set_operating", operating: true });
    try {
      const result = await deleteShares(selectedList.map((r) => r.id));
      dispatch({ type: "clear_selected" });
      if (result.rejected_count > 0) {
        showToast(
          `已删除 ${result.accepted_count} 条分享记录，${result.rejected_count} 条删除失败`,
          "warning",
        );
      } else {
        showToast(`已删除 ${result.accepted_count} 条分享记录`, "success");
      }
    } catch (err) {
      showToast("部分删除失败：" + (err as Error).message, "error");
    } finally {
      if (mountedRef.current) {
        dispatch({ type: "set_operating", operating: false });
        loadShares();
      }
    }
  }, [state.records, state.selectedIds, showToast, showConfirm, loadShares]);

  return (
    <div className="glass-frame full-height animate-in">
      <PageHeader title="分享管理" description="管理你的文件分享链接" />

      <section className="panel list-panel" aria-label="分享列表">
        <SharesToolbar
          selectedCount={state.selectedIds.size}
          allSelected={allVisibleSelected}
          filterCounts={filterCounts}
          filterStatus={state.filterStatus}
          searchKeyword={state.searchKeyword}
          isOperating={state.isOperating}
          hasRecords={state.records.length > 0}
          onToggleSelectAll={toggleSelectAll}
          onBatchDelete={batchDeleteShares}
          onRevokeAll={revokeAllSharesHandler}
          onFilterStatusChange={(status) => dispatch({ type: "set_filter_status", status })}
          onSearchKeywordChange={(keyword: string) => dispatch({ type: "set_search_keyword", keyword })}
        />
        <div className="record-head">
          <input
            ref={selectAllRef}
            type="checkbox"
            aria-label="选择全部分享"
            checked={allVisibleSelected}
            onChange={toggleSelectAll}
          />
          <span>文件与提取码</span><span>状态</span><span>有效期</span><span className="text-right">操作</span>
        </div>
        <SharesList
          loading={state.loading}
          filteredRecords={filteredRecords}
          selectedIds={state.selectedIds}
          pendingIds={pendingIds}
          nowMs={nowMs}
          onToggleSelection={toggleRecordSelection}
          onCopyLink={copyLink}
          onRevoke={revokeShare}
          onDelete={deleteShare}
        />
      </section>
    </div>
  );
}
