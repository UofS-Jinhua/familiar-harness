import { createContext, useContext, useEffect, useState } from "react";
import { projectFileUrl } from "../api";
import { Markdown } from "../Markdown";
import { describeCall, type ToolItem } from "../timeline";
import { Codicon } from "./Codicon";
import { CopyButton } from "./CopyButton";
import { Icon } from "./Icon";
import { PlanCard } from "./PlanView";
import { RevealButton } from "./Reveal";
import { useText } from "../language";

/** Opens a file a tool call named in the editor area: the file itself after a Read, its diff after an edit. */
export const OpenFileContext = createContext<((path: string, edited: boolean) => void) | null>(null);

function verdict(tool: ToolItem, t: (english: string, chinese: string) => string): { text: string; tone: string; title?: string } | null {
  if (tool.interrupted) {
    return { text: t("Interrupted · effect unknown", "已中断 · 效果未知"), tone: "warn",
             title: t("The task was stopped during this call: check its effect before going on", "任务在这次调用中途被停止：继续之前先确认它的效果") };
  }
  if (!tool.done) return { text: t("running…", "运行中…"), tone: "running" };
  if (tool.isError) return { text: t("error", "出错"), tone: "error" };
  const first = tool.output.split("\n", 1)[0];
  if (tool.name === "RunTests") {
    return { text: first.replace(/^\[tests /, "").replace(/\].*$/, ""), tone: first.includes("PASSED") ? "ok" : "error" };
  }
  const exit = tool.output.match(/\[exit code (-?\d+)\]\s*$/);
  if (exit) return { text: t(`exit ${exit[1]}`, `退出码 ${exit[1]}`), tone: exit[1] === "0" ? "ok" : "error" };
  return null;
}

/** The call in full, as the user would want to paste it: the command itself, or the arguments. */
function callText(tool: ToolItem): string {
  if (tool.name === "Bash" && typeof tool.args.command === "string") return tool.args.command;
  if (["Read", "Write", "Edit"].includes(tool.name)) return String(tool.args.file_path ?? "");
  return JSON.stringify(tool.args, null, 2);
}

/** A Chat Write of a text piece: shown as the piece itself (DocumentCard). */
function isDocument(tool: ToolItem): boolean {
  return !!tool.chat && tool.name === "Write" && /\.(md|markdown|txt)$/i.test(String(tool.args.file_path ?? ""))
    && typeof tool.args.content === "string";
}

/** A Chat Write of an SVG: shown as the picture it is. */
function isDrawing(tool: ToolItem): boolean {
  return tool.done && !tool.isError && !!tool.chat && !!tool.root && tool.name === "Write"
    && typeof tool.args.file_path === "string" && tool.args.file_path.toLowerCase().endsWith(".svg");
}

export function ToolCard({ tool }: { tool: ToolItem }) {
  if (tool.name === "Plan" && tool.plan) return <PlanCard plan={tool.plan} />;
  if (isDocument(tool)) return <DocumentCard tool={tool} />;
  return <CallCard tool={tool} />;
}

/** Whether a call left something made for the user to look at: pictures and charts it saved, a piece it wrote. */
export function hasProducts(tool: ToolItem): boolean {
  return isDocument(tool) || isDrawing(tool) || (tool.done && !tool.isError && !!tool.root && (tool.files ?? []).length > 0);
}

/** What a call made for the user, without the call around it: the Chat page shows these beside the answer while
 *  the steps are folded away. */
export function ToolProducts({ tool }: { tool: ToolItem }) {
  if (isDocument(tool)) return <DocumentCard tool={tool} />;
  return (
    <div className="tool-products">
      {tool.done && !tool.isError && tool.root && (tool.files ?? []).map((file) => (
        <SavedPicture key={file} root={tool.root!} path={file} />
      ))}
      {isDrawing(tool) && <SavedPicture root={tool.root!} path={tool.args.file_path} />}
      {tool.caption && <div className="tool-picture-caption dim small">{tool.caption}</div>}
    </div>
  );
}

/** *path* relative to *root*: tools take either, the file endpoint wants the relative one. */
function inside(root: string, path: string): string {
  const norm = (p: string) => p.replace(/\\/g, "/");
  const r = norm(root).replace(/\/+$/, ""), p = norm(path);
  return p.toLowerCase().startsWith(r.toLowerCase() + "/") ? p.slice(r.length + 1) : p.replace(/^\.\//, "");
}

/** A picture a Chat tool saved (a chart, a generated image, an SVG it wrote), shown large under its call. */
export function SavedPicture({ root, path }: { root: string; path: string }) {
  const t = useText();
  const [url, setUrl] = useState<string | null>(null);
  const [failed, setFailed] = useState("");
  const [big, setBig] = useState(false);
  useEffect(() => {
    let revoked = false;
    let made = "";
    projectFileUrl({ workDir: root, chatId: null }, inside(root, path))
      .then((u) => { made = u; if (!revoked) setUrl(u); else URL.revokeObjectURL(u); })
      .catch((e) => setFailed(String(e.message ?? e)));
    return () => { revoked = true; if (made) URL.revokeObjectURL(made); };
  }, [root, path]);
  if (failed) return <div className="dim small saved-picture-missing">{path}: {failed} {t("(was its working folder deleted?)", "（它的工作文件夹是否已被删除？）")}</div>;
  if (!url) return <div className="saved-picture loading" />;
  return (
    <figure className={`saved-picture ${big ? "big" : ""}`}>
      <img src={url} alt={path} title={big ? t("Click to shrink", "点击缩小") : t("Click to enlarge", "点击放大")} onClick={() => setBig(!big)} />
      <figcaption>
        <span className="dim small">{inside(root, path)}</span>
        <a className="dim small" href={url} download={path.split("/").pop()}>{t("Download", "下载")}</a>
        <RevealButton path={path} source={{ workDir: root, chatId: null }} />
      </figcaption>
    </figure>
  );
}

const DOCUMENT_PREVIEW_CHARS = 1600;

/** A Chat Write of a text piece (a chapter, a poem, an outline): the piece itself, to read in the conversation. */
function DocumentCard({ tool }: { tool: ToolItem }) {
  const content: string = tool.args.content;
  const path = String(tool.args.file_path);
  const [open, setOpen] = useState(content.length <= DOCUMENT_PREVIEW_CHARS);
  const openFile = useContext(OpenFileContext);
  const size = content.replace(/\s/g, "").length;
  const t = useText();
  return (
    <div className={`tool-card document-card ${tool.isError ? "is-error" : ""}`}>
      <div className="tool-head-row">
        <div className="tool-head document-head">
          <Codicon name="book" />
          <span className="tool-name">{path.split(/[\\/]/).pop()}</span>
          <span className="tool-args">{path.includes("/") ? path.slice(0, path.lastIndexOf("/")) : ""}</span>
          <span className="dim small">{t(`${size.toLocaleString()} characters`, `${size.toLocaleString()} 字`)}</span>
          {tool.isError && <span className="tool-verdict error">{t("not saved", "未保存")}</span>}
        </div>
        <CopyButton text={content} title={t("Copy the text", "复制全文")} />
        {tool.done && !tool.isError && tool.root && <RevealButton path={path} source={{ workDir: tool.root, chatId: null }} />}
        {openFile && tool.done && !tool.isError && (
          <button className="action tool-open" title={t("Open the file", "打开文件")} aria-label={t("Open the file", "打开文件")}
            onClick={() => openFile(path, false)}>
            <Codicon name="go-to-file" />
          </button>
        )}
      </div>
      <div className={`document-body ${open ? "" : "clipped"}`}>
        <Markdown text={open ? content : content.slice(0, DOCUMENT_PREVIEW_CHARS)} />
      </div>
      {content.length > DOCUMENT_PREVIEW_CHARS && (
        <button className="document-more" onClick={() => setOpen(!open)}>
          {open ? t("Show less", "收起") : t("Read all", "展开全文")}
        </button>
      )}
      {tool.isError && <pre className="tool-output">{tool.output}</pre>}
    </div>
  );
}

/** What a tool showed the model (a ViewPage screenshot): small under the card, full width on a click. */
function Previews({ urls }: { urls: string[] }) {
  const t = useText();
  const [big, setBig] = useState(false);
  return (
    <div className={`tool-previews ${big ? "big" : ""}`}>
      {urls.map((url, i) => (
        <img key={i} src={url} alt={t(`image ${i + 1} the tool returned`, `工具返回的第 ${i + 1} 张图片`)} title={big ? t("Click to shrink", "点击缩小") : t("Click to enlarge", "点击放大")}
          onClick={() => setBig(!big)} />
      ))}
    </div>
  );
}

function toolSource(tool: ToolItem, t: (english: string, chinese: string) => string): string {
  if (tool.source) return tool.source === "direct" ? t("direct", "直连") : tool.source;
  if (!tool.done || tool.isError) return "";
  const first = tool.output.split("\n", 1)[0] ?? "";
  if (tool.name === "WebFetch") {
    const via = first.match(/\(read by ([A-Za-z]+) Fetch:/);
    return via ? via[1] : t("direct", "直连");
  }
  if (tool.name === "WebSearch") {
    const fb = first.match(/so (.+?) Search (?:was|were) asked as well\)$/);
    if (fb) return fb[1].replace(/\s+Search\s+and\s+/g, " + ").replace(/\s+and\s+/g, " + ");
  }
  return "";
}

function CallCard({ tool }: { tool: ToolItem }) {
  const [open, setOpen] = useState(false);
  const openFile = useContext(OpenFileContext);
  const filePath = ["Read", "Write", "Edit"].includes(tool.name) && typeof tool.args.file_path === "string" ? tool.args.file_path : "";
  const t = useText();
  const result = verdict(tool, t);
  const source = toolSource(tool, t);
  const openLabel = tool.name === "Read" ? t("Open the file", "打开文件") : t("Open the change", "打开更改");
  const body = tool.done ? tool.output : tool.streamed;
  const expanded = open || (!tool.done && tool.streamed.length > 0);
  return (
    <div className={`tool-card ${tool.isError ? "is-error" : ""}`}>
      <div className="tool-head-row">
        <button className="tool-head" onClick={() => setOpen(!open)} aria-expanded={expanded}>
          <span className={`chev ${expanded ? "open" : ""}`}><Icon name="chevron" size={12} /></span>
          <span className="tool-name">{tool.name}</span>
          <span className="tool-args">{describeCall(tool.name, tool.args)}</span>
          {source && <span className="tool-source">{source}</span>}
          {result && <span className={`tool-verdict ${result.tone}`} title={result.title}>{result.text}</span>}
          {tool.elapsed !== undefined && tool.elapsed >= 1 && <span className="dim small">{tool.elapsed.toFixed(1)}s</span>}
        </button>
        {openFile && filePath && tool.done && (
          <button className="action tool-open" title={openLabel} aria-label={openLabel}
            onClick={() => openFile(filePath, tool.name !== "Read")}>
            <Codicon name={tool.name === "Read" ? "go-to-file" : "git-compare"} />
          </button>
        )}
        {filePath && tool.done && !tool.isError && tool.root && tool.name === "Write" && (
          <RevealButton path={filePath} source={{ workDir: tool.root, chatId: null }} />
        )}
      </div>
      {tool.previews && tool.previews.length > 0 && <Previews urls={tool.previews} />}
      {tool.caption && <div className="tool-picture-caption dim small">{tool.caption}</div>}
      {tool.done && !tool.isError && tool.root && (tool.files ?? []).map((file) => (
        <SavedPicture key={file} root={tool.root!} path={file} />
      ))}
      {isDrawing(tool) && <SavedPicture root={tool.root!} path={filePath} />}
      {expanded && (
        <div className="tool-body">
          <div className="tool-call copyable">
            <pre>{callText(tool)}</pre>
            <CopyButton text={callText(tool)} className="floating" title={t("Copy the call", "复制调用")} />
          </div>
          {body && (
            <div className="copyable">
              <pre className="tool-output">{body}</pre>
              <CopyButton text={body} className="floating" title={t("Copy the output", "复制输出")} />
            </div>
          )}
        </div>
      )}
    </div>
  );
}
