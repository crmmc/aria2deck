import { absoluteUrl, downloadLinksUrl, publicShareDownloadUrl } from "@/shared/api/urls";

describe("urls", () => {
  it("builds the download-links issue endpoint", () => {
    expect(downloadLinksUrl()).toBe("/api/v2/files/download-links");
  });

  it("absolutizes the relative link returned by the backend with the page origin", () => {
    expect(absoluteUrl("/api/v2/dl/tok/%E6%8A%A5%E5%91%8A.pdf")).toBe(
      `${window.location.origin}/api/v2/dl/tok/%E6%8A%A5%E5%91%8A.pdf`,
    );
  });

  it("builds public share download URL with encoding", () => {
    expect(publicShareDownloadUrl("ab/cd")).toBe("/api/s/ab%2Fcd/download");
  });
});
