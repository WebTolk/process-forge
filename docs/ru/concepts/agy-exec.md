# Antigravity Exec (`agy-exec`)

`agy-exec` — рантайм-драйвер ProcessForge для запуска исполнителей через **Google Antigravity CLI (`agy`)** с проверкой неизменяемых подготовленных входных данных (`prepared-input`).

## Модель запуска и параметры

Манифест `templates/runtime-drivers/agy-exec.yaml` вызывает обёртку `tools/agy_exec_worker.py`.

- **Выбор модели:** модель задаётся оркестратором через `agent_model`, флаг `--model` или `runtime.model` в плане (`PF_AGENT_MODEL`, локальное переопределение `PF_AGY_MODEL`). Если модель не задана, воркер завершается ошибкой до запуска `agy`.
- **Уровень мышления (`reasoning_effort`):** `PF_AGY_REASONING_EFFORT` маппится во флаг `agy --effort`: `minimal` → `none`, значения `low`, `medium`, `high`, `xhigh`, `max` передаются напрямую.
- **Песочница (`PF_AGY_SANDBOX`):** по умолчанию `read-only` передаёт `agy` флаг `--sandbox`. Для отключения песочницы используйте `off`, `none`, `danger-full-access` или `workspace-write`.
- **Транспорт через stdio:** промпт передаётся в UTF-8 как NDJSON-событие (`{"event":"user","message":{"content":...}}`) в режиме `--input-format stream-json --output-format stream-json --disable-slash-commands`, что исключает искажение кириллицы и переполнение длины командной строки на Windows.

## Опциональный fallback на Gemini REST API

При `PF_AGY_MODE=api` (либо при `PF_AGY_MODE=auto` и `PF_AGY_API_FALLBACK=1`, если бинарник `agy` недоступен) воркер обращается к эндпоинту Gemini `generateContent` по ключу `GEMINI_API_KEY` / `GOOGLE_API_KEY` через стандартную библиотеку Python `urllib.request`, учитывая системные переменные `HTTPS_PROXY` / `HTTP_PROXY`.

## Пример запуска

```bash
python .pf/runtime/bin/pf.py runtime-driver validate --project-root . --driver agy-exec
python .pf/runtime/bin/pf.py worker-run start --project-root . --task docs-worker --driver agy-exec --model gemini-4-neon-high --reasoning-effort high
```
