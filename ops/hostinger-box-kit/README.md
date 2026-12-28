# Hostinger Box Kit (`KAT-783`)

One repeatable setup for giving each HLT agent (and two or three missions-only helpers) its own Hostinger KVM 2 computer from the single `services/agent` Hermes image.

## Security & runtime boundaries

- **Zero-Raw-Key:** Never store raw OpenAI, Anthropic, OpenRouter, or ElevenLabs keys on the VPS. Containers authenticate only with scoped Katailyst MCP tokens (`KATAILYST2_MCP_TOKEN`), the central HLT Plan Door token (`HLT_PLAN_DOOR_TOKEN`), and the shared `/hooks/agent` token (`OPENCLAW_HQ_HOOK_TOKEN`).
- **Dashboards behind Tailscale only:** `docker-compose.yml` binds agent ports strictly to `127.0.0.1`. `Caddyfile` exposes HTTPS publicly only for `/health`, `/readyz`, `/activationz`, `/hooks/agent*`, `/v1/models`, `/v1/chat/completions`, and `/v1/runs*` (required by Hermes 1.0.6+ async runs and `/v1/runs/door-check`) and returns `404` on everything else.
- **Browser & sub-worker cgroup headroom:** Containers default to `mem_limit: 3g`, `pids_limit: 4096`, and `shm_size: 1g` so Chromium CDP and Hermes tool workers do not crash under Linux's 64 MB `/dev/shm` or 256-PID cap.
- **Hermes pin:** Keep `HERMES_UPSTREAM_REF` at `v0.23.6+` / `v1.0.4+` (past CVE-2026-140425).
- **Slack cutover stays explicit:** Keep `MAIN_AGENT_SURFACE=missions` and `MAIN_ENABLE_GATEWAY=1` so the agent serves Katailyst `/hooks/agent` missions and passes `/readyz` without touching Slack until `KAT-787` moves Slack conversations over.

## Specialized Profiles

- **Application Delivery Specialist (`profiles/delivery-specialist/`):** Co-hosts Relay (`agent:delivery-specialist`) plus three bounded `missions` helpers (Pre-Mapper Scout, Stuck-Filing Investigator, Receipt Auditor) backed by `bundle:hr-ats-delivery-playbook` (`KAT-1015`).

## 5-minute setup from Alec's Mac

1. **Point DNS** for the box (for example `cleo-box.hltcorp.com` or `lila-box.hltcorp.com`) at the Hostinger VPS IPv4 address.
2. **Copy the kit and harden the box:**
   ```bash
   ssh root@<vps-ip> "mkdir -p /opt/hlt-box"
   scp -r ops/hostinger-box-kit/* root@<vps-ip>:/opt/hlt-box/
   ssh root@<vps-ip> "bash /opt/hlt-box/harden.sh"
   ```
3. **Write scoped tokens (never raw provider keys):**
   - Populate `/opt/hlt-box/.env` from `.env.example` (`chmod 600 /opt/hlt-box/.env`).
   - Populate `/etc/hlt/heartbeat.env` (`chmod 600`) with `HLT_SYSTEM_CODE=<katailyst-system-code>` and `KATAILYST_HEARTBEAT_TOKEN=<scoped systems.write token>`.
4. **Boot the main agent (plus optional helpers):**
   ```bash
   ssh root@<vps-ip> "cd /opt/hlt-box && docker compose up -d"
   # With helpers:
   ssh root@<vps-ip> "cd /opt/hlt-box && docker compose --profile helpers up -d"
   ```
5. **Verify HTTPS `/health`, `/v1/runs/door-check`, and `/fleet#hosts` (Gates 0–2):**
   ```bash
   # Gate 0: health returns HTTP 200 JSON
   curl -fsS "https://<BOX_DOMAIN>/health" | python3 -m json.tool
   # Gate 1: /v1/runs/door-check must reach Hermes (JSON 404 from aiohttp, NOT plain-text proxy 404)
   curl -sS -i -H "Authorization: Bearer <HERMES_API_KEY>" "https://<BOX_DOMAIN>/v1/runs/door-check"
   # Gate 2: host heartbeat updates /fleet#hosts
   ssh root@<vps-ip> "/usr/bin/python3 /opt/hlt-box/heartbeat.py"
   ```

## Live Traefik hosts (`victoria-ops`, `julius-scout`)

Production boxes using Hostinger's Traefik dynamic routers (`/docker/traefik/dynamic/victoria-api.yml` and `/docker/traefik/dynamic/agents-api.yml`) must include `PathPrefix(\`/<agent>-api/v1/runs\`)` alongside `/health`, `/v1/models`, and `/v1/chat/completions`; otherwise Katailyst's `/v1/runs/door-check` receives a plain-text Traefik `404 page not found` and `workOnMyServer` falls back to synchronous `/v1/chat/completions`.

If `provider: custom` targeting `https://hlt-agent-plans.onrender.com/plan/v1` receives an HTML `403 - Forbidden` from Render's Cloudflare WAF on large Hermes prompts/tool schemas, route the Plan Door behind a custom domain with a WAF skip rule on `/plan/v1/*` (or route through Katailyst's hosted model bridge).
