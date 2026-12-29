import { useCallback, useEffect, useRef, useState } from "react";

import { api, triggerUnauthorized } from "@/shared/api/client";
import type { PublicSiteInfoResponse, TaskResponse } from "@/shared/api/types";

/** WS-05 前端侧：单连接、指数退避+jitter、断线/隐藏时轮询补偿、心跳、4401 登出。 */

export interface WebSocketState {
  connected: boolean;
}

const DEFAULT_BASE_DELAY_MS = 2000;
const DEFAULT_MAX_DELAY_MS = 30000;
const DEFAULT_JITTER_MS = 1000;
const DEFAULT_FACTOR = 2;
const POLL_WHEN_HIDDEN_MS = 5000;
const HEARTBEAT_INTERVAL_MS = 15000;
const HEARTBEAT_TIMEOUT_MS = 45000;

export interface ReconnectPolicy {
  baseDelayMs: number;
  maxDelayMs: number;
  jitterMs: number;
  factor: number;
}

export const DEFAULT_POLICY: ReconnectPolicy = {
  baseDelayMs: DEFAULT_BASE_DELAY_MS,
  maxDelayMs: DEFAULT_MAX_DELAY_MS,
  jitterMs: DEFAULT_JITTER_MS,
  factor: DEFAULT_FACTOR,
};

function computeBackoff(attempt: number, policy: ReconnectPolicy): number {
  const exponential = Math.min(
    policy.baseDelayMs * policy.factor ** attempt,
    policy.maxDelayMs,
  );
  return exponential + Math.random() * policy.jitterMs;
}

/** 重连参数来自公开站点信息（CFG-01）；任何失败或非法值回退默认策略。 */
async function resolvePolicy(): Promise<ReconnectPolicy> {
  try {
    const info = await api.get<PublicSiteInfoResponse>("/api/v2/public/site-info");
    const maxDelayMs = info.ws_reconnect_max_delay_seconds * 1000;
    const jitterMs = info.ws_reconnect_jitter_seconds * 1000;
    const factor = info.ws_reconnect_factor;
    if (
      !Number.isFinite(maxDelayMs) ||
      maxDelayMs < 1000 ||
      !Number.isFinite(jitterMs) ||
      jitterMs < 0 ||
      !Number.isFinite(factor) ||
      factor < 1
    ) {
      return DEFAULT_POLICY;
    }
    return { ...DEFAULT_POLICY, maxDelayMs, jitterMs, factor };
  } catch {
    return DEFAULT_POLICY;
  }
}

export interface TaskUpdateFrame {
  type: string;
  task: TaskResponse;
}

export function useTaskWebSocket(
  onMessage: (frame: TaskUpdateFrame) => void,
  options: {
    enabled?: boolean;
    onUnauthorized?: () => void;
    pollFallback?: () => boolean | void | Promise<boolean | void>;
    /** 每条解析成功的帧（含 task_update）先原样交给它，用于同通道的其它帧类型。 */
    onFrame?: (frame: unknown) => void;
    /** G4.4：权威任务 id 集合；变化时剔除去重记录中已不存在的 id，长开页面去重表不持续增长。 */
    taskIds?: ReadonlySet<number>;
  } = {},
): WebSocketState {
  const { enabled = true, onUnauthorized = triggerUnauthorized, pollFallback, onFrame, taskIds } = options;
  const [connected, setConnected] = useState(false);
  const attemptRef = useRef(0);
  const seenUpdatedRef = useRef(new Map<number, number>());
  const messageRef = useRef(onMessage);
  const unauthorizedRef = useRef(onUnauthorized);
  const pollRef = useRef(pollFallback);
  const frameRef = useRef(onFrame);

  messageRef.current = onMessage;
  unauthorizedRef.current = onUnauthorized;
  pollRef.current = pollFallback;
  frameRef.current = onFrame;

  const handleFrame = useCallback((frame: TaskUpdateFrame) => {
    if (frame?.type !== "task_update" || frame.task === undefined) return;
    const task = frame.task;
    const seen = seenUpdatedRef.current.get(task.id) ?? 0;
    if (task.updated_at_ms <= seen) return; // 过期/重复消息丢弃。
    seenUpdatedRef.current.set(task.id, task.updated_at_ms);
    messageRef.current(frame);
  }, []);

  // G4.4：权威任务列表刷新或删除任务后，回收去重记录里已不存在的 id。
  useEffect(() => {
    if (taskIds === undefined) return;
    const seen = seenUpdatedRef.current;
    for (const id of seen.keys()) {
      if (!taskIds.has(id)) seen.delete(id);
    }
  }, [taskIds]);

  useEffect(() => {
    if (!enabled) {
      seenUpdatedRef.current.clear();
      setConnected(false);
      return;
    }
    // 去重表实例随 hook 生命周期稳定，cleanup 里用同一引用（避免依赖可变 ref 值）。
    const seenUpdated = seenUpdatedRef.current;
    let closed = false;
    let socket: WebSocket | null = null;
    let retryTimer: number | undefined;
    let pollTimer: number | undefined;
    let heartbeatTimer: number | undefined;
    let pollInFlight = false;
    let resyncPending = false;
    let resyncRequired = false;
    let disconnected = false;
    let visibilityBound = false;

    const stopPolling = () => {
      window.clearInterval(pollTimer);
      pollTimer = undefined;
    };
    const stopHeartbeat = () => {
      window.clearInterval(heartbeatTimer);
      heartbeatTimer = undefined;
    };
    const poll = (resync = false) => {
      if (closed || pollRef.current === undefined) return;
      if (pollInFlight) {
        if (resync) resyncPending = true;
        return;
      }
      pollInFlight = true;
      const finished = (succeeded: boolean) => {
        pollInFlight = false;
        if (resyncPending) {
          resyncPending = false;
          poll(true);
          return;
        }
        if (resyncRequired) {
          if (succeeded) resyncRequired = false;
          syncPolling();
        }
      };
      let result: boolean | void | Promise<boolean | void>;
      try {
        result = pollRef.current();
      } catch {
        finished(false);
        return;
      }
      if (result === undefined || typeof result === "boolean") {
        finished(result !== false);
        return;
      }
      void result.then(
        (succeeded) => finished(succeeded !== false),
        () => finished(false),
      );
    };
    const syncPolling = () => {
      if (closed || (!document.hidden && !disconnected && !resyncRequired)) {
        stopPolling();
        return;
      }
      if (pollTimer === undefined) {
        pollTimer = window.setInterval(poll, POLL_WHEN_HIDDEN_MS);
      }
    };

    const scheduleReconnect = (policy: ReconnectPolicy) => {
      if (closed) return;
      const delay = computeBackoff(attemptRef.current, policy);
      attemptRef.current += 1;
      retryTimer = window.setTimeout(() => {
        retryTimer = undefined;
        connect(policy);
      }, delay);
    };

    const connect = (policy: ReconnectPolicy) => {
      const protocol = window.location.protocol === "https:" ? "wss" : "ws";
      const current = new WebSocket(`${protocol}://${window.location.host}/ws/tasks`);
      let lastPongAt = Date.now();
      let opened = false;
      socket = current;
      current.onopen = () => {
        opened = true;
        disconnected = false;
        resyncRequired = pollRef.current !== undefined;
        attemptRef.current = 0;
        setConnected(true);
        syncPolling();
        poll(true); // 建连与重连后都重读服务端权威投影。
        lastPongAt = Date.now();
        stopHeartbeat();
        heartbeatTimer = window.setInterval(() => {
          if (current.readyState !== WebSocket.OPEN) return;
          if (Date.now() - lastPongAt > HEARTBEAT_TIMEOUT_MS) {
            current.close();
            return;
          }
          current.send("ping");
        }, HEARTBEAT_INTERVAL_MS);
      };
      current.onmessage = (event) => {
        if (event.data === "pong") {
          lastPongAt = Date.now();
          return;
        }
        try {
          const parsed = JSON.parse(event.data) as unknown;
          frameRef.current?.(parsed);
          handleFrame(parsed as TaskUpdateFrame);
        } catch {
          /* 坏消息忽略 */
        }
      };
      current.onclose = (event) => {
        // G4.3：已作废（closed）或已被新连接替代的迟到关闭事件直接忽略，
        // 不覆盖新连接的在线状态、不停掉新连接的心跳与重连节奏。
        if (closed || socket !== current) return;
        stopHeartbeat();
        socket = null;
        setConnected(false);
        if (event.code === 4401) {
          closed = true;
          window.clearTimeout(retryTimer);
          retryTimer = undefined;
          stopPolling();
          unauthorizedRef.current?.();
          return; // 会话失效：不再重连，等登录后重新挂载。
        }
        disconnected = true;
        poll();
        syncPolling();
        scheduleReconnect(policy);
      };
      current.onerror = () => {
        if (opened) current.close();
      };
    };

    const onVisibility = () => {
      syncPolling();
    };

    const start = async () => {
      // 先取一次站点重连参数再建连，避免建连后策略变化导致断线重连。
      const policy = await resolvePolicy();
      if (closed) return;
      connect(policy);
      document.addEventListener("visibilitychange", onVisibility);
      visibilityBound = true;
      syncPolling();
    };
    void start();

    return () => {
      closed = true;
      seenUpdated.clear(); // G4.4：连接生命周期结束即回收去重记录。
      if (visibilityBound) document.removeEventListener("visibilitychange", onVisibility);
      window.clearTimeout(retryTimer);
      stopPolling();
      stopHeartbeat();
      socket?.close();
      socket = null;
      setConnected(false);
    };
  }, [enabled, handleFrame]);

  return { connected };
}
