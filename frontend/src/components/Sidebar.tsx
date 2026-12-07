import { useText } from "../language";
import { useContext, useEffect, useState, type ReactNode } from "react";
import { api, type ChatRecord, type PendingBranch, type ProjectEntry, type SubtaskSummary } from "../api";
import { ActionButton, ViewPane } from "./ActivityBar";
import { Codicon } from "./Codicon";
import { basename } from "./ProjectMenu";
import { SubStreamsContext, type SubStreams } from "./SubSession";
import { ProjectReveal } from "./Reveal";

/** A sub-agent run as the side bar names it: the first line of what it was asked, clipped. */
export function subtaskHeadline(task: string): string {
  const first = task.trim().split("\n")[0].replace(/\s+/g, " ");
  return first.length <= 72 ? first || "sub-agent" : `${first.slice(0, 71).trimEnd()}…`;
}

/** Where a chat's sub-sessions are shown, and how one is opened. */
interface SubSessionProps {
  /** Changes when a sub-agent starts or finishes anywhere: the open lists reload. */
  subtaskTick: number;
  /** The sub-agent run shown in the editor area, if any. */
  activeSubtask: string | null;
  onOpenSub: (project: string, chat: ChatRecord, subtask: SubtaskSummary) => void;
}

function when(timestamp: number): string {
  const date = new Date(timestamp * 1000);
  const today = new Date();
  return date.toDateString() === today.toDateString()
    ? date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })
    : date.toLocaleDateString([], { month: "short", day: "numeric" });
}

/** Paths from the server and from the folder picker may differ in case and separators on Windows. */
export function samePath(a: string, b: string): boolean {
  const norm = (p: string) => p.replace(/[\\/]+$/, "").replace(/\\/g, "/");
  return /^[a-z]:/i.test(a) ? norm(a).toLowerCase() === norm(b).toLowerCase() : norm(a) === norm(b);
}

/** Chats a project shows before "Show more"; the selected one is always shown. */
const SHOWN_CHATS = 5;

/** The Projects view: "New session" on top, then every project with its chats, like the side bar of Codex or Claude.
 *  Choosing a chat, or a project's own "+", in another project switches the window to it: Explorer, Source
 *  Control and the editor follow. */
export function ProjectsView({ projects, scratch, workDir, pending, selected, runningChat, collapsed,
  onToggle, onSelect, onNew, onDelete, onForget, onOpenFolder, onRefresh, onFiles, subtaskTick, activeSubtask, onOpenSub, devices }: SubSessionProps & {
  /** The Devices pane docked under the projects: the owner's other devices (DevicesSection); none when hidden. */
  devices?: ReactNode;
  projects: ProjectEntry[];
  scratch: ProjectEntry | null;
  workDir: string;
  /** The current project's chat branches (only the current folder's repository is read). */
  pending: PendingBranch[];
  selected: string | null;
  runningChat: string | null;
  collapsed: string[];
  onToggle: (path: string) => void;
  onSelect: (project: string, chatId: string) => void;
  onNew: (project: string) => void;
  onDelete: (chat: ChatRecord) => void;
  onForget: (project: string) => void;
  onOpenFolder: () => void;
  onRefresh: () => void;
  /** Show a project's files: it becomes the window's project and the Explorer opens. */
  onFiles: (project: string) => void;
}) {
  const t = useText();
  const groups: { entry: ProjectEntry; name: string; icon: string; scratch: boolean }[] = projects.map((entry) => (
    { entry, name: basename(entry.path), icon: "folder", scratch: false }));
  if (scratch && (scratch.chats.length > 0 || samePath(scratch.path, workDir))) {
    groups.push({ entry: scratch, name: "Scratch", icon: "note", scratch: true });
  }
  // A folder opened from outside the list (the -w option, the picker) shows up before the server lists it.
  if (workDir && !groups.some((g) => samePath(g.entry.path, workDir))) {
    groups.unshift({ entry: { path: workDir, chats: [] }, name: basename(workDir), icon: "folder", scratch: false });
  }
  return (
    <ViewPane title={t("Projects", "项目")} actions={<>
      <ActionButton icon="new-folder" title={t("Open Folder…", "打开文件夹…")} onClick={onOpenFolder} />
      <ActionButton icon="refresh" title={t("Refresh", "刷新")} onClick={onRefresh} />
    </>}>
      <div className="projects-split">
      {workDir && (
        // Where every chat app puts it: first in the list, always in reach, and named after the project it opens
        // in. (It used to be a row inside the current project, which moved as projects folded and reordered.)
        // Only the action: which project it opens in is the highlighted project in the tree below (and the title bar).
        <button className={`new-chat-top ${selected === null ? "active" : ""}`} onClick={() => onNew(workDir)}
          title={t(`Start a new session in ${groups.find((g) => samePath(g.entry.path, workDir))?.name ?? basename(workDir)}`, `在 ${groups.find((g) => samePath(g.entry.path, workDir))?.name ?? basename(workDir)} 中新建会话`)}>
          <Codicon name="add" />
          <span>{t("New session", "新建会话")}</span>
        </button>
      )}
      <div className="list chat-list projects-scroll" role="tree" aria-label={t("Projects and their sessions", "项目及会话")}>
        {groups.length === 0 && (
          <div className="view-empty">
            {t("No projects yet.", "暂无项目。")}
            <button className="primary wide" onClick={onOpenFolder}>{t("Open Folder", "打开文件夹")}</button>
          </div>
        )}
        {groups.map(({ entry, name, icon, scratch: isScratch }) => (
          <ProjectGroup key={entry.path} entry={entry} name={name} icon={icon} removable={!isScratch}
            current={samePath(entry.path, workDir)} open={!collapsed.some((c) => samePath(c, entry.path))}
            pending={samePath(entry.path, workDir) ? pending : null} selected={selected} runningChat={runningChat}
            onToggle={() => onToggle(entry.path)} onSelect={(id) => onSelect(entry.path, id)}
            onNew={() => onNew(entry.path)} onDelete={onDelete} onForget={() => onForget(entry.path)}
            onFiles={() => onFiles(entry.path)}
            subtaskTick={subtaskTick} activeSubtask={activeSubtask}
            onOpenSub={(chat, subtask) => onOpenSub(entry.path, chat, subtask)} />
        ))}
      </div>
      {devices}
      </div>
    </ViewPane>
  );
}

function ProjectGroup({ entry, name, icon, removable, current, open, pending, selected, runningChat,
  onToggle, onSelect, onNew, onDelete, onForget, onFiles, subtaskTick, activeSubtask, onOpenSub }: Omit<SubSessionProps, "onOpenSub"> & {
  onOpenSub: (chat: ChatRecord, subtask: SubtaskSummary) => void;
  entry: ProjectEntry;
  name: string;
  icon: string;
  removable: boolean;
  current: boolean;
  open: boolean;
  pending: PendingBranch[] | null;
  selected: string | null;
  runningChat: string | null;
  onToggle: () => void;
  onSelect: (chatId: string) => void;
  onNew: () => void;
  onDelete: (chat: ChatRecord) => void;
  onForget: () => void;
  onFiles: () => void;
}) {
  const t = useText();
  const [all, setAll] = useState(false);
  const chats = entry.chats;
  // A chat runs here (this window's server) or elsewhere (another Familiar on this computer, e.g. `fam run`).
  const runsIn = (c: ChatRecord): "here" | "elsewhere" | "" => (c.id === runningChat ? "here" : c.running || "");
  const runningChats = chats.filter((c) => runsIn(c));
  const selectedAt = current ? chats.findIndex((c) => c.id === selected) : -1;
  const shown = all ? chats.length : Math.max(SHOWN_CHATS, selectedAt + 1);
  // A running chat is always listed: past "Show N more", and under a folded project too.
  const visible = [...chats.slice(0, shown), ...chats.slice(shown).filter((c) => runsIn(c))];
  const pendingByChat = new Map((pending ?? []).map((p) => [p.chat_id, p]));
  return (
    <div className={`project-group ${current ? "current" : ""}`} role="treeitem" aria-expanded={open}>
      <div className="list-row project-row" role="button" tabIndex={0} title={entry.path}
        onClick={onToggle} onKeyDown={(e) => (e.key === "Enter" || e.key === " ") && onToggle()}>
        <Codicon name={open ? "chevron-down" : "chevron-right"} />
        <Codicon name={current && icon === "folder" ? "folder-opened" : icon} className="project-icon" />
        <span className="project-name">{name}</span>
        {runningChats.length > 0 && (
          <span className="project-running" title={t(`${runningChats.length === 1 ? "A task is" : `${runningChats.length} tasks are`} running in this project`, `此项目有 ${runningChats.length} 个任务正在运行`)}>
            <Codicon name="loading" spin />{t(" running", " 运行中")}{runningChats.length > 1 ? ` ×${runningChats.length}` : ""}
          </span>
        )}
        <span className="chat-actions" onClick={(e) => e.stopPropagation()}>
          <ProjectReveal path={entry.path} />
          <button className="action" title={t(`Show the files of ${name}`, `显示 ${name} 的文件`)} aria-label={t(`Show the files of ${name}`, `显示 ${name} 的文件`)} onClick={onFiles}>
            <Codicon name="files" />
          </button>
          <button className="action" title={t(`New session in ${name}`, `在 ${name} 中新建会话`)} aria-label={t(`New session in ${name}`, `在 ${name} 中新建会话`)} onClick={onNew}>
            <Codicon name="add" />
          </button>
          {removable && !current && (
            <button className="action" title={t("Remove from this list (its sessions are kept; opening the folder brings it back)", "从列表移除，保留会话。重新打开文件夹即可恢复。")}
              aria-label={t(`Remove ${name} from the list`, `从列表移除 ${name}`)} onClick={onForget}>
              <Codicon name="close" />
            </button>
          )}
        </span>
      </div>
      {open && (
        <div role="group">
          {visible.map((chat) => (
            <ChatRow key={chat.id} chat={chat} selected={current && selected === chat.id} running={runsIn(chat)}
              branch={pending ? pendingByChat.get(chat.id) ?? null : undefined} onSelect={() => onSelect(chat.id)}
              onDelete={() => onDelete(chat)} subtaskTick={subtaskTick} activeSubtask={activeSubtask}
              onOpenSub={(subtask) => onOpenSub(chat, subtask)} />
          ))}
          {chats.length > SHOWN_CHATS && (
            <button className="list-row chat-row more-chats" onClick={() => setAll(!all)}>
              <span>{all ? "Show less" : `Show ${chats.length - visible.length} more`}</span>
            </button>
          )}
        </div>
      )}
      {!open && runningChats.length > 0 && (
        <div role="group">
          {runningChats.map((chat) => (
            <ChatRow key={chat.id} chat={chat} selected={current && selected === chat.id} running={runsIn(chat)}
              branch={pending ? pendingByChat.get(chat.id) ?? null : undefined} onSelect={() => onSelect(chat.id)}
              onDelete={() => onDelete(chat)} subtaskTick={subtaskTick} activeSubtask={activeSubtask}
              onOpenSub={(subtask) => onOpenSub(chat, subtask)} />
          ))}
        </div>
      )}
    </div>
  );
}

export function ChatRow({ chat, selected, running, branch, onSelect, onDelete, subtaskTick, activeSubtask, onOpenSub }:
  Omit<SubSessionProps, "onOpenSub"> & {
  onOpenSub: (subtask: SubtaskSummary) => void;
  chat: ChatRecord;
  selected: boolean;
  /** "here": this window's server runs a task of it; "elsewhere": another Familiar on this computer does. */
  running: "here" | "elsewhere" | "";
  /** The chat's open branch; undefined when this project's repository was not read (not the current one). */
  branch: PendingBranch | null | undefined;
  onSelect: () => void;
  onDelete: () => void;
}) {
  const t = useText();
  // Sub-sessions stay folded until asked for: the chat list shows the chats themselves.
  const [expanded, setExpanded] = useState(false);
  const streams = useContext(SubStreamsContext);
  const hasSubs = chat.subtask_count > 0 || running === "here";
  return (
    <>
    <div role="treeitem" aria-selected={selected} aria-expanded={hasSubs ? expanded : undefined} tabIndex={0}
      className={`list-row chat-row ${selected ? "selected" : ""}`}
      onClick={onSelect} onKeyDown={(e) => e.key === "Enter" && onSelect()}>
      {hasSubs ? (
        <button className="action chat-twistie" aria-label={expanded ? t("Hide sub-agents", "隐藏子 agent") : t("Show sub-agents", "显示子 agent")}
          title={expanded ? t("Hide sub-agents", "隐藏子 agent") : t(`Show sub-agents${chat.subtask_count ? ` (${chat.subtask_count})` : ""}`, `显示子 agent${chat.subtask_count ? `（${chat.subtask_count}）` : ""}`)}
          onClick={(e) => { e.stopPropagation(); setExpanded(!expanded); }}>
          <Codicon name={expanded ? "chevron-down" : "chevron-right"} />
        </button>
      ) : running ? (
        <span className="chat-twistie"><Codicon name="loading" spin title={t("running in another Familiar on this computer", "正在此电脑的另一个 Familiar 中运行")} /></span>
      ) : <span className="chat-twistie" />}
      <span className="chat-text">
        <span className="chat-title">{chat.title || chat.last_task || "(untitled)"}</span>
        <span className="chat-meta">
          {running === "here" && <span className="chip running">{t("running", "运行中")}</span>}
          {running === "elsewhere" && (
            <span className="chip running" title={t("Another Familiar on this computer runs it, e.g. `fam run` in a terminal; open the session to see its steps so far", "正在此电脑的另一个 Familiar 中运行，例如终端中的 fam run。打开会话可查看进度。")}>
              {t("running elsewhere", "在其他窗口运行")}
            </span>
          )}
          {!running && chat.last_verdict === "failing" && (
            <span className="chip warn" title={t("The last task was reported done, but a check it ran was still failing", "上一个任务报告完成，但它跑过的检查仍然失败")}>
              {t("checks failing", "检查失败")}
            </span>
          )}
          {!running && chat.last_verdict === "unverified" && (
            <span className="chip muted" title={t("The last task was reported done; no check confirms the files as they are now", "上一个任务报告完成，但没有检查确认当前的文件")}>
              {t("not verified", "未验证")}
            </span>
          )}
          {!running && chat.last_verdict === "citation problems" && (
            <span className="chip warn">{t("citation problems", "引用有问题")}</span>
          )}
          {when(chat.updated || chat.created)} · {chat.task_count}{t(" task", " 任务")}{chat.task_count === 1 ? "" : "s"}
          {branch ? (
            <span className="chip branch" title={`${branch.branch} ← ${branch.base}`}>
              <Codicon name="git-branch" /> {branch.commits}
            </span>
          ) : branch === null && chat.branch ? <span className="chip muted" title={chat.branch}>{t("closed", "已关闭")}</span> : null}
        </span>
      </span>
      {!running && (
        <span className="chat-actions">
          <button className="action" title={t("Delete Session", "删除会话")} aria-label={t("Delete this session", "删除此会话")}
            onClick={(e) => { e.stopPropagation(); onDelete(); }}>
            <Codicon name="trash" />
          </button>
        </span>
      )}
    </div>
    {expanded && <SubtaskList chatId={chat.id} tick={subtaskTick} streams={streams} active={activeSubtask} onOpen={onOpenSub} />}
    </>
  );
}

function SubtaskList({ chatId, tick, streams, active, onOpen }: {
  chatId: string;
  tick: number;
  streams: SubStreams;
  active: string | null;
  onOpen: (subtask: SubtaskSummary) => void;
}) {
  const t = useText();
  const [list, setList] = useState<SubtaskSummary[] | null>(null);
  useEffect(() => {
    let cancelled = false;
    api.subtasks(chatId).then((l) => !cancelled && setList(l)).catch(() => !cancelled && setList([]));
    return () => {
      cancelled = true;
    };
  }, [chatId, tick]);
  if (list === null) return <div className="list-row subtask-row dim">{t("Loading…", "正在加载…")}</div>;
  if (list.length === 0) return <div className="list-row subtask-row dim">{t("No sub-agents yet", "暂无子助手")}</div>;
  return (
    <div role="group">
      {list.map((s) => {
        const stream = streams.get(s.id);
        const running = stream ? !stream.finished : false;
        return (
          <div key={s.id} role="treeitem" aria-selected={active === s.id} tabIndex={0} title={s.task}
            className={`list-row subtask-row ${active === s.id ? "selected" : ""}`}
            onClick={() => onOpen(s)} onKeyDown={(e) => e.key === "Enter" && onOpen(s)}>
            <span className="chat-icon">
              {running ? <Codicon name="loading" spin title={t("running", "运行中")} />
                : <Codicon name="type-hierarchy-sub" className={s.success === false ? "subtask-failed" : ""} />}
            </span>
            <span className="subtask-title">{subtaskHeadline(s.task)}</span>
            <span className="subtask-meta">{running ? "running" : s.finished ? `${s.steps} steps` : ""}</span>
          </div>
        );
      })}
    </div>
  );
}

/**
 * The Explorer's top section: the current project's sessions, so its files and its sessions are in view together
 * (and one click apart). Folds like any view section; the fold is remembered.
 */
export function SessionsSection({ entry, name, pending, selected, runningChat, open, onOpenChange, onSelect, onNew, onAll,
  onDelete, subtaskTick, activeSubtask, onOpenSub }: SubSessionProps & {
  entry: ProjectEntry;
  name: string;
  pending: PendingBranch[];
  selected: string | null;
  runningChat: string | null;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onSelect: (chatId: string) => void;
  onNew: () => void;
  /** Every project and its sessions: the Projects list. */
  onAll: () => void;
  onDelete: (chat: ChatRecord) => void;
}) {
  const t = useText();
  const [all, setAll] = useState(false);
  const chats = entry.chats;
  const runsIn = (c: ChatRecord): "here" | "elsewhere" | "" => (c.id === runningChat ? "here" : c.running || "");
  const selectedAt = chats.findIndex((c) => c.id === selected);
  const shown = all ? chats.length : Math.max(SHOWN_CHATS, selectedAt + 1);
  const visible = [...chats.slice(0, shown), ...chats.slice(shown).filter((c) => runsIn(c))];
  const pendingByChat = new Map(pending.map((p) => [p.chat_id, p]));
  const running = chats.filter((c) => runsIn(c)).length;
  const toggle = () => onOpenChange(!open);
  return (
    <section className={`view-section sessions-section ${open ? "open" : ""}`}>
      <div className="section-head" role="button" tabIndex={0} aria-expanded={open} title={entry.path}
        onClick={toggle} onKeyDown={(e) => (e.key === "Enter" || e.key === " ") && toggle()}>
        <Codicon name={open ? "chevron-down" : "chevron-right"} />
        <span className="section-name">{t("Sessions · ", "会话 · ")}{name}</span>
        {running > 0 && <span className="project-running" title={t("Tasks running in this project", "此项目正在运行的任务")}><Codicon name="loading" spin /> {running}</span>}
        {chats.length > 0 && <span className="count-badge">{chats.length}</span>}
        <div className="section-actions" onClick={(e) => e.stopPropagation()}>
          <ActionButton icon="add" title={t(`New session in ${name}`, `在 ${name} 中新建会话`)} onClick={onNew} />
          <ActionButton icon="list-tree" title={t("All projects and their sessions", "所有项目及会话")} onClick={onAll} />
        </div>
      </div>
      {open && (
        <div className="section-body sessions-body" role="tree" aria-label={t(`Sessions of ${name}`, `${name} 的会话`)}>
          <button className={`list-row chat-row new-session-row ${selected === null ? "selected" : ""}`} onClick={onNew}>
            <span className="chat-twistie"><Codicon name="add" /></span>
            <span className="chat-text"><span className="chat-title">{t("New session", "新建会话")}</span></span>
          </button>
          {visible.map((chat) => (
            <ChatRow key={chat.id} chat={chat} selected={selected === chat.id} running={runsIn(chat)}
              branch={pendingByChat.get(chat.id) ?? null} onSelect={() => onSelect(chat.id)}
              onDelete={() => onDelete(chat)} subtaskTick={subtaskTick} activeSubtask={activeSubtask}
              onOpenSub={(subtask) => onOpenSub(entry.path, chat, subtask)} />
          ))}
          {chats.length > SHOWN_CHATS && (
            <button className="list-row chat-row more-chats" onClick={() => setAll(!all)}>
              <span>{all ? "Show less" : `Show ${chats.length - visible.length} more`}</span>
            </button>
          )}
        </div>
      )}
    </section>
  );
}
