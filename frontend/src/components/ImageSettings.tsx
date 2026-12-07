import { useText } from "../language";
import { useEffect, useState } from "react";
import { api, type ImageServiceView } from "../api";
import { AUTO_HELP, AUTO_WORKFLOW } from "./ImageGenMenu";

const SERVICE_HELP: Record<string, string> = {
  off: "Familiar cannot make pictures and says so; charts still work.",
  openai: "Any OpenAI-compatible POST /images/generations: OpenAI (https://api.openai.com/v1, model gpt-image-1 "
    + "or dall-e-3), Gemini's compatible endpoint, or a local server that offers it.",
  comfyui: "Your own ComfyUI (start it with --listen on an address this computer reaches). Familiar runs the preset "
    + "workflows in the folder below; it asks before the first picture of each task, since the GPU is that machine's.",
  url: "An address that answers a GET with the picture itself; {prompt} is replaced by the prompt, {width} and "
    + "{height} by the size. Mind that a free public service may show what you ask for to others.",
};

/** Settings > Images: the service GenerateImage asks; the key goes to secrets.env. */
export function ImageSettings({ onSaved }: { onSaved: (view: ImageServiceView) => void }) {
  const t = useText();
  const [view, setView] = useState<ImageServiceView | null>(null);
  const [form, setForm] = useState({ service: "off", base_url: "", provider: "", api_key_env: "", api_key: "",
    model: "", size: "", url: "", paused: false });
  const [status, setStatus] = useState<{ tone: string; text: string } | null>(null);
  const [picture, setPicture] = useState<string | null>(null);

  const load = (v: ImageServiceView) => {
    setView(v);
    setForm({ service: v.service, base_url: v.base_url, provider: v.provider, api_key_env: v.api_key_env, api_key: "",
      model: v.model, size: v.size, url: v.url, paused: v.paused });
  };
  useEffect(() => { api.images(true).then(load).catch(() => setView(null)); }, []);
  useEffect(() => () => { if (picture) URL.revokeObjectURL(picture); }, [picture]);
  if (!view) return null;

  const save = async () => {
    setStatus(null);
    try {
      const saved = await api.putImages({ ...form, api_key: form.api_key.trim() || undefined });
      load(saved);
      onSaved(saved);
      setStatus({ tone: "tone-ok", text: "saved; Familiar uses it from its next picture" });
    } catch (e: any) {
      setStatus({ tone: "tone-error", text: String(e.message ?? e) });
    }
  };
  const check = async () => {
    setStatus({ tone: "", text: "asking the machine…" });
    try {
      const v = await api.images(true);
      setView(v);
      setStatus(v.unreachable ? { tone: "tone-error", text: v.unreachable }
        : { tone: "tone-ok", text: `ComfyUI answers; ${v.presets?.length ?? 0} preset(s)` });
    } catch (e: any) {
      setStatus({ tone: "tone-error", text: String(e.message ?? e) });
    }
  };
  const test = async () => {
    setStatus({ tone: "", text: "making a picture… (a minute is normal)" });
    setPicture(null);
    try {
      setPicture(await api.tryImage("a small red fox sitting in snow, watercolour"));
      setStatus({ tone: "tone-ok", text: "works" });
    } catch (e: any) {
      setStatus({ tone: "tone-error", text: String(e.message ?? e) });
    }
  };
  const set = (key: Exclude<keyof typeof form, "paused">) => (e: { target: { value: string } }) => setForm({ ...form, [key]: e.target.value });

  return (
    <>
      <div className="section-title">{t("Images", "图像")}</div>
      <div className="form-grid">
        <label>{t("image service", "生图服务")}
          <select value={form.service} onChange={set("service")}>
            <option value="off">{t("off (no image service)", "关闭生图服务")}</option>
            <option value="openai">{t("OpenAI-compatible service", "OpenAI 兼容服务")}</option>
            <option value="url">{t("an image address", "图像接口地址")}</option>
            <option value="comfyui">{t("my ComfyUI (preset workflows)", "我的 ComfyUI（预设工作流）")}</option>
          </select>
        </label>
        {form.service === "comfyui" && <>
          <label>{t("address", "地址")}<input value={form.base_url} placeholder="http://192.168.1.20:8188" onChange={set("base_url")} /></label>
          <label title={AUTO_HELP}>{t("workflow", "工作流")}
            <select value={form.model} onChange={set("model")}>
              <option value="">{t("(the first one)", "（第一个）")}</option>
              <option value={AUTO_WORKFLOW}>{t("Auto", "自动")}</option>
              {form.model && form.model !== AUTO_WORKFLOW && !view.presets?.some((p) => p.name === form.model) && (
                <option value={form.model}>{form.model}{t(" (unavailable)", " （不可用）")}</option>
              )}
              {(view.presets ?? []).map((p) => <option key={p.name} value={p.name}>{p.title}</option>)}
            </select>
          </label>
          <div className="dim small wide">
            {view.service === "comfyui" && view.unreachable ? <span className="tone-error">{view.unreachable}</span>
              : view.service === "comfyui" ? "ComfyUI answers." : ""}
            {" "}{t("Presets in ", "预设所在目录 ")}{view.presets_folder ?? "data/comfyui"}: {(view.presets ?? []).map((p) => `${p.title} (${p.qualities.join(" / ")}${p.references.length ? `; references: ${p.references.join(", ")}` : ""})`).join(" · ") || "none yet"}
            {(view.preset_problems ?? []).map((problem) => <div key={problem} className="tone-error">{problem}</div>)}
          </div>
        </>}
        {form.service === "openai" && <>
          <label title={t("Use the address and key of a provider you already set up under Models, or give them here", "可复用「模型」中服务商的地址和密钥，也可在此填写")}>{t("provider", "服务商")}
            <select value={form.provider} onChange={set("provider")}>
              <option value="">{t("(an address of its own)", "（单独填写地址）")}</option>
              {view.providers.map((p) => <option key={p} value={p}>{p}</option>)}
            </select>
          </label>
          {!form.provider && (
            <label>{t("address", "地址")}<input value={form.base_url} placeholder="https://api.openai.com/v1" onChange={set("base_url")} /></label>
          )}
          <label>{t("model", "模型")}<input value={form.model} placeholder="gpt-image-1" onChange={set("model")} /></label>
          {!form.provider && <>
            <label>{t("key stored as", "密钥保存为")}<input value={form.api_key_env} placeholder="OPENAI_API_KEY" onChange={set("api_key_env")} /></label>
            <label>{t("API key", "API 密钥")}
              <input type="password" autoComplete="off" value={form.api_key} onChange={set("api_key")}
                placeholder={view.has_key && view.api_key_env === form.api_key_env ? "stored — leave empty to keep" : "the key itself"} />
            </label>
          </>}
        </>}
        {form.service === "url" && (
          <label className="wide">{t("address", "地址")}
            <input value={form.url} onChange={set("url")}
              placeholder="https://example.com/prompt/{prompt}?width={width}&height={height}" />
          </label>
        )}
        {(form.service === "openai" || form.service === "url") && (
          <label>{t("size", "尺寸")}<input value={form.size} placeholder="1024x1024 (service default)" onChange={set("size")} /></label>
        )}
        {form.service !== "off" && (
          <label className="wide" style={{ flexDirection: "row", alignItems: "center", gap: 6 }}>
            <input type="checkbox" checked={form.paused} onChange={(e) => setForm({ ...form, paused: e.target.checked })} />
            {t("Pause new image requests", "暂停新的生图请求")}
          </label>
        )}
        <div className="dim small wide">{SERVICE_HELP[form.service]}</div>
        <div className="wide row-actions">
          <button onClick={save}>{t("Save", "保存")}</button>
          {view.service === "comfyui" && <button onClick={check}>{t("Check the connection", "检查连接")}</button>}
          {view.configured && !view.paused && (
            <button onClick={test} title={view.service === "comfyui" ? "Runs the selected workflow on that machine's GPU using fast quality" : ""}>
              {t("Try it", "试用")}
            </button>
          )}
        </div>
      </div>
      {status && <div className={`info small ${status.tone}`}>{status.text}</div>}
      {picture && <img src={picture} alt="a test picture from the service" style={{ maxWidth: 256, borderRadius: 6, marginTop: 8 }} />}
    </>
  );
}
