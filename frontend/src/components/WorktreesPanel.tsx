import { useCallback, useEffect, useRef, useState } from "react";
import { api, type StrayWorktree, type WorktreeRow, type WorktreesView } from "../api";
import { useText } from "../language";
import { formatSize } from "./Attachments";
import { initialSnapshotPick, SnapshotRows } from "./CleanupDialog";
import { Codicon } from "./Codicon";
import { confirmAction } from "./ConfirmDialog";
import { Row } from "./GeneralSettings";

const DAY = 86400;

function basename(path: string): string {
  return path.split(/[\\/]/).filter(Boolean).pop() ?? path;
}

/** Rows by the project they were started in; projects in the order of their newest activity (the rows' order). */
function groupByProject(rows: WorktreeRow[]): [string, WorktreeRow[]][] {
  const groups = new Map<string, WorktreeRow[]>();
  for (const row of rows) groups.set(row.project, [...(groups.get(row.project) ?? []), row]);
  return [...groups.entries()];
}

/**
 * Settings → Workspaces and snapshots (H29): every chat worktree still on disk with merge / keep / discard,
 * the idle auto-keep setting, folders no chat owns, and the private snapshots of deleted folders (H28).
 * Sizes are measured by the server in the background; the page asks again until they are all in.
 */
export function WorktreesPanel() {
  const t = useText();
  const [view, setView] = useState<WorktreesView | null>(null);
  const [error, setError] = useState("");
  const [working, setWorking] = useState("");  // the chat (or "strays" / "snapshots") an action runs on
  const [notes, setNotes] = useState<Record<string, string>>({});
  const [days, setDays] = useState("");
  const [strays, setStrays] = useState<Set<string>>(new Set());
  const [snapshots, setSnapshots] = useState<Set<string>>(new Set());

  const first = useRef(true);
  const load = useCallback(() => api.worktrees().then((next) => {
    const strayPaths = new Set(next.strays.map((s) => s.path));
    const snapshotKeys = new Set(next.snapshots.map((s) => s.key));
    if (first.current) {
      first.current = false;
      setDays(String(next.auto_keep_days));
      setStrays(strayPaths);
      setSnapshots(initialSnapshotPick(next.snapshots));
    } else {  // what was deleted is no longer picked
      setStrays((picked) => new Set([...picked].filter((p) => strayPaths.has(p))));
      setSnapshots((picked) => new Set([...picked].filter((k) => snapshotKeys.has(k))));
    }
    setView(next);
  }).catch((e) => setError(String(e.message ?? e))), []);

  useEffect(() => { void load(); }, [load]);
  const measuring = !!view && [...view.worktrees, ...view.strays].some((w) => w.size === null);
  useEffect(() => {
    if (!measuring) return;
    const timer = window.setTimeout(() => void load(), 1500);
    return () => window.clearTimeout(timer);
  }, [measuring, view, load]);

  const act = async (row: WorktreeRow, action: "merge" | "keep" | "discard") => {
    if (action === "discard" && !await confirmAction({
      title: t(`Discard ${row.branch}?`, `丢弃 ${row.branch}？`),
      message: t("The branch and all of its changes are thrown away. This cannot be undone.", "分支和它的所有改动都会被丢掉，无法撤销。"),
      confirmLabel: t("Discard", "丢弃"), danger: true,
    })) return;
    setWorking(row.chat_id);
    setError("");
    try {
      const result: { message?: string; notes?: string[] } = action === "merge" ? await api.merge(row.chat_id)
        : action === "keep" ? await api.keep(row.chat_id) : await api.discard(row.chat_id);
      const said = [result.message, ...(result.notes ?? [])].filter(Boolean).join(" ");
      if (said) setNotes((n) => ({ ...n, [row.chat_id]: said }));
    } catch (e: any) {
      setError(String(e.message ?? e));
    }
    setWorking("");
    void load();
  };

  const saveDays = (value: string) => {
    setDays(value);
    if (/^\d{1,4}$/.test(value.trim())) {
      api.putSettings({ worktree_auto_keep_days: Number(value) }).catch((e) => setError(String(e.message ?? e)));
    }
  };

  const removeStrays = async (items: StrayWorktree[]) => {
    setWorking("strays");
    try {
      await api.deleteStrays(items.map(({ repo, path }) => ({ repo, path })));
    } catch (e: any) {
      setError(String(e.message ?? e));
    }
    setWorking("");
    void load();
  };

  const removeSnapshots = async () => {
    setWorking("snapshots");
    try {
      await api.deleteOrphanedSnapshots([...snapshots]);
    } catch (e: any) {
      setError(String(e.message ?? e));
    }
    setWorking("");
    void load();
  };

  if (!view) return error ? <div className="info tone-error">{error}</div> : <div className="dim">{t("loading…", "正在加载…")}</div>;
  const now = Date.now() / 1000;
  const pickedStrays = view.strays.filter((s) => strays.has(s.path));
  return (
    <div className="general-settings worktrees-panel">
      {error && <div className="info tone-error">{error}</div>}
      <section>
        <h3>{t("Idle worktrees", "闲置的工作区")}</h3>
        <Row label={t("Keep a worktree after this many idle days", "闲置多少天后自动保留工作区")}
          detail={t("Its changes are committed, the folder is removed and the branch stays; the next task in the session "
            + "makes the folder again. A folder with files only it has (an ignored database, .env) is left for you. 0 turns this off.",
            "提交剩下的改动、删除文件夹、保留分支；在这个会话里再发任务时会从分支重新建出来。"
            + "有只在本地的文件（被忽略的数据库、.env）的不自动处理，留给你。0 为关闭。")}>
          <input className="worktree-days" type="number" min={0} max={3650} value={days}
            aria-label={t("Idle days", "闲置天数")} onChange={(e) => saveDays(e.target.value)} />
        </Row>
      </section>
      <section>
        <h3>{t("Session worktrees", "会话的工作区")} <span className="dim small">{view.worktrees.length}</span></h3>
        {view.worktrees.length === 0 && <div className="dim small">{t("No session has a worktree folder on disk.", "没有会话占着工作区文件夹。")}</div>}
        {groupByProject(view.worktrees).map(([project, rows]) => (
          <div key={project} className="worktree-group" data-project={project}>
            <div className="worktree-group-head">
              <Codicon name="folder" />
              <strong>{basename(project)}</strong>
              <span className="dim small worktree-group-path" title={project}>{project}</span>
              <span className="dim small">{rows.length}</span>
            </div>
        {rows.map((row) => {
          const idle = Math.floor((now - row.last) / DAY);
          const busy = !!row.running || !!working;
          return (
            <div key={row.chat_id} className="worktree-row" data-chat={row.chat_id}>
              <div className="worktree-main">
                <div className="worktree-title">
                  <span className="worktree-chat">{row.title || t("(untitled)", "（无标题）")}</span>
                  {row.running && <span className="chip warn">{t("running", "运行中")}</span>}
                </div>
                <div className="dim small worktree-facts">
                  <span title={new Date(row.last * 1000).toLocaleString()}>
                    {idle < 1 ? t("active today", "今天有任务") : t(`idle ${idle} day${idle === 1 ? "" : "s"}`, `闲置 ${idle} 天`)}
                  </span>
                  <span className="worktree-size">{row.size === null ? t("measuring…", "计算中") : formatSize(row.size)}</span>
                  <span>{t(`${row.ahead} commit${row.ahead === 1 ? "" : "s"} on ${row.branch}`, `${row.branch} 上 ${row.ahead} 个提交`)}</span>
                  {row.dirty && <span className="worktree-dirty">{t("uncommitted changes", "有未提交的改动")}</span>}
                </div>
                {row.local.length > 0 && (
                  <div className="small worktree-local" title={row.local.join("\n")}>
                    <Codicon name="warning" /> {t("Files only this folder has (not kept automatically): ", "有只在本地的文件（不会自动保留）：")}
                    {row.local.slice(0, 4).join(", ")}{row.local.length > 4 ? " …" : ""}
                  </div>
                )}
                {notes[row.chat_id] && <div className="dim small">{notes[row.chat_id]}</div>}
              </div>
              <div className="worktree-actions">
                <button disabled={busy} onClick={() => act(row, "merge")} title={t(`Squash the work onto ${row.base}`, `把改动合并到 ${row.base}`)}>
                  <Codicon name="git-merge" /> {t("Merge", "合并")}
                </button>
                <button disabled={busy} onClick={() => act(row, "keep")} title={t("Keep the branch, remove the folder", "保留分支，删除文件夹")}>
                  <Codicon name="archive" /> {t("Keep", "保留")}
                </button>
                <button className="danger" disabled={busy} onClick={() => act(row, "discard")} title={t("Throw the branch and its changes away", "丢弃分支及其改动")}>
                  <Codicon name="discard" /> {t("Discard", "丢弃")}
                </button>
              </div>
            </div>
          );
        })}
          </div>
        ))}
      </section>
      {view.strays.length > 0 && (
        <section>
          <h3>{t("Worktree folders no session owns", "没有会话的工作区文件夹")}</h3>
          <div className="dim small">{t("Left by a session deleted outside Familiar, a merge that stopped half-way, or a worktree whose folder was removed by hand. Deleting them leaves the branches alone.",
            "会话在 Familiar 之外被删、合并中途停下、或工作区文件夹被手动删掉留下的。删除不动分支。")}</div>
          {view.strays.map((stray) => (
            <label key={stray.path} className="cleanup-row worktree-stray">
              <input type="checkbox" checked={strays.has(stray.path)} onChange={(e) => {
                const next = new Set(strays);
                if (e.target.checked) next.add(stray.path);
                else next.delete(stray.path);
                setStrays(next);
              }} />
              <span className="cleanup-title" title={stray.path}>{stray.path}</span>
              <span className="dim small">
                {stray.kind === "stale" ? t("git still lists it; the folder is gone", "git 还记着，文件夹已不在")
                  : stray.size === null ? t("measuring…", "计算中") : formatSize(stray.size)}
              </span>
            </label>
          ))}
          <div className="worktree-section-actions">
            <button className="danger" disabled={!!working || pickedStrays.length === 0} onClick={() => removeStrays(pickedStrays)}>
              <Codicon name="trash" /> {t(`Delete ${pickedStrays.length}`, `删除 ${pickedStrays.length} 个`)}
            </button>
          </div>
        </section>
      )}
      <section>
        <h3>{t("Private snapshots of deleted folders", "已删除文件夹的私有快照")}</h3>
        {view.snapshots.length === 0 ? <div className="dim small">{t("None: every snapshot belongs to a folder that is still there.", "没有：每个快照的文件夹都还在。")}</div> : (
          <>
            <SnapshotRows snapshots={view.snapshots} picked={snapshots} onPick={setSnapshots} />
            <div className="worktree-section-actions">
              <button className="danger" disabled={!!working || snapshots.size === 0} onClick={removeSnapshots}>
                <Codicon name="trash" /> {t(`Delete ${snapshots.size}`, `删除 ${snapshots.size} 个`)}
              </button>
            </div>
          </>
        )}
      </section>
    </div>
  );
}
