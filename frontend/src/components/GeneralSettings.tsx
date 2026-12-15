import { useEffect, useRef, useState, type ReactNode } from "react";
import { api, homeBackgroundUrl, type ShareState } from "../api";
import { pollWhileVisible } from "../poll";
import type { ThemeChoice } from "../theme";
import { useLanguage, useText, type UiLanguage } from "../language";
import { Codicon } from "./Codicon";
import { HolidayRegionsButton, holidayRegionNames } from "./HomeCalendar";
import type { HomeScene, WallpaperMode } from "./HomeView";
import { AGENT_MODES, MODE_NAMES, type AgentMode } from "./StatusBar";

type WindowCloseBehavior = "when_busy" | "tray" | "ask";
type StepReview = "off" | "auto" | "on";
/** A cost limit as typed: US dollars, 0 for none. */
export const COST = /^\d+(\.\d+)?$/;

// Settings → General: the settings people change often, each one click away, in groups like VS Code's and
// Claude's settings pages. The same settings keep their old places too (status bar, gear menu, commands).

export interface GeneralSettingsProps {
  language: UiLanguage;
  onLanguage: (language: UiLanguage) => void;
  theme: ThemeChoice;
  onTheme: (theme: ThemeChoice) => void;
  wallpaper: WallpaperMode;
  onWallpaper: (mode: WallpaperMode) => void;
  scene: HomeScene;
  onScene: (scene: HomeScene) => void;
  /** The picture the custom scene shows; "": none (blank). */
  background: string;
  /** The last pictures chosen, the one used last first (at most five; the server keeps them). */
  backgrounds: string[];
  /** Show no picture, keeping the ones chosen before. */
  onBlank: () => void;
  /** The regions whose holidays the home page's date row shows. */
  holidayRegions: string[];
  onHolidayRegions: (regions: string[]) => void;
  sideBySide: boolean;
  onSideBySide: (on: boolean) => void;
  agentMode: AgentMode;
  onAgentMode: (mode: AgentMode) => void;
  review: boolean;
  onReview: (on: boolean) => void;
  editDiagnostics: boolean;
  onEditDiagnostics: (on: boolean) => void;
  stepExtension: boolean;
  onStepExtension: (on: boolean) => void;
  planApproval: boolean;
  onPlanApproval: (on: boolean) => void;
  stepDriver: boolean;
  onStepDriver: (on: boolean) => void;
  stepReview: StepReview;
  onStepReview: (value: StepReview) => void;
  /** Undefined when the registry has no cloud model a task could move to. */
  cloud?: boolean;
  onCloud: (on: boolean) => void;
  steps: number;
  onSteps: (steps: number) => void;
  /** US dollars per task; 0: no limit. */
  cost: number;
  onCost: (cost: number) => void;
  memoryToCloud: boolean;
  onMemoryToCloud: (on: boolean) => void;
  /** Facts and pointers saved at a task's end without a Keep (default on); scripts still wait for one. */
  memoryAutoKeep: boolean;
  onMemoryAutoKeep: (on: boolean) => void;
  chatHistorySearch: boolean;
  onChatHistorySearch: (on: boolean) => void;
  chapterSessions: boolean;
  onChapterSessions: (on: boolean) => void;
  chapterReview: StepReview;
  onChapterReview: (value: StepReview) => void;
  /** Undefined outside the desktop app. */
  pet?: boolean;
  onPet: (on: boolean) => void;
  windowClose?: WindowCloseBehavior;
  onWindowClose: (value: WindowCloseBehavior) => void;
  /** Undefined on another machine's page. */
  onMachines?: () => void;
  seeDevices: boolean;
  onSeeDevices: (on: boolean) => void;
}

/** A row: what the setting is on the left, its control on the right. */
export function Row({ label, detail, children }: { label: string; detail?: ReactNode; children: ReactNode }) {
  return (
    <div className="setting-row">
      <div className="setting-text">
        <div className="setting-label">{label}</div>
        {detail && <div className="setting-detail">{detail}</div>}
      </div>
      <div className="setting-control">{children}</div>
    </div>
  );
}

export function Segmented<T extends string>({ value, options, onChange, label }: {
  value: T;
  options: [T, string, string?][];
  onChange: (value: T) => void;
  label: string;
}) {
  return (
    <div className="segmented" role="radiogroup" aria-label={label}>
      {options.map(([id, text, icon]) => (
        <button key={id} role="radio" aria-checked={value === id} className={value === id ? "on" : ""} onClick={() => onChange(id)}>
          {icon && <Codicon name={icon} />}<span>{text}</span>
        </button>
      ))}
    </div>
  );
}

export function Switch({ on, onChange, label, disabled = false }: {
  on: boolean; onChange: (on: boolean) => void; label: string; disabled?: boolean;
}) {
  return (
    <button role="switch" aria-checked={on} aria-label={label} disabled={disabled} className={`switch ${on ? "on" : ""}`}
      onClick={() => onChange(!on)}>
      <span className="switch-knob" />
    </button>
  );
}

/** Showing this device to the owner's other Tailscale devices (docs/devices.md), switched in place. */
function ShareRow() {
  const t = useText();
  const [state, setState] = useState<ShareState | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    const load = () => api.share().then(setState).catch((e) => setError(String(e.message ?? e)));
    load();
    return pollWhileVisible(load, 3000);
  }, []);
  const toggle = async (on: boolean) => {
    setBusy(true);
    try {
      setState(await api.setShare(on));
      setError("");
    } catch (e: any) {
      setError(String(e.message ?? e));
    } finally {
      setBusy(false);
    }
  };
  const status = !state ? "" : !state.enabled ? t("Off. Your other devices running Familiar on the same Tailscale account cannot see this one.", "已关闭。同一 Tailscale 账号下的其他 Familiar 设备无法看到此设备。")
    : state.listening ? `${t("On, at", "已开启，地址")} ${state.address}:${state.port}${state.watchers.length ? ` · ${t("looking now", "正在查看")}: ${state.watchers.map((w) => w.device).join(", ")}` : ""}`
    : `${t("On, but not listening", "已开启，尚未监听")}: ${state.error || t("starting…", "正在启动…")}`;
  const label = t("Share with my other devices", "向我的其他设备共享");
  return (
    <Row label={label}
      detail={<>{status}{error && <span className="setting-error"> {error}</span>} {t("The full explanation is on the Other devices page.", "详情见「其他设备」。")}</>}>
      <Switch on={!!state?.enabled} disabled={!state || busy} onChange={(on) => void toggle(on)} label={label} />
    </Row>
  );
}

/** One of the pictures chosen before, small. */
function Thumbnail({ name }: { name: string }) {
  const [url, setUrl] = useState("");
  useEffect(() => {
    let cancelled = false;
    homeBackgroundUrl(name).then((u) => !cancelled && setUrl(u), () => !cancelled && setUrl(""));
    return () => {
      cancelled = true;
    };
  }, [name]);
  return <span className="background-thumb" style={url ? { backgroundImage: `url("${url}")` } : undefined} />;
}

const KEPT_BACKGROUNDS = 5;

/** The home page's background: the architectural sketch (default), the paper scene, or the user's own: blank or
 *  one of their last five pictures. The server stores each picture and switches the page to it; a sixth drops the
 *  one unused longest. */
function HomeSceneRow({ scene, onScene, background, backgrounds, onBlank }: {
  scene: HomeScene; onScene: (scene: HomeScene) => void; background: string; backgrounds: string[]; onBlank: () => void;
}) {
  const t = useText();
  const file = useRef<HTMLInputElement>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const attempt = async (work: () => Promise<unknown>) => {
    try {
      await work();
      setError("");
    } catch (e: any) {
      setError(String(e.message ?? e));
    }
  };
  const upload = async (chosen: File | undefined) => {
    if (!chosen) return;
    setBusy(true);
    await attempt(() => api.addHomeBackground(chosen));
    setBusy(false);
    if (file.current) file.current.value = "";
  };
  const full = backgrounds.length >= KEPT_BACKGROUNDS;
  return (
    <Row label={t("Home background", "首页背景")}
      detail={<>{t("Sketch: an architectural garden ink drawing across the bottom, dark ink on paper in the light theme and silver lines on charcoal in the dark one. Paper-cut: layers of cut paper, moonlit in the dark theme and ink on white in the light one; click the pond, the lanterns, the trees or the walker. Custom: a plain background, or one of the last five pictures you chose (PNG, JPEG, WebP or GIF, up to 25 MB) behind the whole page.",
        "工图：底部的浮空花园建筑线稿，浅色为暖纸墨线，深色为炭黑银线。剪纸庭院：随主题呈现日景或月夜，池塘、灯笼、树木和行人都可点击。自选：纯色背景，或最近选过的 5 张图片之一铺满首页（PNG、JPEG、WebP 或 GIF，最大 25 MB）。")}
        {error && <span className="setting-error"> {error}</span>}</>}>
      <div className="setting-stack">
        <Segmented label={t("Home background", "首页背景")} value={scene} onChange={onScene}
          options={[["sketch", t("Sketch", "工图")], ["paper", t("Paper-cut", "剪纸庭院")], ["custom", t("Custom", "自选")]]} />
        <input ref={file} type="file" accept="image/png,image/jpeg,image/webp,image/gif" hidden aria-label={t("Background picture", "背景图片")}
          onChange={(e) => void upload(e.target.files?.[0])} />
        {scene === "custom" && (
          <div className="background-picker" role="group" aria-label={t("Custom background", "自选背景")}>
            <button className={`background-tile ${background ? "" : "on"}`} aria-pressed={!background} onClick={onBlank}>
              <span className="background-thumb blank" />{t("Blank", "空白")}
            </button>
            {backgrounds.map((name, i) => (
              <span key={name} className="background-item">
                <button className={`background-tile ${background === name ? "on" : ""}`} aria-pressed={background === name}
                  aria-label={t(`Picture ${i + 1}`, `图片 ${i + 1}`)} title={t(`Picture ${i + 1}`, `图片 ${i + 1}`)}
                  onClick={() => void attempt(() => api.showHomeBackground(name))}>
                  <Thumbnail name={name} />
                </button>
                <button className="background-remove" aria-label={t(`Remove picture ${i + 1}`, `移除图片 ${i + 1}`)}
                  title={t("Remove", "移除")} onClick={() => void attempt(() => api.removeHomeBackground(name))}>
                  <Codicon name="close" />
                </button>
              </span>
            ))}
            <button className="background-tile add" disabled={busy} aria-label={t("Add picture", "添加图片")}
              title={full ? t("Add a picture (the one unused longest is dropped)", "添加图片（会移除最久没用的一张）") : t("Add a picture", "添加图片")}
              onClick={() => file.current?.click()}>
              <span className="background-thumb">{busy ? <Codicon name="loading" spin /> : <Codicon name="add" />}</span>
              {busy ? t("Uploading…", "正在上传…") : t("Add", "添加")}
            </button>
          </div>
        )}
      </div>
    </Row>
  );
}

export function GeneralSettings(props: GeneralSettingsProps) {
  const t = useText();
  const language = useLanguage();
  const mode = AGENT_MODES.find(([id]) => id === props.agentMode);
  const [steps, setSteps] = useState(String(props.steps));
  useEffect(() => setSteps(String(props.steps)), [props.steps]);
  const stepsValid = /^\d+$/.test(steps.trim()) && +steps >= 1 && +steps <= 999;
  const [cost, setCost] = useState(String(props.cost));
  useEffect(() => setCost(String(props.cost)), [props.cost]);
  const costValid = COST.test(cost.trim());
  return (
    <div className="general-settings">
      <section>
        <h3>{t("Appearance", "外观")}</h3>
        <Row label={t("Language", "语言")} detail={t("Choose the language of Familiar's interface.", "选择 Familiar 的界面语言。") }>
          <Segmented label={t("Language", "语言")} value={props.language} onChange={props.onLanguage}
            options={[["en", "English"], ["zh-Hans", "简体中文"]]} />
        </Row>
        <Row label={t("Color theme", "颜色主题")} detail={t("System follows your computer's light or dark setting.", "选择「跟随系统」时，使用电脑当前的浅色或深色主题。") }>
          <Segmented label={t("Color theme", "颜色主题")} value={props.theme} onChange={props.onTheme}
            options={[["system", t("System", "跟随系统"), "color-mode"], ["light", t("Light", "浅色"), "circle-outline"], ["dark", t("Dark", "深色"), "circle-filled"]]} />
        </Row>
        <HomeSceneRow scene={props.scene} onScene={props.onScene} background={props.background} backgrounds={props.backgrounds} onBlank={props.onBlank} />
        {props.scene === "paper" && (
          <Row label={t("Home wallpaper", "首页壁纸")} detail={t("Whether the paper scene moves. It stays still when your system asks for reduced motion.", "控制剪纸场景是否播放动画。系统启用减少动态效果时，场景会保持静止。") }>
            <Segmented label={t("Home wallpaper", "首页壁纸")} value={props.wallpaper === "still" ? "still" : "animated"} onChange={props.onWallpaper}
              options={[["animated", t("Animated", "动态")], ["still", t("Still", "静态")]]} />
          </Row>
        )}
        <Row label={t("Holiday regions", "假日地区")}
          detail={<>{t("The home page's date row says what today is in each: a workday, a weekend, or the holiday by name.", "首页的日期行会显示各地区今天是工作日、周末还是哪个假日。")}{" "}
            {props.holidayRegions.length ? holidayRegionNames(props.holidayRegions, language) : t("None chosen.", "尚未选择。")}</>}>
          <HolidayRegionsButton regions={props.holidayRegions} onRegions={props.onHolidayRegions} />
        </Row>
        <Row label={t("Diffs", "差异视图")} detail={t("How the editor area compares a changed file with the original.", "设置编辑器如何对比修改后的文件和原文件。") }>
          <Segmented label={t("Diffs", "差异视图")} value={props.sideBySide ? "side" : "inline"} onChange={(v) => props.onSideBySide(v === "side")}
            options={[["side", t("Side by side", "并排")], ["inline", t("Inline", "行内")]]} />
        </Row>
      </section>
      <section>
        <h3>{t("New tasks", "新任务")}</h3>
        <Row label={t("Start a new session after each chapter", "每章完成后开启新会话")}
          detail={t("Write mode uses a fresh continuation package after a new chapter and its summary are saved. Requires outline.md.", "写作模式保存新章节和摘要后，用新的续写包开启会话。需要 outline.md。") }>
          <Switch on={props.chapterSessions} onChange={props.onChapterSessions} label={t("Start a new session after each chapter", "每章完成后开启新会话")} />
        </Row>
        <Row label={t("Chat can search previous Chat conversations", "Chat 可以搜索以前的 Chat 对话")}
          detail={t("Chat history is more private than project tasks. When enabled, the model searches it when needed.", "闲聊的历史比项目任务更私人，打开后模型在需要时会自己查。") }>
          <Switch on={props.chatHistorySearch} onChange={props.onChatHistorySearch} label={t("Chat can search previous Chat conversations", "Chat 可以搜索以前的 Chat 对话")} />
        </Row>
        <Row label={t("Cloud models also use my memory", "云端模型也使用我的记忆")}
          detail={t("When off, user memory is not sent to cloud models. Project memory is unaffected.", "关掉后，用户级记忆不发给云端模型；项目记忆不受影响。") }>
          <Switch on={props.memoryToCloud} onChange={props.onMemoryToCloud} label={t("Cloud models also use my memory", "云端模型也使用我的记忆")} />
        </Row>
        <Row label={t("Save project facts without asking", "项目事实不用确认就保存")}
          detail={t("Facts and pointers a task proposes are saved like preferences; each can be undone or edited under the task. Checks and verifiers, which run scripts, still wait for Keep.", "任务提出的项目事实和位置像偏好一样直接保存，每条都能在任务下面撤销或编辑。会运行脚本的检查和验证仍然等你点 Keep。") }>
          <Switch on={props.memoryAutoKeep} onChange={props.onMemoryAutoKeep} label={t("Save project facts without asking", "项目事实不用确认就保存")} />
        </Row>
        <Row label={t("Mode", "模式")} detail={mode && t(mode[3], "设置新任务使用的助手模式。") }>
          <Segmented label={t("Mode", "模式")} value={props.agentMode} onChange={props.onAgentMode}
            options={AGENT_MODES.map(([id, label, icon]) => [id, t(label, MODE_NAMES[id]), icon])} />
        </Row>
        <Row label={t("Review", "审查")} detail={t("After a code task, a second pass reads the diff and fixes what it finds. Write and Chat skip it.", "代码任务完成后，再检查一次差异并修复发现的问题。写作和聊天跳过此步骤。") }>
          <Switch on={props.review} onChange={props.onReview} label={t("Review", "审查")} />
        </Row>
        <Row label={t("Check each edited file", "检查每个改过的文件")} detail={t("Right after a Write or Edit, a syntax error or a broken data file in that file is put in the tool's result (Python, JSON, TOML, YAML, JavaScript; the project's ruff when it has one). Turn off when the project's linter is too loud.", "每次写入或编辑后，立即检查这个文件的语法错误或解析不了的数据文件，结果附在这次工具调用后面（Python、JSON、TOML、YAML、JavaScript；项目配置了 ruff 时也会运行）。项目的 lint 太吵时可以关掉。") }>
          <Switch on={props.editDiagnostics} onChange={props.onEditDiagnostics} label={t("Check each edited file", "检查每个改过的文件")} />
        </Row>
        <Row label={t("Confirm plans", "确认计划")} detail={t("In a code task, show the agent's first plan and wait for Go ahead or what to change; a change is sent to the agent as your message. Not asked when nobody can answer (an unattended run).", "代码任务记下第一份计划后先给你看，等你选「Go ahead」或写下要改的地方；要改的话会作为你的插话发给助手。无人值守时不问。") }>
          <Switch on={props.planApproval} onChange={props.onPlanApproval} label={t("Confirm plans", "确认计划")} />
        </Row>
        <Row label={t("Step through plans", "按计划逐步推进")} detail={t("In a code task, when files keep changing and the plan has not moved, the next write waits until the current step is settled: its check passes, or the agent marks it or changes the plan. At most twice per step.", "代码任务里，文件一直在改、计划却没动时，下一次写文件前先把当前步骤收住：检查通过就打勾，否则让助手标完成或改计划。每步最多拦两次。") }>
          <Switch on={props.stepDriver} onChange={props.onStepDriver} label={t("Step through plans", "按计划逐步推进")} />
        </Row>
        <Row label={t("Step review", "逐步审查")} detail={t("Review completed plan steps before continuing. Auto uses a cloud reviewer for plans with at least four steps when the step changes more than 40 lines. On reviews any nonempty step diff.", "完成计划步骤后先审查再继续。自动：云端审查者、计划至少四步、这一步改动超过 40 行时审查。开启：这一步有改动就审查。") }>
          <Segmented label={t("Step review", "逐步审查")} value={props.stepReview} onChange={props.onStepReview}
            options={[["off", t("Off", "关闭")], ["auto", t("Auto", "自动")], ["on", t("On", "开启")]]} />
        </Row>
        <Row label={t("Chapter review", "章节编辑审查")} detail={t("In Write mode, review each completed chapter once for continuity and prose. Auto uses a cloud reviewer; On also uses a local reviewer. Review costs count toward the task limit.", "写作模式每章完成后分别审查事实与文风，各审一次。自动仅使用云端审查者；开启也使用本地审查者。审查计入任务花费上限。") }>
          <Segmented label={t("Chapter review", "章节编辑审查")} value={props.chapterReview} onChange={props.onChapterReview}
            options={[["off", t("Off", "关闭")], ["auto", t("Auto", "自动")], ["on", t("On", "开启")]]} />
        </Row>
        {props.cloud !== undefined && (
          <Row label={t("Allow cloud models", "允许云端模型")} detail={t("Let the agent move a task to a cloud model itself.", "允许助手自行把任务切换到云端模型。") }>
            <Switch on={props.cloud} onChange={props.onCloud} label={t("Allow cloud models", "允许云端模型")} />
          </Row>
        )}
        <Row label={t("Extend tasks making progress", "有进展时自动延长任务")} detail={t("At the step limit, ask for 50% more steps when there is progress. If unattended or unanswered for 60 seconds, extend automatically when on; otherwise stop. At most three times the original limit.", "达到步数上限且有进展时，询问是否增加原上限一半的步数。无人值守或 60 秒未回答时，开启则自动延长，关闭则停止；累计最多为原上限的三倍。") }>
          <Switch on={props.stepExtension} onChange={props.onStepExtension} label={t("Extend tasks making progress", "有进展时自动延长任务")} />
        </Row>
        <Row label={t("Step limit", "步数上限")} detail={t("Initial tool-call step limit (1–999). Progress can earn extensions up to three times this limit; stopping leaves notes to continue from.", "初始工具调用步数上限（1–999）。有进展时可延长至该上限的三倍；停止时留下续跑笔记。") }>
          <input className={`setting-number ${stepsValid ? "" : "invalid"}`} type="number" min={1} max={999} value={steps}
            aria-label={t("Step limit", "步数上限")} onChange={(e) => setSteps(e.target.value)}
            onBlur={() => (stepsValid ? props.onSteps(Number(steps)) : setSteps(String(props.steps)))}
            onKeyDown={(e) => e.key === "Enter" && stepsValid && props.onSteps(Number(steps))} />
        </Row>
        <Row label={t("Cost limit", "花费上限")} detail={t("US dollars one task may spend on cloud models, its sub-agents and reviews included; 0 means no limit. Each Continue has a limit of its own. Past 80% the agent is told to wrap up; at the limit it stops and leaves notes to continue from. Local models are free.", "一个任务在云端模型上最多花多少美元，含子助手和审查；0 表示不限。每次续跑单独计算额度。花到 80% 时提醒助手收尾，到上限时停下并留下续跑笔记。本地模型不计费。") }>
          <input className={`setting-number ${costValid ? "" : "invalid"}`} type="number" min={0} step={0.01} value={cost}
            aria-label={t("Cost limit", "花费上限")} onChange={(e) => setCost(e.target.value)}
            onBlur={() => (costValid ? props.onCost(Number(cost)) : setCost(String(props.cost)))}
            onKeyDown={(e) => e.key === "Enter" && costValid && props.onCost(Number(cost))} />
        </Row>
      </section>
      {(props.windowClose !== undefined || props.pet !== undefined) && (
        <section>
          <h3>{t("Desktop", "桌面")}</h3>
          {props.windowClose !== undefined && (
            <Row label={t("When closing the window", "关闭窗口时")}
              detail={t("The default exits Familiar when idle and asks while local work is active.", "默认在空闲时退出 Familiar，有本地任务或后台进程时询问。")}>
              <Segmented label={t("When closing the window", "关闭窗口时")} value={props.windowClose} onChange={props.onWindowClose}
                options={[["when_busy", t("Ask when busy", "有后台工作时询问")], ["tray", t("Always hide to tray", "总是缩到托盘")],
                  ["ask", t("Always ask", "每次询问")]]} />
            </Row>
          )}
          {props.pet !== undefined && (
            <Row label={t("Desktop pet", "桌宠")} detail={t("A small character on the desktop shows what the task is doing. More on the Desktop pet page.", "桌面小角色会显示任务状态。详情见「桌宠」。") }>
              <Switch on={props.pet} onChange={props.onPet} label={t("Desktop pet", "桌宠")} />
            </Row>
          )}
        </section>
      )}
      <section>
        <h3>{t("Devices", "设备")}</h3>
        <ShareRow />
        <Row label={t("See my other devices", "查看我的其他设备")}
          detail={t("A Devices pane at the bottom of the Projects view lists your other Tailscale devices that share. Off: no pane, and Familiar does not ask Tailscale about them. Folding the pane to one row stops the asking too.", "项目侧栏底部会列出已共享的 Tailscale 设备。关闭或折叠该面板会停止查询。") }>
          <Switch on={props.seeDevices} onChange={props.onSeeDevices} label={t("See my other devices", "查看我的其他设备")} />
        </Row>
        {props.onMachines && (
          <Row label={t("Other machines", "其他机器")} detail={t("Open a window on another computer over ssh, with its own models and projects.", "通过 SSH 打开另一台电脑上的 Familiar，使用该电脑的模型和项目。") }>
            <button onClick={props.onMachines}><Codicon name="remote" /> {t("Machines…", "机器…")}</button>
          </Row>
        )}
      </section>
    </div>
  );
}
