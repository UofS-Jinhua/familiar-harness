import { useEffect, useState } from "react";
import { useText } from "../language";

export interface ApprovalRequest {
  id: string;
  command: string;
  reason: string;
  // "command" (the default) and "global_install" (system/global tool installs, never auto-approved by --yes)
  // ask every time; "paid_web", "gpu" and "hooks" are asked once per task; "extend" asks every time with its deadline.
  kind?: string;
  expires_at?: number;
}

type Words = [english: string, chinese: string];
const WEB_LABELS: Record<string, string> = {
  duckduckgo: "DuckDuckGo",
  searxng: "SearXNG",
  brave: "Brave",
  tavily: "Tavily",
  exa: "Exa",
  deepseek: "DeepSeek",
};
const ONCE: Record<string, { title: Words; deny: Words; allow: Words }> = {
  paid_web: { title: ["Use DeepSeek for web search and fetch?", "用 DeepSeek 联网搜索和抓取网页？"], deny: ["No, stay free", "不用，只用免费的"], allow: ["Use DeepSeek", "使用 DeepSeek"] },
  gpu: { title: ["Make pictures on the ComfyUI machine now?", "现在用 ComfyUI 那台机器生成图片？"], deny: ["Not now, it is busy", "先不要，它正忙"], allow: ["Go ahead", "开始"] },
  hooks: { title: ["Run this project's hooks?", "运行这个项目的 hook？"], deny: ["Don't run them", "不运行"], allow: ["Run them", "运行"] },
};

function onceMeta(kind?: string): { title: Words; deny: Words; allow: Words } | undefined {
  if (!kind) return undefined;
  if (ONCE[kind]) return ONCE[kind];
  if (kind.startsWith("paid_web:")) {
    const raw = kind.slice("paid_web:".length);
    const label = WEB_LABELS[raw] ?? raw;
    return {
      title: [`Use ${label} for web search and fetch?`, `用 ${label} 联网搜索和抓取网页？`],
      deny: ["Skip it", "跳过它"],
      allow: [`Use ${label}`, `使用 ${label}`],
    };
  }
  return undefined;
}

export function ApprovalDialog({ request, onAnswer }: { request: ApprovalRequest; onAnswer: (allow: boolean) => void }) {
  const t = useText();
  const extend = request.kind === "extend";
  const globalInstall = request.kind === "global_install";
  const [now, setNow] = useState(Date.now());
  useEffect(() => {
    if (!extend) return;
    setNow(Date.now());
    const timer = setInterval(() => setNow(Date.now()), 250);
    return () => clearInterval(timer);
  }, [request.id, extend]);
  const once = onceMeta(request.kind);
  return (
    <div className="modal-backdrop">
      <div className="modal approval" role="alertdialog" aria-labelledby="approval-title">
        <div className="modal-head"><strong id="approval-title">{extend ? t("Continue this task?", "继续这个任务？") : once ? t(...once.title) : globalInstall ? t("Allow this global installation?", "允许全局安装软件或工具？") : t("Allow this command?", "允许运行这条命令？")}</strong></div>
        <p className="approval-reason">{extend ? request.reason : once ? t(`This ${request.reason}.`, `需要确认的原因：${request.reason}`)
          : t(`The agent wants to run a command that ${request.reason}.`, `助手想运行下面的命令。需要确认的原因：${request.reason}`)}</p>
        <pre className="command" tabIndex={0} aria-label={extend ? t("Extension request", "延长请求") : t("Command to approve", "待批准的命令")}>{request.command}</pre>
        {extend && <p>{t("Time to answer", "剩余回答时间")}: {Math.max(0, Math.ceil((request.expires_at! * 1000 - now) / 1000))} {t("s", "秒")}</p>}
        <div className="modal-actions">
          <div className="spacer" />
          <button className="danger" onClick={() => onAnswer(false)} autoFocus={!extend}>{extend ? t("No more", "不用了") : once ? t(...once.deny) : t("Deny", "拒绝")}</button>
          <button className="primary" onClick={() => onAnswer(true)} autoFocus={extend}>{extend ? t("Allow", "允许") : once ? t(...once.allow) : t("Allow", "允许")}</button>
        </div>
      </div>
    </div>
  );
}
