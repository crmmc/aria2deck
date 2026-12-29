import type { ReactNode } from "react";
import { Navigate, Route, Routes, useLocation } from "react-router-dom";

import { useAuth } from "@/shared/auth/hooks";
import { AppLayout } from "@/app/layouts/AppLayout";
import { LoginPage } from "@/features/auth/LoginPage";
import { resolveLoginRedirect } from "@/features/auth/model";
import { TasksPage } from "@/features/tasks/TasksPage";
import { HistoryPage } from "@/features/history/HistoryPage";
import { FilesPage } from "@/features/files/FilesPage";
import { SharesPage } from "@/features/shares/SharesPage";
import { ProfilePage } from "@/features/profile/ProfilePage";
import { UsersPage } from "@/features/users/UsersPage";
import { SettingsPage } from "@/features/settings/SettingsPage";
import { MonitoringPage } from "@/features/monitoring/MonitoringPage";
import { StoragePage } from "@/features/storage/StoragePage";
import { DiskOrphanPage } from "@/features/storage/DiskOrphanPage";
import { PublicSharePage } from "@/features/public-share/PublicSharePage";

function RequireAuth({ children }: { children: ReactNode }) {
  const { user, loading, error } = useAuth();
  const location = useLocation();
  if (loading) {
    return (
      <div className="page-loading" role="status" aria-live="polite" aria-busy="true">
        <span className="page-loading-ring" aria-hidden="true" />
        <span className="page-loading-text">正在加载</span>
      </div>
    );
  }
  // 初始化的网络/服务器错误交给 AppLayout 的「连接失败 + 重试」分支，只有未认证才跳登录。
  // from 先做同源过滤，并保留站内 search/hash 定位参数。
  if (user === null && error === null) {
    const from = resolveLoginRedirect(location.pathname + location.search + location.hash);
    return <Navigate to="/login" replace state={{ from }} />;
  }
  return <>{children}</>;
}

function NotFoundPage() {
  return (
    <div className="empty-state">
      <h2>页面不存在</h2>
      <p>地址有误或页面已移除。</p>
    </div>
  );
}

export function AppRouter() {
  return (
    <Routes>
      <Route path="/login" element={<LoginPage />} />
      {/* 公开分享页：独立于认证布局，未登录可直接访问与刷新。 */}
      <Route path="/s/:code" element={<PublicSharePage />} />
      <Route
        path="/"
        element={
          <RequireAuth>
            <AppLayout />
          </RequireAuth>
        }
      >
        <Route index element={<Navigate to="/tasks" replace />} />
        <Route path="tasks" element={<TasksPage />} />
        <Route path="history" element={<HistoryPage />} />
        <Route path="files" element={<FilesPage />} />
        <Route path="shares" element={<SharesPage />} />
        <Route path="profile" element={<ProfilePage />} />
        <Route path="users" element={<UsersPage />} />
        <Route path="settings/:section?" element={<SettingsPage />} />
        <Route path="monitoring" element={<MonitoringPage />} />
        <Route path="storage" element={<StoragePage />} />
        <Route path="storage/orphans" element={<DiskOrphanPage />} />
        <Route path="*" element={<NotFoundPage />} />
      </Route>
    </Routes>
  );
}
