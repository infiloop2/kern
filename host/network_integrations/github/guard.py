"""GitHub request guard: all reads allowed, writes scoped to listed repos.

Runs in the proxy for hosts under the GitHub apexes. When the integration is
enabled, every read is allowed (an agent's utility comes from many data-in
paths — read any repo, public or private, that the injected token reaches).
The controlled side is writes: a mutation must target a configured write
repository, and the subset that reaches past repository content is denied.
Dispatching an existing workflow is treated as a repository-scoped write; the
remaining workflow administration routes stay denied. So the guard only ever
gates writes; reads pass through.

This module also owns the post-decision hooks on GitHub domains: the direct-main
push block and ``.github`` push-approval gate (``gate_response``, with parsing
and quarantine support in ``push_gate``), plus working-credential injection
(``rewrite_request_headers``).
"""

from __future__ import annotations

import base64
import json
import re
from urllib.parse import parse_qs, parse_qsl, urlencode

from host.network_integrations.base import (
    AccountAttestor,
    fixed_user_agent,
    request_param_denial,
)
from host.network_integrations.github import push_gate
from host.network_integrations.github.manifest import GitHubIntegration
from host.param_guard import find_denial
from host.runtime.core.network_policy import normalized_path, route_allowed
from host.runtime.core.state import count_pending_pushes, enqueue_pending_push, read_proxy_github_token

# The domains where the proxy injects the active GitHub credential after the
# repo guard has passed, keyed by the auth scheme each host expects: git
# smart HTTP (and the web/raw/codeload hosts) authenticate tokens as the
# Basic password with GitHub's conventional x-access-token username, while
# the REST hosts take Bearer. The signed-URL domains are strip-only: an
# Authorization header actively breaks a presigned download, and the signed
# URL is the access control there.
GITHUB_BEARER_DOMAINS = {"api.github.com", "uploads.github.com"}
GITHUB_BASIC_DOMAINS = {"github.com", "codeload.github.com", "raw.githubusercontent.com"}
GITHUB_STRIP_ONLY_DOMAINS = {
    "github-cloud.githubusercontent.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "results-receiver.actions.githubusercontent.com",
}
GITHUB_ACTIONS_BLOB_APEX = "blob.core.windows.net"
# GitHub expanded its documented Actions storage accounts on 2026-10-22:
# https://github.blog/changelog/2026-10-22-meta-api-endpoints-updated-for-actions-blob-storage/
GITHUB_ACTIONS_BLOB_ACCOUNT_RE = re.compile(
    r"productionresultssa(?:[0-9]|1[0-9]|[34][0-9]|1[0-9]{2})"
)
GITHUB_ACTIONS_BLOB_ROUTE = (("GET", "HEAD"), ())
AZURE_SAS_SIGNATURE_RE = re.compile(r"[A-Za-z0-9+/]{43}=")
# Actions names a run and its job with canonical UUIDs in this fixed log path.
# A UUID's final group is 12 characters, so about 1.6% of them contain a 10-16
# digit stretch that the destination-agnostic G11 DIGIT_RUN rule reads as a
# phone, card, or account number. Match only those two provider-owned
# identifiers, not arbitrary UUIDs elsewhere on the blob host.
GITHUB_ACTIONS_BLOB_UUID_PATTERN = (
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
GITHUB_ACTIONS_BLOB_LOG_PATH_RE = re.compile(
    rf"^(/actions-results/)(?:{GITHUB_ACTIONS_BLOB_UUID_PATTERN})"
    rf"(/workflow-job-run-)(?:{GITHUB_ACTIONS_BLOB_UUID_PATTERN})"
    r"(/logs/job/job-logs\.txt)$"
)
GITHUB_ACTIONS_BLOB_ARTIFACT_PATH_RE = re.compile(
    rf"^(/actions-results/)(?:{GITHUB_ACTIONS_BLOB_UUID_PATTERN})"
    rf"(/workflow-job-run-)(?:{GITHUB_ACTIONS_BLOB_UUID_PATTERN})"
    r"(/artifacts/)[0-9a-f]{64}(\.zip)$"
)
GITHUB_ACTIONS_BLOB_ARTIFACT_DISPOSITION_RE = re.compile(
    r'^attachment; filename="(?:agent-admin-result-[1-9][0-9]{0,8}'
    r'|(?P<filename>ios-lock[A-Za-z0-9._-]*))\.zip"$'
)
# Preserve identifier lengths so G1 still measures the forwarded path length.
GITHUB_ACTIONS_BLOB_NEUTRAL_UUID = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
GITHUB_ACTIONS_BLOB_NEUTRAL_ARTIFACT_ID = "artifact" * 8
ROUTES = {
    "github.com": (("GET", "HEAD", "POST"), ()),
    "api.github.com": (("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"), ()),
    "uploads.github.com": (("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"), ()),
    "codeload.github.com": (("GET", "HEAD"), ()),
    "raw.githubusercontent.com": (("GET", "HEAD"), ()),
    "objects.githubusercontent.com": (("GET", "HEAD"), ()),
    "github-cloud.githubusercontent.com": (("GET", "HEAD"), ()),
    "release-assets.githubusercontent.com": (("GET", "HEAD"), ()),
    "results-receiver.actions.githubusercontent.com": (("GET", "HEAD"), ()),
}
# Keep queued Git packs independent of the provider inspection ceiling.
MAX_GATED_PUSH_BYTES = 128 * 1024 * 1024

GUARDED_HOSTS = frozenset({"github.com", "api.github.com", "uploads.github.com"})


def _is_github_actions_blob_host(host: str) -> bool:
    lowered = host.lower()
    suffix = f".{GITHUB_ACTIONS_BLOB_APEX}"
    if not lowered.endswith(suffix):
        return False
    account = lowered[: -len(suffix)]
    return GITHUB_ACTIONS_BLOB_ACCOUNT_RE.fullmatch(account) is not None


def _neutralized_github_actions_blob_path(path: str) -> str:
    match = GITHUB_ACTIONS_BLOB_LOG_PATH_RE.fullmatch(path)
    if match is not None:
        return (
            match.group(1)
            + GITHUB_ACTIONS_BLOB_NEUTRAL_UUID
            + match.group(2)
            + GITHUB_ACTIONS_BLOB_NEUTRAL_UUID
            + match.group(3)
        )
    match = GITHUB_ACTIONS_BLOB_ARTIFACT_PATH_RE.fullmatch(path)
    if match is not None:
        return (
            match.group(1)
            + GITHUB_ACTIONS_BLOB_NEUTRAL_UUID
            + match.group(2)
            + GITHUB_ACTIONS_BLOB_NEUTRAL_UUID
            + match.group(3)
            + GITHUB_ACTIONS_BLOB_NEUTRAL_ARTIFACT_ID
            + match.group(4)
        )
    return path


def _route(host: str) -> tuple[tuple[str, ...], tuple[str, ...]] | None:
    lowered = host.lower()
    if _is_github_actions_blob_host(lowered):
        return GITHUB_ACTIONS_BLOB_ROUTE
    return ROUTES.get(lowered)


def host_allowed(config: GitHubIntegration, host: str) -> bool:
    del config
    return _route(host) is not None


def _credential_scope(host: str, path: str) -> str:
    normalized = normalized_path(path)
    if host in GITHUB_BEARER_DOMAINS:
        prefix, separator, rest = normalized.lstrip("/").partition("/")
        if not separator or prefix.lower() != "repos":
            return ""
        normalized = rest
    target = _github_repo_from_path(normalized)
    return "/".join(target) if target else ""


def rewrite_request_headers(
    config: object,
    method: str,
    host: str,
    path: str,
    query: str,
    headers: list[tuple[str, str]],
    body: bytes,
) -> list[tuple[str, str]]:
    """Credential injection: on GitHub domains, strip whatever
    ``Authorization`` the agent sent and inject the active working token
    (``proxy_github_token`` row) instead. The agent never holds the
    credential — there is nothing to copy or exfiltrate, revocation is one
    row delete — and an agent-smuggled token cannot substitute another
    identity. Runs only after the request passed the repo guard; the custom
    integration cannot claim these domains, so every allowed request here
    came through the GitHub integration. Without a working token the
    request goes upstream unauthenticated (public reads work, private access
    gets a GitHub rejection). Only an exact repository path can select
    a repository credential. Headers, body and query cannot select one."""
    del config, method, query, body
    headers = fixed_user_agent(headers)
    lowered = host.lower()
    if (
        lowered not in GITHUB_BEARER_DOMAINS
        and lowered not in GITHUB_BASIC_DOMAINS
        and lowered not in GITHUB_STRIP_ONLY_DOMAINS
        and not _is_github_actions_blob_host(lowered)
    ):
        return headers
    headers = [(key, value) for key, value in headers if key.lower() != "authorization"]
    if _is_github_actions_blob_host(lowered):
        return headers
    if lowered in GITHUB_STRIP_ONLY_DOMAINS:
        return headers
    token = read_proxy_github_token(_credential_scope(lowered, path))
    if not token:
        return headers
    if lowered in GITHUB_BEARER_DOMAINS:
        headers.append(("Authorization", f"Bearer {token}"))
    else:
        credentials = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        headers.append(("Authorization", f"Basic {credentials}"))
    return headers


def request_denied(
    config: GitHubIntegration,
    method: str,
    host: str,
    path: str,
    query: str,
    headers: list[tuple[str, str]],
    body: bytes,
    account_attestor: AccountAttestor | None = None,
) -> str | None:
    """Apply the GitHub-owned route and repository write guard."""
    del account_attestor
    route = _route(host)
    if route is None or not route_allowed(method, path, query, *route):
        return "network_policy_denied"
    if _is_github_actions_blob_host(host):
        return _github_actions_blob_request_denied(path, query, headers)
    method = method.upper()
    host = host.lower()
    path = normalized_path(path)
    guarded_host = host in GUARDED_HOSTS
    # Headers are not inspected here. GitHub reflects nothing back, and the
    # agent already has a sanctioned high-bandwidth path to it (a write to a
    # configured repository, body unscanned), so a header adds no channel that
    # is not already open by design. What does matter — the agent's
    # Authorization — is stripped and replaced in rewrite_request_headers.
    if guarded_host and method in {"GET", "HEAD"}:
        # Query values on the REST/web hosts are agent-authored. Generic
        # machine-token checks stay off: revision ids, blob shas and ref names
        # are legitimately machine-shaped here. Every specific rule remains.
        param_denial = request_param_denial("", query, allow_machine_tokens=True)
        if param_denial is not None:
            return param_denial
    if not guarded_host:
        return None
    write_repos = {(item.owner, item.repo) for item in config.write_repositories}
    require_approval = config.require_dot_github_approval
    if host == "github.com":
        return _github_com_request_denied(write_repos, method, path, query, body)
    if host == "api.github.com":
        return _github_api_request_denied(write_repos, method, path, host=host, require_approval=require_approval)
    if host == "uploads.github.com":
        return _github_api_request_denied(write_repos, method, path, host=host, require_approval=False)
    return "github_repo_scope_required"


def _github_actions_blob_request_denied(
    path: str, query: str, headers: list[tuple[str, str]]
) -> str | None:
    """Guard GitHub Actions' provider-issued Azure Blob download query.

    The global parameter guard deliberately remains destination-agnostic and
    continues to reject credential-named ``sig`` query values. Here, after the
    GitHub integration has selected an HTTPS, GET/HEAD-only Azure Blob host,
    inspect the decoded signature with only generic machine-token checks
    disabled, require Azure's exact Base64 HMAC-SHA256 signature shape, then
    substitute a neutral value before applying the unchanged full-query guard.
    Non-``sig`` query keys and values retain the standard checks except for
    the validated artifact disposition filename described below.

    The run and job UUIDs in Actions' fixed job-log and artifact paths are
    neutralized the same way, because a digit-heavy one is otherwise
    unreadable. The artifact path's provider-generated 64-hex ZIP id also
    matches the generic raw-key rule, so only that exact path component is
    neutralized. Replacements preserve length for the structural guard; all
    other path components retain the unchanged checks. On the fixed artifact
    path, validate the signed response-disposition as an ASCII ZIP basename:
    an agent-admin result with a short run attempt, or the ios-lock ZIP family.
    Native-lock names may include source revisions and branch identifiers, so
    only their generic machine-token checks are relaxed after checking explicit
    secrets and personal identifiers. Every other query field retains the
    standard guard.
    """
    try:
        pairs = parse_qsl(
            query,
            keep_blank_values=True,
            encoding="utf-8",
            errors="strict",
        )
    except UnicodeDecodeError:
        return "request_param_encoded_blob_denied"
    signatures = [
        value for key, value in pairs if key.lower() == "sig"
    ]
    if len(signatures) != 1 or not signatures[0]:
        return "network_policy_denied"
    artifact_path = GITHUB_ACTIONS_BLOB_ARTIFACT_PATH_RE.fullmatch(path) is not None
    if artifact_path and sum(key.lower() == "rscd" for key, _value in pairs) > 1:
        return "network_policy_denied"
    sanitized: list[tuple[str, str]] = []
    for key, value in pairs:
        if key.lower() != "sig":
            if key.lower() == "rscd" and artifact_path:
                disposition = GITHUB_ACTIONS_BLOB_ARTIFACT_DISPOSITION_RE.fullmatch(value)
                if disposition is None:
                    return "network_policy_denied"
                filename = disposition.group("filename")
                if filename is not None:
                    denial = find_denial(value, allow_machine_tokens=True)
                    if denial is not None:
                        return denial.reason
                    # Check explicit secrets/PII before masking opaque filename
                    # tokens. Keep the length so the full URL still takes G1.
                    safe_name = "ios-lock".ljust(len(filename), "_")
                    value = value.replace(filename, safe_name, 1)
                # The disposition's one space splits the decoded URL into
                # tokens, making the remaining signed query look like an
                # overlong unbroken token to G3.
                value = value.replace("; filename=", ";_filename=", 1)
            sanitized.append((key, value))
            continue
        denial = find_denial(value, allow_machine_tokens=True)
        if denial is not None:
            return denial.reason
        if AZURE_SAS_SIGNATURE_RE.fullmatch(value) is None:
            return "network_policy_denied"
        sanitized.append((key, "signedurlvalue"))
    return request_param_denial(
        _neutralized_github_actions_blob_path(path),
        urlencode(sanitized),
    )


def gate_response(
    config: GitHubIntegration, method: str, host: str, path: str, body: bytes,
    origin_thread_id: str | None = None,
) -> tuple[bytes | None, str | None]:
    """Git push controls, applied after a push has passed the write guard.
    Returns ``(response, denial)``:

    - ``(None, None)`` — not a gated push, or a clean one: forward normally.
    - ``(bytes, code)`` — send ``bytes`` (a git ``report-status``) back to the
      agent instead of forwarding; the push is blocked or queued for approval.
    - ``(None, code)`` — fail closed with a plain proxy denial (the push could
      not be parsed or inspected).
    """
    if not config.block_direct_main_pushes and not config.require_dot_github_approval:
        return None, None
    # Trigger: a receive-pack POST to github.com. The write guard has already
    # run (the proxy calls this only after the deny decision passed), so the
    # target is a configured write repository by construction — no re-matching
    # here.
    parts = [part for part in normalized_path(path).split("/") if part]
    if host.lower() != "github.com" or method.upper() != "POST" or len(parts) != 3 or parts[2] != "git-receive-pack":
        return None, None
    if len(body) > MAX_GATED_PUSH_BYTES:
        return None, "request_body_too_large"
    if config.block_direct_main_pushes:
        try:
            commands, capabilities, _pack = push_gate.parse_receive_pack(body)
        except push_gate.GateError:
            return None, "github_main_push_guard_unavailable"
        if any(ref == "refs/heads/main" for _old, _new, ref in commands):
            refs = [ref for _old, _new, ref in commands]
            report = push_gate.build_report_status(
                refs,
                "direct pushes to main are blocked; push a branch and open a pull request",
                side_band=push_gate.side_band_requested(capabilities),
            )
            return push_gate.build_http_response(report), "github_main_push_denied"
    if not config.require_dot_github_approval:
        return None, None
    owner, repo = parts[0].lower(), parts[1].lower().removesuffix(".git")
    try:
        with push_gate.quarantine_lock():
            # inspect() runs index-pack, so the count must be checked first.
            # The independent 128 MiB gated-push cap bounds each of these ten pushes.
            if count_pending_pushes() >= push_gate.PENDING_PUSH_LIMIT:
                return None, "github_push_queue_full"
            result = push_gate.inspect(owner, repo, body, read_proxy_github_token(f"{owner}/{repo}"))
            if not result.touches_github:
                return None, None  # nothing under .github/ changed: forward the push
            push_id = push_gate.new_push_id()
            try:
                response = result.hold_for_approval(push_id)
                enqueue_pending_push(push_id, owner, repo, result.ref_updates, sorted(result.paths),
                                     origin_thread_id=origin_thread_id)
            except Exception:
                result.cleanup_pending(push_id)
                raise
    except push_gate.GateError:
        return None, "github_push_gate_unavailable"
    except Exception:  # noqa: BLE001 - count, lock, quarantine, and enqueue fail closed
        return None, "github_push_gate_unavailable"
    return response, "github_push_queued_for_approval"


def _github_repo_writable(write_repos: set[tuple[str, str]], owner: str, repo: str) -> bool:
    return (owner.lower(), repo.removesuffix(".git").lower()) in write_repos


def _github_repo_from_path(path: str) -> tuple[str, str] | None:
    parts = [part for part in path.split("/") if part]
    if len(parts) < 2:
        return None
    return parts[0].lower(), parts[1].lower().removesuffix(".git")


def _github_com_request_denied(
    write_repos: set[tuple[str, str]],
    method: str,
    path: str,
    query: str,
    body: bytes,
) -> str | None:
    repo = _github_repo_from_path(path)
    service = parse_qs(query).get("service", [""])[0]
    suffix = "/".join(part for part in path.split("/")[3:] if part) if repo is not None else ""
    # Git push: gated on a configured write repository, at both steps of the
    # smart-HTTP push (the ref-advertisement probe and the pack upload).
    if repo is not None and (
        (method == "GET" and suffix == "info/refs" and service == "git-receive-pack")
        or (method == "POST" and suffix == "git-receive-pack")
    ):
        return None if _github_repo_writable(write_repos, *repo) else "github_write_repo_required"
    # Git LFS negotiates through the batch endpoint; only download (clone/fetch)
    # passes, upload is denied (see helper).
    if method == "POST" and suffix == "info/lfs/objects/batch":
        return _github_lfs_batch_denied(body)
    # Everything else on github.com is a read — git fetch (upload-pack), web
    # pages, compare views, raw blobs — an allowed data-in path.
    if method in {"GET", "HEAD"}:
        return None
    if method == "POST" and suffix == "git-upload-pack":
        return None
    return "github_write_repo_required"


def _github_lfs_batch_denied(body: bytes) -> str | None:
    """Git LFS transfers negotiate through ``info/lfs/objects/batch`` on the
    repo path. ``download`` batches (clone/fetch) are a read and pass. ``upload``
    batches are denied at the batch step — the follow-up object PUTs would go to
    signed URLs whose opaque paths cannot be repo-checked, and GET/HEAD-only on
    those domains is a deliberate boundary — so a push with new LFS objects fails
    immediately with a crisp denial instead of mid-transfer. Anything unparseable
    fails closed. Other LFS endpoints (locks, verify) stay denied until a need is
    proven by a live denial."""
    try:
        payload = json.loads(body or b"")
    except (UnicodeDecodeError, json.JSONDecodeError):
        return "github_lfs_operation_unresolved"
    operation = payload.get("operation") if isinstance(payload, dict) else None
    if operation == "download":
        return None
    if operation == "upload":
        return "github_lfs_push_unsupported"
    return "github_lfs_operation_unresolved"


def _github_api_request_denied(
    write_repos: set[tuple[str, str]],
    method: str,
    path: str,
    *,
    host: str,
    require_approval: bool,
) -> str | None:
    # Every read is allowed; the token (if any) bounds what private data is
    # visible. GraphQL is the exception: a POST that can mutate and cannot be
    # checked with path rules (argument order, aliased variables, fragments,
    # and string escapes all evade anything short of a real parser), so it
    # fails closed. REST covers the same repo-scoped operations.
    if method in {"GET", "HEAD"}:
        return None
    if method == "POST" and path == "/graphql":
        return "github_graphql_denied"
    if method not in {"POST", "PUT", "PATCH", "DELETE"}:
        return "github_write_repo_required"
    parts = [part for part in path.split("/") if part]
    if len(parts) >= 3 and parts[0] == "repos":
        owner, repo = parts[1].lower(), parts[2].lower().removesuffix(".git")
        denial = _github_repo_admin_write_denied(parts, method, host=host)
        if denial is not None:
            return denial
        if not _github_repo_writable(write_repos, owner, repo):
            return "github_write_repo_required"
        if require_approval:
            dot_github_denial = _github_dot_github_rest_write_denied(parts)
            if dot_github_denial is not None:
                return dot_github_denial
        return None
    # A mutation that targets no repository at all — creating a repo or gist
    # (a fresh egress surface), starring, org-level changes — is never one of
    # the configured write repositories.
    return "github_write_repo_required"


def _github_dot_github_rest_write_denied(parts: list[str]) -> str | None:
    """REST writes that can create a .github-changing commit without entering
    git-receive-pack. Path-specific content writes are denied only when the path
    is under .github; lower-level object/ref and branch merge APIs are denied as
    opaque content-moving surfaces while approval mode is enabled. Pull-request
    merges remain ordinary repository-scoped writes, including when the PR
    changes .github content."""
    if len(parts) < 4:
        return None
    sub = parts[3]
    if sub == "contents" and len(parts) >= 5:
        content_path = "/".join(parts[4:])
        if content_path == ".github" or content_path.startswith(".github/"):
            return "github_dot_github_rest_write_denied"
    if sub == "git" and len(parts) >= 5 and parts[4] in {"commits", "refs", "trees"}:
        return "github_dot_github_rest_write_denied"
    if sub in {"merges", "merge-upstream"}:
        return "github_dot_github_rest_write_denied"
    return None


def _github_repo_admin_write_denied(parts: list[str], method: str, *, host: str) -> str | None:
    """Writes that reach past repository content are denied even for a
    configured write repository — reads of all of them stay plain repo reads.
    ``parts`` is the split api.github.com/uploads.github.com path with
    ``parts[:3] == ['repos', owner, repo]``. These mutations change who or what
    can reach the repository (access grants, deploy keys, webhooks), mint
    credentials, publish to the web, run code outside the proxy, weaken
    branch/tag protection (classic and rulesets), turn off security features,
    or forge/stop automation signals (commit statuses, check runs, deployments,
    run cancellation) that humans and external systems act on — not repository
    content."""
    if len(parts) == 3:
        # /repos/<owner>/<repo> itself: PATCH changes settings including
        # private -> public visibility, DELETE removes the repository. Agent
        # writes always target a sub-resource (>=4 segments).
        return "github_repo_admin_write_denied"
    sub = parts[3]
    if sub in {
        # Escape the repository entirely: fork into the caller's account,
        # template to a new repo, move ownership.
        "forks", "generate", "transfer",
        # Access grants, credentials, exfiltration/persistence, publish, and
        # compute or security administration. properties: custom property
        # values can steer which organization rulesets apply, so writing them
        # moves the repository out of a protective ruleset.
        "collaborators", "invitations", "keys", "hooks", "pages", "environments",
        "codespaces", "dependabot", "rulesets", "properties", "interaction-limits",
        "immutable-releases", "autolinks", "topics", "lfs",
        "vulnerability-alerts", "automated-security-fixes", "private-vulnerability-reporting",
        "code-scanning", "secret-scanning", "dependency-graph", "security-advisories",
        "bypass-requests",
        # Automation signals humans and external systems act on; dispatches
        # feeds agent-chosen payloads into workflows that run with secrets.
        "statuses", "check-runs", "check-suites", "deployments", "dispatches", "attestations",
    }:
        return "github_repo_admin_write_denied"
    if host == "api.github.com" and sub == "releases":
        # Creating a release can create a tag. Keep uploads.github.com
        # release-asset uploads as normal repo-scoped writes.
        return "github_repo_admin_write_denied"
    if sub == "branches" and "protection" in parts[4:]:
        return "github_repo_admin_write_denied"
    if sub == "tags" and "protection" in parts[4:]:
        return "github_repo_admin_write_denied"
    if sub == "pulls" and parts[-1] == "update-branch":
        # Merges the base branch into the PR's head branch — a write to the
        # head repository, which may be an unlisted fork.
        return "github_repo_admin_write_denied"
    if sub == "actions":
        tail = parts[4:]
        if tail[:1] and tail[0] in {"secrets", "variables", "runners", "permissions", "oidc", "cache", "caches"}:
            # oidc: PUT actions/oidc/customization/sub sets the repository's
            # OIDC subject-claim template, which changes the cloud trust and
            # identity claims future workflows present — security
            # administration, not repository content.
            return "github_repo_admin_write_denied"
        if (
            host == "api.github.com"
            and tail[:1] == ["workflows"]
            and len(tail) == 3
            and method == "POST"
            and tail[-1] == "dispatches"
        ):
            # The caller still applies the repository write allowlist after
            # this admin-route classifier. This exact route runs an existing
            # workflow; workflow enable/disable and run administration remain
            # denied.
            return None
        if tail[:1] == ["workflows"] and parts[-1] in {"enable", "disable", "dispatches"}:
            # Turning a workflow off (CI, security scans), using the wrong
            # method/shape for a dispatch, or otherwise administering it stays
            # denied. Re-running an existing run stays a plain write.
            return "github_repo_admin_write_denied"
        if tail[:1] == ["runs"] and (
            method == "DELETE"
            or parts[-1] in {"cancel", "force-cancel", "approve", "pending_deployments", "deployment_protection_rule"}
        ):
            # Deleting a run/its logs erases evidence; cancel/approve/gate are
            # automation control that exists so a human reviews first.
            return "github_repo_admin_write_denied"
        if tail[:1] == ["artifacts"]:
            return "github_repo_admin_write_denied"
    return None
