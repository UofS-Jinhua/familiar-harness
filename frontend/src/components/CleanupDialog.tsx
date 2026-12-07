import { useMemo, useState } from "react";
import { api, type ChatRecord, type SnapshotDir } from "../api";
import { formatSize } from "./Attachments";
import { Icon } from "./Icon";
import { useDialogKeys } from "./dialogFocus";
import { useText } from "../language";

type Words = (english: string, chinese: string) => string;

export function snapshotReason(entry: SnapshotDir, t: Words): string {
  if (entry.reason === "unreachable") return t("its drive or share is not reachable now", "它所在的磁盘或共享现在访问不到");
  if (entry.reason === "unknown") return t("matches no folder Familiar knows", "对不上 Familiar 知道的任何文件夹");
  return t("the folder is gone", "文件夹已不存在");
}

/**
 * The private snapshots (H28) of folders that are gone, as ticked rows. A folder that is only out of reach
 * (its drive or share is missing) starts unticked: it may come back.
 */
export function SnapshotRows({ snapshots, picked, onPick }: {
  snapshots: SnapshotDir[];
  picked: Set<string>;
  onPick: (next: Set<string>) => void;
}) {
  const t = useText();
  const toggle = (key: string, on: boolean) => {
    const next = new Set(picked);
    if (on) next.add(key);
    else next.delete(key);
    onPick(next);
  };
  return (
    <div className="cleanup-folder">
      {snapshots.map((entry) => (
        <label key={entry.key} className="cleanup-row cleanup-snapshot">
          <input type="checkbox" checked={picked.has(entry.key)} onChange={(e) => toggle(entry.key, e.target.checked)} />
          <Icon name="clock" size={14} />
          <span className="cleanup-title" title={entry.folder || entry.key}>{entry.folder || entry.key}</span>
          <span className={`dim small ${entry.reason === "unreachable" ? "cleanup-unreachable" : ""}`}>
            {snapshotReason(entry, t)} · {formatSize(entry.size)}
          </span>
        </label>
      ))}
    </div>
  );
}

export function initialSnapshotPick(snapshots: SnapshotDir[]): Set<string> {
  return new Set(snapshots.filter((s) => s.reason !== "unreachable").map((s) => s.key));
}

/**
 * Chats whose folder no longer exists, grouped by folder and all ticked, and the private snapshots of such
 * folders; the ticked ones are deleted on request. Never automatic: a folder that is only out of reach for
 * now looks exactly like a deleted one.
 */
export function CleanupDialog({ chats, snapshots = [], onClose, onDone }: {
  chats: ChatRecord[];
  snapshots?: SnapshotDir[];
  onClose: () => void;
  onDone: (deleted: number) => void;
}) {
  const t = useText();
  const [picked, setPicked] = useState<Set<string>>(() => new Set(chats.map((c) => c.id)));
  const [pickedSnapshots, setPickedSnapshots] = useState<Set<string>>(() => initialSnapshotPick(snapshots));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const folders = useMemo(() => {
    const byFolder = new Map<string, ChatRecord[]>();
    for (const chat of chats) byFolder.set(chat.work_dir, [...(byFolder.get(chat.work_dir) ?? []), chat]);
    return [...byFolder.entries()];
  }, [chats]);

  const toggle = (ids: string[], on: boolean) => {
    const next = new Set(picked);
    for (const id of ids) {
      if (on) next.add(id);
      else next.delete(id);
    }
    setPicked(next);
  };

  const remove = async () => {
    setBusy(true);
    setError("");
    try {
      const deleted = picked.size ? (await api.deleteOrphanedChats([...picked])).chats : 0;
      if (pickedSnapshots.size) await api.deleteOrphanedSnapshots([...pickedSnapshots]);
      onDone(deleted);
    } catch (e) {
      setError(String((e as Error).message ?? e));
      setBusy(false);
    }
  };

  const count = picked.size + pickedSnapshots.size;
  const keys = useDialogKeys<HTMLDivElement>(onClose);
  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div className="modal cleanup-dialog" role="dialog" aria-labelledby="cleanup-title" onClick={(e) => e.stopPropagation()} {...keys}>
        <div className="modal-head">
          <strong id="cleanup-title">{t("Sessions and snapshots of project folders that no longer exist", "项目文件夹已不存在的会话和快照")}</strong>
          <div className="spacer" />
          <button className="icon-button" onClick={onClose} aria-label={t("Close", "关闭")}><Icon name="x" /></button>
        </div>
        <p className="dim small cleanup-note">
          {t("These folders are gone, so their sessions cannot be opened any more. If a folder is only out of reach right "
            + "now (an unplugged disk, a network drive, an expired login), untick it: its sessions come back with the "
            + "folder. Deleting removes the transcripts; git branches are left alone. A folder's private snapshot goes "
            + "with its last session.",
            "这些文件夹已经不在了，它们的会话无法再打开。如果某个文件夹只是暂时访问不到（磁盘没插、网络盘、登录过期），"
            + "取消它的勾选：文件夹回来后会话也会回来。删除只移除对话记录，不动 Git 分支。文件夹的私有快照随它的最后一个会话一起删除。")}
        </p>
        <div className="cleanup-list">
          {folders.map(([folder, list]) => (
            <div key={folder} className="cleanup-folder">
              <label className="cleanup-row cleanup-folder-head">
                <input type="checkbox" checked={list.every((c) => picked.has(c.id))}
                  onChange={(e) => toggle(list.map((c) => c.id), e.target.checked)} />
                <Icon name="folder" size={14} />
                <strong>{folder.split(/[\\/]/).filter(Boolean).pop() ?? folder}</strong>
                <span className="dim small cleanup-path" title={folder}>{folder}</span>
              </label>
              {list.map((chat) => (
                <label key={chat.id} className="cleanup-row cleanup-chat">
                  <input type="checkbox" checked={picked.has(chat.id)} onChange={(e) => toggle([chat.id], e.target.checked)} />
                  <span className="cleanup-title">{chat.title || t("(untitled)", "（无标题）")}</span>
                  <span className="dim small">
                    {t(`${chat.task_count} task${chat.task_count === 1 ? "" : "s"}`, `${chat.task_count} 个任务`)} · {new Date(chat.created * 1000).toLocaleDateString()}
                  </span>
                </label>
              ))}
            </div>
          ))}
          {snapshots.length > 0 && (
            <>
              <div className="cleanup-section dim small">
                {t("Private snapshots with no session left (they let Familiar review work done directly in a folder)",
                  "没有会话的私有快照（Familiar 用它审查直接在文件夹里做的改动）")}
              </div>
              <SnapshotRows snapshots={snapshots} picked={pickedSnapshots} onPick={setPickedSnapshots} />
            </>
          )}
        </div>
        {error && <div className="info tone-error">{error}</div>}
        <div className="modal-actions">
          <div className="spacer" />
          <button onClick={onClose}>{t("Cancel", "取消")}</button>
          <button className="danger" disabled={busy || count === 0} onClick={remove}>
            <Icon name="trash" size={14} /> {pickedSnapshots.size === 0
              ? t(`Delete ${picked.size} session${picked.size === 1 ? "" : "s"}`, `删除 ${picked.size} 个会话`)
              : t(`Delete ${count} selected`, `删除所选 ${count} 项`)}
          </button>
        </div>
      </div>
    </div>
  );
}
