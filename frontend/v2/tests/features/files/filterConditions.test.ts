import {
  defaultRule,
  isRuleDisabled,
  isValueDisabled,
  rootFileFilters,
  SIZE_PRESETS,
  type FilterCondition,
} from "@/features/files/model";

function condition(overrides: Partial<FilterCondition> = {}): FilterCondition {
  return { id: 1, field: "type", rule: "eq", value: "zip", ...overrides };
}

const MB = 1024 * 1024;

describe("rootFileFilters", () => {
  it("编码精确类型、去重排除项并合并同向大小条件", () => {
    const params = new URLSearchParams(rootFileFilters([
      condition({ value: "tar.zst" }),
      condition({ rule: "ne", value: "文件夹" }),
      condition({ rule: "ne", value: "文件夹" }),
      condition({ rule: "ne", value: "mp4" }),
      condition({ field: "size", rule: "gt", value: "10" }),
      condition({ field: "size", rule: "gt", value: "20" }),
      condition({ field: "size", rule: "lt", value: "100" }),
      condition({ field: "size", rule: "lt", value: "90" }),
      condition({ field: "size", rule: "gt", value: "" }),
    ]));
    expect(params.get("type_eq")).toBe("tar.zst");
    expect(params.getAll("type_ne")).toEqual(["mp4", "文件夹"]);
    expect(params.get("size_gte")).toBe("20");
    expect(params.get("size_lt")).toBe("90");
  });
});

describe("isRuleDisabled", () => {
  it("已有生效的类型 = 条件时，其他行的 = 禁选", () => {
    const conditions = [condition({ id: 1, rule: "eq", value: "zip" })];
    expect(isRuleDisabled(conditions, 1, "type", "eq")).toBe(true);
  });

  it("未生效（未选指标）的 = 条件不阻塞其他行", () => {
    const conditions = [condition({ id: 1, rule: "eq", value: "" })];
    expect(isRuleDisabled(conditions, 1, "type", "eq")).toBe(false);
  });

  it("本行的 = 不受自己影响；≠ 与大小规则永不禁选", () => {
    const conditions = [condition({ id: 1, rule: "eq", value: "zip" })];
    expect(isRuleDisabled(conditions, 0, "type", "eq")).toBe(false);
    expect(isRuleDisabled(conditions, 1, "type", "ne")).toBe(false);
    expect(isRuleDisabled(conditions, 1, "size", "gt")).toBe(false);
    expect(isRuleDisabled(conditions, 1, "size", "lt")).toBe(false);
  });
});

describe("defaultRule", () => {
  it("类型默认 =，被占用时回退 ≠", () => {
    expect(defaultRule([], 0, "type")).toBe("eq");
    const conditions = [condition({ id: 1, rule: "eq", value: "zip" })];
    expect(defaultRule(conditions, 1, "type")).toBe("ne");
  });

  it("大小默认 ≥", () => {
    expect(defaultRule([], 0, "size")).toBe("gt");
  });
});

describe("isValueDisabled", () => {
  it("完全重复的条件禁选", () => {
    const conditions = [condition({ id: 1, rule: "ne", value: "zip" })];
    expect(isValueDisabled(conditions, 1, { field: "type", rule: "ne" }, "zip")).toBe(true);
    expect(isValueDisabled(conditions, 1, { field: "type", rule: "ne" }, "mp4")).toBe(false);
  });

  it("大小互斥：已有 ≥100MB 时 <100MB 与更小档位禁选", () => {
    const conditions = [condition({ id: 1, field: "size", rule: "gt", value: String(100 * MB) })];
    expect(isValueDisabled(conditions, 1, { field: "size", rule: "lt" }, String(100 * MB))).toBe(true);
    expect(isValueDisabled(conditions, 1, { field: "size", rule: "lt" }, String(10 * MB))).toBe(true);
    expect(isValueDisabled(conditions, 1, { field: "size", rule: "lt" }, String(500 * MB))).toBe(false);
  });

  it("大小互斥：已有 <100MB 时 ≥100MB 与更大档位禁选", () => {
    const conditions = [condition({ id: 1, field: "size", rule: "lt", value: String(100 * MB) })];
    expect(isValueDisabled(conditions, 1, { field: "size", rule: "gt" }, String(100 * MB))).toBe(true);
    expect(isValueDisabled(conditions, 1, { field: "size", rule: "gt" }, String(500 * MB))).toBe(true);
    expect(isValueDisabled(conditions, 1, { field: "size", rule: "gt" }, String(10 * MB))).toBe(false);
  });

  it("同向不互斥但重复禁选；未选指标的其他行不参与计算", () => {
    const conditions = [
      condition({ id: 1, field: "size", rule: "gt", value: String(100 * MB) }),
      condition({ id: 2, field: "size", rule: "gt", value: "" }),
    ];
    expect(isValueDisabled(conditions, 2, { field: "size", rule: "gt" }, String(100 * MB))).toBe(true);
    expect(isValueDisabled(conditions, 2, { field: "size", rule: "gt" }, String(500 * MB))).toBe(false);
  });
});

describe("SIZE_PRESETS", () => {
  it("大小档位固定四档且字节数递增", () => {
    expect(SIZE_PRESETS.map((preset) => preset.label)).toEqual(["10 MB", "100 MB", "500 MB", "1 GB"]);
    const bytes = SIZE_PRESETS.map((preset) => Number(preset.value));
    expect([...bytes].sort((a, b) => a - b)).toEqual(bytes);
  });
});
