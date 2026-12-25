# Nova Scout

Automated BD pipeline for Nova Agent Kit — finds, enriches, scores, and drafts
outreach to small-to-medium CROs, delivering a ranked morning review queue.

This repo currently holds the Sprint 0 infrastructure scaffold: no ingestion,
enrichment, scoring, or drafting logic yet.

## Stack

- **n8n** — self-hosted workflow orchestration (Docker)
- **Postgres 16** — single container, two databases: `n8n` (n8n's own state)
  and `novascout` (application schema, built starting Sprint 1)
- **NocoDB** — review UI layer (Docker), default internal metadata store for now
- **imap-health** — small Python container that runs the IMAP pre-flight for
  the IMAP Health workflow (Workflow 6); no published port, see
  `n8n/sendtrack/README.md`
- **Grafana** — the read-only dashboard (dashboard v1), on `127.0.0.1` only,
  reading the `metrics` views as the role `nova_dashboard`; see
  `dashboard/README.md`
- **Ollama** — native Windows install, NOT containerized (needs direct GPU
  access). Runs and is managed separately from the Docker stack.

## Starting the stack

```powershell
docker compose up -d
```

Ollama must be running natively and separately before any workflow that
calls it — start it from the system tray as usual. It is not part of
`docker compose up -d`.

## URLs
http://127.0.0.1:3000

| Service  | URL                     |
|----------|-------------------------|
| n8n      | http://localhost:5678   |
| NocoDB   | http://localhost:8080   |
| Dashboard | http://127.0.0.1:3001 (login `admin`, password `NOVASCOUT_GRAFANA_ADMIN_PASSWORD` in `.env`) |
| Postgres | localhost:5432          |

n8n reaches Ollama at `http://host.docker.internal:11434` — Docker Desktop's
bridge to the host's real network interface.

## Environment

Copy `.env.example` to `.env` and fill in real values. **`.env` is never
committed** — it holds the Postgres credentials and the n8n encryption key.

claude --resume fe99025d-ea7d-4e3d-b31d-7bcbc3d2353c
powershell -ExecutionPolicy Bypass -File .\run-all.ps1 -SkipPreflight
-TaskTimeoutMinutes 60

claude --resume 24addfde-1f53-4f55-9e27-7b6dd265d78c

claude --resume b943fe7a-8ac5-4420-8bf9-98322a2f0b64

claude --dangerously-skip-permissions --resume 327fc112-890b-4cb1-aefb-9db4043f3660