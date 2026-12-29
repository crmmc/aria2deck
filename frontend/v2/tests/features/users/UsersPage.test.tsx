import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";

import { AppProviders } from "@/app/providers";
import { AppRouter } from "@/app/router";
import { UsersPage } from "@/features/users/UsersPage";
import * as toastContext from "@/shared/components/toast-context";
import {
  formatQuotaForForm,
  gibToBytes,
  parseQuotaBytes,
} from "@/features/users/api";
import {
  machineSharePercent,
  storageBarSegments,
  toUserViews,
  usagePercent,
} from "@/features/users/model";
import type { UserResponse } from "@/shared/api/types";

const mockFetch = jest.fn();
global.fetch = mockFetch as unknown as typeof fetch;

const GIB = 1024 ** 3;
const MIB = 1024 ** 2;
/** 涉及密码派生的断言要多等：jsdom 下 PBKDF2 10k 轮是真实的 CPU 开销，默认 1s 在覆盖率采集时会超时。 */
const SLOW = { timeout: 5000 } as const;

const ME: UserResponse = {
  status: "active",
  id: 1,
  username: "admin",
  is_admin: true,
  quota_bytes: 200 * GIB,
  is_initial_password: false,
  pending_delete: false,
  used_bytes: GIB,
  reserved_bytes: 0,
  available_bytes: 199 * GIB,
};

function user(id: number, overrides: Partial<UserResponse> = {}): UserResponse {
  return {
    id,
    username: `user-${id}`,
    status: "active",
    is_admin: false,
    quota_bytes: 100 * GIB,
    is_initial_password: false,
    pending_delete: false,
    used_bytes: 0,
    reserved_bytes: 0,
    available_bytes: 100 * GIB,
    ...overrides,
  };
}

function list(items: UserResponse[], total = items.length): unknown {
  return { items, total, page: 1, page_size: 100 };
}

function json(status: number, body: unknown): unknown {
  return { status, ok: status >= 200 && status < 300, json: () => Promise.resolve(body) };
}

type Init = { method?: string; body?: string };

/** mock 只打 fetch 边界；Authorization/headers 由共享 client 负责，不在断言范围。withRouter 渲染完整路由以观察登出后的跳转。 */
function setup(
  handler: (url: string, init?: Init) => unknown,
  me: UserResponse = ME,
  withRouter = false,
) {
  mockFetch.mockReset();
  mockFetch.mockImplementation(async (url: string, init?: Init) => {
    if (url === "/api/v2/auth/me") return json(200, me);
    if (url === "/api/v2/public/site-info") {
      return json(200, {
        site_title: "Aria2Deck",
        ws_reconnect_max_delay_seconds: 30,
        ws_reconnect_jitter_seconds: 1,
        ws_reconnect_factor: 2,
      });
    }
    if (url === "/api/v2/system/status") {
      return json(200, { download_backend: { status: "ok", message: "" } });
    }
    const result = handler(url, init);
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
    <MemoryRouter initialEntries={["/users"]}>
      <AppProviders>{withRouter ? <AppRouter /> : <UsersPage />}</AppProviders>
    </MemoryRouter>,
  );
}

/** 按 V1 表格「用户名」单元格定位行：弹窗文案里也会出现用户名，不能直接用 getByText。 */
function rowOf(username: string): HTMLElement {
  const name = Array.from(document.querySelectorAll(".admin-user-name strong")).find(
    (candidate) => candidate.textContent === username,
  );
  if (name === undefined) throw new Error(`未找到用户名 ${username} 的行`);
  return name.closest("tr") as HTMLElement;
}

function userListCalls(): Init[] {
  return mockFetch.mock.calls
    .filter(([url]) => typeof url === "string" && url.startsWith("/api/v2/users"))
    .map(([, init]) => (init ?? {}) as Init);
}

// jsdom 没有实现 <dialog>.showModal/close；V1 弹窗（ModalOverlay）依赖它。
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
  document.querySelectorAll("dialog").forEach((dialog) => dialog.removeAttribute("open"));
  if (originalShowModal) {
    Object.defineProperty(HTMLDialogElement.prototype, "showModal", {
      configurable: true,
      value: originalShowModal,
    });
  } else {
    Reflect.deleteProperty(HTMLDialogElement.prototype, "showModal");
  }
  if (originalClose) {
    Object.defineProperty(HTMLDialogElement.prototype, "close", {
      configurable: true,
      value: originalClose,
    });
  } else {
    Reflect.deleteProperty(HTMLDialogElement.prototype, "close");
  }
});

describe("UsersPage 列表（Demo 表格）", () => {
  it("renders the Demo table, current-account marker, storage meter and totals", async () => {
    setup(() =>
      list([
        ME,
        user(2, {
          username: "alice",
          used_bytes: 50 * GIB,
          reserved_bytes: 10 * GIB,
          available_bytes: 40 * GIB,
        }),
      ]),
    );
    expect(await screen.findByText("alice")).toBeInTheDocument();
    expect(screen.getByText("用户管理")).toBeInTheDocument();
    expect(screen.getByText("管理账号、角色与存储配额")).toBeInTheDocument();

    const table = document.querySelector("table.admin-table.admin-user-table") as HTMLTableElement;
    expect(table).not.toBeNull();
    expect(document.querySelector(".admin-table-panel")).not.toBeNull();
    const headers = Array.from(table.querySelectorAll("thead th")).map((cell) => cell.textContent);
    expect(headers).toEqual([
      "ID",
      "用户名",
      "角色",
      "状态",
      "存储用量 / 配额 / 可用 / 全站占比",
      "操作",
    ]);

    expect(within(rowOf("admin")).getByText("当前账号")).toBeInTheDocument();
    expect(within(rowOf("admin")).getByText("管理员").className).toBe("status-badge status-active");
    expect(within(rowOf("alice")).getByText("普通用户").className).toBe("status-badge");

    const aliceRow = rowOf("alice");
    expect(aliceRow.textContent).toContain("50.0 GB / 100 GB");
    expect(aliceRow.textContent).toContain("可用 40.0 GB");
    expect(aliceRow.textContent).toContain("预留 10.0 GB");
    expect(aliceRow.textContent).toContain("全站 98.0%");
    expect(within(aliceRow).getByRole("meter", { name: "alice 配额使用 50.0%" })).toHaveAttribute("aria-valuenow", "50");
    expect(aliceRow.querySelector(".admin-quota-used")).not.toBeNull();
    expect(aliceRow.querySelector(".admin-quota-reserved")).not.toBeNull();

    const footer = document.querySelector(".admin-table-footer") as HTMLElement;
    expect(footer.textContent).toContain("共 2 个用户");
    expect(footer.textContent).toContain("已使用 51.0 GB · 配额合计 300 GB");
  });

  it("renders separate used and reserved widths and survives a zero quota", async () => {
    setup(() =>
      list([
        ME,
        user(2, { username: "warn", used_bytes: 85, quota_bytes: 100, available_bytes: 15 }),
        user(3, { username: "danger", used_bytes: 95, quota_bytes: 100, available_bytes: 5 }),
        user(4, { username: "noquota", used_bytes: 0, quota_bytes: 0, available_bytes: 0 }),
      ]),
    );
    await screen.findByText("warn");
    const styleOf = (username: string) =>
      (rowOf(username).querySelector(".admin-quota-used") as HTMLElement).getAttribute("style") ?? "";
    expect(styleOf("warn")).toContain("width: 85%");
    expect(styleOf("danger")).toContain("width: 95%");
    expect(styleOf("noquota")).toContain("width: 0%");
    expect(within(rowOf("noquota")).getByRole("meter", { name: "noquota 配额使用 0.0%" })).toHaveAttribute("aria-valuenow", "0");
  });

  it("hides the delete button on the current admin row and keeps edit", async () => {
    setup(() => list([ME, user(2)]));
    await screen.findByText("admin");
    const selfRow = rowOf("admin");
    expect(within(selfRow).getByRole("button", { name: "编辑用户 admin" })).toBeInTheDocument();
    expect(within(selfRow).queryByRole("button", { name: "删除用户 admin" })).toBeNull();
    expect(within(rowOf("user-2")).getByRole("button", { name: "删除用户 user-2" })).toBeInTheDocument();
  });

  it("renders an empty table with real zero totals", async () => {
    setup(() => list([]));
    expect(await screen.findByText("共 0 个用户")).toBeInTheDocument();
    expect(document.querySelectorAll(".admin-user-table tbody tr")).toHaveLength(0);
    expect(document.querySelector(".admin-table-footer")?.textContent).toContain("已使用 0 B · 配额合计 0 B");
  });

  it("aggregates every V2 page in order and drops pending-delete users", async () => {
    setup((url) => {
      if (url.includes("page=2")) {
        return list([user(101), user(102, { pending_delete: true })], 103);
      }
      if (url.includes("page=3")) return list([], 103);
      return list(
        Array.from({ length: 100 }, (_unused, index) => user(index + 1)),
        103,
      );
    });
    expect(await screen.findByText("user-101")).toBeInTheDocument();
    expect(screen.getByText("user-100")).toBeInTheDocument();
    // 后台清理中的账号按 V1 口径不进入列表。
    expect(screen.queryByText("user-102")).toBeNull();
    const urls = mockFetch.mock.calls
      .map(([url]) => url as string)
      .filter((url) => url.startsWith("/api/v2/users"));
    expect(urls.some((url) => url.includes("page=1") && url.includes("page_size=100"))).toBe(true);
    expect(urls.some((url) => url.includes("page=2"))).toBe(true);
  });

  it("G4.7 离开页面后不再请求剩余分页", async () => {
    const pending: { resolve: (value: unknown) => void }[] = [];
    const view = setup((url) => {
      if (url.includes("page=2")) {
        return new Promise((resolve) => {
          pending.push({ resolve });
        });
      }
      if (url.includes("page=3")) return list([], 103);
      return list(
        Array.from({ length: 100 }, (_unused, index) => user(index + 1)),
        103,
      );
    });
    // 全量聚合完成前列表不渲染：以第 2 页请求已发出为准。
    await waitFor(() => expect(pending).toHaveLength(1));
    view.unmount();
    pending[0].resolve(list([user(101)], 103));
    await act(async () => {
      await Promise.resolve();
    });
    const urls = mockFetch.mock.calls.map(([url]) => String(url));
    expect(urls.filter((url) => url.startsWith("/api/v2/users"))).toHaveLength(2);
  });

  it("shows the V1 load error card", async () => {
    setup(() => json(500, { error: { code: "internal", message: "后端炸了" } }));
    expect(await screen.findByText("后端炸了")).toBeInTheDocument();
    expect(document.querySelector(".card.text-danger")).not.toBeNull();
  });

  it("redirects non-admins to /tasks and never lists users", async () => {
    mockFetch.mockReset();
    mockFetch.mockImplementation(async (url: string) => {
      if (url === "/api/v2/auth/me") return json(200, { ...ME, is_admin: false });
      return json(200, list([]));
    });
    render(
      <MemoryRouter initialEntries={["/users"]}>
        <AppProviders>
          <Routes>
            <Route path="/users" element={<UsersPage />} />
            <Route path="/tasks" element={<div>任务页占位</div>} />
          </Routes>
        </AppProviders>
      </MemoryRouter>,
    );
    expect(await screen.findByText("任务页占位")).toBeInTheDocument();
    expect(
      mockFetch.mock.calls.find(([url]) => (url as string).startsWith("/api/v2/users")),
    ).toBeUndefined();
  });
});

describe("UsersPage 创建用户（Demo 表单）", () => {
  it("creates a user with hashed password, initial-password marker and quota bytes", async () => {
    setup((url, init) => {
      if (init?.method === "POST" && url === "/api/v2/users") {
        return user(9, { username: "bob", is_initial_password: true });
      }
      return list([ME]);
    });
    await screen.findByText("admin");

    const form = document.querySelector("#admin-user-create-form") as HTMLFormElement;
    expect(document.querySelector(".admin-user-create-grid")).not.toBeNull();
    expect(within(form).getByLabelText("存储配额")).toHaveValue(10);
    expect(within(form).queryByRole("alert")).toBeNull();
    fireEvent.change(within(form).getByLabelText("用户名"), { target: { value: "bob" } });
    fireEvent.change(within(form).getByLabelText("密码"), { target: { value: "secret123" } });
    fireEvent.change(within(form).getByLabelText("存储配额"), { target: { value: "2" } });
    fireEvent.change(within(form).getByLabelText("存储配额单位"), { target: { value: "MB" } });
    fireEvent.click(within(form).getByLabelText("管理员"));
    fireEvent.submit(form);

    await waitFor(() => {
      const post = mockFetch.mock.calls.find(
        ([url, init]) => init?.method === "POST" && url === "/api/v2/users",
      );
      expect(post).toBeDefined();
      expect(JSON.parse(post![1].body as string)).toEqual({
        username: "bob",
        // 独立基准：pbkdf2_hmac('sha256', b'secret123', sha256(b'bob').hexdigest().encode(), 10000)
        password: "ca95e432502136463589237a06357aa4c30db1f8be3e3a4a9cf6ac57df638337",
        is_admin: true,
        is_initial_password: true,
        quota_bytes: 2 * MIB,
      });
    }, SLOW);

    expect(within(form).getByLabelText("用户名")).toHaveValue("");
    expect(within(form).getByLabelText("密码")).toHaveValue("");
    expect(within(form).getByLabelText("存储配额")).toHaveValue(10);
    expect(within(form).getByLabelText("存储配额单位")).toHaveValue("GB");
    expect(within(form).getByLabelText("管理员")).not.toBeChecked();
    expect(await screen.findByText("bob")).toBeInTheDocument();
    expect(await screen.findByText("用户已创建")).toBeInTheDocument();
  });

  it("G4.6 创建用户名与盐派生共用与后端一致的规范化结果", async () => {
    setup((url, init) => {
      if (init?.method === "POST" && url === "/api/v2/users") {
        return user(9, { username: "bob" });
      }
      return list([ME]);
    });
    await screen.findByText("admin");

    const form = document.querySelector("#admin-user-create-form") as HTMLFormElement;
    // U+0085/U+001C–U+001F 只出现在首尾：JS trim 不去除、Python strip 去除；前后端必须一致。
    fireEvent.change(within(form).getByLabelText("用户名"), { target: { value: " \u0085\u001cbob\u001f\u0085 " } });
    fireEvent.change(within(form).getByLabelText("密码"), { target: { value: "secret123" } });
    fireEvent.submit(form);

    await waitFor(() => {
      const post = mockFetch.mock.calls.find(
        ([url, init]) => init?.method === "POST" && url === "/api/v2/users",
      );
      expect(post).toBeDefined();
      expect(JSON.parse(post![1].body as string)).toEqual({
        username: "bob",
        // 独立基准：pbkdf2_hmac('sha256', b'secret123', sha256(b'bob').hexdigest().encode(), 10000)
        password: "ca95e432502136463589237a06357aa4c30db1f8be3e3a4a9cf6ac57df638337",
        is_admin: false,
        is_initial_password: true,
        quota_bytes: 10 * GIB,
      });
    }, SLOW);
  });

  it("G4.6 编辑改名提交的用户名与盐派生共用规范化结果", async () => {
    setup((url, init) => {
      if (init?.method === "PATCH" && String(url).startsWith("/api/v2/users/")) {
        return user(2, { username: "carol" });
      }
      return list([ME, user(2, { username: "bob" })]);
    });
    await screen.findByText("bob");

    fireEvent.click(screen.getAllByRole("button", { name: "编辑用户 bob" })[0]);
    const dialog = screen.getByRole("dialog", { name: "编辑用户 bob" });
    fireEvent.change(within(dialog).getByLabelText("用户名"), { target: { value: " \u0085\u001cCarOL\u001f\u0085 " } });
    fireEvent.change(within(dialog).getByLabelText("新密码"), { target: { value: "secret123" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "保存修改" }));

    await waitFor(() => {
      const patch = mockFetch.mock.calls.find(
        ([url, init]) => init?.method === "PATCH" && String(url).startsWith("/api/v2/users/"),
      );
      expect(patch).toBeDefined();
      expect(JSON.parse(patch![1].body as string)).toEqual({
        username: "carol",
        // 独立基准：pbkdf2_hmac('sha256', b'secret123', sha256(b'carol').hexdigest().encode(), 10000)
        password: "e2f2ea05870964b3d173c833c859fc51caf82d62c55fbe0a021beef037910af9",
        is_initial_password: true,
      });
    }, SLOW);
  });

  it("rejects missing credentials before sending anything", async () => {
    setup(() => list([ME]));
    await screen.findByText("admin");
    const form = document.querySelector("#admin-user-create-form") as HTMLFormElement;
    fireEvent.submit(form);
    expect(await within(form).findByRole("alert")).toHaveTextContent("请填写用户名和密码");
    expect(userListCalls().find((init) => init.method === "POST")).toBeUndefined();
  });

  it("rejects a non-positive quota before sending anything", async () => {
    setup(() => list([ME]));
    await screen.findByText("admin");
    const form = document.querySelector("#admin-user-create-form") as HTMLFormElement;
    fireEvent.change(within(form).getByLabelText("用户名"), { target: { value: "bob" } });
    fireEvent.change(within(form).getByLabelText("密码"), { target: { value: "secret123" } });
    fireEvent.change(within(form).getByLabelText("存储配额"), { target: { value: "0" } });
    fireEvent.submit(form);
    expect(await screen.findByText("配额必须为正数")).toBeInTheDocument();
    expect(userListCalls().find((init) => init.method === "POST")).toBeUndefined();
  });

  it("shows the backend conflict message inline", async () => {
    setup((url, init) => {
      if (init?.method === "POST" && url === "/api/v2/users") {
        return json(409, { error: { code: "duplicate_resource", message: "用户名已存在" } });
      }
      return list([ME]);
    });
    await screen.findByText("admin");
    const form = document.querySelector("#admin-user-create-form") as HTMLFormElement;
    fireEvent.change(within(form).getByLabelText("用户名"), { target: { value: "bob" } });
    fireEvent.change(within(form).getByLabelText("密码"), { target: { value: "secret123" } });
    fireEvent.submit(form);
    expect(await screen.findByText("用户名已存在", undefined, SLOW)).toBeInTheDocument();
    expect(document.querySelector(".admin-create-error")).not.toBeNull();
  });
});

describe("UsersPage 编辑用户（Demo 弹窗 + V2 局部更新）", () => {
  function openEdit(username: string) {
    fireEvent.click(within(rowOf(username)).getByRole("button", { name: `编辑用户 ${username}` }));
    return screen.getByRole("dialog", { name: `编辑用户 ${username}` });
  }

  it("shows the Demo occupancy summary and disables self role edit", async () => {
    setup(() => list([ME, user(2, { username: "alice", used_bytes: 50 * GIB, reserved_bytes: 10 * GIB, available_bytes: 40 * GIB })]));
    await screen.findByText("alice");
    const dialog = openEdit("alice");
    expect(dialog.textContent).toContain("编辑用户 alice");
    expect(dialog.textContent).toContain("当前已使用 50.0 GB，预留 10.0 GB，可用 40.0 GB。");
    const role = within(dialog).getByLabelText("角色") as HTMLSelectElement;
    expect(role).not.toBeDisabled();
    expect(role).toHaveValue("user");
    expect(within(dialog).getByLabelText("存储配额单位")).toHaveValue("GB");
    expect(within(dialog).getByLabelText("存储配额单位")).toHaveAttribute("readonly");
    expect(within(dialog).getByLabelText("存储配额")).toHaveAttribute("step", "any");
    expect(document.querySelectorAll("#admin-user-edit-form .field-note")).toHaveLength(4);
    fireEvent.click(within(dialog).getByRole("button", { name: "取消" }));
    expect(screen.queryByRole("dialog")).toBeNull();

    const selfDialog = openEdit("admin");
    expect(within(selfDialog).getByLabelText("角色")).toBeDisabled();
    expect(selfDialog.textContent).toContain("当前账号的角色不可修改。");
    fireEvent.click(within(selfDialog).getByRole("button", { name: "取消" }));
  });

  it("focuses the username and restores the row action focus after closing", async () => {
    setup(() => list([ME, user(2, { username: "alice" })]));
    await screen.findByText("alice");
    const trigger = within(rowOf("alice")).getByRole("button", { name: "编辑用户 alice" });
    trigger.focus();
    fireEvent.click(trigger);
    const dialog = screen.getByRole("dialog", { name: "编辑用户 alice" });
    expect(within(dialog).getByLabelText("用户名")).toHaveFocus();

    fireEvent.click(within(dialog).getByRole("button", { name: "取消" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(trigger).toHaveFocus();
  });

  it("sends only the changed quota and never the initial-password field", async () => {
    setup((url, init) => {
      if (init?.method === "PATCH") return user(2, { username: "alice", quota_bytes: 3 * GIB });
      return list([ME, user(2, { username: "alice", quota_bytes: GIB })]);
    });
    await screen.findByText("alice");
    const dialog = openEdit("alice");
    expect(within(dialog).getByLabelText("存储配额")).toHaveValue(1);
    fireEvent.change(within(dialog).getByLabelText("存储配额"), { target: { value: "3" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "保存修改" }));

    await waitFor(() => {
      const patch = mockFetch.mock.calls.find(([, init]) => init?.method === "PATCH");
      expect(patch).toBeDefined();
      expect(JSON.parse(patch![1].body as string)).toEqual({ quota_bytes: 3 * GIB });
    });
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(await screen.findByText("用户信息已更新")).toBeInTheDocument();
  });

  it("changes the role without submitting an untouched fractional quota", async () => {
    const originalQuota = GIB + 1;
    setup((url, init) => {
      if (init?.method === "PATCH") return user(2, { username: "alice", is_admin: true, quota_bytes: originalQuota });
      return list([ME, user(2, { username: "alice", quota_bytes: originalQuota })]);
    });
    await screen.findByText("alice");
    const dialog = openEdit("alice");
    expect((within(dialog).getByLabelText("存储配额") as HTMLInputElement).value).toBe(String(originalQuota / GIB));
    fireEvent.change(within(dialog).getByLabelText("角色"), { target: { value: "admin" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "保存修改" }));
    await waitFor(() => {
      const patch = mockFetch.mock.calls.find(([, init]) => init?.method === "PATCH");
      expect(JSON.parse(patch![1].body as string)).toEqual({ is_admin: true });
    });
  });

  it.each([1, GIB + 1])("closes an untouched %i-byte quota without any PATCH", async (quotaBytes) => {
    setup(() => list([ME, user(2, { username: "alice", quota_bytes: quotaBytes })]));
    await screen.findByText("alice");
    const dialog = openEdit("alice");
    expect((within(dialog).getByLabelText("存储配额") as HTMLInputElement).value).toBe(String(quotaBytes / GIB));
    fireEvent.click(within(dialog).getByRole("button", { name: "保存修改" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(mockFetch.mock.calls.find(([, init]) => init?.method === "PATCH")).toBeUndefined();
  });

  it("rejects an empty username before sending anything", async () => {
    setup(() => list([ME, user(2, { username: "alice" })]));
    await screen.findByText("alice");
    const dialog = openEdit("alice");
    fireEvent.change(within(dialog).getByLabelText("用户名"), { target: { value: "" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "保存修改" }));
    expect(await screen.findByText("请输入用户名")).toBeInTheDocument();
    expect(mockFetch.mock.calls.find(([, init]) => init?.method === "PATCH")).toBeUndefined();
  });

  it("C07: renaming without a new password is refused locally with the V2 message", async () => {
    setup(() => list([ME, user(2, { username: "alice" })]));
    await screen.findByText("alice");
    const dialog = openEdit("alice");
    fireEvent.change(within(dialog).getByLabelText("用户名"), { target: { value: "alice-neu" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "保存修改" }));
    expect(await screen.findByText("修改用户名时必须同时提供新密码")).toBeInTheDocument();
    expect(mockFetch.mock.calls.find(([, init]) => init?.method === "PATCH")).toBeUndefined();
    expect(dialog).toBeInTheDocument();
  });

  it("renames with a new password derived from the new username and marks it initial", async () => {
    setup((url, init) => {
      if (init?.method === "PATCH") return user(2, { username: "alice-neu", is_initial_password: true });
      return list([ME, user(2, { username: "alice" })]);
    });
    await screen.findByText("alice");
    const dialog = openEdit("alice");
    fireEvent.change(within(dialog).getByLabelText("用户名"), { target: { value: "alice-neu" } });
    fireEvent.change(within(dialog).getByLabelText("新密码"), { target: { value: "newpass123" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "保存修改" }));

    await waitFor(() => {
      const patch = mockFetch.mock.calls.find(([, init]) => init?.method === "PATCH");
      expect(patch).toBeDefined();
      expect(JSON.parse(patch![1].body as string)).toEqual({
        username: "alice-neu",
        // 独立基准：盐 = sha256('alice-neu')，密码 'newpass123'。
        password: "c70a4f39acbecbe3ebb29528cd543184c72b9a3705a1dc771d80392aa2f6a946",
        // 管理员改他人密码 → 标记初始密码（V1 user_service.py:317）。
        is_initial_password: true,
      });
    }, SLOW);
    expect(await screen.findByText("alice-neu")).toBeInTheDocument();
    expect(mockFetch.mock.calls.filter(([url]) => url === "/api/v2/auth/me")).toHaveLength(1);
    expect(await screen.findByText("用户信息已更新")).toBeInTheDocument();
    expect(mockFetch.mock.calls.filter(([url]) => url === "/api/v2/auth/logout")).toHaveLength(0);
  });

  it.each([
    { title: "仅改自己密码", renamed: false },
    { title: "同时改自己用户名和密码", renamed: true },
  ])("D25 管理员$title 时明确提示、调用 logout 并进入登录页，不再请求 /auth/me", async ({ renamed }) => {
    setup((url, init) => {
      if (init?.method === "PATCH") return renamed ? { ...ME, username: "admin-new" } : ME;
      if (url === "/api/v2/auth/logout") return { ok: true };
      return list([ME, user(2)]);
    }, ME, true);
    await screen.findByText("admin");
    const dialog = openEdit("admin");
    if (renamed) {
      fireEvent.change(within(dialog).getByLabelText("用户名"), { target: { value: "admin-new" } });
    }
    fireEvent.change(within(dialog).getByLabelText("新密码"), { target: { value: "adminpass" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "保存修改" }));

    expect(await screen.findByText("密码已修改，请重新登录")).toBeInTheDocument();
    await waitFor(() => {
      expect(screen.getByRole("button", { name: "登录" })).toBeInTheDocument();
    }, SLOW);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.queryByText("用户信息已更新")).not.toBeInTheDocument();
    const calls = mockFetch.mock.calls.map(([url, init]) => [String(url), init?.method]);
    expect(calls.filter(([url]) => url === "/api/v2/auth/me")).toHaveLength(1);
    expect(calls.filter(([url, method]) => url === "/api/v2/auth/logout" && method === "POST")).toHaveLength(1);
    const patch = mockFetch.mock.calls.find(([, init]) => init?.method === "PATCH");
    const body = JSON.parse(patch![1].body as string) as Record<string, unknown>;
    expect(body.is_initial_password).toBe(false);
    if (renamed) {
      expect(body.username).toBe("admin-new");
    } else {
      expect(body).not.toHaveProperty("username");
    }
  });

  it("does not mark the initial password when an admin resets their own password", async () => {
    setup((url, init) => {
      if (init?.method === "PATCH") return { ...ME, is_initial_password: false };
      return list([ME, user(2)]);
    });
    await screen.findByText("admin");
    const dialog = openEdit("admin");
    fireEvent.change(within(dialog).getByLabelText("新密码"), { target: { value: "adminpass" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "保存修改" }));
    await waitFor(() => {
      const patch = mockFetch.mock.calls.find(([, init]) => init?.method === "PATCH");
      expect(JSON.parse(patch![1].body as string)).toEqual({
        password: "80d0b0f3f7511f36a881829823a247ae270d836a11294fa028ef74dedc37e748",
        is_initial_password: false,
      });
    }, SLOW);
  });

  it("keeps the dialog open with the backend message on a rejected PATCH", async () => {
    setup((url, init) => {
      if (init?.method === "PATCH") {
        return json(409, { error: { code: "duplicate_resource", message: "用户名已被占用" } });
      }
      return list([ME, user(2, { username: "alice" })]);
    });
    await screen.findByText("alice");
    const dialog = openEdit("alice");
    fireEvent.change(within(dialog).getByLabelText("用户名"), { target: { value: "bob" } });
    fireEvent.change(within(dialog).getByLabelText("新密码"), { target: { value: "newpass123" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "保存修改" }));
    expect(await screen.findByText("用户名已被占用", undefined, SLOW)).toBeInTheDocument();
    expect(dialog).toBeInTheDocument();
  });

  it("reports a vanished user instead of PATCHing", async () => {
    setup((url, init) => {
      if (init?.method === "DELETE") return json(202, { ok: true, state: "pending", accepted: true });
      return list([ME, user(2, { username: "alice" })]);
    });
    await screen.findByText("alice");
    const dialog = openEdit("alice");
    // 打开编辑后该用户被别处删除：列表里已无此人。
    fireEvent.click(within(rowOf("alice")).getByRole("button", { name: "删除用户 alice" }));
    const deleteDialog = await screen.findByLabelText("删除用户");
    fireEvent.click(within(deleteDialog).getByRole("button", { name: "删除用户" }));
    await waitFor(() => expect(screen.queryByLabelText("删除用户")).toBeNull());

    fireEvent.click(within(dialog).getByRole("button", { name: "保存修改" }));
    expect(await screen.findByText("用户不存在或已被删除")).toBeInTheDocument();
    expect(mockFetch.mock.calls.find(([, init]) => init?.method === "PATCH")).toBeUndefined();
  });

  it("rejects a non-positive quota in the edit dialog", async () => {
    setup(() => list([ME, user(2, { username: "alice" })]));
    await screen.findByText("alice");
    const dialog = openEdit("alice");
    fireEvent.change(within(dialog).getByLabelText("存储配额"), { target: { value: "0" } });
    fireEvent.submit(dialog.querySelector("form") as HTMLFormElement);
    expect(await screen.findByText("配额必须为正数")).toBeInTheDocument();
    expect(mockFetch.mock.calls.find(([, init]) => init?.method === "PATCH")).toBeUndefined();
  });
});

describe("UsersPage 删除用户（Demo 弹窗 + V2 202 受理）", () => {
  it("confirms then reports acceptance, not physical deletion", async () => {
    setup((url, init) => {
      if (init?.method === "DELETE") return json(202, { ok: true, state: "pending", accepted: true });
      return list([ME, user(2, { username: "alice" })]);
    });
    await screen.findByText("alice");
    fireEvent.click(within(rowOf("alice")).getByRole("button", { name: "删除用户 alice" }));
    const dialog = screen.getByRole("dialog", { name: "删除用户" });
    expect(dialog.textContent).toContain("确定删除“alice”吗？其文件会在后台继续清理。");
    expect(within(dialog).getByRole("button", { name: "返回" })).toHaveFocus();
    fireEvent.click(within(dialog).getByRole("button", { name: "删除用户" }));
    expect(await screen.findByText("删除已受理，后台清理进行中")).toBeInTheDocument();
    expect(screen.queryByText("alice")).toBeNull();
  });

  it("keeps the busy delete modal open and prevents duplicate requests", async () => {
    let resolveDelete!: (value: unknown) => void;
    const pendingDelete = new Promise((resolve) => { resolveDelete = resolve; });
    setup((url, init) => {
      if (init?.method === "DELETE") return pendingDelete;
      return list([ME, user(2, { username: "alice" })]);
    });
    await screen.findByText("alice");
    fireEvent.click(within(rowOf("alice")).getByRole("button", { name: "删除用户 alice" }));
    const dialog = screen.getByRole("dialog", { name: "删除用户" });
    fireEvent.click(within(dialog).getByRole("button", { name: "删除用户" }));

    const busyButton = await within(dialog).findByRole("button", { name: "删除中..." });
    expect(busyButton).toBeDisabled();
    expect(within(dialog).getByRole("button", { name: "返回" })).toBeDisabled();
    expect(within(dialog).getByRole("button", { name: "关闭对话框" })).toBeDisabled();
    fireEvent.click(busyButton);
    expect(mockFetch.mock.calls.filter(([, init]) => init?.method === "DELETE")).toHaveLength(1);

    resolveDelete(json(202, { ok: true, state: "pending", accepted: true }));
    expect(await screen.findByText("删除已受理，后台清理进行中")).toBeInTheDocument();
  });

  it("keeps the dialog and surfaces the failure toast", async () => {
    setup((url, init) => {
      if (init?.method === "DELETE") {
        return json(409, { error: { code: "content_busy", message: "用户仍有未清理的任务、文件或打包" } });
      }
      return list([ME, user(2, { username: "alice" })]);
    });
    await screen.findByText("alice");
    fireEvent.click(within(rowOf("alice")).getByRole("button", { name: "删除用户 alice" }));
    const dialog = screen.getByRole("dialog", { name: "删除用户" });
    fireEvent.click(within(dialog).getByRole("button", { name: "删除用户" }));
    expect(
      await screen.findByText("用户仍有未清理的任务、文件或打包"),
    ).toBeInTheDocument();
    expect(screen.getByLabelText("删除用户")).toBeInTheDocument();
    expect(rowOf("alice")).toBeInTheDocument();
  });

  it("does not request a delete when cancelled", async () => {
    setup(() => list([ME, user(2, { username: "alice" })]));
    await screen.findByText("alice");
    fireEvent.click(within(rowOf("alice")).getByRole("button", { name: "删除用户 alice" }));
    fireEvent.click(within(screen.getByLabelText("删除用户")).getByRole("button", { name: "返回" }));
    await waitFor(() => expect(screen.queryByLabelText("删除用户")).toBeNull());
    expect(mockFetch.mock.calls.find(([, init]) => init?.method === "DELETE")).toBeUndefined();
  });
});

describe("UsersPage 移动卡片布局", () => {
  const originalWidth = window.innerWidth;

  function setViewportWidth(width: number) {
    Object.defineProperty(window, "innerWidth", { value: width, configurable: true });
    window.dispatchEvent(new Event("resize"));
  }

  beforeEach(() => {
    setViewportWidth(390);
  });

  afterEach(() => {
    // 只还原宽度、不再派发 resize：上一个测试的组件此刻尚未卸载，派发会触发 act 警告。
    Object.defineProperty(window, "innerWidth", { value: originalWidth, configurable: true });
  });

  it("用卡片展示用户名、角色、配额用量与进度条，不再渲染表格", async () => {
    setup(() =>
      list([
        ME,
        user(2, {
          username: "alice",
          used_bytes: 50 * GIB,
          reserved_bytes: 10 * GIB,
          available_bytes: 40 * GIB,
        }),
      ]),
    );
    const aliceCard = await screen.findByTestId("user-card-2");
    expect(document.querySelector("table")).toBeNull();
    expect(document.querySelectorAll(".user-mobile-card")).toHaveLength(2);

    expect(within(aliceCard).getByText("alice")).toBeInTheDocument();
    expect(within(aliceCard).getByText("普通用户").className).toBe("status-badge");
    expect(aliceCard.textContent).toContain("50.0 GB / 100 GB");
    expect(aliceCard.textContent).toContain("可用 40.0 GB");
    expect(aliceCard.textContent).toContain("预留 10.0 GB");
    expect(aliceCard.textContent).toContain("全站 98.0%");
    expect(within(aliceCard).getByRole("meter", { name: "alice 配额使用 50.0%" }))
      .toHaveAttribute("aria-valuenow", "50");
    expect(aliceCard.querySelector(".admin-quota-used")).not.toBeNull();
    expect(aliceCard.querySelector(".admin-quota-reserved")).not.toBeNull();
    expect(within(aliceCard).getByRole("button", { name: "编辑用户 alice" })).toBeInTheDocument();
    expect(within(aliceCard).getByRole("button", { name: "删除用户 alice" })).toBeInTheDocument();

    const selfCard = screen.getByTestId("user-card-1");
    expect(within(selfCard).getByText("当前账号")).toBeInTheDocument();
    expect(within(selfCard).getByText("管理员").className).toBe("status-badge status-active");
    expect(within(selfCard).queryByRole("button", { name: "删除用户 admin" })).toBeNull();

    const footer = document.querySelector(".admin-table-footer") as HTMLElement;
    expect(footer.textContent).toContain("共 2 个用户");
    expect(footer.textContent).toContain("已使用 51.0 GB · 配额合计 300 GB");
  });

  it("卡片上的编辑与删除按钮走与桌面一致的既有流程", async () => {
    setup((url, init) => {
      if (init?.method === "DELETE") return json(202, { ok: true, state: "pending", accepted: true });
      return list([ME, user(2, { username: "alice" })]);
    });
    const aliceCard = await screen.findByTestId("user-card-2");

    fireEvent.click(within(aliceCard).getByRole("button", { name: "编辑用户 alice" }));
    const editDialog = screen.getByRole("dialog", { name: "编辑用户 alice" });
    expect(editDialog.textContent).toContain("编辑用户 alice");
    fireEvent.click(within(editDialog).getByRole("button", { name: "取消" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

    fireEvent.click(within(aliceCard).getByRole("button", { name: "删除用户 alice" }));
    const deleteDialog = screen.getByRole("dialog", { name: "删除用户" });
    fireEvent.click(within(deleteDialog).getByRole("button", { name: "删除用户" }));
    expect(await screen.findByText("删除已受理，后台清理进行中")).toBeInTheDocument();
    expect(mockFetch.mock.calls.filter(([, init]) => init?.method === "DELETE")).toHaveLength(1);
  });

  it("卡片头部只给冻结与锁定补状态徽标，正常状态不加", async () => {
    setup(() =>
      list([
        ME,
        user(2, { username: "alice", status: "frozen" }),
        user(3, { username: "bob", status: "locked" }),
      ]),
    );
    const aliceCard = await screen.findByTestId("user-card-2");
    expect(within(aliceCard).getByText("冻结").className).toBe("status-badge");
    expect(aliceCard.querySelectorAll(".user-mobile-badges .status-badge")).toHaveLength(2);

    const bobCard = screen.getByTestId("user-card-3");
    expect(within(bobCard).getByText("锁定").className).toBe("status-badge status-danger");

    const selfCard = screen.getByTestId("user-card-1");
    expect(within(selfCard).queryByText("正常")).toBeNull();
    expect(selfCard.querySelectorAll(".user-mobile-badges .status-badge")).toHaveLength(1);
  });

  it("卡片上的冻结按钮走确认流程并回写状态", async () => {
    setup((url, init) => {
      if (init?.method === "PATCH" && url === "/api/v2/users/2") {
        return user(2, { username: "alice", status: "frozen" });
      }
      return list([ME, user(2, { username: "alice" })]);
    });
    const aliceCard = await screen.findByTestId("user-card-2");
    expect(within(aliceCard).queryByRole("button", { name: "解冻用户 alice" })).toBeNull();
    fireEvent.click(within(aliceCard).getByRole("button", { name: "冻结用户 alice" }));

    const dialog = screen.getByRole("dialog", { name: "冻结用户 alice" });
    fireEvent.click(within(dialog).getByRole("button", { name: "冻结账号" }));

    await waitFor(() => {
      const patch = mockFetch.mock.calls.find(([, init]) => init?.method === "PATCH");
      expect(patch).toBeDefined();
      expect(patch![0]).toBe("/api/v2/users/2");
      expect(JSON.parse(patch![1].body as string)).toEqual({ status: "frozen" });
    });
    expect(await screen.findByText("账号已冻结")).toBeInTheDocument();
    const refreshed = screen.getByTestId("user-card-2");
    expect(within(refreshed).getByText("冻结")).toBeInTheDocument();
    expect(within(refreshed).getByRole("button", { name: "解冻用户 alice" })).toBeInTheDocument();
  });

  it("冻结账号的卡片把冻结换成解冻，确认后回到正常", async () => {
    setup((url, init) => {
      if (init?.method === "PATCH" && url === "/api/v2/users/2") {
        return user(2, { username: "alice", status: "active" });
      }
      return list([ME, user(2, { username: "alice", status: "frozen" })]);
    });
    const aliceCard = await screen.findByTestId("user-card-2");
    expect(within(aliceCard).queryByRole("button", { name: "冻结用户 alice" })).toBeNull();
    fireEvent.click(within(aliceCard).getByRole("button", { name: "解冻用户 alice" }));

    const dialog = screen.getByRole("dialog", { name: "解冻用户 alice" });
    fireEvent.click(within(dialog).getByRole("button", { name: "解冻账号" }));

    expect(await screen.findByText("账号已解冻")).toBeInTheDocument();
    const refreshed = screen.getByTestId("user-card-2");
    expect(within(refreshed).getByRole("button", { name: "冻结用户 alice" })).toBeInTheDocument();
    expect(refreshed.querySelectorAll(".user-mobile-badges .status-badge")).toHaveLength(1);
  });

  it("卡片上的重置密码按钮打开一次性密码弹窗并发出重置请求", async () => {
    setup((url, init) => {
      if (init?.method === "POST" && url === "/api/v2/users/2/password-reset") {
        return {
          user: user(2, { username: "alice", is_initial_password: true }),
          temporary_password: "Tmp59Yd5Im6Im3Kdn",
        };
      }
      return list([ME, user(2, { username: "alice" })]);
    });
    const aliceCard = await screen.findByTestId("user-card-2");
    fireEvent.click(within(aliceCard).getByRole("button", { name: "重置密码 alice" }));

    const dialog = screen.getByRole("dialog", { name: "重置用户 alice 密码" });
    fireEvent.click(within(dialog).getByRole("button", { name: "重置密码" }));

    expect(await screen.findByLabelText("临时密码")).toHaveValue("Tmp59Yd5Im6Im3Kdn");
    expect(
      mockFetch.mock.calls.filter(
        ([url, init]) => url === "/api/v2/users/2/password-reset" && init?.method === "POST",
      ),
    ).toHaveLength(1);
  });

  it("当前账号的卡片不提供冻结、重置密码与删除入口", async () => {
    setup(() => list([ME, user(2, { username: "alice" })]));
    const selfCard = await screen.findByTestId("user-card-1");
    expect(within(selfCard).getByRole("button", { name: "编辑用户 admin" })).toBeInTheDocument();
    expect(within(selfCard).queryByRole("button", { name: "冻结用户 admin" })).toBeNull();
    expect(within(selfCard).queryByRole("button", { name: "重置密码 admin" })).toBeNull();
    expect(within(selfCard).queryByRole("button", { name: "删除用户 admin" })).toBeNull();
    expect(
      within(screen.getByTestId("user-card-2")).getByRole("button", { name: "重置密码 alice" }),
    ).toBeInTheDocument();
  });

  it("锁定账号的卡片只留重置密码，不提供手动解冻", async () => {
    setup(() => list([ME, user(2, { username: "bob", status: "locked" })]));
    const card = await screen.findByTestId("user-card-2");
    expect(within(card).queryByRole("button", { name: "冻结用户 bob" })).toBeNull();
    expect(within(card).queryByRole("button", { name: "解冻用户 bob" })).toBeNull();
    expect(within(card).getByRole("button", { name: "重置密码 bob" })).toBeInTheDocument();
  });
});

describe("users 配额与占比口径", () => {
  it.each([
    { value: "2", unit: "MB", expected: 2 * MIB },
    { value: "1.5", unit: "GB", expected: Math.round(1.5 * GIB) },
    { value: "512", unit: "KB", expected: 512 * 1024 },
    { value: "1.0000000001", unit: "KB", expected: 1024 },
  ])("parseQuotaBytes($value $unit) = $expected", ({ value, unit, expected }) => {
    expect(parseQuotaBytes(value, unit)).toBe(expected);
  });

  it.each([
    { value: "0", unit: "GB" },
    { value: "-1", unit: "GB" },
    { value: "abc", unit: "GB" },
    { value: "1", unit: "TB" },
  ])("parseQuotaBytes rejects $value $unit", ({ value, unit }) => {
    expect(parseQuotaBytes(value, unit)).toBeNull();
  });

  it.each([
    { bytes: 2 * GIB, value: "2" },
    { bytes: 3 * MIB, value: "0.0029296875" },
    { bytes: 2048, value: "0.0000019073486328125" },
    { bytes: 1, value: "9.313225746154785e-10" },
  ])("formatQuotaForForm($bytes) keeps the exact GB string", ({ bytes, value }) => {
    expect(formatQuotaForForm(bytes)).toEqual({ quotaValue: value, quotaUnit: "GB" });
  });

  it("converts GiB to bytes and rejects invalid input", () => {
    expect(gibToBytes(1.5)).toBe(Math.round(1.5 * GIB));
    expect(gibToBytes(0)).toBe(0);
    expect(gibToBytes(-1)).toBeNull();
    expect(gibToBytes(Number.NaN)).toBeNull();
    expect(gibToBytes(Number.POSITIVE_INFINITY)).toBeNull();
  });

  it("computes usage and machine share with the V1 formula, clamped to 0..100", () => {
    expect(usagePercent(50, 200)).toBe(25);
    expect(usagePercent(1, 0)).toBe(0);
    expect(usagePercent(-5, 100)).toBe(0);
    expect(usagePercent(500, 100)).toBe(100);
    expect(machineSharePercent(1, 0)).toBe(0);
    expect(machineSharePercent(1, 3)).toBe(33.3);
    expect(machineSharePercent(9, 3)).toBe(100);
  });

  it("clamps the storage bar segments to the quota", () => {
    expect(storageBarSegments(user(1, { used_bytes: 25, quota_bytes: 100, reserved_bytes: 25 }))).toEqual({
      usedPct: 25,
      reservedPct: 25,
    });
    // 冻结部分不能超过剩余宽度。
    expect(storageBarSegments(user(1, { used_bytes: 90, quota_bytes: 100, reserved_bytes: 50 }))).toEqual({
      usedPct: 90,
      reservedPct: 10,
    });
    expect(storageBarSegments(user(1, { used_bytes: 0, quota_bytes: 0, reserved_bytes: 0 }))).toEqual({
      usedPct: 0,
      reservedPct: 0,
    });
  });

  it("derives views from the whole list so the machine-share denominator is the total used", () => {
    const views = toUserViews([
      user(1, { used_bytes: 10, quota_bytes: 100 }),
      user(2, { used_bytes: 30, quota_bytes: 0 }),
    ]);
    expect(views[0].usage_percent).toBe(10);
    expect(views[0].machine_share_percent).toBe(25);
    // quota 为 0 时按 V1 公式占比为 0，但机器占比仍按全量分母计算。
    expect(views[1].usage_percent).toBe(0);
    expect(views[1].machine_share_percent).toBe(75);
  });
});

describe("UsersPage 账号状态与随机重置", () => {
  function deferred<T>() {
    let resolve!: (value: T) => void;
    const promise = new Promise<T>((done) => {
      resolve = done;
    });
    return { promise, resolve };
  }

  function mockClipboard(writeText: jest.Mock) {
    const original = navigator.clipboard;
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: { writeText },
    });
    return () => {
      if (original === undefined) {
        Reflect.deleteProperty(navigator, "clipboard");
        return;
      }
      Object.defineProperty(navigator, "clipboard", {
        configurable: true,
        value: original,
      });
    };
  }

  it("maps all three statuses to visible labels without blanks", async () => {
    setup(() =>
      list([
        ME,
        user(2, { username: "frozen-user", status: "frozen" }),
        user(3, { username: "locked-user", status: "locked" }),
      ]),
    );
    await screen.findByText("frozen-user");

    expect(within(rowOf("admin")).getByText("正常").className).toBe(
      "status-badge status-success",
    );
    expect(within(rowOf("frozen-user")).getByText("冻结").className).toBe("status-badge");
    expect(within(rowOf("locked-user")).getByText("锁定").className).toBe(
      "status-badge status-danger",
    );
    for (const username of ["admin", "frozen-user", "locked-user"]) {
      expect(rowOf(username).textContent).not.toContain("undefined");
    }
  });

  it("freezes a normal account after confirmation and updates the row", async () => {
    setup((url, init) => {
      if (init?.method === "PATCH" && url === "/api/v2/users/2") {
        return user(2, { username: "alice", status: "frozen" });
      }
      return list([ME, user(2, { username: "alice" })]);
    });
    await screen.findByText("alice");
    fireEvent.click(within(rowOf("alice")).getByRole("button", { name: "冻结用户 alice" }));

    const dialog = screen.getByRole("dialog", { name: "冻结用户 alice" });
    expect(dialog.textContent).toContain("文件、分享和正在运行的任务不会被删除");
    fireEvent.click(within(dialog).getByRole("button", { name: "冻结账号" }));

    await waitFor(() => {
      const patch = mockFetch.mock.calls.find(([, init]) => init?.method === "PATCH");
      expect(patch).toBeDefined();
      expect(patch![0]).toBe("/api/v2/users/2");
      expect(JSON.parse(patch![1].body as string)).toEqual({ status: "frozen" });
    });
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(within(rowOf("alice")).getByText("冻结")).toBeInTheDocument();
    expect(await screen.findByText("账号已冻结")).toBeInTheDocument();
  });

  it("keeps the unfreeze dialog open on failure and succeeds on retry", async () => {
    let attempts = 0;
    setup((url, init) => {
      if (init?.method === "PATCH" && url === "/api/v2/users/2") {
        attempts += 1;
        if (attempts === 1) {
          return json(409, { error: { code: "invalid_state", message: "账号状态未发生变化" } });
        }
        return user(2, { username: "alice", status: "active" });
      }
      return list([ME, user(2, { username: "alice", status: "frozen" })]);
    });
    await screen.findByText("alice");
    fireEvent.click(within(rowOf("alice")).getByRole("button", { name: "解冻用户 alice" }));

    const dialog = screen.getByRole("dialog", { name: "解冻用户 alice" });
    fireEvent.click(within(dialog).getByRole("button", { name: "解冻账号" }));

    await waitFor(() =>
      expect(within(dialog).getByRole("alert")).toHaveTextContent("账号状态未发生变化"),
    );
    expect(screen.getByRole("dialog", { name: "解冻用户 alice" })).toBeInTheDocument();
    expect(within(rowOf("alice")).getByText("冻结")).toBeInTheDocument();

    fireEvent.click(within(dialog).getByRole("button", { name: "解冻账号" }));
    expect(await screen.findByText("账号已解冻")).toBeInTheDocument();
    expect(within(rowOf("alice")).getByText("正常")).toBeInTheDocument();
    expect(attempts).toBe(2);
  });

  it("reports a failed freeze without changing the row", async () => {
    setup((url, init) => {
      if (init?.method === "PATCH" && url === "/api/v2/users/2") {
        return json(409, { error: { code: "last_admin", message: "不能冻结最后一名可用管理员" } });
      }
      return list([ME, user(2, { username: "alice", is_admin: true })]);
    });
    await screen.findByText("alice");
    fireEvent.click(within(rowOf("alice")).getByRole("button", { name: "冻结用户 alice" }));

    const dialog = screen.getByRole("dialog", { name: "冻结用户 alice" });
    fireEvent.click(within(dialog).getByRole("button", { name: "冻结账号" }));

    await waitFor(() =>
      expect(within(dialog).getByRole("alert")).toHaveTextContent("不能冻结最后一名可用管理员"),
    );
    expect(within(rowOf("alice")).getByText("正常")).toBeInTheDocument();
  });

  it("keeps freeze and reset entries off the current account row", async () => {
    setup(() => list([ME, user(2, { username: "alice" })]));
    await screen.findByText("alice");
    const self = rowOf("admin");
    expect(within(self).queryByRole("button", { name: "冻结用户 admin" })).toBeNull();
    expect(within(self).queryByRole("button", { name: "重置密码 admin" })).toBeNull();
    expect(within(rowOf("alice")).getByRole("button", { name: "重置密码 alice" })).toBeInTheDocument();
  });

  it("offers reset but no manual unlock for locked accounts", async () => {
    setup(() => list([ME, user(2, { username: "locked-user", status: "locked" })]));
    await screen.findByText("locked-user");
    const row = rowOf("locked-user");
    expect(within(row).queryByRole("button", { name: "冻结用户 locked-user" })).toBeNull();
    expect(within(row).queryByRole("button", { name: "解冻用户 locked-user" })).toBeNull();
    expect(within(row).getByRole("button", { name: "重置密码 locked-user" })).toBeInTheDocument();
  });

  it("shows the one-time password once, copies it, and drops it on close", async () => {
    const writeText = jest.fn().mockResolvedValue(undefined);
    const restoreClipboard = mockClipboard(writeText);
    const temporary = "P0ODK0i5pgbGNpdy";
    setup((url, init) => {
      if (init?.method === "POST" && url === "/api/v2/users/2/password-reset") {
        return {
          user: user(2, { username: "locked", is_initial_password: true }),
          temporary_password: temporary,
        };
      }
      return list([ME, user(2, { username: "locked", status: "locked" })]);
    });
    await screen.findByText("locked");
    const trigger = within(rowOf("locked")).getByRole("button", { name: "重置密码 locked" });
    trigger.focus();
    fireEvent.click(trigger);

    const dialog = screen.getByRole("dialog", { name: "重置用户 locked 密码" });
    expect(dialog.textContent).toContain("只显示一次");
    fireEvent.click(within(dialog).getByRole("button", { name: "重置密码" }));

    const field = (await screen.findByLabelText("临时密码")) as HTMLInputElement;
    expect(field).toHaveValue(temporary);
    expect(field).toHaveAttribute("readonly");
    fireEvent.focus(field);
    expect(field.selectionStart).toBe(0);
    expect(field.selectionEnd).toBe(temporary.length);
    const copyButton = screen.getByRole("button", { name: "复制临时密码" });
    expect(copyButton).toHaveFocus();
    fireEvent.click(copyButton);
    await waitFor(() => expect(writeText).toHaveBeenCalledWith(temporary));
    expect(await screen.findByText("临时密码已复制")).toBeInTheDocument();

    // 列表里留下的是响应里的新用户对象：状态与初始密码标记都来自后端。
    expect(within(rowOf("locked")).getByText("正常")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "关闭" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(screen.queryByLabelText("临时密码")).toBeNull();
    expect(document.body.textContent).not.toContain(temporary);
    expect(trigger).toHaveFocus();
    restoreClipboard();
  });

  it("keeps the dialog with a real error and retries without inventing a password", async () => {
    let attempts = 0;
    setup((url, init) => {
      if (init?.method === "POST" && url === "/api/v2/users/2/password-reset") {
        attempts += 1;
        if (attempts === 1) {
          return json(500, { error: { code: "internal_error", message: "服务器内部错误" } });
        }
        return {
          user: user(2, { username: "alice", is_initial_password: true }),
          temporary_password: "Zx81Qq0Lm3Vt7Rpa",
        };
      }
      return list([ME, user(2, { username: "alice" })]);
    });
    await screen.findByText("alice");
    fireEvent.click(within(rowOf("alice")).getByRole("button", { name: "重置密码 alice" }));

    const dialog = screen.getByRole("dialog", { name: "重置用户 alice 密码" });
    fireEvent.click(within(dialog).getByRole("button", { name: "重置密码" }));

    await waitFor(() =>
      expect(within(dialog).getByRole("alert")).toHaveTextContent("服务器内部错误"),
    );
    expect(screen.queryByLabelText("临时密码")).toBeNull();
    expect(within(dialog).getByRole("button", { name: "重试" })).toBeInTheDocument();

    fireEvent.click(within(dialog).getByRole("button", { name: "重试" }));
    expect(await screen.findByLabelText("临时密码")).toHaveValue("Zx81Qq0Lm3Vt7Rpa");
    expect(attempts).toBe(2);
    fireEvent.click(within(dialog).getByRole("button", { name: "关闭对话框" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  it("cancels the reset confirmation without any request", async () => {
    setup(() => list([ME, user(2, { username: "alice" })]));
    await screen.findByText("alice");
    fireEvent.click(within(rowOf("alice")).getByRole("button", { name: "重置密码 alice" }));

    const dialog = screen.getByRole("dialog", { name: "重置用户 alice 密码" });
    fireEvent.click(within(dialog).getByRole("button", { name: "取消" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(
      mockFetch.mock.calls.find(([url]) => url === "/api/v2/users/2/password-reset"),
    ).toBeUndefined();
  });

  it("blocks repeat submission and dismissal while the reset request is in flight", async () => {
    const pending = deferred<unknown>();
    setup((url, init) => {
      if (init?.method === "POST" && url === "/api/v2/users/2/password-reset") {
        return pending.promise;
      }
      return list([ME, user(2, { username: "alice" })]);
    });
    await screen.findByText("alice");
    fireEvent.click(within(rowOf("alice")).getByRole("button", { name: "重置密码 alice" }));

    const dialog = screen.getByRole("dialog", { name: "重置用户 alice 密码" });
    fireEvent.click(within(dialog).getByRole("button", { name: "重置密码" }));

    const busy = await within(dialog).findByRole("button", { name: "重置中..." });
    expect(busy).toBeDisabled();
    expect(within(dialog).getByRole("button", { name: "取消" })).toBeDisabled();
    expect(within(dialog).getByRole("button", { name: "关闭对话框" })).toBeDisabled();
    fireEvent.click(busy);
    dialog.dispatchEvent(new Event("cancel"));
    expect(screen.getByRole("dialog", { name: "重置用户 alice 密码" })).toBeInTheDocument();
    const resets = mockFetch.mock.calls.filter(
      ([url, init]) => url === "/api/v2/users/2/password-reset" && init?.method === "POST",
    );
    expect(resets).toHaveLength(1);

    pending.resolve({
      user: user(2, { username: "alice", is_initial_password: true }),
      temporary_password: "Kk29Pp7Lm4Nq8Trb",
    });
    expect(await screen.findByLabelText("临时密码")).toHaveValue("Kk29Pp7Lm4Nq8Trb");
  });

  it("closes the status dialog from the header close button", async () => {
    setup(() => list([ME, user(2, { username: "alice" })]));
    await screen.findByText("alice");
    fireEvent.click(within(rowOf("alice")).getByRole("button", { name: "冻结用户 alice" }));

    const dialog = screen.getByRole("dialog", { name: "冻结用户 alice" });
    fireEvent.click(within(dialog).getByRole("button", { name: "关闭对话框" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  it("closes through the shared reverse-exit path on cancel", async () => {
    setup(() => list([ME, user(2, { username: "alice" })]));
    await screen.findByText("alice");
    fireEvent.click(within(rowOf("alice")).getByRole("button", { name: "冻结用户 alice" }));

    const dialog = screen.getByRole("dialog", { name: "冻结用户 alice" });
    expect(within(dialog).getByRole("button", { name: "取消" })).toHaveFocus();
    fireEvent.click(within(dialog).getByRole("button", { name: "取消" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(mockFetch.mock.calls.find(([, init]) => init?.method === "PATCH")).toBeUndefined();
  });
});

describe("UsersPage 提交中守卫（F9）", () => {
  function deferred<T>() {
    let resolve!: (value: T) => void;
    let reject!: (reason?: unknown) => void;
    const promise = new Promise<T>((done, fail) => {
      resolve = done;
      reject = fail;
    });
    return { promise, resolve, reject };
  }

  function openEditDialog(username: string) {
    fireEvent.click(
      within(rowOf(username)).getByRole("button", { name: `编辑用户 ${username}` }),
    );
    return screen.getByRole("dialog", { name: `编辑用户 ${username}` });
  }

  it("创建用户：首个请求未返回时双击与连续 submit 只发一次 POST，按钮禁用，成功一次提示", async () => {
    const pending = deferred<unknown>();
    setup((url, init) => {
      if (init?.method === "POST" && url === "/api/v2/users") return pending.promise;
      return list([ME]);
    });
    await screen.findByText("admin");
    const form = document.querySelector("#admin-user-create-form") as HTMLFormElement;
    fireEvent.change(within(form).getByLabelText("用户名"), { target: { value: "bob" } });
    fireEvent.change(within(form).getByLabelText("密码"), { target: { value: "secret123" } });
    fireEvent.submit(form);
    fireEvent.submit(form);

    const busyButton = await within(form).findByRole("button", { name: "创建中..." });
    expect(busyButton).toBeDisabled();
    await waitFor(() => {
      expect(userListCalls().filter((init) => init.method === "POST")).toHaveLength(1);
    }, SLOW);
    fireEvent.click(busyButton);
    fireEvent.submit(form);
    expect(userListCalls().filter((init) => init.method === "POST")).toHaveLength(1);

    pending.resolve(user(9, { username: "bob" }));
    expect(await screen.findByText("用户已创建")).toBeInTheDocument();
    expect(await within(form).findByRole("button", { name: "创建用户" })).toBeEnabled();
    // 只有一个请求：成功提示不伴随第二个「用户名已存在」错误。
    expect(within(form).queryByRole("alert")).toBeNull();
  });

  it("创建用户：失败只显示一个错误，恢复入口后可再次提交", async () => {
    let attempts = 0;
    setup((url, init) => {
      if (init?.method === "POST" && url === "/api/v2/users") {
        attempts += 1;
        if (attempts === 1) {
          return json(409, { error: { code: "duplicate_resource", message: "用户名已存在" } });
        }
        return user(9, { username: "bob" });
      }
      return list([ME]);
    });
    await screen.findByText("admin");
    const form = document.querySelector("#admin-user-create-form") as HTMLFormElement;
    fireEvent.change(within(form).getByLabelText("用户名"), { target: { value: "bob" } });
    fireEvent.change(within(form).getByLabelText("密码"), { target: { value: "secret123" } });
    fireEvent.submit(form);
    expect(
      await within(form).findByText("用户名已存在", undefined, SLOW),
    ).toBeInTheDocument();
    expect(await within(form).findByRole("button", { name: "创建用户" })).toBeEnabled();

    fireEvent.submit(form);
    await waitFor(() => {
      expect(userListCalls().filter((init) => init.method === "POST")).toHaveLength(2);
    }, SLOW);
    expect(await screen.findByText("用户已创建", undefined, SLOW)).toBeInTheDocument();
    expect(attempts).toBe(2);
  });

  it("创建用户：请求在途时卸载，迟到响应不写状态也不提示", async () => {
    const showToast = jest.fn();
    const useToastSpy = jest.spyOn(toastContext, "useToast").mockReturnValue({
      showToast,
      showConfirm: jest.fn(),
    });
    try {
      const pending = deferred<unknown>();
      const { unmount } = setup((url, init) => {
        if (init?.method === "POST" && url === "/api/v2/users") return pending.promise;
        return list([ME]);
      });
      await screen.findByText("admin");
      const form = document.querySelector("#admin-user-create-form") as HTMLFormElement;
      fireEvent.change(within(form).getByLabelText("用户名"), { target: { value: "bob" } });
      fireEvent.change(within(form).getByLabelText("密码"), { target: { value: "secret123" } });
      fireEvent.submit(form);
      await waitFor(() => {
        expect(userListCalls().filter((init) => init.method === "POST")).toHaveLength(1);
      }, SLOW);
      unmount();
      await act(async () => {
        pending.resolve(user(9, { username: "bob" }));
        await new Promise((resolve) => setTimeout(resolve, 0));
      });
      expect(showToast).not.toHaveBeenCalled();
    } finally {
      useToastSpy.mockRestore();
    }
  });

  it("编辑用户：保存请求在途时重复提交只发一次 PATCH，保存、取消与关闭入口禁用", async () => {
    const pending = deferred<unknown>();
    setup((url, init) => {
      if (init?.method === "PATCH") return pending.promise;
      return list([ME, user(2, { username: "alice" })]);
    });
    await screen.findByText("alice");
    const dialog = openEditDialog("alice");
    fireEvent.change(within(dialog).getByLabelText("存储配额"), { target: { value: "3" } });

    fireEvent.click(within(dialog).getByRole("button", { name: "保存修改" }));
    const busyButton = await within(dialog).findByRole("button", { name: "保存中..." });
    expect(busyButton).toBeDisabled();
    expect(within(dialog).getByRole("button", { name: "取消" })).toBeDisabled();
    expect(within(dialog).getByRole("button", { name: "关闭对话框" })).toBeDisabled();
    fireEvent.submit(dialog.querySelector("form") as HTMLFormElement);
    fireEvent.click(busyButton);
    dialog.dispatchEvent(new Event("cancel"));
    await waitFor(() => {
      expect(mockFetch.mock.calls.filter(([, init]) => init?.method === "PATCH")).toHaveLength(1);
    });
    expect(screen.getByRole("dialog", { name: "编辑用户 alice" })).toBeInTheDocument();

    pending.resolve(user(2, { username: "alice", quota_bytes: 3 * GIB }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(await screen.findByText("用户信息已更新")).toBeInTheDocument();
    expect(mockFetch.mock.calls.filter(([, init]) => init?.method === "PATCH")).toHaveLength(1);
  });

  it("编辑用户：失败后保留弹窗与单个错误，恢复后可再次保存", async () => {
    let attempts = 0;
    setup((url, init) => {
      if (init?.method === "PATCH") {
        attempts += 1;
        if (attempts === 1) {
          return json(409, { error: { code: "duplicate_resource", message: "用户名已被占用" } });
        }
        return user(2, { username: "alice", quota_bytes: 3 * GIB });
      }
      return list([ME, user(2, { username: "alice", quota_bytes: GIB })]);
    });
    await screen.findByText("alice");
    const dialog = openEditDialog("alice");
    fireEvent.change(within(dialog).getByLabelText("存储配额"), { target: { value: "3" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "保存修改" }));

    expect(await screen.findByText("用户名已被占用")).toBeInTheDocument();
    expect(screen.getByRole("dialog", { name: "编辑用户 alice" })).toBeInTheDocument();
    expect(await within(dialog).findByRole("button", { name: "保存修改" })).toBeEnabled();

    fireEvent.click(within(dialog).getByRole("button", { name: "保存修改" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(await screen.findByText("用户信息已更新")).toBeInTheDocument();
    expect(attempts).toBe(2);
  });

  it("编辑用户：请求在途时卸载，迟到响应不写状态也不提示", async () => {
    const showToast = jest.fn();
    const useToastSpy = jest.spyOn(toastContext, "useToast").mockReturnValue({
      showToast,
      showConfirm: jest.fn(),
    });
    try {
      const pending = deferred<unknown>();
      const { unmount } = setup((url, init) => {
        if (init?.method === "PATCH") return pending.promise;
        return list([ME, user(2, { username: "alice" })]);
      });
      await screen.findByText("alice");
      const dialog = openEditDialog("alice");
      fireEvent.change(within(dialog).getByLabelText("存储配额"), { target: { value: "3" } });
      fireEvent.click(within(dialog).getByRole("button", { name: "保存修改" }));
      await waitFor(() => {
        expect(mockFetch.mock.calls.filter(([, init]) => init?.method === "PATCH")).toHaveLength(1);
      });
      unmount();
      await act(async () => {
        pending.resolve(user(2, { username: "alice", quota_bytes: 3 * GIB }));
        await new Promise((resolve) => setTimeout(resolve, 0));
      });
      expect(showToast).not.toHaveBeenCalled();
    } finally {
      useToastSpy.mockRestore();
    }
  });

  it("创建用户：请求在途时卸载，迟到失败也不提示", async () => {
    const showToast = jest.fn();
    const useToastSpy = jest.spyOn(toastContext, "useToast").mockReturnValue({
      showToast,
      showConfirm: jest.fn(),
    });
    try {
      const pending = deferred<unknown>();
      const { unmount } = setup((url, init) => {
        if (init?.method === "POST" && url === "/api/v2/users") return pending.promise;
        return list([ME]);
      });
      await screen.findByText("admin");
      const form = document.querySelector("#admin-user-create-form") as HTMLFormElement;
      fireEvent.change(within(form).getByLabelText("用户名"), { target: { value: "bob" } });
      fireEvent.change(within(form).getByLabelText("密码"), { target: { value: "secret123" } });
      fireEvent.submit(form);
      await waitFor(() => {
        expect(userListCalls().filter((init) => init.method === "POST")).toHaveLength(1);
      }, SLOW);
      unmount();
      await act(async () => {
        pending.reject(new Error("late failure"));
        await new Promise((resolve) => setTimeout(resolve, 0));
      });
      expect(showToast).not.toHaveBeenCalled();
    } finally {
      useToastSpy.mockRestore();
    }
  });

  it("编辑用户：请求在途时卸载，迟到失败也不提示", async () => {
    const showToast = jest.fn();
    const useToastSpy = jest.spyOn(toastContext, "useToast").mockReturnValue({
      showToast,
      showConfirm: jest.fn(),
    });
    try {
      const pending = deferred<unknown>();
      const { unmount } = setup((url, init) => {
        if (init?.method === "PATCH") return pending.promise;
        return list([ME, user(2, { username: "alice" })]);
      });
      await screen.findByText("alice");
      const dialog = openEditDialog("alice");
      fireEvent.change(within(dialog).getByLabelText("存储配额"), { target: { value: "3" } });
      fireEvent.click(within(dialog).getByRole("button", { name: "保存修改" }));
      await waitFor(() => {
        expect(mockFetch.mock.calls.filter(([, init]) => init?.method === "PATCH")).toHaveLength(1);
      });
      unmount();
      await act(async () => {
        pending.reject(new Error("late failure"));
        await new Promise((resolve) => setTimeout(resolve, 0));
      });
      expect(showToast).not.toHaveBeenCalled();
    } finally {
      useToastSpy.mockRestore();
    }
  });
});
