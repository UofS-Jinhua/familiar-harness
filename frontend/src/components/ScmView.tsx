import { useText } from "../language";
import { useEffect, useState } from "react";
import { api, type ChangedFiles, type Changes, type FileSource, type MergeResult, type PendingBranch, type RepoState } from "../api";
import { basenameOf, dirnameOf, fileIcon } from "../fileIcons";
import { ActionButton, ViewPane, ViewSection } from "./ActivityBar";
import { Codicon } from "./Codicon";
import { confirmAction } from "./ConfirmDialog";
import { parse } from "./DiffView";

// Source Control: what the selected chat's branch would bring in (and the buttons that decide it),
// then what is uncommitted in your own checkout. A file opens as a diff in the editor area.

const STATUS_LABEL: Record<string, string> = {
  M: "Modified", A: "Added", D: "Deleted", T: "Type changed", U: "Untracked",
};

interface Row {
  path: string;
  status: string;
  added?: number;
  removed?: number;
}

function ChangeRow({ row, active, onOpen }: { row: Row; active: boolean; onOpen: (path: string) => void }) {
  const folder = row.path.endsWith("/");
  const path = row.path.replace(/\/$/, "");
  const icon = folder ? { icon: "folder", color: "var(--dim)" } : fileIcon(path);
  return (
    <button className={`list-row change-row git-${row.status} ${active ? "selected" : ""}`} disabled={folder}
      title={folder ? `${row.path}: a new folder (open its files from the Explorer)` : `${row.path} · ${STATUS_LABEL[row.status] ?? row.status}`}
      onClick={() => onOpen(path)}>
      <span className="file-icon" style={{ color: icon.color }}><Codicon name={icon.icon} /></span>
      <span className="row-name">{basenameOf(path)}</span>
      <span className="row-description">{dirnameOf(path)}</span>
      {row.added !== undefined && (
        <span className="row-counts"><span className="add-count">+{row.added}</span> <span className="del-count">−{row.removed}</span></span>
      )}
      <span className={`status-letter git-${row.status}`}>{row.status}</span>
    </button>
  );
}

export function ScmView({ workDir, repo, chatTitle, pending, busy, refreshKey, activePath, onOpenDiff, onOpenChanges,
  onMerge, onKeep, onDiscard, onRefresh }: {
  workDir: string;
  repo: RepoState | null;
  chatTitle: string;
  /** The selected chat's branch, when it has one waiting. */
  pending: PendingBranch | null;
  /** The selected chat is running: its branch cannot be merged yet. */
  busy: boolean;
  refreshKey: number;
  /** The file shown in the editor area, as "<chat or empty>\n<path>", to mark its row. */
  activePath: string;
  onOpenDiff: (source: FileSource, path: string, branch: string) => void;
  onOpenChanges: (chatId: string, branch: string) => void;
  onMerge: () => Promise<MergeResult>;
  onKeep: () => Promise<unknown>;
  onDiscard: () => Promise<unknown>;
  onRefresh: () => void;
}) {
  const t = useText();
  const [chatChanges, setChatChanges] = useState<Changes | null>(null);
  const [checkout, setCheckout] = useState<ChangedFiles | null>(null);
  const [working, setWorking] = useState("");
  const [message, setMessage] = useState<{ tone: string; text: string } | null>(null);
  const chatId = pending?.chat_id ?? null;

  useEffect(() => {
    setMessage(null);
  }, [chatId]);

  useEffect(() => {
    if (!chatId) return setChatChanges(null);
    let cancelled = false;
    api.changes(chatId).then((c) => !cancelled && setChatChanges(c)).catch(() => !cancelled && setChatChanges(null));
    return () => {
      cancelled = true;
    };
  }, [chatId, refreshKey]);

  useEffect(() => {
    if (!workDir || !repo?.repo) return setCheckout(null);
    let cancelled = false;
    api.treeChanges({ workDir, chatId: null }).then((c) => !cancelled && setCheckout(c)).catch(() => !cancelled && setCheckout(null));
    return () => {
      cancelled = true;
    };
  }, [workDir, repo?.repo, refreshKey]);

  const act = async (label: string, action: () => Promise<unknown>) => {
    setWorking(label);
    setMessage(null);
    try {
      const result = (await action()) as Partial<MergeResult> | undefined;
      if (result && "status" in result && result.status) {
        const tone = result.status === "merged" || result.status === "nothing" ? "ok" : "error";
        setMessage({ tone, text: [result.message, ...(result.notes ?? [])].join(" ") });
      } else {
        const notes = result && "notes" in result ? result.notes ?? [] : [];
        const done = label === "keep" ? "Kept the branch; its worktree folder was removed." : "Discarded the branch.";
        setMessage({ tone: notes.length ? "warn" : "ok", text: [done, ...notes].join(" ") });
      }
    } catch (e) {
      setMessage({ tone: "error", text: String((e as Error).message ?? e) });
    } finally {
      setWorking("");
    }
  };

  if (!workDir) return <ViewPane title={t("Source Control", "源代码管理")}><div className="view-empty">{t("Open a folder first.", "请先打开文件夹。")}</div></ViewPane>;
  if (repo && !repo.repo) {
    return (
      <ViewPane title={t("Source Control", "源代码管理")}>
        <div className="view-empty">
          {t("This folder is not a git repository. The agent edits its files in place, so there is no branch to review.", "此文件夹没有 Git 仓库。助手会就地编辑文件。")}
        </div>
      </ViewPane>
    );
  }

  const chatRows: Row[] = parse(chatChanges?.diff ?? "").map((f) => ({ path: f.path, status: f.status, added: f.added, removed: f.removed }));
  const checkoutRows: Row[] = checkout?.files ?? [];
  const chatSource: FileSource = { workDir, chatId };

  return (
    <ViewPane title={t("Source Control", "源代码管理")} actions={<ActionButton icon="refresh" title={t("Refresh", "刷新")} onClick={onRefresh} />}>
      {pending && (
        <ViewSection title={<><Codicon name="git-branch" /> {pending.branch}</>}
          actions={<ActionButton icon="diff-multiple" title={t("Open All Changes", "打开所有更改")} onClick={() => onOpenChanges(pending.chat_id, pending.branch)} />}>
          <div className="scm-intro" title={chatTitle}>
            {chatTitle || "This session"}: {pending.commits}{t(" commit", " 提交")}{pending.commits === 1 ? "" : "s"}{t(" on its own branch, from ", " 独立分支，起点为 ")}{pending.base}.
          </div>
          <div className="scm-actions">
            <button className="primary wide" disabled={busy || !!working} onClick={() => act("merge", onMerge)}
              title={`Squash the session's commits into ${pending.base} as one commit`}>
              <Codicon name="git-merge" /> {working === "merge" ? "Merging…" : `Merge into ${pending.base}`}
            </button>
            <div className="scm-secondary">
              <button disabled={busy || !!working} onClick={() => act("keep", onKeep)}
                title={t("Keep the branch for later and remove its worktree folder", "保留分支供以后使用，移除工作树文件夹")}>
                <Codicon name="archive" />{t(" Keep", " 保留")}
              </button>
              <button className="danger" disabled={busy || !!working}
                onClick={async () => {
                  if (await confirmAction({
                    title: `Discard ${pending.branch}?`, message: "The branch and all of its changes are thrown away. This cannot be undone.",
                    confirmLabel: "Discard", danger: true,
                  })) void act("discard", onDiscard);
                }}
                title={t("Throw the branch and its changes away", "丢弃分支及其更改")}>
                <Codicon name="discard" />{t(" Discard", " 丢弃")}
              </button>
            </div>
            {busy && <div className="scm-note warn">{t("The session is running; its branch can be merged when it finishes.", "会话正在运行，结束后可合并分支。")}</div>}
            {message && <div className={`scm-note ${message.tone}`}>{message.text}</div>}
          </div>
          <ViewSection title={t("Changes", "更改")} count={chatRows.length}>
            {!chatChanges ? <div className="view-empty">{t("Loading…", "正在加载…")}</div>
              : chatRows.length === 0 ? <div className="view-empty">{t("No changes yet.", "暂无更改。")}</div>
              : chatRows.map((row) => (
                <ChangeRow key={row.path} row={row} active={activePath === `${chatId}\n${row.path}`}
                  onOpen={(path) => (pending.checked_out ? onOpenDiff(chatSource, path, pending.branch)
                    : onOpenChanges(pending.chat_id, pending.branch))} />
              ))}
            {chatChanges?.truncated && <div className="view-empty">{t("(the diff was cut off; more files may follow)", "（差异已截断，后面可能还有文件）")}</div>}
          </ViewSection>
          {(chatChanges?.commits ?? []).length > 0 && (
            <ViewSection title={t("Commits", "提交记录")} count={chatChanges!.commits!.length} defaultOpen={false}>
              {chatChanges!.commits!.map(([sha, subject]) => (
                <div key={sha} className="list-row commit-row" title={`${sha} ${subject}`}>
                  <Codicon name="git-commit" /> <span className="row-name">{subject}</span> <code className="row-description">{sha}</code>
                </div>
              ))}
            </ViewSection>
          )}
        </ViewSection>
      )}
      <ViewSection title={<><Codicon name="repo" /> {repo?.branch ?? "Your checkout"}</>} count={checkoutRows.length}>
        <div className="scm-intro">{t("Uncommitted changes in your own checkout (the sessions never touch it).", "当前工作区中未提交的更改。")}</div>
        {!checkout ? <div className="view-empty">{t("Loading…", "正在加载…")}</div>
          : checkoutRows.length === 0 ? <div className="view-empty">{t("Nothing uncommitted.", "没有未提交的更改。")}</div>
          : checkoutRows.map((row) => (
            <ChangeRow key={row.path} row={row} active={activePath === `\n${row.path}`}
              onOpen={(path) => onOpenDiff({ workDir, chatId: null }, path, "")} />
          ))}
        {checkout?.truncated && <div className="view-empty">{t("(more changes not shown)", "（还有更改未显示）")}</div>}
      </ViewSection>
    </ViewPane>
  );
}
