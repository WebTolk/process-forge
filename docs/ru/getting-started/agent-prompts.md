# Командный справочник агента и промпты

Эта страница написана для ИИ-агентов. Документация для человека должна ссылаться
сюда, а не дублировать длинные списки команд. Повторно используемые инструкции
и примеры имён архивов должны быть нейтральны к версии. В заметках о выпуске,
миграции и отчётах о проверках сохраняйте фактическую версию, commit исходников
и SHA-256 архива, когда они относятся к результату. Не заменяйте записанное
происхождение плейсхолдером. Перед настройкой и планированием ресурсов проверьте
[требования](../requirements.md).

Порядок восстановления после прерывания описан на странице
[устойчивого выполнения (durable execution)](../concepts/durable-execution.md).
Уточнения по ходу Work и решения на воротах описаны на странице
[human-in-the-loop](../concepts/human-in-the-loop.md).

## Правила работы

- Используйте установленный дистрибутив. Определяйте корни дистрибутива,
  рабочего места, инструкций агента и проектов по заданным путям. Имя каталога
  и текущая рабочая папка сами по себе не задают их роль в ProcessForge.
- Глобальный agent root можно зарегистрировать как knowledge root, но он не
  является ProcessForge-проектом, пока оператор явно не попросил подключить
  его как проект и там намеренно не создан `.pf/process-forge.yaml`.
- Из корня дистрибутива ProcessForge используйте `python bin/pf.py`.
- Внутри подключенного проекта используйте `python .pf/runtime/bin/pf.py`.
- Перед проектной работой читайте корневой `AGENTS.md` (в старом проекте без него — `.pf/AGENTS.md`).
- `agent-start-prompt` печатает необязательную актуальную подсказку без записи
  файлов; сохранённый START не даёт полномочий. См. [политику входа](../concepts/agent-entry.md).
- Для новой настройки машины с участием человека по умолчанию используйте
  пошаговую настройку workplace: `workplace-setup start`,
  `workplace-setup review`, `workplace-setup apply` и
  `workplace-setup status`.
- Полностью автоматический путь используйте только когда оператор явно просит
  автоматизацию. Начинайте с чтения доступных сведений об устройстве, объясните
  найденную структуру и предложенные сущности ProcessForge, затем применяйте
  изменения только после подтверждения.
- Держите строгий порядок инициализации: сначала workplace, затем ресурсы
  workplace, затем подключение проекта.
- Общие ресурсы держите на уровне workplace, а записи выполнения проекта — в
  проектной `.pf/` папке.
- Process definitions держите независимыми от платформы. Process описывает
  механику: стадии, роли, gates, артефакты, capabilities, инструменты, hooks и
  task loops.
- Platform contracts рассматривайте как композиционные манифесты workplace.
  Они собирают пакеты знаний, шаблоны, инструменты, MCP providers,
  capabilities, процессы, стандарты кода, project type hints, политики и
  необязательное наследование parent/child platform.
- В повторно используемых примерах промптов применяйте нейтральные имена
  архивов. В release checklist и доказательствах указывайте точный проверенный
  архив и его происхождение.
- `--interactive` принимается first-run initialization commands ради
  совместимости пользовательского опыта; текущие команды остаются файловыми и
  не требуют вопросов в терминале.
- Для обычной проектной работы используйте `pf.context`, при необходимости
  `pf.search`, затем `pf.resolve`, `pf.work.start`, `pf.work.state` и
  `pf.work.transition` до ответа `run_completed`. Если получен
  `process_choice_required`, выберите предложенный `process_id` и повторите
  start; `default` — рекомендация, а не автоматический выбор. Текущий
  context/snapshot важнее historical generated reports.
- Полный цикл и примеры evidence приведены в
  [декларативном исполнении процесса](../concepts/declarative-process-execution.md)
  и [Garage Core (EN)](../../concepts/garage-core.md).
- Во время обычной работы не устанавливайте, не запускайте и не ремонтируйте PF
  Runtime, MCP, host hooks, Agent Ledger или search indexes. Используйте
  доступные PF tools и сообщайте operator-level blocker.
- Manual session/check-in, doctor, index maintenance, hook dispatch и
  низкоуровневые run/task команды относятся к advanced Forge/operator path.
- Не предполагайте Agent Director, explicit leases или Supervisor / Execution
  Inspector для простой работы. Используйте их только когда выбранный process
  требует multi-agent coordination, process handoffs или external runtime
  workers.
- Для bounded worker orchestration используйте `orchestrator-plan create`,
  `orchestrator-plan validate`, `orchestrator-plan apply`,
  `orchestrator-plan status` и `worker-launch-prompt create`.

- Для продолжения используйте `pf.continuation.status` или прочитайте названное
  продолжение. Выберите точные Run/assignment/context, явно создайте continuation,
  если это нужно, затем вызовите `pf.continuation.resume`. Не выбирайте первый
  или самый новый вариант автоматически. Без привязанной сессии передавайте
  возвращённые селекторы в каждый вызов Work.
- Внутри выбранной Work используйте `pf.work.search` и `pf.work.resolve` с теми
  же селекторами. Метаданные ресурса не разрешают чтение его тела. Запрет
  действия или отсутствие обязательного входа блокирует зависимую работу.
- Подготовленный worker исполняет неизменяемый вход. Он не должен выполнять
  bootstrap PF, запускать другую Work, перевыбирать процесс или пересобирать
  контекст. Подключение PF MCP ему не нужно. Соблюдайте контракт доставки
  результата, включая захват финального ответа, когда это указано.
- Временные файлы репозитория держите в своей папке внутри `.pf/tmp/`.
  Удаляйте их после работы, если они не сохранены как доказательства;
  сохраняйте чужие и используемые файлы.

## Продолжение Work без MCP

Используйте существующий CLI проекта и текущий снимок контекста. Проверьте
актуальность; не устанавливайте и не запускайте инфраструктуру ради контекста.
Если контекст или обязательные входы нельзя проверить, остановите зависимую работу.

Найдите кандидатов без создания Work, затем выберите нужные Run, assignment
и неизменяемый context. При неоднозначности спросите пользователя.
Плейсхолдеры ниже заменяются только значениями из проверенного ответа PF:

```bash
python .pf/runtime/bin/pf.py project-context-check --project-root . --json
python .pf/runtime/bin/pf.py continuation-status --project-root . --json
python .pf/runtime/bin/pf.py continuation-create --project-root . --id <continuation-id> --run <run-id> --assignment <assignment-id> --context-id <context-id> --apply --json
python .pf/runtime/bin/pf.py continuation-resume --project-root . --continuation <continuation-id> --json
python .pf/runtime/bin/pf.py work-state --project-root . --run <run-id> --assignment <assignment-id> --context-id <context-id> --json
python .pf/runtime/bin/pf.py work-search --project-root . --run <run-id> --assignment <assignment-id> --context-id <context-id> --query "<query>" --json
python .pf/runtime/bin/pf.py work-resolve --project-root . --run <run-id> --assignment <assignment-id> --context-id <context-id> --resource-id <resource-id> --json
```

Если continuation уже есть, проверьте его через `continuation-status
--continuation <continuation-id>` и возобновите вместо создания нового.
Прочитайте выбранные assignment и capsule, выполните текущую стадию, затем
вызовите `work-transition` с теми же селекторами, объявленным `--outcome`
и реальными записями `--evidence-file` или повторяемым `--evidence`.
Следующую стадию выбирает PF; продолжайте до `action: run_completed`.
Для новой работы используйте `work-start` с явной областью доступа, как описано ниже.
Подготовленный worker следует своему входному контракту, а не выполняет
эту последовательность допуска и продолжения.

## Новая Work с явной областью доступа

Цель задачи сама по себе не даёт прав на файлы. Попросите основного агента
подготовить область доступа по согласованной задаче. Перед созданием проверьте
пути и действия; пустая декларация не означает неограниченные полномочия.

Этот пример разрешает изменить один документ и создать собственные
доказательства и временные материалы. Подставьте пути своей задачи и сохраните
JSON в UTF-8 как `.pf/tmp/task-note/scope.json`:

```json
{
  "schema_version": 1,
  "assignment": {
    "allowed_actions": ["read", "write_artifact", "write_product"],
    "allowed_read_files": [
      "AGENTS.md", "README.md", "docs/**", ".pf/AGENTS.md",
      ".pf/process-forge.yaml", ".pf/contexts/**", ".pf/assignments/**",
      ".pf/artifacts/task-note/**", ".pf/tmp/task-note/**"
    ],
    "allowed_files": [
      "docs/task-note.md", ".pf/artifacts/task-note/**", ".pf/tmp/task-note/**"
    ],
    "execution_mode": {
      "kind": "implementation",
      "code_changes_allowed": true,
      "artifact_changes_allowed": true,
      "requires_review": true
    },
    "required_outputs": [
      {
        "id": "task-note-report",
        "path": ".pf/artifacts/task-note/report.md",
        "type": "markdown",
        "required": true
      }
    ]
  }
}
```

`write_product` относится и к публичному документу, и к исходному коду;
изменения ограничены явным списком путей. В подключённом проекте выберите только
предложенный PF процесс и выполните:

```bash
python .pf/runtime/bin/pf.py work-start --project-root . --process-id <offered-process-id> --objective "Update the task note" --scope-file .pf/tmp/task-note/scope.json --json
```

В MCP вызовите `pf.work.start` с той же целью `objective`, выбранным `process_id`
и `project_root`, передав весь JSON-объект выше как `scope_intent`.
Имя локального файла не является значением MCP `scope_intent`.

Прочитайте возвращённые точные assignment и capsule. Контекст должен быть
валидным, а `execution_readiness.status` — `ready`, с нужными разрешениями
чтения и записи и без блокеров. Сам ответ `created_new` ещё не разрешает работу.
Если область не задана или недостаточна, следуйте возвращённой рекомендации и
при наличии полномочий создайте управляемого преемника с явными разрешениями.
Не редактируйте существующую капсулу и не повторяйте запрос вслепую с более
широкими правами. См. [создание Work с явным scope (EN)](../../concepts/work-context.md#explicit-local-work-creation-scope).

## Проверки корня дистрибутива

```bash
python bin/pf.py version
python tools/validate-process-forge-schemas.py --root .
python tools/validate-public-cleanliness.py --root .
python tools/validate-process-forge-checksums.py --root . --check
python bin/pf.py release-test --root .
python bin/pf.py release-test --root . --public --fail-fast
python bin/pf.py release-pack --root . --output .pf/tmp/release-check/processforge.zip
python bin/pf.py release-archive-test --archive .pf/tmp/release-check/processforge.zip --root . --extracted-test full
git diff --check
```

## Настройка workplace по умолчанию

Используйте этот путь для новой машины, если оператор явно не попросил
полностью автоматическую настройку.

```bash
python <processforge-root>/bin/pf.py workplace-setup start --workplace <workplace-path> --session-id <session-id> --answers <answers-yaml> --apply
python <processforge-root>/bin/pf.py workplace-setup review --workplace <workplace-path> --session-id <session-id>
python <processforge-root>/bin/pf.py workplace-setup apply --workplace <workplace-path> --session-id <session-id> --apply
python <processforge-root>/bin/pf.py workplace-setup status --workplace <workplace-path> --session-id <session-id>
python <processforge-root>/bin/pf.py doctor-workplace --root <workplace-path>
```

Во время пошаговой настройки задавайте вопросы блоками, обновляйте
`answers.yaml`, пересоздавайте предложение, показывайте `proposal.md` перед
apply и не подключайте проект, пока выбор ресурсов не согласован.

Фиксируйте размещение на машине как отдельные роли:

- `<processforge-root>`: установленный дистрибутив ProcessForge.
- `<workplace-path>`: состояние и реестры ProcessForge workplace.
- `<agent-root>`: необязательная глобальная папка конфигурации или инструкций агента.
- `<project-root>`: реальный проект, выбранный для `project-onboard`.

Если сессия агента запущена в `<agent-root>` или `<processforge-root>`,
считайте это только контекстом оператора. Не передавайте этот каталог как
`--project-root`, пока оператор явно не сказал, что именно он является целевым
проектом.

## Полностью автоматическая настройка workplace

Используйте этот путь только когда оператор явно попросил автоматическую
настройку. Автоматический режим всё равно остаётся предварительно согласуемым:
исследуйте устройство, объясните найденное, предложите сценарий, получите
подтверждение и только после этого применяйте изменения.

Начинайте с доступной только для чтения стадии `device-discovery` из
`workplace-initialization`. Изучите доступные `AGENTS.md`, навыки, локальную
документацию, платформы, цепочки инструментов, инструменты, настройки MCP и
корни проектов. Если у агента нет прав на широкий просмотр дисков, используйте
ограниченную область из процесса: глобальный `AGENTS.md` и настроенные корни
навыков, документации, платформ, цепочек инструментов и проектов.

После исследования подготовьте отчёт, кандидаты ресурсов и предложение
автоматической настройки. Переводите найденное в сущности ProcessForge до
применения: инструкции агента — в правила workplace, навыки — в процессы или
повторно используемые шаблоны, локальную документацию — в пакеты знаний или
ресурсы знаний, платформы — в платформенные контракты, цепочки инструментов и
инструменты — в контракты или реестры, MCP — в реестр MCP, корни проектов — в
кандидаты на подключение проекта.

Применяйте изменения только после подтверждения предложения автоматической
настройки.

Не превращайте сам глобальный agent root в проект только потому, что это
текущая рабочая папка.

```bash
python <processforge-root>/bin/pf.py workplace-init --workplace <workplace-path> --apply
python <processforge-root>/bin/pf.py doctor-workplace --root <workplace-path>
```

## Удобная команда first-run

Используйте `first-run` только когда нужно выполнить workplace initialization и
project onboarding последовательно, без пошагового диалога. Это не путь по
умолчанию для настройки с участием человека. Используйте его, когда оператор
передал `workplace`, `project-root` и `type`, а подготовка общих ресурсов уже
завершена или явно не входит в область работ. Для dry-run на новом проекте
сначала создайте или выберите целевой каталог проекта.

```bash
python <processforge-root>/bin/pf.py first-run --workplace <workplace-path> --project-root <project-root> --type <project-type> --apply
```

## Подключение проекта

Project onboarding допустим только после того, как workplace существует, а
нужные общие ресурсы уже есть, проверены или явно не входят в область работ.

Для dry-run `<project-root>` должен уже существовать. Режим apply может создать
отсутствующий greenfield project root.

```bash
python <processforge-root>/bin/pf.py project-onboard --project-root <project-root> --workplace <workplace-path> --type <project-type> --apply
python <processforge-root>/bin/pf.py agent-start-prompt --project-root <project-root>
```

После подключения:

```bash
cd <project-root>
python .pf/runtime/bin/pf.py doctor-project --project-root .
python .pf/runtime/bin/pf.py project-context-refresh --project-root .
python .pf/runtime/bin/pf.py project-context-check --project-root .
```

## Process authoring

```bash
python .pf/runtime/bin/pf.py process-authoring-start --project-root . --id <process-id> --title "<title>" --scope project --kind operational --apply
python .pf/runtime/bin/pf.py process-authoring-review --project-root . --process <process-id>
python .pf/runtime/bin/pf.py process-authoring-apply --project-root . --process <process-id> --apply
python .pf/runtime/bin/pf.py process-doctor --project-root . --process <process-id>
python .pf/runtime/bin/pf.py process-list --project-root .
python .pf/runtime/bin/pf.py process-describe --project-root . --process <process-id>
```

## Advanced task batch run (совместимость)

Этот путь предназначен только для явно запрошенного управления старым
run/task lifecycle или операторской диагностики, не для обычной Garage-работы.

```bash
python .pf/runtime/bin/pf.py session-start --project-root . --agent primary-agent --process task-batch-execution
python .pf/runtime/bin/pf.py run-create --project-root . --id <run-id> --title "<title>" --process task-batch-execution --apply
python .pf/runtime/bin/pf.py task-create --project-root . --run <run-id> --id <task-id> --title "<task title>" --process <process-id> --apply
python .pf/runtime/bin/pf.py iteration-add --project-root . --task <task-id> --kind work --summary "..." --apply
python .pf/runtime/bin/pf.py iteration-add --project-root . --task <task-id> --kind debug --summary "..." --apply
python .pf/runtime/bin/pf.py iteration-add --project-root . --task <task-id> --kind fix --summary "..." --apply
python .pf/runtime/bin/pf.py iteration-add --project-root . --task <task-id> --kind review --summary "..." --apply
python .pf/runtime/bin/pf.py task-complete --project-root . --task <task-id> --summary "..." --apply
python .pf/runtime/bin/pf.py run-summary --project-root . --run <run-id> --apply
python .pf/runtime/bin/pf.py run-doctor --project-root . --run <run-id>
python .pf/runtime/bin/pf.py run-complete --project-root . --run <run-id> --apply
python .pf/runtime/bin/pf.py session-end --project-root .
```

## Создание ресурсов workplace

Регистрация инструментов и MCP providers:

```bash
python <processforge-root>/bin/pf.py tool-register --workplace <workplace-path> --id <tool-id> --capability <capability> --command "<command without secrets>" --apply
python <processforge-root>/bin/pf.py mcp-register --workplace <workplace-path> --id <mcp-id> --capability <capability> --command "<command without secrets>" --apply
```

Повторно используемый шаблон:

```bash
python <processforge-root>/bin/pf.py template-create --workplace <workplace-path> --id <template-id> --title "<title>" --apply
python <processforge-root>/bin/pf.py template-doctor --workplace <workplace-path> --template <template-id>
```

Пакет знаний:

```bash
python <processforge-root>/bin/pf.py knowledge-package-create --workplace <workplace-path> --id <package-id> --title "<title>" --package-root global --apply
python <processforge-root>/bin/pf.py knowledge-package-doctor --workplace <workplace-path> --package <package-id>
```

Platform contract:

```bash
python <processforge-root>/bin/pf.py platform-create --workplace <workplace-path> --id <platform-id> --title "<title>" --apply
python <processforge-root>/bin/pf.py platform-contract-install --workplace <workplace-path> --id <platform-id> --required-packages <package-id> --required-tools <tool-id> --required-mcp <mcp-id> --required-templates <template-id> --apply
python <processforge-root>/bin/pf.py platform-contract-doctor --workplace <workplace-path> --platform <platform-id>
```

Ресурсы знаний:

```bash
python <processforge-root>/bin/pf.py knowledge-add-url --workplace <workplace-path> --package <package-id> --url <url> --apply
python <processforge-root>/bin/pf.py knowledge-add-resource --workplace <workplace-path> --package <package-id> --resource-file <resource-yaml> --apply
python <processforge-root>/bin/pf.py knowledge-index-refresh --workplace <workplace-path> --package <package-id> --apply
```

Platform contracts создавайте после того, как их required packages, templates,
tools, MCP providers, processes, coding standards и capabilities уже
существуют.

## Prompt для человека: настройка

```text
Инициализируй ProcessForge в пошаговом режиме. Он находится в папке
<путь-к-processforge>.
```

## Prompt для человека: полностью автоматическая настройка

```text
Инициализируй ProcessForge в полностью автоматическом режиме. Он находится в
папке <путь-к-processforge>. Сначала исследуй текущий AGENTS.md и навыки для
настройки.
```

## Prompt для человека: работа над проектом

```text
Используй ProcessForge для этой задачи. Прочитай корневой AGENTS.md
(в старом проекте без него — .pf/AGENTS.md) и проверь pf.context. Для продолжения
найди или прочитай точный continuation и вызови pf.continuation.resume;
pf.work.start используй для новой работы. Сохраняй возвращённые идентификаторы
Run, assignment и capsule и передавай точные селекторы без привязанной сессии.
Для ресурсов выбранной Work используй pf.work.search и pf.work.resolve,
проверяй текущие обязательства через pf.work.state и переходи между стадиями
через pf.work.transition(outcome, evidence, notes). Продолжай до run_completed.
Сохраняй артефакты в .pf, временные файлы в .pf/tmp, выполни проверки
и заверши кратким handoff.
Не обслуживай инфраструктуру PF.
```

## Subagent prompt: documentation specialist

```text
Ты ProcessForge documentation subagent.

Scope: только документация. Не меняй исходный код, package manifests, release
artifacts или generated checksums, если main agent явно не назначил это тебе.

Tasks:
- прочитай релевантные документы и assignment;
- обновляй только назначенные файлы документации;
- держи human docs в формате prompt-only, где это требуется;
- держи agent docs command-complete;
- держи повторно используемые примеры нейтральными к версии; сохраняй точные
  version/commit/hash в заметках о выпуске и отчётах о проверках;
- верни список файлов, краткое содержание и остаточные риски.
```

## Subagent prompt: implementation specialist

```text
Ты ProcessForge implementation subagent.

Scope: только code или schema files, явно назначенные main agent. Не пиши в
файлы документации, закреплённые за другим subagent.

Tasks:
- изучи существующие command и schema patterns перед правками;
- сделай минимальное совместимое изменение;
- запусти focused compile/schema checks, если они доступны;
- сообщи точные commands, outputs, changed files и follow-up risks.
```

## Subagent prompt: test and release specialist

```text
Ты ProcessForge test and release subagent.

Scope: только validation, если тебя явно не попросили исправить failing gate.

Tasks:
- запусти назначенные validation commands;
- используй нейтральные имена в повторно используемых примерах; в доказательствах
  указывай фактические version, commit исходников и SHA-256 релизного архива;
- проверь archive после упаковки;
- сообщи pass/fail status с command names и первой actionable failure.
```

## Subagent prompt: review specialist

```text
Ты ProcessForge review subagent.

Scope: review changed files и evidence. Не меняй файлы, если main agent не
попросил repair.

Tasks:
- ищи behavioral regressions, stale commands, неверное происхождение релиза,
  смешивание human/agent instructions и missing validation;
- цитируй files и lines для findings;
- отделяй blocking findings от non-blocking follow-up.
```
## Lock-модель project context

На старте сессии агент должен показать результат
`project-context-check --session-start --json`. `fresh` продолжает работу,
`fresh_with_updates` требует уведомления, `stale` обрабатывается по
`context_policy`, `broken` блокирует выполнение. Capsules закрепляют snapshot
id/checksum и не используют `latest`.

Для `software-feature-development` агент проходит полный lifecycle:
orchestration, intake, investigation, domain, architecture, implementation,
assurance, release-delivery и evolve. Release/evolve можно отметить
`not_applicable`, но только с причиной и свидетельствами. Package/build/install - это
`execution_profile.delivery_profile`, а не отдельный process id.
