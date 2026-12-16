// Mattdaemon Browser Agent - rules engine.
//
// This is the control win: every command passes through here before it reaches
// the browser. Owned by us, versioned in the repo - not a black box.
//
// M1 ships the structure and the checks; M2 wires enforcement into the bridge
// (approval prompts, kill switch) and the audit surface on the board.

export const MODES = ["ask", "follow_plan", "autopilot"];

// Buttons/links whose name suggests an irreversible or outbound action.
const DESTRUCTIVE = /\b(delete|remove|trash|discard|send|publish|pay|buy|purchase|checkout|confirm|submit|unsubscribe|deactivate|cancel account|transfer)\b/i;

export function defaultPolicy() {
  return {
    mode: "ask",              // ask | follow_plan | autopilot
    allowDomains: [],          // empty = all allowed (tighten per deployment)
    blockDomains: [],
    paused: false,             // kill switch
    dryRun: false,             // check + log + report, but never touch the page
    approvalMode: "auto",      // auto | deny | file | telegram  (see approvals.mjs)
    approvalTimeoutMs: 120000
  };
}

function domainOf(url) {
  try { return new URL(url).hostname.replace(/^www\./, ""); } catch { return ""; }
}

// Returns { allow, needsApproval, reason }.
export function checkCommand(cmd, policy, ctx = {}) {
  if (policy.paused) {
    return { allow: false, needsApproval: false, reason: "agent_paused" };
  }

  // Domain gating for anything that acts on a page.
  const url = cmd.url || ctx.currentUrl || "";
  const host = domainOf(url);
  if (host) {
    if (policy.blockDomains.some(d => host === d || host.endsWith("." + d))) {
      return { allow: false, needsApproval: false, reason: `domain_blocked:${host}` };
    }
    if (policy.allowDomains.length && !policy.allowDomains.some(d => host === d || host.endsWith("." + d))) {
      // Not blocked outright - surfaced for approval so a new site can be
      // allowed on the fly (approver decides; "deny" mode refuses it).
      return { allow: true, needsApproval: true, reason: `domain_not_allowlisted:${host}` };
    }
  }

  // Destructive-action gate: a click/type whose target name looks dangerous.
  const ACTS = ["click", "type", "click_sel", "type_sel", "mouse_click", "drag", "key", "insert_text", "upload", "set_value"];
  const name = cmd.name || cmd.targetName || "";
  if (ACTS.includes(cmd.type) && DESTRUCTIVE.test(name)) {
    if (policy.mode === "autopilot") {
      return { allow: true, needsApproval: false, reason: `destructive_autopilot:${name}` };
    }
    return { allow: true, needsApproval: true, reason: `destructive_action:${name}` };
  }

  // Uploading local files hands them to the site: always a human decision
  // outside autopilot, whatever the button is called.
  if (cmd.type === "close_tab" && cmd.force && policy.mode !== "autopilot") {
    return { allow: true, needsApproval: true, reason: "close_user_tab" };
  }
  if ((cmd.type === "upload" || cmd.type === "drop_files") && policy.mode !== "autopilot") {
    return { allow: true, needsApproval: true, reason: `upload_files:${(cmd.files || []).length}` };
  }

  // Default per mode.
  if (policy.mode === "ask" && (ACTS.includes(cmd.type) || cmd.type === "navigate" || cmd.type === "new_tab" || cmd.type === "paste" || cmd.type === "paste_clip" || cmd.type === "cut")) {
    return { allow: true, needsApproval: true, reason: "mode_ask" };
  }
  return { allow: true, needsApproval: false, reason: "ok" };
}
