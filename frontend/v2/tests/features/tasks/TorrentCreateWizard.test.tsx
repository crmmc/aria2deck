import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { createTorrent, fetchDownloadPreferences } from "@/features/tasks/api";
import { TorrentCreateWizard } from "@/features/tasks/components/TorrentCreateWizard";
import type { TorrentPreviewResponse, TaskResponse } from "@/shared/api/types";
import { MODAL_REQUEST_CLOSE_EVENT } from "@/shared/ui/modalClose";

jest.mock("@/features/tasks/api", () => ({
  ...jest.requireActual("@/features/tasks/api"),
  createTorrent: jest.fn(),
  fetchDownloadPreferences: jest.fn(),
}));

const createTorrentMock = createTorrent as jest.Mock;

let originalShowModal: HTMLDialogElement["showModal"] | undefined;
let originalClose: HTMLDialogElement["close"] | undefined;

beforeEach(() => {
  jest.clearAllMocks();
  originalShowModal = HTMLDialogElement.prototype.showModal;
  originalClose = HTMLDialogElement.prototype.close;
  Object.defineProperty(HTMLDialogElement.prototype, "showModal", {
    configurable: true,
    value: jest.fn(function showModal(this: HTMLDialogElement) {
      this.setAttribute("open", "");
    }),
  });
  Object.defineProperty(HTMLDialogElement.prototype, "close", {
    configurable: true,
    value: jest.fn(function close(this: HTMLDialogElement) {
      this.removeAttribute("open");
    }),
  });
});

afterEach(() => {
  document.querySelectorAll("dialog").forEach((d) => d.removeAttribute("open"));
  if (originalShowModal) {
    Object.defineProperty(HTMLDialogElement.prototype, "showModal", { configurable: true, value: originalShowModal });
  } else {
    Reflect.deleteProperty(HTMLDialogElement.prototype, "showModal");
  }
  if (originalClose) {
    Object.defineProperty(HTMLDialogElement.prototype, "close", { configurable: true, value: originalClose });
  } else {
    Reflect.deleteProperty(HTMLDialogElement.prototype, "close");
  }
});

const TASK = { id: 9, name: "demo" } as unknown as TaskResponse;

const preview: TorrentPreviewResponse = {
  info_hash: "abc123",
  name: "demo",
  total_size: 3072,
  files: [
    { index: 1, path: "demo/子目录/a.bin", size: 2048 },
    { index: 2, path: "demo/子目录/b.txt", size: 1024 },
  ],
  default_selection: [1, 2],
};

function renderWizard() {
  return render(
    <TorrentCreateWizard
      torrentBase64="base64=="
      preview={preview}
      onCancel={jest.fn()}
      onCreated={jest.fn()}
      onError={jest.fn()}
    />,
  );
}

describe("TorrentCreateWizard", () => {
  it("不读取下载偏好，向导内没有文件复选框", () => {
    (fetchDownloadPreferences as jest.Mock).mockResolvedValue({
      auto_follow_bt: true,
      select_files_before_follow: true,
      keep_follow_source_torrent: false,
    });
    renderWizard();
    expect(fetchDownloadPreferences).not.toHaveBeenCalled();
    expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "全选" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "清空" })).not.toBeInTheDocument();
  });

  it("单阶段只读预览：头部显示种子名，文件树按插入顺序显示文件名与大小，没有阶段标签与「下一阶段」", () => {
    renderWizard();
    const header = screen.getByRole("heading", { name: "添加 BT 下载任务" }).parentElement as HTMLElement;
    expect(within(header).getByText("demo")).toBeInTheDocument();
    expect(screen.getByText("2 个文件")).toBeInTheDocument();
    expect(screen.getByText("子目录")).toBeInTheDocument();
    expect(screen.getByText("a.bin")).toBeInTheDocument();
    expect(screen.getByText("b.txt")).toBeInTheDocument();
    expect(screen.getByText("2.0 KB")).toBeInTheDocument();
    expect(screen.getByText("1.0 KB")).toBeInTheDocument();
    expect(screen.queryByText("上传解析")).not.toBeInTheDocument();
    expect(screen.queryByText("选择文件")).not.toBeInTheDocument();
    expect(screen.queryByText("确认下载")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "下一阶段" })).not.toBeInTheDocument();
    expect(screen.queryByLabelText("搜索文件")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "确认" })).toBeEnabled();
  });

  it("提交失败时向导内显示错误横幅且不关闭", async () => {
    createTorrentMock.mockRejectedValue(new Error("任务已存在"));
    const onError = jest.fn();
    render(
      <TorrentCreateWizard
        torrentBase64="base64=="
        preview={preview}
        onCancel={jest.fn()}
        onCreated={jest.fn()}
        onError={onError}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "确认" }));
    const banner = await screen.findByRole("alert");
    expect(banner).toHaveTextContent("任务已存在");
    expect(banner).not.toHaveAttribute("style");
    const tasksCss = readFileSync(
      resolve(__dirname, "../../../src/styles/legacy/07-tasks.css"),
      "utf8",
    );
    expect(tasksCss).toMatch(
      /\.torrent-submit-error\s*\{[^}]*flex:\s*1 1 100%;[^}]*margin-bottom:\s*0\.5rem;/s,
    );
    expect(onError).toHaveBeenCalledWith("任务已存在");
    await waitFor(() => expect(screen.getByRole("button", { name: "确认" })).not.toBeDisabled());
  });

  it("提交成功回调 onCreated，创建请求不携带文件选择", async () => {
    createTorrentMock.mockResolvedValue(TASK);
    const onCreated = jest.fn();
    const onCancel = jest.fn();
    render(
      <TorrentCreateWizard
        torrentBase64="base64=="
        preview={preview}
        onCancel={onCancel}
        onCreated={onCreated}
        onError={jest.fn()}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "确认" }));
    await waitFor(() => expect(onCreated).toHaveBeenCalledWith(TASK));
    expect(createTorrentMock).toHaveBeenCalledTimes(1);
    expect(createTorrentMock).toHaveBeenCalledWith("base64==");
    expect(onCancel).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("底部「取消」一步关闭向导并调 onCancel，不弹确认框", () => {
    const onCancel = jest.fn();
    render(
      <TorrentCreateWizard
        torrentBase64="base64=="
        preview={preview}
        onCancel={onCancel}
        onCreated={jest.fn()}
        onError={jest.fn()}
      />,
    );
    const requestClose = jest.fn();
    screen.getByRole("dialog", { name: "添加 BT 下载任务" }).addEventListener(MODAL_REQUEST_CLOSE_EVENT, requestClose);
    fireEvent.click(screen.getByRole("button", { name: "取消" }));
    expect(screen.queryByRole("dialog", { name: "取消添加任务" })).toBeNull();
    // 与 Escape、遮罩点击走同一条反向退出，不直接卸载。
    expect(requestClose).toHaveBeenCalledTimes(1);
    expect(onCancel).toHaveBeenCalledTimes(1);
  });

  it("右上角「关闭创建向导」按钮存在，点击一步关闭并调 onCancel", () => {
    const onCancel = jest.fn();
    render(
      <TorrentCreateWizard
        torrentBase64="base64=="
        preview={preview}
        onCancel={onCancel}
        onCreated={jest.fn()}
        onError={jest.fn()}
      />,
    );
    const close = screen.getByRole("button", { name: "关闭创建向导" });
    expect(close).toHaveClass("modal-close-btn");
    const requestClose = jest.fn();
    screen.getByRole("dialog", { name: "添加 BT 下载任务" }).addEventListener(MODAL_REQUEST_CLOSE_EVENT, requestClose);
    fireEvent.click(close);
    expect(screen.queryByRole("dialog", { name: "取消添加任务" })).toBeNull();
    expect(requestClose).toHaveBeenCalledTimes(1);
    expect(onCancel).toHaveBeenCalledTimes(1);
  });

  it("外层 Escape 一步关闭向导并调 onCancel", async () => {
    const onCancel = jest.fn();
    render(
      <TorrentCreateWizard
        torrentBase64="base64=="
        preview={preview}
        onCancel={onCancel}
        onCreated={jest.fn()}
        onError={jest.fn()}
      />,
    );
    fireEvent(
      screen.getByRole("dialog", { name: "添加 BT 下载任务" }),
      new Event("cancel", { bubbles: false, cancelable: true }),
    );
    expect(screen.queryByRole("dialog", { name: "取消添加任务" })).toBeNull();
    await waitFor(() => expect(onCancel).toHaveBeenCalledTimes(1));
  });
});
