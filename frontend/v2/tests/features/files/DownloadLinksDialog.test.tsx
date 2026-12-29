import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";

import { DownloadLinksDialog, type DownloadLinksDialogState } from "@/features/files/components/DownloadLinksDialog";
import { ToastProvider } from "@/shared/components/Toast";

const LINK_A = "http://localhost/api/v2/dl/aaa/a.pdf";
const LINK_B = "http://localhost/api/v2/dl/bbb/%E6%8A%A5%E5%91%8A.bin";

function setReducedMotion(matches: boolean) {
  Object.defineProperty(window, "matchMedia", {
    configurable: true,
    writable: true,
    value: jest.fn(() => ({ matches })),
  });
}

let originalShowModal: HTMLDialogElement["showModal"] | undefined;
let originalClose: HTMLDialogElement["close"] | undefined;
let writeText: jest.Mock;

beforeEach(() => {
  setReducedMotion(true); // 关闭立即完成，不需要驱动 gsap 动画。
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
  writeText = jest.fn().mockResolvedValue(undefined);
  Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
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

function renderDialog(state: DownloadLinksDialogState) {
  const onClose = jest.fn();
  render(
    <ToastProvider>
      <DownloadLinksDialog state={state} onClose={onClose} />
    </ToastProvider>,
  );
  return onClose;
}

const listBox = () => within(screen.getByRole("dialog", { name: "下载链接" })).getByLabelText("下载链接列表") as HTMLTextAreaElement;

describe("DownloadLinksDialog", () => {
  it("逐行展示只读链接，无失败时不渲染失败行", () => {
    renderDialog({ status: "ready", links: [LINK_A, LINK_B], failedCount: 0 });
    const dialog = screen.getByRole("dialog", { name: "下载链接" });
    expect(listBox().value).toBe(`${LINK_A}\n${LINK_B}`);
    expect(listBox()).toHaveAttribute("readonly");
    expect(within(dialog).getByText("每行一个链接，可直接粘贴到 IDM、FDM 或 aria2")).toBeInTheDocument();
    expect(within(dialog).queryByText(/未能生成链接/)).not.toBeInTheDocument();
  });

  it("G5.3 就绪文案说明连续 30 分钟未使用失效与 12 小时最长有效期", () => {
    renderDialog({ status: "ready", links: [LINK_A], failedCount: 0 });
    const dialog = screen.getByRole("dialog", { name: "下载链接" });
    expect(within(dialog).getByText(/连续 30 分钟未使用会失效/)).toBeInTheDocument();
    expect(within(dialog).getByText(/最迟在签发 12 小时后失效/)).toBeInTheDocument();
  });

  it("G5.3 签发进行中不显示有效期说明", () => {
    renderDialog({ status: "issuing", count: 2 });
    const dialog = screen.getByRole("dialog", { name: "下载链接" });
    expect(within(dialog).queryByText(/失效/)).not.toBeInTheDocument();
  });

  it("复制全部链接写入与文本框逐行一致的内容", async () => {
    renderDialog({ status: "ready", links: [LINK_A, LINK_B], failedCount: 2 });
    expect(screen.getByText("2 个文件未能生成链接：文件不存在或无权访问")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "复制全部链接" }));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith(`${LINK_A}\n${LINK_B}`));
    expect(await screen.findByText("已复制全部链接")).toBeInTheDocument();
  });

  it("全部失败时没有链接可复制", () => {
    renderDialog({ status: "ready", links: [], failedCount: 3 });
    expect(listBox().value).toBe("");
    expect(screen.getByRole("button", { name: "复制全部链接" })).toBeDisabled();
  });

  it("签发进行中显示进度并禁用复制", () => {
    renderDialog({ status: "issuing", count: 3 });
    expect(screen.getByText("正在生成 3 个链接…")).toBeInTheDocument();
    expect(listBox().value).toBe("");
    expect(screen.getByRole("button", { name: "复制全部链接" })).toBeDisabled();
  });

  it("点遮罩与按 ESC 都不关闭，只有右上角叉关闭", () => {
    const onClose = renderDialog({ status: "ready", links: [LINK_A], failedCount: 0 });
    const dialog = screen.getByRole("dialog", { name: "下载链接" });

    fireEvent(dialog, new Event("cancel", { cancelable: true }));
    fireEvent.keyDown(window, { key: "Escape" });
    fireEvent.click(dialog.querySelector(".modal-backdrop-button") as HTMLElement);
    expect(onClose).not.toHaveBeenCalled();
    expect(screen.getByRole("dialog", { name: "下载链接" })).toBe(dialog);

    fireEvent.click(within(dialog).getByRole("button", { name: "关闭下载链接" }));
    expect(onClose).toHaveBeenCalledTimes(1);
  });
});
