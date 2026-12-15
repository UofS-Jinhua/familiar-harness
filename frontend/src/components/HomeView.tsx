import { lazy, Suspense, useEffect, useRef, useState } from "react";
import { api, homeBackgroundUrl, type ChatRecord, type ProcessInfo, type ProjectEntry, type ProjectsView as ProjectsPayload } from "../api";
import { pollWhileVisible } from "../poll";
import { homeGreeting } from "../homeCalendar";
import { useLanguage, useText, type UiLanguage } from "../language";
import { startPaperScene, type SceneHandle } from "../paperScene";
import { Codicon } from "./Codicon";
import { confirmAction } from "./ConfirmDialog";
import { HomeDate, useHomeClock } from "./HomeCalendar";
import { basename } from "./ProjectMenu";
import { samePath } from "./Sidebar";

// The lunar calendar is a chunk of its own, fetched for the Chinese interface only. The date row does not wait
// for it: the lunar date joins the row, and the almanac appears under it, once the chunk is here.
const LunarDate = lazy(() => import("./HomeAlmanac").then((m) => ({ default: m.LunarDate })).catch(() => ({ default: () => <></> })));
const AlmanacBody = lazy(() => import("./HomeAlmanac").then((m) => ({ default: m.AlmanacBody })).catch(() => ({
  default: () => <section className="home-almanac" lang="zh-Hans" aria-label="今日黄历"><p>黄历暂不可用</p></section>,
})));

/** How the paper scene moves: animated or a still picture ("off": none, from before Blank was a scene). */
export type WallpaperMode = "animated" | "still" | "off";
/** The home page's background: the architectural ink sketch across the bottom (default), the paper theatre, or the
 *  user's own: one of their last five pictures, or none (a plain background). */
export type HomeScene = "sketch" | "paper" | "custom";

/** The architectural garden ink sketch across the bottom: dark ink on warm paper in the light theme, warm silver
 *  lines on charcoal in the dark one (CSS mask over a single transparent WebP). */
export function SketchScene() {
  return <div className="sketch-frame" aria-hidden="true"><div className="sketch-scene" /></div>;
}

/** The paper-theatre scene in the bottom-right corner (paperScene.ts): moonlit at night, ink and vermilion by day.
 *  Transparent, so it sits on the page; the pointer moves its layers apart, and clicks play with it. */
export function PaperScene({ dark, mode }: { dark: boolean; mode: WallpaperMode }) {
  const box = useRef<HTMLDivElement>(null);
  const handle = useRef<SceneHandle | null>(null);
  const on = mode !== "off";
  useEffect(() => {
    if (!on || !box.current) return;
    handle.current = startPaperScene(box.current, dark, mode === "still" ? "still" : "animated");
    return () => {
      handle.current?.destroy();
      handle.current = null;
    };
  }, [on]);
  useEffect(() => handle.current?.setDark(dark), [dark]);
  useEffect(() => handle.current?.setMotion(mode === "still" ? "still" : "animated"), [mode]);
  if (!on) return null;
  return <div className="paper-frame" aria-hidden="true"><div className="paper-scene" ref={box} /></div>;
}

/** The user's own picture behind the whole home page (Settings → General). */
function BackgroundImage({ name }: { name: string }) {
  const [url, setUrl] = useState("");
  useEffect(() => {
    let cancelled = false;
    homeBackgroundUrl(name).then((u) => !cancelled && setUrl(u), () => !cancelled && setUrl(""));
    return () => {
      cancelled = true;
    };
  }, [name]);
  return <div className="home-picture" aria-hidden="true" style={url ? { backgroundImage: `url("${url}")` } : undefined} />;
}

function when(timestamp: number, language: UiLanguage): string {
  const date = new Date(timestamp * 1000);
  return date.toDateString() === new Date().toDateString()
    ? date.toLocaleTimeString(language, { hour: "2-digit", minute: "2-digit" })
    : date.toLocaleDateString(language, { month: "short", day: "numeric" });
}

function uptime(seconds: number): string {
  const s = Math.round(seconds);
  if (s < 60) return `${s}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m`;
  return `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`;
}

/** What a process runs, without the shell around it: `bash -c "npm run dev"` reads as npm run dev. */
export function bareCommand(command: string): string {
  const inner = command.match(/(?:^|[\\/\s"])(?:ba|z)?sh(?:\.exe)?"?\s+(?:-\w+\s+)*-[a-z]*c\s+([\s\S]+)$/i)?.[1] ?? command;
  const bare = inner.trim().replace(/^(["'])([\s\S]*)\1$/, "$2");
  // A program named by its full path reads as its name: C:\...\python.exe -m http.server, /usr/bin/node app.js.
  const program = bare.match(/^"?(?:.*?[\\/])?([^\\/"]+?\.exe)"?(?=\s|$)/i) ?? bare.match(/^\/(?:[^\s/]+\/)*([^\s/]+)(?=\s|$)/);
  return program ? program[1] + bare.slice(program[0].length) : bare;
}

interface Place {
  entry: ProjectEntry;
  name: string;
  icon: string;
}

/**
 * The home page: what runs now (sessions in every project, the processes their commands left running), the
 * sessions touched last, and where to start; beside the paper scene, over the user's own picture, or on a plain
 * background. Choosing a
 * session opens it.
 */
export function HomeView({ dark, wallpaper, scene, background, sidebarOpen, projects, runningChat, recent, scratch, workDir, holidayRegions,
  onOpenSession, onNewSession, onNewChat, onOpenFolder, onProcesses, onSettings, onSessions }: {
  dark: boolean;
  wallpaper: WallpaperMode;
  scene: HomeScene;
  /** The picture shown with the custom scene; "": none, a plain background. */
  background: string;
  sidebarOpen: boolean;
  projects: ProjectsPayload | null;
  /** The chat this window's server runs a task of. */
  runningChat: string | null;
  recent: string[];
  scratch: string;
  /** The project new sessions open in. */
  workDir: string;
  holidayRegions: string[];
  onOpenSession: (folder: string, chatId: string) => void;
  onNewSession: () => void;
  onNewChat: () => void;
  onOpenFolder: () => void;
  onProcesses: () => void;
  onSettings: () => void;
  onSessions: () => void;
}) {
  const t = useText();
  const language = useLanguage();
  const [processes, setProcesses] = useState<ProcessInfo[] | null>(null);
  const [error, setError] = useState("");
  const [panels, setPanels] = useState(true);
  const [recentExpanded, setRecentExpanded] = useState(false);
  /** Recent sessions shown before "Expand" is asked for, and after. */
  const RECENT_SHOWN = 3, RECENT_EXPANDED = 8;
  const [stopping, setStopping] = useState<number | null>(null);
  const date = useHomeClock();
  const look = scene === "sketch" ? "sketch" : scene === "paper" ? "paper" : background ? "image" : "blank";

  // What the agent's commands left running, refreshed while the home page is shown and the window visible.
  useEffect(() => {
    let cancelled = false;
    const load = () => {
      api.processes().then((r) => { if (!cancelled) { setProcesses(r.processes); setError(""); } })
        .catch((e) => !cancelled && setError(String(e.message ?? e)));
    };
    load();
    const stop = pollWhileVisible(load, 3000);
    return () => {
      cancelled = true;
      stop();
    };
  }, []);

  const places: Place[] = [
    ...(projects?.projects ?? []).map((entry) => ({ entry, name: basename(entry.path), icon: "folder" })),
    ...(projects?.scratch ? [{ entry: projects.scratch, name: t("Scratch", "临时工作区"), icon: "note" }] : []),
    ...(projects?.chat ? [{ entry: projects.chat, name: t("Chat", "聊天"), icon: "comment-discussion" }] : []),
  ];
  const all = places.flatMap((place) => place.entry.chats.map((chat) => ({ chat, place })));
  const runsIn = (c: ChatRecord) => (c.id === runningChat ? "here" : c.running || "");
  const running = all.filter(({ chat }) => runsIn(chat));
  const idle = all.filter(({ chat }) => !runsIn(chat))
    .sort((a, b) => (b.chat.updated || b.chat.created) - (a.chat.updated || a.chat.created));
  const latest = idle.slice(0, recentExpanded ? RECENT_EXPANDED : RECENT_SHOWN);
  // Each tree once, by its head; the newest first (what a task just started is what one looks for).
  const tops = (processes ?? []).filter((p) => !p.parent || !(processes ?? []).some((q) => q.pid === p.parent))
    .sort((a, b) => b.started - a.started);
  // A tree is shown by its innermost process (the server a shell started, not the shell).
  const leafOf = (p: ProcessInfo): ProcessInfo => {
    const child = (processes ?? []).find((q) => q.parent === p.pid);
    return child ? leafOf(child) : p;
  };
  const portsOf = (p: ProcessInfo): number[] => [...new Set([
    ...p.ports, ...(processes ?? []).filter((q) => q.parent === p.pid).flatMap(portsOf)])].sort((a, b) => a - b);
  // A process of another Familiar on this computer (another data folder) names a session this one does not have.
  const known = (p: ProcessInfo) => !!p.chat_id && all.some(({ chat }) => chat.id === p.chat_id);
  const titleOf = (p: ProcessInfo) => p.chat_title
    || all.find(({ chat }) => chat.id === p.chat_id)?.chat.title || basename(p.folder) || t("a session", "会话");
  const currentName = workDir ? (samePath(workDir, scratch) ? t("Scratch", "临时工作区") : basename(workDir)) : "";
  // Where to start is in the side bar (New session, New chat, Open Folder) and the title bar's project menu. The
  // home page offers it only when those are out of reach: before any folder was opened, or with the side bar hidden.
  const startHere = !recent.some((path) => !samePath(path, scratch));
  // Cards with nothing to show are left out: the greeting already says nothing runs (a failed process list shows).
  const showRunning = running.length > 0;
  const showProcesses = tops.length > 0 || !!error;

  const stop = async (p: ProcessInfo) => {
    if (!(await confirmAction({ title: t(`Stop ${p.name}?`, `停止 ${p.name}？`), message: t("Everything it started is stopped too.", "它启动的子进程也会停止。"),
      confirmLabel: t("Stop", "停止"), danger: true }))) return;
    setStopping(p.pid);
    try {
      await api.stopProcesses({ pids: [p.pid] });
      setProcesses((list) => list && list.filter((q) => q.pid !== p.pid && q.parent !== p.pid));
    } catch (e: any) {
      setError(String(e.message ?? e));
    } finally {
      setStopping(null);
    }
  };

  const sessionRow = ({ chat, place }: { chat: ChatRecord; place: Place }, live: boolean) => {
    const name = chat.title || chat.last_task || t("(untitled)", "（无标题）");
    const status = live ? (runsIn(chat) === "here" ? t("running", "运行中") : t("running in another Familiar", "在另一个 Familiar 中运行"))
      : when(chat.updated || chat.created, language);
    return (
      <button key={chat.id} className="home-row" onClick={() => onOpenSession(place.entry.path, chat.id)}
        title={t(`Open "${name}" in ${place.name}`, `在 ${place.name} 中打开「${name}」`)}>
        <span className={`home-row-icon ${live ? "live" : ""}`}>
          {live ? <Codicon name="loading" spin /> : <Codicon name={place.icon === "comment-discussion" ? "comment" : "comment-discussion"} />}
        </span>
        <span className="home-row-text">
          <span className="home-row-title">{name}</span>
          <span className="home-row-meta">
            <Codicon name={place.icon} /> {place.name} · {status}
          </span>
        </span>
        <Codicon name="chevron-right" className="home-row-go" />
      </button>
    );
  };

  return (
    <div className={`home scene-${look} ${look === "blank" ? "no-wallpaper" : ""} ${panels ? "" : "panels-hidden"}`}>
      {look === "image" ? <BackgroundImage name={background} /> : look === "paper" ? <PaperScene dark={dark} mode={wallpaper} /> : look === "sketch" ? <SketchScene /> : null}
      <div className="home-scroll">
        <header className={`home-hero ${language === "en" ? "without-almanac" : ""}`}>
          <div className="home-welcome">
            <div className="home-greeting">
              <img src="icon.png" alt="" width={44} height={44} />
              <div className="home-hero-text">
                <h1>{homeGreeting(date.getHours(), language)}</h1>
                <p>
                  {running.length ? t(`${running.length} session${running.length === 1 ? "" : "s"} running`, `${running.length} 个会话正在运行`) : t("Nothing running", "暂无运行中的会话")}
                  {tops.length ? t(` · ${tops.length} background process${tops.length === 1 ? "" : "es"}`, ` · ${tops.length} 个后台进程`) : ""}
                </p>
              </div>
            </div>
          </div>
          <div className="home-hero-actions">
            {look !== "blank" && (
              <button className="home-chip" onClick={() => setPanels(!panels)} aria-pressed={!panels}
                title={panels ? t("Hide the panels to see the background", "隐藏面板，观赏背景") : t("Show the panels again", "恢复面板")}>
                <Codicon name={panels ? "eye" : "eye-closed"} /> {panels ? t("View", "观景") : t("Panels", "面板")}
              </button>
            )}
            <button className="home-chip" onClick={onSettings} title={t("Settings (Ctrl+,)", "设置 (Ctrl+,)")} aria-label={t("Settings", "设置")}>
              <Codicon name="settings-gear" />
            </button>
          </div>
          {panels && (
            <section className="home-today" aria-label={t("Today", "今日")}>
              <HomeDate date={date} regions={holidayRegions}>
                {language === "zh-Hans" && <Suspense fallback={null}><LunarDate date={date} /></Suspense>}
              </HomeDate>
              {language === "zh-Hans" && <Suspense fallback={null}><AlmanacBody date={date} /></Suspense>}
            </section>
          )}
          {panels && (startHere || !sidebarOpen) && (
            <nav className="home-start" aria-label={t("Start", "开始")}>
              {startHere ? (
                <button className="home-chip primary-chip" onClick={onOpenFolder}><Codicon name="folder-opened" /> {t("Open Folder…", "打开文件夹…")}</button>
              ) : workDir && !samePath(workDir, projects?.chat?.path ?? "") && (
                <button className="home-chip primary-chip" onClick={onNewSession} title={t(`Start a new session in ${currentName}`, `在 ${currentName} 中新建会话`)}>
                  <Codicon name="add" /> {t("New session", "新建会话")} <span className="home-chip-dim">{t(`in ${currentName}`, currentName)}</span>
                </button>
              )}
              <button className="home-chip" onClick={onNewChat} title={t("Talk, write, chart and draw, without a project", "无需打开项目即可聊天、写作、制图和绘画")}>
                <Codicon name="sparkle" /> {t("New chat", "新建聊天")}
              </button>
            </nav>
          )}
        </header>
        {panels && (
          <div className={`home-grid ${showRunning || showProcesses ? "" : "single"}`}>
            {showRunning && (
              <section className="home-card" aria-labelledby="home-running">
                <h2 id="home-running"><Codicon name="pulse" /> {t("Running sessions", "运行中的会话")}</h2>
                {running.slice(0, 6).map((item) => sessionRow(item, true))}
              </section>
            )}
            {showProcesses && (
            <section className="home-card" aria-labelledby="home-processes">
              <h2 id="home-processes">
                <Codicon name="server-process" /> {t("Background tasks", "后台任务")}
                <button className="home-link" onClick={onProcesses} title={t("Open the Running processes view", "打开运行进程视图")}>{t("Manage", "管理")}</button>
              </h2>
              {error && <p className="home-empty error"><Codicon name="error" /> {error}</p>}
              {tops.slice(0, 5).map((p) => (
                  <div key={p.pid} className="home-row process">
                    <span className="home-row-icon"><Codicon name="terminal" /></span>
                    <button className="home-row-text" disabled={!known(p)}
                      onClick={() => known(p) && onOpenSession(p.folder, p.chat_id)}
                      title={`${leafOf(p).command}\n${known(p) ? t(`Started by ${titleOf(p)}; click to open that session`, `由 ${titleOf(p)} 启动，点击打开该会话`)
                        : t("Started by another Familiar on this computer (its sessions are not listed here)", "由此电脑上的另一个 Familiar 启动")}`}>
                      <span className="home-row-title mono">{bareCommand(leafOf(p).command) || leafOf(p).name}</span>
                      <span className="home-row-meta">
                        {titleOf(p)} · {uptime(p.uptime)}
                        {portsOf(p).map((port) => <span key={port} className="home-port">:{port}</span>)}
                        {p.orphaned && <span className="home-port warn">{t("orphaned", "孤立进程")}</span>}
                      </span>
                    </button>
                    <button className="action" title={t(`Stop ${p.name} and what it started`, `停止 ${p.name} 及其子进程`)} aria-label={t(`Stop ${p.name}`, `停止 ${p.name}`)}
                      disabled={stopping === p.pid} onClick={() => void stop(p)}>
                      <Codicon name="debug-stop" />
                    </button>
                  </div>
                ))}
              {tops.length > 5 && <button className="home-link more" onClick={onProcesses}>{t(`${tops.length - 5} more…`, `另外 ${tops.length - 5} 个…`)}</button>}
            </section>
            )}
            <section className="home-card" aria-labelledby="home-recent">
              <div className="home-recent-head">
                <h2 id="home-recent"><Codicon name="history" /> {t("Recent sessions", "最近会话")}</h2>
                {idle.length > RECENT_SHOWN && (
                  <button className="home-link" aria-expanded={recentExpanded} aria-controls="home-recent-list"
                    onClick={() => setRecentExpanded(!recentExpanded)}>
                    {recentExpanded ? t("Collapse", "收起") : t("Expand", "展开")} <Codicon name={recentExpanded ? "chevron-up" : "chevron-down"} />
                  </button>
                )}
              </div>
              <div id="home-recent-list">
                {latest.length ? latest.map((item) => sessionRow(item, false)) : (
                  <p className="home-empty">{t("No sessions yet. Open a folder and describe a task, or start a chat.", "暂无会话。打开文件夹开始任务，或新建聊天。")}</p>
                )}
                {recentExpanded && idle.length > RECENT_EXPANDED && <button className="home-link more" onClick={onSessions}>{t("More…", "更多…")}</button>}
              </div>
            </section>
          </div>
        )}
      </div>
    </div>
  );
}
