import { fileTypeLabel } from "@/features/files/model";

describe("fileTypeLabel", () => {
  it.each([
    ["archive.zip", false, "zip"],
    ["movie.MKV", false, "mkv"],
    ["archive.tar.gz", false, "tar.gz"],
    ["backup.TAR.GZ", false, "tar.gz"],
    ["data.tar.bz2", false, "tar.bz2"],
    ["data.tar.xz", false, "tar.xz"],
    ["data.tar.zst", false, "tar.zst"],
    ["archive.v1.2.tar.gz", false, "tar.gz"],
    ["report.final.docx", false, "docx"],
    ["a.b.c", false, "c"],
    [".gitignore", false, "-"],
    ["LICENSE", false, "-"],
    ["readme", false, "-"],
    ["trailing.", false, "-"],
    ["Ubuntu_24.04.iso", false, "iso"],
    ["素材", true, "文件夹"],
    ["folder.zip", true, "文件夹"],
  ])("fileTypeLabel(%s, %s) = %s", (name, isDirectory, expected) => {
    expect(fileTypeLabel(name, isDirectory)).toBe(expected);
  });
});
