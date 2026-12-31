import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { useState } from "react";
import { MemoryRouter } from "react-router-dom";

import { AppProviders } from "@/app/providers";
import * as toastContext from "@/shared/components/toast-context";
import { taskCommands } from "@/shared/lib/commands";
import * as clipboardLib from "@/shared/lib/clipboard";
import { MODAL_REQUEST_CLOSE_EVENT } from "@/shared/ui/modalClose";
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

function tasksEnvelope(items: TaskResponse[]): unknown {
  return { items, total: items.length, page: 1, page_size: 100, next_cursor: null };
}

type Handler = (url: string, init?: { method?: string; body?: string }) => unknown;

function setup(handler: Handler = () => undefined, tasks: TaskResponse[] = [task(1)]): void {
  mockFetch.mockReset();
  window.localStorage.clear();
  mockFetch.mockImplementation(async (url: string, init?: { method?: string; body?: string }) => {
    if (url === "/api/v2/auth/me") return json(200, ME);
    if (url === "/api/v2/public/site-info") return json(200, { site_title: "Aria2Deck" });
    if (url === "/api/v2/tasks/stats") return json(200, STATS);
    const custom = handler(url, init);
    if (custom !== undefined) {
      if (typeof custom === "object" && custom !== null && "status" in custom) return custom;
      return json(200, custom);
    }
    if (url.startsWith("/api/v2/tasks") && (!init?.method || init.method === "GET")) {
      return json(200, tasksEnvelope(tasks));
    }
    return json(404, { error: { code: "not_found", message: "未找到" } });
  });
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

async function renderWithTasks(tasks?: TaskResponse[], handler?: Handler) {
  setup(handler, tasks);
  const view = renderPage();
  await waitFor(() => expect(document.querySelectorAll(".task-card-inner").length).toBeGreaterThan(0));
  return view;
}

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

describe("TasksPage 加载与连接", () => {
  it("首次加载失败提示错误", async () => {
    mockFetch.mockReset();
    mockFetch.mockImplementation(async (url: string) => {
      if (url === "/api/v2/auth/me") return json(200, ME);
      if (url === "/api/v2/public/site-info") return json(200, { site_title: "Aria2Deck" });
      if (url === "/api/v2/tasks/stats") return json(200, STATS);
      return json(500, { error: { code: "internal", message: "服务器错误" } });
    });
    renderPage();
    expect(await screen.findByText("加载任务失败: 服务器错误")).toBeInTheDocument();
  });

  it("WS 连接后只由 hook 权威重读一次列表", async () => {
    await renderWithTasks([task(1)]);
    const before = mockFetch.mock.calls.filter(([url]) => String(url).startsWith("/api/v2/tasks?")).length;
    const socket = pageSockets[pageSockets.length - 1];
    act(() => {
      socket.onopen?.();
    });
    await waitFor(() => {
      const after = mockFetch.mock.calls.filter(([url]) => String(url).startsWith("/api/v2/tasks?")).length;
      expect(after).toBe(before + 1);
    });
  });

  it("忽略已删除任务的 WS 更新帧", async () => {
    await renderWithTasks([task(1)]);
    // 先通过单条删除把任务加入 deletedTaskIds。
    mockFetch.mockImplementation(async (url: string, init?: { method?: string; body?: string }) => {
      if (url === "/api/v2/auth/me") return json(200, ME);
      if (url === "/api/v2/public/site-info") return json(200, { site_title: "Aria2Deck" });
      if (url === "/api/v2/tasks/stats") return json(200, STATS);
      if (url === "/api/v2/tasks/cancel" && init?.method === "POST") {
        return json(200, {
          items: [{ accepted: true, task: task(1), outcome: null, error: null, stop_confirmed: true }],
          accepted_count: 1,
          rejected_count: 0,
        });
      }
      return json(200, tasksEnvelope([task(1)]));
    });
    fireEvent.click(screen.getAllByRole("button", { name: "取消" })[0]);
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "取消下载" }));
    await waitFor(() => expect(screen.queryByText("task-1.bin")).not.toBeInTheDocument());

    const socket = pageSockets[pageSockets.length - 1];
    act(() => {
      socket.onopen?.();
      socket.onmessage?.({
        data: JSON.stringify({ type: "task_update", task: task(1, "active", { updated_at_ms: 999 }) }),
      });
    });
    // 已删除任务不应被 WS 帧复活。
    expect(screen.queryByText("task-1.bin")).not.toBeInTheDocument();
  });
});

describe("TasksPage 单条操作", () => {
  it("取消下载：确认后调用取消端点并移除任务", async () => {
    await renderWithTasks([task(1)], () => undefined);
    mockFetch.mockImplementation(async (url: string, init?: { method?: string }) => {
      if (url === "/api/v2/auth/me") return json(200, ME);
      if (url === "/api/v2/public/site-info") return json(200, { site_title: "Aria2Deck" });
      if (url === "/api/v2/tasks/stats") return json(200, STATS);
      if (url === "/api/v2/tasks/cancel" && init?.method === "POST") {
        return json(200, {
          items: [{ accepted: true, task: task(1), outcome: null, error: null, stop_confirmed: true }],
          accepted_count: 1,
          rejected_count: 0,
        });
      }
      return json(200, tasksEnvelope([task(1)]));
    });
    fireEvent.click(screen.getByRole("button", { name: "取消" }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent('确定要取消下载 "task-1.bin" 吗？');
    fireEvent.click(within(dialog).getByRole("button", { name: "取消下载" }));
    await waitFor(() => expect(screen.queryByText("task-1.bin")).not.toBeInTheDocument());
    const call = mockFetch.mock.calls.find(([url, init]) => url === "/api/v2/tasks/cancel" && init?.method === "POST");
    expect(JSON.parse(call![1].body as string)).toEqual({ task_ids: [1] });
  });

  it("取消确认被驳回时不发请求", async () => {
    await renderWithTasks([task(1)]);
    const before = mockFetch.mock.calls.length;
    fireEvent.click(screen.getByRole("button", { name: "取消" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "取消" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(mockFetch.mock.calls.length).toBe(before);
  });

  it("取消被业务拒绝时提示原因并保留任务", async () => {
    await renderWithTasks([task(1)]);
    mockFetch.mockImplementation(async (url: string, init?: { method?: string }) => {
      if (url === "/api/v2/auth/me") return json(200, ME);
      if (url === "/api/v2/public/site-info") return json(200, { site_title: "Aria2Deck" });
      if (url === "/api/v2/tasks/stats") return json(200, STATS);
      if (url === "/api/v2/tasks/cancel" && init?.method === "POST") {
        return json(200, {
          items: [{ accepted: false, task: null, outcome: null, error: { code: "denied", message: "任务已完成" }, stop_confirmed: null }],
          accepted_count: 0,
          rejected_count: 1,
        });
      }
      return json(200, tasksEnvelope([task(1)]));
    });
    fireEvent.click(screen.getByRole("button", { name: "取消" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "取消下载" }));
    expect(await screen.findByText("取消失败：任务已完成")).toBeInTheDocument();
    expect(screen.getByText("task-1.bin")).toBeInTheDocument();
  });

  it("取消请求抛错时提示错误", async () => {
    await renderWithTasks([task(1)]);
    mockFetch.mockImplementation(async (url: string, init?: { method?: string }) => {
      if (url === "/api/v2/auth/me") return json(200, ME);
      if (url === "/api/v2/public/site-info") return json(200, { site_title: "Aria2Deck" });
      if (url === "/api/v2/tasks/stats") return json(200, STATS);
      if (url === "/api/v2/tasks/cancel" && init?.method === "POST") {
        return json(500, { error: { code: "internal", message: "服务器错误" } });
      }
      return json(200, tasksEnvelope([task(1)]));
    });
    fireEvent.click(screen.getByRole("button", { name: "取消" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "取消下载" }));
    expect(await screen.findByText("取消失败：服务器错误")).toBeInTheDocument();
  });
});

describe("TasksPage 创建任务", () => {
  it("创建被业务拒绝时展示失败原因", async () => {
    await renderWithTasks();
    mockFetch.mockImplementation(async (url: string, init?: { method?: string }) => {
      if (url === "/api/v2/auth/me") return json(200, ME);
      if (url === "/api/v2/public/site-info") return json(200, { site_title: "Aria2Deck" });
      if (url === "/api/v2/tasks/stats") return json(200, STATS);
      if (url === "/api/v2/tasks" && init?.method === "POST") {
        return json(200, {
          items: [{ accepted: false, task: null, outcome: null, error: { code: "bad_uri", message: "链接无效" }, stop_confirmed: null }],
          accepted_count: 0,
          rejected_count: 1,
        });
      }
      return json(200, tasksEnvelope([]));
    });
    fireEvent.change(screen.getByLabelText("下载链接"), { target: { value: "ftp://bad" } });
    fireEvent.click(screen.getByRole("button", { name: "+ 添加任务" }));
    expect(await screen.findByText("链接无效")).toBeInTheDocument();
  });

  it("创建被拒绝且无失败明细时回退固定文案", async () => {
    await renderWithTasks();
    mockFetch.mockImplementation(async (url: string, init?: { method?: string }) => {
      if (url === "/api/v2/auth/me") return json(200, ME);
      if (url === "/api/v2/public/site-info") return json(200, { site_title: "Aria2Deck" });
      if (url === "/api/v2/tasks/stats") return json(200, STATS);
      if (url === "/api/v2/tasks" && init?.method === "POST") {
        return json(200, { items: [], accepted_count: 0, rejected_count: 0 });
      }
      return json(200, tasksEnvelope([]));
    });
    fireEvent.change(screen.getByLabelText("下载链接"), { target: { value: "ftp://bad" } });
    fireEvent.click(screen.getByRole("button", { name: "+ 添加任务" }));
    expect(await screen.findByText("提交失败")).toBeInTheDocument();
  });

  it("创建遇一般错误展示错误信息", async () => {
    await renderWithTasks();
    mockFetch.mockImplementation(async (url: string, init?: { method?: string }) => {
      if (url === "/api/v2/auth/me") return json(200, ME);
      if (url === "/api/v2/public/site-info") return json(200, { site_title: "Aria2Deck" });
      if (url === "/api/v2/tasks/stats") return json(200, STATS);
      if (url === "/api/v2/tasks" && init?.method === "POST") {
        return json(500, { error: { code: "internal", message: "服务器错误" } });
      }
      return json(200, tasksEnvelope([]));
    });
    fireEvent.change(screen.getByLabelText("下载链接"), { target: { value: "ftp://bad" } });
    fireEvent.click(screen.getByRole("button", { name: "+ 添加任务" }));
    expect(await screen.findByText("服务器错误")).toBeInTheDocument();
  });

  it("提交成功后列表刷新失败给出警告", async () => {
    await renderWithTasks();
    let postCount = 0;
    mockFetch.mockImplementation(async (url: string, init?: { method?: string }) => {
      if (url === "/api/v2/auth/me") return json(200, ME);
      if (url === "/api/v2/public/site-info") return json(200, { site_title: "Aria2Deck" });
      if (url === "/api/v2/tasks/stats") return json(200, STATS);
      if (url === "/api/v2/tasks" && init?.method === "POST") {
        postCount += 1;
        return json(200, {
          items: [{ accepted: true, task: task(9), outcome: null, error: null, stop_confirmed: null }],
          accepted_count: 1,
          rejected_count: 0,
        });
      }
      if (postCount > 0) return json(500, { error: { code: "internal", message: "刷新失败" } });
      return json(200, tasksEnvelope([]));
    });
    fireEvent.change(screen.getByLabelText("下载链接"), { target: { value: "https://a/b" } });
    fireEvent.click(screen.getByRole("button", { name: "+ 添加任务" }));
    expect(await screen.findByText("任务已提交，但列表刷新失败，请手动刷新")).toBeInTheDocument();
  });
});

describe("TasksPage 批量添加", () => {
  it("空输入提示至少一个链接", async () => {
    await renderWithTasks();
    fireEvent.click(screen.getByRole("button", { name: "批量添加" }));
    await screen.findByRole("dialog", { name: "批量添加任务" });
    fireEvent.click(screen.getByRole("button", { name: "添加任务" }));
    expect(await screen.findByText("请输入至少一个链接")).toBeInTheDocument();
  });

  it("超过 30 条提示上限", async () => {
    await renderWithTasks();
    fireEvent.click(screen.getByRole("button", { name: "批量添加" }));
    const textarea = await screen.findByLabelText("批量下载链接");
    const uris = Array.from({ length: 31 }, (_, i) => `https://a/${i}`).join("\n");
    fireEvent.change(textarea, { target: { value: uris } });
    fireEvent.click(screen.getByRole("button", { name: "添加任务" }));
    expect(await screen.findByText("一次最多添加 30 个任务")).toBeInTheDocument();
  });

  it("全部成功时提示并关闭弹窗", async () => {
    await renderWithTasks();
    fireEvent.click(screen.getByRole("button", { name: "批量添加" }));
    const textarea = await screen.findByLabelText("批量下载链接");
    fireEvent.change(textarea, { target: { value: "https://a/1\nhttps://a/2" } });
    mockFetch.mockImplementation(async (url: string, init?: { method?: string }) => {
      if (url === "/api/v2/auth/me") return json(200, ME);
      if (url === "/api/v2/public/site-info") return json(200, { site_title: "Aria2Deck" });
      if (url === "/api/v2/tasks/stats") return json(200, STATS);
      if (url === "/api/v2/tasks" && init?.method === "POST") {
        return json(200, {
          items: [
            { accepted: true, task: task(11), outcome: null, error: null, stop_confirmed: null },
            { accepted: true, task: task(12), outcome: null, error: null, stop_confirmed: null },
          ],
          accepted_count: 2,
          rejected_count: 0,
        });
      }
      return json(200, tasksEnvelope([]));
    });
    fireEvent.click(screen.getByRole("button", { name: "添加任务" }));
    expect(await screen.findByText("已提交 2 个任务")).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "批量添加任务" })).not.toBeInTheDocument());
  });

  it("502 时展示结果无法确认", async () => {
    await renderWithTasks();
    fireEvent.click(screen.getByRole("button", { name: "批量添加" }));
    const textarea = await screen.findByLabelText("批量下载链接");
    fireEvent.change(textarea, { target: { value: "https://a/1" } });
    mockFetch.mockImplementation(async (url: string, init?: { method?: string }) => {
      if (url === "/api/v2/auth/me") return json(200, ME);
      if (url === "/api/v2/public/site-info") return json(200, { site_title: "Aria2Deck" });
      if (url === "/api/v2/tasks/stats") return json(200, STATS);
      if (url === "/api/v2/tasks" && init?.method === "POST") {
        return json(502, { error: { code: "upstream", message: "上游失败" } });
      }
      return json(200, tasksEnvelope([]));
    });
    fireEvent.click(screen.getByRole("button", { name: "添加任务" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("提交结果暂无法确认，请刷新任务列表");
  });

  it("一般错误展示原始信息", async () => {
    await renderWithTasks();
    fireEvent.click(screen.getByRole("button", { name: "批量添加" }));
    const textarea = await screen.findByLabelText("批量下载链接");
    fireEvent.change(textarea, { target: { value: "https://a/1" } });
    mockFetch.mockImplementation(async (url: string, init?: { method?: string }) => {
      if (url === "/api/v2/auth/me") return json(200, ME);
      if (url === "/api/v2/public/site-info") return json(200, { site_title: "Aria2Deck" });
      if (url === "/api/v2/tasks/stats") return json(200, STATS);
      if (url === "/api/v2/tasks" && init?.method === "POST") {
        return json(500, { error: { code: "internal", message: "服务器错误" } });
      }
      return json(200, tasksEnvelope([]));
    });
    fireEvent.click(screen.getByRole("button", { name: "添加任务" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("服务器错误");
  });

  it("关闭按钮收起弹窗并清空输入", async () => {
    await renderWithTasks();
    fireEvent.click(screen.getByRole("button", { name: "批量添加" }));
    const textarea = await screen.findByLabelText("批量下载链接");
    fireEvent.change(textarea, { target: { value: "https://a/1" } });
    const dialog = await screen.findByRole("dialog", { name: "批量添加任务" });
    fireEvent.click(within(dialog).getByRole("button", { name: "取消" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "批量添加任务" })).not.toBeInTheDocument());
    fireEvent.click(screen.getByRole("button", { name: "批量添加" }));
    await waitFor(() => expect((screen.getByLabelText("批量下载链接") as HTMLTextAreaElement).value).toBe(""));
  });

  it("关闭按钮关闭弹窗（标题栏 X）", async () => {
    await renderWithTasks();
    fireEvent.click(screen.getByRole("button", { name: "批量添加" }));
    await screen.findByRole("dialog", { name: "批量添加任务" });
    fireEvent.click(screen.getByRole("button", { name: "关闭批量添加任务" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "批量添加任务" })).not.toBeInTheDocument());
  });
});

describe("TasksPage 批量取消", () => {
  it("全选后取消，部分失败给出警告", async () => {
    await renderWithTasks([task(1), task(2)]);
    mockFetch.mockImplementation(async (url: string, init?: { method?: string }) => {
      if (url === "/api/v2/auth/me") return json(200, ME);
      if (url === "/api/v2/public/site-info") return json(200, { site_title: "Aria2Deck" });
      if (url === "/api/v2/tasks/stats") return json(200, STATS);
      if (url === "/api/v2/tasks/cancel" && init?.method === "POST") {
        return json(200, {
          items: [
            { accepted: true, task: task(1), outcome: null, error: null, stop_confirmed: true },
            { accepted: false, task: null, outcome: null, error: { code: "denied", message: "已完成" }, stop_confirmed: null },
          ],
          accepted_count: 1,
          rejected_count: 1,
        });
      }
      return json(200, tasksEnvelope([task(1), task(2)]));
    });
    fireEvent.click(screen.getByLabelText("选择全部可见任务"));
    fireEvent.click(screen.getByRole("button", { name: "取消下载" }));
    const dialog = await screen.findByRole("dialog");
    const buttons = within(dialog).getAllByRole("button", { name: "取消" });
    fireEvent.click(buttons[buttons.length - 1]);
    expect(await screen.findByText("已取消 1 个任务，1 个取消失败")).toBeInTheDocument();
  });

  it("无选中时批量取消按钮不出现", async () => {
    await renderWithTasks([task(1)]);
    expect(screen.queryByRole("button", { name: "取消下载" })).not.toBeInTheDocument();
  });

  it("批量取消请求抛错时提示", async () => {
    await renderWithTasks([task(1), task(2)]);
    mockFetch.mockImplementation(async (url: string, init?: { method?: string }) => {
      if (url === "/api/v2/auth/me") return json(200, ME);
      if (url === "/api/v2/public/site-info") return json(200, { site_title: "Aria2Deck" });
      if (url === "/api/v2/tasks/stats") return json(200, STATS);
      if (url === "/api/v2/tasks/cancel" && init?.method === "POST") {
        return json(500, { error: { code: "internal", message: "服务器错误" } });
      }
      return json(200, tasksEnvelope([task(1), task(2)]));
    });
    fireEvent.click(screen.getByLabelText("选择全部可见任务"));
    fireEvent.click(screen.getByRole("button", { name: "取消下载" }));
    const dialog = await screen.findByRole("dialog");
    const buttons = within(dialog).getAllByRole("button", { name: "取消" });
    fireEvent.click(buttons[buttons.length - 1]);
    expect(await screen.findByText("批量取消失败：服务器错误")).toBeInTheDocument();
  });
});

describe("TasksPage 种子上传", () => {
  const PREVIEW = {
    info_hash: "abc123",
    name: "demo",
    total_size: 3072,
    files: [
      { index: 1, path: "demo/a.bin", size: 2048 },
      { index: 2, path: "demo/b.txt", size: 1024 },
    ],
    default_selection: [1, 2],
  };

  it("超过 10MB 的种子被拒绝并清空输入", async () => {
    await renderWithTasks();
    const input = screen.getByLabelText("上传种子文件") as HTMLInputElement;
    const big = new File([new Uint8Array(11 * 1024 * 1024)], "big.torrent", { type: "application/x-bittorrent" });
    Object.defineProperty(big, "size", { value: 11 * 1024 * 1024 });
    fireEvent.change(input, { target: { files: [big] } });
    expect(await screen.findByText("种子文件过大，最大支持 10 MB")).toBeInTheDocument();
    expect(input.value).toBe("");
  });

  it("未选择文件时不做任何处理", async () => {
    await renderWithTasks();
    const before = mockFetch.mock.calls.length;
    fireEvent.change(screen.getByLabelText("上传种子文件"), { target: { files: [] } });
    await act(async () => {
      await Promise.resolve();
    });
    expect(mockFetch.mock.calls.length).toBe(before);
  });

  it("上传有效种子后打开向导，取消后清空输入", async () => {
    await renderWithTasks(undefined, (url) => {
      if (url === "/api/v2/tasks/torrent/preview") return PREVIEW;
      return undefined;
    });
    const input = screen.getByLabelText("上传种子文件") as HTMLInputElement;
    const torrent = new File(["d4:infod4:name4:demoe"], "demo.torrent", { type: "application/x-bittorrent" });
    fireEvent.change(input, { target: { files: [torrent] } });

    const wizard = await screen.findByRole("dialog", { name: "添加 BT 下载任务" });
    expect(wizard).toHaveTextContent("a.bin");
    expect(within(wizard).queryByRole("checkbox")).toBeNull();

    fireEvent.click(within(wizard).getAllByRole("button", { name: "取消" })[0]);
    expect(screen.queryByRole("dialog", { name: "取消添加任务" })).toBeNull();
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "添加 BT 下载任务" })).not.toBeInTheDocument());
    expect(input.value).toBe("");
  });

  it("种子预览失败时把错误显示在表单错误区", async () => {
    await renderWithTasks(undefined, (url) => {
      if (url === "/api/v2/tasks/torrent/preview") {
        return json(500, { error: { code: "invalid_torrent", message: "种子解析失败" } });
      }
      return undefined;
    });
    const input = screen.getByLabelText("上传种子文件") as HTMLInputElement;
    const torrent = new File(["garbage"], "bad.torrent", { type: "application/x-bittorrent" });
    fireEvent.change(input, { target: { files: [torrent] } });
    expect(await screen.findByText("种子解析失败")).toBeInTheDocument();
    expect(input.value).toBe("");
  });

  it("重复种子用 warning Toast 提示，不占表单错误区（归档参考同款分支）", async () => {
    await renderWithTasks(undefined, (url) => {
      if (url === "/api/v2/tasks/torrent/preview") {
        return json(409, { error: { code: "duplicate_resource", message: "您已拥有此文件" } });
      }
      return undefined;
    });
    const input = screen.getByLabelText("上传种子文件") as HTMLInputElement;
    const torrent = new File(["d4:infod4:name4:demoe"], "demo.torrent", { type: "application/x-bittorrent" });
    fireEvent.change(input, { target: { files: [torrent] } });

    await waitFor(() => expect(screen.getAllByText("您已拥有此文件").length).toBeGreaterThan(0));
    // 错误��不应重复出现该文案：V1 只用 Toast。
    expect(document.querySelector(".form-error")).toBeNull();
    expect(input.value).toBe("");
  });

  it("种子向导创建成功后任务进入列表", async () => {
    setup((url) => {
      if (url === "/api/v2/tasks/torrent/preview") return PREVIEW;
      if (url === "/api/v2/tasks/torrent") {
        return { accepted: true, task: task(21, "queued"), outcome: "created", error: null, stop_confirmed: null };
      }
      return undefined;
    }, []);
    renderPage();
    await screen.findByText("管理您的下载");
    const input = screen.getByLabelText("上传种子文件") as HTMLInputElement;
    fireEvent.change(input, {
      target: { files: [new File(["d4:infod"], "demo.torrent", { type: "application/x-bittorrent" })] },
    });
    const wizard = await screen.findByRole("dialog", { name: "添加 BT 下载任务" });
    fireEvent.click(within(wizard).getByRole("button", { name: "确认" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "添加 BT 下载任务" })).not.toBeInTheDocument());
    expect(await screen.findByText("task-21.bin")).toBeInTheDocument();
  });

  it.each<[string, TaskResponse, boolean]>([
    ["偏好开：待选择任务创建后立即打开选择弹窗", task(22, "queued", {
      follow: { state: "pending_selection", info_hash: "ab".repeat(20), bt_task_id: null, source_task_id: null, source_uri: null },
      files: [
        { name: "a.bin", path: "a.bin", index: 1, total_bytes: 2048, completed_bytes: 0, selected: true },
        { name: "b.txt", path: "b.txt", index: 2, total_bytes: 1024, completed_bytes: 0, selected: true },
      ],
    }), true],
    ["偏好关：任务直接活动，不弹窗", task(23, "queued"), false],
  ])("test_torrent_created_pending_selection_opens_dialog（%s）", async (_label, created, expectDialog) => {
    setup((url) => {
      if (url === "/api/v2/tasks/torrent/preview") return PREVIEW;
      if (url === "/api/v2/tasks/torrent") {
        return { accepted: true, task: created, outcome: "created", error: null, stop_confirmed: null };
      }
      return undefined;
    }, []);
    renderPage();
    await screen.findByText("管理您的下载");
    fireEvent.change(screen.getByLabelText("上传种子文件"), {
      target: { files: [new File(["d4:infod"], "demo.torrent", { type: "application/x-bittorrent" })] },
    });
    const wizard = await screen.findByRole("dialog", { name: "添加 BT 下载任务" });
    fireEvent.click(within(wizard).getByRole("button", { name: "确认" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "添加 BT 下载任务" })).not.toBeInTheDocument());
    // 偏好开时任务名同时出现在卡片与选择弹窗头部，只断言至少出现一次。
    expect((await screen.findAllByText(created.name)).length).toBeGreaterThan(0);
    const selectionDialog = screen.queryByRole("dialog", { name: "选择种子文件" });
    if (expectDialog) {
      expect(selectionDialog).toBeInTheDocument();
      expect(within(selectionDialog as HTMLElement).getByText("a.bin")).toBeInTheDocument();
      expect(screen.getByText("待选择文件")).toBeInTheDocument();
      return;
    }
    expect(selectionDialog).toBeNull();
  });

  it("种子向导创建被拒时错误留在向导内", async () => {
    setup((url) => {
      if (url === "/api/v2/tasks/torrent/preview") return PREVIEW;
      if (url === "/api/v2/tasks/torrent") {
        return json(500, { error: { code: "internal", message: "种子任务创建失败" } });
      }
      return undefined;
    }, []);
    renderPage();
    await screen.findByText("管理您的下载");
    fireEvent.change(screen.getByLabelText("上传种子文件"), {
      target: { files: [new File(["d4:infod"], "demo.torrent", { type: "application/x-bittorrent" })] },
    });
    const wizard = await screen.findByRole("dialog", { name: "添加 BT 下载任务" });
    fireEvent.click(await within(wizard).findByRole("button", { name: "确认" }));
    await waitFor(() =>
      expect(within(wizard).getByRole("alert")).toHaveTextContent("种子任务创建失败"),
    );
    expect(screen.getByRole("dialog", { name: "添加 BT 下载任务" })).toBeInTheDocument();
  });
});

describe("TasksPage WS 帧与批量取消边界", () => {
  it("WS 更新已有任务时原地替换（不新增卡片）", async () => {
    await renderWithTasks([task(1, "active")]);
    expect(document.querySelectorAll(".task-card-inner")).toHaveLength(1);
    const socket = pageSockets[pageSockets.length - 1];
    act(() => {
      socket.onopen?.();
      socket.onmessage?.({
        data: JSON.stringify({
          type: "task_update",
          task: task(1, "active", { name: "改名.bin", completed_bytes: 90, updated_at_ms: 500 }),
        }),
      });
    });
    await waitFor(() => expect(screen.getByText("改名.bin")).toBeInTheDocument());
    expect(document.querySelectorAll(".task-card-inner")).toHaveLength(1);
  });

  it("WS 收到失败帧提示下载失败", async () => {
    await renderWithTasks([task(1, "active")]);
    const socket = pageSockets[pageSockets.length - 1];
    act(() => {
      socket.onopen?.();
      socket.onmessage?.({
        data: JSON.stringify({
          type: "task_update",
          task: task(1, "failed", { error_code: "download_error", updated_at_ms: 500 }),
        }),
      });
    });
    expect(await screen.findByText("task-1.bin 下载失败")).toBeInTheDocument();
  });

  it("WS 帧里任务没有名字时用「下载任务」兜底提示", async () => {
    await renderWithTasks([task(1, "active")]);
    const socket = pageSockets[pageSockets.length - 1];
    act(() => {
      socket.onopen?.();
      socket.onmessage?.({
        data: JSON.stringify({
          type: "task_update",
          task: task(1, "completed", { name: "", updated_at_ms: 500 }),
        }),
      });
    });
    expect(await screen.findByText("下载任务 下载完成")).toBeInTheDocument();
  });

  it("WS 推来新任务时插入列表头部", async () => {
    await renderWithTasks([task(1, "active")]);
    const socket = pageSockets[pageSockets.length - 1];
    act(() => {
      socket.onopen?.();
      socket.onmessage?.({
        data: JSON.stringify({ type: "task_update", task: task(3, "queued", { name: "新任务.bin" }) }),
      });
    });
    await waitFor(() => expect(screen.getByText("新任务.bin")).toBeInTheDocument());
    const names = Array.from(document.querySelectorAll(".task-name")).map((el) => el.textContent);
    expect(names[0]).toBe("新任务.bin");
  });

  it("已完成任务不会完整帧再次提示下载完成", async () => {
    await renderWithTasks([task(1, "active")]);
    const socket = pageSockets[pageSockets.length - 1];
    act(() => {
      socket.onopen?.();
      socket.onmessage?.({
        data: JSON.stringify({ type: "task_update", task: task(1, "completed", { updated_at_ms: 100 }) }),
      });
    });
    await screen.findByText("task-1.bin 下载完成");
    // 已经是 completed 的任务再次收到 completed 帧（更晚时间）不重复提示。
    act(() => {
      socket.onmessage?.({
        data: JSON.stringify({ type: "task_update", task: task(1, "completed", { updated_at_ms: 200 }) }),
      });
    });
    await act(async () => {
      await Promise.resolve();
    });
    expect(screen.getAllByText("task-1.bin 下载完成")).toHaveLength(1);
  });
});

describe("TasksPage FileReader 异常路径", () => {
  let originalFileReader: typeof FileReader;

  beforeEach(() => {
    originalFileReader = globalThis.FileReader;
  });

  afterEach(() => {
    Object.defineProperty(globalThis, "FileReader", {
      value: originalFileReader,
      configurable: true,
      writable: true,
    });
  });

  /** 用自定义 FileReader 替换浏览器实现，模拟读取异常。 */
  function stubFileReader(result: string | ArrayBuffer | null, mode: "result" | "error") {
    class FakeFileReader {
      result: string | ArrayBuffer | null = null;
      onload: (() => void) | null = null;
      onerror: (() => void) | null = null;

      readAsDataURL() {
        if (mode === "error") {
          this.onerror?.();
          return;
        }
        this.result = result;
        this.onload?.();
      }
    }
    Object.defineProperty(globalThis, "FileReader", {
      value: FakeFileReader,
      configurable: true,
      writable: true,
    });
  }

  it("读取结果不是字符串时报「文件读取结果无效」", async () => {
    stubFileReader(new ArrayBuffer(4), "result");
    setup(() => undefined, []);
    renderPage();
    await screen.findByText("管理您的下载");
    fireEvent.change(screen.getByLabelText("上传种子文件"), {
      target: { files: [new File(["x"], "a.torrent")] },
    });
    expect(await screen.findByText("文件读取结果无效")).toBeInTheDocument();
  });

  it("data URL 缺少分隔符时报「文件编码格式无效」", async () => {
    stubFileReader("nodataseparator", "result");
    setup(() => undefined, []);
    renderPage();
    await screen.findByText("管理您的下载");
    fireEvent.change(screen.getByLabelText("上传种子文件"), {
      target: { files: [new File(["x"], "a.torrent")] },
    });
    expect(await screen.findByText("文件编码格式无效")).toBeInTheDocument();
  });

  it("data URL 以分隔符结尾时报「文件编码格式无效」", async () => {
    stubFileReader("data:application/x-bittorrent;base64,", "result");
    setup(() => undefined, []);
    renderPage();
    await screen.findByText("管理您的下载");
    fireEvent.change(screen.getByLabelText("上传种子文件"), {
      target: { files: [new File(["x"], "a.torrent")] },
    });
    expect(await screen.findByText("文件编码格式无效")).toBeInTheDocument();
  });

  it("FileReader 读取出错时报「文件读取失败」", async () => {
    stubFileReader(null, "error");
    setup(() => undefined, []);
    renderPage();
    await screen.findByText("管理您的下载");
    fireEvent.change(screen.getByLabelText("上传种子文件"), {
      target: { files: [new File(["x"], "a.torrent")] },
    });
    expect(await screen.findByText("文件读取失败")).toBeInTheDocument();
  });
});

describe("TasksPage 种子预览竞态（F5）", () => {
  const CONTENT_A = "torrent-alpha-content";
  const CONTENT_B = "torrent-beta-content";
  const BASE64_A = Buffer.from(CONTENT_A, "utf-8").toString("base64");
  const BASE64_B = Buffer.from(CONTENT_B, "utf-8").toString("base64");
  const PREVIEW_A = {
    info_hash: "aa".repeat(20),
    name: "alpha-pack",
    total_size: 100,
    files: [{ index: 1, path: "alpha/a.bin", size: 100 }],
    default_selection: [1],
  };
  const PREVIEW_B = {
    info_hash: "bb".repeat(20),
    name: "beta-pack",
    total_size: 200,
    files: [{ index: 1, path: "beta/b.bin", size: 200 }],
    default_selection: [1],
  };

  type PendingRead = { name: string; resolve: () => void };

  /** 可控 FileReader：readAsDataURL 只登记待放行读取，由用例决定完成时机。 */
  class ControlledFileReader {
    static reads: PendingRead[] = [];
    result: string | ArrayBuffer | null = null;
    onload: (() => void) | null = null;
    onerror: (() => void) | null = null;

    static reset() {
      ControlledFileReader.reads = [];
    }

    readAsDataURL(file: File) {
      const base64 = file.name === "alpha.torrent" ? BASE64_A : BASE64_B;
      ControlledFileReader.reads.push({
        name: file.name,
        resolve: () => {
          this.result = `data:application/x-bittorrent;base64,${base64}`;
          this.onload?.();
        },
      });
    }
  }

  let originalFileReader: typeof FileReader;

  beforeEach(() => {
    originalFileReader = globalThis.FileReader;
    ControlledFileReader.reset();
    Object.defineProperty(globalThis, "FileReader", {
      value: ControlledFileReader,
      configurable: true,
      writable: true,
    });
  });

  afterEach(() => {
    Object.defineProperty(globalThis, "FileReader", {
      value: originalFileReader,
      configurable: true,
      writable: true,
    });
  });

  /** 预览接口挂起：按请求体内的 torrent base64 登记 resolver，记录到达顺序。 */
  function setupPreviewRace() {
    const previewCalls: string[] = [];
    const previewResolvers = new Map<string, (value: unknown) => void>();
    let createBody: string | null = null;
    mockFetch.mockReset();
    window.localStorage.clear();
    mockFetch.mockImplementation(async (url: string, init?: { method?: string; body?: string }) => {
      if (url === "/api/v2/auth/me") return json(200, ME);
      if (url === "/api/v2/public/site-info") return json(200, { site_title: "Aria2Deck" });
      if (url === "/api/v2/tasks/stats") return json(200, STATS);
      if (url === "/api/v2/tasks/torrent/preview" && init?.method === "POST") {
        const body = JSON.parse(init.body as string) as { torrent: string };
        previewCalls.push(body.torrent);
        return new Promise((resolve) => {
          previewResolvers.set(body.torrent, resolve);
        });
      }
      if (url === "/api/v2/tasks/torrent" && init?.method === "POST") {
        createBody = init.body as string;
        return json(200, { accepted: true, task: task(31, "queued"), outcome: "created", error: null, stop_confirmed: null });
      }
      if (url.startsWith("/api/v2/tasks") && (!init?.method || init.method === "GET")) {
        return json(200, tasksEnvelope([]));
      }
      return json(404, { error: { code: "not_found", message: "未找到" } });
    });
    return { previewCalls, previewResolvers, getCreateBody: () => createBody };
  }

  async function releaseRead(name: string) {
    const entry = ControlledFileReader.reads.find((read) => read.name === name);
    if (!entry) throw new Error(`没有待放行的读取: ${name}`);
    await act(async () => {
      entry.resolve();
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
  }

  function fileA() {
    return new File([CONTENT_A], "alpha.torrent", { type: "application/x-bittorrent" });
  }

  function fileB() {
    return new File([CONTENT_B], "beta.torrent", { type: "application/x-bittorrent" });
  }

  async function renderRacePage() {
    renderPage();
    await screen.findByText("管理您的下载");
    return screen.getByLabelText("上传种子文件") as HTMLInputElement;
  }

  it("F5 核心竞态：先 A 后 B、B 先返回 A 后返回，向导与创建请求都属于 B", async () => {
    const { previewCalls, previewResolvers, getCreateBody } = setupPreviewRace();
    const input = await renderRacePage();
    const resolveLog: string[] = [];

    // 先选 A：读取完成后发起预览 A（挂起）。
    fireEvent.change(input, { target: { files: [fileA()] } });
    expect(ControlledFileReader.reads.map((read) => read.name)).toEqual(["alpha.torrent"]);
    await releaseRead("alpha.torrent");
    await waitFor(() => expect(previewCalls).toEqual([BASE64_A]));

    // 再选 B：读取完成后发起预览 B（挂起）。
    fireEvent.change(input, { target: { files: [fileB()] } });
    await releaseRead("beta.torrent");
    await waitFor(() => expect(previewCalls).toEqual([BASE64_A, BASE64_B]));

    // B 的预览先返回：向导立即展示 B 的内容。
    await act(async () => {
      resolveLog.push("B");
      previewResolvers.get(BASE64_B)!(json(200, PREVIEW_B));
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    const wizard = await screen.findByRole("dialog", { name: "添加 BT 下载任务" });
    expect(within(wizard).getByText("beta-pack")).toBeInTheDocument();
    expect(within(wizard).getByText("b.bin")).toBeInTheDocument();
    expect(within(wizard).queryByText("a.bin")).toBeNull();

    // A 的预览后返回：不得覆盖 B 的向导。
    await act(async () => {
      resolveLog.push("A");
      previewResolvers.get(BASE64_A)!(json(200, PREVIEW_A));
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    const latestWizard = screen.getByRole("dialog", { name: "添加 BT 下载任务" });
    expect(within(latestWizard).getByText("beta-pack")).toBeInTheDocument();
    expect(within(latestWizard).getByText("b.bin")).toBeInTheDocument();
    expect(within(latestWizard).queryByText("a.bin")).toBeNull();
    // 解决顺序证据：请求按 A→B 到达，响应按 B→A 解决，竞态真实存在。
    expect(resolveLog).toEqual(["B", "A"]);

    // 最终创建请求的种子内容必须与 B 完全一致。
    fireEvent.click(within(latestWizard).getByRole("button", { name: "确认" }));
    await waitFor(() => expect(getCreateBody()).not.toBeNull());
    const createPayload = JSON.parse(getCreateBody()!) as { torrent: string };
    expect(createPayload.torrent).toBe(BASE64_B);
  });

  it("F5 旧选择在读取完成时已过期则不再发起预览请求", async () => {
    const { previewCalls, previewResolvers } = setupPreviewRace();
    const input = await renderRacePage();

    // 先选 A 再选 B，两次读取都挂起：B 选择后 A 已不再是最新选择。
    fireEvent.change(input, { target: { files: [fileA()] } });
    fireEvent.change(input, { target: { files: [fileB()] } });
    expect(ControlledFileReader.reads.map((read) => read.name)).toEqual(["alpha.torrent", "beta.torrent"]);

    // A 的读取最后才完成：过期选择不得发出预览请求。
    await releaseRead("alpha.torrent");
    expect(previewCalls).toEqual([]);

    // B 的读取完成：只有 B 发出预览请求。
    await releaseRead("beta.torrent");
    await waitFor(() => expect(previewCalls).toEqual([BASE64_B]));

    // 收尾放行 B 的预览，保证没有挂起的 Promise 遗留。
    await act(async () => {
      previewResolvers.get(BASE64_B)!(json(200, PREVIEW_B));
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    expect(await screen.findByRole("dialog", { name: "添加 BT 下载任务" })).toHaveTextContent("beta-pack");
  });

  it("F5 旧请求的迟到失败不写入最新选择的错误状态", async () => {
    const { previewCalls, previewResolvers } = setupPreviewRace();
    const input = await renderRacePage();

    fireEvent.change(input, { target: { files: [fileA()] } });
    await releaseRead("alpha.torrent");
    fireEvent.change(input, { target: { files: [fileB()] } });
    await releaseRead("beta.torrent");
    await waitFor(() => expect(previewCalls).toEqual([BASE64_A, BASE64_B]));

    // B 先成功：向导展示 B。
    await act(async () => {
      previewResolvers.get(BASE64_B)!(json(200, PREVIEW_B));
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    const wizard = await screen.findByRole("dialog", { name: "添加 BT 下载任务" });
    expect(within(wizard).getByText("beta-pack")).toBeInTheDocument();

    // A 后失败：错误区不得出现 A 的迟到失败，向导保持 B。
    await act(async () => {
      previewResolvers.get(BASE64_A)!(json(500, { error: { code: "invalid_torrent", message: "A 的迟到失败" } }));
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    expect(screen.queryByText("A 的迟到失败")).toBeNull();
    expect(document.querySelector(".form-error")).toBeNull();
    expect(within(screen.getByRole("dialog", { name: "添加 BT 下载任务" })).getByText("beta-pack")).toBeInTheDocument();
  });

  it("F5 旧请求的结束分支不提前恢复上传入口（B 仍在处理）", async () => {
    const { previewCalls, previewResolvers } = setupPreviewRace();
    const input = await renderRacePage();

    fireEvent.change(input, { target: { files: [fileA()] } });
    await releaseRead("alpha.torrent");
    fireEvent.change(input, { target: { files: [fileB()] } });
    await releaseRead("beta.torrent");
    await waitFor(() => expect(previewCalls).toEqual([BASE64_A, BASE64_B]));

    // B 是最新选择且仍在预览：文件输入与上传按钮禁用并显示处理中提示。
    const uploadButton = () => screen.getByRole("button", { name: "解析中..." });
    expect(input).toBeDisabled();
    expect(uploadButton()).toBeDisabled();

    // A 的迟到结束（失败）：不能写入错误，也不能提前恢复入口。
    await act(async () => {
      previewResolvers.get(BASE64_A)!(json(500, { error: { code: "invalid_torrent", message: "A 迟到失败" } }));
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    expect(screen.queryByText("A 迟到失败")).toBeNull();
    expect(input).toBeDisabled();
    expect(uploadButton()).toBeDisabled();

    // B 完成：入口恢复，向导展示 B。
    await act(async () => {
      previewResolvers.get(BASE64_B)!(json(200, PREVIEW_B));
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    expect(input).toBeEnabled();
    // 向导打开后表单容器带 aria-hidden，按钮查询需包含隐藏子树。
    expect(screen.getByRole("button", { name: "上传种子", hidden: true })).toBeEnabled();
    const wizard = await screen.findByRole("dialog", { name: "添加 BT 下载任务" });
    expect(within(wizard).getByText("beta-pack")).toBeInTheDocument();
  });

  it("F5 加载防重：最新预览挂起时入口禁用，第三次选择不产生新预览请求", async () => {
    const { previewCalls, previewResolvers } = setupPreviewRace();
    const input = await renderRacePage();

    fireEvent.change(input, { target: { files: [fileA()] } });
    await releaseRead("alpha.torrent");
    fireEvent.change(input, { target: { files: [fileB()] } });
    await releaseRead("beta.torrent");
    await waitFor(() => expect(previewCalls).toEqual([BASE64_A, BASE64_B]));

    // 最新一次（B）仍在预览：两个上传入口禁用并显示处理中提示。
    const uploadButton = screen.getByRole("button", { name: "解析中..." });
    expect(input).toBeDisabled();
    expect(uploadButton).toBeDisabled();
    expect(uploadButton).toHaveTextContent("解析中...");

    // 第三次选择：点击已被禁用的上传按钮被拦截，不产生新的预览请求。
    fireEvent.click(uploadButton);
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    expect(previewCalls).toEqual([BASE64_A, BASE64_B]);

    // B 完成后入口恢复（向导打开后表单容器带 aria-hidden，按钮查询需包含隐藏子树）。
    await act(async () => {
      previewResolvers.get(BASE64_B)!(json(200, PREVIEW_B));
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    expect(input).toBeEnabled();
    expect(screen.getByRole("button", { name: "上传种子", hidden: true })).toBeEnabled();
    expect(await screen.findByRole("dialog", { name: "添加 BT 下载任务" })).toHaveTextContent("beta-pack");
  });

  it("F5 最新预览失败后显示本次错误、恢复入口并可再次选择成功", async () => {
    const { previewCalls, previewResolvers } = setupPreviewRace();
    const input = await renderRacePage();

    fireEvent.change(input, { target: { files: [fileA()] } });
    await releaseRead("alpha.torrent");
    await waitFor(() => expect(previewCalls).toEqual([BASE64_A]));

    // 最新请求预览期间：入口禁用。
    const uploadButton = () => screen.getByRole("button", { name: "解析中..." });
    expect(input).toBeDisabled();
    expect(uploadButton()).toBeDisabled();

    // 最新请求失败：错误显示在表单错误区，入口恢复可用。
    await act(async () => {
      previewResolvers.get(BASE64_A)!(json(500, { error: { code: "invalid_torrent", message: "种子解析失败" } }));
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    expect(await screen.findByText("种子解析失败")).toBeInTheDocument();
    expect(input).toBeEnabled();
    expect(screen.getByRole("button", { name: "上传种子" })).toBeEnabled();

    // 再次选择 B：读取与预览成功，向导展示 B。
    fireEvent.change(input, { target: { files: [fileB()] } });
    await releaseRead("beta.torrent");
    await waitFor(() => expect(previewCalls).toEqual([BASE64_A, BASE64_B]));
    await act(async () => {
      previewResolvers.get(BASE64_B)!(json(200, PREVIEW_B));
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    expect(await screen.findByRole("dialog", { name: "添加 BT 下载任务" })).toHaveTextContent("beta-pack");
  });
});

describe("TasksPage 单条创建 502 与批量取消 item 配对", () => {

  it("批量取消响应缺 task 时按请求顺序回填 id", async () => {
    await renderWithTasks([task(1), task(2)]);
    mockFetch.mockImplementation(async (url: string, init?: { method?: string }) => {
      if (url === "/api/v2/auth/me") return json(200, ME);
      if (url === "/api/v2/public/site-info") return json(200, { site_title: "Aria2Deck" });
      if (url === "/api/v2/tasks/stats") return json(200, STATS);
      if (url === "/api/v2/tasks/cancel" && init?.method === "POST") {
        return json(200, {
          items: [
            { accepted: true, task: null, outcome: null, error: null, stop_confirmed: true },
            { accepted: false, task: null, outcome: null, error: { code: "denied", message: "已结束" }, stop_confirmed: null },
          ],
          accepted_count: 1,
          rejected_count: 1,
        });
      }
      return json(200, tasksEnvelope([task(1), task(2)]));
    });
    fireEvent.click(screen.getByLabelText("选择全部可见任务"));
    fireEvent.click(screen.getByRole("button", { name: "取消下载" }));
    const dialog = await screen.findByRole("dialog");
    const buttons = within(dialog).getAllByRole("button", { name: "取消" });
    fireEvent.click(buttons[buttons.length - 1]);
    expect(await screen.findByText("已取消 1 个任务，1 个取消失败")).toBeInTheDocument();
  });
});

describe("TasksPage 批量成功与筛选切换", () => {

  it("批量添加部分失败后点重试失败项会回填链接", async () => {
    await renderWithTasks();
    fireEvent.click(screen.getByRole("button", { name: "批量添加" }));
    const textarea = await screen.findByLabelText("批量下载链接");
    fireEvent.change(textarea, { target: { value: "https://a/1\nhttps://a/2" } });
    mockFetch.mockImplementation(async (url: string, init?: { method?: string }) => {
      if (url === "/api/v2/auth/me") return json(200, ME);
      if (url === "/api/v2/public/site-info") return json(200, { site_title: "Aria2Deck" });
      if (url === "/api/v2/tasks/stats") return json(200, STATS);
      if (url === "/api/v2/tasks" && init?.method === "POST") {
        return json(200, {
          items: [
            { accepted: true, task: task(11), outcome: null, error: null, stop_confirmed: null },
            { accepted: false, task: null, outcome: null, error: { code: "bad_uri", message: "链接无效" }, stop_confirmed: null },
          ],
          accepted_count: 1,
          rejected_count: 1,
        });
      }
      return json(200, tasksEnvelope([]));
    });
    fireEvent.click(screen.getByRole("button", { name: "添加任务" }));
    await screen.findByText("已提交 1 个，1 个失败");
    fireEvent.click(screen.getByRole("button", { name: "重试失败项" }));
    await waitFor(() =>
      expect((screen.getByLabelText("批量下载链接") as HTMLTextAreaElement).value).toBe("https://a/2"),
    );
    // 重试视图被关闭，回到输入态。
    expect(screen.queryByText("已提交 1 个，1 个失败")).not.toBeInTheDocument();
  });

  it("筛选切到「进行中」只保留在管线任务", async () => {
    await renderWithTasks([task(1, "active"), task(2, "paused")]);
    fireEvent.click(screen.getByRole("tab", { name: /^进行中/ }));
    await waitFor(() => {
      expect(screen.getByText("task-1.bin")).toBeInTheDocument();
      expect(screen.getByText("task-2.bin")).toBeInTheDocument();
    });
    fireEvent.click(screen.getByRole("tab", { name: /^当前任务/ }));
    await waitFor(() => expect(screen.getByText("task-2.bin")).toBeInTheDocument());
  });
});

describe("TasksPage 终态帧移除与失败任务重试入口", () => {
  it("WS 单帧转为 completed 时卡片移出当前视图", async () => {
    await renderWithTasks([task(1, "active")]);
    const socket = pageSockets[pageSockets.length - 1];
    act(() => {
      socket.onmessage?.({
        data: JSON.stringify({
          type: "task_update",
          task: task(1, "completed"),
        }),
      });
    });
    await waitFor(() => {
      expect(screen.queryByText("task-1.bin")).not.toBeInTheDocument();
    });
  });

  it("失败卡片点击重试后按返回任务更新卡片并可再次取消", async () => {
    const retryResponse = {
      accepted: true,
      outcome: "created",
      task: task(1, "queued", { status_label: "排队中" }),
      error: null,
      stop_confirmed: null,
    };
    await renderWithTasks([task(1, "failed", { error_code: "download_error" })], (url, init) => {
      if (url === "/api/v2/tasks/1/retry" && init?.method === "POST") return retryResponse;
      return undefined;
    });

    fireEvent.click(screen.getByRole("button", { name: "重试" }));

    await waitFor(() => expect(screen.getByText("已重新添加下载任务")).toBeInTheDocument());
    // 重试返回排队中的同一任务：卡片按新状态替换，重试按钮退出、取消按钮出现。
    expect(screen.getByRole("button", { name: "取消" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "重试" })).not.toBeInTheDocument();
    const retryCall = mockFetch.mock.calls.find(([url]) => String(url) === "/api/v2/tasks/1/retry");
    expect(JSON.parse(String(retryCall?.[1]?.body))).toEqual({ allow_rename: true });
  });

  it("不可重试的任务点击重试只提示、不发起请求", async () => {
    await renderWithTasks([
      task(1, "failed", { retryable: false, error_code: "download_error" }),
    ]);

    fireEvent.click(screen.getByRole("button", { name: "重试" }));

    await waitFor(() => expect(screen.getByText("不可重试")).toBeInTheDocument());
    expect(mockFetch.mock.calls.some(([url]) => String(url).includes("/retry"))).toBe(false);
  });

  it("重试请求失败时提示后端原文且卡片保持失败态", async () => {
    await renderWithTasks([task(1, "failed", { error_code: "download_error" })], (url, init) => {
      if (url === "/api/v2/tasks/1/retry" && init?.method === "POST") {
        return json(409, { error: { code: "duplicate_resource", message: "同名文件或活动任务已存在" } });
      }
      return undefined;
    });

    fireEvent.click(screen.getByRole("button", { name: "重试" }));

    await waitFor(() =>
      expect(screen.getByText("重试失败：同名文件或活动任务已存在")).toBeInTheDocument(),
    );
    expect(screen.getByRole("button", { name: "重试" })).toBeInTheDocument();
  });
});


describe("TasksPage 快捷操作", () => {
  it("添加下载任务会聚焦真实链接输入框", async () => {
    await renderWithTasks();
    act(() => taskCommands.request("add"));
    expect(screen.getByLabelText("下载链接")).toHaveFocus();
  });

  it("批量添加任务会打开现有批量弹窗", async () => {
    await renderWithTasks();
    act(() => taskCommands.request("batch"));
    expect(await screen.findByRole("dialog", { name: "批量添加任务" })).toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole("button", { name: "关闭批量添加任务" })).toHaveFocus());
  });

  it("上传种子文件会点击现有种子输入", async () => {
    await renderWithTasks();
    const input = screen.getByLabelText("上传种子文件");
    const clickSpy = jest.spyOn(input, "click");
    act(() => taskCommands.request("torrent"));
    expect(clickSpy).toHaveBeenCalledTimes(1);
  });
});

describe("任务页：选择集、终态移除与取消状态回归", () => {
  const header = () => screen.getByLabelText("选择全部可见任务") as HTMLInputElement;
  const checkedRows = () => document.querySelectorAll(".task-card-inner input[type=checkbox]:checked");
  const listCalls = () =>
    mockFetch.mock.calls.filter(([url]) => String(url).startsWith("/api/v2/tasks?")).length;

  it("V66 可见 3 条勾选 2 条时表头不勾选且半选，点表头全选再点清空", async () => {
    await renderWithTasks([task(1), task(2), task(3)]);
    fireEvent.click(screen.getByLabelText("选择 task-1.bin"));
    fireEvent.click(screen.getByLabelText("选择 task-2.bin"));
    expect(header()).not.toBeChecked();
    expect(header()).toBePartiallyChecked();
    expect(screen.getByRole("button", { name: "全选" })).toBeInTheDocument();

    fireEvent.click(header());
    expect(header()).toBeChecked();
    expect(header()).not.toBePartiallyChecked();
    expect(checkedRows()).toHaveLength(3);
    expect(document.querySelector(".bulk-count")).toHaveTextContent("已选 3 个任务");
    expect(screen.getByRole("button", { name: "取消全选" })).toBeInTheDocument();

    fireEvent.click(header());
    expect(header()).not.toBeChecked();
    expect(checkedRows()).toHaveLength(0);
  });

  it("V66 搜索后表头按可见集合判定", async () => {
    await renderWithTasks([
      task(1, "active", { name: "alpha-1.bin" }),
      task(2, "active", { name: "alpha-2.bin" }),
      task(3, "active", { name: "alpha-3.bin" }),
      task(4, "active", { name: "beta-4.bin" }),
      task(5, "active", { name: "beta-5.bin" }),
    ]);
    fireEvent.click(screen.getByLabelText("选择 beta-4.bin"));
    fireEvent.click(screen.getByLabelText("选择 beta-5.bin"));
    fireEvent.click(screen.getByLabelText("选择 alpha-1.bin"));
    fireEvent.change(screen.getByLabelText("搜索任务"), { target: { value: "alpha" } });
    await waitFor(() => expect(document.querySelectorAll(".task-card-inner")).toHaveLength(3));
    expect(header()).not.toBeChecked();
    expect(checkedRows()).toHaveLength(0);

    fireEvent.click(header());
    expect(header()).toBeChecked();
    expect(checkedRows()).toHaveLength(3);
    expect(document.querySelector(".bulk-count")).toHaveTextContent("已选 3 个任务");
  });

  it("V66 已选任务被 WS 移出后表头仍不勾选", async () => {
    await renderWithTasks([task(1), task(2), task(3), task(4)]);
    fireEvent.click(screen.getByLabelText("选择 task-1.bin"));
    fireEvent.click(screen.getByLabelText("选择 task-2.bin"));
    fireEvent.click(screen.getByLabelText("选择 task-3.bin"));
    const socket = pageSockets[pageSockets.length - 1];
    act(() => {
      socket.onmessage?.({
        data: JSON.stringify({ type: "task_update", task: task(1, "completed", { updated_at_ms: 500 }) }),
      });
    });
    await waitFor(() => expect(screen.queryByText("task-1.bin")).not.toBeInTheDocument());
    expect(checkedRows()).toHaveLength(2);
    expect(header()).not.toBeChecked();

    fireEvent.click(header());
    expect(header()).toBeChecked();
    expect(checkedRows()).toHaveLength(3);
  });

  it("V66 切换筛选清空选择", async () => {
    await renderWithTasks([task(1, "active"), task(2, "paused")]);
    fireEvent.click(header());
    expect(document.querySelector(".toolbar-bulk")).not.toHaveAttribute("hidden");

    // 批量态下筛选栏带 hidden（07-tasks.css），用户无法在勾选状态下切筛选；此处驱动隐藏控件锁定 handler 语义。
    fireEvent.click(screen.getByRole("tab", { name: /^进行中/, hidden: true }));
    expect(checkedRows()).toHaveLength(0);
    expect(document.querySelector(".toolbar-bulk")).toHaveAttribute("hidden");

    fireEvent.click(screen.getByRole("tab", { name: /^当前任务/, hidden: true }));
    expect(checkedRows()).toHaveLength(0);
    expect(document.querySelector(".toolbar-bulk")).toHaveAttribute("hidden");
  });

  it("V66 修改搜索清空选择", async () => {
    await renderWithTasks([task(1), task(2), task(3)]);
    fireEvent.click(screen.getByLabelText("选择 task-1.bin"));
    fireEvent.click(screen.getByLabelText("选择 task-2.bin"));
    fireEvent.change(screen.getByLabelText("搜索任务"), { target: { value: "t" } });
    expect(checkedRows()).toHaveLength(0);
    expect(document.querySelector(".toolbar-bulk")).toHaveAttribute("hidden");
  });

  it("V68 WS failed 帧后卡片移除", async () => {
    await renderWithTasks([task(1, "active")]);
    const socket = pageSockets[pageSockets.length - 1];
    act(() => {
      socket.onmessage?.({
        data: JSON.stringify({
          type: "task_update",
          task: task(1, "failed", { error_code: "download_error", updated_at_ms: 500 }),
        }),
      });
    });
    await waitFor(() => expect(screen.queryByText("task-1.bin")).not.toBeInTheDocument());
    expect(screen.getByText("task-1.bin 下载失败")).toBeInTheDocument();
  });

  it("V68 旧快照不覆盖本地 WS 更新", async () => {
    let snapshot: TaskResponse[] = [task(1, "active", { download_speed: 0 })];
    await renderWithTasks([], (url) => {
      if (url.startsWith("/api/v2/tasks?")) {
        return { items: snapshot, total: snapshot.length, page: 1, page_size: 100, next_cursor: null };
      }
      return undefined;
    });
    const socket = pageSockets[pageSockets.length - 1];
    const taskCard = (name: string) =>
      screen.getByText(name).closest(".task-card-inner") as HTMLElement;
    act(() => {
      socket.onmessage?.({
        data: JSON.stringify({
          type: "task_update",
          task: task(1, "active", { download_speed: 10, updated_at_ms: 500 }),
        }),
      });
    });
    await waitFor(() => expect(taskCard("task-1.bin")).toHaveTextContent("10.0 B/s"));

    // 断线即权威重读：快照里同一任务速度 0 且 updated_at_ms 更旧，另带一条新任务证明快照已落地。
    const before = listCalls();
    snapshot = [
      task(1, "active", { download_speed: 0, updated_at_ms: 3 }),
      task(2, "active", { download_speed: 5, updated_at_ms: 3 }),
    ];
    act(() => {
      socket.onclose?.({ code: 1006 });
    });
    expect(await screen.findByText("task-2.bin")).toBeInTheDocument();
    expect(taskCard("task-1.bin")).toHaveTextContent("10.0 B/s");
    expect(listCalls()).toBeGreaterThan(before);
  });

  it("R5 首次加载含已取消任务不渲染", async () => {
    let releaseList: (value: unknown) => void = () => undefined;
    const pendingList = new Promise<unknown>((resolve) => {
      releaseList = resolve;
    });
    mockFetch.mockReset();
    window.localStorage.clear();
    mockFetch.mockImplementation(async (url: string, init?: { method?: string; body?: string }) => {
      if (url === "/api/v2/auth/me") return json(200, ME);
      if (url === "/api/v2/public/site-info") return json(200, { site_title: "Aria2Deck" });
      if (url === "/api/v2/tasks/stats") return json(200, STATS);
      if (url === "/api/v2/tasks/cancel" && init?.method === "POST") {
        return json(200, {
          items: [{ accepted: true, task: task(1), outcome: null, error: null, stop_confirmed: true }],
          accepted_count: 1,
          rejected_count: 0,
        });
      }
      if (url.startsWith("/api/v2/tasks?")) return pendingList;
      return json(404, { error: { code: "not_found", message: "未找到" } });
    });
    renderPage();
    await waitFor(() => expect(pageSockets.length).toBeGreaterThan(0));
    const socket = pageSockets[pageSockets.length - 1];
    // 首屏 GET 仍在途时 WS 先送达该任务并渲染，用户随即取消；之后慢到的首屏快照仍带着它。
    act(() => {
      socket.onmessage?.({
        data: JSON.stringify({ type: "task_update", task: task(1, "active", { updated_at_ms: 500 }) }),
      });
    });
    await waitFor(() => expect(screen.getByText("task-1.bin")).toBeInTheDocument());
    fireEvent.click(screen.getByRole("button", { name: "取消" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "取消下载" }));
    await waitFor(() => expect(screen.queryByText("task-1.bin")).not.toBeInTheDocument());

    await act(async () => {
      releaseList(json(200, tasksEnvelope([task(1)])));
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    expect(screen.queryByText("task-1.bin")).not.toBeInTheDocument();
  });

  it("V71 单个未确认按已取消移除且后续帧不重现", async () => {
    await renderWithTasks([task(1)]);
    mockFetch.mockImplementation(async (url: string, init?: { method?: string }) => {
      if (url === "/api/v2/auth/me") return json(200, ME);
      if (url === "/api/v2/public/site-info") return json(200, { site_title: "Aria2Deck" });
      if (url === "/api/v2/tasks/stats") return json(200, STATS);
      if (url === "/api/v2/tasks/cancel" && init?.method === "POST") {
        return json(200, {
          items: [{ accepted: true, task: task(1), outcome: null, error: null, stop_confirmed: false }],
          accepted_count: 1,
          rejected_count: 0,
        });
      }
      return json(200, tasksEnvelope([task(1)]));
    });
    fireEvent.click(screen.getByRole("button", { name: "取消" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "取消下载" }));
    await waitFor(() => expect(screen.queryByText("task-1.bin")).not.toBeInTheDocument());
    expect(screen.queryByText(/未确认|引擎/)).not.toBeInTheDocument();
    const call = mockFetch.mock.calls.find(
      ([url, init]) => url === "/api/v2/tasks/cancel" && init?.method === "POST",
    );
    expect(JSON.parse(call![1].body as string)).toEqual({ task_ids: [1] });

    const socket = pageSockets[pageSockets.length - 1];
    act(() => {
      socket.onmessage?.({
        data: JSON.stringify({ type: "task_update", task: task(1, "active", { updated_at_ms: 999 }) }),
      });
    });
    expect(screen.queryByText("task-1.bin")).not.toBeInTheDocument();
  });

  it("V71 批量未确认按已取消移除", async () => {
    await renderWithTasks([task(1), task(2)]);
    mockFetch.mockImplementation(async (url: string, init?: { method?: string }) => {
      if (url === "/api/v2/auth/me") return json(200, ME);
      if (url === "/api/v2/public/site-info") return json(200, { site_title: "Aria2Deck" });
      if (url === "/api/v2/tasks/stats") return json(200, STATS);
      if (url === "/api/v2/tasks/cancel" && init?.method === "POST") {
        return json(200, {
          items: [
            { accepted: true, task: task(1), outcome: null, error: null, stop_confirmed: false },
            { accepted: true, task: task(2), outcome: null, error: null, stop_confirmed: false },
          ],
          accepted_count: 2,
          rejected_count: 0,
        });
      }
      return json(200, tasksEnvelope([task(1), task(2)]));
    });
    fireEvent.click(header());
    fireEvent.click(screen.getByRole("button", { name: "取消下载" }));
    const dialog = await screen.findByRole("dialog");
    const buttons = within(dialog).getAllByRole("button", { name: "取消" });
    fireEvent.click(buttons[buttons.length - 1]);
    expect(await screen.findByText("已取消 2 个任务")).toBeInTheDocument();
    expect(screen.queryByText("task-1.bin")).not.toBeInTheDocument();
    expect(screen.queryByText("task-2.bin")).not.toBeInTheDocument();
  });

  it("V68 重连快照缺少本地 active 任务时卡片移出", async () => {
    let snapshot: TaskResponse[] = [
      task(1, "active", { updated_at_ms: 10 }),
      task(2, "active", { updated_at_ms: 10 }),
    ];
    await renderWithTasks([], (url) => {
      if (url.startsWith("/api/v2/tasks?")) {
        return { items: snapshot, total: snapshot.length, page: 1, page_size: 100, next_cursor: null };
      }
      return undefined;
    });
    expect(screen.getByText("task-1.bin")).toBeInTheDocument();
    expect(screen.getByText("task-2.bin")).toBeInTheDocument();

    // 重连快照只含 task-1：本地 task-2 无论状态如何都不保留。
    snapshot = [task(1, "active", { updated_at_ms: 10 })];
    const socket = pageSockets[pageSockets.length - 1];
    act(() => {
      socket.onopen?.();
    });
    await waitFor(() => expect(screen.queryByText("task-2.bin")).not.toBeInTheDocument());
    expect(screen.getByText("task-1.bin")).toBeInTheDocument();
  });

  it("V68 快照 updated_at_ms 更新时覆盖本地", async () => {
    let snapshot: TaskResponse[] = [task(1, "active", { download_speed: 0, updated_at_ms: 10 })];
    await renderWithTasks([], (url) => {
      if (url.startsWith("/api/v2/tasks?")) {
        return { items: snapshot, total: snapshot.length, page: 1, page_size: 100, next_cursor: null };
      }
      return undefined;
    });
    const socket = pageSockets[pageSockets.length - 1];
    const taskCard = () =>
      screen.getByText("task-1.bin").closest(".task-card-inner") as HTMLElement;
    act(() => {
      socket.onmessage?.({
        data: JSON.stringify({
          type: "task_update",
          task: task(1, "active", { download_speed: 10, updated_at_ms: 500 }),
        }),
      });
    });
    await waitFor(() => expect(taskCard()).toHaveTextContent("10.0 B/s"));

    snapshot = [task(1, "active", { download_speed: 30, updated_at_ms: 600 })];
    act(() => {
      socket.onopen?.();
    });
    await waitFor(() => expect(taskCard()).toHaveTextContent("30.0 B/s"));
  });
});

describe("任务页：终态与权威快照移除后修剪选择集", () => {
  const header = () => screen.getByLabelText("选择全部可见任务") as HTMLInputElement;
  const checkedRows = () => document.querySelectorAll(".task-card-inner input[type=checkbox]:checked");
  const bulkCount = () => document.querySelector(".bulk-count");

  it("D19 唯一勾选任务终态后默认工具栏恢复", async () => {
    await renderWithTasks([task(1), task(2)]);
    fireEvent.click(screen.getByLabelText("选择 task-1.bin"));
    expect(bulkCount()).toHaveTextContent("已选 1 个任务");
    const socket = pageSockets[pageSockets.length - 1];
    act(() => {
      socket.onmessage?.({
        data: JSON.stringify({ type: "task_update", task: task(1, "completed", { updated_at_ms: 500 }) }),
      });
    });
    await waitFor(() => expect(screen.queryByText("task-1.bin")).not.toBeInTheDocument());
    expect(document.querySelector(".toolbar-bulk")).toHaveAttribute("hidden");
    expect(document.querySelector(".toolbar-default")).not.toHaveAttribute("hidden");
    expect(screen.queryByRole("button", { name: "取消下载" })).not.toBeInTheDocument();
  });

  it("D19 部分勾选任务终态后计数与确认框只保留剩余任务", async () => {
    await renderWithTasks([task(1), task(2), task(3)]);
    fireEvent.click(screen.getByLabelText("选择 task-1.bin"));
    fireEvent.click(screen.getByLabelText("选择 task-2.bin"));
    expect(bulkCount()).toHaveTextContent("已选 2 个任务");
    const socket = pageSockets[pageSockets.length - 1];
    act(() => {
      socket.onmessage?.({
        data: JSON.stringify({
          type: "task_update",
          task: task(1, "failed", { error_code: "download_error", updated_at_ms: 500 }),
        }),
      });
    });
    await waitFor(() => expect(screen.queryByText("task-1.bin")).not.toBeInTheDocument());
    expect(bulkCount()).toHaveTextContent("已选 1 个任务");
    expect(checkedRows()).toHaveLength(1);
    fireEvent.click(screen.getByRole("button", { name: "取消下载" }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent("确定要取消选中的 1 个任务吗？");
  });

  it("D19 权威快照丢弃本地任务后选择同步清理，进度帧不影响其余选择", async () => {
    let snapshot: TaskResponse[] = [task(1, "active"), task(2, "active")];
    await renderWithTasks([], (url) => {
      if (url.startsWith("/api/v2/tasks?")) {
        return { items: snapshot, total: snapshot.length, page: 1, page_size: 100 };
      }
      return undefined;
    });
    fireEvent.click(header());
    expect(bulkCount()).toHaveTextContent("已选 2 个任务");

    // 进度帧只更新字段、任务仍在列表：两条选择保持不变。
    const socket = pageSockets[pageSockets.length - 1];
    act(() => {
      socket.onmessage?.({
        data: JSON.stringify({
          type: "task_update",
          task: task(1, "active", { download_speed: 10, updated_at_ms: 500 }),
        }),
      });
    });
    const firstCard = () => screen.getByText("task-1.bin").closest(".task-card-inner") as HTMLElement;
    await waitFor(() => expect(firstCard()).toHaveTextContent("10.0 B/s"));
    expect(checkedRows()).toHaveLength(2);
    expect(bulkCount()).toHaveTextContent("已选 2 个任务");

    // 重连快照只含 task-1：task-2 的选择随之清理，task-1 保持选中且表头勾选。
    snapshot = [task(1, "active", { updated_at_ms: 600 })];
    act(() => {
      socket.onopen?.();
    });
    await waitFor(() => expect(screen.queryByText("task-2.bin")).not.toBeInTheDocument());
    expect(bulkCount()).toHaveTextContent("已选 1 个任务");
    expect(checkedRows()).toHaveLength(1);
    expect(header()).toBeChecked();
  });
});

describe("任务页：WS 终态版本与 REST 请求序号守卫", () => {
  /** 后续列表请求全部挂起，按发起顺序手动放行；返回放行函数队列。 */
  function pendingListRequests(): Array<(value: unknown) => void> {
    const resolvers: Array<(value: unknown) => void> = [];
    mockFetch.mockImplementation(async (url: string) => {
      if (url === "/api/v2/auth/me") return json(200, ME);
      if (url === "/api/v2/public/site-info") return json(200, { site_title: "Aria2Deck" });
      if (url === "/api/v2/tasks/stats") return json(200, STATS);
      if (url.startsWith("/api/v2/tasks?")) {
        return new Promise((resolve) => {
          resolvers.push(resolve);
        });
      }
      return json(404, { error: { code: "not_found", message: "未找到" } });
    });
    return resolvers;
  }

  const sendFrame = (socket: PageSocket, frame: TaskResponse) => {
    act(() => {
      socket.onmessage?.({ data: JSON.stringify({ type: "task_update", task: frame }) });
    });
  };
  const cardOf = (name: string) => screen.getByText(name).closest(".task-card-inner") as HTMLElement;

  it("E6 WS 终态先到而旧 REST 后到时任务不复活", async () => {
    await renderWithTasks([task(1)]);
    const resolvers = pendingListRequests();
    const socket = pageSockets[pageSockets.length - 1];
    act(() => {
      socket.onopen?.();
    });
    // onopen 只由 hook 发起一次权威重读，页面不再重复请求。
    await waitFor(() => expect(resolvers.length).toBe(1));

    sendFrame(socket, task(1, "completed", { updated_at_ms: 500 }));
    await waitFor(() => expect(screen.queryByText("task-1.bin")).not.toBeInTheDocument());
    expect(screen.getByText("task-1.bin 下载完成")).toBeInTheDocument();

    // 快照里 task-1 还是 active 且版本更旧：不能把它复活成进行中的卡片。
    await act(async () => {
      resolvers.forEach((resolve) => resolve(json(200, tasksEnvelope([task(1)]))));
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    expect(screen.queryByText("task-1.bin")).not.toBeInTheDocument();
  });

  it("E6 旧 REST 晚于新 REST 时不覆盖新结果", async () => {
    const resolvers = pendingListRequests();
    renderPage();
    await waitFor(() => expect(resolvers.length).toBe(1));
    await waitFor(() => expect(pageSockets.length).toBeGreaterThan(0));
    const socket = pageSockets[pageSockets.length - 1];
    act(() => {
      socket.onopen?.();
    });
    await waitFor(() => expect(resolvers.length).toBe(2));

    // 最后发出的请求（连接后的重读）先到：只有 task-1，速度 20。
    await act(async () => {
      resolvers[1](
        json(200, tasksEnvelope([task(1, "active", { download_speed: 20, updated_at_ms: 20 })])),
      );
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    await waitFor(() => expect(cardOf("task-1.bin")).toHaveTextContent("20.0 B/s"));

    // 更早发出的初始请求后到：task-1 版本更旧，还额外带着本地已没有的 task-2，两者都不能落地。
    const olderSnapshot = json(200, tasksEnvelope([
      task(1, "active", { download_speed: 10, updated_at_ms: 10 }),
      task(2, "active", { updated_at_ms: 10 }),
    ]));
    await act(async () => {
      resolvers[0](olderSnapshot);
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    expect(screen.queryByText("task-2.bin")).not.toBeInTheDocument();
    expect(cardOf("task-1.bin")).toHaveTextContent("20.0 B/s");
  });

  it("E6 较新可见 WS 帧解除版本遮挡", async () => {
    await renderWithTasks([task(1)]);
    const resolvers = pendingListRequests();
    const socket = pageSockets[pageSockets.length - 1];
    act(() => {
      socket.onopen?.();
    });
    await waitFor(() => expect(resolvers.length).toBe(1));

    // 终态帧记录版本 500，快照里的旧版本不能复活任务。
    sendFrame(socket, task(1, "completed", { updated_at_ms: 500 }));
    await waitFor(() => expect(screen.queryByText("task-1.bin")).not.toBeInTheDocument());
    await act(async () => {
      resolvers.forEach((resolve) => resolve(json(200, tasksEnvelope([task(1, "active", { updated_at_ms: 100 })]))));
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    expect(screen.queryByText("task-1.bin")).not.toBeInTheDocument();

    // 较新可见帧（600）让任务回到列表，并清除该 id 的版本记录。
    sendFrame(socket, task(1, "active", { updated_at_ms: 600 }));
    await waitFor(() => expect(screen.getByText("task-1.bin")).toBeInTheDocument());

    // 快照不再包含它：任务被移出列表（不是终态帧，也不进 deletedTaskIds）。
    const beforeEmpty = resolvers.length;
    act(() => {
      socket.onopen?.();
    });
    await waitFor(() => expect(resolvers.length).toBeGreaterThan(beforeEmpty));
    await act(async () => {
      for (let index = beforeEmpty; index < resolvers.length; index += 1) {
        resolvers[index](json(200, tasksEnvelope([])));
      }
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    await waitFor(() => expect(screen.queryByText("task-1.bin")).not.toBeInTheDocument());

    // 遮挡已解除：后来的快照（450，早于曾记录的 500）可以把它带回列表。
    const beforeLate = resolvers.length;
    act(() => {
      socket.onopen?.();
    });
    await waitFor(() => expect(resolvers.length).toBeGreaterThan(beforeLate));
    await act(async () => {
      for (let index = beforeLate; index < resolvers.length; index += 1) {
        resolvers[index](json(200, tasksEnvelope([task(1, "active", { updated_at_ms: 450 })])));
      }
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    expect(await screen.findByText("task-1.bin")).toBeInTheDocument();
  });

  it("E6 取消与完成叠加时旧快照不复活任务", async () => {
    await renderWithTasks([task(1)]);
    const resolvers = pendingListRequests();
    let resolveCancel: (value: unknown) => void = () => undefined;
    mockFetch.mockImplementation(async (url: string, init?: { method?: string }) => {
      if (url === "/api/v2/auth/me") return json(200, ME);
      if (url === "/api/v2/public/site-info") return json(200, { site_title: "Aria2Deck" });
      if (url === "/api/v2/tasks/stats") return json(200, STATS);
      if (url === "/api/v2/tasks/cancel" && init?.method === "POST") {
        return new Promise((resolve) => {
          resolveCancel = resolve;
        });
      }
      if (url.startsWith("/api/v2/tasks?")) {
        return new Promise((resolve) => {
          resolvers.push(resolve);
        });
      }
      return json(404, { error: { code: "not_found", message: "未找到" } });
    });
    const socket = pageSockets[pageSockets.length - 1];
    fireEvent.click(screen.getByRole("button", { name: "取消" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "取消下载" }));
    await waitFor(() => expect(mockFetch.mock.calls.some(([url]) => url === "/api/v2/tasks/cancel")).toBe(true));

    // 取消请求在途时任务先完成：卡片移出，随后取消被后端拒绝（不记 deletedTaskIds）。
    sendFrame(socket, task(1, "completed", { updated_at_ms: 500 }));
    await waitFor(() => expect(screen.queryByText("task-1.bin")).not.toBeInTheDocument());
    await act(async () => {
      resolveCancel(json(200, {
        items: [{ accepted: false, task: null, outcome: null, error: { code: "denied", message: "任务已完成" }, stop_confirmed: null }],
        accepted_count: 0,
        rejected_count: 1,
      }));
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    expect(await screen.findByText("取消失败：任务已完成")).toBeInTheDocument();

    // 之后的旧快照同样不能把它复活。
    act(() => {
      socket.onopen?.();
    });
    await waitFor(() => expect(resolvers.length).toBeGreaterThan(0));
    await act(async () => {
      resolvers.forEach((resolve) => resolve(json(200, tasksEnvelope([task(1, "active", { updated_at_ms: 100 })]))));
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    expect(screen.queryByText("task-1.bin")).not.toBeInTheDocument();
  });

  it("E6 卸载后迟到的列表响应不提示加载失败", async () => {
    function UnmountablePage() {
      const [shown, setShown] = useState(true);
      return (
        <>
          {shown && <TasksPage />}
          <button type="button" onClick={() => setShown(false)}>卸载任务页</button>
        </>
      );
    }
    const resolvers = pendingListRequests();
    render(
      <MemoryRouter initialEntries={["/tasks"]}>
        <AppProviders>
          <UnmountablePage />
        </AppProviders>
      </MemoryRouter>,
    );
    await waitFor(() => expect(resolvers.length).toBe(1));
    fireEvent.click(screen.getByRole("button", { name: "卸载任务页" }));
    await act(async () => {
      resolvers[0](json(500, { error: { code: "internal", message: "迟到失败" } }));
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    expect(screen.queryByText("加载任务失败: 迟到失败")).not.toBeInTheDocument();
  });
});


describe("A1 follow 任务卡片", () => {
  const followBase = {
    info_hash: "ab".repeat(20),
    source_task_id: null,
    source_uri: "https://example.com/source",
  };

  it("待选择卡片显示标注并打开选择视图", async () => {
    await renderWithTasks([task(1, "paused", {
      follow: { ...followBase, state: "pending_selection", bt_task_id: 1 },
      files: [
        { name: "a.bin", path: "a.bin", index: 1, total_bytes: 10, completed_bytes: 0, selected: true },
        { name: "b.bin", path: "b.bin", index: 2, total_bytes: 20, completed_bytes: 0, selected: true },
      ],
    })]);
    expect(screen.getByText("待选择文件")).toBeInTheDocument();
    fireEvent.click(document.querySelector(".task-name-button") as HTMLButtonElement);
    expect(await screen.findByRole("dialog", { name: "选择种子文件" })).toBeInTheDocument();
  });

  it("已跟随卡片链接到任务页对应 BT 任务", async () => {
    await renderWithTasks([task(1, "active", {
      follow: { ...followBase, state: "followed", bt_task_id: 99 },
    })]);
    const link = screen.getByRole("link", { name: "查看 BT 任务" });
    expect(link).toHaveAttribute("href", "/tasks?task=99");
  });

  it("已跟随卡片的 BT 链接在任务名按钮外，点击不复制且按钮名称只含任务名", async () => {
    const copySpy = jest.spyOn(clipboardLib, "copyText").mockResolvedValue(true);
    await renderWithTasks([task(1, "active", {
      follow: { ...followBase, state: "followed", bt_task_id: 99 },
    })]);
    const nameButton = document.querySelector(".task-name-button");
    expect(nameButton).not.toContainElement(screen.getByRole("link", { name: "查看 BT 任务" }));
    expect(nameButton).toHaveAccessibleName("task-1.bin");
    fireEvent.click(screen.getByRole("link", { name: "查看 BT 任务" }));
    expect(copySpy).not.toHaveBeenCalled();
    copySpy.mockRestore();
  });

  it("已跟随但 BT 任务记录已删除时不渲染链接", async () => {
    await renderWithTasks([task(1, "active", {
      follow: { ...followBase, state: "followed", bt_task_id: null },
    })]);
    expect(screen.getByText("已跟随")).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "查看 BT 任务" })).toBeNull();
  });

  it("未识别种子显示明确标注", async () => {
    await renderWithTasks([task(1, "active", {
      follow: { ...followBase, state: "not_torrent", bt_task_id: null },
    })]);
    expect(screen.getByText("未识别为有效种子，未跟随")).toBeInTheDocument();
  });

  it("普通任务点击仍复制原链接", async () => {
    const copySpy = jest.spyOn(clipboardLib, "copyText").mockResolvedValue(true);
    await renderWithTasks([task(1)]);
    fireEvent.click(document.querySelector(".task-name-button") as HTMLButtonElement);
    await waitFor(() => expect(copySpy).toHaveBeenCalledWith("https://example.com/1.bin"));
    copySpy.mockRestore();
  });
});

describe("A1 selection dialog", () => {
  function selectionTask(): TaskResponse {
    return task(1, "paused", {
      follow: {
        state: "pending_selection",
        info_hash: "ab".repeat(20),
        bt_task_id: 1,
        source_task_id: null,
        source_uri: "https://example.com/source.torrent",
      },
      files: [
        { name: "a.bin", path: "a.bin", index: 1, total_bytes: 10, completed_bytes: 0, selected: true },
        { name: "b.bin", path: "b.bin", index: 2, total_bytes: 20, completed_bytes: 0, selected: true },
      ],
    });
  }

  function openSelection() {
    fireEvent.click(document.querySelector(".task-name-button") as HTMLButtonElement);
    return screen.findByRole("dialog", { name: "选择种子文件" });
  }

  function selectionResponse() {
    return {
      accepted: true,
      task: task(1, "queued"),
      outcome: null,
      error: null,
      stop_confirmed: null,
    };
  }

  function liveSelectionTask(
    files: TaskResponse["files"],
    overrides: Partial<TaskResponse> = {},
  ): TaskResponse {
    return {
      ...selectionTask(),
      id: 22,
      name: "live.torrent",
      status: "queued",
      files,
      ...overrides,
    };
  }

  async function createPendingSelection(
    created: TaskResponse,
    handler: Handler = () => undefined,
  ) {
    setup((url, init) => {
      if (url === "/api/v2/tasks/torrent/preview") {
        return {
          info_hash: "abc123",
          name: "live",
          total_size: 30,
          files: [
            { index: 1, path: "a.bin", size: 10 },
            { index: 2, path: "b.bin", size: 20 },
          ],
          default_selection: [1, 2],
        };
      }
      if (url === "/api/v2/tasks/torrent") {
        return { accepted: true, task: created, outcome: "created", error: null, stop_confirmed: null };
      }
      return handler(url, init);
    }, []);
    renderPage();
    await screen.findByText("管理您的下载");
    fireEvent.change(screen.getByLabelText("上传种子文件"), {
      target: { files: [new File(["d4:infod"], "live.torrent", { type: "application/x-bittorrent" })] },
    });
    const wizard = await screen.findByRole("dialog", { name: "添加 BT 下载任务" });
    fireEvent.click(within(wizard).getByRole("button", { name: "确认" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "添加 BT 下载任务" })).not.toBeInTheDocument());
    return screen.findByRole("dialog", { name: "选择种子文件" });
  }

  function pushTask(taskFrame: TaskResponse) {
    const socket = pageSockets[pageSockets.length - 1];
    act(() => {
      socket.onmessage?.({
        data: JSON.stringify({ type: "task_update", task: taskFrame }),
      });
    });
  }

  it("selection dialog 创建响应空清单后在原弹窗接收首份清单并默认全选", async () => {
    const dialog = await createPendingSelection(liveSelectionTask([]));
    expect(within(dialog).getByText("正在读取文件清单")).toBeInTheDocument();
    expect(within(dialog).queryByText(/0\/0/)).not.toBeInTheDocument();
    expect(within(dialog).queryByText("没有匹配文件")).not.toBeInTheDocument();
    expect(within(dialog).getByRole("button", { name: "确认下载" })).toBeDisabled();

    pushTask(liveSelectionTask(selectionTask().files, { updated_at_ms: 100 }));

    expect(await within(dialog).findByRole("checkbox", { name: "a.bin" })).toHaveAttribute("aria-checked", "true");
    expect(within(dialog).getByRole("checkbox", { name: "b.bin" })).toHaveAttribute("aria-checked", "true");
    expect(within(dialog).getByText("2/2 预计空间: 30.0 B")).toBeInTheDocument();
    expect(within(dialog).getByRole("button", { name: "确认下载" })).toBeEnabled();
    expect(screen.getByRole("dialog", { name: "选择种子文件" })).toBe(dialog);
  });

  it("selection dialog 按相对路径展示目录树，目录三态联动并支持收起", async () => {
    const dialog = await createPendingSelection(liveSelectionTask([
      { name: "a.bin", path: "bundle/a.bin", index: 1, total_bytes: 10, completed_bytes: 0, selected: true },
      { name: "b.bin", path: "bundle/sub/b.bin", index: 2, total_bytes: 20, completed_bytes: 0, selected: true },
      { name: "c.bin", path: "other/c.bin", index: 3, total_bytes: 30, completed_bytes: 0, selected: true },
    ]));
    const bundle = within(dialog).getByRole("checkbox", { name: "bundle" });
    expect(bundle).toHaveAttribute("aria-checked", "true");
    expect(within(dialog).getByRole("checkbox", { name: "sub" })).toHaveAttribute("aria-checked", "true");

    fireEvent.click(within(dialog).getByRole("checkbox", { name: "a.bin" }));
    expect(bundle).toHaveAttribute("aria-checked", "mixed");
    expect(bundle.querySelector(".torrent-check-dash")).toBeInTheDocument();
    expect(bundle.textContent).toBe("");
    expect(within(dialog).getByRole("checkbox", { name: "b.bin" })).toHaveAttribute("aria-checked", "true");

    fireEvent.click(bundle);
    expect(within(dialog).getByRole("checkbox", { name: "a.bin" })).toHaveAttribute("aria-checked", "true");
    expect(within(dialog).getByRole("checkbox", { name: "b.bin" })).toHaveAttribute("aria-checked", "true");
    expect(within(dialog).getByText("3/3 预计空间: 60.0 B")).toBeInTheDocument();

    fireEvent.click(bundle);
    expect(bundle).toHaveAttribute("aria-checked", "false");
    expect(within(dialog).getByRole("checkbox", { name: "sub" })).toHaveAttribute("aria-checked", "false");
    expect(within(dialog).getByRole("checkbox", { name: "a.bin" })).toHaveAttribute("aria-checked", "false");
    expect(within(dialog).getByRole("checkbox", { name: "b.bin" })).toHaveAttribute("aria-checked", "false");
    expect(within(dialog).getByRole("checkbox", { name: "c.bin" })).toHaveAttribute("aria-checked", "true");
    expect(within(dialog).getByText("1/3 预计空间: 30.0 B")).toBeInTheDocument();

    fireEvent.click(within(dialog).getByRole("checkbox", { name: "sub" }));
    expect(bundle).toHaveAttribute("aria-checked", "mixed");
    expect(within(dialog).getByRole("checkbox", { name: "b.bin" })).toHaveAttribute("aria-checked", "true");

    fireEvent.click(within(dialog).getByRole("button", { name: "折叠 bundle" }));
    expect(within(dialog).queryByText("a.bin")).not.toBeInTheDocument();
    expect(within(dialog).queryByText("sub")).not.toBeInTheDocument();
    expect(within(dialog).getByText("c.bin")).toBeInTheDocument();
    fireEvent.click(within(dialog).getByRole("button", { name: "展开 bundle" }));
    expect(within(dialog).getByText("a.bin")).toBeInTheDocument();
    expect(within(dialog).getByText("sub")).toBeInTheDocument();
  });

  it("selection dialog 用户调整后连续推送不覆盖选择且提交调整后的索引", async () => {
    const dialog = await createPendingSelection(liveSelectionTask([]), (url) => {
      if (url === "/api/v2/tasks/22/selection") return selectionResponse();
      return undefined;
    });
    pushTask(liveSelectionTask(selectionTask().files, { updated_at_ms: 100 }));
    expect(await within(dialog).findByRole("checkbox", { name: "a.bin" })).toHaveAttribute("aria-checked", "true");

    fireEvent.click(within(dialog).getByRole("checkbox", { name: "b.bin" }));
    expect(within(dialog).getByRole("checkbox", { name: "a.bin" })).toHaveAttribute("aria-checked", "true");
    expect(within(dialog).getByRole("checkbox", { name: "b.bin" })).toHaveAttribute("aria-checked", "false");
    expect(within(dialog).getByText("1/2 预计空间: 10.0 B")).toBeInTheDocument();

    const frames = [
      {
        latest: { name: "live-update-1.bin", index: 3, total_bytes: 30, completed_bytes: 0, selected: true },
        updated_at_ms: 200,
      },
      {
        latest: { name: "live-update-2.bin", index: 4, total_bytes: 40, completed_bytes: 0, selected: true },
        updated_at_ms: 300,
      },
    ];
    for (const frame of frames) {
      pushTask(liveSelectionTask([...selectionTask().files, { ...frame.latest, path: frame.latest.name }], frame));
      expect(await within(dialog).findByRole("checkbox", { name: frame.latest.name })).toHaveAttribute("aria-checked", "false");
      expect(within(dialog).getByRole("checkbox", { name: "a.bin" })).toHaveAttribute("aria-checked", "true");
      expect(within(dialog).getByRole("checkbox", { name: "b.bin" })).toHaveAttribute("aria-checked", "false");
      expect(within(dialog).getByText("1/3 预计空间: 10.0 B")).toBeInTheDocument();
    }

    fireEvent.click(within(dialog).getByRole("button", { name: "确认下载" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "选择种子文件" })).not.toBeInTheDocument());
    const calls = mockFetch.mock.calls.filter(([url]) => url === "/api/v2/tasks/22/selection");
    expect(calls).toHaveLength(1);
    expect(JSON.parse(String(calls[0][1]?.body))).toEqual({ selected_file_indexes: [1] });
  });

  it("selection dialog 关闭后从卡片重开展示最新清单", async () => {
    await renderWithTasks([selectionTask()]);
    await openSelection();
    fireEvent.click(screen.getByRole("button", { name: "关闭选择弹窗" }));
    expect(screen.queryByRole("dialog", { name: "选择种子文件" })).not.toBeInTheDocument();

    pushTask({
      ...selectionTask(),
      name: "latest.torrent",
      files: [{ name: "c.bin", path: "c.bin", index: 3, total_bytes: 30, completed_bytes: 0, selected: true }],
      updated_at_ms: 500,
    });
    expect(await screen.findByText("latest.torrent")).toBeInTheDocument();
    const dialog = await openSelection();
    expect(within(dialog).getByText("c.bin")).toBeInTheDocument();
    expect(within(dialog).queryByText("a.bin")).not.toBeInTheDocument();
    expect(within(dialog).getByText("1/1 预计空间: 30.0 B")).toBeInTheDocument();
  });

  it("selection dialog 列表暂时缺失任务时经权威重读恢复", async () => {
    const initial = selectionTask();
    const latest = {
      ...initial,
      name: "reread.torrent",
      files: [{ name: "c.bin", path: "c.bin", index: 3, total_bytes: 30, completed_bytes: 0, selected: true }],
      updated_at_ms: 500,
    };
    const snapshots = [[initial], [], [latest]];
    let listCalls = 0;
    let resolveRecovery: ((value: unknown) => void) | undefined;
    await renderWithTasks(undefined, (url) => {
      if (!url.startsWith("/api/v2/tasks?")) return undefined;
      const items = snapshots[Math.min(listCalls, snapshots.length - 1)];
      listCalls += 1;
      if (listCalls === 3) {
        return {
          status: 200,
          ok: true,
          json: () => new Promise((resolve) => { resolveRecovery = resolve; }),
        };
      }
      return tasksEnvelope(items);
    });
    await openSelection();

    const socket = pageSockets[pageSockets.length - 1];
    act(() => socket.onopen?.());

    await waitFor(() => expect(resolveRecovery).toBeDefined());
    expect(screen.queryByRole("dialog", { name: "选择种子文件" })).not.toBeInTheDocument();
    expect(document.querySelector(".glass-frame")).not.toHaveAttribute("aria-hidden", "true");
    await act(async () => {
      resolveRecovery?.(tasksEnvelope([latest]));
    });
    const dialog = await screen.findByRole("dialog", { name: "选择种子文件" });
    expect(within(dialog).getByText("c.bin")).toBeInTheDocument();
    expect(within(dialog).getByText("1/1 预计空间: 30.0 B")).toBeInTheDocument();
    expect(within(dialog).queryByText("a.bin")).not.toBeInTheDocument();
  });

  it("selection dialog 空选时禁用确认", async () => {
    await renderWithTasks([selectionTask()]);
    await openSelection();
    fireEvent.click(screen.getByRole("checkbox", { name: "取消全选" }));
    expect(screen.getByRole("button", { name: "确认下载" })).toBeDisabled();
  });

  it("selection dialog 确认只调用 API 一次并关闭", async () => {
    await renderWithTasks([selectionTask()], (url) => {
      if (url === "/api/v2/tasks/1/selection") return selectionResponse();
      return undefined;
    });
    await openSelection();
    fireEvent.click(screen.getByRole("button", { name: "确认下载" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "选择种子文件" })).not.toBeInTheDocument());
    const calls = mockFetch.mock.calls.filter(([url]) => url === "/api/v2/tasks/1/selection");
    expect(calls).toHaveLength(1);
    expect(JSON.parse(String(calls[0][1]?.body))).toEqual({ selected_file_indexes: [1, 2] });
  });

  it("selection dialog 重复点击不重复提交", async () => {
    let resolveSelection: ((value: unknown) => void) | undefined;
    await renderWithTasks([selectionTask()], (url) => {
      if (url === "/api/v2/tasks/1/selection") {
        return {
          status: 200,
          ok: true,
          json: () => new Promise((resolve) => { resolveSelection = resolve; }),
        };
      }
      return undefined;
    });
    await openSelection();
    const confirmButton = screen.getByRole("button", { name: "确认下载" });
    fireEvent.click(confirmButton);
    fireEvent.click(confirmButton);
    expect(mockFetch.mock.calls.filter(([url]) => url === "/api/v2/tasks/1/selection")).toHaveLength(1);
    await waitFor(() => expect(resolveSelection).toBeDefined());
    await act(async () => {
      resolveSelection?.(selectionResponse());
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "选择种子文件" })).not.toBeInTheDocument());
  });

  it("selection dialog 提交成功后经统一退出动画关闭", async () => {
    await renderWithTasks([selectionTask()], (url) => {
      if (url === "/api/v2/tasks/1/selection") return selectionResponse();
      return undefined;
    });
    const dialog = await openSelection();
    const requestClose = jest.fn();
    dialog.addEventListener(MODAL_REQUEST_CLOSE_EVENT, requestClose);
    fireEvent.click(screen.getByRole("button", { name: "确认下载" }));
    await waitFor(() => expect(requestClose).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "选择种子文件" })).not.toBeInTheDocument());
  });

  it.each<[string, unknown, string]>([
    ["409 已确认", json(409, { error: { code: "invalid_state", message: "文件选择已确认" } }), "文件选择已确认"],
    ["422 空选", json(422, { error: { code: "invalid_input", message: "请选择至少一个有效文件" } }), "请选择至少一个有效文件"],
    ["422 越界", json(422, { error: { code: "invalid_input", message: "种子文件选择无效" } }), "种子文件选择无效"],
    ["200 未受理且无文案", { accepted: false, task: null, outcome: null, error: null, stop_confirmed: null }, "文件选择失败"],
  ])("selection dialog 提交失败（%s）时显示后端文案并恢复按钮", async (_label, response, message) => {
    await renderWithTasks([selectionTask()], (url) => {
      if (url === "/api/v2/tasks/1/selection") return response;
      return undefined;
    });
    await openSelection();
    fireEvent.click(screen.getByRole("button", { name: "确认下载" }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(message);
    expect(alert.previousElementSibling).toHaveClass("torrent-tree-frame");
    expect(alert.nextElementSibling?.tagName).toBe("FOOTER");
    expect(screen.getByRole("button", { name: "确认下载" })).toBeEnabled();
    expect(mockFetch.mock.calls.filter(([url]) => url === "/api/v2/tasks/1/selection")).toHaveLength(1);
  });

  it("selection dialog 已确认任务只读且只显示已选文件", async () => {
    await renderWithTasks([task(1, "active", {
      follow: { state: "following", info_hash: "ab".repeat(20), bt_task_id: null, source_task_id: 2, source_uri: "https://example.com/source.torrent" },
      files: [
        { name: "a.bin", path: "a.bin", index: 1, total_bytes: 10, completed_bytes: 10, selected: true },
        { name: "b.bin", path: "b.bin", index: 2, total_bytes: 20, completed_bytes: 0, selected: false },
      ],
    })]);
    fireEvent.click(document.querySelector(".task-name-button") as HTMLButtonElement);
    expect(await screen.findByRole("dialog", { name: "查看已选种子文件" })).toBeInTheDocument();
    expect(screen.getByText("a.bin")).toBeInTheDocument();
    expect(screen.queryByText("b.bin")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "确认下载" })).not.toBeInTheDocument();
  });

  it("selection dialog 标题下方紧凑展示已选数量与预计空间", async () => {
    await renderWithTasks([selectionTask()]);
    const dialog = await openSelection();
    expect(within(dialog).getByRole("heading", { name: "选择要下载的文件" })).toBeInTheDocument();
    expect(within(dialog).getByText("2/2 预计空间: 30.0 B")).toHaveClass("muted", "text-sm");
    expect(within(dialog).queryByText("来源 https://example.com/source.torrent")).not.toBeInTheDocument();
  });

  it("selection dialog 内容容器复用向导：可编辑态用选择模板，底部是删除与确认两个按钮", async () => {
    await renderWithTasks([selectionTask()]);
    const dialog = await openSelection();
    expect(dialog).toHaveClass("modal-overlay", "torrent-wizard-backdrop");
    const content = dialog.querySelector(":scope > div");
    expect(content).toHaveClass("torrent-wizard");
    const main = content?.querySelector("main");
    expect(main).toHaveClass("torrent-wizard-panel-select");
    const [toolbar, tree, footer] = Array.from(main?.children ?? []);
    expect(toolbar).toHaveClass("torrent-toolbar");
    expect(tree).toHaveClass("torrent-tree-frame");
    expect(footer?.tagName).toBe("FOOTER");
    expect(within(footer as HTMLElement).getAllByRole("button")).toHaveLength(2);
    expect(within(footer as HTMLElement).getByRole("button", { name: "删除本任务" })).toHaveClass("danger");
    expect(within(footer as HTMLElement).getByRole("button", { name: "确认下载" })).toBeInTheDocument();
    expect(within(footer as HTMLElement).queryByRole("button", { name: "取消" })).toBeNull();
    expect(within(dialog).getByRole("button", { name: "关闭选择弹窗" })).toHaveClass("modal-close-btn");
    expect(within(toolbar as HTMLElement).queryByRole("button")).not.toBeInTheDocument();
    expect(within(dialog).queryByRole("button", { name: "全选" })).not.toBeInTheDocument();
    expect(within(dialog).queryByRole("button", { name: "清空" })).not.toBeInTheDocument();
    expect(within(dialog).getByRole("button", { name: "全部折叠" })).toBeInTheDocument();
  });

  it("selection dialog 内容容器复用向导：只读态用确认模板且不渲染底部按钮", async () => {
    await renderWithTasks([task(1, "active", {
      follow: { state: "following", info_hash: "ab".repeat(20), bt_task_id: null, source_task_id: 2, source_uri: null },
      files: [{ name: "a.bin", path: "a.bin", index: 1, total_bytes: 10, completed_bytes: 10, selected: true }],
    })]);
    fireEvent.click(document.querySelector(".task-name-button") as HTMLButtonElement);
    const dialog = await screen.findByRole("dialog", { name: "查看已选种子文件" });
    expect(dialog).toHaveClass("modal-overlay", "torrent-wizard-backdrop");
    const main = dialog.querySelector(":scope > div > main");
    expect(main).toHaveClass("torrent-wizard-panel-confirm");
    expect(main?.querySelector("footer")).toBeNull();
    expect(main?.querySelector(".torrent-toolbar")).toBeNull();
    expect(within(dialog).getByRole("button", { name: "关闭选择弹窗" })).toHaveClass("modal-close-btn");
  });

  it("selection dialog 删除本任务弹危险确认框，确认后取消任务、提示并关闭", async () => {
    await renderWithTasks([selectionTask()], (url, init) => {
      if (url === "/api/v2/tasks/cancel" && init?.method === "POST") {
        return {
          items: [{ accepted: true, task: task(1, "cancelled"), outcome: null, error: null, stop_confirmed: null }],
          accepted_count: 1,
          rejected_count: 0,
        };
      }
      return undefined;
    });
    // 包装真实 showConfirm：既能断言入参，确认框又照常渲染。
    const realUseToast = toastContext.useToast;
    const confirmCalls: toastContext.ConfirmOptions[] = [];
    const useToastSpy = jest.spyOn(toastContext, "useToast").mockImplementation(() => {
      const real = realUseToast();
      return {
        ...real,
        showConfirm: (options: toastContext.ConfirmOptions) => {
          confirmCalls.push(options);
          return real.showConfirm(options);
        },
      };
    });
    try {
      const dialog = await openSelection();
      const requestClose = jest.fn();
      dialog.addEventListener(MODAL_REQUEST_CLOSE_EVENT, requestClose);
      fireEvent.click(screen.getByRole("button", { name: "删除本任务" }));
      const confirmDialog = await screen.findByRole("dialog", { name: "删除本任务" });
      expect(confirmCalls).toEqual([expect.objectContaining({ title: "删除本任务", danger: true })]);
      expect(confirmCalls[0].message).toContain("进入历史页");
      expect(confirmDialog).toHaveTextContent("进入历史页");
      expect(mockFetch.mock.calls.some(([url]) => url === "/api/v2/tasks/cancel")).toBe(false);

      fireEvent.click(within(confirmDialog).getByRole("button", { name: "确定" }));
      await waitFor(() => expect(screen.getByText("任务已删除")).toBeInTheDocument());
      const calls = mockFetch.mock.calls.filter(([url]) => url === "/api/v2/tasks/cancel");
      expect(calls).toHaveLength(1);
      expect(JSON.parse(String(calls[0][1]?.body))).toEqual({ task_ids: [1] });
      await waitFor(() => expect(screen.queryByRole("dialog", { name: "选择种子文件" })).not.toBeInTheDocument());
      // 删除成功与确认下载一样经 requestModalClose 反向退出。
      expect(requestClose).toHaveBeenCalledTimes(1);
    } finally {
      useToastSpy.mockRestore();
    }
  });

  it("selection dialog 删除本任务被后端拒绝时留在弹窗内显示原因", async () => {
    await renderWithTasks([selectionTask()], (url, init) => {
      if (url === "/api/v2/tasks/cancel" && init?.method === "POST") {
        return {
          items: [{ accepted: false, task: null, outcome: null, error: { code: "invalid_state", message: "任务状态已变化" }, stop_confirmed: null }],
          accepted_count: 0,
          rejected_count: 1,
        };
      }
      return undefined;
    });
    await openSelection();
    fireEvent.click(screen.getByRole("button", { name: "删除本任务" }));
    fireEvent.click(await within(screen.getByRole("dialog", { name: "删除本任务" })).getByRole("button", { name: "确定" }));
    expect(await within(screen.getByRole("dialog", { name: "选择种子文件" })).findByRole("alert")).toHaveTextContent("任务状态已变化");
    expect(screen.queryByText("任务已删除")).toBeNull();
    expect(screen.getByRole("button", { name: "删除本任务" })).toBeEnabled();
  });

  it("selection dialog 右上角「关闭选择弹窗」一步关闭且不发请求", async () => {
    await renderWithTasks([selectionTask()]);
    const dialog = await openSelection();
    const requestClose = jest.fn();
    dialog.addEventListener(MODAL_REQUEST_CLOSE_EVENT, requestClose);
    fireEvent.click(screen.getByRole("button", { name: "关闭选择弹窗" }));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(requestClose).toHaveBeenCalledTimes(1);
    expect(mockFetch.mock.calls.some(([url]) => url === "/api/v2/tasks/cancel")).toBe(false);
  });

  it("selection dialog 提交中「删除本任务」禁用且不弹确认框", async () => {
    let resolveSelection: ((value: unknown) => void) | undefined;
    await renderWithTasks([selectionTask()], (url) => {
      if (url === "/api/v2/tasks/1/selection") {
        return {
          status: 200,
          ok: true,
          json: () => new Promise((resolve) => { resolveSelection = resolve; }),
        };
      }
      return undefined;
    });
    await openSelection();
    fireEvent.click(screen.getByRole("button", { name: "确认下载" }));
    const deleteButton = screen.getByRole("button", { name: "删除本任务" });
    expect(deleteButton).toBeDisabled();
    fireEvent.click(deleteButton);
    expect(screen.queryByRole("dialog", { name: "删除本任务" })).toBeNull();
    expect(mockFetch.mock.calls.some(([url]) => url === "/api/v2/tasks/cancel")).toBe(false);
    await waitFor(() => expect(resolveSelection).toBeDefined());
    await act(async () => {
      resolveSelection?.(selectionResponse());
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
  });
});

describe("TasksPage G4.10/G4.11 种子向导错误与文件重选", () => {
  const PREVIEW = {
    info_hash: "abc123",
    name: "demo",
    total_size: 3072,
    files: [
      { index: 1, path: "demo/a.bin", size: 2048 },
      { index: 2, path: "demo/b.txt", size: 1024 },
    ],
    default_selection: [1, 2],
  };

  function upload(name = "demo.torrent") {
    const input = screen.getByLabelText("上传种子文件") as HTMLInputElement;
    fireEvent.change(input, {
      target: { files: [new File(["d4:infod4:name4:demoe"], name, { type: "application/x-bittorrent" })] },
    });
    return input;
  }

  it("G4.10 创建失败后取消关闭向导，任务页表单错误区不残留本次失败", async () => {
    await renderWithTasks(undefined, (url) => {
      if (url === "/api/v2/tasks/torrent/preview") return PREVIEW;
      if (url === "/api/v2/tasks/torrent") {
        return json(400, { error: { code: "invalid_torrent", message: "种子任务创建失败" } });
      }
      return undefined;
    });
    upload();
    const wizard = await screen.findByRole("dialog", { name: "添加 BT 下载任务" });
    fireEvent.click(within(wizard).getByRole("button", { name: "确认" }));
    // 失败显示在向导内。
    expect(await within(wizard).findByText("种子任务创建失败")).toBeInTheDocument();
    fireEvent.click(within(wizard).getAllByRole("button", { name: "取消" })[0]);
    await waitFor(() =>
      expect(screen.queryByRole("dialog", { name: "添加 BT 下载任务" })).not.toBeInTheDocument(),
    );
    // 页面表单错误区不得残留本次向导失败。
    expect(document.querySelector(".form-error")).toBeNull();
  });

  it("G4.10 创建失败后重试成功关闭向导，任务页表单错误区不残留", async () => {
    let createCalls = 0;
    await renderWithTasks(undefined, (url) => {
      if (url === "/api/v2/tasks/torrent/preview") return PREVIEW;
      if (url === "/api/v2/tasks/torrent") {
        createCalls += 1;
        if (createCalls === 1) {
          return json(400, { error: { code: "invalid_torrent", message: "种子任务创建失败" } });
        }
        return { accepted: true, task: task(31, "queued"), outcome: "created", error: null, stop_confirmed: null };
      }
      return undefined;
    });
    upload();
    const wizard = await screen.findByRole("dialog", { name: "添加 BT 下载任务" });
    fireEvent.click(within(wizard).getByRole("button", { name: "确认" }));
    expect(await within(wizard).findByText("种子任务创建失败")).toBeInTheDocument();
    fireEvent.click(within(wizard).getByRole("button", { name: "确认" }));
    await waitFor(() =>
      expect(screen.queryByRole("dialog", { name: "添加 BT 下载任务" })).not.toBeInTheDocument(),
    );
    expect(document.querySelector(".form-error")).toBeNull();
    expect(await screen.findByText("task-31.bin")).toBeInTheDocument();
  });

  it("G4.11 大写 .TORRENT 扩展名可进入预览", async () => {
    await renderWithTasks(undefined, (url) => {
      if (url === "/api/v2/tasks/torrent/preview") return PREVIEW;
      return undefined;
    });
    upload("demo.TORRENT");
    const wizard = await screen.findByRole("dialog", { name: "添加 BT 下载任务" });
    expect(wizard).toHaveTextContent("a.bin");
    expect(screen.queryByText("请选择 .torrent 文件")).not.toBeInTheDocument();
    expect(
      mockFetch.mock.calls.some(([url]) => url === "/api/v2/tasks/torrent/preview"),
    ).toBe(true);
  });

  it("G4.11 无效文件选择后立即清空输入，可重选同一文件", async () => {
    await renderWithTasks();
    const input = screen.getByLabelText("上传种子文件") as HTMLInputElement;
    // jsdom 不会为文件输入同步 fakepath 值：模拟浏览器赋值，验证处理器主动清空。
    let currentValue = "C:\\fakepath\\x.txt";
    Object.defineProperty(input, "value", {
      configurable: true,
      get: () => currentValue,
      set: (next: string) => {
        currentValue = next;
      },
    });
    const invalid = new File(["x"], "x.txt");
    fireEvent.change(input, { target: { files: [invalid] } });
    expect(await screen.findByText("请选择 .torrent 文件")).toBeInTheDocument();
    // 任何早退路径都清空输入：浏览器层面允许再次选择同一文件。
    expect(input.value).toBe("");
    // 同一文件再次选择仍会触发处理。
    fireEvent.change(input, { target: { files: [invalid] } });
    expect(screen.getAllByText("请选择 .torrent 文件").length).toBeGreaterThan(0);
    expect(input.value).toBe("");
  });
});
