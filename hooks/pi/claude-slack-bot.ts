/**
 * Bridge extension for the pi coding agent: mirrors the session into Matrix
 * through the claude-slack-bot daemon (http://127.0.0.1:$SLACKBOT_PORT/event).
 *
 *   session_start        -> "start", then "name" when the session already has one
 *                           (`pi --name X`, or a resumed named session)
 *   input                -> "prompt"; `rn NAME` renames the session instead and
 *                           never reaches the model
 *   session_info_changed -> "name" (`/name X`, or the `rn` above)
 *   /rename [name]       -> alias for native /name (sets or shows the session name)
 *   message_end          -> "thinking" for the model's reasoning (skipping redacted parts),
 *                           "response" for assistant text, "error" for a failed turn
 *   session_shutdown     -> "end" (not on /reload, which keeps the same session)
 *
 * A sandbox that starts pi in its own pid namespace sets SLACKBOT_AGENT_PID to a
 * process the daemon can see; the daemon uses it to notice that the session ended.
 *
 * Only interactive sessions (`ctx.mode === "tui"`) are mirrored: Matrix replies
 * are typed into the pane, so a print (`pi -p`), JSON (subagents) or RPC run
 * would open a thread nobody can answer.
 *
 * pi has no transcript the daemon tails, so prompts and responses carry their
 * text. Posts never throw: a stopped daemon must not break the agent.
 */
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

const PORT = process.env.SLACKBOT_PORT || "8787";
const URL = `http://127.0.0.1:${PORT}/event`;
const AGENT_PID = Number(process.env.SLACKBOT_AGENT_PID) || process.pid;
const RENAME = /^(?:rn|[/#!$](?:rn|rename|register))\s+(\S+)\s*$/;

type Ctx = { cwd: string; mode: string; sessionManager: { getSessionId(): string } };

export default function (pi: ExtensionAPI) {
  // Posts are chained so the daemon sees prompt, response and end in order.
  let queue: Promise<boolean> = Promise.resolve(true);

  function post(kind: string, ctx: Ctx, extra: Record<string, unknown> = {}): Promise<boolean> {
    if (ctx.mode !== "tui") return Promise.resolve(false);
    const event = {
      v: 1,
      kind,
      agent: "pi",
      session_id: ctx.sessionManager.getSessionId(),
      cwd: ctx.cwd,
      zellij_session: process.env.ZELLIJ_SESSION_NAME || "",
      zellij_pane_id: process.env.ZELLIJ_PANE_ID || "",
      cc_pid: AGENT_PID,
      ...extra,
    };
    queue = queue.then(async () => {
      try {
        const res = await fetch(URL, {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify(event),
          signal: AbortSignal.timeout(2000),
        });
        return res.ok;
      } catch {
        return false;
      }
    });
    return queue;
  }

  pi.on("session_start", async (_event, ctx) => {
    await post("start", ctx, { resumed: false });
    const name = pi.getSessionName();
    if (name) await post("name", ctx, { name });
  });

  pi.on("session_info_changed", async (event, ctx) => {
    if (event.name) await post("name", ctx, { name: event.name });
  });

  pi.registerCommand("rename", {
    description: "Set or show the session name (alias for /name)",
    handler: async (args, ctx) => {
      const name = args.trim();
      if (name) pi.setSessionName(name);
      if (ctx.hasUI) {
        ctx.ui.notify(`Session name: ${pi.getSessionName() || "(unnamed)"}`, "info");
      }
    },
  });

  pi.on("input", async (event, ctx) => {
    const rename = RENAME.exec(event.text.trim());
    if (rename) {
      // Fires session_info_changed, which posts the name.
      pi.setSessionName(rename[1]);
      if (ctx.hasUI) ctx.ui.notify(`Renamed Matrix thread to ${rename[1]}`, "info");
      return { action: "handled" };
    }
    if (event.text.trim()) void post("prompt", ctx, { text: event.text });
    return { action: "continue" };
  });

  pi.on("message_end", async (event, ctx) => {
    const message = event.message;
    if (message.role !== "assistant") return;
    const thinking = message.content
      .flatMap((part) => (part.type === "thinking" && !part.redacted ? [part.thinking] : []))
      .join("\n\n")
      .trim();
    if (thinking) void post("thinking", ctx, { text: thinking });
    const text = message.content
      .filter((part) => part.type === "text")
      .map((part) => part.text)
      .join("\n")
      .trim();
    if (text) void post("response", ctx, { text });
    if (message.stopReason === "error" && message.errorMessage) {
      void post("error", ctx, { text: message.errorMessage });
    }
  });

  pi.on("session_shutdown", async (event, ctx) => {
    if (event.reason !== "reload") await post("end", ctx);
  });
}
