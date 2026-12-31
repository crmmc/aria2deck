import { readFileSync } from "node:fs";
import { resolve } from "node:path";

import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { AppProviders } from "@/app/providers";
import { TasksPage } from "@/features/tasks/TasksPage";
import type { TaskResponse, TaskStatsResponse, UserResponse } from "@/shared/api/types";

const mockFetch = jest.fn();
global.fetch = mockFetch as unknown as typeof fetch;

type PageSocket = {
  onopen: (() => void) | null;
  onmessage: ((event: { data: string }) => void) | null;
  onclose: ((event: { code: number }) => void) | null;
  readyState: number;
  send: jest.Mock;
  close: jest.Mock;
};

let pageSockets: PageSocket[] = [];

class ControlledWebSocket {
  static OPEN = 1;
  onopen: (() => void) | null = null;
  onmessage: ((event: { data: string }) => void) | null = null;
  onclose: ((event: { code: number }) => void) | null = null;
  readyState = 0;
  send = jest.fn();
  close = jest.fn();

  constructor() {
    pageSockets.push(this);
  }
}

const ME: UserResponse = {
  status: "active",
  id: 1, username: "admin", is_admin: true, quota_bytes: 1,
  is_initial_password: false, pending_delete: false,
  used_bytes: 0, reserved_bytes: 0, available_bytes: 1,
};

function task(id: number, status: TaskResponse["status"] = "active", overrides: Partial<TaskResponse> = {}): TaskResponse {
  return {
    id, status, status_label: "下载中", name: `task-${id}.bin`, uri: `https://example.com/${id}.bin`,
    total_bytes: 100, completed_bytes: 40, download_speed: 10, upload_speed: 0,
    peer_count: 0, connection_count: 1, files: [], observation_fresh: true,
    reserved_bytes: 0, error_code: null, error_message: "", retryable: true,
    created_at_ms: id, updated_at_ms: id, finished_at_ms: null,
    ...overrides,
  };
}

const STATS: TaskStatsResponse = {
  counts: { queued: 0, active: 1, waiting: 0, paused: 0, completed: 0, failed: 0, cancelled: 0, expired: 0 },
  total: 1, download_speed: 100, upload_speed: 0,
  quota: { quota_bytes: 0, used_bytes: 0, reserved_bytes: 0, available_bytes: 0, limited: false },
  disk: { total_bytes: 1000, used_bytes: 100, reserved_bytes: 50, available_bytes: 850, limited: false },
};

function json(status: number, body: unknown): unknown {
  return { status, ok: status >= 200 && status < 300, json: () => Promise.resolve(body) };
}

function tasksEnvelope(tasks: TaskResponse[]): unknown {
  return { items: tasks, total: tasks.length, page: 1, page_size: 100, next_cursor: null };
}

function setup(
  tasks: TaskResponse[] = [task(1), task(2, "failed")],
  listResponse: (url: string, tasks: TaskResponse[]) => unknown = (_url, selected) => tasksEnvelope(selected),
): void {
  mockFetch.mockReset();
  window.localStorage.clear();
  mockFetch.mockImplementation(async (url: string, init?: { method?: string; body?: string }) => {
    if (url === "/api/v2/auth/me") return json(200, ME);
    if (url === "/api/v2/public/site-info") {
      return json(200, { site_title: "Aria2Deck", ws_reconnect_max_delay_seconds: 30, ws_reconnect_jitter_seconds: 1, ws_reconnect_factor: 2 });
    }
    if (url === "/api/v2/tasks/stats") return json(200, STATS);
    if (url.startsWith("/api/v2/tasks") && (!init?.method || init.method === "GET")) {
      // 真实后端按 status 参数过滤：mock 也必须遵守，否则测不出「初始只取管线任务」。
      const requested = new URLSearchParams(String(url).split("?")[1] ?? "").getAll("status");
      const selected = requested.length ? tasks.filter((item) => requested.includes(item.status)) : tasks;
      return json(200, listResponse(String(url), selected));
    }
    return json(404, { error: { code: "not_found", message: "未找到" } });
  });
}

function renderPageAt(initialEntry = "/tasks") {
  return render(
    <MemoryRouter initialEntries={[initialEntry]}>
      <AppProviders>
        <TasksPage />
      </AppProviders>
    </MemoryRouter>,
  );
}

function renderPage() {
  return render(
    <MemoryRouter initialEntries={["/tasks"]}>
      <AppProviders>
        <TasksPage />
      </AppProviders>
    </MemoryRouter>,
  );
}

async function renderWithTasks(tasks?: TaskResponse[]) {
  setup(tasks);
  const view = renderPage();
  await screen.findByText("暂无活动任务", undefined, { timeout: 3000 }).catch(() => undefined);
  await waitFor(() => expect(screen.getByText("管理您的下载")).toBeInTheDocument());
  await waitFor(() => expect(document.querySelectorAll(".task-card-inner").length).toBeGreaterThan(0));
  return view;
}

describe("TasksPage（V1 任务页）", () => {
  let originalShowModal: HTMLDialogElement["showModal"] | undefined;
  let originalClose: HTMLDialogElement["close"] | undefined;

  beforeEach(() => {
    pageSockets = [];
    (global as unknown as { WebSocket: unknown }).WebSocket = ControlledWebSocket;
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
    delete (global as unknown as { WebSocket?: unknown }).WebSocket;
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

  it("加载当前视图任务并渲染卡片（初始加载只取管线任务）", async () => {
    await renderWithTasks();
    expect(screen.getByText("task-1.bin")).toBeInTheDocument();
    // 初始加载只取管线状态，终态任务不在任务页显示。
    expect(screen.queryByText("task-2.bin")).not.toBeInTheDocument();
    // 统计：disk 口径（C26）。
    expect(screen.getByText("存储空间").parentElement?.textContent).toContain("850.0 B");
  });

  
  
  it("首页不带游标，后续页携带上一页游标直到 null", async () => {
    let page = 0;
    setup(
      [task(1), task(2), task(3)],
      (_url, selected) => {
        page += 1;
        return {
          items: [selected[page - 1]],
          total: 3,
          page,
          page_size: 100,
          next_cursor: page < 3 ? `${page}:${page}` : null,
        };
      },
    );
    renderPage();
    await waitFor(() => expect(document.querySelectorAll(".task-card-inner")).toHaveLength(3));
    const urls = mockFetch.mock.calls
      .map(([url]) => String(url))
      .filter((url) => url.startsWith("/api/v2/tasks?") && url.includes("page_size=100"));
    expect(urls).toHaveLength(3);
    expect(urls[0]).not.toContain("cursor=");
    expect(urls[1]).toContain("cursor=1%3A1");
    expect(urls[2]).toContain("cursor=2%3A2");
  });

  it("搜索过滤任务", async () => {
    // task-2 必须先是 active 可见状态，负断言才有意义（默认 failed 根本进不了列表）
    await renderWithTasks([task(1), task(2, "active")]);
    expect(screen.getByText("task-2.bin")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("搜索任务"), { target: { value: "task-1" } });
    await waitFor(() => {
      expect(screen.getByText("task-1.bin")).toBeInTheDocument();
      expect(screen.queryByText("task-2.bin")).not.toBeInTheDocument();
    });
  });


  it("按下载进度排序", async () => {
    await renderWithTasks([
      task(1, "active", { completed_bytes: 10 }),
      task(2, "active", { completed_bytes: 90, name: "bbb.bin" }),
    ]);
    fireEvent.change(screen.getByLabelText("任务排序"), { target: { value: "progress" } });
    await waitFor(() => {
      const cards = document.querySelectorAll(".task-card-inner .task-name");
      expect(cards[0].textContent).toContain("bbb.bin");
    });
  });

  it("全选后批量取消（确认框→成功提示）", async () => {
    await renderWithTasks([task(1), task(2)]);
    mockFetch.mockImplementation(async (url: string, init?: { method?: string; body?: string }) => {
      if (url === "/api/v2/tasks/stats") return json(200, STATS);
      if (url === "/api/v2/tasks/cancel") {
        const body = JSON.parse(init?.body ?? "{}");
        return json(200, {
          items: body.task_ids.map((id: number) => ({ accepted: true, task: task(id), outcome: null, error: null, stop_confirmed: true })),
          accepted_count: body.task_ids.length,
          rejected_count: 0,
        });
      }
      return json(200, tasksEnvelope([task(1), task(2)]));
    });
    fireEvent.click(screen.getByLabelText("选择全部可见任务"));
    fireEvent.click(screen.getByRole("button", { name: "取消下载" }));
    const dialog = await screen.findByRole("dialog", undefined, { timeout: 3000 });
    expect(dialog).toHaveTextContent("确定要取消选中的 2 个任务吗？");
    // V1 原貌：批量取消确认框的确认按钮文案也是「取消」（cancelText 缺省 + confirmText="取消"）。
    const buttons = within(dialog).getAllByRole("button", { name: "取消" });
    fireEvent.click(buttons[buttons.length - 1]);
    await waitFor(() => {
      expect(screen.getByText("已取消 2 个任务")).toBeInTheDocument();
    });
  });

  it("单条创建成功清空输入并提示", async () => {
    await renderWithTasks();
    mockFetch.mockImplementation(async (url: string, init?: { method?: string; body?: string }) => {
      if (url === "/api/v2/tasks/stats") return json(200, STATS);
      if (url === "/api/v2/tasks" && init?.method === "POST") {
        return json(200, { items: [{ accepted: true, task: task(9), outcome: null, error: null, stop_confirmed: null }], accepted_count: 1, rejected_count: 0 });
      }
      return json(200, tasksEnvelope([]));
    });
    const input = screen.getByLabelText("下载链接");
    fireEvent.change(input, { target: { value: "https://example.com/x.bin" } });
    fireEvent.click(screen.getByRole("button", { name: "+ 添加任务" }));
    await screen.findByText("任务已提交");
    await waitFor(() => expect((input as HTMLInputElement).value).toBe(""));
  });

  it("创建遇 502 显示『提交结果暂无法确认』", async () => {
    await renderWithTasks();
    mockFetch.mockImplementation(async (url: string, init?: { method?: string }) => {
      if (url === "/api/v2/tasks/stats") return json(200, STATS);
      if (url === "/api/v2/tasks" && init?.method === "POST") {
        return json(502, { error: { code: "upstream", message: "上游失败" } });
      }
      return json(200, tasksEnvelope([]));
    });
    fireEvent.change(screen.getByLabelText("下载链接"), { target: { value: "https://a/b" } });
    fireEvent.click(screen.getByRole("button", { name: "+ 添加任务" }));
    await screen.findByText("提交结果暂无法确认，请刷新任务列表");
  });

  
  
  it("WS task_update 帧更新列表并提示完成", async () => {
    await renderWithTasks([task(1, "active")]);
    const socket = pageSockets[pageSockets.length - 1];
    act(() => {
      socket.onopen?.();
      socket.onmessage?.({
        data: JSON.stringify({ type: "task_update", task: task(1, "completed", { status_label: "已完成" }) }),
      });
    });
    await screen.findByText("task-1.bin 下载完成");
    expect(screen.queryByText("task-1.bin")).not.toBeInTheDocument();
  });


  it("上传非种子文件给出错误提示", async () => {
    await renderWithTasks();
    const fileInput = screen.getByLabelText("上传种子文件");
    fireEvent.change(fileInput, { target: { files: [new File(["x"], "x.txt")] } });
    await screen.findByText("请选择 .torrent 文件");
  });

  it("分段数量来自完整会话数据，筛选搜索排序不重建无关节点", async () => {
    await renderWithTasks([task(1, "active")]);
    const socket = pageSockets[pageSockets.length - 1];
    act(() => {
      socket.onmessage?.({
        data: JSON.stringify({ type: "task_update", task: task(2, "paused") }),
      });
    });

    expect(await screen.findByRole("tab", { name: "当前任务 2" })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "进行中 2" })).toBeInTheDocument();
    const header = document.querySelector(".page-header");
    const stats = document.querySelector(".transmission-card");
    const section = document.querySelector("section[aria-label='任务列表']");

    fireEvent.change(screen.getByLabelText("任务排序"), { target: { value: "progress" } });
    fireEvent.click(screen.getByRole("tab", { name: "进行中 2" }));
    expect(screen.getByText("task-1.bin")).toBeInTheDocument();
    expect(screen.getByText("task-2.bin")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("搜索任务"), { target: { value: "无命中" } });
    await screen.findByText("暂无活动任务");

    expect(screen.getByRole("tab", { name: "当前任务 2" })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "进行中 2" })).toBeInTheDocument();
    expect(document.querySelector(".page-header")).toBe(header);
    expect(document.querySelector(".transmission-card")).toBe(stats);
    expect(document.querySelector("section[aria-label='任务列表']")).toBe(section);
  });

  it("清除任务搜索保留焦点且不重新请求列表", async () => {
    await renderWithTasks([task(1), task(2)]);
    const listCalls = () => mockFetch.mock.calls.filter(([url, init]) =>
      String(url).startsWith("/api/v2/tasks?") && (!init?.method || init.method === "GET"),
    ).length;
    const before = listCalls();
    const input = screen.getByLabelText("搜索任务");

    fireEvent.change(input, { target: { value: "task-1" } });
    expect(screen.queryByText("task-2.bin")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "清空任务搜索" }));

    expect(input).toHaveValue("");
    expect(input).toHaveFocus();
    expect(screen.getByText("task-2.bin")).toBeInTheDocument();
    expect(listCalls()).toBe(before);
  });

});


describe("A1 task query", () => {
  beforeEach(() => {
    pageSockets = [];
    (global as unknown as { WebSocket: unknown }).WebSocket = ControlledWebSocket;
  });

  afterEach(() => {
    delete (global as unknown as { WebSocket?: unknown }).WebSocket;
  });

  it("task query 命中当前任务时高亮并只滚动一次，WS 帧不重复滚动", async () => {
    const scroll = jest.fn();
    Object.defineProperty(HTMLElement.prototype, "scrollIntoView", { configurable: true, value: scroll });
    setup([task(7)]);
    renderPageAt("/tasks?task=7");
    await waitFor(() => expect(document.getElementById("task-7")).toHaveClass("follow-target"));
    expect(scroll).toHaveBeenCalledTimes(1);
    const socket = pageSockets[pageSockets.length - 1];
    // 连发 3 帧进度更新：任务对象逐帧换新引用，滚动不重复。
    for (const updated_at_ms of [101, 102, 103]) {
      act(() => {
        socket.onmessage?.({
          data: JSON.stringify({ type: "task_update", task: task(7, "active", { updated_at_ms }) }),
        });
      });
    }
    await waitFor(() => expect(document.getElementById("task-7")).toHaveClass("follow-target"));
    expect(scroll).toHaveBeenCalledTimes(1);
    Reflect.deleteProperty(HTMLElement.prototype, "scrollIntoView");
  });

  it("follow-target 类有可见的高亮样式规则", () => {
    const css = readFileSync(resolve(__dirname, "../../../src/styles/legacy/07-tasks.css"), "utf8");
    const rule = css.match(/(?:^|\n)\.task-card-inner\.follow-target\s*\{([^}]*)\}/)?.[1];
    expect(rule).toMatch(/outline:\s*2px solid var\(--primary\);/);
    expect(rule).toMatch(/outline-offset:\s*-2px;/);
  });

  it("torrent-wizard 容器规则：选择弹窗与向导共用可见框、尺寸与两行网格", () => {
    const tasks = readFileSync(resolve(__dirname, "../../../src/styles/legacy/07-tasks.css"), "utf8");
    const rule = tasks.match(/(?:^|\n)\.torrent-wizard\s*\{([^}]*)\}/)?.[1];
    expect(rule).toMatch(/width:\s*min\(1180px, 100%\);/);
    expect(rule).toMatch(/height:\s*min\(820px, calc\(100vh - 48px\)\);/);
    expect(rule).toMatch(/grid-template-rows:\s*auto minmax\(0, 1fr\);/);
    const components = readFileSync(resolve(__dirname, "../../../src/styles/legacy/06-components.css"), "utf8");
    const framed = [...components.matchAll(/([^{}]+)\{([^}]*)\}/g)]
      .find(([, selectors, body]) => selectors?.includes(".torrent-wizard,") === true && body?.includes("backdrop-filter") === true);
    expect(framed?.[1]).toMatch(/\.torrent-wizard,/);
    expect(framed?.[2]).toMatch(/border-radius:\s*26px;/);
  });

  it("modal-close-btn 关闭图标用 danger 色，hover 只靠背景区分", () => {
    const css = readFileSync(resolve(__dirname, "../../../src/styles/legacy/07-tasks.css"), "utf8");
    const rule = css.match(/(?:^|\n)\.modal-close-btn\s*\{([^}]*)\}/)?.[1];
    const hover = css.match(/\.modal-close-btn:hover\s*\{([^}]*)\}/)?.[1];
    expect(rule).toMatch(/color:\s*var\(--danger\);/);
    expect(rule).toMatch(/position:\s*absolute;/);
    expect(rule).toMatch(/top:\s*16px;/);
    expect(rule).toMatch(/right:\s*16px;/);
    expect(hover).toMatch(/color:\s*var\(--danger\);/);
  });

  it("弹窗关闭按钮固定在可见框右上角，头部为按钮预留空间", () => {
    const tasks = readFileSync(resolve(__dirname, "../../../src/styles/legacy/07-tasks.css"), "utf8");
    const components = readFileSync(resolve(__dirname, "../../../src/styles/legacy/06-components.css"), "utf8");
    const wizardHeader = tasks.match(/(?:^|\n)\.torrent-wizard-header\s*\{([^}]*)\}/)?.[1];
    const adminHead = components.match(/(?:^|\n)\.admin-dialog-content \.dialog-head\s*\{([^}]*)\}/)?.[1];
    const adminClose = components.match(
      /(?:^|\n)\.dialog-head \.icon-btn\s*\{([^}]*)\}/,
    )?.[1];
    expect(wizardHeader).toMatch(/padding:\s*18px 66px 18px 22px;/);
    expect(adminHead).toMatch(/padding:\s*0 64px 0 20px;/);
    expect(adminClose).toMatch(/position:\s*absolute;/);
    expect(adminClose).toMatch(/top:\s*16px;/);
    expect(adminClose).toMatch(/right:\s*16px;/);
  });

  it("移动端选择弹窗保留全宽搜索框，文件树表头与层级行共用列布局", () => {
    const tasks = readFileSync(resolve(__dirname, "../../../src/styles/legacy/07-tasks.css"), "utf8");
    const mobile = tasks.slice(tasks.indexOf("@media (max-width: 820px)"));
    const toolbar = tasks.match(/(?:^|\n)\.torrent-toolbar\s*\{([^}]*)\}/)?.[1];
    const sharedRow = tasks.match(/(?:\.torrent-tree-head,)\s*\n\.torrent-tree-row\s*\{([^}]*)\}/)?.[1];
    const collapseAll = tasks.match(/(?:^|\n)\.torrent-tree-collapse-all\s*\{([^}]*)\}/)?.[1];
    const header = mobile.match(/(?:^|\n)\s*\.torrent-wizard-header\s*\{([^}]*)\}/)?.[1];
    const panel = mobile.match(/(?:^|\n)\s*\.torrent-wizard-panel\s*\{([^}]*)\}/)?.[1];
    expect(toolbar).toMatch(/display:\s*block;/);
    expect(sharedRow).toMatch(/grid-template-columns:\s*28px 28px minmax\(0, 1fr\) 110px;/);
    expect(collapseAll).toMatch(/width:\s*100%;/);
    expect(header).toMatch(/padding:\s*14px 56px 12px 16px;/);
    expect(panel).toMatch(/gap:\s*8px;/);
  });

  it("文件树复选框三态使用固定居中盒，符号变化不产生位置偏移", () => {
    const tasks = readFileSync(resolve(__dirname, "../../../src/styles/legacy/07-tasks.css"), "utf8");
    const button = tasks.match(/(?:^|\n)\.torrent-check-button\s*\{([^}]*)\}/)?.[1];
    const check = tasks.match(/(?:^|\n)\.torrent-check\s*\{([^}]*)\}/)?.[1];
    const dash = tasks.match(/(?:^|\n)\.torrent-check-dash\s*\{([^}]*)\}/)?.[1];
    expect(button).toMatch(/display:\s*inline-flex;/);
    expect(button).toMatch(/align-items:\s*center;/);
    expect(button).toMatch(/justify-content:\s*center;/);
    expect(button).toMatch(/line-height:\s*0;/);
    expect(check).toMatch(/justify-content:\s*center;/);
    expect(check).toMatch(/line-height:\s*1;/);
    expect(dash).toMatch(/width:\s*8px;/);
    expect(dash).toMatch(/height:\s*2px;/);
    expect(dash).toMatch(/background:\s*currentColor;/);
  });

  it("task query 未命中时提示 BT 任务已结束", async () => {
    setup([]);
    renderPageAt("/tasks?task=99");
    expect(await screen.findByText("BT 任务已结束")).toBeInTheDocument();
  });

  it("无 task query 时不渲染提示", async () => {
    setup([task(1)]);
    renderPage();
    await screen.findByText("task-1.bin");
    expect(screen.queryByText("BT 任务已结束")).not.toBeInTheDocument();
  });
});

describe("TasksPage G4.7 分页取消", () => {
  beforeEach(() => {
    pageSockets = [];
    (global as unknown as { WebSocket: unknown }).WebSocket = ControlledWebSocket;
  });

  afterEach(() => {
    delete (global as unknown as { WebSocket?: unknown }).WebSocket;
  });

  it("G4.7 第 2 页在途时离开页面，第 3 页起请求数为 0", async () => {
    const pending: { resolve: (value: unknown) => void }[] = [];
    let page = 0;
    setup(
      [task(1), task(2), task(3)],
      (_url, selected) => {
        page += 1;
        if (page === 2) {
          return new Promise((resolve) => {
            pending.push({ resolve });
          });
        }
        return {
          items: [selected[page - 1]],
          total: 3,
          page,
          page_size: 100,
          next_cursor: page < 3 ? `${page}:${page}` : null,
        };
      },
    );
    const view = renderPage();
    await waitFor(() => expect(page).toBe(2));
    view.unmount();
    // 页面已卸载：释放第 2 页响应后，剩余分页不得再发出。
    pending[0].resolve({ items: [task(2)], total: 3, page: 2, page_size: 100, next_cursor: "2:2" });
    await act(async () => {
      await Promise.resolve();
    });
    const urls = mockFetch.mock.calls.map(([url]) => String(url));
    expect(urls.filter((url) => url.startsWith("/api/v2/tasks?"))).toHaveLength(2);
  });
});
