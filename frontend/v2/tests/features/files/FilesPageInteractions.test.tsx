import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { gsap } from "gsap";
import { Link, MemoryRouter } from "react-router-dom";

import { AppProviders } from "@/app/providers";
import { FilesPage } from "@/features/files/FilesPage";
import type { UserResponse } from "@/shared/api/types";

jest.mock("gsap", () => ({
  gsap: {
    killTweensOf: jest.fn(),
    set: jest.fn(),
    to: jest.fn(),
  },
}));

const toMock = jest.mocked(gsap.to);
const mockFetch = jest.fn();
global.fetch = mockFetch as unknown as typeof fetch;

const ME: UserResponse = {
  status: "active",
  id: 1, username: "admin", is_admin: true, quota_bytes: 1,
  is_initial_password: false, pending_delete: false,
  used_bytes: 0, reserved_bytes: 0, available_bytes: 1,
};

function fileItem(id: number, name: string, overrides: Record<string, unknown> = {}) {
  return { id, display_name: name, kind: "file", size: id * 100, created_at_ms: id,
    file_type: overrides.kind === "directory" ? "文件夹" : name.split(".").at(-1), ...overrides };
}

function filesEnvelope(items: unknown[], total = items.length, page = 1) {
  return {
    items,
    type_options: ["文件夹", "mp4", "txt", "zip"],
    total,
    page,
    page_size: 10,
    space: { quota_bytes: 1000, used_bytes: 100, reserved_bytes: 50, available_bytes: 850, limited: false },
  };
}

function entriesEnvelope(items: unknown[], total = items.length) {
  return { items, total, page: 1, page_size: 200, breadcrumbs: [] };
}

function json(status: number, body: unknown): unknown {
  return { status, ok: status >= 200 && status < 300, json: () => Promise.resolve(body) };
}

type Handler = (url: string, init?: { method?: string; body?: string }) => unknown;

/** 每次签发换一批 token：验证「重开弹窗等于重新签发」。 */
let issueCounter = 0;

/** 签发端点的默认应答：按请求 entries 逐项返回相对链接；failures 里的 file_id 逐项失败。 */
function issuedLinks(init?: { body?: string }, failures: Record<number, boolean> = {}) {
  const entries = (init?.body ? JSON.parse(init.body).entries : []) as { file_id: number }[];
  const batch = (issueCounter += 1);
  return {
    links: entries.map((entry, index) =>
      failures[entry.file_id]
        ? { index, url: null, filename: null, error: { code: "not_found", message: "用户文件不存在" } }
        : { index, url: `/api/v2/dl/t${batch}-${index}/${entry.file_id}.bin`, filename: `${entry.file_id}.bin`, error: null }),
  };
}

const ISSUES_PATH = "/api/v2/files/download-links";
const issueCalls = () => mockFetch.mock.calls.filter(([url, init]) => String(url) === ISSUES_PATH && init?.method === "POST");

function setup(handler: Handler): void {
  mockFetch.mockReset();
  window.localStorage.clear();
  issueCounter = 0;
  mockFetch.mockImplementation(async (url: string, init?: { method?: string; body?: string }) => {
    if (url === "/api/v2/auth/me") return json(200, ME);
    if (url === "/api/v2/public/site-info") return json(200, { site_title: "Aria2Deck" });
    // 打包任务卡常驻轮询：未显式处理时给空列表，避免落到 handler 的默认文件响应。
    if (url.startsWith("/api/v2/packs?") && (!init?.method || init.method === "GET")) {
      return json(200, { items: [] });
    }
    const result = await handler(url, init);
    if (typeof result === "object" && result !== null && "status" in result) return result;
    return json(200, result);
  });
}

function renderPage(path = "/files") {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <AppProviders>
        <FilesPage />
      </AppProviders>
    </MemoryRouter>,
  );
}

const bulkBar = () => document.querySelector(".bulk-bar") as HTMLElement;

let originalShowModal: HTMLDialogElement["showModal"] | undefined;
let originalClose: HTMLDialogElement["close"] | undefined;
let anchorClickSpy: jest.SpyInstance;
let originalRaf: typeof window.requestAnimationFrame;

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
  // 下载走 a[download]，jsdom 里拦住真实点击。
  anchorClickSpy = jest.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
});

afterEach(() => {
  anchorClickSpy.mockRestore();
  document.querySelectorAll("dialog").forEach((d) => d.removeAttribute("open"));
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
});

describe("FilesPage 排序", () => {
  it("点击表头切换字段与方向，排序图标同步", async () => {
    setup(() => filesEnvelope([fileItem(1, "b.txt"), fileItem(2, "a.txt")]));
    renderPage();
    await screen.findByText("b.txt");

    const headers = () => Array.from(document.querySelectorAll(".sortable-header"));
    const icons = () => headers().map((el) => el.querySelector(".sort-icon")?.getAttribute("data-icon"));
    expect(icons()).toEqual(["sort", "sort", "sort", "chevron-down"]);

    // 点名称表头：切到 name-asc。
    fireEvent.click(headers()[0]);
    await waitFor(() => {
      expect(screen.getByLabelText("排序方式")).toHaveValue("name-asc");
      expect(screen.getByText("b.txt")).toBeInTheDocument();
    });
    expect(icons()).toEqual(["chevron-up", "sort", "sort", "sort"]);

    // 再点同一个：方向翻转。
    fireEvent.click(headers()[0]);
    await waitFor(() => {
      expect(screen.getByLabelText("排序方式")).toHaveValue("name-desc");
      expect(screen.getByText("b.txt")).toBeInTheDocument();
    });
    expect(icons()).toEqual(["chevron-down", "sort", "sort", "sort"]);

    // 点类型表头：文本类字段默认升序。
    fireEvent.click(headers()[1]);
    await waitFor(() => {
      expect(screen.getByLabelText("排序方式")).toHaveValue("type-asc");
      expect(screen.getByText("b.txt")).toBeInTheDocument();
    });

    // 点大小表头：字段切换，非文本字段默认降序。
    fireEvent.click(headers()[2]);
    await waitFor(() => {
      expect(screen.getByLabelText("排序方式")).toHaveValue("size-desc");
      expect(screen.getByText("b.txt")).toBeInTheDocument();
    });

    // 点时间表头。
    fireEvent.click(headers()[3]);
    await waitFor(() => {
      expect(screen.getByLabelText("排序方式")).toHaveValue("created_at-desc");
      expect(screen.getByText("b.txt")).toBeInTheDocument();
    });
  });
});

describe("FilesPage 搜索", () => {
  it("空关键词给出警告且不发搜索请求", async () => {
    setup(() => filesEnvelope([fileItem(1, "a.txt")]));
    renderPage();
    await screen.findByText("a.txt");
    fireEvent.click(screen.getByRole("button", { name: "查询" }));
    expect(await screen.findByText("请输入关键词")).toBeInTheDocument();
    expect(mockFetch.mock.calls.some(([url]) => String(url).includes("search="))).toBe(false);
  });

  it("搜索请求失败在弹窗里展示错误", async () => {
    setup((url) => {
      if (url.includes("search=")) {
        return json(500, { error: { code: "internal", message: "搜索服务不可用" } });
      }
      return filesEnvelope([fileItem(1, "a.txt")]);
    });
    renderPage();
    await screen.findByText("a.txt");
    fireEvent.change(screen.getByLabelText("搜索文件"), { target: { value: "目标" } });
    fireEvent.click(screen.getByRole("button", { name: "查询" }));
    expect(await screen.findByText("搜索服务不可用")).toBeInTheDocument();
  });

  it("Enter 键触发查询，Escape 关闭弹窗", async () => {
    setup((url) => {
      if (url.includes("search=")) return { hits: [], truncated: false };
      return filesEnvelope([fileItem(1, "a.txt")]);
    });
    renderPage();
    await screen.findByText("a.txt");
    const input = screen.getByLabelText("搜索文件");
    fireEvent.change(input, { target: { value: "abc" } });
    fireEvent.keyDown(input, { key: "Enter" });
    await screen.findByText("搜索 “abc”");

    fireEvent(screen.getByRole("dialog", { name: "搜索结果" }), new Event("cancel", { cancelable: true }));
    await waitFor(() => expect(screen.queryByText("搜索 “abc”")).not.toBeInTheDocument());
  });

  it.each([
    ["isComposing", { isComposing: true }],
    ["keyCode 229", { keyCode: 229 }],
  ])("搜索框在输入法合成期（%s）按 Enter 不搜索，compositionend 后的普通 Enter 搜索", async (_, init) => {
    setup((url) => {
      if (url.includes("search=")) return { hits: [], truncated: false };
      return filesEnvelope([fileItem(1, "a.txt")]);
    });
    renderPage();
    await screen.findByText("a.txt");
    const input = screen.getByLabelText("搜索文件");
    const searchCalls = () => mockFetch.mock.calls.filter(([url]) => String(url).includes("search=")).length;

    fireEvent.compositionStart(input);
    fireEvent.change(input, { target: { value: "设置" } });
    fireEvent.keyDown(input, { key: "Enter", ...init });
    // 合成期的回车是确认候选：runSearch 未触发，没有请求也没有弹窗。
    expect(searchCalls()).toBe(0);
    expect(screen.queryByRole("dialog", { name: "搜索结果" })).not.toBeInTheDocument();

    fireEvent.compositionEnd(input, { data: "设置" });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(await screen.findByText("搜索 “设置”")).toBeInTheDocument();
    expect(searchCalls()).toBe(1);
  });

  it("Escape 只由 ModalOverlay 退出，完成前不卸载且不重复关闭", async () => {
    setup((url) => {
      if (url.includes("search=")) return { hits: [], truncated: false };
      return filesEnvelope([fileItem(1, "a.txt")]);
    });
    renderPage();
    await screen.findByText("a.txt");
    fireEvent.change(screen.getByLabelText("搜索文件"), { target: { value: "abc" } });
    fireEvent.click(screen.getByRole("button", { name: "查询" }));
    const dialog = await screen.findByRole("dialog", { name: "搜索结果" });
    const reducedMotion = window.matchMedia;
    Object.defineProperty(window, "matchMedia", {
      configurable: true,
      writable: true,
      value: jest.fn(() => ({ matches: false })),
    });
    toMock.mockClear();
    try {
      fireEvent.keyDown(window, { key: "Escape" });
      expect(screen.getByRole("dialog", { name: "搜索结果" })).toBe(dialog);
      expect(toMock).not.toHaveBeenCalled();

      fireEvent(dialog, new Event("cancel", { cancelable: true }));
      expect(screen.getByRole("dialog", { name: "搜索结果" })).toBe(dialog);
      expect(toMock).toHaveBeenCalledTimes(1);
      fireEvent(dialog, new Event("cancel", { cancelable: true }));
      fireEvent.keyDown(window, { key: "Escape" });
      expect(toMock).toHaveBeenCalledTimes(1);

      const exitCall: unknown = toMock.mock.calls[0];
      const exitValue: unknown = Array.isArray(exitCall) ? exitCall[1] : undefined;
      if (typeof exitValue !== "object" || exitValue === null) throw new Error("未捕获退出动画");
      const exitVars = exitValue as gsap.TweenVars;
      act(() => exitVars.onComplete?.());
      await waitFor(() => expect(screen.queryByRole("dialog", { name: "搜索结果" })).not.toBeInTheDocument());
    } finally {
      Object.defineProperty(window, "matchMedia", {
        configurable: true,
        writable: true,
        value: reducedMotion,
      });
      toMock.mockClear();
    }
  });

  it("Ctrl/Cmd+F 把焦点移到搜索框", async () => {
    setup(() => filesEnvelope([fileItem(1, "a.txt")]));
    renderPage();
    await screen.findByText("a.txt");
    const input = screen.getByLabelText("搜索文件") as HTMLInputElement;
    input.blur();
    expect(document.activeElement).not.toBe(input);

    fireEvent.keyDown(window, { key: "f", ctrlKey: true });
    expect(document.activeElement).toBe(input);

    fireEvent.keyDown(window, { key: "f", metaKey: true });
    expect(document.activeElement).toBe(input);
  });

  it("目录内搜索带上目录作用域，开启全局后不带 scope", async () => {
    const searchUrls: string[] = [];
    setup((url) => {
      if (url.includes("search=")) {
        searchUrls.push(String(url));
        return { hits: [], truncated: false };
      }
      if (url.startsWith("/api/v2/files?")) {
        return filesEnvelope([fileItem(2, "素材", { kind: "directory" })]);
      }
      if (url.includes("/entries")) return entriesEnvelope([{ name: "a.png", path: "a.png", kind: "file", size: 1 }]);
      return {};
    });
    renderPage();
    await screen.findByText("素材");
    fireEvent.click(screen.getByRole("button", { name: "浏览" }));
    await screen.findByText("a.png");

    fireEvent.change(screen.getByLabelText("搜索文件"), { target: { value: "x" } });
    fireEvent.click(screen.getByRole("button", { name: "查询" }));
    await waitFor(() => expect(searchUrls).toHaveLength(1));
    expect(searchUrls[0]).toContain("scope=2");

    // 关闭弹窗后开启全局搜索。
    fireEvent(screen.getByRole("dialog", { name: "搜索结果" }), new Event("cancel", { cancelable: true }));
    await waitFor(() => expect(screen.queryByText("搜索 “x”")).not.toBeInTheDocument());
    fireEvent.click(screen.getByLabelText("全局"));
    fireEvent.click(screen.getByRole("button", { name: "查询" }));
    await waitFor(() => expect(searchUrls).toHaveLength(2));
    expect(searchUrls[1]).not.toContain("scope=");
  });
});

describe("FilesPage 搜索迟到响应守卫", () => {
  // 每个关键词的搜索请求各自挂起，由用例决定返回顺序。
  function deferredSearch() {
    const pending = new Map<string, { resolve: (value: unknown) => void }>();
    setup((url) => {
      if (url.includes("search=")) {
        const keyword = new URL(String(url), "http://localhost").searchParams.get("search") ?? "";
        return new Promise((resolve) => {
          pending.set(keyword, { resolve });
        });
      }
      return filesEnvelope([fileItem(1, "a.txt")]);
    });
    const settle = (keyword: string, value: unknown) => act(async () => {
      pending.get(keyword)?.resolve(value);
    });
    return {
      succeed: (keyword: string) => settle(keyword, json(200, {
        hits: [{ user_file_id: 1, display_name: `${keyword}.txt`, path: `目录/${keyword}.txt`, kind: "file", size: 10 }],
        truncated: false,
      })),
      fail: (keyword: string) => settle(keyword, json(500, {
        error: { code: "internal", message: `搜索 ${keyword} 失败` },
      })),
    };
  }

  function search(keyword: string) {
    fireEvent.change(screen.getByLabelText("搜索文件"), { target: { value: keyword } });
    fireEvent.click(screen.getByRole("button", { name: "查询" }));
  }

  // 回车不受查询按钮禁用限制：关闭弹窗后在途请求未返回时也能再次搜索。
  function searchByEnter(keyword: string) {
    const input = screen.getByLabelText("搜索文件");
    fireEvent.change(input, { target: { value: keyword } });
    fireEvent.keyDown(input, { key: "Enter" });
  }

  async function closeSearch() {
    fireEvent(screen.getByRole("dialog", { name: "搜索结果" }), new Event("cancel", { cancelable: true }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "搜索结果" })).not.toBeInTheDocument());
  }

  /** 搜索 ab 后关闭弹窗，再回车搜索 abc；两个请求都在途，弹窗显示 abc 的加载态。 */
  async function staleAbThenAbc() {
    const responses = deferredSearch();
    renderPage();
    await screen.findByText("a.txt");
    search("ab");
    await screen.findByText("搜索 “ab”");
    await closeSearch();
    searchByEnter("abc");
    const dialog = await screen.findByRole("dialog", { name: "搜索结果" });
    expect(within(dialog).getByText("搜索中...")).toBeInTheDocument();
    return { responses, dialog };
  }

  it("关闭弹窗后查询按钮立即恢复，迟到的成功不重开弹窗", async () => {
    const responses = deferredSearch();
    renderPage();
    await screen.findByText("a.txt");
    search("ab");
    await screen.findByText("搜索 “ab”");
    expect(screen.getByRole("button", { name: "查询中..." })).toBeDisabled();

    await closeSearch();
    expect(screen.getByRole("button", { name: "查询" })).toBeEnabled();

    await responses.succeed("ab");
    expect(screen.queryByRole("dialog", { name: "搜索结果" })).not.toBeInTheDocument();
    expect(screen.queryByText("ab.txt")).not.toBeInTheDocument();
  });

  it("旧关键词的成功晚到不覆盖新关键词的结果", async () => {
    const { responses, dialog } = await staleAbThenAbc();

    await responses.succeed("abc");
    expect(await within(dialog).findByText("abc.txt")).toBeInTheDocument();
    await responses.succeed("ab");
    expect(within(dialog).queryByText("ab.txt")).not.toBeInTheDocument();
    expect(within(dialog).getByText("abc.txt")).toBeInTheDocument();
    expect(within(dialog).getByText("搜索 “abc”")).toBeInTheDocument();
  });

  it("旧关键词的失败晚到不显示错误", async () => {
    const { responses, dialog } = await staleAbThenAbc();

    await responses.succeed("abc");
    expect(await within(dialog).findByText("abc.txt")).toBeInTheDocument();
    await responses.fail("ab");
    expect(within(dialog).queryByText("搜索 ab 失败")).not.toBeInTheDocument();
    expect(within(dialog).getByText("abc.txt")).toBeInTheDocument();
  });

  it("旧请求先返回时不提前结束新请求的加载态，也不闪现旧结果", async () => {
    const { responses, dialog } = await staleAbThenAbc();

    await responses.succeed("ab");
    expect(within(dialog).getByText("搜索中...")).toBeInTheDocument();
    expect(within(dialog).queryByText("ab.txt")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "查询中..." })).toBeDisabled();

    await responses.succeed("abc");
    expect(await within(dialog).findByText("abc.txt")).toBeInTheDocument();
    expect(within(dialog).queryByText("搜索中...")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "查询" })).toBeEnabled();
  });
});

describe("FilesPage 搜索定位", () => {
  it("定位到根列表另一页后高亮目标行", async () => {
    const rafSpy = jest.fn();
    originalRaf = window.requestAnimationFrame;
    window.requestAnimationFrame = ((cb: FrameRequestCallback) => {
      rafSpy();
      cb(0);
      return 1;
    }) as typeof window.requestAnimationFrame;
    try {
      setup((url) => {
        if (url.includes("search=")) {
          return {
            hits: [{ user_file_id: 7, display_name: "目标.txt", path: "", kind: "file", size: 10 }],
            truncated: false,
          };
        }
        if (url.includes("locate_id=7")) return filesEnvelope([fileItem(7, "目标.txt")], 25, 2);
        return filesEnvelope([fileItem(8, "占位.txt")], 25);
      });
      renderPage();
      await screen.findByText("占位.txt");
      fireEvent.change(screen.getByLabelText("搜索文件"), { target: { value: "目标" } });
      fireEvent.click(screen.getByRole("button", { name: "查询" }));
      await screen.findByText("搜索 “目标”");
      fireEvent.click(await screen.findByRole("button", { name: "定位" }));

      await waitFor(() => expect(screen.getByText("目标.txt")).toBeInTheDocument());
      // 高亮行渲染后滚动到可视区中心。
      await waitFor(() => expect(document.querySelector(".file-locate-highlight")).toBeTruthy());
      expect(rafSpy).toHaveBeenCalled();
      const requests = mockFetch.mock.calls.map(([url]) => String(url)).filter((url) =>
        url.startsWith("/api/v2/files?") && !url.includes("search="),
      );
      expect(requests).toHaveLength(2);
      expect(requests[1]).toContain("locate_id=7");
    } finally {
      window.requestAnimationFrame = originalRaf;
    }
  });

  it("定位目标不在任何页时提示定位失败", async () => {
    setup((url) => {
      if (url.includes("search=")) {
        return {
          hits: [{ user_file_id: 99, display_name: "幽灵.txt", path: "", kind: "file", size: 10 }],
          truncated: false,
        };
      }
      if (url.includes("locate_id=99")) {
        return json(404, { error: { code: "not_found", message: "文件不存在或不符合筛选条件" } });
      }
      return filesEnvelope([fileItem(1, "a.txt")], 12);
    });
    renderPage();
    await screen.findByText("a.txt");
    fireEvent.change(screen.getByLabelText("搜索文件"), { target: { value: "幽灵" } });
    fireEvent.click(screen.getByRole("button", { name: "查询" }));
    await screen.findByText("搜索 “幽灵”");
    fireEvent.click(await screen.findByRole("button", { name: "定位" }));
    expect(await screen.findByText("定位失败：文件不存在或不符合筛选条件")).toBeInTheDocument();
    expect(document.querySelector(".file-locate-highlight")).toBeNull();
  });

  it("在目录视图定位根列表项时先退出目录再高亮", async () => {
    setup((url) => {
      if (url.includes("search=")) {
        return {
          hits: [{ user_file_id: 7, display_name: "目标.txt", path: "", kind: "file", size: 10 }],
          truncated: false,
        };
      }
      if (url.startsWith("/api/v2/files?")) {
        return filesEnvelope([fileItem(2, "素材", { kind: "directory" }), fileItem(7, "目标.txt")]);
      }
      if (url.includes("/entries")) return entriesEnvelope([{ name: "a.png", path: "a.png", kind: "file", size: 1 }]);
      return {};
    });
    renderPage();
    await screen.findByText("素材");
    fireEvent.click(screen.getByRole("button", { name: "浏览" }));
    await screen.findByText("a.png");

    fireEvent.change(screen.getByLabelText("搜索文件"), { target: { value: "目标" } });
    fireEvent.click(screen.getByRole("button", { name: "查询" }));
    await screen.findByText("搜索 “目标”");
    fireEvent.click(await screen.findByRole("button", { name: "定位" }));

    // 退出目录视图，回到根列表并高亮（先等根行高亮，避免在定位完成前被弹窗内的同名文本满足等待）。
    await waitFor(() => expect(document.querySelector("[data-file-id='7'].file-locate-highlight")).not.toBeNull());
    expect(screen.queryByText("a.png")).not.toBeInTheDocument();
  });

  it("目录内命中的深层文件会切到所在子目录并高亮", async () => {
    // V2 的 path 相对当前搜索作用域（这里是文件 2 自身），因此需先在目录视图内搜索。
    setup((url) => {
      if (url.includes("search=")) {
        return {
          hits: [{
            user_file_id: 2,
            display_name: "素材",
            path: "子目录/深层.txt",
            kind: "file",
            size: 10,
          }],
          truncated: false,
        };
      }
      if (url.startsWith("/api/v2/files?")) {
        return filesEnvelope([fileItem(2, "素材", { kind: "directory" })]);
      }
      if (url.includes("/entries")) {
        const path = new URL(String(url), "http://localhost").searchParams.get("path");
        if (path === "子目录") {
          return entriesEnvelope([{ name: "深层.txt", path: "子目录/深层.txt", kind: "file", size: 10 }]);
        }
        return entriesEnvelope([{ name: "子目录", path: "子目录", kind: "directory", size: 0 }]);
      }
      return {};
    });
    renderPage();
    await screen.findByText("素材");
    fireEvent.click(screen.getByRole("button", { name: "浏览" }));
    await screen.findByText("子目录");

    fireEvent.change(screen.getByLabelText("搜索文件"), { target: { value: "深层" } });
    fireEvent.click(screen.getByRole("button", { name: "查询" }));
    await screen.findByText("搜索 “深层”");
    fireEvent.click(await screen.findByRole("button", { name: "定位" }));

    // 切到 素材/子目录 并高亮 深层.txt。
    await waitFor(() => expect(screen.getByText("深层.txt")).toBeInTheDocument());
    await waitFor(() => expect(document.querySelector(".file-locate-highlight")).toBeTruthy());
    const crumb = document.querySelector(".path-breadcrumb")?.textContent;
    expect(crumb).toContain("素材");
    expect(crumb).toContain("子目录");
  });

  it("目录内定位找不到目标时提示失败", async () => {
    setup((url) => {
      if (url.includes("search=")) {
        return {
          hits: [{
            user_file_id: 2,
            display_name: "素材",
            path: "素材/不存在.txt",
            kind: "file",
            size: 10,
          }],
          truncated: false,
        };
      }
      if (url.startsWith("/api/v2/files?")) {
        return filesEnvelope([fileItem(2, "素材", { kind: "directory" })]);
      }
      if (url.includes("/entries")) {
        return entriesEnvelope([{ name: "别的.txt", path: "别的.txt", kind: "file", size: 1 }]);
      }
      return {};
    });
    renderPage();
    await screen.findByText("素材");
    fireEvent.change(screen.getByLabelText("搜索文件"), { target: { value: "不存在" } });
    fireEvent.click(screen.getByRole("button", { name: "查询" }));
    await screen.findByText("搜索 “不存在”");
    fireEvent.click(await screen.findByRole("button", { name: "定位" }));
    expect(await screen.findByText("定位失败：未在文件夹中找到该文件")).toBeInTheDocument();
  });

  it("目录内定位时读取目录失败会提示错误", async () => {
    setup((url) => {
      if (url.includes("search=")) {
        return {
          hits: [{
            user_file_id: 2,
            display_name: "素材",
            path: "素材/x.txt",
            kind: "file",
            size: 10,
          }],
          truncated: false,
        };
      }
      if (url.startsWith("/api/v2/files?")) {
        return filesEnvelope([fileItem(2, "素材", { kind: "directory" })]);
      }
      if (url.includes("/entries")) {
        return json(500, { error: { code: "internal", message: "读取失败" } });
      }
      return {};
    });
    renderPage();
    await screen.findByText("素材");
    fireEvent.change(screen.getByLabelText("搜索文件"), { target: { value: "x" } });
    fireEvent.click(screen.getByRole("button", { name: "查询" }));
    await screen.findByText("搜索 “x”");
    fireEvent.click(await screen.findByRole("button", { name: "定位" }));
    expect(await screen.findByText("定位失败: 读取失败")).toBeInTheDocument();
  });

  it("V82 定位文件夹根下直接子项时进入该文件夹并高亮条目", async () => {
    // 条目命中的 display_name 是文件夹名，path 相对文件夹根且不含文件夹名。
    setup((url) => {
      if (url.includes("search=")) {
        return {
          hits: [{ user_file_id: 3, display_name: "别的素材", path: "别处.txt", kind: "file", size: 10 }],
          truncated: false,
        };
      }
      if (url.startsWith("/api/v2/files?")) {
        return filesEnvelope([fileItem(2, "素材", { kind: "directory" }), fileItem(3, "别的素材", { kind: "directory" })]);
      }
      if (url.includes("/entries")) {
        return entriesEnvelope([{ name: "别处.txt", path: "别处.txt", kind: "file", size: 10 }]);
      }
      return {};
    });
    renderPage();
    await screen.findByText("素材");

    fireEvent.change(screen.getByLabelText("搜索文件"), { target: { value: "别处" } });
    fireEvent.click(screen.getByRole("button", { name: "查询" }));
    await screen.findByText("搜索 “别处”");
    fireEvent.click(await screen.findByRole("button", { name: "定位" }));

    await waitFor(() => expect(document.querySelector(".file-locate-highlight")).toBeTruthy());
    expect(document.querySelector(".path-breadcrumb")?.textContent).toContain("别的素材");
    expect(document.querySelector(".file-locate-highlight")?.textContent).toContain("别处.txt");
  });
});

describe("FilesPage 历史定位", () => {
  it("加载失败后用同一个历史和文件 ID 重试，并定位到目录条目", async () => {
    const requested: string[] = [];
    setup((url) => {
      if (!url.startsWith("/api/v2/files?")) return { items: [] };
      requested.push(url);
      if (requested.length === 1) return json(500, { error: { code: "internal_error", message: "服务器错误" } });
      return filesEnvelope([fileItem(7, "下载目录", { kind: "directory" })], 25, 2);
    });
    renderPage("/files?locate_id=7&locate_history_id=33");
    expect(await screen.findByRole("alert")).toHaveTextContent("加载文件失败");
    fireEvent.click(screen.getByRole("button", { name: "重试" }));
    expect(await screen.findByText("下载目录")).toBeInTheDocument();
    expect(document.querySelector('[data-file-id="7"]')).toHaveClass("file-locate-highlight");
    expect(requested).toEqual(Array(2).fill(
      "/api/v2/files?page=1&page_size=10&sort=created_at&order=desc&locate_id=7&locate_history_id=33",
    ));
  });

  it("手机视图将历史定位的目标卡片滚入可视区", async () => {
    const originalWidth = window.innerWidth;
    Object.defineProperty(window, "innerWidth", { value: 500, configurable: true });
    const scroll = jest.spyOn(Element.prototype, "scrollIntoView").mockImplementation(() => undefined);
    try {
      setup(() => filesEnvelope([fileItem(7, "下载目录", { kind: "directory" })]));
      renderPage("/files?locate_id=7&locate_history_id=33");
      const folder = await screen.findByRole("button", { name: "下载目录" });
      const card = folder.closest(".mobile-file-card");
      expect(card).toHaveClass("file-locate-highlight");
      await waitFor(() => expect(scroll.mock.contexts).toContain(card));
    } finally {
      scroll.mockRestore();
      Object.defineProperty(window, "innerWidth", { value: originalWidth, configurable: true });
    }
  });

  it("历史产物失效时显示移除，并且不高亮同编号的其他文件", async () => {
    setup(() => json(404, { error: { code: "not_found", message: "文件不存在或不符合筛选条件" } }));
    renderPage("/files?locate_id=7&locate_history_id=33");
    expect(await screen.findByRole("alert")).toHaveTextContent("文件已移除");
    expect(document.querySelector(".file-locate-highlight")).toBeNull();
  });

  it("定位响应缺少目标时显示加载失败", async () => {
    setup(() => filesEnvelope([fileItem(8, "其他文件.txt")]));
    renderPage("/files?locate_id=7&locate_history_id=33");
    expect(await screen.findByRole("alert")).toHaveTextContent("加载文件失败");
    expect(screen.queryByText("其他文件.txt")).not.toBeInTheDocument();
  });

  it.each([
    "/files?locate_id=7",
    "/files?locate_id=9007199254740992&locate_history_id=33",
    "/files?locate_id=7&locate_history_id=0",
  ])("无效参数打开普通根列表 %s", async (path) => {
    setup(() => filesEnvelope([fileItem(8, "普通文件.txt")]));
    renderPage(path);
    expect(await screen.findByText("普通文件.txt")).toBeInTheDocument();
    expect(document.querySelector(".file-locate-highlight")).toBeNull();
    expect(mockFetch.mock.calls.some(([url]) => String(url).startsWith("/api/v2/files?") && String(url).includes("locate_id="))).toBe(false);
  });

  it.each([200, 500])("进入新目标后丢弃旧历史定位的迟到响应 (%s)", async (status) => {
    const first: { resolve?: (value: unknown) => void } = {};
    setup((url) => {
      if (url.includes("locate_id=7")) return new Promise((resolve) => { first.resolve = resolve; });
      return filesEnvelope([fileItem(8, "新的定位.txt")]);
    });
    render(
      <MemoryRouter initialEntries={["/files?locate_id=7&locate_history_id=33"]}>
        <AppProviders>
          <Link to="/files?locate_id=8&locate_history_id=34">打开另一个文件</Link>
          <FilesPage />
        </AppProviders>
      </MemoryRouter>,
    );
    await waitFor(() => expect(first.resolve).toBeDefined());
    fireEvent.click(screen.getByRole("link", { name: "打开另一个文件" }));
    await screen.findByText("新的定位.txt");
    const response = status === 200
      ? filesEnvelope([fileItem(7, "旧的定位.txt")])
      : json(500, { error: { code: "internal_error", message: "旧请求失败" } });
    await act(async () => first.resolve?.(response));
    expect(screen.queryByText("旧的定位.txt")).not.toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(document.querySelector('[data-file-id="8"]')).toHaveClass("file-locate-highlight");
  });
});

describe("FilesPage 单条操作", () => {
  it("取消删除确认后不发请求", async () => {
    setup(() => filesEnvelope([fileItem(1, "待删.txt")]));
    renderPage();
    await screen.findByText("待删.txt");
    fireEvent.click(screen.getAllByRole("button", { name: "删除" })[0]);
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "取消" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(mockFetch.mock.calls.some(([, init]) => init?.method === "DELETE")).toBe(false);
  });

  it("删除文件夹时确认文案带「文件夹」", async () => {
    setup(() => filesEnvelope([fileItem(2, "素材", { kind: "directory" })]));
    renderPage();
    await screen.findByText("素材");
    fireEvent.click(screen.getByRole("button", { name: "删除" }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent('确定要删除文件夹 "素材" 吗？');
  });

  it("删除被业务拒绝时提示原因", async () => {
    setup((url, init) => {
      if (url === "/api/v2/files" && init?.method === "DELETE") {
        return {
          accepted_count: 0,
          rejected_count: 1,
          results: [{ file_id: 1, accepted: false, error: { code: "denied", message: "文件被占用" } }],
        };
      }
      return filesEnvelope([fileItem(1, "a.txt")]);
    });
    renderPage();
    await screen.findByText("a.txt");
    fireEvent.click(screen.getAllByRole("button", { name: "删除" })[0]);
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "删除" }));
    expect(await screen.findByText("删除失败：文件被占用")).toBeInTheDocument();
  });

  it("删除被拒绝且无错误明细时用「未知错误」兜底", async () => {
    setup((url, init) => {
      if (url === "/api/v2/files" && init?.method === "DELETE") {
        return { accepted_count: 0, rejected_count: 1, results: [] };
      }
      return filesEnvelope([fileItem(1, "a.txt")]);
    });
    renderPage();
    await screen.findByText("a.txt");
    fireEvent.click(screen.getAllByRole("button", { name: "删除" })[0]);
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "删除" }));
    expect(await screen.findByText("删除失败：未知错误")).toBeInTheDocument();
  });

  it("删除请求抛错时提示错误", async () => {
    setup((url, init) => {
      if (url === "/api/v2/files" && init?.method === "DELETE") {
        return json(500, { error: { code: "internal", message: "服务器错误" } });
      }
      return filesEnvelope([fileItem(1, "a.txt")]);
    });
    renderPage();
    await screen.findByText("a.txt");
    fireEvent.click(screen.getAllByRole("button", { name: "删除" })[0]);
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "删除" }));
    expect(await screen.findByText("删除失败: 服务器错误")).toBeInTheDocument();
  });

  it("下载先签发临时链接，再用链接触发浏览器下载", async () => {
    setup((url, init) => (url === ISSUES_PATH ? issuedLinks(init) : filesEnvelope([fileItem(3, "下载.bin")])));
    renderPage();
    await screen.findByText("下载.bin");
    fireEvent.click(screen.getByRole("button", { name: "下载" }));
    await waitFor(() => expect(anchorClickSpy).toHaveBeenCalled());
    expect(issueCalls()).toHaveLength(1);
    expect(JSON.parse(issueCalls()[0][1].body as string)).toEqual({ entries: [{ file_id: 3 }] });
    const anchor = anchorClickSpy.mock.instances[0] as HTMLAnchorElement;
    expect(anchor.getAttribute("href")).toBe("http://localhost/api/v2/dl/t1-0/3.bin");
    // 下载按钮回归可点状态。
    await waitFor(() => expect(screen.getByRole("button", { name: "下载" })).toBeEnabled());
  });

  it("单文件签发失败时提示且不触发下载", async () => {
    setup((url, init) => (url === ISSUES_PATH ? issuedLinks(init, { 3: true }) : filesEnvelope([fileItem(3, "下载.bin")])));
    renderPage();
    await screen.findByText("下载.bin");
    fireEvent.click(screen.getByRole("button", { name: "下载" }));
    expect(await screen.findByText("未能生成链接：文件不存在或无权访问")).toBeInTheDocument();
    expect(anchorClickSpy).not.toHaveBeenCalled();
  });

  it("重命名为空时提示，不调接口", async () => {
    setup(() => filesEnvelope([fileItem(1, "旧.txt")]));
    renderPage();
    await screen.findByText("旧.txt");
    fireEvent.click(screen.getByRole("button", { name: "重命名" }));
    fireEvent.change(await screen.findByLabelText("重命名文件"), { target: { value: "   " } });
    fireEvent.click(screen.getByRole("button", { name: "确认重命名" }));
    expect(await screen.findByText("请输入新名称")).toBeInTheDocument();
    expect(mockFetch.mock.calls.some(([url]) => String(url) === "/api/v2/files/1")).toBe(false);
  });

  it("重命名失败提示错误，取消重命名恢复行样式", async () => {
    setup((url, init) => {
      if (url === "/api/v2/files/1" && init?.method === "PATCH") {
        return json(500, { error: { code: "internal", message: "名称冲突" } });
      }
      return filesEnvelope([fileItem(1, "旧.txt")]);
    });
    renderPage();
    await screen.findByText("旧.txt");
    fireEvent.click(screen.getByRole("button", { name: "重命名" }));
    fireEvent.change(await screen.findByLabelText("重命名文件"), { target: { value: "新.txt" } });
    fireEvent.click(screen.getByRole("button", { name: "确认重命名" }));
    expect(await screen.findByText("重命名失败: 名称冲突")).toBeInTheDocument();

    // 取消重命名：输入框消失。
    fireEvent.click(screen.getByRole("button", { name: "取消重命名" }));
    await waitFor(() => expect(screen.queryByLabelText("重命名文件")).not.toBeInTheDocument());
  });

  it("分享弹窗关闭后消失", async () => {
    setup(() => filesEnvelope([fileItem(1, "a.txt")]));
    renderPage();
    await screen.findByText("a.txt");
    fireEvent.click(screen.getByRole("button", { name: "分享" }));
    await screen.findByRole("dialog", { name: "创建分享" });
    fireEvent.click(screen.getByRole("button", { name: "关闭创建分享" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "创建分享" })).not.toBeInTheDocument());
  });
});

describe("FilesPage 批量操作", () => {
  it("全选与取消全选", async () => {
    setup(() => filesEnvelope([fileItem(1, "a.txt"), fileItem(2, "b.txt")]));
    renderPage();
    await screen.findByText("a.txt");
    fireEvent.click(screen.getByLabelText("全选"));
    await waitFor(() => expect(bulkBar()).toHaveTextContent("已选 2 项"));
    fireEvent.click(within(bulkBar()).getByRole("button", { name: "取消选择" }));
    await waitFor(() => expect(screen.queryByText(/已选 /)).not.toBeInTheDocument());
  });

  it("单个取消勾选后数量归零", async () => {
    setup(() => filesEnvelope([fileItem(1, "a.txt")]));
    renderPage();
    await screen.findByText("a.txt");
    const checkbox = screen.getAllByLabelText("选择文件")[0];
    fireEvent.click(checkbox);
    await waitFor(() => {
      expect(bulkBar()).toHaveTextContent("已选 1 项");
      expect(bulkBar()).toHaveTextContent("100.0 B");
    });
    fireEvent.click(screen.getAllByLabelText("选择文件")[0]);
    await waitFor(() => expect(screen.queryByText(/已选 /)).not.toBeInTheDocument());
  });

  it("页面卸载时清理 body 中的悬浮条 portal", async () => {
    setup(() => filesEnvelope([fileItem(1, "a.txt")]));
    const { unmount } = renderPage();
    await screen.findByText("a.txt");
    fireEvent.click(screen.getAllByLabelText("选择文件")[0]);
    expect(document.querySelector(".file-bulk-layer")).not.toBeNull();
    unmount();
    expect(document.querySelector(".file-bulk-layer")).toBeNull();
  });


  it("批量删除部分失败给出警告", async () => {
    setup((url, init) => {
      if (url === "/api/v2/files" && init?.method === "DELETE") {
        return {
          accepted_count: 1,
          rejected_count: 1,
          results: [
            { file_id: 1, accepted: true, error: null },
            { file_id: 2, accepted: false, error: { code: "denied", message: "占用" } },
          ],
        };
      }
      return filesEnvelope([fileItem(1, "a.txt"), fileItem(2, "b.txt")]);
    });
    renderPage();
    await screen.findByText("a.txt");
    fireEvent.click(screen.getAllByLabelText("选择文件")[0]);
    fireEvent.click(screen.getAllByLabelText("选择文件")[1]);
    fireEvent.click(within(bulkBar()).getByRole("button", { name: "删除" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "删除" }));
    expect(await screen.findByText("已受理 1 个文件，1 个删除失败")).toBeInTheDocument();
  });

  it("批量删除请求抛错时提示错误", async () => {
    setup((url, init) => {
      if (url === "/api/v2/files" && init?.method === "DELETE") {
        return json(500, { error: { code: "internal", message: "服务器错误" } });
      }
      return filesEnvelope([fileItem(1, "a.txt")]);
    });
    renderPage();
    await screen.findByText("a.txt");
    fireEvent.click(screen.getAllByLabelText("选择文件")[0]);
    fireEvent.click(within(bulkBar()).getByRole("button", { name: "删除" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "删除" }));
    expect(await screen.findByText("删除失败: 服务器错误")).toBeInTheDocument();
  });

  it("批量删除忙碌时禁用悬浮条操作，完成后恢复", async () => {
    let resolveDelete: ((value: unknown) => void) | undefined;
    setup((url, init) => {
      if (url === "/api/v2/files" && init?.method === "DELETE") {
        return new Promise((resolve) => { resolveDelete = resolve; });
      }
      return filesEnvelope([fileItem(1, "a.txt")]);
    });
    renderPage();
    await screen.findByText("a.txt");
    fireEvent.click(screen.getAllByLabelText("选择文件")[0]);
    fireEvent.click(within(bulkBar()).getByRole("button", { name: "删除" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "删除" }));
    expect(await screen.findByRole("button", { name: "删除中..." })).toBeDisabled();
    expect(within(bulkBar()).getByRole("button", { name: "批量下载" })).toBeDisabled();
    expect(within(bulkBar()).getByRole("button", { name: "打包" })).toBeDisabled();
    await act(async () => {
      resolveDelete?.({ accepted_count: 1, rejected_count: 0, results: [{ file_id: 1, accepted: true, error: null }] });
      await Promise.resolve();
    });
    expect(await screen.findByText("已删除 1 个文件")).toBeInTheDocument();
    await waitFor(() => expect(document.querySelector(".bulk-bar")).toBeNull());
  });

  it("批量下载一次签发后只对成功项触发，并汇总失败数", async () => {
    setup((url, init) =>
      url === ISSUES_PATH
        ? issuedLinks(init, { 2: true })
        : filesEnvelope([fileItem(2, "b.txt"), fileItem(1, "a.txt")]),
    );
    renderPage();
    await screen.findByText("a.txt");
    fireEvent.click(screen.getAllByLabelText("选择文件")[0]);
    fireEvent.click(screen.getAllByLabelText("选择文件")[1]);
    fireEvent.click(within(bulkBar()).getByRole("button", { name: "批量下载" }));
    expect(await screen.findByText("1 个文件未能生成链接：文件不存在或无权访问")).toBeInTheDocument();
    expect(issueCalls()).toHaveLength(1);
    // 可见顺序按 created_at 倒序：b.txt(2) 在前。
    expect(JSON.parse(issueCalls()[0][1].body as string)).toEqual({ entries: [{ file_id: 2 }, { file_id: 1 }] });
    expect(await screen.findByText("已完成 1 个文件的下载触发")).toBeInTheDocument();
  });

  it("选中含文件夹时批量下载被拒绝", async () => {
    setup((url, init) => (url === ISSUES_PATH ? issuedLinks(init) : filesEnvelope([fileItem(2, "素材", { kind: "directory" })])));
    renderPage();
    await screen.findByText("素材");
    fireEvent.click(screen.getAllByLabelText("选择文件")[0]);
    fireEvent.click(within(bulkBar()).getByRole("button", { name: "批量下载" }));
    expect(
      await screen.findByText("当前选择包含文件夹，无法批量下载，请先打包后下载"),
    ).toBeInTheDocument();
    expect(issueCalls()).toHaveLength(0);
  });

  it("导出下载链接：签发一次后弹窗逐行展示绝对链接，关闭后重开换一批", async () => {
    setup((url, init) =>
      url === ISSUES_PATH ? issuedLinks(init) : filesEnvelope([fileItem(2, "b.txt"), fileItem(1, "a.txt")]));
    renderPage();
    await screen.findByText("a.txt");
    fireEvent.click(screen.getAllByLabelText("选择文件")[0]);
    fireEvent.click(screen.getAllByLabelText("选择文件")[1]);
    fireEvent.click(within(bulkBar()).getByRole("button", { name: "导出下载链接" }));

    const dialog = await screen.findByRole("dialog", { name: "下载链接" });
    const box = within(dialog).getByLabelText("下载链接列表") as HTMLTextAreaElement;
    // 可见顺序按 created_at 倒序：b.txt(2) 在前。
    await waitFor(() =>
      expect(box.value).toBe(
        "http://localhost/api/v2/dl/t1-0/2.bin\nhttp://localhost/api/v2/dl/t1-1/1.bin",
      ),
    );
    expect(box).toHaveAttribute("readonly");
    expect(within(dialog).getByRole("button", { name: "复制全部链接" })).toBeEnabled();
    expect(issueCalls()).toHaveLength(1);

    fireEvent.click(within(dialog).getByRole("button", { name: "关闭下载链接" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "下载链接" })).not.toBeInTheDocument());

    fireEvent.click(within(bulkBar()).getByRole("button", { name: "导出下载链接" }));
    const reopened = await screen.findByRole("dialog", { name: "下载链接" });
    await waitFor(() =>
      expect((within(reopened).getByLabelText("下载链接列表") as HTMLTextAreaElement).value).toContain(
        "/t2-0/2.bin",
      ),
    );
    expect(issueCalls()).toHaveLength(2);
  });

  it("导出下载链接逐项失败时弹窗内显示失败行", async () => {
    setup((url, init) =>
      url === ISSUES_PATH
        ? issuedLinks(init, { 2: true })
        : filesEnvelope([fileItem(2, "b.txt"), fileItem(1, "a.txt")]));
    renderPage();
    await screen.findByText("a.txt");
    fireEvent.click(screen.getAllByLabelText("选择文件")[0]);
    fireEvent.click(screen.getAllByLabelText("选择文件")[1]);
    fireEvent.click(within(bulkBar()).getByRole("button", { name: "导出下载链接" }));
    const dialog = await screen.findByRole("dialog", { name: "下载链接" });
    // b.txt(2) 在前且失败，a.txt(1) 成功。
    expect(await within(dialog).findByText("1 个文件未能生成链接：文件不存在或无权访问")).toBeInTheDocument();
    expect((within(dialog).getByLabelText("下载链接列表") as HTMLTextAreaElement).value).toBe(
      "http://localhost/api/v2/dl/t1-1/1.bin",
    );
  });

  it("签发进行中批量下载与导出按钮禁用，完成后恢复", async () => {
    let resolveIssue: ((value: unknown) => void) | undefined;
    setup((url) => {
      if (url === ISSUES_PATH) return new Promise((resolve) => { resolveIssue = resolve; });
      return filesEnvelope([fileItem(1, "a.txt")]);
    });
    renderPage();
    await screen.findByText("a.txt");
    fireEvent.click(screen.getAllByLabelText("选择文件")[0]);
    fireEvent.click(within(bulkBar()).getByRole("button", { name: "导出下载链接" }));
    const dialog = await screen.findByRole("dialog", { name: "下载链接" });
    expect(within(dialog).getByText("正在生成 1 个链接…")).toBeInTheDocument();
    expect(within(dialog).getByRole("button", { name: "复制全部链接" })).toBeDisabled();
    expect(within(bulkBar()).getByRole("button", { name: "处理中…" })).toBeDisabled();
    expect(within(bulkBar()).getByRole("button", { name: "生成链接…" })).toBeDisabled();

    await act(async () => {
      resolveIssue?.(json(200, { links: [{ index: 0, url: "/api/v2/dl/t9/1.bin", filename: "1.bin", error: null }] }));
      await Promise.resolve();
    });
    await waitFor(() =>
      expect(within(dialog).getByLabelText("下载链接列表")).toHaveValue("http://localhost/api/v2/dl/t9/1.bin"),
    );
    expect(within(bulkBar()).getByRole("button", { name: "批量下载" })).toBeEnabled();
    expect(within(bulkBar()).getByRole("button", { name: "导出下载链接" })).toBeEnabled();
  });

  it("签发中点 × 关闭后，迟到的成功结果不重开弹窗，导出按钮恢复", async () => {
    let resolveIssue: ((value: unknown) => void) | undefined;
    setup((url) => {
      if (url === ISSUES_PATH) return new Promise((resolve) => { resolveIssue = resolve; });
      return filesEnvelope([fileItem(1, "a.txt")]);
    });
    renderPage();
    await screen.findByText("a.txt");
    fireEvent.click(screen.getAllByLabelText("选择文件")[0]);
    fireEvent.click(within(bulkBar()).getByRole("button", { name: "导出下载链接" }));
    const dialog = await screen.findByRole("dialog", { name: "下载链接" });
    expect(within(dialog).getByText("正在生成 1 个链接…")).toBeInTheDocument();

    fireEvent.click(within(dialog).getByRole("button", { name: "关闭下载链接" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "下载链接" })).not.toBeInTheDocument());

    await act(async () => {
      resolveIssue?.(json(200, { links: [{ index: 0, url: "/api/v2/dl/t9/1.bin", filename: "1.bin", error: null }] }));
      await Promise.resolve();
    });
    // 关闭后的迟到结果被丢弃：弹窗不重开、不抢焦点。
    expect(screen.queryByRole("dialog", { name: "下载链接" })).not.toBeInTheDocument();
    expect(document.querySelector("dialog[open]")).toBeNull();
    // finally 仍恢复共享签发锁。
    await waitFor(() => expect(within(bulkBar()).getByRole("button", { name: "导出下载链接" })).toBeEnabled());
    expect(within(bulkBar()).getByRole("button", { name: "批量下载" })).toBeEnabled();
  });

  it("签发中点 × 关闭后，迟到的失败结果只提示不重开弹窗", async () => {
    let resolveIssue: ((value: unknown) => void) | undefined;
    setup((url) => {
      if (url === ISSUES_PATH) return new Promise((resolve) => { resolveIssue = resolve; });
      return filesEnvelope([fileItem(1, "a.txt")]);
    });
    renderPage();
    await screen.findByText("a.txt");
    fireEvent.click(screen.getAllByLabelText("选择文件")[0]);
    fireEvent.click(within(bulkBar()).getByRole("button", { name: "导出下载链接" }));
    const dialog = await screen.findByRole("dialog", { name: "下载链接" });
    fireEvent.click(within(dialog).getByRole("button", { name: "关闭下载链接" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "下载链接" })).not.toBeInTheDocument());

    await act(async () => {
      resolveIssue?.(json(500, { error: { code: "internal", message: "签发服务不可用" } }));
      await Promise.resolve();
    });
    expect(await screen.findByText("生成下载链接失败: 签发服务不可用")).toBeInTheDocument();
    expect(screen.queryByRole("dialog", { name: "下载链接" })).not.toBeInTheDocument();
    await waitFor(() => expect(within(bulkBar()).getByRole("button", { name: "导出下载链接" })).toBeEnabled());
  });

  it("打包预计算失败关闭弹窗并提示", async () => {
    setup((url) => {
      if (url === "/api/v2/packs/precompute") {
        return json(500, { error: { code: "internal", message: "预计算失败" } });
      }
      return filesEnvelope([fileItem(1, "a.txt")]);
    });
    renderPage();
    await screen.findByText("a.txt");
    fireEvent.click(screen.getAllByLabelText("选择文件")[0]);
    fireEvent.click(within(bulkBar()).getByRole("button", { name: "打包" }));
    expect(await screen.findByText("获取信息失败: 预计算失败")).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "创建打包任务" })).not.toBeInTheDocument());
  });

  it("创建打包任务失败时提示错误并留在弹窗", async () => {
    setup((url, init) => {
      if (url === "/api/v2/packs/precompute") {
        return { items: [], total_size: 100, available_bytes: 1000 };
      }
      if (url === "/api/v2/packs" && init?.method === "POST") {
        return json(500, { error: { code: "internal", message: "磁盘不足" } });
      }
      return filesEnvelope([fileItem(1, "a.txt")]);
    });
    renderPage();
    await screen.findByText("a.txt");
    fireEvent.click(screen.getAllByLabelText("选择文件")[0]);
    fireEvent.click(within(bulkBar()).getByRole("button", { name: "打包" }));
    await screen.findByRole("dialog", { name: "创建打包任务" });
    // 预计算返回后确认按钮才可用（加载态只有「计算中...」）。
    fireEvent.click(await screen.findByRole("button", { name: "确认打包" }));
    expect(await screen.findByText("创建打包任务失败: 磁盘不足")).toBeInTheDocument();
    expect(screen.getByRole("dialog", { name: "创建打包任务" })).toBeInTheDocument();
  });

  it("关闭打包弹窗", async () => {
    setup((url) => {
      if (url === "/api/v2/packs/precompute") {
        return { items: [], total_size: 100, available_bytes: 1000 };
      }
      return filesEnvelope([fileItem(1, "a.txt")]);
    });
    renderPage();
    await screen.findByText("a.txt");
    fireEvent.click(screen.getAllByLabelText("选择文件")[0]);
    fireEvent.click(within(bulkBar()).getByRole("button", { name: "打包" }));
    await screen.findByRole("dialog", { name: "创建打包任务" });
    fireEvent.click(screen.getByRole("button", { name: "关闭打包弹窗" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "创建打包任务" })).not.toBeInTheDocument());
  });
});

describe("FilesPage 目录浏览", () => {
  const dirListing = (url: string, init?: { method?: string; body?: string }) => {
    if (url === ISSUES_PATH) return issuedLinks(init);
    if (url.startsWith("/api/v2/files?")) {
      return filesEnvelope([fileItem(2, "素材", { kind: "directory" })]);
    }
    if (url.includes("/entries")) {
      const path = new URL(String(url), "http://localhost").searchParams.get("path");
      if (path === "") {
        return entriesEnvelope([
          { name: "子目录", path: "子目录", kind: "directory", size: 0 },
          { name: "a.png", path: "a.png", kind: "file", size: 2048 },
        ]);
      }
      return entriesEnvelope([{ name: "内层.txt", path: `${path}/内层.txt`, kind: "file", size: 10 }]);
    }
    return {};
  };

  it("进入子目录、面包屑回退、返回根目录", async () => {
    setup(dirListing);
    renderPage();
    await screen.findByText("素材");
    fireEvent.click(screen.getByRole("button", { name: "浏览" }));
    await screen.findByText("a.png");

    // 进入子目录。
    fireEvent.click(screen.getByRole("button", { name: "子目录" }));
    await screen.findByText("内层.txt");
    expect(document.querySelector(".path-breadcrumb")?.textContent).toContain("子目录");

    // 面包屑点文件夹名回到文件夹根。
    fireEvent.click(screen.getByRole("button", { name: "素材" }));
    await screen.findByText("a.png");

    // 点根目录退出目录视图。
    fireEvent.click(screen.getByRole("button", { name: /根目录/ }));
    await screen.findByText("素材");
    expect(screen.queryByText("a.png")).not.toBeInTheDocument();
  });

  it("目录内下载先签发带 path 的链接再触发浏览器下载", async () => {
    setup(dirListing);
    renderPage();
    await screen.findByText("素材");
    fireEvent.click(screen.getByRole("button", { name: "浏览" }));
    await screen.findByText("a.png");

    fireEvent.click(screen.getByRole("button", { name: "下载" }));
    await waitFor(() => expect(anchorClickSpy).toHaveBeenCalled());
    expect(JSON.parse(issueCalls()[0][1].body as string)).toEqual({ entries: [{ file_id: 2, path: "a.png" }] });
    expect((anchorClickSpy.mock.instances[0] as HTMLAnchorElement).getAttribute("href")).toBe(
      "http://localhost/api/v2/dl/t1-0/2.bin",
    );
    expect(screen.getByText("a.png")).toBeInTheDocument();
  });

  it("打开文件夹失败时提示并退回根列表", async () => {
    setup((url) => {
      if (url.startsWith("/api/v2/files?")) {
        return filesEnvelope([fileItem(2, "素材", { kind: "directory" })]);
      }
      if (url.includes("/entries")) {
        return json(500, { error: { code: "internal", message: "无法读取目录" } });
      }
      return {};
    });
    renderPage();
    await screen.findByText("素材");
    fireEvent.click(screen.getByRole("button", { name: "浏览" }));
    expect(await screen.findByText("打开文件夹失败: 无法读取目录")).toBeInTheDocument();
    await waitFor(() => expect(screen.getByText("素材")).toBeInTheDocument());
  });

  it("进入子目录失败时保留当前目录并提示", async () => {
    setup((url) => {
      if (url.startsWith("/api/v2/files?")) {
        return filesEnvelope([fileItem(2, "素材", { kind: "directory" })]);
      }
      if (url.includes("/entries")) {
        const path = new URL(String(url), "http://localhost").searchParams.get("path");
        if (path === "") {
          return entriesEnvelope([{ name: "子目录", path: "子目录", kind: "directory", size: 0 }]);
        }
        return json(500, { error: { code: "internal", message: "读取子目录失败" } });
      }
      return {};
    });
    renderPage();
    await screen.findByText("素材");
    fireEvent.click(screen.getByRole("button", { name: "浏览" }));
    await screen.findByText("子目录");
    fireEvent.click(screen.getByRole("button", { name: "子目录" }));
    expect(await screen.findByText("打开文件夹失败: 读取子目录失败")).toBeInTheDocument();
    // 仍留在文件夹根。
    expect(document.querySelector(".path-breadcrumb")?.textContent).toContain("素材");
  });

  it("面包屑导航失败时提示导航失败", async () => {
    let subdirCalls = 0;
    setup((url) => {
      if (url.startsWith("/api/v2/files?")) {
        return filesEnvelope([fileItem(2, "素材", { kind: "directory" })]);
      }
      if (url.includes("/entries")) {
        const path = new URL(String(url), "http://localhost").searchParams.get("path");
        if (path === "") return entriesEnvelope([{ name: "子目录", path: "子目录", kind: "directory", size: 0 }]);
        if (path === "子目录") {
          subdirCalls += 1;
          // 第一次进入子目录成功；之后从面包屑重新导航到同一路径时失败。
          if (subdirCalls === 1) {
            return entriesEnvelope([{ name: "深层", path: "子目录/深层", kind: "directory", size: 0 }]);
          }
        }
        return json(500, { error: { code: "internal", message: "导航失败原因" } });
      }
      return {};
    });
    renderPage();
    await screen.findByText("素材");
    fireEvent.click(screen.getByRole("button", { name: "浏览" }));
    await screen.findByText("子目录");
    fireEvent.click(screen.getByRole("button", { name: "子目录" }));
    await screen.findByText("深层");
    // 面包屑第二段「子目录」触发重新导航，这次请求失败。
    fireEvent.click(screen.getByRole("button", { name: "子目录" }));
    expect(await screen.findByText("导航失败: 导航失败原因")).toBeInTheDocument();
  });

  it("目录内选择、全选与批量下载", async () => {
    setup(dirListing);
    renderPage();
    await screen.findByText("素材");
    fireEvent.click(screen.getByRole("button", { name: "浏览" }));
    await screen.findByText("a.png");

    fireEvent.click(screen.getByLabelText("全选"));
    await waitFor(() => expect(bulkBar()).toHaveTextContent("已选 2 项"));
    expect(bulkBar()).toHaveTextContent("2.0 KB");
    expect(within(bulkBar()).queryByRole("button", { name: "打包" })).not.toBeInTheDocument();
    expect(within(bulkBar()).queryByRole("button", { name: "删除" })).not.toBeInTheDocument();
    fireEvent.click(within(bulkBar()).getByRole("button", { name: "取消选择" }));
    await waitFor(() => expect(screen.queryByText(/已选 /)).not.toBeInTheDocument());

    // 只选文件后批量下载（签发带目录内 path）。
    fireEvent.click(screen.getAllByLabelText("选择文件")[1]);
    await waitFor(() => expect(bulkBar()).toHaveTextContent("已选 1 项"));
    fireEvent.click(within(bulkBar()).getByRole("button", { name: "批量下载" }));
    expect(await screen.findByText("已完成 1 个文件的下载触发")).toBeInTheDocument();
    expect(JSON.parse(issueCalls()[0][1].body as string)).toEqual({ entries: [{ file_id: 2, path: "a.png" }] });
  });

  it("根目录选择在进入文件夹后清理，不跨选择域残留", async () => {
    setup(dirListing);
    renderPage();
    await screen.findByText("素材");
    fireEvent.click(screen.getAllByLabelText("选择文件")[0]);
    expect(document.querySelector(".bulk-bar")).not.toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "浏览" }));
    await screen.findByText("a.png");
    expect(document.querySelector(".bulk-bar")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /根目录/ }));
    await screen.findByText("素材");
    expect(document.querySelector(".bulk-bar")).toBeNull();
    expect(screen.getByLabelText("选择文件")).not.toBeChecked();
  });

  it("目录内选中文件夹时批量下载被拒绝", async () => {
    setup(dirListing);
    renderPage();
    await screen.findByText("素材");
    fireEvent.click(screen.getByRole("button", { name: "浏览" }));
    await screen.findByText("a.png");
    // 第一个复选框对应目录项。
    fireEvent.click(screen.getAllByLabelText("选择文件")[0]);
    fireEvent.click(within(bulkBar()).getByRole("button", { name: "批量下载" }));
    expect(
      await screen.findByText("当前选择包含文件夹，无法批量下载，请仅选择文件"),
    ).toBeInTheDocument();
  });

  it("目录内单项删除提示不支持（移动卡片布局）", async () => {
    // 删除按钮只在移动卡片布局里出现，桌面表格没有该入口。
    const originalWidth = window.innerWidth;
    Object.defineProperty(window, "innerWidth", { value: 500, configurable: true });
    window.dispatchEvent(new Event("resize"));
    try {
      setup(dirListing);
      renderPage();
      await screen.findByText("素材");
      fireEvent.click(screen.getByRole("button", { name: "浏览" }));
      await screen.findByText("a.png");
      expect(document.querySelectorAll(".mobile-file-card")).toHaveLength(2);
      fireEvent.click(screen.getAllByRole("button", { name: "删除" })[0]);
      expect(await screen.findByText("文件夹内暂不支持在此页面单文件直接删除")).toBeInTheDocument();
    } finally {
      Object.defineProperty(window, "innerWidth", { value: originalWidth, configurable: true });
      window.dispatchEvent(new Event("resize"));
    }
  });

  it("目录条目超过一页时出现分页并可翻页", async () => {
    setup((url) => {
      if (url.startsWith("/api/v2/files?")) {
        return filesEnvelope([fileItem(2, "素材", { kind: "directory" })]);
      }
      if (url.includes("/entries")) {
        const page = Number(new URL(String(url), "http://localhost").searchParams.get("page") ?? "1");
        return entriesEnvelope(
          [{ name: `第${page}页.txt`, path: `第${page}页.txt`, kind: "file", size: 1 }],
          400,
        );
      }
      return {};
    });
    renderPage();
    await screen.findByText("素材");
    fireEvent.click(screen.getByRole("button", { name: "浏览" }));
    await screen.findByText("第1页.txt");
    fireEvent.click(screen.getByRole("button", { name: "下一页" }));
    await screen.findByText("第2页.txt");
    expect(screen.getByText("共 400 项")).toBeInTheDocument();
  });

  it("目录内翻页失败提示翻页失败", async () => {
    setup((url) => {
      if (url.startsWith("/api/v2/files?")) {
        return filesEnvelope([fileItem(2, "素材", { kind: "directory" })]);
      }
      if (url.includes("/entries")) {
        const page = Number(new URL(String(url), "http://localhost").searchParams.get("page") ?? "1");
        if (page === 1) return entriesEnvelope([{ name: "a.png", path: "a.png", kind: "file", size: 1 }], 400);
        return json(500, { error: { code: "internal", message: "翻页失败原因" } });
      }
      return {};
    });
    renderPage();
    await screen.findByText("素材");
    fireEvent.click(screen.getByRole("button", { name: "浏览" }));
    await screen.findByText("a.png");
    fireEvent.click(screen.getByRole("button", { name: "下一页" }));
    expect(await screen.findByText("翻页失败: 翻页失败原因")).toBeInTheDocument();
  });
});

describe("FilesPage 目录导航失败保留旧页与页码", () => {
  // 「素材」根与「子目录」各有两页（共 400 项）；「子目录」第 2 页另含目录项「孙目录」。
  // failPath 按路径、页码和同键第几次调用决定是否失败；其余导航路径一律失败。
  function pagedListing(failPath: (path: string, call: number) => boolean) {
    const calls = new Map<string, number>();
    return (url: string): unknown => {
      if (url.startsWith("/api/v2/files?")) return filesEnvelope([fileItem(2, "素材", { kind: "directory" })]);
      if (!url.includes("/entries")) return {};
      const parsed = new URL(String(url), "http://localhost");
      const path = parsed.searchParams.get("path") ?? "";
      const page = Number(parsed.searchParams.get("page") ?? "1");
      const call = (calls.get(`${path}|${page}`) ?? 0) + 1;
      calls.set(`${path}|${page}`, call);
      if (failPath(path, call)) return json(500, { error: { code: "internal", message: "导航失败原因" } });
      const label = path || "素材";
      const items: unknown[] = [
        { name: `${label}第${page}页.txt`, path: `${path}/${label}第${page}页.txt`.replace(/^\//, ""), kind: "file", size: 1 },
      ];
      if (path === "" && page === 1) items.unshift({ name: "子目录", path: "子目录", kind: "directory", size: 0 });
      if (path === "子目录" && page === 2) items.unshift({ name: "孙目录", path: "子目录/孙目录", kind: "directory", size: 0 });
      return entriesEnvelope(items, 400);
    };
  }

  async function enterSubdirPageTwo() {
    renderPage();
    await screen.findByText("素材");
    fireEvent.click(screen.getByRole("button", { name: "浏览" }));
    await screen.findByText("素材第1页.txt");
    fireEvent.click(screen.getByRole("button", { name: "子目录" }));
    await screen.findByText("子目录第1页.txt");
    fireEvent.click(screen.getByRole("button", { name: "下一页" }));
    await screen.findByText("子目录第2页.txt");
  }

  function expectStaysOnPageTwo() {
    expect(screen.getByText("子目录第2页.txt")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "2" })).toHaveClass("primary");
    expect(screen.getByRole("button", { name: "1" })).not.toHaveClass("primary");
    expect(screen.getByRole("button", { name: "上一页" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "首页" })).toBeEnabled();
  }

  it("进入子目录失败时保留第 2 页的行与页码，点 1 可恢复", async () => {
    setup(pagedListing((path) => path === "子目录/孙目录"));
    await enterSubdirPageTwo();
    fireEvent.click(screen.getByRole("button", { name: "孙目录" }));
    expect(await screen.findByText("打开文件夹失败: 导航失败原因")).toBeInTheDocument();
    expectStaysOnPageTwo();
    expect(document.querySelector(".path-breadcrumb")?.textContent).not.toContain("孙目录");

    fireEvent.click(screen.getByRole("button", { name: "1" }));
    await screen.findByText("子目录第1页.txt");
    expect(screen.queryByText("子目录第2页.txt")).not.toBeInTheDocument();
  });

  it("面包屑导航失败时保留第 2 页的行与页码", async () => {
    // 第一次进「素材」根成功；在「子目录」第 2 页点面包屑「素材」时同一请求失败。
    setup(pagedListing((path, call) => path === "" && call === 2));
    await enterSubdirPageTwo();
    fireEvent.click(screen.getByRole("button", { name: "素材" }));
    expect(await screen.findByText("导航失败: 导航失败原因")).toBeInTheDocument();
    expectStaysOnPageTwo();
    expect(document.querySelector(".path-breadcrumb")?.textContent).toContain("子目录");
  });

  it("目录内定位失败时保留第 2 页的行与页码", async () => {
    setup((url) => {
      if (url.includes("search=")) {
        return {
          hits: [{ user_file_id: 2, display_name: "素材", path: "别处/x.txt", kind: "file", size: 10 }],
          truncated: false,
        };
      }
      return pagedListing((path) => path !== "" && path !== "子目录")(url);
    });
    await enterSubdirPageTwo();
    fireEvent.change(screen.getByLabelText("搜索文件"), { target: { value: "x" } });
    fireEvent.click(screen.getByRole("button", { name: "查询" }));
    fireEvent.click(await screen.findByRole("button", { name: "定位" }));
    expect(await screen.findByText("定位失败: 导航失败原因")).toBeInTheDocument();
    fireEvent(screen.getByRole("dialog", { name: "搜索结果" }), new Event("cancel", { cancelable: true }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "搜索结果" })).not.toBeInTheDocument());
    expectStaysOnPageTwo();

    fireEvent.click(screen.getByRole("button", { name: "1" }));
    await screen.findByText("子目录第1页.txt");
  });

  it("进入子目录与面包屑导航各只发一笔第 1 页请求，成功后不闪现旧页", async () => {
    const urls: string[] = [];
    const listing = pagedListing(() => false);
    setup((url) => {
      if (url.includes("/entries")) urls.push(url);
      return listing(url);
    });
    renderPage();
    await screen.findByText("素材");
    fireEvent.click(screen.getByRole("button", { name: "浏览" }));
    await screen.findByText("素材第1页.txt");

    const pagesSince = (from: number) =>
      urls.slice(from).map((u) => new URL(u, "http://localhost").searchParams.get("page"));
    const afterEnter = urls.length;
    fireEvent.click(screen.getByRole("button", { name: "子目录" }));
    await screen.findByText("子目录第1页.txt");
    expect(pagesSince(afterEnter)).toEqual(["1"]);
    expect(screen.queryByText("素材第1页.txt")).not.toBeInTheDocument();

    const afterSubdir = urls.length;
    fireEvent.click(screen.getByRole("button", { name: "素材" }));
    await screen.findByText("素材第1页.txt");
    expect(pagesSince(afterSubdir)).toEqual(["1"]);
    expect(screen.queryByText("子目录第1页.txt")).not.toBeInTheDocument();
  });

  it("根目录进入文件夹失败：提示后回到根列表，再进入另一文件夹从第 1 页开始", async () => {
    setup((url) => {
      if (url.startsWith("/api/v2/files?")) {
        return filesEnvelope([
          fileItem(2, "素材", { kind: "directory" }),
          fileItem(3, "素材二", { kind: "directory" }),
        ]);
      }
      if (url.includes("/entries")) {
        // 进入文件夹时 path 为空，用 URL 里的 fileId 区分目标文件夹。
        if (url.includes("/files/3/entries")) {
          const page = Number(new URL(String(url), "http://localhost").searchParams.get("page") ?? "1");
          return entriesEnvelope([{ name: `二第${page}页.txt`, path: `二第${page}页.txt`, kind: "file", size: 1 }], 400);
        }
        return json(500, { error: { code: "internal", message: "无法读取目录" } });
      }
      return {};
    });
    renderPage();
    await screen.findByText("素材");
    // 先在「素材二」翻到第 2 页，再回根目录。
    fireEvent.click(screen.getAllByRole("button", { name: "浏览" })[1]);
    await screen.findByText("二第1页.txt");
    fireEvent.click(screen.getByRole("button", { name: "下一页" }));
    await screen.findByText("二第2页.txt");
    fireEvent.click(screen.getByRole("button", { name: /根目录/ }));
    await screen.findByText("素材");

    fireEvent.click(screen.getAllByRole("button", { name: "浏览" })[0]);
    expect(await screen.findByText("打开文件夹失败: 无法读取目录")).toBeInTheDocument();
    // 退出目录视图回到根文件列表：面包屑不含文件夹名，不残留空目录或加载态。
    await waitFor(() =>
      expect(document.querySelector(".path-breadcrumb")?.textContent).not.toContain("素材"),
    );
    expect(screen.getByText("素材二")).toBeInTheDocument();
    expect(screen.queryByText("加载中...")).not.toBeInTheDocument();
    expect(screen.queryByText("文件夹为空")).not.toBeInTheDocument();

    fireEvent.click(screen.getAllByRole("button", { name: "浏览" })[1]);
    await screen.findByText("二第1页.txt");
    expect(screen.getByRole("button", { name: "1" })).toHaveClass("primary");
    expect(screen.queryByText("二第2页.txt")).not.toBeInTheDocument();
  });
});

describe("FilesPage 打包任务完成回调", () => {
});

describe("FilesPage 竞态与边界", () => {
    it("同一字段连点三次：asc → desc → asc", async () => {
    setup(() => filesEnvelope([fileItem(1, "b.txt"), fileItem(2, "a.txt")]));
    renderPage();
    await screen.findByText("b.txt");
    const nameHeader = () => document.querySelectorAll(".sortable-header")[0] as HTMLElement;
    fireEvent.click(nameHeader());
    await waitFor(() => {
      expect(screen.getByLabelText("排序方式")).toHaveValue("name-asc");
      expect(screen.getByText("b.txt")).toBeInTheDocument();
    });
    fireEvent.click(nameHeader());
    await waitFor(() => {
      expect(screen.getByLabelText("排序方式")).toHaveValue("name-desc");
      expect(screen.getByText("b.txt")).toBeInTheDocument();
    });
    fireEvent.click(nameHeader());
    await waitFor(() => {
      expect(screen.getByLabelText("排序方式")).toHaveValue("name-asc");
      expect(screen.getByText("b.txt")).toBeInTheDocument();
    });
  });

  it("定位命中页但该页数据里没有目标时提示失败", async () => {
    setup((url) => {
      if (url.includes("search=")) {
        return {
          hits: [{ user_file_id: 7, display_name: "目标.txt", path: "", kind: "file", size: 10 }],
          truncated: false,
        };
      }
      return filesEnvelope([fileItem(8, "占位.txt")], 25, url.includes("locate_id=7") ? 2 : 1);
    });
    renderPage();
    await screen.findByText("占位.txt");
    fireEvent.change(screen.getByLabelText("搜索文件"), { target: { value: "目标" } });
    fireEvent.click(screen.getByRole("button", { name: "查询" }));
    await screen.findByText("搜索 “目标”");
    fireEvent.click(await screen.findByRole("button", { name: "定位" }));
    expect(await screen.findByText("定位失败：未在当前列表找到该文件")).toBeInTheDocument();
  });

  it("目录请求乱序：先发的慢请求不覆盖后发的快请求", async () => {
    const pending: { url: string; resolve: (value: unknown) => void }[] = [];
    mockFetch.mockReset();
    mockFetch.mockImplementation(async (url: string) => {
      if (url === "/api/v2/auth/me") return json(200, ME);
      // 打包任务卡常驻轮询：本节用例不覆盖打包卡，给空列表。
      if (String(url).startsWith("/api/v2/packs?")) return json(200, { items: [] });
      if (url === "/api/v2/public/site-info") return json(200, { site_title: "Aria2Deck" });
      if (url.startsWith("/api/v2/files?")) {
        return json(200, filesEnvelope([fileItem(2, "素材", { kind: "directory" })]));
      }
      if (url.includes("/entries")) {
        const path = new URL(String(url), "http://localhost").searchParams.get("path");
        if (path === "子目录") {
          // 进入子目录的请求延迟返回。
          return new Promise((resolve) => {
            pending.push({ url: String(url), resolve });
          });
        }
        return json(200, entriesEnvelope([{ name: "子目录", path: "子目录", kind: "directory", size: 0 }]));
      }
      return json(200, {});
    });

    renderPage();
    await screen.findByText("素材");
    fireEvent.click(screen.getByRole("button", { name: "浏览" }));
    await screen.findByText("子目录");

    // 进入子目录（请求挂起），随后点面包屑回到文件夹根（立即返回）。
    fireEvent.click(screen.getByRole("button", { name: "子目录" }));
    await waitFor(() => expect(pending).toHaveLength(1));
    fireEvent.click(screen.getByRole("button", { name: "素材" }));
    await waitFor(() => expect(screen.getByText("子目录")).toBeInTheDocument());

    // 迟到的子目录响应属于过期请求，不得覆盖当前目录内容。
    await act(async () => {
      pending[0].resolve(
        json(200, entriesEnvelope([{ name: "迟到.txt", path: "子目录/迟到.txt", kind: "file", size: 1 }])),
      );
      await Promise.resolve();
    });
    expect(screen.queryByText("迟到.txt")).not.toBeInTheDocument();
    expect(screen.getByText("子目录")).toBeInTheDocument();
  });

  it("批量删除最后一页全部文件后回到上一页", async () => {
    let removed = false;
    setup((url, init) => {
      if (url === "/api/v2/files" && init?.method === "DELETE") {
        removed = true;
        return { accepted_count: 1, rejected_count: 0, results: [{ file_id: 1, accepted: true, error: null }] };
      }
      const page = Number(new URL(String(url), "http://localhost").searchParams.get("page") ?? "1");
      if (page === 2) return removed ? filesEnvelope([], 10, 2) : filesEnvelope([fileItem(1, "末页.txt")], 11, 2);
      return filesEnvelope([fileItem(50, "首页.txt")], removed ? 10 : 11);
    });
    renderPage();
    await screen.findByText("首页.txt");
    fireEvent.click(screen.getByRole("button", { name: "下一页" }));
    await screen.findByText("末页.txt");
    fireEvent.click(screen.getAllByLabelText("选择文件")[0]);
    fireEvent.click(within(bulkBar()).getByRole("button", { name: "删除" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "删除" }));
    await screen.findByText("已删除 1 个文件");
    // 第 2 页已空，页码回退到 1。
    await waitFor(() => expect(screen.getByText("首页.txt")).toBeInTheDocument());
  });

  it("批量删除确认被驳回时不发请求", async () => {
    setup(() => filesEnvelope([fileItem(1, "a.txt")]));
    renderPage();
    await screen.findByText("a.txt");
    fireEvent.click(screen.getAllByLabelText("选择文件")[0]);
    fireEvent.click(within(bulkBar()).getByRole("button", { name: "删除" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "取消" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(mockFetch.mock.calls.some(([, init]) => init?.method === "DELETE")).toBe(false);
  });

  it("目录根翻页时请求不带 path 参数", async () => {
    const urls: string[] = [];
    setup((url) => {
      if (url.startsWith("/api/v2/files?")) {
        return filesEnvelope([fileItem(2, "素材", { kind: "directory" })]);
      }
      if (url.includes("/entries")) {
        urls.push(String(url));
        const page = Number(new URL(String(url), "http://localhost").searchParams.get("page") ?? "1");
        return entriesEnvelope([{ name: `第${page}页.txt`, path: `第${page}页.txt`, kind: "file", size: 1 }], 400);
      }
      return {};
    });
    renderPage();
    await screen.findByText("素材");
    fireEvent.click(screen.getByRole("button", { name: "浏览" }));
    await screen.findByText("第1页.txt");
    fireEvent.click(screen.getByRole("button", { name: "下一页" }));
    await screen.findByText("第2页.txt");
    const pageTwo = urls.find((u) => u.includes("page=2")) as string;
    expect(pageTwo).toBeDefined();
    expect(new URL(pageTwo, "http://localhost").searchParams.get("path")).toBe("");
  });
});

describe("FilesPage 目录内翻页与选中切换", () => {
  const nestedListing = (url: string) => {
    if (url.startsWith("/api/v2/files?")) {
      return filesEnvelope([fileItem(2, "素材", { kind: "directory" })]);
    }
    if (url.includes("/entries")) {
      const parsed = new URL(String(url), "http://localhost");
      const path = parsed.searchParams.get("path");
      const page = Number(parsed.searchParams.get("page") ?? "1");
      if (path === "" || path === null) {
        return entriesEnvelope([{ name: "子目录", path: "子目录", kind: "directory", size: 0 }], 1);
      }
      return entriesEnvelope([{ name: `第${page}页.txt`, path: `${path}/第${page}页.txt`, kind: "file", size: 1 }], 400);
    }
    return {};
  };

  it("子目录内翻页请求带上当前路径", async () => {
    const urls: string[] = [];
    setup((url) => {
      if (url.includes("/entries")) urls.push(String(url));
      return nestedListing(url);
    });
    renderPage();
    await screen.findByText("素材");
    fireEvent.click(screen.getByRole("button", { name: "浏览" }));
    await screen.findByText("子目录");
    fireEvent.click(screen.getByRole("button", { name: "子目录" }));
    await screen.findByText("第1页.txt");
    fireEvent.click(screen.getByRole("button", { name: "下一页" }));
    await screen.findByText("第2页.txt");

    const pageTwo = urls.filter((u) => u.includes("page=2"))[0] as string;
    expect(new URL(pageTwo, "http://localhost").searchParams.get("path")).toBe("子目录");
  });

  it("目录内再次点击同一项取消选中", async () => {
    setup(nestedListing);
    renderPage();
    await screen.findByText("素材");
    fireEvent.click(screen.getByRole("button", { name: "浏览" }));
    await screen.findByText("子目录");
    fireEvent.click(screen.getByRole("button", { name: "子目录" }));
    await screen.findByText("第1页.txt");

    fireEvent.click(screen.getAllByLabelText("选择文件")[0]);
    await waitFor(() => expect(bulkBar()).toHaveTextContent("已选 1 项"));
    fireEvent.click(screen.getAllByLabelText("选择文件")[0]);
    await waitFor(() => expect(screen.queryByText(/已选 /)).not.toBeInTheDocument());
  });
});

describe("FilesPage 过期请求守卫", () => {

  it("定位过程中作废在途目录请求：迟到的定位结果被丢弃", async () => {
    const pending: { resolve: (value: unknown) => void }[] = [];
    mockFetch.mockReset();
    mockFetch.mockImplementation(async (url: string) => {
      if (url === "/api/v2/auth/me") return json(200, ME);
      // 打包任务卡常驻轮询：本节用例不覆盖打包卡，给空列表。
      if (String(url).startsWith("/api/v2/packs?")) return json(200, { items: [] });
      if (url === "/api/v2/public/site-info") return json(200, { site_title: "Aria2Deck" });
      if (url.includes("search=")) {
        return json(200, {
          hits: [{ user_file_id: 2, display_name: "素材", path: "深层/目标.txt", kind: "file", size: 10 }],
          truncated: false,
        });
      }
      if (url.startsWith("/api/v2/files?")) {
        return json(200, filesEnvelope([fileItem(2, "素材", { kind: "directory" })]));
      }
      if (url.includes("/entries")) {
        const path = new URL(String(url), "http://localhost").searchParams.get("path");
        if (path === "深层") {
          return new Promise((resolve) => {
            pending.push({ resolve });
          });
        }
        return json(200, entriesEnvelope([{ name: "子目录", path: "子目录", kind: "directory", size: 0 }]));
      }
      return json(200, {});
    });

    renderPage();
    await screen.findByText("素材");
    fireEvent.click(screen.getByRole("button", { name: "浏览" }));
    await screen.findByText("子目录");
    fireEvent.change(screen.getByLabelText("搜索文件"), { target: { value: "目标" } });
    fireEvent.click(screen.getByRole("button", { name: "查询" }));
    await screen.findByText("搜索 “目标”");
    fireEvent.click(await screen.findByRole("button", { name: "定位" }));
    await waitFor(() => expect(pending).toHaveLength(1));

    // 弹窗还开着时点根目录：清空目录状态并作废在途定位请求。
    fireEvent.click(screen.getByRole("button", { name: /根目录/ }));
    await act(async () => {
      pending[0].resolve(json(200, entriesEnvelope([{ name: "目标.txt", path: "深层/目标.txt", kind: "file", size: 10 }])));
      await Promise.resolve();
    });
    // 目录视图已退出：没有高亮行，也没有进入 深层 目录。
    expect(document.querySelector(".file-locate-highlight")).toBeNull();
    expect(document.querySelector(".path-breadcrumb")?.textContent).not.toContain("深层");
  });
});

describe("FilesPage 定位路径边界", () => {
  it("命中项 path 只有一段时以文件夹名（display_name）作为面包屑文件夹名", async () => {
    setup((url) => {
      if (url.includes("search=")) {
        return {
          hits: [{ user_file_id: 2, display_name: "素材", path: "单段.txt", kind: "file", size: 10 }],
          truncated: false,
        };
      }
      if (url.startsWith("/api/v2/files?")) {
        return filesEnvelope([fileItem(2, "素材", { kind: "directory" })]);
      }
      if (url.includes("/entries")) {
        return entriesEnvelope([{ name: "单段.txt", path: "单段.txt", kind: "file", size: 10 }]);
      }
      return {};
    });
    renderPage();
    await screen.findByText("素材");
    fireEvent.click(screen.getByRole("button", { name: "浏览" }));
    await screen.findByText("单段.txt");

    fireEvent.change(screen.getByLabelText("搜索文件"), { target: { value: "单段" } });
    fireEvent.click(screen.getByRole("button", { name: "查询" }));
    await screen.findByText("搜索 “单段”");
    fireEvent.click(await screen.findByRole("button", { name: "定位" }));
    // entryPath 单段 => 无父目录，请求文件夹根并高亮命中项；面包屑文件夹名取 display_name。
    await waitFor(() => expect(document.querySelector(".file-locate-highlight")?.textContent).toContain("单段.txt"));
    expect(document.querySelector(".path-breadcrumb")?.textContent).toContain("素材");
  });

});

describe("FilesPage 目录请求在途时退出", () => {
  it("进入文件夹后立即回根目录：迟到的成功结果被丢弃，不渲染目录内容", async () => {
    const pending: { resolve: (value: unknown) => void }[] = [];
    mockFetch.mockReset();
    mockFetch.mockImplementation(async (url: string) => {
      if (url === "/api/v2/auth/me") return json(200, ME);
      // 打包任务卡常驻轮询：本节用例不覆盖打包卡，给空列表。
      if (String(url).startsWith("/api/v2/packs?")) return json(200, { items: [] });
      if (url === "/api/v2/public/site-info") return json(200, { site_title: "Aria2Deck" });
      if (url.startsWith("/api/v2/files?")) {
        return json(200, filesEnvelope([fileItem(2, "素材", { kind: "directory" })]));
      }
      if (url.includes("/entries")) {
        return new Promise((resolve) => {
          pending.push({ resolve });
        });
      }
      return json(200, {});
    });

    renderPage();
    await screen.findByText("素材");
    fireEvent.click(screen.getByRole("button", { name: "浏览" }));
    await waitFor(() => expect(pending).toHaveLength(1));
    // 目录请求在途时退出目录视图，作废该请求。
    fireEvent.click(screen.getByRole("button", { name: /根目录/ }));

    await act(async () => {
      pending[0].resolve(json(200, entriesEnvelope([{ name: "迟到.txt", path: "迟到.txt", kind: "file", size: 1 }])));
      await Promise.resolve();
    });
    expect(screen.queryByText("迟到.txt")).not.toBeInTheDocument();
    // 已回到根列表。
    expect(screen.getByText("素材")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "浏览" })).toBeInTheDocument();
  });

  it("进入文件夹后立即回根目录：迟到的失败结果被静默丢弃", async () => {
    const pending: { reject: (reason: unknown) => void }[] = [];
    mockFetch.mockReset();
    mockFetch.mockImplementation(async (url: string) => {
      if (url === "/api/v2/auth/me") return json(200, ME);
      // 打包任务卡常驻轮询：本节用例不覆盖打包卡，给空列表。
      if (String(url).startsWith("/api/v2/packs?")) return json(200, { items: [] });
      if (url === "/api/v2/public/site-info") return json(200, { site_title: "Aria2Deck" });
      if (url.startsWith("/api/v2/files?")) {
        return json(200, filesEnvelope([fileItem(2, "素材", { kind: "directory" })]));
      }
      if (url.includes("/entries")) {
        return new Promise((_resolve, reject) => {
          pending.push({ reject });
        });
      }
      return json(200, {});
    });

    renderPage();
    await screen.findByText("素材");
    fireEvent.click(screen.getByRole("button", { name: "浏览" }));
    await waitFor(() => expect(pending).toHaveLength(1));
    fireEvent.click(screen.getByRole("button", { name: /根目录/ }));

    await act(async () => {
      pending[0].reject(new TypeError("请求中断"));
      await Promise.resolve();
    });
    // 过期请求的失败不得弹出「打开文件夹失败」。
    expect(screen.queryByText(/打开文件夹失败/)).not.toBeInTheDocument();
    expect(screen.getByText("素材")).toBeInTheDocument();
  });
});

describe("FilesPage 跨文件夹定位", () => {
  it("在 A 文件夹内全局搜索到 B 文件夹的文件：面包屑显示 B 文件夹名一次", async () => {
    setup((url) => {
      if (url.includes("search=")) {
        // 条目命中的 display_name 是文件夹名，path 相对文件夹根且不含文件夹名。
        return {
          hits: [{
            user_file_id: 3,
            display_name: "别的素材",
            path: "别处.txt",
            kind: "file",
            size: 10,
          }],
          truncated: false,
        };
      }
      if (url.startsWith("/api/v2/files?")) {
        return filesEnvelope([
          fileItem(2, "素材", { kind: "directory" }),
          fileItem(3, "别的素材", { kind: "directory" }),
        ]);
      }
      if (url.includes("/entries")) {
        const fileId = String(url).split("/api/v2/files/")[1]?.split("/")[0];
        if (fileId === "3") {
          return entriesEnvelope([{ name: "别处.txt", path: "别处.txt", kind: "file", size: 10 }]);
        }
        return entriesEnvelope([{ name: "本处.txt", path: "本处.txt", kind: "file", size: 5 }]);
      }
      return {};
    });
    renderPage();
    await screen.findByText("素材");
    // 进入「素材」（默认按时间降序，浏览按钮顺序不固定，按行定位）。
    const rows = Array.from(document.querySelectorAll(".table-row"));
    const targetRow = rows.find((row) => row.textContent?.includes("素材") && !row.textContent?.includes("别的素材"));
    fireEvent.click(within(targetRow as HTMLElement).getByRole("button", { name: "浏览" }));
    await screen.findByText("本处.txt");

    fireEvent.click(screen.getByLabelText("全局"));
    fireEvent.change(screen.getByLabelText("搜索文件"), { target: { value: "别处" } });
    fireEvent.click(screen.getByRole("button", { name: "查询" }));
    await screen.findByText("搜索 “别处”");
    fireEvent.click(await screen.findByRole("button", { name: "定位" }));

    // 切到文件 3 并高亮；面包屑以「根目录/别的素材」开头，文件夹名只出现一次。
    await waitFor(() => expect(screen.getByText("别处.txt")).toBeInTheDocument());
    await waitFor(() => expect(document.querySelector(".file-locate-highlight")).toBeTruthy());
    const crumb = document.querySelector(".path-breadcrumb")?.textContent ?? "";
    expect(crumb.startsWith("根目录/别的素材")).toBe(true);
    expect(crumb.split("别的素材")).toHaveLength(2);
  });

  it("V83 跨文件夹定位深层条目时面包屑里文件夹名只出现一次", async () => {
    setup((url) => {
      if (url.includes("search=")) {
        return {
          hits: [{ user_file_id: 3, display_name: "别的素材", path: "sub/别处.txt", kind: "file", size: 10 }],
          truncated: false,
        };
      }
      if (url.startsWith("/api/v2/files?")) {
        return filesEnvelope([
          fileItem(2, "素材", { kind: "directory" }),
          fileItem(3, "别的素材", { kind: "directory" }),
        ]);
      }
      if (url.includes("/entries")) {
        const fileId = String(url).split("/api/v2/files/")[1]?.split("/")[0];
        if (fileId === "3") {
          return entriesEnvelope([{ name: "别处.txt", path: "sub/别处.txt", kind: "file", size: 10 }]);
        }
        return entriesEnvelope([{ name: "本处.txt", path: "本处.txt", kind: "file", size: 5 }]);
      }
      return {};
    });
    renderPage();
    await screen.findByText("素材");
    const rows = Array.from(document.querySelectorAll(".table-row"));
    const targetRow = rows.find((row) => row.textContent?.includes("素材") && !row.textContent?.includes("别的素材"));
    fireEvent.click(within(targetRow as HTMLElement).getByRole("button", { name: "浏览" }));
    await screen.findByText("本处.txt");

    fireEvent.click(screen.getByLabelText("全局"));
    fireEvent.change(screen.getByLabelText("搜索文件"), { target: { value: "别处" } });
    fireEvent.click(screen.getByRole("button", { name: "查询" }));
    await screen.findByText("搜索 “别处”");
    fireEvent.click(await screen.findByRole("button", { name: "定位" }));

    await waitFor(() => expect(document.querySelector(".file-locate-highlight")?.textContent).toContain("别处.txt"));
    const crumb = document.querySelector(".path-breadcrumb")?.textContent ?? "";
    expect(crumb.startsWith("根目录/别的素材")).toBe(true);
    expect(crumb.split("别的素材")).toHaveLength(2);
    const segments = Array.from(document.querySelectorAll(".path-breadcrumb .path-segment")).map((el) => el.textContent);
    expect(segments).toEqual(["根目录", "别的素材", "sub"]);
  });
});

describe("FilesPage 打包任务完成后的刷新", () => {
  it.each([false, true])("打包完成时保留尚未完成的历史定位 (history=%s)", async (locating) => {
    jest.useFakeTimers();
    let packPolls = 0;
    let finishLocation: (response: unknown) => void = () => {};
    try {
      mockFetch.mockReset();
      mockFetch.mockImplementation(async (url: string) => {
        if (url === "/api/v2/auth/me") return json(200, ME);
        if (url === "/api/v2/public/site-info") return json(200, { site_title: "Aria2Deck" });
        if (url === "/api/v2/packs?limit=50") {
          packPolls += 1;
          return json(200, {
            items: [{
              id: 1,
              status: packPolls === 1 ? "packing" : "done",
              step: "compressing",
              step_progress: 50,
              step_started_at_ms: null,
              created_at_ms: 1,
              updated_at_ms: 1,
              finished_at_ms: null,
              error_code: null,
              delete_source: false,
              output_name: "archive.zip",
              output: null,
            }],
          });
        }
        if (url.includes("locate_history_id=9")) {
          return new Promise((resolve) => { finishLocation = resolve; });
        }
        return json(200, filesEnvelope([fileItem(1, "a.txt")]));
      });

      renderPage(locating ? "/files?locate_id=7&locate_history_id=9" : "/files");
      await act(async () => {
        await Promise.resolve();
      });
      const listCalls = () =>
        mockFetch.mock.calls.filter(([url]) => String(url).startsWith("/api/v2/files?")).length;
      const before = listCalls();

      // PackEntryButton 每 2s 轮询；第二轮返回 done 后触发 FilesPage 重新拉列表。
      await act(async () => {
        jest.advanceTimersByTime(2000);
        await Promise.resolve();
      });
      if (locating) {
        expect(packPolls).toBeGreaterThan(1);
        expect(listCalls()).toBe(before);
        await act(async () => finishLocation(json(200, filesEnvelope([fileItem(7, "历史目标.txt")]))));
        expect(screen.getByText("历史目标.txt")).toBeInTheDocument();
        return;
      }
      await waitFor(() => expect(listCalls()).toBeGreaterThan(before));
    } finally {
      jest.useRealTimers();
    }
  });
});

describe("FilesPage 打包任务身份驱动的完成刷新", () => {
  function packView(id: number, status: "pending" | "done") {
    return {
      id, status, step: null, step_progress: status === "done" ? 100 : 0, step_started_at_ms: null,
      created_at_ms: 1, updated_at_ms: 1, finished_at_ms: status === "done" ? 2 : null,
      error_code: null, error_message: "", delete_source: false, output_name: "archive.zip",
      output: status === "done" ? { user_file_id: 9, display_name: "archive.zip", size: 100 } : null,
    };
  }

  /** 打包读取：首轮空列表，之后由 onList 给出；POST 返回 created。返回读取计数器。 */
  function packCreationMock(created: unknown, onList: () => unknown[]) {
    let packReads = 0;
    mockFetch.mockReset();
    mockFetch.mockImplementation(async (url: string, init?: { method?: string }) => {
      if (url === "/api/v2/auth/me") return json(200, ME);
      if (url === "/api/v2/public/site-info") return json(200, { site_title: "Aria2Deck" });
      if (url === "/api/v2/packs/precompute") {
        return json(200, { items: [{ user_file_id: 1, accepted: true, display_name: "a.txt", size: 100, error: null }], total_size: 100, available_bytes: 1000 });
      }
      if (url === "/api/v2/packs" && init?.method === "POST") return json(201, created);
      if (url === "/api/v2/packs?limit=50") {
        packReads += 1;
        return json(200, { items: packReads === 1 ? [] : onList() });
      }
      return json(200, filesEnvelope([fileItem(1, "a.txt")]));
    });
    return () => packReads;
  }

  async function createPackFromDialog(deleteSource = false) {
    await screen.findByText("a.txt");
    fireEvent.click(screen.getAllByLabelText("选择文件")[0]);
    fireEvent.click(within(bulkBar()).getByRole("button", { name: "打包" }));
    await screen.findByText((_, el) => el?.textContent === "预估大小: 100.0 B");
    if (deleteSource) fireEvent.click(screen.getByLabelText("打包后删除源文件"));
    fireEvent.click(await screen.findByRole("button", { name: "确认打包" }));
  }

  const listCalls = () =>
    mockFetch.mock.calls.filter(([url]) => String(url).startsWith("/api/v2/files?")).length;

  it("新建打包后首次权威读取已 done 时文件页只刷新一次", async () => {
    const packReads = packCreationMock(packView(5, "pending"), () => [packView(5, "done")]);
    renderPage();
    await screen.findByText("a.txt");
    const before = listCalls();

    await createPackFromDialog();
    await screen.findByText("打包任务已创建");

    await waitFor(() => expect(listCalls()).toBe(before + 1));
    expect(packReads()).toBe(2);
    // 任务已完成：没有活跃任务，不再轮询也不建连，刷新次数稳定在一次。
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(listCalls()).toBe(before + 1);
  });

  it("创建请求直接返回 done 时文件页立即刷新一次且仅一次", async () => {
    const packReads = packCreationMock(packView(5, "done"), () => [packView(5, "done")]);
    renderPage();
    await screen.findByText("a.txt");
    const before = listCalls();

    await createPackFromDialog();
    await screen.findByText("打包任务已创建");

    // B8 挂接：响应已是 done，文件页立即刷新；随后的权威读取读到同一 done 不再刷新。
    await waitFor(() => expect(listCalls()).toBe(before + 1));
    expect(packReads()).toBe(2);
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(listCalls()).toBe(before + 1);
  });

  it.each([
    ["本次勾选删除，首次提交为保留", true, packView(5, "pending"), "保留源文件"],
    ["本次未勾选，首次提交为删除", false, { ...packView(5, "pending"), delete_source: true }, "删除源文件"],
  ])("同签名任务已存在时以首次提交的删除选项为准并警告（%s）", async (_label, deleteSource, created, plan) => {
    packCreationMock(created, () => [packView(5, "done")]);
    renderPage();
    await createPackFromDialog(deleteSource);
    const toast = await screen.findByText(/已存在同签名任务/);
    expect(toast.closest(".toast-warning")).not.toBeNull();
    expect(toast.textContent).toContain("将以首次提交的删除选项为准");
    expect(toast.textContent).toContain(`完成后${plan}`);
    expect(screen.queryByText("打包任务已创建")).toBeNull();
    expect(document.querySelector(".toast-success")).toBeNull();
  });

  it("离开文件页后创建响应与完成读取都不回调", async () => {
    let resolveCreate!: (value: unknown) => void;
    const creation = new Promise((resolve) => { resolveCreate = resolve; });
    const packReads = packCreationMock(creation, () => [packView(5, "done")]);
    const view = renderPage();
    await screen.findByText("a.txt");
    const before = listCalls();

    await createPackFromDialog();
    await waitFor(() =>
      expect(mockFetch.mock.calls.some(([url, init]) => url === "/api/v2/packs" && init?.method === "POST")).toBe(true),
    );
    view.unmount();
    resolveCreate(packView(5, "done"));
    await act(async () => { await Promise.resolve(); });

    expect(packReads()).toBe(1);
    expect(listCalls()).toBe(before);
  });

  it("浮层已打开时创建打包，浮层保持打开、不闪加载态且静默更新列表", async () => {
    let releaseRead!: (value: unknown) => void;
    let packReads = 0;
    mockFetch.mockReset();
    mockFetch.mockImplementation(async (url: string, init?: { method?: string }) => {
      if (url === "/api/v2/auth/me") return json(200, ME);
      if (url === "/api/v2/public/site-info") return json(200, { site_title: "Aria2Deck" });
      if (url === "/api/v2/packs/precompute") {
        return json(200, { items: [{ user_file_id: 1, accepted: true, display_name: "a.txt", size: 100, error: null }], total_size: 100, available_bytes: 1000 });
      }
      if (url === "/api/v2/packs" && init?.method === "POST") return json(201, packView(5, "pending"));
      if (url === "/api/v2/packs?limit=50") {
        packReads += 1;
        // 创建后的权威重读挂起：期间观察浮层是否被重挂载或闪出加载态。
        return packReads === 1
          ? json(200, { items: [] })
          : { status: 200, ok: true, json: () => new Promise((resolve) => { releaseRead = resolve; }) };
      }
      return json(200, filesEnvelope([fileItem(1, "a.txt")]));
    });
    renderPage();
    await screen.findByText("a.txt");
    fireEvent.click(screen.getByRole("button", { name: /打包记录/ }));
    const popover = await screen.findByRole("dialog", { name: "打包记录" });
    expect(await within(popover).findByText("还没有打包记录")).toBeInTheDocument();

    await createPackFromDialog();
    await waitFor(() => expect(packReads).toBe(2));
    expect(screen.getByRole("dialog", { name: "打包记录" })).toBe(popover);
    expect(screen.queryByText("正在读取打包记录...")).toBeNull();
    expect(within(popover).getByText("还没有打包记录")).toBeInTheDocument();

    await act(async () => {
      releaseRead({ items: [packView(5, "done")] });
      await Promise.resolve();
    });
    await waitFor(() => expect(popover.querySelector('.pack-record[data-pack-id="5"]')).not.toBeNull());
    expect(screen.getByRole("dialog", { name: "打包记录" })).toBe(popover);
    expect(screen.queryByText("正在读取打包记录...")).toBeNull();
  });
});

describe("FilesPage 打包弹窗选择快照 (F3)", () => {
  const otherPackView = (status: "packing" | "done") => ({
    id: 1, status, step: "compressing", step_progress: status === "done" ? 100 : 50, step_started_at_ms: null,
    created_at_ms: 1, updated_at_ms: status === "done" ? 2 : 1, finished_at_ms: status === "done" ? 2 : null,
    error_code: null, error_message: "", delete_source: false, output_name: "archive.zip",
    output: status === "done" ? { user_file_id: 9, display_name: "archive.zip", size: 100 } : null,
  });

  const precomputeCalls = () =>
    mockFetch.mock.calls.filter(([url, init]) => String(url) === "/api/v2/packs/precompute" && init?.method === "POST");
  const createPackCalls = () =>
    mockFetch.mock.calls.filter(([url, init]) => String(url) === "/api/v2/packs" && init?.method === "POST");
  const listCalls = () =>
    mockFetch.mock.calls.filter(([url]) => String(url).startsWith("/api/v2/files?")).length;

  function selectRootFiles(...names: string[]) {
    for (const name of names) {
      const rows = Array.from(document.querySelectorAll<HTMLElement>(".table-row"));
      const row = rows.find((item) => item.textContent?.includes(name));
      if (!row) throw new Error(`找不到文件行: ${name}`);
      fireEvent.click(within(row).getByLabelText("选择文件"));
    }
  }

  it("弹窗打开后另一个打包完成刷新列表，数量与预估、确认集合仍用打开时快照", async () => {
    jest.useFakeTimers();
    let packPolls = 0;
    mockFetch.mockReset();
    mockFetch.mockImplementation(async (url: string, init?: { method?: string }) => {
      if (url === "/api/v2/auth/me") return json(200, ME);
      if (url === "/api/v2/public/site-info") return json(200, { site_title: "Aria2Deck" });
      if (url === "/api/v2/packs/precompute") {
        return json(200, { items: [{ user_file_id: 1, accepted: true, display_name: "a.txt", size: 100, error: null }], total_size: 300, available_bytes: 1000 });
      }
      if (url === "/api/v2/packs" && init?.method === "POST") {
        return json(201, { id: 5, status: "pending", step: null, step_progress: 0, step_started_at_ms: null, created_at_ms: 1, updated_at_ms: 1, finished_at_ms: null, error_code: null, error_message: "", delete_source: false, output_name: "archive.zip", output: null });
      }
      if (url === "/api/v2/packs?limit=50") {
        packPolls += 1;
        return json(200, { items: [otherPackView(packPolls === 1 ? "packing" : "done")] });
      }
      return json(200, filesEnvelope([fileItem(1, "a.txt"), fileItem(2, "b.txt")]));
    });
    try {
      renderPage();
      await screen.findByText("a.txt");
      selectRootFiles("a.txt", "b.txt");
      fireEvent.click(within(bulkBar()).getByRole("button", { name: "打包" }));
      await screen.findByRole("dialog", { name: "创建打包任务" });
      await within(screen.getByRole("dialog", { name: "创建打包任务" })).findByText((_, el) => el?.textContent === "预估大小: 300.0 B");
      expect(JSON.parse(precomputeCalls()[0][1]!.body as string)).toEqual({ items: [1, 2] });

      // 另一个打包任务 packing → done：轮询触发文件页刷新并清空实时选择（缺陷链真实触发）。
      const before = listCalls();
      await act(async () => {
        jest.advanceTimersByTime(2000);
        await Promise.resolve();
      });
      await waitFor(() => expect(listCalls()).toBeGreaterThan(before));
      await waitFor(() => expect(document.querySelector(".bulk-bar")).toBeNull());

      // 实时选择已清空，但弹窗数量、预估与确认仍由打开时快照决定。
      const dialog = screen.getByRole("dialog", { name: "创建打包任务" });
      expect(within(dialog).getByText((_, el) => el?.textContent === "已选择 2 个文件")).toBeInTheDocument();
      expect(within(dialog).getByText((_, el) => el?.textContent === "预估大小: 300.0 B")).toBeInTheDocument();
      const confirm = within(dialog).getByRole("button", { name: "确认打包" });
      expect(confirm).toBeEnabled();
      fireEvent.click(confirm);
      await waitFor(() => expect(createPackCalls()).toHaveLength(1));
      const createBody = JSON.parse(createPackCalls()[0][1]!.body as string);
      expect(createBody).toEqual({ items: [1, 2], output_name: "", delete_source: false });
      expect(createBody.items).toEqual(JSON.parse(precomputeCalls()[0][1]!.body as string).items);
    } finally {
      jest.useRealTimers();
    }
  });

  it.each([
    ["b.txt", 2],
    ["c.txt", 3],
  ])("关闭弹窗改选 %s 后重开，数量、预估与确认全部只用新选择", async (name, id) => {
    setup((url, init) => {
      if (url === "/api/v2/packs/precompute") {
        return { items: [], total_size: 100, available_bytes: 1000 };
      }
      if (url === "/api/v2/packs" && init?.method === "POST") {
        return { id: 9, status: "pending", step: null, step_progress: 0, step_started_at_ms: null, created_at_ms: 1, updated_at_ms: 1, finished_at_ms: null, error_code: null, error_message: "", delete_source: false, output_name: "archive.zip", output: null };
      }
      return filesEnvelope([fileItem(1, "a.txt"), fileItem(2, "b.txt"), fileItem(3, "c.txt")]);
    });
    renderPage();
    await screen.findByText("a.txt");

    // 第一轮：选两个文件打开，预估用 [1, 2]，随后关闭弹窗。
    selectRootFiles("a.txt", "b.txt");
    fireEvent.click(within(bulkBar()).getByRole("button", { name: "打包" }));
    const firstDialog = await screen.findByRole("dialog", { name: "创建打包任务" });
    await within(firstDialog).findByText((_, el) => el?.textContent === "预估大小: 100.0 B");
    expect(JSON.parse(precomputeCalls()[0][1]!.body as string)).toEqual({ items: [1, 2] });
    fireEvent.click(within(firstDialog).getByRole("button", { name: "取消" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "创建打包任务" })).not.toBeInTheDocument());

    // 改选另一个文件重开：数量、预估与确认全部切换为新集合，不复用上一轮快照。
    selectRootFiles("a.txt", "b.txt", String(name));
    fireEvent.click(within(bulkBar()).getByRole("button", { name: "打包" }));
    const secondDialog = await screen.findByRole("dialog", { name: "创建打包任务" });
    await within(secondDialog).findByText((_, el) => el?.textContent === "预估大小: 100.0 B");
    expect(within(secondDialog).getByText((_, el) => el?.textContent === "已选择 1 个文件")).toBeInTheDocument();
    expect(precomputeCalls()).toHaveLength(2);
    expect(JSON.parse(precomputeCalls()[1][1]!.body as string)).toEqual({ items: [id] });
    fireEvent.click(within(secondDialog).getByRole("button", { name: "确认打包" }));
    await waitFor(() => expect(createPackCalls()).toHaveLength(1));
    const createBody = JSON.parse(createPackCalls()[0][1]!.body as string);
    expect(createBody).toEqual({ items: [id], output_name: "", delete_source: false });
    expect(createBody.items).toEqual(JSON.parse(precomputeCalls()[1][1]!.body as string).items);
  });
});

describe("FilesPage 导航竞态（prev 为 null 的回调）", () => {
  /** 进入子目录请求挂起，期间退出目录，再让请求返回：setBrowseContext 的 updater 收到 null。 */
  function hostileSetup(resolveMode: "ok" | "stale-ok" | "stale-error") {
    const pending: { resolve: (v: unknown) => void; reject: (e: unknown) => void }[] = [];
    mockFetch.mockReset();
    mockFetch.mockImplementation(async (url: string) => {
      if (url === "/api/v2/auth/me") return json(200, ME);
      // 打包任务卡常驻轮询：本节用例不覆盖打包卡，给空列表。
      if (String(url).startsWith("/api/v2/packs?")) return json(200, { items: [] });
      if (url === "/api/v2/public/site-info") return json(200, { site_title: "Aria2Deck" });
      if (url.startsWith("/api/v2/files?")) {
        return json(200, filesEnvelope([fileItem(2, "素材", { kind: "directory" })]));
      }
      if (url.includes("/entries")) {
        const path = new URL(String(url), "http://localhost").searchParams.get("path");
        if (path === "") {
          return json(200, entriesEnvelope([{ name: "子目录", path: "子目录", kind: "directory", size: 0 }]));
        }
        if (resolveMode === "ok") {
          return json(200, entriesEnvelope([{ name: "内层.txt", path: "子目录/内层.txt", kind: "file", size: 1 }]));
        }
        return new Promise((resolve, reject) => {
          pending.push({ resolve, reject });
        });
      }
      return json(200, {});
    });
    return pending;
  }

  it("子目录请求返回前已退出目录：上下文 updater 收到 null 保持为空", async () => {
    const pending = hostileSetup("stale-ok");
    renderPage();
    await screen.findByText("素材");
    fireEvent.click(screen.getByRole("button", { name: "浏览" }));
    await screen.findByText("子目录");
    fireEvent.click(screen.getByRole("button", { name: "子目录" }));
    await waitFor(() => expect(pending).toHaveLength(1));

    // 退出目录视图（browseContext 归 null 且请求作废）。
    fireEvent.click(screen.getByRole("button", { name: /根目录/ }));
    await act(async () => {
      pending[0].resolve(json(200, entriesEnvelope([{ name: "内层.txt", path: "子目录/内层.txt", kind: "file", size: 1 }])));
      await Promise.resolve();
    });
    expect(screen.queryByText("内层.txt")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "浏览" })).toBeInTheDocument();
  });

  it("过期请求抛错时既不覆盖内容也不提示", async () => {
    const pending = hostileSetup("stale-error");
    renderPage();
    await screen.findByText("素材");
    fireEvent.click(screen.getByRole("button", { name: "浏览" }));
    await screen.findByText("子目录");
    fireEvent.click(screen.getByRole("button", { name: "子目录" }));
    await waitFor(() => expect(pending).toHaveLength(1));
    fireEvent.click(screen.getByRole("button", { name: /根目录/ }));

    await act(async () => {
      pending[0].reject(new TypeError("连接中断"));
      await Promise.resolve();
    });
    expect(screen.queryByText(/打开文件夹失败/)).not.toBeInTheDocument();
    expect(screen.queryByText(/导航失败/)).not.toBeInTheDocument();
  });

  it("面包屑导航请求返回前已退出目录：上下文保持为空且不渲染内容", async () => {
    const pending: { resolve: (v: unknown) => void }[] = [];
    mockFetch.mockReset();
    mockFetch.mockImplementation(async (url: string) => {
      if (url === "/api/v2/auth/me") return json(200, ME);
      // 打包任务卡常驻轮询：本节用例不覆盖打包卡，给空列表。
      if (String(url).startsWith("/api/v2/packs?")) return json(200, { items: [] });
      if (url === "/api/v2/public/site-info") return json(200, { site_title: "Aria2Deck" });
      if (url.startsWith("/api/v2/files?")) {
        return json(200, filesEnvelope([fileItem(2, "素材", { kind: "directory" })]));
      }
      if (url.includes("/entries")) {
        const path = new URL(String(url), "http://localhost").searchParams.get("path");
        if (path === "") {
          return json(200, entriesEnvelope([{ name: "子目录", path: "子目录", kind: "directory", size: 0 }]));
        }
        if (path === "子目录") {
          return json(200, entriesEnvelope([{ name: "深层", path: "子目录/深层", kind: "directory", size: 0 }]));
        }
        // 面包屑回到「子目录」的请求挂起。
        return new Promise((resolve) => {
          pending.push({ resolve });
        });
      }
      return json(200, {});
    });
    renderPage();
    await screen.findByText("素材");
    fireEvent.click(screen.getByRole("button", { name: "浏览" }));
    await screen.findByText("子目录");
    fireEvent.click(screen.getByRole("button", { name: "子目录" }));
    await screen.findByText("深层");
    fireEvent.click(screen.getByRole("button", { name: "深层" }));
    await waitFor(() => expect(pending.length).toBeGreaterThan(0));

    fireEvent.click(screen.getByRole("button", { name: /根目录/ }));
    await act(async () => {
      pending.forEach((p) => p.resolve(json(200, entriesEnvelope([{ name: "迟到.txt", path: "x/迟到.txt", kind: "file", size: 1 }]))));
      await Promise.resolve();
    });
    expect(screen.queryByText("迟到.txt")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "浏览" })).toBeInTheDocument();
  });
});

describe("FilesPage 多选快捷键", () => {
  const desktopBoxes = () => screen.getAllByLabelText("选择文件") as HTMLInputElement[];
  const checkedStates = () => desktopBoxes().map((box) => box.checked);

  it("Shift+点击按当前顺序取闭区间并替换范围外选择", async () => {
    setup(() => filesEnvelope([fileItem(3, "c.txt"), fileItem(2, "b.txt"), fileItem(1, "a.txt")]));
    renderPage();
    await screen.findByText("a.txt");
    // 默认按 created_at desc，屏上顺序为 c, b, a。
    expect(checkedStates()).toEqual([false, false, false]);

    // 没有锚点时 Shift+点击只选中目标项。
    fireEvent.click(desktopBoxes()[2], { shiftKey: true });
    await waitFor(() => expect(bulkBar()).toHaveTextContent("已选 1 项"));
    expect(checkedStates()).toEqual([false, false, true]);

    // 取消选择后重新用普通点击建立锚点：先选 c，再选 a，锚点落在 a。
    fireEvent.click(within(bulkBar()).getByRole("button", { name: "取消选择" }));
    await waitFor(() => expect(document.querySelector(".bulk-bar")).toBeNull());

    fireEvent.click(desktopBoxes()[0]);
    fireEvent.click(desktopBoxes()[2]);
    await waitFor(() => expect(bulkBar()).toHaveTextContent("已选 2 项"));

    // 从锚点 a 向上 Shift 到 b：只剩 b、a，范围外的 c 被替换。
    fireEvent.click(desktopBoxes()[1], { shiftKey: true });
    await waitFor(() => expect(bulkBar()).toHaveTextContent("已选 2 项"));
    expect(bulkBar()).toHaveTextContent("300.0 B");
    expect(checkedStates()).toEqual([false, true, true]);

    // 同一锚点反向 Shift 到 c：选中全部三项。
    fireEvent.click(desktopBoxes()[0], { shiftKey: true });
    await waitFor(() => expect(bulkBar()).toHaveTextContent("已选 3 项"));
    expect(bulkBar()).toHaveTextContent("600.0 B");
    expect(checkedStates()).toEqual([true, true, true]);
  });

  it("排序改变后 Shift+点击按屏幕上的新顺序计算范围", async () => {
    setup((url) => filesEnvelope(url.includes("sort=name&order=asc")
      ? [fileItem(2, "a.txt"), fileItem(4, "b.txt"), fileItem(3, "c.txt"), fileItem(1, "d.txt")]
      : [fileItem(4, "b.txt"), fileItem(3, "c.txt"), fileItem(2, "a.txt"), fileItem(1, "d.txt")]));
    renderPage();
    await screen.findByText("d.txt");
    fireEvent.click(screen.getByRole("button", { name: /名称/ }));
    await waitFor(() => expect(document.querySelector(".file-row .file-name")).toHaveTextContent("a.txt"));

    // 名称升序：a(2), b(4), c(3), d(1)；只按屏幕下标取范围。
    fireEvent.click(desktopBoxes()[0]);
    fireEvent.click(desktopBoxes()[2], { shiftKey: true });
    await waitFor(() => expect(bulkBar()).toHaveTextContent("已选 3 项"));
    expect(checkedStates()).toEqual([true, true, true, false]);
  });

  it("Shift+方向键沿列表扩缩范围并移动焦点，首尾不越界也不滚动", async () => {
    setup(() => filesEnvelope([fileItem(1, "a.txt"), fileItem(2, "b.txt"), fileItem(3, "c.txt")]));
    renderPage();
    await screen.findByText("a.txt");
    desktopBoxes()[0].focus();

    // 无锚点时以当前项为锚点，向下扩到第 2 行。
    expect(fireEvent.keyDown(desktopBoxes()[0], { key: "ArrowDown", shiftKey: true })).toBe(false);
    await waitFor(() => expect(checkedStates()).toEqual([true, true, false]));
    expect(document.activeElement).toBe(desktopBoxes()[1]);

    fireEvent.keyDown(desktopBoxes()[1], { key: "ArrowDown", shiftKey: true });
    await waitFor(() => expect(checkedStates()).toEqual([true, true, true]));
    expect(document.activeElement).toBe(desktopBoxes()[2]);

    // 反向缩小：第 3 行回到第 2 行，再回到第 1 行。
    fireEvent.keyDown(desktopBoxes()[2], { key: "ArrowUp", shiftKey: true });
    await waitFor(() => expect(checkedStates()).toEqual([true, true, false]));
    expect(document.activeElement).toBe(desktopBoxes()[1]);

    fireEvent.keyDown(desktopBoxes()[1], { key: "ArrowUp", shiftKey: true });
    await waitFor(() => expect(checkedStates()).toEqual([true, false, false]));
    expect(document.activeElement).toBe(desktopBoxes()[0]);

    // 首尾边界：拦截默认行为（不滚动），但不移动焦点、不改选择。
    expect(fireEvent.keyDown(desktopBoxes()[0], { key: "ArrowUp", shiftKey: true })).toBe(false);
    expect(checkedStates()).toEqual([true, false, false]);
    expect(document.activeElement).toBe(desktopBoxes()[0]);

    fireEvent.click(within(bulkBar()).getByRole("button", { name: "取消选择" }));
    desktopBoxes()[2].focus();
    expect(fireEvent.keyDown(desktopBoxes()[2], { key: "ArrowDown", shiftKey: true })).toBe(false);
    expect(checkedStates()).toEqual([false, false, false]);
    expect(document.activeElement).toBe(desktopBoxes()[2]);

    // 未按 Shift 的方向键不拦截。
    expect(fireEvent.keyDown(desktopBoxes()[2], { key: "ArrowUp" })).toBe(true);

    // 表头全选没有 data-select-index，不参与方向键扩缩。
    const selectAllBox = screen.getByLabelText("全选") as HTMLInputElement;
    selectAllBox.focus();
    fireEvent.keyDown(selectAllBox, { key: "ArrowDown", shiftKey: true });
    expect(checkedStates()).toEqual([false, false, false]);

    // 非方向键的 Shift 操作不改选择。
    desktopBoxes()[0].focus();
    fireEvent.keyDown(desktopBoxes()[0], { key: "A", shiftKey: true });
    expect(checkedStates()).toEqual([false, false, false]);
  });

  it("Ctrl/Cmd+A 全选当前可见项且幂等，Escape 清空并隐藏批量条", async () => {
    setup(() => filesEnvelope([fileItem(1, "a.txt"), fileItem(2, "b.txt")]));
    renderPage();
    await screen.findByText("a.txt");
    desktopBoxes()[0].focus();

    expect(fireEvent.keyDown(desktopBoxes()[0], { key: "a", ctrlKey: true })).toBe(false);
    await waitFor(() => expect(bulkBar()).toHaveTextContent("已选 2 项"));
    expect(checkedStates()).toEqual([true, true]);

    fireEvent.keyDown(desktopBoxes()[1], { key: "a", metaKey: true });
    await waitFor(() => expect(bulkBar()).toHaveTextContent("已选 2 项"));
    expect(checkedStates()).toEqual([true, true]);

    fireEvent.keyDown(desktopBoxes()[0], { key: "Escape" });
    await waitFor(() => expect(screen.queryByText(/已选 /)).not.toBeInTheDocument());
    expect(document.querySelector(".bulk-bar")).toBeNull();
    expect(checkedStates()).toEqual([false, false]);
  });

  it("搜索框与重命名输入框内不触发列表快捷键", async () => {
    setup(() => filesEnvelope([fileItem(1, "a.txt"), fileItem(2, "b.txt")]));
    renderPage();
    await screen.findByText("a.txt");

    const search = screen.getByLabelText("搜索文件") as HTMLInputElement;
    fireEvent.keyDown(search, { key: "a", ctrlKey: true });
    fireEvent.keyDown(search, { key: "Escape" });
    fireEvent.keyDown(search, { key: "ArrowDown", shiftKey: true });
    expect(document.querySelector(".bulk-bar")).toBeNull();

    fireEvent.click(desktopBoxes()[0]);
    await waitFor(() => expect(bulkBar()).toHaveTextContent("已选 1 项"));

    fireEvent.click(screen.getAllByRole("button", { name: "重命名" })[0]);
    const renameInput = screen.getByLabelText("重命名文件") as HTMLInputElement;
    expect(document.activeElement).toBe(renameInput);

    fireEvent.keyDown(renameInput, { key: "a", ctrlKey: true });
    fireEvent.keyDown(renameInput, { key: "ArrowDown", shiftKey: true });
    expect(bulkBar()).toHaveTextContent("已选 1 项");
    expect(checkedStates()).toEqual([true, false]);

    // Escape 仍只用于取消重命名，不改选择。
    fireEvent.keyDown(renameInput, { key: "Escape" });
    await waitFor(() => expect(screen.queryByLabelText("重命名文件")).not.toBeInTheDocument());
    expect(bulkBar()).toHaveTextContent("已选 1 项");
  });

  it("搜索弹窗关闭不清空列表选择", async () => {
    setup((url) => {
      if (url.includes("search=")) return { hits: [], truncated: false };
      return filesEnvelope([fileItem(1, "a.txt")]);
    });
    renderPage();
    await screen.findByText("a.txt");
    fireEvent.click(desktopBoxes()[0]);
    await waitFor(() => expect(bulkBar()).toHaveTextContent("已选 1 项"));

    const search = screen.getByLabelText("搜索文件");
    fireEvent.change(search, { target: { value: "abc" } });
    fireEvent.keyDown(search, { key: "Enter" });
    const dialog = await screen.findByRole("dialog", { name: "搜索结果" });
    fireEvent(dialog, new Event("cancel", { cancelable: true }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "搜索结果" })).not.toBeInTheDocument());

    expect(bulkBar()).toHaveTextContent("已选 1 项");
    expect(checkedStates()).toEqual([true]);
  });

  it("文件夹与嵌套文件夹使用完整相对路径，范围只覆盖当前目录", async () => {
    setup((url) => {
      if (url.startsWith("/api/v2/files?")) {
        return filesEnvelope([fileItem(9, "素材", { kind: "directory" })]);
      }
      if (url.includes("/entries")) {
        const path = new URL(String(url), "http://localhost").searchParams.get("path");
        if (path === "") {
          // 后端默认顺序：目录优先、名称升序（页面不再客户端重排，直接用返回顺序）。
          return entriesEnvelope([
            { name: "子目录", path: "子目录", kind: "directory", size: 0 },
            { name: "a.png", path: "a.png", kind: "file", size: 100 },
            { name: "b.png", path: "b.png", kind: "file", size: 200 },
          ]);
        }
        return entriesEnvelope([{ name: "内层.png", path: `${path}/内层.png`, kind: "file", size: 300 }]);
      }
      return {};
    });
    renderPage();
    await screen.findByText("素材");
    fireEvent.click(screen.getByRole("button", { name: "浏览" }));
    await screen.findByText("a.png");

    // 目录优先、名称升序：子目录, a.png, b.png。
    fireEvent.click(desktopBoxes()[1]);
    fireEvent.click(desktopBoxes()[2], { shiftKey: true });
    await waitFor(() => expect(bulkBar()).toHaveTextContent("已选 2 项"));
    expect(bulkBar()).toHaveTextContent("300.0 B");
    expect(checkedStates()).toEqual([false, true, true]);

    fireEvent.click(screen.getByRole("button", { name: "子目录" }));
    await screen.findByText("内层.png");
    expect(document.querySelector(".bulk-bar")).toBeNull();

    desktopBoxes()[0].focus();
    fireEvent.keyDown(desktopBoxes()[0], { key: "a", ctrlKey: true });
    await waitFor(() => expect(bulkBar()).toHaveTextContent("已选 1 项"));
    expect(bulkBar()).toHaveTextContent("300.0 B");
  });

  it("翻页后旧选择与旧锚点都失效", async () => {
    setup((url) => {
      if (url.startsWith("/api/v2/files?")) {
        const page = Number(new URL(String(url), "http://localhost").searchParams.get("page") ?? "1");
        return page === 1
          ? filesEnvelope([fileItem(1, "a.txt"), fileItem(2, "b.txt")], 12)
          : filesEnvelope([fileItem(3, "c.txt"), fileItem(4, "d.txt")], 12);
      }
      return {};
    });
    renderPage();
    await screen.findByText("a.txt");
    fireEvent.click(desktopBoxes()[0]);
    await waitFor(() => expect(bulkBar()).toHaveTextContent("已选 1 项"));

    fireEvent.click(screen.getByRole("button", { name: "下一页" }));
    await screen.findByText("c.txt");
    expect(document.querySelector(".bulk-bar")).toBeNull();

    // 第 2 页没有有效锚点：Shift+点击只选中目标项。
    fireEvent.click(desktopBoxes()[1], { shiftKey: true });
    await waitFor(() => expect(bulkBar()).toHaveTextContent("已选 1 项"));
    expect(checkedStates()).toEqual([false, true]);
  });

  it("移动卡片布局下 Shift+点击与 Escape 同样生效", async () => {
    const originalWidth = window.innerWidth;
    Object.defineProperty(window, "innerWidth", { value: 500, configurable: true });
    window.dispatchEvent(new Event("resize"));
    try {
      setup(() => filesEnvelope([fileItem(1, "a.txt"), fileItem(2, "b.txt")]));
      renderPage();
      await screen.findByText("a.txt");
      const mobileBoxes = () => screen.getAllByLabelText(/^选择 /) as HTMLInputElement[];
      expect(document.querySelectorAll(".mobile-file-card")).toHaveLength(2);

      fireEvent.click(mobileBoxes()[1]);
      fireEvent.click(mobileBoxes()[0], { shiftKey: true });
      await waitFor(() => expect(bulkBar()).toHaveTextContent("已选 2 项"));

      mobileBoxes()[0].focus();
      fireEvent.keyDown(mobileBoxes()[0], { key: "Escape" });
      await waitFor(() => expect(document.querySelector(".bulk-bar")).toBeNull());
    } finally {
      act(() => {
        Object.defineProperty(window, "innerWidth", { value: originalWidth, configurable: true });
        window.dispatchEvent(new Event("resize"));
      });
    }
  });

  it("取消全选后 Shift+点击只选中目标项", async () => {
    setup(() => filesEnvelope([fileItem(1, "a.txt"), fileItem(2, "b.txt"), fileItem(3, "c.txt")]));
    renderPage();
    await screen.findByText("a.txt");

    // 普通点击建立锚点，再走表头全选 / 取消全选。
    fireEvent.click(desktopBoxes()[1]);
    fireEvent.click(screen.getByLabelText("全选"));
    await waitFor(() => expect(bulkBar()).toHaveTextContent("已选 3 项"));
    fireEvent.click(screen.getByLabelText("全选"));
    await waitFor(() => expect(document.querySelector(".bulk-bar")).toBeNull());

    fireEvent.click(desktopBoxes()[2], { shiftKey: true });
    await waitFor(() => expect(bulkBar()).toHaveTextContent("已选 1 项"));
    expect(checkedStates()).toEqual([false, false, true]);
  });

  it("搜索定位进入目录会清空根选择与锚点", async () => {
    setup((url) => {
      if (url.includes("search=")) {
        return {
          hits: [{ user_file_id: 7, display_name: "目标文件夹", path: "素材/内层.txt", kind: "file", size: 10 }],
          truncated: false,
        };
      }
      if (url.startsWith("/api/v2/files?")) {
        return filesEnvelope([fileItem(1, "a.txt"), fileItem(2, "b.txt")]);
      }
      if (url.includes("/entries")) {
        return entriesEnvelope([{ name: "内层.txt", path: "内层.txt", kind: "file", size: 10 }]);
      }
      return {};
    });
    renderPage();
    await screen.findByText("a.txt");
    fireEvent.click(desktopBoxes()[0]);
    await waitFor(() => expect(bulkBar()).toHaveTextContent("已选 1 项"));

    const search = screen.getByLabelText("搜索文件");
    fireEvent.change(search, { target: { value: "内层" } });
    fireEvent.keyDown(search, { key: "Enter" });
    await screen.findByRole("dialog", { name: "搜索结果" });
    fireEvent.click(await screen.findByRole("button", { name: "定位" }));
    await waitFor(() => expect(document.querySelector(".path-breadcrumb")?.textContent).toContain("目标文件夹"));

    // 进入目录时已清空根选择，目录视图没有批量条。
    expect(document.querySelector(".bulk-bar")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: /根目录/ }));
    await screen.findByText("a.txt");
    expect(checkedStates()).toEqual([false, false]);
    expect(document.querySelector(".bulk-bar")).toBeNull();

    // 旧锚点不复活：Shift+点击只选目标项。
    fireEvent.click(desktopBoxes()[1], { shiftKey: true });
    await waitFor(() => expect(bulkBar()).toHaveTextContent("已选 1 项"));
    expect(checkedStates()).toEqual([false, true]);
  });
});

it("只把当前页选中的普通文件提交为一个分享组", async () => {
  setup((url) => {
    if (url === "/api/v2/shares") return json(201, { code: "group-link", has_password: false });
    if (url.includes("page=2")) return filesEnvelope([fileItem(11, "d.txt"), fileItem(12, "e.txt")], 12, 2);
    return filesEnvelope([fileItem(1, "a.txt"), fileItem(2, "b.txt"), fileItem(3, "folder", { kind: "directory" })], 12);
  });
  renderPage();
  await screen.findByText("a.txt");
  fireEvent.click(within(document.querySelector<HTMLElement>('[data-file-id="1"]')!).getByRole("checkbox"));
  expect(screen.queryByRole("button", { name: "创建分享" })).not.toBeInTheDocument();
  fireEvent.click(within(document.querySelector<HTMLElement>('[data-file-id="3"]')!).getByRole("checkbox"));
  const shareButton = screen.getByRole("button", { name: "创建分享" });
  expect(shareButton).toBeDisabled();
  expect(shareButton).toHaveAttribute("title", "多文件分享只支持普通文件");
  expect(screen.queryByText("多文件分享只支持普通文件")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "下一页" }));
  await screen.findByText("e.txt");
  fireEvent.click(within(document.querySelector<HTMLElement>('[data-file-id="12"]')!).getByRole("checkbox"));
  fireEvent.click(within(document.querySelector<HTMLElement>('[data-file-id="11"]')!).getByRole("checkbox"));
  expect(screen.getByRole("button", { name: "创建分享" })).not.toHaveAttribute("title");
  fireEvent.click(screen.getByRole("button", { name: "创建分享" }));
  const dialog = screen.getByRole("dialog", { name: "创建分享" });
  expect(within(dialog).queryByLabelText("下载次数限制")).not.toBeInTheDocument();
  fireEvent.click(within(dialog).getByRole("button", { name: "创建分享" }));
  expect(await screen.findByRole("textbox", { name: "分享链接" })).toHaveValue(`${window.location.origin}/s/group-link`);
  const requests = mockFetch.mock.calls.filter(([url]) => url === "/api/v2/shares");
  expect(requests).toHaveLength(1);
  expect(JSON.parse(requests[0][1].body)).toEqual({
    user_file_ids: [11, 12], expires_in_seconds: 604800, max_downloads: null, password: null,
  });
});

describe("FilesPage 目录排序（F4）", () => {
  const entriesCalls = () =>
    mockFetch.mock.calls.map(([url]) => String(url)).filter((url) => url.includes("/entries"));
  const rootListCalls = () =>
    mockFetch.mock.calls.map(([url]) => String(url)).filter((url) => url.startsWith("/api/v2/files?"));
  const lastEntriesUrl = () => entriesCalls()[entriesCalls().length - 1];

  it("目录请求始终携带 sort/order，时间选项映射 modified_at_ms，切换排序不发根列表请求", async () => {
    const entryNameBySort: Record<string, string> = {
      "name|asc": "名称序.txt",
      "size|desc": "大小序.txt",
      "modified_at_ms|desc": "时间序.txt",
    };
    setup((url) => {
      if (url.startsWith("/api/v2/files?")) {
        return filesEnvelope([fileItem(2, "素材", { kind: "directory" })]);
      }
      if (url.includes("/entries")) {
        const params = new URL(String(url), "http://localhost").searchParams;
        const key = `${params.get("sort")}|${params.get("order")}`;
        return entriesEnvelope([{ name: entryNameBySort[key] ?? "未知.txt", path: "x.txt", kind: "file", size: 1 }]);
      }
      return {};
    });
    renderPage();
    await screen.findByText("素材");
    const rootCallsBeforeBrowse = rootListCalls().length;

    fireEvent.click(screen.getByRole("button", { name: "浏览" }));
    await screen.findByText("名称序.txt");
    // 进入目录发第 1 页请求，显式携带默认 name/asc。
    expect(lastEntriesUrl()).toContain("sort=name");
    expect(lastEntriesUrl()).toContain("order=asc");
    expect(lastEntriesUrl()).toContain("page=1");

    fireEvent.change(screen.getByLabelText("排序方式"), { target: { value: "size-desc" } });
    await screen.findByText("大小序.txt");
    expect(lastEntriesUrl()).toContain("sort=size");
    expect(lastEntriesUrl()).toContain("order=desc");
    expect(lastEntriesUrl()).toContain("page=1");

    fireEvent.change(screen.getByLabelText("排序方式"), { target: { value: "created_at-desc" } });
    await screen.findByText("时间序.txt");
    expect(lastEntriesUrl()).toContain("sort=modified_at_ms");
    expect(lastEntriesUrl()).toContain("order=desc");
    // 目录内切换排序全程不重查根列表，控件显示的是目录排序。
    expect(rootListCalls().length).toBe(rootCallsBeforeBrowse);
    expect(screen.getByLabelText("排序方式")).toHaveValue("created_at-desc");
  });

  it("目录翻页后切换排序回到第 1 页", async () => {
    setup((url) => {
      if (url.startsWith("/api/v2/files?")) {
        return filesEnvelope([fileItem(2, "素材", { kind: "directory" })]);
      }
      if (url.includes("/entries")) {
        const params = new URL(String(url), "http://localhost").searchParams;
        const page = params.get("page") ?? "1";
        const sort = params.get("sort") ?? "name";
        return entriesEnvelope([{ name: `第${page}页-${sort}.txt`, path: "x.txt", kind: "file", size: 1 }], 400);
      }
      return {};
    });
    renderPage();
    await screen.findByText("素材");
    fireEvent.click(screen.getByRole("button", { name: "浏览" }));
    await screen.findByText("第1页-name.txt");
    fireEvent.click(screen.getByRole("button", { name: "下一页" }));
    await screen.findByText("第2页-name.txt");

    fireEvent.change(screen.getByLabelText("排序方式"), { target: { value: "size-desc" } });
    await screen.findByText("第1页-size.txt");
    expect(lastEntriesUrl()).toContain("page=1");
    expect(lastEntriesUrl()).toContain("sort=size");
    expect(screen.queryByText("第2页-name.txt")).not.toBeInTheDocument();
  });

  it("从根第 3 页带筛选进目录改排序：根列表零请求，返回按原第 3 页原排序筛选重读 1 次", async () => {
    setup((url) => {
      if (url.startsWith("/api/v2/files?")) {
        const params = new URL(String(url), "http://localhost").searchParams;
        const page = Number(params.get("page") ?? "1");
        const items = page === 3
          ? [fileItem(2, "素材", { kind: "directory" })]
          : [fileItem(30 + page, `根第${page}页.txt`)];
        return filesEnvelope(items, 25, page);
      }
      if (url.includes("/entries")) {
        return entriesEnvelope([{ name: "目录项.txt", path: "目录项.txt", kind: "file", size: 1 }], 400);
      }
      return {};
    });
    renderPage();
    await screen.findByText("根第1页.txt");
    // 根列表切到名称升序，并加一个「类型 ≠ zip」筛选，再翻到第 3 页。
    fireEvent.change(screen.getByLabelText("排序方式"), { target: { value: "name-asc" } });
    await screen.findByText("根第1页.txt");
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "筛选" }));
    await user.click(screen.getByRole("button", { name: "＋ 添加条件" }));
    await user.click(screen.getByRole("button", { name: "条件 1 规则" }));
    await user.click(screen.getByRole("option", { name: "≠" }));
    await user.click(screen.getByRole("button", { name: "条件 1 指标" }));
    await user.click(screen.getByRole("option", { name: "zip" }));
    await screen.findByText("筛选结果共 25 项");

    fireEvent.click(screen.getByRole("button", { name: "下一页" }));
    await screen.findByText("根第2页.txt");
    fireEvent.click(screen.getByRole("button", { name: "下一页" }));
    await screen.findByText("素材");

    const rootCallsBeforeBrowse = rootListCalls().length;
    fireEvent.click(screen.getByRole("button", { name: "浏览" }));
    await screen.findByText("目录项.txt");
    // 目录内翻页再改排序：只发目录请求，根列表请求数不变。
    fireEvent.click(screen.getByRole("button", { name: "下一页" }));
    await screen.findByText("共 400 项");
    fireEvent.change(screen.getByLabelText("排序方式"), { target: { value: "size-desc" } });
    await waitFor(() => expect(entriesCalls().length).toBeGreaterThan(2));
    expect(rootListCalls().length).toBe(rootCallsBeforeBrowse);

    fireEvent.click(screen.getByRole("button", { name: /根目录/ }));
    // 返回根目录：恰好重读 1 次，按原第 3 页、原排序与原筛选。
    await waitFor(() => expect(rootListCalls().length).toBe(rootCallsBeforeBrowse + 1));
    const reread = rootListCalls()[rootListCalls().length - 1];
    expect(reread).toContain("page=3");
    expect(reread).toContain("sort=name");
    expect(reread).toContain("order=asc");
    expect(reread).toContain("type_ne=zip");
    await screen.findByText("素材");
    expect(screen.getByLabelText("排序方式")).toHaveValue("name-asc");
    expect(screen.getByRole("button", { name: "3" })).toHaveClass("primary");
  });
});

describe("FilesPage G5.2 面包屑目录总数", () => {
  it("G5.2 含 350 项的目录第一页显示 200 条时，面包屑与分页都显示 350", async () => {
    const items = Array.from({ length: 200 }, (_unused, index) => ({
      name: `素材第${index + 1}页.txt`,
      path: `素材第${index + 1}页.txt`,
      kind: "file",
      size: 1,
    }));
    setup((url) => {
      if (url.startsWith("/api/v2/files?")) {
        return filesEnvelope([fileItem(1, "素材", { kind: "directory" })]);
      }
      if (url.includes("/entries")) {
        return entriesEnvelope(items, 350);
      }
      return {};
    });
    renderPage();
    await screen.findByText("素材");
    fireEvent.click(screen.getByRole("button", { name: "浏览" }));
    await screen.findByText("素材第1页.txt");
    // 面包屑与分页区使用同一总数。
    const crumb = document.querySelector(".path-breadcrumb") as HTMLElement;
    expect(crumb.textContent).toContain("(350 项)");
    expect(document.querySelector(".pagination-total")?.textContent).toContain("共 350 项");
  });
});

describe("FilesPage G5.4/G5.6 目录异步提交", () => {
  it("G5.4 目录定位请求途中关闭搜索弹窗后，不再写入视图、选择或错误状态", async () => {
    const pendingEntries: { resolve: (value: unknown) => void }[] = [];
    setup((url) => {
      if (url.includes("search=")) {
        return {
          hits: [{ user_file_id: 7, display_name: "素材", path: "素材/a.txt", kind: "file", size: 10 }],
          truncated: false,
        };
      }
      if (url.startsWith("/api/v2/files?")) return filesEnvelope([fileItem(8, "占位.txt")]);
      if (url.includes("/entries")) {
        return new Promise((resolve) => {
          pendingEntries.push({ resolve });
        });
      }
      return {};
    });
    renderPage();
    await screen.findByText("占位.txt");
    fireEvent.change(screen.getByLabelText("搜索文件"), { target: { value: "素材" } });
    fireEvent.click(screen.getByRole("button", { name: "查询" }));
    await screen.findByText("搜索 “素材”");
    fireEvent.click(await screen.findByRole("button", { name: "定位" }));
    await waitFor(() => expect(pendingEntries).toHaveLength(1));

    // 定位请求仍在途时按 Esc 关闭搜索弹窗：触发器失效，迟到的响应不得提交任何状态。
    fireEvent(screen.getByRole("dialog", { name: "搜索结果" }), new Event("cancel", { cancelable: true }));
    await waitFor(() =>
      expect(screen.queryByRole("dialog", { name: "搜索结果" })).not.toBeInTheDocument(),
    );
    pendingEntries[0].resolve(entriesEnvelope([{ name: "a.txt", path: "a.txt", kind: "file", size: 10 }]));
    await act(async () => {
      await Promise.resolve();
    });

    // 视图未跳转：面包屑仍只有根目录，没有定位高亮、没有定位失败提示。
    const crumb = document.querySelector(".path-breadcrumb") as HTMLElement;
    expect(crumb.textContent).toContain("根目录");
    expect(crumb.textContent).not.toContain("素材");
    expect(document.querySelector(".file-locate-highlight")).toBeNull();
    expect(screen.queryByText(/定位失败/)).not.toBeInTheDocument();
    expect(document.querySelector(".bulk-bar")).toBeNull();
  });

  it("G5.4 目录定位请求失败且搜索弹窗已关闭时，不再弹定位失败提示", async () => {
    const pendingEntries: { reject: (reason: Error) => void }[] = [];
    setup((url) => {
      if (url.includes("search=")) {
        return {
          hits: [{ user_file_id: 7, display_name: "素材", path: "素材/a.txt", kind: "file", size: 10 }],
          truncated: false,
        };
      }
      if (url.startsWith("/api/v2/files?")) return filesEnvelope([fileItem(8, "占位.txt")]);
      if (url.includes("/entries")) {
        return new Promise((_resolve, reject) => {
          pendingEntries.push({ reject });
        });
      }
      return {};
    });
    renderPage();
    await screen.findByText("占位.txt");
    fireEvent.change(screen.getByLabelText("搜索文件"), { target: { value: "素材" } });
    fireEvent.click(screen.getByRole("button", { name: "查询" }));
    await screen.findByText("搜索 “素材”");
    fireEvent.click(await screen.findByRole("button", { name: "定位" }));
    await waitFor(() => expect(pendingEntries).toHaveLength(1));

    fireEvent(screen.getByRole("dialog", { name: "搜索结果" }), new Event("cancel", { cancelable: true }));
    await waitFor(() =>
      expect(screen.queryByRole("dialog", { name: "搜索结果" })).not.toBeInTheDocument(),
    );
    // 触发器已失效：请求失败也不得再弹「定位失败」提示。
    pendingEntries[0].reject(new Error("读取目录失败"));
    await act(async () => {
      await Promise.resolve();
    });
    expect(screen.queryByText(/定位失败/)).not.toBeInTheDocument();
    const crumb = document.querySelector(".path-breadcrumb") as HTMLElement;
    expect(crumb.textContent).toContain("根目录");
    expect(crumb.textContent).not.toContain("素材");
  });

  it("G5.6 目录翻页失败时保留当前页内容与全部选择", async () => {
    setup((url) => {
      if (url.startsWith("/api/v2/files?")) {
        return filesEnvelope([fileItem(1, "素材", { kind: "directory" })]);
      }
      if (url.includes("/entries")) {
        const page = Number(new URL(String(url), "http://localhost").searchParams.get("page") ?? "1");
        if (page === 2) {
          return json(500, { error: { code: "internal", message: "无法读取目录" } });
        }
        return entriesEnvelope(
          [
            { name: "素材第1页.txt", path: "素材第1页.txt", kind: "file", size: 1 },
            { name: "素材第1页b.txt", path: "素材第1页b.txt", kind: "file", size: 1 },
          ],
          400,
        );
      }
      return {};
    });
    renderPage();
    await screen.findByText("素材");
    fireEvent.click(screen.getByRole("button", { name: "浏览" }));
    await screen.findByText("素材第1页.txt");
    fireEvent.click(screen.getByLabelText("全选"));
    expect(bulkBar()).toHaveTextContent("已选 2 项");

    fireEvent.click(screen.getByRole("button", { name: "2" }));
    expect(await screen.findByText("翻页失败: 无法读取目录")).toBeInTheDocument();
    // 旧页行与选择全部保留。
    expect(screen.getByText("素材第1页.txt")).toBeInTheDocument();
    expect(screen.getByText("素材第1页b.txt")).toBeInTheDocument();
    expect(bulkBar()).toHaveTextContent("已选 2 项");
    expect(screen.getByRole("button", { name: "1" })).toHaveClass("primary");
  });

  it("G5.6 目录翻页成功且非空结果后才清空选择", async () => {
    setup((url) => {
      if (url.startsWith("/api/v2/files?")) {
        return filesEnvelope([fileItem(1, "素材", { kind: "directory" })]);
      }
      if (url.includes("/entries")) {
        const page = Number(new URL(String(url), "http://localhost").searchParams.get("page") ?? "1");
        return entriesEnvelope(
          [{ name: `素材第${page}页.txt`, path: `素材第${page}页.txt`, kind: "file", size: 1 }],
          400,
        );
      }
      return {};
    });
    renderPage();
    await screen.findByText("素材");
    fireEvent.click(screen.getByRole("button", { name: "浏览" }));
    await screen.findByText("素材第1页.txt");
    fireEvent.click(screen.getByLabelText("全选"));
    expect(bulkBar()).toHaveTextContent("已选 1 项");

    fireEvent.click(screen.getByRole("button", { name: "2" }));
    await screen.findByText("素材第2页.txt");
    // 成功且非空：旧选择清空，批量条消失。
    expect(document.querySelector(".bulk-bar")).toBeNull();
  });
});
