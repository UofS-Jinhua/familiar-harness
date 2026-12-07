import { useEffect, useMemo, useRef, useState, type MouseEvent, type RefObject } from "react";
import { api, projectFileUrl, type Changes, type FileContent, type FileSource } from "../api";
import type { EditorTab, OpenOptions, TabKind } from "../editorTabs";
import { basenameOf, dirnameOf, fileIcon } from "../fileIcons";
import { DiffEditorView, FileEditor, lineChanges, type DiffEditorHandle } from "./CodeEditor";
import { Codicon } from "./Codicon";
import { copyText } from "./CopyButton";
import { DiffView } from "./DiffView";
import { Markdown } from "../Markdown";
import { SubSessionBody } from "./SubSession";
import { useText } from "../language";

// The editor area, right of the chat: tabs of files, diffs and a chat's changes, like VS Code's editor group.

const STATUS_LABEL: Record<string, [string, string]> = {
  M: ["Modified", "已修改"], A: ["Added", "新增"], D: ["Deleted", "已删除"], T: ["Type changed", "类型已变"], U: ["Untracked", "未跟踪"],
};
type Words = (english: string, chinese: string) => string;

function size(bytes: number): string {
  return bytes < 1024 ? `${bytes} B` : bytes < 1024 * 1024 ? `${(bytes / 1024).toFixed(1)} KB` : `${(bytes / 1048576).toFixed(1)} MB`;
}

/** "(Working Tree)" for the checkout, the branch for a chat's tree: what the right-hand side of a diff is. */
function sideName(tab: EditorTab, tr: Words): string {
  return tab.source.chatId ? tab.branch || tr("session", "会话") : tr("Working Tree", "工作树");
}

function tabTitle(tab: EditorTab, tr: Words): string {
  if (tab.kind === "changes") return tr(`Changes · ${tab.branch || "session"}`, `更改 · ${tab.branch || "会话"}`);
  if (tab.kind === "subtask") return tab.branch || tr("sub-agent", "子 agent");
  const name = basenameOf(tab.path);
  return tab.kind === "diff" ? `${name} (${sideName(tab, tr)})` : name;
}

function useFile(source: FileSource, path: string, reload: number): { file: FileContent | null; error: string } {
  // Kept with the request it answers (not the path the server returns, whose case Windows may change).
  const key = `${source.workDir}\n${source.chatId ?? ""}\n${path}`;
  const [loaded, setLoaded] = useState<{ key: string; file: FileContent } | null>(null);
  const [error, setError] = useState("");
  useEffect(() => {
    let cancelled = false;
    setError("");
    api.file(source, path).then((file) => !cancelled && setLoaded({ key, file })).catch((e) => {
      if (cancelled) return;
      setLoaded(null);
      setError(String(e.message ?? e));
    });
    return () => {
      cancelled = true;
    };
  }, [key, reload]);
  return { file: loaded?.key === key ? loaded.file : null, error };
}

function ImagePreview({ source, path, version }: { source: FileSource; path: string; version: number }) {
  const tr = useText();
  const [url, setUrl] = useState("");
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    let revoked = false;
    let made = "";
    projectFileUrl(source, path).then((u) => {
      made = u;
      if (revoked) URL.revokeObjectURL(u);
      else setUrl(u);
    }).catch(() => setFailed(true));
    return () => {
      revoked = true;
      if (made) URL.revokeObjectURL(made);
    };
  }, [source.workDir, source.chatId, path, version]);
  if (failed) return <div className="editor-message">{tr("The image could not be loaded.", "图片无法加载。")}</div>;
  return url ? <div className="image-preview"><img src={url} alt={path} /></div> : <div className="editor-message">{tr("Loading…", "正在加载…")}</div>;
}

function Action({ icon, title, onClick, disabled = false, active = false }: {
  icon: string; title: string; onClick: () => void; disabled?: boolean; active?: boolean;
}) {
  return (
    <button className={`action ${active ? "checked" : ""}`} title={title} aria-label={title} disabled={disabled} onClick={onClick}>
      <Codicon name={icon} />
    </button>
  );
}

export function EditorGroup({ tabs, activeId, refreshKey, dark, sideBySide, onSideBySide, onActivate, onClose, onCloseAll, onPin, onOpen }: {
  tabs: EditorTab[];
  activeId: string | null;
  refreshKey: number;
  dark: boolean;
  sideBySide: boolean;
  onSideBySide: (on: boolean) => void;
  onActivate: (id: string) => void;
  onClose: (id: string) => void;
  onCloseAll: () => void;
  onPin: (id: string) => void;
  onOpen: (kind: TabKind, source: FileSource, path: string, options?: OpenOptions) => void;
}) {
  const active = tabs.find((t) => t.id === activeId) ?? tabs[tabs.length - 1] ?? null;
  const [reloads, setReloads] = useState(0);
  const strip = useRef<HTMLDivElement>(null);
  const tr = useText();
  const diff = useRef<DiffEditorHandle>(null); // the shown diff, for the arrows right of the tabs
  const [preview, setPreview] = useState(false);

  // Two tabs with the same file name say which folder each is in, as VS Code does.
  const names = useMemo(() => {
    const count = new Map<string, number>();
    for (const t of tabs) count.set(tabTitle(t, tr), (count.get(tabTitle(t, tr)) ?? 0) + 1);
    return count;
  }, [tabs, tr]);

  useEffect(() => {
    strip.current?.querySelector(".tab.active")?.scrollIntoView({ block: "nearest", inline: "nearest" });
  }, [active?.id]);

  if (!active) {
    return (
      <section className="editor-group">
        <div className="editor-watermark">
          <img src="icon.png" alt="" width={96} height={96} />
          <dl>
            <dt>{tr("Show All Commands", "显示所有命令")}</dt><dd><kbd>Ctrl</kbd>+<kbd>Shift</kbd>+<kbd>P</kbd></dd>
            <dt>{tr("Go to File", "转到文件")}</dt><dd><kbd>Ctrl</kbd>+<kbd>P</kbd></dd>
            <dt>{tr("Toggle Side Bar", "切换侧边栏")}</dt><dd><kbd>Ctrl</kbd>+<kbd>B</kbd></dd>
            <dt>{tr("Open a file", "打开文件")}</dt><dd>{tr("click it in the Explorer", "在资源管理器中点击")}</dd>
          </dl>
        </div>
      </section>
    );
  }

  return (
    <section className="editor-group">
      <div className="tabs-bar">
        <div className="tabs" ref={strip} role="tablist" onWheel={(e) => {
          if (strip.current && e.deltaY) strip.current.scrollLeft += e.deltaY;
        }}>
          {tabs.map((tab) => {
            const title = tabTitle(tab, tr);
            const icon = tab.kind === "changes" ? { icon: "diff-multiple", color: "var(--branch)" }
              : tab.kind === "diff" ? { icon: "git-compare", color: "var(--accent)" }
              : tab.kind === "subtask" ? { icon: "type-hierarchy-sub", color: "var(--accent-text)" } : fileIcon(tab.path);
            const where = (names.get(title) ?? 0) > 1 ? dirnameOf(tab.path) : "";
            const close = (e: MouseEvent) => {
              e.stopPropagation();
              onClose(tab.id);
            };
            return (
              <div key={tab.id} role="tab" aria-selected={tab.id === active.id}
                className={`tab ${tab.id === active.id ? "active" : ""} ${tab.preview ? "preview" : ""}`}
                title={tab.kind === "subtask" ? tr(`Sub-agent: ${title}`, `子 agent：${title}`)
                  : `${tab.path || title}${tab.source.chatId ? ` · ${tab.branch || tr("session", "会话")}` : ""}`}
                onClick={() => onActivate(tab.id)} onDoubleClick={() => onPin(tab.id)}
                onMouseDown={(e) => e.button === 1 && e.preventDefault()}
                onAuxClick={(e) => e.button === 1 && close(e)}>
                <span className="tab-icon" style={{ color: icon.color }}><Codicon name={icon.icon} /></span>
                <span className="tab-label">{title}</span>
                {where && <span className="tab-description">{where}</span>}
                <button className="tab-close" title={tr("Close", "关闭")} aria-label={tr(`Close ${title}`, `关闭 ${title}`)} onClick={close}>
                  <Codicon name="close" />
                </button>
              </div>
            );
          })}
        </div>
        <div className="editor-actions" key={active.id}>
          <TabActions tab={active} sideBySide={sideBySide} onSideBySide={onSideBySide} onOpen={onOpen}
            onReload={() => setReloads((n) => n + 1)} onPrevious={() => diff.current?.previous()}
            onNext={() => diff.current?.next()} preview={preview} onPreview={setPreview} />
          <Action icon="close-all" title={tr("Close All Editors", "关闭所有编辑器")} onClick={onCloseAll} />
        </div>
      </div>
      <Breadcrumbs tab={active} />
      <div className="editor-body">
        {active.kind === "changes"
          ? <ChangesBody key={active.id} chatId={active.source.chatId ?? ""} reload={refreshKey + reloads} />
          : active.kind === "subtask"
          ? <SubSessionBody key={active.id} chatId={active.source.chatId ?? ""} subtaskId={active.path}
              headline={active.branch} reload={reloads} />
          : <FileBody key={active.id} tab={active} reload={refreshKey + reloads} dark={dark} sideBySide={sideBySide}
              onOpen={onOpen} diffRef={diff} preview={preview} />}
      </div>
    </section>
  );
}

/** The buttons right of the tabs: they belong to the tab shown. */
function TabActions({ tab, sideBySide, onSideBySide, onOpen, onReload, onPrevious, onNext, preview, onPreview }: {
  tab: EditorTab;
  sideBySide: boolean;
  onSideBySide: (on: boolean) => void;
  onOpen: (kind: TabKind, source: FileSource, path: string, options?: OpenOptions) => void;
  onReload: () => void;
  onPrevious: () => void;
  onNext: () => void;
  preview: boolean;
  onPreview: (on: boolean) => void;
}) {
  const tr = useText();
  const options = { pin: true, branch: tab.branch };
  const isMarkdown = tab.kind === "file" && /\.md$|\.mdx$|\.markdown$/i.test(tab.path);
  return (
    <>
      {tab.kind === "diff" && (
        <>
          <Action icon="arrow-up" title={tr("Previous Change", "上一处更改")} onClick={onPrevious} />
          <Action icon="arrow-down" title={tr("Next Change", "下一处更改")} onClick={onNext} />
          <Action icon={sideBySide ? "diff-single" : "diff"} title={sideBySide ? tr("Inline View", "内联视图") : tr("Side by Side View", "并排视图")}
            onClick={() => onSideBySide(!sideBySide)} />
          <Action icon="go-to-file" title={tr("Open File", "打开文件")} onClick={() => onOpen("file", tab.source, tab.path, options)} />
        </>
      )}
      {tab.kind === "file" && (
        <Action icon="git-compare" title={tr("Open Changes", "打开更改")} onClick={() => onOpen("diff", tab.source, tab.path, options)} />
      )}
      {isMarkdown && (
        <Action icon={preview ? "code" : "open-preview"} title={preview ? tr("Show Source", "显示源码") : tr("Open Preview", "打开预览")}
          onClick={() => onPreview(!preview)} active={preview} />
      )}
      {tab.path && tab.kind !== "subtask" && <Action icon="copy" title={tr("Copy Path", "复制路径")} onClick={() => void copyText(tab.path)} />}
      <Action icon="refresh" title={tr("Reload", "重新加载")} onClick={onReload} />
    </>
  );
}

function Breadcrumbs({ tab }: { tab: EditorTab }) {
  const tr = useText();
  if (tab.kind === "subtask") {
    return (
      <div className="breadcrumbs">
        <span className="crumb root" title={tr("It worked in its own context; the parent session only got its report", "它在自己的上下文里工作，父会话只拿到它的报告")}>
          <Codicon name="type-hierarchy-sub" /> {tr("sub-agent", "子 agent")}
        </span>
        <span className="crumb crumb-fill"><Codicon name="chevron-right" className="crumb-sep" />
          <span className="crumb-text">{tab.branch}</span></span>
      </div>
    );
  }
  const parts = tab.path ? tab.path.split("/") : [];
  return (
    <div className="breadcrumbs">
      <span className="crumb root" title={tab.source.chatId ? tr("The session's own worktree", "此会话自己的工作树") : tab.source.workDir}>
        <Codicon name={tab.source.chatId ? "git-branch" : "root-folder"} />
        {tab.source.chatId ? tab.branch || tr("session", "会话") : basenameOf(tab.source.workDir)}
      </span>
      {parts.map((part, i) => (
        <span key={i} className="crumb">
          <Codicon name="chevron-right" className="crumb-sep" />
          {i === parts.length - 1 && <span style={{ color: fileIcon(part).color }}><Codicon name={fileIcon(part).icon} /></span>}
          {part}
        </span>
      ))}
      {tab.kind === "diff" && <span className="crumb dim">{tab.source.chatId ? "vs. where the session started" : "vs. HEAD"}</span>}
    </div>
  );
}

function FileBody({ tab, reload, dark, sideBySide, onOpen, diffRef, preview }: {
  tab: EditorTab;
  reload: number;
  dark: boolean;
  sideBySide: boolean;
  onOpen: (kind: TabKind, source: FileSource, path: string, options?: OpenOptions) => void;
  diffRef: RefObject<DiffEditorHandle | null>;
  preview: boolean;
}) {
  const tr = useText();
  const { file, error } = useFile(tab.source, tab.path, reload);
  const changes = useMemo(() => lineChanges(file?.diff ?? ""), [file]);

  if (error) return <div className="editor-message error"><Codicon name="error" /> {error}</div>;
  if (!file) return <div className="editor-message">{tr("Loading…", "正在加载…")}</div>;

  const notes = [
    file.status && STATUS_LABEL[file.status] && tr(...STATUS_LABEL[file.status]),
    file.kind !== "missing" && size(file.size),
    file.encoding && file.encoding !== "utf-8" && file.encoding.toUpperCase(),
    file.truncated && tr("only the first part is shown", "只显示了开头的部分"),
  ].filter(Boolean);
  const footer = notes.length > 0 && <div className="editor-footer">{notes.join(" · ")}</div>;

  if (tab.kind === "diff") {
    if (!file.git) return <div className="editor-message">{tr("Not a git repository: there is nothing to compare with.", "不是 Git 仓库，没有可以比较的版本。")}</div>;
    if (!file.status) {
      return (
        <div className="editor-message">
          {tr("No changes in this file.", "此文件没有更改。")}{" "}
          <button className="link-button" onClick={() => onOpen("file", tab.source, tab.path, { pin: true, branch: tab.branch })}>{tr("Open the file", "打开文件")}</button>
        </div>
      );
    }
    const text = file.kind === "text" || file.kind === "missing";
    if (!text) {
      // A binary or image file: git's own summary of the change says as much as there is to say.
      return file.diff ? <div className="editor-scroll"><DiffView diff={file.diff} /></div>
        : <div className="editor-message">{tr(`A new ${file.kind} file that git has not seen yet.`, `一个 Git 还没见过的新文件（${file.kind}）。`)}</div>;
    }
    return (
      <>
        {(file.truncated || file.base_truncated) && <div className="editor-banner warn">{tr("The file is large: only its first part is compared.", "文件很大，只比较了开头的部分。")}</div>}
        <DiffEditorView ref={diffRef} viewKey={tab.id} path={tab.path} original={file.base_text}
          modified={file.kind === "missing" ? "" : file.text} sideBySide={sideBySide} dark={dark} />
        {footer}
      </>
    );
  }

  if (file.kind === "text") {
    const isMarkdown = preview && /\.md$|\.mdx$|\.markdown$/i.test(tab.path);
    return (
      <>
        {isMarkdown
          ? <div className="editor-scroll md-preview"><Markdown text={file.text} /></div>
          : <FileEditor viewKey={tab.id} path={tab.path} text={file.text} changes={changes} dark={dark} />}
        {footer}
      </>
    );
  }
  if (file.kind === "image") {
    return <><div className="editor-scroll"><ImagePreview source={tab.source} path={tab.path} version={reload} /></div>{footer}</>;
  }
  if (file.kind === "binary") return <div className="editor-message">{tr(`A binary file (${size(file.size)}); nothing to show as text.`, `二进制文件（${size(file.size)}），无法显示为文本。`)}</div>;
  return (
    <div className="editor-message">
      {tr("This file was deleted.", "此文件已被删除。")}{" "}
      <button className="link-button" onClick={() => onOpen("diff", tab.source, tab.path, { pin: true, branch: tab.branch })}>{tr("See what it contained", "查看它原来的内容")}</button>
    </div>
  );
}

function ChangesBody({ chatId, reload }: { chatId: string; reload: number }) {
  const tr = useText();
  const [changes, setChanges] = useState<Changes | null>(null);
  const [error, setError] = useState("");
  useEffect(() => {
    let cancelled = false;
    api.changes(chatId).then((c) => !cancelled && setChanges(c)).catch((e) => !cancelled && setError(String(e.message ?? e)));
    return () => {
      cancelled = true;
    };
  }, [chatId, reload]);
  if (error) return <div className="editor-message error"><Codicon name="error" /> {error}</div>;
  if (!changes) return <div className="editor-message">{tr("Loading…", "正在加载…")}</div>;
  if (!changes.branch) return <div className="editor-message">{tr("This session has no branch waiting to be merged.", "此会话没有等待合并的分支。")}</div>;
  return (
    <div className="editor-scroll changes-body">
      <div className="changes-summary">
        <Codicon name="git-branch" /> <strong>{changes.branch}</strong> <span className="dim">→ {changes.base}</span>
      </div>
      {(changes.commits ?? []).length > 0 && (
        <div className="commits">
          {(changes.commits ?? []).map(([sha, subject]) => (
            <div key={sha} className="commit"><Codicon name="git-commit" /> <code>{sha}</code> {subject}</div>
          ))}
        </div>
      )}
      <DiffView diff={changes.diff ?? ""} />
      {changes.truncated && <div className="editor-banner warn">{tr("The diff is too long and was cut off here.", "diff 太长，在这里截断了。")}</div>}
    </div>
  );
}
