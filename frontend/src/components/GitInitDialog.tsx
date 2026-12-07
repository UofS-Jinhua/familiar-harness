import { useEffect, useState } from "react";
import { api, type RepoState } from "../api";
import { Icon } from "./Icon";
import { useDialogKeys } from "./dialogFocus";
import { useText } from "../language";

/** Initialize Git for a plain folder: shows the .gitignore it will write (editable) or the folder's own. */
export function GitInitDialog({ workDir, onClose, onDone }: {
  workDir: string;
  onClose: () => void;
  onDone: (repo: RepoState) => void;
}) {
  const t = useText();
  const [gitignore, setGitignore] = useState<string | null>(null);
  const [existing, setExisting] = useState<string | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    let cancelled = false;
    api.gitInitPreview(workDir)
      .then((p) => {
        if (cancelled) return;
        setGitignore(p.gitignore);
        setExisting(p.existing);
      })
      .catch((e) => !cancelled && setError(String(e.message ?? e)));
    return () => { cancelled = true; };
  }, [workDir]);

  const initialize = () => {
    setBusy(true);
    setError("");
    api.gitInit(workDir, existing === null ? gitignore ?? "" : null)
      .then(onDone)
      .catch((e) => setError(String(e.message ?? e)))
      .finally(() => setBusy(false));
  };

  const keys = useDialogKeys<HTMLDivElement>(onClose);
  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div className="modal git-init-dialog" role="dialog" aria-labelledby="git-init-title" onClick={(e) => e.stopPropagation()} {...keys}>
        <div className="modal-head">
          <strong id="git-init-title">{t("Initialize Git in this folder", "在此文件夹中初始化 Git")}</strong>
          <div className="spacer" />
          <button className="icon-button" onClick={onClose} aria-label={t("Close", "关闭")}><Icon name="x" /></button>
        </div>
        <p className="dim small git-init-note">
          {t("Familiar runs ", "Familiar 会在这里运行 ")}<code>git init</code>
          {t(" here and commits the folder's current files as the first commit. New sessions then work directly in "
            + "the folder, and each task's changes are committed on the current branch, so you can see the files at "
            + "once and step back to any task. Dependency folders, environments and caches are never committed. To "
            + "work on a separate branch instead, tick that option when you start a session.",
            "，并把文件夹里现有的文件作为第一次提交。之后新会话直接在此文件夹中工作，每个任务的更改提交到当前分支："
            + "文件立刻能看到，也能退回到任何一个任务。依赖目录、虚拟环境和缓存不会被提交。想改在独立分支上工作，"
            + "新建会话时勾选那个选项。")}
        </p>
        {existing !== null ? (
          <>
            <span className="small">{t("The folder's own ", "保留文件夹自己的 ")}<code>.gitignore</code>{t(" is kept:", "：")}</span>
            <pre className="command git-init-ignore">{existing || t("(empty)", "（空）")}</pre>
          </>
        ) : (
          <>
            <label className="small" htmlFor="git-init-ignore">
              {t("", "要写入的 ")}<code>.gitignore</code>{t(" to write (edit it, or empty it to write none):", "（可以修改；清空则不写）：")}
            </label>
            <textarea id="git-init-ignore" className="git-init-ignore" spellCheck={false} disabled={gitignore === null}
              value={gitignore ?? t("Loading…", "正在加载…")} onChange={(e) => setGitignore(e.target.value)} />
          </>
        )}
        <div className="dim small git-init-path" title={workDir}>{workDir}</div>
        {error && <div className="info tone-error">{error}</div>}
        <div className="modal-actions">
          <div className="spacer" />
          <button onClick={onClose}>{t("Cancel", "取消")}</button>
          <button className="primary" disabled={busy || gitignore === null} onClick={initialize}>
            <Icon name="branch" size={14} /> {t("Initialize", "初始化")}
          </button>
        </div>
      </div>
    </div>
  );
}
