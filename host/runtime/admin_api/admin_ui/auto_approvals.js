import { api } from "./api.js";
import { $, esc, formatUnixTime } from "./helpers.js";

const labels = { approved: "AI decision: approve", left_pending: "Left for your review", no_policy: "No policy found", failed: "Review failed" };
let data = null;
let page = 1;
let outcome = "";
let saving = false;
let editorTrigger = null;

export function autoReviewAnnotation(item) {
  const push = item.kind === "github_push";
  if (item.kind !== "tool" && !push) return "";
  const review = item.auto_review;
  return `<div class="auto-review-note ${review?.outcome === "approved" ? "is-approved" : ""}">
    <div><strong>Auto-approval</strong><span>${esc(review ? labels[review.outcome] : "Not checked yet")}</span>
    ${review ? `<time>${esc(formatUnixTime(review.checked_at))}</time>` : ""}</div>
    ${review && review.outcome !== "no_policy" ? `<p>${esc(review.reason)}</p>` : ""}
    ${review?.approval_error ? `<p>Approval call failed or could not be confirmed: ${esc(review.approval_error)}</p>` : ""}
    ${item.status === "pending" ? `<button class="ghost" data-action="auto-policy" data-tool="${esc(push ? "github" : item.tool_id)}" data-tool-action="${esc(push ? "push" : item.action_id)}">${item.has_auto_policy ? push ? "View" : "Edit" : "Set"} auto-approval policy</button>` : ""}
  </div>`;
}

export async function refreshAutoApprovals() {
  const root = $("auto-approval-page");
  if (!data) root.innerHTML = '<p class="muted">Loading policies and review history...</p>';
  try {
    const response = await api("GET", `/v1/auto-approvals?page=${page}&outcome=${outcome}`);
    data = response;
    page = data.history.page;
    render();
  } catch (error) {
    root.innerHTML = `<div class="approval-empty"><h2>Could not load auto-approval</h2><p>${esc(error.message)}</p><button data-auto-action="refresh">Try again</button></div>`;
  }
}

function clockTime(minute) { return `${String(Math.floor(minute / 60)).padStart(2, "0")}:${String(minute % 60).padStart(2, "0")}`; }
function clockMinute(value) { const [hour, minute] = value.split(":").map(Number); return hour * 60 + minute; }

function toolName(id) { return data?.catalog.find(tool => tool.tool_id === id)?.name || id; }
function actionInfo(toolId, actionId) { return data?.catalog.find(tool => tool.tool_id === toolId)?.actions.find(action => action.id === actionId); }
function actionName(toolId, actionId) { return actionInfo(toolId, actionId)?.name || actionId; }
function requestStatus(row) {
  if (row.kind === "github_push") return { approved: "Push succeeded", failed: "Push failed", rejected: "Denied", pending: "Pending" }[row.status] || row.status;
  return { executed: "Succeeded", failed: "Execution failed", denied: "Denied", approved: "Execution not yet confirmed", pending: "Pending" }[row.status] || row.status;
}
function render() {
  const history = data.history;
  $("auto-approval-page").innerHTML = `
    <div class="auto-schedule"><div><span class="auto-status-dot ${data.available ? "ready" : ""}"></span><strong>${!data.available ? "Auto-approval is off" : data.quiet ? "Scheduled reviews paused" : "Scheduled reviews"}</strong>
    <p>${!data.available ? "Enable OpenAI under Home > Host AI inference to turn on auto-approval. Add an API key there if you have not configured one." : data.next_review_at ? data.next_review_at * 1000 <= Date.now() ? "Review in progress" : `Next review ${esc(formatUnixTime(data.next_review_at))}` : "The next review is being scheduled."}</p></div>
    <div class="auto-schedule-details"><span>Scheduled reviews: 25 to 35 minutes between batches</span><span>Quiet hours ${clockTime(data.settings.sleep_start_minute)} to ${clockTime(data.settings.sleep_end_minute)} UTC</span><span>GPT-6.1 Sol</span></div></div>
    <section class="auto-section" aria-labelledby="auto-sleep-title"><h2 id="auto-sleep-title">Daily sleep window</h2>
    <p class="muted">Scheduled reviews pause for at least 6 hours each day. Immediate reviews run during quiet hours. Times are in UTC and may cross midnight. Reviews already in progress may finish.</p>
    <form id="auto-sleep-form" class="auto-sleep-form"><label>Sleep time (UTC)<input id="auto-sleep-start" type="time" required value="${clockTime(data.settings.sleep_start_minute)}"></label><label>Wake time (UTC)<input id="auto-sleep-end" type="time" required value="${clockTime(data.settings.sleep_end_minute)}"></label><button type="submit">Save sleep times</button><p id="auto-sleep-error" class="error" role="alert"></p></form></section>
    <section class="auto-section" aria-labelledby="auto-policies-title"><div class="auto-section-heading"><div><h2 id="auto-policies-title">Your policies <span class="muted">${data.policies.length}</span></h2><p class="muted">One policy per action. Save to activate, delete to stop.</p></div><button data-auto-action="add">Add policy</button></div>
    ${data.policies.length ? `<div class="auto-policy-list">${data.policies.map(policy => `<button class="auto-policy-row" data-auto-action="edit" data-tool="${esc(policy.tool_id)}" data-tool-action="${esc(policy.action_id)}"><span class="auto-policy-scope"><strong>${esc(toolName(policy.tool_id))}</strong><span>${esc(actionName(policy.tool_id, policy.action_id))}</span></span><span class="auto-policy-excerpt">${esc(policy.instructions)}</span><span class="auto-edit-label">${policy.timing === "immediate" ? "Immediate" : "Scheduled"} · ${actionInfo(policy.tool_id, policy.action_id)?.fixed_instructions ? "View" : "Edit"} <span aria-hidden="true">↗</span></span></button>`).join("")}</div>` : `<div class="auto-empty"><h3>Let routine requests move forward</h3><p>Choose an action and describe what Kern may approve. Everything else stays in your review queue.</p><button class="ghost" data-auto-action="add">Create your first policy</button></div>`}</section>
    <section class="auto-section" aria-labelledby="auto-history-title"><div class="auto-section-heading"><div><h2 id="auto-history-title">Review history</h2><p class="muted">What was checked, the policy used, and what happened.</p></div><label class="auto-filter">Outcome<select id="auto-history-filter">${[["", "All outcomes"], ...Object.entries(labels)].map(([value, label]) => `<option value="${value}"${value === outcome ? " selected" : ""}>${label}</option>`).join("")}</select></label></div>
    ${history.items.length ? `<div class="auto-history-list">${history.items.map(row => `<details class="auto-history-row"><summary><span class="auto-history-title"><span class="auto-outcome ${row.outcome === "approved" ? "is-approved" : ""}">${esc(labels[row.outcome])}</span><strong>${esc(row.summary)}</strong><span class="muted">${esc(toolName(row.tool_id))} · ${esc(actionName(row.tool_id, row.action_id))}</span></span><time>${esc(formatUnixTime(row.checked_at))}</time></summary><div class="auto-history-detail"><p>${esc(row.reason)}</p>${row.policy ? `<h3>Policy at the time of review</h3><p class="auto-policy-text">${esc(row.policy)}</p>${row.model ? `<p class="muted">Reviewed by ${esc(row.model)}</p>` : ""}` : ""}${row.outcome === "approved" ? `<h3>Request status</h3><p>${esc(requestStatus(row))}${row.result ? `: ${esc(row.result)}` : ""}</p>` : ""}${row.approval_error ? `<p>Approval call failed or could not be confirmed: ${esc(row.approval_error)}</p>` : ""}<button class="ghost" data-auto-action="request" data-tool="${esc(row.tool_id)}" data-approval="${esc(row.approval_id)}" data-kind="${esc(row.kind || "tool")}">${row.kind === "github_push" ? "View held push" : "View exact request"}</button><pre class="approval-payload" hidden></pre></div></details>`).join("")}</div>` : `<div class="auto-empty"><h3>${outcome ? "No matching reviews" : "No reviews yet"}</h3><p>${outcome ? "Choose another outcome to browse review history." : "Tool and GitHub push reviews will appear here, including requests left pending."}</p></div>`}
    <nav class="approval-pagination" aria-label="Auto-approval history pages"><span class="muted">${history.total} reviews</span><div><button class="ghost" data-auto-action="page" data-page="${page - 1}"${page <= 1 ? " disabled" : ""}>Previous</button><span>Page ${page} of ${history.pages}</span><button class="ghost" data-auto-action="page" data-page="${page + 1}"${page >= history.pages ? " disabled" : ""}>Next</button></div></nav></section>`;
}

export async function openAutoPolicy(toolId = "", actionId = "") {
  editorTrigger = document.activeElement;
  data = await api("GET", `/v1/auto-approvals?page=${page}&outcome=${outcome}`);
  const dialog = $("auto-policy-dialog");
  dialog.innerHTML = `<form id="auto-policy-form"><div class="auto-section-heading"><div><h2>Auto-approval policy</h2><p id="auto-policy-subtitle" class="muted">Describe when Kern may approve this action.</p></div><button type="button" class="ghost" data-auto-action="close" aria-label="Close policy editor">✕</button></div>
    <div class="auto-policy-selectors"><label>Tool<select id="auto-policy-tool" required><option value="">Choose a tool</option>${data.catalog.map(tool => `<option value="${esc(tool.tool_id)}">${esc(tool.name)}</option>`).join("")}</select></label><label>Action<select id="auto-policy-action" required><option value="">Choose an action</option></select></label></div>
    <label>Review timing<select id="auto-policy-timing"><option value="scheduled">Scheduled</option><option value="immediate">Immediate</option></select></label>
    <p id="auto-action-description" class="muted"></p><label id="auto-policy-label" for="auto-policy-instructions">When may Kern approve automatically?</label><textarea id="auto-policy-instructions" rows="7" maxlength="8000" required placeholder="Allow routine follow-ups from the support account. Leave discounts, attachments and new recipients for my review."></textarea>
    <p id="auto-policy-scope-hint" class="muted auto-editor-hint">Applies to unchecked pending requests and future requests for this action, across accounts unless your instructions restrict them. Each request is checked once, even if you edit the policy.</p>
    <p id="auto-policy-error" class="error" role="alert"></p><div class="auto-editor-footer"><button type="button" class="danger ghost" data-auto-action="delete" id="auto-policy-delete" hidden>Delete policy</button><span></span><button type="button" class="ghost" data-auto-action="close">Cancel</button><button type="submit">Save policy</button></div><p id="auto-policy-timing-hint" class="muted auto-editor-hint">Immediate reviews start when a request is queued, including during quiet hours. Scheduled requests wait for the next scheduled review.</p></form>`;
  $("auto-policy-tool").value = toolId;
  updateActions(actionId);
  if (toolId && actionId) {
    $("auto-policy-tool").disabled = true;
    $("auto-policy-action").disabled = true;
  }
  dialog.showModal();
  $("auto-policy-instructions").focus();
  if ($("auto-policy-instructions").readOnly) {
    $("auto-policy-instructions").setSelectionRange(0, 0);
    $("auto-policy-instructions").scrollTop = 0;
  }
}

function updateActions(selected = "") {
  const tool = data.catalog.find(tool => tool.tool_id === $("auto-policy-tool").value);
  $("auto-policy-action").innerHTML = '<option value="">Choose an action</option>' + (tool?.actions || []).map(action => `<option value="${esc(action.id)}">${esc(action.name || action.id)}${data.policies.some(p => p.tool_id === tool.tool_id && p.action_id === action.id) ? " (policy exists)" : ""}</option>`).join("");
  $("auto-policy-action").value = selected;
  loadPolicy();
}
function editorBody() { return { tool_id: $("auto-policy-tool").value, action_id: $("auto-policy-action").value, timing: $("auto-policy-timing").value, instructions: $("auto-policy-instructions").value }; }
function loadPolicy() {
  const body = editorBody();
  const policy = data.policies.find(p => p.tool_id === body.tool_id && p.action_id === body.action_id);
  const action = actionInfo(body.tool_id, body.action_id);
  const fixed = Boolean(action?.fixed_instructions);
  $("auto-policy-instructions").value = action?.fixed_instructions || policy?.instructions || "";
  $("auto-policy-timing").disabled = fixed;
  $("auto-policy-timing").value = fixed ? "immediate" : policy?.timing || "scheduled";
  $("auto-policy-instructions").readOnly = fixed;
  $("auto-policy-subtitle").textContent = fixed ? "Save this fixed policy to activate GitHub push reviews." : "Describe when Kern may approve this action.";
  $("auto-policy-label").textContent = fixed ? "Fixed review policy (read-only)" : "When may Kern approve automatically?";
  $("auto-policy-scope-hint").textContent = fixed
    ? "Fixed review policy. Kern sends the diff and full before/after contents of changed .github/ files to OpenAI through its credential redactor. Each held push is checked once. Suspicion or review failure leaves it pending for you."
    : "Applies to unchecked pending requests and future requests for this action, across accounts unless your instructions restrict them. Each request is checked once, even if you edit the policy.";
  $("auto-policy-delete").hidden = !policy;
  $("auto-action-description").textContent = data.catalog.find(t => t.tool_id === body.tool_id)?.actions.find(a => a.id === body.action_id)?.description || "";
}
function editorBusy(value) {
  saving = value;
  $("auto-policy-dialog").querySelectorAll("button, textarea").forEach(node => { node.disabled = value; });
}
async function savePolicy(remove = false) {
  if (saving) return;
  if (!remove && !$("auto-policy-form").reportValidity()) return;
  if (remove && !confirm("Delete this policy? Pending and future requests for this action will need manual approval.")) return;
  editorBusy(true);
  try {
    const body = editorBody();
    if (remove) { delete body.instructions; delete body.timing; }
    await api(remove ? "DELETE" : "PUT", "/v1/auto-approvals/policy", body);
    $("auto-policy-dialog").close();
    document.dispatchEvent(new CustomEvent("auto-policy-saved"));
  } catch (error) { $("auto-policy-error").textContent = error.message; }
  finally { editorBusy(false); }
}

async function saveSleepTimes(form) {
  const start = clockMinute($("auto-sleep-start").value);
  const end = clockMinute($("auto-sleep-end").value);
  const error = $("auto-sleep-error");
  error.textContent = "";
  if ((end - start + 1440) % 1440 < 360) {
    error.textContent = "Sleep must last at least 6 hours; sleep and wake times must differ.";
    return;
  }
  const button = form.querySelector("button");
  button.disabled = true;
  try {
    await api("PUT", "/v1/auto-approvals/settings", { sleep_start_minute: start, sleep_end_minute: end });
    await refreshAutoApprovals();
    $("approval-feedback").textContent = "Sleep times saved.";
  } catch (failure) { error.textContent = failure.message; }
  finally { button.disabled = false; }
}

document.addEventListener("submit", event => {
  if (event.target.id === "auto-sleep-form") {
    event.preventDefault();
    saveSleepTimes(event.target);
    return;
  }
  if (event.target.id !== "auto-policy-form") return;
  event.preventDefault();
  savePolicy();
});
document.addEventListener("change", event => {
  if (event.target.id === "auto-policy-tool") updateActions();
  if (event.target.id === "auto-policy-action") loadPolicy();
  if (event.target.id === "auto-history-filter") { outcome = event.target.value; page = 1; refreshAutoApprovals(); }
});
document.addEventListener("click", async event => {
  const button = event.target.closest("[data-auto-action]");
  if (!button || button.disabled) return;
  try {
    switch (button.dataset.autoAction) {
      case "refresh": return refreshAutoApprovals();
      case "add": return await openAutoPolicy();
      case "edit": return await openAutoPolicy(button.dataset.tool, button.dataset.toolAction);
      case "page": page = Number(button.dataset.page); return refreshAutoApprovals();
      case "close": $("auto-policy-dialog").close(); editorTrigger?.focus(); return;
      case "delete": return savePolicy(true);
      case "request": {
        const pre = button.nextElementSibling;
        pre.hidden = false;
        pre.textContent = "Loading request...";
        if (button.dataset.kind === "github_push") {
          const row = data.history.items.find(item => item.approval_id === button.dataset.approval);
          pre.textContent = JSON.stringify(row.request, null, 2);
          return;
        }
        const response = await api("GET", `/v1/tools/${encodeURIComponent(button.dataset.tool)}/approvals/${encodeURIComponent(button.dataset.approval)}`);
        pre.textContent = JSON.stringify(response.approval.payload, null, 2);
        return;
      }
    }
  } catch (error) {
    if ($("auto-policy-dialog").open) $("auto-policy-error").textContent = error.message;
    else $("approval-feedback").textContent = error.message;
  }
});

document.addEventListener("cancel", event => {
  if (event.target.id === "auto-policy-dialog" && saving) event.preventDefault();
}, true);
