import { collectIssuedLinks } from "@/features/files/model";
import { absoluteUrl } from "@/shared/api/urls";

const ok = (url: string, index: number) => ({ index, url, filename: "x", error: null });
const failed = (index: number) => ({
  index,
  url: null,
  filename: null,
  error: { code: "not_found", message: "用户文件不存在" },
});

describe("collectIssuedLinks", () => {
  it("keeps successful absolute URLs in request order and counts failures", () => {
    const issued = collectIssuedLinks([ok("/api/v2/dl/a/a.pdf", 0), failed(1), ok("/api/v2/dl/b/b.bin", 2)]);
    expect(issued.urls).toEqual([absoluteUrl("/api/v2/dl/a/a.pdf"), absoluteUrl("/api/v2/dl/b/b.bin")]);
    expect(issued.failedCount).toBe(1);
  });

  it("treats an item carrying an error as failed even if a url slipped in", () => {
    expect(collectIssuedLinks([{ ...ok("/api/v2/dl/a/a.pdf", 0), error: failed(0).error }])).toEqual({
      urls: [],
      failedCount: 1,
    });
  });

  it("returns empty lists for an empty response", () => {
    expect(collectIssuedLinks([])).toEqual({ urls: [], failedCount: 0 });
  });
});
