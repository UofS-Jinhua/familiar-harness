import { useText } from "../language";
import { useEffect, useLayoutEffect, useRef, useState, type RefObject, type SetStateAction } from "react";
import { api, type AttachmentInfo } from "../api";
import { prepareImage } from "../imageTools";
import { Annotator } from "./Annotator";
import { describeAttachment } from "./Attachments";
import { Icon } from "./Icon";
import { MentionPicker, mentionAt } from "./Mentions";

interface Props {
  mode: "idle" | "running-here" | "running-elsewhere" | "no-folder";
  /** Both return false when the message could not be sent: the box keeps it. */
  onRun: (text: string, attachments: AttachmentInfo[]) => boolean;
  onSteer: (text: string, attachments: AttachmentInfo[]) => boolean;
  onStop: () => void;
  /** How far the user's stop has got (H17b): asked for, Stop greys out; halted, there is nothing left to stop. */
  stop: "" | "requested" | "halted";
  /** The model that will read the message, to warn when it cannot see images. */
  model: { name: string; vision: boolean } | null;
  /** Vision models the user could switch to instead. */
  visionModels: string[];
  onPickModel: (name: string) => void;
  /** Files of the working folder, offered after "@". */
  files: string[];
  /** A Chat conversation: a message, not a task. */
  chat?: boolean;
  /** Keep an unsent message and its attachments with their conversation when navigating. */
  draftKey?: string;
  /** Text to put in the box (an example the user chose); a new *n* each time it is asked for. */
  suggestion?: { text: string; n: number } | null;
}

interface Pending {
  key: number;
  name: string;
  blob: Blob;
  preview: string | null; // object URL for images
  info: AttachmentInfo | null;
  error: string;
}

interface Draft { text: string; items: Pending[] }
const EMPTY_DRAFT: Draft = { text: "", items: [] };

const placeholders = {
  "idle": "Describe a task — paste or drop screenshots and documents",
  "running-here": "Message the running task — it reads this before its next step",
  "running-elsewhere": "Another task is running; wait for it or stop it",
  "no-folder": "Choose a working folder first",
};

const CHAT_PLACEHOLDER = "Message — paste or drop pictures and documents";
const chinesePlaceholders: Record<keyof typeof placeholders, string> = {
  idle: "描述任务，可粘贴或拖入截图和文档",
  "running-here": "给运行中的任务留言，助手会在下一步之前阅读",
  "running-elsewhere": "另一个任务正在运行，请等待或停止该任务",
  "no-folder": "请先选择工作文件夹",
};

let nextKey = 1;

function pastedName(blob: Blob): string {
  const stamp = new Date().toISOString().slice(0, 19).replace(/[-:T]/g, "");
  return `pasted-${stamp}.${blob.type === "image/jpeg" ? "jpg" : "png"}`;
}

/** Grow the box with its text, up to a share of the window, so a long task stays readable while it is typed. */
function useAutoGrow(textarea: RefObject<HTMLTextAreaElement | null>, text: string): void {
  useLayoutEffect(() => {
    const box = textarea.current;
    if (!box) return;
    box.style.height = "auto";
    box.style.height = `${Math.min(box.scrollHeight, Math.max(160, window.innerHeight * 0.4))}px`;
  }, [textarea, text]);
}

export function Composer({ mode, onRun, onSteer, onStop, stop, model, visionModels, onPickModel, files, chat = false, draftKey = "", suggestion = null }: Props) {
  const t = useText();
  const [drafts, setDrafts] = useState<Record<string, Draft>>({});
  const { text, items } = drafts[draftKey] ?? EMPTY_DRAFT;
  const setText = (value: string) => setDrafts((all) => ({
    ...all, [draftKey]: { ...(all[draftKey] ?? EMPTY_DRAFT), text: value },
  }));
  const setItems = (value: SetStateAction<Pending[]>) => setDrafts((all) => {
    const draft = all[draftKey] ?? EMPTY_DRAFT;
    return { ...all, [draftKey]: { ...draft, items: typeof value === "function" ? value(draft.items) : value } };
  });
  const draftsRef = useRef(drafts);
  draftsRef.current = drafts;
  const [mention, setMention] = useState<{ query: string; start: number } | null>(null);
  const textarea = useRef<HTMLTextAreaElement>(null);
  useAutoGrow(textarea, text);
  const [editing, setEditing] = useState<Pending | null>(null);
  const [dragging, setDragging] = useState(false);
  const fileInput = useRef<HTMLInputElement>(null);
  const disabled = mode === "running-elsewhere" || mode === "no-folder";
  const uploading = items.some((i) => !i.info && !i.error);
  const failed = items.filter((i) => i.error);

  useEffect(() => () => Object.values(draftsRef.current).forEach((d) =>
    d.items.forEach((i) => i.preview && URL.revokeObjectURL(i.preview))), []);
  useEffect(() => { setMention(null); setEditing(null); setDragging(false); }, [draftKey]);
  // An example chosen on the empty page: into the box as a draft, not sent, with the caret after it.
  useEffect(() => {
    if (!suggestion) return;
    setText(suggestion.text);
    requestAnimationFrame(() => {
      textarea.current?.focus();
      textarea.current?.setSelectionRange(suggestion.text.length, suggestion.text.length);
    });
  }, [suggestion?.n]);

  const upload = (key: number, blob: Blob, name: string) => {
    api.upload(blob, name)
      .then((info) => setItems((all) => all.map((i) => (i.key === key ? { ...i, info, error: "" } : i))))
      .catch((e) => setItems((all) => all.map((i) => (i.key === key ? { ...i, error: String(e.message ?? e) } : i))));
  };

  const add = async (files: File[] | Blob[]) => {
    for (const original of files) {
      const isImage = original.type.startsWith("image/");
      const name = original instanceof File && original.name && original.name !== "image.png" ? original.name : isImage ? pastedName(original) : "attachment";
      let blob: Blob = original;
      if (isImage) {
        try {
          blob = await prepareImage(original);
        } catch {
          /* not decodable here: send as it is */
        }
      }
      const item: Pending = { key: nextKey++, name, blob, preview: isImage ? URL.createObjectURL(blob) : null, info: null, error: "" };
      setItems((all) => [...all, item]);
      upload(item.key, blob, name);
    }
  };

  const replace = (item: Pending, blob: Blob) => {
    const name = item.name.replace(/(\.[^.]+)?$/, (ext) => (item.name.includes("-marked") ? ext : "-marked.png"));
    if (item.preview) URL.revokeObjectURL(item.preview);
    const updated: Pending = { ...item, name, blob, preview: URL.createObjectURL(blob), info: null, error: "" };
    setItems((all) => all.map((i) => (i.key === item.key ? updated : i)));
    upload(item.key, blob, name);
    setEditing(null);
  };

  const remove = (item: Pending) => {
    if (item.preview) URL.revokeObjectURL(item.preview);
    setItems((all) => all.filter((i) => i.key !== item.key));
  };

  const retry = (item: Pending) => {
    setItems((all) => all.map((i) => (i.key === item.key ? { ...i, error: "" } : i)));
    upload(item.key, item.blob, item.name);
  };

  /** Replace the "@query" being typed with the chosen path. */
  const completeMention = (path: string) => {
    if (!mention) return;
    const caret = (textarea.current?.selectionStart ?? text.length);
    const next = `${text.slice(0, mention.start)}${path} ${text.slice(caret)}`;
    setText(next);
    setMention(null);
    requestAnimationFrame(() => {
      const at = mention.start + path.length + 1;
      textarea.current?.focus();
      textarea.current?.setSelectionRange(at, at);
    });
  };

  const submit = () => {
    if (mention) return; // Enter belongs to the file picker
    const value = text.trim();
    const ready = items.filter((i) => i.info).map((i) => i.info!);
    // Never send silently without an attachment the user added: they must retry or remove it.
    if (disabled || uploading || failed.length || (!value && !(mode === "running-here" && ready.length))) return;
    if (!(mode === "running-here" ? onSteer(value, ready) : onRun(value, ready))) return;
    setText("");
    items.forEach((i) => i.preview && URL.revokeObjectURL(i.preview));
    setItems([]);
  };

  const images = items.filter((i) => i.blob.type.startsWith("image/"));
  const blind = model && !model.vision && images.length > 0;

  return (
    <div
      className={`composer ${dragging ? "dragging" : ""}`}
      onDragOver={(e) => {
        if (disabled || !e.dataTransfer.types.includes("Files")) return;
        e.preventDefault();
        setDragging(true);
      }}
      onDragLeave={() => setDragging(false)}
      onDrop={(e) => {
        setDragging(false);
        if (disabled || !e.dataTransfer.files.length) return;
        e.preventDefault();
        add(Array.from(e.dataTransfer.files));
      }}
    >
      <div className="composer-main">
        {items.length > 0 && (
          <div className="pending-attachments">
            {items.map((item) => (
              <div key={item.key} className={`pending ${item.error ? "failed" : ""}`} title={item.error || item.name}>
                {item.preview ? (
                  <button className="thumb" onClick={() => setEditing(item)} title={t("Click to mark up the image", "点击标注图片")}>
                    <img src={item.preview} alt={item.name} />
                    <span className="thumb-hint"><Icon name="pen" size={12} /></span>
                  </button>
                ) : (
                  <span className="doc-chip">
                    <Icon name="file" size={14} />
                    <span className="doc-name">{item.name}</span>
                    {item.info && <span className="dim small">{describeAttachment(item.info)}</span>}
                  </span>
                )}
                <span className="pending-state small">
                  {item.error ? <button className="link-button" onClick={() => retry(item)}>{t("failed — retry", "失败，重试")}</button>
                    : item.info ? "" : t("uploading…", "上传中…")}
                </span>
                <button className="remove" onClick={() => remove(item)} aria-label={t(`Remove ${item.name}`, `移除 ${item.name}`)}><Icon name="x" size={12} /></button>
              </div>
            ))}
          </div>
        )}
        {blind && (
          <div className="vision-warning small">
            <Icon name="eye" size={14} />
            <span>{t(`${model!.name} cannot view images; it only gets their file paths.`, `${model!.name} 看不了图片，只会收到图片的文件路径。`)}</span>
            {visionModels.slice(0, 3).map((name) => (
              <button key={name} className="link-button" onClick={() => onPickModel(name)}>{t(`use ${name}`, `改用 ${name}`)}</button>
            ))}
          </div>
        )}
        {mention && files.length > 0 && (
          <MentionPicker files={files} query={mention.query} onPick={completeMention} onClose={() => setMention(null)} />
        )}
        <textarea
          ref={textarea}
          value={text}
          disabled={disabled}
          placeholder={chat && mode === "idle" ? t(CHAT_PLACEHOLDER, "输入消息，可粘贴或拖入图片和文档")
            : t(placeholders[mode], chinesePlaceholders[mode])}
          rows={2}
          onChange={(e) => {
            setText(e.target.value);
            setMention(mentionAt(e.target.value, e.target.selectionStart ?? e.target.value.length));
          }}
          onClick={(e) => setMention(mentionAt(text, e.currentTarget.selectionStart ?? 0))}
          onPaste={(e) => {
            const files = Array.from(e.clipboardData.files);
            if (files.length && !disabled) {
              e.preventDefault();
              add(files);
            }
          }}
          onKeyDown={(e) => {
            if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
              e.preventDefault();
              submit();
            }
          }}
        />
      </div>
      <div className="composer-actions">
        <button className="composer-attach" onClick={() => fileInput.current?.click()} disabled={disabled}
          title={t("Attach images or documents (PDF, text)", "添加图片或文档（PDF、文本）")} aria-label={t("Attach", "添加附件")}>
          <Icon name="clip" />
        </button>
        <input ref={fileInput} type="file" multiple hidden onChange={(e) => {
          add(Array.from(e.target.files ?? []));
          e.target.value = "";
        }} />
        {!disabled && (
          <span className="composer-hint">
            {mode === "running-here" ? t("Enter sends it to the running task", "Enter 发给运行中的任务")
              : t(`Enter to ${chat ? "send" : "run"} · Shift+Enter new line${files.length ? " · @ a file" : ""}`,
                `Enter ${chat ? "发送" : "运行"} · Shift+Enter 换行${files.length ? " · @ 引用文件" : ""}`)}
          </span>
        )}
        <div className="spacer" />
        {mode === "running-here" && stop !== "halted" && (
          <button className="danger" onClick={onStop} disabled={stop === "requested"}
            title={stop ? t("Waiting for the task to halt: its running command ends first", "正在等待任务停下：先等运行中的命令结束") : t("Stop the running task", "停止运行中的任务")}>
            <Icon name="stop" />{stop ? t(" Stopping…", " 正在停止…") : t(" Stop", " 停止")}
          </button>
        )}
        <button className="primary composer-send" onClick={submit}
          title={failed.length ? t("An attachment failed to upload: retry or remove it", "附件上传失败，请重试或移除") : ""}
          disabled={disabled || uploading || failed.length > 0 || (!text.trim() && !(mode === "running-here" && items.length))}>
          {chat || mode === "running-here" ? t("Send", "发送") : t("Run", "运行")} <Icon name="send" />
        </button>
      </div>
      {editing && (
        <Annotator image={editing.blob} name={editing.name} onClose={() => setEditing(null)}
          onSave={(blob) => replace(editing, blob)} />
      )}
    </div>
  );
}
