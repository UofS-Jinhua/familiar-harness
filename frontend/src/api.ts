// REST and WebSocket access to the local Familiar server.
// The token arrives in the URL fragment (#token=...), which browsers never send to servers.

export type AgentEvent = { type: string; citations?: CitationReport; [key: string]: any };

/** Evidence recorded before the final answer was accepted. Older finish events omit it. */
export interface CitationReport {
  citations: number;
  documents: string[];
  problems: string[];
  unread_pages: string[];
  web_read: number;
  web_cited: number;
  web_unread: string[];
  /** Added after the first version of citation reports. */
  numbers_unmatched?: string[];
  review?: {
    model: string; checked: number; skipped: number; unsupported: string[];
    unclear: number; cost: number; tokens: number;
  } | null;
}

export interface PendingBranch {
  chat_id: string;
  branch: string;
  base: string;
  commits: number;
  files: number;
  checked_out: boolean;
}

export interface RepoState {
  repo: string | null;
  branch: string | null;
  dirty_files: number;
  pending: PendingBranch[];
  branches: string[];
  /** Tasks working directly in this repository commit there: Familiar initialized it, or the user chose so (H30). */
  direct_commits?: boolean;
  /** Where a new session works by default, as chosen for this repository (H30). */
  location?: WorkLocation | null;
}

/** branch: its own branch and worktree; commit: the checked-out branch, a commit per task; folder: the same, nothing committed. */
export type WorkLocation = "branch" | "commit" | "folder";

export interface GitInitPreview {
  gitignore: string;
  /** The folder's own .gitignore, which is kept, or null. */
  existing: string | null;
}

/** A private snapshot directory under data/snapshots (H28): "gone", "unreachable" (drive or share missing) or "unknown". */
export interface SnapshotDir {
  key: string;
  folder: string;
  size: number;
  reason: "" | "gone" | "unreachable" | "unknown";
  chats: number;
}

/** A chat whose worktree folder is on disk (H29). size is null until the server has measured it. */
export interface WorktreeRow {
  chat_id: string;
  title: string;
  project: string;
  repo: string;
  path: string;
  branch: string;
  base: string;
  last: number;
  ahead: number;
  dirty: boolean;
  local: string[];
  running: "" | "here" | "elsewhere";
  size: number | null;
}

/** A folder under .la-worktrees no chat owns, or a stale `git worktree list` entry. */
export interface StrayWorktree {
  repo: string;
  path: string;
  kind: "folder" | "stale";
  size: number | null;
}

export interface AutoKept {
  at: number;
  items: { chat_id: string; title: string; branch: string; repo: string; status: string; local: string[] }[];
}

export interface WorktreesView {
  worktrees: WorktreeRow[];
  strays: StrayWorktree[];
  snapshots: SnapshotDir[];
  auto_keep_days: number;
  auto_kept: AutoKept;
}

export interface ChatRecord {
  id: string;
  created: number;
  work_dir: string;
  title: string;
  task_count: number;
  last_task: string;
  last_reason: string;
  /** The last task's code or research verdict, or an empty string on older tasks. */
  last_verdict?: string;
  branch: string;
  base: string;
  /** When its last task started (or the chat was created). */
  updated: number;
  /** Sub-agent runs (Task, readers) under its tasks. */
  subtask_count: number;
  /** A task of it runs now: in this window's server ("here") or another Familiar here, e.g. `fam run` ("elsewhere"). */
  running?: "" | "here" | "elsewhere";
}

/** One sub-agent run of a chat, for the side bar (its events come with ``api.subtask``). */
export interface SubtaskSummary {
  id: string;
  parent_id: string;
  /** What it was asked. */
  task: string;
  created: number;
  finished: number | null;
  success: boolean | null;
  reason: string;
  steps: number;
  total_tokens: number;
  model: string;
}

/** A folder in the side bar's project tree, with its chats (newest activity first). */
export interface ProjectEntry {
  path: string;
  chats: ChatRecord[];
}

export interface ProjectsView {
  /** Most recent activity first. */
  projects: ProjectEntry[];
  scratch: ProjectEntry;
  /** Chat: conversations without a project, each with a folder of its own (absent from older devices). */
  chat?: ProjectEntry;
}

export interface TaskRecord {
  effort?: string;
  id: string;
  chat_id: string;
  created: number;
  finished: number | null;
  task: string;
  result: string;
  success: boolean | null;
  reason: string;
  model: string;
  steps: number;
  continues: string;
  cost: number;
  events: AgentEvent[];
}

export type TaskWorkPlace =
  | { kind: "branch"; where: string; commits: "chat-branch" }
  | { kind: "folder"; where: string; commits: "current-branch" | "none" };

export interface ModelInfo {
  effort_levels: Record<string, Record<string, unknown>>;
  default_effort: string;
  name: string;
  provider: string;
  context_length: number;
  thinking: string;
  notes: string;
  /** What the status bar shows instead of the name; "" shows the name. */
  display_name?: string;
  vision: boolean;
  switchable: boolean;
  local: boolean;
  loaded: boolean; // the server currently holds it in memory (LM Studio)
}

export interface ModelsPayload {
  error?: string;
  models: ModelInfo[];
  roles: Record<string, { model: string; thinking: boolean | null }>;
  /** What the "auto" role target resolves to right now (the model the server has loaded). */
  auto_model?: string | null;
}

export interface AttachmentInfo {
  id: string;
  name: string;
  mime: string;
  kind: "image" | "pdf" | "docx" | "xlsx" | "pptx" | "text" | "file";
  size: number;
  pages: number; // pages of a PDF, sheets of a workbook, slides of a deck
  chars: number;
  lines: number;
  images?: number; // pictures in a Word document or PowerPoint deck
  path?: string; // where the agent finds it, in events
}

export interface ProviderView {
  name: string;
  base_url: string;
  type: string;
  api_key_env: string;
  has_key: boolean;
  max_concurrency: number;
  discovery: string;
  local: boolean;
  timeout: number;
}

export interface ModelSpec {
  effort_levels: Record<string, Record<string, unknown>>;
  default_effort: string;
  name: string;
  provider: string;
  model_id: string;
  context_length: number;
  continue_at: number;
  thinking: "toggle" | "always" | "never";
  thinking_off: Record<string, unknown>;
  max_output_tokens: number;
  max_output_tokens_first: number; // the first step of a session (planning); 0 = the same
  max_thinking_tokens: number; // how far one reply may think before it is stopped; 0 = unbounded
  price_input: number; // USD per million tokens
  price_output: number;
  price_cached: number; // input read from the server's prompt cache; 0 = the input price
  extra_params: Record<string, unknown>;
  /** Request params for tasks in one mode ("write" or "chat"), over extra_params and under the effort level. */
  mode_params: Record<string, Record<string, unknown>>;
  notes: string;
  display_name?: string;
  vision: boolean;
  switchable: boolean;
  /** How firmly the harness holds it: strict, standard, light; "" = by where it runs (local strict, cloud standard). */
  guidance?: "" | "strict" | "standard" | "light";
  max_subtask_context: number;
  max_parallel_subtasks: number;
  local?: boolean;
  loaded?: boolean | null;
  registered?: boolean;
}

export interface Preset {
  id: string;
  label: string;
  base_url: string;
  api_key_env: string;
  max_concurrency: number;
  discovery: string;
  key_url: string;
  note: string;
}

export interface RegistryView {
  path: string;
  providers: ProviderView[];
  models: ModelSpec[];
  roles: Record<string, { model: string; thinking: boolean | null }>;
  role_names: string[];
  thinking_modes: string[];
  presets: Preset[];
  auto_model: string | null;
  auto_label: string; // "auto"
  task_label?: string; // "task": a helper role uses its task's model, local or cloud
  helper_roles?: string[]; // the roles that may follow the task

}

export interface ProbeResult {
  name: string;
  ok: boolean;
  detail: string;
}

export interface Changes {
  branch: string | null;
  base?: string;
  checked_out?: boolean;
  commits?: [string, string][];
  stat?: string;
  diff?: string;
  truncated?: boolean;
}

export interface MergeResult {
  status: "merged" | "nothing" | "conflict" | "failed";
  message: string;
  commit: string | null;
  notes: string[];
}

export interface DirListing {
  path: string;
  parent: string | null;
  entries: { name: string; path: string; repo: boolean }[];
  recent?: string[];
  repo?: boolean;
}

export interface RecentFolders {
  folders: string[];
  scratch: string;
  chat?: string;
}

/** Which tree the Files view shows: the folder itself, or a chat's worktree (``chatId``). */
export interface FileSource {
  workDir: string;
  chatId: string | null;
}

/** Git status of a path: M, A, D, T, or U (untracked); "" when unchanged or outside git. */
export interface TreeEntry {
  name: string;
  path: string;
  dir: boolean;
  size: number;
  status: string;
  ignored: boolean;
  deleted: boolean;
}

export interface TreeListing {
  root: string;
  git: boolean;
  label: string;
  entries: TreeEntry[];
  truncated: boolean;
}

export interface ChangedFiles {
  root: string;
  git: boolean;
  label: string;
  files: { path: string; status: string }[];
  truncated: boolean;
}

export interface FileContent {
  path: string;
  root: string;
  git: boolean;
  label: string;
  status: string;
  size: number;
  kind: "text" | "image" | "binary" | "missing";
  text: string;
  encoding: string;
  truncated: boolean;
  diff: string;
  diff_truncated: boolean;
  /** The text at the base (HEAD, or where the chat started), for a side-by-side diff; "" when there was none. */
  base_text: string;
  base_truncated: boolean;
}

function readFragment(): URLSearchParams {
  return new URLSearchParams(window.location.hash.slice(1));
}

const fragment = readFragment();

function remembered(key: string, value: string | null): string {
  try {
    if (value) sessionStorage.setItem(key, value);
    return value ?? sessionStorage.getItem(key) ?? "";
  } catch {
    return value ?? "";
  }
}

export const TOKEN = remembered("la-token", fragment.get("token"));
export const INITIAL_DIR = fragment.get("dir") ?? "";
/** Set when this page is another machine's UI, opened from the machine switcher of this computer's app. */
export const REMOTE_NAME = fragment.get("remote") ?? "";
// Only the browser/window actually opened by the local launcher receives this capability.
const LOCAL_TOKEN = fragment.get("local") ?? "";

async function request<T>(method: string, path: string, query?: Record<string, string>, body?: unknown): Promise<T> {
  const url = new URL(`/api${path}`, window.location.origin);
  for (const [k, v] of Object.entries(query ?? {})) url.searchParams.set(k, v);
  const headers: Record<string, string> = { Authorization: `Bearer ${TOKEN}` };
  if (LOCAL_TOKEN && !REMOTE_NAME) headers["X-Familiar-Local"] = LOCAL_TOKEN;
  let payload: BodyInit | undefined;
  if (body instanceof Blob) {
    payload = body;
    headers["Content-Type"] = body.type || "application/octet-stream";
  } else if (body !== undefined) {
    payload = JSON.stringify(body);
    headers["Content-Type"] = "application/json";
  }
  const response = await fetch(url, { method, headers, body: payload });
  if (!response.ok) {
    let detail = response.statusText;
    try {
      detail = (await response.json()).detail ?? detail;
    } catch {
      /* not JSON */
    }
    throw new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
  }
  return response.json() as Promise<T>;
}

const blobUrls = new Map<string, Promise<string>>();

/** An object URL for a stored attachment (fetched with the token header, so the token never appears in a URL). */
export function attachmentUrl(id: string): Promise<string> {
  let url = blobUrls.get(id);
  if (!url) {
    url = fetch(`/api/attachments/${id}`, { headers: { Authorization: `Bearer ${TOKEN}` } })
      .then((r) => {
        if (!r.ok) throw new Error(r.statusText);
        return r.blob();
      })
      .then((blob) => URL.createObjectURL(blob));
    url.catch(() => blobUrls.delete(id));
    blobUrls.set(id, url);
  }
  return url;
}

const backgroundUrls = new Map<string, Promise<string>>();

/** An object URL for one of the home page's background pictures (with the token header, like attachments). The
 *  name is the picture's content, so one fetch serves the page and the thumbnail in Settings alike. */
export function homeBackgroundUrl(name: string): Promise<string> {
  let url = backgroundUrls.get(name);
  if (!url) {
    url = fetch(`/api/home-backgrounds/${encodeURIComponent(name)}`, { headers: { Authorization: `Bearer ${TOKEN}` } })
      .then((r) => {
        if (!r.ok) throw new Error(r.statusText);
        return r.blob();
      })
      .then((blob) => URL.createObjectURL(blob));
    url.catch(() => backgroundUrls.delete(name));
    backgroundUrls.set(name, url);
  }
  return url;
}

function forgetBackgroundUrl(name: string) {
  backgroundUrls.get(name)?.then((u) => URL.revokeObjectURL(u), () => undefined);
  backgroundUrls.delete(name);
}

const enc = encodeURIComponent;

function sourceQuery(source: FileSource, path: string): Record<string, string> {
  return source.chatId ? { chat_id: source.chatId, path } : { work_dir: source.workDir, path };
}

/** An object URL for an image in the project tree (fetched with the token header, like attachments). */
export async function projectFileUrl(source: FileSource, path: string): Promise<string> {
  const url = new URL("/api/file/raw", window.location.origin);
  for (const [k, v] of Object.entries(sourceQuery(source, path))) url.searchParams.set(k, v);
  const response = await fetch(url, { headers: { Authorization: `Bearer ${TOKEN}` } });
  if (!response.ok) throw new Error(response.statusText);
  return URL.createObjectURL(await response.blob());
}

export const api = {
  upload: (file: Blob, name: string) => request<AttachmentInfo>("POST", "/attachments", { name }, file),
  registry: () => request<RegistryView>("GET", "/registry"),
  remotes: () => request<RemotesView>("GET", "/remotes"),
  putRemote: (name: string, body: { host: string; forwards: string[]; ui: string; commands: Record<string, string> }) =>
    request<RemotesView>("PUT", `/remotes/${enc(name)}`, undefined, body),
  deleteRemote: (name: string) => request<RemotesView>("DELETE", `/remotes/${enc(name)}`),
  connectRemote: (name: string) => request<RemotesView>("POST", `/remotes/${enc(name)}/connect`),
  /** Run one of the machine's named commands over ssh. Only names it already has are accepted. */
  runRemote: (name: string, command: string) => request<RemoteRun>("POST", `/remotes/${enc(name)}/run`, undefined, { command }),
  disconnectRemote: (name: string) => request<RemotesView>("POST", `/remotes/${enc(name)}/disconnect`),
  /** Hand ssh the answer (null cancels). It goes straight to the waiting ssh process and is not kept. */
  answerSshPrompt: (id: string, answer: string | null) =>
    request<{ ok: boolean }>("POST", `/ssh-prompts/${enc(id)}`, undefined, answer === null ? { cancel: true } : { answer }),
  skills: (workDir: string) => request<SkillList>("GET", "/skills", { work_dir: workDir }),
  /** Whether this device shows itself to the owner's other Tailscale devices (docs/devices.md). */
  share: () => request<ShareState>("GET", "/share"),
  setShare: (enabled: boolean) => request<ShareState>("PUT", "/share", undefined, { enabled }),
  /** Per-model speed, cache and draft numbers for a project, and cloud spending (familiar/monitor.py). */
  monitor: (workDir: string, period: UsagePeriod = "7d", scope: "project" | "all" = "project") =>
    request<MonitorView>("GET", "/monitor", { work_dir: workDir, period, scope }),
  /** Store a picture for the home page and show it; the server keeps the last five (background_api.py). */
  addHomeBackground: (file: Blob) => request<Record<string, unknown>>("PUT", "/home-backgrounds", undefined, file),
  showHomeBackground: (name: string) => request<Record<string, unknown>>("POST", `/home-backgrounds/${enc(name)}/show`),
  removeHomeBackground: async (name: string) => {
    const result = await request<Record<string, unknown>>("DELETE", `/home-backgrounds/${enc(name)}`);
    forgetBackgroundUrl(name);
    return result;
  },
  /** What Familiar's tasks started that still runs (familiar/processes.py), and stopping it. */
  processes: (chatId = "", folder = "") => request<{ processes: ProcessInfo[] }>("GET", "/processes", { chat_id: chatId, folder }),
  stopProcesses: (body: { pids?: number[]; task_id?: string; chat_id?: string; folder?: string; all?: boolean }) =>
    request<{ stopped: number[] }>("POST", "/processes/stop", undefined, body),
  /** The facts kept for a chat's folder (.familiar/memory.md), and keeping more of them. */
  memory: (chatId: string) => request<ProjectMemory>("GET", "/memory", { chat_id: chatId }),
  keepMemory: async (chatId: string, taskId: string, facts: (MemoryItem | string)[]) => {
    const result = await request<ProjectMemory & { added: string[] }>("POST", "/memory", undefined, { chat_id: chatId, task_id: taskId, facts });
    window.dispatchEvent(new Event("familiar-memory-changed"));
    return result;
  },
  memories: (folder: string) => request<MemoriesView>("GET", "/memories", { folder }),
  addMemoryEntry: (folder: string, item: MemoryItem) =>
    request<{ added: boolean }>("POST", "/memories", { folder }, { item }),
  editMemoryEntry: (folder: string, item: MemoryItem, text: string, changes: { scope?: MemoryItem["scope"]; local_only?: boolean } = {}) =>
    request<{ changed: boolean }>("PUT", "/memories", { folder }, { item, text, ...changes }),
  deleteMemoryEntry: (folder: string, item: MemoryItem) =>
    request<{ changed: boolean }>("DELETE", "/memories", { folder }, { item }),
  undoMemory: (chatId: string, taskId: string, memoryIndex: number, item: MemoryItem) =>
    request<{ changed: boolean }>("DELETE", "/memory", undefined, { chat_id: chatId, task_id: taskId, memory_index: memoryIndex, item }),
  editMemory: (chatId: string, taskId: string, item: MemoryItem, text: string, changes: { scope?: MemoryItem["scope"]; local_only?: boolean } = {}) =>
    request<{ changed: boolean; item: MemoryItem }>("PUT", "/memory", undefined, { chat_id: chatId, task_id: taskId, item, text, ...changes }),
  web: () => request<WebView>("GET", "/web"),
  putWeb: (body: Record<string, unknown>) => request<WebView>("PUT", "/web", undefined, body),
  tryWebSearch: (query: string) => request<{ results: { title: string; url: string; snippet: string }[]; note?: string; source?: string }>(
    "POST", "/web/search", undefined, { query }),
  /** With probe, also whether a ComfyUI machine answers now (two seconds at most). */
  images: (probe = false) => request<ImageServiceView>("GET", "/images", probe ? { probe: "true" } : undefined),
  putImages: (body: Record<string, unknown>) => request<ImageServiceView>("PUT", "/images", undefined, body),
  changeImages: (body: { paused?: boolean; model?: string }) => request<ImageServiceView>("PATCH", "/images", undefined, body),
  /** Make one picture with the saved settings; an object URL for it. */
  tryImage: async (prompt: string): Promise<string> => {
    const response = await fetch(new URL("/api/images/try", window.location.origin), {
      method: "POST", headers: { Authorization: `Bearer ${TOKEN}`, "Content-Type": "application/json" },
      body: JSON.stringify({ prompt }),
    });
    if (!response.ok) {
      let detail = response.statusText;
      try {
        detail = (await response.json()).detail ?? detail;
      } catch {
        /* not JSON */
      }
      throw new Error(detail);
    }
    return URL.createObjectURL(await response.blob());
  },
  putProvider: (name: string, body: Record<string, unknown>) => request<RegistryView>("PUT", `/providers/${enc(name)}`, undefined, body),
  deleteProvider: (name: string, forgetKey: boolean) =>
    request<RegistryView>("DELETE", `/providers/${enc(name)}`, { forget_key: String(forgetKey) }),
  discover: (name: string) => request<{ models: ModelSpec[] }>("GET", `/providers/${enc(name)}/discover`),
  putModel: (name: string, body: Partial<ModelSpec>) => request<RegistryView>("PUT", `/models/${enc(name)}`, undefined, body),
  deleteModel: (name: string) => request<RegistryView>("DELETE", `/models/${enc(name)}`),
  putRoles: (body: Record<string, { model: string; thinking: boolean | null } | null>) =>
    request<RegistryView>("PUT", "/roles", undefined, body),
  testModel: (name: string) => request<{ results: ProbeResult[] }>("POST", `/models/${enc(name)}/test`),
  scratch: () => request<{ path: string }>("GET", "/scratch"),
  files: (workDir: string) => request<{ files: string[]; truncated: boolean }>("GET", "/files", { work_dir: workDir }),
  state: () => request<{ busy: boolean; chat_id?: string; version: string; reveal: boolean; reveal_label: string }>("GET", "/state"),
  reveal: (path: string, source?: FileSource) => request<{ path: string }>("POST", "/reveal", undefined,
    { path, work_dir: source?.workDir, chat_id: source?.chatId }),
  models: () => request<ModelsPayload>("GET", "/models"),
  repo: (workDir: string) => request<RepoState>("GET", "/repo", { work_dir: workDir }),
  /** Remember where new sessions in this repository work (H30); returns the repository's state. */
  setLocation: (workDir: string, location: WorkLocation) =>
    request<RepoState>("PUT", "/git/location", undefined, { work_dir: workDir, location }),
  gitInitPreview: (workDir: string) => request<GitInitPreview>("GET", "/git/init", { work_dir: workDir }),
  /** gitignore null: keep the folder's own. */
  gitInit: (workDir: string, gitignore: string | null) =>
    request<RepoState>("POST", "/git/init", undefined, { work_dir: workDir, gitignore }),
  fs: (path: string) => request<DirListing>("GET", "/fs", { path }),
  /** What the page remembers between starts; the desktop window's storage cannot (a new port each time). */
  settings: () => request<Record<string, any>>("GET", "/settings"),
  pets: () => request<PetList>("GET", "/pets"),
  putSettings: (values: Record<string, unknown>) => request<Record<string, any>>("PUT", "/settings", undefined, values),
  recent: () => request<RecentFolders>("GET", "/recent"),
  /** Put a folder first on the recent list (the next start opens it). */
  openFolder: (path: string) => request<RecentFolders>("POST", "/recent", undefined, { path }),
  forgetFolder: (path: string) => request<RecentFolders>("DELETE", "/recent", { path }),
  tree: (source: FileSource, path: string) => request<TreeListing>("GET", "/tree", sourceQuery(source, path)),
  treeChanges: (source: FileSource) => request<ChangedFiles>("GET", "/tree/changes",
    source.chatId ? { chat_id: source.chatId } : { work_dir: source.workDir }),
  file: (source: FileSource, path: string) => request<FileContent>("GET", "/file", sourceQuery(source, path)),
  projects: () => request<ProjectsView>("GET", "/projects"),
  subtasks: (chatId: string) => request<SubtaskSummary[]>("GET", `/chats/${chatId}/subtasks`),
  /** A sub-agent's run in a chat, with its stored events. */
  subtask: (chatId: string, taskId: string) =>
    request<{ task: TaskRecord; events: AgentEvent[] }>("GET", `/chats/${chatId}/subtasks/${taskId}`),
  orphanedChats: () => request<ChatRecord[]>("GET", "/orphaned-chats"),
  deleteOrphanedChats: (ids: string[]) =>
    request<{ chats: number; tasks: number; attachments: number; snapshots: number }>("POST", "/orphaned-chats/delete", undefined, { ids }),
  /** Private snapshots (data/snapshots) whose folder is gone or unknown and has no chat left (H28). */
  /** The "workspaces and snapshots" panel (H29): chat worktrees on disk, strays, orphan snapshots. */
  worktrees: () => request<WorktreesView>("GET", "/worktrees"),
  /** What the last idle check kept (at is 0 when it kept nothing since the server started). */
  autoKept: () => request<AutoKept>("GET", "/worktrees/auto-kept"),
  deleteStrays: (items: { repo: string; path: string }[]) =>
    request<{ removed: number }>("POST", "/worktrees/strays/delete", undefined, { items }),
  orphanedSnapshots: () => request<SnapshotDir[]>("GET", "/orphaned-snapshots"),
  deleteOrphanedSnapshots: (keys: string[]) =>
    request<{ snapshots: number; bytes: number }>("POST", "/orphaned-snapshots/delete", undefined, { keys }),
  chat: (id: string) => request<{ chat: ChatRecord; tasks: TaskRecord[] }>("GET", `/chats/${id}`),
  /** The owner's other Tailscale devices and what their Familiar shares (docs/devices.md); fetched by this server. */
  devices: () => request<{ devices: DeviceInfo[]; error: string }>("GET", "/devices"),
  deviceProjects: (address: string) => request<ProjectsView>("GET", `/devices/${enc(address)}/projects`),
  /** Run, steer or stop a task on another device, or answer what it asks (docs/devices.md, P3). */
  deviceAct: (address: string, act: "run" | "steer" | "stop" | "answer", body: Record<string, unknown>) =>
    request<{ chat_id?: string; ok?: boolean }>("POST", `/devices/${enc(address)}/${act}`, undefined, body),
  deviceChat: (address: string, chatId: string) =>
    request<{ chat: ChatRecord; tasks: TaskRecord[] }>("GET", `/devices/${enc(address)}/chats/${enc(chatId)}`),
  changes: (id: string) => request<Changes>("GET", `/chats/${id}/changes`),
  /** Delete a chat and its transcript; a chat whose branch still holds commits needs discardBranch. */
  deleteChat: (id: string, discardBranch = false) =>
    request<{ tasks: number; branch: string | null; notes: string[] }>(
      "DELETE", `/chats/${id}`, { discard_branch: String(discardBranch) }),
  merge: (id: string) => request<MergeResult>("POST", `/chats/${id}/merge`),
  keep: (id: string) => request<{ notes: string[] }>("POST", `/chats/${id}/keep`),
  discard: (id: string) => request<{ notes: string[] }>("POST", `/chats/${id}/discard`),
};

export interface Socket {
  /** False when the connection is down and nothing was sent. */
  send: (command: Record<string, unknown>) => boolean;
  close: () => void;
}

/** Connect to the event stream, reconnecting after drops. Events are delivered in batches per frame. */
/** Another device's live events, relayed by this server (the page never connects to the device itself). */
export function connectDevice(address: string, onEvents: (events: AgentEvent[]) => void,
                              onStatus: (online: boolean) => void): Socket {
  return connect(onEvents, onStatus, `/ws/device?address=${encodeURIComponent(address)}&`);
}

export function connect(onEvents: (events: AgentEvent[]) => void, onStatus: (online: boolean) => void,
                        path = "/ws?"): Socket {
  let socket: WebSocket | null = null;
  let closed = false;
  let retry = 500;
  let pending: AgentEvent[] = [];
  let scheduled = false;

  const flush = () => {
    scheduled = false;
    const batch = pending;
    pending = [];
    if (batch.length) onEvents(batch);
  };

  const open = () => {
    const scheme = window.location.protocol === "https:" ? "wss" : "ws";
    socket = new WebSocket(`${scheme}://${window.location.host}${path}token=${encodeURIComponent(TOKEN)}`);
    socket.onopen = () => {
      retry = 500;
      onStatus(true);
    };
    socket.onmessage = (message) => {
      pending.push(JSON.parse(message.data));
      if (!scheduled) {
        scheduled = true;
        requestAnimationFrame(flush);
      }
    };
    socket.onclose = () => {
      onStatus(false);
      if (!closed) {
        setTimeout(open, retry);
        retry = Math.min(retry * 2, 8000);
      }
    };
  };
  open();

  return {
    send: (command) => {
      if (socket?.readyState !== WebSocket.OPEN) return false;
      socket.send(JSON.stringify(command));
      return true;
    },
    close: () => {
      closed = true;
      socket?.close();
    },
  };
}

export interface SkillInfo {
  name: string;
  description: string;
  source: string;
  folder: string;
}

export interface DeviceInfo {
  name: string;
  address: string; // its Tailscale address
  os: string;
  sharing: boolean; // its Familiar answers (the switch is on there)
  version?: string;
  busy?: boolean; // a task runs there now
  refused?: string; // it answered but would not let this device in
}

export interface ShareState {
  enabled: boolean;
  listening: boolean;
  address: string; // this device's Tailscale address, while listening
  port: number;
  error: string; // why it is on but not listening (Tailscale down, port taken)
  watchers: { device: string; live: boolean; last_seen: number }[]; // devices looking now
}

export interface ModelMonitor {
  model: string;
  local: boolean;
  steps: number;
  prompt_tokens: number;
  completion_tokens: number;
  tokens_per_second: number | null;
  prefill_tokens_per_second: number | null;
  first_token_seconds: number | null;
  cache_hit: number | null;
  cache_estimated: boolean;
  draft_tokens: number;
  draft_acceptance: number | null;
  cost: number;
}

export type UsagePeriod = "today" | "7d" | "30d" | "all";

/** One bucket of the Monitor's trend: an hour (today) or a local day. Input split into fresh and cached. */
export interface UsageBucket {
  start: number;
  fresh: number;
  cached: number;
  output: number;
  cost: number;
  steps: number;
}

export interface UsageStats {
  period: UsagePeriod;
  scope: "project" | "all";
  since: number;
  bucket: "hour" | "day";
  totals: { steps: number; fresh: number; cached: number; output: number; reasoning: number; cost: number; tokens: number };
  series: UsageBucket[];
  models: ModelMonitor[];
}

export interface MonitorView {
  work_dir: string;
  steps: number;
  models: ModelMonitor[];
  spend: { project: number; today: number; last_30_days: number; all: number };
  usage: UsageStats;
}

export interface ProcessInfo {
  pid: number;
  parent: number; // 0: it heads a tree in the list
  name: string;
  command: string;
  cwd: string;
  started: number;
  uptime: number; // seconds
  task_id: string;
  chat_id: string;
  chat_title: string;
  folder: string;
  ports: number[]; // TCP ports it listens on
  memory: number; // bytes
  orphaned: boolean; // the Familiar that started it is gone
}

export interface ProjectMemory {
  facts: string[];
  path: string;
  items: MemoryItem[];
  user_items: MemoryItem[];
  user_memory_enabled: boolean;
  chat: boolean;
}

export interface MemoryItem {
  type: "preference" | "user" | "fact" | "pointer" | "check" | "verifier";
  text: string;
  scope: "project" | "all";
  local_only?: boolean;
  replaces?: string;
  action?: "add" | "replace" | "remove" | "confirm";
  original?: MemoryItem & { line: string; index: number };
  /** A check (H22): a hook for the project's .familiar/hooks.yaml; text says why. */
  event?: string;
  matcher?: string;
  script?: string;
  /** A verifier (H24b): a passing verification script, kept as the project skill `name`. */
  name?: string;
  file?: string;
  command?: string;
}

export type RememberedMemory = MemoryItem & { action: "add" | "replace" | "remove" | "confirm"; index: number; undone: boolean };

export interface MemoryEntry extends MemoryItem {
  local_only: boolean;
  kept_at: string;
  stale: boolean;
}

export interface MemoryFile {
  path: string;
  name: string;
  scope: MemoryItem["scope"];
  exists: boolean;
  items: MemoryEntry[];
}

export interface MemoriesView {
  enabled: boolean;
  max_item_chars: number;
  files: MemoryFile[];
}

/** The WebSearch/WebFetch settings (~/.familiar/web.yaml). The key itself never comes back. */
/** Chat's image service (data/images.yaml); the key itself never comes back, only has_key. */
export interface ImageServiceView {
  service: "off" | "openai" | "url" | "comfyui";
  base_url: string;
  provider: string;
  api_key_env: string;
  model: string;
  size: string;
  url: string;
  configured: boolean;
  has_key: boolean;
  services: string[];
  providers: string[];
  /** Stop new pictures without changing the service or workflow. */
  paused: boolean;
  /** comfyui: the preset workflows found in data/comfyui, and what was wrong with the others. */
  presets?: { name: string; title: string; use: string; qualities: string[]; references: string[] }[];
  preset_problems?: string[];
  presets_folder?: string;
  /** comfyui, when probed: "" if the machine answers, else why not. */
  unreachable?: string;
}

export interface WebProviderView {
  backend: string;
  ask: boolean;
  url: string;
  api_key_env: string;
  key_env: string;
  has_key: boolean;
}

export interface WebView {
  enabled: boolean;
  search: string;
  url: string;
  api_key_env: string;
  key_env: string;
  has_key: boolean;
  backends: string[];
  engines: string[];
  fetch_backends: string[];
  providers: WebProviderView[];
  default_results: number;
  fallback_min_results: number;
  max_results: number;
  stored_keys: Record<string, boolean>;
  fallback: string;
  fallback_has_key: boolean;
}

export interface SkillList {
  skills: SkillInfo[];
  user_dir: string;
  project_dir: string;
}

export interface RemoteInfo {
  name: string;
  host: string;
  forwards: string[];
  ui: string;
  state: "disconnected" | "connecting" | "connected" | "failed";
  detail: string;
  ui_url: string;
  /** How the copy of this computer's skills on the machine stands ("2 skills copied", or why not). */
  skills: string;
  /** Named commands the machine knows (remotes.yaml): name -> the shell command run over ssh. */
  commands: Record<string, string>;
  /** Closed because another user listens on one of its forwarded ports there (detail says which). */
  refused: boolean;
}

/** Something ssh is asking while logging in: a password (secret) or a yes/no question such as a new host key. */
export interface SshPrompt {
  id: string;
  remote: string;
  prompt: string;
  kind: "secret" | "confirm";
}

/** What a named command printed on the machine. */
export interface RemoteRun {
  command: string;
  line: string;
  exit_code: number | null;
  output: string;
  elapsed?: number;
}

export interface RemotesView {
  remotes: RemoteInfo[];
  prompts: SshPrompt[];
  ssh_hosts: string[];
  askpass_installed: boolean;
}

/** A desktop pet: a sprite sheet in the Codex pet layout (server/pet.py). */
export interface PetInfo {
  id: string;
  name: string;
  /** deepseek / qwen / claude / gpt / gemini: the models it stands for; empty for none. */
  family: string;
  cell: [number, number];
  rows: Record<string, { row: number; durations: number[] }>;
  /** Fetch with the token header. */
  sheet: string;
}

export interface PetList {
  enabled: boolean;
  /** The folder the user picked; empty for the default places (``searched``). */
  folder: string;
  searched: string[];
  default: string;
  pets: PetInfo[];
}

/** Quit the desktop app for real: closing its window only sends it to the taskbar. */
export async function desktopQuit(): Promise<void> {
  await (window as any).pywebview?.api?.window_quit?.();
}

/** The desktop window's bridge (pywebview), when running inside it. */
export async function desktopPickFolder(): Promise<string | null | undefined> {
  const bridge = (window as any).pywebview?.api;
  if (!bridge?.pick_folder) return undefined;
  return bridge.pick_folder();
}
