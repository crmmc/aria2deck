import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { StrictMode } from "react";
import { MemoryRouter, useLocation } from "react-router-dom";

import { AppProviders } from "@/app/providers";
import { AppRouter } from "@/app/router";
import { goneCardFor, toShareEntryView, toShareInfoView } from "@/features/public-share/model";
import { ApiRequestError } from "@/shared/api/client";
import { triggerFormDownload } from "@/shared/lib/download";

const mockFetch = jest.fn();
global.fetch = mockFetch as unknown as typeof fetch;

jest.mock("@/shared/lib/download", () => ({
  triggerFileDownload: jest.fn(),
  triggerBatchDownloads: jest.fn(),
  triggerFormDownload: jest.fn(),
}));

type Init = { method?: string; headers?: Record<string, string>; body?: string };

function info(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    file_name: "假期照片.zip",
    file_size: 2048,
    file_kind: "file",
    has_password: false,
    expires_at_ms: null,
    max_downloads: 5,
    download_count: 1,
    ...overrides,
  };
}

function entries(
  items: Array<{ name: string; path: string; kind: "file" | "directory"; size: number }>,
  total: number,
): Record<string, unknown> {
  return {
    items,
    total,
    page: 1,
    page_size: 200,
    breadcrumbs: [{ name: "资料", path: "" }],
  };
}

function json(status: number, body: unknown): unknown {
  return { status, ok: status >= 200 && status < 300, json: () => Promise.resolve(body) };
}

function RouteProbe() {
  const location = useLocation();
  return <span data-testid="route-path">{location.pathname}</span>;
}

function setup(
  handler: (url: string, init?: Init) => unknown,
  options: { me?: unknown; routeProbe?: boolean; route?: string; strictMode?: boolean } = {},
) {
  mockFetch.mockReset();
  window.localStorage.clear();
  mockFetch.mockImplementation(async (url: string, init?: Init) => {
    if (url === "/api/v2/auth/me") {
      return options.me ?? json(401, { error: { code: "unauthenticated", message: "请先登录" } });
    }
    if (url === "/api/v2/public/site-info") {
      return json(200, {
        site_title: "Aria2Deck",
        ws_reconnect_max_delay_seconds: 30,
        ws_reconnect_jitter_seconds: 1,
        ws_reconnect_factor: 2,
      });
    }
    const result = await handler(url, init);
    if (
      typeof result === "object" &&
      result !== null &&
      typeof (result as { json?: unknown }).json === "function"
    ) {
      return result;
    }
    return json(200, result);
  });
  // 经由完整路由渲染：等价于直接刷新 /s/:code 的入口路径。
  const app = (
    <MemoryRouter initialEntries={[options.route ?? "/s/abc123"]}>
      <AppProviders>
        <AppRouter />
        {options.routeProbe && <RouteProbe />}
      </AppProviders>
    </MemoryRouter>
  );
  return render(options.strictMode ? <StrictMode>{app}</StrictMode> : app);
}

beforeEach(() => {
  (triggerFormDownload as jest.Mock).mockClear();
  window.history.replaceState(null, "", "/");
});

describe("公开分享页 · V1 单文件视图", () => {
  it("无密码分享凭分享码直连，显示 V1 卡片且不调用验密接口", async () => {
    setup(() => info());
    await screen.findByText("假期照片.zip");
    expect(document.querySelector(".glass-frame")).not.toBeNull();
    expect(screen.getByText("2.0 KB")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "下载文件" })).toBeInTheDocument();
    expect(screen.queryByRole("navigation", { name: "主导航" })).toBeNull(); // 独立于认证布局。
    expect(
      mockFetch.mock.calls.some(([url, init]) => init?.method === "POST" && String(url).includes("/verify")),
    ).toBe(false);
    await waitFor(() => expect(document.title).toBe("假期照片.zip - Aria2Deck"));
  });

  it("公开分享的静态布局由语义类和 utility 承担", async () => {
    setup(() => info());
    const title = await screen.findByText("假期照片.zip");
    const card = title.closest(".glass-frame");
    expect(card).toHaveClass("public-share-card");
    expect(card).not.toHaveAttribute("style");
    expect(title.closest(".share-header-copy")).not.toBeNull();
    expect(title).toHaveClass("break-all", "m-0");
    expect(title).not.toHaveAttribute("style");

    const css = readFileSync(
      resolve(__dirname, "../../../src/styles/legacy/06-components.css"),
      "utf8",
    );
    expect(css).toMatch(/\.share-header-copy\s*\{[^}]*flex:\s*1;[^}]*min-width:\s*0;/s);
    expect(css).toMatch(/\.public-share-card\s*\{[^}]*max-width:\s*520px;/s);
  });

  it("下载按钮走 POST 表单且带 2 秒 loading 文案", async () => {
    jest.useFakeTimers();
    try {
      setup(() => info());
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
      });
      const button = screen.getByRole("button", { name: "下载文件" });
      fireEvent.click(button);
      expect(triggerFormDownload).toHaveBeenCalledWith("/api/s/abc123/download", {});
      expect(screen.getByRole("button", { name: "准备下载..." })).toBeDisabled();
      act(() => jest.advanceTimersByTime(2000));
      expect(screen.getByRole("button", { name: "下载文件" })).not.toBeDisabled();
      expect(window.location.search).toBe(""); // token/密码不写 URL。
      expect(window.localStorage.length).toBe(0); // 不落 localStorage。
    } finally {
      jest.useRealTimers();
    }
  });


  it("连点下载只保留一个重置计时器", async () => {
    jest.useFakeTimers();
    try {
      setup(() => info());
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
      });
      fireEvent.click(screen.getByRole("button", { name: "下载文件" }));
      fireEvent.click(screen.getByRole("button", { name: "准备下载..." }));
      expect(triggerFormDownload).toHaveBeenCalledTimes(1); // 禁用后的点击不重复触发。
      act(() => jest.advanceTimersByTime(2000));
      // 再次下载前先清掉上一轮的残留计时器。
      fireEvent.click(screen.getByRole("button", { name: "下载文件" }));
      expect(triggerFormDownload).toHaveBeenCalledTimes(2);
      act(() => jest.advanceTimersByTime(2000));
      expect(screen.getByRole("button", { name: "下载文件" })).not.toBeDisabled();
    } finally {
      jest.useRealTimers();
    }
  });


});

describe("公开分享页 · V1 提取码表单（手动提交，C19）", () => {
  it("密码错误时内联提示，正确后进入内容视图且 token 只在内存", async () => {
    let verifyCount = 0;
    setup((url, init) => {
      if (init?.method === "POST" && url.includes("/verify")) {
        verifyCount += 1;
        if (verifyCount === 1) {
          return json(403, { error: { code: "password_invalid", message: "分享密码错误" } });
        }
        return { access_token: "tok-en", expires_in: 1800 };
      }
      return info({ has_password: true });
    });
    expect(await screen.findByText("该分享需要提取码才能查看")).toBeInTheDocument();
    expect(screen.getByText("🔒")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("提取码"), { target: { value: "错的" } });
    fireEvent.click(screen.getByRole("button", { name: "提取文件" }));
    expect(await screen.findByText("分享密码错误")).toBeInTheDocument();
    expect(document.querySelector(".alert.alert-danger")).not.toBeNull(); // V1 错误条。

    fireEvent.change(screen.getByLabelText("提取码"), { target: { value: "对的" } });
    fireEvent.click(screen.getByRole("button", { name: "提取文件" }));
    await screen.findByRole("button", { name: "下载文件" });
    const verifyCalls = mockFetch.mock.calls.filter(
      ([url, init]) => (init as Init | undefined)?.method === "POST" && String(url).includes("/verify"),
    );
    expect(JSON.parse((verifyCalls.at(-1)![1] as Init).body as string)).toEqual({ password: "对的" });

    fireEvent.click(screen.getByRole("button", { name: "下载文件" }));
    // 验密后下载：令牌放表单隐藏域，不进 URL。
    expect(triggerFormDownload).toHaveBeenCalledWith("/api/s/abc123/download", { token: "tok-en" });
  });

  it("空密码不提交验密请求", async () => {
    setup(() => info({ has_password: true }));
    const input = await screen.findByLabelText("提取码");
    fireEvent.change(input, { target: { value: "x" } });
    fireEvent.change(input, { target: { value: "" } });
    fireEvent.submit(input.closest("form")!);
    await waitFor(() =>
      expect(
        mockFetch.mock.calls.some(([, init]) => (init as Init | undefined)?.method === "POST"),
      ).toBe(false),
    );
  });

  it("F13 ?password= 只预填不自动提交；挂载即从地址栏摘掉，验密成功后不再出现", async () => {
    window.history.replaceState(null, "", "/s/abc123?password=s3cret");
    const replaceState = jest.spyOn(window.history, "replaceState");
    try {
      setup((url, init) => {
        if (init?.method === "POST" && url.includes("/verify")) {
          return { access_token: "tok-1", expires_in: 600 };
        }
        return info({ has_password: true });
      });
      const input = await screen.findByLabelText("提取码");
      expect(input).toHaveValue("s3cret");
      // 任何验密请求之前地址栏已无 password；V1 语义：URL 参数不自动提交。
      expect(window.location.search).toBe("");
      expect(
        mockFetch.mock.calls.some(([, init]) => (init as Init | undefined)?.method === "POST"),
      ).toBe(false);
      expect(screen.getByRole("button", { name: "提取文件" })).toBeInTheDocument();
      expect(replaceState).toHaveBeenCalledTimes(1);

      fireEvent.click(screen.getByRole("button", { name: "提取文件" }));
      await screen.findByRole("button", { name: "下载文件" });
      expect(window.location.search).toBe(""); // 验密后 token 也不进 URL。
      expect(window.localStorage.length).toBe(0);
      expect(replaceState).toHaveBeenCalledTimes(1);
    } finally {
      replaceState.mockRestore();
    }
  });

  it("F13 验密失败后地址栏保持无 password，预填仍在表单内", async () => {
    window.history.replaceState(null, "", "/s/abc123?password=s3cret");
    setup((url, init) => {
      if (init?.method === "POST" && url.includes("/verify")) {
        return json(403, { error: { code: "password_invalid", message: "分享密码错误" } });
      }
      return info({ has_password: true });
    });
    fireEvent.click(await screen.findByRole("button", { name: "提取文件" }));
    expect(await screen.findByText("分享密码错误")).toBeInTheDocument();
    expect(window.location.search).toBe("");
    expect(screen.getByLabelText("提取码")).toHaveValue("s3cret");
  });

  it("F13 清理 password 时保留其它查询参数与 history.state", async () => {
    window.history.replaceState({ from: "msg" }, "", "/s/abc123?password=s3cret&referrer=chat");
    setup(() => info({ has_password: true }));
    expect(await screen.findByLabelText("提取码")).toHaveValue("s3cret");
    expect(window.location.search).toBe("?referrer=chat");
    expect(window.history.state).toEqual({ from: "msg" });
  });

  it("F13 没有 password 参数时不调用 replaceState，无效分享码也一样先清理", async () => {
    const replaceState = jest.spyOn(window.history, "replaceState");
    try {
      setup(() => info({ has_password: true }));
      await screen.findByLabelText("提取码");
      expect(replaceState).not.toHaveBeenCalled();

      window.history.replaceState(null, "", "/s/_?password=s3cret");
      replaceState.mockClear();
      setup(() => info(), { route: "/s/_" });
      expect(await screen.findByText("无效的分享链接")).toBeInTheDocument();
      expect(window.location.search).toBe("");
      expect(replaceState).toHaveBeenCalledTimes(1);
    } finally {
      replaceState.mockRestore();
    }
  });

  it("F13 StrictMode 重放挂载 effect 不清空已预填的密码", async () => {
    window.history.replaceState(null, "", "/s/abc123?password=s3cret");
    setup(() => info({ has_password: true }), { strictMode: true });
    expect(await screen.findByLabelText("提取码")).toHaveValue("s3cret");
    expect(window.location.search).toBe("");
  });

});

describe("公开分享页 · V1 失效与错误卡片", () => {
  it.each([
    ["share_expired", "该分享已失效", "分享链接已过期，请联系分享者重新分享", "⏰"],
    ["share_exhausted", "下载次数已用完", "该分享的下载次数已达上限", "📊"],
    ["share_revoked", "该分享已失效", "分享已撤销", "⏰"],
    ["share_unavailable", "该分享已失效", "分享文件已删除", "⏰"],
  ])("410 %s 显示 V1 失效卡", async (code, title, hint, icon) => {
    setup(() => json(410, { error: { code, message: hint } }));
    expect(await screen.findByText(title)).toBeInTheDocument();
    expect(screen.getByText(hint)).toBeInTheDocument();
    expect(screen.getByText(icon)).toBeInTheDocument();
  });

  it.each([
    ["share_expired", "该分享已失效", "分享链接已过期，请联系分享者重新分享", "⏰"],
    ["share_exhausted", "下载次数已用完", "该分享的下载次数已达上限", "📊"],
    ["share_revoked", "该分享已失效", "分享已撤销", "⏰"],
    ["share_unavailable", "该分享已失效", "分享文件已删除", "⏰"],
  ])("D18 验密返回 410 %s 时离开提取码表单显示失效卡", async (code, title, hint, icon) => {
    setup(
      (url, init) => {
        if (init?.method === "POST" && url.includes("/verify")) {
          return json(410, { error: { code, message: hint } });
        }
        return info({ has_password: true });
      },
      { routeProbe: true },
    );
    fireEvent.change(await screen.findByLabelText("提取码"), { target: { value: "pw" } });
    fireEvent.click(screen.getByRole("button", { name: "提取文件" }));
    expect(await screen.findByText(title)).toBeInTheDocument();
    expect(screen.getByText(hint)).toBeInTheDocument();
    expect(screen.getByText(icon)).toBeInTheDocument();
    expect(screen.queryByLabelText("提取码")).toBeNull();
    expect(screen.queryByRole("button", { name: "提取文件" })).toBeNull();
    // 页面内业务结果：仍停在分享路由，不跳登录页。
    expect(screen.getByTestId("route-path")).toHaveTextContent("/s/abc123");
  });

  it("D18 撤销的失效卡提示用后端原因，与过期卡的固定提示可区分", async () => {
    setup((url, init) => {
      if (init?.method === "POST" && url.includes("/verify")) {
        return json(410, { error: { code: "share_revoked", message: "分享已撤销" } });
      }
      return info({ has_password: true });
    });
    fireEvent.change(await screen.findByLabelText("提取码"), { target: { value: "pw" } });
    fireEvent.click(screen.getByRole("button", { name: "提取文件" }));
    expect(await screen.findByText("分享已撤销")).toBeInTheDocument();
    expect(screen.getByText("⏰")).toBeInTheDocument();
    expect(screen.queryByLabelText("提取码")).toBeNull();
    expect(screen.queryByText("分享链接已过期，请联系分享者重新分享")).toBeNull();
  });

  it("匿名访问只展示通用失效提示，不暴露领取次数耗尽、阈值或失败次数", async () => {
    setup(() => json(410, { error: { code: "share_revoked", message: "分享已撤销" } }));
    expect(await screen.findByText("该分享已失效")).toBeInTheDocument();
    expect(screen.getByText("分享已撤销")).toBeInTheDocument();
    expect(screen.getByText("⏰")).toBeInTheDocument();
    expect(document.body.textContent).not.toContain("领取次数耗尽");
    expect(document.body.textContent).not.toContain("阈值");
    expect(document.body.textContent).not.toContain("attempts_exhausted");
    expect(document.body.textContent).not.toContain("50");
  });

  it("D18 验密返回 403 时停留提取码表单并显示后端原提示，不显示失效卡", async () => {
    setup((url, init) => {
      if (init?.method === "POST" && url.includes("/verify")) {
        return json(403, { error: { code: "password_invalid", message: "分享密码错误" } });
      }
      return info({ has_password: true });
    });
    fireEvent.change(await screen.findByLabelText("提取码"), { target: { value: "错的" } });
    fireEvent.click(screen.getByRole("button", { name: "提取文件" }));
    expect(await screen.findByText("分享密码错误")).toBeInTheDocument();
    expect(screen.getByLabelText("提取码")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "提取文件" })).toBeInTheDocument();
    expect(screen.queryByText("该分享已失效")).toBeNull();
  });

  it.each([404, 500])("%i 显示 V1「访问出错」卡", async (status) => {
    setup(() => json(status, {
      error: { code: status === 404 ? "not_found" : "internal", message: status === 404 ? "分享不存在" : "服务器内部错误" },
    }));
    expect(await screen.findByText("访问出错")).toBeInTheDocument();
    expect(screen.getByText(status === 404 ? "分享不存在" : "服务器内部错误")).toBeInTheDocument();
    expect(screen.getByText("😕")).toBeInTheDocument();
  });

  it("无效分享码直接提示，不发 info 请求", async () => {
    setup(() => info());
    render(
      <MemoryRouter initialEntries={["/s/_"]}>
        <AppProviders>
          <AppRouter />
        </AppProviders>
      </MemoryRouter>,
    );
    expect(await screen.findByText("无效的分享链接")).toBeInTheDocument();
    expect(mockFetch.mock.calls.some(([url]) => String(url) === "/api/s/_/info")).toBe(false);
  });
});

describe("公开分享页 · V1 目录浏览", () => {
  function directoryHandler(url: string, init?: Init) {
    if (init?.method === "POST" && url.includes("/verify")) {
      return json(200, { access_token: "pw-tok", expires_in: 1800 });
    }
    if (url.includes("path=docs&")) {
      return json(200, entries([{ name: "note.txt", path: "docs/note.txt", kind: "file", size: 10 }], 1));
    }
    if (url.includes("/entries")) {
      return json(
        200,
        entries(
          [
            { name: "docs", path: "docs", kind: "directory", size: 0 },
            { name: "a.pdf", path: "a.pdf", kind: "file", size: 512 },
          ],
          401,
        ),
      );
    }
    return json(200, info({ file_kind: "directory", file_name: "资料" }));
  }

  it("无密码目录直连（不带 Authorization），可进入子目录并返回上级", async () => {
    setup(directoryHandler);
    expect(await screen.findByText("资料")).toBeInTheDocument();
    expect(screen.getByText("a.pdf")).toBeInTheDocument();
    const first = mockFetch.mock.calls.find(([url]) => String(url).includes("/entries"))!;
    expect((first[1] as Init).headers?.Authorization).toBeUndefined();
    expect(screen.queryByRole("button", { name: "↵ 返回上级" })).toBeNull(); // 根目录不显示返回。

    fireEvent.click(screen.getByText("docs"));
    expect(await screen.findByText("note.txt")).toBeInTheDocument();
    expect(screen.getByText("/docs")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "↵ 返回上级" }));
    await waitFor(() => expect(screen.getByText("/.")).toBeInTheDocument());
    expect(await screen.findByText("a.pdf")).toBeInTheDocument();
  });

  it("目录项下载表单带 path（无密码时不带 token）与目录大小", async () => {
    setup(directoryHandler);
    await screen.findByText("a.pdf");
    expect(screen.getByText("512.0 B")).toBeInTheDocument();
    fireEvent.click(screen.getAllByRole("button", { name: "下载" })[0]);
    expect(triggerFormDownload).toHaveBeenCalledWith("/api/s/abc123/download", { path: "a.pdf" });
  });

  it("有密码目录：验密后带 Bearer 浏览，下载表单带 token 和 path", async () => {
    setup((url, init) => {
      if (init?.method === "POST" && url.includes("/verify")) {
        return json(200, { access_token: "pw-tok", expires_in: 1800 });
      }
      if (url.includes("/entries")) {
        return json(200, entries([{ name: "a.pdf", path: "a.pdf", kind: "file", size: 512 }], 1));
      }
      return json(200, info({ file_kind: "directory", file_name: "资料", has_password: true }));
    });
    fireEvent.change(await screen.findByLabelText("提取码"), { target: { value: "pw" } });
    fireEvent.click(screen.getByRole("button", { name: "提取文件" }));
    expect(await screen.findByText("a.pdf")).toBeInTheDocument();
    const call = mockFetch.mock.calls.filter(([url]) => String(url).includes("/entries")).at(-1)!;
    expect((call[1] as Init).headers?.Authorization).toBe("Bearer pw-tok");

    fireEvent.click(screen.getAllByRole("button", { name: "下载" })[0]);
    expect(triggerFormDownload).toHaveBeenCalledWith("/api/s/abc123/download", {
      token: "pw-tok",
      path: "a.pdf",
    });
  });

  it("目录空态与超过一页时的 V1 分页", async () => {
    setup((url) => {
      if (url.includes("path=empty&")) {
        return json(200, entries([], 0));
      }
      if (url.includes("/entries")) {
        return json(
          200,
          entries([{ name: "empty", path: "empty", kind: "directory", size: 0 }], 401),
        );
      }
      return json(200, info({ file_kind: "directory", file_name: "资料" }));
    });
    expect(await screen.findByText("empty")).toBeInTheDocument();
    fireEvent.click(screen.getByLabelText("下一页")); // total 401 > 200。
    await waitFor(() =>
      expect(
        mockFetch.mock.calls.map(([url]) => String(url)).filter((url) => url.includes("/entries")).at(-1),
      ).toContain("page=2"),
    );
    await screen.findByText("empty"); // 第二页加载完成后列表重新出现。

    fireEvent.click(screen.getByText("empty"));
    expect(await screen.findByText("空文件夹")).toBeInTheDocument();
    expect(screen.getByText("/empty")).toBeInTheDocument();
  });

  it("目录加载失败内联显示，目录错误不改变分享卡片", async () => {
    setup((url) => {
      if (url.includes("/entries")) {
        return json(500, { error: { code: "internal", message: "目录读取失败" } });
      }
      return json(200, info({ file_kind: "directory", file_name: "资料" }));
    });
    expect(await screen.findByText("目录读取失败")).toBeInTheDocument();
    expect(screen.getByText("资料")).toBeInTheDocument();
  });

  it("过期目录响应报错被丢弃，不写错误条", async () => {
    const stale: { reject?: () => void } = {};
    let rootCalls = 0;
    setup((url) => {
      if (!url.includes("/entries")) {
        return json(200, info({ file_kind: "directory", file_name: "资料" }));
      }
      if (url.includes("path=docs&")) {
        return json(200, entries([{ name: "a.pdf", path: "docs/a.pdf", kind: "file", size: 1 }], 1));
      }
      rootCalls += 1;
      if (rootCalls === 2) {
        return new Promise((_resolve, reject) => {
          stale.reject = () => reject(json(500, { error: { code: "internal", message: "旧请求失败" } }));
        });
      }
      return json(200, entries([{ name: "docs", path: "docs", kind: "directory", size: 0 }], 1));
    });
    fireEvent.click(await screen.findByText("docs"));
    await screen.findByText("a.pdf");
    fireEvent.click(screen.getByRole("button", { name: "↵ 返回上级" })); // 慢请求。
    fireEvent.click(screen.getByRole("button", { name: "↵ 返回上级" })); // 快请求成为当前。
    await screen.findByText("docs");
    stale.reject?.();
    await waitFor(() => expect(screen.getByText("docs")).toBeInTheDocument());
    expect(screen.queryByText("旧请求失败")).toBeNull(); // 过期错误不覆盖当前结果。
  });

  it("Bearer 401 是页面内业务结果：回到提取码表单、不跳登录页", async () => {
    setup(
      (url, init) => {
        if (init?.method === "POST" && url.includes("/verify")) {
          return json(200, { access_token: "tok", expires_in: 900 });
        }
        if (url.includes("/entries")) {
          return json(401, { error: { code: "unauthenticated", message: "访问令牌已失效" } });
        }
        return json(200, info({ file_kind: "directory", file_name: "资料", has_password: true }));
      },
      {
        me: json(200, {
          id: 1,
          username: "admin",
          is_admin: true,
          quota_bytes: 1,
          is_initial_password: false,
          pending_delete: false,
          used_bytes: 0,
          reserved_bytes: 0,
          available_bytes: 1,
        }),
      },
    );
    fireEvent.change(await screen.findByLabelText("提取码"), { target: { value: "pw" } });
    fireEvent.click(screen.getByRole("button", { name: "提取文件" }));
    // 401 只在页面内处理：回到提取码表单，不跳登录页、不弹全局会话过期提示。
    expect(await screen.findByText("请重新输入提取码")).toBeInTheDocument();
    expect(screen.getByLabelText("提取码")).toHaveValue("");
    expect(screen.getByText("该分享需要提取码才能查看")).toBeInTheDocument();
    expect(screen.queryByText("访问令牌已失效")).toBeNull();
    expect(screen.queryByText("会话已过期，请重新登录")).toBeNull();
    expect(screen.queryByLabelText("用户名")).toBeNull();
  });

  it("丢弃过期目录响应，只保留最后一次导航结果", async () => {
    const pending: { resolve?: (value: unknown) => void } = {};
    let rootCalls = 0;
    setup((url) => {
      if (!url.includes("/entries")) {
        return json(200, info({ file_kind: "directory", file_name: "资料" }));
      }
      if (!url.includes("path=&")) {
        return json(200, entries([{ name: "docs", path: "docs", kind: "directory", size: 0 }], 1));
      }
      rootCalls += 1;
      if (rootCalls === 2) {
        return new Promise((resolve) => {
          pending.resolve = resolve;
        });
      }
      if (rootCalls >= 3) {
        return json(200, entries([{ name: "fresh.txt", path: "fresh.txt", kind: "file", size: 1 }], 1));
      }
      return json(200, entries([{ name: "docs", path: "docs", kind: "directory", size: 0 }], 1));
    });
    await screen.findByText("docs");
    fireEvent.click(screen.getByText("docs"));
    await screen.findByText("/docs");
    // 连点两次「返回上级」产生两笔并发根目录请求，较旧的一笔晚返回。
    fireEvent.click(screen.getByRole("button", { name: "↵ 返回上级" }));
    fireEvent.click(screen.getByRole("button", { name: "↵ 返回上级" }));
    expect(await screen.findByText("fresh.txt")).toBeInTheDocument();
    pending.resolve?.(
      json(200, entries([{ name: "stale.txt", path: "stale.txt", kind: "file", size: 1 }], 1)),
    );
    await waitFor(() => expect(screen.queryByText("加载目录中...")).toBeNull());
    expect(screen.queryByText("stale.txt")).toBeNull(); // 过期响应被丢弃。
    expect(screen.getByText("fresh.txt")).toBeInTheDocument();
  });
});

describe("公开分享页 · 目录浏览的令牌失效与分享失效", () => {
  const ADMIN_ME = {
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

  // 根目录返回子目录 sub，进入 sub 返回 a.txt；从第 failFrom 次浏览起返回 failure()。
  function v88Handler(failFrom: number, failure: () => unknown, hasPassword = true) {
    let browseCount = 0;
    return (url: string, init?: Init) => {
      if (init?.method === "POST" && url.includes("/verify")) {
        return json(200, { access_token: "tok-1", expires_in: 1800 });
      }
      if (url.includes("/entries")) {
        browseCount += 1;
        if (browseCount >= failFrom) return failure();
        if (url.includes("path=sub&")) {
          return json(200, entries([{ name: "a.txt", path: "sub/a.txt", kind: "file", size: 1 }], 1));
        }
        return json(200, entries([{ name: "sub", path: "sub", kind: "directory", size: 0 }], 1));
      }
      return json(200, info({ file_kind: "directory", file_name: "资料", has_password: hasPassword }));
    };
  }

  async function verifyAndBrowseRoot(failFrom: number, failure: () => unknown) {
    setup(v88Handler(failFrom, failure), { me: json(200, ADMIN_ME), routeProbe: true });
    fireEvent.change(await screen.findByLabelText("提取码"), { target: { value: "pw" } });
    fireEvent.click(screen.getByRole("button", { name: "提取文件" }));
    await screen.findByText("sub");
  }

  it("V88 验密后点子目录，第二次浏览 401 回到提取码表单且不跳登录页", async () => {
    await verifyAndBrowseRoot(
      2,
      () => json(401, { error: { code: "unauthenticated", message: "访问令牌已失效" } }),
    );
    fireEvent.click(screen.getByText("sub"));
    expect(await screen.findByText("请重新输入提取码")).toBeInTheDocument();
    expect(screen.getByLabelText("提取码")).toBeInTheDocument();
    expect(screen.getByText("该分享需要提取码才能查看")).toBeInTheDocument();
    expect(screen.queryByText("sub")).toBeNull();
    expect(screen.getByTestId("route-path")).toHaveTextContent("/s/abc123");
    expect(screen.queryByText("会话已过期，请重新登录")).toBeNull();
    expect(screen.queryByLabelText("用户名")).toBeNull();
  });

  it("V88 验密后点「返回上级」触发 401，同样回到提取码表单且不跳登录页", async () => {
    await verifyAndBrowseRoot(
      3,
      () => json(401, { error: { code: "unauthenticated", message: "访问令牌已失效" } }),
    );
    fireEvent.click(screen.getByText("sub"));
    await screen.findByText("a.txt");
    fireEvent.click(screen.getByRole("button", { name: "↵ 返回上级" }));
    expect(await screen.findByText("请重新输入提取码")).toBeInTheDocument();
    expect(screen.getByLabelText("提取码")).toBeInTheDocument();
    expect(screen.queryByText("a.txt")).toBeNull();
    expect(screen.getByTestId("route-path")).toHaveTextContent("/s/abc123");
    expect(screen.queryByText("会话已过期，请重新登录")).toBeNull();
    expect(screen.queryByLabelText("用户名")).toBeNull();
  });

  it("V88 验密后点子目录，第二次浏览 410 share_revoked 显示失效卡且不跳登录页", async () => {
    await verifyAndBrowseRoot(
      2,
      () => json(410, { error: { code: "share_revoked", message: "分享已撤销" } }),
    );
    fireEvent.click(screen.getByText("sub"));
    expect(await screen.findByText("该分享已失效")).toBeInTheDocument();
    expect(screen.getByText("分享已撤销")).toBeInTheDocument();
    expect(screen.queryByText("sub")).toBeNull();
    expect(screen.queryByLabelText("提取码")).toBeNull();
    expect(screen.getByTestId("route-path")).toHaveTextContent("/s/abc123");
    expect(screen.queryByText("会话已过期，请重新登录")).toBeNull();
    expect(screen.queryByLabelText("用户名")).toBeNull();
  });

  it("V88 第二次浏览 410 share_exhausted，失效卡标题为「下载次数已用完」", async () => {
    await verifyAndBrowseRoot(
      2,
      () => json(410, { error: { code: "share_exhausted", message: "下载次数已达上限" } }),
    );
    fireEvent.click(screen.getByText("sub"));
    expect(await screen.findByText("下载次数已用完")).toBeInTheDocument();
    expect(screen.getByText("该分享的下载次数已达上限")).toBeInTheDocument();
    expect(screen.queryByText("sub")).toBeNull();
    expect(screen.queryByLabelText("提取码")).toBeNull();
    expect(screen.getByTestId("route-path")).toHaveTextContent("/s/abc123");
    expect(screen.queryByText("会话已过期，请重新登录")).toBeNull();
    expect(screen.queryByLabelText("用户名")).toBeNull();
  });

  it("V88 无密码目录点子目录返回 410，显示失效卡且不跳登录页", async () => {
    setup(
      v88Handler(2, () => json(410, { error: { code: "share_revoked", message: "分享已撤销" } }), false),
      { me: json(200, ADMIN_ME), routeProbe: true },
    );
    await screen.findByText("sub");
    const first = mockFetch.mock.calls.find(([url]) => String(url).includes("/entries"))!;
    expect((first[1] as Init).headers?.Authorization).toBeUndefined(); // 直连不带 Bearer。
    fireEvent.click(screen.getByText("sub"));
    expect(await screen.findByText("该分享已失效")).toBeInTheDocument();
    expect(screen.queryByText("sub")).toBeNull();
    expect(screen.queryByLabelText("提取码")).toBeNull();
    expect(screen.getByTestId("route-path")).toHaveTextContent("/s/abc123");
    expect(screen.queryByText("会话已过期，请重新登录")).toBeNull();
    expect(screen.queryByLabelText("用户名")).toBeNull();
  });
});

describe("public-share model 映射", () => {
  it("wire → V1 视图字段", () => {
    expect(
      toShareInfoView({
        file_name: "a.zip",
        file_size: 1,
        file_kind: "directory",
        has_password: true,
        expires_at_ms: null,
        max_downloads: null,
        download_count: 0,
      }),
    ).toEqual({ file_name: "a.zip", file_size: 1, is_directory: true, has_password: true });
    expect(toShareEntryView({ name: "d", path: "d", kind: "directory", size: 0 }).is_dir).toBe(true);
    expect(toShareEntryView({ name: "f", path: "f", kind: "file", size: 3 }).is_dir).toBe(false);
  });

  it("goneCardFor 只认 410，其余交给通用错误卡", () => {
    expect(goneCardFor(new Error("boom"))).toBeNull();
    expect(goneCardFor(new ApiRequestError(404, "not_found", "分享不存在"))).toBeNull();
  });
});

it("验密一次后列出组成员，点击只请求指定成员", async () => {
  setup((url, init) => {
    if (url.endsWith("/verify")) {
      return init?.body === JSON.stringify({ password: "secure" })
        ? json(200, { access_token: "group-token" })
        : json(403, { error: { code: "invalid_credentials", message: "分享密码错误" } });
    }
    if (url.endsWith("/members")) return { items: [
      { member_id: 1, name: "a.txt", size: 10 },
      { member_id: 3, name: "b.txt", size: 20 },
    ] };
    return info({ file_name: "文件组", file_kind: "group", file_size: 0, has_password: true });
  });
  const password = await screen.findByLabelText("提取码");
  expect(mockFetch.mock.calls.some(([url]) => String(url).endsWith("/members"))).toBe(false);
  fireEvent.change(password, { target: { value: "wrong" } });
  fireEvent.click(screen.getByRole("button", { name: "提取文件" }));
  expect(await screen.findByText("分享密码错误")).toBeVisible();
  expect(screen.queryByText("b.txt")).not.toBeInTheDocument();
  fireEvent.change(password, { target: { value: "secure" } });
  fireEvent.click(screen.getByRole("button", { name: "提取文件" }));
  fireEvent.click(await screen.findByRole("button", { name: "下载 b.txt" }));
  expect(triggerFormDownload).toHaveBeenCalledTimes(1);
  expect(triggerFormDownload).toHaveBeenCalledWith("/api/s/abc123/download", { token: "group-token", member_id: 3 });
  expect(mockFetch).toHaveBeenCalledWith("/api/s/abc123/members", expect.objectContaining({
    headers: expect.objectContaining({ Authorization: "Bearer group-token" }),
  }));
});

it("公开组列表加载失败后可以重试，链接失效时显示提示", async () => {
  let attempts = 0;
  setup((url) => {
    if (url.endsWith("/members")) {
      attempts++;
      if (attempts === 1) return json(500, { error: { code: "internal", message: "读取失败" } });
      return json(410, { error: { code: "share_unavailable", message: "分享文件已删除" } });
    }
    return info({ file_name: "文件组", file_kind: "group", file_size: 0 });
  });
  expect(await screen.findByText("读取失败")).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "重试" }));
  expect(await screen.findByText("分享文件已删除")).toBeVisible();
  expect(attempts).toBe(2);
});

it("组列表令牌失效后请求重新验密", async () => {
  setup((url) => {
    if (url.endsWith("/verify")) return { access_token: "expired" };
    if (url.endsWith("/members")) return json(401, { error: { code: "unauthenticated", message: "令牌已过期" } });
    return info({ file_name: "文件组", file_kind: "group", has_password: true });
  });
  fireEvent.change(await screen.findByLabelText("提取码"), { target: { value: "password" } });
  fireEvent.click(screen.getByRole("button", { name: "提取文件" }));
  expect(await screen.findByText("请重新输入提取码")).toBeVisible();
  expect(screen.getByLabelText("提取码")).toHaveValue("");
});

it("无密码组提交成员编号，不附带令牌", async () => {
  setup((url) => url.endsWith("/members")
    ? { items: [{ member_id: 2, name: "open.txt", size: 20 }] }
    : info({ file_name: "文件组", file_kind: "group" }));
  fireEvent.click(await screen.findByRole("button", { name: "下载 open.txt" }));
  expect(triggerFormDownload).toHaveBeenCalledWith("/api/s/abc123/download", {
    token: undefined, member_id: 2,
  });
});

it("离开分享页后忽略迟到的成员列表错误", async () => {
  let finish!: (result: unknown) => void;
  const pending = new Promise((resolve) => { finish = resolve; });
  const view = setup((url) => url.endsWith("/members")
    ? pending
    : info({ file_name: "文件组", file_kind: "group" }));
  await screen.findByText("加载文件中…");
  view.unmount();
  await act(async () => {
    finish(json(401, { error: { code: "unauthenticated", message: "令牌已过期" } }));
    await pending;
  });
  expect(screen.queryByText("请重新输入提取码")).not.toBeInTheDocument();
});

describe("公开分享页 · 提取码提交中守卫（F9）", () => {
  function deferred<T>() {
    let resolve!: (value: T) => void;
    let reject!: (reason?: unknown) => void;
    const promise = new Promise<T>((done, fail) => {
      resolve = done;
      reject = fail;
    });
    return { promise, resolve, reject };
  }

  function verifyCalls(): Array<unknown[]> {
    return mockFetch.mock.calls.filter(
      ([url, init]) => (init as Init | undefined)?.method === "POST" && String(url).includes("/verify"),
    );
  }

  it("首次验证未返回时重复提交只发一次请求，输入与按钮禁用并显示验证中", async () => {
    const pending = deferred<unknown>();
    setup((url, init) => {
      if (init?.method === "POST" && url.includes("/verify")) return pending.promise;
      return info({ has_password: true });
    });
    const input = await screen.findByLabelText("提取码");
    fireEvent.change(input, { target: { value: "pw" } });
    const form = input.closest("form") as HTMLFormElement;
    fireEvent.submit(form);
    fireEvent.submit(form);

    const busyButton = await screen.findByRole("button", { name: "验证中..." });
    expect(busyButton).toBeDisabled();
    expect(screen.getByLabelText("提取码")).toBeDisabled();
    expect(verifyCalls()).toHaveLength(1);

    pending.resolve({ access_token: "tok-x", expires_in: 600 });
    await screen.findByRole("button", { name: "下载文件" });
    expect(verifyCalls()).toHaveLength(1);
  });

  it("密码错误只内联显示一次错误，恢复后可再次验证", async () => {
    let verifyCount = 0;
    setup((url, init) => {
      if (init?.method === "POST" && url.includes("/verify")) {
        verifyCount += 1;
        if (verifyCount === 1) {
          return json(403, { error: { code: "password_invalid", message: "分享密码错误" } });
        }
        return { access_token: "tok-ok", expires_in: 600 };
      }
      return info({ has_password: true });
    });
    const input = await screen.findByLabelText("提取码");
    fireEvent.change(input, { target: { value: "bad" } });
    fireEvent.submit(input.closest("form") as HTMLFormElement);
    expect(await screen.findByText("分享密码错误")).toBeInTheDocument();
    expect(document.querySelectorAll(".alert.alert-danger")).toHaveLength(1);
    expect(screen.getByLabelText("提取码")).toBeEnabled();
    expect(screen.getByRole("button", { name: "提取文件" })).toBeEnabled();

    fireEvent.change(screen.getByLabelText("提取码"), { target: { value: "good" } });
    fireEvent.click(screen.getByRole("button", { name: "提取文件" }));
    await screen.findByRole("button", { name: "下载文件" });
    expect(verifyCalls()).toHaveLength(2);
  });

  it.each([
    {
      title: "迟到成功",
      settle: (pending: {
        resolve: (value: unknown) => void;
        reject: (reason?: unknown) => void;
      }) => pending.resolve({ access_token: "tok-late", expires_in: 600 }),
    },
    {
      title: "迟到失败",
      settle: (pending: {
        resolve: (value: unknown) => void;
        reject: (reason?: unknown) => void;
      }) => pending.reject(new Error("late failure")),
    },
  ])("验证请求在途时卸载：$title不再写状态也不发起目录浏览", async ({ settle }) => {
    const pending = deferred<unknown>();
    const view = setup((url, init) => {
      if (init?.method === "POST" && url.includes("/verify")) return pending.promise;
      if (url.includes("/entries")) {
        return json(200, entries([{ name: "a.pdf", path: "a.pdf", kind: "file", size: 1 }], 1));
      }
      return info({ file_kind: "directory", file_name: "资料", has_password: true });
    });
    const input = await screen.findByLabelText("提取码");
    fireEvent.change(input, { target: { value: "pw" } });
    fireEvent.submit(input.closest("form") as HTMLFormElement);
    await waitFor(() => expect(verifyCalls()).toHaveLength(1));
    view.unmount();
    await act(async () => {
      settle(pending);
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    // 目录分享验密成功会拉取目录；卸载后迟到响应不得再发起请求或写状态。
    expect(
      mockFetch.mock.calls.filter(([url]) => String(url).includes("/entries")),
    ).toHaveLength(0);
    expect(verifyCalls()).toHaveLength(1);
  });
});
