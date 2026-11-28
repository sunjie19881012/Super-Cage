export function agentAccountsPath(agentId, { workspace = "", forceRefresh = false } = {}) {
  const params = new URLSearchParams();
  if (workspace) params.set("workspace", workspace);
  if (forceRefresh) params.set("refresh", "1");
  const qs = params.toString() ? `?${params.toString()}` : "";
  return `/agent-clis/${encodeURIComponent(agentId)}/accounts${qs}`;
}

// Monotonic request sequencer shared between load() and mutate() so an
// in-flight GET can never overwrite a newer POST mutation response.
export function createAgentAccountsSequencer() {
  let current = 0;
  let activeMutations = 0;
  return {
    begin() {
      current += 1;
      return current;
    },
    beginMutation() {
      current += 1;
      activeMutations += 1;
      return current;
    },
    endMutation() {
      activeMutations = Math.max(0, activeMutations - 1);
      return activeMutations > 0;
    },
    isCurrent(ticket) {
      return ticket === current;
    },
    invalidate() {
      current += 1;
    },
  };
}

// A local npm pack file: the browser's file input on the desktop and in a
// portal alike, streamed to the guest by the package route (64 MB at most).
export const AGENT_PACKAGE_LIMIT = 64 << 20;

export function agentPackagePath(agentId, name) {
  return `/agent-clis/${encodeURIComponent(agentId)}/package?name=${encodeURIComponent(name)}`;
}

export function agentPackageProblem(file) {
  if (!file) return "请选择安装包";
  if (!/\.tgz$/i.test(file.name || "")) return "请选择 npm pack 生成的 .tgz 安装包";
  if (!file.size) return "安装包是空文件";
  if (file.size > AGENT_PACKAGE_LIMIT) return "安装包不能超过 64 MB";
  return "";
}

// The guest's pin (runtime.pinned_sha256) is the only record of a local package.
export function agentInstallSource(runtime) {
  const sha = typeof runtime?.pinned_sha256 === "string" ? runtime.pinned_sha256 : "";
  if (!/^[a-f0-9]{64}$/.test(sha)) return { local: false, sha: "", label: "官方源", version: "" };
  return { local: true, sha, label: `本地包 · ${sha.slice(0, 8)}`, version: runtime.pinned_version || "" };
}

// 重新登录 starts the sign-in that created the account (pi's Google sign-in).
export function agentReloginMode(account) {
  return typeof account?.provider_login === "string" ? account.provider_login : "";
}
