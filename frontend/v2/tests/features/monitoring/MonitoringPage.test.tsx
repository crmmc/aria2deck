import { act, fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { MonitoringPage } from "@/features/monitoring/MonitoringPage";
import { appendLogPage, logText } from "@/features/monitoring/model";
import type { LogPageResponse, SystemMetricsResponse } from "@/shared/api/types";
import { AuthContext, type AuthState } from "@/shared/auth/contexts";
import { ToastContext } from "@/shared/components/toast-context";

const auth: AuthState = {
  user: {
    id: 1, username: "admin", status: "active", is_admin: true, is_initial_password: false,
    pending_delete: false, quota_bytes: 1, used_bytes: 0, reserved_bytes: 0, available_bytes: 1,
  },
  error: null, loading: false, login: jest.fn(), logout: jest.fn(), refresh: jest.fn(), retryAuth: jest.fn(),
};
const metrics: SystemMetricsResponse = {
  sampled_at_ms: 1700000000000, cpu_percent: 14, rss_bytes: 1024, disk_total_bytes: 2048,
  disk_free_bytes: 0, uptime_seconds: 86500, download_backend: { status: "ok", message: "" },
  workers: [{ name: "sync", state: "running", required: true, error_type: null }],
};
const page: LogPageResponse = {
  available: true, cursor: "tail", before: "older", snapshot: "end", dropped: 0,
  records: [{ timestamp: 1700000000000, level: "WARNING", message: "下载失败 gid=abc error_code=3" }],
};
const mockFetch = jest.fn();
const showToast = jest.fn();
const logs = "/api/v2/system/logs";
const metricPath = "/api/v2/system/metrics";

function response(body: unknown, status = 200) {
  return { status, ok: status === 200, json: async () => body };
}

function setup() {
  return render(
    <AuthContext.Provider value={auth}>
      <ToastContext.Provider value={{ showToast, showConfirm: jest.fn() }}>
        <MonitoringPage />
      </ToastContext.Provider>
    </AuthContext.Provider>,
  );
}

function button(name: string) {
  return screen.getByRole("button", { name });
}

function logRequests() {
  return mockFetch.mock.calls.map(([url]) => String(url)).filter((url) => url.startsWith(logs));
}

beforeEach(() => {
  global.fetch = mockFetch;
  mockFetch.mockReset().mockImplementation(async (url: string) => response(url === metricPath ? metrics : page));
  showToast.mockClear();
});

afterEach(() => {
  jest.restoreAllMocks();
});

it("展示进程和磁盘指标，并复制可与导出文件比对的整条记录", async () => {
  const user = userEvent.setup();
  setup();
  expect(screen.getByText("正在读取指标…")).toBeInTheDocument();
  expect(screen.getByText("正在读取日志…")).toBeInTheDocument();
  expect(await screen.findByText("14.0%")).toBeInTheDocument();
  for (const value of ["1.0 KB", "0 B", "共 2.0 KB", "1 天 0 小时", "aria2 在线", "后台任务 1/1 运行中"]) {
    expect(screen.getByText(value)).toBeInTheDocument();
  }
  await user.click(button("复制第 1 条日志"));
  expect(await navigator.clipboard.readText()).toBe("2023-11-14T22:13:20.000Z WARNING 下载失败 gid=abc error_code=3");
  expect(showToast).toHaveBeenCalledWith("日志已复制", "success");
});

it("保留可用指标，展示服务故障详情和无时间的日志", async () => {
  mockFetch.mockResolvedValueOnce(response({
    ...metrics, cpu_percent: null, rss_bytes: null, disk_free_bytes: null, disk_total_bytes: null,
    uptime_seconds: 3900, download_backend: { status: "degraded", message: "无法连接下载后端" },
    workers: [
      { name: "cleanup", state: "failed", error_type: "IOError", required: true },
      { name: "tracker", state: "stopped", error_type: null, required: false },
    ],
  })).mockResolvedValueOnce(response({
    ...page, dropped: 12, records: [{ timestamp: null, level: "INFO", message: "启动" }],
  }));
  setup();
  expect(await screen.findByText("1 小时 5 分")).toBeInTheDocument();
  expect(screen.getAllByText("不可用")).toHaveLength(3);
  expect(screen.getByText("总容量不可用")).toBeInTheDocument();
  expect(screen.getByText("aria2 连接异常")).toBeInTheDocument();
  expect(screen.getByText("无法连接下载后端")).toBeInTheDocument();
  expect(screen.getByText("必要任务 cleanup 未运行（IOError）")).toBeInTheDocument();
  expect(screen.getByText("可选任务 tracker 未运行（stopped）")).toBeInTheDocument();
  expect(screen.getByText("日志队列已丢弃 12 条记录")).toBeInTheDocument();
  expect(screen.getByText("时间未知")).toBeInTheDocument();
  expect(logText({ timestamp: null, level: "INFO", message: "启动" })).toBe("? INFO 启动");
});

it("指标失败独立重试，外部来源缺失和空日志分别显示", async () => {
  const user = userEvent.setup();
  // G5.14：网络错误改为自动退避重试；这里用不可恢复的 401 验证手动重试路径。
  mockFetch.mockResolvedValueOnce(response({ error: { code: "unauthenticated", message: "会话已过期，请重新登录" } }, 401));
  setup();
  expect(await screen.findByText(/指标不可用，会话已过期/)).toBeInTheDocument();
  expect(screen.getByText(/下载失败 gid/)).toBeInTheDocument();
  mockFetch.mockResolvedValueOnce(response({ ...metrics, uptime_seconds: 30, workers: [] }));
  await user.click(button("重试"));
  expect(await screen.findByText("30 秒")).toBeInTheDocument();
  expect(screen.getByText("后台任务 不可用")).toBeInTheDocument();
  expect(logRequests()).toHaveLength(1);
  mockFetch.mockResolvedValueOnce(response({ ...page, available: false }));
  await user.click(screen.getByRole("radio", { name: "aria2" }));
  expect(await screen.findByText("该日志来源未接入")).toBeInTheDocument();
  mockFetch.mockResolvedValueOnce(response({ ...page, records: [], before: null, snapshot: null }));
  await user.keyboard("{ArrowRight}");
  expect(await screen.findByText("没有匹配的日志")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "下载全部" })).not.toBeInTheDocument();
  expect(logRequests()).toEqual([`${logs}?source=app`, `${logs}?source=aria2`, `${logs}?source=nginx`]);
});

it("校验时间范围，按相同快照导出筛选结果与全部日志，重置后回到最新记录", async () => {
  const user = userEvent.setup();
  const downloads: URL[] = [];
  jest.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (this: HTMLAnchorElement) {
    downloads.push(new URL(this.href));
  });
  setup();
  await screen.findByText(/下载失败 gid/);
  await user.selectOptions(screen.getByLabelText("级别"), "WARNING");
  await user.type(screen.getByLabelText("关键词"), "gid=abc & 错误 ");
  expect(button("下载筛选结果")).toBeDisabled();
  const start = "2026-12-15T10:00";
  const end = "2026-12-15T10:30";
  fireEvent.change(screen.getByLabelText("开始时间"), { target: { value: start } });
  fireEvent.change(screen.getByLabelText("结束时间"), { target: { value: "2026-12-14T10:00" } });
  await user.click(button("筛选"));
  expect(screen.getByText("结束时间不能早于开始时间")).toBeInTheDocument();
  expect(logRequests()).toHaveLength(1);
  fireEvent.change(screen.getByLabelText("结束时间"), { target: { value: end } });
  await user.click(button("筛选"));
  const query = {
    source: "app", level: "WARNING", keyword: "gid=abc & 错误",
    start: String(new Date(2026, 11, 15, 10).getTime()),
    end: String(new Date(2026, 11, 15, 10, 30, 59, 999).getTime()),
  };
  expect(Object.fromEntries(new URL(logRequests()[1], location.origin).searchParams)).toEqual(query);
  await user.click(button("下载筛选结果"));
  await user.click(button("下载全部"));
  expect(downloads.map((url) => url.pathname)).toEqual([`${logs}/download`, `${logs}/download`]);
  expect(Object.fromEntries(downloads[0].searchParams)).toEqual({ ...query, snapshot: "end" });
  expect(Object.fromEntries(downloads[1].searchParams)).toEqual({ source: "app", snapshot: "end" });
  await user.click(button("重置"));
  await user.click(button("筛选"));
  expect(screen.getByLabelText("关键词")).toHaveValue("");
  expect(logRequests().slice(-2)).toEqual([`${logs}?source=app`, `${logs}?source=app`]);
});

it("浏览历史时保留实时位置，过期后可重新查询", async () => {
  const user = userEvent.setup();
  setup();
  await screen.findByText(/下载失败 gid/);
  mockFetch.mockResolvedValueOnce(response({ ...page, records: [], before: "previous", cursor: "history" }));
  await user.click(button("更早日志"));
  expect(await screen.findByText("没有匹配的日志")).toBeInTheDocument();
  expect(logRequests()[1]).toBe(`${logs}?source=app&before=older`);
  mockFetch.mockResolvedValueOnce(response({ error: { code: "expired", message: "日志位置已过期" } }, 409));
  await user.click(button("恢复跟随"));
  expect(await screen.findByText(/日志位置已过期/)).toBeInTheDocument();
  expect(logRequests()[2]).toBe(`${logs}?source=app&cursor=tail`);
  await user.click(button("重新查询"));
  expect(await screen.findByText(/下载失败 gid/)).toBeInTheDocument();
  expect(logRequests()[3]).toBe(`${logs}?source=app`);
});

it("暂停保持日志滚动位置，恢复只请求新增记录，隐藏或卸载时停止全部刷新", async () => {
  jest.useFakeTimers();
  try {
    const hidden = jest.spyOn(document, "hidden", "get").mockReturnValue(false);
    const user = userEvent.setup({ advanceTimers: jest.advanceTimersByTime });
    const { unmount } = setup();
    const viewport = await screen.findByRole("region", { name: "日志记录" });
    await user.click(button("暂停跟随"));
    viewport.scrollTop = 10;
    await act(() => jest.advanceTimersByTimeAsync(5000));
    expect(logRequests()).toHaveLength(1);
    expect(mockFetch).toHaveBeenCalledTimes(3);
    expect(viewport.scrollTop).toBe(10);
    mockFetch.mockResolvedValueOnce(response({
      ...page, cursor: "new", records: [{ timestamp: 1700000001000, level: "INFO", message: "已恢复" }],
    }));
    await user.click(button("恢复跟随"));
    expect(await screen.findByText("已恢复")).toBeInTheDocument();
    expect(screen.getByText(/下载失败 gid/)).toBeInTheDocument();
    expect(logRequests()[1]).toBe(`${logs}?source=app&cursor=tail`);
    hidden.mockReturnValue(true);
    act(() => { document.dispatchEvent(new Event("visibilitychange")); });
    await act(() => jest.advanceTimersByTimeAsync(15_000));
    expect(mockFetch).toHaveBeenCalledTimes(4);
    hidden.mockReturnValue(false);
    await act(async () => { document.dispatchEvent(new Event("visibilitychange")); });
    expect(logRequests()[2]).toBe(`${logs}?source=app&cursor=new`);
    expect(mockFetch).toHaveBeenCalledTimes(6);
    unmount();
    await act(() => jest.advanceTimersByTimeAsync(10_000));
    expect(mockFetch).toHaveBeenCalledTimes(6);
  } finally {
    jest.useRealTimers();
  }
});

it("慢请求串行，切换日志来源时取消旧请求并忽略迟到响应", async () => {
  jest.useFakeTimers();
  try {
    const user = userEvent.setup({ advanceTimers: jest.advanceTimersByTime });
    let finish!: (body: unknown) => void;
    let fail!: (error: Error) => void;
    mockFetch.mockImplementation(async (url: string) => {
      if (url === metricPath) return response(metrics);
      if (url === `${logs}?source=app`) return new Promise((resolve) => { finish = resolve; });
      if (url === `${logs}?source=aria2`) return new Promise((_, reject) => { fail = reject; });
      return response(page);
    });
    setup();
    await act(() => jest.advanceTimersByTimeAsync(10_000));
    expect(logRequests()).toHaveLength(1);
    await user.click(screen.getByRole("radio", { name: "aria2" }));
    expect(mockFetch.mock.calls[1][1].signal.aborted).toBe(true);
    await user.click(screen.getByRole("radio", { name: "Nginx" }));
    expect(await screen.findByText(/下载失败 gid/)).toBeInTheDocument();
    await act(async () => {
      finish(response({ ...page, records: [] }));
      fail(new Error());
    });
    expect(screen.getByText(/下载失败 gid/)).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(logRequests()).toHaveLength(3);
  } finally {
    jest.useRealTimers();
  }
});

it("增量预览固定上限，保留上一页入口，空增量保持记录不变", () => {
  const records = Array.from({ length: 200 }, () => page.records[0]);
  const full = appendLogPage({ ...page, records }, { ...page, records, before: "second" });
  expect(full.records).toHaveLength(400);
  expect(full.before).toBe("older");
  expect(appendLogPage(full, { ...page, records: [] }).records).toBe(full.records);
  const latest = { ...page, before: "last" };
  // G5.12：再超限时截断保留最近 400 条，before 维护为截断后的位置（下一页起点）。
  const truncated = appendLogPage(full, latest);
  expect(truncated.records).toHaveLength(400);
  expect(truncated.before).toBe("last");
  expect(appendLogPage(page, { ...page, available: false, records: [] }).records).toHaveLength(0);
});

describe("G5.12 实时日志截断保留", () => {
  const makeRecords = (start: number, count: number): LogPageResponse["records"] =>
    Array.from({ length: count }, (_, index) => ({
      timestamp: 1700000000000 + start + index,
      level: "INFO",
      message: `line-${start + index}`,
    }));

  it("G5.12 合并超过 400 条只保留最近 400 条，且维护截断后的 before 位置", () => {
    const previous: LogPageResponse = {
      available: true, cursor: "c400", before: "b0", snapshot: "s", dropped: 0,
      records: makeRecords(0, 400),
    };
    const next: LogPageResponse = {
      available: true, cursor: "c600", before: "b400", snapshot: "s2", dropped: 0,
      records: makeRecords(400, 200),
    };
    const merged = appendLogPage(previous, next);
    expect(merged.records).toHaveLength(400);
    expect(merged.records[0].message).toBe("line-200");
    expect(merged.records[399].message).toBe("line-599");
    expect(merged.cursor).toBe("c600");
    // before 指向下一页起点：更早日志从截断点之前续读，被裁掉的记录仍可加载。
    expect(merged.before).toBe("b400");
  });

  it("G5.12 未超限时沿用上一页 before 且顺序连续", () => {
    const previous: LogPageResponse = {
      available: true, cursor: "c200", before: "b0", snapshot: "s", dropped: 0,
      records: makeRecords(0, 200),
    };
    const next: LogPageResponse = {
      available: true, cursor: "c300", before: "b200", snapshot: "s2", dropped: 0,
      records: makeRecords(200, 100),
    };
    const merged = appendLogPage(previous, next);
    expect(merged.records).toHaveLength(300);
    expect(merged.records[0].message).toBe("line-0");
    expect(merged.records[299].message).toBe("line-299");
    expect(merged.before).toBe("b0");
  });

  it("G5.12 多次截断保持最近 400 条窗口连续", () => {
    const first: LogPageResponse = {
      available: true, cursor: "c400", before: "b0", snapshot: "s", dropped: 0,
      records: makeRecords(0, 400),
    };
    const second: LogPageResponse = {
      available: true, cursor: "c600", before: "b400", snapshot: "s2", dropped: 0,
      records: makeRecords(400, 200),
    };
    const third: LogPageResponse = {
      available: true, cursor: "c800", before: "b600", snapshot: "s3", dropped: 0,
      records: makeRecords(600, 200),
    };
    const mergedOnce = appendLogPage(first, second);
    const mergedTwice = appendLogPage(mergedOnce, third);
    expect(mergedTwice.records).toHaveLength(400);
    expect(mergedTwice.records[0].message).toBe("line-400");
    expect(mergedTwice.records[399].message).toBe("line-799");
    expect(mergedTwice.before).toBe("b600");
  });

  it("G5.12 实时视图保留最新 400 条，更早日志按截断后 before 续读不跳项", async () => {
    jest.useFakeTimers();
    try {
      const user = userEvent.setup({ advanceTimers: jest.advanceTimersByTime });
      const first: LogPageResponse = {
        available: true, cursor: "c400", before: "b0", snapshot: "s", dropped: 0,
        records: makeRecords(0, 400),
      };
      const second: LogPageResponse = {
        available: true, cursor: "c600", before: "b400", snapshot: "s2", dropped: 0,
        records: makeRecords(400, 200),
      };
      const earlier: LogPageResponse = {
        available: true, cursor: "cprev", before: "b-400", snapshot: "s3", dropped: 0,
        records: makeRecords(-200, 400),
      };
      mockFetch.mockImplementation(async (url: string) => {
        if (url === metricPath) return response(metrics);
        if (url === `${logs}?source=app`) return response(first);
        if (url === `${logs}?source=app&cursor=c400`) return response(second);
        if (url === `${logs}?source=app&before=b400`) return response(earlier);
        return response(page);
      });
      setup();
      // 首次读取 400 条，5 秒增量轮询再到 200 条：合并后截断为最近 400 条。
      expect(await screen.findByText("line-0")).toBeInTheDocument();
      await act(() => jest.advanceTimersByTimeAsync(5000));
      expect(screen.queryByText("line-0")).not.toBeInTheDocument();
      expect(screen.getByText("line-200")).toBeInTheDocument();
      expect(screen.getByText("line-599")).toBeInTheDocument();
      // 更早日志：以截断后维护的 before（b400）续读，紧邻截断点的 line-199 可找回。
      await user.click(button("更早日志"));
      expect(await screen.findByText("line-199")).toBeInTheDocument();
      expect(logRequests()).toContain(`${logs}?source=app&before=b400`);
    } finally {
      jest.useRealTimers();
    }
  });
});

describe("G5.14 监控轮询故障退避", () => {
  it("G5.14 网络错误按指数退避自动重试，成功后恢复 5 秒周期", async () => {
    jest.useFakeTimers();
    const randomSpy = jest.spyOn(Math, "random").mockReturnValue(0);
    try {
      let metricsCalls = 0;
      mockFetch.mockImplementation(async (url: string) => {
        if (url === metricPath) {
          metricsCalls += 1;
          if (metricsCalls <= 3) throw new TypeError("down");
          return response(metrics);
        }
        return response(page);
      });
      setup();
      await act(() => jest.advanceTimersByTimeAsync(0));
      expect(metricsCalls).toBe(1);
      // 第一次失败后基准 5 秒重试。
      await act(() => jest.advanceTimersByTimeAsync(4999));
      expect(metricsCalls).toBe(1);
      await act(() => jest.advanceTimersByTimeAsync(1));
      expect(metricsCalls).toBe(2);
      // 第二次失败后 10 秒。
      await act(() => jest.advanceTimersByTimeAsync(10000));
      expect(metricsCalls).toBe(3);
      // 第三次失败后 20 秒，之后成功并恢复 5 秒周期。
      await act(() => jest.advanceTimersByTimeAsync(20000));
      expect(metricsCalls).toBe(4);
      expect(await screen.findByText("14.0%")).toBeInTheDocument();
      await act(() => jest.advanceTimersByTimeAsync(5000));
      expect(metricsCalls).toBe(5);
      // 自动恢复期间不出现「指标不可用」错误横幅。
      expect(screen.queryByText(/指标不可用/)).not.toBeInTheDocument();
    } finally {
      randomSpy.mockRestore();
      jest.useRealTimers();
    }
  });

  it("G5.14 退避间隔不超过 60 秒", async () => {
    jest.useFakeTimers();
    const randomSpy = jest.spyOn(Math, "random").mockReturnValue(0);
    try {
      let metricsCalls = 0;
      mockFetch.mockImplementation(async (url: string) => {
        if (url === metricPath) {
          metricsCalls += 1;
          throw new TypeError("down");
        }
        return response(page);
      });
      setup();
      await act(() => jest.advanceTimersByTimeAsync(0));
      // 5 + 10 + 20 + 40 = 75 秒后共 5 次调用；第 5 次失败后封顶 60 秒。
      await act(() => jest.advanceTimersByTimeAsync(75000));
      expect(metricsCalls).toBe(5);
      await act(() => jest.advanceTimersByTimeAsync(59999));
      expect(metricsCalls).toBe(5);
      await act(() => jest.advanceTimersByTimeAsync(1));
      expect(metricsCalls).toBe(6);
    } finally {
      randomSpy.mockRestore();
      jest.useRealTimers();
    }
  });

  it("G5.14 抖动落在 [0, 1 秒) 区间，不影响上限", async () => {
    jest.useFakeTimers();
    const randomSpy = jest.spyOn(Math, "random").mockReturnValue(0.5);
    try {
      let metricsCalls = 0;
      mockFetch.mockImplementation(async (url: string) => {
        if (url === metricPath) {
          metricsCalls += 1;
          if (metricsCalls === 1) throw new TypeError("down");
          return response(metrics);
        }
        return response(page);
      });
      setup();
      await act(() => jest.advanceTimersByTimeAsync(0));
      // 第一次重试 = 5000 + 500（jitter=Math.floor(0.5*1000)）。
      await act(() => jest.advanceTimersByTimeAsync(5499));
      expect(metricsCalls).toBe(1);
      await act(() => jest.advanceTimersByTimeAsync(1));
      expect(metricsCalls).toBe(2);
    } finally {
      randomSpy.mockRestore();
      jest.useRealTimers();
    }
  });

  it("G5.14 401 与参数错误不自动重试，手动重试入口可用", async () => {
    const user = userEvent.setup();
    let metricsCalls = 0;
    mockFetch.mockImplementation(async (url: string) => {
      if (url === metricPath) {
        metricsCalls += 1;
        return metricsCalls === 1
          ? response({ error: { code: "unauthenticated", message: "会话已过期，请重新登录" } }, 401)
          : response(metrics);
      }
      return response(page);
    });
    setup();
    // 不可恢复错误：显示横幅与手动重试，不进入自动退避循环。
    expect(await screen.findByText(/指标不可用，会话已过期/)).toBeInTheDocument();
    expect(metricsCalls).toBe(1);
    await user.click(button("重试"));
    expect(await screen.findByText("14.0%")).toBeInTheDocument();
    expect(metricsCalls).toBe(2);
  });

  it("G5.14 参数错误（400）不自动重试", async () => {
    let metricsCalls = 0;
    mockFetch.mockImplementation(async (url: string) => {
      if (url === metricPath) {
        metricsCalls += 1;
        return response({ error: { code: "invalid_input", message: "日志位置无效，请重新查询" } }, 400);
      }
      return response(page);
    });
    setup();
    expect(await screen.findByText(/指标不可用，日志位置无效/)).toBeInTheDocument();
    await act(async () => {
      await Promise.resolve();
    });
    expect(metricsCalls).toBe(1);
  });
});
