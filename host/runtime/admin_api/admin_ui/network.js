// Focused Home integration detail: the active network policy (managed
// integrations and manual domain rules), the GitHub write-repository list
// with per-repository audits, and the GitHub credential controls.

import { api } from "./api.js";
import { $, badge, bedrockUsage, claudeUsage, codexUsage, esc, formatTokenCount, formatUnixTime, inlineMessage, objectValue, providerRuntime, providerRuntimes, replaceIntegrationRows, runtimeLabel, RUNTIME_PROVIDERS, setHtml } from "./helpers.js";
import { providerAccounts, refreshHealth, refreshProviderAccounts, runtimeRecords } from "./health.js";
import { HOST_INFERENCE_INTEGRATIONS, MANAGED_INTEGRATIONS } from "./integration_catalog.js";

const GITHUB_REPO_INPUT_RE = /^([a-z0-9](?:[a-z0-9-]{0,37}[a-z0-9])?)\/([a-z0-9._-]{1,100})$/;
// The Agent runtimes group in render order.
const INFERENCE_INTEGRATIONS = ["openai", "claude", "xai", "bedrock"];
const BEDROCK_INTEGRATION = "bedrock";
const XAI_INTEGRATION = "xai";
const CONFIGURED_VALUE_PLACEHOLDER = "••••••••";
// Must match SUPPORTED_REGIONS in host/network_integrations/bedrock/manifest.py.
const BEDROCK_REGIONS = ["us-east-1", "us-east-2", "us-west-2"];

let activeNetworkPolicy = {"network_integrations": {}};
let expandedGithubRepoAudits = new Set();
let latestGithubAudits = [];
let bedrockCredentialMetadata = { connected: false };
let xaiVideoStorage = { configured: false };
let hostInferenceProviders = new Map();

function selectedIntegrationId() {
  return $("panel-network").dataset.guide || "";
}

export function selectIntegrationDetail(guideId) {
  $("panel-network").dataset.guide = guideId || "";
  applyIntegrationDetailSelection();
}

export function applyIntegrationDetailSelection() {
  const selected = selectedIntegrationId();
  for (const row of document.querySelectorAll("#panel-network .integration-row[data-integration]")) {
    const visible = row.dataset.integration === selected;
    row.hidden = !visible;
    if (visible) {
      row.classList.add("expanded");
      const details = row.querySelector(".integration-details");
      if (details) details.hidden = false;
    }
  }
  for (const row of document.querySelectorAll("#panel-network .integration-row[data-tool-row]")) {
    const visible = `tool:${row.dataset.toolRow}` === selected;
    row.hidden = !visible;
    if (visible) {
      row.classList.add("expanded");
      const details = row.querySelector(".integration-details");
      if (details) details.hidden = false;
    }
  }
  for (const group of document.querySelectorAll("#panel-network .network-group")) {
    group.hidden = !group.querySelector(".integration-row:not([hidden])");
  }
}

export function renderHomeManagedStatuses() {
  const integrations = objectValue(activeNetworkPolicy.network_integrations);
  for (const [name] of Object.entries(MANAGED_INTEGRATIONS)) {
    const status = document.querySelector(`[data-home-integration-status="${name}"]`);
    if (!status) continue;
    const enabled = objectValue(integrations[name]).enabled === true;
    status.className = `status ${enabled ? "active" : "disabled"}`;
    status.textContent = enabled ? "enabled" : "disabled";
  }
  const custom = document.querySelector('[data-home-integration-status="custom_domain"]');
  if (custom) {
    const count = Object.keys(customDomains(activeNetworkPolicy)).length;
    custom.className = `status ${count ? "active" : "disabled"}`;
    custom.textContent = count ? `${count} enabled` : "none enabled";
  }
  for (const [guideId, guide] of Object.entries(HOST_INFERENCE_INTEGRATIONS)) {
    const status = document.querySelector(`[data-home-integration-status="${guideId}"]`);
    if (!status) continue;
    const provider = hostInferenceProviders.get(guide.provider);
    const enabled = provider?.enabled === true;
    status.className = `status ${enabled ? "active" : "disabled"}`;
    status.textContent = enabled ? "enabled" : "disabled";
  }
  document.dispatchEvent(new CustomEvent("kern-home-integration-statuses-updated"));
}

export function setBedrockCredentialMetadata(value) {
  bedrockCredentialMetadata = value && typeof value === "object" ? value : { connected: false };
  const accessKeyInput = $(`bedrock-access-key-id-${BEDROCK_INTEGRATION}`);
  const secretKeyInput = $(`bedrock-secret-access-key-${BEDROCK_INTEGRATION}`);
  if (accessKeyInput) {
    accessKeyInput.placeholder = bedrockCredentialMetadata.connected
      ? CONFIGURED_VALUE_PLACEHOLDER : "Access key id (AKIA...)";
  }
  if (secretKeyInput) {
    secretKeyInput.placeholder = bedrockCredentialMetadata.connected
      ? CONFIGURED_VALUE_PLACEHOLDER : "Secret access key";
  }
}

function policyMessage(integration, message, isError) {
  const node = document.querySelector(`[data-integration-message="${integration}"]`);
  inlineMessage(node, message, isError);
}

export async function loadPolicy() {
  const [response, storage, hostInference] = await Promise.all([
    api("GET", "/v1/network/policy"),
    api("GET", "/v1/network-tools/xai-video-storage"),
    api("GET", "/v1/host-inference/providers"),
  ]);
  xaiVideoStorage = storage;
  hostInferenceProviders = new Map((hostInference.providers || []).map(provider => [provider.provider, provider]));
  activeNetworkPolicy = normalizePolicy(response.network_controls);
  renderNetworkControls();
  loadGithubCredential().catch(() => {});
}

function normalizePolicy(policy) {
  const integrations = objectValue(policy && policy.network_integrations);
  return {"network_integrations": JSON.parse(JSON.stringify(integrations))};
}

function customDomains(policy) {
  return objectValue(objectValue(objectValue(policy.network_integrations).custom).domains);
}

function clonePolicy(policy) {
  return normalizePolicy(JSON.parse(JSON.stringify(policy || {})));
}

function renderNetworkControls() {
  renderManagedIntegrations();
  renderHostInferenceIntegrations();
  renderGithubRepos();
  renderDomainRules();
  renderHomeManagedStatuses();
  applyIntegrationDetailSelection();
}

// Every edit control mutates a clone of the live policy and publishes it
// immediately: there is no proposal state, each integration and each domain
// rule is managed on its own, and the backend PUT validates and applies the
// whole policy atomically.
async function publishPolicy(integration, mutate, message) {
  const draft = clonePolicy(activeNetworkPolicy);
  mutate(draft);
  policyMessage(integration, "");
  try {
    const response = await api("PUT", "/v1/network/policy", draft);
    activeNetworkPolicy = normalizePolicy(response.network_controls);
    renderNetworkControls();
    policyMessage(integration, message);
    loadGithubCredential().catch(() => {});
    // Runtime states change with the policy; reflect that now, not at the next poll.
    refreshHealth().catch(() => {});
    refreshProviderAccounts().catch(() => {});
  } catch (error) { policyMessage(integration, error.message, true); }
}

function renderManagedIntegrations() {
  const managed = objectValue(activeNetworkPolicy.network_integrations);
  // Park the expansion node outside the list before the innerHTML swap below
  // would destroy it (it was moved under the GitHub details on the previous
  // render).
  const expansion = $("github-expansion");
  const toolContainer = $("tools");
  if (expansion.closest(".integration-row")) toolContainer.after(expansion);
  const integrations = Object.entries(MANAGED_INTEGRATIONS)
    .sort(([, left], [, right]) => left.label.localeCompare(right.label, undefined, { sensitivity: "base" }));
  const renderRows = entries => entries.map(([name, meta]) => {
    const enabled = objectValue(managed[name]).enabled === true;
    const expanded = selectedIntegrationId() === name;
    return `
      <section class="integration-row" data-integration="${esc(name)}">
        <div class="integration-summary">
          <div class="integration-title">
            <h2>${esc(meta.label)}</h2>
            <div class="integration-subtitle">${esc(meta.summary)}</div>
          </div>
          <span class="status-chips">
            ${badge(enabled ? "enabled" : "disabled")}
            ${INFERENCE_INTEGRATIONS.includes(name) ? `<span data-provider-status="${esc(name)}"></span>` : ""}
          </span>
          <span class="integration-actions">
            <span class="seg">
              <button data-action="enable-integration" data-integration="${esc(name)}"${enabled ? " disabled" : ""}>Enable</button>
              <button data-action="disable-integration" data-integration="${esc(name)}"${enabled ? "" : " disabled"}>Disable</button>
            </span>
          </span>
        </div>
        <p class="inline-message integration-row-message" data-integration-message="${esc(name)}" role="status" aria-live="polite"></p>
        <div class="integration-details" data-integration-details="${esc(name)}"${expanded ? "" : " hidden"}>
          ${integrationDetailsHtml(name, enabled)}
        </div>
      </section>`;
  }).join("");
  const byName = new Map(integrations);
  const inference = INFERENCE_INTEGRATIONS.map(name => [name, byName.get(name)]);
  const managedTools = integrations.filter(([name]) => !INFERENCE_INTEGRATIONS.includes(name));
  setHtml($("agent-runtime-integrations"), renderRows(inference));
  replaceIntegrationRows(toolContainer, "[data-integration]", renderRows(managedTools));
  renderIntegrationAccounts();
  // The write-repository list and audits render in the GitHub details area:
  // the static #github-expansion node (its input keeps state across
  // re-renders) moves under the freshly rendered card.
  const githubDetails = document.querySelector('.integration-details[data-integration-details="github"]');
  if (githubDetails) githubDetails.append(expansion);
  expansion.hidden = selectedIntegrationId() !== "github" || objectValue(managed.github).enabled !== true;
  applyIntegrationDetailSelection();
}

function renderHostInferenceIntegrations() {
  const rows = Object.entries(HOST_INFERENCE_INTEGRATIONS).map(([guideId, guide]) => {
    const provider = hostInferenceProviders.get(guide.provider) || {
      provider: guide.provider,
      enabled: false,
      configured: false,
      features: {},
    };
    const featureSettings = (guide.featureSettings || []).map(feature => `
      <label class="field checkbox-row">
        <input type="checkbox" data-host-inference-feature="${esc(feature.key)}" data-provider="${esc(provider.provider)}"${provider.features?.[feature.key] === true ? " checked" : ""}>
        <span><strong>${esc(feature.label)}</strong>${feature.description ? `<span class="muted">${esc(feature.description)}</span>` : ""}</span>
      </label>`).join("");
    const capabilities = (guide.capabilities || []).map(capability => `
      <p><strong>${esc(capability.name)}</strong>${capability.description ? `: ${esc(capability.description)}` : ""}</p>`).join("");
    const featureCard = capabilities || featureSettings ? `
          <div class="detail-card">
            <div class="detail-card-head"><h3>Features</h3></div>
            ${capabilities}
            ${featureSettings}
          </div>` : "";
    const expanded = selectedIntegrationId() === guideId;
    return `
      <section class="integration-row" data-integration="${esc(guideId)}">
        <div class="integration-summary">
          <div class="integration-title">
            <h2>${esc(guide.label)}</h2>
            <div class="integration-subtitle">${esc(guide.summary)}</div>
          </div>
          <span class="status-chips">
            ${badge(provider.enabled ? "enabled" : "disabled")}
            ${provider.enabled && !provider.configured ? `<span class="status">API key not set</span>` : ""}
          </span>
          <span class="integration-actions">
            <span class="seg">
              <button data-action="enable-host-inference-provider" data-provider="${esc(provider.provider)}"${provider.enabled ? " disabled" : ""}>Enable</button>
              <button data-action="disable-host-inference-provider" data-provider="${esc(provider.provider)}"${provider.enabled ? "" : " disabled"}>Disable</button>
            </span>
          </span>
        </div>
        <p class="inline-message integration-row-message" data-integration-message="${esc(guideId)}" role="status" aria-live="polite"></p>
        <div class="integration-details"${expanded ? "" : " hidden"}>
          <div class="detail-card">
            <div class="detail-card-head">
              <h3>Host connection</h3>
              <span class="actions">
                ${provider.configured ? `<button class="danger ghost sm" data-action="clear-host-inference-provider" data-provider="${esc(provider.provider)}">Remove API key</button>` : ""}
              </span>
            </div>
            <p class="muted">The API key is encrypted in host state. Agents cannot read it or use this connection.</p>
            <div class="field">
              <label class="field-label" for="host-inference-key-${esc(provider.provider)}">${esc(guide.apiKeyLabel || "API key")} ${provider.configured ? `<span class="status active">set</span>` : `<span class="status">not set</span>`}</label>
              ${provider.configured ? `<span class="muted">Enter a new key to replace the saved one.</span>` : ""}
              <input id="host-inference-key-${esc(provider.provider)}" type="password" autocomplete="off" placeholder="${esc(provider.configured ? CONFIGURED_VALUE_PLACEHOLDER : guide.apiKeyPlaceholder || "API key")}">
            </div>
            <div class="actions">
              <button class="primary sm" data-action="save-host-inference-provider" data-provider="${esc(provider.provider)}">Save API key</button>
            </div>
          </div>
          ${featureCard}
        </div>
      </section>`;
  }).join("");
  setHtml($("host-ai-inference-integrations"), rows);
  applyIntegrationDetailSelection();
}

export async function saveHostInferenceProvider(provider) {
  const entry = Object.entries(HOST_INFERENCE_INTEGRATIONS).find(([, guide]) => guide.provider === provider);
  if (!entry) return;
  const [guideId, guide] = entry;
  const keyInput = $(`host-inference-key-${provider}`);
  const apiKey = (keyInput?.value || "").trim();
  if (!apiKey) {
    policyMessage(guideId, `Enter a ${guide.apiKeyLabel || "API key"} to save.`, true);
    return;
  }
  const body = { api_key: apiKey };
  if ((guide.featureSettings || []).length) {
    body.features = Object.fromEntries((guide.featureSettings || []).map(feature => {
      const input = document.querySelector(`[data-host-inference-feature="${feature.key}"][data-provider="${provider}"]`);
      return [feature.key, input?.checked === true];
    }));
  }
  try {
    const response = await api("PUT", `/v1/host-inference/providers/${provider}`, body);
    hostInferenceProviders.set(provider, response.provider);
    if (keyInput) keyInput.value = "";
    renderNetworkControls();
    policyMessage(guideId, `${guide.apiKeyLabel || "API key"} saved.`);
  } catch (error) {
    policyMessage(guideId, error.message, true);
  }
}

export async function setHostInferenceProviderEnabled(provider, enabled) {
  const current = hostInferenceProviders.get(provider);
  if (!current) return;
  const entry = Object.entries(HOST_INFERENCE_INTEGRATIONS).find(([, guide]) => guide.provider === provider);
  if (!entry) return;
  const [guideId, guide] = entry;
  const body = { enabled };
  if ((guide.featureSettings || []).length) {
    body.features = Object.fromEntries(
      guide.featureSettings.map(feature => [feature.key, current.features?.[feature.key] === true]),
    );
  }
  try {
    const response = await api("PUT", `/v1/host-inference/providers/${provider}`, body);
    hostInferenceProviders.set(provider, response.provider);
    renderNetworkControls();
    const needsKey = enabled && !response.provider?.configured;
    policyMessage(guideId, `${guide.label} ${enabled ? "enabled" : "disabled"}.${needsKey ? ` Save the ${guide.apiKeyLabel || "API key"} to start using it.` : ""}`);
  } catch (error) {
    policyMessage(guideId, error.message, true);
  }
}

export async function enableHostInferenceProvider(provider) {
  return setHostInferenceProviderEnabled(provider, true);
}

export async function disableHostInferenceProvider(provider) {
  return setHostInferenceProviderEnabled(provider, false);
}

export async function clearHostInferenceProvider(provider) {
  const entry = Object.entries(HOST_INFERENCE_INTEGRATIONS).find(([, guide]) => guide.provider === provider);
  if (!entry) return;
  const [guideId, guide] = entry;
  if (!confirm(`Remove the ${guide.apiKeyLabel || "API key"}? Host features will stop using this provider.`)) return;
  try {
    const response = await api("DELETE", `/v1/host-inference/providers/${provider}`);
    hostInferenceProviders.set(provider, response.provider);
    renderNetworkControls();
    policyMessage(guideId, `${guide.apiKeyLabel || "API key"} removed.`);
  } catch (error) {
    policyMessage(guideId, error.message, true);
  }
}

function integrationDetailsHtml(name, enabled) {
  if (name === BEDROCK_INTEGRATION) {
    const region = bedrockCredentialMetadata.region || "us-east-1";
    const accountCard = `
      <div class="detail-card">
        <div class="detail-card-head"><h3>AWS Bedrock connection</h3></div>
        <div class="integration-account" data-provider="${esc(name)}"></div>
        <div class="bedrock-credential-form">
          <input id="bedrock-access-key-id-${esc(name)}" type="text" placeholder="${bedrockCredentialMetadata.connected ? CONFIGURED_VALUE_PLACEHOLDER : "Access key id (AKIA...)"}" autocomplete="off" spellcheck="false">
          <input id="bedrock-secret-access-key-${esc(name)}" type="password" placeholder="${bedrockCredentialMetadata.connected ? CONFIGURED_VALUE_PLACEHOLDER : "Secret access key"}" autocomplete="off">
          <label class="bedrock-region-field" for="bedrock-region-${esc(name)}">
            <span>Region</span>
            <select id="bedrock-region-${esc(name)}">
              ${BEDROCK_REGIONS.map(value => `<option value="${esc(value)}"${value === region ? " selected" : ""}>${esc(value)}</option>`).join("")}
            </select>
          </label>
          <button class="primary sm" data-action="connect-bedrock-credentials" data-integration="${esc(name)}">Connect</button>
        </div>
      </div>`;
    return accountCard;
  }
  if (name === "openai" || name === "claude" || name === "xai") {
    const accountCard = runtime => `
      <div class="detail-card">
        <div class="detail-card-head"><h3>${name === "claude" ? "Account" : esc(runtimeLabel(runtime))}</h3></div>
        <div class="integration-account" data-provider="${esc(name)}" data-runtime="${esc(runtime)}"></div>
        <div class="provider-oauth" data-provider-oauth="${esc(runtime)}"></div>
      </div>`;
    const accountCards = providerRuntimes(name).map(accountCard).join("");
    // Claude offers a web-search toggle; xAI deliberately does not, because
    // Grok's server-side search has no shape this host can allow.
    if (name === "claude" && enabled) return `${accountCards}${webSearchCard(name)}`;
    return name === "xai" ? `${accountCards}${xaiVideoStorageCard(enabled)}` : accountCards;
  }
  if (name === "github") {
    return `
      <p class="muted">All GitHub reads are allowed for public repositories, and private repositories the token reaches. Pushes and mutating API writes are scoped to the write repositories configured below.</p>
      ${enabled ? "" : `<p class="muted">Enable GitHub to manage write repositories.</p>`}`;
  }
  return `<p class="muted">No additional settings for this integration.</p>`;
}

// Filled in place on every accounts poll so the enclosing integration row
// and its controls are never re-rendered by the poll. Only
// nodes carrying data-provider belong to the OpenAI/Claude rows; the tool
// rows reuse the .integration-account layout for their own connection line
// and must not be overwritten here.
export function renderIntegrationAccounts() {
  for (const node of document.querySelectorAll("[data-provider-status]")) {
    const provider = node.dataset.providerStatus;
    const enabled = objectValue(objectValue(activeNetworkPolicy.network_integrations)[provider]).enabled === true;
    if (!enabled) {
      setHtml(node, "");
      continue;
    }
    const accounts = providerAccounts().filter(entry => entry.provider === provider);
    const runtimes = providerRuntimes(provider);
    const records = runtimes.filter(runtime => accounts.find(entry => entry.agent_runtime === runtime)?.enabled !== false).map(runtime => {
      const account = accounts.find(entry => entry.agent_runtime === runtime) || accounts[0] || {};
      return runtimeRecords().find(entry => entry.type === runtime) || { status: account.status || "loading" };
    });
    const activeCount = records.filter(record => record.status === "active").length;
    const activeAccount = accounts.find(account => account.status === "active") || {};
    const identity = provider === BEDROCK_INTEGRATION
      ? (activeAccount.arn || activeAccount.account_id)
      : (activeAccount.email || activeAccount.account_id);
    const status = records.find(record => record.status === "error")?.status
      || records.find(record => record.status === "awaiting_login")?.status
      || records.find(record => record.status !== "active")?.status
      || records[0]?.status
      || "not-connected";
    const partialStatus = {
      error: "connection error",
      awaiting_login: "login required",
      loading: "checking connection",
    }[status] || "not connected";
    setHtml(node, activeCount === records.length
      ? activeCount === 1 && identity
        ? `<span class="status active">connected: <span class="chip-label">${esc(identity)}</span></span>`
        : `<span class="status active">${activeCount} connected</span>`
      : activeCount
        ? `<span class="status ${esc(status)}">${activeCount} of ${records.length} connected &middot; ${partialStatus}</span>`
      : status === "awaiting_login"
        ? `<span class="status awaiting_login">${provider === BEDROCK_INTEGRATION ? "credentials required" : "login required"}</span>`
        : badge(status));
  }
  for (const node of document.querySelectorAll(".integration-account[data-provider]")) {
    const provider = node.dataset.provider;
    const runtime = node.dataset.runtime || providerRuntime(provider);
    const account = providerAccounts().find(entry => (
      entry.provider === provider
      && (provider === BEDROCK_INTEGRATION || entry.agent_runtime === runtime)
    )) || {};
    const runtimeLabel = RUNTIME_PROVIDERS[runtime].label;
    const record = account.enabled === false ? { status: "deactivated" }
      : runtimeRecords().find(entry => entry.type === runtime) || { status: account.status || "loading" };
    const providerEnabled = objectValue(objectValue(activeNetworkPolicy.network_integrations)[provider]).enabled === true;
    const enabled = providerEnabled && account.enabled !== false;
    const optionalAccount = providerRuntimes(provider).indexOf(runtime) > 0;
    const accountToggle = optionalAccount
      ? `<button class="sm" data-action="toggle-runtime-account" data-runtime="${esc(runtime)}" data-enabled="${account.enabled === false}">${account.enabled === false ? "Enable account" : "Disable account"}</button>`
      : "";
    const identity = provider === BEDROCK_INTEGRATION
      ? (account.arn || account.account_id)
      : (account.email || account.account_id);
    const linked = provider === BEDROCK_INTEGRATION ? bedrockCredentialMetadata.connected : Boolean(identity);
    const privacy = account.data_training;
    const privacyStatus = privacy?.allowed === true ? "Data training is enabled."
      : privacy?.allowed === false ? "Data training is off." : "Data training status has not been verified yet.";
    const privacyStale = privacy && (account.status !== "active" || privacy.attempted_at !== privacy.checked_at);
    const privacyHelp = privacy?.allowed === true
      ? provider === XAI_INTEGRATION
        ? "Open /privacy in Grok to opt out of coding-data training."
        : "Open /privacy-settings in Claude Code to turn off model improvement."
      : "";
    const privacyHtml = enabled && privacy ? `<p class="training-privacy${privacy.allowed === true ? " training-enabled" : " muted"}">${privacyStatus} ${privacyHelp}${privacyStale && typeof privacy.allowed === "boolean" ? " Last confirmed setting; the latest setting could not be verified." : ""}</p>` : "";
    const summary = !enabled && !linked && provider !== BEDROCK_INTEGRATION
      ? ""
      : record.status === "active" && identity
        ? `Connected account: <span class="connection-identity">${esc(identity)}</span> &middot; this account is allowed through the proxy.`
        : identity
          ? `Linked account: <span class="connection-identity">${esc(identity)}</span> &middot; ${account.enabled === false ? "enable this account to reconnect it." : provider === BEDROCK_INTEGRATION ? "enable Bedrock to activate Hermes." : "sign in again to reconnect it."}`
          : provider === BEDROCK_INTEGRATION && bedrockCredentialMetadata.connected
            ? `AWS credential stored: <span class="connection-identity">${esc(bedrockCredentialMetadata.access_key_id || "linked")}</span>. Enable Bedrock to activate Hermes.`
            : provider === BEDROCK_INTEGRATION
              ? "No AWS credential stored yet. Connect a dedicated IAM access key; ensure it has at least these permissions: bedrock:InvokeModel and bedrock:InvokeModelWithResponseStream (required IAM policy). The operator key never enters an agent process."
            : "No account linked yet. The first login links the account it signs in to and allows it through the proxy.";
    const guidance = record.status === "error"
      ? `<p class="provider-error">${esc(record.error_message || "The last runtime check failed.")}</p>`
      : account.enabled === false
        ? `<p class="muted">Enable this account to sign in or resume using it. Kern skips its connection and usage checks.</p>`
      : !enabled
        ? provider === BEDROCK_INTEGRATION
          ? bedrockCredentialMetadata.connected
            ? `<p class="muted">The validated credential remains stored. Enable AWS Bedrock to make Hermes available.</p>`
            : ""
          : `<p class="muted">Enable ${esc(MANAGED_INTEGRATIONS[provider].label)} access before starting a login.</p>`
        : "";
    const canLogin = provider !== BEDROCK_INTEGRATION && enabled && (record.status === "awaiting_login" || record.status === "error");
    const usageDisplay = account.enabled === false ? "" : providerUsageBox(provider, account);
    setHtml(node, `
      ${summary ? `<p class="connection-summary">${summary}</p>` : ""}
      ${privacyHtml}
      ${usageDisplay}
      ${guidance}
      <span class="provider-account-actions">
        ${optionalAccount && providerEnabled ? badge(record.status) : ""}
        ${accountToggle}
        ${canLogin ? `<button class="sm" data-action="start-login" data-runtime="${esc(runtime)}">Start ${esc(runtimeLabel)} login</button>` : ""}
        ${(provider === BEDROCK_INTEGRATION ? bedrockCredentialMetadata.connected : identity) ? `<button class="ghost sm" data-action="reset-linked-account" data-runtime="${esc(runtime)}">${provider === BEDROCK_INTEGRATION ? "Disconnect AWS" : "Disconnect"}</button>` : ""}
      </span>`);
    const oauth = document.querySelector(`[data-provider-oauth="${runtime}"]`);
    if (oauth && (record.status === "active" || !enabled)) setHtml(oauth, "");
  }
}

function bedrockBillingMetadata(account) {
  const box = bedrockUsageBox(account);
  return box ? `<div class="bedrock-usage-boxes">${box}</div>` : "";
}

function bedrockUsageBox(account) {
  const usage = bedrockUsage(account);
  if (!usage) return "";
  const tokenParts = [
    `${formatTokenCount(usage.inputTokens)} input tokens (of which cached: ${formatTokenCount(usage.cacheReadTokens)})`,
    `${formatTokenCount(usage.outputTokens)} output tokens`,
  ];
  const unmetered = usage.requests - usage.meteredRequests;
  const caveatHtml = unmetered > 0
    ? `<span class="bedrock-usage-caveat">${esc(`${unmetered} of ${usage.requests} requests unmetered`)}</span>`
    : "";
  return `
    <span class="bedrock-usage-box" role="group" aria-label="${esc(`Month-to-date estimate ${usage.cost}; ${tokenParts.join(", ")}; ${usage.requests} requests`)}">
      <span class="bedrock-usage-cost">MTD est. <strong>${esc(usage.cost)}</strong></span>
      <span class="bedrock-usage-tokens">${esc(tokenParts.join(" · "))} · ${esc(String(usage.requests))} req</span>
      ${caveatHtml}
    </span>`;
}

// Label a Codex rate-limit window by its duration — a 5-hour and a weekly
// window — matching the runtime summary toolbar, which identifies windows by
// duration rather than primary/secondary position. Falls back to a derived
// label, then to the positional name, so a window is never dropped.
function codexWindowLabel(mins, fallback) {
  const n = Number(mins);
  if (n === 300) return "5h";
  if (n === 10080) return "weekly";
  if (Number.isFinite(n) && n > 0) {
    if (n % 1440 === 0) return `${n / 1440}d`;
    if (n % 60 === 0) return `${n / 60}h`;
    return `${n}m`;
  }
  return fallback;
}

function codexUsageBox(account) {
  const usage = codexUsage(account);
  if (!usage) return "";
  const parts = [];
  // Show each window by its duration (5h, weekly), so the integration bar reads
  // as an expanded version of the toolbar box rather than exposing raw
  // primary/secondary positions.
  for (const [window, fallback] of [[usage.primary, "primary"], [usage.secondary, "secondary"]]) {
    if (Number.isFinite(window.usedPercent)) {
      parts.push(`${window.usedPercent}% ${codexWindowLabel(window.windowDurationMins, fallback)}`);
    }
  }
  // Credits info - only show when credits data is present
  let creditsInfo = "";
  if (usage.credits) {
    if (usage.credits.unlimited) {
      creditsInfo = "unlimited";
    } else if (usage.credits.hasCredits && Number.isFinite(usage.credits.balance)) {
      creditsInfo = `$${usage.credits.balance.toFixed(2)} credits`;
    } else if (usage.credits.hasCreditsExplicitlyFalse) {
      creditsInfo = "no credits";
    }
  }
  const ariaLabel = `Rate limit usage: ${parts.join(", ")}${creditsInfo ? `; ${creditsInfo}` : ""}`;
  return `
    <span class="bedrock-usage-box provider-usage-box" role="group" aria-label="${esc(ariaLabel)}">
      <span class="bedrock-usage-tokens">${esc(parts.join(" · "))}</span>
      ${creditsInfo ? `<span class="bedrock-usage-cost">${esc(creditsInfo)}</span>` : ""}
    </span>`;
}

function claudeUsageBox(account) {
  const usage = claudeUsage(account);
  if (!usage) return "";
  const parts = [];
  // Session usage is most relevant for current activity
  if (Number.isFinite(usage.currentSession.usedPercent)) {
    parts.push(`${usage.currentSession.usedPercent}% session`);
  }
  if (Number.isFinite(usage.weekly.usedPercent)) {
    parts.push(`${usage.weekly.usedPercent}% weekly`);
  }
  if (Number.isFinite(usage.fableWeekly.usedPercent)) {
    parts.push(`${usage.fableWeekly.usedPercent}% Fable`);
  }
  if (!parts.length) return "";
  const ariaLabel = `Usage: ${parts.join(", ")}`;
  return `
    <span class="bedrock-usage-box provider-usage-box" role="group" aria-label="${esc(ariaLabel)}">
      <span class="bedrock-usage-tokens">${esc(parts.join(" · "))}</span>
    </span>`;
}

function providerUsageBox(provider, account) {
  if (provider === "openai") {
    const box = codexUsageBox(account);
    return box ? `<div class="bedrock-usage-boxes">${box}</div>` : "";
  }
  if (provider === "claude") {
    const box = claudeUsageBox(account);
    return box ? `<div class="bedrock-usage-boxes">${box}</div>` : "";
  }
  if (provider === "bedrock") {
    return bedrockBillingMetadata(account);
  }
  return "";
}

export async function resetLinkedAccount(runtime) {
  const provider = RUNTIME_PROVIDERS[runtime]?.provider;
  if (!provider) return;
  const label = MANAGED_INTEGRATIONS[provider] ? MANAGED_INTEGRATIONS[provider].label : provider;
  const sharedBedrock = provider === BEDROCK_INTEGRATION;
  const message = sharedBedrock
    ? "Disconnect the AWS Bedrock account? This fails running Hermes tasks and clears its credential. Hermes cannot reach Bedrock until credentials are connected again."
    : `Disconnect the linked ${label} account? This clears local ${label} auth and fails running tasks that use it. The agent cannot reach ${label} until a new login links an account.`;
  if (!confirm(message)) return;
  try {
    if (sharedBedrock) {
      await api("DELETE", "/v1/agent-runtime/bedrock-credentials");
    } else {
      await api("POST", "/v1/agent-runtime/reset-linked-account", { "agent_runtime": runtime });
    }
    policyMessage(provider, sharedBedrock ? "AWS Bedrock account disconnected." : `${label} account disconnected.`);
    await refreshProviderAccounts();
    await refreshHealth();
  } catch (error) { policyMessage(provider, error.message, true); }
}

export async function setRuntimeAccountEnabled(runtime, enabled) {
  const provider = RUNTIME_PROVIDERS[runtime].provider;
  if (!enabled && !confirm(`Disable ${runtimeLabel(runtime)}? This stops its running work. Its linked account and credentials stay saved.`)) return;
  try {
    await api("PUT", "/v1/agent-runtime/account-enabled", { agent_runtime: runtime, enabled });
    await refreshProviderAccounts();
    await refreshHealth();
    policyMessage(provider, `${runtimeLabel(runtime)} ${enabled ? "enabled" : "disabled"}.`);
  } catch (error) { policyMessage(provider, error.message, true); }
}

export async function setIntegrationEnabled(name, enabled) {
  const label = MANAGED_INTEGRATIONS[name].label;
  const affectedRuntimes = providerRuntimes(name).map(runtimeLabel).join(" and ");
  const dropsRepositories = !enabled && name === "github" && githubRepositories(activeNetworkPolicy).length > 0;
  // Disabling re-publishes the policy, which cuts the integration off from any
  // agent work already running against it. Name every affected runtime when
  // the integration is an inference provider.
  const disclosure = affectedRuntimes
    ? `This immediately fails any running ${affectedRuntimes} work, which loses its ${label} access mid-task.`
    : `This immediately fails any running agent work that is using ${label}.`;
  const prompt = dropsRepositories
    ? `Disable the ${label} integration and remove its write repositories? ${disclosure}`
    : `Disable the ${label} integration for the agent right now? ${disclosure}`;
  if (!enabled && !confirm(prompt)) return;
  await publishPolicy(name, policy => {
    const managed = policy.network_integrations;
    // A disabled integration carries no other state: disabling GitHub also
    // removes its write repositories (the stored credential stays).
    const value = enabled ? { ...objectValue(managed[name]), "enabled": true } : { "enabled": false };
    // GitHub workflow changes and direct default-branch updates are safety
    // boundaries. The .github gate is explicit here; main protection is the
    // policy's default unless the operator stores an explicit false.
    if (enabled && name === "github") value.require_dot_github_approval = true;
    managed[name] = value;
  }, `${MANAGED_INTEGRATIONS[name].label} ${enabled ? "enabled" : "disabled"}.`);
}

export async function connectBedrockCredentials(name) {
  if (name !== BEDROCK_INTEGRATION) return;
  const accessKeyId = ($(`bedrock-access-key-id-${name}`)?.value || "").trim();
  const secretAccessKey = ($(`bedrock-secret-access-key-${name}`)?.value || "").trim();
  const region = ($(`bedrock-region-${name}`)?.value || "").trim();
  if (!accessKeyId || !secretAccessKey || !BEDROCK_REGIONS.includes(region)) {
    policyMessage(name, "Enter the access key id, secret access key, and region.", true);
    return;
  }
  try {
    await api("POST", "/v1/agent-runtime/bedrock-credentials", {
      "access_key_id": accessKeyId,
      "secret_access_key": secretAccessKey,
      "region": region,
    });
    const accessInput = $(`bedrock-access-key-id-${name}`);
    const secretInput = $(`bedrock-secret-access-key-${name}`);
    if (accessInput) accessInput.value = "";
    if (secretInput) secretInput.value = "";
    policyMessage(name, "AWS credential accepted.", false);
    await refreshProviderAccounts();
    await refreshHealth();
  } catch (error) { policyMessage(name, error.message, true); }
}

// Server-side web search is one operator decision with the same shape for
// every provider that offers it: off by default, and enforced at the proxy
// rather than trusted to the harness. Only the off-box disclosure differs.
const WEB_SEARCH_DISCLOSURE = {
  claude: {
    offBox: "Anthropic's server-side web search runs off-box: the query and surrounding context go to Anthropic and its search partners.",
    enabled: "Enabled — Claude Code can run server-side web searches.",
  },
};

function webSearchCard(provider) {
  const webSearch = objectValue(objectValue(activeNetworkPolicy.network_integrations)[provider]).web_search === true;
  const copy = WEB_SEARCH_DISCLOSURE[provider];
  return `
      <div class="detail-card">
        <div class="detail-card-head">
          <h3>Web search</h3>
          <span class="seg">
            <button data-action="enable-web-search" data-provider="${esc(provider)}"${webSearch ? " disabled" : ""}>Enable</button>
            <button data-action="disable-web-search" data-provider="${esc(provider)}"${webSearch ? "" : " disabled"}>Disable</button>
          </span>
        </div>
        <p class="muted">${esc(copy.offBox)}</p>
        <span class="muted">${webSearch ? esc(copy.enabled) : "Disabled — Kern rejects requests that declare server-side web search before they reach the provider. Normal inference remains available."}</span>
      </div>`;
}

export async function setProviderWebSearch(provider, webSearch) {
  const label = MANAGED_INTEGRATIONS[provider].label;
  await publishPolicy(provider, policy => {
    const managed = policy.network_integrations;
    const value = { ...objectValue(managed[provider]), "enabled": true };
    if (webSearch) value.web_search = true; else delete value.web_search;
    managed[provider] = value;
  }, `${label} web search ${webSearch ? "enabled" : "disabled"}.`);
}

function githubRepositories(policy) {
  const github = objectValue(objectValue(policy.network_integrations).github);
  return Array.isArray(github.write_repositories) ? github.write_repositories : [];
}

function githubRequireApproval(policy) {
  return objectValue(objectValue(policy.network_integrations).github).require_dot_github_approval === true;
}

function githubBlocksDirectMainPushes(policy) {
  const github = objectValue(objectValue(policy.network_integrations).github);
  return github.enabled === true && github.block_direct_main_pushes !== false;
}

function githubIntegrationObject(enabled, writeRepositories, requireApproval, blockMainPushes) {
  const value = { "enabled": enabled === true, "write_repositories": writeRepositories };
  if (requireApproval) value.require_dot_github_approval = true;
  if (!blockMainPushes) value.block_direct_main_pushes = false;
  return value;
}

function renderGithubRepos() {
  const managed = objectValue(activeNetworkPolicy.network_integrations);
  const enabled = objectValue(managed.github).enabled === true;
  $("github-repo").disabled = !enabled;
  const addButton = document.querySelector('[data-action="add-github-repo"]');
  if (addButton) addButton.disabled = !enabled;
  renderGithubMainPushProtection();
  renderGithubApproval();
  const repositories = githubRepositories(activeNetworkPolicy);
  if (!repositories.length) {
    setHtml($("github-repos"), `<p class="muted">No write repositories configured. The agent can read any public repository, and any private repository the token reaches; add a repository here to also allow push and API writes to it.</p>`);
    return;
  }
  const audits = new Map(latestGithubAudits.map(audit => [`${audit.owner}/${audit.repo}`, audit]));
  setHtml($("github-repos"), repositories.map(repo => {
    const key = `${repo.owner}/${repo.repo}`;
    const name = `${esc(repo.owner)}/${esc(repo.repo)}`;
    const summary = repoAuditSummary(audits.get(key));
    const expanded = expandedGithubRepoAudits.has(key);
    return `
      <div class="repo-entry">
        <div class="repo-head">
          <button class="ghost sm icon-button repo-audit-toggle integration-chevron" data-action="toggle-github-repo-audit" data-repo-key="${esc(key)}" aria-label="Toggle repository audit details for ${name}" aria-expanded="${expanded}">
            <svg width="16" height="16" viewBox="0 0 20 20" aria-hidden="true"><path d="m7.5 4.5 5 5.5-5 5.5" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>
          </button>
          <span class="mono">${name}</span>
          ${statusBadge(summary.kind, summary.label)}
          <button class="ghost sm repo-remove" data-action="remove-github-repo" data-owner="${esc(repo.owner)}" data-repo="${esc(repo.repo)}">Remove</button>
        </div>
        ${expanded ? `<div class="repo-audit-details">${repoAuditDetailsHtml(audits.get(key))}</div>` : ""}
      </div>`;
  }).join(""));
}

function statusBadge(kind, label) {
  return `<span class="status ${esc(kind)}">${esc(label)}</span>`;
}

function repoAuditSummary(audit) {
  if (!audit) return { kind: "warning", label: "1 warning" };
  const warnings = Array.isArray(audit.warnings) ? audit.warnings : [];
  if (warnings.length) {
    return {
      kind: warnings.some(warning => warning.severity === "critical") ? "critical" : "warning",
      label: `${warnings.length} warning${warnings.length === 1 ? "" : "s"}`,
    };
  }
  if (audit.error || !audit.audited_at) return { kind: "warning", label: "1 warning" };
  return { kind: "ok", label: "no warnings" };
}

function repoAuditDetailsHtml(audit) {
  if (!audit) return `<div class="audit-banner warning">Repository audit status is unavailable; Kern has not verified this write target yet.</div>`;
  const warnings = Array.isArray(audit.warnings) ? audit.warnings : [];
  if (warnings.length) return warnings.map(warning => `
    <div class="audit-banner ${warning.severity === "critical" ? "critical" : "warning"}">${esc(warning.message)}</div>`).join("");
  if (audit.error) return `<div class="audit-banner warning">audit failed — ${esc(audit.error)}</div>`;
  if (!audit.audited_at) return `<div class="audit-banner warning">Repository audit has not run yet; Kern has not verified this write target.</div>`;
  return `<div class="audit-banner ok">no warnings</div>`;
}

export function toggleGithubRepoAudit(key) {
  if (expandedGithubRepoAudits.has(key)) {
    expandedGithubRepoAudits.delete(key);
  } else {
    expandedGithubRepoAudits.add(key);
  }
  renderGithubRepos();
}

export async function addGithubRepo() {
  const managed = objectValue(activeNetworkPolicy.network_integrations);
  if (objectValue(managed.github).enabled !== true) {
    policyMessage("github", "Enable the GitHub integration before adding write repositories.", true);
    return;
  }
  const input = $("github-repo").value.trim().toLowerCase().replace(/\.git$/, "");
  const match = GITHUB_REPO_INPUT_RE.exec(input);
  if (!match) { policyMessage("github", "Enter a GitHub repository as owner/repo.", true); return; }
  const entry = {"owner": match[1], "repo": match[2]};
  await publishPolicy("github", policy => {
    const managed = policy.network_integrations;
    const github = objectValue(managed.github);
    const remaining = githubRepositories(policy).filter(repo =>
      !(objectValue(repo).owner === entry.owner && objectValue(repo).repo === entry.repo));
    remaining.push(entry);
    managed.github = githubIntegrationObject(
      github.enabled === true,
      remaining,
      githubRequireApproval(policy),
      githubBlocksDirectMainPushes(policy),
    );
  }, `Write repository ${entry.owner}/${entry.repo} saved.`);
  $("github-repo").value = "";
}

export async function removeGithubRepo(owner, repo) {
  if (!confirm(`Remove ${owner}/${repo} from the GitHub write repositories?`)) return;
  await publishPolicy("github", policy => {
    const managed = policy.network_integrations;
    const github = objectValue(managed.github);
    const remaining = githubRepositories(policy).filter(entry =>
      !(objectValue(entry).owner === owner && objectValue(entry).repo === repo));
    managed.github = githubIntegrationObject(
      github.enabled === true,
      remaining,
      githubRequireApproval(policy),
      githubBlocksDirectMainPushes(policy),
    );
  }, `Write repository ${owner}/${repo} removed.`);
}

function renderGithubMainPushProtection() {
  const managed = objectValue(activeNetworkPolicy.network_integrations);
  const enabled = objectValue(managed.github).enabled === true;
  const blocked = githubBlocksDirectMainPushes(activeNetworkPolicy);
  const status = $("github-block-main-pushes-status");
  if (status) {
    status.textContent = !enabled
      ? "Enable the GitHub integration first."
      : blocked
        ? "Enabled — direct pushes to main are blocked."
        : "Disabled — direct pushes to main can reach GitHub.";
  }
  const enableButton = document.querySelector('[data-action="enable-github-block-main-pushes"]');
  const disableButton = document.querySelector('[data-action="disable-github-block-main-pushes"]');
  if (enableButton) {
    enableButton.disabled = !enabled || blocked;
    enableButton.textContent = enabled && blocked ? "Enabled" : "Enable";
  }
  if (disableButton) {
    disableButton.disabled = !enabled || !blocked;
    disableButton.textContent = enabled && !blocked ? "Disabled" : "Disable";
  }
}

export async function setGithubBlockMainPushes(blockMainPushes) {
  const managed = objectValue(activeNetworkPolicy.network_integrations);
  if (objectValue(managed.github).enabled !== true) {
    policyMessage("github", "Enable the GitHub integration before changing main push protection.", true);
    return;
  }
  await publishPolicy("github", policy => {
    const managed = policy.network_integrations;
    const github = objectValue(managed.github);
    managed.github = githubIntegrationObject(
      github.enabled === true,
      githubRepositories(policy),
      githubRequireApproval(policy),
      blockMainPushes,
    );
  }, `Direct pushes to main ${blockMainPushes ? "blocked" : "allowed"}.`);
}

function renderGithubApproval() {
  const managed = objectValue(activeNetworkPolicy.network_integrations);
  const enabled = objectValue(managed.github).enabled === true;
  const required = githubRequireApproval(activeNetworkPolicy);
  const status = $("github-require-approval-status");
  if (status) {
    status.textContent = !enabled
      ? "Enable the GitHub integration first."
      : required
        ? "Enabled — .github pushes are held for approval."
        : "Disabled — .github pushes reach GitHub directly.";
  }
  const enableButton = document.querySelector('[data-action="enable-github-require-approval"]');
  const disableButton = document.querySelector('[data-action="disable-github-require-approval"]');
  if (enableButton) {
    enableButton.disabled = !enabled || required;
    enableButton.textContent = enabled && required ? "Enabled" : "Enable";
  }
  if (disableButton) {
    disableButton.disabled = !enabled || !required;
    disableButton.textContent = enabled && !required ? "Disabled" : "Disable";
  }
}

export async function setGithubRequireApproval(requireApproval) {
  const managed = objectValue(activeNetworkPolicy.network_integrations);
  if (objectValue(managed.github).enabled !== true) {
    policyMessage("github", "Enable the GitHub integration before changing .github push approval.", true);
    return;
  }
  await publishPolicy("github", policy => {
    const managed = policy.network_integrations;
    const github = objectValue(managed.github);
    managed.github = githubIntegrationObject(
      github.enabled === true,
      githubRepositories(policy),
      requireApproval,
      githubBlocksDirectMainPushes(policy),
    );
  }, `.github push approval ${requireApproval ? "enabled" : "disabled"}.`);
}

export function toggleGithubCredentialMode() {
  const app = $("github-credential-mode").value === "app";
  $("github-token").hidden = app;
  $("github-app-fields").hidden = !app;
}

let githubCredentials = {};
let githubLoadSequence = 0;

function githubCredentialPath() {
  const scope = $("github-credential-scope").value;
  return "/v1/network-tools/github-credential" + (scope ? "/" + scope : "");
}

function renderGithubCredentials(metadata) {
  githubCredentials = metadata;
  const select = $("github-credential-scope");
  const selected = select.value;
  const active = githubRepositories(activeNetworkPolicy).map(item => `${item.owner}/${item.repo}`);
  const overrides = metadata.repository_credentials || {};
  select.replaceChildren(new Option("Default for GitHub", ""));
  for (const scope of new Set([...active, ...Object.keys(overrides), ...(selected ? [selected] : [])])) {
    const detail = !active.includes(scope) ? "inactive" : overrides[scope]?.mode === "app"
      ? "GitHub App" : overrides[scope] ? "PAT" : "uses default";
    select.add(new Option(`${scope} (${detail})`, scope));
  }
  select.value = selected;
  renderGithubCredentialStatus();
  renderGithubAudit(metadata.repository_audits);
}

export function selectGithubCredential() {
  for (const id of ["github-token", "github-app-id", "github-app-installation-id", "github-app-private-key"]) {
    $(id).value = "";
  }
  renderGithubCredentialStatus();
}

function renderGithubCredentialStatus() {
  const scope = $("github-credential-scope").value;
  const metadata = scope ? githubCredentials.repository_credentials?.[scope] || {} : githubCredentials;
  const active = !scope || githubRepositories(activeNetworkPolicy).some(item => `${item.owner}/${item.repo}` === scope);
  const status = $("github-credential-status");
  $("github-credential-clear").hidden = metadata.configured !== true;
  $("github-credential-form-label").textContent = metadata.configured ? "Replace credential" : "Set a new credential";
  $("github-credential-form-label").parentElement.hidden = !active;
  const validation = metadata.validation?.status ? ` (validation: ${metadata.validation.status})` : "";
  if (!active) {
    status.textContent = "Inactive. Adding this write repository again reactivates any saved credential.";
  } else if (!metadata.configured) {
    status.textContent = scope ? "Uses the default credential, if configured." : "No credential configured. Public repository reads work without one.";
  } else if (metadata.mode === "app") {
    const expires = metadata.app_token_expires_at ? `; token expires ${metadata.app_token_expires_at}` : "";
    status.textContent = `Configured: GitHub App ${metadata.app_id || ""}, installation ${metadata.installation_id || ""}${expires}${validation}.`;
  } else {
    const updated = metadata.updated_at ? ` (updated ${metadata.updated_at})` : "";
    status.textContent = `Configured: fine-grained token (PAT)${updated}${validation}.`;
  }
}

async function loadGithubCredential() {
  const sequence = ++githubLoadSequence;
  try {
    const data = await api("GET", "/v1/network-tools/github-credential");
    if (sequence === githubLoadSequence) renderGithubCredentials(data);
  } catch (error) {
    if (sequence === githubLoadSequence) $("github-credential-status").textContent = error.message;
  }
}

function renderGithubAudit(audits) {
  latestGithubAudits = Array.isArray(audits) ? audits : [];
  renderGithubRepos();
}

export async function recheckGithubAudit() {
  policyMessage("github", "Re-checking repository audits…");
  try {
    const metadata = await api("POST", "/v1/network-tools/github-audit", {});
    renderGithubCredentials(metadata);
    policyMessage("github", "Repository audits refreshed.");
  } catch (error) { policyMessage("github", error.message, true); }
}

export async function setGithubCredential() {
  const mode = $("github-credential-mode").value;
  let body;
  if (mode === "app") {
    const appId = $("github-app-id").value.trim();
    const installationId = $("github-app-installation-id").value.trim();
    const privateKey = $("github-app-private-key").value.trim();
    if (!appId || !installationId || !privateKey) {
      policyMessage("github", "App id, installation id, and private key are all required for app mode.", true);
      return;
    }
    body = {"mode": "app", "app_id": appId, "installation_id": installationId, "private_key_pem": privateKey};
  } else {
    const token = $("github-token").value.trim();
    if (!token) { policyMessage("github", "Enter a GitHub token first.", true); return; }
    body = {"mode": "pat", "token": token};
  }
  try {
    await api("PUT", githubCredentialPath(), body);
    $("github-token").value = "";
    $("github-app-private-key").value = "";
    policyMessage("github", "GitHub credential stored.");
  } catch (error) { policyMessage("github", error.message, true); }
  await loadGithubCredential();
}

export async function deleteGithubCredential() {
  try {
    await api("DELETE", githubCredentialPath());
    policyMessage("github", "GitHub credential cleared.");
  } catch (error) { policyMessage("github", error.message, true); }
  await loadGithubCredential();
}

function renderDomainRules() {
  const rules = customDomains(activeNetworkPolicy);
  const domains = Object.keys(rules).sort();
  const count = domains.length;
  $("domain-rule-count").textContent = `${count} domain${count === 1 ? "" : "s"} enabled`;
  $("domain-rule-count").className = `status ${count > 0 ? "enabled" : "disabled"}`;
  $("custom-domain-details").hidden = selectedIntegrationId() !== "custom_domain";
  if (!domains.length) {
    setHtml($("domain-rules"), `<p class="muted">No custom domains configured.</p>`);
    return;
  }
  setHtml($("domain-rules"), `<table>
    <tr><th>domain</th><th>methods</th><th>Content guard</th><th>WebSocket</th><th>path guards</th><th></th></tr>
    ${domains.map(domain => {
      const rule = objectValue(rules[domain]);
      const methods = (rule.allow_http_methods || []).join(", ");
      const guards = (rule.path_guards || []).join("\n");
      return `
      <tr>
        <td class="mono">${esc(domain)}</td>
        <td>${esc(methods)}</td>
        <td>${rule.guard_request_content === true ? "on" : "off"}</td>
        <td>${rule.allow_websocket === true ? (rule.guard_request_content === true ? "blocked by guard" : "allowed") : "off"}</td>
        <td class="mono">${guards ? `<pre>${esc(guards)}</pre>` : `<span class="muted">any path</span>`}</td>
        <td><button class="ghost sm" data-action="remove-domain-rule" data-domain="${esc(domain)}">Remove</button></td>
      </tr>`;
    }).join("")}
  </table>`);
}

export async function addDomainRule() {
  const domain = $("policy-domain").value.trim().toLowerCase();
  const methods = [...$("policy-methods").querySelectorAll('button[aria-pressed="true"]')].map(button => button.value);
  const pathGuards = $("policy-path-guards").value.split("\n").map(value => value.trim()).filter(Boolean);
  const allowWebsocket = $("policy-allow-websocket").checked;
  if (!domain || !methods.length) { policyMessage("custom_domain", "Domain and at least one HTTP method are required.", true); return; }
  const rule = {"allow_http_methods": methods};
  if (pathGuards.length) rule.path_guards = pathGuards;
  if (allowWebsocket) rule.allow_websocket = true;
  if ($("policy-guard-request-content").checked) rule.guard_request_content = true;
  await publishPolicy("custom_domain", policy => {
    const domains = customDomains(policy);
    domains[domain] = rule;
    policy.network_integrations.custom = {"domains": domains};
  }, `Domain rule for ${domain} saved.`);
  $("policy-domain").value = "";
  for (const button of $("policy-methods").querySelectorAll("button")) button.setAttribute("aria-pressed", "false");
  $("policy-guard-request-content").checked = false;
  $("policy-path-guards").value = "";
  $("policy-allow-websocket").checked = false;
  $("policy-allow-websocket").disabled = false;
}

export async function removeDomainRule(domain) {
  if (!confirm(`Remove the domain rule for ${domain}?`)) return;
  await publishPolicy("custom_domain", policy => {
    const domains = customDomains(policy);
    delete domains[domain];
    if (Object.keys(domains).length) {
      policy.network_integrations.custom = {"domains": domains};
    } else {
      delete policy.network_integrations.custom;
    }
  }, `Domain rule for ${domain} removed.`);
}


function xaiVideoStorageCard(enabled) {
  const saved = xaiVideoStorage.configured;
  return `<div class="detail-card" id="xai-video-storage-card">
    <div class="detail-card-head"><h3>Video storage</h3>${saved ? badge("configured") : ""}</div>
    <p class="muted">Images work without storage. Videos require a private AWS S3 bucket. Keep Help improve Grok set to Opt out.</p>
    ${saved ? `<p class="muted">${esc(xaiVideoStorage.bucket)} · ${esc(xaiVideoStorage.region)}</p>` : ""}
    <div class="xai-storage-form">
      <label>Bucket<input id="xai-video-bucket" value="${esc(xaiVideoStorage.bucket || "")}" placeholder="my-grok-videos" autocomplete="off" spellcheck="false"></label>
      <label>Region<input id="xai-video-region" value="${esc(xaiVideoStorage.region || "us-east-1")}" autocomplete="off" spellcheck="false"></label>
      <label>Access key ID<input id="xai-video-access-key" placeholder="${saved ? CONFIGURED_VALUE_PLACEHOLDER : "AKIA..."}" autocomplete="off" spellcheck="false"></label>
      <label>Secret access key<input id="xai-video-secret" type="password" placeholder="${saved ? CONFIGURED_VALUE_PLACEHOLDER : ""}" autocomplete="off"></label>
    </div>
    <p class="muted">${saved ? "Enter both keys to replace the saved configuration. " : ""}Kern encrypts the secret and keeps it out of Grok. See the integration guide for bucket permissions.</p>
    <div class="actions">
      <button class="primary sm" data-action="save-xai-video-storage"${enabled ? "" : " disabled"}>Save video storage</button>
      ${saved ? `<button class="ghost sm" data-action="delete-xai-video-storage">Remove storage</button>` : ""}
    </div>
    <p class="inline-message" id="xai-video-storage-message" role="status" aria-live="polite"></p>
  </div>`;
}

export async function saveXaiVideoStorage() {
  const body = {
    bucket: $("xai-video-bucket").value.trim(),
    region: $("xai-video-region").value.trim(),
    access_key_id: $("xai-video-access-key").value.trim(),
    secret_access_key: $("xai-video-secret").value.trim(),
  };
  try {
    xaiVideoStorage = await api("PUT", "/v1/network-tools/xai-video-storage", body);
    $("xai-video-storage-card").outerHTML = xaiVideoStorageCard(true);
    inlineMessage($("xai-video-storage-message"), "Saved. New videos will use this bucket. Permissions are verified when a video is generated.", false);
  } catch (error) {
    inlineMessage($("xai-video-storage-message"), error.message, true);
  }
}

export async function deleteXaiVideoStorage() {
  try {
    xaiVideoStorage = await api("DELETE", "/v1/network-tools/xai-video-storage");
    const enabled = objectValue(objectValue(activeNetworkPolicy.network_integrations).xai).enabled === true;
    $("xai-video-storage-card").outerHTML = xaiVideoStorageCard(enabled);
    inlineMessage($("xai-video-storage-message"), "Removed. Video requests are blocked until storage is configured again.", false);
  } catch (error) {
    inlineMessage($("xai-video-storage-message"), error.message, true);
  }
}
