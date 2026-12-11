import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";

import { AppProviders } from "@/app/providers";
import { FilesPage } from "@/features/files/FilesPage";
import type { UserResponse } from "@/shared/api/types";

const mockFetch = jest.fn();
global.fetch = mockFetch as unknown as typeof fetch;

const ME: UserResponse = {
  status: "active",
  id: 1, username: "admin", is_admin: true, quota_bytes: 1,
  is_initial_password: false, pending_delete: false,
  used_bytes: 0, reserved_bytes: 0, available_bytes: 1,
};

const MB = 1024 * 1024;
function fileItem(id: number, name: string, overrides: Record<string, unknown> = {}) {
  return { id, display_name: name, kind: "file", size: id * 100, created_at_ms: id,
    file_type: overrides.kind === "directory" ? "文件夹" : name.split(".").at(-1), ...overrides };
}

/** 默认数据：zip×2（一大一小）、mp4×1、文件夹×1。 */
const PAGE_ITEMS = [
  fileItem(4, "素材", { kind: "directory", size: 0 }),
  fileItem(3, "movie.mp4", { size: 300 * MB }),
  fileItem(2, "big.zip", { size: 200 * MB }),
  fileItem(1, "small.zip", { size: MB }),
];

function filesEnvelope(items: unknown[], total = items.length, page = 1, pageSize = 10) {
  return {
    items,
    type_options: ["文件夹", "mp4", "txt", "zip"],
    total,
    page,
    page_size: pageSize,
    space: { quota_bytes: 1000, used_bytes: 100, reserved_bytes: 50, available_bytes: 850, limited: false },
  };
}

function json(status: number, body: unknown): unknown {
  return { status, ok: status >= 200 && status < 300, json: () => Promise.resolve(body) };
}

type Handler = (url: string, init?: { method?: string; body?: string }) => unknown;

function setup(handler?: Handler): void {
  mockFetch.mockReset();
  window.localStorage.clear();
  mockFetch.mockImplementation(async (url: string, init?: { method?: string; body?: string }) => {
    if (url === "/api/v2/auth/me") return json(200, ME);
    if (url === "/api/v2/public/site-info") return json(200, { site_title: "Aria2Deck" });
    if (url.startsWith("/api/v2/packs?") && (!init?.method || init.method === "GET")) {
      return json(200, { items: [] });
    }
    if (handler) {
      const result = await handler(url, init);
      if (typeof result === "object" && result !== null && "status" in result) return result;
      if (result !== undefined) return json(200, result);
    }
    if (url.startsWith("/api/v2/files?")) {
      const params = new URL(url, "http://localhost").searchParams;
      if (params.get("type_ne") === "zip") return json(200, filesEnvelope(PAGE_ITEMS.slice(0, 2)));
      if (params.get("size_gte") === String(100 * MB)) {
        return json(200, filesEnvelope(params.has("type_eq") ? [] : PAGE_ITEMS.slice(1, 3)));
      }
      return json(200, filesEnvelope(PAGE_ITEMS));
    }
    return json(404, { error: { code: "not_found", message: "未找到" } });
  });
}

function renderPage() {
  return render(
    <MemoryRouter initialEntries={["/files"]}>
      <AppProviders>
        <FilesPage />
      </AppProviders>
    </MemoryRouter>,
  );
}

/** 只取文件名单元格里的名称（排除 meta 行的「文件/文件夹」）。 */
const visibleRowNames = () =>
  [...document.querySelectorAll(".file-row .file-name strong, .file-row .file-name .file-name-btn")]
    .map((el) => el.textContent);

type User = ReturnType<typeof userEvent.setup>;

async function addCondition(user: User, pick: { rule?: string; value: string }) {
  await user.click(screen.getByRole("button", { name: "筛选" }));
  await user.click(screen.getByRole("button", { name: "＋ 添加条件" }));
  if (pick.rule) {
    await user.click(screen.getByRole("button", { name: "条件 1 规则" }));
    await user.click(screen.getByRole("option", { name: pick.rule }));
  }
  await user.click(screen.getByRole("button", { name: "条件 1 指标" }));
  await user.click(screen.getByRole("option", { name: pick.value }));
}

let originalShowModal: HTMLDialogElement["showModal"] | undefined;
let originalClose: HTMLDialogElement["close"] | undefined;

beforeEach(() => {
  if (typeof Element.prototype.scrollIntoView !== "function") {
    Element.prototype.scrollIntoView = jest.fn();
  }
  originalShowModal = HTMLDialogElement.prototype.showModal;
  originalClose = HTMLDialogElement.prototype.close;
  Object.defineProperty(HTMLDialogElement.prototype, "showModal", {
    configurable: true,
    value: jest.fn(function showModal(this: HTMLDialogElement) {
      this.setAttribute("open", "");
    }),
  });
  Object.defineProperty(HTMLDialogElement.prototype, "close", {
    configurable: true,
    value: jest.fn(function close(this: HTMLDialogElement) {
      this.removeAttribute("open");
    }),
  });
});

afterEach(() => {
  if (originalShowModal) {
    Object.defineProperty(HTMLDialogElement.prototype, "showModal", { configurable: true, value: originalShowModal });
  } else {
    Reflect.deleteProperty(HTMLDialogElement.prototype, "showModal");
  }
  if (originalClose) {
    Object.defineProperty(HTMLDialogElement.prototype, "close", { configurable: true, value: originalClose });
  } else {
    Reflect.deleteProperty(HTMLDialogElement.prototype, "close");
  }
  document.querySelectorAll("dialog").forEach((dialog) => dialog.removeAttribute("open"));
});

describe("FilesPage 全库筛选", () => {
  it("筛选 → 计数与徽标 → 全选只选可见行 → 打包不含隐藏项", async () => {
    const user = userEvent.setup();
    setup();
    renderPage();
    await screen.findByText("small.zip");

    await addCondition(user, { rule: "≠", value: "zip" });

    // 两个 zip 行被隐藏，状态行与徽标出现
    expect(visibleRowNames()).toEqual(["素材", "movie.mp4"]);
    expect(screen.getByText("筛选结果共 2 项")).toBeInTheDocument();
    expect(document.querySelector(".filter-badge")?.textContent).toBe("1");

    await user.click(screen.getByRole("checkbox", { name: "全选" }));
    expect(document.querySelector(".bulk-count strong")?.textContent).toBe("2");

    await user.click(screen.getByRole("button", { name: "打包" }));
    await waitFor(() => {
      const call = mockFetch.mock.calls.find(([url]) => String(url) === "/api/v2/packs/precompute");
      expect(call).toBeDefined();
      expect(JSON.parse(String(call?.[1]?.body))).toEqual({ items: [4, 3] });
    });
  });

  it("先选中再被筛掉的行自动移出选择集", async () => {
    const user = userEvent.setup();
    setup();
    renderPage();
    await screen.findByText("small.zip");

    const smallRow = screen.getByText("small.zip").closest(".file-row") as HTMLElement;
    await user.click(smallRow.querySelector("input[type=checkbox]") as HTMLElement);
    expect(document.querySelector(".bulk-count strong")?.textContent).toBe("1");

    await addCondition(user, { rule: "≠", value: "zip" });
    await waitFor(() => {
      expect(document.querySelector(".bulk-bar")).toBeNull();
    });
  });

  it("清除筛选恢复全部行与状态行", async () => {
    const user = userEvent.setup();
    setup();
    renderPage();
    await screen.findByText("small.zip");

    await addCondition(user, { rule: "≠", value: "zip" });
    expect(visibleRowNames()).toHaveLength(2);

    await user.click(within(document.querySelector(".filter-status") as HTMLElement).getByRole("button", { name: "清除筛选" }));
    expect(visibleRowNames()).toHaveLength(4);
    expect(screen.queryByText(/筛选结果共/)).not.toBeInTheDocument();
    expect(document.querySelector(".filter-badge")).toBeNull();
  });

  it("大小条件排除文件夹，筛选至空显示专属空态", async () => {
    const user = userEvent.setup();
    setup();
    renderPage();
    await screen.findByText("small.zip");

    await user.click(screen.getByRole("button", { name: "筛选" }));
    await user.click(screen.getByRole("button", { name: "＋ 添加条件" }));
    await user.click(screen.getByRole("button", { name: "条件 1 字段" }));
    await user.click(screen.getByRole("option", { name: "大小" }));
    await user.click(screen.getByRole("button", { name: "条件 1 指标" }));
    await user.click(screen.getByRole("option", { name: "100 MB" }));

    // ≥100MB：big.zip 与 movie.mp4 命中；文件夹被大小条件排除
    expect(visibleRowNames()).toEqual(["movie.mp4", "big.zip"]);
    await user.click(screen.getByRole("button", { name: "＋ 添加条件" }));
    await user.click(screen.getByRole("button", { name: "条件 2 字段" }));
    await user.click(screen.getByRole("option", { name: "类型" }));
    await user.click(screen.getByRole("button", { name: "条件 2 指标" }));
    await user.click(screen.getByRole("option", { name: "文件夹" }));

    expect(await screen.findByText("没有符合筛选条件的文件")).toBeInTheDocument();
    expect(screen.queryByText("暂无文件")).not.toBeInTheDocument();
    await user.click(within(document.querySelector(".filter-status") as HTMLElement).getByRole("button", { name: "清除筛选" }));
    expect(visibleRowNames()).toHaveLength(4);
  });

  it("翻页后筛选条件对新页继续生效", async () => {
    const user = userEvent.setup();
    const pageOne = Array.from({ length: 10 }, (_, i) => fileItem(i + 1, `page1_${i + 1}.zip`));
    const filteredPage = Array.from({ length: 10 }, (_, i) => fileItem(i + 21, `filtered_${i + 1}.txt`));
    const filteredLast = [fileItem(31, "last.txt")];
    setup((url) => {
      const params = new URL(url, "http://localhost").searchParams;
      if (params.get("type_eq") === "txt") {
        if (params.get("page") === "2") return filesEnvelope(filteredLast, 11, 2);
        return filesEnvelope(filteredPage, 11, 1);
      }
      if (url.startsWith("/api/v2/files?")) return filesEnvelope(pageOne, 21, 1);
      return undefined;
    });
    renderPage();
    await screen.findByText("page1_1.zip");

    await addCondition(user, { value: "txt" });
    await screen.findByText("filtered_1.txt");
    expect(screen.getByText("筛选结果共 11 项")).toBeInTheDocument();
    await user.click(screen.getByRole("checkbox", { name: "全选" }));

    await user.click(screen.getByRole("button", { name: "下一页" }));
    await screen.findByText("last.txt");
    expect(visibleRowNames()).toEqual(["last.txt"]);
    expect(screen.queryByRole("region", { name: "文件批量操作" })).not.toBeInTheDocument();
  });

  it("搜索定位命中被筛选隐藏的行时自动清除筛选并高亮", async () => {
    const user = userEvent.setup();
    setup((url) => {
      if (url.includes("search=")) {
        return {
          hits: [{ user_file_id: 1, display_name: "small.zip", path: "small.zip", size: MB, kind: "file" }],
          truncated: false,
        };
      }
      if (url.includes("locate_id=1") && url.includes("type_ne=zip")) {
        return json(404, { error: { code: "not_found", message: "文件不存在或不符合筛选条件" } });
      }
      return undefined;
    });
    renderPage();
    await screen.findByText("small.zip");

    // 先加筛选把 small.zip 隐藏
    await addCondition(user, { rule: "≠", value: "zip" });
    expect(visibleRowNames()).not.toContain("small.zip");
    await user.keyboard("{Escape}");

    // 搜索并定位
    await user.type(screen.getByLabelText("搜索文件"), "small");
    await user.click(screen.getByRole("button", { name: "查询" }));
    await screen.findByText("搜索 “small”");
    await user.click(screen.getByRole("button", { name: /定位/ }));

    await waitFor(() => {
      expect(visibleRowNames()).toContain("small.zip");
    });
    expect(document.querySelector(".file-locate-highlight")).not.toBeNull();
    expect(screen.queryByText(/筛选结果共/)).not.toBeInTheDocument();
    const requests = mockFetch.mock.calls.map(([url]) => String(url)).filter((url) => url.includes("locate_id="));
    expect(requests).toHaveLength(2);
    expect(requests[0]).toContain("type_ne=zip");
    expect(requests[1]).not.toContain("type_ne=");
    expect(requests[1]).toContain("sort=created_at&order=desc");
  });

  it("定位筛选结果中的文件时保留条件", async () => {
    const user = userEvent.setup();
    setup((url) => {
      if (url.includes("search=")) {
        return {
          hits: [{ user_file_id: 3, display_name: "movie.mp4", path: "movie.mp4", size: 300 * MB, kind: "file" }],
          truncated: false,
        };
      }
      return undefined;
    });
    renderPage();
    await screen.findByText("small.zip");
    await addCondition(user, { rule: "≠", value: "zip" });
    await user.keyboard("{Escape}");
    await user.type(screen.getByLabelText("搜索文件"), "movie");
    await user.click(screen.getByRole("button", { name: "查询" }));
    await user.click(await screen.findByRole("button", { name: "定位" }));
    await waitFor(() => expect(document.querySelector("[data-file-id='3'].file-locate-highlight")).not.toBeNull());
    expect(screen.getByText("筛选结果共 2 项")).toBeInTheDocument();
    expect(mockFetch.mock.calls.filter(([url]) => String(url).includes("locate_id=3"))).toHaveLength(1);
  });

  it("切换排序回第一页，忽略上一查询的迟到响应并允许重试", async () => {
    let finishOld: (response: unknown) => void = () => {};
    const oldResponse = new Promise((resolve) => { finishOld = resolve; });
    let nameAttempts = 0;
    setup((url) => {
      if (url.includes("sort=created_at") && url.includes("page=2")) {
        return filesEnvelope([fileItem(99, "second-page.zip")], 20, 2);
      }
      if (url.includes("sort=created_at")) return filesEnvelope(PAGE_ITEMS, 20);
      if (url.includes("sort=size")) return oldResponse;
      if (url.includes("sort=name")) {
        nameAttempts += 1;
        if (nameAttempts === 1) return json(500, { error: { code: "error", message: "读取失败" } });
        return filesEnvelope([fileItem(42, "name-first.zip")]);
      }
      return undefined;
    });
    renderPage();
    await screen.findByText("small.zip");
    fireEvent.click(screen.getByRole("button", { name: "下一页" }));
    await screen.findByText("second-page.zip");
    fireEvent.click(screen.getByRole("checkbox", { name: "全选" }));
    fireEvent.change(screen.getByLabelText("排序方式"), { target: { value: "size-desc" } });
    expect(screen.queryByRole("region", { name: "文件批量操作" })).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("排序方式"), { target: { value: "name-asc" } });
    expect(await screen.findByRole("alert")).toHaveTextContent("读取失败");
    fireEvent.click(screen.getByRole("button", { name: "重试" }));
    await screen.findByText("name-first.zip");
    await act(async () => { finishOld(filesEnvelope([fileItem(88, "stale.zip")])); });
    expect(visibleRowNames()).toEqual(["name-first.zip"]);
    const sortedRequests = mockFetch.mock.calls.map(([url]) => String(url)).filter((url) => /sort=(size|name)/.test(url));
    expect(sortedRequests).toHaveLength(3);
    expect(sortedRequests.every((url) => new URL(url, "http://localhost").searchParams.get("page") === "1")).toBe(true);
  });

  it("关闭搜索后丢弃迟到的根列表定位结果", async () => {
    const user = userEvent.setup();
    let finishLocate: (response: unknown) => void = () => {};
    const pending = new Promise((resolve) => { finishLocate = resolve; });
    setup((url) => {
      if (url.includes("search=")) {
        return {
          hits: [{ user_file_id: 42, display_name: "target.zip", path: "target.zip", size: MB, kind: "file" }],
          truncated: false,
        };
      }
      if (url.includes("locate_id=42")) return pending;
      return undefined;
    });
    renderPage();
    await screen.findByText("small.zip");
    await user.type(screen.getByLabelText("搜索文件"), "target");
    await user.click(screen.getByRole("button", { name: "查询" }));
    await user.click(await screen.findByRole("button", { name: "定位" }));
    fireEvent(screen.getByRole("dialog", { name: "搜索结果" }), new Event("cancel", { cancelable: true }));
    await waitFor(() => expect(screen.queryByText("搜索 “target”")).not.toBeInTheDocument());
    await act(async () => { finishLocate(filesEnvelope([fileItem(42, "target.zip")], 11, 2)); });
    expect(visibleRowNames()).toContain("small.zip");
    expect(visibleRowNames()).not.toContain("target.zip");
    expect(document.querySelector(".file-locate-highlight")).toBeNull();
  });

  it("回退到最后一页的迟到响应不会覆盖新排序", async () => {
    let finishFallback: (response: unknown) => void = () => {};
    const pending = new Promise((resolve) => { finishFallback = resolve; });
    let defaultPageOneRequests = 0;
    setup((url) => {
      if (url.includes("sort=size")) return filesEnvelope([fileItem(31, "size-first.zip")]);
      if (url.includes("page=2")) return filesEnvelope([], 1, 2);
      if (url.includes("sort=created_at")) {
        defaultPageOneRequests += 1;
        if (defaultPageOneRequests === 2) return pending;
        return filesEnvelope(PAGE_ITEMS, 11);
      }
      return undefined;
    });
    renderPage();
    await screen.findByText("small.zip");
    fireEvent.click(screen.getByRole("button", { name: "下一页" }));
    await waitFor(() => expect(defaultPageOneRequests).toBe(2));
    fireEvent.change(screen.getByLabelText("排序方式"), { target: { value: "size-desc" } });
    await screen.findByText("size-first.zip");
    await act(async () => { finishFallback(filesEnvelope([fileItem(90, "stale.zip")])); });
    expect(visibleRowNames()).toEqual(["size-first.zip"]);
  });
});
