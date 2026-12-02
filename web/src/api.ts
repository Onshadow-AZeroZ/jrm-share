export const admin = /^\/admin\/?$/.test(location.pathname);
export const prefix = "/api/v1/" + (admin ? "admin" : "local");
let csrf = "";

export type Account = { username: string; csrf: string };
export type Params = Record<string, string | number | boolean | null>;
export type Row = { id: string; [key: string]: any };

export async function api<T = any>(path: string, method = "GET", body?: unknown): Promise<T> {
  const res = await fetch(prefix + path, {
    method,
    credentials: "same-origin",
    headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  if (!res.ok) {
    if (res.status === 401 && !["/login", "/session"].includes(path)) window.dispatchEvent(new Event("jrm-logout"));
    const error = await res.json().catch(() => null);
    const detail = error?.detail;
    const fields = Array.isArray(detail?.fields) ? "（" + detail.fields.join("、") + "）" : "";
    throw new Error((detail?.message ?? "请求失败，HTTP " + res.status) + fields);
  }
  if (res.headers.get("Content-Type")?.includes("text/csv")) return await res.text() as T;
  const data = await res.json();
  if (path === "/login" || path === "/session" || (path === "/setup" && method === "POST")) csrf = data.csrf;
  if (path === "/logout" || path === "/password") csrf = "";
  return data;
}

export function query(path: string, values: Record<string, string | number | boolean | undefined>) {
  const p = new URLSearchParams();
  Object.entries(values).forEach(([key, value]) => {
    if (value !== undefined && value !== "") p.set(key, String(value));
  });
  return p.size ? path + "?" + p.toString() : path;
}

export const phases: Record<string, string> = {
  LOCAL_PENDING: "本地等待", REMOTE_QUEUED: "远程排队", WAITING_RESOURCES: "等待资源",
  WAITING_UPLOAD_PERMISSION: "等待上传许可", UPLOAD_AUTHORIZED: "已预约上传",
  UPLOADING: "上传中", VERIFYING_INPUT: "校验输入", WAITING_GPU: "等待 GPU", QUEUED: "等待 GPU",
  PROCESSING: "Jasna 处理中", RUNNING: "Jasna 处理中", VERIFYING_OUTPUT: "验证成果",
  WAITING_DOWNLOAD: "等待下载", RESULT_READY: "成果可下载", DOWNLOADING: "下载中",
  VERIFYING_RESULT: "校验下载", AWAITING_REVIEW: "待验收", APPROVED: "已通过", REJECTED: "已拒绝",
  SAVING: "保存成果", COMPLETED: "已完成", FAILED: "失败", CANCELED: "已取消", EXPIRED: "已过期",
  ACKNOWLEDGED: "已确认接收", CLEANED: "已清理", UNPROCESSED: "未处理",
};
export const reasons: Record<string, string> = {
  UPLOAD_LEASE_EXPIRED: "上传许可过期，等待重新预约",
  GPU_TIME_LIMIT: "已达到 GPU 执行时限或账户配额", JASNA_EXIT: "Jasna 返回非零退出状态",
  INPUT_HASH: "上传文件大小或 SHA-256 不匹配", INPUT_OR_PROFILE_INVALID: "输入视频或能力快照无法验证",
  OUTPUT_INVALID: "Jasna 成果无法通过视频验收检查", WORKSPACE_MISSING: "服务器临时文件丢失",
  WORKER_INTERRUPTED: "处理期间 Worker 重启，请检查后重试", EXECUTION_INTERRUPTED: "处理被运行环境中断",
  RESULT_DISCARDED: "管理员已删除远程成果", RESULT_EXPIRED: "远程成果已过期", QUEUE_EXPIRED: "远程排队已过期",
  DISK_LOW: "服务端剩余空间不足", PARAMETERS: "能力定义、参数或模型权限已变化",
  UPLOAD_QUOTA: "上传流量配额不足", CANCELED: "任务已取消",
};

export function bytes(value?: number) {
  if (value == null) return "—";
  const u = ["B", "KiB", "MiB", "GiB", "TiB", "PiB"];
  const i = value > 0 ? Math.min(u.length - 1, Math.floor(Math.log(value) / Math.log(1024))) : 0;
  return `${(value / 1024 ** i).toLocaleString("zh-CN", { maximumFractionDigits: 1 })} ${u[i]}`;
}
export function date(value?: number) {
  return value ? new Date(value * 1000).toLocaleString("zh-CN", { hour12: false }) : "—";
}
export function duration(value?: number) {
  if (value == null) return "未知";
  const sec = Math.max(0, Math.round(value));
  return sec >= 3600 ? `${Math.floor(sec / 3600)} 小时 ${Math.floor(sec % 3600 / 60)} 分`
    : sec >= 60 ? `${Math.floor(sec / 60)} 分 ${sec % 60} 秒` : `${sec} 秒`;
}
