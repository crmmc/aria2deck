import { useEffect, useRef, useState } from "react";

import { errorMessage } from "@/shared/api/client";

export function useMonitoringPoll<Result>(
  load: (signal: AbortSignal, previous?: Result) => Promise<Result>,
  mode: "live" | "paused" | "once" = "live",
) {
  const previous = useRef<Result>();
  const [data, setData] = useState<Result>();
  const [error, setError] = useState("");
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    if (mode === "paused" || error) return;
    let timer: number;
    let controller: AbortController;

    async function refresh(signal: AbortSignal) {
      try {
        const response = await load(signal, previous.current);
        if (signal.aborted) return;
        previous.current = response;
        setData(response);
        if (mode === "live") timer = window.setTimeout(() => void refresh(signal), 5000);
      } catch (caught) {
        if (!signal.aborted) setError(errorMessage(caught, "读取失败"));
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
