import { useText } from "../language";
import { useCallback, useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { api, type ChatRecord, type SnapshotDir } from "../api";
import { CleanupDialog } from "./CleanupDialog";
import { Icon } from "./Icon";
import { useDismiss } from "./Menu";

export function basename(path: string): string {
  const parts = path.split(/[\\/]/).filter(Boolean);
  return parts[parts.length - 1] ?? path;
}

/** The folder button: recent projects (kept by the server, newest first), another folder, or the scratch folder. */
export function ProjectMenu({ workDir, recent, scratch, onOpen, onBrowse, onForget }: {
  workDir: string;
  recent: string[];
  scratch: string;
  onOpen: (path: string) => void;
  onBrowse: () => void;
  onForget: (path: string) => void;
}) {
  const t = useText();
  const [open, setOpen] = useState(false);
  const [orphans, setOrphans] = useState<ChatRecord[]>([]); // chats whose folder is gone
  const [snapshots, setSnapshots] = useState<SnapshotDir[]>([]); // private snapshots of such folders (H28)
  const [cleaning, setCleaning] = useState(false);
  const box = useRef<HTMLDivElement>(null);
  const close = useCallback(() => setOpen(false), []);
  useDismiss(box, open, close);
  const isScratch = !!workDir && workDir === scratch;

  useEffect(() => {
    if (!open) return;
    api.orphanedChats().then(setOrphans).catch(() => setOrphans([]));
    api.orphanedSnapshots().then(setSnapshots).catch(() => setSnapshots([]));
  }, [open]);

  const pick = (action: () => void) => {
    setOpen(false);
    action();
  };

  return (
    <div className="project-menu" ref={box}>
      <button className="folder-button" onClick={() => setOpen(!open)} aria-expanded={open}
        title={workDir || t("Choose a working folder", "选择工作文件夹")}>
        <Icon name="folder" />
        <span>{!workDir ? "Choose a folder" : isScratch ? "scratch (no project)" : basename(workDir)}</span>
        <span className={`menu-chev ${open ? "open" : ""}`}><Icon name="chevron" size={12} /></span>
      </button>
      {open && (
        <div className="menu project-list">
          <div className="menu-heading">{t("Recent projects", "最近项目")}</div>
          {recent.length === 0 && <div className="menu-empty dim small">{t("Folders you open show up here.", "打开过的文件夹会显示在这里。")}</div>}
          {recent.map((path) => (
            <div key={path} className={`recent-project ${path === workDir ? "selected" : ""}`}>
              <button className="menu-item" onClick={() => pick(() => onOpen(path))} title={path}>
                <Icon name="folder" size={14} />
                <span className="recent-text">
                  <strong>{basename(path)}</strong>
                  <span className="dim small">{path}</span>
                </span>
                {path === workDir && <Icon name="check" size={14} />}
              </button>
              {path !== workDir && (
                <button className="icon-button recent-forget" title={t("Remove from this list (its sessions are kept)", "从列表移除，保留会话")}
                  onClick={() => onForget(path)}>
                  <Icon name="x" size={12} />
                </button>
              )}
            </div>
          ))}
          <div className="menu-separator" />
          <button className="menu-item" onClick={() => pick(onBrowse)}>
            <Icon name="plus" size={14} />{t(" Open another folder…", " 打开其他文件夹…")}
          </button>
          {scratch && !isScratch && (
            <button className="menu-item" onClick={() => pick(() => onOpen(scratch))}
              title={t("A folder for questions and one-off scripts; never a git repository", "用于提问和临时脚本的文件夹")}>
              <Icon name="file" size={14} />{t(" Scratch folder (no project)", " 临时工作区（无项目）")}
            </button>
          )}
          {orphans.length + snapshots.length > 0 && (
            <button className="menu-item" onClick={() => pick(() => setCleaning(true))}
              title={t("Sessions whose project folder was deleted or moved: review them and delete the ones you no longer need", "项目文件夹已被删除或移动的会话：看一遍，删掉不再需要的")}>
              <Icon name="trash" size={14} /> {t(`Clean up sessions of deleted folders (${orphans.length + snapshots.length})`, `清理已删除文件夹的会话（${orphans.length + snapshots.length}）`)}
            </button>
          )}
        </div>
      )}
      {cleaning && createPortal(
        <CleanupDialog chats={orphans} snapshots={snapshots} onClose={() => setCleaning(false)}
          onDone={() => { setCleaning(false); setOrphans([]); setSnapshots([]); }} />,
        document.body,
      )}
    </div>
  );
}
