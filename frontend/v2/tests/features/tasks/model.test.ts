import {
  filterInFlightTasks,
  followBadge,
  isSelectionPending,
  selectedFilesOf,
  isCurrentVisibleStatus,
  isInFlightStatus,
  mergeTaskSnapshot,
  progressOf,
  recordWsFrameVersion,
  searchTasks,
  sortTasks,
} from "@/features/tasks/model";
import type { TaskResponse, TaskStatus } from "@/shared/api/types";

function task(overrides: Partial<TaskResponse> & { id: number }): TaskResponse {
  return {
    status: "active",
    status_label: "",
    name: `task-${overrides.id}`,
    uri: null,
    total_bytes: 100,
    completed_bytes: 0,
    download_speed: 0,
    upload_speed: 0,
    peer_count: 0,
    connection_count: 0,
    files: [],
    observation_fresh: true,
    reserved_bytes: 0,
    error_code: null,
    error_message: "",
    retryable: false,
    created_at_ms: overrides.id,
    updated_at_ms: overrides.id,
    finished_at_ms: null,
    ...overrides,
  };
}

const NO_WS_VERSIONS: ReadonlyMap<number, number> = new Map();

describe("A1 follow 模型", () => {
  it.each([
    ["pending_selection", "待选择文件"],
    ["followed", "已跟随"],
    ["not_torrent", "未识别为有效种子，未跟随"],
    ["failed", "跟随失败"],
    ["following", ""],
  ] as const)("%s -> %s", (state, expected) => {
    expect(followBadge({ state, info_hash: null, bt_task_id: null, source_task_id: null, source_uri: null })).toBe(expected);
  });

  it("没有 follow 时没有标注", () => {
    expect(followBadge(null)).toBe("");
    expect(followBadge(undefined)).toBe("");
  });

  it("只看 follow.state 是否为 pending_selection，不看 status", () => {
    const follow = { state: "pending_selection" as const, info_hash: null, bt_task_id: 1, source_task_id: null, source_uri: null };
    expect(isSelectionPending(task({ id: 1, status: "paused", follow }))).toBe(true);
    // 创建瞬间后端返回 queued，aria2 尚未被观测为 paused，也要弹窗。
    expect(isSelectionPending(task({ id: 2, status: "queued", follow }))).toBe(true);
    expect(isSelectionPending(task({ id: 3, status: "paused" }))).toBe(false);
    expect(isSelectionPending(task({ id: 4, status: "paused", follow: { ...follow, state: "followed" } }))).toBe(false);
  });

  it("已选文件视图只保留 selected 的项", () => {
    const item = task({
      id: 1,
      files: [
        { name: "a", path: "a", index: 1, total_bytes: 10, completed_bytes: 10, selected: true },
        { name: "b", path: "b", index: 2, total_bytes: 20, completed_bytes: 0, selected: false },
        { name: "c", path: "c", index: 3, total_bytes: 30, completed_bytes: 30, selected: true },
      ],
    });
    expect(selectedFilesOf(item)).toEqual([
      { name: "a", path: "a", index: 1, total_bytes: 10, completed_bytes: 10, selected: true },
      { name: "c", path: "c", index: 3, total_bytes: 30, completed_bytes: 30, selected: true },
    ]);
  });
});


describe("isCurrentVisibleStatus（任务页可见性：仅管线状态，终态一律移除）", () => {
  it.each<[TaskStatus, boolean]>([
    ["queued", true],
    ["active", true],
    ["waiting", true],
    ["paused", true],
    ["failed", false],
    ["completed", false],
    ["cancelled", false],
    ["expired", false],
  ])("%s -> %s", (status, expected) => {
    expect(isCurrentVisibleStatus(status)).toBe(expected);
  });
});

describe("isInFlightStatus（V1 进行中筛选）", () => {
  it.each<[TaskStatus, boolean]>([
    ["active", true],
    ["queued", true],
    ["waiting", true],
    ["paused", true],
    ["failed", false],
    ["completed", false],
  ])("%s -> %s", (status, expected) => {
    expect(isInFlightStatus(status)).toBe(expected);
  });
});

describe("filterInFlightTasks", () => {
  it("排除 failed", () => {
    const tasks = [task({ id: 1, status: "failed" }), task({ id: 2, status: "paused" })];
    expect(filterInFlightTasks(tasks).map((t) => t.id)).toEqual([2]);
  });
});

describe("searchTasks", () => {
  it("大小写不敏感包含匹配，空关键词原样返回", () => {
    const tasks = [task({ id: 1, name: "Ubuntu ISO" }), task({ id: 2, name: "debian" })];
    expect(searchTasks(tasks, "ubuntu").map((t) => t.id)).toEqual([1]);
    expect(searchTasks(tasks, "  ").map((t) => t.id)).toEqual([1, 2]);
  });

  it("空名称任务不匹配", () => {
    const tasks = [task({ id: 1, name: "" })];
    expect(searchTasks(tasks, "a")).toEqual([]);
  });
});

describe("progressOf", () => {
  it("total_bytes 为 null 或 0 时进度为 0", () => {
    expect(progressOf(task({ id: 1, total_bytes: null, completed_bytes: 50 }))).toBe(0);
    expect(progressOf(task({ id: 2, total_bytes: 0, completed_bytes: 50 }))).toBe(0);
    expect(progressOf(task({ id: 3, total_bytes: 200, completed_bytes: 50 }))).toBe(0.25);
  });
});

describe("sortTasks（V1 本地排序）", () => {
  it("default 保持输入顺序（最近更新=后端默认序）", () => {
    const tasks = [task({ id: 1 }), task({ id: 2 }), task({ id: 3 })];
    expect(sortTasks(tasks, "default").map((t) => t.id)).toEqual([1, 2, 3]);
  });

  it("speed 按下载速度降序", () => {
    const tasks = [
      task({ id: 1, download_speed: 10 }),
      task({ id: 2, download_speed: 90 }),
      task({ id: 3, download_speed: 40 }),
    ];
    expect(sortTasks(tasks, "speed").map((t) => t.id)).toEqual([2, 3, 1]);
  });

  it("progress 按完成度降序，total 为空视为 0", () => {
    const tasks = [
      task({ id: 1, total_bytes: 100, completed_bytes: 50 }),
      task({ id: 2, total_bytes: null, completed_bytes: 0 }),
      task({ id: 3, total_bytes: 100, completed_bytes: 90 }),
    ];
    expect(sortTasks(tasks, "progress").map((t) => t.id)).toEqual([3, 1, 2]);
  });

  it("同值保持原顺序（稳定排序）", () => {
    const tasks = [task({ id: 1, download_speed: 5 }), task({ id: 2, download_speed: 5 })];
    expect(sortTasks(tasks, "speed").map((t) => t.id)).toEqual([1, 2]);
  });

  it.each(["default", "speed", "progress"] as const)("%s 键下待选择任务置顶且保持输入顺序，其余任务按原规则排", (key) => {
    const pending = (id: number) => task({
      id,
      status: "paused",
      follow: { state: "pending_selection", info_hash: null, bt_task_id: id, source_task_id: null, source_uri: null },
    });
    const normal = (id: number, size: number) => task({ id, download_speed: size, total_bytes: 1000, completed_bytes: size });
    const tasks = [normal(1, 300), pending(2), normal(3, 100), pending(4), normal(5, 200)];
    const rest = key === "default" ? [1, 3, 5] : [1, 5, 3];
    expect(sortTasks(tasks, key).map((t) => t.id)).toEqual([2, 4, ...rest]);
  });
});

describe("mergeTaskSnapshot", () => {
  const table: Array<{
    name: string;
    local: TaskResponse[];
    snapshot: TaskResponse[];
    deleted: number[];
    wsVersions?: Array<[number, number]>;
    expectedIds: number[];
    expectedSpeeds: number[];
  }> = [
    {
      name: "mergeTaskSnapshot 空本地取快照并过滤 deletedIds",
      local: [],
      snapshot: [task({ id: 1, download_speed: 10 }), task({ id: 2 }), task({ id: 3 })],
      deleted: [2],
      expectedIds: [1, 3],
      expectedSpeeds: [10, 0],
    },
    {
      name: "mergeTaskSnapshot 本地 updated_at_ms 严格更大时保留本地（旧快照不回退速度）",
      local: [task({ id: 1, download_speed: 10, updated_at_ms: 500 })],
      snapshot: [task({ id: 1, download_speed: 0, updated_at_ms: 300 })],
      deleted: [],
      expectedIds: [1],
      expectedSpeeds: [10],
    },
    {
      name: "mergeTaskSnapshot 快照 updated_at_ms 更新时覆盖本地",
      local: [task({ id: 1, download_speed: 10, updated_at_ms: 500 })],
      snapshot: [task({ id: 1, download_speed: 30, updated_at_ms: 600 })],
      deleted: [],
      expectedIds: [1],
      expectedSpeeds: [30],
    },
    {
      name: "mergeTaskSnapshot updated_at_ms 相等时取快照",
      local: [task({ id: 1, download_speed: 10, updated_at_ms: 500 })],
      snapshot: [task({ id: 1, download_speed: 30, updated_at_ms: 500 })],
      deleted: [],
      expectedIds: [1],
      expectedSpeeds: [30],
    },
    {
      name: "mergeTaskSnapshot 快照缺少的 failed 本地任务移出",
      local: [task({ id: 1, download_speed: 10 }), task({ id: 2, status: "failed" })],
      snapshot: [task({ id: 1, download_speed: 10 })],
      deleted: [],
      expectedIds: [1],
      expectedSpeeds: [10],
    },
    {
      name: "mergeTaskSnapshot 快照缺少的 active 本地任务移出",
      local: [task({ id: 1, download_speed: 10 }), task({ id: 2, status: "active" })],
      snapshot: [task({ id: 2, download_speed: 10 })],
      deleted: [],
      expectedIds: [2],
      expectedSpeeds: [10],
    },
    {
      name: "mergeTaskSnapshot 本地不存在的任务：快照版本早于 WS 终态版本时丢弃",
      local: [],
      snapshot: [task({ id: 1, download_speed: 10, updated_at_ms: 100 })],
      deleted: [],
      wsVersions: [[1, 500]],
      expectedIds: [],
      expectedSpeeds: [],
    },
    {
      name: "mergeTaskSnapshot 本地不存在的任务：快照版本等于 WS 终态版本时丢弃",
      local: [],
      snapshot: [task({ id: 1, download_speed: 10, updated_at_ms: 500 })],
      deleted: [],
      wsVersions: [[1, 500]],
      expectedIds: [],
      expectedSpeeds: [],
    },
    {
      name: "mergeTaskSnapshot 本地不存在的任务：快照版本晚于 WS 终态版本时保留",
      local: [],
      snapshot: [task({ id: 1, download_speed: 10, updated_at_ms: 501 })],
      deleted: [],
      wsVersions: [[1, 500]],
      expectedIds: [1],
      expectedSpeeds: [10],
    },
    {
      name: "mergeTaskSnapshot WS 版本只遮挡对应任务，不影响同批其它任务",
      local: [],
      snapshot: [task({ id: 1, updated_at_ms: 100 }), task({ id: 2, updated_at_ms: 100 })],
      deleted: [],
      wsVersions: [[1, 500]],
      expectedIds: [2],
      expectedSpeeds: [0],
    },
    {
      name: "mergeTaskSnapshot 本地存在的任务按 updated_at_ms 合并，不受 WS 版本遮挡",
      local: [task({ id: 1, download_speed: 10, updated_at_ms: 600 })],
      snapshot: [task({ id: 1, download_speed: 0, updated_at_ms: 300 })],
      deleted: [],
      wsVersions: [[1, 500]],
      expectedIds: [1],
      expectedSpeeds: [10],
    },
  ];

  it.each(table)("$name", ({ local, snapshot, deleted, wsVersions, expectedIds, expectedSpeeds }) => {
    const merged = mergeTaskSnapshot(
      local,
      snapshot,
      new Set(deleted),
      wsVersions === undefined ? NO_WS_VERSIONS : new Map(wsVersions),
    );
    expect(merged.map((item) => item.id)).toEqual(expectedIds);
    expect(merged.map((item) => item.download_speed)).toEqual(expectedSpeeds);
  });
});

describe("recordWsFrameVersion（WS 帧版本表：终态记录、较新可见帧清除）", () => {
  const table: Array<{
    name: string;
    before: Array<[number, number]>;
    frame: Partial<TaskResponse> & { id: number };
    after: Array<[number, number]>;
  }> = [
    {
      name: "终态帧记录任务版本",
      before: [],
      frame: { id: 1, status: "completed", updated_at_ms: 500 },
      after: [[1, 500]],
    },
    {
      name: "终态帧版本更旧时不回退已记录版本",
      before: [[1, 500]],
      frame: { id: 1, status: "failed", updated_at_ms: 400 },
      after: [[1, 500]],
    },
    {
      name: "终态帧版本更新时覆盖已记录版本",
      before: [[1, 500]],
      frame: { id: 1, status: "cancelled", updated_at_ms: 700 },
      after: [[1, 700]],
    },
    {
      name: "较新可见帧清除该任务的版本记录",
      before: [[1, 500], [2, 300]],
      frame: { id: 1, status: "active", updated_at_ms: 600 },
      after: [[2, 300]],
    },
    {
      name: "可见帧版本不晚于记录时保留版本记录",
      before: [[1, 500]],
      frame: { id: 1, status: "paused", updated_at_ms: 500 },
      after: [[1, 500]],
    },
    {
      name: "无记录的可见帧不新增记录",
      before: [[2, 300]],
      frame: { id: 1, status: "active", updated_at_ms: 600 },
      after: [[2, 300]],
    },
  ];

  it.each(table)("$name", ({ before, frame, after }) => {
    const versions = new Map(before);
    recordWsFrameVersion(versions, task(frame));
    expect([...versions.entries()]).toEqual(after);
  });
});
