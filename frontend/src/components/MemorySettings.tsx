import { useCallback, useEffect, useState } from "react";
import { api, type MemoriesView, type MemoryEntry, type MemoryFile, type MemoryItem } from "../api";
import { useText } from "../language";
import { Switch } from "./GeneralSettings";
import { RevealButton } from "./Reveal";

// The kinds of line in a memory file; a kept check goes to .familiar/hooks.yaml instead (H22).
type FileKind = Exclude<MemoryItem["type"], "check" | "verifier">;
const TYPES: FileKind[] = ["user", "preference", "fact", "pointer"];
const LABELS = { user: ["About you", "用户画像"], preference: ["Preference", "偏好"], fact: ["Fact", "事实"], pointer: ["Pointer", "位置"] };

export function MemorySettings({ folder }: { folder: string }) {
  const t = useText();
  const [view, setView] = useState<MemoriesView | null>(null);
  const [error, setError] = useState("");
  const load = useCallback(async () => { setView(await api.memories(folder)); }, [folder]);
  useEffect(() => {
    const refresh = () => { load().catch((e: Error) => setError(e.message)); };
    refresh();
    window.addEventListener("familiar-memory-changed", refresh);
    return () => window.removeEventListener("familiar-memory-changed", refresh);
  }, [load]);
  const apply = async (action: () => Promise<{ changed: boolean }>) => {
    setError("");
    try {
      const result = await action();
      if (!result.changed) setError(t("This memory is no longer in the file.", "这条记忆已不在文件里。"));
      await load();
      return result.changed;
    } catch (e) { setError((e as Error).message); return false; }
  };
  return <div className="memory-settings">
    {error && <div className="info tone-error" role="alert">{error}</div>}
    {!view ? <div className="dim">{t("loading…", "正在加载…")}</div> : !view.enabled
      ? <p>{t("Memory types are disabled", "记忆分类已关闭")}</p>
      : view.files.map((file) => <section className="memory-file" key={file.path}>
        <h3>{file.scope === "all" ? t("All projects and Chat share these memories", "所有项目和 Chat 共用")
          : t(`Project: ${file.name}`, `项目：${file.name}`)}</h3>
        <div className="memory-file-path dim small"><span className="mono">{file.path}</span>
          {file.exists && <RevealButton path={file.path} />}</div>
        {TYPES.map((kind) => {
          const items = file.items.filter((item) => item.type === kind);
          return items.length > 0 && <div className="memory-group" key={kind}>
            <h4>{t(LABELS[kind][0], LABELS[kind][1])}</h4>
            {items.map((item, index) => <MemoryRow key={`${item.text}:${index}`} item={item} folder={folder}
              limit={view.max_item_chars} apply={apply} />)}
          </div>;
        })}
        {file.items.length === 0 && <p className="dim small">{t("No memories yet.", "还没有记忆。")}</p>}
        <AddMemory file={file} folder={folder} limit={view.max_item_chars} onAdded={load} />
      </section>)}
  </div>;
}

function MemoryRow({ item, folder, limit, apply }: {
  item: MemoryEntry; folder: string; limit: number; apply: (action: () => Promise<{ changed: boolean }>) => Promise<boolean>;
}) {
  const t = useText();
  const [editing, setEditing] = useState(false);
  const [text, setText] = useState(item.text);
  const [deleting, setDeleting] = useState(false);
  const [busy, setBusy] = useState(false);
  const change = async (action: () => Promise<{ changed: boolean }>) => {
    setBusy(true);
    try { return await apply(action); } finally { setBusy(false); }
  };
  return <div className="memory-row" data-type={item.type}>
    {editing ? <form className="memory-row-edit" onSubmit={(e) => {
      e.preventDefault();
      void change(() => api.editMemoryEntry(folder, item, text)).then((changed) => { if (changed) setEditing(false); });
    }}>
      <input autoFocus aria-label={t("Memory text", "记忆文字")} value={text} maxLength={limit} onChange={(e) => setText(e.target.value)} />
      <button className="primary" disabled={busy || !text.trim()}>{t("Save", "保存")}</button>
      <button type="button" onClick={() => { setText(item.text); setEditing(false); }}>{t("Cancel", "取消")}</button>
    </form> : <span className="memory-row-text">{item.text}</span>}
    {item.kept_at && <time className="dim small">{item.kept_at}</time>}
    {item.stale && <span className="memory-stale small">{t("Files changed; may be out of date", "文件改过，可能过期")}</span>}
    <div className="memory-row-actions">
      <label className="memory-local small"><Switch on={item.local_only} disabled={busy}
        label={t("Local only", "仅本地")} onChange={(local_only) => void change(() => api.editMemoryEntry(folder, item, item.text, { local_only }))} />
        {t("Local only", "仅本地")}</label>
      {!editing && <button disabled={busy} onClick={() => setEditing(true)}>{t("Edit", "编辑")}</button>}
      {item.type === "preference" && folder && <button disabled={busy}
        onClick={() => void change(() => api.editMemoryEntry(folder, item, item.text, { scope: item.scope === "all" ? "project" : "all" }))}>
        {item.scope === "all" ? t("Move to this project", "移到这个项目") : t("Move to all projects", "移到所有项目")}</button>}
      {deleting ? <span className="memory-delete-confirm">{t("Delete?", "删除？")}
        <button disabled={busy} onClick={() => void change(() => api.deleteMemoryEntry(folder, item))}>{t("Confirm", "确认")}</button>
        <button onClick={() => setDeleting(false)}>{t("Cancel", "取消")}</button>
      </span> : <button disabled={busy} onClick={() => setDeleting(true)}>{t("Delete", "删除")}</button>}
    </div>
  </div>;
}

function AddMemory({ file, folder, limit, onAdded }: { file: MemoryFile; folder: string; limit: number; onAdded: () => Promise<void> }) {
  const t = useText();
  const [kind, setKind] = useState<FileKind>("preference");
  const [text, setText] = useState("");
  const [message, setMessage] = useState("");
  const [busy, setBusy] = useState(false);
  return <form className="memory-add" onSubmit={async (e) => {
    e.preventDefault();
    setBusy(true);
    setMessage("");
    try {
      const result = await api.addMemoryEntry(folder, { type: kind, text, scope: kind === "user" ? "all" : file.scope });
      if (result.added) { setText(""); await onAdded(); }
      else setMessage(t("Already there", "已经有了"));
    } catch (e) { setMessage((e as Error).message); }
    finally { setBusy(false); }
  }}>
    <select aria-label={t("Memory type", "记忆类型")} value={kind} onChange={(e) => setKind(e.target.value as FileKind)}>
      {TYPES.filter((type) => file.scope === "project" || type === "preference" || type === "user")
        .map((type) => <option key={type} value={type}>{t(LABELS[type][0], LABELS[type][1])}</option>)}
    </select>
    <input aria-label={t("New memory", "新增记忆")} placeholder={t("Add a memory…", "添加一条记忆…")} maxLength={limit}
      value={text} onChange={(e) => setText(e.target.value)} />
    <button className="primary" disabled={busy || !text.trim()}>{t("Add", "添加")}</button>
    {message && <span className="small memory-add-message" role="status">{message}</span>}
  </form>;
}
