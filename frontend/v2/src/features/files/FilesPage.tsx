import { useEffect, useState, useCallback, useMemo, useRef } from "react";
import { createPortal } from "react-dom";
import { useLocation } from "react-router-dom";

import { useToast } from "@/shared/components/toast-context";
import { BatchFailureDialog, type BatchFailure } from "@/shared/components/BatchFailureDialog";
import { PaginationControls } from "@/shared/components/PaginationControls";
import { PageHeader } from "@/shared/components/PageHeader";
import { useIsMobile } from "@/shared/hooks/useIsMobile";
import { Icon, type SortDirection } from "@/shared/components/Icon";
import { useMounted } from "@/shared/hooks/useMounted";
import { useListSelection } from "@/shared/hooks/useListSelection";
import { ApiRequestError, errorMessage } from "@/shared/api/client";
import type { DownloadLinkEntry, FileListResponse, PackViewResponse } from "@/shared/api/types";
import { triggerBatchDownloads, triggerFileDownload } from "@/shared/lib/download";
import { formatBytes } from "@/shared/lib/format";
import { requestModalClose } from "@/shared/ui/modalClose";
import { batchDeleteFiles, createPack, fetchEntries, fetchFiles, issueDownloadLinks, precomputePack, renameFile, searchFiles, type RootFileQuery } from "./api";
import {
  browseItemKey,
  collectIssuedLinks,
  formatFileDate,
  rootFileFilters,
  toBrowseItemView,
  toFileView,
  toSearchHitView,
  type BrowseItemView,
  type FileView,
  type FilterCondition,
  type SearchHitView,
} from "./model";
import { BrowseFolderView } from "./components/BrowseFolderView";
import { SearchModal } from "./components/SearchModal";
import { FileToolbar, type BrowseContext, type SortField, type SortOrder } from "./components/FileToolbar";
import { PackDialog } from "./components/PackDialog";
import { RootFileTable } from "./components/RootFileTable";
import { PackEntryButton } from "./components/PackEntryButton";
import { CreateShareDialog, type ShareSelection } from "./components/CreateShareDialog";
import { DownloadLinksDialog, type DownloadLinksDialogState } from "./components/DownloadLinksDialog";
import { FilterPopover } from "./components/FilterPopover";

const LOCATE_HIGHLIGHT_MS = 1800;
const BROWSE_PAGE_SIZE = 200;
const ROOT_PAGE_SIZE = 10;
const BATCH_DOWNLOAD_INTERVAL_MS = 1200;
const INITIAL_ROOT_QUERY: RootFileQuery = {
  page: 1, pageSize: ROOT_PAGE_SIZE, sort: "created_at", order: "desc", filters: "",
};

/** G5.7：打包预检被拒绝的来源展示项。 */
export interface PackRejection {
  name: string;
  reason: string;
}

// 目录排序独立于根列表：时间选项下推到目录接口的 modified_at_ms，目录视图只出现这三个字段。
type BrowseSortField = Exclude<SortField, "type">;
const BROWSE_SORT_PARAM: Record<BrowseSortField, "name" | "size" | "modified_at_ms"> = {
  name: "name",
  size: "size",
  created_at: "modified_at_ms",
};
const DEFAULT_BROWSE_SORT: { field: BrowseSortField; order: SortOrder } = { field: "name", order: "asc" };

interface HistoryFileLocation {
  fileId: number;
  historyId: number;
}

function parseLocationId(value: string | null): number {
  return /^[1-9]\d*$/.test(value ?? "") ? Number(value) : NaN;
}

function historyFileLocation(search: string): HistoryFileLocation | null {
  const params = new URLSearchParams(search);
  const fileId = parseLocationId(params.get("locate_id"));
  const historyId = parseLocationId(params.get("locate_history_id"));
  return Number.isSafeInteger(fileId) && Number.isSafeInteger(historyId)
    ? { fileId, historyId }
    : null;
}

export function FilesPage() {
  const { showToast, showConfirm } = useToast();
  const { search: routeSearch } = useLocation();
  const [files, setFiles] = useState<FileView[]>([]);
  const [typeOptions, setTypeOptions] = useState<string[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [renaming, setRenaming] = useState<number | null>(null);
  const [newName, setNewName] = useState("");

  const [rootQuery, setRootQuery] = useState(INITIAL_ROOT_QUERY);
  const rootQueryRef = useRef(rootQuery);
  const rootRequestIdRef = useRef(0);
  const historyRetryRef = useRef<HistoryFileLocation | null>(null);
  const { page: currentPage, pageSize, sort: sortField, order: sortOrder } = rootQuery;

  // Search state（toolbar 是唯一输入源；弹窗只展示结果）
  const [toolbarSearchKeyword, setToolbarSearchKeyword] = useState("");
  const [showSearchModal, setShowSearchModal] = useState(false);
  const [searchKeyword, setSearchKeyword] = useState("");
  const [searchResults, setSearchResults] = useState<SearchHitView[]>([]);
  const [searchLoading, setSearchLoading] = useState(false);
  const [searchError, setSearchError] = useState<string | null>(null);
  const [searchTruncated, setSearchTruncated] = useState(false);
  const [searchGlobal, setSearchGlobal] = useState(false);
  const [highlightUserFileId, setHighlightUserFileId] = useState<number | null>(null);
  const rootHighlightTimeout = useRef<number | undefined>(undefined);
  const [highlightName, setHighlightName] = useState<string | null>(null);
  const searchCloseTargetRef = useRef<Element | null>(null);
  const toolbarSearchInputRef = useRef<HTMLInputElement>(null);
  const searchRequestIdRef = useRef(0);

  // Batch selection state
  const [isBatchOperating, setIsBatchOperating] = useState(false);
  const [batchFailures, setBatchFailures] = useState<BatchFailure[]>([]);
  // 签发进行中：批量下载与导出链接共用一把锁，避免并发签发两批令牌。
  const [issuing, setIssuing] = useState(false);
  const [linksDialog, setLinksDialog] = useState<DownloadLinksDialogState | null>(null);

  // Folder browsing state（in-page navigation）
  const [browseContext, setBrowseContext] = useState<BrowseContext | null>(null);
  const [browseContents, setBrowseContents] = useState<BrowseItemView[]>([]);
  const [browseLoading, setBrowseLoading] = useState(false);
  const [browsePage, setBrowsePage] = useState(1);
  const [browseTotal, setBrowseTotal] = useState(0);
  const [browseSort, setBrowseSort] = useState(DEFAULT_BROWSE_SORT);
  const browseSortRef = useRef(DEFAULT_BROWSE_SORT);
  const browseRequestIdRef = useRef(0);
  const isInsideFolder = browseContext !== null;

  // 最近一次创建成功的打包任务：由入口按钮按它的身份驱动首次完成刷新。
  const [createdPack, setCreatedPack] = useState<PackViewResponse | null>(null);
  const packCreateRequestIdRef = useRef(0);
  const [downloadingFile, setDownloadingFile] = useState<number | null>(null);

  const [conditions, setConditions] = useState<FilterCondition[]>([]);
  const [filterOpen, setFilterOpen] = useState(false);
  const [filterClosing, setFilterClosing] = useState(false);
  const filterButtonRef = useRef<HTMLButtonElement>(null);

  const activeFilterCount = conditions.filter((condition) => condition.value !== "").length;

  const rootSelectionIds = useMemo(() => files.map((file) => file.id), [files]);
  const browseSelectionIds = useMemo(
    () => browseContents.map((item) => browseItemKey(browseContext?.path ?? [], item.name)),
    [browseContext, browseContents],
  );
  const rootSelection = useListSelection(rootSelectionIds);
  const browseSelection = useListSelection(browseSelectionIds);
  const selectedFiles = rootSelection.selected;
  const selectedBrowseFiles = browseSelection.selected;
  const {
    clear: clearRootSelection,
    toggle: toggleFileSelection,
    toggleAll: toggleRootSelectionAll,
    handleKeyDown: handleRootSelectionKeyDown,
  } = rootSelection;
  const {
    clear: clearBrowseSelection,
    toggle: toggleBrowseItemSelection,
    toggleAll: toggleBrowseSelectionAll,
    handleKeyDown: handleBrowseSelectionKeyDown,
  } = browseSelection;

  // 批量下载与导出链接都不接受文件夹：两处入口共用同一判定，文案各自保留。
  const rootSelectionHasFolder = useMemo(
    () => files.some((file) => file.isDirectory && selectedFiles.has(file.id)),
    [files, selectedFiles],
  );
  const browseSelectionHasFolder = useMemo(
    () => browseContents.some(
      (item) => item.isDirectory && selectedBrowseFiles.has(browseItemKey(browseContext?.path ?? [], item.name)),
    ),
    [browseContents, browseContext, selectedBrowseFiles],
  );

  // Share dialog state
  const [shareSelection, setShareSelection] = useState<ShareSelection | null>(null);
  // Pack dialog state
  const [packDialogOpen, setPackDialogOpen] = useState(false);
  // 打开弹窗时捕获的选择快照：数量、预估与确认都读它，后台刷新文件列表不影响本次弹窗。
  const [packFileIds, setPackFileIds] = useState<number[]>([]);
  const [packSize, setPackSize] = useState<number | null>(null);
  const [availableSpace, setAvailableSpace] = useState<number | null>(null);
  // G5.7：预检中被拒绝的来源（文件名 + 中文原因），存在拒绝项时禁用确认，不静默缩减来源。
  const [packRejections, setPackRejections] = useState<PackRejection[]>([]);
  const [packOutputName, setPackOutputName] = useState("");
  const [packDeleteSource, setPackDeleteSource] = useState(false);
  const [packing, setPacking] = useState(false);
  const [packLoading, setPackLoading] = useState(false);

  // Pagination state
  const [totalFiles, setTotalFiles] = useState(0);

  // 关闭弹窗或卸载后，在途搜索的响应不再写回；被丢弃请求的 finally 不会再恢复 loading，
  // 所以关闭时同步恢复，避免工具栏查询按钮停在“查询中…”。
  const closeSearchModal = useCallback(() => {
    searchCloseTargetRef.current = null;
    searchRequestIdRef.current += 1;
    setShowSearchModal(false);
    setSearchLoading(false);
  }, []);

  useEffect(() => () => {
    searchRequestIdRef.current += 1;
  }, []);

  const isMobile = useIsMobile();
  const mounted = useMounted();

  useEffect(() => {
    if (showSearchModal) {
      document.body.style.overflow = "hidden";
    } else {
      document.body.style.overflow = "";
    }
    return () => {
      document.body.style.overflow = "";
    };
  }, [showSearchModal]);

  // 搜索定位：高亮行渲染后滚动到可视区域中央
  useEffect(() => {
    if (highlightUserFileId == null) return;
    const frame = requestAnimationFrame(() => {
      document
        .querySelector(`[data-file-id="${highlightUserFileId}"]`)
        ?.scrollIntoView({ block: "center" });
    });
    return () => cancelAnimationFrame(frame);
  }, [highlightUserFileId]);

  const applyRootPage = useCallback((response: FileListResponse, query: RootFileQuery) => {
    const resolved = { ...query, page: response.page };
    rootQueryRef.current = resolved;
    setRootQuery(resolved);
    setFiles(response.items.map(toFileView));
    setTotalFiles(response.total);
    setTypeOptions(response.type_options);
    clearRootSelection();
  }, [clearRootSelection]);

  const loadFiles = useCallback(async (query = rootQueryRef.current) => {
    const id = ++rootRequestIdRef.current;
    historyRetryRef.current = null;
    rootQueryRef.current = query;
    setRootQuery(query);
    clearRootSelection();
    setHighlightUserFileId(null);
    setLoading(true);
    setError(null);
    try {
      let response = await fetchFiles(query);
      if (id !== rootRequestIdRef.current) return;
      const lastPage = Math.max(1, Math.ceil(response.total / query.pageSize));
      if (query.page > lastPage) {
        response = await fetchFiles({ ...query, page: lastPage });
        if (id !== rootRequestIdRef.current) return;
      }
      applyRootPage(response, query);
    } catch (err) {
      if (id === rootRequestIdRef.current) setError(errorMessage(err, "读取文件失败"));
    } finally {
      if (id === rootRequestIdRef.current) setLoading(false);
    }
  }, [applyRootPage, clearRootSelection]);

  const changeFilters = (next: FilterCondition[]) => {
    setConditions(next);
    const query = rootQueryRef.current;
    const filters = rootFileFilters(next);
    if (filters !== query.filters) void loadFiles({ ...query, page: 1, filters });
  };

  // Keyboard shortcut for search (Cmd/Ctrl + F)
  useEffect(() => {
    const handleKeyDown = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key === "f") {
        e.preventDefault();
        toolbarSearchInputRef.current?.focus();
      }
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, []);

  const changeSort = (sort: SortField, order: SortOrder) => {
    if (isInsideFolder) {
      // 目录排序独立维护：只重发目录第 1 页请求，根列表页码、排序与筛选不被改写。
      if (sort === "type") return;
      changeBrowseSort(sort, order);
      return;
    }
    const query = rootQueryRef.current;
    if (query.sort !== sort || query.order !== order) {
      void loadFiles({ ...query, page: 1, sort, order });
    }
  };

  const handleSort = (field: SortField) => changeSort(
    field,
    sortField === field
      ? (sortOrder === "asc" ? "desc" : "asc")
      : (field === "name" || field === "type" ? "asc" : "desc"),
  );

  const getSortIcon = (field: SortField): SortDirection => {
    if (sortField !== field) return "none";
    return sortOrder;
  };

  const runSearch = useCallback(async () => {
    const keyword = toolbarSearchKeyword.trim();
    if (!keyword) {
      showToast("请输入关键词", "warning");
      return;
    }
    setSearchKeyword(keyword);
    setShowSearchModal(true);
    setSearchLoading(true);
    setSearchError(null);
    const requestId = ++searchRequestIdRef.current;
    try {
      // C08：V2 作用域参数只支持整个目录（file_id），不支持目录内子路径；
      // 非全局且在目录中时，按目录 id 作为作用域。
      const scopeFileId = !searchGlobal && browseContext ? browseContext.fileId : null;
      const response = await searchFiles(keyword, scopeFileId);
      if (requestId !== searchRequestIdRef.current) return;
      setSearchResults(response.hits.map(toSearchHitView));
      setSearchTruncated(response.truncated);
    } catch (err) {
      if (requestId !== searchRequestIdRef.current) return;
      setSearchResults([]);
      setSearchTruncated(false);
      setSearchError((err as Error).message);
    } finally {
      if (requestId === searchRequestIdRef.current) setSearchLoading(false);
    }
  }, [toolbarSearchKeyword, searchGlobal, browseContext, showToast]);

  // 目录浏览分页加载：requestId 守卫丢弃过期响应；contents、total 和 page 只在成功后一起提交，
  // 导航失败时保留旧页的行与页码。排序下推到后端：全局排序后再分页，页面直接用返回顺序。
  const loadBrowsePage = useCallback(
    async (fileId: number, path: string | undefined, page: number) => {
      const requestId = ++browseRequestIdRef.current;
      setBrowseLoading(true);
      try {
        const { field, order } = browseSortRef.current;
        const result = await fetchEntries(
          fileId, path ?? "", page, BROWSE_PAGE_SIZE, BROWSE_SORT_PARAM[field], order,
        );
        if (requestId !== browseRequestIdRef.current) return null;
        setBrowseContents(result.items.map(toBrowseItemView));
        setBrowseTotal(result.total);
        setBrowsePage(page);
        return result;
      } catch (err) {
        if (requestId !== browseRequestIdRef.current) return null;
        throw err;
      } finally {
        if (requestId === browseRequestIdRef.current) setBrowseLoading(false);
      }
    },
    [],
  );

  // 退出目录视图：作废在途目录请求、清空分页状态并复位目录排序（下次进入从默认名称升序开始）
  const clearBrowseState = useCallback(() => {
    browseRequestIdRef.current += 1;
    browseSortRef.current = DEFAULT_BROWSE_SORT;
    setBrowseSort(DEFAULT_BROWSE_SORT);
    setBrowseContext(null);
    setBrowseContents([]);
    clearBrowseSelection();
    setBrowseTotal(0);
    setBrowsePage(1);
  }, [clearBrowseSelection]);

  // 目录内改变排序：回到目录第 1 页并携带新排序请求；根列表的查询状态（页码、排序、筛选）不被改写。
  const changeBrowseSort = (field: BrowseSortField, order: SortOrder) => {
    const current = browseSortRef.current;
    if (current.field === field && current.order === order) return;
    browseSortRef.current = { field, order };
    setBrowseSort(browseSortRef.current);
    if (!browseContext) return;
    const path = browseContext.path.length > 0 ? browseContext.path.join("/") : undefined;
    clearBrowseSelection();
    loadBrowsePage(browseContext.fileId, path, 1).catch((err) => {
      showToast(`排序失败: ${(err as Error).message}`, "error");
    });
  };

  const handleBrowseSort = (field: SortField) => changeSort(
    field,
    browseSort.field === field
      ? (browseSort.order === "asc" ? "desc" : "asc")
      : (field === "name" ? "asc" : "desc"),
  );

  const getBrowseSortIcon = (field: SortField): SortDirection => {
    if (browseSort.field !== field) return "none";
    return browseSort.order;
  };

  const locateInsideFolder = useCallback(async (item: SearchHitView, trigger: Element) => {
    const segments = item.entryPath?.split("/").filter(Boolean) ?? [];
    const name = segments[segments.length - 1];
    const parentSegments = segments.slice(0, -1);
    // G5.4：搜索弹窗关闭或定位被替代后触发器失效，迟到的成功/失败响应都不再写任何状态。
    const isCurrent = () => trigger === searchCloseTargetRef.current;
    try {
      const result = await loadBrowsePage(
        item.userFileId,
        parentSegments.length > 0 ? parentSegments.join("/") : undefined,
        1,
      );
      if (!result || !isCurrent()) return;
      // 条目命中的 display_name 就是文件夹名。
      setBrowseContext({ fileId: item.userFileId, fileName: item.name, path: parentSegments });
      clearRootSelection();
      clearBrowseSelection();
      if (!name || !result.items.some((c) => c.name === name)) {
        showToast("定位失败：未在文件夹中找到该文件", "error");
        return;
      }
      setHighlightName(name);
      window.setTimeout(() => setHighlightName(null), LOCATE_HIGHLIGHT_MS);
      requestModalClose(trigger);
    } catch (err) {
      if (!isCurrent()) return;
      showToast(`定位失败: ${(err as Error).message}`, "error");
    }
  }, [showToast, loadBrowsePage, clearRootSelection, clearBrowseSelection]);

  const locateRootFile = useCallback(async (source: HistoryFileLocation | { fileId: number; trigger: Element }) => {
    const { fileId } = source;
    const trigger = "trigger" in source ? source.trigger : null;
    const historyId = "historyId" in source ? source.historyId : undefined;
    const requestId = ++rootRequestIdRef.current;
    const isCurrent = () => (
      requestId === rootRequestIdRef.current && (trigger === null || trigger === searchCloseTargetRef.current)
    );
    let query = rootQueryRef.current;
    if (historyId !== undefined) {
      historyRetryRef.current = { fileId, historyId };
      setLoading(true);
      setError(null);
      setHighlightUserFileId(null);
    }
    try {
      const response = await fetchFiles(query, fileId, historyId).catch((err: unknown) => {
        if (!(err instanceof ApiRequestError) || err.status !== 404 || !query.filters || !isCurrent()) throw err;
        query = { ...query, filters: "" };
        return fetchFiles(query, fileId, historyId);
      });
      if (!isCurrent()) return;
      if (!response.items.some((file) => file.id === fileId)) {
        // 受控域文案直接提示：不经过 errorMessage 回退，也不触发 404 重试分支。
        if (historyId !== undefined) {
          setError("加载文件失败");
        } else {
          showToast("定位失败：未在当前列表找到该文件", "error");
        }
        return;
      }
      clearBrowseState();
      if (query.filters !== rootQueryRef.current.filters) setConditions([]);
      historyRetryRef.current = null;
      setError(null);
      applyRootPage(response, query);
      setHighlightUserFileId(fileId);
      window.clearTimeout(rootHighlightTimeout.current);
      rootHighlightTimeout.current = window.setTimeout(() => setHighlightUserFileId(null), LOCATE_HIGHLIGHT_MS);
      if (trigger !== null) requestModalClose(trigger);
    } catch (err) {
      if (!isCurrent()) return;
      if (historyId !== undefined) {
        setError(err instanceof ApiRequestError && err.status === 404 ? "文件已移除" : "加载文件失败");
        return;
      }
      showToast(`定位失败：${errorMessage(err, "读取文件失败")}`, "error");
    } finally {
      if (requestId === rootRequestIdRef.current) setLoading(false);
    }
  }, [applyRootPage, clearBrowseState, showToast]);

  useEffect(() => {
    const target = historyFileLocation(routeSearch);
    void (target ? locateRootFile(target) : loadFiles());
    return () => {
      rootRequestIdRef.current += 1;
      window.clearTimeout(rootHighlightTimeout.current);
    };
  }, [loadFiles, locateRootFile, routeSearch]);

  const retryRootPage = () => {
    const target = historyRetryRef.current;
    if (target) {
      void locateRootFile(target);
      return;
    }
    void loadFiles();
  };

  const handleLocate = (item: SearchHitView, trigger: Element) => {
    searchCloseTargetRef.current = trigger;
    if (item.entryPath === null) {
      void locateRootFile({ fileId: item.userFileId, trigger });
      return;
    }
    void locateInsideFolder(item, trigger);
  };

  const handleToolbarSearchKeyDown = (e: React.KeyboardEvent) => {
    // 输入法合成期的回车是确认候选，不是提交；keyCode 229 覆盖部分浏览器在 compositionend 之后才报的状态。
    if (e.nativeEvent.isComposing || e.keyCode === 229) return;
    if (e.key === "Enter") {
      void runSearch();
    }
  };

  const handleDelete = async (file: FileView) => {
    const confirmMsg = file.isDirectory
      ? `确定要删除文件夹 "${file.name}" 吗？`
      : `确定要删除文件 "${file.name}" 吗？`;

    const confirmed = await showConfirm({
      title: "删除确认",
      message: confirmMsg,
      confirmText: "删除",
      danger: true,
    });
    if (!confirmed) return;

    try {
      const result = await batchDeleteFiles([file.id]);
      const item = result.results[0];
      if (!item?.accepted) {
        showToast(`删除失败：${item?.error?.message ?? "未知错误"}`, "error");
        return;
      }
      void loadFiles();
    } catch (err) {
      showToast(`删除失败: ${(err as Error).message}`, "error");
    }
  };

  const handleBatchDelete = async () => {
    if (selectedFiles.size === 0) {
      showToast("请先选择要删除的文件", "warning");
      return;
    }

    const selectedList = files.filter((f) => selectedFiles.has(f.id));
    const confirmed = await showConfirm({
      title: "批量删除",
      message: `确定要删除选中的 ${selectedList.length} 个文件吗？`,
      confirmText: "删除",
      danger: true,
    });
    if (!confirmed) return;

    setIsBatchOperating(true);
    try {
      const result = await batchDeleteFiles(selectedList.map((f) => f.id));
      if (result.rejected_count > 0) {
        const nameById = new Map(selectedList.map((f) => [f.id, f.name]));
        setBatchFailures(
          result.results
            .filter((item) => !item.accepted)
            .map((item) => ({
              label: nameById.get(item.file_id) ?? `文件 ${item.file_id}`,
              reason: item.error?.message ?? "未知错误",
            })),
        );
        showToast(
          `已受理 ${result.accepted_count} 个文件，${result.rejected_count} 个删除失败`,
          "warning",
        );
      } else {
        showToast(`已删除 ${result.accepted_count} 个文件`, "success");
      }
      void loadFiles();
    } catch (err) {
      showToast(`删除失败: ${(err as Error).message}`, "error");
    } finally {
      setIsBatchOperating(false);
    }
  };

  /** 签发一批链接：请求失败给 toast 并返回 null，逐项失败由调用方按 failedCount 汇总。 */
  const issueLinks = async (entries: DownloadLinkEntry[]) => {
    try {
      return collectIssuedLinks((await issueDownloadLinks(entries)).links);
    } catch (err) {
      showToast(`生成下载链接失败: ${(err as Error).message}`, "error");
      return null;
    }
  };

  const handleBatchDownload = async () => {
    if (selectedFiles.size === 0) return;
    if (rootSelectionHasFolder) {
      showToast("当前选择包含文件夹，无法批量下载，请先打包后下载", "warning");
      return;
    }

    setIssuing(true);
    try {
      const issued = await issueLinks(
        files.filter((file) => selectedFiles.has(file.id)).map((file) => ({ file_id: file.id })),
      );
      if (!issued) return;
      if (issued.failedCount > 0) {
        showToast(`${issued.failedCount} 个文件未能生成链接：文件不存在或无权访问`, "warning");
      }
      if (issued.urls.length === 0) return;
      showToast(`正在发送已选 ${issued.urls.length} 个文件的下载请求，请稍候...`, "info");
      // C24：归档参考 节奏 1200ms，显式传入。
      await triggerBatchDownloads(issued.urls, BATCH_DOWNLOAD_INTERVAL_MS);
      showToast(`已完成 ${issued.urls.length} 个文件的下载触发`, "success");
    } finally {
      setIssuing(false);
    }
  };

  /** 导出下载链接：签发一次，弹窗内只读展示；重开即重新签发。 */
  const openLinksDialog = async () => {
    if (isInsideFolder) {
      if (browseSelectionHasFolder) {
        showToast("当前选择包含文件夹，无法生成链接，请仅选择文件", "warning");
        return;
      }
    } else if (rootSelectionHasFolder) {
      showToast("当前选择包含文件夹，无法生成链接，请先打包后下载", "warning");
      return;
    }
    const entries = isInsideFolder && browseContext
      ? Array.from(selectedBrowseFiles, (path) => ({ file_id: browseContext.fileId, path }))
      : files.filter((file) => selectedFiles.has(file.id)).map((file) => ({ file_id: file.id }));
    if (entries.length === 0) return;
    setLinksDialog({ status: "issuing", count: entries.length });
    setIssuing(true);
    try {
      const issued = await issueLinks(entries);
      // 签发期间可用右上角 × 关闭：结果只写回仍在签发中的弹窗，关闭后不重开。
      setLinksDialog((prev) => {
        if (prev?.status !== "issuing") return prev;
        return issued ? { status: "ready", links: issued.urls, failedCount: issued.failedCount } : null;
      });
    } finally {
      setIssuing(false);
    }
  };

  const openPackDialog = async () => {
    if (selectedFiles.size === 0) {
      showToast("请先选择要打包的文件", "warning");
      return;
    }
    const fileIds = files.filter((f) => selectedFiles.has(f.id)).map((f) => f.id);
    setPackFileIds(fileIds);
    setPackRejections([]);
    setPackDialogOpen(true);
    setPackLoading(true);
    setPackSize(null);
    setAvailableSpace(null);
    setPackOutputName("");
    try {
      const result = await precomputePack(fileIds);
      setPackSize(result.total_size);
      setAvailableSpace(result.available_bytes);
      setPackRejections(
        result.items
          .filter((item) => !item.accepted)
          .map((item) => ({
            name: item.display_name ?? `文件 ${item.user_file_id}`,
            reason: item.error?.message ?? "未知错误",
          })),
      );
    } catch (err) {
      showToast(`获取信息失败: ${(err as Error).message}`, "error");
      requestModalClose(document.querySelector('dialog[aria-label="创建打包任务"]'));
    } finally {
      setPackLoading(false);
    }
  };

  const handlePackConfirm = async (trigger: Element) => {
    // G5.7：存在预检拒绝项时禁止确认，不静默缩减来源。
    if (packRejections.length > 0) return;
    const requestId = ++packCreateRequestIdRef.current;
    setPacking(true);
    try {
      // 输出名留空由后端按当前打包格式生成 archive.<format>。
      const created = await createPack(packFileIds, packOutputName, packDeleteSource);
      // 同签名活跃任务存在时后端直接返回它，删除选项以首次提交为准；响应没有复用标识，只能比对不一致。
      const reused = created.delete_source !== packDeleteSource;
      showToast(
        reused
          ? `已存在同签名任务，将以首次提交的删除选项为准，完成后${created.delete_source ? "删除" : "保留"}源文件`
          : "打包任务已创建",
        reused ? "warning" : "success",
      );
      requestModalClose(trigger);
      clearRootSelection();
      setPackOutputName("");
      setPackDeleteSource(false);
      // 只有最新一次创建请求驱动入口按钮，迟到的旧响应不覆盖任务身份；卸载后由入口按钮的 mountedRef 拦截读取。
      if (requestId === packCreateRequestIdRef.current) setCreatedPack(created);
    } catch (err) {
      showToast(`创建打包任务失败: ${(err as Error).message}`, "error");
    } finally {
      setPacking(false);
    }
  };

  const toggleSelectAll = useCallback(() => {
    toggleRootSelectionAll();
  }, [toggleRootSelectionAll]);

  const selectedSize = useMemo(() => {
    return files
      .filter((f) => selectedFiles.has(f.id))
      .reduce((sum, f) => sum + f.size, 0);
  }, [files, selectedFiles]);

  const selectedBrowseSize = useMemo(() => {
    return browseContents
      .filter((item) => selectedBrowseFiles.has([...(browseContext?.path ?? []), item.name].join("/")))
      .reduce((sum, item) => sum + item.size, 0);
  }, [browseContents, browseContext, selectedBrowseFiles]);

  const handleRename = async (file: FileView) => {
    if (!newName.trim()) {
      showToast("请输入新名称", "warning");
      return;
    }

    try {
      await renameFile(file.id, newName.trim());
      setRenaming(null);
      setNewName("");
      void loadFiles();
    } catch (err) {
      showToast(`重命名失败: ${(err as Error).message}`, "error");
    }
  };

  const startRename = (file: FileView) => {
    setRenaming(file.id);
    setNewName(file.name);
  };

  const cancelRename = () => {
    setRenaming(null);
    setNewName("");
  };

  const handleDownload = async (fileId: number, subpath?: string) => {
    setDownloadingFile(fileId);
    try {
      const issued = await issueLinks([
        subpath === undefined ? { file_id: fileId } : { file_id: fileId, path: subpath },
      ]);
      if (!issued) return;
      if (issued.failedCount > 0) {
        showToast("未能生成链接：文件不存在或无权访问", "error");
        return;
      }
      // 不传 download 属性：文件名由服务端 Content-Disposition（库内 display_name）决定。
      triggerFileDownload(issued.urls[0]);
    } finally {
      setDownloadingFile(null);
    }
  };

  // 从根目录进入文件夹：切换上下文后发一笔「第 1 页」请求，失败时清空上下文回根列表。
  const enterFolder = async (file: FileView) => {
    setBrowseContext({ fileId: file.id, fileName: file.name, path: [] });
    clearRootSelection();
    clearBrowseSelection();
    setBrowsePage(1);
    setBrowseTotal(0);
    try {
      const result = await loadBrowsePage(file.id, undefined, 1);
      if (!result) return;
    } catch (err) {
      showToast(`打开文件夹失败: ${(err as Error).message}`, "error");
      setBrowseContext(null);
    }
  };

  const navigateIntoSubfolder = async (name: string) => {
    if (!browseContext) return;
    const newPath = [...browseContext.path, name];
    try {
      const result = await loadBrowsePage(browseContext.fileId, newPath.join("/"), 1);
      if (!result) return;
      setBrowseContext((prev) => (prev ? { ...prev, path: newPath } : prev));
      clearBrowseSelection();
    } catch (err) {
      showToast(`打开文件夹失败: ${(err as Error).message}`, "error");
    }
  };

  const navigateToBreadcrumb = async (index: number) => {
    if (!browseContext) return;
    const newPath = index < 0 ? [] : browseContext.path.slice(0, index + 1);
    try {
      const result = await loadBrowsePage(
        browseContext.fileId,
        newPath.length > 0 ? newPath.join("/") : undefined,
        1,
      );
      if (!result) return;
      setBrowseContext((prev) => (prev ? { ...prev, path: newPath } : prev));
      clearBrowseSelection();
    } catch (err) {
      showToast(`导航失败: ${(err as Error).message}`, "error");
    }
  };

  // 目录内翻页：成功且取得非空结果后才清空旧选择；失败保留当前页与全部选择。
  const handleBrowsePageChange = useCallback(
    (page: number) => {
      if (!browseContext) return;
      const path = browseContext.path.length > 0 ? browseContext.path.join("/") : undefined;
      loadBrowsePage(browseContext.fileId, path, page)
        .then((result) => {
          if (result && result.items.length > 0) clearBrowseSelection();
        })
        .catch((err) => {
          showToast(`翻页失败: ${(err as Error).message}`, "error");
        });
    },
    [browseContext, loadBrowsePage, showToast, clearBrowseSelection],
  );

  const returnToRoot = () => {
    searchCloseTargetRef.current = null;
    clearBrowseState();
    // 目录浏览期间根列表查询未被改写：按进入前保存的原页码、排序与筛选重读一次，表头与数据一致。
    void loadFiles();
  };

  // Browse file selection helpers
  const toggleAllBrowseFiles = useCallback(() => {
    toggleBrowseSelectionAll();
  }, [toggleBrowseSelectionAll]);

  const handleBrowseBatchDownload = async () => {
    if (!browseContext || selectedBrowseFiles.size === 0) return;
    if (browseSelectionHasFolder) {
      showToast("当前选择包含文件夹，无法批量下载，请仅选择文件", "warning");
      return;
    }

    setIssuing(true);
    try {
      const issued = await issueLinks(
        Array.from(selectedBrowseFiles, (path) => ({ file_id: browseContext.fileId, path })),
      );
      if (!issued) return;
      if (issued.failedCount > 0) {
        showToast(`${issued.failedCount} 个文件未能生成链接：文件不存在或无权访问`, "warning");
      }
      if (issued.urls.length === 0) return;
      showToast(`正在发送已选 ${issued.urls.length} 个文件的下载请求...`, "info");
      await triggerBatchDownloads(issued.urls, BATCH_DOWNLOAD_INTERVAL_MS);
      showToast(`已完成 ${issued.urls.length} 个文件的下载触发`, "success");
    } finally {
      setIssuing(false);
    }
  };

  const handlePackTaskComplete = useCallback(() => {
    if (!historyRetryRef.current) void loadFiles();
  }, [loadFiles]);

  const hasBulkSelection = isInsideFolder ? selectedBrowseFiles.size > 0 : !loading && !error && selectedFiles.size > 0;

  return (
    <div className={`glass-frame full-height animate-in${hasBulkSelection ? " has-bulk" : ""}`}>
      <PageHeader
        title="文件"
        description="管理您下载的文件"
        actions={<PackEntryButton createdTask={createdPack} onTaskComplete={handlePackTaskComplete} />}
      />

      <section className="panel list-panel file-list-panel" aria-label="文件列表">
        <FileToolbar
          isInsideFolder={isInsideFolder}
          browseContext={browseContext}
          browseContents={browseContents}
          browseTotal={browseTotal}
          sortField={isInsideFolder ? browseSort.field : sortField}
          sortOrder={isInsideFolder ? browseSort.order : sortOrder}
          toolbarSearchKeyword={toolbarSearchKeyword}
          searchGlobal={searchGlobal}
          searchLoading={searchLoading}
          searchInputRef={toolbarSearchInputRef}
          filterButtonRef={filterButtonRef}
          filterActiveCount={activeFilterCount}
          filterOpen={filterOpen}
          onToggleFilter={() => (filterOpen ? setFilterClosing(true) : setFilterOpen(true))}
          onReturnToRoot={returnToRoot}
          onNavigateToBreadcrumb={navigateToBreadcrumb}
          onSortChange={changeSort}
          onToolbarSearchKeywordChange={setToolbarSearchKeyword}
          onToolbarSearchKeyDown={handleToolbarSearchKeyDown}
          onSearchGlobalChange={setSearchGlobal}
          onSearchSubmit={() => { void runSearch(); }}
        />
        {!isInsideFolder && activeFilterCount > 0 && (
          <div className="filter-status">
            {!loading && !error && <span role="status">筛选结果共 {totalFiles} 项</span>}
            <button type="button" className="link-btn" onClick={() => changeFilters([])}>清除筛选</button>
          </div>
        )}
        {isInsideFolder ? (
          <BrowseFolderView
            isMobile={isMobile}
            browseLoading={browseLoading}
            browseContext={browseContext}
            browseContents={browseContents}
            selectedBrowseFiles={selectedBrowseFiles}
            highlightName={highlightName}
            onSort={handleBrowseSort}
            getSortIcon={getBrowseSortIcon}
            onToggleAllBrowseFiles={toggleAllBrowseFiles}
            onToggleBrowseFileSelection={toggleBrowseItemSelection}
            onSelectionKeyDown={handleBrowseSelectionKeyDown}
            onNavigateIntoSubfolder={navigateIntoSubfolder}
            onDownload={(subpath) => {
              void handleDownload(browseContext.fileId, subpath);
            }}
            onUnavailableDelete={() => {
              showToast("文件夹内暂不支持在此页面单文件直接删除", "warning");
            }}
          />
        ) : (
          <RootFileTable
            isMobile={isMobile}
            loading={loading}
            error={error}
            sortedFiles={files}
            filteredEmpty={activeFilterCount > 0}
            onClearFilter={() => changeFilters([])}
            onRetry={retryRootPage}
            selectedFiles={selectedFiles}
            renaming={renaming}
            newName={newName}
            downloadingFile={downloadingFile}
            highlightUserFileId={highlightUserFileId}
            onSort={handleSort}
            getSortIcon={getSortIcon}
            onToggleSelectAll={toggleSelectAll}
            onToggleFileSelection={toggleFileSelection}
            onSelectionKeyDown={handleRootSelectionKeyDown}
            onNewNameChange={setNewName}
            onRename={handleRename}
            onCancelRename={cancelRename}
            onStartRename={startRename}
            onEnterFolder={(file) => { void enterFolder(file); }}
            onDownload={(file) => { void handleDownload(file.id); }}
            onShare={(file) => setShareSelection({ userFileId: file.id, fileName: file.name })}
            onDelete={(file) => { void handleDelete(file); }}
            formatDate={formatFileDate}
          />
        )}
      </section>

      {isInsideFolder ? (
        !browseLoading && browseTotal > BROWSE_PAGE_SIZE && (
          <PaginationControls
            currentPage={browsePage}
            pageSize={BROWSE_PAGE_SIZE}
            totalFiles={browseTotal}
            onPageChange={handleBrowsePageChange}
          />
        )
      ) : (
        <PaginationControls
          currentPage={currentPage}
          pageSize={pageSize}
          totalFiles={totalFiles}
          onPageChange={(page) => {
            const query = rootQueryRef.current;
            if (query.page !== page) void loadFiles({ ...query, page });
          }}
          onPageSizeChange={(size) => { void loadFiles({ ...rootQueryRef.current, page: 1, pageSize: size }); }}
        />
      )}

      {hasBulkSelection && mounted && createPortal(
        <div className="file-bulk-layer">
          <div className="bulk-bar" role="region" aria-label={isInsideFolder ? "目录文件批量操作" : "文件批量操作"}>
            <span className="bulk-count">已选 <strong>{isInsideFolder ? selectedBrowseFiles.size : selectedFiles.size}</strong> 项</span>
            <span className="bulk-size">{formatBytes(isInsideFolder ? selectedBrowseSize : selectedSize)}</span>
            <span className="bulk-divider" />
            <button
              type="button"
              className="button secondary btn-sm"
              onClick={() => { void (isInsideFolder ? handleBrowseBatchDownload() : handleBatchDownload()); }}
              disabled={issuing || (!isInsideFolder && isBatchOperating)}
            >
              <Icon name="download" className="icon-sm" />{issuing ? "处理中…" : "批量下载"}
            </button>
            <button
              type="button"
              className="button secondary btn-sm"
              onClick={() => { void openLinksDialog(); }}
              disabled={issuing || (!isInsideFolder && isBatchOperating)}
            >
              <Icon name="link" className="icon-sm" />{issuing ? "生成链接…" : "导出下载链接"}
            </button>
            {!isInsideFolder && (
              <>
                {selectedFiles.size >= 2 && (
                  <button
                    type="button"
                    className="button secondary btn-sm"
                    disabled={rootSelectionHasFolder || isBatchOperating}
                    title={rootSelectionHasFolder ? "多文件分享只支持普通文件" : undefined}
                    onClick={() => setShareSelection({
                      userFileIds: files.filter((file) => selectedFiles.has(file.id)).map((file) => file.id),
                    })}
                  >
                    创建分享
                  </button>
                )}
                <button
                  type="button"
                  className="button secondary btn-sm"
                  onClick={() => { void openPackDialog(); }}
                  disabled={isBatchOperating}
                >
                  <Icon name="archive" className="icon-sm" />打包
                </button>
                <button
                  type="button"
                  className="button danger btn-sm"
                  onClick={() => { void handleBatchDelete(); }}
                  disabled={isBatchOperating}
                >
                  <Icon name="trash" className="icon-sm" />{isBatchOperating ? "删除中..." : "删除"}
                </button>
              </>
            )}
            <button
              type="button"
              className="icon-btn"
              aria-label="取消选择"
              onClick={() => {
                if (isInsideFolder) clearBrowseSelection();
                else clearRootSelection();
              }}
            >
              <Icon name="x" className="icon-sm" />
            </button>
          </div>
        </div>,
        document.body,
      )}

      {/* Filter Popover */}
      {filterOpen && mounted && (
        <FilterPopover
          conditions={conditions}
          typeOptions={typeOptions}
          trigger={filterButtonRef.current}
          closing={filterClosing}
          onChange={changeFilters}
          onRequestClose={() => setFilterClosing(true)}
          onClosed={() => {
            setFilterOpen(false);
            setFilterClosing(false);
          }}
        />
      )}

      {/* Search result modal */}
      {showSearchModal && mounted && createPortal(
        <SearchModal
          keyword={searchKeyword}
          results={searchResults}
          loading={searchLoading}
          error={searchError}
          truncated={searchTruncated}
          onLocate={handleLocate}
          onClose={closeSearchModal}
        />,
        document.body,
      )}

      {/* Pack Dialog */}
      {packDialogOpen && mounted && createPortal(
        <PackDialog
          selectedCount={packFileIds.length}
          packSize={packSize}
          availableSpace={availableSpace}
          rejections={packRejections}
          packOutputName={packOutputName}
          packDeleteSource={packDeleteSource}
          packLoading={packLoading}
          packing={packing}
          onClose={() => setPackDialogOpen(false)}
          onOutputNameChange={setPackOutputName}
          onDeleteSourceChange={setPackDeleteSource}
          onConfirm={(trigger) => { void handlePackConfirm(trigger); }}
        />,
        document.body,
      )}
      {/* Download links dialog */}
      {linksDialog && (
        <DownloadLinksDialog state={linksDialog} onClose={() => setLinksDialog(null)} />
      )}
      {/* Share Dialog */}
      {shareSelection && (
        <CreateShareDialog
          {...shareSelection}
          onClose={() => setShareSelection(null)}
        />
      )}
      <BatchFailureDialog failures={batchFailures} onClose={() => setBatchFailures([])} />
    </div>
  );
}
