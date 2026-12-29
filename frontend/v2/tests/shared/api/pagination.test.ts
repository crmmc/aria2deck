import { fetchAllPages } from "@/shared/api/pagination";

function paged(totalItems: number, pageSize: number) {
  return (page: number) => {
    const start = (page - 1) * pageSize;
    const items = Array.from({ length: Math.max(0, Math.min(pageSize, totalItems - start)) }, (_, i) => start + i);
    return Promise.resolve({ items, total: totalItems });
  };
}

describe("fetchAllPages", () => {
  it("顺序读取全部页并聚合（超过单页 100 条）", async () => {
    const fetchPage = jest.fn(paged(250, 100));
    const result = await fetchAllPages(fetchPage);
    expect(result).toHaveLength(250);
    expect(result[0]).toBe(0);
    expect(result[249]).toBe(249);
    expect(fetchPage).toHaveBeenCalledTimes(3);
    expect(fetchPage.mock.calls.map(([p]) => p)).toEqual([1, 2, 3]);
  });

  it("顺序使用游标读取 250 条并停止于 null", async () => {
    const fetchPage = jest.fn((page: number, cursor?: string) => {
      const start = cursor === undefined ? 0 : Number(cursor.slice(0, cursor.indexOf(":")));
      const items = Array.from(
        { length: Math.max(0, Math.min(100, 250 - start)) },
        (_, index) => start + index,
      );
      return Promise.resolve({
        items,
        total: 250,
        next_cursor: page < 3 ? `${start + 100}:${start + 100}` : null,
      });
    });
    const result = await fetchAllPages(fetchPage);
    expect(result).toHaveLength(250);
    expect(new Set(result).size).toBe(250);
    expect(result[0]).toBe(0);
    expect(result[249]).toBe(249);
    expect(fetchPage.mock.calls).toEqual([
      [1, undefined],
      [2, "100:100"],
      [3, "200:200"],
    ]);
  });

  it("游标模式遇到空页立即终止", async () => {
    const fetchPage = jest.fn().mockResolvedValue({
      items: [],
      total: 100,
      next_cursor: "1:1",
    });
    const result = await fetchAllPages(fetchPage);
    expect(result).toEqual([]);
    expect(fetchPage).toHaveBeenCalledTimes(1);
  });

  it("单页即全部时只读一页", async () => {
    const fetchPage = jest.fn(paged(7, 100));
    const result = await fetchAllPages(fetchPage);
    expect(result).toEqual([0, 1, 2, 3, 4, 5, 6]);
    expect(fetchPage).toHaveBeenCalledTimes(1);
  });

  it("total 为 0 的空列表读一页即停", async () => {
    const fetchPage = jest.fn(paged(0, 100));
    const result = await fetchAllPages(fetchPage);
    expect(result).toEqual([]);
    expect(fetchPage).toHaveBeenCalledTimes(1);
  });

  it("中途空页提前终止，不无限翻页", async () => {
    const fetchPage = jest
      .fn()
      .mockResolvedValueOnce({ items: [1, 2, 3], total: 300 })
      .mockResolvedValueOnce({ items: [], total: 300 });
    const result = await fetchAllPages(fetchPage);
    expect(result).toEqual([1, 2, 3]);
    expect(fetchPage).toHaveBeenCalledTimes(2);
  });

  it("总数中途增长时按增长后的总量继续读取", async () => {
    const fetchPage = jest
      .fn()
      .mockResolvedValueOnce({ items: [1, 2], total: 4 })
      .mockResolvedValueOnce({ items: [3, 4], total: 6 })
      .mockResolvedValueOnce({ items: [5, 6], total: 6 });
    const result = await fetchAllPages(fetchPage);
    expect(result).toEqual([1, 2, 3, 4, 5, 6]);
    expect(fetchPage).toHaveBeenCalledTimes(3);
  });

  it("总数中途缩小时按已收集量达标即停", async () => {
    const fetchPage = jest
      .fn()
      .mockResolvedValueOnce({ items: [1, 2, 3], total: 100 })
      .mockResolvedValueOnce({ items: [4], total: 4 });
    const result = await fetchAllPages(fetchPage);
    expect(result).toEqual([1, 2, 3, 4]);
    expect(fetchPage).toHaveBeenCalledTimes(2);
  });

  it("某页读取失败时抛出，不返回部分数据", async () => {
    const failure = new Error("network down");
    const fetchPage = jest
      .fn()
      .mockResolvedValueOnce({ items: [1], total: 3 })
      .mockRejectedValueOnce(failure);
    await expect(fetchAllPages(fetchPage)).rejects.toThrow("network down");
  });
});

describe("G4.7 fetchAllPages AbortSignal 透传", () => {
  it("signal 作为第三回调参数逐页透传", async () => {
    const controller = new AbortController();
    const seenSignals: Array<AbortSignal | undefined> = [];
    const fetchPage = jest.fn(
      (page: number, _cursor: string | undefined, signal: AbortSignal | undefined) => {
        seenSignals.push(signal);
        return Promise.resolve({ items: [page], total: 5 });
      },
    );
    const result = await fetchAllPages(fetchPage, { signal: controller.signal });
    expect(result).toEqual([1, 2, 3, 4, 5]);
    expect(seenSignals).toHaveLength(5);
    seenSignals.forEach((signal) => expect(signal).toBe(controller.signal));
  });

  it("第 2 页后取消：后续页请求数为 0，整体以 AbortError 拒绝", async () => {
    const controller = new AbortController();
    const fetchPage = jest.fn((page: number) => {
      if (page === 2) controller.abort();
      return Promise.resolve({ items: [page], total: 5 });
    });
    const caught = await fetchAllPages(fetchPage, { signal: controller.signal }).catch(
      (error: unknown) => error,
    );
    expect(fetchPage).toHaveBeenCalledTimes(2);
    expect(caught).toMatchObject({ name: "AbortError" });
  });

  it("开始时已取消：一页都不请求", async () => {
    const controller = new AbortController();
    controller.abort();
    const fetchPage = jest.fn();
    await expect(
      fetchAllPages(fetchPage, { signal: controller.signal }),
    ).rejects.toMatchObject({ name: "AbortError" });
    expect(fetchPage).not.toHaveBeenCalled();
  });

  it("未传 signal 时行为与旧版一致", async () => {
    const fetchPage = jest.fn(paged(250, 100));
    const result = await fetchAllPages(fetchPage);
    expect(result).toHaveLength(250);
    expect(fetchPage).toHaveBeenCalledTimes(3);
  });
});
