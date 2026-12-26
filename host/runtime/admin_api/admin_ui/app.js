import { clearChatImages, refreshChatImages } from "./chat_images.js";
import { openAutoPolicy } from "./auto_approvals.js";
import "/workspace/dictation.js";
import { refreshAnalytics } from "./analytics.js";
// Entry module: session lifecycle (login, logout), tab switching, the
// 5-second refresh tick, and the one delegated click dispatcher that maps
// data-action buttons to feature handlers. Feature code lives in the sibling
// modules; this file is the only place that wires them together.

import {
  api, apiUpload, login as apiLogin, logout as apiLogout, setUnauthorizedHandler,
  setAvailabilityHandler, isOverloadCoolingDown, workspaceHtml,
} from "./api.js";
import { $, notice, runtimeLabel } from "./helpers.js";
import {
  collapseRuntimeOverview, completeClaudeLogin, refreshHealth, refreshProviderAccounts,
  rebootHost, runtimeRecords, startLogin, toggleRuntimeOverview, refreshTrainingWarning,
} from "./health.js";
import {
  dismissGettingStarted, refreshGettingStarted, STARTER_PROMPTS,
} from "./getting_started.js";
import {
  downloadViewedFile, ensureFilesLoaded, goToFilePath, loadParentDirectory,
  openAgentPath, openLinkedAgentFile,
  refreshFiles,
} from "./files.js";
import { refreshDatabaseStorage } from "./database_storage.js";
import { refreshAgentProcesses } from "./processes.js";
import { agentLog, changeHostDiagnosticFilters, copyHostDiagnostic, hostDiagnosticLog, netLog, toolLog, toggleNetDeniedFilter } from "./logs.js";
import {
  addDomainRule, addGithubRepo, deleteGithubCredential, saveXaiVideoStorage, deleteXaiVideoStorage,
  loadPolicy, recheckGithubAudit, removeDomainRule,
  removeGithubRepo, resetLinkedAccount, connectBedrockCredentials, setProviderWebSearch, setGithubBlockMainPushes,
  setGithubCredential, selectGithubCredential, setGithubRequireApproval,
  setIntegrationEnabled, setRuntimeAccountEnabled, toggleGithubCredentialMode,
  selectIntegrationDetail, toggleGithubRepoAudit, saveHostInferenceProvider,
  enableHostInferenceProvider,
  disableHostInferenceProvider, clearHostInferenceProvider,
} from "./network.js";
import {
  completeToolConnect, connectLinkedDevice, connectTool,
  disconnectLinkedDevice, disconnectTool,
  refreshExpandedLinkedDevices, refreshTools, saveToolConfig, setToolEnabled,
  selectToolDetail, refreshLinkedDevice,
} from "./tools.js";
import {
  copyCallbackUri, copySetupCode, dismissCallbackCopyFeedback, openConnectionGuide, refreshConnectionGuide,
} from "./connection_guide.js";
import {
  finishPasskeyLogin, refreshLoginPasskeyStatus, refreshPasskeySetup,
  setupPasskey, showPasskeyGuidance,
} from "./passkeys.js";
import {
  closeIPhoneInstallGuide, dismissIPhoneInstall, hideIPhoneInstallUi,
  isIPhoneStandalone, scheduleIPhoneInstallCoach, showIPhoneInstallGuide,
} from "./install.js";
import { refreshApprovals, pollApprovalBadge, pollApprovals, changeApprovalView, changeApprovalPage, decideApproval, decideVisibleApprovals } from "./approvals.js";
import { refreshSwarm, setSwarmFilter, setSwarmVisible } from "./swarm.js";
import { createWorkspaceLastSeen } from "./workspace_last_seen.js";
import { createWorkspaceReorder } from "./workspace_reorder.js";

const workspaceReorder = createWorkspaceReorder({
  async move(kind, itemId, beforeId) {
    ++workspaceNavigationRefreshSequence;
    const endpoint = kind === "apps"
      ? "/v1/workspace/web-apps/apps/order"
      : "/v1/workspace/chat/scheduled-agents/order";
    try {
      await api("POST", endpoint, { item_id: itemId, before_id: beforeId });
    } finally {
      await refreshWorkspaceNavigation();
    }
  },
  render: () => renderWorkspaceNavigation(),
  reportError: message => notice(message, "error"),
});

// Panel navigation is pushState within one document, and every panel decides
// its own scroll position (see resetPageScroll). Leaving restoration on "auto"
// lets the browser also restore a remembered offset for the entry it is
// creating, asynchronously and after the panel has already reset — which opens
// a freshly navigated panel part-way down. Own the decision instead.
if ("scrollRestoration" in history) history.scrollRestoration = "manual";

if ("serviceWorker" in navigator && window.isSecureContext) {
  window.addEventListener("load", () => {
    navigator.serviceWorker.register("/service-worker.js", { scope: "/" }).catch(() => {
      // Installation is progressive enhancement; the live admin UI remains
      // fully usable if a browser or private session declines registration.
    });
  }, { once: true });
}

let activeTab = "home";
let activeTabRefresh = Promise.resolve();
// Each panel opening gets a number, so a later one within the same tab -- a
// Home detail replacing another -- is distinguishable from the one whose
// refresh is resolving. Comparing tab names alone cannot see that.
let panelOpenSequence = 0;
// Whether the operator has asked to scroll since the current panel opened.
// Tracked from input intent rather than from scroll position, because the
// position moving is exactly what the reset below exists to correct: a layout
// shift produces a scroll event but none of these.
let operatorScrolledSincePanelOpen = false;
for (const event of ["wheel", "touchmove", "keydown"]) {
  window.addEventListener(event, () => { operatorScrolledSincePanelOpen = true; }, { passive: true });
}
const staticTabs = ["analytics", "home", "swarm", "approvals", "processes", "agent-log", "files", "network", "net-log", "tool-log", "host-diagnostics", "database-storage"];
const homeDetailTabs = new Set(staticTabs.filter(name => !["home", "swarm", "approvals", "analytics"].includes(name)));
const MOBILE_NAV_QUERY = "(max-width: 860px)";
let mobileNavOpen = false;
let uploadPickerOpen = false;
let nextUploadSelectionId = 1;
const APP_UPLOAD_SELECTION_LIMIT = 10;
const pendingAppUploads = new Map();
let chatNavArchived = false;
let spawnedNavExpanded = false;
let webAppsNavArchived = false;
let chatNavItems = [];
let activeChatNavItems = [];
let scheduledAgentNavItems = [];
let spawnedAgentNavItems = [];
let webAppNavItems = [];
let workspaceNavigationRefreshSequence = 0;
let workspaceNavigationActionSequence = 0;
const workspacePendingMutations = new Set();
// Login preload and an immediate navigation click share the same mount.
const workspaceMounts = new Map();
const workspaceScriptLoads = new Map();
let workspaceInitialization = null;
window.KernWorkspaceRoots = {};

const workspaceLastSeen = createWorkspaceLastSeen({
  api,
  currentTab: () => activeTab,
  currentRoute: () => workspaceRouteFromLocation(),
  getItem: (kind, id) => (
    kind === "chat"
      ? [...chatNavItems, ...scheduledAgentNavItems, ...spawnedAgentNavItems].find(item => item.thread_id === id)
      : webAppNavItems.find(item => item.app_id === id)
  ),
  render: () => renderWorkspaceNavigation(),
});

function markWorkspaceSeen(kind, item) {
  workspaceLastSeen.markSeen(kind, item);
}

function showLoginError(message) {
  const element = $("login-error");
  element.textContent = message;
  element.hidden = false;
}

function clearLegacyPasswordCookie() {
  // Pre-0.44 UIs stored the cleartext admin password in this readable cookie.
  document.cookie = "kern_admin=; path=/; max-age=0; samesite=strict";
}

async function login() {
  const value = $("password").value.trim();
  if (!value) return;
  $("login-error").hidden = true;
  let response;
  try {
    response = await apiLogin(value);
  } catch (_) {
    showLoginError("Could not reach the host. Try again.");
    return;
  }
  if (response.ok) {
    const result = await response.json();
    if (result.passkey_required) {
      try {
        response = await finishPasskeyLogin(result.publicKey);
      } catch (error) {
        showLoginError(
          error && error.name === "NotAllowedError"
            ? "Passkey verification was cancelled."
            : error.message || "Passkey verification failed.",
        );
        return;
      }
      if (!response.ok) {
        let message = "Passkey verification failed.";
        try {
          const failure = await response.json();
          message = failure.error?.message || message;
        } catch (_) {}
        showLoginError(message);
        return;
      }
    }
    $("password").value = "";
    $("login-error").hidden = true;
    showApp();
    return;
  }
  if (response.status === 429) {
    showLoginError("Too many attempts. Wait a few minutes and try again.");
  } else if (response.status === 401) {
    showLoginError("Incorrect password.");
  } else {
    let message = "Login failed. Try again.";
    try {
      const failure = await response.json();
      message = failure.error?.message || message;
    } catch (_) {}
    showLoginError(message);
  }
}

async function logout() {
  try {
    await apiLogout();
  } catch (error) {
    // A failed request leaves the HttpOnly session cookie in place.
    notice(error.message || "Could not log out. Please try again.", "error");
    return;
  }
  location.reload();
}

function setMobileNavOpen(open, restoreFocus = false) {
  const mobile = window.matchMedia(MOBILE_NAV_QUERY).matches;
  mobileNavOpen = mobile && open;
  const sidebar = $("sidebar");
  const toggle = $("mobile-nav-toggle");
  sidebar.classList.toggle("mobile-open", mobileNavOpen);
  sidebar.inert = mobile && !mobileNavOpen;
  document.querySelector(".topbar").inert = mobileNavOpen;
  document.querySelector("main").inert = mobileNavOpen;
  $("nav-backdrop").hidden = !mobileNavOpen;
  toggle.setAttribute("aria-expanded", String(mobileNavOpen));
  toggle.setAttribute("aria-label", mobileNavOpen ? "Close navigation" : "Open navigation");
  document.body.classList.toggle("nav-open", mobileNavOpen);
  if (mobileNavOpen) {
    $("mobile-nav-close").focus();
  } else if (restoreFocus && mobile) {
    toggle.focus();
  }
}

function toggleMobileNav() {
  setMobileNavOpen(!mobileNavOpen, mobileNavOpen);
}

function bindIPhoneStandaloneSidebarSwipe() {
  if (!isIPhoneStandalone()) return;
  document.documentElement.classList.add("iphone-standalone");
  syncIPhoneStandaloneViewport();

  const edgeWidth = 32;
  const openDistance = 64;
  let swipe = null;

  document.addEventListener("touchstart", event => {
    swipe = null;
    if (
      mobileNavOpen
      || $("app").hidden
      || document.body.classList.contains("install-guide-open")
      || !window.matchMedia(MOBILE_NAV_QUERY).matches
      || event.touches.length !== 1
    ) return;
    const touch = event.touches[0];
    const edge = touch.clientX <= edgeWidth
      ? "left"
      : touch.clientX >= window.innerWidth - edgeWidth ? "right" : null;
    if (!edge) return;
    // Do not cancel touchstart: edge controls still receive ordinary taps.
    // Claim only a later, clearly horizontal move so vertical scrolling and
    // control activation remain native while iOS history navigation does not.
    swipe = { edge, identifier: touch.identifier, x: touch.clientX, y: touch.clientY };
  }, { capture: true, passive: false });

  document.addEventListener("touchmove", event => {
    if (!swipe) return;
    const touch = [...event.touches].find(item => item.identifier === swipe.identifier);
    if (!touch) {
      swipe = null;
      return;
    }
    const direction = swipe.edge === "left" ? 1 : -1;
    const horizontal = (touch.clientX - swipe.x) * direction;
    const vertical = Math.abs(touch.clientY - swipe.y);
    if (horizontal < 0 || vertical > Math.max(24, horizontal)) {
      swipe = null;
      return;
    }
    // Claim both iOS history edges. The left edge doubles as Kern's drawer
    // gesture; the right edge is swallowed without changing application state.
    if (horizontal < 10 || horizontal <= vertical) return;
    if (event.cancelable) event.preventDefault();
    if (swipe.edge !== "left" || horizontal < openDistance) return;
    swipe = null;
    setMobileNavOpen(true);
  }, { capture: true, passive: false });

  for (const eventName of ["touchend", "touchcancel"]) {
    document.addEventListener(eventName, () => { swipe = null; }, { capture: true });
  }
}

let iPhoneStandaloneViewportBaseline = null;
let workspaceKeyboardViewportBaselineHeight = 0;
let workspaceKeyboardViewportBaselineWidth = 0;
function layoutViewportSize() {
  return {
    height: document.documentElement.clientHeight || window.innerHeight,
    width: document.documentElement.clientWidth || window.innerWidth,
  };
}

function syncIPhoneStandaloneViewport() {
  if (!isIPhoneStandalone()) return;
  const layout = layoutViewportSize();
  const orientationChanged = Boolean(
    iPhoneStandaloneViewportBaseline
    && Math.abs(layout.width - iPhoneStandaloneViewportBaseline.width) > 80
  );
  const keyboardOwnsViewport = workspaceKeyboardOwnsViewport();
  if (keyboardOwnsViewport && !orientationChanged) return;
  // iOS can leave dynamic viewport units at the keyboard-reduced height after
  // a standalone app transition. Use its height only while no software keyboard
  // owns it: resizing the layout to the keyboard and letting iOS pan the focused
  // input at the same time moves the composer twice and leaves it at the top.
  // Rotation changes the layout width, so use its new full height even if the
  // keyboard remains open instead of retaining the other orientation's pixels.
  const height = keyboardOwnsViewport
    ? layout.height
    : window.visualViewport?.height || layout.height;
  if (orientationChanged && keyboardOwnsViewport) {
    workspaceKeyboardViewportBaselineHeight = layout.height;
  }
  iPhoneStandaloneViewportBaseline = { height, width: layout.width };
  document.documentElement.style.setProperty("--kern-viewport-height", `${height}px`);
}

function resetPageScroll() {
  // `html` sets scroll-behavior: smooth, and an animation already in flight
  // keeps running across a later "instant" scroll — so a reset issued while
  // the page is still gliding gets overwritten a frame or two afterwards and
  // the panel opens part-way down. Dropping the property for the duration of
  // the jump cancels the running animation instead of racing it.
  const root = document.documentElement;
  const previous = root.style.scrollBehavior;
  root.style.scrollBehavior = "auto";
  window.scrollTo({ top: 0, left: 0, behavior: "instant" });
  root.style.scrollBehavior = previous;
}

let workspaceViewportRecovery = 0;
function visualViewportIsContracted() {
  const viewport = window.visualViewport;
  return Boolean(
    viewport
    && workspaceKeyboardViewportBaselineHeight
    && viewport.height * viewport.scale < workspaceKeyboardViewportBaselineHeight - 80
  );
}

function syncWorkspaceKeyboardVisibility() {
  // Programmatic focus when opening a chat does not always open the iOS
  // keyboard, and dismissing the keyboard can leave the composer focused.
  // Collapse the usage row only while the visual viewport is reduced.
  const layout = layoutViewportSize();
  if (workspaceKeyboardViewportBaselineHeight
      && Math.abs(layout.width - workspaceKeyboardViewportBaselineWidth) > 80) {
    // Safari tabs also rotate. Compare against the new orientation's full
    // layout height, rather than mistaking its shorter height for a keyboard.
    workspaceKeyboardViewportBaselineHeight = layout.height;
    workspaceKeyboardViewportBaselineWidth = layout.width;
  }
  document.body.classList.toggle("workspace-keyboard-open",
    document.body.classList.contains("viewport-panel-open") && visualViewportIsContracted());
}

function workspaceKeyboardOwnsViewport() {
  if (document.body.classList.contains("workspace-input-focused")
      || isWorkspaceKeyboardInput(deepActiveElement())) return true;
  if (visualViewportIsContracted()) return true;
  // The viewport has expanded after focus ended, so later same-width changes
  // are real layout changes rather than the tail of this keyboard session.
  workspaceKeyboardViewportBaselineHeight = 0;
  workspaceKeyboardViewportBaselineWidth = 0;
  return false;
}

function workspaceViewportCanRecover() {
  return document.body.classList.contains("viewport-panel-open")
    && !workspaceKeyboardOwnsViewport()
    && window.matchMedia(MOBILE_NAV_QUERY).matches;
}

function recoverWorkspaceViewport() {
  if (!workspaceViewportCanRecover()) return;
  cancelAnimationFrame(workspaceViewportRecovery);
  workspaceViewportRecovery = requestAnimationFrame(() => {
    workspaceViewportRecovery = requestAnimationFrame(() => {
      // Focus can return while these frames are queued. Re-check immediately
      // before scrolling so a stale keyboard-close recovery cannot move the
      // page out from under the field the operator is typing in.
      if (!workspaceViewportCanRecover()) return;
      /* Mobile Safari may pan the layout viewport to expose a focused field.
         It does not always restore that pan when Send clears the field or the
         keyboard closes. The workspaces own the visual viewport, so the page
         itself must remain anchored while their internal scrollers move. */
      syncIPhoneStandaloneViewport();
      resetPageScroll();
      document.documentElement.scrollTop = 0;
      document.body.scrollTop = 0;
    });
  });
}

function deepActiveElement() {
  // Apps render inside the Workspace shadow root and then a generated-App
  // shadow root. Safari can retarget focus events at either host, so consult
  // the live focus chain before forcing the outer page back to the top.
  let active = document.activeElement;
  while (active?.shadowRoot?.activeElement) active = active.shadowRoot.activeElement;
  return active;
}

function isWorkspaceKeyboardInput(target) {
  return target instanceof HTMLTextAreaElement || (
    target instanceof HTMLInputElement
    && ["text", "search", "email", "tel", "url", "password", "number"].includes(target.type)
  );
}

let focusedWorkspaceInput = null;
const focusedWorkspaceInputObserver = new MutationObserver(() => {
  if (!focusedWorkspaceInput || focusedWorkspaceInput.isConnected) return;
  releaseWorkspaceInputFocus();
  recoverWorkspaceViewport();
  setTimeout(recoverWorkspaceViewport, 180);
});

function releaseWorkspaceInputFocus() {
  focusedWorkspaceInput = null;
  focusedWorkspaceInputObserver.disconnect();
  document.body.classList.remove("workspace-input-focused");
  syncWorkspaceKeyboardVisibility();
}

document.addEventListener("focusin", event => {
  const target = event.composedPath()[0];
  if (!isWorkspaceKeyboardInput(target)) return;
  if (!document.body.classList.contains("viewport-panel-open")) return;
  const viewport = window.visualViewport;
  const layout = layoutViewportSize();
  const currentHeight = viewport ? viewport.height * viewport.scale : layout.height;
  workspaceKeyboardViewportBaselineHeight = Math.max(
    iPhoneStandaloneViewportBaseline?.height || 0,
    workspaceKeyboardViewportBaselineHeight, currentHeight);
  workspaceKeyboardViewportBaselineWidth = layout.width;
  focusedWorkspaceInput = target;
  focusedWorkspaceInputObserver.disconnect();
  focusedWorkspaceInputObserver.observe(target.getRootNode(), { childList: true, subtree: true });
  document.body.classList.add("workspace-input-focused");
  syncWorkspaceKeyboardVisibility();
}, true);

document.addEventListener("focusout", event => {
  const target = event.composedPath()[0];
  if (!isWorkspaceKeyboardInput(target)) return;
  setTimeout(() => {
    if (target !== focusedWorkspaceInput) return;
    releaseWorkspaceInputFocus();
    recoverWorkspaceViewport();
    setTimeout(recoverWorkspaceViewport, 180);
  }, 0);
}, true);
if (window.visualViewport) {
  window.visualViewport.addEventListener("resize", syncIPhoneStandaloneViewport, { passive: true });
  window.visualViewport.addEventListener("resize", syncWorkspaceKeyboardVisibility, { passive: true });
  window.visualViewport.addEventListener("resize", recoverWorkspaceViewport, { passive: true });
}

function showLogin() {
  clearChatImages();
  setMobileNavOpen(false);
  hideIPhoneInstallUi();
  releaseWorkspaceInputFocus();
  setSwarmVisible(false);
  document.body.classList.remove("viewport-panel-open", "workspace-input-focused", "workspace-keyboard-open");
  $("login").hidden = false;
  $("app").hidden = true;
  $("logout-button").hidden = true;
  $("agent-name").hidden = true;
  $("runtime-overview").hidden = true;
  $("training-warning").hidden = true;
  $("passkey-status-control").hidden = true;
  $("mobile-nav-toggle").hidden = true;
  refreshLoginPasskeyStatus();
}

function showTab(name, workspaceActionSequence = null) {
  if (workspaceActionSequence === null) {
    workspaceNavigationActionSequence += 1;
  } else if (workspaceActionSequence !== workspaceNavigationActionSequence) {
    return false;
  }
  const closeDrawer = mobileNavOpen;
  activeTab = name;
  const workspaceOpen = name === "workspace-chat" || name === "workspace-web-apps"
    || name === "workspace-global";
  const viewportPanelOpen = workspaceOpen;
  document.body.classList.toggle("viewport-panel-open", viewportPanelOpen);
  syncIPhoneStandaloneViewport();
  syncWorkspaceKeyboardVisibility();
  if (!viewportPanelOpen) {
    releaseWorkspaceInputFocus();
  }
  for (const tabName of staticTabs) {
    const tab = document.getElementById(`tab-${tabName}`);
    if (tab) tab.classList.toggle("active-tab", tabName === name || (tabName === "home" && homeDetailTabs.has(name)));
    $(`panel-${tabName}`).hidden = tabName !== name;
  }
  $("panel-workspace-chat").hidden = name !== "workspace-chat";
  $("panel-workspace-web-apps").hidden = name !== "workspace-web-apps";
  $("panel-workspace-global").hidden = name !== "workspace-global";
  renderWorkspaceNavigation();
  setMobileNavOpen(false, closeDrawer);
  setSwarmVisible(name === "swarm");
  const opensAtTop = viewportPanelOpen || name === "approvals" || name === "swarm" || name === "home" || name === "analytics" || homeDetailTabs.has(name);
  const openSequence = ++panelOpenSequence;
  if (opensAtTop) {
    operatorScrolledSincePanelOpen = false;
    resetPageScroll();
  }
  // A panel has not finished opening when showTab returns -- its refresh is
  // still in flight, and the content that lands can move the page out from
  // under the reset above. Which mechanism moves it varies by engine, so
  // rather than chase each one, re-assert the position at the point the panel
  // is actually open.
  //
  // Only for the panel that is still open and untouched, though. A slow
  // refresh leaves the panel visible and interactive -- the network tab runs
  // four enter refreshers in sequence -- so an operator can be reading part
  // way down by the time this resolves, and snapping them back would be worse
  // than the misplaced scroll it fixes.
  activeTabRefresh = refreshVisibleTab(name).then(() => {
    if (!opensAtTop) return;
    if (openSequence !== panelOpenSequence) return;
    if (operatorScrolledSincePanelOpen) return;
    resetPageScroll();
  }).catch(() => {});
  return true;
}

function homeRouteUrl(view = "home", guideId = "") {
  if (view === "approvals") return "#approvals";
  if (view === "swarm") return "#swarm";
  if (view === "network" && guideId) return `#home/integrations/${encodeURIComponent(guideId)}`;
  return view === "home" ? "#home" : `#home/${encodeURIComponent(view)}`;
}

function homeRouteFromLocation() {
  if (location.hash === "#approvals") return { view: "approvals", guideId: "" };
  if (location.hash === "#swarm") return { view: "swarm", guideId: "" };
  const integrationMatch = location.hash.match(/^#home\/integrations\/(.+)$/);
  if (integrationMatch) {
    try {
      return { view: "network", guideId: decodeURIComponent(integrationMatch[1]) };
    } catch (_) {
      return { view: "home", guideId: "" };
    }
  }
  const viewMatch = location.hash.match(/^#home\/([^/]+)$/);
  if (viewMatch) {
    try {
      const view = decodeURIComponent(viewMatch[1]);
      if (homeDetailTabs.has(view)) return { view, guideId: "" };
    } catch (_) {}
  }
  return { view: "home", guideId: "" };
}

function recordHomeRoute(view, guideId = "", replace = false) {
  const state = { kernHomeRoute: view, guideId };
  history[replace ? "replaceState" : "pushState"](state, "", homeRouteUrl(view, guideId));
}

function workspaceRouteUrl(resource, itemId = null) {
  if (resource === "chat") {
    return itemId ? `#chat/${encodeURIComponent(itemId)}` : "#chat/new";
  }
  if (resource === "apps") {
    return itemId ? `#apps/${encodeURIComponent(itemId)}` : "#apps";
  }
  if (["memory", "schedules", "scheduled-agents", "analytics"].includes(resource)) {
    return itemId ? `#${resource}/${encodeURIComponent(itemId)}` : `#${resource}`;
  }
  return "#home";
}

function workspaceRouteFromLocation() {
  const match = location.hash.match(/^#(chat|apps|memory|schedules|scheduled-agents|analytics)(?:\/(.+))?$/);
  if (!match) return null;
  try {
    const resource = match[1];
    const encodedItemId = match[2] || "";
    if (resource === "chat" && encodedItemId === "new") {
      return { resource, itemId: null };
    }
    if (resource === "chat" && !encodedItemId) return null;
    return { resource, itemId: encodedItemId ? decodeURIComponent(encodedItemId) : null };
  } catch (_) {
    return null;
  }
}

function recordWorkspaceRoute(resource, itemId = null, replace = false) {
  const state = { kernWorkspaceRoute: resource, itemId };
  history[replace ? "replaceState" : "pushState"](
    state,
    "",
    workspaceRouteUrl(resource, itemId),
  );
}

function navigateWorkspaceRoute(resource, itemId = null, replace = false) {
  const url = workspaceRouteUrl(resource, itemId);
  const current = history.state;
  if (location.hash === url) {
    if (current?.kernWorkspaceRoute === resource && current.itemId === itemId) return false;
    recordWorkspaceRoute(resource, itemId, true);
    return true;
  }
  recordWorkspaceRoute(resource, itemId, replace);
  return true;
}

function openHomeView(view, guideId = "", updateHistory = true) {
  if (!homeDetailTabs.has(view)) return;
  if (view === "network") {
    selectToolDetail(guideId);
    selectIntegrationDetail(guideId);
    openConnectionGuide(guideId);
  }
  if (updateHistory) {
    if (!history.state?.kernHomeRoute && !history.state?.kernWorkspaceRoute) {
      recordHomeRoute("home", "", true);
    }
    recordHomeRoute(view, guideId);
  }
  showTab(view);
}

function openHomeIntegration(guideId, updateHistory = true) {
  if (!guideId) return;
  openHomeView("network", guideId, updateHistory);
}

function backToHome(workspaceActionSequence = null) {
  if (
    workspaceActionSequence !== null
    && workspaceActionSequence !== workspaceNavigationActionSequence
  ) return false;
  if (history.state?.kernHomeRoute !== "home" || location.hash !== "#home") {
    recordHomeRoute("home");
  }
  return showTab("home", workspaceActionSequence);
}

function openPasskeyGuidance() {
  const control = $("passkey-status-control");
  if (control.dataset.configured === "true") {
    showPasskeyGuidance();
    return;
  }
  backToHome();
  showPasskeyGuidance();
  setupPasskey();
}

// Each tab's refreshers: "enter" runs when the tab is shown, "tick" runs on
// the 5-second poll while the tab stays visible. Log tabs refresh on the tick
// only while their first page is showing, so paging back stays stable. Tool
// rows hold config inputs, so they refresh on tab entry and after actions
// only, never on the tick (that would wipe half-typed values); expanded
// approvals carry no inputs and also refresh on the tick.
const tabRefreshers = {
  analytics: { enter: [refreshAnalytics], tick: [] },
  swarm: { enter: [refreshSwarm], tick: [refreshSwarm] },
  approvals: { enter: [refreshApprovals], tick: [pollApprovals] },
  "home": { enter: [refreshConnectionGuide], tick: [] },
  "agent-log": {
    enter: [() => agentLog.showFirstPage()],
    tick: [() => agentLog.page === 1 && agentLog.showFirstPage()],
  },
  "net-log": {
    enter: [() => netLog.showFirstPage()],
    tick: [() => netLog.page === 1 && netLog.showFirstPage()],
  },
  "tool-log": {
    enter: [() => toolLog.showFirstPage()],
    tick: [() => toolLog.page === 1 && toolLog.showFirstPage()],
  },
  "host-diagnostics": {
    enter: [() => hostDiagnosticLog.showFirstPage()],
    tick: [() => hostDiagnosticLog.page === 1 && hostDiagnosticLog.showFirstPage()],
  },
  "database-storage": { enter: [refreshDatabaseStorage], tick: [] },
  "processes": { enter: [refreshAgentProcesses], tick: [refreshAgentProcesses] },
  "files": { enter: [ensureFilesLoaded], tick: [refreshFiles] },
  "network": {
    enter: [loadPolicy, refreshTools, refreshConnectionGuide],
    tick: [refreshExpandedLinkedDevices],
  },
};

async function refreshVisibleTab(name) {
  for (const refresh of tabRefreshers[name]?.enter || []) await refresh();
}

let tickRunning = false;
const refreshing = new Set();
setAvailabilityHandler(message => {
  const status = $("overload-status");
  status.textContent = message;
  status.hidden = !message;
});

async function tick() {
  if (tickRunning || isOverloadCoolingDown()) return;
  tickRunning = true;
  try {
    await refreshOrSkip(refreshHealth);
    await refreshOrSkip(refreshProviderAccounts);
    await refreshOrSkip(refreshWorkspaceNavigation);
    await refreshOrSkip(() => refreshGettingStarted());
    for (const refresh of tabRefreshers[activeTab]?.tick || []) await refreshOrSkip(refresh);
  } finally {
    tickRunning = false;
  }
}

async function refreshOrSkip(work) {
  if (isOverloadCoolingDown() || refreshing.has(work)) return;
  refreshing.add(work);
  try {
    await work();
  } catch (_error) {
    // Keep the last rendered state. The shared API layer pauses polling on
    // overload; unrelated section errors still allow other refreshes.
  } finally {
    refreshing.delete(work);
  }
}

let appStarted = false;

// The session cookie is HttpOnly, so login state cannot be read in JS; probe an
// authenticated endpoint instead. A 401 lands on the login screen.
async function start() {
  clearLegacyPasswordCookie();
  try {
    await api("GET", "/v1/health");
  } catch (error) {
    if (error.code === "host_unavailable") {
      setTimeout(start, 5000);
      return;
    }
    showLogin();
    return;
  }
  showApp();
}

function showApp() {
  $("login").hidden = true;
  $("app").hidden = false;
  $("logout-button").hidden = false;
  $("mobile-nav-toggle").hidden = false;
  $("runtime-overview").hidden = false;
  setMobileNavOpen(false);
  const workspaceReady = initializeWorkspaces();
  workspaceReady.then(() => {
    const root = window.KernWorkspaceRoots?.chat;
    if (root) refreshChatImages(root);
  }).catch(error => notice(error.message, "error"));
  refreshPasskeySetup();
  scheduleIPhoneInstallCoach();
  loadPolicy().catch(() => {});
  // The provider redirects a tool OAuth connect back to /oauth/callback;
  // finish the exchange and return to that integration's Home detail page.
  if (location.pathname === "/oauth/callback") {
    const callbackSearch = location.search;
    const pendingTool = sessionStorage.getItem("kern_tool_connect");
    history.replaceState(null, "", "/");
    if (pendingTool) {
      const guideId = `tool:${pendingTool}`;
      recordHomeRoute("network", guideId, true);
      openHomeIntegration(guideId, false);
    } else {
      recordHomeRoute("home", "", true);
      showTab("home");
    }
    activeTabRefresh
      .then(() => completeToolConnect(callbackSearch))
      .catch(error => notice(error.message, "error"));
  } else {
    const workspaceRoute = workspaceRouteFromLocation();
    if (workspaceRoute?.resource === "analytics") {
      navigateWorkspaceRoute("analytics", null, true);
      showTab("analytics");
    } else if (workspaceRoute) {
      // Preserve copied deep links even if the first Workspace mount/index
      // request fails before the asynchronous restore can begin.
      navigateWorkspaceRoute(workspaceRoute.resource, workspaceRoute.itemId, true);
      showTab("home");
      void Promise.resolve()
        .then(() => {
          const currentRoute = workspaceRouteFromLocation();
          if (
            currentRoute?.resource !== workspaceRoute.resource
            || currentRoute.itemId !== workspaceRoute.itemId
          ) return;
          return restoreWorkspaceRoute(workspaceRoute);
        })
        .catch(error => notice(error.message, "error"));
    } else {
      if (!history.state?.kernHomeRoute) {
        const locationRoute = homeRouteFromLocation();
        recordHomeRoute(locationRoute.view, locationRoute.guideId, true);
      }
      const route = history.state?.kernHomeRoute;
      if (route === "approvals") {
        showTab("approvals");
      } else if (route === "swarm") {
        showTab("swarm");
      } else if (route && route !== "home" && homeDetailTabs.has(route)) {
        openHomeView(route, history.state.guideId || "", false);
      } else {
        showTab("home");
      }
    }
  }
  // Guard the recurring tick so a re-login within the same page load (the login
  // screen never reloads on success) cannot stack a second interval.
  if (appStarted) return;
  appStarted = true;
  tick();
  setInterval(tick, 5000);
  void refreshOrSkip(pollApprovalBadge);
  setInterval(() => refreshOrSkip(pollApprovalBadge), 3000);
}

// New chats and standing agents use this order even when the API sorts
// session option keys alphabetically. Web Apps have their own defaults.
const NEW_AGENT_MODELS = Object.freeze({
  codex: "gpt-6.3-astra",
  "codex-2": "gpt-6.3-astra",
  "codex-3": "gpt-6.3-astra",
  claude_code: "claude-opus-5-6",
  grok: "grok-4.7",
  "grok-2": "grok-4.7",
  hermes: "us.moonshotai.kimi-k3.1",
});

window.KernHost = {
  newAgentModels: NEW_AGENT_MODELS,
  preferredAgentRuntime(available) {
    return Object.keys(NEW_AGENT_MODELS).find(runtime => available.includes(runtime)) || available[0];
  },
  refreshChatImages,
  api,
  apiUpload,
  refreshNavigation() {
    return refreshWorkspaceNavigation();
  },
  markWorkspaceSeen,
  navigateWorkspace(resource, itemId = null, replace = false) {
    if (navigateWorkspaceRoute(resource, itemId, replace)) {
      workspaceNavigationActionSequence += 1;
    }
  },
  openWorkspace(resource, itemId = null) {
    if (resource === "chat") {
      return itemId ? openWorkspaceChat(itemId) : openWorkspaceNewChat();
    }
    if (resource === "apps") {
      return itemId ? openWorkspaceWebApp(itemId) : openWorkspaceAppLibrary();
    }
    return openWorkspaceGlobal(resource, itemId);
  },
  openAgentFile(path, fallbackPath = "") {
    openHomeView("files");
    return openLinkedAgentFile(path, fallbackPath);
  },
  chooseFiles(maximum = 10) {
    return new Promise(resolve => {
      const input = document.createElement("input");
      input.type = "file";
      input.multiple = maximum > 1;
      input.className = "host-file-picker";
      document.body.append(input);
      const finish = files => {
        input.remove();
        // Return the complete selection so the owning workspace can reject
        // an over-limit choice instead of silently accepting its first files.
        // `maximum` still controls whether the native picker permits multiple
        // selection when only one slot remains.
        resolve(files && files.length ? files : null);
      };
      input.addEventListener("change", () => finish(Array.from(input.files || [])), { once: true });
      input.addEventListener("cancel", () => finish(null), { once: true });
      input.click();
    });
  },
};

async function mountWorkspaces() {
  await mountWorkspace("chat", "panel-workspace-chat", "/workspace/chat.html");
  await mountWorkspace("web-apps", "panel-workspace-web-apps", "/workspace/web-apps.html");
  await mountWorkspace("global", "panel-workspace-global", "/workspace/global.html");
}

function mountWorkspaceFor(resource) {
  if (resource === "chat") return mountWorkspace("chat", "panel-workspace-chat", "/workspace/chat.html");
  if (resource === "web-apps") return mountWorkspace("web-apps", "panel-workspace-web-apps", "/workspace/web-apps.html");
  return mountWorkspace("global", "panel-workspace-global", "/workspace/global.html");
}

function initializeWorkspaces() {
  if (!workspaceInitialization) {
    workspaceInitialization = mountWorkspaces().catch(error => {
      workspaceInitialization = null;
      throw error;
    });
    // Sidebar indexes are helpful context, but they are not a prerequisite
    // for mounting any Workspace. In particular, Chat/App index failures must
    // not block independent Memory or Schedule routes.
    void workspaceInitialization.then(
      () => refreshWorkspaceNavigation().catch(error => notice(error.message, "error")),
      () => {},
    );
  }
  return workspaceInitialization;
}

async function mountWorkspace(name, panelId, htmlPath) {
  let mounting = workspaceMounts.get(name);
  if (!mounting) {
    mounting = performWorkspaceMount(name, panelId, htmlPath);
    workspaceMounts.set(name, mounting);
  }
  try {
    await mounting;
  } catch (error) {
    if (workspaceMounts.get(name) === mounting) workspaceMounts.delete(name);
    throw error;
  }
}

async function performWorkspaceMount(name, panelId, htmlPath) {
  const parsed = new DOMParser().parseFromString(await workspaceHtml(htmlPath), "text/html");
  const root = parsed.body.firstElementChild;
  if (!root) throw new Error(`workspace ${name} UI is empty`);
  const shadow = $(panelId).shadowRoot || $(panelId).attachShadow({ mode: "open" });
  shadow.replaceChildren();
  const assetName = name === "chat" ? "chat" : name === "web-apps" ? "web-apps" : "global";
  const stylesReady = Promise.all([
    addWorkspaceStyle(shadow, "/admin_ui.css"),
    addWorkspaceStyle(shadow, "/workspace/rich_text.css"),
    addWorkspaceStyle(shadow, "/workspace/composer.css"),
    addWorkspaceStyle(shadow, "/workspace/reminders.css"),
    addWorkspaceStyle(shadow, `/workspace/${assetName}.css`),
  ]);
  shadow.append(root);
  try {
    await stylesReady;
  } catch (error) {
    shadow.replaceChildren();
    throw error;
  }
  window.KernWorkspaceRoots[name] = shadow;
  if (!window.KernRichText) {
    await loadWorkspaceScript("/workspace/rich_text.js");
  }
  if (!window.KernReminders) await loadWorkspaceScript("/workspace/reminders.js");
  if (!window.KernComposerDrafts) await loadWorkspaceScript("/workspace/composer-drafts.js");
  await loadWorkspaceScript(`/workspace/${assetName}.js`);
}

function addWorkspaceStyle(root, href) {
  return new Promise((resolve, reject) => {
    const link = document.createElement("link");
    link.rel = "stylesheet";
    link.href = href;
    const timeout = setTimeout(() => finish(new Error(`Timed out loading ${href}`)), 30000);
    function finish(error) {
      clearTimeout(timeout);
      link.removeEventListener("load", onLoad);
      link.removeEventListener("error", onError);
      if (error) {
        link.remove();
        reject(error);
      } else resolve();
    }
    function onLoad() {
      finish(link.sheet ? null : new Error(`Could not load ${href}`));
    }
    function onError() {
      finish(new Error(`Could not load ${href}`));
    }
    link.addEventListener("load", onLoad);
    link.addEventListener("error", onError);
    root.append(link);
  });
}

function loadWorkspaceScript(src) {
  let loading = workspaceScriptLoads.get(src);
  if (loading) return loading;
  loading = new Promise((resolve, reject) => {
    const script = document.createElement("script");
    script.src = src;
    script.addEventListener("load", resolve, { once: true });
    script.addEventListener("error", () => reject(new Error(`Could not load ${src}`)), { once: true });
    document.body.append(script);
  });
  workspaceScriptLoads.set(src, loading);
  void loading.catch(() => {
    if (workspaceScriptLoads.get(src) === loading) workspaceScriptLoads.delete(src);
  });
  return loading;
}

async function refreshWorkspaceNavigation() {
  const sequence = ++workspaceNavigationRefreshSequence;
  const chatArchived = chatNavArchived;
  const webAppsArchived = webAppsNavArchived;
  let chat;
  let activeChat;
  let scheduledAgents;
  let spawnedAgents;
  let webApps;
  try {
    [chat, activeChat, scheduledAgents, spawnedAgents, webApps] = await Promise.all([
      api("GET", `/v1/workspace/chat/threads?spawned=false&archived=${chatArchived}`),
      chatArchived ? api("GET", "/v1/workspace/chat/threads?spawned=false") : Promise.resolve(null),
      api("GET", "/v1/workspace/chat/scheduled-agents"),
      api("GET", "/v1/workspace/chat/threads?spawned=true&archived=false"),
      api("GET", webAppsArchived ? "/v1/workspace/web-apps/apps?archived=true" : "/v1/workspace/web-apps/apps"),
    ]);
  } catch (error) {
    if (
      sequence !== workspaceNavigationRefreshSequence
      || chatArchived !== chatNavArchived
      || webAppsArchived !== webAppsNavArchived
    ) return;
    throw error;
  }
  if (
    sequence !== workspaceNavigationRefreshSequence
    || chatArchived !== chatNavArchived
    || webAppsArchived !== webAppsNavArchived
  ) return;
  chatNavItems = chat.threads || [];
  activeChatNavItems = (activeChat || chat).threads || [];
  scheduledAgentNavItems = scheduledAgents.threads || [];
  spawnedAgentNavItems = spawnedAgents.threads || [];
  webAppNavItems = webApps.apps || [];
  renderWorkspaceNavigation();
}

function renderWorkspaceNavigation() {
  if (workspaceReorder.busy) return;
  const focusedId = document.activeElement?.dataset.reorderId;
  renderWorkspaceRows("chat-nav-items", chatNavItems, "open-chat", chatNavArchived);
  renderWorkspaceRows("web-apps-nav-items", webAppNavItems, "open-web-app", webAppsNavArchived);
  renderWorkspaceRows("scheduled-agents-nav-items", scheduledAgentNavItems, "open-chat", false);
  renderWorkspaceRows("spawned-agents-nav-items", spawnedAgentNavItems, "open-chat", false);
  $("spawned-agents-nav-items").hidden = !spawnedNavExpanded;
  const spawnedToggle = document.querySelector('[data-action="toggle-spawned-agents"]');
  spawnedToggle.textContent = spawnedNavExpanded ? "Collapse" : "Expand";
  spawnedToggle.setAttribute("aria-expanded", String(spawnedNavExpanded));
  if (focusedId) {
    document.querySelector(`[data-reorder-id="${CSS.escape(focusedId)}"]`)?.focus({ preventScroll: true });
  }
  const chatArchive = document.querySelector('[data-action="show-chat-archive"]');
  const appArchive = document.querySelector('[data-action="show-web-app-archive"]');
  if (chatArchive) {
    chatArchive.textContent = chatNavArchived ? "Active" : "Archived";
    chatArchive.setAttribute("aria-pressed", String(chatNavArchived));
  }
  if (appArchive) {
    appArchive.textContent = webAppsNavArchived ? "Active" : "Archived";
    appArchive.setAttribute("aria-pressed", String(webAppsNavArchived));
  }
  for (const resource of ["memory"]) {
    $(`tab-workspace-${resource}`).classList.toggle(
      "active-tab",
      activeTab === "workspace-global" && window.KernWorkspaceGlobal?.resource === resource,
    );
  }
}

async function openWorkspaceGlobal(resource, itemId = null, updateHistory = true, view = "active") {
  if (resource === "analytics") {
    if (updateHistory) navigateWorkspaceRoute(resource);
    showTab("analytics");
    return true;
  }
  const actionSequence = ++workspaceNavigationActionSequence;
  await mountWorkspaceFor("global");
  if (actionSequence !== workspaceNavigationActionSequence) return;
  if (!showTab("workspace-global", actionSequence)) return;
  if (updateHistory) navigateWorkspaceRoute(resource, itemId);
  const opened = await window.KernWorkspaceGlobal.open(resource, itemId, view);
  renderWorkspaceNavigation();
  return opened;
}

function renderWorkspaceRows(containerId, items, action, archived) {
  const container = $(containerId);
  container.replaceChildren();
  for (const item of items) {
    const kind = action === "open-chat" ? "chat" : "web-apps";
    const itemId = kind === "chat" ? item.thread_id : item.app_id;
    const pending = workspacePendingMutations.has(`${kind}:${itemId}`);
    const row = document.createElement("div");
    row.className = "workspace-nav-row";
    const button = document.createElement("button");
    button.className = "workspace-nav-item";
    button.dataset.action = action;
    button.dataset.itemId = itemId;
    button.disabled = pending;
    const primary = document.createElement("span");
    primary.className = "workspace-nav-primary";
    if (item.status === "running" || item.latest_event_type === "thread.error") {
      const dot = document.createElement("span");
      const running = item.status === "running";
      dot.className = running ? "workspace-nav-running" : "workspace-nav-error";
      dot.setAttribute("aria-label", running ? "Agent running" : "Agent error");
      primary.append(dot);
    }
    const label = document.createElement("span");
    label.className = "workspace-nav-label";
    label.textContent = item.name || itemId;
    primary.append(label);
    const hasChanges = workspaceLastSeen.hasChanges(
      kind === "chat" ? "chat" : "apps",
      item,
    );
    if (hasChanges) {
      const dot = document.createElement("span");
      dot.className = "workspace-nav-unseen";
      dot.setAttribute("role", "img");
      dot.setAttribute("aria-label", "New activity");
      primary.append(dot);
    }
    button.append(primary);
    const task = typeof item.task === "string" ? item.task.trim() : "";
    if (task) {
      const taskLine = document.createElement("span");
      taskLine.className = "workspace-nav-task";
      taskLine.textContent = task;
      button.append(taskLine);
    }
    if (item.spawned_by_thread_id) {
      const origin = document.createElement("span");
      origin.className = "workspace-nav-meta";
      origin.textContent = `Spawned by ${item.spawned_by_thread_id}`;
      button.append(origin);
    }
    const session = kind === "chat" ? item : item.agent_settings || item.session || {};
    const settings = [runtimeLabel(session.agent_runtime), session.model, session.effort]
      .filter(Boolean)
      .join(" · ");
    if (settings) {
      const meta = document.createElement("span");
      meta.className = "workspace-nav-meta";
      meta.textContent = settings;
      button.append(meta);
    }
    const detail = [item.name || itemId, task, item.spawned_by_thread_id && `Spawned by ${item.spawned_by_thread_id}`, settings].filter(Boolean).join("\n");
    button.title = hasChanges ? `${detail}\nNew activity` : detail;
    row.append(button);
    if (archived) {
      const restore = document.createElement("button");
      restore.className = "workspace-nav-row-action";
      restore.dataset.action = action === "open-chat" ? "unarchive-chat" : "unarchive-web-app";
      restore.dataset.itemId = itemId;
      restore.disabled = pending;
      restore.title = "Restore";
      restore.setAttribute("aria-label", `Restore ${item.name || itemId}`);
      restore.textContent = "↩";
      row.append(restore);
    }
    if (!archived && ["web-apps-nav-items", "scheduled-agents-nav-items"].includes(containerId)) {
      workspaceReorder.addHandle(
        container, row, kind === "web-apps" ? "apps" : "schedules",
        itemId, item.name || itemId, pending,
      );
    }
    container.append(row);
  }
}

async function findChatNavItem(threadId) {
  if (threadId.startsWith("schedule-")) {
    let thread = scheduledAgentNavItems.find(item => item.thread_id === threadId);
    if (thread) return { item: thread, archived: false, scheduled: true, items: scheduledAgentNavItems };
    const response = await api("GET", "/v1/workspace/chat/scheduled-agents");
    const items = response.threads || [];
    thread = items.find(item => item.thread_id === threadId);
    return thread ? { item: thread, archived: false, scheduled: true, items } : null;
  }
  let spawned = spawnedAgentNavItems.find(item => item.thread_id === threadId);
  if (spawned) return { item: spawned, archived: false, spawned: true, scheduled: false, items: spawnedAgentNavItems };
  let thread = chatNavItems.find(item => item.thread_id === threadId);
  if (thread) return { item: thread, archived: chatNavArchived, scheduled: false, items: chatNavItems };
  for (const archived of [false, true]) {
    for (const isSpawned of [false, true]) {
      const response = await api("GET", `/v1/workspace/chat/threads?spawned=${isSpawned}&archived=${archived}`);
      const items = response.threads || [];
      thread = items.find(item => item.thread_id === threadId);
      if (!thread) continue;
      return { item: thread, archived, spawned: isSpawned, scheduled: false, items };
    }
  }
  return null;
}

async function openWorkspaceNewChat(updateHistory = true, prompt = "") {
  const actionSequence = ++workspaceNavigationActionSequence;
  await mountWorkspaceFor("chat");
  if (actionSequence !== workspaceNavigationActionSequence) return false;
  chatNavArchived = false;
  if (!showTab("workspace-chat", actionSequence)) return false;
  if (updateHistory) navigateWorkspaceRoute("chat");
  window.KernChat.newThread(prompt);
  await refreshWorkspaceNavigation();
  return true;
}

async function openWorkspaceChat(threadId, updateHistory = true) {
  if (workspacePendingMutations.has(`chat:${threadId}`)) return;
  const actionSequence = ++workspaceNavigationActionSequence;
  await mountWorkspaceFor("chat");
  if (actionSequence !== workspaceNavigationActionSequence) return;
  const found = await findChatNavItem(threadId);
  if (actionSequence !== workspaceNavigationActionSequence) return;
  if (!found) return false;
  if (found.scheduled) {
    scheduledAgentNavItems = found.items;
  } else if (found.spawned) {
    if (!found.archived) {
      spawnedNavExpanded = true;
      spawnedAgentNavItems = found.items;
    }
  } else {
    chatNavArchived = found.archived;
    chatNavItems = found.items;
    if (!found.archived) activeChatNavItems = chatNavItems;
  }
  renderWorkspaceNavigation();
  if (!showTab("workspace-chat", actionSequence)) return;
  if (updateHistory) navigateWorkspaceRoute("chat", threadId);
  try {
    await window.KernChat.openThread(found.item);
  } catch (error) {
    if (actionSequence === workspaceNavigationActionSequence) throw error;
  }
  return true;
}

async function findWebAppNavItem(appId) {
  let selected = webAppNavItems.find(item => item.app_id === appId);
  if (selected) {
    return { item: selected, archived: webAppsNavArchived, items: webAppNavItems };
  }
  for (const archived of [false, true]) {
    const response = await api(
      "GET",
      archived ? "/v1/workspace/web-apps/apps?archived=true" : "/v1/workspace/web-apps/apps",
    );
    const items = response.apps || [];
    selected = items.find(item => item.app_id === appId);
    if (!selected) continue;
    return { item: selected, archived, items };
  }
  return null;
}

async function openWorkspaceWebApp(appId, updateHistory = true) {
  if (workspacePendingMutations.has(`web-apps:${appId}`)) return;
  const actionSequence = ++workspaceNavigationActionSequence;
  await mountWorkspaceFor("web-apps");
  if (actionSequence !== workspaceNavigationActionSequence) return;
  const found = await findWebAppNavItem(appId);
  if (actionSequence !== workspaceNavigationActionSequence) return;
  if (!found) return false;
  webAppsNavArchived = found.archived;
  webAppNavItems = found.items;
  renderWorkspaceNavigation();
  if (!showTab("workspace-web-apps", actionSequence)) return;
  if (updateHistory) navigateWorkspaceRoute("apps", appId);
  try {
    await window.KernWebApps.open(found.item, webAppsNavArchived, false);
    // App navigation tracks rendered revisions, not embedded Chat messages.
    markWorkspaceSeen("apps", {
      ...found.item,
      latest_message_seq: Number(found.item.seen_message_seq) || 0,
    });
  } catch (error) {
    if (actionSequence === workspaceNavigationActionSequence) throw error;
  }
  return true;
}

async function openWorkspaceAppLibrary(updateHistory = true) {
  const actionSequence = ++workspaceNavigationActionSequence;
  await mountWorkspaceFor("web-apps");
  if (actionSequence !== workspaceNavigationActionSequence) return false;
  webAppsNavArchived = false;
  if (!showTab("workspace-web-apps", actionSequence)) return false;
  if (updateHistory) navigateWorkspaceRoute("apps");
  await window.KernWebApps.clear();
  return true;
}

async function restoreWorkspaceRoute(route) {
  if (route.resource === "schedules") {
    route = { ...route, resource: "scheduled-agents" };
  }
  // Direct loads and copied collection URLs start without history state. Make
  // the current entry a real Workspace entry before any asynchronous restore
  // work so opening a Home detail can preserve it for browser Back.
  navigateWorkspaceRoute(route.resource, route.itemId, true);
  let opened = true;
  if (route.resource === "chat") {
    opened = route.itemId
      ? await openWorkspaceChat(route.itemId, false)
      : await openWorkspaceNewChat(false);
  } else if (route.resource === "apps") {
    opened = route.itemId
      ? await openWorkspaceWebApp(route.itemId, false)
      : await openWorkspaceAppLibrary(false);
  } else {
    opened = await openWorkspaceGlobal(route.resource, route.itemId, false);
  }
  if (opened === false) {
    recordHomeRoute("home", "", true);
    showTab("home");
    notice("That Workspace item is no longer available.", "error");
  }
}

async function setWorkspaceArchived(kind, threadId, archived) {
  const pendingKey = `${kind}:${threadId}`;
  if (workspacePendingMutations.has(pendingKey)) return;
  const actionSequence = ++workspaceNavigationActionSequence;
  const base = kind === "chat" ? "/v1/workspace/chat/threads" : "/v1/workspace/web-apps/apps";
  workspacePendingMutations.add(pendingKey);
  renderWorkspaceNavigation();
  try {
    await api("POST", `${base}/${encodeURIComponent(threadId)}/${archived ? "archive" : "unarchive"}`, {});
    await refreshWorkspaceNavigation();
    if (archived) backToHome(actionSequence);
  } finally {
    workspacePendingMutations.delete(pendingKey);
    renderWorkspaceNavigation();
  }
}

document.addEventListener("click", event => {
  const target = event.target;
  if (!(target instanceof Element)) return;
  if (!target.closest(".guide-copy-button")) dismissCallbackCopyFeedback();
  // The expanded usage panel is a floating overlay; a tap anywhere outside it
  // (the pill's own tap is handled by its action) dismisses it like a menu.
  if (!target.closest(".runtime-overview")) collapseRuntimeOverview();
  const button = target.closest("button[data-action]");
  if (!button) return;
  const { action } = button.dataset;
  const runtime = button.dataset.runtime;
  const path = button.dataset.path;
  const fileType = button.dataset.fileType;
  const itemId = button.dataset.itemId;
  const actions = {
    "login": () => login(),
    "logout": () => logout(),
    "show-ios-install": () => showIPhoneInstallGuide(button),
    "close-ios-install": () => closeIPhoneInstallGuide(),
    "dismiss-ios-install": () => dismissIPhoneInstall(),
    "setup-passkey": () => setupPasskey(),
    "show-passkey-guidance": () => openPasskeyGuidance(),
    "toggle-mobile-nav": () => toggleMobileNav(),
    "close-mobile-nav": () => setMobileNavOpen(false, true),
    "new-chat": async () => {
      await openWorkspaceNewChat();
    },
    "getting-started-prompt": async () => {
      await openWorkspaceNewChat(true, STARTER_PROMPTS[button.dataset.step] || "");
    },
    "dismiss-getting-started": async () => {
      await dismissGettingStarted();
    },
    "new-web-app": async () => {
      const actionSequence = ++workspaceNavigationActionSequence;
      await mountWorkspaceFor("web-apps");
      if (actionSequence !== workspaceNavigationActionSequence) return;
      webAppsNavArchived = false;
      if (!showTab("workspace-web-apps", actionSequence)) return;
      navigateWorkspaceRoute("apps");
      await window.KernWebApps.create();
      await refreshWorkspaceNavigation();
    },
    "open-chat": () => openWorkspaceChat(itemId),
    "open-web-app": () => openWorkspaceWebApp(itemId),
    "open-workspace-global": () => openWorkspaceGlobal(button.dataset.resource),
    "show-scheduled-agent-archive": () => openWorkspaceGlobal("scheduled-agents", null, true, "archived"),
    "new-scheduled-agent": () => openWorkspaceGlobal("scheduled-agents", null, true, "new"),
    "unarchive-chat": () => setWorkspaceArchived("chat", itemId, false),
    "unarchive-web-app": () => setWorkspaceArchived("web-apps", itemId, false),
    "show-chat-archive": async () => {
      const actionSequence = ++workspaceNavigationActionSequence;
      chatNavArchived = !chatNavArchived;
      await refreshWorkspaceNavigation();
      if (actionSequence !== workspaceNavigationActionSequence) return;
      backToHome(actionSequence);
    },
    "toggle-spawned-agents": () => {
      spawnedNavExpanded = !spawnedNavExpanded;
      renderWorkspaceNavigation();
    },
    "show-web-app-archive": async () => {
      const actionSequence = ++workspaceNavigationActionSequence;
      webAppsNavArchived = !webAppsNavArchived;
      await refreshWorkspaceNavigation();
      if (actionSequence !== workspaceNavigationActionSequence) return;
      backToHome(actionSequence);
    },
    "auto-policy": () => openAutoPolicy(button.dataset.tool, button.dataset.toolAction),
    "approval-refresh": () => refreshApprovals(),
    "approval-view": () => changeApprovalView(button.dataset.view),
    "approval-page": () => changeApprovalPage(Number(button.dataset.page)),
    "approval-decide": () => decideApproval(button.dataset.key, button.dataset.decision),
    "approval-bulk": () => decideVisibleApprovals(button.dataset.decision),
    "show-tab": () => {
      if (button.dataset.tab === "home") return backToHome();
      if (button.dataset.tab === "approvals") recordHomeRoute("approvals");
      if (button.dataset.tab === "swarm") {
        recordHomeRoute("swarm");
        history.replaceState({ ...history.state, swarmReturn: true }, "");
      }
      showTab(button.dataset.tab);
    },
    "close-swarm": () => closeSwarm(),
    "swarm-filter": () => setSwarmFilter(button.dataset.swarmFilter),
    "open-home-view": () => openHomeView(button.dataset.view),
    "open-home-integration": () => openHomeIntegration(button.dataset.guide),
    "home-back": () => backToHome(),
    "open-provider": () => {
      collapseRuntimeOverview();
      openHomeIntegration(button.dataset.provider);
    },
    "start-login": () => startLogin(runtime),
    "toggle-runtime-account": () => setRuntimeAccountEnabled(button.dataset.runtime, button.dataset.enabled === "true"),
    "reset-linked-account": () => resetLinkedAccount(button.dataset.runtime),
    "complete-claude-login": () => completeClaudeLogin(),
    "refresh-training": () => refreshTrainingWarning(),
    "toggle-runtime-overview": () => toggleRuntimeOverview(button.dataset.overviewGroup),
    "reboot-host": () => rebootHost(),
    "file-up": () => loadParentDirectory(),
    "file-go": () => goToFilePath(),
    "download-file": () => downloadViewedFile(),
    "open-file-path": () => openAgentPath(path, fileType),
    "load-policy": () => loadPolicy(),
    "toggle-github-repo-audit": () => toggleGithubRepoAudit(button.dataset.repoKey),
    "enable-integration": () => setIntegrationEnabled(button.dataset.integration, true),
    "disable-integration": () => setIntegrationEnabled(button.dataset.integration, false),
    "save-host-inference-provider": () => saveHostInferenceProvider(button.dataset.provider),
    "enable-host-inference-provider": () => enableHostInferenceProvider(button.dataset.provider),
    "disable-host-inference-provider": () => disableHostInferenceProvider(button.dataset.provider),
    "clear-host-inference-provider": () => clearHostInferenceProvider(button.dataset.provider),
    "add-github-repo": () => addGithubRepo(),
    "remove-github-repo": () => removeGithubRepo(button.dataset.owner, button.dataset.repo),
    "enable-github-block-main-pushes": () => setGithubBlockMainPushes(true),
    "disable-github-block-main-pushes": () => setGithubBlockMainPushes(false),
    "enable-github-require-approval": () => setGithubRequireApproval(true),
    "disable-github-require-approval": () => setGithubRequireApproval(false),
    "enable-web-search": () => setProviderWebSearch(button.dataset.provider, true),
    "disable-web-search": () => setProviderWebSearch(button.dataset.provider, false),
    "connect-bedrock-credentials": () => connectBedrockCredentials(button.dataset.integration),
    "add-domain-rule": () => addDomainRule(),
    "toggle-domain-method": () => button.setAttribute("aria-pressed", String(button.getAttribute("aria-pressed") !== "true")),
    "remove-domain-rule": () => removeDomainRule(button.dataset.domain),
    "set-github-credential": () => setGithubCredential(),
    "save-xai-video-storage": () => saveXaiVideoStorage(),
    "delete-xai-video-storage": () => deleteXaiVideoStorage(),
    "recheck-github-audit": () => recheckGithubAudit(),
    "delete-github-credential": () => deleteGithubCredential(),
    "toggle-net-denied": () => toggleNetDeniedFilter(),
    "net-page": () => netLog.showPage(button.dataset.page).catch(() => {}),
    "agent-page": () => agentLog.showPage(button.dataset.page).catch(() => {}),
    "tool-page": () => toolLog.showPage(button.dataset.page).catch(() => {}),
    "host-diagnostic-page": () => hostDiagnosticLog.showPage(button.dataset.page).catch(() => {}),
    "database-storage-refresh": () => refreshDatabaseStorage(),
    "copy-host-diagnostic": () => copyHostDiagnostic(button),
    "enable-tool": () => setToolEnabled(button.dataset.tool, true),
    "disable-tool": () => setToolEnabled(button.dataset.tool, false),
    "save-tool-config": () => saveToolConfig(button.dataset.tool, button.dataset.key),
    "connect-tool": () => connectTool(button.dataset.tool, button.dataset.connection || ""),
    "disconnect-tool": () => disconnectTool(button.dataset.tool, button.dataset.connection || ""),
    "connect-linked-device": () => connectLinkedDevice(button.dataset.tool),
    "refresh-linked-device": () => refreshLinkedDevice(button.dataset.tool),
    "disconnect-linked-device": () => disconnectLinkedDevice(button.dataset.tool),
    "copy-callback-uri": () => copyCallbackUri(button),
    "copy-setup-code": () => copySetupCode(button),
  };
  const handler = actions[action];
  if (!handler) return;
  try {
    Promise.resolve(handler()).catch(error => notice(error.message, "error"));
  } catch (error) {
    notice(error.message, "error");
  }
});

function closeSwarm() {
  if (history.state?.swarmReturn) history.back();
  else backToHome();
}

setUnauthorizedHandler(showLogin);
document.addEventListener("keydown", event => {
  if (event.key !== "Escape") return;
  if (activeTab === "swarm") { closeSwarm(); return; }
  if (!$("ios-install-overlay").hidden) closeIPhoneInstallGuide();
  collapseRuntimeOverview();
  if (mobileNavOpen) setMobileNavOpen(false, true);
});
window.addEventListener("resize", () => {
  setMobileNavOpen(mobileNavOpen);
  syncIPhoneStandaloneViewport();
});
window.addEventListener("pageshow", () => {
  syncIPhoneStandaloneViewport();
  syncWorkspaceKeyboardVisibility();
  if (isIPhoneStandalone()) hideIPhoneInstallUi();
});
window.addEventListener("orientationchange", syncIPhoneStandaloneViewport);
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible") {
    syncIPhoneStandaloneViewport();
    syncWorkspaceKeyboardVisibility();
  }
});
window.addEventListener("popstate", event => {
  const workspaceRoute = workspaceRouteFromLocation();
  if (workspaceRoute) {
    void restoreWorkspaceRoute(workspaceRoute).catch(error => notice(error.message, "error"));
    return;
  }
  const route = event.state?.kernHomeRoute;
  if (route === "approvals") {
    showTab("approvals");
  } else if (route === "swarm") {
    showTab("swarm");
  } else if (route && route !== "home" && homeDetailTabs.has(route)) {
    openHomeView(route, event.state.guideId || "", false);
  } else {
    showTab("home");
  }
});
bindIPhoneStandaloneSidebarSwipe();
$("host-diagnostic-severity").addEventListener("change", changeHostDiagnosticFilters);
$("host-diagnostic-component").addEventListener("change", changeHostDiagnosticFilters);
$("github-credential-scope").addEventListener("change", selectGithubCredential);
$("github-credential-mode").addEventListener("change", toggleGithubCredentialMode);
$("policy-guard-request-content").addEventListener("change", event => {
  const websocket = $("policy-allow-websocket");
  websocket.disabled = event.target.checked;
  if (websocket.disabled) websocket.checked = false;
});
$("password").addEventListener("keydown", event => { if (event.key === "Enter") login(); });
$("file-path").addEventListener("keydown", event => { if (event.key === "Enter") goToFilePath(); });
start();

// The privacy notice adds a toolbar row. Measure it so desktop workspaces and
// sticky navigation keep their available height when the notice appears/clears.
new ResizeObserver(([entry]) => {
  document.documentElement.style.setProperty("--topbar-height", `${entry.target.getBoundingClientRect().height}px`);
}).observe(document.querySelector(".topbar"));
