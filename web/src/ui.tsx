import { useCallback, useEffect, useRef, useState } from "react";
import type { FormEvent, ReactNode } from "react";
import { AlertCircle, ChevronLeft, ChevronRight, CircleCheck, Clapperboard, LoaderCircle, X } from "lucide-react";
import { admin, api, phases, prefix, reasons } from "./api";
import type { Account, Params } from "./api";

export function useLoad<T>(path: string | null, initial: T, interval = 0, events = false) {
  const [data, set] = useState(initial);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(!!path);
  const key = useRef(0);
  const reload = useCallback(async () => {
    if (!path) return;
    const current = ++key.current;
    try {
      const next = await api<T>(path);
      if (current === key.current) { set(next); setError(""); }
    } catch (e) {
      if (current === key.current) setError((e as Error).message);
    } finally {
      if (current === key.current) setLoading(false);
    }
  }, [path]);
  useEffect(() => {
    if (path) { setLoading(true); setError(""); void reload(); }
    const timer = path && interval ? setInterval(() => void reload(), interval) : undefined;
    let source: EventSource | undefined;
    if (path && events) {
      source = new EventSource(prefix + "/events");
      source.onmessage = () => void reload();
    }
    return () => { ++key.current; clearInterval(timer); source?.close(); };
  }, [path, interval, events, reload]);
  return { data, error, loading, reload };
}

export function useAction() {
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [working, setWorking] = useState(false);
  async function act(action: () => Promise<unknown>, success = "") {
    setWorking(true); setError(""); setNotice("");
    try { await action(); setNotice(success); return true; }
    catch (e) { setError((e as Error).message); return false; }
    finally { setWorking(false); }
  }
  return { error, notice, working, act, setError };
}

export function Alert({ error, notice }: { error?: string; notice?: string }) {
  if (!error && !notice) return null;
  const Icon = error ? AlertCircle : CircleCheck;
  return <div className={"alert " + (error ? "negative" : "positive")} role={error ? "alert" : "status"}>
    <Icon size={17} /><span>{error || notice}</span>
  </div>;
}

export function Empty({ children }: { children: ReactNode }) {
  return <div className="empty">{children}</div>;
}
export function Busy() {
  return <div className="empty"><LoaderCircle className="spinner" size={23} /><span>读取中</span></div>;
}

export function Brand() {
  return <div className="brand"><div className="brand-icon"><Clapperboard size={23} strokeWidth={1.9} /></div>
    <span>JRM <strong>Share</strong></span></div>;
}

export function Header({ title, subtitle, children }: { title: string; subtitle?: string; children?: ReactNode }) {
  return <header className="heading"><div><h1>{title}</h1>{subtitle && <p>{subtitle}</p>}</div>{children && <div className="actions">{children}</div>}</header>;
}

export function Panel({ title, children, tools }: { title?: string; children: ReactNode; tools?: ReactNode }) {
  return <section className="panel">{(title || tools) && <div className="panel-title"><h2>{title}</h2>{tools}</div>}
    {children}</section>;
}

export function Status({ state }: { state?: string }) {
  const color = ["COMPLETED", "APPROVED", "CLEANED", "online", "ready"].includes(state ?? "") ? "green"
    : ["FAILED", "CANCELED", "EXPIRED", "REJECTED", "failed", "offline"].includes(state ?? "") ? "red"
    : ["AWAITING_REVIEW", "WAITING_GPU", "QUEUED", "PAUSED"].includes(state ?? "") ? "amber"
    : ["PROCESSING", "RUNNING", "UPLOADING", "DOWNLOADING", "SAVING"].includes(state ?? "") ? "blue" : "grey";
  return <span className={"status " + color}><i />{phases[state ?? ""] ?? state ?? "—"}</span>;
}

export function ErrorText({ value }: { value?: string }) {
  return value ? <small className="error-text">{reasons[value] ?? value}</small> : null;
}

export function Field({ label, children }: { label: string; children: ReactNode }) {
  return <label className="field"><span>{label}</span>{children}</label>;
}

export function Paging({ offset, size, more, set }: { offset: number; size: number; more: boolean; set: (n: number) => void }) {
  return <div className="paging"><button type="button" aria-label="上一页" disabled={!offset} onClick={() => set(offset - size)}><ChevronLeft size={17}/></button>
    <span>第 {Math.floor(offset / size) + 1} 页</span><button type="button" aria-label="下一页" disabled={!more} onClick={() => set(offset + size)}><ChevronRight size={17}/></button></div>;
}

export function Modal({ title, close, children }: { title: string; close: () => void; children: ReactNode }) {
  const dialog = useRef<HTMLDialogElement>(null);
  useEffect(() => { dialog.current?.showModal(); }, []);
  return <dialog ref={dialog} onCancel={e => { e.preventDefault(); close(); }}>
    <div className="panel-title"><h2>{title}</h2><button className="icon-button" aria-label="关闭" onClick={close}><X size={20}/></button></div>
    <div className="modal-body">{children}</div>
  </dialog>;
}

export function Login({ done, setup }: { done: (account: Account) => void; setup: boolean }) {
  const a = useAction();
  function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const values = new FormData(e.currentTarget);
    void a.act(async () => {
      const password = values.get("password");
      if (setup && password !== values.get("confirm")) throw new Error("两次输入的密码不一致");
      done(await api<Account>(setup ? "/setup" : "/login", "POST", {
        username: values.get("username"), password, ...(setup && admin ? {code: values.get("code")} : {}),
      }));
    });
  }
  return <div className="login-shell"><main className="login"><Brand />
    <h1>{setup ? (admin ? "创建管理员账户" : "创建本地账户") : (admin ? "登录管理后台" : "登录本地工作台")}</h1>
    {setup && <p>{admin && "在容器日志中找到「JRM 初始化码」。"}密码至少 12 个字符。</p>}
    <Alert error={a.error} />
    <form onSubmit={submit} className="stack">
      <Field label="账户"><input name="username" autoComplete="username" maxLength={80} required autoFocus /></Field>
      <Field label="密码"><input name="password" type="password" autoComplete={setup ? "new-password" : "current-password"} minLength={setup ? 12 : undefined} maxLength={128} required /></Field>
      {setup && <Field label="确认密码"><input name="confirm" type="password" autoComplete="new-password" required /></Field>}
      {setup && admin && <Field label="初始化码"><input name="code" type="password" autoComplete="off" maxLength={128} required /></Field>}
      <button className="primary" disabled={a.working}>{setup ? "创建并登录" : "登录"}</button>
    </form>
  </main></div>;
}

export function PasswordForm({ done }: { done: () => void }) {
  const a = useAction();
  return <form className="stack narrow" onSubmit={e => {
    e.preventDefault();
    const values = Object.fromEntries(new FormData(e.currentTarget));
    void a.act(async () => { await api("/password", "POST", values); done(); });
  }}>
    <Alert error={a.error} />
    <Field label="当前密码"><input name="current" type="password" autoComplete="current-password" required /></Field>
    <Field label="新密码"><input name="new" type="password" autoComplete="new-password" minLength={12} required /></Field>
    <button disabled={a.working}>修改密码</button>
  </form>;
}

export type Parameter = { type: string; label: string; group: string; default: string | number | boolean | null;
  options?: (string | number)[]; min?: number; max?: number; step?: number; description?: string;
  hint?: string | number | boolean; when?: Record<string, string[]> };
export type Profile = { version: string; jasna: string; parameters: Record<string, Parameter>; defaults: Params };

function modelMatches(field: Parameter, effective: Params) {
  return Object.entries(field.when ?? {}).every(([key, choices]) => choices.includes(String(effective[key])));
}

export function applicableOverrides(profile: Profile, batch: Params, overrides: Params) {
  const defaults = Object.fromEntries(Object.entries(profile.parameters).map(([key, field]) => [key, field.default]));
  const effective = { ...defaults, ...profile.defaults, ...batch, ...overrides };
  return Object.fromEntries(Object.entries(overrides).filter(([key]) =>
    profile.parameters[key] && modelMatches(profile.parameters[key], effective)));
}

export function Parameters({ profile, values, set, inherited = {} }: {
  profile: Profile; values: Params; set: (p: Params) => void; inherited?: Params;
}) {
  const defaults = Object.fromEntries(Object.entries(profile.parameters).map(([key, field]) => [key, field.default]));
  const base = { ...defaults, ...profile.defaults, ...inherited };
  const effective = { ...base, ...values };
  const groups = new Map<string, [string, Parameter][]>();
  const order = ["修复", "LTX", "检测", "二次修复", "整片放大", "资源", "输出"];
  for (const group of order) groups.set(group, []);
  const selectors = ["restoration-model-name", "detection-model", "secondary-restoration", "upscale", "codec"];
  const fields = Object.entries(profile.parameters).sort(([a], [b]) =>
    Number(selectors.includes(b)) - Number(selectors.includes(a)));
  for (const [key, field] of fields) {
    if (!modelMatches(field, effective)) continue;
    if (!groups.has(field.group)) groups.set(field.group, []);
    groups.get(field.group)!.push([key, field]);
  }
  return <div className="parameter-groups">{Array.from(groups, ([group, fields]) => fields.length > 0 && <fieldset key={group}>
    <legend>{group}</legend><div className="form-grid">{fields.map(([key, f]) => {
      const value = values[key] ?? "";
      const placeholder = base[key] ?? f.hint;
      const label = typeof placeholder === "boolean" ? (placeholder ? "启用" : "关闭") : placeholder;
      const change = (text: string) => {
        const next = { ...values };
        if (text === "") delete next[key];
        else if (f.type === "boolean") next[key] = text === "true";
        else if (f.type === "text" || (f.type === "enum" && typeof f.options?.[0] === "string")) next[key] = text;
        else next[key] = Number(text);
        const selected = { ...base, ...next };
        for (const [name, field] of Object.entries(profile.parameters)) {
          if (!modelMatches(field, selected)) delete next[name];
        }
        set(next);
      };
      return <Field key={key} label={f.label}>
        {["enum", "boolean"].includes(f.type) ? <select value={String(value)} onChange={e => change(e.target.value)}>
          <option value="">默认{label != null ? " · " + label : ""}</option>
          {f.type === "boolean" ? <><option value="true">启用</option><option value="false">关闭</option></>
            : f.options?.map(item => <option key={item} value={item}>{item}</option>)}
        </select> : f.type === "text" ? <input value={String(value)} maxLength={2048} onChange={e => change(e.target.value)}/>
        : <input type="number" min={f.min} max={key === "cq" && effective.codec !== "av1" ? 51 : f.max}
          step={f.step ?? (f.type === "integer" ? 1 : "any")}
          placeholder={label != null ? String(label) : "默认"} value={String(value)} onChange={e => change(e.target.value)} />}
        {f.description && <small>{f.description}</small>}
      </Field>;
    })}</div></fieldset>)}</div>;
}

type LogEntry = { stream: string; text: string; replace: boolean };
type LogPage = {
  execution_id: string | null; cursor: number; entries: LogEntry[]; available: boolean;
  returncode?: number; signal?: number;
};

export function ExecutionLog({ path }: { path: string }) {
  const [expanded, setExpanded] = useState(false);
  const [follow, setFollow] = useState(true);
  const [large, setLarge] = useState(false);
  const [entries, setEntries] = useState<LogEntry[]>([]);
  const [result, setResult] = useState<LogPage>();
  const [error, setError] = useState("");
  const terminal = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!expanded) return;
    let canceled = false, timer: ReturnType<typeof setTimeout>;
    let cursor = 0, execution: string | null = null;
    setEntries([]);
    setResult(undefined);
    async function next() {
      try {
        const response = await api<LogPage>(path + (path.includes("?") ? "&" : "?") + "cursor=" + cursor);
        if (canceled) return;
        setError("");
        if (response.execution_id !== execution && cursor) {
          execution = response.execution_id;
          cursor = 0;
          setEntries([]);
          timer = setTimeout(next, 50);
          return;
        }
        const received = response.cursor > cursor;
        cursor = response.cursor;
        execution = response.execution_id;
        setResult(response);
        setEntries(previous => {
          const updated = previous.slice();
          for (const line of response.entries) {
            const last = updated.at(-1);
            if (line.replace && last?.replace && last.stream === line.stream) updated[updated.length - 1] = line;
            else updated.push(line);
          }
          return updated.slice(-2000);
        });
        timer = setTimeout(next, received && response.entries.length >= 20 ? 80 : 1800);
      } catch (e) {
        if (canceled) return;
        setError((e as Error).message);
        timer = setTimeout(next, 4000);
      }
    }
    void next();
    return () => { canceled = true; clearTimeout(timer); };
  }, [expanded, path]);

  useEffect(() => {
    if (follow && terminal.current) terminal.current.scrollTop = terminal.current.scrollHeight;
  }, [entries, follow]);

  return <details open={expanded} onToggle={e => setExpanded(e.currentTarget.open)}>
    <summary>Jasna 实时输出</summary>
    {expanded && <>
      <Alert error={error}/>
      <div className="actions">
        <button onClick={() => setFollow(!follow)}>{follow ? "暂停自动滚动" : "跟随最新输出"}</button>
        <button onClick={() => setLarge(!large)}>{large ? "缩小" : "展开日志区域"}</button>
        <button disabled={!entries.length} onClick={() => {
          const text = entries.map(line => `[${line.stream}] ${line.text}`).join("\n");
          void navigator.clipboard?.writeText(text).catch(() => setError("复制失败，可直接选中文本复制"));
          if (!navigator.clipboard) setError("当前浏览器不可访问剪贴板，可直接选中文本复制");
        }}>复制可见日志</button>
        <button disabled={!entries.length} onClick={() => void (async () => {
          try {
            let cursor = 0;
            const text: string[] = [];
            for (;;) {
              const page = await api<LogPage>(path + (path.includes("?") ? "&" : "?") + "cursor=" + cursor);
              for (const line of page.entries) text.push(`[${line.stream}] ${line.text}`);
              if (page.cursor <= cursor) break;
              cursor = page.cursor;
            }
            const url = URL.createObjectURL(new Blob([text.join("\n")], {type: "text/plain;charset=utf-8"}));
            Object.assign(document.createElement("a"), {href: url, download: "jasna-output.txt"}).click();
            setTimeout(() => URL.revokeObjectURL(url), 1000);
          } catch (e) { setError((e as Error).message); }
        })()}>下载日志</button>
        {result?.returncode != null && <span>退出码 {result.returncode}{result.signal ? ` · 信号 ${result.signal}` : ""}</span>}
      </div>
      <div ref={terminal} className={"execution-terminal" + (large ? " large" : "")} tabIndex={0} aria-label="Jasna 执行输出">
        {!entries.length && <span>等待执行输出</span>}
        {entries.map((line, index) => <div key={index} className={line.stream === "stderr" ? "stderr" : undefined}>
          <span>{line.stream}</span> {line.text}
        </div>)}
      </div>
    </>}
  </details>;
}
