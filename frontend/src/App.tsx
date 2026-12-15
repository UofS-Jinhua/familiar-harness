import { useCallback, useEffect, useLayoutEffect, useMemo, useReducer, useRef, useState } from "react";
import {
  api, connect, desktopPickFolder, desktopQuit, INITIAL_DIR, REMOTE_NAME,
  type AttachmentInfo, type AutoKept, type ChatRecord, type WorkLocation, type FileSource, type ImageServiceView, type ModelsPayload, type RemoteInfo,
  type ProjectsView as ProjectsPayload, type RecentFolders, type RemotesView, type RepoState, type Socket, type TaskRecord,
} from "./api";
import { ActivityBar, type MenuEntry, type SideView, ViewPane, type WorkspaceArea } from "./components/ActivityBar";
import { ApprovalDialog, type ApprovalRequest } from "./components/ApprovalDialog";
import { AttachmentViewer } from "./components/Attachments";
import { ChatHeader, type NewChatOptions } from "./components/ChatHeader";
import { ChatView } from "./components/ChatView";
import { Codicon } from "./components/Codicon";
import { Composer } from "./components/Composer";
import { OpenSubSessionContext, SubStreamsContext, subStreamsReducer } from "./components/SubSession";
import { ConfirmHost, confirmAction } from "./components/ConfirmDialog";
import { GitInitDialog } from "./components/GitInitDialog";
import { ReviewMenu, reviewerFor, suggestsCloudReviewer } from "./components/ReviewMenu";
import { HomeView, PaperScene, SketchScene, type HomeScene, type WallpaperMode } from "./components/HomeView";
import { ImageGenMenu } from "./components/ImageGenMenu";
import { EditorGroup } from "./components/EditorGroup";
import { FileTree } from "./components/FileTree";
import { FolderPicker } from "./components/FolderPicker";
import { MachinesDialog, SshPromptDialog, STATE_LABEL } from "./components/Machines";
import { ModelDot, MODEL_GROUPS, modelDetails, modelGroup } from "./components/ModelPicker";
import { ModelMenu, effortLabel } from "./components/ModelMenu";
import { ModelsDialog, type SettingsTab } from "./components/ModelsDialog";
import { DEVICES_HEIGHT, DevicesSection, type RemoteChat } from "./components/DevicesSection";
import { MonitorCapsule } from "./components/MonitorView";
import { ProcessesView } from "./components/ProcessesView";
import { RemoteChatView } from "./components/RemoteChatView";
import { basename, ProjectMenu } from "./components/ProjectMenu";
import { QuestionDialog, type Question } from "./components/QuestionDialog";
import { filterItems, QuickInput, type QuickItem, type QuickSource } from "./components/QuickInput";
import { Sash } from "./components/Sash";
import { ScmView } from "./components/ScmView";
import { ProjectsView, samePath, SessionsSection, subtaskHeadline } from "./components/Sidebar";
import { AGENT_MODES, MODE_DETAILS, MODE_NAMES, type AgentMode, StatusBar } from "./components/StatusBar";
import { COST } from "./components/GeneralSettings";
import { TitleBar } from "./components/TitleBar";
import { OpenFileContext } from "./components/ToolCard";
import { RevealContext } from "./components/Reveal";
import { Transcript, type TaskView } from "./components/Transcript";
import { treePath, withTab, type EditorTab, type OpenOptions, type TabKind } from "./editorTabs";
import { dirnameOf, fileIcon } from "./fileIcons";
import { fuzzyPath } from "./fuzzy";
import { calendarRegions } from "./homeCalendar";
import { LanguageContext, useText, type UiLanguage } from "./language";
import { applyTheme, useDark, type ThemeChoice } from "./theme";
import { liveReducer } from "./live";
import { pollWhileVisible } from "./poll";
import { pendingRequests, stopStage, taskAttachments } from "./timeline";

type QuickKind = "palette" | "models" | "machines" | "recent" | "theme" | "steps" | "cost" | "mode";

function readSetting<T>(key: string, fallback: T): T {
  try {
    const raw = localStorage.getItem(key);
    return raw === null ? fallback : (JSON.parse(raw) as T);
  } catch {
    return fallback;
  }
}

/** What the idle check did, for the notification: the kept sessions, and those left for the user. */
function autoKeptText(kept: AutoKept, text: (english: string, chinese: string) => string): string {
  const titles = (status: string) => kept.items.filter((i) => i.status === status).map((i) => i.title || i.branch);
  const done = titles("kept");
  const local = titles("local");
  const lines = [];
  if (done.length) lines.push(text(`Kept ${done.length} idle worktree${done.length === 1 ? "" : "s"} (the branches stay; the next task makes the folder again): ${done.join(", ")}`,
    `已自动保留 ${done.length} 个闲置的工作区（分支还在，再发任务会重新建出文件夹）：${done.join("、")}`));
  if (local.length) lines.push(text(`Left ${local.length} idle worktree${local.length === 1 ? "" : "s"} alone because of files only they have (Settings → Workspaces and snapshots): ${local.join(", ")}`,
    `${local.length} 个闲置的工作区有只在本地的文件，没有处理（设置 → 工作区与快照）：${local.join("、")}`));
  return lines.join("\n");
}

function writeSetting(key: string, value: unknown): void {
  try {
    localStorage.setItem(key, JSON.stringify(value));
  } catch {
    /* storage unavailable */
  }
}

export function App() {
  // The folder named in the address, or else the one opened last (the server keeps that list: the desktop
  // window's port changes on every start, and the page's own storage with it).
  const [workDir, setWorkDir] = useState<string>(INITIAL_DIR);
  const [recent, setRecent] = useState<RecentFolders | null>(null);
  const [repo, setRepo] = useState<RepoState | null>(null);
  const [models, setModels] = useState<ModelsPayload | null>(null);
  // Every project and its chats, for the side bar; the current project's chats come from it.
  const [projectList, setProjectList] = useState<ProjectsPayload | null>(null);
  const [selected, setSelected] = useState<string | null>(null);
  // The home page in the main area: what runs everywhere, recent sessions, where to start. The window opens on
  // it unless the address names a folder; choosing a session, a new session or a chat leaves it.
  const [homeOpen, setHomeOpen] = useState(!INITIAL_DIR);
  useEffect(() => { if (selected !== null) setHomeOpen(false); }, [selected]);
  const [stored, setStored] = useState<TaskRecord[]>([]);
  const [live, dispatchLive] = useReducer(liveReducer, null);
  // Sub-agents' own events as they happen, for a sub-session open in the editor area.
  const [subStreams, dispatchSub] = useReducer(subStreamsReducer, new Map());
  const [running, setRunning] = useState<string | null>(null);
  /** This page sent the first task of a new session and the server has not yet named its chat ("accepted"). */
  const [startingNew, setStartingNew] = useState(false);
  // Stop was clicked: the button greys out at once, before the task's own "stop" event comes back.
  const [stopSent, setStopSent] = useState(false);
  const [approval, setApproval] = useState<ApprovalRequest | null>(null);
  const [question, setQuestion] = useState<Question | null>(null);
  const [online, setOnline] = useState(false);
  // What the page remembers between starts. It lives on the server: the desktop window opens on a new port
  // every time and browser storage is per origin, so the page's own storage cannot carry anything over.
  const [settings, setSettings] = useState<Record<string, any>>(() => {
    const cached = readSetting("fam-settings", {});
    const root = document.documentElement;
    return root.dataset.appearance === "server"
      ? { ...cached, theme: root.dataset.theme, language: root.lang }
      : cached;
  });
  const [settingsReady, setSettingsReady] = useState(false);
  const restoredWorkspace = useRef(false);
  const workspacePositions = useRef<Partial<Record<WorkspaceArea, { path: string; selected: string | null }>>>({});
  const [options, setOptions] = useState<NewChatOptions>({ location: "branch", base: "" });
  const [gitInitOpen, setGitInitOpen] = useState(false);
  // The editor area: its tabs, the one shown, and whether the area is open at all.
  const [tabs, setTabs] = useState<EditorTab[]>([]);
  const [activeTab, setActiveTab] = useState<string | null>(null);
  const [editorOpen, setEditorOpen] = useState(false);
  /** The monitor's panel under its capsule in the title bar. */
  const [monitorOpen, setMonitorOpen] = useState(false);
  // A pane's width while its sash is dragged; the settings keep it once let go.
  const [dragWidth, setDragWidth] = useState<{ sidebar?: number; editor?: number }>({});
  // The window's width: the panes' limits depend on it, so a resized window must lay them out again.
  const [windowWidth, setWindowWidth] = useState(window.innerWidth);
  useEffect(() => {
    const resized = () => setWindowWidth(window.innerWidth);
    window.addEventListener("resize", resized);
    return () => window.removeEventListener("resize", resized);
  }, []);
  const [quick, setQuick] = useState<{ kind: QuickKind; initial: string } | null>(null);
  const [toastHidden, setToastHidden] = useState(false);
  // With a chat selected that has its own branch, Files shows that branch's files unless the user says otherwise.
  const [filesFromChat, setFilesFromChat] = useState(true);
  const [pickerOpen, setPickerOpen] = useState(false);
  // The Settings dialog and the page it shows (null: closed).
  const [settingsTab, setSettingsTab] = useState<SettingsTab | null>(null);
  const setModelsOpen = (open: boolean) => setSettingsTab(open ? "models" : null);
  const [processCount, setProcessCount] = useState(0);
  // A chat on another device shown in the main area instead of this device's (docs/devices.md).
  const [remoteChat, setRemoteChat] = useState<RemoteChat | null>(null);
  useEffect(() => { if (selected !== null) setRemoteChat(null); }, [selected]);
  useEffect(() => { if (remoteChat) setHomeOpen(false); }, [remoteChat]);
  const [sharing, setSharing] = useState<{ address: string; watchers: string[] } | null>(null);
  // The status bar's count of what the agent's commands left running; the dialog refreshes it faster while open.
  useEffect(() => {
    const poll = () => {
      api.processes().then((r) => setProcessCount(r.processes.length)).catch(() => {});
      api.share().then((s) => setSharing(s.enabled && s.listening ? { address: s.address, watchers: s.watchers.map((w) => w.device) } : null))
        .catch(() => {});
    };
    poll();
    return pollWhileVisible(poll, 5000);
  }, []);
  const [viewing, setViewing] = useState<AttachmentInfo | null>(null);
  /** An example chosen on the empty Chat page, on its way into the message box. */
  const [suggestion, setSuggestion] = useState<{ text: string; n: number } | null>(null);
  const [files, setFiles] = useState<string[]>([]);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState<AutoKept | null>(null); // idle worktrees the server kept (H29)
  useEffect(() => {  // a check that ran before this page opened is shown once
    api.autoKept().then((kept) => {
      if (kept.at && kept.at > readSetting("fam-auto-kept-seen", 0)) {
        setNotice(kept);
        writeSetting("fam-auto-kept-seen", kept.at);
      }
    }).catch(() => undefined);
  }, []);
  // A message the server turned down (busy, a model error): the notification offers to send it again.
  const [resend, setResend] = useState<{ error: string; text: string; attachments: AttachmentInfo[] } | null>(null);
  const unsent = useRef<{ text: string; attachments: AttachmentInfo[] } | null>(null);
  const [refreshTick, setRefreshTick] = useState(0);
  // Keep the status bar in sync with saved image settings.
  const [imageTick, setImageTick] = useState(0);
  const [imageService, setImageService] = useState<ImageServiceView | null>(null);
  useEffect(() => {
    let current = true;
    api.images().then((images) => { if (current) setImageService(images); }).catch(() => {});
    return () => { current = false; };
  }, [imageTick]);
  const [imageMenu, setImageMenu] = useState<number | null>(null);
  const [imageSaving, setImageSaving] = useState(false);
  const changeImages = async (changes: { paused?: boolean; model?: string }) => {
    if (imageSaving) return;
    setImageSaving(true);
    try {
      setImageService(await api.changeImages(changes));
    } catch (e) {
      setError(String(e instanceof Error ? e.message : e));
      setToastHidden(false);
      setImageTick((tick) => tick + 1);
    } finally {
      setImageSaving(false);
    }
  };
  // Bumped when a sub-agent starts or finishes: the side bar's sub-session lists and counts reload.
  const [subtaskTick, setSubtaskTick] = useState(0);
  const [remotes, setRemotes] = useState<RemotesView | null>(null);
  const [switching, setSwitching] = useState<string | null>(null);
  const [modelMenu, setModelMenu] = useState(false);  // the status bar's model menu, with the thinking effort
  const [reviewMenu, setReviewMenu] = useState<number | null>(null);  // the Review menu's right edge, when open
  const [machinesOpen, setMachinesOpen] = useState(false);
  // Only the desktop app's own server says so: a machine's UI shown in this window lists that machine's folders.
  const [nativeDialogs, setNativeDialogs] = useState(false);
  const [windowCloseSettings, setWindowCloseSettings] = useState(false);
  const [revealLabel, setRevealLabel] = useState("");
  const switchingRef = useRef(switching);
  switchingRef.current = switching;
  const socket = useRef<Socket | null>(null);
  const selectedRef = useRef(selected);
  selectedRef.current = selected;

  const refresh = useCallback(() => setRefreshTick((t) => t + 1), []);
  // What was changed here before the stored settings arrived: newer than what they hold (null once they did).
  const earlyChanges = useRef<Record<string, unknown> | null>({});
  /** Change settings: shown at once, cached for this window, and stored for the next start. */
  const remember = useCallback((values: Record<string, unknown>) => {
    if (earlyChanges.current) Object.assign(earlyChanges.current, values);
    setSettings((current) => {
      const next = { ...current, ...values };
      writeSetting("fam-settings", next);
      return next;
    });
    api.putSettings(values).catch(() => undefined);
  }, []);
  const loadModels = useCallback(() => {
    api.models().then(setModels).catch((e) => setError(String(e.message ?? e)));
  }, []);
  // A machine's own page lists no machines of its own: this computer's app is the one holding the ssh tunnels.
  // A machine closed for someone else listening on its ports is said out loud: the page may have been on
  // that machine's UI when it happened, so its event never reached this one.
  const loadRemotes = useCallback(() => {
    if (!REMOTE_NAME) api.remotes().then((view) => {
      setRemotes(view);
      const refused = view.remotes.filter((m) => m.refused);
      if (refused.length) setError(refused.map((m) => `${m.name}: ${m.detail}`).join("; "));
    }).catch(() => undefined);
  }, []);

  /** Show a connected machine's Familiar in this window; the browser history is the way back. */
  const openMachine = useCallback((machine: RemoteInfo) => {
    setSwitching(null);
    if (!machine.ui_url) {
      setError(`Connected to ${machine.name}. It has no UI command, so only its ports are forwarded.`);
      return;
    }
    window.location.assign(`${machine.ui_url}&remote=${encodeURIComponent(machine.name)}`);
  }, []);

  // Event stream.
  useEffect(() => {
    const s = connect((batch) => {
      dispatchLive(batch);
      dispatchSub(batch);
      for (const e of batch) {
        switch (e.type) {
          case "hello": {
            loadRemotes(); // after a reload or reconnect: ssh may be waiting for a password
            setNativeDialogs(Boolean(e.state?.native_dialogs) && !REMOTE_NAME);
            setWindowCloseSettings(Boolean(e.state?.window_close_settings) && !REMOTE_NAME);
            api.state().then((s) => setRevealLabel(s.reveal && !REMOTE_NAME ? s.reveal_label : ""))
              .catch(() => setRevealLabel(""));
            setRunning(e.state?.busy ? e.state.chat_id : null);
            // A reload (or a reconnect) must not lose a dialog the agent is waiting on.
            const waiting = pendingRequests(e.backlog ?? []);
            setApproval(waiting.approval);
            setQuestion(waiting.question);
            break;
          }
          case "subtask_start":
          case "subtask_finish":
            setSubtaskTick((t) => t + 1);
            break;
          case "task_started":
            setRunning(e.chat_id);
            setStopSent(false);
            break;
          case "accepted":
            unsent.current = null;
            setStartingNew(false);
            if (selectedRef.current === null) setSelected(e.chat_id);
            refresh();
            break;
          case "task_finished":
            window.dispatchEvent(new Event("familiar-memory-changed"));
            setRunning(null);
            setStartingNew(false);
            setStopSent(false);
            setApproval(null);
            setQuestion(null);
            refresh();
            break;
          case "remembered":
            window.dispatchEvent(new Event("familiar-memory-changed"));
            break;
          case "approval_request":
            setApproval({ id: e.id, command: e.command, reason: e.reason, kind: e.kind, expires_at: e.expires_at });
            break;
          case "approval_resolved":
            setApproval((current) => (current?.id === e.id ? null : current));
            break;
          case "question_request":
            setQuestion({ id: e.id, question: e.question, options: e.options ?? [] });
            break;
          case "question_resolved":
            setQuestion((current) => (current?.id === e.id ? null : current));
            break;
          case "repo":
          case "chat_title":
            refresh();
            break;
          case "worktrees_kept":
            setNotice({ at: e.at, items: e.items ?? [] });
            writeSetting("fam-auto-kept-seen", e.at);
            break;
          case "settings": // changed elsewhere: another window, or the desktop app's tray menu
            setSettings((current) => {
              const next = { ...current };
              for (const [key, value] of Object.entries(e.values ?? {})) {
                if (value === null) delete next[key];
                else next[key] = value;
              }
              writeSetting("fam-settings", next);
              return next;
            });
            break;
          case "remote_status": {
            const machine = { name: e.name, state: e.state, detail: e.detail, ui_url: e.ui_url,
              refused: e.refused } as Partial<RemoteInfo>;
            setRemotes((view) => view && {
              ...view, remotes: view.remotes.map((m) => (m.name === e.name ? { ...m, ...machine } : m)),
            });
            if (e.name === switchingRef.current) {
              if (e.state === "connected") openMachine({ ...(machine as RemoteInfo) });
              if (e.state === "failed" || e.state === "disconnected") {
                setSwitching(null); // stay on this computer: the login failed or was cancelled
                if (e.state === "failed" && !e.refused) setError(`${e.name}: ${e.detail}`);
              }
            }
            if (e.refused) setError(`${e.name}: ${e.detail}`);
            break;
          }
          case "ssh_prompt":
            setRemotes((view) => view && {
              ...view, prompts: [...view.prompts.filter((p) => p.id !== e.id),
                { id: e.id, remote: e.remote, prompt: e.prompt, kind: e.kind }],
            });
            break;
          case "ssh_prompt_resolved":
            setRemotes((view) => view && { ...view, prompts: view.prompts.filter((p) => p.id !== e.id) });
            break;
          case "error":
            if (!e.chat_id) {
              setError(e.message);
              // The reply to a run: it was not started.
              setResend(unsent.current && { error: e.message, ...unsent.current });
              unsent.current = null;
            }
            break;
        }
      }
    }, setOnline);
    socket.current = s;
    return () => s.close();
  }, [refresh, loadRemotes, openMachine]);

  useEffect(loadModels, [loadModels]);

  useEffect(() => {
    api.settings().then((stored) => {
      // A click before they arrived (closing the side bar at once, say) is not undone by them.
      const next = { ...stored, ...earlyChanges.current };
      setSettings(next);
      writeSetting("fam-settings", next);
    }).catch(() => undefined).finally(() => {
      earlyChanges.current = null;
      setSettingsReady(true);
    });
  }, []);

  useEffect(() => {
    const known = INITIAL_DIR ? api.openFolder(INITIAL_DIR).catch(() => api.recent()) : api.recent();
    known.then((r) => {
      setRecent(r);
      if (!INITIAL_DIR && r.folders.length) setWorkDir((dir) => dir || r.folders[0]);
    }).catch(() => setRecent({ folders: [], scratch: "" }));
  }, []);

  // Every project's chats, for the side bar. Polled, like the folder's status below.
  useEffect(() => {
    let cancelled = false;
    const load = () => api.projects().then((p) => !cancelled && setProjectList(p)).catch(() => undefined);
    load();
    const stop = pollWhileVisible(load, 10000);
    return () => {
      cancelled = true;
      stop();
    };
  }, [refreshTick, subtaskTick]);

  // Folder-level data: branch status. Polled so branch switches made outside the app show up.
  useEffect(() => {
    if (!workDir) return;
    let cancelled = false;
    const load = () => {
      api.repo(workDir).then((r) => !cancelled && setRepo(r)).catch((e) => !cancelled && setError(String(e.message ?? e)));
    };
    load();
    const stop = pollWhileVisible(load, 10000);
    return () => {
      cancelled = true;
      stop();
    };
  }, [workDir, refreshTick]);

  // A new session starts where the repository's sessions were last chosen to work (H30): a branch unless chosen otherwise.
  useEffect(() => setOptions((o) => ({ ...o, location: repo?.location ?? "branch" })), [repo?.repo, repo?.location]);

  /** Where new sessions in this repository work. Committing on the user's own branch is said once and confirmed. */
  const chooseLocation = async (location: WorkLocation) => {
    if (!repo?.repo || location === options.location) return;
    if (location === "commit" && !repo.direct_commits && !await confirmAction({
      title: text(`Commit each task on ${repo.branch ?? "HEAD"}?`, `每个任务都提交到 ${repo.branch ?? "HEAD"}？`),
      message: text(`Sessions that work in this folder will make a commit on ${repo.branch ?? "the checked-out branch"} after each task, `
        + "with only the files that task changed (what you staged yourself stays staged). This is remembered for this repository; "
        + "you can change it back here. Sessions that already have tasks keep where they work.",
        `直接在此文件夹工作的会话，每个任务结束后会在 ${repo.branch ?? "当前分支"} 上提交一次，只包含这个任务改过的文件（你自己暂存的不会被带进去）。`
        + "这个选择会对这个仓库记住，可以在这里改回去。已经有任务的会话不受影响。"),
      confirmLabel: text("Commit each task", "每个任务都提交"),
    })) return;
    try {
      const next = await api.setLocation(workDir, location);
      setRepo(next);
      setOptions((o) => ({ ...o, location }));
    } catch (e: any) {
      setError(String(e.message ?? e));
    }
  };

  // The folder's files, for @-mentions in the composer (in Chat, the chat's own folder, once it has one).
  const mentionRoot = workDir && projectList && samePath(workDir, projectList.chat?.path ?? "")
    ? (selected ? `${workDir.replace(/[\\/]+$/, "")}/${selected}` : "") : workDir;
  useEffect(() => {
    if (!mentionRoot) {
      setFiles([]);
      return;
    }
    let cancelled = false;
    api.files(mentionRoot).then((r) => !cancelled && setFiles(r.files)).catch(() => !cancelled && setFiles([]));
    return () => {
      cancelled = true;
    };
  }, [mentionRoot, refreshTick]);

  // The selected chat's stored tasks and, when open, its changes.
  useEffect(() => {
    let cancelled = false;
    if (selected === null) {
      setStored([]);
      return;
    }
    api.chat(selected).then((d) => !cancelled && setStored(d.tasks))
      .catch((e) => !cancelled && setError(String(e.message ?? e)));
    return () => { cancelled = true; };
  }, [selected, refreshTick]);
  useEffect(() => setStored([]), [selected]);

  const chooseDir = (path: string, persist = true) => {
    workspacePositions.current[inChat ? "chat" : "projects"] = { path: workDir, selected };
    setWorkDir(path);
    if (path) api.openFolder(path).then(setRecent).catch(() => undefined);
    if (persist) {
      setHomeOpen(false);
      const chat = !!chatHome && samePath(path, chatHome);
      remember({ workspace_area: chat ? "chat" : "projects", sidebar_view: chat ? "chat" : "chats",
        ...(!chat ? { projects_dir: path } : {}) });
    }
    setSelected(null);
    setStored([]);
    setRemoteChat(null);
    setRepo(null);
    setTabs([]); // they show the old folder's files
    setActiveTab(null);
    setEditorOpen(false);
    setPickerOpen(false);
  };

  const useScratch = async () => {
    try {
      chooseDir((await api.scratch()).path);
    } catch (e: any) {
      setError(String(e.message ?? e));
    }
  };

  const pickFolder = async () => {
    // The window's native dialog shows this computer's disks, which is wrong for another machine's UI.
    const picked = nativeDialogs ? await desktopPickFolder() : undefined;
    if (picked === undefined) setPickerOpen(true);
    else if (picked) chooseDir(picked);
  };

  // Chat: conversations without a project. Its chats are all recorded under one folder and each works in
  // <that folder>/<chat id>, so the window is "on Chat" when that folder is its folder.
  const chatHome = projectList?.chat?.path ?? recent?.chat ?? "";
  const inChat = !!workDir && !!chatHome && samePath(workDir, chatHome);
  const openChat = (chatId: string | null) => {
    if (!chatHome) return setError("Chat is not available: the server did not say where its folder is (is it an older Familiar?)");
    if (!inChat) chooseDir(chatHome);
    setSelected(chatId);
    setRemoteChat(null);
    setHomeOpen(false);
    remember({ workspace_area: "chat", sidebar_view: "chat", sidebar_hidden: false });
  };

  const switchWorkspace = (area: WorkspaceArea) => {
    if ((area === "chat") !== inChat) {
      const position = workspacePositions.current[area];
      const projectDir = position?.path || settings.projects_dir
        || recent?.folders.find((path) => !samePath(path, chatHome)) || "";
      const path = area === "chat" ? chatHome : projectDir;
      if (area === "chat" && !path) return;
      chooseDir(path);
      setSelected(position?.selected ?? null);
    }
    setRemoteChat(null);
    setHomeOpen(false);
    remember({ workspace_area: area, sidebar_view: area === "chat" ? "chat" : "chats", sidebar_hidden: false });
  };

  // Server settings survive the desktop's changing port. An explicit -w/dir takes precedence.
  useEffect(() => {
    if (restoredWorkspace.current || !settingsReady || !recent || !chatHome) return;
    restoredWorkspace.current = true;
    const area = settings.workspace_area ?? (settings.sidebar_view === "chat" ? "chat" : "projects");
    const path = INITIAL_DIR || (area === "chat" ? chatHome : settings.projects_dir
      || recent.folders.find((folder) => !samePath(folder, chatHome)) || "");
    // A session the user chose before the stored place arrived (a slow start) wins over it.
    if (selectedRef.current !== null) return;
    chooseDir(path, !!INITIAL_DIR);
  }, [settingsReady, recent, chatHome]);

  const allowCloud: boolean = settings.allow_cloud ?? false;
  const review: boolean = settings.review ?? false;
  /** Problems in a file said right after its Write / Edit (docs/harness-plan.md H4): on unless switched off. */
  const editDiagnostics: boolean = settings.edit_diagnostics !== false;
  const stepExtension: boolean = settings.step_extension !== "off";
  const stepReview = settings.step_review ?? "auto";
  /** The desktop pet (desktop app only): on by default, shown whether or not the window is in front. */
  const petOn: boolean = settings.pet_enabled ?? true;
  const desktopApp = nativeDialogs && !REMOTE_NAME;
  // Auto lets the task's model choose before the task starts; older windows only had the on/off research switch.
  const agentMode: AgentMode = AGENT_MODES.some(([value]) => value === settings.agent_mode) ? settings.agent_mode
    : settings.research ? "research" : "code";
  const maxSteps: number = Number(settings.max_steps) || 100;
  /** US dollars one task may spend on cloud models (H10a); 0: no limit. A window from before it has none stored. */
  const maxCost: number = settings.max_cost ?? 1;
  // The side bar's view (older windows only had "Chats | Files"), whether it is shown, and the panes' widths.
  const sideView: SideView = ["explorer", "scm", "processes"].includes(settings.sidebar_view) ? settings.sidebar_view
    : settings.sidebar_tab === "files" && !settings.sidebar_view ? "explorer" : inChat ? "chat" : "chats";
  const sidebarOpen: boolean = !settings.sidebar_hidden;
  // Off: no Devices pane, and nothing asks Tailscale about the other devices (the pane is what asks).
  const seeDevices: boolean = settings.devices_visible !== false;
  const sidebarWidth: number = dragWidth.sidebar ?? (Number(settings.sidebar_width) || 260);
  const editorWidth: number = dragWidth.editor ?? (Number(settings.editor_width) || Math.round(windowWidth * 0.4));
  const sideBySide: boolean = settings.diff_side_by_side ?? true;
  const themeChoice: ThemeChoice = settings.theme === "dark" || settings.theme === "light" ? settings.theme : "system";
  const language: UiLanguage = settings.language === "zh-Hans" ? "zh-Hans" : "en";
  const text = (english: string, chinese: string) => language === "zh-Hans" ? chinese : english;
  const dark = useDark(themeChoice);
  const wallpaper: WallpaperMode = settings.home_wallpaper === "still" ? "still" : "animated";
  // The server moves older choices (blank, image, home_wallpaper=off) to custom when it starts (background_api.py).
  const homeBackgrounds: string[] = Array.isArray(settings.home_backgrounds) ? settings.home_backgrounds.filter((n: unknown) => typeof n === "string") : [];
  const homeScene: HomeScene = settings.home_scene === "paper" ? "paper" : settings.home_scene === "custom" ? "custom" : "sketch";
  const homeBackground = homeScene === "custom" && homeBackgrounds.includes(settings.home_background) ? settings.home_background as string : "";
  const toggleTheme = () => remember({ theme: dark ? "light" : "dark" });
  useLayoutEffect(() => {
    applyTheme(themeChoice);
    document.documentElement.lang = language;
  }, [themeChoice, language]);
  useEffect(() => {
    if (error) setToastHidden(false);
  }, [error]);
  // The model is remembered per folder: a local model for one project and a cloud one for another is common.
  const model: string = (workDir && settings[`model:${workDir}`]) || "";

  const chats: ChatRecord[] = workDir
    ? [...(projectList?.projects ?? []), ...(projectList ? [projectList.scratch] : []),
       ...(projectList?.chat ? [projectList.chat] : [])]
      .find((p) => samePath(p.path, workDir))?.chats ?? []
    : [];
  const selectedChat = chats.find((c) => c.id === selected) ?? null;
  const collapsedProjects: string[] = Array.isArray(settings.projects_collapsed) ? settings.projects_collapsed : [];
  const pending = repo?.pending.find((p) => p.chat_id === selected) ?? null;
  const chatHasFiles = !!pending?.checked_out;
  // The tree the Explorer, @-mentions and tool cards show: in Chat, the selected chat's own folder.
  const treeRoot = inChat ? (selected ? `${chatHome.replace(/[\\/]+$/, "")}/${selected}` : "") : workDir;
  const fileSource: FileSource = useMemo(() => ({ workDir: treeRoot, chatId: chatHasFiles && filesFromChat ? selected : null }),
    [treeRoot, selected, chatHasFiles, filesFromChat]);

  const tasks: TaskView[] = useMemo(() => {
    const views: TaskView[] = stored.map((t) => ({ id: t.id, task: t.task, events: t.events, live: false,
                                                   started: t.created, finished: t.finished,
                                                   continues: t.continues, cost: t.cost }));
    if (live && live.chatId === selected) {
      const index = views.findIndex((v) => v.id === live.taskId);
      const saved = views[index];
      const liveRecord = live.events.find((e) => e.type === "task_record");
      // A late subscriber's bounded backlog can omit the task record.
      const savedRecord = liveRecord ? undefined : saved?.events.find((e) => e.type === "task_record");
      const events = savedRecord ? [savedRecord, ...live.events] : live.events;
      const view: TaskView = { id: live.taskId ?? "live", task: live.task, events, live: live.running,
                               started: live.started, finished: live.running ? null : live.finished,
                               continues: saved?.continues ?? liveRecord?.continues,
                               cost: !live.running && saved?.finished != null ? saved.cost : undefined };
      if (index >= 0) views[index] = view;
      else views.push(view);
    }
    return views;
  }, [stored, live, selected]);

  // A blank page counts as where the task runs only while its own first task is being accepted: a new session
  // opened while another session's task runs must not send its text to that task as an interjection.
  const mode = !workDir ? "no-folder" : running === null ? "idle"
    : running === selected || (selected === null && startingNew && live?.chatId === running) ? "running-here" : "running-elsewhere";

  const mainRole = models?.roles?.main?.model ?? "";
  const mainModel = mainRole.startsWith("auto") ? models?.auto_model ?? "" : mainRole;
  const autoUnresolved = mainRole.startsWith("auto") && !mainModel;
  const currentModel = models?.models.find((m) => m.name === (model || mainModel)) ?? null;
  // The status bar shows a model's short name where one is set (Settings → Models); menus keep the full name.
  const shortName = (name: string) => models?.models.find((m) => m.name === name)?.display_name || name;
  const reviewerRole = models?.roles?.reviewer?.model ?? "";
  const reviewer = reviewerFor(reviewerRole, currentModel, mainModel, models?.auto_model ?? "");
  // Settings saved before the hint existed have no key: not dismissed.
  const reviewHint = settings.review_hint_dismissed !== true
    && suggestsCloudReviewer(reviewerRole, currentModel, models?.models ?? []);
  const pickReviewer = (role: string) => {
    const thinking = models?.roles?.reviewer?.thinking ?? null;
    api.putRoles({ reviewer: role ? { model: role, thinking } : null })
      .then(() => loadModels()).catch((e) => setError(String(e.message ?? e)));
  };
  const effortKey = `effort:${selected ?? `new:${workDir}:${model || mainModel}`}`;
  const effortLevels = Object.keys(currentModel?.effort_levels ?? {});
  const savedEffort: string = settings[effortKey] ?? "";
  const effortOrder = ["off", "minimal", "low", "medium", "high", "xhigh", "max"];
  const nearEfforts = effortLevels.filter((name) => effortOrder.includes(name) && name !== "off")
    .sort((a, b) => Math.abs(effortOrder.indexOf(a) - effortOrder.indexOf(savedEffort))
      - Math.abs(effortOrder.indexOf(b) - effortOrder.indexOf(savedEffort)));
  const effort = effortLevels.includes(savedEffort) ? savedEffort
    : savedEffort === "off" ? effortLevels[0] ?? ""
    : effortOrder.includes(savedEffort) && nearEfforts.length ? nearEfforts[0] : currentModel?.default_effort ?? "";
  const changeEffort = (value: string) => remember({ [effortKey]: value });
  const visionModels = (models?.models ?? []).filter((m) => m.vision).map((m) => m.name);
  const hasCloudSwitch = (models?.models ?? []).some((m) => m.switchable && !m.local);

  const notSent = () => {
    setError("Not sent: the connection to Familiar's server is down. Your message is still in the box; "
      + "send it again once the status bar no longer says Reconnecting.");
    return false;
  };
  /** continues: the id of the chat's last, unfinished task, to run it again from what it left. */
  const run = (text: string, attachments: AttachmentInfo[], continues?: string) => {
    setResend(null);
    unsent.current = { text, attachments };
    const sent = socket.current?.send({
      type: "run", work_dir: workDir, task: text, chat_id: selected ?? undefined, continues,
      isolate: options.location === "branch", base: options.base || undefined, model: model || undefined, effort: effort || undefined,
      attachments: attachments.map((a) => a.id), allow_cloud: allowCloud, review: review && !inChat, max_steps: maxSteps,
      max_cost: maxCost, edit_diagnostics: editDiagnostics, memory_to_cloud: settings.memory_to_cloud !== false,
      chat_history_search: settings.chat_history_search === true,
      plan_approval: settings.plan_approval === true,
      step_driver: settings.step_driver === true,
      chapter_sessions: settings.chapter_sessions,
      chapter_review: settings.chapter_review,
      step_extension: stepExtension ? "auto" : "off",
      step_review: stepReview,
      mode: inChat ? "chat" : agentMode, auto_title: true,
    }) ?? false;
    if (sent) {
      if (!selected) {
        setStartingNew(true);
        remember({ [effortKey]: null });
      }
      return true;
    }
    unsent.current = null;
    return notSent();
  };
  const stop = () => {
    setStopSent(true);
    socket.current?.send({ type: "stop" });
  };

  // ---- the editor area's tabs
  const openTab = (kind: TabKind, source: FileSource, path: string, open: OpenOptions = {}) => {
    const next = withTab(tabs, kind, source, path, open);
    setTabs(next.tabs);
    setActiveTab(next.id);
    setEditorOpen(true);
  };
  /** Show a sub-agent's run in the editor area; from the side bar it may be another project's chat. */
  const openSubSession = (project: string, chatId: string, id: string, headline: string) => {
    const source = { workDir: project, chatId };
    if (samePath(project, workDir)) {
      openTab("subtask", source, id, { pin: true, branch: headline });
    } else {
      chooseDir(project); // the project's tabs replace this one's, starting with this sub-session
      const next = withTab([], "subtask", source, id, { pin: true, branch: headline });
      setTabs(next.tabs);
      setActiveTab(next.id);
      setEditorOpen(true);
    }
    setSelected(chatId);
  };
  const closeTabs = (keep: (tab: EditorTab) => boolean) => {
    const at = tabs.findIndex((t) => t.id === activeTab);
    const next = tabs.filter(keep);
    setTabs(next);
    if (!next.some((t) => t.id === activeTab)) {
      const before = tabs.slice(0, Math.max(0, at)).filter(keep);
      setActiveTab((before[before.length - 1] ?? next[0])?.id ?? null);
    }
    if (!next.length) setEditorOpen(false);
  };
  const closeTab = (id: string) => closeTabs((t) => t.id !== id);
  /** A chat's worktree is gone once its branch is merged, kept or discarded, and with it what its tabs showed. */
  const closeChatTabs = (chatId: string) => closeTabs((t) => t.source.chatId !== chatId);
  const shownTab = tabs.find((t) => t.id === activeTab) ?? tabs[tabs.length - 1] ?? null;
  const revealFile = (path: string, source?: FileSource) => {
    api.reveal(path, source).catch((e) => { setToastHidden(false); setError(String(e.message ?? e)); });
  };
  /** A file a tool call of this chat named: the file after a Read, its change after a Write or an Edit. */
  const openFromTool = (path: string, edited: boolean) => {
    if (inChat) { // a Chat chat's tools name files in its own folder
      if (!treeRoot) return;
      const inFolder = treePath(path, treeRoot, null);
      if (!inFolder) return setError(`${path} is outside this chat's folder, so it cannot be shown here.`);
      return openTab(edited ? "diff" : "file", { workDir: treeRoot, chatId: null }, inFolder.path, { pin: true });
    }
    const found = treePath(path, workDir, repo?.repo ?? null);
    if (!found) return setError(`${path} is outside this folder, so it cannot be shown here.`);
    // A relative path is in the tree the agent worked in: the chat's worktree while it has one.
    const chatId = found.chat === undefined ? (pending?.checked_out ? selected : null) : found.chat;
    const branch = chatId ? repo?.pending.find((p) => p.chat_id === chatId)?.branch ?? "" : "";
    if (chatId && !repo?.pending.some((p) => p.chat_id === chatId && p.checked_out)) {
      return setError("That session's worktree is gone (its branch was merged, kept or discarded); open the file from the Explorer.");
    }
    openTab(edited ? "diff" : "file", { workDir, chatId }, found.path, { pin: true, branch });
  };
  const sameTree = (a: FileSource, b: FileSource) => a.workDir === b.workDir && a.chatId === b.chatId;

  // ---- the side bar
  const showView = (view: SideView) => remember({ sidebar_view: view, sidebar_hidden: false });
  const clickView = (view: SideView) => (sidebarOpen && view === sideView ? remember({ sidebar_hidden: true }) : showView(view));
  const toggleSidebar = () => remember({ sidebar_hidden: sidebarOpen });
  const goHome = () => {
    setHomeOpen(true);
    setRemoteChat(null);
  };
  /** A new session in the current project, from wherever the window is. */
  const newSession = () => {
    if (inChat) switchWorkspace("projects");
    setSelected(null);
    setStartingNew(false);
    setHomeOpen(false);
  };
  const openSettings = (tab: SettingsTab = "general") => setSettingsTab(tab);
  const openChanges = () => {
    if (!pending) return;
    showView("scm");
    openTab("changes", { workDir, chatId: pending.chat_id }, "", { pin: true, branch: pending.branch });
  };

  /** Delete a chat. The server refuses while its branch still holds commits, which becomes the second question. */
  const deleteChat = async (chat: ChatRecord) => {
    const name = chat.title || chat.last_task || (inChat ? text("this chat", "这段聊天") : text("this session", "这个会话"));
    if (!await confirmAction({
      title: text(`Delete "${name}"?`, `删除「${name}」？`), message: text("Its messages, tool calls and results are deleted from this computer.", "它的消息、工具调用和结果会从这台电脑上删除。"),
      confirmLabel: text("Delete", "删除"), danger: true,
    })) return;
    try {
      await api.deleteChat(chat.id);
    } catch (e) {
      const detail = String((e as Error).message ?? e);
      // Only the refusal about this chat's branch turns into a second question; anything else is an error.
      if (!detail.includes(`la/${chat.id}`)) return setError(detail);
      if (!await confirmAction({
        title: text("Delete the session and throw its branch away?", "删除会话并丢弃它的分支？"), detail,
        message: text("The branch still holds the session's commits. Merge or keep it first if you want them.", "分支上还有此会话的提交。想保留就先合并或保留分支。"),
        confirmLabel: text("Delete Both", "一并删除"), danger: true,
      })) return;
      try {
        await api.deleteChat(chat.id, true);
      } catch (second) {
        return setError(String((second as Error).message ?? second));
      }
    }
    if (selected === chat.id) setSelected(null);
    closeChatTabs(chat.id);
    refresh();
  };

  /** The model for new tasks in this folder, and a live switch for a running task. */
  const chooseModel = (name: string) => {
    if (workDir) remember({ [`model:${workDir}`]: name || null });
    if (mode === "running-here") socket.current?.send({ type: "set_model", model: name || mainModel });
  };

  /** Pick a machine: connect if needed (ssh asks its questions in a dialog), then open its UI. */
  const switchMachine = (name: string) => {
    if (!name) return setSwitching(null);
    const machine = remotes?.remotes.find((m) => m.name === name);
    if (machine?.state === "connected") return openMachine(machine);
    setSwitching(name);
    api.connectRemote(name).then(setRemotes).catch((e) => {
      setSwitching(null);
      setError(String(e.message ?? e));
    });
  };
  const sshPrompt = remotes?.prompts[0] ?? null;

  const branchAction = async <T,>(chatId: string, action: () => Promise<T>): Promise<T> => {
    const result = await action();
    closeChatTabs(chatId);
    refresh();
    return result;
  };

  // ---- the quick input: files (Ctrl+P), commands (Ctrl+Shift+P, or ">"), and the pickers
  const openQuick = (kind: QuickKind, initial = "") => {
    if (kind === "models") loadModels(); // which models are loaded may have changed
    setQuick({ kind, initial });
  };
  const commands: { id: string; label: string; keys?: string; run: () => void }[] = [
    { id: "view.home", label: text("View: Go Home (running sessions and background tasks)", "视图：返回首页（会话和后台任务）"), run: goHome },
    { id: "chat.new", label: text("Projects: New Session", "项目：新建会话"), run: () => { switchWorkspace("projects"); setSelected(null); } },
    { id: "chat.talk", label: text("Chat: New Chat Without a Project (talk, write, chart, draw)", "聊天：新建独立聊天"), run: () => { openChat(null); showView("chat"); } },
    { id: "view.chat", label: text("View: Show Chat", "视图：打开聊天"), run: () => switchWorkspace("chat") },
    { id: "settings.images", label: text("Preferences: Image Generation…", "偏好：生图设置…"), run: () => setSettingsTab("images") },
    ...(selectedChat ? [{ id: "chat.delete", label: inChat ? text("Chat: Delete This Chat", "聊天：删除此聊天") : text("Projects: Delete This Session", "项目：删除此会话"), run: () => void deleteChat(selectedChat) }] : []),
    ...(pending ? [{ id: "scm.changes", label: text("Source Control: Open This Session's Changes", "源代码管理：打开此会话的更改"), run: openChanges }] : []),
    ...(mode === "running-here" ? [{ id: "agent.stop", label: text("Agent: Stop the Running Task", "助手：停止运行中的任务"), run: stop }] : []),
    { id: "agent.review", label: text(`Agent: Turn ${review ? "Off" : "On"} Review`, `助手：${review ? "关闭" : "开启"}审查`), run: () => remember({ review: !review }) },
    { id: "agent.mode", label: text("Agent: Select Mode (Auto, Code, Research, Write)…", "助手：选择模式（自动、代码、研究、写作）…"), run: () => openQuick("mode") },
    ...(hasCloudSwitch ? [{ id: "agent.cloud", label: text(`Agent: ${allowCloud ? "Keep Tasks off" : "Let Tasks Move to"} Cloud Models`, `助手：${allowCloud ? "不让" : "允许"}任务转到云端模型`),
      run: () => remember({ allow_cloud: !allowCloud }) }] : []),
    { id: "agent.steps", label: text("Agent: Set the Step Limit…", "助手：设置步数上限…"), run: () => openQuick("steps", String(maxSteps)) },
    { id: "agent.cost", label: text("Agent: Set the Cost Limit…", "助手：设置花费上限…"), run: () => openQuick("cost", String(maxCost)) },
    { id: "models.pick", label: text("Models: Select Model…", "模型：选择模型…"), run: () => openQuick("models") },
    { id: "models.configure", label: text("Models: Configure Models…", "模型：配置模型…"), run: () => setModelsOpen(true) },
    { id: "settings.open", label: text("Preferences: Open Settings", "偏好：打开设置"), keys: "Ctrl+,", run: () => openSettings() },
    { id: "settings.models", label: text("Preferences: Open Model Settings", "偏好：打开模型设置"), run: () => openSettings("models") },
    { id: "prefs.toggleTheme", label: `Preferences: Switch to the ${dark ? "Light" : "Dark"} Theme`, run: toggleTheme },
    { id: "devices.share", label: text("Devices: Share This Device with My Other Devices…", "设备：向我的其他设备共享…"), run: () => setSettingsTab("general") },
    { id: "file.open", label: text("File: Open Folder…", "文件：打开文件夹…"), run: () => void pickFolder() },
    ...(revealLabel && !remoteChat && treeRoot ? [
      { id: "file.revealProject", label: inChat ? text("File: Reveal Chat Folder", "文件：显示聊天文件夹") : text("File: Reveal Project Folder", "文件：显示项目文件夹"),
        run: () => revealFile(treeRoot) },
      ...(shownTab && ["file", "diff"].includes(shownTab.kind) ? [
        { id: "file.revealActive", label: text("File: Reveal Active File", "文件：显示当前文件"), run: () => revealFile(shownTab.path, shownTab.source) },
      ] : []),
    ] : []),
    { id: "file.recent", label: text("File: Open Recent…", "文件：打开最近项目…"), run: () => openQuick("recent") },
    { id: "file.scratch", label: text("File: Use the Scratch Folder", "文件：使用临时工作区"), run: () => void useScratch() },
    { id: "go.file", label: text("Go to File…", "转到文件…"), keys: "Ctrl+P", run: () => openQuick("palette") },
    { id: "view.chats", label: text("View: Show Projects", "视图：打开项目"), run: () => switchWorkspace("projects") },
    { id: "view.explorer", label: text("View: Show Explorer", "视图：打开资源管理器"), keys: "Ctrl+Shift+E", run: () => showView("explorer") },
    { id: "view.scm", label: text("View: Show Source Control", "视图：打开源代码管理"), keys: "Ctrl+Shift+G", run: () => showView("scm") },
    { id: "view.processes", label: text("View: Show Running Processes", "视图：打开运行进程"), run: () => showView("processes") },
    { id: "view.monitor", label: text("View: Show Monitor", "视图：打开监控"), run: () => setMonitorOpen(true) },
    { id: "view.sidebar", label: text("View: Toggle Primary Side Bar Visibility", "视图：切换主侧栏"), keys: "Ctrl+B", run: toggleSidebar },
    { id: "view.editor", label: text("View: Toggle Editor Area", "视图：切换编辑器"), run: () => setEditorOpen(!editorOpen) },
    ...(tabs.length ? [{ id: "view.closeAll", label: text("View: Close All Editors", "视图：关闭所有编辑器"), run: () => closeTabs(() => false) }] : []),
    { id: "view.diff", label: text(`View: Show Diffs ${sideBySide ? "Inline" : "Side by Side"}`, `视图：${sideBySide ? "内联" : "并排"}显示 diff`), run: () => remember({ diff_side_by_side: !sideBySide }) },
    { id: "prefs.theme", label: text("Preferences: Color Theme…", "偏好：颜色主题…"), run: () => openQuick("theme") },
    ...(desktopApp ? [
      { id: "view.pet", label: text(`View: ${petOn ? "Hide" : "Show"} the Desktop Pet`, `视图：${petOn ? "隐藏" : "显示"}桌宠`), run: () => remember({ pet_enabled: !petOn }) },
      { id: "app.quit", label: text("Familiar: Quit (closing the window only sends it to the taskbar)", "Familiar：退出（关闭窗口仅最小化到任务栏）"), run: () => void desktopQuit() },
    ] : []),
    ...(REMOTE_NAME ? [] : [
      { id: "remote.switch", label: text("Remote: Switch Machine…", "远程：切换机器…"), run: () => openQuick("machines") },
      { id: "remote.manage", label: text("Remote: Manage Machines…", "远程：管理机器…"), run: () => setMachinesOpen(true) },
    ]),
  ];
  // The quick input's lists are built once per opening; what an item does reads the page as it is when chosen.
  const latest = useRef({ commands, openTab, fileSource, branch: pending?.branch ?? "", chooseModel, chooseDir, switchMachine,
    pickFolder, useScratch, openQuick, toggleSidebar, showView, remember, openSettings });
  latest.current = { commands, openTab, fileSource, branch: pending?.branch ?? "", chooseModel, chooseDir, switchMachine,
    pickFolder, useScratch, openQuick, toggleSidebar, showView, remember, openSettings };

  const quickSource = useMemo<QuickSource | null>(() => {
    if (!quick) return null;
    const icon = (name: string, color?: string) => <span style={color ? { color } : undefined}><Codicon name={name} /></span>;
    switch (quick.kind) {
      case "palette": {
        const fileItems = (text: string): QuickItem[] => {
          const toItem = (path: string, positions: number[] = []): QuickItem => {
            const start = path.lastIndexOf("/") + 1;
            const kind = fileIcon(path);
            return {
              id: `file:${path}`, label: path.slice(start), description: dirnameOf(path), icon: icon(kind.icon, kind.color),
              highlights: positions.filter((p) => p >= start).map((p) => p - start),
              run: () => latest.current.openTab("file", latest.current.fileSource, path,
                { pin: true, branch: latest.current.fileSource.chatId ? latest.current.branch : "" }),
            };
          };
          const query = text.trim();
          if (!query) return files.slice(0, 200).map((path) => toItem(path));
          const scored: { path: string; score: number; positions: number[] }[] = [];
          for (const path of files) {
            const match = fuzzyPath(query, path);
            if (match) scored.push({ path, ...match });
          }
          return scored.sort((a, b) => b.score - a.score).slice(0, 200).map((s) => toItem(s.path, s.positions));
        };
        const commandItems = (text: string) => filterItems(latest.current.commands.map((c) => ({
          id: `cmd:${c.id}`, label: c.label, keys: c.keys, run: c.run,
        })), text);
        return {
          placeholder: text("Search files by name, or type > for commands", "按名称搜索文件，或输入 > 查看命令"),
          items: (text) => (text.startsWith(">") ? commandItems(text.slice(1)) : fileItems(text)),
        };
      }
      case "models": {
        const all = models?.models ?? [];
        const others = all.filter((m) => m.name !== mainModel)
          .sort((a, b) => MODEL_GROUPS.indexOf(modelGroup(a)) - MODEL_GROUPS.indexOf(modelGroup(b)));
        const main = all.find((m) => m.name === mainModel);
        const items: QuickItem[] = [
          { id: "model:", label: mainModel || (autoUnresolved ? "auto · no model loaded" : "main role"),
            description: modelDetails(main), icon: <ModelDot model={main} />, group: "main role", checked: model === "",
            run: () => latest.current.chooseModel("") },
          ...others.map((m) => ({
            id: `model:${m.name}`, label: m.name, description: modelDetails(m), detail: m.notes || undefined,
            icon: <ModelDot model={m} />, group: modelGroup(m), checked: model === m.name,
            run: () => latest.current.chooseModel(m.name),
          })),
          { id: "model:configure", label: text("Configure Models…", "配置模型…"), icon: icon("settings-gear"), group: " ", run: () => setModelsOpen(true) },
        ];
        return {
          placeholder: mode === "running-here" ? text("Move the running task to a model", "为运行中的任务切换模型") : text("Select the model for new tasks in this folder", "为此文件夹中的新任务选择模型"),
          items: (text) => filterItems(items, text),
        };
      }
      case "machines": {
        const items: QuickItem[] = REMOTE_NAME ? [
          ...(window.history.length > 1 ? [{ id: "machine:back", label: text("Back to This Computer", "回到这台电脑"), icon: icon("arrow-left"),
            run: () => window.history.back() }] : []),
          { id: "machine:here", label: REMOTE_NAME, description: text("this window shows that machine", "此窗口显示的是那台机器"), icon: icon("remote"),
            checked: true, run: () => undefined },
        ] : [
          { id: "machine:local", label: text("This Computer", "这台电脑"), icon: icon("device-desktop"), checked: true, run: () => undefined },
          ...(remotes?.remotes ?? []).map((m) => ({
            id: `machine:${m.name}`, label: m.name, icon: icon("remote"),
            description: switching === m.name && m.state !== "failed" ? "connecting…" : STATE_LABEL[m.state],
            detail: m.state === "failed" ? m.detail : undefined, run: () => latest.current.switchMachine(m.name),
          })),
          { id: "machine:manage", label: remotes?.remotes.length ? text("Manage Machines…", "管理机器…") : text("Add a Machine…", "添加机器…"),
            icon: icon("settings-gear"), group: " ", run: () => setMachinesOpen(true) },
        ];
        return { placeholder: text("Select the machine this window works on", "选择当前窗口连接的机器"), items: (text) => filterItems(items, text) };
      }
      case "recent": {
        const items: QuickItem[] = [
          ...(recent?.folders ?? []).map((path) => ({
            id: `recent:${path}`, label: basename(path), description: path, icon: icon("folder"), group: "recent",
            checked: path === workDir, run: () => latest.current.chooseDir(path),
          })),
          { id: "recent:browse", label: text("Open Folder…", "打开文件夹…"), icon: icon("folder-opened"), group: " ", run: () => void latest.current.pickFolder() },
          { id: "recent:scratch", label: text("Scratch Folder (temporary sessions)", "临时工作区（临时会话）"), icon: icon("note"), run: () => void latest.current.useScratch() },
        ];
        return { placeholder: text("Select a folder to open", "选择要打开的文件夹"), items: (text) => filterItems(items, text) };
      }
      case "theme": {
        const choices: [ThemeChoice, string, string][] = [
          ["system", text("Follow the System", "跟随系统"), "color-mode"], ["dark", text("Dark Modern", "深色"), "circle-filled"], ["light", text("Light Modern", "浅色"), "circle-outline"],
        ];
        const items: QuickItem[] = choices.map(([value, label, name]) => ({
          id: `theme:${value}`, label, icon: icon(name), checked: themeChoice === value,
          run: () => latest.current.remember({ theme: value === "system" ? null : value }),
        }));
        return { placeholder: text("Select Color Theme", "选择颜色主题"), items: (text) => filterItems(items, text) };
      }
      case "mode": {
        const items: QuickItem[] = AGENT_MODES.map(([value, label, name, detail]) => ({
          id: `mode:${value}`, label: text(label, MODE_NAMES[value]), description: text(detail, MODE_DETAILS[value]), icon: icon(name), checked: agentMode === value,
          run: () => latest.current.remember({ agent_mode: value }),
        }));
        return { placeholder: text("Select how new tasks run", "选择新任务的运行模式"), items: (text) => filterItems(items, text) };
      }
      case "steps":
        return {
          placeholder: text("Step limit", "步数上限"), items: () => [],
          prompt: text("How many tool calls one task may make before it stops and writes notes to continue from (1–999). "
            + "Press Enter to confirm or Escape to cancel.", "一个任务最多调用多少次工具（1–999）；到了就停下，写好笔记以便接着做。按 Enter 确认，Esc 取消。"),
          validate: (value) => (/^\d+$/.test(value.trim()) && +value >= 1 && +value <= 999 ? "" : text("Enter a whole number from 1 to 999.", "输入 1 到 999 之间的整数。")),
          accept: (text) => latest.current.remember({ max_steps: Number(text) }),
        };
      case "cost":
        return {
          placeholder: text("Cost limit", "花费上限"), items: () => [],
          prompt: text("How many US dollars one task may spend on cloud models before it stops and writes notes to continue from; "
            + "0 means no limit. Local models are free. Press Enter to confirm or Escape to cancel.",
            "一个任务在云端模型上最多花多少美元；到了就停下，写好笔记以便接着做。0 表示不限。本地模型不计费。按 Enter 确认，Esc 取消。"),
          validate: (value) => (COST.test(value.trim()) ? "" : text("Enter an amount in US dollars, such as 1 or 0.5; 0 means no limit.", "输入美元金额，例如 1 或 0.5；0 表示不限。")),
          accept: (text) => latest.current.remember({ max_cost: Number(text) }),
        };
    }
  }, [quick, files, models, remotes, recent, switching, language]);

  // VS Code's keys for what this window has: quick open, the command palette, and the side bar.
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const ctrl = e.ctrlKey || e.metaKey;
      const key = e.key.toLowerCase();
      const act = latest.current;
      if (e.key === "F1" || (ctrl && e.shiftKey && key === "p")) act.openQuick("palette", ">");
      else if (ctrl && !e.shiftKey && !e.altKey && key === "p") act.openQuick("palette");
      else if (ctrl && !e.shiftKey && !e.altKey && key === "b") act.toggleSidebar();
      else if (ctrl && e.shiftKey && key === "e") act.showView("explorer");
      else if (ctrl && e.shiftKey && key === "g") act.showView("scm");
      else if (ctrl && !e.shiftKey && !e.altKey && e.key === ",") act.openSettings();
      else return;
      e.preventDefault();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  const gearMenu: (MenuEntry | "-")[] = [
    { label: text("Command Palette…", "命令面板…"), keys: "Ctrl+Shift+P", onClick: () => openQuick("palette", ">") },
    { label: text("Go to File…", "转到文件…"), keys: "Ctrl+P", onClick: () => openQuick("palette") },
    "-",
    { label: text("Settings…", "设置…"), keys: "Ctrl+,", onClick: () => openSettings() },
    { label: text("Other devices…", "其他设备…"), onClick: () => setSettingsTab("devices") },
    ...(REMOTE_NAME ? [] : [{ label: text("Machines…", "机器…"), onClick: () => setMachinesOpen(true) }]),
    { label: text("Color Theme…", "颜色主题…"), onClick: () => openQuick("theme") },
  ];

  const scmCount = (pending?.files ?? 0) + (repo?.dirty_files ?? 0);
  // The current project as the side bar lists it (a folder just opened may not be listed yet).
  const currentProject = !workDir || inChat ? null
    : [...(projectList?.projects ?? []), ...(projectList ? [projectList.scratch] : [])].find((p) => samePath(p.path, workDir))
      ?? { path: workDir, chats: [] };
  const projectName = workDir && samePath(workDir, recent?.scratch ?? "") ? "Scratch" : basename(workDir);
  /** Open a session of any project (or a chat of Chat): the window moves to its folder and leaves the home page.
   *  *toList*: show the session list in the side bar too (coming from a view that lists something else). */
  const openSession = (folder: string, chatId: string, toList = false) => {
    if (chatHome && samePath(folder, chatHome)) {
      openChat(chatId);
      if (toList) showView("chat");
      return;
    }
    if (!samePath(folder, workDir)) chooseDir(folder);
    setSelected(chatId);
    setHomeOpen(false);
    if (toList) showView("chats");
  };
  const liveStarted = live && live.chatId === running && live.running ? live.started : null;
  // How far a stop of the running task has got; a reloaded page reads it from the events (H17b).
  const stage = live && live.chatId === running && live.running ? stopStage(live.events) : "";
  const halted = stage === "halted" || stage === "saved";
  // Without a folder there is nothing else to show: the home page has the ways to start.
  const showHome = !remoteChat && (homeOpen || (!workDir && recent !== null));
  // The conversation's minimum width (.main in styles.css: 420, 320 in a window under 1100): dragging the sash
  // cannot squeeze it below that, and a window made narrower takes the room from the editor first.
  const mainMin = windowWidth <= 1100 ? 320 : 420;
  const editorMax = Math.max(260, windowWidth - 48 - (sidebarOpen ? sidebarWidth : 0) - mainMin);
  const shownEditorWidth = Math.min(editorWidth, editorMax);
  /** Chat or Projects in the activity bar: a click on the one whose list is already shown hides the side bar. */
  const clickArea = (area: WorkspaceArea) => {
    const listShown = sidebarOpen && sideView === (area === "chat" ? "chat" : "chats") && (area === "chat") === inChat;
    if (listShown && !showHome && !remoteChat) remember({ sidebar_hidden: true });
    else switchWorkspace(area);
  };
  const areaRunning = {
    chat: projectList?.chat?.chats.some((c) => c.id === running || !!c.running),
    projects: [...(projectList?.projects ?? []), ...(projectList?.scratch ? [projectList.scratch] : [])]
      .some((p) => p.chats.some((c) => c.id === running || !!c.running)),
  };

  const sideContent = sideView === "chat" ? (
    <ChatView entry={projectList?.chat ?? null} inChat={inChat} selected={selected} runningChat={running}
      onSelect={(id) => openChat(id)} onNew={() => openChat(null)} onDelete={deleteChat} onRefresh={refresh} />
  ) : sideView === "explorer" ? (
    treeRoot ? (
      <div className="explorer-split">
        {currentProject && (
          <SessionsSection entry={currentProject} name={projectName} pending={repo?.pending ?? []}
            selected={showHome ? "" : selected} runningChat={running}
            open={!settings.explorer_sessions_folded} onOpenChange={(open) => remember({ explorer_sessions_folded: open ? null : true })}
            onSelect={(id) => { setSelected(id); setHomeOpen(false); }} onNew={newSession}
            onAll={() => showView("chats")} onDelete={deleteChat}
            subtaskTick={subtaskTick} activeSubtask={editorOpen && shownTab?.kind === "subtask" ? shownTab.path : null}
            onOpenSub={(project, chat, subtask) => openSubSession(project, chat.id, subtask.id, subtaskHeadline(subtask.task))} />
        )}
        <FileTree source={fileSource} refreshKey={refreshTick}
          openPath={shownTab && shownTab.kind !== "changes" && sameTree(shownTab.source, fileSource) ? shownTab.path : null}
          onOpen={(path, pin) => openTab("file", fileSource, path, { pin, branch: fileSource.chatId ? pending?.branch : "" })}
          sourceChoice={chatHasFiles && pending
            ? { branch: pending.branch, fromChat: filesFromChat, onChange: setFilesFromChat } : undefined} />
      </div>
    ) : (
      <ViewPane title={text("Explorer", "资源管理器")}>
        <div className="view-empty">
          {text("You have not opened a folder yet.", "还没有打开文件夹。")}
          <button className="primary wide" onClick={() => void pickFolder()}>{text("Open Folder", "打开文件夹")}</button>
        </div>
      </ViewPane>
    )
  ) : sideView === "processes" ? (
    <ProcessesView workDir={workDir} onChanged={setProcessCount}
      onOpenChat={(folder, chatId) => openSession(folder, chatId, true)} />
  ) : sideView === "scm" ? (
    <ScmView workDir={workDir} repo={repo} chatTitle={selectedChat?.title || selectedChat?.last_task || ""}
      pending={pending} busy={running === selected && selected !== null} refreshKey={refreshTick}
      activePath={shownTab?.kind === "diff" ? `${shownTab.source.chatId ?? ""}\n${shownTab.path}` : ""}
      onOpenDiff={(source, path, branch) => openTab("diff", source, path, { pin: true, branch })}
      onOpenChanges={(chatId, branch) => openTab("changes", { workDir, chatId }, "", { pin: true, branch })}
      onMerge={() => branchAction(selected!, () => api.merge(selected!))}
      onKeep={() => branchAction(selected!, () => api.keep(selected!))}
      onDiscard={() => branchAction(selected!, () => api.discard(selected!))}
      onRefresh={refresh} />
  ) : (
    <ProjectsView projects={projectList?.projects ?? []} scratch={projectList?.scratch ?? null} workDir={inChat ? "" : workDir}
      pending={repo?.pending ?? []} selected={selected} runningChat={running} collapsed={collapsedProjects}
      onToggle={(path) => remember({
        projects_collapsed: collapsedProjects.some((c) => samePath(c, path))
          ? collapsedProjects.filter((c) => !samePath(c, path)) : [...collapsedProjects, path],
      })}
      onSelect={(project, chatId) => {
        if (!samePath(project, workDir)) chooseDir(project); // the chat's project becomes the window's
        setSelected(chatId);
        setHomeOpen(false);
      }}
      onNew={(project) => { if (samePath(project, workDir)) setSelected(null); else chooseDir(project); setHomeOpen(false); }}
      onFiles={(project) => { if (!samePath(project, workDir)) chooseDir(project); showView("explorer"); }}
      onDelete={deleteChat}
      onForget={(path) => api.forgetFolder(path).then((r) => { setRecent(r); refresh(); })
        .catch((e) => setError(String(e.message ?? e)))}
      onOpenFolder={() => void pickFolder()} onRefresh={refresh}
      subtaskTick={subtaskTick} activeSubtask={editorOpen && shownTab?.kind === "subtask" ? shownTab.path : null}
      onOpenSub={(project, chat, subtask) => openSubSession(project, chat.id, subtask.id, subtaskHeadline(subtask.task))}
      devices={seeDevices ? (
        <DevicesSection open={setRemoteChat} active={remoteChat} onSettings={() => setSettingsTab("devices")}
          folded={settings.devices_folded === true} onFold={(folded) => remember({ devices_folded: folded })}
          height={Number(settings.devices_height) || DEVICES_HEIGHT} onHeight={(h) => remember({ devices_height: h })} />
      ) : undefined} />
  );

  return (
    <LanguageContext.Provider value={language}>
    <RevealContext.Provider value={revealLabel && !remoteChat ? { label: revealLabel, show: revealFile } : null}>
    <div className="app">
      <TitleBar
        project={<ProjectMenu workDir={workDir} recent={recent?.folders ?? []} scratch={recent?.scratch ?? ""}
          onOpen={chooseDir} onBrowse={pickFolder}
          onForget={(path) => api.forgetFolder(path).then(setRecent).catch((e) => setError(String(e.message ?? e)))} />}
        folderName={inChat ? text("Chat", "聊天") : workDir ? (workDir === recent?.scratch ? text("scratch", "临时工作区") : basename(workDir)) : ""}
        onCommandCenter={() => openQuick("palette")}
        sidebarOpen={sidebarOpen} onToggleSidebar={toggleSidebar}
        editorOpen={editorOpen} onToggleEditor={() => setEditorOpen(!editorOpen)}
        home={showHome} onHome={goHome} dark={dark} onToggleTheme={toggleTheme}
        monitor={<MonitorCapsule workDir={workDir} refreshKey={refreshTick} open={monitorOpen} onOpen={setMonitorOpen}
          events={tasks.length ? tasks[tasks.length - 1].events : null} running={!!live?.running && live.chatId === selected} />} />
      <SubStreamsContext.Provider value={subStreams}>
      <OpenSubSessionContext.Provider value={selected
        ? (id, headline) => openSubSession(workDir, selected, id, headline)
        : null}>
      <div className="workbench">
        <ActivityBar view={sideView} sidebarOpen={sidebarOpen} onView={clickView}
          badges={{ scm: scmCount, processes: processCount }} menu={gearMenu} home={showHome} onHome={goHome}
          area={inChat ? "chat" : "projects"} running={areaRunning} onArea={clickArea} />
        {sidebarOpen && (
          <>
            <aside className="sidebar" style={{ width: sidebarWidth }}>
              {sideContent}
            </aside>
            <Sash side="left" width={sidebarWidth} min={170} max={640}
              onWidth={(w) => setDragWidth((d) => ({ ...d, sidebar: w }))}
              onDone={(w) => { remember({ sidebar_width: w }); setDragWidth((d) => ({ ...d, sidebar: undefined })); }}
              onReset={() => remember({ sidebar_width: null })}
              onCollapse={() => { remember({ sidebar_hidden: true }); setDragWidth((d) => ({ ...d, sidebar: undefined })); }} />
          </>
        )}
        <main className="main">
          {remoteChat ? <RemoteChatView chat={remoteChat} onClose={() => setRemoteChat(null)} onChat={setRemoteChat} />
          : showHome ? (
            <HomeView dark={dark} wallpaper={wallpaper} scene={homeScene} background={homeBackground} sidebarOpen={sidebarOpen} projects={projectList} runningChat={running}
              recent={recent?.folders ?? []} scratch={recent?.scratch ?? ""} workDir={inChat ? "" : workDir}
              holidayRegions={calendarRegions(settings.home_holiday_regions)}
              onOpenSession={(folder, chatId) => openSession(folder, chatId)} onNewSession={newSession}
              onNewChat={() => { openChat(null); showView("chat"); }}
              onOpenFolder={() => void pickFolder()}
              onProcesses={() => showView("processes")} onSettings={() => openSettings()}
              onSessions={() => showView(inChat ? "chat" : "chats")} />
          ) : <>
          {!inChat && <ChatHeader chat={selectedChat} pending={pending} repo={repo} options={options} onOptions={setOptions}
            onLocation={(where) => void chooseLocation(where)}
            onOpenChanges={openChanges}
            onInitGit={workDir && !samePath(workDir, recent?.scratch ?? "") ? () => setGitInitOpen(true) : undefined} />}
          <OpenFileContext.Provider value={workDir ? openFromTool : null}>
            <Transcript key={selected ?? "new"} tasks={tasks} onOpenAttachment={setViewing} compact={inChat} maxCost={maxCost}
              onRetry={mode === "idle" ? (task) => run(task.task, taskAttachments(task.events)) : undefined}
              onContinue={mode === "idle" ? (task) => run(task.task, [], task.id) : undefined}
              backdrop={homeScene === "sketch" ? <SketchScene /> : homeScene === "paper" ? <PaperScene dark={dark} mode={wallpaper} /> : null}
              empty={recent === null && !workDir ? null
                : inChat ? <ChatWelcome onExample={(value) => setSuggestion((s) => ({ text: value, n: (s?.n ?? 0) + 1 }))} />
                : <Welcome repo={repo} location={options.location} base={options.base} />} />
          </OpenFileContext.Provider>
          <Composer mode={mode} onRun={run} files={files} chat={inChat} draftKey={`${workDir}\n${selected ?? "new"}`} suggestion={suggestion}
            model={currentModel} visionModels={visionModels} onPickModel={chooseModel}
            onSteer={(text, attachments) =>
              socket.current?.send({ type: "steer", text, attachments: attachments.map((a) => a.id) }) || notSent()}
            onStop={stop} stop={halted ? "halted" : stopSent || stage === "requested" ? "requested" : ""} />
        </>}
        </main>
        {editorOpen && (
          <>
            <Sash side="right" width={shownEditorWidth} min={260} max={editorMax}
              onWidth={(w) => setDragWidth((d) => ({ ...d, editor: w }))}
              onDone={(w) => { remember({ editor_width: w }); setDragWidth((d) => ({ ...d, editor: undefined })); }}
              onReset={() => remember({ editor_width: null })} />
            <div className="editor-part" style={{ width: shownEditorWidth }}>
              <EditorGroup tabs={tabs} activeId={shownTab?.id ?? null} refreshKey={refreshTick} dark={dark}
                sideBySide={sideBySide} onSideBySide={(on) => remember({ diff_side_by_side: on })}
                onActivate={setActiveTab} onClose={closeTab} onCloseAll={() => closeTabs(() => false)}
                onPin={(id) => setTabs(tabs.map((t) => (t.id === id ? { ...t, preview: false } : t)))}
                onOpen={openTab} />
            </div>
          </>
        )}
      </div>
      </OpenSubSessionContext.Provider>
      </SubStreamsContext.Provider>
      <StatusBar
        machine={REMOTE_NAME || switching || ""} connecting={!!switching} onMachine={() => openQuick("machines")}
        online={online} workDir={workDir} repo={repo} chatBranch={pending} onBranch={() => showView("scm")}
        running={running !== null ? { started: liveStarted ?? Date.now() / 1000, here: mode === "running-here", halted } : null}
        onRunning={() => {
          const entry = [...(projectList?.projects ?? []), ...(projectList?.scratch ? [projectList.scratch] : []),
            ...(projectList?.chat ? [projectList.chat] : [])].find((p) => p.chats.some((c) => c.id === running));
          if (entry && !samePath(entry.path, workDir)) chooseDir(entry.path);
          if (running) setSelected(running);
          setHomeOpen(false);
          showView(entry && samePath(entry.path, chatHome) ? "chat" : "chats");
        }}
        modelName={models?.error ? text("No models", "没有模型") : currentModel ? shortName(currentModel.name) : (mainModel || (autoUnresolved ? text("auto · none loaded", "自动 · 未加载模型") : text("main role", "主角色")))}
        model={currentModel ?? undefined}
        modelWarning={models?.error ? text(`No models configured: ${models.error}`, `没有配置模型：${models.error}`)
          : autoUnresolved ? text("The role follows the loaded model, but the server reports none (is it running?)", "这个角色跟随已加载的模型，但服务器报告没有加载任何模型（它在运行吗？）") : ""}
        switching={mode === "running-here"} onModel={() => setModelMenu(!modelMenu)}
        effort={effortLevels.length > 1 ? effortLabel(effort) : ""}
        pet={desktopApp ? petOn : undefined} onPet={() => remember({ pet_enabled: !petOn })}
        review={review} reviewer={reviewer ? shortName(reviewer) : ""}
        onReview={(right) => setReviewMenu(reviewMenu === null ? right : null)}
        images={imageService} imageMenuOpen={imageMenu !== null}
        onImages={(right) => setImageMenu(imageMenu === null ? right : null)}
        agentMode={agentMode} onAgentMode={() => openQuick("mode")} chat={inChat}
        cloud={hasCloudSwitch ? allowCloud : undefined} onCloud={() => remember({ allow_cloud: !allowCloud })}
        steps={maxSteps} onSteps={() => openQuick("steps", String(maxSteps))}
        cost={maxCost} onCost={() => openQuick("cost", String(maxCost))}
        notification={!!error} onNotifications={() => setToastHidden(!toastHidden)}
        processes={processCount} onProcesses={() => showView("processes")}
        sharing={sharing} onSharing={() => setSettingsTab("devices")} />
      {imageMenu !== null && (
        <ImageGenMenu images={imageService} right={imageMenu} saving={imageSaving} onChange={changeImages}
          onConfigure={() => { setImageMenu(null); setSettingsTab("images"); }} onClose={() => setImageMenu(null)} />
      )}
      {reviewMenu !== null && (
        <ReviewMenu on={review} onToggle={(on) => remember({ review: on })} models={models?.models ?? []}
          role={reviewerRole} autoModel={models?.auto_model ?? ""} right={reviewMenu}
          hint={reviewHint} onHintDone={() => remember({ review_hint_dismissed: true })}
          onPick={pickReviewer} onConfigure={() => setModelsOpen(true)} onClose={() => setReviewMenu(null)} />
      )}
      {modelMenu && (
        <ModelMenu models={models?.models ?? []} mainModel={mainModel} selected={model}
          mainLabel={mainModel || (autoUnresolved ? "auto · no model loaded" : "main role")}
          switching={mode === "running-here"} effort={effort} effortLevels={effortLevels}
          onPick={chooseModel} onEffort={changeEffort} onConfigure={() => setModelsOpen(true)}
          onClose={() => setModelMenu(false)} />
      )}
      {notice && !error && (
        <div className="notification auto-kept" role="status">
          <Codicon name="info" className="notification-icon info" />
          <div className="notification-text">{autoKeptText(notice, text)}</div>
          <button className="action" title={text("Clear Notification", "清除通知")} aria-label={text("Clear Notification", "清除通知")} onClick={() => setNotice(null)}>
            <Codicon name="close" />
          </button>
        </div>
      )}
      {error && !toastHidden && (
        <div className="notification" role="alert">
          <Codicon name="error" className="notification-icon" />
          <div className="notification-text">
            {error}
            {resend?.error === error && (
              <div className="notification-actions">
                <button className="primary" onClick={() => { setError(""); run(resend.text, resend.attachments); }}>
                  <Codicon name="refresh" /> {text("Send Again", "重新发送")}
                </button>
              </div>
            )}
          </div>
          <button className="action" title={text("Clear Notification", "清除通知")} aria-label={text("Clear Notification", "清除通知")} onClick={() => setError("")}>
            <Codicon name="close" />
          </button>
        </div>
      )}
      {quick && quickSource && (
        <QuickInput key={`${quick.kind}:${quick.initial}`} source={quickSource} initial={quick.initial} onClose={() => setQuick(null)} />
      )}
      {pickerOpen && <FolderPicker start={workDir} onPick={chooseDir} onClose={() => setPickerOpen(false)} />}
      {settingsTab && <ModelsDialog tab={settingsTab} onClose={() => { setSettingsTab(null); setImageTick((t) => t + 1); }}
        onChanged={loadModels} onImageSaved={setImageService} workDir={workDir} memoryFolder={inChat ? "" : workDir} general={{
          theme: themeChoice, onTheme: (value) => remember({ theme: value === "system" ? null : value }),
          language, onLanguage: (value) => remember({ language: value }),
          wallpaper, onWallpaper: (value) => remember({ home_wallpaper: value === "animated" ? null : value }),
          scene: homeScene, background: homeBackground, backgrounds: homeBackgrounds,
          onScene: (value) => remember({ home_scene: value === "sketch" ? null : value }),
          onBlank: () => remember({ home_scene: "custom", home_background: null }),
          holidayRegions: calendarRegions(settings.home_holiday_regions),
          onHolidayRegions: (regions) => remember({ home_holiday_regions: regions }),
          sideBySide, onSideBySide: (on) => remember({ diff_side_by_side: on }),
          agentMode, onAgentMode: (value) => remember({ agent_mode: value }),
          review, onReview: (on) => remember({ review: on }),
          editDiagnostics, onEditDiagnostics: (on) => remember({ edit_diagnostics: on ? null : false }),
          stepExtension, onStepExtension: (on) => remember({ step_extension: on ? null : "off" }),
          planApproval: settings.plan_approval === true, onPlanApproval: (on) => remember({ plan_approval: on ? true : null }),
          stepDriver: settings.step_driver === true, onStepDriver: (on) => remember({ step_driver: on ? true : null }),
          stepReview, onStepReview: (value) => remember({ step_review: value === "auto" ? null : value }),
          cloud: hasCloudSwitch ? allowCloud : undefined, onCloud: (on) => remember({ allow_cloud: on }),
          steps: maxSteps, onSteps: (value) => remember({ max_steps: value }),
          cost: maxCost, onCost: (value) => remember({ max_cost: value }),
          memoryToCloud: settings.memory_to_cloud !== false, onMemoryToCloud: (value) => remember({ memory_to_cloud: value }),
          memoryAutoKeep: settings.memory_auto_keep !== false, onMemoryAutoKeep: (on) => remember({ memory_auto_keep: on ? null : false }),
          chatHistorySearch: settings.chat_history_search === true, onChatHistorySearch: (value) => remember({ chat_history_search: value }),
          chapterSessions: settings.chapter_sessions, onChapterSessions: (value) => remember({ chapter_sessions: value }),
          chapterReview: settings.chapter_review, onChapterReview: (value) => remember({ chapter_review: value }),
          pet: desktopApp ? petOn : undefined, onPet: (on) => remember({ pet_enabled: on }),
          windowClose: windowCloseSettings
            ? settings.window_close_behavior === "tray" || settings.window_close_behavior === "ask"
              ? settings.window_close_behavior : "when_busy"
            : undefined,
          onWindowClose: (value) => remember({ window_close_behavior: value === "when_busy" ? null : value }),
          seeDevices, onSeeDevices: (on) => remember({ devices_visible: on }),
          onMachines: REMOTE_NAME ? undefined : () => { setSettingsTab(null); setMachinesOpen(true); },
        }} />}
      {viewing && <AttachmentViewer attachment={viewing} onClose={() => setViewing(null)} />}
      {question && (
        <QuestionDialog request={question} onAnswer={(text) => {
          socket.current?.send({ type: "answer", id: question.id, text });
          setQuestion(null);
        }} />
      )}
      {machinesOpen && remotes && (
        <MachinesDialog view={remotes} onView={setRemotes} onClose={() => setMachinesOpen(false)} />
      )}
      {sshPrompt && (
        <SshPromptDialog key={sshPrompt.id} prompt={sshPrompt} onDone={(answer) => {
          setRemotes((view) => view && { ...view, prompts: view.prompts.filter((p) => p.id !== sshPrompt.id) });
          api.answerSshPrompt(sshPrompt.id, answer).catch((e) => setError(String(e.message ?? e)));
        }} />
      )}
      {gitInitOpen && workDir && (
        <GitInitDialog workDir={workDir} onClose={() => setGitInitOpen(false)} onDone={() => {
          setGitInitOpen(false);
          refresh();
        }} />
      )}
      <ConfirmHost />
      {approval && (
        <ApprovalDialog request={approval} onAnswer={(allow) => {
          socket.current?.send({ type: "approval", id: approval.id, allow });
          setApproval(null);
        }} />
      )}
    </div>
    </RevealContext.Provider>
    </LanguageContext.Provider>
  );
}

/** Chat's empty page and a few ways to get started. */
function ChatWelcome({ onExample }: { onExample: (text: string) => void }) {
  const text = useText();
  const examples = [
    text("Explain how a heat pump works, simply", "简单解释一下热泵的工作原理"),
    text("Write a short story about a lighthouse keeper, in three chapters", "写一篇守灯人的短篇故事，分三章"),
    text("Chart the world's population by continent", "把各大洲的人口画成图表"),
    text("Draw a fox reading a book under a tree, watercolour", "用水彩画一只在树下读书的狐狸"),
  ];
  return (
    <div className="welcome chat-welcome">
      <h2>{text("What shall we talk about?", "今天想聊些什么？")}</h2>
      <p>{text("No project, no branches: this chat keeps its stories, charts and pictures in a folder of its own.", "每段聊天有自己的文件夹，用来保存生成的故事、图表和图片。")}</p>
      {/* Each puts its text in the message box, to be changed or sent as it is. */}
      <div className="chat-examples" role="group" aria-label={text("Examples", "示例")}>
        {examples.map((example) => (
          <button key={example} className="chat-example" onClick={() => onExample(example)}
            title={text("Put this in the message box", "填入输入框")}>
            <Codicon name="comment" /> {example}
          </button>
        ))}
      </div>
    </div>
  );
}

/** A new session's empty page in a project: where the agent will work, and what to ask it. */
function Welcome({ repo, location, base }: { repo: RepoState | null; location: WorkLocation; base: string }) {
  const text = useText();
  // The branch the new one starts from: the one picked in the header, else the checked-out one.
  const branch = base || (repo?.branch ?? text("the current commit", "当前提交"));
  return (
    <div className="welcome">
      <h2>{text("What should the agent do?", "想让助手做什么？")}</h2>
      {repo?.repo && location === "branch" ? (
        <p>
          {text("This session will work on its own branch, starting from ", "此会话将从 ")}<strong>{branch}</strong>
          {text(". Your checkout stays untouched until you review the changes and merge them.", " 创建独立分支，审阅并合并后才会更新当前工作区。")}
        </p>
      ) : repo?.repo ? (
        <p>
          {text("The agent will edit files in this folder. ", "助手会在此文件夹中编辑文件。")}
          {location === "commit"
            ? <>{text("Each task's changes are committed on ", "每个任务的更改将提交到 ")}<strong>{branch}</strong>{text(".", "。")}</>
            : text("Nothing is committed: the changes stay in your working tree.", "更改会保存在工作树中。")}
        </p>
      ) : (
        <p>{text("This folder is not a git repository, so the agent will edit files in place.", "此文件夹没有 Git 仓库，助手会就地编辑文件。")}</p>
      )}
      <p className="dim">
        {text('Examples: "the tests fail, find and fix the bug" · paste a screenshot and ask what looks wrong · attach a paper (PDF) and ask for an implementation plan',
          "比如请助手找出测试失败的原因，粘贴截图请助手诊断，或附上论文 PDF 请助手拟一份实现方案。")}
      </p>
      <p className="dim small welcome-keys">
        <kbd>Ctrl</kbd>+<kbd>P</kbd> {text("open a file", "打开文件")} · <kbd>Ctrl</kbd>+<kbd>Shift</kbd>+<kbd>P</kbd> {text("all commands", "查看命令")}
        {text(" · type ", " · 输入 ")}<kbd>@</kbd> {text("in the box below to mention a file", "引用文件")}
      </p>
    </div>
  );
}
