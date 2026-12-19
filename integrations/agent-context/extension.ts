// Native PI/OMP extension. Render the four JSON literals when installing.
// Only Node built-ins; no MCP calls, model calls, persisted messages or writes.
import { spawn } from "node:child_process";

const TOOL = "__BATON_TOOL__";
const PYTHON = "__BATON_PYTHON__";
const SCRIPT = "__BATON_SCRIPT__";
const WRAPPER = "__BATON_WRAPPER__";
const TYPE = "agent-baton/startup-context/v1";
const LIMIT = 65536;

export function readSnapshot(payload, timeoutMs = 2500) {
  return new Promise((resolve) => {
    let output = "", settled = false, child, timer;
    const finish = (value) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      resolve(value);
    };
    try {
      const hasWrapper = Boolean(WRAPPER) && !WRAPPER.startsWith("__");
      const cmd = hasWrapper ? WRAPPER : PYTHON;
      const args = hasWrapper ? [PYTHON, "-I", SCRIPT, "--tool", TOOL] : ["-I", SCRIPT, "--tool", TOOL];
      child = spawn(cmd, args, {
        stdio: ["pipe", "pipe", "ignore"],
      });
      timer = setTimeout(() => { child.kill("SIGKILL"); finish(null); }, timeoutMs);
      child.on("error", () => finish(null));
      child.stdin.on("error", () => {});
      child.stdout.setEncoding("utf8");
      child.stdout.on("data", (data) => {
        output += data;
        if (output.length > LIMIT) { child.kill("SIGKILL"); finish(null); }
      });
      child.on("close", (code) => {
        if (settled) return;
        try {
          const value = code === 0 ? JSON.parse(output) : null;
          finish(value && value.tool === TOOL && value.model_writeback === false &&
            typeof value.instructions === "string" && typeof value.context === "string" &&
            ["ready", "unavailable"].includes(value.status) ? value : null);
        } catch { finish(null); }
      });
      child.stdin.end(JSON.stringify(payload));
    } catch { if (child) child.kill("SIGKILL"); finish(null); }
  });
}

function identity(ctx) {
  let session = "";
  try { session = ctx.sessionManager?.getSessionId?.() ?? ""; } catch {}
  return { cwd: ctx.cwd, session_id: session };
}
function isSubagent(ctx) { return ctx.agent?.kind === "sub"; }

export default function batonContext(pi) {
  let snapshot = null, bound = "", generation = 0;
  const invalidate = () => {
    snapshot = null; bound = "";
    return ++generation;
  };
  const load = async (ctx) => {
    const token = invalidate();
    const payload = identity(ctx);
    const key = JSON.stringify(payload);
    const value = await readSnapshot(payload);
    if (token !== generation) return false;
    snapshot = value; bound = key;
    try {
      if (ctx.hasUI) ctx.ui.setStatus("baton-context",
        value?.status === "ready" ? `BATON: ${value.count} memories · read-only` : "BATON: unavailable · read-only");
    } catch { /* UI failures must not prevent a user turn. */ }
    return true;
  };
  pi.on("session_start", async (_event, ctx) => {
    if (!isSubagent(ctx)) await load(ctx);
  });
  pi.on("before_agent_start", async (event, ctx) => {
    if (isSubagent(ctx)) return;
    if (event.reason === "revive") {
      // OMP still sends context events on this turn, even for the same session.
      invalidate();
      return;
    }
    if (!await load(ctx)) return;
    const rules = snapshot?.instructions ??
      `[BATON / ${TOOL}] Context unavailable; explicitly recall in the current project before substantive work. Only explicitly remember verified reusable facts with the correct tool, stable key and scope. No automatic model writeback or semantic activation.`;
    // PI uses a string. Current OMP uses string[]. Preserve both contracts.
    if (Array.isArray(event.systemPrompt)) return { systemPrompt: [...event.systemPrompt, rules] };
    if (typeof event.systemPrompt === "string") return { systemPrompt: event.systemPrompt + "\n\n" + rules };
  });
  pi.on("context", (event, ctx) => {
    if (isSubagent(ctx)) return;
    // Never mutate event.messages or save a custom message to session history.
    const messages = event.messages.filter((m) => !(m.role === "custom" && m.customType === TYPE));
    if (snapshot && bound === JSON.stringify(identity(ctx))) {
      messages.unshift({ role: "custom", customType: TYPE, content: snapshot.context,
        display: false, timestamp: 0 });
    }
    return { messages };
  });
}
