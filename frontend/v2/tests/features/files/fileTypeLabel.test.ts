import { fileTypeLabel, sortBrowseItems, type BrowseItemView } from "@/features/files/model";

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

describe("sortBrowseItems 类型排序", () => {
  it("目录项按类型排序且文件夹在前，同类型回退名称", () => {
    const items: BrowseItemView[] = [
      { name: "b.zip", size: 1, isDirectory: false },
      { name: "a.zip", size: 2, isDirectory: false },
      { name: "c.mp4", size: 3, isDirectory: false },
      { name: "子目录", size: 0, isDirectory: true },
    ];
    expect(sortBrowseItems(items, "type", "asc").map((item) => item.name)).toEqual([
      "子目录",
      "c.mp4",
      "a.zip",
      "b.zip",
    ]);
    expect(sortBrowseItems(items, "type", "desc").map((item) => item.name)).toEqual([
      "子目录",
      "b.zip",
      "a.zip",
      "c.mp4",
    ]);
  });
});
