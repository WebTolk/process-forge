# Учёт usage

PF хранит счётчики токенов и наблюдаемые интервалы исполнения в одной локальной
базе workplace: `runtime/pf-runtime-host/registry.sqlite3`. Рабочее окружение находится
через существующую локальную ссылку проекта на его manifest. Подстановка checkout,
каталога установки или cache не применяется. Нужен явный `project.id` из PF
manifest. Общий `AccountingService` обслуживает все проекты и будущие клиенты;
устойчивый origin и явные project mappings сохраняются рядом с базой. Имя папки
не заменяет id. Явный импорт сохраняет исходные origin/source identity.

```sh
python bin/pf.py usage summary --project-root <project> --json
python bin/pf.py usage projects --project-root <project> --scope workplace --json
python bin/pf.py usage project --project-root <project> --json
python bin/pf.py usage task --project-root <project> --task <assignment> --json
python bin/pf.py usage run --project-root <project> --run <run> --json
python bin/pf.py usage attempt --project-root <project> --run <run> --task <assignment> --attempt 1 --json
python bin/pf.py usage details --project-root <project> --kind activity --json
```

Все команды возвращают JSON. По умолчанию разрешён только выбранный проект.
Локальный оператор может явно выбрать `--scope workplace`; управляемые workers
не могут так расширять scope. Будущие транспорты обязаны передавать собственный
разрешённый набор project ids в сервис; параметр CLI не заменяет аутентификацию.
Доступны `--project-id`, `--session-id`, `--task`, `--run`, `--attempt`, `--source-id`, `--model`,
`--start`, `--end`, `--limit`, `--offset`. Окно UTC полуоткрытое `[start,end)`;
limit 1–500, offset 0–1000000. Pagination не ограничивает totals сводки.

Чтение использует read-only snapshot Core, не создаёт базу или origin. Если базы
нет, ответ содержит `status: unavailable`, `totals: null` и причину в coverage.
Неизвестный счётчик остаётся null, измеренный ноль — нулём. Cache входит во
входные токены, не прибавляется повторно. Неподтверждённый reasoning неизвестен.
Публичные DTO не содержат приватные пути receipts и provenance hashes. Полнота
и свежесть относятся только к объявленным/наблюдаемым источникам; вся активность
устройства не объявляется известной.

## Codex managed capture

Драйвер включает `codex exec --json`, сохраняя отдельный финальный отчёт `-o`,
heartbeat и exit code процесса. В native каталоге запуска каждая попытка получает
`usage-attempt-N` с `codex.jsonl`, `binding.json`, `timing.json` и результатом либо
ошибкой collection. Старые каталоги не перезаписываются. JSON stdout идёт сразу
на диск. Сбор выполняется и после ненулевого exit. Ошибка учёта не меняет exit
worker: receipts и ограниченная безопасная диагностика остаются для replay.

Из `turn.completed.usage` читаются `input_tokens`, `output_tokens`,
`cached_input_tokens`, `cache_write_input_tokens`, `reasoning_output_tokens`.
Кэш и reasoning являются подкатегориями, а не добавочными токенами.
Физические occurrences выделенного потока имеют разные
ordered ids даже при одинаковом payload. Без native timestamp используется
неизменяемое время наблюдения источника с partial quality; это не доказанная
граница конкретного запроса.

Измеряется один monotonic interval попытки; UTC start/finish остаются в raw
timing. Нормализованный интервал сохраняет оба наблюдаемых UTC-конца и независимую
монотонную длительность; качество часов и расхождение доступны в ответе. Для
расходящихся часов календарная доля длительности неизвестна, занятое время проекта
считается только по наблюдаемым прямым UTC-интервалам. При
обрыве может остаться открытая timing receipt; хвост не продолжается до времени
запроса. Ledger presence и дочерние интервалы не прибавляются к этой попытке.

## Явный импорт и replay

`collect`, `import`, `replay` выполняют одну ограниченную операцию:

```sh
python bin/pf.py usage import --project-root <project> --file <receipt.jsonl> --binding <binding.json> --json
python bin/pf.py usage replay --project-root <project> --file <codex.jsonl> --binding <binding.json> --timing <timing.json> --json
```

Импортёр должен иметь права на конкретные файлы и заранее доказать привязку.
Manifest — явное утверждение оператора/драйвера, не автоматически полученное
доказательство из произвольного payload. Истории сессий не обнаруживаются и не
сканируются. Файл ограничен 64 MiB, строка 1 MiB, metadata 64 KiB. Для более крупных
источников нужен профиль с поддержкой независимых проверенных сегментов.
Пакет максимум из 100 строк и его cursor фиксируются одной транзакцией. Cursor
закрепляет принятый префикс и binding. Replay не удваивает факты; изменённый или
усечённый префикс отклоняется. Torn/malformed tail явно возвращает ошибку,
сохраняя валидный префикс; после дописывания хвоста сбор продолжается. Нельзя
переиспользовать source id для другого/переписанного потока или менять
`observed_at` при replay. Семантические revisions выполняются через Core ingest,
не изменением импортированного потока.

Синтетический пример binding; каждую identity необходимо заменить проверенной:

```json
{
  "schema_version": 1,
  "primary_records": true,
  "origin_id": "explicit-stable-origin",
  "source_id": "explicit-stable-primary-stream",
  "profile": "kimi-code-2.3.0-v1",
  "observed_at": "2026-10-22T12:00:00Z",
  "attribution": {
    "project_id": "example",
    "agent_instance_id": "agent-1",
    "session_id": "session-1",
    "provider": "kimi",
    "model": "qualified-model"
  }
}
```

Work binding необязателен. Если он доказан, одновременно передаются `run_id`,
`assignment_id`, положительный `attempt`. Project/session usage без такой связи
остаётся непривязанным к задаче. Неизвестную модель можно не указывать.

## Основная сессия Codex

Локальный оператор может учесть работу основной сессии без запуска исполнителей.
Сначала проверьте право читать конкретный журнал Codex, его связь с проектом и
источником. PF не ищет историю в домашних каталогах. Поля взяты из
[протокола Codex](https://github.com/openai/codex/blob/5724afb4a6b58ac06794e1cbae1ab4c633555245/codex-rs/protocol/src/protocol.rs).
Сохраните проверенную привязку в `main.json`. В примере проект PF имеет
идентификатор `example`, сессия — `main`.

```json
{
  "schema_version": 1,
  "primary_records": true,
  "profile": "codex-interactive-v1",
  "origin_id": "workplace-a",
  "source_id": "codex-interactive:main",
  "observed_at": "2026-12-01T00:00:00Z",
  "attribution": {
    "project_id": "example",
    "agent_instance_id": "main",
    "session_id": "main",
    "provider": "codex"
  }
}
```

Минимальный пример `main.jsonl` содержит поля, которые нужны PF для одного
хода длительностью десять секунд. Завершите каждую строку переводом строки.
Ожидаемый расход составляет 12 токенов. Четыре из них получены из кэша.

```jsonl
{"type":"session_meta","payload":{"id":"main","session_id":"main","source":"cli"}}
{"type":"event_msg","payload":{"type":"task_started","turn_id":"one","started_at":1796083200}}
{"type":"token_usage_record","payload":{"thread_id":"main","session_id":"main","turn_id":"one","response_id":"r1","usage":{"input_tokens":10,"cached_input_tokens":4,"output_tokens":2}}}
{"type":"event_msg","payload":{"type":"task_complete","turn_id":"one","completed_at":1796083210,"duration_ms":10000}}
```

```sh
python bin/pf.py usage collect --project-root . --file main.jsonl --binding main.json --json
python bin/pf.py usage project --project-root . --json
python bin/pf.py usage summary --project-root . --session-id main --json
python bin/pf.py usage details --project-root . --session-id main --kind activity --json
python bin/pf.py usage replay --project-root . --file main.jsonl --binding main.json --json
```

- Добавьте к префиксу `codex-interactive:` точный идентификатор корневого
  потока. Значение `session_meta.id` и переданный `session_id` должны совпадать.
  Подходят первичные источники `cli` и `vscode`. Исключены ответвления,
  присоединённые и дочерние потоки, назначения Work и отдельный `--timing`.
  Управляемый процесс не может импортировать интерактивную сессию.
- При возобновлении сохраните исходную привязку и дописывайте тот же журнал.
  Повторная привязка потока к другому источнику или проекту отклоняется.
  При повторном чтении PF сверяет принятую часть файла и восстанавливает
  незавершённый ход. Ограничения на размер файла и строки действуют для всего
  потока. Деление одной основной сессии на разные `source_id` не поддерживается.
- Вклад появляется при завершении или прерывании хода с известным `turn_id`.
  Поддерживаются `task_started`, `task_complete`, `turn_started`,
  `turn_complete` и `turn_aborted`. PF учитывает `usage` уникальных
  `response_id` и сверяет итог хода. Для прежнего `token_count` нужна
  подтверждённая разность накопленных показаний или совпадение первого итога
  с последним расходом. При сбросе, отсутствии ответа или времени проверяйте
  `collection.gaps` и `coverage`. Неизвестные значения остаются `null`.
  Денежная оценка не рассчитывается.
- `execution_seconds` суммирует работу по участникам. `occupied_seconds`
  объединяет интервалы UTC. Два хода по 10 и 8 секунд с паузой и попытка
  исполнителя в 12 секунд с перекрытием на 5 секунд дают 30 и 25 секунд.
  Длительность в миллисекундах может отличаться от разности отметок UTC
  с точностью до секунды. В отчёте сохраняются оба измерения и качество часов.

## Хронология проекта

Команду `usage timeline` запускает локальный оператор с правами на каждый
выбранный источник. Привязка, номер сессии и доступ к сводке сами по себе
права чтения не дают. Подготовьте локальный `sources.json`. Относительные
пути отсчитываются от его каталога. `read_file` подтверждает право прочитать
весь JSONL. В результат попадают события из принятой при импорте части.
Первая команда ниже выдаёт метаданные. Последняя вернёт пустую страницу,
пока в списке нет источника выбранной попытки.

```json
{
  "schema_version": 1,
  "project_id": "example",
  "sources": [
    {
      "session_id": "main", "file": "main.jsonl", "binding": "main.json",
      "read_file": true, "messages": true, "tools": true
    }
  ]
}
```

```sh
python bin/pf.py usage timeline --project-root . --sources sources.json --limit 25 --json
python bin/pf.py usage timeline --project-root . --sources sources.json --session-id main --include-content --json
python bin/pf.py usage timeline --project-root . --sources sources.json --run run --task task --attempt 1 --json
```

При наличии прав добавьте нужные элементы этого массива в `sources`.
Укажите полные идентификаторы из привязки и переписки.

```json
[
  {"session_id": "main", "transcript": true, "events": true},
  {"session_id": "pf-worker-codex-7777777777777777777777777777777777777777777777777777777777777777", "binding": "exec.json", "file": "exec.jsonl", "read_file": true},
  {"session_id": "pf-worker:run:task:attempt:1", "binding": "exec.json", "transcript": true, "events": true}
]
```

Для переписки и событий основной сессии нужна запись присутствия Codex,
подтверждающая проект и сессию. Переписка читается из истории SQL.
События доступны при включённом журнале проекта. Для исполнителя нужны
импортированный поток `codex-exec-v1` и подтверждённый интервал попытки.
В базе учёта к `source_id` добавляется префикс `pf-worker-`. В переписке
идентификатор содержит запуск, назначение и попытку. Каждому источнику нужна
своя запись. Фильтр `--task` выбирает обе части, `--session-id` — одну сессию.

PF связывает сообщения по сессии и идентификатору сообщения, вызовы и
результаты — по сессии, ходу и идентификатору вызова. При разных идентификаторах
PF выбирает источник с большим числом отдельных сообщений за ход или
подтверждённую попытку. При равенстве предпочтение получает переписка, затем
записи поставщика и события проекта. Если хук Codex пропустил номер хода,
Host сохраняет в переписке идентификатор приёма события. При чтении одной
переписки хронология показывает `turn_id: null` и `turn_unknown`.
В общей выборке PF сравнивает сообщения одной роли в пределах сессии.
Сообщение без номера хода остаётся, если для каждого сообщения с известным
ходом есть источник, в котором эти две записи различимы. В остальных случаях
PF показывает известные ходы и отмечает пробел `uncorrelated_message_views`.
Чтобы проверить несвязанные записи, выберите только переписку.
По исходному номеру сессии можно запросить её отдельно.
Если время события исполнителя неизвестно,
`time` остаётся `null`. Границы попытки видны в `attempt_window`.
В `coverage.gaps` отражаются пробелы выбранных событий и ограничения источников.
Подмножество `coverage.source_gaps` показывает ограничения источников независимо
от фильтра задания, например пустой журнал или ещё не принятые строки.

Для вывода текста нужны одновременно `--include-content` и признак `messages`
или `tools` у конкретного источника. Доступны короткие простые сообщения и
отдельные поля, например `limit`, `count` и `exit_code`. Командные строки,
служебные инструкции, внутренние рассуждения и произвольный вывод инструментов
скрыты. Хронология не сохраняет фрагменты текста. Штатный CLI может записать
диагностику вызова. Если политика разрешает чтение без этой записи, укажите
`--diagnostic-sink none` перед `usage`.

Для следующей страницы повторите команду с `--cursor` из
`pagination.next_cursor`. Значение `null` означает конец. При изменении
выборки, фильтров, прав или размера страницы начните с первой страницы.
Ограничения составляют 16 источников, 5 000 строк на поток PF, 10 000 событий
на запрос и от 1 до 500 элементов на страницу. Хронология отражает только
разрешённые наблюдения. Управляемым процессам она недоступна.
Например, при подстановке чужого `project_id` или вызове с тем же документом
из управляемого процесса команда вернёт `usage_scope_denied` и код выхода 1.

## Kimi и ограничения квалификации

Профиль современного TypeScript `kimi-code` 2.3.0 принимает **квалифицированную
PF-проекцию** primary wire occurrences, а не произвольный native wire layout.
Импортёр предварительно проверяет occurrence/session identity, primary provenance
и привязку проекта/Work. Синтетический пример строки:

```json
{"type":"usage.record","primary":true,"occurrence_id":"native-request-1","session_id":"session-1","agentId":"agent-1","model":"qualified-model","usageScope":"session","timestamp":"2026-10-22T12:00:00Z","usage":{"inputOther":40,"inputCacheRead":20,"inputCacheCreation":10,"output":3}}
```

Вход — сумма трёх входных компонентов только при наличии каждого.
`usageScope=session` не исключает запись и не доказывает cumulative snapshot.
Primary deltas учитываются по устойчивому occurrence id; summary/status mirrors
и родительские копии дочернего расхода не должны проецироваться как новые факты.
Повтор одинакового occurrence дедуплицируется; конфликт payload отклоняет пакет
атомарно. PreCompact `token_count`/`estimated_token_count` не являются usage.
Профиль `kimi-cli-legacy-unsupported` явно записывает unsupported coverage без
чтения/нормализации legacy history.

Тесты включают синтетические пограничные случаи и обезличенный реальный terminal
receipt управляемого Codex. Схема современного Kimi проверена по исходникам и
синтетическим данным; native capture Kimi и общая полнота провайдеров и дочерних
агентов ещё не квалифицированы. Collection консервативно остаётся
partial, даже конец корректного файла возвращает `complete: false`.

Exit codes: 0 — успешный запрос/импорт; 1 — неверный ввод/scope/недоступная база;
2 — явная ошибка частичного ввода или unsupported source; 3 — конфликт replay.
Запрос отсутствующей базы успешен с unavailable envelope. MCP, TUI, плагины и
REST остаются будущими клиентами общего scoped query service.
