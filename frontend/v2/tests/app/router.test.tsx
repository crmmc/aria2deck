import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";

import { AppProviders } from "@/app/providers";
import { AppRouter } from "@/app/router";
import type { UserResponse } from "@/shared/api/types";

const mockFetch = jest.fn();
global.fetch = mockFetch as unknown as typeof fetch;

const UNAUTHENTICATED = { error: { code: "unauthenticated", message: "请先登录" } };
const SERVER_ERROR = { error: { code: "internal", message: "数据库不可用" } };

function LocationProbe() {
  const location = useLocation();
  const from = (location.state as { from?: string } | null)?.from;
  return (
    <>
      <span data-testid="pathname">{location.pathname}</span>
      <span data-testid="search">{location.search}</span>
      <span data-testid="from">{from ?? ""}</span>
    </>
  );
}

function submitLogin(username: string, password: string) {
  fireEvent.change(screen.getByLabelText("用户名"), { target: { value: username } });
  fireEvent.change(document.querySelector(".password-input-wrap .password-input") as HTMLInputElement, {
    target: { value: password },
  });
  fireEvent.click(screen.getByRole("button", { name: "登录" }));
}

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

function json(status: number, body: unknown): unknown {
  return { status, ok: status >= 200 && status < 300, json: () => Promise.resolve(body) };
}

function emptyStats(): unknown {
  return {
    counts: {
      queued: 0, active: 0, waiting: 0, paused: 0,
      completed: 0, failed: 0, cancelled: 0, expired: 0,
    },
    total: 0,
    download_speed: 0,
    upload_speed: 0,
    quota: { quota_bytes: 1, used_bytes: 0, reserved_bytes: 0, available_bytes: 1 },
  };
}

function settingsBody(): Record<string, unknown> {
  return {
    site_title: "Aria2Deck",
    max_task_size: 0,
    min_free_disk: 0,
    aria2_rpc_url: "http://127.0.0.1:6800/rpc",
    aria2_rpc_secret: null,
    aria2_bt_stop_timeout_seconds: 60,
    pack_format: "zip",
    pack_compression_level: 5,
    pack_compression_threads: 0,
    ws_reconnect_max_delay_seconds: 30,
    ws_reconnect_jitter_seconds: 3,
    ws_reconnect_factor: 2,
    history_retention_days: 90,
    tracker_fixed_list: [],
    tracker_remote_urls: [],
    tracker_refresh_interval_minutes: 0,
    download_connection_limits: {},
    account_security_rate_limit: 10,
    authenticated_api_rate_limit: 600,
    public_api_rate_limit: 300,
    share_access_rate_limit: 30,
    create_task_rate_limit: 60,
    create_torrent_rate_limit: 30,
    create_pack_rate_limit: 30,
    aria2_connection_test_rate_limit: 10,
    rpc_rate_limit: 600,
    file_search_rate_limit: 120,
    create_share_rate_limit: 60,
    updated_at_ms: 1700000000000,
  };
}

function renderAt(path: string, me: UserResponse = ME) {
  return renderWithMe(path, () => json(200, me));
}

/** 渲染完整 AppProviders + AppRouter，/auth/me 与登录的响应由用例控制，其余后台请求返回空数据。 */
function renderWithAuth(path: string, meRespond: () => unknown, loginRespond: () => unknown) {
  mockFetch.mockReset();
  mockFetch.mockImplementation(async (url: string, init?: { method?: string }) => {
    if (url === "/api/v2/auth/me") return meRespond();
    if (url === "/api/v2/auth/login" && init?.method === "POST") return loginRespond();
    return appStub(url);
  });
  return render(
    <MemoryRouter initialEntries={[path]}>
      <AppProviders>
        <LocationProbe />
        <AppRouter />
      </AppProviders>
    </MemoryRouter>,
  );
}

function renderWithMe(path: string, meRespond: () => unknown) {
  return renderWithAuth(path, meRespond, () => json(200, ME));
}

/** 认证端点之外，页面挂载时的后台请求一律返回空数据。 */
function appStub(url: string): unknown {
  if (url === "/api/v2/public/site-info") {
    return json(200, {
      site_title: "Aria2Deck", ws_reconnect_max_delay_seconds: 30,
      ws_reconnect_jitter_seconds: 1, ws_reconnect_factor: 2,
    });
  }
  if (url === "/api/v2/system/status") {
    return json(200, { download_backend: { status: "ok", message: "" } });
  }
  if (url.startsWith("/api/v2/system/")) return json(403, {});
  if (url === "/api/v2/tasks/stats") return json(200, emptyStats());
  if (url.startsWith("/api/v2/tasks") || url.startsWith("/api/v2/history")) {
    return json(200, { items: [], total: 0, page: 1, page_size: 20 });
  }
  if (url.startsWith("/api/v2/files")) {
    return json(200, {
      items: [], type_options: [], total: 0, page: 1, page_size: 20,
      space: { quota_bytes: 1, used_bytes: 0, reserved_bytes: 0, available_bytes: 1 },
    });
  }
  if (url === "/api/v2/credentials/rpc") {
    return json(200, { enabled: false, secret_prefix: null, secret: null });
  }
  if (url.startsWith("/api/v2/users")) return json(200, { items: [ME], total: 1, page: 1, page_size: 100 });
  if (url === "/api/v2/settings") return json(200, settingsBody());
  if (url === "/api/v2/stats/machine") {
    return json(200, {
      total_bytes: 1000, used_bytes: 500, free_bytes: 500,
      download_used_bytes: 200, system_used_bytes: 300,
    });
  }
  if (url === "/api/v2/settings/aria2/version") {
    return json(200, { connected: true, version: "1.37.0", features: [] });
  }
  if (url === "/api/v2/trackers") {
    return json(200, {
      items: [], entry_count: 0, remote_items: [], refresh_status: "success",
      failed_urls: [], updated_at_ms: null, last_refresh_at_ms: null,
    });
  }
  if (url.startsWith("/api/v2/storage/files")) {
    return json(200, { items: [], total: 0, page: 1, page_size: 20 });
  }
  if (url === "/api/v2/storage/disk-orphans/queue") {
    return json(200, {
      running: false, items: [], queued_count: 0, running_count: 0,
      done_count: 0, failed_count: 0, pending_bytes: 0,
    });
  }
  if (url.startsWith("/api/v2/storage/disk-orphans")) {
    return json(200, {
      items: [], total: 0, page: 1, page_size: 20, unrecognized_count: 0,
    });
  }
  return json(200, emptyStats());
}

describe("router guards", () => {
  it("redirects unauthenticated users to /login without the connection-failure screen", async () => {
    renderWithMe("/tasks", () => json(401, UNAUTHENTICATED));
    expect(await screen.findByLabelText("用户名")).toBeInTheDocument();
    expect(screen.queryByText("连接失败")).not.toBeInTheDocument();
  });

  it("renders tasks page for authenticated users", async () => {
    renderAt("/tasks");
    await waitFor(() => {
      expect(screen.getByRole("heading", { name: "任务" })).toBeInTheDocument();
    });
  });

  it("shows 404 for unknown paths when authenticated", async () => {
    renderAt("/no-such-page");
    await waitFor(() => {
      expect(screen.getByText("页面不存在")).toBeInTheDocument();
    });
  });

  it("keeps public /s/:code accessible without login and renders share info", async () => {
    mockFetch.mockReset();
    mockFetch.mockImplementation(async (url: string) => {
      if (String(url).includes("/api/s/abc123/info")) {
        return json(200, {
          file_name: "公开文件.zip",
          file_size: 128,
          file_kind: "file",
          has_password: false,
          expires_at_ms: null,
          max_downloads: null,
          download_count: 0,
        });
      }
      return json(401, { error: { code: "unauthenticated", message: "请先登录" } });
    });
    render(
      <MemoryRouter initialEntries={["/s/abc123"]}>
        <AppProviders>
          <AppRouter />
        </AppProviders>
      </MemoryRouter>,
    );
    await waitFor(() => {
      expect(screen.getByText("公开文件.zip")).toBeInTheDocument();
    });
    expect(screen.queryByLabelText("用户名")).not.toBeInTheDocument(); // 不跳登录。
  });
});

describe("auth bootstrap failures", () => {
  const BOOTSTRAP_FAILURES = [
    {
      title: "network error",
      respond: () => {
        throw new TypeError("fetch failed");
      },
      message: "无法连接服务器，请检查网络连接",
    },
    { title: "500", respond: () => json(500, SERVER_ERROR), message: "服务器错误: 数据库不可用" },
    {
      title: "429",
      respond: () => json(429, { error: { code: "rate_limited", message: "请求过于频繁" } }),
      message: "服务器错误: 请求过于频繁",
    },
  ];

  it.each(BOOTSTRAP_FAILURES)("shows the connection-failure screen with retry on $title instead of the login form", async ({ respond, message }) => {
    renderWithMe("/tasks", respond);
    expect(await screen.findByText("连接失败")).toBeInTheDocument();
    expect(screen.getByText(message)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "重试" })).toBeInTheDocument();
    expect(screen.queryByLabelText("用户名")).not.toBeInTheDocument();
    expect(screen.getByTestId("pathname").textContent).toBe("/tasks");
  });

  const RETRY_OUTCOMES = [
    {
      title: "recovers to the original page when the retry succeeds",
      respond: () => json(200, ME),
      outcome: () => {
        expect(screen.getByRole("heading", { name: "任务" })).toBeInTheDocument();
        expect(screen.getByTestId("pathname").textContent).toBe("/tasks");
      },
    },
    {
      title: "keeps the failure screen when the retry fails again",
      respond: () => json(500, SERVER_ERROR),
      outcome: () => {
        expect(screen.getByText("连接失败")).toBeInTheDocument();
        expect(screen.getByText("服务器错误: 数据库不可用")).toBeInTheDocument();
        expect(screen.getByRole("button", { name: "重试" })).toBeInTheDocument();
        expect(screen.queryByLabelText("用户名")).not.toBeInTheDocument();
      },
    },
  ];

  it.each(RETRY_OUTCOMES)("retry shows loading and then $title", async ({ respond, outcome }) => {
    let meRespond: () => unknown = () => json(500, SERVER_ERROR);
    renderWithMe("/tasks", () => meRespond());
    expect(await screen.findByText("连接失败")).toBeInTheDocument();

    let release: (value: unknown) => void = () => undefined;
    meRespond = () => new Promise((resolve) => {
      release = resolve;
    });
    fireEvent.click(screen.getByRole("button", { name: "重试" }));
    await waitFor(() => expect(screen.getByText("正在加载")).toBeInTheDocument());
    expect(screen.queryByText("连接失败")).not.toBeInTheDocument();

    await act(async () => {
      release(respond());
    });
    await waitFor(outcome);
  });

  it("keeps /login directly reachable when me returns 401", async () => {
    renderWithMe("/login", () => json(401, UNAUTHENTICATED));
    expect(await screen.findByLabelText("用户名")).toBeInTheDocument();
    expect(screen.queryByText("连接失败")).not.toBeInTheDocument();
    expect(screen.getByTestId("pathname").textContent).toBe("/login");
  });
});

describe("login redirect keeps the query string", () => {
  const LOCATE = "/files?locate_id=7&locate_history_id=9";

  it("stores pathname and search in state.from when redirecting to /login", async () => {
    renderWithMe(LOCATE, () => json(401, UNAUTHENTICATED));
    expect(await screen.findByLabelText("用户名")).toBeInTheDocument();
    expect(screen.getByTestId("pathname").textContent).toBe("/login");
    expect(screen.getByTestId("from").textContent).toBe(LOCATE);
  });

  it("falls back to /tasks when the protected URL is protocol-relative", async () => {
    renderWithMe("//evil.example/files?locate_id=12", () => json(401, UNAUTHENTICATED));
    expect(await screen.findByLabelText("用户名")).toBeInTheDocument();
    expect(screen.getByTestId("pathname").textContent).toBe("/login");
    expect(screen.getByTestId("from").textContent).toBe("/tasks");
  });

  it("returns to the original locate URL after login and the files page consumes it", async () => {
    renderWithAuth(LOCATE, () => json(401, UNAUTHENTICATED), () => json(200, ME));
    expect(await screen.findByLabelText("用户名")).toBeInTheDocument();
    submitLogin("admin", "pw");
    await waitFor(() => expect(screen.getByTestId("pathname").textContent).toBe("/files"));
    expect(screen.getByTestId("search").textContent).toBe("?locate_id=7&locate_history_id=9");
    await waitFor(() => {
      const locateRequest = mockFetch.mock.calls
        .map(([url]) => String(url))
        .find((url) => url.startsWith("/api/v2/files?"));
      expect(locateRequest).toContain("locate_id=7");
      expect(locateRequest).toContain("locate_history_id=9");
    });
  });
});

describe("websocket 4401 wiring", () => {
  class QuietSocket {
    static OPEN = 1;
    onopen: (() => void) | null = null;
    onmessage: ((event: { data: string }) => void) | null = null;
    onclose: ((event: { code: number }) => void) | null = null;
    readyState = 0;
    send = jest.fn();
    close = jest.fn();
  }

  let sockets: QuietSocket[] = [];
  const OriginalWebSocket = (global as Record<string, unknown>).WebSocket;

  beforeEach(() => {
    sockets = [];
    (global as Record<string, unknown>).WebSocket = class extends QuietSocket {
      constructor() {
        super();
        sockets.push(this);
      }
    };
  });

  afterEach(() => {
    (global as Record<string, unknown>).WebSocket = OriginalWebSocket;
  });

  it("clears the user and shows the login page when the tasks page socket closes with 4401", async () => {
    renderWithMe("/tasks", () => json(200, ME));
    await waitFor(() => expect(screen.getByRole("heading", { name: "任务" })).toBeInTheDocument());
    await waitFor(() => expect(sockets).toHaveLength(1));

    await act(async () => {
      sockets[0].onclose?.({ code: 4401 });
    });
    await waitFor(() => expect(screen.getByLabelText("用户名")).toBeInTheDocument());
    expect(screen.queryByRole("heading", { name: "任务" })).not.toBeInTheDocument();
    expect(screen.getByTestId("pathname").textContent).toBe("/login");
    expect(sockets).toHaveLength(1);
  });
});

describe("batch-3 routes", () => {
  it("renders the profile page for authenticated users", async () => {
    renderAt("/profile");
    await waitFor(() => {
      expect(screen.getByRole("heading", { name: "用户设置" })).toBeInTheDocument();
    });
  });

  it("renders admin pages for admins", async () => {
    renderAt("/users");
    await waitFor(() => {
      expect(screen.getByRole("heading", { name: "用户管理" })).toBeInTheDocument();
    });
  });

  it("renders the settings page for admins", async () => {
    renderAt("/settings");
    await waitFor(() => {
      expect(screen.getByRole("heading", { name: "系统设置" })).toBeInTheDocument();
    });
  });

  it.each([
    ["/settings/basic", "基础设置"],
    ["/settings/aria2", "aria2 后端"],
    ["/settings/pack", "打包设置"],
    ["/settings/realtime", "实时连接"],
    ["/settings/tracker", "Tracker 列表"],
    ["/settings/security", "安全与限流"],
  ])("renders settings deep link %s", async (path, heading) => {
    renderAt(path);
    expect(await screen.findByRole("heading", { name: heading, level: 2 })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: heading })).toHaveAttribute("aria-current", "page");
  });

  it("renders the storage page for admins", async () => {
    renderAt("/storage");
    await waitFor(() => {
      expect(screen.getByRole("heading", { name: "存储管理" })).toBeInTheDocument();
    });
  });

  it("opens monitoring from the admin route and surfaces permission errors", async () => {
    renderAt("/monitoring");
    expect(await screen.findByRole("heading", { name: "系统监控" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "系统监控" })).toHaveAttribute("href", "/monitoring");
    await waitFor(() => expect(screen.getAllByText(/没有执行该操作的权限/)).toHaveLength(2));
  });

  it("hides monitoring from regular users and skips privileged requests", async () => {
    renderAt("/monitoring", { ...ME, is_admin: false });
    expect(await screen.findByRole("heading", { name: "任务" })).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "系统监控" })).not.toBeInTheDocument();
    expect(mockFetch.mock.calls.some(([url]) => /\/system\/(metrics|logs)/.test(url))).toBe(false);
  });

  it("renders the disk orphan page for admins", async () => {
    renderAt("/storage/orphans");
    await waitFor(() => {
      expect(screen.getByRole("heading", { name: "未登记文件" })).toBeInTheDocument();
    });
  });

  it("redirects non-admin users from /storage/orphans to /tasks", async () => {
    renderAt("/storage/orphans", { ...ME, is_admin: false });
    expect(await screen.findByRole("heading", { name: "任务" })).toBeInTheDocument();
    const adminRequests = mockFetch.mock.calls.map(([url]) => String(url)).filter((url) =>
      url.startsWith("/api/v2/storage/disk-orphans"),
    );
    expect(adminRequests).toEqual([]);
  });

  it("redirects non-admin users from settings without administrator data requests", async () => {
    renderAt("/settings/security", { ...ME, is_admin: false });
    expect(await screen.findByRole("heading", { name: "任务" })).toBeInTheDocument();
    const adminRequests = mockFetch.mock.calls.map(([url]) => String(url)).filter((url) =>
      url.startsWith("/api/v2/settings")
      || url.startsWith("/api/v2/trackers")
      || url === "/api/v2/stats/machine"
      || url === "/api/v2/credentials/invalidate"
    );
    expect(adminRequests).toEqual([]);
  });

  it("redirects non-admin users from /users to /tasks", async () => {
    renderAt("/users", { ...ME, is_admin: false });
    await waitFor(() => {
      expect(screen.getByRole("heading", { name: "任务" })).toBeInTheDocument();
    });
    expect(mockFetch.mock.calls.find(([url]) => url.includes("/api/v2/users"))).toBeUndefined();
  });
});
