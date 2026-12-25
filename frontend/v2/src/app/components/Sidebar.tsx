"use client";

import { Link, useLocation } from "react-router-dom";
import { useState } from "react";
import { ModalOverlay } from "@/shared/components/ModalOverlay";
import { Icon } from "@/shared/components/Icon";
import { requestModalClose } from "@/shared/ui/modalClose";
import { useAuth } from "@/shared/auth/hooks";
import { useSiteTitle } from "@/shared/lib/siteTitle";
import type { UserResponse } from "@/shared/api/types";

type SidebarProps = {
  user: UserResponse | null;
  sidebarExpanded: boolean;
  setSidebarExpanded: (expanded: boolean) => void;
};

// Icons as components for reuse
const Aria2DeckLogo = () => (
  <svg
    className="aria2deck-logo-mark"
    width="32"
    height="32"
    viewBox="0 0 32 32"
    fill="none"
    aria-hidden="true"
  >
    <rect x="2" y="2" width="28" height="28" rx="9" fill="currentColor" />
    <path d="M16 7.5v10" stroke="white" strokeWidth="2.5" strokeLinecap="round" />
    <path d="m11.75 14.25 4.25 4.25 4.25-4.25" stroke="white" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round" />
    <path d="M10 22h12" stroke="white" strokeWidth="2.25" strokeLinecap="round" />
    <path d="M12.5 25h7" stroke="white" strokeWidth="2" strokeLinecap="round" opacity="0.65" />
  </svg>
);

const TasksIcon = () => (
  <svg
    width="20"
    height="20"
    viewBox="0 0 24 24"
    fill="none"
    stroke="currentColor"
    strokeWidth="2"
    strokeLinecap="round"
    strokeLinejoin="round"
  >
    <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4" />
    <polyline points="7 10 12 15 17 10" />
    <line x1="12" y1="15" x2="12" y2="3" />
  </svg>
);

const HistoryIcon = () => (
  <svg
    width="20"
    height="20"
    viewBox="0 0 24 24"
    fill="none"
    stroke="currentColor"
    strokeWidth="2"
    strokeLinecap="round"
    strokeLinejoin="round"
  >
    <circle cx="12" cy="12" r="10" />
    <polyline points="12 6 12 12 16 14" />
  </svg>
);

const FilesIcon = () => (
  <svg
    width="20"
    height="20"
    viewBox="0 0 24 24"
    fill="none"
    stroke="currentColor"
    strokeWidth="2"
    strokeLinecap="round"
    strokeLinejoin="round"
  >
    <path d="M14.5 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7.5L14.5 2z" />
    <polyline points="14 2 14 8 20 8" />
  </svg>
);

const ProfileIcon = () => (
  <svg
    width="20"
    height="20"
    viewBox="0 0 24 24"
    fill="none"
    stroke="currentColor"
    strokeWidth="2"
    strokeLinecap="round"
    strokeLinejoin="round"
  >
    <circle cx="12" cy="12" r="3" />
    <path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 0 1 0 2.83 2 2 0 0 1-2.83 0l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-2 2 2 2 0 0 1-2-2v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 0 1-2.83 0 2 2 0 0 1 0-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1-2-2 2 2 0 0 1 2-2h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 0 1 0-2.83 2 2 0 0 1 2.83 0l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 2-2 2 2 0 0 1 2 2v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 0 1 2.83 0 2 2 0 0 1 0 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 2 2 2 2 0 0 1-2 2h-.09a1.65 1.65 0 0 0-1.51 1z" />
  </svg>
);

const UsersIcon = () => (
  <svg
    width="20"
    height="20"
    viewBox="0 0 24 24"
    fill="none"
    stroke="currentColor"
    strokeWidth="2"
    strokeLinecap="round"
    strokeLinejoin="round"
  >
    <path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2" />
    <circle cx="9" cy="7" r="4" />
    <path d="M23 21v-2a4 4 0 0 0-3-3.87" />
    <path d="M16 3.13a4 4 0 0 1 0 7.75" />
  </svg>
);

const SettingsIcon = () => (
  <svg
    width="20"
    height="20"
    viewBox="0 0 24 24"
    fill="none"
    stroke="currentColor"
    strokeWidth="2"
    strokeLinecap="round"
    strokeLinejoin="round"
  >
    <rect x="2" y="3" width="20" height="14" rx="2" ry="2" />
    <line x1="8" y1="21" x2="16" y2="21" />
    <line x1="12" y1="17" x2="12" y2="21" />
    <path d="M6 8h.01" />
    <path d="M10 8h.01" />
    <path d="M14 8h8" />
  </svg>
);

const StorageIcon = () => (
  <svg
    width="20"
    height="20"
    viewBox="0 0 24 24"
    fill="none"
    stroke="currentColor"
    strokeWidth="2"
    strokeLinecap="round"
    strokeLinejoin="round"
  >
    <ellipse cx="12" cy="5" rx="9" ry="3" />
    <path d="M21 12c0 1.66-4 3-9 3s-9-1.34-9-3" />
    <path d="M3 5v14c0 1.66 4 3 9 3s9-1.34 9-3V5" />
  </svg>
);

const DiskOrphanIcon = () => (
  <svg
    width="20"
    height="20"
    viewBox="0 0 24 24"
    fill="none"
    stroke="currentColor"
    strokeWidth="2"
    strokeLinecap="round"
    strokeLinejoin="round"
  >
    <circle cx="11" cy="11" r="7" />
    <line x1="21" y1="21" x2="16.65" y2="16.65" />
    <line x1="8" y1="11" x2="14" y2="11" />
  </svg>
);

const ShareIcon = () => (
  <svg
    width="20"
    height="20"
    viewBox="0 0 24 24"
    fill="none"
    stroke="currentColor"
    strokeWidth="2"
    strokeLinecap="round"
    strokeLinejoin="round"
  >
    <circle cx="18" cy="5" r="3" />
    <circle cx="6" cy="12" r="3" />
    <circle cx="18" cy="19" r="3" />
    <line x1="8.59" y1="13.51" x2="15.42" y2="17.49" />
    <line x1="15.41" y1="6.51" x2="8.59" y2="10.49" />
  </svg>
);

const LogoutIcon = () => (
  <svg
    width="20"
    height="20"
    viewBox="0 0 24 24"
    fill="none"
    stroke="currentColor"
    strokeWidth="2"
    strokeLinecap="round"
    strokeLinejoin="round"
  >
    <path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4" />
    <polyline points="16 17 21 12 16 7" />
    <line x1="21" y1="12" x2="9" y2="12" />
  </svg>
);

const MoreIcon = () => (
  <svg
    width="20"
    height="20"
    viewBox="0 0 24 24"
    fill="none"
    stroke="currentColor"
    strokeWidth="2"
    strokeLinecap="round"
    strokeLinejoin="round"
  >
    <circle cx="12" cy="12" r="1" />
    <circle cx="12" cy="5" r="1" />
    <circle cx="12" cy="19" r="1" />
  </svg>
);

const bottomNavItems = [
  { name: "任务", href: "/tasks", icon: <TasksIcon /> },
  { name: "历史", href: "/history", icon: <HistoryIcon /> },
  { name: "文件", href: "/files", icon: <FilesIcon /> },
  { name: "分享", href: "/shares", icon: <ShareIcon /> },
];

export function Sidebar({ user, sidebarExpanded, setSidebarExpanded }: SidebarProps) {
  const location = useLocation();
  const { logout } = useAuth();
  const siteTitle = useSiteTitle();
  const [showMoreMenu, setShowMoreMenu] = useState(false);

  const pathname = location.pathname;

  const navItems = [
    { name: "任务", href: "/tasks", icon: <TasksIcon /> },
    { name: "任务历史", href: "/history", icon: <HistoryIcon /> },
    { name: "文件", href: "/files", icon: <FilesIcon /> },
    { name: "分享", href: "/shares", icon: <ShareIcon /> },
    { name: "设置", href: "/profile", icon: <ProfileIcon /> },
    ...(user?.is_admin
      ? [
        {
          name: "多用户管理",
          href: "/users",
          dividerBefore: true,
          icon: <UsersIcon />,
        },
        { name: "存储管理", href: "/storage", icon: <StorageIcon /> },
        { name: "未登记文件", href: "/storage/orphans", icon: <DiskOrphanIcon /> },
        { name: "系统监控", href: "/monitoring", icon: <Icon name="activity" /> },
        { name: "系统设置", href: "/settings", icon: <SettingsIcon /> },
      ]
      : []),
  ];

  // 取最长前缀命中项：/storage/orphans 属于「未登记文件」，不该连带点亮「存储管理」。
  const activeHref = navItems.reduce<string | null>((matched, item) => {
    if (!pathname) return matched;
    const hit = pathname === item.href || pathname.startsWith(item.href + "/");
    if (!hit) return matched;
    return matched === null || item.href.length > matched.length ? item.href : matched;
  }, null);

  const isActive = (href: string) => href === activeHref;

  return (
    <>
      {/* Mobile Bottom Nav - Hidden on Desktop via CSS */}
      <nav className="bottom-nav">
        {bottomNavItems.map((item) => (
          <Link
            key={item.href}
            to={item.href}
            className={`bottom-nav-item ${isActive(item.href) ? "active" : ""}`}
          >
            <span className="bottom-nav-icon">{item.icon}</span>
            <span className="bottom-nav-label">{item.name}</span>
          </Link>
        ))}
        <button type="button"
          className={`bottom-nav-item ${showMoreMenu ? "active" : ""}`}
          onClick={() => setShowMoreMenu(true)}
        >
          <span className="bottom-nav-icon">
            <MoreIcon />
          </span>
          <span className="bottom-nav-label">更多</span>
        </button>
      </nav>

      {/* More menu overlay */}
      {showMoreMenu && (
        <ModalOverlay
          onClose={() => setShowMoreMenu(false)}
          ariaLabel="更多导航"
          className="more-menu-overlay"
          contentClassName="more-menu"
        >
            <div className="more-menu-header">
              <h3 className="more-menu-title">更多</h3>
              <button type="button"
                className="more-menu-close"
                aria-label="关闭更多菜单"
                onClick={(event) => requestModalClose(event.currentTarget)}
              >
                ×
              </button>
            </div>

            <Link
              to="/profile"
              className="more-menu-item"
              onClick={(event) => requestModalClose(event.currentTarget)}
            >
              <span className="more-menu-icon">
                <ProfileIcon />
              </span>
              个人设置
            </Link>
            <div className="more-menu-divider" />

            {user?.is_admin && (
              <>
                <Link
                  to="/users"
                  className="more-menu-item"
                  onClick={(event) => requestModalClose(event.currentTarget)}
                >
                  <span className="more-menu-icon">
                    <UsersIcon />
                  </span>
                  多用户管理
                </Link>
                <Link
                  to="/storage"
                  className="more-menu-item"
                  onClick={(event) => requestModalClose(event.currentTarget)}
                >
                  <span className="more-menu-icon">
                    <StorageIcon />
                  </span>
                  存储管理
                </Link>
                <Link
                  to="/storage/orphans"
                  className="more-menu-item"
                  onClick={(event) => requestModalClose(event.currentTarget)}
                >
                  <span className="more-menu-icon">
                    <DiskOrphanIcon />
                  </span>
                  未登记文件
                </Link>
                <Link
                  to="/monitoring"
                  className="more-menu-item"
                  onClick={(event) => requestModalClose(event.currentTarget)}
                >
                  <span className="more-menu-icon">
                    <Icon name="activity" />
                  </span>
                  系统监控
                </Link>
                <Link
                  to="/settings"
                  className="more-menu-item"
                  onClick={(event) => requestModalClose(event.currentTarget)}
                >
                  <span className="more-menu-icon">
                    <SettingsIcon />
                  </span>
                  系统设置
                </Link>
                <div className="more-menu-divider" />
              </>
            )}

            <button type="button"
              className="more-menu-item danger"
              onClick={(event) => {
                requestModalClose(event.currentTarget);
                void logout();
              }}
            >
              <span className="more-menu-icon">
                <LogoutIcon />
              </span>
              退出登录
            </button>
        </ModalOverlay>
      )}

      {/* Desktop sidebar - Hidden on Mobile via CSS */}
      <aside
        aria-label="主导航"
        className={`sidebar ${sidebarExpanded ? "expanded" : ""}`}
        onMouseEnter={() => !sidebarExpanded && setSidebarExpanded(true)}
        onMouseLeave={() => sidebarExpanded && setSidebarExpanded(false)}
      >
        <div className="sidebar-header">
          <div className="sidebar-logo" role="img" aria-label="Aria2Deck">
            <Aria2DeckLogo />
          </div>
          {sidebarExpanded && <span className="sidebar-title">{siteTitle}</span>}
        </div>

        <nav className="sidebar-nav">
          {navItems.map((item) => (
            <div key={item.href}>
              {"dividerBefore" in item && item.dividerBefore && <div className="nav-divider" />}
              <Link
                to={item.href}
                aria-label={item.name}
                className={`nav-item ${isActive(item.href) ? "active" : ""}`}
              >
                <span className="nav-icon">{item.icon}</span>
                {sidebarExpanded && <span className="nav-text">{item.name}</span>}
              </Link>
            </div>
          ))}
        </nav>

        <div className="sidebar-footer">
          <button type="button" onClick={() => void logout()} className="nav-item logout-btn" aria-label="退出登录">
            <span className="nav-icon">
              <LogoutIcon />
            </span>
            {sidebarExpanded && <span className="nav-text">退出登录</span>}
          </button>
        </div>
      </aside>
    </>
  );
}
