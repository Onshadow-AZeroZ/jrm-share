import { useEffect, useRef, useState } from "react";
import type { FormEvent } from "react";
import { ArrowDownToLine, Check, ChevronRight, CirclePlay, Clapperboard, Film, Folder, HardDrive, ListTodo,
  Maximize, Plus, RefreshCw, Search, Server, SlidersHorizontal, Trash2 } from "lucide-react";
import { api, bytes, date, duration, phases, prefix, query } from "./api";
import type { Params, Row } from "./api";
import { Alert, Busy, Empty, ErrorText, ExecutionLog, Field, Header, Modal, Paging, Panel, Parameters, PasswordForm, Status,
  applicableOverrides, useAction, useLoad } from "./ui";
import type { Profile } from "./ui";

type FileEntry = { kind: string; name: string; path: string; size?: number; extension?: string; processing?: string; modified?: number };
type FileSelection = { root_id: string; path: string; recursive: boolean; override: Params };
const PAGE = 40;
const selectionKey = (root: string, path: string) => root + ":" + path;
const sourceURL = (rid: string, path: string) => prefix + query(`/roots/${rid}/video`, { path });
const resultURL = (aid: string) => prefix + `/attempts/${aid}/video`;

function Video({ url, params, player, onPlay, onPause, onSeeked }:
  { url: string; params: Record<string, string>; player?: React.Ref<HTMLVideoElement>;
    onPlay?: () => void; onPause?: () => void; onSeeked?: () => void }) {
  const action = useAction();
  const [preview, setPreview] = useState("");
  const [playError, setPlayError] = useState(false);
  const status = useLoad<Row | null>(preview ? "/previews/" + preview : null, null, preview ? 2000 : 0);
  const ready = status.data?.id === preview && status.data?.state === "ready";
  return <div className="video-box">
    <video key={ready ? preview : url} ref={player} src={ready ? prefix + `/previews/${preview}/video` : url}
      controls preload="metadata" onPlay={onPlay} onPause={onPause} onSeeked={onSeeked}
      onError={() => setPlayError(true)} onLoadedMetadata={() => setPlayError(false)} />
    <div className="actions">
      <button disabled={action.working || (!!preview && ["queued", "working"].includes(status.data?.state))}
        onClick={() => void action.act(async () => setPreview((await api<Row>(query("/previews", params), "POST")).id))}>
        <CirclePlay size={15} />{preview && status.data?.state === "working" ? "转码中" : "生成兼容预览"}
      </button>
      {ready && <button onClick={() => setPreview("")}>播放原格式</button>}
      {preview && status.data && <Status state={status.data.state} />}
    </div>
    <Alert error={action.error || status.error || status.data?.error || (playError ? "浏览器无法播放此源，可生成兼容预览。" : "")} />
  </div>;
}

function Metadata({ info }: { info?: Row | Record<string, any> }) {
  if (!info) return <p className="muted">暂无视频属性</p>;
  return <dl className="metadata">
    <div><dt>画面</dt><dd>{info.width} × {info.height}</dd></div>
    <div><dt>时长</dt><dd>{duration(info.duration)}</dd></div>
    <div><dt>编码</dt><dd>{info.codec ?? "—"}</dd></div>
    <div><dt>帧率</dt><dd>{info.fps ?? "—"}</dd></div>
    <div><dt>容器</dt><dd>{info.container ?? "—"}</dd></div>
    <div><dt>音轨</dt><dd>{(info.audio ?? []).map((a: any) => [a.codec, a.channels + " 声道", a.language].filter(Boolean).join(" / ")).join("，") || "—"}</dd></div>
    <div><dt>色彩</dt><dd>{Object.values(info.color ?? {}).filter(Boolean).join(" / ") || "—"}</dd></div>
  </dl>;
}

function FileDetail({ root, file }: { root: Row; file: FileEntry }) {
  const data = useLoad<any>(query(`/roots/${root.id}/metadata`, { path: file.path }), null);
  const history = useLoad<Row[]>(query("/history", { rid: root.id, path: file.path }), []);
  return <div className="stack">
    <Video url={sourceURL(root.id, file.path)} params={{ rid: root.id, path: file.path }} />
    <Alert error={data.error || history.error} />
    <p className="path">{root.name} / {file.path} · {bytes(file.size)} · {date(data.data?.file?.mtime / 1e9)}</p>
    <Metadata info={data.data?.video} />
    <h3>处理历史</h3>
    {history.data.length ? history.data.map(j => <div className="record" key={j.id}><span>{date(j.created)}</span><Status state={j.state} /></div>) : <Empty>该文件还没有处理记录。</Empty>}
  </div>;
}

export function Files({ copied, go }: { copied: Row | null; go: (key: string) => void }) {
  const roots = useLoad<Row[]>("/roots", []);
  const [rid, setRid] = useState(copied?.root_id ?? "");
  const [path, setPath] = useState("");
  const [q, setQ] = useState("");
  const [search, setSearch] = useState("");
  const [extension, setExtension] = useState("");
  const [state, setState] = useState("");
  const [order, setOrder] = useState("name");
  const [offset, setOffset] = useState(0);
  const [selected, setSelected] = useState<Record<string, FileSelection>>(() => copied ? {
    [selectionKey(copied.root_id, copied.path)]: { root_id: copied.root_id, path: copied.path, recursive: false, override: {} },
  } : {});
  const [detail, setDetail] = useState<FileEntry | null>(null);
  const [create, setCreate] = useState(false);
  const root = roots.data.find(r => r.id === rid) ?? roots.data[0];
  const files = useLoad<{ entries: FileEntry[]; total: number; next: number | null }>(
    root ? query(`/roots/${root.id}/files`, { path, q: search, extension, state, order, offset, limit: PAGE }) : null,
    { entries: [], total: 0, next: null });
  const chosen = Object.values(selected);
  const segments = path ? path.split("/") : [];
  function browse(next: string) { setPath(next); setOffset(0); setQ(""); setSearch(""); }
  function toggle(entry: FileEntry) {
    const key = selectionKey(root.id, entry.path);
    setSelected(previous => {
      const value = { ...previous };
      if (key in value) delete value[key];
      else value[key] = { root_id: root.id, path: entry.path, recursive: entry.kind === "directory", override: {} };
      return value;
    });
  }
  function togglePage() {
    setSelected(previous => {
      const value = { ...previous };
      const videos = files.data.entries.filter(entry => entry.kind === "video");
      const every = videos.every(entry => selectionKey(root.id, entry.path) in value);
      for (const entry of videos) {
        const key = selectionKey(root.id, entry.path);
        if (every) delete value[key];
        else value[key] = { root_id: root.id, path: entry.path, recursive: false, override: {} };
      }
      return value;
    });
  }
  return <>
    <Header title="文件" subtitle="浏览本地媒体并选择要交给服务器处理的视频。">
      <button onClick={() => go("settings")}><HardDrive size={17} />管理媒体目录</button>
      <button className="primary" onClick={() => setCreate(true)} disabled={!chosen.length}><Plus size={17} />创建批次{chosen.length ? `（${chosen.length}）` : ""}</button>
    </Header>
    <Alert error={roots.error || files.error} />
    {!root ? <Panel>{roots.loading ? <Busy /> : <Empty>请在设置中添加挂载的媒体根目录。 <button onClick={() => go("settings")}>添加媒体目录</button></Empty>}</Panel> :
      <Panel title="媒体库" tools={<select aria-label="媒体根目录" value={root.id} onChange={e => { setRid(e.target.value); browse(""); }}>
        {roots.data.map(r => <option key={r.id} value={r.id}>{r.name}{r.writable ? "" : " · 只读"}</option>)}</select>}>
        <div className="toolbar">
          <form className="search" onSubmit={e => { e.preventDefault(); setOffset(0); setSearch(q.trim()); }}>
            <Search size={17} /><input aria-label="搜索文件" placeholder="搜索当前目录和子目录" value={q} onChange={e => setQ(e.target.value)} />
            <button>搜索</button>
          </form>
          <select aria-label="文件格式" value={extension} onChange={e => { setExtension(e.target.value); setOffset(0); }}>
            <option value="">全部格式</option>{[".mkv", ".mp4", ".mov", ".webm", ".avi", ".m4v", ".ts"].map(x => <option key={x}>{x}</option>)}
          </select>
          <select aria-label="处理状态" value={state} onChange={e => { setState(e.target.value); setOffset(0); }}>
            <option value="">全部状态</option>{["UNPROCESSED", "PROCESSING", "AWAITING_REVIEW", "APPROVED", "COMPLETED", "FAILED"].map(x => <option key={x} value={x}>{phases[x]}</option>)}
          </select>
          <select aria-label="排序" value={order} onChange={e => { setOrder(e.target.value); setOffset(0); }}>
            <option value="name">按名称</option><option value="size">按大小</option><option value="modified">按修改时间</option></select>
        </div>
        <div className="crumbs"><button className="text-button" onClick={() => browse("")}>{root.name}</button>
          {segments.map((s, index) => <span key={index}><ChevronRight size={14} /><button className="text-button" onClick={() => browse(segments.slice(0, index + 1).join("/"))}>{s}</button></span>)}
          {chosen.length > 0 && <button className="text-button aside" onClick={() => setSelected({})}>清空 {chosen.length} 项选择</button>}
        </div>
        {files.loading ? <Busy /> : !files.data.entries.length ? <Empty>当前条件下没有文件。</Empty> : <div className="table-wrap"><table>
          <thead><tr><th><input type="checkbox" aria-label="选择本页视频" disabled={!files.data.entries.some(x => x.kind === "video")}
            checked={files.data.entries.some(x => x.kind === "video") && files.data.entries.filter(x => x.kind === "video").every(x => !!selected[selectionKey(root.id, x.path)])}
            onChange={togglePage} /></th><th>名称</th><th>大小</th><th>修改时间</th><th>状态</th><th></th></tr></thead>
          <tbody>{files.data.entries.map(entry => <tr key={entry.path}>
            <td>{entry.kind !== "file" && <input type="checkbox" aria-label={(entry.kind === "directory" ? "递归选择 " : "选择 ") + entry.name}
              checked={!!selected[selectionKey(root.id, entry.path)]} onChange={() => toggle(entry)} />}</td>
            <td><button className="filename" disabled={entry.kind === "file"} onClick={() => entry.kind === "directory" ? browse(entry.path) : setDetail(entry)}>
              {entry.kind === "directory" ? <Folder size={19} /> : <Film size={18} />}<span>{entry.name}</span></button></td>
            <td>{bytes(entry.size)}</td><td>{date(entry.modified)}</td>
            <td>{entry.kind === "video" ? <Status state={entry.processing || "UNPROCESSED"} /> : "—"}</td>
            <td>{entry.kind === "video" && <button className="icon-button" aria-label={"查看 " + entry.name} onClick={() => setDetail(entry)}><CirclePlay size={18} /></button>}</td>
          </tr>)}</tbody></table></div>}
        <div className="panel-footer"><span>{files.data.total} 项</span><Paging offset={offset} size={PAGE} more={files.data.next !== null} set={setOffset} /></div>
      </Panel>}
    {detail && root && <Modal title={detail.name} close={() => setDetail(null)}><FileDetail root={root} file={detail} /></Modal>}
    {create && <Modal title="创建处理批次" close={() => setCreate(false)}><NewBatch choices={chosen} copied={copied}
      done={() => { setSelected({}); go("tasks"); }} /></Modal>}
  </>;
}

function NewBatch({ choices, copied, done }: { choices: FileSelection[]; copied: Row | null; done: () => void }) {
  const servers = useLoad<Row[]>("/connections", []);
  const presets = useLoad<Row[]>("/presets", []);
  const [server, setServer] = useState(copied?.connection_id ?? "");
  const [items, setItems] = useState(choices);
  const [params, setParams] = useState<Params>(copied?.params ?? {});
  const [presetName, setPresetName] = useState("");
  const [target, setTarget] = useState("");
  const [name, setName] = useState("处理 " + choices.length + " 项");
  const [over, setOver] = useState<number | null>(null);
  const a = useAction();
  const selected = servers.data.find(s => s.id === server) ?? servers.data[0];
  const [conn, setConnection] = useState<Row | null>(null);
  const [connectionError, setConnectionError] = useState("");
  useEffect(() => {
    let active = true;
    setConnection(null);
    setConnectionError("");
    if (selected) {
      api<Row>("/connections/" + selected.id + "/test", "POST").then(row => {
        if (active) setConnection(row);
      }).catch(error => { if (active) setConnectionError(error.message); });
    }
    return () => { active = false; };
  }, [selected?.id]);
  const profile: Profile | undefined = conn?.capabilities?.profile;
  function changeParams(next: Params) {
    setParams(next);
    if (profile) setItems(previous => previous.map(item => Object.keys(item.override).length
      ? { ...item, override: applicableOverrides(profile, next, item.override) } : item));
  }
  function changeServer(id: string) { setServer(id); setParams({}); setItems(items.map(i => ({ ...i, override: {} }))); setOver(null); }
  function submit(e: FormEvent) {
    e.preventDefault();
    if (!profile || !conn) return;
    void a.act(async () => {
      await api("/batches", "POST", { name, connection_id: conn.id, capability: profile.version, params, files: items });
      done();
    });
  }
  return <form className="stack" onSubmit={submit}>
    <Alert error={a.error || servers.error || presets.error || connectionError} notice={a.notice} />
    <div className="form-grid">
      <Field label="批次名称"><input value={name} maxLength={100} required onChange={e => setName(e.target.value)} /></Field>
      <Field label="处理服务器"><select value={selected?.id ?? ""} onChange={e => changeServer(e.target.value)}>
        {!servers.data.length && <option value="">请先配置服务器</option>}
        {servers.data.map(s => <option key={s.id} value={s.id}>{s.name}</option>)}
      </select></Field>
    </div>
    {selected && !conn && !connectionError ? <Busy /> : profile ? <>
      <div className="toolbar compact">
        <select aria-label="参数预设" value={target} onChange={e => {
          const id = e.target.value; setTarget(id);
          const p = presets.data.find(x => x.id === id);
          setPresetName(p?.name ?? ""); changeParams(p?.params ?? {});
        }}><option value="">服务器默认参数</option>{presets.data.filter(p => p.capability === profile.version).map(p => <option key={p.id} value={p.id}>{p.name}</option>)}</select>
        <input aria-label="预设名称" placeholder="预设名称" value={presetName} onChange={e => setPresetName(e.target.value)} />
        <button type="button" disabled={!presetName.trim() || a.working} onClick={() => void a.act(async () => {
          const saved = await api<Row>(target ? "/presets/" + target : "/presets", target ? "PUT" : "POST",
            { name: presetName, capability: profile.version, params }); setTarget(saved.id); await presets.reload();
        }, "已保存参数预设")}>保存预设</button>
        {target && <><button type="button" disabled={!presetName.trim()} onClick={() => void a.act(async () => {
          const saved = await api<Row>("/presets", "POST", { name: presetName + " 副本", capability: profile.version, params });
          setTarget(saved.id); setPresetName(saved.name); await presets.reload();
        }, "已复制预设")}>复制</button>
        <button type="button" onClick={() => void a.act(async () => { await api("/presets/" + target, "DELETE"); setTarget(""); await presets.reload(); }, "已删除预设")}>删除</button></>}
      </div>
      <Parameters profile={profile} values={params} set={changeParams} />
      <details><summary>逐视频覆盖 · {items.length} 项</summary>
        <div className="stack">{items.map((file, idx) => <div className="record" key={selectionKey(file.root_id, file.path)}>
          <span className="path">{file.path}{file.recursive ? "（含子目录）" : ""}</span>
          {!file.recursive && <button type="button" onClick={() => setOver(over === idx ? null : idx)}><SlidersHorizontal size={15} />{Object.keys(file.override).length ? "编辑覆盖" : "覆盖参数"}</button>}
        </div>)}
        {over !== null && <Parameters profile={profile} inherited={params} values={items[over].override} set={override =>
          setItems(items.map((item, idx) => idx === over ? { ...item, override } : item))} />}</div>
      </details>
    </> : <Empty>服务器还没有可用的能力定义。请打开服务器页面测试连接。</Empty>}
    <div className="actions end"><button className="primary" disabled={!profile || conn?.status !== "online" || a.working}><ListTodo size={17} />提交处理</button></div>
  </form>;
}

function Progress({ row }: { row: Row }) {
  const progress = row.remote_status?.progress?.percent != null ? row.remote_status.progress : null;
  const amount = ["UPLOADING", "DOWNLOADING"].includes(row.state);
  const size = row.state === "DOWNLOADING" ? row.result_size : row.source?.size;
  const value = amount && size ? Math.min(100, Math.floor(row.offset_bytes * 100 / size)) : progress?.percent;
  return <div className="progress-info">
    {value != null && <progress max={100} value={value} aria-label="任务进度" />}
    <small>{amount ? `${bytes(row.offset_bytes)} / ${bytes(size)}${row.speed ? " · " + bytes(row.speed) + "/s" : ""}`
      : progress ? `${progress.phase ?? "Jasna"} · ${progress.frames}/${progress.total} · 阶段剩余 ${duration(progress.eta)} · GPU 剩余 ${duration(progress.gpu_eta)}`
      : row.remote_status?.position ? "当前队列位置 " + row.remote_status.position : "—"}</small>
  </div>;
}

export function Tasks({ copy }: { copy: (job: Row) => void }) {
  const [archive, setArchive] = useState(false);
  const [batch, setBatch] = useState("");
  const [offset, setOffset] = useState(0);
  const [detail, setDetail] = useState("");
  const [retryDraft, setRetryDraft] = useState<Params | null>(null);
  const [logAttempt, setLogAttempt] = useState<Row | null>(null);
  const estimate = useLoad<{seconds: number | null}>(batch ? "/batches/" + batch + "/estimate" : null, {seconds: null}, 5000);
  const connections = useLoad<Row[]>(retryDraft ? "/connections" : null, []);
  const batches = useLoad<Row[]>(query("/batches", { archived: archive }), [], 5000);
  const jobs = useLoad<Row[]>(batch ? query("/jobs", { batch, offset, limit: PAGE }) : null, [], 4000, true);
  const data = useLoad<any>(detail ? "/jobs/" + detail : null, null, 4000);
  const a = useAction();
  const selected = batches.data.find(b => b.id === batch);
  async function action(path: string, method: string, body?: unknown) {
    return await a.act(async () => {
      await api(path, method, body); await Promise.all([batches.reload(), jobs.reload(), data.reload()]);
    }, "操作已提交");
  }
  const j = data.data?.job;
  const retryProfile: Profile | undefined = connections.data.find(c => c.id === j?.connection_id)?.capabilities?.profile;
  return <>
    <Header title="任务" subtitle="跟踪每个批次的传输、GPU 处理和保存进度。">
      <button onClick={() => { setArchive(!archive); setBatch(""); setOffset(0); }}>{archive ? "查看进行中批次" : "查看归档"}</button>
      <button onClick={() => { void batches.reload(); void jobs.reload(); }}><RefreshCw size={16} />刷新</button>
    </Header>
    <Alert error={batches.error || jobs.error || a.error} notice={a.notice} />
    <div className="split tasks">
      <Panel title={archive ? "已归档批次" : "批次"}>
        {!batches.data.length ? batches.loading ? <Busy /> : <Empty>还没有批次。</Empty> : <div className="list">
          {batches.data.map(b => <button className={"list-item " + (b.id === batch ? "selected" : "")} key={b.id}
            onClick={() => { setBatch(b.id); setOffset(0); }}>
            <ListTodo size={19} /><span><strong>{b.name}</strong><small>{b.server} · {Object.values(b.counts as Record<string, number>).reduce((a, v) => a + v, 0)} 项</small></span>
            {b.paused ? <Status state="PAUSED" /> : <ChevronRight size={16} />}
          </button>)}</div>}
      </Panel>
      <Panel title={selected?.name ?? "批次任务"} tools={selected && <div className="actions">
        <button onClick={() => void action("/batches/" + batch, "PUT", { paused: !selected.paused })}>{selected.paused ? "恢复提交" : "暂停后续提交"}</button>
        <button onClick={async () => { if (await action("/batches/" + batch, "PUT", { archived: !archive })) setBatch(""); }}>{archive ? "取消归档" : "归档"}</button>
        {archive && <button aria-label="删除批次" onClick={async () => {
          if (confirm("删除批次记录？原始视频和已保存成果会保留。") && await action("/batches/" + batch, "DELETE")) setBatch("");
        }}><Trash2 size={16} /></button>}
      </div>}>
        {!selected ? <Empty>从左侧选择一个批次。</Empty> : <>
          <div className="toolbar compact">{Object.entries(selected.counts).map(([state, n]) => <span key={state}><Status state={state} /> <small>{String(n)}</small></span>)}</div>
          <p className="muted">批次预计剩余 {duration(estimate.data.seconds ?? undefined)} · 会随服务器排队情况变化</p>
          {jobs.loading ? <Busy /> : <div className="table-wrap"><table><thead><tr><th>视频</th><th>阶段</th><th>进度</th></tr></thead>
            <tbody>{jobs.data.map(row => <tr key={row.id}><td><button className="filename" onClick={() => { setDetail(row.id); setRetryDraft(null); setLogAttempt(null); }}><Film size={17}/><span>{row.path}</span></button></td>
              <td><Status state={row.state} /><ErrorText value={row.error} /></td><td><Progress row={row} /></td></tr>)}</tbody></table></div>}
          <div className="panel-footer"><Paging offset={offset} set={setOffset} size={PAGE} more={jobs.data.length === PAGE} /></div>
        </>}
      </Panel>
    </div>
    {detail && <Modal title="视频任务详情" close={() => setDetail("")}><Alert error={data.error || a.error} />
      {!j ? <Busy /> : <div className="stack"><h3>{j.path}</h3><div className="actions"><Status state={j.state} /><Progress row={j} /></div>
        <ErrorText value={j.remote_status?.progress?.discard_reason} />
        <p className="muted">创建于 {date(j.created)} · 已耗时 {duration((j.remote_status?.finished ?? j.updated) - j.created)}</p><ErrorText value={j.error} />
        <div className="actions">
          {["FAILED","REJECTED","CANCELED","EXPIRED"].includes(j.state) && <button onClick={() => void action(`/jobs/${j.id}/retry`, "POST")}>重试</button>}
          {!["FAILED","REJECTED","CANCELED","EXPIRED","AWAITING_REVIEW","APPROVED","SAVING","COMPLETED"].includes(j.state) &&
            <button onClick={() => void action(`/jobs/${j.id}/cancel`, "POST")}>取消任务</button>}
          {j.state === "FAILED" && <button onClick={() => setRetryDraft({...j.params})}>调整参数后重试</button>}
          <button onClick={() => copy(j)}>复制配置到新任务</button>
        </div>
        <h3>处理尝试</h3>
        {data.data.attempts.map((r: Row) => <div className="record" key={r.id}><span>{date(r.created)}<ErrorText value={r.error} /></span><Status state={r.state} /></div>)}
        {data.data.reviews.length > 0 && <><h3>验收记录</h3>{data.data.reviews.map((r: Row) => <div className="record" key={r.id}>
          <span>{date(r.reviewed)} · {r.note || "无备注"}</span><Status state={r.decision.toUpperCase()} /></div>)}</>}
        {data.data.saves.length > 0 && <><h3>保存事务</h3>{data.data.saves.map((r: Row) => <div className="record" key={r.id}>
          <span>{r.destination}<ErrorText value={r.error} /></span>{r.error && <button onClick={() => void action(`/replacements/${r.id}/resume`, "POST")}>恢复事务</button>}</div>)}</>}
        {j.transfer && <details open><summary>传输详情</summary><p>已确认 {bytes(j.transfer.confirmed)} / {bytes(j.transfer.size)} · 活跃 {j.transfer.active_connections} / {j.transfer.target_connections} 连接</p>
          <p>近期网络 {bytes(j.transfer.recent_speed)}/s · 平均确认 {bytes(j.transfer.average_speed)}/s · 分段 {j.transfer.segments} · 异常 {j.transfer.retry_events} · 预计 {duration(j.transfer.eta)} · {j.transfer.route}</p>
          <ul>{j.transfer.streams.map((stream: Row) => <li key={stream.range}>范围 {stream.range} · {bytes(stream.bytes)} · {bytes(stream.speed)}/s</li>)}</ul>
        </details>}
        {retryDraft && <details open><summary>重试参数</summary>
          {retryProfile ? <Parameters profile={retryProfile} values={retryDraft} set={setRetryDraft}/> :
            <p>等待读取已验证的服务器能力。</p>}
          <button disabled={!retryProfile || a.working} onClick={() => void action(`/jobs/${j.id}/retry`, "POST", {params: retryDraft}).then(ok => {if (ok) setRetryDraft(null);})}>提交重试</button>
        </details>}
        {j.remote_id && <ExecutionLog key={j.id} path={`/jobs/${j.id}/execution-log`}/>}
        {data.data.attempts.filter((r: Row) => r.id !== j.aid && r.remote_status?.execution_id).length > 0 &&
          <Field label="查看历史日志"><select value={logAttempt?.id ?? ""} onChange={e => setLogAttempt(data.data.attempts.find((r: Row) => r.id === e.target.value) ?? null)}>
            <option value="">选择执行尝试</option>
            {data.data.attempts.filter((r: Row) => r.id !== j.aid && r.remote_status?.execution_id).map((r: Row) =>
              <option key={r.id} value={r.id}>{date(r.created)} · {phases[r.state] ?? r.state}</option>)}
          </select></Field>}
        {logAttempt && <ExecutionLog key={logAttempt.id} path={query(`/jobs/${j.id}/execution-log`,
          {attempt: logAttempt.id, execution: logAttempt.remote_status.execution_id})}/>}
        {j.remote_status?.retained_until > Date.now()/1000 && <p>源文件保留至 {date(j.remote_status.retained_until)}，重试时可复用。</p>}
        {j.remote_status?.progress?.elapsed != null && <p>GPU 已运行 {duration(j.remote_status.progress.elapsed)}</p>}
        <details><summary>参数快照</summary><pre>{JSON.stringify(j.params, null, 2)}</pre></details>
      </div>}
    </Modal>}
  </>;
}

function SaveForm({ row, done }: { row: Row; done: () => void }) {
  const roots = useLoad<Row[]>("/roots", []);
  const [mode, setMode] = useState(row.writable ? "replace" : "directory");
  const a = useAction();
  return <form className="stack" onSubmit={e => {
    e.preventDefault();
    const data = Object.fromEntries(new FormData(e.currentTarget));
    if (mode === "replace" && !confirm("确认用已验收的成果替换原始视频？")) return;
    void a.act(async () => {
      await api(`/jobs/${row.id}/save`, "POST", { ...data, mode, filename: data.filename || null });
      done();
    }, "已启动本地保存事务");
  }}>
    <Alert error={a.error || roots.error} notice={a.notice} />
    <Field label="保存策略"><select value={mode} onChange={e => setMode(e.target.value)}>
      <option value="replace" disabled={!row.writable}>原位替换原视频</option>
      <option value="beside" disabled={!row.writable}>在原目录另存为新文件</option>
      <option value="directory">保存到指定目录</option>
    </select></Field>
    {mode === "directory" && <div className="form-grid"><Field label="目标媒体根目录">
      <select name="root_id" required><option value="">选择可写的目录</option>
        {roots.data.filter(r => r.writable).map(r => <option key={r.id} value={r.id}>{r.name}</option>)}</select>
    </Field><Field label="相对目录"><input name="directory" placeholder="留空保存到根目录" /></Field></div>}
    {mode !== "replace" && <Field label="目标文件名"><input name="filename" placeholder={mode === "beside" ? `自动添加 _jasna.${row.result_ext}` : `沿用文件名，扩展名 .${row.result_ext}`} /></Field>}
    {mode === "replace" && <p className="muted">如输出容器扩展名不同，成果会使用新扩展名。确认写入和校验后才会清理原件备份。</p>}
    <button className="primary" disabled={a.working || row.state !== "APPROVED"}><ArrowDownToLine size={16} />保存成果</button>
  </form>;
}

function Compare({ row, refresh }: { row: Row; refresh: () => void }) {
  const a = useAction();
  const detail = useLoad<any>("/jobs/" + row.id, null, 4000);
  const [view, setView] = useState("both");
  const [sync, setSync] = useState(true);
  const [note, setNote] = useState("");
  const orig = useRef<HTMLVideoElement>(null);
  const out = useRef<HTMLVideoElement>(null);
  const group = useRef<HTMLDivElement>(null);
  const handle = (from: HTMLVideoElement | null, to: HTMLVideoElement | null, event: string) => {
    if (!sync || view !== "both" || !from || !to) return;
    if (event === "play" && to.paused) void to.play().catch(() => undefined);
    if (event === "pause" && !to.paused) to.pause();
    if (event === "seek" && Number.isFinite(to.duration) && Math.abs(to.currentTime - from.currentTime) > 0.2)
      to.currentTime = Math.min(to.duration, from.currentTime);
  };
  const wrapped = (original: boolean, field: string) => () => handle(original ? orig.current : out.current,
    original ? out.current : orig.current, field);
  const job = detail.data?.job ?? row;
  const review = (decision: string) => void a.act(async () => {
    await api("/review", "POST", { jobs: [job.id], decision, note }); await detail.reload(); refresh();
  }, decision === "approved" ? "已通过人工验收" : "已记录拒绝");
  return <div className="stack">
    <Alert error={a.error || detail.error} notice={a.notice} />
    <div className="toolbar compact">
      <div className="segmented">{[["both","并排"],["original","原视频"],["result","处理成果"]].map(([key,label]) =>
        <button key={key} className={key === view ? "selected" : ""} onClick={() => setView(key)}>{label}</button>)}</div>
      <label className="check"><input type="checkbox" checked={sync} onChange={e => setSync(e.target.checked)} />同步播放、暂停和拖动</label>
      <button title="全屏对比" onClick={() => { void group.current?.requestFullscreen().catch(() => a.setError("浏览器无法切换全屏")); }}><Maximize size={16} />全屏</button>
    </div>
    <div ref={group} className={"comparison " + (view === "both" ? "pair" : "")}>
      {view !== "result" && <div><h3>原视频 · {bytes(job.source?.size)}</h3>
        <Video url={sourceURL(job.root_id, job.path)} params={{rid: job.root_id,path: job.path}} player={orig}
          onPlay={wrapped(true, "play")} onPause={wrapped(true, "pause")} onSeeked={wrapped(true, "seek")} />
        <Metadata info={job.metadata} /></div>}
      {view !== "original" && <div><h3>处理成果 · {bytes(job.result_size)}</h3>
        <Video url={resultURL(job.aid)} params={{aid: job.aid}} player={out}
          onPlay={wrapped(false, "play")} onPause={wrapped(false, "pause")} onSeeked={wrapped(false, "seek")} />
        <Metadata info={job.remote_status?.result_meta} /></div>}
    </div>
    {job.remote_status?.result_meta?.warnings?.map((x: string) => <p className="muted" key={x}>{x}</p>)}
    {job.state === "AWAITING_REVIEW" && <div className="stack">
      <Field label="验收备注"><textarea value={note} onChange={e => setNote(e.target.value)} maxLength={2000} rows={2} /></Field>
      <div className="actions">
        <button className="primary" disabled={a.working} onClick={() => review("approved")}><Check size={17} />通过验收</button>
        <button disabled={a.working} onClick={() => review("rejected")}>拒绝成果</button>
      </div>
    </div>}
    {job.state === "APPROVED" && <SaveForm row={job} done={() => { void detail.reload(); refresh(); }} />}
    {job.state === "REJECTED" && <button onClick={() => void a.act(async () => {
      await api(`/jobs/${job.id}/retry`, "POST"); await detail.reload(); refresh();
    }, "已创建新的处理尝试")}>重新处理</button>}
    {["SAVING", "COMPLETED"].includes(job.state) && <><Status state={job.state} />
      {detail.data?.saves?.map((r: Row) => <div className="record" key={r.id}><span>{r.destination}<ErrorText value={r.error} /></span>
        {r.error && <button onClick={() => void a.act(async () => { await api(`/replacements/${r.id}/resume`, "POST"); await detail.reload(); })}>恢复事务</button>}</div>)}</>}
  </div>;
}

export function Reviews() {
  const [state, setState] = useState("AWAITING_REVIEW");
  const [offset, setOffset] = useState(0);
  const [selected, setSelected] = useState<string[]>([]);
  const [compare, setCompare] = useState<Row | null>(null);
  const data = useLoad<Row[]>(query("/jobs", { state, limit: PAGE, offset }), [], 5000, true);
  const a = useAction();
  return <>
    <Header title="验收" subtitle="在本地对比原视频与处理成果，选择如何保存通过的视频。">
      <button disabled={!selected.length || a.working} onClick={() => void a.act(async () => {
        await api("/review", "POST", { jobs: selected, decision: "approved" }); setSelected([]); await data.reload();
      }, "所选成果已通过验收")}><Check size={16} />批量通过（{selected.length}）</button>
    </Header>
    <Alert error={data.error || a.error} notice={a.notice} />
    <Panel title="成果" tools={<select aria-label="成果阶段" value={state} onChange={e => { setState(e.target.value); setOffset(0); setSelected([]); }}>
      {["AWAITING_REVIEW","APPROVED","REJECTED","SAVING","COMPLETED"].map(x => <option value={x} key={x}>{phases[x]}</option>)}</select>}>
      {data.loading ? <Busy /> : !data.data.length ? <Empty>没有符合条件的成果。</Empty> :
        <div className="table-wrap"><table><thead><tr>{state === "AWAITING_REVIEW" && <th>选择</th>}<th>视频</th><th>文件大小</th><th>阶段</th><th></th></tr></thead>
          <tbody>{data.data.map(row => <tr key={row.id}>
            {state === "AWAITING_REVIEW" && <td><input type="checkbox" aria-label={"选择 " + row.path} disabled={!row.viewed}
              checked={selected.includes(row.id)} onChange={e => setSelected(e.target.checked ? [...selected, row.id] : selected.filter(id => id !== row.id))} /></td>}
            <td><button className="filename" onClick={() => setCompare(row)}><Clapperboard size={18} /><span>{row.path}</span></button></td>
            <td>{bytes(row.source?.size)} → {bytes(row.result_size)}</td><td><Status state={row.state} /><ErrorText value={row.error} /></td>
            <td><button onClick={() => setCompare(row)}>{row.state === "APPROVED" ? "保存" : "查看成果"}</button></td>
          </tr>)}</tbody></table></div>}
      <div className="panel-footer"><Paging offset={offset} set={setOffset} size={PAGE} more={data.data.length === PAGE} /></div>
    </Panel>
    {compare && <Modal title={compare.path} close={() => { setCompare(null); void data.reload(); }}>
      <Compare row={compare} refresh={() => void data.reload()} /></Modal>}
  </>;
}

function ConnectionForm({ row, saved }: { row?: Row; saved: (id: string) => Promise<void> }) {
  const a = useAction();
  return <form className="stack" onSubmit={e => {
    e.preventDefault();
    const raw = Object.fromEntries(new FormData(e.currentTarget));
    const values: Record<string, unknown> = { name: raw.name, url: raw.url, timeout: Number(raw.timeout) };
    if (raw.token) values.token = raw.token;
    values.transfer_settings = {
      upload_mode: raw.upload_mode, download_mode: raw.download_mode,
      upload_connections: Number(raw.upload_connections), download_connections: Number(raw.download_connections),
      segment_mib: Number(raw.segment_mib), upload_inherit: !!raw.upload_inherit, download_inherit: !!raw.download_inherit,
    };
    for (const key of ["upload_proxy", "download_proxy", "ca"]) {
      if (raw[key + "_clear"]) values[key] = null;
      else if (raw[key]) values[key] = raw[key];
    }
    void a.act(async () => {
      const result = await api<Row>(row ? "/connections/" + row.id : "/connections", row ? "PUT" : "POST", values);
      await saved(result.id);
    });
  }}>
    <Alert error={a.error} />
    <div className="form-grid">
      <Field label="显示名称"><input name="name" defaultValue={row?.name} maxLength={100} required /></Field>
      <Field label="HTTPS 服务器地址"><input type="url" name="url" placeholder="https://gpu.example.com" defaultValue={row?.url} required /></Field>
      <Field label="访问令牌"><input type="password" autoComplete="off" name="token" placeholder={row ? "留空保留现有令牌" : "由服务器管理员签发"}
        minLength={43} maxLength={43} required={!row} /></Field>
      <Field label="连接超时（秒）"><input type="number" name="timeout" min={3} max={300} defaultValue={row?.timeout ?? 25} required /></Field>
    </div>
    <details><summary>传输设置</summary><div className="form-grid">
      {[["upload", "上传"], ["download", "下载"]].map(([key, label]) => <div key={key} className="stack">
        <Field label={label + "模式"}><select name={key + "_mode"} defaultValue={row?.transfer_settings?.[key + "_mode"] ?? "auto"}>
          <option value="auto">自动</option><option value="single">单连接</option><option value="parallel">手动并行</option>
        </select></Field>
        <Field label={label + "连接数上限"}><input type="number" name={key + "_connections"} min={1} max={16}
          defaultValue={row?.transfer_settings?.[key + "_connections"] ?? 8} required /></Field>
        <label className="check"><input type="checkbox" name={key + "_inherit"} defaultChecked={row?.transfer_settings?.[key + "_inherit"]} />
          未指定代理时继承环境代理（默认直连）</label>
      </div>)}
      <Field label="逻辑分段大小（MiB）"><input name="segment_mib" type="number" min={4} max={128}
        defaultValue={row?.transfer_settings?.segment_mib ?? 32} required /></Field>
    </div></details>
    <details><summary>代理与自定义 CA</summary><div className="stack">
      {[["upload_proxy", "上传代理"], ["download_proxy", "下载代理"]].map(([k, label]) => <div key={k}>
        <Field label={label}><input name={k} type="password" autoComplete="off" placeholder={row?.["has_" + k] ? "已配置，留空保留" : "HTTP、HTTPS 或 SOCKS5 URL"} /></Field>
        {row?.["has_" + k] && <label className="check"><input type="checkbox" name={k + "_clear"}/>清除此代理</label>}
      </div>)}
      <Field label="受信任的自定义 CA（PEM）"><textarea name="ca" rows={4} placeholder={row?.has_ca ? "已配置，留空保留" : "使用系统信任时留空"} /></Field>
      {row?.has_ca && <label className="check"><input type="checkbox" name="ca_clear" />清除已配置的 CA</label>}
    </div></details>
    <button className="primary" disabled={a.working}>保存连接</button>
  </form>;
}

export function Connections() {
  const data = useLoad<Row[]>("/connections", []);
  const [edit, setEdit] = useState<Row | true | null>(null);
  const a = useAction();
  const [diagnostic, setDiagnostic] = useState<Row | null>(null);
  function test(id: string) {
    return a.act(async () => { try { await api(`/connections/${id}/test`, "POST"); } finally { await data.reload(); } }, "已验证服务器与账户身份");
  }
  return <>
    <Header title="服务器" subtitle="管理 GPU 服务连接、访问令牌和服务端能力。">
      <button className="primary" onClick={() => setEdit(true)}><Plus size={17}/>添加服务器</button>
    </Header>
    <Alert error={data.error || a.error} notice={a.notice} />
    {data.loading ? <Busy /> : !data.data.length ? <Panel><Empty>还未连接服务器。请准备管理员提供的 HTTPS 地址和访问令牌。</Empty></Panel> :
      <div className="cards">{data.data.map(row => <Panel key={row.id} title={row.name}
        tools={<Status state={row.status === "online" ? "online" : row.status ? "offline" : "待测试"}/>}>
        <div className="card-content stack"><p className="path"><Server size={15} />{row.url}</p>
          {row.info && <dl className="metadata">
            <div><dt>用户</dt><dd>{row.info.user?.name}</dd></div><div><dt>队列</dt><dd>{row.info.queue} 项</dd></div>
            <div><dt>Jasna</dt><dd>{row.info.jasna ?? "未识别"}</dd></div><div><dt>GPU</dt><dd>{row.info.gpu?.name ?? "不可用"}</dd></div>
            <div><dt>API</dt><dd>v{row.info.api}</dd></div><div><dt>服务器 ID</dt><dd title={row.server_id}>{row.server_id}</dd></div>
          </dl>}
          {row.info?.maintenance && <Alert error={row.info.message || "服务器维护中"} />}
          {row.info?.usage && <details><summary>账户配额与用量</summary><pre>{JSON.stringify({ 配额: row.info.user.quotas, 用量: row.info.usage }, null, 2)}</pre></details>}
          <div className="actions"><button disabled={a.working} onClick={() => void test(row.id)}><RefreshCw size={16} />测试连接</button>
            <button onClick={() => setEdit(row)}>编辑</button>
            <button onClick={() => setDiagnostic(row)}>网络诊断</button>
            <button aria-label="删除连接" onClick={() => {
              if (confirm("删除此服务器连接？")) void a.act(async () => { await api("/connections/" + row.id, "DELETE"); await data.reload(); }, "已删除连接");
            }}><Trash2 size={16}/></button></div>
        </div></Panel>)}</div>}
    {diagnostic && <Modal title={"网络诊断 · " + diagnostic.name} close={() => setDiagnostic(null)}>
      <NetworkTest row={diagnostic} />
    </Modal>}
    {edit && <Modal title={edit === true ? "添加服务器" : "编辑服务器"} close={() => setEdit(null)}>
      <ConnectionForm row={edit === true ? undefined : edit} saved={async id => { setEdit(null); await data.reload(); await test(id); }} />
    </Modal>}
  </>;
}

function RootForm({ row, done }: { row?: Row; done: () => Promise<void> }) {
  const mounts = useLoad<string[]>("/mounts", []);
  const a = useAction();
  return <form className="stack" onSubmit={e => {
    e.preventDefault();
    const form = new FormData(e.currentTarget);
    void a.act(async () => {
      await api(row ? "/roots/" + row.id : "/roots", row ? "PUT" : "POST",
        { name: form.get("name"), mount: form.get("mount"), writable: !!form.get("writable") });
      await done();
    });
  }}>
    <Alert error={a.error || mounts.error}/>
    <Field label="显示名称"><input name="name" defaultValue={row?.name} maxLength={100} required /></Field>
    <Field label="容器内 /media 下的相对路径"><input name="mount" defaultValue={row?.mount} list="mounts" readOnly={!!row} required />
      <datalist id="mounts">{mounts.data.map(m => <option key={m} value={m} />)}</datalist></Field>
    <label className="check"><input type="checkbox" name="writable" defaultChecked={!!row?.writable} />允许保存和原位替换</label>
    <button className="primary" disabled={a.working}>保存媒体目录</button>
  </form>;
}

export function ClientSettings({ signedOut }: { signedOut: () => void }) {
  const roots = useLoad<Row[]>("/roots", []);
  const cfg = useLoad<any>("/settings", null);
  const [edit, setEdit] = useState<Row | true | null>(null);
  const a = useAction();
  return <><Header title="设置" subtitle="管理媒体目录、视频预览缓存和本地账户。"/>
    <Alert error={roots.error || cfg.error || a.error} notice={a.notice}/>
    <Panel title="媒体根目录" tools={<button onClick={() => setEdit(true)}><Plus size={16}/>添加目录</button>}>
      {roots.data.length ? <div className="list">{roots.data.map(r => <div key={r.id} className="record">
        <span><strong>{r.name}</strong><small>/media/{r.mount} · {r.writable ? "可写" : "只读"}</small></span>
        <div className="actions"><button onClick={() => setEdit(r)}>编辑</button><button aria-label={"移除 " + r.name} onClick={() => {
          if (confirm("移除此媒体目录配置？")) void a.act(async () => { await api("/roots/" + r.id, "DELETE"); await roots.reload(); }, "已移除媒体目录");
        }}><Trash2 size={16}/></button></div></div>)}</div> : <Empty>没有配置媒体目录。</Empty>}
    </Panel>
    <Panel title="兼容预览缓存"><div className="card-content">
      {cfg.data && <form className="stack narrow" onSubmit={e => {
        e.preventDefault();
        const values = new FormData(e.currentTarget);
        void a.act(async () => {
          await api("/settings", "PUT", { preview_bytes: Math.round(Number(values.get("bytes")) * 2 ** 30),
            preview_ttl: Math.round(Number(values.get("days")) * 86400) }); await cfg.reload();
        }, "已更新预览缓存设置");
      }}>
        <div className="form-grid"><Field label="最大容量（GiB）"><input name="bytes" type="number" min={0.25} step={0.25}
          defaultValue={cfg.data.preview_bytes / 2 ** 30} required /></Field>
        <Field label="保留期（天）"><input name="days" type="number" min={0.01} max={365} step="any"
          defaultValue={cfg.data.preview_ttl / 86400} required /></Field></div>
        <div className="actions"><button disabled={a.working}>保存配置</button><button type="button" onClick={() =>
          void a.act(() => api("/previews", "DELETE"), "已清理可删除的缓存")}>清理缓存</button></div>
      </form>}
    </div></Panel>
    <Panel title="本地账户"><div className="card-content"><PasswordForm done={signedOut}/></div></Panel>
    {edit && <Modal title={edit === true ? "添加媒体根目录" : "编辑媒体根目录"} close={() => setEdit(null)}>
      <RootForm row={edit === true ? undefined : edit} done={async () => { setEdit(null); await roots.reload(); }} /></Modal>}
  </>;
}

function NetworkTest({ row }: { row: Row }) {
  const path = "/connections/" + row.id + "/network";
  const data = useLoad<{ history: Row[]; running: boolean; error?: string }>(path, { history: [], running: false }, 1500);
  const [size, setSize] = useState(16);
  const [route, setRoute] = useState("configured");
  const [count, setCount] = useState(1);
  const a = useAction();
  const matching: Row[] = data.data.history.filter((r: Row) => r.route === route && r.size === size * 2**20);
  const recommendation = (key: string) => {
    if (matching.length < 2) return "完成两种并发的测速后提供建议";
    const peak = Math.max(...matching.map(r => r[key].speed));
    return Math.min(...matching.filter(r => r[key].speed >= peak * .95).map(r => r.connections)) + " 条连接";
  };
  return <div className="stack">
    <Alert error={data.error || a.error || data.data.error}/>
    <div className="form-grid">
      <Field label="每方向数据量"><select value={size} onChange={e => setSize(Number(e.target.value))}>
        <option value={16}>16 MiB</option><option value={64}>64 MiB</option><option value={256}>256 MiB</option>
      </select></Field>
      <Field label="并发连接数"><input type="number" min={1} max={16} value={count} onChange={e => setCount(Number(e.target.value))}/></Field>
      <Field label="链路"><select value={route} onChange={e => setRoute(e.target.value)}><option value="configured">当前配置</option><option value="direct">强制直连</option></select></Field>
    </div>
    <p>预计消耗最多 {size * 2} MiB 测试数据，加上协议开销。测试使用同一个 HTTPS 入口，不读写视频文件。</p>
    <div className="actions">
      <button className="primary" disabled={a.working || data.data.running || count < 1 || count > 16 || !Number.isInteger(count)}
        onClick={() => void a.act(async () => { await api(path, "POST", { size_mib: size, connections: count, route }); await data.reload(); })}>开始测速</button>
      {data.data.running && <button onClick={() => void a.act(async () => { await api(path, "DELETE"); await data.reload(); })}>停止测速</button>}
    </div>
    <p>上传建议 {recommendation("upload")} · 下载建议 {recommendation("download")}</p>
    {matching.map(r => <details key={r.time}><summary>{r.connections} 连接 · 上传 {bytes(r.upload.speed)}/s · 下载 {bytes(r.download.speed)}/s</summary>
      <p>容器默认拥塞控制 {r.namespace_congestion ?? "未知"}</p>
      {[["upload", "上传"], ["download", "下载"]].map(([key, label]) => {
        const d = r[key];
        return <div key={key}><strong>{label}</strong><p>{d.protocol} · 延迟 {Math.round(d.latency_ms)} ms · TCP {d.connect_ms == null ? "未知" : Math.round(d.connect_ms) + " ms"} · TLS {d.tls_ms == null ? "未知" : Math.round(d.tls_ms) + " ms"} · TCP 算法 {d.socket_congestion ?? "未知"}</p>
          <p>{bytes(d.bytes)} · {duration(d.seconds)} · {d.used_proxy ? "配置代理" : d.inherited_proxy ? "继承代理环境" : "直连"}</p>
          <ul>{d.streams.map((part: Row, i: number) => <li key={i}>{bytes(part.bytes / part.seconds)}/s · {bytes(part.bytes)}</li>)}</ul>
          {d.samples.length > 1 && <details><summary>速度采样</summary><p>{d.samples.slice(1).map((point: number[], i: number) =>
            point[0] + "s " + bytes((point[1] - d.samples[i][1]) / (point[0] - d.samples[i][0])) + "/s").join(" · ")}</p></details>}
        </div>;
      })}
    </details>)}
  </div>;
}
