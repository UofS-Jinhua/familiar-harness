import { useEffect, useRef, useState, type ReactNode } from "react";
import { Codicon } from "./Codicon";
import { useText } from "../language";

/** A question in the app's own style, instead of the browser's confirm() box (which the desktop window
 *  draws as a plain Windows message box titled with the page's address). */
export interface ConfirmOptions {
  title: string;
  message?: ReactNode;
  /** Shown in a code block: a command, a server's refusal. */
  detail?: string;
  confirmLabel?: string;
  cancelLabel?: string;
  /** A destructive action: the confirm button is red and Cancel has the focus. */
  danger?: boolean;
  /** A checkbox under the message, e.g. "also delete the stored API key". */
  option?: { label: string; initial?: boolean };
}

export interface ConfirmAnswer {
  ok: boolean;
  option: boolean;
}

interface Request extends ConfirmOptions {
  resolve: (answer: ConfirmAnswer) => void;
}

let enqueue: ((request: Request) => void) | null = null;

/** Ask, and get the answer and the checkbox's state. */
export function ask(options: ConfirmOptions): Promise<ConfirmAnswer> {
  if (!enqueue) return Promise.resolve({ ok: window.confirm(options.title), option: false }); // no host mounted
  return new Promise((resolve) => enqueue!({ ...options, resolve }));
}

/** Ask a yes/no question. */
export function confirmAction(options: ConfirmOptions): Promise<boolean> {
  return ask(options).then((answer) => answer.ok);
}

/** Shows the questions asked with ask() / confirmAction(), one at a time, above every other dialog. */
export function ConfirmHost() {
  const [queue, setQueue] = useState<Request[]>([]);
  useEffect(() => {
    enqueue = (request) => setQueue((q) => [...q, request]);
    return () => {
      enqueue = null;
    };
  }, []);
  const current = queue[0];
  if (!current) return null;
  const answer = (ok: boolean, option: boolean) => {
    current.resolve({ ok, option });
    setQueue((q) => q.slice(1));
  };
  return <ConfirmDialog key={queue.length} request={current} onAnswer={answer} />;
}

function ConfirmDialog({ request, onAnswer }: { request: Request; onAnswer: (ok: boolean, option: boolean) => void }) {
  const t = useText();
  const [option, setOption] = useState(request.option?.initial ?? false);
  const cancel = useRef<HTMLButtonElement>(null);
  const confirm = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    (request.danger ? cancel : confirm).current?.focus();
  }, [request.danger]);
  return (
    <div className="modal-backdrop confirm-backdrop" onMouseDown={(e) => e.target === e.currentTarget && onAnswer(false, option)}>
      <div className="modal confirm-dialog" role="alertdialog" aria-labelledby="confirm-title" aria-modal="true"
        onKeyDown={(e) => {
          if (e.key === "Escape") {
            e.stopPropagation();
            onAnswer(false, option);
          }
        }}>
        <div className="confirm-body">
          <Codicon name={request.danger ? "warning" : "question"} className={`confirm-icon ${request.danger ? "danger" : ""}`} />
          <div className="confirm-text">
            <strong id="confirm-title">{request.title}</strong>
            {request.message && <div className="confirm-message">{request.message}</div>}
            {request.detail && <pre className="command">{request.detail}</pre>}
            {request.option && (
              <label className="toggle confirm-option">
                <input type="checkbox" checked={option} onChange={(e) => setOption(e.target.checked)} />
                <span>{request.option.label}</span>
              </label>
            )}
          </div>
        </div>
        <div className="modal-actions">
          <div className="spacer" />
          <button ref={cancel} onClick={() => onAnswer(false, option)}>{request.cancelLabel ?? t("Cancel", "取消")}</button>
          <button ref={confirm} className={request.danger ? "danger-fill" : "primary"} onClick={() => onAnswer(true, option)}>
            {request.confirmLabel ?? t("OK", "确定")}
          </button>
        </div>
      </div>
    </div>
  );
}
