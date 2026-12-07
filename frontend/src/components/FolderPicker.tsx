import { useText } from "../language";
import { useEffect, useRef, useState } from "react";
import { api, type DirListing } from "../api";
import { useDialogKeys } from "./dialogFocus";
import { Icon } from "./Icon";

/**
 * Folder browser for browser mode (the desktop window uses the native dialog instead): type or paste a path and
 * press Enter, click through the folders, or take one of the recent projects.
 */
export function FolderPicker({ start, onPick, onClose }: { start: string; onPick: (path: string) => void; onClose: () => void }) {
  const t = useText();
  const [listing, setListing] = useState<DirListing | null>(null);
  const [error, setError] = useState("");
  const [recent, setRecent] = useState<string[]>([]);
  /** What the path field shows: the folder listed, until the user types. */
  const [typed, setTyped] = useState(start);
  const asked = useRef(0);
  const keys = useDialogKeys<HTMLDivElement>(onClose);

  // A path that cannot be listed leaves the list as it was, with the server's reason under the field.
  const open = (path: string) => {
    const mine = ++asked.current;
    setError("");
    api.fs(path).then((l) => {
      if (mine !== asked.current) return;
      setListing(l);
      setTyped(l.path);
      if (l.recent) setRecent(l.recent);
    }).catch((e) => mine === asked.current && setError(String(e.message ?? e)));
  };

  useEffect(() => {
    api.fs("").then((l) => setRecent(l.recent ?? [])).catch(() => undefined);
    open(start);
  }, [start]);

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div className="modal folder-picker" role="dialog" aria-labelledby="folder-picker-title" onClick={(e) => e.stopPropagation()} {...keys}>
        <div className="modal-head">
          <strong id="folder-picker-title">{t("Choose a working folder", "选择工作文件夹")}</strong>
          <div className="spacer" />
          <button className="icon-button" onClick={onClose} aria-label={t("Close", "关闭")}><Icon name="x" /></button>
        </div>
        <form className="path-row" onSubmit={(e) => { e.preventDefault(); open(typed.trim()); }}>
          <button type="button" onClick={() => listing?.parent !== null && open(listing?.parent ?? "")} disabled={!listing?.path}>
            <Icon name="up" />{t(" Up", " 上一级")}
          </button>
          <input className="current-path" value={typed} spellCheck={false} autoComplete="off"
            aria-label={t("Folder path", "文件夹路径")} aria-invalid={!!error} aria-describedby={error ? "folder-picker-error" : undefined}
            placeholder={t("Type or paste a path, then press Enter", "输入或粘贴路径，按 Enter 前往")}
            onChange={(e) => { setTyped(e.target.value); setError(""); }} />
          <button type="submit" disabled={!typed.trim() || typed.trim() === listing?.path}>{t("Go", "前往")}</button>
        </form>
        {error && <div className="info tone-error" id="folder-picker-error" role="alert">{error}</div>}
        <div className="folder-columns">
          {recent.length > 0 && (
            <div className="recent">
              <div className="section-title">{t("Recent projects", "最近的项目")}</div>
              {recent.map((path) => (
                <button key={path} className="folder-entry recent-entry" onClick={() => onPick(path)} title={path}>
                  <strong>{path.split(/[\\/]/).filter(Boolean).pop()}</strong>
                  <span className="dim small">{path}</span>
                </button>
              ))}
            </div>
          )}
          <div className="entries">
            {listing?.entries.map((entry) => (
              <button key={entry.path} className="folder-entry" onDoubleClick={() => onPick(entry.path)} onClick={() => open(entry.path)}>
                <Icon name={entry.repo ? "branch" : "folder"} size={14} /> {entry.name}
              </button>
            ))}
            {listing && listing.entries.length === 0 && <div className="empty">{t("No subfolders.", "没有子文件夹。")}</div>}
          </div>
        </div>
        <div className="modal-actions">
          <span className="dim small">
            {t("Click a folder to go into it; “Use this folder” chooses the one shown in the path. A recent project is chosen with one click.",
              "点文件夹进入；「使用此文件夹」选中路径栏里的位置。点最近的项目直接选中。")}
          </span>
          <div className="spacer" />
          <button onClick={onClose}>{t("Cancel", "取消")}</button>
          <button className="primary" disabled={!listing?.path} onClick={() => listing?.path && onPick(listing.path)}>
            {t("Use this folder", "使用此文件夹")}
          </button>
        </div>
      </div>
    </div>
  );
}
