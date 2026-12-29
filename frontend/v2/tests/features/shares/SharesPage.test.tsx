import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { AppProviders } from "@/app/providers";
import { SharesPage } from "@/features/shares/SharesPage";
import type { ShareItemResponse, UserResponse } from "@/shared/api/types";
import * as toastContext from "@/shared/components/toast-context";

const mockFetch = jest.fn();
global.fetch = mockFetch as unknown as typeof fetch;

const ME: UserResponse = {
  status: "active",
  id: 1,
  username: "admin",
  is_admin: true,
  quota_bytes: 1,
  is_initial_password: false,
  pending_delete: false,
  used_bytes: 0,
  reserved_bytes: 0,
  available_bytes: 1,
};

const SITE_INFO = {
  site_title: "Aria2Deck",
  ws_reconnect_max_delay_seconds: 30,
  ws_reconnect_jitter_seconds: 1,
  ws_reconnect_factor: 2,
};

function share(id: number, overrides: Partial<ShareItemResponse> = {}): ShareItemResponse {
  return {
    id,
    code: `code-${id}`,
    file_name: `share-file-${id}.zip`,
    file_size: 1024,
    file_kind: "file",
    status: "active",
    expires_at_ms: null,
    max_downloads: 10,
    download_count: 2,
    created_at_ms: 1700000000000,
    has_password: false,
    ...overrides,
  };
}

function json(status: number, body: unknown): unknown {
  return { status, ok: status >= 200 && status < 300, json: () => Promise.resolve(body) };
}

function list(items: ShareItemResponse[], total = items.length): unknown {
  return { items, total, page: 1, page_size: 100 };
}

function batchResponse(
  entries: Array<[number, boolean, string | null]>,
): unknown {
  const results = entries.map(([shareId, ok, message]) => ({
    share_id: shareId,
    ok,
    already_revoked: false,
    error: message === null ? null : { code: "bad_request", message },
  }));
  return {
    results,
    accepted_count: results.filter((r) => r.ok).length,
    rejected_count: results.filter((r) => !r.ok).length,
  };
}

function setup(
  handler: (url: string, init?: { method?: string; body?: string }) => unknown,
  me: UserResponse = ME,
) {
  mockFetch.mockReset();
  window.localStorage.clear();
  mockFetch.mockImplementation(async (url: string, init?: { method?: string; body?: string }) => {
    if (url === "/api/v2/auth/me") return json(200, me);
    if (url === "/api/v2/public/site-info") return json(200, SITE_INFO);
    const result = handler(url, init);
    // handler 已构造完整 response 时直接透传，不被二次包装。
    if (
      typeof result === "object" &&
      result !== null &&
      typeof (result as { json?: unknown }).json === "function"
    ) {
      return result;
    }
    return json(200, result);
  });
  return render(
    <MemoryRouter initialEntries={["/shares"]}>
      <AppProviders>
        <SharesPage />
      </AppProviders>
    </MemoryRouter>,
  );
}

function listCalls(): Array<[string, { method?: string; body?: string } | undefined]> {
  return mockFetch.mock.calls.filter(([url]) => String(url).startsWith("/api/v2/shares?"));
}

/** 单条失效先走危险确认：点卡片「失效」后在确认框里再点「确定失效」。 */
async function confirmRevoke() {
  const dialog = await screen.findByRole("dialog", { name: "失效分享" });
  fireEvent.click(within(dialog).getByRole("button", { name: "确定失效" }));
}

let originalShowModal: HTMLDialogElement["showModal"] | undefined;
let originalClose: HTMLDialogElement["close"] | undefined;

beforeEach(() => {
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

describe("SharesPage（V1 分享管理页）", () => {
  it("按 V1 DOM 渲染卡片并聚合全部分页", async () => {
    setup((url) => {
      const page = Number(new URL(String(url), "http://localhost").searchParams.get("page"));
      if (page === 1) return list([share(1), share(2)], 3);
      return list([share(3)], 3);
    });
    // C21：第 1 页未收满 total 时继续顺序读第 2 页。
    expect(await screen.findByText("share-file-3.zip")).toBeInTheDocument();
    expect(screen.getByText("share-file-1.zip")).toBeInTheDocument();
    const card = screen.getByText("share-file-1.zip").closest(".share-card-item");
    expect(card).not.toBeNull();
    expect(card!.querySelector(".share-code")?.textContent).toBe("code-1");
    expect(card!.textContent).toContain("下载 2 / 10 次");
    expect(card!.textContent).toContain("活跃");
    expect(card!.textContent).toContain("创建于");
    const calls = listCalls();
    expect(calls).toHaveLength(2);
    expect(String(calls[0][0])).toContain("page=1&page_size=100");
    expect(String(calls[1][0])).toContain("page=2&page_size=100");
  });

  it("按 V1 id 降序展示（V2 分页为升序，功能边界翻转）", async () => {
    setup(() => list([share(1), share(2), share(3)]));
    await screen.findByText("share-file-1.zip");
    const names = Array.from(document.querySelectorAll(".share-card-title")).map((el) =>
      el.textContent?.trim(),
    );
    expect(names).toEqual(["share-file-3.zip", "share-file-2.zip", "share-file-1.zip"]);
  });

  it("空页提前终止聚合，不静默截断已收数据", async () => {
    setup((url) => {
      const page = Number(new URL(String(url), "http://localhost").searchParams.get("page"));
      if (page === 1) return list([share(1)], 5); // total 夸大，但第 2 页为空即停。
      return list([], 5);
    });
    expect(await screen.findByText("share-file-1.zip")).toBeInTheDocument();
    expect(listCalls()).toHaveLength(2);
  });

  it("active 叠加本地过期时间或下载次数后显示已过期", async () => {
    setup(() =>
      list([
        share(1, { expires_at_ms: 1600000000000 }), // 已到期
        share(2, { download_count: 10, max_downloads: 10 }), // 次数达标
      ]),
    );
    expect(await screen.findByText("share-file-1.zip")).toBeInTheDocument();
    const card1 = screen.getByText("share-file-1.zip").closest(".share-card-item");
    const card2 = screen.getByText("share-file-2.zip").closest(".share-card-item");
    expect(card1!.textContent).toContain("已过期");
    expect(card2!.textContent).toContain("已过期");
    // 非 active 不显示「失效」按钮。
    expect(card1!.querySelector("button[title='失效']")).toBeNull();
    expect(card2!.querySelector("button[title='失效']")).toBeNull();
  });

  it("C14：V2 新增状态集中映射到 V1 既有失效/过期展示", async () => {
    setup(() =>
      list([
        share(1, { status: "exhausted" }), // 下载次数用尽：V1 归「已过期」
        share(2, { status: "unavailable" }), // 文件待删除：V1 只能表达为「已失效」
        share(3, { status: "revoked" }),
      ]),
    );
    expect(await screen.findByText("share-file-1.zip")).toBeInTheDocument();
    const card = (id: number) =>
      screen.getByText(`share-file-${id}.zip`).closest(".share-card-item")!;
    expect(card(1).textContent).toContain("已过期");
    expect(card(2).textContent).toContain("已失效");
    expect(card(3).textContent).toContain("已失效");
    for (const id of [1, 2, 3]) {
      expect(card(id).querySelector("button[title='失效']")).toBeNull();
      expect(card(id).querySelector("button[title='删除']")).not.toBeNull();
    }

    // 筛选按 V1 口径：exhausted 落在「已过期」
    fireEvent.click(screen.getByRole("tab", { name: /^已过期/ }));
    expect(screen.getByText("share-file-1.zip")).toBeInTheDocument();
    expect(screen.queryByText("share-file-2.zip")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("tab", { name: /^已失效/ }));
    expect(screen.getByText("share-file-2.zip")).toBeInTheDocument();
    expect(screen.getByText("share-file-3.zip")).toBeInTheDocument();
    expect(screen.queryByText("share-file-1.zip")).not.toBeInTheDocument();
  });

  it("普通非管理员所有者看到领取次数耗尽，归入已失效筛选，主动撤销仍为已失效", async () => {
    const exhaustedItem = {
      ...share(1, { status: "revoked" }),
      revoke_reason: "password_attempts_exhausted",
    };
    setup(
      () => list([exhaustedItem, share(2, { status: "revoked" }), share(3)]),
      { ...ME, id: 2, username: "user", is_admin: false },
    );
    expect(await screen.findByText("share-file-1.zip")).toBeInTheDocument();
    const card = (id: number) =>
      screen.getByText(`share-file-${id}.zip`).closest(".share-card-item")!;
    expect(card(1).textContent).toContain("领取次数耗尽");
    expect(card(1).textContent).not.toContain("已失效");
    expect(card(2).textContent).toContain("已失效");
    expect(card(2).textContent).not.toContain("领取次数耗尽");
    expect(card(3).textContent).toContain("活跃");
    expect(screen.getByRole("tab", { name: "已失效 2" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("tab", { name: /^已失效/ }));
    expect(screen.getByText("share-file-1.zip")).toBeInTheDocument();
    expect(screen.getByText("share-file-2.zip")).toBeInTheDocument();
    expect(screen.queryByText("share-file-3.zip")).not.toBeInTheDocument();
    expect(document.body.textContent).not.toContain("阈值");
  });

  it("有密码分享显示锁定图标提示", async () => {
    setup(() => list([share(1, { has_password: true })]));
    expect(await screen.findByTitle("有密码")).toBeInTheDocument();
  });

  it("空列表显示 V1 空状态", async () => {
    setup(() => list([]));
    expect(await screen.findByText("暂无分享记录")).toBeInTheDocument();
    expect(screen.getByText("你创建的文件分享链接将显示在这里")).toBeInTheDocument();
  });

  it("加载失败提示「加载分享记录失败」", async () => {
    mockFetch.mockReset();
    mockFetch.mockImplementation(async (url: string) => {
      if (url === "/api/v2/auth/me") return json(200, ME);
      if (url === "/api/v2/public/site-info") return json(200, SITE_INFO);
      return json(500, { error: { code: "internal", message: "后端错误" } });
    });
    render(
      <MemoryRouter initialEntries={["/shares"]}>
        <AppProviders>
          <SharesPage />
        </AppProviders>
      </MemoryRouter>,
    );
    expect(await screen.findByText("加载分享记录失败")).toBeInTheDocument();
  });

  it("丢弃过期的聚合响应", async () => {
    let listCallCount = 0;
    let releaseSecond: (value: unknown) => void = () => undefined;
    const secondCall = new Promise((resolve) => {
      releaseSecond = resolve;
    });
    mockFetch.mockReset();
    mockFetch.mockImplementation(async (url: string, init?: { method?: string }) => {
      if (url === "/api/v2/auth/me") return json(200, ME);
      if (url === "/api/v2/public/site-info") return json(200, SITE_INFO);
      if (init?.method === "POST" && url === "/api/v2/shares/revoke") {
        return json(200, batchResponse([[1, true, null]]));
      }
      if (init?.method === "DELETE" && url === "/api/v2/shares/all") {
        return json(200, { revoked_count: 1 });
      }
      if (String(url).startsWith("/api/v2/shares?")) {
        listCallCount += 1;
        if (listCallCount === 2) return secondCall as never;
        if (listCallCount === 1) return json(200, list([share(1)]));
        return json(200, list([share(9)]));
      }
      return json(200, {});
    });
    render(
      <MemoryRouter initialEntries={["/shares"]}>
        <AppProviders>
          <SharesPage />
        </AppProviders>
      </MemoryRouter>,
    );
    await screen.findByText("share-file-1.zip");
    // 失效成功后触发第 2 次聚合（悬而未决），再用一键失效触发第 3 次并落地新数据。
    fireEvent.click(screen.getByRole("button", { name: "失效" }));
    await confirmRevoke();
    await waitFor(() => expect(listCallCount).toBe(2));
    fireEvent.click(screen.getByRole("button", { name: "一键失效全部" }));
    await screen.findByRole("dialog", { name: "一键失效全部" });
    fireEvent.click(screen.getAllByRole("button", { name: "确定失效" }).at(-1)!);
    expect(await screen.findByText("share-file-9.zip")).toBeInTheDocument();
    // 迟到的第 2 次响应不得覆盖更新的数据。
    releaseSecond(json(200, list([share(42)])));
    await waitFor(() => expect(screen.queryByText("share-file-42.zip")).not.toBeInTheDocument());
    expect(screen.getByText("share-file-9.zip")).toBeInTheDocument();
  });

  it("本地搜索按文件名与提取码过滤，不发新请求", async () => {
    setup(() => list([share(1), share(2, { code: "bbb222" })]));
    await screen.findByText("share-file-1.zip");
    const callsBefore = listCalls().length;
    fireEvent.change(screen.getByLabelText("搜索分享"), { target: { value: "bbb222" } });
    await waitFor(() => {
      expect(screen.queryByText("share-file-1.zip")).not.toBeInTheDocument();
    });
    expect(screen.getByText("share-file-2.zip")).toBeInTheDocument();
    expect(listCalls()).toHaveLength(callsBefore);
  });

  it("状态筛选在本地过滤", async () => {
    setup(() =>
      list([share(1), share(2, { status: "expired", expires_at_ms: 1600000000000 })]),
    );
    await screen.findByText("share-file-1.zip");
    fireEvent.click(screen.getByRole("tab", { name: /^已过期/ }));
    await waitFor(() => {
      expect(screen.queryByText("share-file-1.zip")).not.toBeInTheDocument();
    });
    expect(screen.getByText("share-file-2.zip")).toBeInTheDocument();
    expect(listCalls()).toHaveLength(1); // 本地筛选，不重新请求。
  });

  it("单个删除走 V1 确认框，取消保留、确认删除", async () => {
    setup((url, init) => {
      if (init?.method === "DELETE" && url === "/api/v2/shares") {
        return batchResponse([[1, true, null]]);
      }
      return list([share(1)]);
    });
    await screen.findByText("share-file-1.zip");
    fireEvent.click(screen.getAllByRole("button", { name: "删除" })[0]);
    const dialog = await screen.findByRole("dialog", { name: "删除分享" });
    expect(dialog.textContent).toContain("确定要删除这条分享记录吗？");
    fireEvent.click(screen.getByRole("button", { name: "取消" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();

    fireEvent.click(screen.getAllByRole("button", { name: "删除" })[0]);
    await screen.findByRole("dialog", { name: "删除分享" });
    fireEvent.click(screen.getAllByRole("button", { name: "删除" }).at(-1)!);
    await waitFor(() => {
      const call = mockFetch.mock.calls.find(
        ([url, i]) => url === "/api/v2/shares" && i?.method === "DELETE",
      );
      expect(JSON.parse(call![1]!.body as string)).toEqual({ share_ids: [1] });
    });
    expect(await screen.findByText("分享已删除")).toBeInTheDocument();
  });

  it("F09 单条失效先弹危险确认，确认后只发一次请求", async () => {
    let revokeCalls = 0;
    setup((url, init) => {
      if (init?.method === "POST" && url === "/api/v2/shares/revoke") {
        revokeCalls += 1;
        return batchResponse([[1, true, null]]);
      }
      return list([share(1)]);
    });
    await screen.findByText("share-file-1.zip");
    fireEvent.click(screen.getByRole("button", { name: "失效" }));
    const dialog = await screen.findByRole("dialog", { name: "失效分享" });
    expect(dialog.textContent).toContain("确定要让这条分享链接失效吗？此操作不可恢复。");
    expect(revokeCalls).toBe(0);

    fireEvent.click(within(dialog).getByRole("button", { name: "确定失效" }));
    expect(await screen.findByText("分享已失效")).toBeInTheDocument();
    expect(revokeCalls).toBe(1);
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "失效分享" })).not.toBeInTheDocument());
  });

  it("F09 单条失效确认被驳回时不发请求", async () => {
    setup(() => list([share(1)]));
    await screen.findByText("share-file-1.zip");
    fireEvent.click(screen.getByRole("button", { name: "失效" }));
    const dialog = await screen.findByRole("dialog", { name: "失效分享" });
    fireEvent.click(within(dialog).getByRole("button", { name: "取消" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(
      mockFetch.mock.calls.some(([, init]) => (init as { method?: string } | undefined)?.method === "POST"),
    ).toBe(false);
    expect(screen.getByRole("button", { name: "失效" })).toBeInTheDocument();
  });

  it("单个删除逐项失败按 V1 反馈", async () => {
    setup((url, init) => {
      if (init?.method === "DELETE" && url === "/api/v2/shares") {
        return batchResponse([[1, false, "不存在"]]);
      }
      return list([share(1)]);
    });
    await screen.findByText("share-file-1.zip");
    fireEvent.click(screen.getAllByRole("button", { name: "删除" })[0]);
    await screen.findByRole("dialog", { name: "删除分享" });
    fireEvent.click(screen.getAllByRole("button", { name: "删除" }).at(-1)!);
    expect(await screen.findByText("删除失败：不存在")).toBeInTheDocument();
  });

  it("单个失效成功重载，逐项失败反馈操作失败", async () => {
    setup((url, init) => {
      if (init?.method === "POST" && url === "/api/v2/shares/revoke") {
        return batchResponse([[1, true, null]]);
      }
      return list([share(1)]);
    });
    await screen.findByText("share-file-1.zip");
    fireEvent.click(screen.getByRole("button", { name: "失效" }));
    await confirmRevoke();
    await waitFor(() => {
      const call = mockFetch.mock.calls.find(
        ([url, i]) => url === "/api/v2/shares/revoke" && i?.method === "POST",
      );
      expect(JSON.parse(call![1]!.body as string)).toEqual({ share_ids: [1] });
    });
    expect(await screen.findByText("分享已失效")).toBeInTheDocument();
    expect(listCalls().length).toBeGreaterThanOrEqual(2); // 失效后重新聚合。

    mockFetch.mockImplementation(async (url: string, init?: { method?: string }) => {
      if (url === "/api/v2/auth/me") return json(200, ME);
      if (url === "/api/v2/public/site-info") return json(200, SITE_INFO);
      if (init?.method === "POST" && url === "/api/v2/shares/revoke") {
        return json(200, {
          results: [{ share_id: 1, ok: false, already_revoked: true, error: null }],
          accepted_count: 0,
          rejected_count: 1,
        });
      }
      return json(200, list([share(1)]));
    });
    fireEvent.click(screen.getByRole("button", { name: "失效" }));
    await confirmRevoke();
    expect(await screen.findByText("操作失败：未知错误")).toBeInTheDocument();
  });

  it("一键失效全部使用 V1 确认文案并成功", async () => {
    setup((url, init) => {
      if (init?.method === "DELETE" && url === "/api/v2/shares/all") {
        return { revoked_count: 2 };
      }
      return list([share(1), share(2)]);
    });
    await screen.findByText("share-file-1.zip");
    fireEvent.click(screen.getByRole("button", { name: "一键失效全部" }));
    const dialog = await screen.findByRole("dialog", { name: "一键失效全部" });
    expect(dialog.textContent).toContain("确定要让所有活跃的分享链接失效吗？此操作不可恢复。");
    fireEvent.click(screen.getByRole("button", { name: "取消" }));
    expect(mockFetch.mock.calls.find(([, i]) => i?.method === "DELETE")).toBeUndefined();

    fireEvent.click(screen.getByRole("button", { name: "一键失效全部" }));
    await screen.findByRole("dialog", { name: "一键失效全部" });
    fireEvent.click(screen.getAllByRole("button", { name: "确定失效" }).at(-1)!);
    await waitFor(() => {
      const call = mockFetch.mock.calls.find(([, i]) => i?.method === "DELETE");
      expect(call![0]).toBe("/api/v2/shares/all");
    });
    expect(await screen.findByText("已让所有分享失效")).toBeInTheDocument();
  });

  it("批量删除成功与部分失败分别按 V1 文案反馈", async () => {
    setup((url, init) => {
      if (init?.method === "DELETE" && url === "/api/v2/shares") {
        return batchResponse([
          [1, true, null],
          [2, false, "不存在"],
        ]);
      }
      return list([share(1), share(2)]);
    });
    await screen.findByText("share-file-1.zip");
    fireEvent.click(screen.getByLabelText("选择全部分享"));
    fireEvent.click(screen.getByRole("button", { name: "删除选中" }));
    const dialog = await screen.findByRole("dialog", { name: "删除分享" });
    expect(dialog.textContent).toContain("确定要删除选中的 2 条分享记录吗？");
    fireEvent.click(screen.getAllByRole("button", { name: "删除" }).at(-1)!);
    expect(
      await screen.findByText("已删除 1 条分享记录，1 条删除失败"),
    ).toBeInTheDocument();
  });

  it("批量删除全部成功提示已删除数量", async () => {
    setup((url, init) => {
      if (init?.method === "DELETE" && url === "/api/v2/shares") {
        return batchResponse([
          [1, true, null],
          [2, true, null],
        ]);
      }
      return list([share(1), share(2)]);
    });
    await screen.findByText("share-file-1.zip");
    fireEvent.click(screen.getByLabelText("选择分享 share-file-1.zip"));
    fireEvent.click(screen.getByLabelText("选择分享 share-file-2.zip"));
    fireEvent.click(screen.getByRole("button", { name: "删除选中" }));
    await screen.findByRole("dialog", { name: "删除分享" });
    fireEvent.click(screen.getAllByRole("button", { name: "删除" }).at(-1)!);
    expect(await screen.findByText("已删除 2 条分享记录")).toBeInTheDocument();
  });

  it("筛选下全选只选中可见记录，批量态隐藏筛选且取消后可切回全部", async () => {
    setup(() => list([share(1), share(2), share(3, { status: "revoked" })]));
    await screen.findByText("share-file-1.zip");
    fireEvent.click(screen.getByRole("tab", { name: /^活跃/ }));
    fireEvent.click(screen.getByLabelText("选择全部分享"));
    expect(document.querySelector(".bulk-count")?.textContent).toBe("已选 2 个分享");
    expect(screen.getByLabelText("选择分享 share-file-1.zip")).toBeChecked();
    expect(screen.getByLabelText("选择分享 share-file-2.zip")).toBeChecked();
    expect(document.querySelector(".toolbar-default")).toHaveAttribute("hidden");

    fireEvent.click(screen.getByRole("button", { name: "取消全选" }));
    fireEvent.click(screen.getByRole("tab", { name: /^全部/ }));
    expect(screen.getByLabelText("选择分享 share-file-3.zip")).not.toBeChecked();

    fireEvent.click(screen.getByLabelText("选择全部分享"));
    expect(document.querySelector(".bulk-count")?.textContent).toBe("已选 3 个分享");
    fireEvent.click(screen.getByRole("button", { name: "取消全选" }));
    expect(screen.getByLabelText("选择分享 share-file-1.zip")).not.toBeChecked();
  });

  it("D20 选中记录消失后重载清空选择，默认工具栏恢复且不再出现删除选中", async () => {
    setup((url, init) => {
      if (init?.method === "DELETE" && url === "/api/v2/shares/all") {
        return { revoked_count: 1 };
      }
      return list([share(1)]);
    });
    await screen.findByText("share-file-1.zip");
    fireEvent.click(screen.getByLabelText("选择全部分享"));
    expect(document.querySelector(".bulk-count")?.textContent).toBe("已选 1 个分享");
    // 一键失效后重新聚合返回空列表：选择随重载清空，与历史页重载行为一致。
    mockFetch.mockImplementation(async (url: string, init?: { method?: string }) => {
      if (url === "/api/v2/auth/me") return json(200, ME);
      if (url === "/api/v2/public/site-info") return json(200, SITE_INFO);
      if (init?.method === "DELETE" && url === "/api/v2/shares/all") {
        return json(200, { revoked_count: 1 });
      }
      return json(200, list([]));
    });
    fireEvent.click(screen.getByRole("button", { name: "一键失效全部" }));
    await screen.findByRole("dialog", { name: "一键失效全部" });
    fireEvent.click(screen.getAllByRole("button", { name: "确定失效" }).at(-1)!);
    expect(await screen.findByText("暂无分享记录")).toBeInTheDocument();
    expect(document.querySelector(".toolbar-bulk")).toHaveAttribute("hidden");
    expect(document.querySelector(".toolbar-default")).not.toHaveAttribute("hidden");
    expect(screen.queryByRole("button", { name: "删除选中" })).not.toBeInTheDocument();
  });

  it("D20 单行删除后重载清空其余选择，默认工具栏恢复", async () => {
    let deleted = false;
    setup((url, init) => {
      if (init?.method === "DELETE" && url === "/api/v2/shares") {
        deleted = true;
        return batchResponse([[1, true, null]]);
      }
      return list(deleted ? [share(2)] : [share(1), share(2)]);
    });
    await screen.findByText("share-file-1.zip");
    fireEvent.click(screen.getByLabelText("选择分享 share-file-1.zip"));
    expect(document.querySelector(".bulk-count")?.textContent).toBe("已选 1 个分享");

    const firstRow = screen.getByText("share-file-2.zip").closest(".share-card-item") as HTMLElement;
    fireEvent.click(within(screen.getByText("share-file-1.zip").closest(".share-card-item") as HTMLElement)
      .getByRole("button", { name: "删除" }));
    await screen.findByRole("dialog", { name: "删除分享" });
    fireEvent.click(screen.getAllByRole("button", { name: "删除" }).at(-1)!);
    expect(await screen.findByText("分享已删除")).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByText("share-file-1.zip")).not.toBeInTheDocument());

    expect(document.querySelector(".toolbar-bulk")).toHaveAttribute("hidden");
    expect(document.querySelector(".toolbar-default")).not.toHaveAttribute("hidden");
    expect(screen.queryByRole("button", { name: "删除选中" })).not.toBeInTheDocument();
    expect(within(firstRow).getByRole("checkbox")).not.toBeChecked();
  });

  it("D20 active 筛选下选中两条再撤销一条，重载后批量删除不包含已撤销 ID", async () => {
    let revoked = false;
    setup((url, init) => {
      if (init?.method === "POST" && url === "/api/v2/shares/revoke") {
        revoked = true;
        return batchResponse([[2, true, null]]);
      }
      if (init?.method === "DELETE" && url === "/api/v2/shares") {
        return batchResponse([[1, true, null]]);
      }
      return list([
        share(1),
        share(2, revoked ? { status: "revoked" } : {}),
      ]);
    });
    await screen.findByText("share-file-1.zip");
    fireEvent.click(screen.getByRole("tab", { name: /^活跃/ }));
    fireEvent.click(screen.getByLabelText("选择全部分享"));
    expect(document.querySelector(".bulk-count")?.textContent).toBe("已选 2 个分享");

    // 撤销 share-2 后重载：它在活跃筛选下不可见，选择整体清空。
    const secondRow = screen.getByText("share-file-2.zip").closest(".share-card-item") as HTMLElement;
    fireEvent.click(within(secondRow).getByRole("button", { name: "失效" }));
    await confirmRevoke();
    expect(await screen.findByText("分享已失效")).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByText("share-file-2.zip")).not.toBeInTheDocument());
    expect(document.querySelector(".toolbar-bulk")).toHaveAttribute("hidden");
    expect(screen.queryByRole("button", { name: "删除选中" })).not.toBeInTheDocument();

    // 重新选择当前可见的 share-1 再批量删除：请求体只含它。
    fireEvent.click(screen.getByLabelText("选择分享 share-file-1.zip"));
    fireEvent.click(screen.getByRole("button", { name: "删除选中" }));
    await screen.findByRole("dialog", { name: "删除分享" });
    fireEvent.click(screen.getAllByRole("button", { name: "删除" }).at(-1)!);
    await waitFor(() => {
      const call = mockFetch.mock.calls.find(
        ([url, i]) => url === "/api/v2/shares" && i?.method === "DELETE",
      );
      expect(JSON.parse(call![1]!.body as string)).toEqual({ share_ids: [1] });
    });
  });

  it("复制链接：无密码为纯链接，有密码走 V2 安全格式", async () => {
    const writeText = jest.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    setup(() => list([share(1), share(2, { has_password: true, code: "pw9" })]));
    const card1 = (await screen.findByText("share-file-1.zip")).closest(".share-card-item") as HTMLElement;
    fireEvent.click(within(card1).getByRole("button", { name: "复制链接" }));
    await waitFor(() =>
      expect(writeText).toHaveBeenCalledWith(`${window.location.origin}/s/code-1`),
    );
    // G5.13：卡片主体按钮的辅助技术名称与实际复制行为一致。
    const mainButton = screen.getByRole("button", { name: "复制分享链接 share-file-2.zip" });
    expect(screen.queryByRole("button", { name: "打开分享 share-file-2.zip" })).toBeNull();
    fireEvent.click(mainButton);
    await waitFor(() =>
      expect(writeText).toHaveBeenLastCalledWith(
        `${window.location.origin}/s/pw9\n密码：（请向分享者索取）`,
      ),
    );
    expect(await screen.findAllByText("链接已复制")).not.toHaveLength(0);
  });

  it("剪贴板失败提示复制失败", async () => {
    const writeText = jest.fn().mockRejectedValue(new Error("denied"));
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    setup(() => list([share(1)]));
    await screen.findByText("share-file-1.zip");
    fireEvent.click(screen.getByRole("button", { name: "复制链接" }));
    expect(await screen.findByText("复制失败")).toBeInTheDocument();
  });

  it("一键失效整请求失败提示中文错误", async () => {
    setup((url, init) => {
      if (init?.method === "DELETE" && url === "/api/v2/shares/all") {
        return json(500, { error: { code: "internal", message: "后端错误" } });
      }
      return list([share(1)]);
    });
    await screen.findByText("share-file-1.zip");
    fireEvent.click(screen.getByRole("button", { name: "一键失效全部" }));
    await screen.findByRole("dialog", { name: "一键失效全部" });
    fireEvent.click(screen.getAllByRole("button", { name: "确定失效" }).at(-1)!);
    expect(await screen.findByText("操作失败：后端错误")).toBeInTheDocument();
  });

  it("批量删除整请求失败提示部分删除失败", async () => {
    setup((url, init) => {
      if (init?.method === "DELETE" && url === "/api/v2/shares") {
        return json(500, { error: { code: "internal", message: "后端错误" } });
      }
      return list([share(1)]);
    });
    await screen.findByText("share-file-1.zip");
    fireEvent.click(screen.getByLabelText("选择全部分享"));
    fireEvent.click(screen.getByRole("button", { name: "删除选中" }));
    await screen.findByRole("dialog", { name: "删除分享" });
    fireEvent.click(screen.getAllByRole("button", { name: "删除" }).at(-1)!);
    expect(await screen.findByText("部分删除失败：后端错误")).toBeInTheDocument();
  });

  it("页面头部与工具栏按 V1 呈现", async () => {
    setup(() => list([share(1)]));
    await screen.findByText("share-file-1.zip");
    expect(screen.getByRole("heading", { name: "分享管理" })).toBeInTheDocument();
    expect(screen.getByText("管理你的文件分享链接")).toBeInTheDocument();
    expect(screen.getByRole("tablist", { name: "分享筛选" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "一键失效全部" })).toBeInTheDocument();
    expect(screen.getByLabelText("搜索分享")).toHaveAttribute("placeholder", "搜索文件或提取码");
    expect(screen.getByText("文件与提取码")).toBeInTheDocument();
    expect(screen.getByLabelText("选择全部分享")).toBeInTheDocument();
  });

  it("分段使用全量真实状态数量，搜索筛选与批量切换保持节点身份", async () => {
    setup(() => list([
      share(1),
      share(2, { status: "expired" }),
      share(3, { status: "revoked" }),
      share(4, { expires_at_ms: 1600000000000 }),
    ]));
    await screen.findByText("share-file-1.zip");

    expect(screen.getByRole("tab", { name: "全部 4" })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "活跃 1" })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "已过期 2" })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "已失效 1" })).toBeInTheDocument();
    const header = document.querySelector(".page-header");
    const section = document.querySelector("section[aria-label='分享列表']");
    const listRoot = document.querySelector(".share-card-item")?.parentElement;
    const indicator = document.querySelector(".segment-indicator");
    const before = listCalls().length;

    fireEvent.change(screen.getByLabelText("搜索分享"), { target: { value: "code-3" } });
    expect(screen.queryByText("share-file-1.zip")).not.toBeInTheDocument();
    expect(screen.getByText("share-file-3.zip")).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "全部 4" })).toBeInTheDocument();
    expect(listCalls()).toHaveLength(before);

    fireEvent.change(screen.getByLabelText("搜索分享"), { target: { value: "" } });
    fireEvent.click(screen.getByRole("tab", { name: "已过期 2" }));
    expect(screen.getByText("share-file-2.zip")).toBeInTheDocument();
    expect(screen.getByText("share-file-4.zip")).toBeInTheDocument();
    expect(screen.queryByText("share-file-3.zip")).not.toBeInTheDocument();
    expect(document.querySelector(".page-header")).toBe(header);
    expect(document.querySelector("section[aria-label='分享列表']")).toBe(section);
    expect(document.querySelector(".share-card-item")?.parentElement).toBe(listRoot);

    fireEvent.click(screen.getByLabelText("选择全部分享"));
    expect(document.querySelector(".bulk-count")?.textContent).toBe("已选 2 个分享");
    expect(document.querySelector(".toolbar-default")).toHaveAttribute("hidden");
    expect(document.querySelector(".toolbar-bulk")).not.toHaveAttribute("hidden");
    expect(document.querySelector(".segment-indicator")).toBe(indicator);
    fireEvent.click(screen.getByRole("button", { name: "取消全选" }));
    expect(document.querySelector(".toolbar-default")).not.toHaveAttribute("hidden");
    expect(document.querySelector(".toolbar-bulk")).toHaveAttribute("hidden");
  });
});

describe("SharesPage 操作失败与展示边界", () => {
  it("单个失效整请求失败提示操作失败", async () => {
    setup((url, init) => {
      if (init?.method === "POST" && url === "/api/v2/shares/revoke") {
        return json(500, { error: { code: "internal", message: "后端错误" } });
      }
      return list([share(1)]);
    });
    await screen.findByText("share-file-1.zip");
    fireEvent.click(screen.getByRole("button", { name: "失效" }));
    await confirmRevoke();
    expect(await screen.findByText("操作失败：后端错误")).toBeInTheDocument();
  });

  it("单个删除整请求失败提示删除失败", async () => {
    setup((url, init) => {
      if (init?.method === "DELETE" && url === "/api/v2/shares") {
        return json(500, { error: { code: "internal", message: "后端错误" } });
      }
      return list([share(1)]);
    });
    await screen.findByText("share-file-1.zip");
    fireEvent.click(screen.getAllByRole("button", { name: "删除" })[0]);
    await screen.findByRole("dialog", { name: "删除分享" });
    fireEvent.click(screen.getAllByRole("button", { name: "删除" }).at(-1)!);
    expect(await screen.findByText("删除失败：后端错误")).toBeInTheDocument();
  });

  it("max_downloads 为 0 时只显示下载次数不显示上限", async () => {
    setup(() => list([share(1, { max_downloads: 0 })]));
    expect(await screen.findByText("share-file-1.zip")).toBeInTheDocument();
    const card = screen.getByText("share-file-1.zip").closest(".share-card-item");
    expect(card!.textContent).toContain("下载 2 次");
    expect(card!.textContent).not.toContain("/ 0");
  });

  it("点两次复选框可取消单条选中", async () => {
    setup(() => list([share(1)]));
    await screen.findByText("share-file-1.zip");
    fireEvent.click(screen.getByLabelText("选择分享 share-file-1.zip"));
    expect(document.querySelector(".bulk-count")?.textContent).toBe("已选 1 个分享");
    fireEvent.click(screen.getByLabelText("选择分享 share-file-1.zip"));
    expect(document.querySelector(".bulk-count")?.textContent).not.toBe("已选 1 个分享");
  });

  it("批量删除进行中工具栏按钮置灰禁用", async () => {
    let releaseDelete: (value: unknown) => void = () => undefined;
    const pendingDelete = new Promise((resolve) => {
      releaseDelete = resolve;
    });
    mockFetch.mockReset();
    mockFetch.mockImplementation(async (url: string, init?: { method?: string }) => {
      if (url === "/api/v2/auth/me") return json(200, ME);
      if (url === "/api/v2/public/site-info") return json(200, SITE_INFO);
      if (init?.method === "DELETE" && url === "/api/v2/shares") return pendingDelete as never;
      return json(200, list([share(1)]));
    });
    render(
      <MemoryRouter initialEntries={["/shares"]}>
        <AppProviders>
          <SharesPage />
        </AppProviders>
      </MemoryRouter>,
    );
    await screen.findByText("share-file-1.zip");
    fireEvent.click(screen.getByLabelText("选择全部分享"));
    fireEvent.click(screen.getByRole("button", { name: "删除选中" }));
    await screen.findByRole("dialog", { name: "删除分享" });
    fireEvent.click(screen.getAllByRole("button", { name: "删除" }).at(-1)!);

    const deleteSelected = screen.getByRole("button", { name: "删除选中" });
    const revokeAll = screen.getByRole("button", { name: "一键失效全部" });
    await waitFor(() => expect(deleteSelected).toBeDisabled());
    expect(deleteSelected.className).toContain("opacity-60");
    expect(revokeAll).toBeDisabled();
    expect(revokeAll.className).toContain("opacity-60");

    releaseDelete(json(200, batchResponse([[1, true, null]])));
    await waitFor(() => expect(revokeAll).not.toBeDisabled());
  });
});

describe("SharesPage 逐项结果与竞态守卫", () => {
  it("单个失效逐项失败带错误文案", async () => {
    setup((url, init) => {
      if (init?.method === "POST" && url === "/api/v2/shares/revoke") {
        return batchResponse([[1, false, "分享不存在"]]);
      }
      return list([share(1)]);
    });
    await screen.findByText("share-file-1.zip");
    fireEvent.click(screen.getByRole("button", { name: "失效" }));
    await confirmRevoke();
    expect(await screen.findByText("操作失败：分享不存在")).toBeInTheDocument();
  });

  it("单个删除逐项失败且无错误文案时回退未知错误", async () => {
    setup((url, init) => {
      if (init?.method === "DELETE" && url === "/api/v2/shares") {
        return {
          results: [{ share_id: 1, ok: false, already_revoked: false, error: null }],
          accepted_count: 0,
          rejected_count: 1,
        };
      }
      return list([share(1)]);
    });
    await screen.findByText("share-file-1.zip");
    fireEvent.click(screen.getAllByRole("button", { name: "删除" })[0]);
    await screen.findByRole("dialog", { name: "删除分享" });
    fireEvent.click(screen.getAllByRole("button", { name: "删除" }).at(-1)!);
    expect(await screen.findByText("删除失败：未知错误")).toBeInTheDocument();
  });

  it("批量删除确认框取消后不发送请求", async () => {
    setup(() => list([share(1)]));
    await screen.findByText("share-file-1.zip");
    fireEvent.click(screen.getByLabelText("选择全部分享"));
    fireEvent.click(screen.getByRole("button", { name: "删除选中" }));
    await screen.findByRole("dialog", { name: "删除分享" });
    fireEvent.click(screen.getByRole("button", { name: "取消" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(mockFetch.mock.calls.find(([, i]) => i?.method === "DELETE")).toBeUndefined();
    expect(document.querySelector(".bulk-count")?.textContent).toBe("已选 1 个分享");
  });

  it("卸载后到达的响应不再更新状态也不再提示", async () => {
    const showToast = jest.fn();
    const useToastSpy = jest.spyOn(toastContext, "useToast").mockReturnValue({
      showToast,
      showConfirm: jest.fn(),
    });
    try {
      let releaseList: (value: unknown) => void = () => undefined;
      const pending = new Promise((resolve) => {
        releaseList = resolve;
      });
      mockFetch.mockReset();
      mockFetch.mockImplementation(async (url: string) => {
        if (url === "/api/v2/auth/me") return json(200, ME);
        if (url === "/api/v2/public/site-info") return json(200, SITE_INFO);
        return pending as never;
      });
      const view = render(
        <MemoryRouter initialEntries={["/shares"]}>
          <AppProviders>
            <SharesPage />
          </AppProviders>
        </MemoryRouter>,
      );
      await screen.findByText("加载中...");
      view.unmount();
      releaseList(json(200, list([share(1)])));
      // 卸载后整棵树（含 Toast portal）已移除，DOM 负断言恒真；真实目标是迟到响应不得再产生提示副作用。
      await act(async () => {
        await new Promise((resolve) => setTimeout(resolve, 0));
      });
      expect(showToast).not.toHaveBeenCalled();
    } finally {
      useToastSpy.mockRestore();
    }
  });

  it("卸载后到达的失败响应不再提示", async () => {
    const showToast = jest.fn();
    const useToastSpy = jest.spyOn(toastContext, "useToast").mockReturnValue({
      showToast,
      showConfirm: jest.fn(),
    });
    try {
      let rejectList: (reason: unknown) => void = () => undefined;
      const pending = new Promise((_resolve, reject) => {
        rejectList = reject;
      });
      mockFetch.mockReset();
      mockFetch.mockImplementation(async (url: string) => {
        if (url === "/api/v2/auth/me") return json(200, ME);
        if (url === "/api/v2/public/site-info") return json(200, SITE_INFO);
        return pending as never;
      });
      const view = render(
        <MemoryRouter initialEntries={["/shares"]}>
          <AppProviders>
            <SharesPage />
          </AppProviders>
        </MemoryRouter>,
      );
      await screen.findByText("加载中...");
      view.unmount();
      rejectList(new Error("网络中断"));
      await act(async () => {
        await new Promise((resolve) => setTimeout(resolve, 0));
      });
      expect(showToast).not.toHaveBeenCalled();
    } finally {
      useToastSpy.mockRestore();
    }
  });
});

it("一组显示为一条记录，失效操作传组链接 ID", async () => {
  const group = share(12, { file_kind: "group", file_name: "文件组", member_count: 3 });
  setup((url) => url.includes("/revoke") ? batchResponse([[12, true, null]]) : list([group]));
  expect(await screen.findByText("3 个文件")).toBeVisible();
  expect(screen.getAllByRole("article")).toHaveLength(1);
  expect(screen.queryByText(/下载 \d/)).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "失效" }));
  await confirmRevoke();
  await waitFor(() => expect(mockFetch).toHaveBeenCalledWith("/api/v2/shares/revoke", expect.objectContaining({
    method: "POST", body: JSON.stringify({ share_ids: [12] }),
  })));
});

describe("分享页选择集只作用于可见记录", () => {
  const header = () => screen.getByLabelText("选择全部分享") as HTMLInputElement;
  const checkedRows = () =>
    document.querySelectorAll(".share-card-item input[type=checkbox]:checked");

  it("V66 可见 3 勾 2 表头不勾选，点按钮全选后变为取消全选", async () => {
    setup(() => list([share(1), share(2), share(3)]));
    await screen.findByText("share-file-1.zip");
    fireEvent.click(screen.getByLabelText("选择分享 share-file-1.zip"));
    fireEvent.click(screen.getByLabelText("选择分享 share-file-2.zip"));
    expect(header()).not.toBeChecked();
    expect(header()).toBePartiallyChecked();
    expect(screen.getByRole("button", { name: "全选" })).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "全选" }));
    expect(header()).toBeChecked();
    expect(header()).not.toBePartiallyChecked();
    expect(checkedRows()).toHaveLength(3);
    expect(screen.getByRole("button", { name: "取消全选" })).toBeInTheDocument();
  });

  it("V66 切换筛选清空", async () => {
    setup(() => list([share(1), share(2), share(3, { status: "revoked" })]));
    await screen.findByText("share-file-1.zip");
    fireEvent.click(screen.getByLabelText("选择分享 share-file-1.zip"));
    fireEvent.click(screen.getByLabelText("选择分享 share-file-2.zip"));
    // 批量态下筛选栏带 hidden（07-tasks.css），用户无法在勾选状态下切筛选；此处驱动隐藏控件锁定 reducer 语义。
    fireEvent.click(screen.getByRole("tab", { name: /^已失效/, hidden: true }));
    expect(checkedRows()).toHaveLength(0);
    expect(document.querySelector(".toolbar-default")).not.toHaveAttribute("hidden");
    expect(document.querySelector(".toolbar-bulk")).toHaveAttribute("hidden");

    fireEvent.click(screen.getByRole("tab", { name: /^全部/, hidden: true }));
    expect(checkedRows()).toHaveLength(0);
  });

  it("V66 搜索清空", async () => {
    setup(() => list([share(1), share(2), share(3)]));
    await screen.findByText("share-file-1.zip");
    fireEvent.click(screen.getByLabelText("选择分享 share-file-1.zip"));
    fireEvent.click(screen.getByLabelText("选择分享 share-file-2.zip"));
    fireEvent.change(screen.getByLabelText("搜索分享"), { target: { value: "share-file-1" } });
    expect(checkedRows()).toHaveLength(0);
    expect(document.querySelector(".toolbar-bulk")).toHaveAttribute("hidden");
  });

  it("G4.7 离开页面后不再请求剩余分页", async () => {
    const pending: { resolve: (value: unknown) => void }[] = [];
    const view = setup((url) => {
      if (url.includes("page=2")) {
        return new Promise((resolve) => {
          pending.push({ resolve });
        });
      }
      if (url.includes("page=3")) return list([], 4);
      return list([share(1), share(2)], 4);
    });
    // 全量聚合完成前列表不渲染：以第 2 页请求已发出为准。
    await waitFor(() => expect(pending).toHaveLength(1));
    view.unmount();
    pending[0].resolve(list([share(3)], 4));
    await act(async () => {
      await Promise.resolve();
    });
    expect(listCalls()).toHaveLength(2);
  });

  it("G5.8 单条失效在途时该行操作禁用且只发一次请求", async () => {
    let releaseRevoke: (value: unknown) => void = () => undefined;
    setup((url, init) => {
      if (url === "/api/v2/shares/revoke" && init?.method === "POST") {
        return new Promise((resolve) => {
          releaseRevoke = resolve;
        });
      }
      return list([share(1)]);
    });
    await screen.findByText("share-file-1.zip");
    fireEvent.click(screen.getByRole("button", { name: "失效" }));
    await confirmRevoke();
    // 在途：该行的失效与删除按钮都禁用，重复点击不会再发请求。
    await waitFor(() => expect(screen.getByRole("button", { name: "失效" })).toBeDisabled());
    expect(screen.getByRole("button", { name: "删除" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "失效" }));
    expect(
      mockFetch.mock.calls.filter(([u, i]) => u === "/api/v2/shares/revoke" && i?.method === "POST"),
    ).toHaveLength(1);
    // setup 会把 handler 返回值包进响应信封：释放时直接给业务体。
    releaseRevoke(batchResponse([[1, true, null]]));
    await screen.findByText("分享已失效");
    await waitFor(() => expect(screen.getByRole("button", { name: "失效" })).toBeEnabled());
  });

  it("G5.8 单条删除在途时该行操作禁用且只发一次请求", async () => {
    let releaseDelete: (value: unknown) => void = () => undefined;
    setup((url, init) => {
      if (url === "/api/v2/shares" && init?.method === "DELETE") {
        return new Promise((resolve) => {
          releaseDelete = resolve;
        });
      }
      return list([share(1)]);
    });
    await screen.findByText("share-file-1.zip");
    fireEvent.click(screen.getByRole("button", { name: "删除" }));
    const dialog = await screen.findByRole("dialog", { name: "删除分享" });
    fireEvent.click(within(dialog).getByRole("button", { name: "删除" }));
    // 在途：删除按钮禁用。
    await waitFor(() => expect(screen.getByRole("button", { name: "删除" })).toBeDisabled());
    fireEvent.click(screen.getByRole("button", { name: "删除" }));
    expect(
      mockFetch.mock.calls.filter(([u, i]) => u === "/api/v2/shares" && i?.method === "DELETE"),
    ).toHaveLength(1);
    releaseDelete(batchResponse([[1, true, null]]));
    await screen.findByText("分享已删除");
  });

  it("G5.9 分享到期后卡片状态、活跃计数与活跃筛选在同一轮更新", async () => {
    jest.useFakeTimers();
    try {
      const expiresAt = Date.now() + 5000;
      setup(() => list([share(1, { expires_at_ms: expiresAt })]));
      await screen.findByText("share-file-1.zip");
      const card = () =>
        screen.getByText("share-file-1.zip").closest(".share-card-item") as HTMLElement;
      // 卡片状态徽标与 tab 同名，断言限定在卡片内。
      expect(within(card()).getByText("活跃")).toBeInTheDocument();
      const activeTab = () => screen.getByRole("tab", { name: /^活跃/ });
      expect(activeTab().textContent).toContain("1");

      // 越过最近到期时间：同一个 now 驱动计数、筛选与卡片状态同步翻转。
      await act(() => jest.advanceTimersByTimeAsync(5100));
      expect(within(card()).getByText("已过期")).toBeInTheDocument();
      expect(activeTab().textContent).toContain("0");
      fireEvent.click(activeTab());
      expect(await screen.findByText("暂无分享记录")).toBeInTheDocument();
      expect(screen.queryByText("share-file-1.zip")).not.toBeInTheDocument();
    } finally {
      jest.useRealTimers();
    }
  });

  it("G5.16 搜索关键词统一 trim 并转小写，纯空格不过滤", async () => {
    setup(() =>
      list([
        share(1, { file_name: "Annual Report.zip" }),
        share(2, { file_name: "notes.txt" }),
      ]),
    );
    await screen.findByText("Annual Report.zip");
    fireEvent.change(screen.getByLabelText("搜索分享"), { target: { value: "  ANNUAL report  " } });
    expect(await screen.findByText("Annual Report.zip")).toBeInTheDocument();
    expect(screen.queryByText("notes.txt")).not.toBeInTheDocument();
    // 纯空格表示不过滤。
    fireEvent.change(screen.getByLabelText("搜索分享"), { target: { value: "   " } });
    expect(await screen.findByText("notes.txt")).toBeInTheDocument();
  });
});
