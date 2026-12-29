import { fireEvent, render, screen } from "@testing-library/react";

import { FileToolbar, type BrowseContext } from "@/features/files/components/FileToolbar";
import type { BrowseItemView } from "@/features/files/model";

const BROWSE: BrowseContext = { fileId: 7, fileName: "素材", path: ["2026", "11月"] };
const ITEMS: BrowseItemView[] = [
  { name: "a.png", size: 100, isDirectory: false },
  { name: "子目录", size: 0, isDirectory: true },
];

function baseProps() {
  return {
    isInsideFolder: false,
    browseContext: null as BrowseContext | null,
    browseContents: [] as BrowseItemView[],
    browseTotal: 0,
    sortField: "created_at" as const,
    sortOrder: "desc" as const,
    toolbarSearchKeyword: "",
    searchGlobal: false,
    searchLoading: false,
    filterButtonRef: { current: null },
    filterActiveCount: 0,
    filterOpen: false,
    onToggleFilter: jest.fn(),
    onReturnToRoot: jest.fn(),
    onNavigateToBreadcrumb: jest.fn(),
    onSortChange: jest.fn(),
    onToolbarSearchKeywordChange: jest.fn(),
    onToolbarSearchKeyDown: jest.fn(),
    onSearchGlobalChange: jest.fn(),
    onSearchSubmit: jest.fn(),
  };
}

describe("FileToolbar 筛选入口与排序选项", () => {
  it("筛选按钮触发开关回调，激活时显示条件数徽标", () => {
    const props = baseProps();
    const { rerender } = render(<FileToolbar {...props} />);
    fireEvent.click(screen.getByRole("button", { name: "筛选" }));
    expect(props.onToggleFilter).toHaveBeenCalled();
    rerender(<FileToolbar {...props} filterActiveCount={2} filterOpen />);
    expect(screen.getByRole("button", { name: /筛选/ })).toHaveClass("is-active");
    expect(screen.getByText("2")).toHaveClass("filter-badge");
    expect(screen.getByRole("button", { name: /筛选/ })).toHaveAttribute("aria-expanded", "true");
  });

  it("排序下拉包含类型选项并可切换", () => {
    const props = baseProps();
    render(<FileToolbar {...props} />);
    const select = screen.getByLabelText("排序方式") as HTMLSelectElement;
    expect([...select.options].map((option) => option.value)).toContain("type-asc");
    fireEvent.change(select, { target: { value: "type-asc" } });
    expect(props.onSortChange).toHaveBeenCalledWith("type", "asc");
  });

  it("根列表提供 8 个排序组合（含类型）", () => {
    render(<FileToolbar {...baseProps()} />);
    const select = screen.getByLabelText("排序方式") as HTMLSelectElement;
    expect([...select.options].map((option) => option.value)).toEqual([
      "created_at-desc",
      "created_at-asc",
      "name-asc",
      "name-desc",
      "type-asc",
      "type-desc",
      "size-desc",
      "size-asc",
    ]);
  });

  it("目录内只提供名称、大小、时间共 6 个排序组合，取值来自目录排序", () => {
    const props = baseProps();
    render(
      <FileToolbar
        {...props}
        isInsideFolder
        browseContext={BROWSE}
        sortField="size"
        sortOrder="desc"
      />,
    );
    const select = screen.getByLabelText("排序方式") as HTMLSelectElement;
    expect([...select.options].map((option) => option.value)).toEqual([
      "created_at-desc",
      "created_at-asc",
      "name-asc",
      "name-desc",
      "size-desc",
      "size-asc",
    ]);
    expect(select.value).toBe("size-desc");
    fireEvent.change(select, { target: { value: "created_at-asc" } });
    expect(props.onSortChange).toHaveBeenCalledWith("created_at", "asc");
  });
});

describe("FileToolbar 面包屑", () => {
  it("根目录态只显示根目录标签，没有返回按钮", () => {
    const props = baseProps();
    render(<FileToolbar {...props} />);
    const crumb = document.querySelector(".path-breadcrumb");
    expect(crumb?.textContent).toContain("根目录");
    expect(screen.queryByRole("button", { name: /根目录/ })).not.toBeInTheDocument();
  });

  it("G5.2 目录态面包屑显示目录总数 browseTotal，而非当前页条数", () => {
    const props = baseProps();
    render(
      <FileToolbar
        {...props}
        isInsideFolder
        browseContext={BROWSE}
        browseContents={ITEMS}
        browseTotal={350}
      />,
    );
    const crumb = document.querySelector(".path-breadcrumb") as HTMLElement;
    expect(crumb.textContent).toContain("(350 项)");
    expect(crumb.textContent).not.toContain("(2 项)");
  });

  it("目录态显示层级、项目数与返回回调", () => {
    const props = baseProps();
    render(
      <FileToolbar
        {...props}
        isInsideFolder
        browseContext={BROWSE}
        browseContents={ITEMS}
        browseTotal={2}
      />,
    );
    const crumb = document.querySelector(".path-breadcrumb") as HTMLElement;
    expect(crumb.textContent).toContain("根目录");
    expect(crumb.textContent).toContain("素材");
    expect(crumb.textContent).toContain("2026");
    expect(crumb.textContent).toContain("11月");
    expect(crumb.textContent).toContain("(2 项)");

    fireEvent.click(screen.getByRole("button", { name: /根目录/ }));
    expect(props.onReturnToRoot).toHaveBeenCalled();

    // 文件夹名 → index -1（回到文件夹根）
    fireEvent.click(screen.getByRole("button", { name: "素材" }));
    expect(props.onNavigateToBreadcrumb).toHaveBeenCalledWith(-1);

    // 各级目录段 → 对应 index
    fireEvent.click(screen.getByRole("button", { name: "2026" }));
    expect(props.onNavigateToBreadcrumb).toHaveBeenCalledWith(0);
    fireEvent.click(screen.getByRole("button", { name: "11月" }));
    expect(props.onNavigateToBreadcrumb).toHaveBeenCalledWith(1);
  });
});

describe("FileToolbar 排序与搜索", () => {
  it("排序下拉把 field-order 拆给两个回调", () => {
    const props = baseProps();
    render(<FileToolbar {...props} />);
    fireEvent.change(screen.getByLabelText("排序方式"), { target: { value: "size-asc" } });
    expect(props.onSortChange).toHaveBeenCalledWith("size", "asc");
  });

  it("搜索输入、清除、全局开关与提交", () => {
    const props = baseProps();
    const { rerender } = render(<FileToolbar {...props} />);
    fireEvent.change(screen.getByLabelText("搜索文件"), { target: { value: "报告" } });
    expect(props.onToolbarSearchKeywordChange).toHaveBeenCalledWith("报告");
    fireEvent.keyDown(screen.getByLabelText("搜索文件"), { key: "Enter" });
    expect(props.onToolbarSearchKeyDown).toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "查询" }));
    expect(props.onSearchSubmit).toHaveBeenCalled();
    fireEvent.click(screen.getByLabelText("全局"));
    expect(props.onSearchGlobalChange).toHaveBeenCalledWith(true);

    // 有关键词才出现清除按钮。
    expect(screen.queryByRole("button", { name: "清除搜索" })).not.toBeInTheDocument();
    rerender(<FileToolbar {...props} toolbarSearchKeyword="报告" />);
    fireEvent.click(screen.getByRole("button", { name: "清除搜索" }));
    expect(props.onToolbarSearchKeywordChange).toHaveBeenCalledWith("");
  });

  it("查询中禁用按钮并改变文案", () => {
    render(<FileToolbar {...baseProps()} searchLoading />);
    const button = screen.getByRole("button", { name: "查询中..." });
    expect(button).toBeDisabled();
  });

  it("清空按钮与输入框同处一个定位容器，不跟随整组跑到查询按钮上", () => {
    render(<FileToolbar {...baseProps()} toolbarSearchKeyword="报告" />);
    const input = screen.getByLabelText("搜索文件");
    const clear = screen.getByRole("button", { name: "清除搜索" });
    expect(clear.parentElement).toBe(input.parentElement);
    expect(input.parentElement).toHaveClass("search-field");
    expect(input.parentElement?.contains(screen.getByLabelText("全局"))).toBe(false);
    expect(input.parentElement?.contains(screen.getByRole("button", { name: "查询" }))).toBe(false);
  });
});

describe("FileToolbar 选择操作边界", () => {
  it("不在工具栏重复渲染已选统计、批量操作或全选", () => {
    render(<FileToolbar {...baseProps()} />);
    expect(screen.queryByText(/已选/)).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "批量下载" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "打包" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "全选" })).not.toBeInTheDocument();
  });
});
