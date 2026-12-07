import { useEffect, useRef } from "react";
import type { ImageServiceView } from "../api";
import { Codicon } from "./Codicon";
import { useText } from "../language";

export const AUTO_WORKFLOW = "auto";
export const AUTO_HELP = "A named workflow wins. Otherwise references, photos, and lettering use Qwen Image. Anime without references uses Anima.";

export function imageModelLabel(images: ImageServiceView): string {
  if (images.service === "url") return "Image URL";
  if (images.service !== "comfyui") return images.model || images.provider || "OpenAI-compatible";
  if (images.model === AUTO_WORKFLOW) return "Auto";
  const preset = images.model ? images.presets?.find((p) => p.name === images.model) : images.presets?.[0];
  if (preset?.name === "anima") return "Anima";
  if (preset?.name === "qwen-image") return "Qwen Image";
  return preset?.title ?? (images.model || "No workflow");
}

export function ImageGenMenu({ images, right, saving, onChange, onConfigure, onClose }: {
  images: ImageServiceView | null;
  right: number;
  saving: boolean;
  onChange: (values: { paused?: boolean; model?: string }) => void;
  onConfigure: () => void;
  onClose: () => void;
}) {
  const t = useText();
  const box = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const away = (e: MouseEvent) => {
      if (e.target instanceof Element && !box.current?.contains(e.target) && !e.target.closest(".statusbar .image-gen")) onClose();
    };
    const escape = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      onClose();
      document.querySelector<HTMLButtonElement>(".statusbar .image-gen")?.focus();
    };
    document.addEventListener("mousedown", away);
    document.addEventListener("keydown", escape);
    return () => { document.removeEventListener("mousedown", away); document.removeEventListener("keydown", escape); };
  }, [onClose]);

  const rows = [{ name: AUTO_WORKFLOW, title: "Auto", use: AUTO_HELP }, ...(images?.presets ?? [])];
  const selected = images?.model || images?.presets?.[0]?.name;
  return (
    <div className="model-menu image-gen-menu" ref={box} role="menu" aria-label={t("Image Gen", "生图")}
      style={{ right: Math.max(8, Math.min(right, window.innerWidth - 328)) }}
      onKeyDown={(e) => {
        if (e.key !== "ArrowDown" && e.key !== "ArrowUp") return;
        e.preventDefault();
        const buttons = Array.from(box.current!.querySelectorAll<HTMLButtonElement>("button:not(:disabled)"));
        const index = buttons.indexOf(document.activeElement as HTMLButtonElement);
        const next = index < 0 ? (e.key === "ArrowDown" ? 0 : buttons.length - 1)
          : (index + (e.key === "ArrowDown" ? 1 : -1) + buttons.length) % buttons.length;
        buttons[next]?.focus();
      }}>
      {images?.configured && <>
        <button className="model-menu-item" role="menuitemcheckbox" aria-checked={!images.paused} autoFocus
          disabled={saving} onClick={() => onChange({ paused: !images.paused })}>
          <Codicon name={images.paused ? "debug-start" : "debug-pause"} />
          <span className="model-menu-name">{images.paused ? t("Resume image generation", "恢复生图") : t("Pause image generation", "暂停生图")}</span>
        </button>
        {images.service === "comfyui" && <>
          <div className="model-menu-separator" />
          <div className="model-menu-heading">{t("Workflow", "工作流")}</div>
          {rows.map((row) => (
            <button key={row.name} className="model-menu-item" role="menuitemradio" aria-checked={row.name === selected}
              title={row.use} disabled={saving} onClick={() => onChange({ model: row.name })}>
              <Codicon name={row.name === AUTO_WORKFLOW ? "wand" : "file-media"} />
              <span className="model-menu-name">{row.title}</span>
              {row.name === selected && <Codicon name="check" />}
            </button>
          ))}
        </>}
        <div className="model-menu-separator" />
      </>}
      <button className="model-menu-item" role="menuitem" autoFocus={!images?.configured} onClick={onConfigure}>
        <Codicon name="settings-gear" />
        <span className="model-menu-name">{t("Image settings…", "生图设置…")}</span>
      </button>
    </div>
  );
}
