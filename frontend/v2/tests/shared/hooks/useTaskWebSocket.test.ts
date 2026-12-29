import { act, renderHook } from "@testing-library/react";

import { setUnauthorizedHandler } from "@/shared/api/client";
import { useTaskWebSocket, type TaskUpdateFrame } from "@/shared/hooks/useTaskWebSocket";

type SocketState = {
  onopen: (() => void) | null;
  onmessage: ((event: { data: string }) => void) | null;
  onclose: ((event: { code: number }) => void) | null;
  onerror: (() => void) | null;
  readyState: number;
  send: jest.Mock;
  close: jest.Mock;
};

let sockets: SocketState[] = [];

class FakeWebSocket {
  static OPEN = 1;
  onopen: (() => void) | null = null;
  onmessage: ((event: { data: string }) => void) | null = null;
  onclose: ((event: { code: number }) => void) | null = null;
  onerror: (() => void) | null = null;
  readyState = 0;
  send = jest.fn();
  close = jest.fn(() => {
    this.readyState = 3;
    this.onclose?.({ code: 1000 });
  });

  constructor() {
    sockets.push(this);
  }
}

function frame(id: number, updatedAt: number): string {
  return JSON.stringify({
    type: "task_update",
    task: {
      id,
      updated_at_ms: updatedAt,
      status: "active",
      status_label: "下载中",
      name: "t",
      uri: null,
      total_bytes: 1,
      completed_bytes: 0,
      download_speed: 0,
      upload_speed: 0,
      peer_count: 0,
      connection_count: 0,
      files: [],
      observation_fresh: false,
      reserved_bytes: 0,
      error_code: null,
      error_message: "",
      retryable: false,
      created_at_ms: 1,
      finished_at_ms: null,
    },
  });
}

describe("useTaskWebSocket", () => {
  beforeEach(() => {
    sockets = [];
    Object.defineProperty(document, "hidden", { value: false, configurable: true });
    jest.useFakeTimers();
    (global as Record<string, unknown>).WebSocket = FakeWebSocket;
  });

  afterEach(() => {
    jest.useRealTimers();
    delete (global as Record<string, unknown>).WebSocket;
  });

  /** 站点信息取回（或失败回退）后才会建连：先冲刷微任务再操作伪 socket。 */
  async function settle() {
    await act(async () => {
      await Promise.resolve();
    });
  }

  function connect() {
    const socket = sockets[sockets.length - 1];
    socket.readyState = FakeWebSocket.OPEN;
    act(() => socket.onopen?.());
    return socket;
  }

  it("connects, drops stale messages, and keeps newer frames", async () => {
    const received: TaskUpdateFrame[] = [];
    const { result } = renderHook(() =>
      useTaskWebSocket((frame: TaskUpdateFrame) => received.push(frame)),
    );
    await settle();
    expect(result.current.connected).toBe(false);
    const socket = connect();
    expect(result.current.connected).toBe(true);

    act(() => socket.onmessage?.({ data: frame(1, 100) }));
    act(() => socket.onmessage?.({ data: frame(1, 50) })); // 过期丢弃
    act(() => socket.onmessage?.({ data: frame(1, 100) })); // 重复丢弃
    act(() => socket.onmessage?.({ data: frame(2, 300) }));
    act(() => socket.onmessage?.({ data: "{bad json" })); // 坏消息忽略
    act(() => socket.onmessage?.({ data: JSON.stringify({ type: "other" }) })); // 非 task_update 忽略
    expect(received).toHaveLength(2);
  });

  it("忽略 JSON 无法解析的帧且不触发 onFrame", async () => {
    const onFrame = jest.fn();
    renderHook(() => useTaskWebSocket(() => undefined, { onFrame }));
    await settle();
    const socket = connect();
    act(() => socket.onmessage?.({ data: "{bad json" }));
    expect(onFrame).not.toHaveBeenCalled();
  });

  it("非 task_update 帧只走 onFrame", async () => {
    const received: TaskUpdateFrame[] = [];
    const onFrame = jest.fn();
    renderHook(() => useTaskWebSocket((frame: TaskUpdateFrame) => received.push(frame), { onFrame }));
    await settle();
    const socket = connect();

    const packFrame = {
      type: "pack_update",
      pack: { id: 7, status: "done", step: null, step_progress: 100, updated_at_ms: 9 },
    };
    act(() => socket.onmessage?.({ data: JSON.stringify(packFrame) }));
    expect(onFrame).toHaveBeenCalledWith(packFrame);
    expect(received).toHaveLength(0);
  });

  it("task_update 帧先交给 onFrame 再按去重投递 onMessage", async () => {
    const received: TaskUpdateFrame[] = [];
    const onFrame = jest.fn();
    renderHook(() => useTaskWebSocket((frame: TaskUpdateFrame) => received.push(frame), { onFrame }));
    await settle();
    const socket = connect();

    act(() => socket.onmessage?.({ data: frame(1, 100) }));
    act(() => socket.onmessage?.({ data: frame(1, 100) })); // 重复帧：onFrame 收到，onMessage 丢弃。
    expect(onFrame).toHaveBeenCalledTimes(2);
    expect(onFrame.mock.calls[0][0]).toEqual(JSON.parse(frame(1, 100)));
    expect(received).toHaveLength(1);
    expect(received[0].task.id).toBe(1);
  });

  it("reconnects with exponential backoff after abnormal close", async () => {
    renderHook(() => useTaskWebSocket(() => undefined));
    await settle();
    connect();
    act(() => sockets[0].onclose?.({ code: 1006 }));
    expect(sockets).toHaveLength(1);
    act(() => jest.advanceTimersByTime(3000));
    expect(sockets).toHaveLength(2);
  });

  it("does not reconnect or keep timers on 4401 and calls onUnauthorized", async () => {
    const onUnauthorized = jest.fn();
    const pollFallback = jest.fn();
    renderHook(() =>
      useTaskWebSocket(() => undefined, { onUnauthorized, pollFallback }),
    );
    await settle();
    const socket = connect();
    act(() => socket.onclose?.({ code: 4401 }));
    expect(onUnauthorized).toHaveBeenCalledTimes(1);
    act(() => jest.advanceTimersByTime(60000));
    expect(sockets).toHaveLength(1);
    expect(pollFallback).toHaveBeenCalledTimes(1);
    expect(socket.send).not.toHaveBeenCalled();
  });

  it("首次握手的 onerror 不主动关闭以保留服务端业务关闭码", async () => {
    const onUnauthorized = jest.fn();
    renderHook(() => useTaskWebSocket(() => undefined, { onUnauthorized }));
    await settle();
    const socket = sockets[0];

    act(() => socket.onerror?.());

    expect(socket.close).not.toHaveBeenCalled();
    act(() => socket.onclose?.({ code: 4401 }));
    expect(onUnauthorized).toHaveBeenCalledTimes(1);
  });

  it("首次握手未触发 onopen 时 4401 仍登出且不重连", async () => {
    const onUnauthorized = jest.fn();
    const pollFallback = jest.fn();
    renderHook(() => useTaskWebSocket(() => undefined, { onUnauthorized, pollFallback }));
    await settle();

    expect(sockets).toHaveLength(1);
    act(() => sockets[0].onclose?.({ code: 4401 }));
    act(() => jest.advanceTimersByTime(60000));

    expect(onUnauthorized).toHaveBeenCalledTimes(1);
    expect(sockets).toHaveLength(1);
    expect(pollFallback).not.toHaveBeenCalled();
  });

  it("首次握手未触发 onopen 时 4429 保持限流重连策略", async () => {
    const onUnauthorized = jest.fn();
    renderHook(() => useTaskWebSocket(() => undefined, { onUnauthorized }));
    await settle();

    act(() => sockets[0].onclose?.({ code: 4429 }));
    act(() => jest.advanceTimersByTime(3000));

    expect(onUnauthorized).not.toHaveBeenCalled();
    expect(sockets).toHaveLength(2);
  });

  it("未传 onUnauthorized 时 4401 触发全局未授权处理器一次且不重连、不轮询", async () => {
    const globalHandler = jest.fn();
    setUnauthorizedHandler(globalHandler);
    try {
      const pollFallback = jest.fn();
      renderHook(() => useTaskWebSocket(() => undefined, { pollFallback }));
      await settle();
      const socket = connect();
      act(() => socket.onclose?.({ code: 4401 }));
      expect(globalHandler).toHaveBeenCalledTimes(1);
      act(() => jest.advanceTimersByTime(60000));
      expect(sockets).toHaveLength(1);
      expect(pollFallback).toHaveBeenCalledTimes(1);
      expect(socket.send).not.toHaveBeenCalled();
    } finally {
      setUnauthorizedHandler(null);
    }
  });

  it("显式 onUnauthorized 存在时 4401 不再触发全局处理器，无重复登出", async () => {
    const globalHandler = jest.fn();
    const onUnauthorized = jest.fn();
    setUnauthorizedHandler(globalHandler);
    try {
      renderHook(() => useTaskWebSocket(() => undefined, { onUnauthorized }));
      await settle();
      act(() => connect().onclose?.({ code: 4401 }));
      expect(onUnauthorized).toHaveBeenCalledTimes(1);
      expect(globalHandler).not.toHaveBeenCalled();
    } finally {
      setUnauthorizedHandler(null);
    }
  });

  it("polls every 5s while document hidden and stops on visible", async () => {
    const pollFallback = jest.fn();
    renderHook(() => useTaskWebSocket(() => undefined, { pollFallback }));
    await settle();
    connect();
    act(() => {
      Object.defineProperty(document, "hidden", { value: true, configurable: true });
      document.dispatchEvent(new Event("visibilitychange"));
    });
    act(() => jest.advanceTimersByTime(10000));
    expect(pollFallback.mock.calls.length).toBeGreaterThanOrEqual(2);
    act(() => {
      Object.defineProperty(document, "hidden", { value: false, configurable: true });
      document.dispatchEvent(new Event("visibilitychange"));
    });
    const count = pollFallback.mock.calls.length;
    act(() => jest.advanceTimersByTime(10000));
    expect(pollFallback.mock.calls.length).toBe(count);
  });

  it("reloads on open and immediately after disconnect", async () => {
    const pollFallback = jest.fn();
    renderHook(() => useTaskWebSocket(() => undefined, { pollFallback }));
    await settle();
    connect();
    expect(pollFallback).toHaveBeenCalledTimes(1);
    act(() => sockets[0].onclose?.({ code: 1006 }));
    act(() => jest.advanceTimersByTime(3000));
    connect();
    expect(pollFallback).toHaveBeenCalledTimes(3);
  });

  it("keeps reconnecting and polling after a synchronous fallback failure", async () => {
    const pollFallback = jest
      .fn()
      .mockImplementationOnce(() => undefined)
      .mockImplementationOnce(() => {
        throw new Error("sync failure");
      })
      .mockImplementation(() => undefined);
    renderHook(() => useTaskWebSocket(() => undefined, { pollFallback }));
    await settle();
    connect();

    act(() => sockets[0].onclose?.({ code: 1006 }));
    expect(pollFallback).toHaveBeenCalledTimes(2);
    act(() => jest.advanceTimersByTime(5000));
    expect(sockets).toHaveLength(2);
    expect(pollFallback).toHaveBeenCalledTimes(3);
  });

  it("computes reconnect backoff from site-info ws_reconnect settings", async () => {
    const siteInfoFetch = jest.fn(async () => ({
      status: 200,
      ok: true,
      json: async () => ({
        site_title: "Aria2Deck",
        ws_reconnect_max_delay_seconds: 10,
        ws_reconnect_jitter_seconds: 0,
        ws_reconnect_factor: 5,
      }),
    }));
    (global as Record<string, unknown>).fetch = siteInfoFetch;
    try {
      renderHook(() => useTaskWebSocket(() => undefined));
      await settle();
      expect(siteInfoFetch).toHaveBeenCalledTimes(1); // 只在初始化取一次。
      connect();
      act(() => sockets[0].onclose?.({ code: 1006 }));

      act(() => jest.advanceTimersByTime(1999));
      expect(sockets).toHaveLength(1); // 2000ms 基础延迟未到。
      act(() => jest.advanceTimersByTime(1));
      expect(sockets).toHaveLength(2);

      // 第二次失败不触发 onopen（attempt 保持为 1）：退避 2000 * 5 = 10000ms。
      act(() => sockets[1].onclose?.({ code: 1006 }));
      act(() => jest.advanceTimersByTime(9999));
      expect(sockets).toHaveLength(2);
      act(() => jest.advanceTimersByTime(1));
      expect(sockets).toHaveLength(3);
      expect(siteInfoFetch).toHaveBeenCalledTimes(1); // 重连不再请求站点信息。

      // 第三次失败本应退避 50000ms，非默认最大延迟 10 秒将其封顶。
      act(() => sockets[2].onclose?.({ code: 1006 }));
      act(() => jest.advanceTimersByTime(9999));
      expect(sockets).toHaveLength(3);
      act(() => jest.advanceTimersByTime(1));
      expect(sockets).toHaveLength(4);
    } finally {
      delete (global as Record<string, unknown>).fetch;
    }
  });

  it("resynchronizes after 4408 and stops disconnected polling after reopening", async () => {
    const pollFallback = jest.fn();
    renderHook(() => useTaskWebSocket(() => undefined, { pollFallback }));
    await settle();
    connect();
    expect(pollFallback).toHaveBeenCalledTimes(1);

    act(() => sockets[0].onclose?.({ code: 4408 }));
    expect(pollFallback).toHaveBeenCalledTimes(2);
    act(() => jest.advanceTimersByTime(5000));
    expect(pollFallback).toHaveBeenCalledTimes(3);

    connect();
    expect(pollFallback).toHaveBeenCalledTimes(4);
    act(() => jest.advanceTimersByTime(10000));
    expect(pollFallback).toHaveBeenCalledTimes(4);
  });

  it("keeps disconnected polling when visibility returns during reconnect", async () => {
    const pollFallback = jest.fn();
    renderHook(() => useTaskWebSocket(() => undefined, { pollFallback }));
    await settle();
    act(() => jest.advanceTimersByTime(5000));
    expect(pollFallback).not.toHaveBeenCalled(); // 初始 CONNECTING 不属于断线补偿。

    connect();
    act(() => sockets[0].onclose?.({ code: 1006 }));
    expect(pollFallback).toHaveBeenCalledTimes(2);
    act(() => {
      Object.defineProperty(document, "hidden", { value: true, configurable: true });
      document.dispatchEvent(new Event("visibilitychange"));
    });
    act(() => jest.advanceTimersByTime(3000));
    expect(sockets).toHaveLength(2); // 重连已创建，但尚未 onopen。

    act(() => {
      Object.defineProperty(document, "hidden", { value: false, configurable: true });
      document.dispatchEvent(new Event("visibilitychange"));
    });
    act(() => jest.advanceTimersByTime(2000));
    expect(pollFallback).toHaveBeenCalledTimes(3);
  });

  it("does not overlap fallback requests and resumes after the previous one settles", async () => {
    const resolvers: (() => void)[] = [];
    const pollFallback = jest.fn(
      () => new Promise<void>((resolve) => resolvers.push(resolve)),
    );
    renderHook(() => useTaskWebSocket(() => undefined, { pollFallback }));
    await settle();
    connect();
    expect(pollFallback).toHaveBeenCalledTimes(1);

    act(() => sockets[0].onclose?.({ code: 4408 }));
    act(() => jest.advanceTimersByTime(5000));
    expect(pollFallback).toHaveBeenCalledTimes(1);

    await act(async () => {
      resolvers[0]();
      await Promise.resolve();
    });
    act(() => jest.advanceTimersByTime(5000));
    expect(pollFallback).toHaveBeenCalledTimes(2);
    await act(async () => {
      resolvers[1]();
      await Promise.resolve();
    });
  });

  it.each(["resolve", "reject"])(
    "starts a fresh resync after reopening when the in-flight request settles by %s",
    async (outcome) => {
      const pending: { resolve: () => void; reject: (reason: Error) => void }[] = [];
      const pollFallback = jest
        .fn()
        .mockImplementationOnce(() => undefined)
        .mockImplementation(
          () =>
            new Promise<void>((resolve, reject) => {
              pending.push({ resolve, reject });
            }),
        );
      renderHook(() => useTaskWebSocket(() => undefined, { pollFallback }));
      await settle();
      connect();
      expect(pollFallback).toHaveBeenCalledTimes(1);

      act(() => sockets[0].onclose?.({ code: 4408 }));
      expect(pollFallback).toHaveBeenCalledTimes(2);
      act(() => jest.advanceTimersByTime(3000));
      connect();
      expect(pollFallback).toHaveBeenCalledTimes(2);

      await act(async () => {
        if (outcome === "resolve") pending[0].resolve();
        else pending[0].reject(new Error("stale request failed"));
        await Promise.resolve();
      });
      expect(pollFallback).toHaveBeenCalledTimes(3);

      await act(async () => {
        pending[1].resolve();
        await Promise.resolve();
      });
      act(() => jest.advanceTimersByTime(10000));
      expect(pollFallback).toHaveBeenCalledTimes(3);
    },
  );

  it("keeps disconnected polling after a reopened resync rejects until a later poll succeeds", async () => {
    const pending: { resolve: () => void; reject: (reason: Error) => void }[] = [];
    const pollFallback = jest
      .fn()
      .mockImplementationOnce(() => undefined)
      .mockImplementationOnce(() => undefined)
      .mockImplementation(
        () =>
          new Promise<void>((resolve, reject) => {
            pending.push({ resolve, reject });
          }),
      );
    renderHook(() => useTaskWebSocket(() => undefined, { pollFallback }));
    await settle();
    connect();

    act(() => sockets[0].onclose?.({ code: 1006 }));
    act(() => jest.advanceTimersByTime(3000));
    connect();
    expect(pollFallback).toHaveBeenCalledTimes(3);

    await act(async () => {
      pending[0].reject(new Error("reconnect resync failed"));
      await Promise.resolve();
    });
    act(() => jest.advanceTimersByTime(5000));
    expect(pollFallback).toHaveBeenCalledTimes(4);

    await act(async () => {
      pending[1].resolve();
      await Promise.resolve();
    });
    act(() => jest.advanceTimersByTime(10000));
    expect(pollFallback).toHaveBeenCalledTimes(4);
  });

  it("keeps reopened resync polling after false and stops after true", async () => {
    const pollFallback = jest
      .fn()
      .mockImplementationOnce(() => undefined)
      .mockImplementationOnce(() => undefined)
      .mockResolvedValueOnce(false)
      .mockResolvedValueOnce(true);
    renderHook(() => useTaskWebSocket(() => undefined, { pollFallback }));
    await settle();
    connect();

    act(() => sockets[0].onclose?.({ code: 1006 }));
    act(() => jest.advanceTimersByTime(3000));
    connect();
    expect(pollFallback).toHaveBeenCalledTimes(3);

    await act(async () => {
      await Promise.resolve();
    });
    act(() => jest.advanceTimersByTime(5000));
    expect(pollFallback).toHaveBeenCalledTimes(4);

    await act(async () => {
      await Promise.resolve();
    });
    act(() => jest.advanceTimersByTime(10000));
    expect(pollFallback).toHaveBeenCalledTimes(4);
  });

  it("sends ping every 15s and stays open when pong responses arrive", async () => {
    const received: TaskUpdateFrame[] = [];
    renderHook(() =>
      useTaskWebSocket((frame: TaskUpdateFrame) => received.push(frame)),
    );
    await settle();
    const socket = connect();

    for (let count = 1; count <= 3; count += 1) {
      act(() => jest.advanceTimersByTime(15000));
      expect(socket.send).toHaveBeenCalledTimes(count);
      expect(socket.send).toHaveBeenLastCalledWith("ping");
      act(() => socket.onmessage?.({ data: "pong" }));
    }
    expect(socket.close).not.toHaveBeenCalled();
    expect(received).toHaveLength(0);
  });

  it("closes after 45s without pong and uses the same recovery path", async () => {
    const pollFallback = jest.fn();
    renderHook(() => useTaskWebSocket(() => undefined, { pollFallback }));
    await settle();
    const socket = connect();

    act(() => jest.advanceTimersByTime(45000));
    expect(socket.send).toHaveBeenCalledTimes(3);
    expect(socket.close).not.toHaveBeenCalled();
    act(() => jest.advanceTimersByTime(15000));
    expect(socket.close).toHaveBeenCalledTimes(1);
    expect(pollFallback).toHaveBeenCalledTimes(2);
    act(() => jest.advanceTimersByTime(3000));
    expect(sockets).toHaveLength(2);
  });

  it("clears heartbeat, polling, and reconnect timers on unmount", async () => {
    const pollFallback = jest.fn();
    const { unmount } = renderHook(() =>
      useTaskWebSocket(() => undefined, { pollFallback }),
    );
    await settle();
    const socket = connect();
    act(() => {
      Object.defineProperty(document, "hidden", { value: true, configurable: true });
      document.dispatchEvent(new Event("visibilitychange"));
    });
    unmount();

    act(() => jest.advanceTimersByTime(60000));
    expect(socket.send).not.toHaveBeenCalled();
    expect(pollFallback).toHaveBeenCalledTimes(1);
    expect(sockets).toHaveLength(1);
  });

  it("falls back to default policy when site info is unavailable", async () => {
    const siteInfoFetch = jest.fn(async () => ({
      status: 500,
      ok: false,
      json: async () => ({ error: { code: "internal", message: "服务器错误" } }),
    }));
    (global as Record<string, unknown>).fetch = siteInfoFetch;
    try {
      renderHook(() => useTaskWebSocket(() => undefined));
      await settle();
      connect();
      act(() => sockets[0].onclose?.({ code: 1006 }));
      act(() => jest.advanceTimersByTime(3000)); // 默认策略：2000ms + 最多 1000ms jitter。
      expect(sockets).toHaveLength(2);
    } finally {
      delete (global as Record<string, unknown>).fetch;
    }
  });
});

describe("useTaskWebSocket 边界分支", () => {
  beforeEach(() => {
    sockets = [];
    Object.defineProperty(document, "hidden", { value: false, configurable: true });
    jest.useFakeTimers();
    (global as Record<string, unknown>).WebSocket = FakeWebSocket;
  });

  afterEach(() => {
    jest.useRealTimers();
    delete (global as Record<string, unknown>).WebSocket;
  });

  async function settle() {
    await act(async () => {
      await Promise.resolve();
    });
  }

  function connect() {
    const socket = sockets[sockets.length - 1];
    socket.readyState = FakeWebSocket.OPEN;
    act(() => socket.onopen?.());
    return socket;
  }

  it("既不取站点信息也不建连当 enabled=false", async () => {
    const siteInfoFetch = jest.fn(async () => ({
      status: 200,
      ok: true,
      json: async () => ({}),
    }));
    (global as Record<string, unknown>).fetch = siteInfoFetch;
    try {
      const { result, rerender } = renderHook(
        ({ enabled }: { enabled: boolean }) => useTaskWebSocket(() => undefined, { enabled }),
        { initialProps: { enabled: false } },
      );
      await settle();
      expect(result.current.connected).toBe(false);
      expect(sockets).toHaveLength(0);
      expect(siteInfoFetch).not.toHaveBeenCalled();

      // 重新启用后才建连。
      rerender({ enabled: true });
      await settle();
      expect(sockets).toHaveLength(1);
      expect(connect());
      expect(result.current.connected).toBe(true);
    } finally {
      delete (global as Record<string, unknown>).fetch;
    }
  });

  it("使用 wss 协议当页面以 https 打开", async () => {
    const original = window.location;
    const host = original.host;
    Object.defineProperty(window, "location", {
      configurable: true,
      writable: true,
      value: { ...original, protocol: "https:", host },
    });
    try {
      renderHook(() => useTaskWebSocket(() => undefined));
      await settle();
      expect(sockets).toHaveLength(1);
    } finally {
      Object.defineProperty(window, "location", {
        configurable: true,
        writable: true,
        value: original,
      });
    }
  });

  it("心跳在连接已非 OPEN 时跳过发送", async () => {
    renderHook(() => useTaskWebSocket(() => undefined));
    await settle();
    const socket = connect();
    act(() => jest.advanceTimersByTime(15000));
    expect(socket.send).toHaveBeenCalledTimes(1);

    socket.readyState = 3; // CLOSED
    act(() => jest.advanceTimersByTime(15000));
    expect(socket.send).toHaveBeenCalledTimes(1); // 不再发送、也不触发 close。
    expect(socket.close).not.toHaveBeenCalled();
  });

  it("关闭后到达的关闭事件不再排重连", async () => {
    const { unmount } = renderHook(() => useTaskWebSocket(() => undefined));
    await settle();
    const socket = connect();
    unmount();
    // 卸载时 close 已回调过一次；再次触发迟到事件不得新建连接。
    act(() => socket.onclose?.({ code: 1006 }));
    act(() => jest.advanceTimersByTime(60000));
    expect(sockets).toHaveLength(1);
  });

  it("卸载时已取消的重连定时器不会再建连", async () => {
    const { unmount } = renderHook(() => useTaskWebSocket(() => undefined));
    await settle();
    connect();
    act(() => sockets[0].onclose?.({ code: 1006 })); // 排入重连定时器。
    unmount();
    act(() => jest.advanceTimersByTime(60000));
    expect(sockets).toHaveLength(1);
  });

  it("终止于建连前（站点信息返回时已卸载）时不再建连", async () => {
    let releaseSiteInfo: (value: unknown) => void = () => undefined;
    const pendingSiteInfo = new Promise((resolve) => {
      releaseSiteInfo = resolve;
    });
    (global as Record<string, unknown>).fetch = jest.fn(() => pendingSiteInfo);
    try {
      const { unmount } = renderHook(() => useTaskWebSocket(() => undefined));
      await settle();
      expect(sockets).toHaveLength(0); // 站点信息尚未返回。

      unmount();
      releaseSiteInfo({
        status: 200,
        ok: true,
        json: async () => ({}),
      });
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
      });
      expect(sockets).toHaveLength(0);
    } finally {
      delete (global as Record<string, unknown>).fetch;
    }
  });

  it("socket 报错时主动关闭以走统一的重连路径", async () => {
    renderHook(() => useTaskWebSocket(() => undefined));
    await settle();
    const socket = connect();
    act(() => socket.onerror?.());
    expect(socket.close).toHaveBeenCalledTimes(1);
  });
});

describe("useTaskWebSocket G4.3/G4.4 连接作废与去重回收", () => {
  beforeEach(() => {
    sockets = [];
    Object.defineProperty(document, "hidden", { value: false, configurable: true });
    jest.useFakeTimers();
    (global as Record<string, unknown>).WebSocket = FakeWebSocket;
  });

  afterEach(() => {
    jest.useRealTimers();
    delete (global as Record<string, unknown>).WebSocket;
  });

  async function settle() {
    await act(async () => {
      await Promise.resolve();
    });
  }

  function connect() {
    const socket = sockets[sockets.length - 1];
    socket.readyState = FakeWebSocket.OPEN;
    act(() => socket.onopen?.());
    return socket;
  }

  it("G4.3 旧连接迟到的重复 onclose 不覆盖新连接的在线状态", async () => {
    const { result } = renderHook(() => useTaskWebSocket(() => undefined));
    await settle();
    const stale = connect();
    expect(result.current.connected).toBe(true);

    act(() => stale.onclose?.({ code: 1006 })); // 第一次关闭：正常进入重连路径。
    expect(result.current.connected).toBe(false);
    act(() => jest.advanceTimersByTime(3000));
    const fresh = connect();
    expect(result.current.connected).toBe(true);

    // 旧连接迟到/重复的关闭事件：不得把新连接标成离线，也不得排入新的重连。
    act(() => stale.onclose?.({ code: 1006 }));
    expect(result.current.connected).toBe(true);
    act(() => jest.advanceTimersByTime(3000));
    expect(sockets).toHaveLength(2);
    expect(fresh.send).not.toHaveBeenCalled();
  });

  it("G4.4 权威任务列表收缩后剔除无效去重记录", async () => {
    const received: TaskUpdateFrame[] = [];
    const { rerender } = renderHook(
      ({ taskIds }: { taskIds: ReadonlySet<number> }) =>
        useTaskWebSocket((frame: TaskUpdateFrame) => received.push(frame), { taskIds }),
      { initialProps: { taskIds: new Set<number>([1, 2]) } },
    );
    await settle();
    const socket = connect();

    act(() => socket.onmessage?.({ data: frame(7, 300) })); // 不在当前列表里的 id
    expect(received).toHaveLength(1);

    // 权威列表收缩到不含 7：其去重记录被剔除，迟到旧帧重新投递。
    rerender({ taskIds: new Set<number>([1]) });
    act(() => socket.onmessage?.({ data: frame(7, 50) }));
    expect(received).toHaveLength(2);
    expect(received[1].task.updated_at_ms).toBe(50);

    // 仍在列表里的 id 去重语义不变。
    act(() => socket.onmessage?.({ data: frame(1, 100) }));
    act(() => socket.onmessage?.({ data: frame(1, 50) }));
    expect(received).toHaveLength(3);
  });

  it("G4.4 禁用连接时清空去重记录，重新启用后同版本帧重新投递", async () => {
    const received: TaskUpdateFrame[] = [];
    const { rerender } = renderHook(
      ({ enabled }: { enabled: boolean }) =>
        useTaskWebSocket((frame: TaskUpdateFrame) => received.push(frame), { enabled }),
      { initialProps: { enabled: true } },
    );
    await settle();
    const socket = connect();
    act(() => socket.onmessage?.({ data: frame(1, 100) }));
    expect(received).toHaveLength(1);

    rerender({ enabled: false });
    rerender({ enabled: true });
    await settle();
    connect();
    act(() => socket.onmessage?.({ data: frame(1, 100) }));
    expect(received).toHaveLength(2); // 记录已清空：同版本帧不再是重复帧。
  });
});
