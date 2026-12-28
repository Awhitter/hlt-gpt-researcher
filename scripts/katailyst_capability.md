# Mastery Research (GPT Researcher) — tier-1 estate capability

Deep research engine + team brain for the HLT estate. Any estate agent or
teammate can run cited deep research through it instead of building their own
research loop.

## Surfaces

- Human research UI: https://katailyst.com/research (standalone Vercel UI retired 30 Nov 2026).
- HTTP API: https://hlt-research-api.onrender.com
  (`POST /report/` for deep reports, `POST /gather` for Katailyst typed
  findings, `GET /api/brain/*` for team-brain payloads; auth `X-API-Key`).
- MCP server: https://hlt-research-mcp.onrender.com/mcp
  (Bearer auth). Tools: `deep_research`, `quick_search`, `write_report`,
  `get_research_sources`, `get_research_context`; resource `research://{topic}`.
- Nonblocking automation HTTP on the MCP host: authenticated
  `POST /automation/research/jobs/v1/start` followed by pure status/result
  reads. Provider tools are `mastery_research_start` (idempotent effect),
  `mastery_research_status` (read), and `mastery_research_result` (read).
  Result includes a frozen registration contract, source snapshot, and a
  provider-neutral `knowledge.refine.preview` handoff with an
  `upstream_execution_receipt.v1`. The handoff is `ready` only when the complete
  accepted report fits the 128,000-codepoint and 128,000-UTF-8-byte inline
  limits; larger reports are `withheld` with a typed reason and durable locator.
  The older `POST /automation/research/v1` blocking call remains compatible.

## Scope presets (server-side, token-free for browsers)

`hlt_research_scope` booleans on `/report/`: `codebase` (GitNexus codegraph +
GitHub MCP over the 5 estate repos), `cms` (Katailyst2 registry), `qbank`
(partner API when configured, Katailyst path meanwhile), `metrics` (Metabase),
`firecrawl` (deep web + Apify MCP), `media` (Cloudinary read-only),
`audience` (nurse forums, verbatim quotes with receipts + voice-of-nurse
corpus), `recruiting` (nursingmastery.com content inventory + gap analysis).
Depth: `fast | balanced | deep`. Mode: `standard | top1` — top1 runs the
"study the best on earth, distill mechanisms, rhyme for nursing, verify
against audience truth" doctrine.

## Memory

Finished reports persist and are searchable (`/api/brain/library`); new runs
automatically consult the top related prior reports so research compounds.

## When to use

- Deep customer/competitive/audience research with citations.
- "Can our estate do X?" codebase questions for non-engineers.
- What nurses are saying and the nursingmastery.com page list, refreshed daily.

Owner repo: Awhitter/hlt-gpt-researcher-1 (fork of assafelovic/gpt-researcher,
checked weekly for upstream safety fixes).
