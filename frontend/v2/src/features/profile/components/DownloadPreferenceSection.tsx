import { useCallback, useEffect, useRef, useState } from "react";

import { errorMessage } from "@/shared/api/client";
import type { DownloadPreferences } from "@/shared/api/types";
import { Icon } from "@/shared/components/Icon";
import { fetchDownloadPreferences, updateDownloadPreferences } from "@/features/tasks/api";

const OPTIONS: {
  key: keyof DownloadPreferences;
  label: string;
  description: string;
}[] = [
  {
    key: "auto_follow_bt",
    label: "自动跟随 BT 下载",
    description: "HTTP 下载得到种子后自动创建 BT 任务",
  },
  {
    key: "select_files_before_follow",
    label: "跟随前选择文件",
    description: "多文件种子先进入待选择任务",
  },
  {
    key: "keep_follow_source_torrent",
    label: "保留源种子",
    description: "自动跟随后仍将源种子保留在文件库",
  },
];

export function DownloadPreferenceSection() {
  const [preferences, setPreferences] = useState<DownloadPreferences | null>(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const mounted = useRef(true);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const value = await fetchDownloadPreferences();
      if (!mounted.current) return;
      setPreferences(value);
      setError(null);
    } catch (reason: unknown) {
      if (mounted.current) setError(errorMessage(reason, "加载下载偏好失败"));
    } finally {
      if (mounted.current) setLoading(false);
    }
  }, []);

  useEffect(() => {
    mounted.current = true;
    void load();
    return () => {
      mounted.current = false;
    };
  }, [load]);

  const update = async (key: keyof DownloadPreferences, value: boolean) => {
    if (preferences === null || saving) return;
    const previous = preferences;
    const next = { ...preferences, [key]: value };
    setPreferences(next);
    setSaving(true);
    setError(null);
    try {
      const saved = await updateDownloadPreferences(next);
      if (mounted.current) setPreferences(saved);
    } catch (reason) {
      if (!mounted.current) return;
      setPreferences(previous);
      setError(errorMessage(reason, "保存下载偏好失败"));
    } finally {
      if (mounted.current) setSaving(false);
    }
  };

  return (
    <section className="card" aria-labelledby="download-preferences-title">
      <h2 id="download-preferences-title">下载偏好</h2>
      {error && <div className="form-error" role="alert">{error}</div>}
      {preferences === null && error === null && <p className="muted">加载中...</p>}
      {preferences === null && error !== null && (
        <div className="profile-actions">
          <button type="button" className="button secondary btn-sm" onClick={() => void load()} disabled={loading}>
            <Icon name="refresh" className="icon-sm" />重试
          </button>
        </div>
      )}
      {preferences !== null && (
        <div>
          {OPTIONS.map((option) => {
            const checked = preferences[option.key];
            return (
              <label key={option.key} className="switch-row">
                <span className="switch-copy">
                  <strong>{option.label}</strong>
                  <p>{option.description}</p>
                </span>
                <span className="switch-control">
                  <button
                    type="button"
                    role="switch"
                    aria-checked={checked}
                    aria-label={option.label}
                    className={`toggle-switch ${checked ? "toggle-switch-on" : "toggle-switch-off"}`}
                    disabled={saving}
                    onClick={() => void update(option.key, !checked)}
                  >
                    <div className="toggle-knob" style={{ transform: checked ? "translateX(20px)" : "none" }} />
                  </button>
                </span>
              </label>
            );
          })}
        </div>
      )}
    </section>
  );
}
