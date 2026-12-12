import { useState } from "react";
import { Activity, Cpu, Download, HardDrive, Pause, Play, Plus, RefreshCw, Server, ShieldAlert, Thermometer, Users, Zap } from "lucide-react";
import { api, bytes, date, duration, phases, query } from "./api";
import type { Row } from "./api";
import { Alert, Busy, Empty, ErrorText, ExecutionLog, Field, Header, Modal, Paging, Panel, PasswordForm, Status,
  useAction, useLoad } from "./ui";

const PAGE = 50;

function Metric({ title, value, description, icon: Icon }: { title: string; value: string | number; description?: string; icon: typeof Cpu }) {
  return <div className="metric"><span className="metric-icon"><Icon size={19} /></span><span>{title}</span><strong>{value}</strong>{description && <small>{description}</small>}</div>;
}

export function Overview() {
  const data = useLoad<Row | null>("/overview", null, 5000);
  const network = useLoad<Row | null>("/network", null, 5000);
  const a = useAction();
  const d = data.data;
  const gpu = d?.worker?.gpu;
  const pause = () => void a.act(async () => {
    const config = await api("/settings");
    await api("/settings", "PUT", { ...config, paused: !config.paused });
    await data.reload();
  }, d?.settings.paused ? "队列已恢复" : "队列已暂停");
  return <>
    <Header title="总览" subtitle="查看 GPU、工作区和当前的任务调度。">
      <button onClick={() => void data.reload()}><RefreshCw size={16}/>刷新</button>
      {d && <button disabled={a.working} onClick={pause}>{d.settings.paused ? <Play size={16} /> : <Pause size={16} />}
        {d.settings.paused ? "恢复队列" : "暂停队列"}</button>}
    </Header>
    <Alert error={data.error || a.error} notice={a.notice} />
    {d?.settings.maintenance && <Alert error={d.settings.message || "系统处于维护模式"} />}
    {!d ? data.loading ? <Busy /> : <Panel><Empty>暂时无法读取服务器状态。</Empty></Panel> : <>
      <div className="metrics">
        <Metric icon={Cpu} title="GPU" value={gpu?.["utilization.gpu"] != null ? `${gpu["utilization.gpu"]}%` : "—"} description={gpu?.name ?? "未检测到可用设备"}/>
        <Metric icon={HardDrive} title="工作区可用空间" value={bytes(d.storage.free)} description={"已预约 " + bytes(d.storage.reserved)}/>
        <Metric icon={Users} title="近期活跃用户" value={d.recent} description="过去 5 分钟"/>
        <Metric icon={Server} title="Worker" value={d.worker.online ? "在线" : "离线"} description={d.worker.profile ? "Jasna " + d.worker.profile.jasna : "Jasna 能力未就绪"}/>
      </div>
      <div className="split">
        <Panel title="当前 GPU 任务">{d.active ? <div className="card-content stack">
          <strong>{d.active.name}</strong><Status state={d.active.state}/><ErrorText value={d.active.error}/>
          {d.active.progress && <><progress max={100} value={d.active.progress.percent} aria-label="GPU 进度"/>
            <small>{d.active.progress.frames} / {d.active.progress.total} 帧 · 剩余 {duration(d.active.progress.eta)}</small></>}
        </div> : <Empty>GPU 当前没有执行任务。</Empty>}</Panel>
        <Panel title="硬件与网络">
          <div className="card-content"><dl className="metadata">
            <div><dt>显存</dt><dd>{gpu ? `${gpu["memory.used"]} / ${gpu["memory.total"]} MiB` : "—"}</dd></div>
            <div><dt><Thermometer size={13}/> 温度</dt><dd>{gpu?.["temperature.gpu"] ? gpu["temperature.gpu"] + " °C" : "—"}</dd></div>
            <div><dt><Zap size={13}/> 功耗</dt><dd>{gpu?.["power.draw"] ? gpu["power.draw"] + " W" : "—"}</dd></div>
            <div><dt>处理器</dt><dd>{d.system?.cpu == null ? "—" : d.system.cpu + "%"}</dd></div>
            <div><dt>内存</dt><dd>{d.system ? bytes(d.system.used) + " / " + bytes(d.system.memory) : "—"}</dd></div>
            <div><dt>API 接收 / 发出</dt><dd>{d.system ? bytes(d.system.down) + "/s / " + bytes(d.system.up) + "/s" : "—"}</dd></div>
          </dl></div>
        </Panel>
      </div>
      <Panel title="传输监控"><div className="card-content stack">
        <Alert error={network.error}/>
        <p>容器默认拥塞控制 {network.data?.namespace_congestion ?? "未知"} · 活跃上传及测速连接 {network.data?.active.length ?? 0} · 活跃成果下载 {network.data?.downloads.reduce((total: number, job: Row) => total + job.download_active, 0) ?? 0}</p>
        {network.data?.recent.slice(0, 32).map((r: Row) => <small key={r.user + r.direction + r.job}>
          {network.data?.limits.find((u: Row) => u.id === r.user)?.name ?? r.user.slice(0, 8)} · {r.job.slice(0, 8)} · {r.direction} · {bytes(r.bytes_per_second)}/s
          {r.sync_count ? " · 同步 " + r.sync_count + " 次 / " + r.sync_seconds.toFixed(3) + " 秒" : ""}</small>)}
      </div></Panel>
      <Panel title="流水线"><div className="card-content stack">
        <p>调度 {d.settings.pipeline_mode} · Worker {d.worker.mode ?? "docker"} · 已用 {bytes(d.storage.used)} · 已预约 {bytes(d.storage.reserved)} · 磁盘保留 {bytes(d.settings.minimum_free)}</p>
        <div className="table-wrap"><table><thead><tr><th>阶段</th><th>用户</th><th>视频</th><th>进度</th><th>预计剩余</th></tr></thead>
          <tbody>{d.pipeline?.map((job: Row) => {
            const speed = d.transfers?.find((t: Row) => t.job === job.id && t.direction === "up")?.bytes_per_second;
            const upload = ["UPLOADING", "UPLOAD_AUTHORIZED"].includes(job.state);
            return <tr key={job.id}><td><Status state={job.download_active ? "DOWNLOADING" : job.state}/></td><td>{job.username}</td><td>{job.name}</td>
              <td>{upload ? bytes(job.offset_bytes) + " / " + bytes(job.size) + (speed ? " · " + bytes(speed) + "/s" : "") :
                job.progress?.phase ? job.progress.phase + " " + (job.progress.percent ?? "—") + "%" : "—"}</td>
              <td>{duration(upload && speed ? (job.size - job.offset_bytes)/speed : job.progress?.gpu_eta)}</td></tr>;
          })}</tbody></table></div>
        <p>今日 GPU 状态 {d.gpu_time?.map((row: Row) => `${({executing:"执行", waiting_upload:"等上传", waiting_scheduler:"等调度", disk_low:"磁盘不足", worker_offline:"Worker 离线", idle:"空闲"} as Record<string,string>)[row.reason]} ${duration(row.seconds)}`).join(" · ") || "采集中"}</p>
      </div></Panel>
      <Panel title="任务状态"><div className="card-content actions">{d.states.length ? d.states.map((x: any) =>
        <span key={x.state}><Status state={x.state}/> <strong>{x.total}</strong></span>) : <Empty>尚无任务。</Empty>}</div></Panel>
    </>}
  </>;
}

export function AdminJobs() {
  const [uid, setUID] = useState("");
  const [state, setState] = useState("");
  const [offset, setOffset] = useState(0);
  const [detail, setDetail] = useState<Row | null>(null);
  const users = useLoad<Row[]>("/users", []);
  const jobs = useLoad<Row[]>(query("/jobs", { uid, state, offset, limit: PAGE }), [], 5000);
  const attempts = useLoad<Row[]>(detail ? `/jobs/${detail.id}/attempts` : null, [], 5000);
  const a = useAction();
  return <>
    <Header title="任务管理" subtitle="按账户或阶段筛选任务，调整顺序或取消处理。">
      <button onClick={() => void jobs.reload()}><RefreshCw size={16}/>刷新</button>
    </Header>
    <Alert error={jobs.error || users.error || a.error} notice={a.notice} />
    <Panel title="服务器任务">
      <div className="toolbar">
        <select aria-label="账户" value={uid} onChange={e => { setUID(e.target.value); setOffset(0); }}>
          <option value="">全部账户</option>{users.data.map(u => <option key={u.id} value={u.id}>{u.name}</option>)}</select>
        <select aria-label="状态" value={state} onChange={e => { setState(e.target.value); setOffset(0); }}>
          <option value="">全部阶段</option>{["WAITING_RESOURCES","UPLOAD_AUTHORIZED","UPLOADING","VERIFYING_INPUT","QUEUED","RUNNING",
            "VERIFYING_OUTPUT","RESULT_READY","CLEANED","FAILED","CANCELED","EXPIRED"].map(k => <option key={k} value={k}>{phases[k]}</option>)}</select>
      </div>
      {jobs.loading ? <Busy /> : !jobs.data.length ? <Empty>没有符合条件的任务。</Empty> : <div className="table-wrap"><table>
        <thead><tr><th>视频</th><th>用户</th><th>阶段</th><th>预约空间</th><th>提交时间</th><th>优先级</th></tr></thead>
        <tbody>{jobs.data.map(j => <tr key={j.id}><td><button className="filename" onClick={() => setDetail(j)}>{j.name}</button></td>
          <td>{j.owner}</td><td><Status state={j.state}/><ErrorText value={j.error}/></td><td>{bytes(j.reserved)}</td>
          <td>{date(j.created)}</td><td>{j.priority}</td></tr>)}</tbody>
      </table></div>}
      <div className="panel-footer"><Paging offset={offset} size={PAGE} more={jobs.data.length === PAGE} set={setOffset}/></div>
    </Panel>
    {detail && <Modal title={detail.name} close={() => setDetail(null)}><div className="stack">
      <Alert error={a.error || attempts.error} notice={a.notice}/>
      <div className="record"><span>{detail.owner} · {date(detail.created)}</span><Status state={detail.state}/></div>
      <ErrorText value={detail.error}/>
      <form className="actions" onSubmit={e => {
        e.preventDefault();
        const value = Number(new FormData(e.currentTarget).get("priority"));
        void a.act(async () => { await api(`/jobs/${detail.id}/priority`, "PUT", {priority: value}); await jobs.reload(); }, "已调整优先级");
      }}>
        <Field label="优先级"><input type="number" name="priority" min={-100} max={100} defaultValue={detail.priority} required/></Field>
        <button disabled={a.working}>保存优先级</button>
        {!["RESULT_READY","CLEANED","FAILED","CANCELED","EXPIRED"].includes(detail.state) &&
          <button type="button" className="danger" onClick={() => { if (confirm("取消此任务？")) void a.act(async () => {
            await api(`/jobs/${detail.id}/cancel`, "POST"); setDetail(null); await jobs.reload();
          }, "已提交取消请求"); }}>取消任务</button>}
      </form>
      <h3>GPU 执行尝试</h3>
      {attempts.data.length ? attempts.data.map(r => <details key={r.id}>
        <summary>{date(r.started)} · {r.details?.mode ?? "docker"} · {phases[r.outcome] ?? r.outcome ?? "处理中"}</summary>
        <p>{r.details?.account} · Jasna {r.details?.jasna ?? "—"} · {r.details?.gpu ?? "—"} · {duration(r.elapsed)} · 退出码 {r.details?.returncode ?? "—"}</p>
        {r.details?.argv && <pre>{JSON.stringify(r.details.argv, null, 2)}</pre>}
        <ExecutionLog path={query(`/jobs/${detail.id}/execution-log`, {execution: r.id})}/>
      </details>) : <Empty>尚无执行记录。</Empty>}
      <details><summary>参数快照</summary><pre>{JSON.stringify(detail.params,null,2)}</pre></details>
    </div></Modal>}
  </>;
}

const quotaLabels: Record<string, string> = {
  daily_gpu: "每日 GPU 秒数", total_gpu: "累计 GPU 秒数", daily_jobs: "每日视频数量", total_jobs: "累计视频数量",
  queue: "最大排队任务", input_bytes: "单视频大小（字节）", storage_bytes: "预约空间（字节）",
  upload_bytes: "累计上传（字节）", download_bytes: "累计下载（字节）",
  upload_rate: "上传速度（字节/秒）", download_rate: "下载速度（字节/秒）",
};
function localDate(seconds: number | null | undefined) {
  if (!seconds) return "";
  const d = new Date(seconds * 1000);
  return new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0,16);
}
function UserForm({ row, done }: { row?: Row; done: () => Promise<void> }) {
  const catalog = useLoad<Record<string, {label: string; options: string[]}>>("/model-options", {});
  const [limits, setLimits] = useState<Record<string, string[] | null>>(row?.quotas ?? {});
  const a = useAction();
  return <form className="stack" onSubmit={e => {
    e.preventDefault();
    const f = new FormData(e.currentTarget);
    const expectDate = String(f.get("expires") ?? "");
    const quotas: Record<string, unknown> = Object.fromEntries(Object.keys(quotaLabels).map(k => [k, f.get(k) ? Number(f.get(k)) : null]));
    quotas.features = f.get("features_enforce") ? String(f.get("features") ?? "").split(",").map(s => s.trim()).filter(Boolean) : null;
    for (const key of Object.keys(catalog.data)) quotas[key] = limits[key] ?? null;
    void a.act(async () => {
      await api(row ? "/users/" + row.id : "/users", row ? "PUT" : "POST", { name: f.get("name"), note: f.get("note"),
        expires: expectDate ? new Date(expectDate).getTime()/1000 : null, priority: Number(f.get("priority")),
        enabled: !!f.get("enabled"), paused: !!f.get("paused"), quotas });
      await done();
    });
  }}>
    <Alert error={a.error}/>
    <div className="form-grid">
      <Field label="用户名"><input name="name" required maxLength={80} defaultValue={row?.name}/></Field>
      <Field label="有效期"><input type="datetime-local" name="expires" defaultValue={localDate(row?.expires)}/></Field>
      <Field label="调度优先级"><select name="priority" defaultValue={row?.priority ?? 0}><option value={-1}>低</option><option value={0}>普通</option><option value={1}>高</option></select></Field>
      <div className="actions"><label className="check"><input type="checkbox" name="enabled" defaultChecked={row?.enabled ?? true}/>启用用户</label>
        <label className="check"><input type="checkbox" name="paused" defaultChecked={row?.paused ?? false}/>暂停后续任务</label></div>
    </div>
    <Field label="说明"><textarea name="note" rows={2} maxLength={1000} defaultValue={row?.note}/></Field>
    <details><summary>资源配额和处理权限</summary><div className="form-grid">
      {Object.entries(quotaLabels).map(([k, label]) => <Field key={k} label={label}><input type="number" name={k} min={k.endsWith("_rate") ? 1024 : 1}
        placeholder="不限" defaultValue={row?.quotas?.[k] ?? ""}/></Field>)}
      <div>
        <Field label="允许的功能"><input name="features" defaultValue={row?.quotas?.features?.join(", ")} placeholder="restoration"/></Field>
        <label className="check"><input type="checkbox" name="features_enforce" defaultChecked={row?.quotas?.features != null}/>启用功能允许列表</label>
      </div>
    </div></details>
    <h3>模型权限</h3>
    <Alert error={catalog.error}/>
    {catalog.loading ? <Busy /> : Object.entries(catalog.data).map(([key, group]) => {
      const selected = limits[key];
      return <fieldset key={key}><legend>{group.label}</legend>
        <label className="check"><input type="checkbox" checked={selected == null}
          onChange={e => setLimits({...limits, [key]: e.target.checked ? null : group.options})}/>允许全部（含新增）</label>
        <div className="form-grid">{group.options.map(model => <label key={model} className="check">
          <input type="checkbox" checked={selected == null || selected.includes(model)} onChange={e => {
            const allowed = new Set(selected ?? group.options);
            if (e.target.checked) allowed.add(model); else allowed.delete(model);
            setLimits({...limits, [key]: [...allowed]});
          }}/>{model}</label>)}</div>
      </fieldset>;
    })}
    <button className="primary" disabled={a.working || catalog.loading || !!catalog.error}>保存用户</button>
  </form>;
}

function TokenPanel({ user }: { user: Row }) {
  const a = useAction();
  const data = useLoad<Row[]>(`/users/${user.id}/tokens`, []);
  const [token, setToken] = useState("");
  return <div className="stack">
    <Alert error={a.error || data.error} notice={a.notice}/>
    <form className="toolbar compact" onSubmit={e => {
      e.preventDefault();
      const form = e.currentTarget;
      const f = new FormData(form);
      const expires = f.get("expires");
      void a.act(async () => {
        const response = await api(`/users/${user.id}/tokens`, "POST",
          {name: f.get("name"), expires: expires ? new Date(String(expires)).getTime()/1000 : null});
        setToken(response.token); form.reset(); await data.reload();
      }, "令牌已创建");
    }}>
      <Field label="令牌名称"><input name="name" required maxLength={80}/></Field>
      <Field label="有效期（可选）"><input name="expires" type="datetime-local"/></Field>
      <button className="primary" disabled={a.working}><Plus size={16}/>签发令牌</button>
    </form>
    {token && <div className="secret"><label className="field"><span>访问令牌仅在此处显示一次</span><input readOnly value={token} onFocus={e => e.currentTarget.select()}/></label>
      <button onClick={() => void a.act(() => navigator.clipboard.writeText(token), "已复制令牌")}>复制</button></div>}
    {data.data.length ? data.data.map(t => <div key={t.id} className="record"><span><strong>{t.name}</strong>
      <small>签发 {date(t.created)} · 最近使用 {date(t.last_seen)} · 到期 {date(t.expires)}</small></span>
      {t.revoked ? <Status state="已吊销"/> : <button disabled={a.working} onClick={() => { if (confirm("吊销此令牌？"))
        void a.act(async () => { await api(`/users/${user.id}/tokens/${t.id}`, "DELETE"); setToken(""); await data.reload(); }, "令牌已吊销"); }}>吊销</button>}
    </div>) : <Empty>还未签发访问令牌。</Empty>}
    {data.data.some(t => !t.revoked) && <button className="danger" disabled={a.working} onClick={() => {
      if (confirm("吊销此账户的所有令牌？")) void a.act(async () => {
        await api(`/users/${user.id}/tokens`, "DELETE"); setToken(""); await data.reload();
      }, "所有令牌已吊销");
    }}>吊销全部令牌</button>}
  </div>;
}

export function UsersPage() {
  const [offset, setOffset] = useState(0);
  const [edit, setEdit] = useState<Row | true | null>(null);
  const [token, setToken] = useState<Row | null>(null);
  const [statsUser, setStatsUser] = useState<Row | null>(null);
  const data = useLoad<Row[]>(query("/users", { offset, limit: PAGE }), []);
  const userStats = useLoad<any>(statsUser ? query("/usage", { uid: statsUser.id }) : null, null);
  const userJobs = useLoad<Row[]>(statsUser ? query("/jobs", { uid: statsUser.id, limit: 30 }) : null, []);
  const a = useAction();
  return <>
    <Header title="用户管理" subtitle="创建受邀账户，设置权限并签发独立的访问令牌。">
      <button className="primary" onClick={() => setEdit(true)}><Plus size={16}/>创建用户</button></Header>
    <Alert error={data.error || a.error} notice={a.notice}/>
    <Panel title="账户">
      {data.loading ? <Busy /> : !data.data.length ? <Empty>尚无受邀用户。</Empty> : <div className="table-wrap"><table>
        <thead><tr><th>账户</th><th>状态</th><th>有效期</th><th>最近访问</th><th>操作</th></tr></thead>
        <tbody>{data.data.map(u => <tr key={u.id}><td><strong>{u.name}</strong><small>{u.note}</small></td>
          <td><Status state={!u.enabled ? "已停用" : u.paused ? "PAUSED" : "已启用"}/></td><td>{date(u.expires)}</td><td>{date(u.last_seen)}</td>
          <td className="actions"><button onClick={() => setEdit(u)}>编辑</button><button onClick={() => setToken(u)}>访问令牌</button>
            <button onClick={() => setStatsUser(u)}>任务与用量</button>{!u.name.startsWith("deleted-") &&
              <button className="danger" onClick={() => { if (confirm("删除账户并吊销其全部令牌？历史用量将以匿名记录保留。"))
                void a.act(async () => { await api("/users/" + u.id,"DELETE"); await data.reload(); }, "已删除账户"); }}>删除</button>}</td></tr>)}</tbody>
      </table></div>}
      <div className="panel-footer"><Paging offset={offset} size={PAGE} more={data.data.length === PAGE} set={setOffset}/></div>
    </Panel>
    {edit && <Modal title={edit === true ? "创建用户" : "编辑用户"} close={() => setEdit(null)}>
      <UserForm row={edit === true ? undefined : edit} done={async () => { setEdit(null); await data.reload(); }}/>
    </Modal>}
    {token && <Modal title={token.name + " 的访问令牌"} close={() => setToken(null)}><TokenPanel user={token}/></Modal>}
    {statsUser && <Modal title={statsUser.name + " 的任务与用量"} close={() => setStatsUser(null)}><div className="stack">
      <Alert error={userStats.error || userJobs.error}/>{userStats.data && <UsageMetrics data={userStats.data.total}/>}
      {userJobs.data.length ? userJobs.data.map(j => <div className="record" key={j.id}><span>{j.name} · {date(j.created)}</span><Status state={j.state}/></div>) : <Empty>暂无任务记录。</Empty>}
    </div></Modal>}
  </>;
}

const checkNames: Record<string, string> = {
  binary: "Jasna 可执行文件", starts: "Jasna 启动", activation: "激活状态", ffmpeg: "FFmpeg",
  ffprobe: "FFprobe", gpu: "GPU 设备", cuda_driver_version: "驱动支持的 CUDA 版本",
  nvenc_listed: "FFmpeg 列出 NVENC 编码器", nvenc_sample: "NVENC 示例编码", workspace: "工作区写入", model: "模型权重",
};
export function Environment() {
  const data = useLoad<Row | null>("/overview", null, 5000);
  const network = useLoad<Row | null>("/network", null, 5000);
  const a = useAction();
  return <>
    <Header title="Jasna 环境" subtitle="检查 Worker、Jasna 版本和当前开放的处理参数。">
      <button className="primary" disabled={a.working} onClick={() => void a.act(
        () => api("/environment/check", "POST"), "已安排环境检查，Worker 空闲时会执行。")}>
        <RefreshCw size={16}/>检查环境</button>
    </Header>
    <Alert error={data.error || a.error} notice={a.notice}/>
    <div className="split">
      <Panel title="运行环境" tools={<Status state={data.data?.worker.online ? "online" : "offline"}/>}>
        {!data.data?.worker.checks ? <Empty>Worker 尚未提交环境检测结果。</Empty> : <div className="card-content stack">
          <p className="muted">{data.data.worker.mode ?? "docker"} · Worker {data.data.worker.version ?? "—"} · 协议 {data.data.worker.protocol ?? "—"} · 心跳 {date(data.data.worker.heartbeat)}</p>
          <p className="muted">最近检查 {date(data.data?.worker.checked)} · {data.data.worker.account} · {data.data.worker.binary_path}</p>
          {Object.entries(data.data.worker.checks).map(([k, v]) => <div className="record" key={k}>
            <span>{checkNames[k] ?? k}</span><strong>{v === true ? "通过" : v === false ? "未通过" : v == null ? "未知" : String(v)}</strong>
          </div>)}
          {Object.entries(data.data.worker.diagnostics ?? {}).map(([key, value]) => {
            const check = value as Row;
            return <details key={key}><summary>{key} · 退出码 {check.returncode ?? "—"} · {duration(check.seconds)}</summary>
              <pre>{JSON.stringify(check.argv)}</pre><pre>{check.output}</pre></details>;
          })}
        </div>}
      </Panel>
      <Panel title="当前能力定义">
        {!data.data?.capability ? <Empty>当前 Jasna 尚无可应用的安全参数定义。</Empty> : <div className="card-content stack">
          <p className="muted">Jasna {data.data.capability.jasna} · {data.data.capability.version}</p>
          {Object.entries(data.data.capability.parameters as Record<string, any>).map(([key, f]) => <div className="record" key={key}>
            <span><strong>{f.label}</strong><small>{key}</small></span>
            <span>{f.options?.join(" / ") ?? (f.type === "boolean" ? "启用 / 关闭" : f.type === "text" ? "文本" : `${f.min}–${f.max}`)}</span>
          </div>)}
          <a className="button" href="#settings">在系统设置中修改</a>
        </div>}
      </Panel>
    </div>
  </>;
}

export function Storage() {
  const data = useLoad<Row | null>("/overview", null, 5000);
  const network = useLoad<Row | null>("/network", null, 5000);
  const jobs = useLoad<Row[]>("/jobs?limit=200", [], 8000);
  const storage = useLoad<any>("/storage", null, 8000);
  const a = useAction();
  const [discard, setDiscard] = useState<Row | null>(null);
  const d = data.data;
  return <>
    <Header title="存储管理" subtitle="跟踪磁盘保护阈值、工作区预约和成果清理状态。"><a className="button" href="#settings">调整存储策略</a></Header>
    <Alert error={data.error || jobs.error || storage.error || a.error} notice={a.notice}/>
    {d && <div className="metrics">
      <Metric title="总空间" value={bytes(d.storage.total)} icon={HardDrive}/>
      <Metric title="可用空间" value={bytes(d.storage.free)} icon={Activity}/>
      <Metric title="已预约" value={bytes(d.storage.reserved)} icon={Server} description={`${d.storage.slots} / ${d.settings.workspaces} 个工作区`}/>
      <Metric title="磁盘保护阈值" value={bytes(d.settings.minimum_free)} icon={ShieldAlert} description={"成果保留 " + duration(d.settings.result_ttl)}/>
    </div>}
    <Panel title="正在使用的工作区">
      {jobs.data.filter(x => x.reserved || x.state === "ACKNOWLEDGED").length ? <div className="list">
        {jobs.data.filter(x => x.reserved || x.state === "ACKNOWLEDGED").map(r => <div className="record" key={r.id}>
          <span><strong>{r.name}</strong><small>{r.owner} · {bytes(r.reserved)}</small></span>
          <div className="actions"><Status state={r.state}/>
            {r.state === "RESULT_READY" && <button className="danger" onClick={() => setDiscard(r)}>删除未接收成果</button>}</div>
        </div>)}</div> : <Empty>当前无已预约的工作区。</Empty>}
    </Panel>
    <Panel title="清理失败">{storage.data?.errors.length ? <div className="list">{storage.data.errors.map((r: Row) =>
      <div className="record" key={r.id}><span>{r.id}<small>自动重试时间 {date(r.cleanup_after)}</small></span>
        <button disabled={a.working} onClick={() => void a.act(async () => {
          await api(`/storage/${r.id}/retry`, "POST"); await storage.reload();
        }, "已申请重新清理")}>重试清理</button></div>)}</div> : <Empty>没有清理失败的记录。</Empty>}</Panel>
    <Panel title="孤立工作区">{storage.data?.orphans.length ? <div className="list">{storage.data.orphans.map((id: string) =>
      <div className="record" key={id}><span>{id}</span>
        <button className="danger" disabled={a.working} onClick={() => { if (confirm("永久删除此孤立工作区？"))
          void a.act(async () => { await api("/storage/orphans/" + id, "DELETE"); await storage.reload(); }, "已删除孤立工作区");
        }}>删除工作区</button></div>)}</div> : <Empty>未发现孤立工作区。</Empty>}</Panel>
    {discard && <Modal title="删除未接收成果" close={() => setDiscard(null)}>
      <form className="stack" onSubmit={e => {
        e.preventDefault();
        const reason = new FormData(e.currentTarget).get("reason");
        void a.act(async () => {
          await api(`/storage/${discard.id}/discard`, "POST", { reason });
          setDiscard(null); await Promise.all([jobs.reload(), storage.reload()]);
        }, "已安排删除，用户可看到原因");
      }}><Alert error={a.error}/><p className="muted">{discard.name} · 用户将无法再下载此成果。</p>
        <Field label="告知用户的删除原因"><textarea name="reason" rows={3} maxLength={500} required/></Field>
        <button className="danger" disabled={a.working}>永久删除成果</button>
      </form>
    </Modal>}
  </>;
}

function UsageMetrics({ data: d }: { data: any }) {
  return <div className="metrics">
    <Metric title="执行视频" value={d.videos} description={`${d.succeeded} 成功 · ${d.failed} 失败`} icon={Activity}/>
    <Metric title="GPU 用时" value={duration(d.gpu)} icon={Cpu}/>
    <Metric title="传输总量" value={bytes(d.uploaded+d.downloaded)} icon={Download}/>
    <Metric title="预估成本" value={d.estimated_cost} description="按当前设置的单位价格估算" icon={Zap}/>
  </div>;
}

export function Usage() {
  const [range, setRange] = useState({ start: "", end: "", uid: "" });
  const data = useLoad<any>(query("/usage",range), null);
  const users = useLoad<Row[]>("/users?limit=200", []);
  const a = useAction();
  return <>
    <Header title="使用统计" subtitle="跟踪视频数量、GPU 工时以及上传和下载流量。">
      <button onClick={() => void a.act(async () => {
        const csv = await api<string>(query("/usage", { ...range, format:"csv" }));
        const url = URL.createObjectURL(new Blob([csv], { type:"text/csv;charset=utf-8" }));
        const link = Object.assign(document.createElement("a"), {href:url,download:"jrm-share-usage.csv"});
        link.click(); setTimeout(() => URL.revokeObjectURL(url), 1000);
      })}><Download size={16}/>导出 CSV</button>
    </Header>
    <Alert error={data.error || users.error || a.error}/>
    <div className="panel toolbar">
      <Field label="开始日期（UTC）"><input type="date" value={range.start} onChange={e => setRange({...range,start:e.target.value})}/></Field>
      <Field label="结束日期（UTC）"><input type="date" value={range.end} onChange={e => setRange({...range,end:e.target.value})}/></Field>
      <Field label="账户"><select value={range.uid} onChange={e => setRange({...range,uid:e.target.value})}>
        <option value="">全部账户</option>{users.data.map(r => <option key={r.id} value={r.id}>{r.name}</option>)}</select></Field>
    </div>
    {data.data?.total && <UsageMetrics data={data.data.total}/>}
    <Panel title="按用户汇总">
      {data.loading ? <Busy /> : !data.data?.users.length ? <Empty>暂无统计数据。</Empty> : <div className="table-wrap"><table>
        <thead><tr><th>账户</th><th>视频</th><th>成功 / 失败</th><th>GPU 用时</th><th>上传 / 下载</th><th>预约空间</th><th>最近任务</th><th>预估成本</th></tr></thead>
        <tbody>{data.data.users.map((r: Row) => <tr key={r.id}><td>{r.name}</td><td>{r.videos}</td><td>{r.succeeded} / {r.failed}</td>
          <td>{duration(r.gpu)}</td><td>{bytes(r.uploaded)} / {bytes(r.downloaded)}</td><td>{bytes(r.storage)}</td><td>{date(r.latest)}</td><td>{r.estimated_cost}</td></tr>)}</tbody>
      </table></div>}
    </Panel>
  </>;
}

const settingsLabels: Record<string, [string, string?]> = {
  name: ["服务器名称"], minimum_free: ["最低可用空间（字节）", "设备可用空间低于此值时，暂停上传许可。"],
  storage_factor: ["工作区预估倍数", "按输入视频大小预约输入、输出和中间文件空间。"],
  workspaces: ["同时占用的工作区"], active_uploads: ["活跃上传任务上限"],
  ready_jobs: ["预上传队列深度"], active_downloads: ["活跃下载任务上限"],
  user_prefetch: ["单用户预上传上限"], failed_input_ttl: ["失败输入保留（秒）"],
  queue_limit: ["全局排队容量"], max_input: ["单视频上限（字节）"], upload_lease: ["上传活动租约（秒）"],
  result_ttl: ["成果保留（秒）"], queued_ttl: ["待上传任务保留（秒）"],
  execution_timeout: ["单次 GPU 最长执行（秒）"], audit_days: ["审计记录保留（天）"],
  monitoring_interval: ["主机指标采样间隔（秒）", "用于总览中的 CPU、内存和网络指标，范围 2–120 秒。"],
  gpu_hour_price: ["每 GPU 小时估算价格"], network_gib_price: ["每 GiB 流量估算价格"],
};
function ConfigForm({ config, onUpdate }: { config: any; onUpdate: () => Promise<unknown> }) {
  const [state, setState] = useState(config);
  const [enabled, setEnabled] = useState<string>(config.enabled_parameters?.join(", ") ?? "");
  const [defaults, setDefaults] = useState<string>(JSON.stringify(config.defaults, null, 2));
  const a = useAction();
  return <form className="stack" onSubmit={e => {
    e.preventDefault();
    void a.act(async () => {
      let parsed;
      try { parsed = JSON.parse(defaults); }
      catch { throw new Error("默认参数需要使用 JSON 对象"); }
      const saved = await api("/settings", "PUT", { ...state, defaults: parsed,
        enabled_parameters: enabled.trim() ? enabled.split(",").map(s => s.trim()).filter(Boolean) : null });
      setState(saved); await onUpdate();
    }, "配置已保存并生效");
  }}>
    <Alert error={a.error} notice={a.notice}/>
    <div className="form-grid">
      <label className="check"><input type="checkbox" checked={state.maintenance}
        onChange={e => setState({...state, maintenance:e.target.checked})}/>启用维护模式</label>
      <label className="check"><input type="checkbox" checked={state.drain}
        onChange={e => setState({...state, drain:e.target.checked})}/>维护期完成已经接收的任务</label>
      <label className="check"><input type="checkbox" checked={state.diagnostics_enabled}
        onChange={e => setState({...state, diagnostics_enabled:e.target.checked})}/>允许账户主动进行网络测速</label>
      <label className="check"><input type="checkbox" checked={state.monitoring_enabled}
        onChange={e => setState({...state, monitoring_enabled:e.target.checked})}/>采集主机运行指标</label>
      <label className="check"><input type="checkbox" checked={state.paused}
        onChange={e => setState({...state, paused:e.target.checked})}/>暂停资源预约和 GPU 领取</label>
    </div>
    <Field label="流水线模式"><select value={state.pipeline_mode} onChange={e => setState({...state, pipeline_mode:e.target.value})}>
      <option value="auto">自动</option><option value="serial">串行</option><option value="pipeline">流水线</option>
    </select></Field>
    <Field label="未领取成果占用上限（字节）"><input type="number" min={1} value={state.result_storage_limit ?? ""}
      onChange={e => setState({...state, result_storage_limit:e.target.value ? Number(e.target.value) : null})}/></Field>
    <Field label="维护通知"><textarea rows={2} maxLength={1000} value={state.message} onChange={e => setState({...state,message:e.target.value})}/></Field>
    <details open><summary>服务器与资源</summary><div className="form-grid">
      {Object.entries(settingsLabels).map(([key,[label,help]]) => <Field key={key} label={label}>
        <input type={key === "name" ? "text" : "number"} step={key === "storage_factor" || key.endsWith("_price") ? "any" : "1"}
          value={state[key]} onChange={e => setState({...state,[key]:key === "name" || e.target.value === "" ? e.target.value : Number(e.target.value)})} required/>
        {help && <small>{help}</small>}
      </Field>)}
    </div></details>
    <details><summary>能力定义与默认参数</summary><div className="stack">
      <Field label="开放的参数 ID（逗号分隔）"><input value={enabled} placeholder="留空使用当前版本所有已审核参数" onChange={e => setEnabled(e.target.value)}/></Field>
      <Field label="服务端默认参数（JSON）"><textarea className="mono" rows={6} value={defaults} onChange={e => setDefaults(e.target.value)}/></Field>
    </div></details>
    <div className="actions"><button className="primary" disabled={a.working}>保存配置</button>
      <button type="button" onClick={() => void a.act(async () => {
        const result = await api("/settings");
        const url = URL.createObjectURL(new Blob([JSON.stringify(result,null,2)],{type:"application/json"}));
        Object.assign(document.createElement("a"),{href:url,download:"jrm-share-config.json"}).click();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
      })}><Download size={16}/>导出配置</button>
      <label className="button">载入配置文件<input className="visually-hidden" type="file" accept=".json,application/json" onChange={e => {
        const file = e.currentTarget.files?.[0];
        if (file) void a.act(async () => {
          if (file.size > 1000000) throw new Error("配置文件超过大小限制");
          const next = JSON.parse(await file.text());
          if (!next || typeof next.name !== "string") throw new Error("请选择从 JRM Share 导出的配置");
          setState({...config,...next}); setEnabled(next.enabled_parameters?.join(", ") ?? "");
          setDefaults(JSON.stringify(next.defaults ?? {},null,2));
        }, "配置已载入，请检查后保存");
        e.currentTarget.value = "";
      }}/></label>
    </div>
  </form>;
}

export function AdminSettings({ signedOut }: { signedOut: () => void }) {
  const config = useLoad<any>("/settings", null);
  const [offset, setOffset] = useState(0);
  const audit = useLoad<Row[]>(query("/audit", {offset,limit:PAGE}), [], 10000);
  return <>
    <Header title="系统设置" subtitle="管理调度、维护模式、业务配置和管理员账户。"/>
    <Alert error={config.error || audit.error}/>
    <Panel title="业务配置"><div className="card-content">{config.data ? <ConfigForm config={config.data} onUpdate={config.reload}/> : <Busy/>}</div></Panel>
    <Panel title="审计日志">
      {audit.data.length ? <div className="table-wrap"><table><thead><tr><th>时间</th><th>操作者</th><th>操作</th><th>目标</th></tr></thead>
        <tbody>{audit.data.map(r => <tr key={r.id}><td>{date(r.occurred)}</td><td>{r.actor}</td><td>{r.action}</td><td className="mono">{r.target}</td></tr>)}</tbody></table></div> :
        <Empty>暂无审计记录。</Empty>}
      <div className="panel-footer"><Paging offset={offset} set={setOffset} size={PAGE} more={audit.data.length === PAGE}/></div>
    </Panel>
    <Panel title="管理员密码"><div className="card-content"><PasswordForm done={signedOut}/></div></Panel>
  </>;
}
