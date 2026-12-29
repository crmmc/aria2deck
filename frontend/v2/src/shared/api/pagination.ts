/**
 * C21 全量聚合读取：归档参考 无分页界面要求数据层顺序读取 V2 全部分页。
 * 任务响应优先使用游标直到 null；无游标响应继续使用 total 收敛。
 * 空页与页数上限仍用于防御异常响应；失败直接抛给调用方。
 */

export interface PageResult<T> {
  items: T[];
  total: number;
  next_cursor?: string | null;
}

export interface FetchAllPagesOptions {
  /** G4.7：页面卸载或新请求替代时中止剩余分页；signal 作为第三参数透传给 fetchPage。 */
  signal?: AbortSignal;
}

function throwIfAborted(signal: AbortSignal | undefined): void {
  if (signal?.aborted !== true) return;
  throw new DOMException("The operation was aborted.", "AbortError");
}

/** 单页读取上限防御：防止服务端异常导致无限翻页。 */
const MAX_PAGES = 10_000;

export async function fetchAllPages<T>(
  fetchPage: (page: number, cursor: string | undefined, signal: AbortSignal | undefined) => Promise<PageResult<T>>,
  options?: FetchAllPagesOptions,
): Promise<T[]> {
  const collected: T[] = [];
  let cursor: string | undefined;
  for (let page = 1; page <= MAX_PAGES; page += 1) {
    // 每页开始前检查取消：离开后剩余分页不再发出。
    throwIfAborted(options?.signal);
    const result = await fetchPage(page, cursor, options?.signal);
    collected.push(...result.items);
    if (result.items.length === 0) break;
    if (result.next_cursor !== undefined) {
      if (result.next_cursor === null) break;
      cursor = result.next_cursor;
      continue;
    }
    if (collected.length >= result.total) break;
  }
  return collected;
}
