import { useEffect, useRef, useState } from "react";

import { errorMessage } from "@/shared/api/client";
import type { DownloadPreferences } from "@/shared/api/types";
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
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const mounted = useRef(true);

  useEffect(() => {
    mounted.current = true;
    void fetchDownloadPreferences()
      .then((value) => {
        if (mounted.current) setPreferences(value);
      })
      .catch((reason: unknown) => {
        if (mounted.current) setError(errorMessage(reason, "加载下载偏好失败"));
      });
    return () => {
      mounted.current = false;
    };
  }, []);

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
      {preferences === null ? (
        <p className="muted">加载中...</p>
      ) : (
        <div className="settings-options">
          {OPTIONS.map((option) => (
            <label key={option.key} className="settings-option">
              <span>
                <strong>{option.label}</strong>
                <small className="muted">{option.description}</small>
              </span>
              <input
                type="checkbox"
                aria-label={option.label}
                checked={preferences[option.key]}
                disabled={saving}
                onChange={(event) => void update(option.key, event.target.checked)}
              />
            </label>
          ))}
        </div>
      )}
    </section>
  );
}
