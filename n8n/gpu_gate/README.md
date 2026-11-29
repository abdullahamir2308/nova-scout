# The GPU gate and the GPU nudge (W4)

`docs/CLOUD_PLAN.md` section 5. In cloud mode Enrichment and Scoring call Ollama on the operator's PC over WireGuard
(`http://10.77.0.2:11434`); the PC is off much of the time. These batches don't need to run at a fixed time, so they
wait for it -- cleanly.

## The gate (`gate.py`, `code_probe.js`)

`gate.splice(nodes, connections, before="Config", stage=..., pg_cred=...)` puts four nodes in front of a stage's
first node; every edge into it now goes into the gate:

```
Trigger -> GPU Gate Settings -> GPU Gate Probe -> GPU Available? --true--> Config -> (the batch, unchanged)
                                                               \--false-> GPU Offline: Batch Skipped (end)
```

- **Probe:** one `GET <ollama_base_url>/api/version` (loads no model), timeout `settings.gpu_probe_timeout_s`
  (default 3, from `tenants/schema.json`; a malformed value falls back to 3). No retry.
- **Skipped means skipped:** the queue is never read, so no lead changes status; the execution ends `success`;
  nothing waits or loops. The next 30-minute tick asks again.
- **Ollama URL** is the site config's `ollama_base_url` (`deploy/sites/<site>.json` through `tenants.tenant`):
  `pc` today's `http://host.docker.internal:11434`, `cloud` `http://10.77.0.2:11434`. `gate.ollama_endpoint()` gives
  the stage's own Ollama call the same base, so the probe always checks the server the batch will call.
- **Scoring changes behaviour slightly:** until now an Ollama outage only cost Scoring the rationale's prose
  (Attach Rationale's deterministic fallback). With the gate, a Scoring batch waits for the GPU like Enrichment.
- Used by `n8n/enrichment/build_workflow.py` and `n8n/scoring/build_workflow.py` (delimited `W4` hunks). W6's b2b
  builders call the same `splice` (docs/tenancy.md section 8b).

### The model-API fallback: wired, off

`settings.model_source` (`tenant.json` `model.source`, default `local`) is read by the gate. With `api`, the gate
does not probe the GPU and routes the batch to the API branch -- but **no workflow is built with that branch**
(`gate.MODEL_API_BUILT = False`; `splice(api_entry=...)` refuses while it is), so today `api` skips the batch with
the reason `settings.model_source = api, but this workflow was built without the model-API branch`. It never makes a
paid call, and it never silently falls back to the GPU either. The GPU nudge stays quiet under `api`.

What the branch would call (`gate.API_FALLBACK`): `POST https://api.anthropic.com/v1/messages`, headers
`x-api-key` (an n8n `anthropicApi` credential made from **`TENANT_<ID>_ANTHROPIC_API_KEY`** in the tenant's
`secrets.env`; `amitrix`: legacy `ANTHROPIC_API_KEY`) and `anthropic-version: 2023-06-01`; body `model` =
`tenant.json` `model.api_model` (default `claude-haiku-5-5`), `max_tokens` = the stage's `num_predict` (1024 /
400), the same `system` and prompt, and `output_config.format` = `{type: json_schema, schema: <the stage's Ollama
format schema>}`; an adapter would hand `content[0].text` on as `{response: ...}` so Normalise Extraction / Attach
Rationale stay unchanged. Turning it on means building that branch (and a credential), then
`MODEL_API_BUILT = True`. MasterRef section 3 says the high-volume nodes never go to a paid API; this switch is the
D8 exception, per tenant, off by default.

## The digest line

The Daily Digest (`n8n/sendtrack/code_digest.js`) prints, after the auto-approval line:

```
GPU: 212 leads waiting for the GPU (200 to enrich, 12 to score; oldest waiting since 2026-11-25 08:00 PKT).
```

Counted by `gate.BACKLOG_SQL`: leads `ingested` (Enrichment's queue) plus `enriched` with their enrichment row
(Scoring's); waiting since `created_at` for the first, `enriched_at` for the second. Base tables only, so the digest
needs no new migration.

## The nudge: workflow `gpunudge01` (`build_workflow.py`, `code_nudge.js`, migration 045)

Every 30 minutes: Load Backlog -> GPU Gate Probe -> Decide Nudge -> Nudge? -> **Claim Nudge** -> Claimed? -> Send
Nudge -> Record Nudge. One email, "Turn the PC on for a while", to `settings.operator_email`, when

- more than `settings.gpu_backlog_threshold` (default 200) leads wait, **or** the oldest has waited more than
  `settings.gpu_backlog_max_age_days` (default 3) days, and
- the GPU does not answer the probe (if it answers, the PC is on and draining the queue -- an email saying "turn it
  on" would be false), and `model_source` is not `api`, and
- `settings.site_state = 'active'` (fail closed: a missing row sends nothing; `gpunudge01` is in SENDING_SET).

**At most once a day, in SQL:** Claim Nudge is one `INSERT ... ON CONFLICT (nudge_day) DO NOTHING` into
`gpu_nudge_log` (primary key = the operator's day, Asia/Karachi like the digest), re-deriving every condition above
except the probe from the database; the email node runs only when that insert returned the row. Claim first, send
second: a failed send is recorded (`send_error`) and not retried that day. A trigger keeps the day immutable and the
outcome write-once. In PC mode the nudge has nothing to do (if the PC is off, so is n8n), so `amitrix` does not
publish it until its site is the cloud.

## Tests

| Command | What |
|---|---|
| `python n8n/gpu_gate/test_gate.py` | the shipped workflows' wiring, probe URL = call URL, cloud build, API switch off, T7 |
| `node n8n/gpu_gate/test_gate_probe.js` | the probe (up / refused / silent / not Ollama / bad timeouts / api), Decide Nudge, the digest line |
| `python n8n/gpu_gate/e2e/run_e2e.py` | **sandbox end to end** (Docker, ~5 min): project `w4t-e2e`, pinned postgres + n8n 2.44.6, a stub for Ollama and the lead sites, SMTP into `n8n/sendtrack/dryrun/smtp_sink.js`. Never touches the live stack; removes itself. |

`n8n/scoring/test_ollama_calls.py` finds Ollama callers by the substring `:11434` in a node's parameters. The probe
holds the port as a number in its baked config, so it is not counted -- correctly: it never calls `/api/generate`
and loads no model. The invariant that matters for it (same base URL as the call) is `test_gate.py`'s.
