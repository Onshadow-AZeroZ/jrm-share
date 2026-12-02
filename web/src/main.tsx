import { useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import { Activity, AudioLines, ChartNoAxesCombined, ClipboardCheck, Film, HardDrive, ListTodo, LogOut, Server,
  Settings2, Shield, Users } from "lucide-react";
import { admin, api } from "./api";
import type { Account, Row } from "./api";
import { Alert, Brand, Busy, Login } from "./ui";
import { Files, Tasks, Reviews, Connections, ClientSettings } from "./client";
import { Overview, AdminJobs, UsersPage, Environment, Storage, Usage, AdminSettings } from "./admin";
import "./style.css";

const localPages = [
  ["files", "文件", Film], ["tasks", "任务", ListTodo], ["review", "验收", ClipboardCheck],
  ["servers", "服务器", Server], ["settings", "设置", Settings2],
] as const;

const adminPages = [
  ["overview", "总览", Activity], ["jobs", "任务管理", ListTodo], ["users", "用户管理", Users],
  ["environment", "Jasna 环境", AudioLines], ["storage", "存储管理", HardDrive], ["usage", "使用统计", ChartNoAxesCombined],
  ["settings", "系统设置", Settings2],
] as const;

function App() {
  const pages = admin ? adminPages : localPages;
  const [page, setPage] = useState(() => {
    const hash = location.hash.slice(1);
    return pages.some(([key]) => key === hash) ? hash : pages[0][0];
  });
  const [account, setAccount] = useState<Account | null | undefined>(undefined);
  const [setup, setSetup] = useState(false);
  const [startupError, setStartupError] = useState("");
  const [copied, setCopied] = useState<Row | null>(null);
  const signOut = () => setAccount(null);
  useEffect(() => {
    api<Account>("/session").then(setAccount).catch(async () => {
      try {
        setSetup((await api<{ required: boolean }>("/setup")).required);
      } catch (error) {
        setStartupError(String(error));
      }
      setAccount(null);
    });
    window.addEventListener("jrm-logout", signOut);
    return () => window.removeEventListener("jrm-logout", signOut);
  }, []);
  useEffect(() => {
    const change = () => {
      const hash = location.hash.slice(1);
      if (pages.some(([key]) => key === hash)) setPage(hash);
    };
    window.addEventListener("hashchange", change);
    return () => window.removeEventListener("hashchange", change);
  }, [pages]);
  function go(key: string) { setPage(key); location.hash = key; }
  if (account === undefined) return <Busy />;
  if (!account) return startupError ? <div className="login-shell"><main className="login">
    <Alert error={startupError} /><button onClick={() => location.reload()}>重试</button>
  </main></div> : <Login setup={setup} done={value => { setSetup(false); setAccount(value); }} />;
  let content;
  if (admin) {
    const map = { overview: <Overview />, jobs: <AdminJobs />, users: <UsersPage />, environment: <Environment />,
      storage: <Storage />, usage: <Usage />, settings: <AdminSettings signedOut={signOut} /> };
    content = map[page as keyof typeof map];
  } else {
    const map = { files: <Files copied={copied} go={go} />,
      tasks: <Tasks copy={job => { setCopied(job); go("files"); }} />,
      review: <Reviews />, servers: <Connections />, settings: <ClientSettings signedOut={signOut} /> };
    content = map[page as keyof typeof map];
  }
  return <div className="app">
    <aside className="sidebar"><Brand /><p className="workspace-label">{admin ? "服务端管理" : "本地工作台"}</p>
      <nav>{pages.map(([key, label, Icon]) => <a key={key} href={"#" + key} onClick={() => go(key)}
        aria-current={page === key ? "page" : undefined}><Icon size={19} strokeWidth={1.8} />{label}</a>)}</nav>
      <div className="account"><div className="avatar">{account.username.slice(0, 1).toUpperCase()}</div>
        <div><strong>{account.username}</strong><small>{admin ? "管理员" : "本地账户"}</small></div>
        <button className="icon-button" aria-label="退出登录" onClick={() => { void api("/logout", "POST").then(signOut).catch(() => undefined); }}><LogOut size={17} /></button></div>
    </aside>
    <div className="workspace"><div className="top"><span><Shield size={15} />{admin ? "管理后台" : "客户端"}</span>
      <span>{pages.find(([key]) => key === page)?.[1]}</span></div>
      <main key={page} className="main">{content}</main>
    </div>
  </div>;
}

createRoot(document.getElementById("root")!).render(<App />);
