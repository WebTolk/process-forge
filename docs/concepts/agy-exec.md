# Antigravity Exec (`agy-exec`)

`agy-exec` is a ProcessForge runtime driver for running bounded worker assignments through the **Google Antigravity CLI (`agy`)** using verified `prepared-input` capsules.

## Launch Model & Inputs

The manifest `templates/runtime-drivers/agy-exec.yaml` executes `tools/agy_exec_worker.py`.

- **Model selection:** Orchestrator-controlled via `agent_model`, `--model`, or plan `runtime.model` (`PF_AGENT_MODEL`, with `PF_AGY_MODEL` as a local override). If no model is configured, the worker exits with an error before launching `agy`.
- **Reasoning effort:** ProcessForge passes `agent_reasoning_effort` through `PF_AGY_REASONING_EFFORT`. The wrapper maps `minimal` to `--effort none` and forwards `low`, `medium`, `high`, `xhigh`, and `max` to `agy --effort`.
- **Sandbox:** `PF_AGY_SANDBOX` defaults to `read-only` and passes `--sandbox` to `agy`. Set `off`, `none`, `danger-full-access`, or `workspace-write` to disable `--sandbox`.
- **Stdio transport:** Prompts are transmitted as UTF-8 NDJSON (`{"event":"user","message":{"content":...}}`) over `--input-format stream-json --output-format stream-json` with `--disable-slash-commands`. This avoids Windows console code-page corruption and command-line length limits.

## Optional Gemini REST API Fallback

When `PF_AGY_MODE=api` (or `PF_AGY_MODE=auto` with `PF_AGY_API_FALLBACK=1` when `agy` is unavailable), the worker invokes the Gemini `generateContent` endpoint using `GEMINI_API_KEY` or `GOOGLE_API_KEY` via Python's standard `urllib.request`, honoring `HTTPS_PROXY` / `HTTP_PROXY` environment variables when configured.

## Example

```bash
python .pf/runtime/bin/pf.py runtime-driver validate --project-root . --driver agy-exec
python .pf/runtime/bin/pf.py worker-run start --project-root . --task docs-worker --driver agy-exec --model gemini-4-neon-high --reasoning-effort high
```
