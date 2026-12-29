import { useEffect, useRef, useState } from "react";

import { ApiRequestError, errorMessage } from "@/shared/api/client";

const LIVE_INTERVAL_MS = 5000;
/** G5.14：临时故障的指数退避参数，基准 5 秒、上限 60 秒、抖动 1 秒。 */
const RETRY_BASE_DELAY_MS = 5000;
const RETRY_MAX_DELAY_MS = 60000;
const RETRY_FACTOR = 2;
const RETRY_JITTER_MS = 1000;

function retryDelayMs(failures: number): number {
  const exponential = RETRY_BASE_DELAY_MS * RETRY_FACTOR ** (failures - 1);
  const jitter = Math.floor(Math.random() * RETRY_JITTER_MS);
  return Math.min(exponential + jitter, RETRY_MAX_DELAY_MS);
}

/** G5.14：网络错误与 5xx 视为临时故障自动退避重试；权限/参数等不可恢复错误交给手动重试。 */
function isRetryable(caught: unknown): boolean {
  if (caught instanceof ApiRequestError) {
    return caught.status === 0 || caught.status >= 500;
  }
  return true;
}

export function useMonitoringPoll<Result>(
  load: (signal: AbortSignal, previous?: Result) => Promise<Result>,
  mode: "live" | "paused" | "once" = "live",
) {
  const previous = useRef<Result>();
  const failures = useRef(0);
  const [data, setData] = useState<Result>();
  const [error, setError] = useState("");
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    if (mode === "paused" || error) return;
    let timer: number;
    let controller: AbortController;
    failures.current = 0;

    async function refresh(signal: AbortSignal) {
      try {
        const response = await load(signal, previous.current);
        if (signal.aborted) return;
        previous.current = response;
        failures.current = 0;
        setData(response);
        if (mode === "live") timer = window.setTimeout(() => void refresh(signal), LIVE_INTERVAL_MS);
      } catch (caught) {
        if (signal.aborted) return;
        if (!isRetryable(caught)) {
          setError(errorMessage(caught, "读取失败"));
          return;
        }
        // 临时故障：按指数退避静默重试，成功一次即清零并恢复常规周期。
        failures.current += 1;
        timer = window.setTimeout(() => void refresh(signal), retryDelayMs(failures.current));
      }
    }

    function stop() {
      window.clearTimeout(timer);
      controller?.abort();
    }

    function syncVisibility() {
      stop();
      if (document.hidden) return;
      controller = new AbortController();
      void refresh(controller.signal);
    }

    syncVisibility();
    document.addEventListener("visibilitychange", syncVisibility);
    return () => {
      stop();
      document.removeEventListener("visibilitychange", syncVisibility);
    };
  }, [load, mode, error, attempt]);

  function retry() {
    previous.current = undefined;
    setData(undefined);
    setError("");
    setAttempt((value) => value + 1);
  }

  return { data, error, retry };
}
