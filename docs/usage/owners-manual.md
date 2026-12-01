# GPT Researcher Owner's Manual

Last updated: 2026-08-30

> New here? Read [`START-HERE.md`](./START-HERE.md) first (one screen), then
> come back for agent recipes, Sidecar wiring, and smoke details.

This is the operator guide for HLT's hosted GPT Researcher setup
(**Mastery Research** / Mastery Brain). It explains what exists, who should
use each surface, how agents should call it, and where it fits with
Katailyst and Sidecar.

The main rule: keep this repo close to upstream. Put HLT-specific behavior in
deployment scripts, docs, registry records, client config, or isolated HLT
modules (`backend/server/hlt_*.py`). Do not turn the upstream GPT Researcher
app into a custom HLT product unless there is a clear reason that cannot live
outside the fork.

## Live Surfaces

| Surface | URL | Best for | Auth |
| --- | --- | --- | --- |
| Human Research | `https://katailyst.com/research` | Team research sessions (standalone Vercel UI retired 30 Nov 2026) | Katailyst sign-in |
| API | `https://hlt-research-api.onrender.com` | Scripts, Sidecar server routes, one-off REST clients | `X-API-Key: $API_AUTH_KEY` |
| MCP | `https://hlt-research-mcp.onrender.com/mcp` | Agents, Claude Code, Claude Desktop, Cursor, Katailyst-discovered tool use | `Authorization: Bearer $GPTR_MCP_TOKEN` |
| Automation jobs | `https://hlt-research-mcp.onrender.com/automation/research/jobs/v1/*` | Make.com, n8n, or any caller that should start now and poll later | `Authorization: Bearer $GPTR_MCP_TOKEN` |
| Katailyst2 Registry | `https://katailyst.com/mcp` | Discovery, routing, tool metadata, capability graph | Katailyst2 `kata_…` bearer token |

Health checks:

```bash
curl -fsS https://hlt-research-api.onrender.com/health
curl -fsS https://hlt-research-mcp.onrender.com/health
```

Connection details and raw curl examples live in
[`docs/usage/hosted-mcp.md`](./hosted-mcp.md).

Branding, Catalyst embedding options, and performance configuration guidance
live in [`docs/usage/branding-and-catalyst-options.md`](./branding-and-catalyst-options.md).

The browser UI is now branded as `Mastery Research`. Its launch screen includes
research-scope controls for Code files, CMS/Registry, Metrics, and High-quality
crawl. Those controls do not expose secrets to the browser; the backend expands
them into server-side MCP presets from the API service env. If a selected scope is not
configured, the run continues with a `hlt_scope_status` event that names the
active and degraded scopes.

## What Your Agents Can Do

Any agent with the MCP token can mount the hosted MCP endpoint and use GPT
Researcher from anywhere. In this repo, `.mcp.json` already defines the
`gpt-researcher` server:

```json
{
  "type": "http",
  "url": "https://hlt-research-mcp.onrender.com/mcp",
  "headers": {
    "Authorization": "Bearer ${GPTR_MCP_TOKEN}"
  }
}
```

That gives agents these tools:

| Tool | Use it when | Output |
| --- | --- | --- |
| `quick_search` | You need a fast cited lookup, topic scan, or "is this worth researching?" check | Search results or summary, `hlt_scope`, and `mode` (`web` or `scoped_research`) |
| `deep_research` | You need a serious context packet before writing, planning, or deciding — including anything about the HLT estate (its default `scope="auto"` pulls in estate repos, the Katailyst2 registry, metrics, media, and audience corpora when the query needs them; pin a scope list or pass `"none"` to override) | `research_id`, context, sources, source URLs, source count, `hlt_scope` summary |
| `write_report` | You already ran `deep_research` and want a polished report from that research state | Report text |
| `get_research_sources` | You want the source list for an existing `research_id` | Sources and URLs |
| `get_research_context` | You want the raw research context for an existing `research_id` | Context packet |
| `get_research_images` | You want source-attributed images or opted-in generated illustrations from an existing run | Image URLs, source pages, alt text |
| `research://{topic}` | You want MCP resource-style access to cached or newly generated context | Research context |

Both `quick_search` and `deep_research` default to `scope="auto"`: the server
infers whether the query needs estate context (repos, Katailyst2 registry,
metrics, media, audience/recruiting) and stays pure public web when it does
not. Pin a list such as `["codebase","cms"]` or pass `"none"` to override.
`quick_search` stays cheap for web questions (`mode: "web"`), but when auto
scope activates an MCP preset it escalates to a short scoped research pass
(`mode: "scoped_research"`) — a web-only answer about our own systems would be
wrong, so it pays for the tool calls. Expect seconds, not milliseconds, on
estate questions. Use `scope="none"` for web lookup without estate scope or
prior-report memory, and `summary=false` to skip the researcher summary model
call. Search-provider charges can still apply.

Depth controls breadth as well as effort: Fast, Balanced, and Deep use up to 5,
8, and 12 results per query. MCP callers may set `max_sources_per_query` from
3–20. Web quick search passes that limit to the retriever and caps results before
returning or summarizing them; it is not a spending cap. Source-page images are
collected automatically and retain their source
page; generated illustrations are opt-in with
`include_generated_images=true` and never synthesize a named real person's
likeness. Logos, icons, and SVG chrome are rejected; when the first scrape finds
only those, the researcher checks a small set of cited pages for a useful hero
image and returns none if it still cannot find one.

The MCP service keeps a bounded hot cache for live `GPTResearcher` objects and a
SQLite metadata store for completed research context, source metadata, status,
and report paths. Configure `RESEARCH_RUN_STORE_PATH` and `OUTPUTS_DIR` on the
Render disk at `/var/data` when restart recovery matters (`render.yaml`). The
Dockerfile creates `/var/data` owned by the non-root app user so the mounted
SQLite and output paths are writable.

## Content Machine And Admin Handoff

GPT Researcher should provide cited research context to the content machine; it
should not own article drafting, admin UI controls, forum posting, replies, or
infographic generation. Wire those capabilities through the calling HLT systems:

- Research: `tool:gpt-researcher.mcp`, using `quick_search` or
  `deep_research` before content generation.
- Articles: `playbook:make-article` or `playbook:create-article` in Katailyst,
  usually executed from Sidecar/admin with GPT Researcher context attached.
- Infographics and visuals: `skill:create-multimedia`,
  `skill:image-prompting`, and the Multimedia Mastery/Cloudinary lane.
- Social and community posts: `playbook:make-social`, with distribution gated
  by verified provider targets.
- Forums: forum-template must expose write endpoints for threads/comments
  before agents can post or reply. Until then, GPT Researcher can only supply
  research packets and suggested responses for review.

## When To Use Which Surface

Use the browser UI when:

- A human wants to watch a research run unfold.
- You want the existing GPT Researcher report workflow and downloads.
- You are debugging user-facing WebSocket progress behavior.

Use the REST API when:

- A server route, script, or automation needs a straightforward HTTP call.
- Make.com or n8n needs a nonblocking strict run without managing an MCP
  session: use `POST /automation/research/jobs/v1/start`, then the returned
  status/result paths. Use the older authenticated
  `POST /automation/research/v1` only for an existing blocking caller.
- You want `/api/quick_search` or `/report/` without MCP session handling.
- Sidecar wants to call GPT Researcher from its own backend and pass the result
  into a specialist as `research_context`.

Use MCP when:

- An agent is deciding which research tool to use.
- Claude Code, Claude Desktop, Cursor, or another MCP client should call tools
  directly.
- Katailyst should discover GPT Researcher as a registered capability.
- You want stateful `deep_research` -> `write_report` -> `get_sources` flow.

Use Katailyst when:

- You need capability discovery, playbook routing, graph context, prompts,
  rubrics, or HLT-specific orchestration.
- You want an agent to choose between GPT Researcher, Firecrawl, Tavily, Brave,
  Perplexity, internal KBs, or Sidecar specialists.

## Default Research Pattern

For most agent work, do this:

1. Ask Katailyst `discover` what capability should handle the task.
2. Use `quick_search` to scope the topic and avoid wasting deep-research cost.
3. Use `deep_research` only when the next step needs durable context, a source
   packet, or a report-grade synthesis.
4. Pull `get_research_context` and hand that into Sidecar, a writer, a rubric,
   or a decision memo.
5. Use `write_report` only after the research context is good enough.

In prompt form:

```text
Use Katailyst first to discover relevant HLT context. If web research is needed,
call gpt-researcher quick_search for a fast scan. Escalate to deep_research only
if the result will feed a content brief, decision memo, competitive analysis, or
source-backed article. Return sources separately from recommendations.
```

## Sidecar Use Cases

I inspected `/Users/alecwhitters/hlt/sidecar` and found GPT Researcher fits best
as a research-context provider before Sidecar specialists draft, grade, or
publish. The right integration is Sidecar/Katailyst calling GPT Researcher, then
passing the resulting context into the existing domain flows. Do not hardwire
Sidecar behavior into this GPT Researcher fork.

### Articles

Sidecar's article lane already starts with research, then topic selection,
outline, draft, media, grading, and publishing to MasteryPublishing. GPT
Researcher should be used for:

- Topic gap scans: "Which NCLEX/FNP topics have student demand but weak
  competitor coverage?"
- SERP and competitor briefs before article selection.
- Source packets for deep-dive articles, especially when the writer needs
  cited background.
- Freshness checks before updating old resources.

Recommended flow:

```text
Katailyst discover -> gpt-researcher quick_search -> gpt-researcher deep_research
-> Sidecar article specialist receives research_context -> draft -> rubric -> publish.
```

### Social

The social lane is explicitly research-heavy: audience voice, demand signals,
top performers, cross-industry patterns, existing articles, and QBank context.
GPT Researcher should be used for:

- Weekly topic sweeps across a product or exam.
- Cross-industry structural mining support before the social specialist adapts
  patterns to HLT channels.
- Evidence packets for "why this post now?" decisions.
- Follow-up context when a viral angle needs proof before drafting.

Use `quick_search` for broad scans and `deep_research` for campaign-level
research packets.

### Ads

The ads lane requires audience and competitor research before copy. GPT
Researcher should be used for:

- Competitor landing-page and offer-angle analysis.
- Market-positioning briefs before A/B copy generation.
- "What objections are competitors addressing?" research.
- Evidence for claims, proof points, and price/value framing.

Keep conversion metrics, spend, and account performance inside the ads/metrics
systems. GPT Researcher is for external market context, not internal truth.

### Email

The email lane researches audience voice, segment health, recent article
library, and past performance before recommending sends. GPT Researcher should
be used for:

- Weekly send theme discovery.
- External trend/news angle validation.
- Competitor newsletter scan.
- Segment-specific objection and motivation research.

Marketo is not a built-in live source today. That is current runtime status,
not a permanent policy: when a healthy connector is mounted, runs may use it.

### Education

The education lane builds study guides and teaching assets from bundles,
teaching principles, and topic research. GPT Researcher should be used for:

- Current standard/background scans before study-guide creation.
- Clinical topic context packets for writers.
- Blueprint-aligned topic expansion.
- Source lists for reviewer audit.

Guardrail: do not treat GPT Researcher as final clinical authority. It gathers
and synthesizes sources; HLT still needs clinical/editorial review before
publishing health education material.

### Metrics

The metrics lane focuses on internal performance, dashboards, and external
competitive intelligence. GPT Researcher should be used for:

- Explaining external context behind performance changes.
- Competitor movement or market change briefs.
- Weekly/monthly performance narrative enrichment.
- Cross-industry tactics to test after internal metrics show a bottleneck.

Internal analytics are the source of truth. GPT Researcher answers "what might
be happening outside our walls?"

### Recruiting

Recruiting specialists already accept `research_context` and require claims to
trace to either context or the curated recruiting corpus. GPT Researcher should
be used for:

- Compensation, benefits, and labor-market scans.
- Employer-value-proposition research.
- Regional nursing hiring trend briefs.
- Prep checklists that need current public context.

This is a strong deep-research use case because source traceability matters.

### Multimedia

Multimedia is not primarily a research lane, but it benefits from researched
creative briefs. GPT Researcher should be used for:

- Evidence-backed image/video brief context.
- Competitor visual-language scans.
- Topic background before creating educational visuals.
- Source context for infographics or explainers.

The handoff should be: research packet -> visual rationale -> Multimedia
Mastery generation, not GPT Researcher generating final media.

## Deep Dive Playbook

Use this when you want a serious research pass before a campaign, article
series, product decision, or content strategy.

1. Define the decision:

```text
What decision will this research change? Who is the audience? What output is
needed: source packet, article brief, campaign plan, decision memo, or report?
```

2. Run a fast scan:

```text
Call gpt-researcher quick_search with 2-3 versions of the query. Summarize the
terrain, obvious sources, and whether deep research is justified.
```

3. Run deep research:

```text
Call gpt-researcher deep_research with a narrow query. Ask for objective tone.
Keep the research_id.
```

4. Pull context and sources:

```text
Call get_research_context and get_research_sources. Separate findings,
confidence, source URLs, and gaps.
```

5. Synthesize for the destination:

```text
For articles: convert to a content brief.
For social: convert to topic angles and evidence.
For ads: convert to offer angles, objections, and proof points.
For email: convert to segment-specific send ideas.
For education: convert to learning objectives, must-cover concepts, and review
notes.
For metrics: convert to possible causes and recommended tests.
```

6. Hand off:

```text
Pass the research_context into Sidecar, Katailyst playbooks, specialist writers,
rubrics, or a human review queue.
```

## Operating Guardrails

- Start with `quick_search`; deep research costs more and takes longer. The
  exception is an estate question, where `quick_search` escalates to a scoped
  research pass — pass `scope="none"` if you specifically want a cheap web scan.
- REST `/api/quick_search` is deliberately web-only and does **not** run scope
  inference; it is the raw upstream lookup. Use `/report/` (WebSocket) or the
  MCP tools when a script needs estate-aware research.
- Completed `research_id` metadata is durable when `RESEARCH_RUN_STORE_PATH` and
  `OUTPUTS_DIR` point at persistent storage. In-flight runs interrupted by a
  restart are marked `failed` with `interrupted_by_restart`; they are not
  resumed automatically.
- The async automation operation is separately durable in the same SQLite
  store. `mastery_research_start` returns immediately after persisting its exact
  request identity. The shared pool runs up to 8 attempts and durably queues up
  to 256 by default; queued calls return 202, and a full queue returns the typed
  429 `automation_admission_saturated`. Exact replays bypass admission. While
  the service is active, its drainer promotes queued work in FIFO order and
  reclaims abandoned stale leases. The drainer starts during service boot, so a
  restart does not require another POST to recover a lone operation. The
  external research ID stays stable,
  but each lease has a distinct core run identity so stale work cannot replace
  the newer winner. `mastery_research_status` and
  `mastery_research_result` are pure reads and never reclaim, heartbeat,
  migrate, or create work.
- Automation attempts default to a two-hour overall deadline, with 90 minutes
  for deep research and 30 minutes for report generation. Tune the bounded
  `AUTOMATION_RESEARCH_MAX_*`, `AUTOMATION_RESEARCH_*_TIMEOUT_SECONDS`, and
  polling variables in the hosted MCP guide. A timeout is a typed terminal
  receipt, not an indefinitely running operation.
- When the source set is part of the acceptance contract, pass a strict typed
  source policy instead of describing an allowlist only in prose. Exact required
  URLs are fetched directly; the normalized source manifest and report-quality
  receipt are the acceptance signals. The report's own verdict is never one.
  Strict mode requires the Firecrawl package/key and a public Firecrawl server,
  and intentionally returns no page-scraped source images; opt-in generated
  illustrations remain available. A rejected revision never overwrites an
  already accepted report.
- Use REST for deterministic server calls, MCP for agents, and UI for humans.
- Code-only runs do not fall back to public web search. They discover real
  paths, read the returned source, and validate immutable file links; if that
  evidence is insufficient, report delivery stops with a plain-language notice.
- The research library preserves that source-validation receipt when the
  browser adds its richer progress history, so reopening a report does not
  silently downgrade or lose its verification state.
- Keep HLT/Katailyst composition in the caller or registry, not in the public
  GPT Researcher browser UI.
- Do not expose `API_AUTH_KEY`, `MCP_AUTH_TOKEN`, `GPTR_MCP_TOKEN`, or
  Katailyst tokens in browser source, public env, screenshots, docs, or logs.
- For medical, legal, financial, or compliance-sensitive outputs, use GPT
  Researcher as evidence gathering, then require domain review.
- Expect cold starts and long-running deep research. Agent callers should handle
  60-240 second waits for deep flows.

## Failure Modes

| Symptom | Likely cause | First check |
| --- | --- | --- |
| REST returns `401` | Missing or wrong `X-API-Key` | Confirm `API_AUTH_KEY` in the caller runtime |
| MCP returns `401` | Missing or wrong bearer token | Confirm `GPTR_MCP_TOKEN` in local agent env |
| MCP session errors | Missing MCP session id after initialize | Re-run initialize and reuse `mcp-session-id` |
| UI loads but research fails | API auth/WebSocket token path or backend runtime error | Run `scripts/smoke_websocket_ui.py` |
| Scope badge says `Needs config` | Missing server-side MCP/Firecrawl env | Check `/api/hlt/readiness` through the UI proxy |
| Scope selected but not used | Backend degraded the scope cleanly | Inspect `hlt_scope_status` in the WebSocket log |
| Deep research is slow | Expected for broad queries or cold start | Narrow the query; use quick search first |
| Weak sources | Query too broad or retriever underfilled | Add domains, narrow geography/date/persona, or retry |
| Report looks alive but logs error | Check the Render service logs and `outputs/*.json` handling | Run logging tests before redeploy |

## Smoke Commands

API:

```bash
curl -fsS https://hlt-research-api.onrender.com/health

curl -i -sS -X POST https://hlt-research-api.onrender.com/api/quick_search \
  -H "Content-Type: application/json" \
  -d '{"query":"NCLEX-RN pass rate 2026","summary":true}'

curl -sS -X POST https://hlt-research-api.onrender.com/api/quick_search \
  -H "X-API-Key: $API_AUTH_KEY" \
  -H "Content-Type: application/json" \
  -d '{"query":"NCLEX-RN pass rate 2026","summary":true}'
```

MCP:

```bash
curl -fsS https://hlt-research-mcp.onrender.com/health

curl -i -sS https://hlt-research-mcp.onrender.com/mcp
```

Restart persistence:

```bash
.venv/bin/python scripts/smoke_research_persistence.py
```

UI/WebSocket (local dev only — standalone Vercel UI retired 30 Nov 2026):

```bash
.venv/bin/python scripts/smoke_websocket_ui.py \
  --ui-url http://localhost:3000 \
  --api-url https://hlt-research-api.onrender.com \
  --scope codebase,metrics,firecrawl \
  --allow-degraded-scope
```

Auto scope (no `--scope` means auto; assert what should or should not fire):

```bash
# plain web question must stay web-only
.venv/bin/python scripts/smoke_websocket_ui.py --auto \
  --query 'NCLEX pass rates 2026 by state' --expect-empty-active

# estate question must pull the code scope in on its own
.venv/bin/python scripts/smoke_websocket_ui.py --auto \
  --query 'How does ScraperVault hand applications to nursing-mastery?' \
  --expect-active codebase
```

## Taking It To The Next Level

Do these in this order:

1. Add Sidecar prompt/tool-routing guidance so Sidecar calls
   `tool:gpt-researcher.mcp` through Katailyst when a workflow needs cited web
   research. This belongs in Sidecar/Katailyst, not this upstream fork.
2. Add saved research packets to Sidecar drafts or MasteryPublishing metadata:
   `research_context`, `source_urls`, `research_date`, `research_id`, and
   `confidence_notes`.
3. Add freshness gates before publishing: if a content item depends on
   fast-changing facts, require a recent `quick_search` or `deep_research`
   source packet.
4. Add weekly research sweeps as automations for articles, social, ads, and
   email. Start with topic discovery, not automatic publishing.
5. Add cost/latency tags in the caller runtime so GPT Researcher usage can be
   measured by lane and output type.
6. For production restart safety, keep the SQLite run store and generated
   outputs on the same durable Render disk.

The automation facade is deliberately research-only. A successful async result
contains a provider-neutral `knowledge.refine.preview` handoff with the report,
source links, `derived_synthesis` provenance, a frozen contract/source snapshot,
and an `upstream_execution_receipt.v1` for the Mastery Research attempt. The
handoff is `ready` when the complete report fits both 128,000 Unicode codepoints
and 128,000 UTF-8 bytes. A larger accepted report is `withheld` with a typed
reason and durable locator so a caller can fetch or chunk it explicitly.
Callers may pass a ready object to K2; this service does not execute the
handoff. Treat the report as input to a separately governed content or delivery
step—the facade itself never publishes, sends messages, writes Airtable, or
delivers elsewhere.

The strategic target is simple: Katailyst decides what capability should run,
GPT Researcher performs external research when it is the right capability,
Sidecar turns the research into content/workflow outputs, and this upstream fork
stays small enough to keep syncing with the community project.
