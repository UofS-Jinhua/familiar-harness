import type { ModelInfo } from "../api";
import { Codicon } from "./Codicon";
import { useText } from "../language";

// On a one-GPU server, whether a model is loaded is the thing to know: picking one that is not makes
// the server swap it in. The model quick pick (App.tsx) shows it with these dots.

/** Loaded on its server right now: a breathing green dot. Local, not loaded: an empty ring. Cloud: a cloud. */
export function ModelDot({ model }: { model: ModelInfo | undefined }) {
  const t = useText();
  if (!model) return <span className="model-dot idle" />;
  if (!model.local) {
    return <span className="model-dot cloud" title={t("cloud model", "云端模型")}><Codicon name="cloud" /></span>;
  }
  return model.loaded
    ? <span className="model-dot loaded" title={t("loaded on its server now", "已在它的服务器上加载")} />
    : <span className="model-dot idle" title={t("not loaded: choosing it makes the server load it", "未加载：选它会让服务器加载")} />;
}

export const MODEL_GROUPS = ["Loaded now", "Local, not loaded", "Cloud"];

/** A group's heading in Chinese (the groups themselves are named in English, as MODEL_GROUPS orders them). */
export const MODEL_GROUP_NAMES: Record<string, string> = { "Loaded now": "已加载", "Local, not loaded": "本地，未加载", "Cloud": "云端", "main role": "主角色" };

export function modelGroup(model: ModelInfo | undefined): string {
  return !model ? "" : !model.local ? "Cloud" : model.loaded ? "Loaded now" : "Local, not loaded";
}

export function modelDetails(model: ModelInfo | undefined): string {
  if (!model) return "";
  const context = model.context_length >= 1000 ? `${Math.round(model.context_length / 1000)}K` : `${model.context_length}`;
  return [`${context} context`, model.vision ? "sees images" : "", model.provider].filter(Boolean).join(" · ");
}
