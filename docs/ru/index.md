# Документация ProcessForge

**Документация на английском:** [../index.md](../index.md)

![Схема рабочего места ProcessForge](../assets/processforge-architecture.svg)

ProcessForge — файловая среда для управляемой работы человека и ИИ-агентов над
проектами. Начните с установки, затем создайте workplace, подготовьте общие
ресурсы, подключите проект и загрузите корневой `AGENTS.md`. В старом проекте
без него явно прочитайте `.pf/AGENTS.md`.

Верхний уровень модели: workplace - это машина, где работают человек и агенты;
ProcessForge установлен один раз как инструмент; общие ресурсы живут в
workplace; репозиторий хранит состояние процесса в `.pf/` и контракт входа
в корневом `AGENTS.md`.

Обязательный порядок инициализации: сначала workplace, затем ресурсы workplace,
затем подключение проекта. Для настройки новой машины с участием человека по
умолчанию используйте пошаговую настройку workplace. Полностью автоматический
путь используйте только когда оператор дал явные пути и решения.

**1.4.0** · [Установить Core](getting-started/installation.md) · [Обновить существующую установку](releases/1.4.0-migration.md) · [Что изменилось](releases/1.4.0.md)

## Для человека

- [Корневой README](../../README.ru.md)
- [Промпты быстрого старта](../../QUICKSTART.ru.md)
- [Требования и планирование памяти](requirements.md)
- [Установка](getting-started/installation.md)
- [Временные файлы и уведомления](temporary-files.md)
- [Пошаговая настройка workplace](getting-started/guided-workplace-setup.md)
- [Порядок инициализации](getting-started/initialization-order.md)
- [Workplace vs project](concepts/workplace-vs-project.md)
- [Создание ресурсов](../getting-started/resource-authoring.md)
- [Подключение проекта](getting-started/project-onboarding.md)
- [Этапы встроенных процессов](processes/built-in-processes.md)

## Для ИИ-агентов

- [Архитектурные решения и их пересмотр](architecture/README.md)
- [Требования и необязательная инфраструктура](requirements.md)
- [Командный справочник агента и промпты](getting-started/agent-prompts.md)
- [Промпт агента для пошаговой настройки workplace](../../prompts/guided-workplace-setup-agent.md)
- [Промпт агента для автоматической инициализации workplace](../../prompts/workplace-initialization-agent.md)
- [Промпт агента для подключения проекта](../../prompts/project-onboarding-agent.md)
- [Чек-лист релиза](release-checklist.md)
- [Проверки](../validation/validation.md)

## Начало работы

- [Требования](requirements.md)
- [Установка](getting-started/installation.md)
- [Первый запуск](getting-started/first-run.md)
- [Порядок инициализации](getting-started/initialization-order.md)
- [Инициализация workplace](getting-started/workplace-initialization.md)
- [Пошаговая настройка workplace](getting-started/guided-workplace-setup.md)
- [Подключение проекта](getting-started/project-onboarding.md)
- [Командный справочник агента и промпты](getting-started/agent-prompts.md)
- [Первый собственный процесс](getting-started/create-your-first-process.md)
- [Рабочий сценарий task batch](getting-started/task-batch-workflow.md)
- [Этапы встроенных процессов](processes/built-in-processes.md)
- [Multi-agent orchestration](getting-started/multi-agent-orchestration.md)
- [Runtime driver and supervisor](getting-started/runtime-driver-supervisor.md)
- [Автозапуск Runtime и подключение MCP-клиента](getting-started/runtime-autostart.md)

## Авторинг

- [Повторно используемые шаблоны](authoring/reusable-template-authoring.md)
- [Пакеты знаний](authoring/knowledge-package-authoring.md)
- [Платформенные контракты](authoring/platform-contract-authoring.md)
- [Создание процессов](authoring/process-authoring.md)
- [Паритет authoring](authoring/authoring-parity.md)
- [Пополнение существующих процессов](authoring/backfill-existing-processes.md)

## Концепции

- [Вход агента и совместимость](concepts/agent-entry.md)
- [Корень проектного процесса](concepts/project-flow-root.md)
- [Вход в проект и запуск сессии](concepts/session-bootstrap.md)
- [Глобальная секция агента](concepts/global-agent-section.md)

- [Workplace vs project](concepts/workplace-vs-project.md)
- [Модель среды выполнения](concepts/runtime-model.md)
- [Устойчивое выполнение (durable execution)](concepts/durable-execution.md)
- [Участие человека (human-in-the-loop)](concepts/human-in-the-loop.md)
- [Garage и управляемая Work](concepts/garage-core.md)
- [Declarative process execution](concepts/declarative-process-execution.md)
- [PF Runtime MCP facade](concepts/runtime-mcp.md)
- [Модель агентской сессии](concepts/agent-session-model.md)
- [Режимы координации проекта](concepts/project-coordination-modes.md)
- [Runtime drivers](concepts/runtime-drivers.md)
- [Process supervisor](concepts/process-supervisor.md)
- [Граница Director, Ledger, Inspector и Worker](concepts/director-ledger-inspector-boundary.md)
- [Вычисление контекста](concepts/context-resolution.md)
- [Каскадное объединение](concepts/cascade-merge.md)
- [Константы путей](concepts/path-constants.md)
- [Корни пакетов](concepts/package-roots.md)
- [Снимок проекта](concepts/project-snapshot.md)
- [Runs, tasks и iterations](concepts/runs-tasks-iterations.md)
- [Process definition, run, task, iteration](concepts/process-definition-run-task-iteration.md)
- [Multi-agent orchestration](concepts/multi-agent-orchestration.md)
- [Платформенные контракты](concepts/platform-contracts.md)
- [Наследование платформ](concepts/platform-inheritance.md)
- [Навигация по ресурсам знаний](concepts/knowledge-resource-navigation.md)
- [Hooks и events](concepts/hooks-events.md)
- [Semantic parity](concepts/semantic-parity.md)

Для повседневной работы начните с [Garage и управляемой Work](concepts/garage-core.md).
После смены сессии используйте [продолжение выбранной Work](concepts/work-continuation.md).
В [командном справочнике агента](getting-started/agent-prompts.md) есть путь
через CLI для случая, когда MCP недоступен.

## Справочник разработчика и сопровождающего

Эти страницы объясняют реализацию и проверки; они не являются шагами установки:

- [Архитектура Python Core](concepts/python-core-structure.md)
- [Чтение документов и границы кэша](concepts/document-reads.md)
- [Журналы SQLite и их перенос](concepts/hook-journal-sqlite.md)
- [Доказательства аудита разработки](audits/canonical-work-selection-20261016.md)
- [Замеры на двух устройствах и аудит документации ядра, ноябрь 2026](audits/core-measurements-20261120.md)
- [Проверки (EN)](../validation/validation.md)

## Порядок слоёв

1. Устройство workplace: компьютер, ноутбук, сервер или узел выполнения.
2. ProcessForge tool root: CLI, схемы, процессы, документация, шаблоны и
   проверки.
3. Общие ресурсы workplace: пакеты знаний, повторно используемые шаблоны,
   инструменты, MCP providers, platform contracts, корневые каталоги, реестры и
   данные среды выполнения.
4. Проектный слой `.pf/`: выбранные ресурсы, project context, назначения,
   запуски, задачи, итерации, артефакты, проверки, передачи и hooks.

Platform contracts являются композиционными манифестами. Они могут описывать
одну платформу или стек parent/child и подключать ресурсы, нужные конкретному
проекту. Process definitions остаются платформенно-независимой механикой
процесса.

## Релизы

- [Проверить локальную версию или удалённый канал](concepts/processforge-self-update.md)
- [Обновить Core и пакеты](getting-started/update-system.md)
- [Продолжить прерванную замену файлов Core](concepts/core-update-manifest.md#recovery)
- [Создать резервные копии и перенести прежние журналы](concepts/sqlite-journal-maintenance.md)

- [Что изменилось в ProcessForge 1.4.0](releases/1.4.0.md)
- [Переход с 1.3.1, восстановление Core и проверка SQLite](releases/1.4.0-migration.md)
- Предыдущие версии · [1.3.1](releases/1.3.1.md) · [1.3.0](../../release/1.3.0/notes.ru.md) · [1.2.0](releases/1.2.0.md) · [миграция 1.2.0](releases/1.2.0-migration.md)
- [Публикация релиза](../maintainers/release-publishing.md)
- [Initial release notes](releases/initial-release.md)
- [Ограничения](known-limitations.md)
