// Operator-facing catalog for network integrations that are built into the
// host rather than supplied by tool manifests. The compact integration card
// and the full Home detail page render this same content.

export const MANAGED_INTEGRATIONS = {
  openai: {
    label: "OpenAI",
    summary: "Connect your OpenAI subscription and let your agent use Codex for tasks and cached web search.",
    protections: [
      "Each Codex login adds that OpenAI account to the host's approved set. Authenticated traffic for any other account is denied until you explicitly connect it to a Codex runtime.",
      "Live browsing and remote tool servers are blocked. Codex can use only OpenAI's cached web search.",
    ],
    setupSteps: [
      { title: "Enable OpenAI", description: "On Home, open OpenAI under Agent runtimes and choose Enable." },
      { title: "Connect each Codex runtime", description: "Codex follows the OpenAI switch. For Codex 2 or Codex 3, choose Enable account on its row first. Start login separately for each enabled account, using the subscription you want and its displayed device code." },
      { title: "Verify the linked account", description: "Return to Kern and wait for the row to show connected with the expected email or account id. That identity is now the operator-approved account anchor." },
    ],
    dataSummary: {
      items: [
        {
          title: "What leaves this host",
          description: "Assume any host data available to Codex can go to OpenAI, including prompts, conversation history, workspace files and diffs, tool inputs, and tool results.",
          links: [],
        },
        {
          title: "Where it can go",
          points: [
            { label: "OpenAI", text: "Everything the agent sends goes to OpenAI's services under the linked account." },
            { label: "Service providers", text: "OpenAI shares selected content onward with its trusted service providers for safety and data annotation, so data can leave OpenAI itself." },
            { label: "Web search", text: "Cached web search keeps the search query and surrounding context within OpenAI; no external site is contacted for the request." },
          ],
          links: [],
        },
        {
          title: "What OpenAI can do with it",
          description: "This guide assumes a personal ChatGPT/Codex OAuth subscription. One account setting, Improve the model for everyone, controls training use.",
          points: [
            { label: "Before connecting", text: "Turn off Improve the model for everyone in ChatGPT Settings > Data Controls. While it is on, OpenAI may use new conversations and Codex content to improve its models; once off, OpenAI says new conversations are not used for model training. The setting changes training use, not retention." },
            { label: "Either way", text: "Limited reviewers may access content for abuse or security investigations, support, or legal matters." },
          ],
          links: [
            { url: "https://help.openai.com/en/articles/7730893-chatgpt-data-usage-for-model-training", label: "OpenAI Data Controls instructions" },
            { url: "https://help.openai.com/en/articles/7039943", label: "OpenAI consumer data usage FAQ" },
            { url: "https://openai.com/policies/privacy-policy/", label: "OpenAI Privacy Policy" },
          ],
        },
        {
          title: "How long OpenAI retains it",
          description: "Codex chats and their content remain saved until you delete them.",
          points: [
            { label: "After deletion", text: "OpenAI schedules permanent deletion within 30 days unless data was de-identified, disassociated from your account, or must be kept for security or legal reasons." },
          ],
          links: [
            { url: "https://help.openai.com/en/articles/20001333-how-to-archive-and-delete-codex-chats-in-the-chatgpt-app", label: "OpenAI Codex retention and deletion" },
          ],
        },
      ],
    },
    capabilities: [
      { name: "Codex model access", description: "Runs Codex, Codex 2, and Codex 3 tasks through the models and usage limits available to their linked OpenAI subscriptions." },
      { name: "Cached web search", description: "Lets Codex search OpenAI's existing index or cache. Kern denies request forms that would let OpenAI fetch live external pages for the request." },
    ],
    controls: [
      "The proxy fails closed when the account pin or request body cannot be checked.",
    ],
    networkScope: [
      ["api.openai.com", "POST; pinned-account and external-URL request guards"],
      ["auth.openai.com", "GET and POST for the operator login flow"],
      ["chatgpt.com", "GET and POST; pinned-account and external-URL request guards"],
    ],
  },
  claude: {
    label: "Claude",
    summary: "Connect your Anthropic subscription and let your agent use Claude Code for tasks. Web search is optional and off by default.",
    protections: [
      "The linked Anthropic account and OAuth token are pinned. Credentials for another account are denied until you explicitly disconnect and log in again.",
      "Web search is off by default. When you enable it, the query and surrounding context reach Anthropic's server-side search, which may use search partners and retrieve source pages outside Kern's boundary. Server-side web fetch, code execution, and remote tool servers stay blocked at the proxy regardless; the agent's own web fetch runs on this host and can reach only Kern's allowed domains.",
    ],
    setupSteps: [
      { title: "Enable Claude", description: "On Home, open Claude under Agent runtimes and choose Enable." },
      { title: "Start the Claude Code login", description: "In Account, choose Start Claude Code login. Follow the displayed Anthropic OAuth flow and paste the authorization result when prompted." },
      { title: "Verify the linked account", description: "Wait for the row to show connected with the expected Anthropic identity. Kern validates the token live before reporting the runtime active." },
    ],
    dataSummary: {
      items: [
        {
          title: "What leaves this host",
          description: "Assume any host data available to Claude Code can go to Anthropic, including prompts, conversation history, workspace files and diffs, tool inputs, and tool results.",
          links: [],
        },
        {
          title: "Where it can go",
          points: [
            { label: "Anthropic", text: "Everything the agent sends goes to Anthropic's services under the linked account, with service providers used to operate Claude." },
            { label: "Search partners (only if web search is enabled)", text: "With web search enabled, the query may go to Anthropic's search partners and Anthropic may retrieve source pages, outside Kern's network boundary. Anthropic does not name which third-party search providers it uses. With web search off (the default), nothing leaves for search." },
          ],
          links: [],
        },
        {
          title: "What Anthropic can do with it",
          description: "This guide assumes a personal Claude Free, Pro, or Max OAuth subscription used with Claude Code. One account setting, Help Improve Claude, controls training use.",
          points: [
            { label: "Before connecting", text: "Turn off Help Improve Claude in Claude Settings > Privacy. While it is on, Anthropic may use new personal chats and Claude Code sessions to improve Claude; once off, past and new chats or coding sessions are not used for future model training, though training already underway is unaffected." },
            { label: "Regardless", text: "Safety-flagged conversations may still be analyzed for policy enforcement and to improve Anthropic's safeguards." },
          ],
          links: [
            { url: "https://privacy.claude.com/en/articles/12109829-how-do-i-change-my-model-improvement-privacy-settings", label: "Anthropic model improvement setting instructions" },
            { url: "https://privacy.claude.com/en/articles/10023580-is-my-data-used-for-model-training", label: "Anthropic consumer training policy" },
          ],
        },
        {
          title: "How long Anthropic retains it",
          description: "Personal conversations remain until you delete them; Anthropic says deletion removes them from history immediately and from backend storage within 30 days.",
          points: [
            { label: "Covered Models", text: "Anthropic designates its most capable models, including Fable 5.2, as Covered Models with an extra safety measure: prompts and outputs are kept for 30 days on every plan, even with model improvement off. After 30 days they are deleted automatically unless a safety investigation or legal obligation requires longer." },
            { label: "Safety flags", text: "Anthropic may retain flagged inputs and outputs for up to 2 years and trust-and-safety classification scores for up to 7 years." },
            { label: "Feedback and de-identified data", text: "Feedback may be kept for 5 years; anonymized or de-identified data may be kept longer." },
          ],
          links: [
            { url: "https://privacy.anthropic.com/en/articles/10023548-how-long-do-you-store-my-data", label: "Anthropic consumer retention policy" },
            { url: "https://support.claude.com/en/articles/15425695-covered-models", label: "Anthropic Covered Models retention" },
          ],
        },
      ],
    },
    capabilities: [
      { name: "Claude Code model access", description: "Runs Claude Code tasks through the models and usage limits available to the linked Anthropic subscription." },
      {
        name: "Web search (optional, off by default)",
        description: "Off unless you enable it for the Claude integration. When on, Anthropic runs the search server-side: the query and surrounding context leave to Anthropic and its search partners — Anthropic does not name which third-party search providers it uses.",
        linkUrl: "https://support.claude.com/en/articles/10684626-enable-and-use-web-search",
        linkLabel: "Anthropic web search documentation",
      },
    ],
    controls: [
      "A token rotation is re-attested to Anthropic and must still match the operator-approved account.",
    ],
    networkScope: [
      ["api.anthropic.com", "GET and POST; pinned-account, OAuth-token, and server-side web-tool guards"],
      ["platform.claude.com", "GET and POST only for the Claude OAuth endpoints"],
    ],
  },
  xai: {
    label: "Grok",
    summary: "Run Grok Build chats and tasks, generate images, and save generated videos to your private S3 bucket.",
    protections: [
      "Each Grok login adds that xAI account to the host's approved set. Requests carrying any other account or an opaque API key are denied until you explicitly connect it to a Grok runtime.",
      "Video storage credentials stay encrypted in Kern and never enter Grok's config or process environment. xAI receives only a short-lived upload URL for one object.",
      "Images need no S3 configuration. Video generation is blocked until storage is configured, including when provider ZDR is off.",
      "Kern keeps local telemetry and trace upload disabled. It never changes your account's coding-data retention choice; keep Help improve Grok set to Opt out.",
    ],
    setupSteps: [
      { title: "Connect each Grok runtime", description: "Enable Grok on Home and open its integration. Grok follows this switch; to use Grok 2, choose Enable account on its row first. Start login for each enabled account with the subscription you want, then verify the expected account is shown." },
      { title: "Keep coding data opted out", description: "In Grok Build, use /privacy and select Opt out under Help improve Grok. Kern shows the account's reported coding-data choice. The local video-tool flag is separate and does not opt you into retention or training." },
      { title: "For videos, create a private S3 bucket", description: "In the AWS Console, open S3, choose Create bucket, use a general purpose bucket and a unique name containing lowercase letters, digits and hyphens, and note its region. Keep Block Public Access enabled and ACLs disabled. Use SSE-S3 encryption. Images work without this step. The supported setup is commercial AWS S3; custom endpoints and temporary session credentials are not supported.", linkUrl: "https://docs.aws.amazon.com/AmazonS3/latest/userguide/create-bucket-overview.html", linkLabel: "AWS bucket creation guide" },
      {
        title: "Create a dedicated IAM access key",
        description: "In IAM, create a policy using this JSON, replacing my-grok-videos with your bucket name. Attach it to a dedicated IAM user, then open that user's Security credentials and create an access key for an application running outside AWS. Save the access key ID and secret access key. No public bucket policy, ListBucket, CORS or second key pair is required for this setup.",
        code: `{
  "Version": "2012-10-17",
  "Statement": [{
    "Effect": "Allow",
    "Action": ["s3:PutObject", "s3:GetObject"],
    "Resource": "arn:aws:s3:::my-grok-videos/grok-videos/*"
  }]
}`,
        linkUrl: "https://docs.aws.amazon.com/IAM/latest/UserGuide/access-key-self-managed.html",
        linkLabel: "AWS access key guide",
      },
      { title: "Save video storage in Kern", description: "Open Home > Grok > Video storage. Enter the bucket name, its region, access key ID and secret, then choose Save video storage. Kern uses bucket.s3.region.amazonaws.com and grok-videos/ as the object prefix. Saving storage does not allow network access to the bucket; complete the next step before generating a video. Saving checks field formats; successful generation and download verify the actual AWS permissions. Do not add S3 keys to Grok config.toml or managed_config.toml." },
      {
        title: "Required: allow the bucket download domain",
        description: "Open Home > Custom Domain Access and choose Add domain rule. For Domain, enter your bucket's exact hostname: <bucket>.s3.<region>.amazonaws.com, without https:// or a path. Set HTTP methods to GET, Path guards to /grok-videos/.*, and leave WebSocket connections unchecked. For example, bucket my-grok-videos in us-east-1 uses my-grok-videos.s3.us-east-1.amazonaws.com. Add the rule before generating. No PUT rule, wildcard, DNS setup or public bucket access is needed: xAI uploads directly from its servers. If a rule already covers this host, review it through the normal custom-domain controls; Grok never overrides it.",
        code: "Domain: my-grok-videos.s3.us-east-1.amazonaws.com\nHTTP methods: GET\nPath guards: /grok-videos/.*\nAllow WebSocket connections: off",
      },
      { title: "Verify a video", description: "Start a Grok task and request one short video. Confirm the MP4 appears in Files and plays, and that an object appears under grok-videos/ in S3. If S3 has the video but downloading is blocked, check Network audit: host_not_allowed means the hostname has no active rule; network_policy_denied means its method or path is blocked. Check the exact bucket hostname, GET method and path guard instead of changing privacy. Your Grok entitlement or quota applies, and AWS storage/request charges apply. A usage field is not proof of subscription billing. Configure an S3 lifecycle rule if you want objects deleted automatically; Kern does not delete them." },
      { title: "Replace or remove storage", description: "To change storage, enter all four fields and save again. Removing storage blocks new video requests but does not disconnect Grok or affect images. When changing bucket or region, add the new bucket hostname under Custom Domain Access too. Removing storage does not remove any custom-domain rule; remove an obsolete rule there separately when it is no longer needed. Replacing keys or removing storage may interrupt active videos. Already issued URLs can remain usable until their 15-minute expiry unless the IAM key is revoked." },
    ],
    dataSummary: {
      items: [
        { title: "What leaves this host", description: "Assume any data available to Grok can be sent to xAI as prompts, conversation history, tool results or inline media references. Generated videos are uploaded by xAI directly into your configured S3 bucket. The agent downloads them using short-lived URLs.", links: [] },
        { title: "Storage and privacy", description: "Your IAM secret is encrypted in Kern's database and readable only by trusted host services. The account's Help improve Grok setting remains your choice; Kern does not change it. In the verified Grok Build 1.0.34 test, Opt out remained selected and the video API reported x-zero-data-retention: true. This header reports the provider's setting, not an independent retention audit. Bucket objects remain until you delete them or an AWS lifecycle rule expires them. Grok.com and X have separate consumer data controls; those are not the Build coding-data switch.", links: [{ url: "https://docs.x.ai/build/settings/zdr-video-storage", label: "xAI video output storage under ZDR" }, { url: "https://console.x.ai/", label: "xAI Console" }, { url: "https://grok.com/?_s=data", label: "Grok.com data controls" }, { url: "https://x.com/settings/grok_settings", label: "X Grok settings" }] },
      ],
    },
    capabilities: [
      { name: "Grok Build runtime", description: "Creates and resumes Grok Build sessions for Chat, Apps, and Schedules, streams messages and activity, accepts live steering, and exposes subscription usage when xAI reports it." },
      { name: "X search", description: "xAI executes keyword, semantic, user, and thread search against X data. These are shapes that stay on xAI/X infrastructure; this host does not contact x.com or a third-party search provider." },
      { name: "Images and videos", description: "Images pass through api.x.ai without S3 setup. Videos use the same pinned login; Kern supplies a signed S3 upload URL and replaces the completed result URL with a signed download URL. Inline image references and named voices are supported; external media URLs are blocked." },
      { name: "Web search (not available)", description: "Grok's server-side web search is not available on this host. Web search is blocked because Grok's cannot be narrowed to search without fetching arbitrary live URLs, without that request ever passing this host's network policy. Remote MCP, code execution, collections search and unknown hosted tools also remain blocked." },
    ],
    controls: [
      "The proxy fails closed when the account pin or media request cannot be checked.",
      "Video URLs are fixed to the configured bucket and random objects under grok-videos/. Caller-supplied video output destinations are replaced by Kern.",
      "S3 downloads use the separately configured custom-domain rule, not managed Grok ownership. The recommended GET and /grok-videos/.* rule limits methods and paths; it does not verify that a URL was issued by Kern. AWS validates the signed URL for the private object. Other S3 rules and integrations are unchanged.",
      "The launcher sets GROK_DISABLE_ZDR_INCOMPATIBLE_TOOLS=false so video requests reach Kern's storage enforcement. This does not change the xAI account privacy setting.",
      "A storage 403 means the AWS request failed. Check bucket region, IAM policy, bucket-policy explicit denies and key validity; do not turn off privacy. A failure to verify the completed upload URL fails closed.",
    ],
    networkScope: [
      ["auth.x.ai", "GET and POST for device login"],
      ["cli-chat-proxy.grok.com", "Pinned-account inference and read-only account/model/billing metadata"],
      ["api.x.ai", "POST /v1/images/generations, /v1/images/edits, and /v1/videos/generations; GET /v1/videos/<id>; pinned OAuth only"],
      ["<bucket>.s3.<region>.amazonaws.com", "Separate custom-domain rule required: GET, path guard /grok-videos/.*; AWS authenticates downloads"],
    ],
  },
  bedrock: {
    label: "Hermes (AWS Bedrock)",
    summary: "Connect your AWS account and let Hermes run tasks through Bedrock in your own account.",
    protections: [
      "Inference happens through AWS Bedrock in your own AWS account, which provides maximal data privacy from model providers: the model provider never receives your traffic, and AWS states Bedrock does not store prompts or completions after serving the response, does not share them with model providers, and does not use them to train models.",
      "The agent process never receives your AWS credential. Hermes signs with fixed dummy values that carry no AWS capability; this host's proxy re-signs allowed requests with your connected IAM key stored encrypted in the host database. Presigned query-string auth and temporary session credentials are denied.",
      "Only the configured region's Bedrock model APIs are reachable. The Bedrock control plane, other AWS services, and other regions stay blocked, so the key's blast radius on this host is inference only.",
    ],
    setupSteps: [
      {
        title: "Create a dedicated IAM user",
        description: "In AWS IAM, create one user for Kern's Hermes Bedrock connection. Attach this policy, then create a long-term access key. Temporary session credentials are not supported.",
        code: `{
  "Version": "2012-10-17",
  "Statement": [{
    "Effect": "Allow",
    "Action": [
      "bedrock:InvokeModel",
      "bedrock:InvokeModelWithResponseStream"
    ],
    "Resource": "*"
  }]
}`,
        linkUrl: "https://docs.aws.amazon.com/bedrock/latest/userguide/security_iam_id-based-policy-examples.html",
        linkLabel: "View AWS's Bedrock IAM policy examples",
      },
      {
        title: "Request model access in Bedrock",
        description: "In the Bedrock console, enable the models you plan to use. Kimi K3.1 and GLM 5.3 use US cross-region profiles; your IAM policy must permit their destination models. GLM 5.3 also requires AWS eligibility.",
        linkUrl: "https://docs.aws.amazon.com/bedrock/latest/userguide/model-access.html",
        linkLabel: "View AWS's model access guide",
      },
      {
        title: "GLM 5.3 account access",
        description: "GLM 5.3 is limited to eligible AWS accounts. If AWS returns 'not available for this account', contact AWS Sales to request access before selecting this model in Hermes.",
        linkUrl: "https://aws.amazon.com/contact-us/sales-support/",
        linkLabel: "Request GLM 5.3 access from AWS",
      },
      { title: "Connect AWS", description: "On Home, open Hermes (AWS Bedrock), paste the access key id and secret access key, choose the region matching your model access, and connect them together." },
      { title: "Enable Bedrock", description: "Choose Enable. Hermes becomes available." },
    ],
    dataSummary: {
      items: [
        {
          title: "What leaves this host",
          description: "Assume any host data available to the harness can go to your AWS account, including prompts, conversation history, workspace files and diffs, tool inputs, and tool results.",
          links: [],
        },
        {
          title: "Where it can go",
          points: [
            { label: "Your AWS account only", text: "Everything the agent sends goes to the Bedrock runtime endpoint in this integration's configured region of your own AWS account. Cross-region inference profiles (us. prefixed models) may route between US regions of AWS's own infrastructure." },
            { label: "Model providers", text: "Never. Bedrock serves the models from AWS-hosted copies; the model providers do not receive your prompts or outputs." },
          ],
          links: [],
        },
        {
          title: "What AWS can do with it",
          description: "AWS treats Bedrock inputs and outputs as your content.",
          points: [
            { label: "No training, no sharing", text: "AWS states it does not use Bedrock prompts or completions to train models and does not share them with model providers or other customers." },
            { label: "Optional features change this", text: "Model invocation logging and Guardrails are off unless you enable them in your account; enabling them stores or processes request data under your own AWS configuration." },
          ],
          links: [
            { url: "https://docs.aws.amazon.com/bedrock/latest/userguide/data-protection.html", label: "AWS Bedrock data protection" },
            { url: "https://aws.amazon.com/bedrock/faqs/", label: "AWS Bedrock FAQs" },
          ],
        },
        {
          title: "How long AWS retains it",
          description: "AWS states Bedrock does not store or log prompts and completions after processing the request; nothing is retained unless you enable invocation logging into your own account.",
          points: [],
          links: [
            { url: "https://docs.aws.amazon.com/bedrock/latest/userguide/data-protection.html", label: "AWS Bedrock data protection" },
          ],
        },
      ],
    },
    capabilities: [
      { name: "Hermes runtime", description: "Runs Hermes on DeepSeek, Qwen, Kimi, and GLM models through one guarded Bedrock connection." },
      { name: "Live usage estimate", description: "Provider details show a month-to-date estimate computed live by this host from the token usage AWS reports in each response and priced at the on-demand catalog rates. AWS bills authoritatively." },
    ],
    controls: [
      "Changing the access key requires the operator to paste and validate the replacement.",
      "One Bedrock Enable/Disable control governs Hermes and its credential, region, account, and network boundary.",
      "The host-side AWS check (STS identity attestation) runs from the host itself and is not reachable by the agent.",
    ],
    networkScope: [
      ["bedrock-runtime.<region>.amazonaws.com", "POST only, Bedrock model API paths only, re-signed by the proxy with this integration's connected access key; only its configured region"],
    ],
  },
  github: {
    label: "GitHub",
    summary: "Connect GitHub and let your agent read repositories and write only to the repositories you choose.",
    protections: [
      "GitHub credentials never reach the agent: the host injects the working token into requests at the proxy and strips any credential the agent sends, so the token is never returned to or read by the agent.",
      "Reads can reach any public repository and private repositories visible to the credential; writes work only for the repositories you configure.",
      "Repository administration, GraphQL, Git LFS uploads, and other write paths that could reach beyond the configured repositories stay denied.",
      "Direct Git pushes to main are blocked by default. Push a feature branch and merge it through a pull request, or explicitly disable the protection in Settings.",
      "Keep approval for `.github` pushes enabled. Workflow changes can make GitHub Actions run arbitrary code with network access and repository credentials.",
      "Search/read query values pass the host parameter guard: values shaped like a secret, credential, or sensitive identifier are denied before the request is sent. Request headers are not inspected; the agent's Authorization is replaced with the host-held token and User-Agent with a fixed host value.",
      "GitHub Actions Azure downloads are limited to GitHub's documented productionresultssa accounts numbered 0–19, 30–49, and 100–199; path and query values take the parameter guard.",
    ],
    setupSteps: [
      { title: "Choose a credential mode", description: "Use a fine-grained personal access token for the simplest personal setup. Use a GitHub App when you want repository installation scope and short-lived minted tokens." },
      { title: "Create a fine-grained token", description: "In GitHub Settings > Developer settings > Personal access tokens > Fine-grained tokens, choose Generate new token. Select the resource owner and only the repositories this host should reach. Grant Contents read/write for Git pushes, Metadata read, and only the additional repository permissions required by the REST actions you intend to use.", linkUrl: "https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens", linkLabel: "View GitHub's fine-grained token guide" },
      { title: "Or create and install a GitHub App", description: "In GitHub Settings > Developer settings > GitHub Apps, create an app with only the repository permissions your workflow needs. Install it on the selected repositories, note the App ID and installation ID, then generate and download a private key. Kern uses those values to mint short-lived installation tokens.", linkUrl: "https://docs.github.com/en/apps/creating-github-apps/registering-a-github-app/registering-a-github-app", linkLabel: "View GitHub's app registration guide" },
      { title: "Store the credential", description: "Enable GitHub, expand the row, select the credential type, enter its values, and choose Set credential. Stored secret values are never read back into the UI." },
      { title: "Add write repositories", description: "Under Write repositories, add each owner/repository that may receive a push or mutating REST API call. Repositories not listed remain read-only. To use a separate PAT or App, select the repository under Use credential for and save its credential. Clearing that override restores the default." },
      { title: "Keep direct main pushes blocked", description: "Kern enables Block direct pushes to main by default. Agents can still push feature branches and merge pull requests, but the proxy rejects a Git push transaction that updates refs/heads/main." },
      { title: "Keep .github push approval enabled", description: "Kern enables Require approval for .github pushes when GitHub is first turned on. Keep it enabled so workflow and other .github path changes are held for review. To automate that review, save the fixed GitHub push policy in Approvals > Auto-approval and enable OpenAI Host AI inference. GitHub Actions workflows can execute arbitrary code with network access and repository credentials." },
    ],
    capabilities: [
      { name: "Git and REST reads", description: "Clone, fetch, inspect releases and raw files, and use read-only GitHub REST endpoints wherever the credential has access." },
      { name: "Scoped Git and REST writes", description: "Push and call mutating repository REST endpoints only for configured write repositories." },
      { name: "Held push auto-approval", description: "Optionally review .github changes for malicious exploitation of pull-request workflows using the fixed policy in Auto-approval. Reviews run immediately, including during tool quiet hours; suspicious changes or review failures stay pending." },
    ],
    dataSummary: {
      items: [
        {
          title: "What leaves this host",
          description: "Any data on this host can be written to a repository on the write list, so assume GitHub can receive anything the agent can read here. Reads send repository paths, query parameters, and request headers; GitHub may log that metadata whether or not the requested repository exists. Read query values first pass the host parameter guard (see Technical notes), which denies secret- or credential-shaped values before the request is sent. Headers are forwarded as the client sent them, except the agent's Authorization, which is replaced with the host-held token, and User-Agent, which is replaced with a fixed host value.",
          links: [],
        },
        {
          title: "Where it can go",
          points: [
            { label: "Write repositories", text: "Apart from public repositories and GitHub Actions (below), data can go only to the repositories on your write list; in a private repository it is visible only to that repository's collaborators." },
            { label: "Public repositories", text: "Everything pushed to a public write repository is exposed to the entire internet." },
            { label: "GitHub Actions", text: "A push changing a .github path can start workflow runs, which execute code with network access and can send repository data anywhere. Kern holds .github pushes for your approval by default." },
          ],
          links: [],
        },
        {
          title: "What GitHub can do with it",
          description: "GitHub processes pushed content and account, repository, and usage data under its Privacy Statement; who else can see pushed data is set by the repository's visibility and organization settings.",
          links: [
            { label: "GitHub General Privacy Statement", url: "https://docs.github.com/en/site-policy/privacy-policies/github-general-privacy-statement" },
            { label: "GitHub App permissions", url: "https://docs.github.com/en/apps/creating-github-apps/registering-a-github-app/choosing-permissions-for-a-github-app" },
          ],
        },
        {
          title: "How long GitHub retains it",
          description: "Repository content remains until it is changed or deleted, and public content may be copied or forked by anyone while it is visible. GitHub keeps account data while the account is active and as needed for contracts, legal obligations, disputes, or enforcement.",
          links: [
            { label: "GitHub General Privacy Statement", url: "https://docs.github.com/en/site-policy/privacy-policies/github-general-privacy-statement" },
          ],
        },
      ],
    },
    controls: [
      "Parameter guard: agent-authored read query values are checked against deterministic rules for secrets, credentials, personal identifiers, and encoded payloads; a match denies the request before it is sent. Repository paths and revision identifiers are exempt. Request headers are not inspected: the agent's Authorization is replaced with the host-held token and User-Agent with a fixed host value, and the rest are forwarded as the client sent them.",
      "Azure Blob downloads: only GitHub's documented productionresultssa accounts numbered 0–19, 30–49, and 100–199 are eligible. The SAS signature is shape-validated and neutralized, then the path and other query values take the parameter guard.",
      "Disabling GitHub clears the write-repository list; the independently stored credential can remain staged or be cleared separately.",
    ],
    networkScope: [
      ["github.com", "GET, HEAD, and fetch for any visible repository; push only to write repositories; LFS uploads denied"],
      ["api.github.com", "GET and HEAD broadly; repository REST writes only for write repositories; GraphQL denied; administration denied"],
      ["uploads.github.com", "Release-asset uploads only for write repositories"],
      ["codeload.github.com", "GET and HEAD for any visible repository archive"],
      ["raw.githubusercontent.com", "GET and HEAD for any visible repository path"],
      ["objects.githubusercontent.com", "GET and HEAD for signed download URLs only"],
      ["github-cloud.githubusercontent.com", "GET and HEAD for signed download URLs only"],
      ["release-assets.githubusercontent.com", "GET and HEAD for signed release-asset URLs only"],
      ["results-receiver.actions.githubusercontent.com", "GET and HEAD for GitHub Actions result downloads; provider-signed URL only"],
      ["productionresultssa{0..19}.blob.core.windows.net", "GET and HEAD for GitHub Actions logs, summaries, artifacts, and caches; exactly one validated Azure SAS signature required"],
      ["productionresultssa{30..49}.blob.core.windows.net", "GET and HEAD for GitHub Actions logs, summaries, artifacts, and caches; exactly one validated Azure SAS signature required"],
      ["productionresultssa{100..199}.blob.core.windows.net", "GET and HEAD for GitHub Actions logs, summaries, artifacts, and caches; exactly one validated Azure SAS signature required"],
    ],
  },
  python_packages: {
    label: "Python packages",
    summary: "Lets your agent discover and install public Python packages from PyPI.",
    protections: [
      "Access is read-only and limited to the public PyPI index, package metadata, and distribution download paths.",
      "Package publishing and arbitrary requests to PyPI or the download host remain denied.",
      "Index and metadata reads on pypi.org pass the host parameter guard: anything shaped like a secret, credential, or sensitive identifier is denied before the request is sent. Credential headers are removed and User-Agent is replaced with a fixed host value; other headers are forwarded as sent, because PyPI reflects none of them back. The bulk download host files.pythonhosted.org is exempt — its distribution download URL paths are NOT scanned by the parameter guard.",
    ],
    setupSteps: [
      { title: "Enable Python packages", description: "On Home, open Python Packages under Integrations and choose Enable. pip and compatible package clients can then resolve and download public distributions." },
    ],
    capabilities: [
      { name: "Package discovery", description: "Reads the PyPI simple index and package JSON metadata." },
      { name: "Distribution downloads", description: "Downloads wheels and source archives from PyPI's package file host." },
    ],
    dataSummary: {
      items: [
        {
          title: "What leaves this host",
          description: "Package names and versions, the files requested, and the request headers your package client sends — these are forwarded as sent, so treat any header the client adds as visible to the registry. Two are changed: credential headers (Authorization, Cookie) are removed, and User-Agent is replaced with a fixed value identifying this host rather than your client. Standard web request metadata (source IP, request time) is visible as it is for any HTTPS request. Nothing else on this host is sent. PyPI reflects no header back, so the control that matters here is on the requested package name.",
          links: [],
        },
        {
          title: "Where it can go",
          points: [
            { label: "PyPI", text: "Requests go to PyPI, run by the Python Software Foundation with infrastructure providers including AWS and Fastly." },
            { label: "Public download dataset", text: "Each package download is recorded in a public statistics dataset: the package, file, client tool, and an approximate location derived from the source IP. Plain metadata lookups are not included." },
            { label: "Nonexistent packages", text: "A request for a package name that does not exist still reaches PyPI and its request logs like any other request, so requested-name text is itself data sent to PyPI. It does not enter the public dataset." },
          ],
          links: [
            { label: "PyPI public download dataset", url: "https://docs.pypi.org/api/bigquery/" },
          ],
        },
        {
          title: "What PyPI can do with it",
          description: "PyPI uses request logs to operate and secure the index; it does not sell them or use them for advertising. PyPI says its retained download logs contain no IP addresses.",
          links: [
            { label: "PyPI Privacy Notice", url: "https://policies.python.org/pypi.org/Privacy-Notice/" },
          ],
        },
        {
          title: "How long PyPI retains it",
          description: "PyPI does not publish a fixed retention period for ordinary request logs. Entries in the public download dataset remain available indefinitely, but they identify only the package and download context, not you.",
          links: [
            { label: "PyPI Privacy Notice", url: "https://policies.python.org/pypi.org/Privacy-Notice/" },
          ],
        },
      ],
    },
    controls: [
      "Parameter guard: requested package names and URL values are checked against deterministic rules for secrets, credentials, personal identifiers, and encoded payloads; a match denies the request before it is sent. Headers are not scanned; credential headers are removed and User-Agent is replaced with a fixed host value. Distribution download URL paths on files.pythonhosted.org are exempt and are not scanned.",
    ],
    networkScope: [
      ["pypi.org", "GET and HEAD only under /simple, /pypi/<package>/json and /pypi/<package>/<version>/json"],
      ["files.pythonhosted.org", "GET and HEAD only under /packages"],
    ],
  },
  npm_packages: {
    label: "NPM Packages",
    summary: "Lets your agent install public JavaScript packages, check npm security advisories, and download Node.js releases.",
    protections: [
      "Registry reads and Node.js downloads remain available. POST is allowed only at /-/npm/v1/security/advisories/bulk for a validated package/version map; publishing, login, and other POST routes remain denied.",
      "Audit requests accept bounded JSON, including npm gzip, with no extra query parameters or project metadata. Malformed payloads and other content encodings are denied.",
      "Requested package names and URL values pass the host parameter guard: anything shaped like a secret, credential, or sensitive identifier is denied before the request is sent. Credential headers are removed and User-Agent is replaced with a fixed host value; other headers are forwarded as sent, because the registry reflects none of them back. GET/HEAD tarball paths containing `/-/` remain exempt from path scanning. Audit POST bodies are validated separately and package names and versions are checked by the parameter guard.",
    ],
    setupSteps: [
      { title: "Enable NPM Packages", description: "On Home, open NPM Packages under Integrations and choose Enable. npm and compatible package clients can then resolve and download public packages and Node.js distributions, and run npm audit through the bulk advisory endpoint." },
    ],
    capabilities: [
      { name: "npm registry reads", description: "Reads public package metadata and tarballs through registry.npmjs.org." },
      { name: "npm security audit", description: "Looks up advisories for a bounded map of package names to installed versions. No publishing or other registry writes are allowed." },
      { name: "Node.js downloads", description: "Downloads published Node.js distributions from the official /dist path." },
    ],
    dataSummary: {
      items: [
        {
          title: "What leaves this host",
          description: "Package names and versions (including the dependency inventory sent by npm audit), the files requested, and the request headers your package client sends — these are forwarded as sent, so treat any header the client adds as visible to the registry. Two are changed: credential headers (Authorization, Cookie) are removed, and User-Agent is replaced with a fixed value identifying this host rather than your client. Standard web request metadata (source IP, request time) is visible as it is for any HTTPS request. Nothing else on this host is sent. The registry reflects no header back, so the control that matters here is on the requested package name.",
          links: [],
        },
        {
          title: "Where it can go",
          points: [
            { label: "npm registry", text: "Package requests go to npm's registry, operated by GitHub, which stores registry-use information in the United States." },
            { label: "nodejs.org", text: "Node.js downloads go to the OpenJS Foundation's website infrastructure." },
            { label: "Public counts", text: "Only aggregate per-package download counts are published; they contain nothing about you or this host." },
            { label: "Nonexistent packages", text: "A request for a package name that does not exist still reaches the registry and its request logs like any other request, so requested-name text is itself data sent to npm. Nothing about it is published." },
          ],
          links: [],
        },
        {
          title: "What npm and OpenJS can do with it",
          description: "npm uses registry request logs to operate and secure the registry. OpenJS processes nodejs.org download request metadata the same way under its website Privacy Policy.",
          links: [
            { label: "npm Privacy Policy", url: "https://docs.npmjs.com/policies/privacy/" },
            { label: "OpenJS Foundation Privacy Policy", url: "https://openjsf.org/privacy" },
          ],
        },
        {
          title: "How long npm and OpenJS retain it",
          description: "Neither policy states one fixed retention period for ordinary registry and download request logs. Aggregate download counts remain public, but they contain nothing about you or this host.",
          links: [
            { label: "npm public-registry terms", url: "https://docs.npmjs.com/policies/open-source-terms/" },
            { label: "OpenJS Foundation Privacy Policy", url: "https://openjsf.org/privacy" },
          ],
        },
      ],
    },
    controls: [
      "Parameter guard: requested package names and URL values are checked against deterministic rules for secrets, credentials, personal identifiers, and encoded payloads; a match denies the request before it is sent. Headers are not scanned; credential headers are removed and User-Agent is replaced with a fixed host value. GET/HEAD tarball URL paths containing /-/ are exempt from path scanning. The exact audit POST route separately validates its bounded package/version JSON and rejects other payload fields.",
    ],
    networkScope: [
      ["registry.npmjs.org", "GET and HEAD; POST only to /-/npm/v1/security/advisories/bulk with validated package/version JSON"],
      ["nodejs.org", "GET and HEAD only under /dist"],
    ],
  },
};

export const HOST_INFERENCE_INTEGRATIONS = {
  host_openai: {
    hostInference: true,
    provider: "openai",
    apiKeyLabel: "OpenAI API key",
    apiKeyPlaceholder: "sk-...",
    featureSettings: [],
    label: "OpenAI API",
    summary: "Name agent tasks, rank memories for recall, and review tool requests and held GitHub pushes.",
    protections: [
      "The key stays encrypted in host state and is used only by the dedicated kern-host-inference service. Agents and agent-facing tools cannot read it or call this provider.",
      "Kern uses GPT-6 Luna for task titles and memory ranking, and GPT-6.1 Sol for auto-approval policy reviews.",
    ],
    setupSteps: [
      { title: "Create an API key", description: "Create a project API key at platform.openai.com. This is separate from the ChatGPT account used by Codex." },
      { title: "Save the API key", description: "On Home, open OpenAI API under Host AI inference, enter the key, and choose Save API key. Saving the key does not enable the connection." },
      { title: "Enable when ready", description: "Choose Enable separately when you are ready to let supported Kern Host AI features use this connection." },
      { title: "Check Swarm", description: "New turns receive short task titles when this connection is enabled. Without it, Task stays unavailable." },
    ],
    capabilities: [
      { name: "Auto-approval", description: "Reviews pending tool requests against policies you save in Approvals. Clear matches are approved automatically; other requests stay pending with an explanation. Save the fixed GitHub push policy to review held .github/ pushes immediately, including during tool quiet hours." },
      { name: "Swarm task titles", description: "Names each new on-demand agent task and refreshes its title when ongoing work changes." },
      { name: "Memory ranking", description: "Runs Luna Decisions alongside Jev (if enabled) to select memories at turn start and during ongoing work. When both succeed, Kern combines each provider's top three memories. If only one succeeds, its top five are used; if neither succeeds, the local ranking supplies the top five. Provider rankings are recorded in recall diagnostics." },
    ],
    dataSummary: {
      items: [
        {
          title: "What leaves this host",
          description: "All data in Kern can leave this host for OpenAI when Host AI features use this connection. Task titles use bounded user and assistant messages, peer messages, scheduled requests and approval-outcome summaries. Memory ranking sends the same bounded task context and up to 20 candidate descriptions, without page contents or page IDs. Auto-approval sends your policy and the exact request, including action, account, summary and payload, through the shared credential redactor. GitHub push reviews send repository, refs, commits, diffs and complete before/after contents of changed .github/ files through the same redactor.",
          links: [
            { label: "OpenAI API data controls", url: "https://platform.openai.com/docs/guides/your-data" },
          ],
        },
        {
          title: "Where it can go",
          points: [
            { label: "Exact API destination", text: "api.openai.com, POST /v1/chat/completions and POST /v1/decisions." },
          ],
          links: [
            { label: "OpenAI project settings", url: "https://platform.openai.com/settings/organization/data-controls" },
          ],
        },
        {
          title: "OpenAI privacy settings still apply",
          description: "OpenAI says API data is not used to train its models unless your organization explicitly opts in. By default, abuse-monitoring logs may retain some customer content for up to 30 days. Eligible organizations can request Modified Abuse Monitoring or Zero Data Retention; Kern cannot enable those controls for you. Review the project and organization data-control settings for the API key you save. API keys and billing are separate from the ChatGPT subscription used by Codex.",
          links: [
            { label: "How OpenAI uses API data", url: "https://platform.openai.com/docs/guides/your-data" },
          ],
        },
      ],
    },
    controls: [
      "Each feature declares the exact JSON fields, value types, and limits it accepts. Kern checks OpenAI's response locally before using it. A timeout, provider error, oversized response, or invalid result is recorded in Host diagnostics, and the feature receives an error with no usable result.",
      "The provider is not part of the agent network policy and no agent-facing route exposes it.",
    ],
    networkScope: [
      ["api.openai.com", "POST /v1/chat/completions and POST /v1/decisions, from the host inference service"],
    ],
  },
  host_typesafe: {
    hostInference: true,
    provider: "typesafe",
    apiKeyLabel: "TypeSafe API key",
    apiKeyPlaceholder: "TypeSafe API key",
    featureSettings: [],
    label: "TypeSafe Jev",
    summary: "Connect TypeSafe Jev for Kern host features that need typed judgments.",
    protections: [
      "The key stays encrypted in host state and is used only by the dedicated kern-host-inference service. Agents cannot read it or call Jev directly, and calling host services never receive the key.",
      "Jev returns typed probabilities rather than generated prose; each feature owns the questions and bounded context it sends.",
    ],
    setupSteps: [
      { title: "Create an API key", description: "Create an API key with TypeSafe." },
      { title: "Save the API key", description: "On Home, open TypeSafe Jev under Host AI inference, enter the key, and choose Save API key. Saving the key does not enable the connection." },
      { title: "Enable when ready", description: "Choose Enable separately when you are ready to let supported Kern Host AI features use this connection." },
    ],
    capabilities: [
      { name: "Approval risk annotations", description: "Scores likely financial commitments, sensitive data, and summary mismatches on new tool approval requests. The operator still makes every decision." },
      { name: "Memory recall reranking", description: "Ranks candidate memory descriptions at turn start and during ongoing work when Jev is enabled, alongside Luna Decisions (if enabled). When both succeed, Kern combines each provider's top three memories. If only one succeeds, its top five are used; if neither succeeds, the local ranking supplies the top five. Provider rankings are recorded in recall diagnostics." },
    ],
    dataSummary: {
      items: [
        {
          title: "What leaves this host",
          description: "All data in Kern can leave this host for TypeSafe Jev when Host AI features use this connection.",
          links: [],
        },
        {
          title: "Memory recall reranking data",
          description: "When TypeSafe Jev is enabled, Kern sends a task query containing bounded user and assistant messages, peer messages, scheduled requests and approval-outcome summaries (up to 1,500 UTF-8 bytes total), plus up to 20 candidate descriptions with local ids. Page contents are not sent.",
          links: [],
        },
        {
          title: "Approval risk annotation data",
          description: "For a new tool approval, Kern sends the tool and action names, their description and data policy, the operator-visible summary, the complete proposed payload, and the connected account label. It sends no stored credentials, prior approvals, recipient history, conversation history, or App and schedule purposes.",
          links: [],
        },
        {
          title: "Where it can go",
          points: [
            { label: "Exact API destination", text: "api.typesafe.ai, POST /v1/systemone." },
          ],
          links: [],
        },
        {
          title: "TypeSafe handling",
          description: "TypeSafe says it does not train on request input. Standard retention is not defined, and Zero Data Retention is available only under enterprise terms. Review the terms applicable to your account before enabling a feature.",
          links: [],
        },
      ],
    },
    controls: [
      "Approval risk annotations are informational only. They never approve, deny, delay, or execute an action.",
      "Kern makes one best-effort Jev call when a tool approval is created. It does not retry. If the request is too large, unavailable, or invalid, the approval remains unannotated and the failure appears in Host diagnostics.",
      "Each call limits input size, response size, simultaneous work, and network inactivity time, and it is not retried. A timeout, provider error, oversized response, or invalid typed result is recorded in Host diagnostics, and the feature receives an error with no usable result.",
      "The provider is not part of the agent network policy and no agent-facing route exposes it.",
    ],
    networkScope: [
      ["api.typesafe.ai", "POST /v1/systemone only, from the host inference service"],
    ],
  },
};

export const CUSTOM_DOMAIN_GUIDE = {
  id: "custom_domain",
  label: "Custom Domain Access",
  summary: "Creates an explicit network rule for a domain that is not covered by a managed integration or bundled tool.",
  protections: [
    "Every request must match the configured domain, method, and any path guards. Anything outside the rule is denied and recorded in the network audit log.",
    "The optional request-content guard checks hostnames, paths, query strings, all header names and values, and plain-text, JSON, or form bodies for secrets, sensitive identifiers, encoded payloads, and oversized values, with no exceptions. It is off by default. Unsupported bodies and WebSockets are blocked while enabled; this does not prevent all data leakage.",
    "Managed-integration domains are reserved, so a custom rule cannot bypass their account, repository, or request-body protections.",
  ],
  setupSteps: [
    { title: "Identify the narrow boundary", description: "Decide the smallest exact domain, method set, and path surface the workflow needs. Prefer an exact API host over a wildcard." },
    { title: "Add the rule", description: "Expand Custom Domain Access, enter the domain, select HTTP method buttons, optionally enable Guard request content, and enter optional path regexes one per line, then choose Add domain rule." },
    { title: "Verify in the audit log", description: "Run the intended request and inspect Network audit log. A denial gives a dedicated reason; widen only the specific boundary the real request proves necessary." },
  ],
  capabilities: [
    { name: "Custom HTTPS access", description: "Allows agent traffic to operator-selected third-party API or download hosts within the rule." },
  ],
  dataSummary: {
    items: [
      {
        title: "What leaves this host",
        description: "The configured service receives the complete HTTPS request: hostname, path, query parameters, method, headers, cookies or authorization values, body, and source network metadata. Any host data the agent places in a request can go to that service. Kern enforces the domain, method and path rule; the optional parameter guard checks request content before forwarding. It may reject legitimate credentials or API payloads. Add a domain here only if you trust that destination with your data.",
        links: [],
      },
      {
        title: "Where it can go",
        description: "Directly to the configured domain, and from there wherever that service's own terms allow. Kern applies no redaction and holds no contract limiting onward sharing.",
        links: [],
      },
      {
        title: "What the third party can do with it",
        description: "Kern adds only the configured network boundary. It provides no provider contract, field redaction, OAuth isolation, or data-use promise; the service's own current terms control what it does with the data.",
        links: [],
      },
      {
        title: "How long the third party retains it",
        description: "Kern does not know the configured service's retention or deletion practices. Check that service's current policy before sending personal, confidential, regulated, or credential-bearing data.",
        links: [],
      },
    ],
  },
  controls: [
    "Guard request content applies the standard parameter guard without token, identifier, or longer-text exceptions. It may reject API keys, cookies, signed URLs, and other credentials. URLs, the combined header block, and request bodies each have a 1,024-byte limit. Supported bodies are uncompressed UTF-8 plain text, JSON, and URL-encoded forms; JSON keys and values and form fields are checked after decoding. Binary, multipart, unsupported or malformed bodies, and WebSockets are blocked while enabled. Trust the destination even with this heuristic enabled.",
    "Rules validate structurally and publish atomically; an invalid replacement leaves the active policy unchanged.",
  ],
  networkScope: [],
};

export function integrationInfo(name) {
  return MANAGED_INTEGRATIONS[name];
}
