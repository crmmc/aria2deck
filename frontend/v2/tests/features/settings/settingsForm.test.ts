import type { SettingsResponse } from "@/shared/api/types";

import {
  DOWNLOAD_CONNECTION_LIMIT_FIELDS,
  RATE_LIMIT_FIELDS,
  buildChangedUpdatePayload,
  buildUpdatePayload,
  formFromSettings,
  initialSettingsFormState,
  isSettingsFormDirty,
  settingsFormReducer,
  type SettingsForm,
} from "@/features/settings/settingsForm";

const GIB = 1024 ** 3;

function settings(overrides: Partial<SettingsResponse> = {}): SettingsResponse {
  return {
    site_title: "Aria2Deck",
    max_task_size: 10 * GIB,
    min_free_disk: 5 * GIB,
    aria2_rpc_url: "http://127.0.0.1:6800/rpc",
    aria2_rpc_secret: "********",
    aria2_bt_stop_timeout_seconds: 60,
    pack_format: "zip",
    pack_compression_level: 5,
    pack_compression_threads: 0,
    ws_reconnect_max_delay_seconds: 30,
    ws_reconnect_jitter_seconds: 3,
    ws_reconnect_factor: 2,
    history_retention_days: 90,
    tracker_fixed_list: ["udp://a/announce"],
    tracker_remote_urls: ["https://t.example/list.txt"],
    tracker_refresh_interval_minutes: 60,
    download_connection_limits: { total_connections: 100 },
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
    ...overrides,
  };
}

function form(overrides: Partial<SettingsForm> = {}): SettingsForm {
  return { ...formFromSettings(settings()), ...overrides };
}

describe("formFromSettings（V1 换算行为保留）", () => {
  it("turns byte fields into GiB text and tracker lists into multiline text", () => {
    const result = formFromSettings(settings());
    expect(result.maxTaskSizeGib).toBe("10");
    expect(result.minFreeDiskGib).toBe("5");
    expect(result.trackerFixedListText).toBe("udp://a/announce");
    expect(result.trackerRemoteUrlsText).toBe("https://t.example/list.txt");
    expect(result.aria2RpcSecret).toBe("********");
  });

  it("keeps a fractional byte count reversible instead of rounding to two decimals", () => {
    // F7：1.5 GiB 加 100 字节不再被舍入成 1.5（那对应 1610612736 字节，与真实保存值不符），
    // 显示值必须能换算回服务端返回的精确字节。
    const bytes = 1.5 * GIB + 100;
    const result = formFromSettings(settings({ max_task_size: bytes }));
    expect(result.maxTaskSizeGib).not.toBe("1.5");
    expect(Math.round(Number(result.maxTaskSizeGib) * GIB)).toBe(bytes);
  });

  it("fills the six real connection keys and leaves unset ones empty", () => {
    const result = formFromSettings(settings());
    expect(result.downloadConnectionLimits.total_connections).toBe("100");
    expect(result.downloadConnectionLimits.anonymous_total_connections).toBe("");
    expect(Object.keys(result.downloadConnectionLimits).sort()).toEqual(
      DOWNLOAD_CONNECTION_LIMIT_FIELDS.map((field) => field.key).sort(),
    );
  });

  it("fills every rate limit field from the wire response", () => {
    const result = formFromSettings(settings());
    expect(RATE_LIMIT_FIELDS).toHaveLength(11);
    for (const field of RATE_LIMIT_FIELDS) {
      expect(result.rateLimits[field.key]).toBe(String(settings()[field.key]));
    }
  });

  it("renders an empty secret when the backend reports none", () => {
    const result = formFromSettings(settings({ aria2_rpc_secret: null }));
    expect(result.aria2RpcSecret).toBe("");
  });

  it("keeps WS jitter/factor values out of the UI but available for round-trip", () => {
    const result = formFromSettings(settings());
    expect(result.wsReconnectJitterSeconds).toBe("3");
    expect(result.wsReconnectFactor).toBe("2");
  });

  it("backfills the compression thread count as text and defaults it to zero", () => {
    expect(formFromSettings(settings()).packCompressionThreads).toBe("0");
    expect(formFromSettings(settings({ pack_compression_threads: -4 })).packCompressionThreads).toBe(
      "-4",
    );
    expect(initialSettingsFormState.packCompressionThreads).toBe("0");
    expect(initialSettingsFormState.packCompressionLevel).toBe("3");
  });

  it("defaults the BT stop timeout to two days", () => {
    expect(initialSettingsFormState.aria2BtStopTimeoutSeconds).toBe("172800");
  });
});

describe("formFromSettings 大小字段精确回显 (F7)", () => {
  // 独立验收公式：显示值按 GiB 字面量换算回字节必须等于服务端返回的精确字节，
  // 期望字节值全部来自字面常量，不用实现内部的换算函数生成。
  const sizeCases: { name: string; bytes: number; display: string }[] = [
    { name: "1 字节", bytes: 1, display: "0.000000001" },
    { name: "1073742 字节（0.001 GiB 取整）", bytes: 1073742, display: "0.001" },
    { name: "10 GiB", bytes: 10737418240, display: "10" },
    { name: "0（不限制）", bytes: 0, display: "0" },
  ];

  it.each(sizeCases)("最大任务大小回读 $name", ({ bytes, display }) => {
    const result = formFromSettings(settings({ max_task_size: bytes }));
    expect(result.maxTaskSizeGib).toBe(display);
    expect(Math.round(Number(result.maxTaskSizeGib) * GIB)).toBe(bytes);
    if (bytes > 0) expect(Number(result.maxTaskSizeGib)).not.toBe(0);
  });

  it.each(sizeCases)("最小剩余磁盘空间回读 $name", ({ bytes, display }) => {
    const result = formFromSettings(settings({ min_free_disk: bytes }));
    expect(result.minFreeDiskGib).toBe(display);
    expect(Math.round(Number(result.minFreeDiskGib) * GIB)).toBe(bytes);
    if (bytes > 0) expect(Number(result.minFreeDiskGib)).not.toBe(0);
  });

  it("小于 0.005 GiB 的多种非零字节值都不回显为 0 且各自可逆", () => {
    // 0.004 GiB、0.002 GiB、0.005 GiB 取整后的字节值，覆盖两位小数舍入会归零的整个区间。
    const samples = [4294967, 2147484, 5368709];
    for (const bytes of samples) {
      const result = formFromSettings(settings({ max_task_size: bytes }));
      expect(Number(result.maxTaskSizeGib)).not.toBe(0);
      expect(Math.round(Number(result.maxTaskSizeGib) * GIB)).toBe(bytes);
    }
  });
});

describe("settingsFormReducer（V1 reducer 结构保留）", () => {
  it("replaces the whole state on load", () => {
    const next = { ...initialSettingsFormState, siteTitle: "新标题" };
    expect(settingsFormReducer(initialSettingsFormState, { type: "replace", state: next })).toBe(next);
  });

  it("updates a single field without touching the rest", () => {
    const next = settingsFormReducer(initialSettingsFormState, {
      type: "field",
      field: "siteTitle",
      value: "标题",
    });
    expect(next.siteTitle).toBe("标题");
    expect(next.packFormat).toBe(initialSettingsFormState.packFormat);
    expect(initialSettingsFormState.siteTitle).toBe("");
  });
});

describe("buildUpdatePayload", () => {
  it("builds a full payload and omits the masked secret", () => {
    const result = buildUpdatePayload(form());
    expect(result.ok).toBe(true);
    if (!result.ok) return;
    expect(result.payload.site_title).toBe("Aria2Deck");
    expect(result.payload.max_task_size).toBe(10 * GIB);
    expect(result.payload.min_free_disk).toBe(5 * GIB);
    expect(result.payload.tracker_fixed_list).toEqual(["udp://a/announce"]);
    expect(result.payload.download_connection_limits).toEqual({ total_connections: 100 });
    expect(result.payload.account_security_rate_limit).toBe(10);
    expect(result.payload.aria2_rpc_secret).toBeUndefined();
    expect(result.payload).not.toHaveProperty("hidden_file_extensions");
    expect(Object.keys(result.payload)).not.toContain("updated_at_ms");
  });

  it("trims a typed secret and submits it", () => {
    const result = buildUpdatePayload(form({ aria2RpcSecret: "  new-secret  " }));
    expect(result.ok).toBe(true);
    if (result.ok) expect(result.payload.aria2_rpc_secret).toBe("new-secret");
  });

  it("V74 以 * 开头的 Secret 进入 payload", () => {
    const result = buildUpdatePayload(form({ aria2RpcSecret: "*myRealSecret" }));
    expect(result.ok).toBe(true);
    if (result.ok) expect(result.payload.aria2_rpc_secret).toBe("*myRealSecret");
  });

  it("never submits a secret the user left as the mask", () => {
    const result = buildUpdatePayload(form({ aria2RpcSecret: "********" }));
    expect(result.ok).toBe(true);
    if (result.ok) expect(result.payload.aria2_rpc_secret).toBeUndefined();

    const threeStars = buildUpdatePayload(form({ aria2RpcSecret: "***" }));
    expect(threeStars.ok).toBe(true);
    if (threeStars.ok) expect(threeStars.payload.aria2_rpc_secret).toBe("***");
  });

  it("skips connection limits left blank instead of coercing them to zero", () => {
    const result = buildUpdatePayload(
      form({
        downloadConnectionLimits: {
          total_connections: "",
          anonymous_total_connections: "40",
        },
      }),
    );
    expect(result.ok).toBe(true);
    if (result.ok) expect(result.payload.download_connection_limits).toEqual({
      anonymous_total_connections: 40,
    });
  });

  it("accepts the 0 and 1000 boundaries for every connection key", () => {
    const zero = Object.fromEntries(
      DOWNLOAD_CONNECTION_LIMIT_FIELDS.map((field) => [field.key, "0"]),
    );
    const max = Object.fromEntries(
      DOWNLOAD_CONNECTION_LIMIT_FIELDS.map((field) => [field.key, "1000"]),
    );
    const lower = buildUpdatePayload(form({ downloadConnectionLimits: zero }));
    const upper = buildUpdatePayload(form({ downloadConnectionLimits: max }));
    expect(lower.ok).toBe(true);
    expect(upper.ok).toBe(true);
    if (upper.ok) {
      expect(Object.values(upper.payload.download_connection_limits ?? {})).toEqual([
        1000, 1000, 1000, 1000, 1000, 1000,
      ]);
    }
  });

  it("accepts the BT stop timeout upper bound of seven days", () => {
    const result = buildUpdatePayload(form({ aria2BtStopTimeoutSeconds: "604800" }));
    expect(result.ok).toBe(true);
    if (result.ok) expect(result.payload.aria2_bt_stop_timeout_seconds).toBe(604800);
  });

  it("allows the tracker interval to stay 0 (manual only)", () => {
    const result = buildUpdatePayload(form({ trackerRefreshIntervalMinutes: "0" }));
    expect(result.ok).toBe(true);
    if (result.ok) expect(result.payload.tracker_refresh_interval_minutes).toBe(0);
  });

  const invalidCases: { name: string; patch: Partial<SettingsForm>; message: string }[] = [
    { name: "site title too long", patch: { siteTitle: "x".repeat(101) }, message: "网站标题" },
    { name: "empty max task size", patch: { maxTaskSizeGib: "" }, message: "最大任务大小" },
    { name: "non numeric max task size", patch: { maxTaskSizeGib: "abc" }, message: "最大任务大小" },
    { name: "negative min disk", patch: { minFreeDiskGib: "-1" }, message: "最小剩余磁盘空间" },
    { name: "bt timeout zero", patch: { aria2BtStopTimeoutSeconds: "0" }, message: "BT 停止超时" },
    { name: "bt timeout above range", patch: { aria2BtStopTimeoutSeconds: "604801" }, message: "BT 停止超时" },
    { name: "ws delay out of range", patch: { wsReconnectMaxDelaySeconds: "301" }, message: "重连最大延迟" },
    { name: "ws jitter out of range", patch: { wsReconnectJitterSeconds: "-1" }, message: "重连抖动" },
    { name: "ws factor out of range", patch: { wsReconnectFactor: "0" }, message: "重连退避倍数" },
    { name: "retention days out of range", patch: { historyRetentionDays: "0" }, message: "历史保留天数" },
    { name: "tracker interval out of range", patch: { trackerRefreshIntervalMinutes: "10081" }, message: "Tracker 刷新间隔" },
    { name: "connection limit out of range", patch: { downloadConnectionLimits: { total_connections: "1001" } }, message: "系统总下载连接上限" },
    { name: "connection limit non integer", patch: { downloadConnectionLimits: { total_connections: "1.5" } }, message: "系统总下载连接上限" },
    { name: "rate limit non-integer", patch: { rateLimits: { account_security_rate_limit: "1.5" } }, message: "账户安全限流" },
    { name: "rate limit zero", patch: { rateLimits: { rpc_rate_limit: "0" } }, message: "JSON-RPC 限流" },
    { name: "rate limit empty", patch: { rateLimits: { rpc_rate_limit: "" } }, message: "JSON-RPC 限流" },
  ];

  it.each(invalidCases)("rejects $name", ({ patch, message }) => {
    const base = form();
    const result = buildUpdatePayload({
      ...base,
      ...patch,
      rateLimits: { ...base.rateLimits, ...(patch.rateLimits ?? {}) },
      downloadConnectionLimits: {
        ...base.downloadConnectionLimits,
        ...(patch.downloadConnectionLimits ?? {}),
      },
    });
    expect(result.ok).toBe(false);
    if (!result.ok) expect(result.error).toContain(message);
  });

  it.each(["1", "4"])(
    "rejects tracker auto refresh interval %s because the backend only allows 0 or >=5",
    (value) => {
      const result = buildUpdatePayload(form({ trackerRefreshIntervalMinutes: value }));
      expect(result.ok).toBe(false);
      if (!result.ok) expect(result.error).toContain("Tracker 刷新间隔");
    },
  );

  it("rejects a missing rate limit key as a non-integer", () => {
    const base = form();
    const rateLimits = { ...base.rateLimits };
    delete rateLimits.rpc_rate_limit;
    const result = buildUpdatePayload(form({ rateLimits }));
    expect(result.ok).toBe(false);
    if (!result.ok) expect(result.error).toContain("JSON-RPC 限流必须是整数");
  });

  it("keeps the WS jitter/factor round-trip values in the payload", () => {
    const result = buildUpdatePayload(form({ wsReconnectJitterSeconds: "3", wsReconnectFactor: "4" }));
    expect(result.ok).toBe(true);
    if (result.ok) {
      expect(result.payload.ws_reconnect_jitter_seconds).toBe(3);
      expect(result.payload.ws_reconnect_factor).toBe(4);
    }
  });

  it.each(["-1024", "0", "256"])("submits the compression thread boundary %s", (threads) => {
    const result = buildUpdatePayload(form({ packCompressionThreads: threads }));
    expect(result.ok).toBe(true);
    if (result.ok) expect(result.payload.pack_compression_threads).toBe(Number(threads));
  });

  it.each([
    { name: "below the floor", threads: "-1025" },
    { name: "above the ceiling", threads: "257" },
    { name: "fractional", threads: "1.5" },
    { name: "blank", threads: "" },
  ])("rejects a compression thread count that is $name", ({ threads }) => {
    const result = buildUpdatePayload(form({ packCompressionThreads: threads }));
    expect(result.ok).toBe(false);
    if (!result.ok) expect(result.error).toContain("压缩线程数");
  });

  it("rejects zip level 10 and accepts the same level once the format is tar.zst", () => {
    const zip = buildUpdatePayload(form({ packFormat: "zip", packCompressionLevel: "10" }));
    expect(zip).toEqual({ ok: false, error: "压缩级别必须在 0 到 9 之间" });

    const zstd = buildUpdatePayload(form({ packFormat: "tar.zst", packCompressionLevel: "10" }));
    expect(zstd.ok).toBe(true);
    if (zstd.ok) expect(zstd.payload.pack_compression_level).toBe(10);
  });

  it("accepts tar.zst level 22 and rejects 23 for both formats", () => {
    const zstdTop = buildUpdatePayload(form({ packFormat: "tar.zst", packCompressionLevel: "22" }));
    expect(zstdTop.ok).toBe(true);
    if (zstdTop.ok) expect(zstdTop.payload.pack_compression_level).toBe(22);

    const zstdOver = buildUpdatePayload(form({ packFormat: "tar.zst", packCompressionLevel: "23" }));
    expect(zstdOver).toEqual({ ok: false, error: "压缩级别必须在 0 到 22 之间" });
    const zipOver = buildUpdatePayload(form({ packFormat: "zip", packCompressionLevel: "23" }));
    expect(zipOver).toEqual({ ok: false, error: "压缩级别必须在 0 到 9 之间" });
  });
});

describe("settings form semantic diff", () => {
  it("treats freshly built arrays and maps with equal values as clean", () => {
    const saved = form();
    const current = form();

    expect(isSettingsFormDirty(current, saved)).toBe(false);
    expect(buildChangedUpdatePayload(current, saved)).toEqual({ ok: true, payload: {} });
  });

  it("treats numeric 1 and 1.0 as equivalent", () => {
    const saved = form({ historyRetentionDays: "1" });
    const current = form({ historyRetentionDays: "1.0" });
    expect(isSettingsFormDirty(current, saved)).toBe(false);
    expect(buildChangedUpdatePayload(current, saved)).toEqual({ ok: true, payload: {} });
  });

  const equivalentCases: { name: string; patch: Partial<SettingsForm> }[] = [
    {
      name: "tracker trailing blank lines",
      patch: {
        trackerFixedListText: "udp://a/announce\n\n",
        trackerRemoteUrlsText: "https://t.example/list.txt\n  \n",
      },
    },
    { name: "empty and masked secret", patch: { aria2RpcSecret: "" } },
  ];

  it.each(equivalentCases)("does not mark $name as dirty", ({ patch }) => {
    const current = form(patch);
    expect(isSettingsFormDirty(current, form())).toBe(false);
    expect(buildChangedUpdatePayload(current, form())).toEqual({ ok: true, payload: {} });
  });

  it("returns only the changed scalar and preserves hidden WS values", () => {
    const result = buildChangedUpdatePayload(form({ siteTitle: "新标题" }), form());

    expect(result).toEqual({ ok: true, payload: { site_title: "新标题" } });
    expect(isSettingsFormDirty(form({ siteTitle: "新标题" }), form())).toBe(true);
  });

  it("compares tracker arrays by value and returns a changed array", () => {
    const result = buildChangedUpdatePayload(
      form({ trackerFixedListText: "udp://b/announce\nudp://a/announce" }),
      form(),
    );

    expect(result).toEqual({
      ok: true,
      payload: { tracker_fixed_list: ["udp://b/announce", "udp://a/announce"] },
    });
  });

  it("returns the complete current connection map when any child changes", () => {
    const saved = form({
      downloadConnectionLimits: {
        total_connections: "100",
        anonymous_total_connections: "40",
      },
    });
    const current = form({
      downloadConnectionLimits: {
        total_connections: "101",
        anonymous_total_connections: "40",
      },
    });

    expect(buildChangedUpdatePayload(current, saved)).toEqual({
      ok: true,
      payload: {
        download_connection_limits: {
          total_connections: 101,
          anonymous_total_connections: 40,
        },
      },
    });
  });

  it("submits a hidden WS field only when that field itself changes", () => {
    expect(
      buildChangedUpdatePayload(form({ wsReconnectJitterSeconds: "4" }), form()),
    ).toEqual({ ok: true, payload: { ws_reconnect_jitter_seconds: 4 } });
  });

  it("includes a newly typed secret but not an unchanged mask", () => {
    expect(buildChangedUpdatePayload(form(), form({ aria2RpcSecret: "" }))).toEqual({
      ok: true,
      payload: {},
    });
    expect(
      buildChangedUpdatePayload(form({ aria2RpcSecret: "new-secret" }), form()),
    ).toEqual({ ok: true, payload: { aria2_rpc_secret: "new-secret" } });
  });

  it("V74 掩码末尾追加后 buildChangedUpdatePayload 含该键", () => {
    const MASK = "********";
    const saved = form();
    const edited = { ...saved, aria2RpcSecret: MASK + "x" };

    expect(isSettingsFormDirty(edited, saved)).toBe(true);
    const result = buildChangedUpdatePayload(edited, saved);
    expect(result.ok).toBe(true);
    if (result.ok) expect(result.payload.aria2_rpc_secret).toBe(MASK + "x");
  });

  it("always treats an invalid current form as dirty and preserves validation", () => {
    const current = form({ maxTaskSizeGib: "" });
    expect(isSettingsFormDirty(current, form({ maxTaskSizeGib: "" }))).toBe(true);
    expect(buildChangedUpdatePayload(current, form())).toEqual({
      ok: false,
      error: "最大任务大小必须是不小于 0 的数字",
    });
  });

  it("does not produce a diff from an invalid saved snapshot", () => {
    const saved = form({ historyRetentionDays: "0" });
    expect(isSettingsFormDirty(form(), saved)).toBe(true);
    expect(buildChangedUpdatePayload(form(), saved)).toEqual({
      ok: false,
      error: "历史保留天数必须在 1 到 3650 之间",
    });
  });
});

describe("限流与连接限制字段的真实语义", () => {
  function field(key: string) {
    const found = RATE_LIMIT_FIELDS.find((item) => item.key === key);
    if (found === undefined) throw new Error(`缺少限流字段：${key}`);
    return found;
  }

  function connectionField(key: string) {
    const found = DOWNLOAD_CONNECTION_LIMIT_FIELDS.find((item) => item.key === key);
    if (found === undefined) throw new Error(`缺少连接限制字段：${key}`);
    return found;
  }

  it("describes the authenticated API limit across all authenticated requests", () => {
    const target = field("authenticated_api_rate_limit");
    expect(target.description).toContain("每分钟最大已登录 API 请求次数");
    // 旧文案把它写成只覆盖查询，会让管理员以为写请求不受限。
    expect(target.description).not.toContain("查询");
  });

  it("describes the public API limit as anonymous public requests plus failed authentication per IP", () => {
    const target = field("public_api_rate_limit");
    expect(target.description).toContain("按来源 IP");
    expect(target.description).toContain("匿名公开请求");
    expect(target.description).toContain("认证失败");
    // 已登录请求只按用户计数，不能再写成与匿名请求共用额度。
    expect(target.description).toContain("已登录请求按用户单独计数");
    expect(target.description).not.toContain("查询");
  });

  it("covers every public share entry point in the share access limit", () => {
    const target = field("share_access_rate_limit");
    expect(target.label).toBe("公开分享访问限流");
    expect(target.description).toContain("分享信息");
    expect(target.description).toContain("目录浏览");
    expect(target.description).toContain("密码验证");
    expect(target.description).toContain("下载");
    // 旧标签只提密码验证，会让人以为浏览和下载不计数。
    expect(target.label).not.toBe("分享密码验证限流");
  });

  it("describes the anonymous pool as extra capacity still capped by the total limit", () => {
    const target = connectionField("anonymous_total_connections");
    expect(target.description).toContain("匿名池");
    expect(target.description).toContain("仍受系统总下载连接限制");
  });

  it("keeps the aria2 connection test rate limit on the renamed contract key", () => {
    const target = field("aria2_connection_test_rate_limit");
    expect(target.label).toBe("aria2 测试限流");
    expect(target.description).toBe("每分钟最大连接测试次数");
    // 旧的无语义列名不得再出现在前端契约里。
    expect(RATE_LIMIT_FIELDS.map((item) => item.key)).not.toContain("aria2_test_rate_limit");
  });

  it("submits the renamed aria2 test limit under the new wire key", () => {
    const result = buildUpdatePayload(form());
    expect(result.ok).toBe(true);
    if (!result.ok) return;
    expect(result.payload.aria2_connection_test_rate_limit).toBe(10);
    expect(result.payload).not.toHaveProperty("aria2_test_rate_limit");
  });
});
