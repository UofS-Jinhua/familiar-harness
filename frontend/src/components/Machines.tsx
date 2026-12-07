import { useEffect, useRef, useState } from "react";
import { api, type RemoteInfo, type RemoteRun, type RemotesView, type SshPrompt } from "../api";
import { confirmAction } from "./ConfirmDialog";
import { Icon } from "./Icon";
import { useText } from "../language";

// Other machines, reached over ssh. This computer's app runs ssh and keeps the tunnel up;
// picking a machine logs in (ssh's password questions come up here) and then shows that
// machine's own Familiar UI in this window. A password goes from the dialog to the waiting
// ssh process and nowhere else: it is not stored, logged or kept in the page.

export const STATE_LABEL: Record<RemoteInfo["state"], string> = {
  disconnected: "not connected",
  connecting: "connecting…",
  connected: "connected",
  failed: "could not connect",
};
const STATE_LABEL_ZH: Record<RemoteInfo["state"], string> = {
  disconnected: "未连接",
  connecting: "正在连接…",
  connected: "已连接",
  failed: "连接失败",
};

/** ssh is waiting for an answer while logging in. The answer is sent once and the field cleared. */
export function SshPromptDialog({ prompt, onDone }: { prompt: SshPrompt; onDone: (answer: string | null) => void }) {
  const t = useText();
  const field = useRef<HTMLInputElement>(null);
  const [sending, setSending] = useState(false);

  const send = (answer: string | null) => {
    setSending(true);
    if (field.current) field.current.value = ""; // the page keeps no copy
    onDone(answer);
  };

  return (
    <div className="modal-backdrop">
      <div className="modal question" role="dialog" aria-labelledby="ssh-title">
        <div className="modal-head">
          <Icon name="server" />
          <strong id="ssh-title">{t(`Logging in to ${prompt.remote}`, `正在登录 ${prompt.remote}`)}</strong>
        </div>
        {prompt.kind === "confirm" ? (
          <>
            <pre className="command ssh-question">{prompt.prompt}</pre>
            <p className="dim small">
              {t("ssh has not seen this machine before. Only continue if the fingerprint matches the one you expect; a key that has ",
                "ssh 第一次见到这台机器。指纹与你预期的一致再继续；密钥")}
              <em>{t("changed", "变了")}</em>
              {t(" is refused outright, without a question.", "的机器会被直接拒绝，不会询问。")}
            </p>
            <div className="modal-actions">
              <div className="spacer" />
              <button onClick={() => send("no")} disabled={sending} autoFocus>{t("No", "否")}</button>
              <button className="primary" onClick={() => send("yes")} disabled={sending}>{t("Yes, connect", "是，连接")}</button>
            </div>
          </>
        ) : (
          <form onSubmit={(e) => { e.preventDefault(); send(field.current?.value ?? ""); }}>
            <label className="ssh-secret">
              <span>{prompt.prompt}</span>
              <input ref={field} type="password" autoComplete="off" spellCheck={false} autoFocus disabled={sending} />
            </label>
            <p className="dim small">
              {t("Sent to ssh on this computer, which carries it encrypted to the machine. Not stored or logged.", "交给本机的 ssh，由它加密送到那台机器。不保存，也不写入日志。")}
            </p>
            <div className="modal-actions">
              <div className="spacer" />
              <button type="button" onClick={() => send(null)} disabled={sending}>{t("Cancel", "取消")}</button>
              <button type="submit" className="primary" disabled={sending}>{t("Log in", "登录")}</button>
            </div>
          </form>
        )}
      </div>
    </div>
  );
}

/** Add, edit, connect and remove machines. */
export function MachinesDialog({ view, onView, onClose }: {
  view: RemotesView;
  onView: (view: RemotesView) => void;
  onClose: () => void;
}) {
  const t = useText();
  const [editing, setEditing] = useState<RemoteInfo | "new" | null>(view.remotes.length ? null : "new");
  const [error, setError] = useState("");
  // What the last named command printed. Its ssh may ask for a password: the dialog appears as usual.
  const [ran, setRan] = useState<{ machine: string; name: string; pending?: string; result?: RemoteRun } | null>(null);

  const runCommand = async (machine: string, name: string) => {
    setError("");
    setRan({ machine, name, pending: `${machine}/${name}` });
    try {
      setRan({ machine, name, result: await api.runRemote(machine, name) });
    } catch (e: any) {
      setRan(null);
      setError(String(e.message ?? e));
    }
  };

  const apply = async (action: () => Promise<RemotesView>): Promise<boolean> => {
    setError("");
    try {
      onView(await action());
      return true;
    } catch (e: any) {
      setError(String(e.message ?? e));
      return false;
    }
  };

  return (
    <div className="modal-backdrop">
      <div className="modal models-dialog" role="dialog" aria-labelledby="machines-title">
        <div className="modal-head">
          <strong id="machines-title">{t("Machines", "机器")}</strong>
          <span className="dim small">{t("reached with your own ssh and ~/.ssh/config (ProxyJump and keys work as usual)", "通过你自己的 ssh 和 ~/.ssh/config 连接（ProxyJump 和密钥照常可用）")}</span>
          <div className="spacer" />
          <button className="icon-button" onClick={onClose} aria-label={t("Close", "关闭")}><Icon name="x" /></button>
        </div>
        {error && <div className="info tone-error">{error}</div>}
        {!view.askpass_installed && (
          <div className="info tone-error">
            {t("fam-askpass is missing, so ssh cannot ask for a password here. Run setup again (setup.cmd or scripts/setup.sh).", "缺少 fam-askpass，ssh 无法在这里询问密码。请重新运行安装脚本（setup.cmd 或 scripts/setup.sh）。")}
          </div>
        )}
        <div className="models-body">
          {view.remotes.length > 0 && (
            <table className="model-table">
              <thead><tr><th>{t("machine", "机器")}</th><th>{t("ssh host", "ssh 主机")}</th><th>{t("ports", "端口")}</th><th>{t("status", "状态")}</th><th>{t("commands", "命令")}</th><th /></tr></thead>
              <tbody>
                {view.remotes.map((m) => (
                  <tr key={m.name}>
                    <td className="mono">{m.name}</td>
                    <td className="mono">{m.host}</td>
                    <td className="mono small">{m.forwards.join(", ")}</td>
                    <td className={`small ${m.state === "failed" ? "warn-text" : "dim"}`} title={m.detail}>
                      {t(STATE_LABEL[m.state], STATE_LABEL_ZH[m.state])}{m.detail ? ` — ${m.detail}` : ""}
                      {m.state === "connected" && m.skills && (
                        <span className={m.skills.startsWith("skills not") ? "warn-text" : ""}> · {m.skills}</span>
                      )}
                    </td>
                    <td className="row-actions">
                      {Object.keys(m.commands ?? {}).map((name) => (
                        <button key={name} disabled={ran?.pending === `${m.name}/${name}`} title={m.commands[name]}
                          onClick={() => runCommand(m.name, name)}>
                          {name}
                        </button>
                      ))}
                    </td>
                    <td className="row-actions">
                      {m.state === "connected" || m.state === "connecting" ? (
                        <button onClick={() => apply(() => api.disconnectRemote(m.name))}>{t("Disconnect", "断开")}</button>
                      ) : (
                        <button onClick={() => apply(() => api.connectRemote(m.name))}>{t("Connect", "连接")}</button>
                      )}
                      <button onClick={() => setEditing(m)}>{t("Edit", "编辑")}</button>
                      <button className="danger" onClick={async () => await confirmAction({
                        title: t(`Remove ${m.name}?`, `移除 ${m.name}？`), message: t("Its connection settings are deleted; nothing on that machine changes.", "只删除它的连接设置，那台机器上什么都不变。"),
                        confirmLabel: t("Remove", "移除"), danger: true,
                      }) && apply(() => api.deleteRemote(m.name))}>
                        <Icon name="trash" size={14} />
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
          {ran && (
            <div className="info small">
              <strong>{ran.machine} · {ran.name}</strong>
              {ran.pending ? t(" — running…", " — 运行中…") : ran.result?.exit_code ? t(` — exited ${ran.result.exit_code}`, ` — 退出码 ${ran.result.exit_code}`) : t(" — done", " — 完成")}
              {ran.result?.output && <pre className="tool-output">{ran.result.output}</pre>}
            </div>
          )}
          {editing ? (
            <MachineForm hosts={view.ssh_hosts} machine={editing === "new" ? null : editing} onCancel={() => setEditing(null)}
              onSave={async (name, body) => (await apply(() => api.putRemote(name, body))) && setEditing(null)} />
          ) : (
            <button onClick={() => setEditing("new")}><Icon name="plus" size={14} /> {t("Add a machine", "添加机器")}</button>
          )}
        </div>
      </div>
    </div>
  );
}

function MachineForm({ hosts, machine, onSave, onCancel }: {
  hosts: string[];
  machine: RemoteInfo | null;
  onSave: (name: string, body: { host: string; forwards: string[]; ui: string; commands: Record<string, string> }) => void;
  onCancel: () => void;
}) {
  const t = useText();
  const [host, setHost] = useState(machine?.host ?? hosts[0] ?? "");
  const [name, setName] = useState(machine?.name ?? "");
  const [ports, setPorts] = useState(machine?.forwards.join(", ") ?? "8765");
  const [ui, setUi] = useState(machine?.ui ?? "");
  const [commands, setCommands] = useState(
    Object.entries(machine?.commands ?? {}).map(([k, v]) => `${k} = ${v}`).join("\n"));
  useEffect(() => { if (!machine && !name) setName(host); }, [host]); // eslint-disable-line react-hooks/exhaustive-deps

  return (
    <div className="form-grid provider-form">
      <label>{t("ssh host", "ssh 主机")}
        <input list="ssh-hosts" value={host} onChange={(e) => setHost(e.target.value)} placeholder={t("an alias from ~/.ssh/config", "~/.ssh/config 里的别名")} />
        <datalist id="ssh-hosts">{hosts.map((h) => <option key={h} value={h} />)}</datalist>
      </label>
      <label>{t("name", "名称")}<input value={name} onChange={(e) => setName(e.target.value)} disabled={!!machine} /></label>
      <label className="wide" title={t("Each port here reaches the same port on 127.0.0.1 there; write local:remote to use another port here", "这里的每个端口通到那边 127.0.0.1 的同一端口；本机想用别的端口就写 本地:远端")}>
        {t("ports to forward", "要转发的端口")}<input value={ports} onChange={(e) => setPorts(e.target.value)} placeholder="8765, 18080" />
      </label>
      <label className="wide" title={t("Starts Familiar's UI there if needed and prints its address, e.g. a script around `fam ui --browser --no-open --port 8765`", "需要时在那边启动 Familiar 的界面并打印地址，例如包着 `fam ui --browser --no-open --port 8765` 的脚本")}>
        {t("UI command there (optional)", "那边的界面启动命令（可选）")}<input value={ui} onChange={(e) => setUi(e.target.value)} placeholder="/path/to/bin/fam-ui" />
      </label>
      <label className="wide" title={t("One per line: a name, '=', and the command to run there over ssh", "每行一条：名称、'='，然后是通过 ssh 在那边运行的命令")}>
        {t("commands (optional)", "命令（可选）")}
        <textarea rows={3} value={commands} onChange={(e) => setCommands(e.target.value)}
          placeholder={"start = bin/fam-services start\nstop = bin/fam-services stop\nstatus = bin/fam-services status"} />
      </label>
      <div className="dim small wide">
        {t("Each command becomes a button here, run over its own ssh. Handy for starting and stopping what the machine runs (model server, search, its UI) without opening a terminal.",
          "每条命令在这里变成一个按钮，各走一次 ssh。不开终端就能启动、停止那台机器上的服务（模型服务、搜索、它的界面）。")}
      </div>
      <div className="dim small wide">
        {t("With a UI command, choosing the machine opens its Familiar in this window. Without one, the ports are forwarded only — for example a model server there that this computer's models use.",
          "有界面启动命令时，选中这台机器会在此窗口打开它的 Familiar；没有则只转发端口，比如那边的模型服务给本机的模型用。")}
      </div>
      <div className="modal-actions wide">
        <div className="spacer" />
        <button onClick={onCancel}>{t("Cancel", "取消")}</button>
        <button className="primary" disabled={!host.trim() || !name.trim()}
          onClick={() => onSave(name.trim(), { host: host.trim(), ui: ui.trim(),
            forwards: ports.split(/[,\s]+/).map((p) => p.trim()).filter(Boolean),
            commands: Object.fromEntries(commands.split("\n").map((line) => {
              const at = line.indexOf("=");
              return at === -1 ? ["", ""] : [line.slice(0, at).trim(), line.slice(at + 1).trim()];
            }).filter(([k, v]) => k && v)) })}>
          {t("Save", "保存")}
        </button>
      </div>
    </div>
  );
}
