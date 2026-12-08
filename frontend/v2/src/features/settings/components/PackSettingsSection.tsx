import { SegmentedControl } from "@/shared/components/SegmentedControl";

import type { SettingsForm, SettingsFormSetter } from "../settingsForm";
import { NumberSettingField } from "./NumberSettingField";

const PACK_FORMAT_OPTIONS = [
  { value: "zip", label: "ZIP · Deflate64", count: null },
  { value: "tar.zst", label: "TAR · Zstandard", count: null },
] as const;

type PackSettingsSectionProps = {
  form: Pick<SettingsForm, "packFormat" | "packCompressionLevel" | "packCompressionThreads">;
  onFieldChange: SettingsFormSetter;
};

export function PackSettingsSection({ form, onFieldChange }: PackSettingsSectionProps) {
  const levelMax = form.packFormat === "zip" ? 9 : 22;
  return (
    <section id="settings-pack" tabIndex={-1} className="admin-settings-section" aria-label="打包设置">
      <div className="settings-section-head">
        <h2>打包设置</h2>
        <p>这里的设置对之后创建的打包任务生效。</p>
      </div>
      <div className="field admin-settings-format-field">
        <span className="field-label">打包格式</span>
        <div className="pack-format-options">
          <SegmentedControl
            ariaLabel="打包格式"
            mode="radio"
            options={PACK_FORMAT_OPTIONS}
            value={form.packFormat}
            onChange={(value) => onFieldChange("packFormat", value)}
          />
        </div>
      </div>
      <NumberSettingField
        id="settings-pack-compression-level"
        label="压缩等级"
        description={
          form.packFormat === "zip"
            ? "范围 0 到 9，0 表示仅打包不压缩，9 为最高压缩率。"
            : "范围 0 到 22，0 按 1 级处理，22 为最高压缩率。"
        }
        value={form.packCompressionLevel}
        min={0}
        max={22}
        rangeMax={levelMax}
        onChange={(value) => onFieldChange("packCompressionLevel", value)}
      />
      <NumberSettingField
        id="settings-pack-compression-threads"
        label="压缩线程数"
        description="仅对 tar.zst 生效。正数为线程数，0 与负数表示本机逻辑核数加该值，最少 1 个线程；范围 -1024 到 256。"
        value={form.packCompressionThreads}
        min={-1024}
        max={256}
        onChange={(value) => onFieldChange("packCompressionThreads", value)}
      />
    </section>
  );
}
