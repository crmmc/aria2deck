import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import { useNavigate } from "react-router-dom";

import { useAuth } from "@/shared/auth/hooks";
import { useToast } from "@/shared/components/toast-context";
import { PageHeader } from "@/shared/components/PageHeader";
import { errorMessage } from "@/shared/api/client";
import { requestModalClose } from "@/shared/ui/modalClose";
import type { UserResponse } from "@/shared/api/types";

import {
  createUser,
  deleteUser,
  fetchUsersAll,
  formatQuotaForForm,
  parseQuotaBytes,
  resetUserPassword,
  updateUser,
  updateUserStatus,
} from "./api";
import { toUserViews, type UserView } from "./model";
import { CreateUserForm } from "./components/CreateUserForm";
import { UsersTable } from "./components/UsersTable";
import { EditUserDialog, type EditingUser } from "./components/EditUserDialog";
import { DeleteUserDialog } from "./components/DeleteUserDialog";
import { AccountStatusDialog } from "./components/AccountStatusDialog";
import { ResetPasswordDialog } from "./components/ResetPasswordDialog";

const DEFAULT_QUOTA_VALUE = "10";
const DEFAULT_QUOTA_UNIT = "GB";

/** 归档参考 用户管理页原文迁移（react-router 版）：状态域、表单流程和弹窗与 归档参考 一致。 */
export function UsersPage() {
  const navigate = useNavigate();
  const { user: currentUser, logout } = useAuth();
  const { showToast } = useToast();
  const [users, setUsers] = useState<UserResponse[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);

  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [isAdmin, setIsAdmin] = useState(false);
  const [quotaValue, setQuotaValue] = useState(DEFAULT_QUOTA_VALUE);
  const [quotaUnit, setQuotaUnit] = useState(DEFAULT_QUOTA_UNIT);
  const [error, setError] = useState<string | null>(null);
  const [creating, setCreating] = useState(false);
  const createBusyRef = useRef(false);

  const [editingUser, setEditingUser] = useState<EditingUser | null>(null);
  const [editError, setEditError] = useState<string | null>(null);
  const [editBusy, setEditBusy] = useState(false);
  const editBusyRef = useRef(false);

  const [deletingUser, setDeletingUser] = useState<UserView | null>(null);
  const [deleting, setDeleting] = useState(false);

  const [statusTarget, setStatusTarget] = useState<{
    user: UserView;
    next: "active" | "frozen";
  } | null>(null);
  const [statusBusy, setStatusBusy] = useState(false);
  const [statusError, setStatusError] = useState<string | null>(null);

  const [resetTarget, setResetTarget] = useState<UserView | null>(null);
  const [resetBusy, setResetBusy] = useState(false);
  const [resetError, setResetError] = useState<string | null>(null);
  const [temporaryPassword, setTemporaryPassword] = useState<string | null>(null);

  const mountedRef = useRef(true);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  // 全站占比的分母是全部用户 used 之和，任何增删改后都按全量重算（C17，归档参考 list_users 同口径）。
  const userViews = useMemo(() => toUserViews(users), [users]);

  const authReady = currentUser !== null;
  const isAdminUser = currentUser?.is_admin === true;

  // G4.7：加载替代或卸载时中止剩余分页；被中止的旧请求静默返回。
  const usersAbortRef = useRef<AbortController | null>(null);
  const loadUsers = useCallback(async () => {
    usersAbortRef.current?.abort();
    const controller = new AbortController();
    usersAbortRef.current = controller;
    try {
      // C21：归档参考 无分页界面，数据层顺序聚合全部 V2 页。
      setUsers(await fetchUsersAll(controller.signal));
    } catch (caught) {
      if (controller.signal.aborted) return;
      setLoadError(errorMessage(caught, "加载用户列表失败"));
    } finally {
      if (!controller.signal.aborted) setLoading(false);
    }
  }, []);

  useEffect(() => () => {
    usersAbortRef.current?.abort();
  }, []);

  useEffect(() => {
    if (isAdminUser) {
      void loadUsers();
      return;
    }
    if (!authReady) return;
    // 归档参考 page.tsx:47-52：非管理员回任务页，且绝不请求用户列表。
    setLoading(false);
    navigate("/tasks", { replace: true });
  }, [authReady, isAdminUser, loadUsers, navigate]);

  async function handleCreateUser(e: FormEvent) {
    e.preventDefault();
    // 在途守卫：首个请求未返回前，双击与连续 submit 都在入口同步拦住（F9）。
    if (createBusyRef.current) return;
    createBusyRef.current = true;
    setCreating(true);
    setError(null);
    try {
      if (username.trim() === "" || password === "") {
        setError("请填写用户名和密码");
        return;
      }
      const quotaBytes = parseQuotaBytes(quotaValue, quotaUnit);
      if (quotaBytes === null) {
        setError("配额必须为正数");
        return;
      }
      // 归档参考 后端创建用户一律标记初始密码，V2 默认 false，必须显式传 true（见 api.createUser）。
      const created = await createUser({ username, password, isAdmin, quotaBytes });
      if (!mountedRef.current) return;
      setUsers((prev) => [...prev, created]);
      setUsername("");
      setPassword("");
      setIsAdmin(false);
      setQuotaValue(DEFAULT_QUOTA_VALUE);
      setQuotaUnit(DEFAULT_QUOTA_UNIT);
      showToast("用户已创建", "success");
    } catch (caught) {
      if (!mountedRef.current) return;
      setError(errorMessage(caught, "创建用户失败"));
    } finally {
      createBusyRef.current = false;
      if (mountedRef.current) setCreating(false);
    }
  }

  function openEditModal(user: UserView) {
    const { quotaValue } = formatQuotaForForm(user.quota_bytes);
    setEditingUser({
      id: user.id,
      originalUsername: user.username,
      username: user.username,
      password: "",
      is_admin: user.is_admin,
      originalQuotaValue: quotaValue,
      quotaValue,
      used_bytes: user.used_bytes,
      reserved_bytes: user.reserved_bytes,
      available_bytes: user.available_bytes,
    });
    setEditError(null);
  }

  async function handleUpdateUser(e: FormEvent, target: EditingUser) {
    e.preventDefault();
    // 在途守卫：保存请求未返回前，重复 submit 在入口同步拦住（F9）。
    if (editBusyRef.current) return;
    editBusyRef.current = true;
    setEditBusy(true);
    const form = e.currentTarget;
    setEditError(null);

    try {
      const originalUser = users.find((u) => u.id === target.id);
      if (!originalUser) {
        setEditError("用户不存在或已被删除");
        return;
      }

      if (target.username.trim() === "") {
        setEditError("请输入用户名");
        return;
      }

      const quotaEdited = target.quotaValue !== target.originalQuotaValue;
      const newQuotaBytes = quotaEdited ? parseQuotaBytes(target.quotaValue, "GB") : null;
      if (quotaEdited && newQuotaBytes === null) {
        setEditError("配额必须为正数");
        return;
      }

      const usernameChanged = target.username !== originalUser.username;
      const passwordChanged = target.password !== "";
      // C07：V2 要求「改用户名必须同时提供新密码」。按 V2 原文就地提示，不发注定被拒的请求。
      if (usernameChanged && !passwordChanged) {
        setEditError("修改用户名时必须同时提供新密码");
        return;
      }

      const changes: { username?: string; is_admin?: boolean; quota_bytes?: number } = {};
      if (usernameChanged) changes.username = target.username;
      if (target.is_admin !== originalUser.is_admin) changes.is_admin = target.is_admin;
      if (newQuotaBytes !== null && newQuotaBytes !== originalUser.quota_bytes) {
        changes.quota_bytes = newQuotaBytes;
      }

      if (Object.keys(changes).length === 0 && !passwordChanged) {
        requestModalClose(form);
        return;
      }

      const updated = await updateUser(target.id, {
        username: target.username,
        changes,
        password: passwordChanged ? target.password : null,
        // 归档参考规则（user_service.py:317）：改他人密码标记初始密码，改自己密码不标记。
        markInitialPassword: target.id !== currentUser?.id,
      });
      if (!mountedRef.current) return;
      setUsers((prev) => prev.map((u) => (u.id === updated.id ? updated : u)));
      requestModalClose(form);
      if (passwordChanged && updated.id === currentUser?.id) {
        // 后端改自己密码会撤销当前会话：明确提示并退出，不做无缝续签。
        showToast("密码已修改，请重新登录", "success");
        void logout();
        return;
      }
      showToast("用户信息已更新", "success");
    } catch (caught) {
      if (!mountedRef.current) return;
      setEditError(errorMessage(caught, "更新用户失败"));
    } finally {
      editBusyRef.current = false;
      if (mountedRef.current) setEditBusy(false);
    }
  }

  function openStatusDialog(user: UserView, next: "active" | "frozen") {
    setStatusError(null);
    setStatusTarget({ user, next });
  }

  function closeStatusDialog() {
    setStatusTarget(null);
    setStatusError(null);
  }

  async function handleStatusChange(target: UserView, next: "active" | "frozen", trigger: Element) {
    setStatusBusy(true);
    setStatusError(null);
    try {
      const updated = await updateUserStatus(target.id, next);
      setUsers((prev) => prev.map((item) => (item.id === updated.id ? updated : item)));
      requestModalClose(trigger);
      showToast(next === "frozen" ? "账号已冻结" : "账号已解冻", "success");
    } catch (caught) {
      setStatusError(errorMessage(caught, next === "frozen" ? "冻结账号失败" : "解冻账号失败"));
    } finally {
      setStatusBusy(false);
    }
  }

  function openResetDialog(user: UserView) {
    setResetError(null);
    setTemporaryPassword(null);
    setResetTarget(user);
  }

  function closeResetDialog() {
    // 明文只留在组件内存：关闭即丢弃，重新打开只能再重置一次。
    setResetTarget(null);
    setResetError(null);
    setTemporaryPassword(null);
  }

  async function handleResetPassword(target: UserView) {
    setResetBusy(true);
    setResetError(null);
    try {
      const result = await resetUserPassword(target.id);
      setUsers((prev) =>
        prev.map((item) => (item.id === result.user.id ? result.user : item)),
      );
      setTemporaryPassword(result.temporary_password);
    } catch (caught) {
      setResetError(errorMessage(caught, "重置密码失败"));
    } finally {
      setResetBusy(false);
    }
  }

  async function handleDeleteUser(target: UserView, trigger: Element) {
    setDeleting(true);
    try {
      await deleteUser(target.id);
      setUsers((prev) => prev.filter((u) => u.id !== target.id));
      requestModalClose(trigger);
      // C15：V2 删除是 202 异步受理，提示只宣称受理，不宣称物理删除已完成。
      showToast("删除已受理，后台清理进行中", "success");
    } catch (caught) {
      showToast(errorMessage(caught, "删除用户失败"), "error");
    } finally {
      setDeleting(false);
    }
  }

  if (!isAdminUser) return null;
  if (loading) return null;
  if (loadError) return (
    <div className="glass-frame">
      <div className="card text-danger">{loadError}</div>
    </div>
  );

  return (
    <>
      <div className="glass-frame">
        <PageHeader title="用户管理" description="管理账号、角色与存储配额" />

        <CreateUserForm
          username={username}
          password={password}
          isAdmin={isAdmin}
          quotaValue={quotaValue}
          quotaUnit={quotaUnit}
          error={error}
          creating={creating}
          onUsernameChange={setUsername}
          onPasswordChange={setPassword}
          onAdminChange={setIsAdmin}
          onQuotaValueChange={setQuotaValue}
          onQuotaUnitChange={setQuotaUnit}
          onSubmit={handleCreateUser}
        />

        <UsersTable
          users={userViews}
          currentUserId={currentUser.id}
          onEdit={openEditModal}
          onFreeze={(user) => openStatusDialog(user, "frozen")}
          onUnfreeze={(user) => openStatusDialog(user, "active")}
          onResetPassword={openResetDialog}
          onDelete={setDeletingUser}
        />
      </div>

      {editingUser && (
        <EditUserDialog
          editingUser={editingUser}
          currentUserId={currentUser.id}
          editError={editError}
          busy={editBusy}
          onFieldChange={(updates) => setEditingUser({ ...editingUser, ...updates })}
          onSubmit={(event) => void handleUpdateUser(event, editingUser)}
          onClose={() => setEditingUser(null)}
        />
      )}

      {statusTarget && (
        <AccountStatusDialog
          user={statusTarget.user}
          next={statusTarget.next}
          busy={statusBusy}
          error={statusError}
          onConfirm={(trigger) =>
            void handleStatusChange(statusTarget.user, statusTarget.next, trigger)
          }
          onClose={closeStatusDialog}
        />
      )}

      {resetTarget && (
        <ResetPasswordDialog
          user={resetTarget}
          busy={resetBusy}
          error={resetError}
          temporaryPassword={temporaryPassword}
          onConfirm={() => void handleResetPassword(resetTarget)}
          onClose={closeResetDialog}
        />
      )}

      {deletingUser && (
        <DeleteUserDialog
          user={deletingUser}
          deleting={deleting}
          onConfirm={(trigger) => void handleDeleteUser(deletingUser, trigger)}
          onClose={() => setDeletingUser(null)}
        />
      )}
    </>
  );
}
