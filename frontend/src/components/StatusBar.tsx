import { useEffect, useState, type ReactNode } from "react";
import type { ImageServiceView, ModelInfo, PendingBranch, RepoState } from "../api";
import { Codicon } from "./Codicon";
import { imageModelLabel } from "./ImageGenMenu";
import { ModelDot } from "./ModelPicker";
import { useText } from "../language";

function elapsed(seconds: number): string {
  const s = Math.max(0, Math.floor(seconds));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const pad = (n: number) => String(n).padStart(2, "0");
  return h ? `${h}:${pad(m)}:${pad(s % 60)}` : `${pad(m)}:${pad(s % 60)}`;
}

function useNow(active: boolean): number {
  const [now, setNow] = useState(() => Date.now() / 1000);
  useEffect(() => {
    if (!active) return;
    setNow(Date.now() / 1000);
    const timer = window.setInterval(() => setNow(Date.now() / 1000), 1000);
    return () => window.clearInterval(timer);
  }, [active]);
  return now;
}

function Item({ children, title, onClick, className = "" }: {
  children: ReactNode; title: string; onClick?: () => void; className?: string;
}) {
  return onClick ? (
    <button className={`status-item ${className}`} title={title} onClick={onClick}>{children}</button>
  ) : <span className={`status-item ${className}`} title={title}>{children}</span>;
}

export type AgentMode = "auto" | "code" | "ask" | "research" | "write";
export const MODE_NAMES: Record<AgentMode, string> = { auto: "自动", code: "代码", ask: "提问", research: "研究", write: "写作" };
/** What each mode means, in Chinese (the English is in AGENT_MODES). */
export const MODE_DETAILS: Record<AgentMode, string> = {
  auto: "任务开始前，由任务的模型读一遍任务，选定代码、研究或写作",
  code: "编辑、运行和测试项目",
  ask: "只读：回答关于项目的问题、讨论方案，不改任何文件；要改时切回代码",
  write: "在项目里写稿：提纲、章节、摘要和版本历史",
  research: "由阅读器按问题逐篇读论文，笔记放进 notes/，回答里标注 [文件, 第 N 页]",
};

/** How new tasks run: the value sent with `run`, its label, its icon, and what it means. */
export const AGENT_MODES: [AgentMode, string, string, string][] = [
  ["auto", "Auto", "wand", "the task's model reads the task and picks Code, Research or Write before it starts"],
  ["code", "Code", "code", "edit, run and test the project"],
  ["ask", "Ask", "comment-discussion",
    "read-only: answer questions about the project and discuss ideas without changing any file; switch to Code to make a change"],
  ["write", "Write", "edit", "write manuscripts in the project, with outlines, chapters, summaries and version history"],
  ["research", "Research", "book",
    "a reader reads each paper for the question, its notes go to notes/, and the answer cites [file, page N]"],
];

/** An on/off setting: tinted with a check when on, faded when off, so the state reads at a glance. */
function Toggle({ on, icon, label, title, onClick }: {
  on: boolean; icon: string; label: string; title: string; onClick: () => void;
}) {
  return (
    <button className={`status-item toggle ${on ? "on" : "off"}`} title={title} aria-pressed={on} onClick={onClick}>
      <Codicon name={on ? "check" : icon} /> {label}
    </button>
  );
}

/** The bottom strip, VS Code style: where you are on the left, the agent's settings on the right. */
export function StatusBar(props: {
  /** "" on this computer; the machine's name when this window shows another machine, or one being connected. */
  machine: string;
  connecting: boolean;
  onMachine: () => void;
  online: boolean;
  workDir: string;
  repo: RepoState | null;
  /** The selected chat's branch, when it has one waiting. */
  chatBranch: PendingBranch | null;
  onBranch: () => void;
  /** When the running task started (unix seconds), whether it is the selected chat's, and whether a stop halted it. */
  running: { started: number; here: boolean; halted: boolean } | null;
  onRunning: () => void;
  modelName: string;
  /** The thinking effort for the next task, shown after the model ("" when the model has no levels). */
  effort?: string;
  model: ModelInfo | undefined;
  modelWarning: string;
  /** Picking a model while the chat's task runs moves the task to it. */
  switching: boolean;
  onModel: () => void;
  /** The desktop pet's switch; undefined outside the desktop app (the item is hidden). */
  pet?: boolean;
  onPet: () => void;
  review: boolean;
  /** Which model reviews the next task, as the status bar shows it (its short name); "" when unknown. */
  reviewer: string;
  /** Opens the Review menu; *right* is where its right edge goes (pixels from the window's right). */
  onReview: (right: number) => void;
  images: ImageServiceView | null;
  imageMenuOpen: boolean;
  onImages: (right: number) => void;
  /** How new tasks run: research (papers go to readers, notes to notes/), code, or auto (the model picks). */
  agentMode: AgentMode;
  onAgentMode: () => void;
  /** The window is on Chat: no mode to choose and nothing to review, its tasks are conversations. */
  chat?: boolean;
  /** Only set when the registry has cloud models the agent could move a task to. */
  cloud?: boolean;
  onCloud: () => void;
  steps: number;
  onSteps: () => void;
  /** The cost limit of a task in US dollars; 0: none. */
  cost: number;
  onCost: () => void;
  notification: boolean;
  onNotifications: () => void;
  /** This device is shown to the owner's other Tailscale devices: null when not; else who is looking. */
  sharing: { address: string; watchers: string[] } | null;
  onSharing: () => void;
  /** Processes the agent's commands started that still run (0: the item is hidden). */
  processes: number;
  onProcesses: () => void;
}) {
  const t = useText();
  const now = useNow(props.running !== null);
  const { repo, chatBranch } = props;
  const agentMode = AGENT_MODES.find(([value]) => value === props.agentMode) ?? AGENT_MODES[1];
  const imageModel = props.images?.configured ? imageModelLabel(props.images) : "";
  const imageOn = !!imageModel && !props.images?.paused;
  const imageLabel = props.images === null ? "…" : !imageModel ? t("Off", "关闭") : props.images.paused ? t("Paused", "已暂停") : imageModel;
  const imageTitle = t("Image Gen", "生图");
  return (
    <footer className="statusbar">
      <div className="status-left">
        <Item className={`remote ${props.machine ? "on" : ""}`} onClick={props.onMachine}
          title={props.machine ? t(`This window works on ${props.machine}. Click to switch machines.`, `此窗口在 ${props.machine} 上工作。点击切换机器。`) : t("Open a window on another machine (ssh)", "在另一台机器上打开窗口（ssh）")}>
          <Codicon name={props.connecting ? "loading" : "remote"} spin={props.connecting} />
          {props.machine && <span>{props.connecting ? t(`Connecting to ${props.machine}…`, `正在连接 ${props.machine}…`) : props.machine}</span>}
        </Item>
        {!props.online && (
          <Item className="warning" title={t("The connection to Familiar's server dropped; reconnecting", "与 Familiar 服务的连接断开了，正在重新连接")}>
            <Codicon name="debug-disconnect" /> {t("Reconnecting…", "正在重新连接…")}
          </Item>
        )}
        {props.workDir && repo?.repo && (
          <Item onClick={props.onBranch} title={t(`Your checkout: ${repo.repo}${repo.dirty_files ? ` · ${repo.dirty_files} uncommitted` : ""}`, `你的工作区：${repo.repo}${repo.dirty_files ? ` · ${repo.dirty_files} 个未提交` : ""}`)}>
            <Codicon name="git-branch" /> {repo.branch ?? t("detached", "游离 HEAD")}{repo.dirty_files > 0 ? "*" : ""}
          </Item>
        )}
        {chatBranch && (
          <Item onClick={props.onBranch} title={t(`This session works on ${chatBranch.branch}, from ${chatBranch.base}`, `此会话在 ${chatBranch.branch} 上工作，基于 ${chatBranch.base}`)}>
            <Codicon name="git-pull-request" /> {chatBranch.branch} · {chatBranch.commits}↑
          </Item>
        )}
        {props.workDir && repo && !repo.repo && (
          <Item title={t("Tasks edit this folder in place", "任务会直接编辑此文件夹")}><Codicon name="folder" /> {t("not a git repository", "无 Git 仓库")}</Item>
        )}
        {props.sharing && (
          <Item onClick={props.onSharing}
            title={t(`Your other Tailscale devices can see this one (${props.sharing.address}).${props.sharing.watchers.length ? ` Looking now: ${props.sharing.watchers.join(", ")}.` : ""} Click to change.`,
              `你的其他 Tailscale 设备能看到这台设备（${props.sharing.address}）。${props.sharing.watchers.length ? `正在查看：${props.sharing.watchers.join("、")}。` : ""}点击修改。`)}>
            <Codicon name="broadcast" /> {t("Shared", "已共享")}{props.sharing.watchers.length ? t(` · ${props.sharing.watchers.length} looking`, ` · ${props.sharing.watchers.length} 台在看`) : ""}
          </Item>
        )}
        {props.processes > 0 && (
          <Item onClick={props.onProcesses} title={t("Processes the agent's commands started that are still running: see and stop them", "助手的命令启动后仍在运行的进程：查看或停止")}>
            <Codicon name="server-process" /> {t(`${props.processes} running`, `${props.processes} 个进程`)}
          </Item>
        )}
        {props.running && (
          <Item onClick={props.onRunning} title={props.running.here ? t("The current task is running", "当前任务正在运行") : t("A task is running elsewhere: show it", "有任务在别处运行，点击查看")}>
            <Codicon name="loading" spin /> {props.running.halted ? t("Stopped · saving…", "已停止 · 正在保存…")
              : <>{props.running.here ? t("Running", "运行中") : t("Running elsewhere", "在其他窗口运行")} {elapsed(now - props.running.started)}</>}
          </Item>
        )}
      </div>
      <div className="status-right">
        <button className={`status-item toggle image-gen ${imageOn ? "on" : "off"}`} aria-haspopup="menu"
          aria-expanded={props.imageMenuOpen} aria-label={`${imageTitle} · ${imageLabel}`}
          title={`${imageTitle} · ${imageLabel}${props.images?.paused && imageModel ? ` (${imageModel})` : ""}`}
          onClick={(e) => props.onImages(window.innerWidth - e.currentTarget.getBoundingClientRect().right)}>
          <Codicon name="file-media" />
          <span className="image-gen-label">{imageTitle}</span><span className="image-gen-state">{imageLabel}</span>
        </button>
        {props.pet !== undefined && (
          <Toggle on={props.pet} icon="squirrel" label={t("Pet", "桌宠")} onClick={props.onPet}
            title={t(`Desktop pet ${props.pet ? "on" : "off"}: a small character on the desktop shows what the task is doing, whether or not this window is in front`,
              `桌宠已${props.pet ? "开启" : "关闭"}：桌面上的小角色显示任务在做什么，不管这个窗口是否在前台`)} />
        )}
        <Item onClick={props.onSteps} title={t("How many tool calls one task may make before it stops and writes notes to continue from", "一个任务最多调用多少次工具；到了就停下，写好笔记以便接着做")}>
          <Codicon name="list-ordered" /> {t(`${props.steps} steps`, `${props.steps} 步`)}
        </Item>
        <Item onClick={props.onCost} title={t("How many US dollars one task may spend on cloud models before it stops and writes notes to continue from", "一个任务在云端模型上最多花多少美元；到了就停下，写好笔记以便接着做")}>
          <Codicon name="credit-card" /> {props.cost ? `$${props.cost < 0.01 ? props.cost : props.cost.toFixed(2)}` : t("No cost limit", "不限花费")}
        </Item>
        {props.chat ? (
          <Item className="toggle on" title={t("Chat: talk, writing, charts and pictures in the chat's own folder. Projects use Auto, Code, Research or Write.", "聊天：对话、写作、图表和图片都放在这段聊天自己的文件夹里。项目使用自动、代码、研究或写作模式。")}>
            <Codicon name="sparkle" /> {t("Chat", "聊天")}
          </Item>
        ) : <>
          <Item className={`toggle ${props.agentMode === "code" ? "off" : "on"}`} onClick={props.onAgentMode}
            title={t(`${agentMode[1]}: ${agentMode[3]}. Click to choose Auto, Code, Ask, Research or Write.`, `${MODE_NAMES[agentMode[0]]}：${MODE_DETAILS[agentMode[0]]}。点击选择自动、代码、提问、研究或写作。`)}>
            <Codicon name={agentMode[2]} /> {t(agentMode[1], MODE_NAMES[agentMode[0]])}
          </Item>
          {props.agentMode !== "write" && props.agentMode !== "ask" && (
            <button className={`status-item toggle review ${props.review ? "on" : "off"}`} aria-pressed={props.review}
              aria-haspopup="menu"
              title={t(`Review ${props.review ? `on, by ${props.reviewer || "the reviewer role"}` : "off"}: after a code task, a second pass reads the diff and the author fixes what it finds; Write skips review. Click to turn it on or off or to choose the model.`,
                `审查${props.review ? `已开启，由 ${props.reviewer || "审查角色"} 负责` : "已关闭"}：代码任务结束后再读一遍 diff，发现的问题由作者修复；写作模式不审查。点击开关或选择模型。`)}
              onClick={(e) => props.onReview(window.innerWidth - e.currentTarget.getBoundingClientRect().right)}>
              <Codicon name={props.review ? "check" : "checklist"} /> {t("Review", "审查")}
              {props.review && props.reviewer && <span className="review-model">{props.reviewer}</span>}
            </button>
          )}
        </>}
        {props.cloud !== undefined && (
          <Toggle on={props.cloud} icon="cloud" label={t("Cloud", "云端")} onClick={props.onCloud}
            title={t(`Cloud ${props.cloud ? "allowed" : "off"}: let the agent move a task to a cloud model itself`, `云端${props.cloud ? "已允许" : "已关闭"}：让助手自己把任务转给云端模型`)} />
        )}
        <Item className={`model ${props.modelWarning ? "warning" : ""}`} onClick={props.onModel}
          title={props.modelWarning || (props.switching ? t("Move the running task to another model", "把运行中的任务换到另一个模型") : t("Model and thinking effort for new tasks", "新任务使用的模型和思考强度"))}>
          <ModelDot model={props.model} /> {props.modelName}
          {props.effort && <span className="model-effort">{props.effort}</span>}
        </Item>
        <Item onClick={props.onNotifications} title={props.notification ? t("Show the notification", "显示通知") : t("No notifications", "没有通知")}>
          <Codicon name={props.notification ? "bell-dot" : "bell"} />
        </Item>
      </div>
    </footer>
  );
}
