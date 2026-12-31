import { useState } from "react";

import { Icon } from "@/shared/components/Icon";
import { formatBytes } from "@/shared/lib/format";
import type { TorrentTreeNode } from "../model";

type TorrentFileTreeProps = {
  nodes: TorrentTreeNode[];
  selectedIndexes: Set<number>;
  searchQuery: string;
  readonly?: boolean;
  onToggleFile?: (index: number) => void;
  onToggleDirectory?: (indexes: number[]) => void;
  onToggleAll?: (indexes: number[]) => void;
};

function collectIndexes(node: TorrentTreeNode): number[] {
  if (node.type === "file") return node.index === undefined ? [] : [node.index];
  return node.children.flatMap(collectIndexes);
}

function collectDirectoryPaths(node: TorrentTreeNode): string[] {
  if (node.type === "file") return [];
  const path = node.path.join("/");
  return [path, ...node.children.flatMap(collectDirectoryPaths)];
}

function hasVisibleExpandedDirectory(nodes: TorrentTreeNode[], collapsedPaths: Set<string>): boolean {
  return nodes.some((node) => {
    if (node.type === "file") return false;
    return !collapsedPaths.has(node.path.join("/"));
  });
}

function nodeMatches(node: TorrentTreeNode, query: string): boolean {
  if (!query) return true;
  if (node.name.toLowerCase().includes(query)) return true;
  return node.type === "directory" && node.children.some((child) => nodeMatches(child, query));
}

function nodeHasSelectedLeaf(node: TorrentTreeNode, selectedIndexes: Set<number>): boolean {
  if (node.type === "file") return node.index !== undefined && selectedIndexes.has(node.index);
  return node.children.some((child) => nodeHasSelectedLeaf(child, selectedIndexes));
}

function directoryState(
  indexes: number[],
  selectedIndexes: Set<number>,
): "checked" | "partial" | "empty" {
  const selectedCount = indexes.filter((index) => selectedIndexes.has(index)).length;
  if (selectedCount === 0) return "empty";
  if (selectedCount === indexes.length) return "checked";
  return "partial";
}

function CheckMark({ state }: { state: "checked" | "partial" | "empty" }) {
  return (
    <span className={`torrent-check torrent-check-${state}`} aria-hidden="true">
      {state === "checked" ? "✓" : state === "partial" ? <span className="torrent-check-dash" /> : null}
    </span>
  );
}

function TreeNode({
  node,
  depth,
  selectedIndexes,
  query,
  readonly,
  collapsedPaths,
  onToggleCollapsed,
  onToggleFile,
  onToggleDirectory,
}: {
  node: TorrentTreeNode;
  depth: number;
  selectedIndexes: Set<number>;
  query: string;
  readonly: boolean;
  collapsedPaths: Set<string>;
  onToggleCollapsed: (path: string) => void;
  onToggleFile?: (index: number) => void;
  onToggleDirectory?: (indexes: number[]) => void;
}) {
  if (readonly && !nodeHasSelectedLeaf(node, selectedIndexes)) return null;
  if (!nodeMatches(node, query)) return null;

  if (node.type === "file") {
    const checked = node.index !== undefined && selectedIndexes.has(node.index);
    if (readonly && !checked) return null;
    return (
      <div className="torrent-tree-row" style={{ paddingLeft: 12 + depth * 24 }}>
        <span className="torrent-tree-toggle torrent-tree-toggle-placeholder" aria-hidden="true" />
        {readonly ? (
          <span className="torrent-check torrent-check-checked" aria-hidden="true">
            ✓
          </span>
        ) : (
          <button
            type="button"
            className="torrent-check-button"
            role="checkbox"
            aria-checked={checked}
            aria-label={node.name}
            onClick={() => node.index !== undefined && onToggleFile?.(node.index)}
          >
            <CheckMark state={checked ? "checked" : "empty"} />
          </button>
        )}
        <span className="torrent-tree-name" title={node.name}>{node.name}</span>
        <span className="torrent-tree-size">{formatBytes(node.size)}</span>
      </div>
    );
  }

  const indexes = collectIndexes(node);
  const state = directoryState(indexes, selectedIndexes);
  const pathKey = node.path.join("/");
  const expanded = !collapsedPaths.has(pathKey);
  return (
    <>
      <div
        className="torrent-tree-row torrent-tree-row-folder"
        style={{ paddingLeft: 12 + depth * 24 }}
      >
        <button
          type="button"
          className="torrent-tree-toggle"
          aria-label={`${expanded ? "折叠" : "展开"} ${node.name}`}
          aria-expanded={expanded}
          onClick={() => onToggleCollapsed(pathKey)}
        >
          {expanded ? "−" : "+"}
        </button>
        {readonly ? (
          <span className="torrent-check torrent-check-checked" aria-hidden="true">
            ✓
          </span>
        ) : (
          <button
            type="button"
            className="torrent-check-button"
            role="checkbox"
            aria-checked={state === "partial" ? "mixed" : state === "checked"}
            aria-label={node.name}
            onClick={() => onToggleDirectory?.(indexes)}
          >
            <CheckMark state={state} />
          </button>
        )}
        <span className="torrent-tree-name" title={node.name}>{node.name}</span>
        <span className="torrent-tree-size">{formatBytes(node.size)}</span>
      </div>
      {expanded && node.children.map((child) => (
        <TreeNode
          key={child.path.join("/")}
          node={child}
          depth={depth + 1}
          selectedIndexes={selectedIndexes}
          query={query}
          readonly={readonly}
          collapsedPaths={collapsedPaths}
          onToggleCollapsed={onToggleCollapsed}
          onToggleFile={onToggleFile}
          onToggleDirectory={onToggleDirectory}
        />
      ))}
    </>
  );
}

export function TorrentFileTree({
  nodes,
  selectedIndexes,
  searchQuery,
  readonly = false,
  onToggleFile,
  onToggleDirectory,
  onToggleAll,
}: TorrentFileTreeProps) {
  const query = searchQuery.trim().toLowerCase();
  const [collapsedPaths, setCollapsedPaths] = useState<Set<string>>(() => new Set());
  const allIndexes = nodes.flatMap(collectIndexes);
  const allState = directoryState(allIndexes, selectedIndexes);
  const directoryPaths = nodes.flatMap(collectDirectoryPaths);
  const allCollapsed = directoryPaths.length > 0 && !hasVisibleExpandedDirectory(nodes, collapsedPaths);
  const hasVisibleNodes = nodes.some(
    (node) => nodeMatches(node, query) && (!readonly || nodeHasSelectedLeaf(node, selectedIndexes)),
  );
  const toggleCollapsed = (path: string) => {
    setCollapsedPaths((previous) => {
      const next = new Set(previous);
      if (next.has(path)) next.delete(path);
      else next.add(path);
      return next;
    });
  };
  const toggleAllFolders = () => setCollapsedPaths(allCollapsed ? new Set() : new Set(directoryPaths));
  const folderToggleLabel = allCollapsed ? "全部展开" : "全部折叠";
  const toggleAllDescription = allState === "checked" ? "取消全选" : "全选";
  const toggleAllHint = allState === "checked" ? "已选择全部文件，点击取消" : "未选择全部文件，点击全选";

  return (
    <div className="torrent-tree-frame">
      <div className="torrent-tree-head">
        <button
          type="button"
          className="torrent-tree-collapse-all"
          aria-label={folderToggleLabel}
          title={folderToggleLabel}
          onClick={toggleAllFolders}
          disabled={directoryPaths.length === 0}
        >
          <Icon name={allCollapsed ? "expand-all" : "collapse-all"} className="icon-sm" />
        </button>
        {readonly ? (
          <span className="torrent-check-slot">
            <CheckMark state={allState} />
          </span>
        ) : (
          <button
            type="button"
            className="torrent-check-button"
            role="checkbox"
            aria-checked={allState === "partial" ? "mixed" : allState === "checked"}
            aria-label={toggleAllDescription}
            title={toggleAllHint}
            onClick={() => onToggleAll?.(allIndexes)}
            disabled={allIndexes.length === 0}
          >
            <CheckMark state={allState} />
          </button>
        )}
        <span>文件</span>
        <span>大小</span>
      </div>
      <div className="torrent-tree-scroll">
        {hasVisibleNodes ? (
          nodes.map((node) => (
            <TreeNode
              key={node.path.join("/")}
              node={node}
              depth={0}
              selectedIndexes={selectedIndexes}
              query={query}
              readonly={readonly}
              collapsedPaths={collapsedPaths}
              onToggleCollapsed={toggleCollapsed}
              onToggleFile={onToggleFile}
              onToggleDirectory={onToggleDirectory}
            />
          ))
        ) : (
          <div className="torrent-tree-empty">没有匹配文件</div>
        )}
      </div>
    </div>
  );
}
