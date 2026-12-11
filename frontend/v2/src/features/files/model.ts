import type {
  DownloadLinkItemResponse,
  FileSearchHitResponse,
  RootFileItemResponse,
} from "@/shared/api/types";
import { absoluteUrl } from "@/shared/api/urls";

export type SortField = "name" | "size" | "created_at" | "type";
export type SortOrder = "asc" | "desc";

const FOLDER_TYPE_LABEL = "文件夹";
const COMPOUND_EXTENSIONS = ["tar.gz", "tar.bz2", "tar.xz", "tar.zst"];

/** 文件类型列的显示文本：白名单取复合后缀，其余取最后一段，无后缀为 "-"。 */
export function fileTypeLabel(name: string, isDirectory: boolean): string {
  if (isDirectory) return FOLDER_TYPE_LABEL;
  const lower = name.toLowerCase();
  for (const compound of COMPOUND_EXTENSIONS) {
    if (lower.endsWith(`.${compound}`)) return compound;
  }
  const dotIndex = lower.lastIndexOf(".");
  if (dotIndex <= 0 || dotIndex === lower.length - 1) return "-";
  return lower.slice(dotIndex + 1);
}

export type FilterField = "type" | "size";
export type FilterRule = "eq" | "ne" | "gt" | "lt";

export interface FilterCondition {
  id: number;
  field: FilterField;
  rule: FilterRule;
  /** 未选指标时为 ""，条件不生效。 */
  value: string;
}

export interface FilterRuleDef {
  value: FilterRule;
  label: string;
}

export const FIELD_RULES: Record<FilterField, readonly FilterRuleDef[]> = {
  type: [
    { value: "eq", label: "=" },
    { value: "ne", label: "≠" },
  ],
  size: [
    { value: "gt", label: "≥" },
    { value: "lt", label: "<" },
  ],
};

const MB = 1024 * 1024;
const GB = 1024 * MB;
export const SIZE_PRESETS = [
  { value: String(10 * MB), label: "10 MB" },
  { value: String(100 * MB), label: "100 MB" },
  { value: String(500 * MB), label: "500 MB" },
  { value: String(GB), label: "1 GB" },
] as const;

export function rootFileFilters(conditions: readonly FilterCondition[]): string {
  const params = new URLSearchParams();
  const excludedTypes = new Set<string>();
  let lower: number | undefined;
  let upper: number | undefined;
  for (const { field, rule, value } of conditions) {
    if (value === "") continue;
    if (field === "type") {
      if (rule === "eq") params.set("type_eq", value);
      if (rule === "ne") excludedTypes.add(value);
      continue;
    }
    const bytes = Number(value);
    if (rule === "gt") lower = Math.max(lower ?? bytes, bytes);
    if (rule === "lt") upper = Math.min(upper ?? bytes, bytes);
  }
  for (const type of [...excludedTypes].sort()) params.append("type_ne", type);
  if (lower !== undefined) params.set("size_gte", String(lower));
  if (upper !== undefined) params.set("size_lt", String(upper));
  return params.toString();
}

/** 类型的「=」全局唯一：两个 = 条件必然为空集或重复。 */
export function isRuleDisabled(
  conditions: readonly FilterCondition[],
  rowIndex: number,
  field: FilterField,
  rule: FilterRule,
): boolean {
  if (field !== "type" || rule !== "eq") return false;
  return conditions.some(
    (condition, index) =>
      index !== rowIndex && condition.field === "type" && condition.rule === "eq" && condition.value !== "",
  );
}

export function defaultRule(
  conditions: readonly FilterCondition[],
  rowIndex: number,
  field: FilterField,
): FilterRule {
  const rules = FIELD_RULES[field];
  return (rules.find((rule) => !isRuleDisabled(conditions, rowIndex, field, rule.value)) ?? rules[0]).value;
}

/** 指标禁选：完全重复的条件禁选；大小上下限互斥（必然空集）禁选。 */
export function isValueDisabled(
  conditions: readonly FilterCondition[],
  rowIndex: number,
  condition: Pick<FilterCondition, "field" | "rule">,
  candidate: string,
): boolean {
  const others = conditions.filter(
    (other, index) => index !== rowIndex && other.field === condition.field && other.value !== "",
  );
  if (others.some((other) => other.rule === condition.rule && other.value === candidate)) return true;
  if (condition.field !== "size") return false;
  let lo = -Infinity;
  let hi = Infinity;
  for (const other of others) {
    const bytes = Number(other.value);
    if (other.rule === "gt") lo = Math.max(lo, bytes);
    else hi = Math.min(hi, bytes);
  }
  if (condition.rule === "gt") return Number(candidate) >= hi;
  return Number(candidate) <= lo;
}

/** 归档参考 FileInfo 视图（数字 id，无 content_hash）。 */
export interface FileView {
  id: number;
  name: string;
  size: number;
  isDirectory: boolean;
  createdAtMs: number;
  fileType: string;
}

export interface BrowseItemView {
  name: string;
  size: number;
  isDirectory: boolean;
}

export interface SearchHitView {
  userFileId: number;
  name: string;
  /** 相对路径（含文件名）。 */
  path: string;
  size: number;
  isDirectory: boolean;
  /** 所在目录内的相对路径；null = 根列表项（C31：V2 无 root_index，由 path 推导）。 */
  entryPath: string | null;
}

/** 目录项 key：相对当前文件夹的完整路径，根目录下就是文件名本身。 */
export function browseItemKey(path: readonly string[], name: string): string {
  return [...path, name].join("/");
}

export function toFileView(item: RootFileItemResponse): FileView {
  return {
    id: item.id,
    name: item.display_name,
    size: item.size,
    isDirectory: item.kind === "directory",
    createdAtMs: item.created_at_ms,
    fileType: item.file_type,
  };
}

export function toBrowseItemView(item: { name: string; size: number; kind: string }): BrowseItemView {
  return { name: item.name, size: item.size, isDirectory: item.kind === "directory" };
}

export function toSearchHitView(hit: FileSearchHitResponse): SearchHitView {
  const segments = hit.path.split("/").filter(Boolean);
  return {
    userFileId: hit.user_file_id,
    name: hit.display_name,
    path: hit.path,
    size: hit.size,
    isDirectory: hit.kind === "directory",
    entryPath: segments.length > 1 ? segments.join("/") : null,
  };
}

export interface IssuedLinks {
  /** 成功项的绝对 URL，保持请求顺序；供 a[download]、隐藏 iframe 与链接列表共用。 */
  urls: string[];
  failedCount: number;
}

/** 签发响应 → 可直接触发的链接列表与失败计数（逐项受理，失败项不阻断成功项）。 */
export function collectIssuedLinks(links: readonly DownloadLinkItemResponse[]): IssuedLinks {
  const urls: string[] = [];
  let failedCount = 0;
  for (const item of links) {
    if (item.url !== null && item.error === null) {
      urls.push(absoluteUrl(item.url));
    } else {
      failedCount += 1;
    }
  }
  return { urls, failedCount };
}

/** 归档参考 排序：文件夹永远在前，然后按字段与方向。 */
/** 目录内排序：目录优先；created_at 在目录项不可用，回退名称（归档参考 原逻辑）。 */
export function sortBrowseItems(
  items: readonly BrowseItemView[],
  field: SortField,
  order: SortOrder,
): BrowseItemView[] {
  const factor = order === "asc" ? 1 : -1;
  const effective = field === "created_at" ? "name" : field;
  return [...items].sort((a, b) => {
    if (a.isDirectory && !b.isDirectory) return -1;
    if (!a.isDirectory && b.isDirectory) return 1;
    let cmp: number;
    if (effective === "name") cmp = a.name.localeCompare(b.name);
    else if (effective === "type") {
      cmp = fileTypeLabel(a.name, a.isDirectory).localeCompare(fileTypeLabel(b.name, b.isDirectory))
        || a.name.localeCompare(b.name);
    } else cmp = a.size - b.size;
    return cmp * factor;
  });
}

/** 归档参考 formatDate：`y/m/d hh:mm`。 */
export function formatFileDate(ms: number): string {
  const date = new Date(ms);
  const y = date.getFullYear();
  const m = date.getMonth() + 1;
  const d = date.getDate();
  const hh = String(date.getHours()).padStart(2, "0");
  const mm = String(date.getMinutes()).padStart(2, "0");
  return `${y}/${m}/${d} ${hh}:${mm}`;
}
