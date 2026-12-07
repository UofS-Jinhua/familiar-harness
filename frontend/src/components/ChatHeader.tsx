import { useCallback, useEffect, useLayoutEffect, useRef, useState, type KeyboardEvent } from "react";
import type { ChatRecord, PendingBranch, RepoState, WorkLocation } from "../api";
import { Codicon } from "./Codicon";
import { useText } from "../language";
import { useDismiss } from "./Menu";

const SCROLL_SPEED = 45; // px per second: slow enough to read while it moves

/**
 * The chat's title, given all the room the header has. When it still does not fit it fades out at the
 * right edge; resting the pointer on it scrolls it to the end once, at reading speed, and leaving puts it
 * back. A click shows it whole, wrapped over as many lines as it needs, until the next click. It never
 * moves on its own.
 */
function ChatTitle({ text }: { text: string }) {
  const t = useText();
  const box = useRef<HTMLSpanElement>(null);
  const line = useRef<HTMLSpanElement>(null);
  const [overflow, setOverflow] = useState(0);
  const [hover, setHover] = useState(false);
  const [whole, setWhole] = useState(false);
  useLayoutEffect(() => {
    const measure = () => {
      if (box.current && line.current) setOverflow(Math.max(0, line.current.scrollWidth - box.current.clientWidth));
    };
    measure();
    const observer = new ResizeObserver(measure);
    if (box.current) observer.observe(box.current);
    return () => observer.disconnect();
  }, [text, whole]);
  useLayoutEffect(() => setWhole(false), [text]);
  const scrolling = hover && overflow > 0 && !whole;
  return (
    <span ref={box} role="button" tabIndex={0} aria-expanded={whole}
      className={`chat-title-box ${whole ? "whole" : ""} ${overflow > 0 && !whole ? (scrolling ? "fade-left" : "fade-right") : ""}`}
      title={whole ? t("Click to show it on one line", "点击收回成一行") : overflow > 0 ? `${text}\n\n${t("Click to show the whole title", "点击显示完整标题")}` : text}
      onMouseEnter={() => setHover(true)} onMouseLeave={() => setHover(false)}
      onClick={() => setWhole(!whole)} onKeyDown={(e) => (e.key === "Enter" || e.key === " ") && setWhole(!whole)}>
      <span ref={line} className="chat-title-line"
        style={scrolling
          ? { transform: `translateX(-${overflow}px)`, transition: `transform ${(overflow / SCROLL_SPEED).toFixed(2)}s linear .5s` }
          : { transform: "translateX(0)", transition: "transform .25s ease-out" }}>
        {text}
      </span>
    </span>
  );
}

/**
 * Which branch a new session's branch starts from: a pill that opens a list (filtered as you type once there are
 * a few branches), the current branch first and marked, the chosen one ticked. Arrow keys move, Enter picks.
 * *value* "" is the current branch.
 */
function BranchPicker({ current, branches, value, onChange }: {
  current: string; branches: string[]; value: string; onChange: (value: string) => void;
}) {
  const t = useText();
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [active, setActive] = useState(0);
  const box = useRef<HTMLDivElement>(null);
  const list = useRef<HTMLDivElement>(null);
  const input = useRef<HTMLInputElement>(null);
  const close = useCallback(() => setOpen(false), []);
  useDismiss(box, open, close);
  const items = [{ value: "", name: current, current: true }, ...branches.map((name) => ({ value: name, name, current: false }))];
  const shown = items.filter((item) => item.name.toLowerCase().includes(query.trim().toLowerCase()));
  const searchable = items.length > 6;
  useEffect(() => {
    if (!open) return;
    setQuery("");
    setActive(Math.max(0, items.findIndex((item) => item.value === value)));
    requestAnimationFrame(() => (searchable ? input.current : list.current)?.focus());
  }, [open]);
  useEffect(() => {
    list.current?.querySelector<HTMLElement>(`[data-index="${active}"]`)?.scrollIntoView({ block: "nearest" });
  }, [active, open]);
  const pick = (item: (typeof items)[number]) => {
    onChange(item.value);
    setOpen(false);
  };
  const keys = (e: KeyboardEvent) => {
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      setActive((i) => (shown.length ? (i + (e.key === "ArrowDown" ? 1 : shown.length - 1)) % shown.length : 0));
    } else if (e.key === "Enter" && shown[active]) {
      e.preventDefault();
      pick(shown[active]);
    }
  };
  const chosen = value || current;
  return (
    <div className="branch-picker" ref={box}>
      <button className={`base-pick ${open ? "open" : ""}`} aria-haspopup="listbox" aria-expanded={open}
        title={t("The branch the new one starts from", "新分支从哪个分支开出")} onClick={() => setOpen(!open)}>
        <span className="dim">{t("from", "基于")}</span>
        <Codicon name="git-branch" />
        <span className="base-name">{chosen}</span>
        <Codicon name="chevron-down" className="base-chevron" />
      </button>
      {open && (
        <div className="branch-pop" onKeyDown={keys}>
          <div className="branch-pop-title">{t("Start the new branch from", "新分支从这里开出")}</div>
          {searchable && (
            <div className="branch-search">
              <Codicon name="search" />
              <input ref={input} value={query} placeholder={t("Filter branches", "筛选分支")} aria-label={t("Filter branches", "筛选分支")}
                onChange={(e) => { setQuery(e.target.value); setActive(0); }} />
            </div>
          )}
          <div className="branch-list" role="listbox" ref={list} tabIndex={-1} aria-label={t("Base branch", "基于的分支")}
            aria-activedescendant={shown[active] ? `branch-option-${active}` : undefined}>
            {shown.map((item, index) => (
              <div key={item.value || "(current)"} id={`branch-option-${index}`} data-index={index} role="option"
                aria-selected={item.value === value} className={`branch-option ${index === active ? "active" : ""}`} title={item.name}
                onMouseEnter={() => setActive(index)} onClick={() => pick(item)}>
                <Codicon name="git-branch" />
                <span className="branch-option-name">{item.name}</span>
                {item.current && <span className="branch-current">{t("current", "当前")}</span>}
                <Codicon name="check" className="branch-check" />
              </div>
            ))}
            {!shown.length && <div className="branch-empty">{t("No branch matches", "没有匹配的分支")}</div>}
          </div>
        </div>
      )}
    </div>
  );
}

export interface NewChatOptions {
  location: WorkLocation;
  base: string;
}

interface Props {
  chat: ChatRecord | null;
  pending: PendingBranch | null;
  repo: RepoState | null;
  options: NewChatOptions;
  onOptions: (options: NewChatOptions) => void;
  /** The user picked where new sessions in this repository work: asked and remembered for the repository (H30). */
  onLocation: (location: WorkLocation) => void;
  onOpenChanges: () => void;
  /** Offered when the folder is not a repository (and is not one of Familiar's own). */
  onInitGit?: () => void;
}

/** Above the transcript, like an editor's breadcrumbs: which branch this chat works on, or how a new chat will start. */
export function ChatHeader({ chat, pending, repo, options, onOptions, onLocation, onOpenChanges, onInitGit }: Props) {
  const t = useText();
  if (chat === null) {
    if (!repo?.repo) {
      return (
        <div className="chat-header new-session-header">
          <span className="crumb"><Codicon name="comment-discussion" /> {t("New session", "新会话")}</span>
          <span className="location-note"><Codicon name="folder" /> {t("works directly in this folder (not a git repository)", "直接在此文件夹中工作（不是 Git 仓库）")}</span>
          {onInitGit && (
            <button className="action labeled" onClick={onInitGit}
              title={t("Make this folder a git repository: each task's changes are then committed here", "把此文件夹建成 Git 仓库，之后每个任务的更改都会提交在这里")}>
              <Codicon name="git-branch" /> {t("Initialize Git…", "初始化 Git…")}
            </button>
          )}
        </div>
      );
    }
    const current = repo.branch ?? "HEAD";
    // Three places, as a segmented control: what each one does in full is on hover (and asked once for "commit").
    const places: { id: WorkLocation; icon: string; label: string; detail: string }[] = [
      { id: "branch", icon: "git-branch", label: t("New branch", "独立分支"),
        detail: t("On a separate branch: you review the changes and merge them", "在独立分支上工作：审阅更改后再合并") },
      { id: "commit", icon: "git-commit", label: t(`Commit to ${current}`, `提交到 ${current}`),
        detail: t(`On ${current}, one commit per task`, `在当前分支 ${current} 上工作，每个任务提交一次`) },
      { id: "folder", icon: "edit", label: t(`Edit ${current}`, `直接改 ${current}`),
        detail: t(`On ${current}, nothing committed`, `在当前分支 ${current} 上工作，不提交`) },
    ];
    return (
      <div className="chat-header new-session-header">
        <span className="crumb"><Codicon name="comment-discussion" /> {t("New session", "新会话")}</span>
        <div className="location-picker" role="radiogroup" aria-label={t("Where this session works", "这个会话在哪里改")}>
          {places.map((place) => (
            <button key={place.id} role="radio" aria-checked={options.location === place.id} data-value={place.id}
              className={`location-option ${place.id}`} title={place.detail}
              onClick={() => options.location !== place.id && onLocation(place.id)}>
              <Codicon name={place.icon} /><span>{place.label}</span>
            </button>
          ))}
        </div>
        {options.location === "branch" && (
          <BranchPicker current={repo.branch ?? t("current branch", "当前分支")} value={options.base}
            branches={repo.branches.filter((b) => b !== repo.branch && !b.startsWith("la/"))}
            onChange={(base) => onOptions({ ...options, base })} />
        )}
        <span className="location-note" title={t("New sessions in this repository start with this choice", "这个仓库里的新会话都按这个选择开始")}>
          <Codicon name="pinned" /> {t("remembered for this repository", "按仓库记住")}
        </span>
      </div>
    );
  }
  // Where the chat works is a short tag (details on hover): the title needs the room more, and this gives way first.
  return (
    <div className="chat-header chat-header-chat">
      <Codicon name="comment-discussion" className="chat-header-icon" />
      <ChatTitle text={chat.title || chat.last_task || t("(untitled)", "（无标题）")} />
      {pending ? (
        <span className="where branch"
          title={t(`Branch ${pending.branch}, from ${pending.base}: ${pending.commits} commit${pending.commits === 1 ? "" : "s"}, `
            + `${pending.files} file${pending.files === 1 ? "" : "s"} changed. Worktree ${pending.checked_out ? "present" : "removed (branch kept)"}.`,
            `分支 ${pending.branch}，基于 ${pending.base}：${pending.commits} 个提交，改动 ${pending.files} 个文件。工作树${pending.checked_out ? "还在" : "已移除（分支保留）"}。`)}>
          <Codicon name="git-branch" /> <span className="where-text">{pending.branch}</span>
          <span className="dim">· {pending.commits}</span>
        </span>
      ) : chat.branch ? (
        <span className="where dim" title={t(`Worked on ${chat.branch}, which was merged or discarded`, `曾在 ${chat.branch} 上工作，该分支已合并或丢弃`)}>
          <Codicon name="git-branch" /> <span className="where-text">{t("closed", "已结束")}</span>
        </span>
      ) : (
        <span className="where dim" title={t("Works directly in the folder: no branch of its own", "直接在文件夹中工作，没有自己的分支")}>
          <Codicon name="folder" /> <span className="where-text">{t("in folder", "在文件夹中")}</span>
        </span>
      )}
      {pending && (
        <button className="action labeled" onClick={onOpenChanges} title={t("Review what this session changed, and merge it", "查看此会话的更改并合并")}>
          <Codicon name="diff-multiple" /> {t("Changes", "更改")}
        </button>
      )}
    </div>
  );
}
