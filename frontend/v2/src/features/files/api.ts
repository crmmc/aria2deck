import { api } from "@/shared/api/client";
import { downloadLinksUrl } from "@/shared/api/urls";
import type {
  DownloadLinkEntry,
  DownloadLinksResponse,
  FileBatchDeleteResponse,
  FileEntryListResponse,
  FileItemResponse,
  FileListResponse,
  FileSearchResponse,
  PackClearRecordsResponse,
  PackListResponse,
  PackPrecomputeResponse,
  PackViewResponse,
  ShareCreateOptions,
  ShareItemResponse,
} from "@/shared/api/types";
import type { SortField, SortOrder } from "./model";

export interface RootFileQuery {
  page: number;
  pageSize: number;
  sort: SortField;
  order: SortOrder;
  filters: string;
}

export function fetchFiles(
  query: RootFileQuery,
  locateId?: number,
  locateHistoryId?: number,
): Promise<FileListResponse> {
  const params = new URLSearchParams(query.filters);
  params.set("page", String(query.page));
  params.set("page_size", String(query.pageSize));
  params.set("sort", query.sort);
  params.set("order", query.order);
  if (locateId !== undefined) params.set("locate_id", String(locateId));
  if (locateHistoryId !== undefined) params.set("locate_history_id", String(locateHistoryId));
  return api.get<FileListResponse>(`/api/v2/files?${params.toString()}`);
}

export async function searchFiles(
  term: string,
  scopeFileId: number | null,
): Promise<FileSearchResponse> {
  const params = new URLSearchParams({ search: term });
  if (scopeFileId !== null) params.set("scope", String(scopeFileId));
  return api.get<FileSearchResponse>(`/api/v2/files?${params.toString()}`);
}

export async function fetchEntries(
  fileId: number,
  path: string,
  page: number,
  pageSize: number,
  sort: "name" | "size" | "modified_at_ms",
  order: SortOrder,
): Promise<FileEntryListResponse> {
  const params = new URLSearchParams({
    path,
    page: String(page),
    page_size: String(pageSize),
    sort,
    order,
  });
  return api.get<FileEntryListResponse>(`/api/v2/files/${fileId}/entries?${params.toString()}`);
}

export async function renameFile(fileId: number, name: string): Promise<FileItemResponse> {
  return api.patch<FileItemResponse>(`/api/v2/files/${fileId}`, { name });
}

/** F1 批量删除走真正的批量端点（FILE-06），不在页面循环单删。 */
export async function batchDeleteFiles(fileIds: number[]): Promise<FileBatchDeleteResponse> {
  return api.del<FileBatchDeleteResponse>("/api/v2/files", { file_ids: fileIds });
}

/** 临时下载链接签发：逐项受理，调用方按 error 过滤后再触发下载。 */
export async function issueDownloadLinks(
  entries: DownloadLinkEntry[],
): Promise<DownloadLinksResponse> {
  return api.post<DownloadLinksResponse>(downloadLinksUrl(), { entries });
}

export async function createShare(
  selection: number | number[],
  options: ShareCreateOptions,
): Promise<ShareItemResponse> {
  return api.post<ShareItemResponse>("/api/v2/shares", {
    ...(Array.isArray(selection) ? { user_file_ids: selection } : { user_file_id: selection }),
    expires_in_seconds: options.expires_in_seconds ?? null,
    max_downloads: options.max_downloads ?? null,
    password: options.password ?? null,
  });
}

export async function precomputePack(
  userFileIds: number[],
): Promise<PackPrecomputeResponse> {
  return api.post<PackPrecomputeResponse>("/api/v2/packs/precompute", { items: userFileIds });
}

export async function createPack(
  userFileIds: number[],
  outputName: string,
  deleteSource: boolean,
): Promise<PackViewResponse> {
  return api.post<PackViewResponse>("/api/v2/packs", {
    items: userFileIds,
    output_name: outputName,
    delete_source: deleteSource,
  });
}

/** F1 打包任务卡：本人最近任务（新任务在前）。 */
export async function fetchPacks(limit: number): Promise<PackListResponse> {
  return api.get<PackListResponse>(`/api/v2/packs?limit=${limit}`);
}

export async function cancelPack(packId: number): Promise<void> {
  await api.post(`/api/v2/packs/${packId}/cancel`);
}

export async function deletePackRecord(packId: number): Promise<void> {
  await api.del(`/api/v2/packs/${packId}/record`);
}

/** P1 批量清空终态打包记录（保留输出文件，PACK A3）。 */
export async function clearPackRecords(): Promise<PackClearRecordsResponse> {
  return api.del<PackClearRecordsResponse>("/api/v2/packs/records");
}
