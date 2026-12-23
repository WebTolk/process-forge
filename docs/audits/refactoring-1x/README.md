# Роадмап рефакторинга ProcessForge 1.x

Исходный аудит `336b61d470c2a68b4091e6667921a22ecf135ce5` в `dev` после #119 и #120. Цель — продолжить перенос активных обязанностей в существующие слои Core и сохранить публичный договор CLI, MCP и pf-app-server. Для каждого изменения указываем владельца, затронутые платформы и способ проверки у реального потребителя.

[Карта компонентов](components.md) · [Совместимость](compatibility.md) · [Сверка прежних решений](findings.md) · [Указатель модулей](modules.csv) · [Отслеживание в GitHub](https://github.com/WebTolk/process-forge/issues/132)

**Состояние на 23 декабря 2026 года.** [Версия 1.4.0](https://github.com/WebTolk/process-forge/releases/tag/v1.4.0) опубликована 12 декабря. Все девять задач этапа 1.4.0 в таблице ниже закрыты. Следующий этап — [1.5.0](https://github.com/WebTolk/process-forge/milestone/3). Карта компонентов, результаты аудита и указатель модулей описывают исходную ревизию. Текущее распределение обязанностей приведено в [карте Python Core](../../ru/concepts/python-core-structure.md).

## Очередность

1. **P1 — восстановление данных, изоляция и подключённые клиенты.** Первые задачи #121, #122 и #123 выпущены в 1.3.1. Перед переносом кода фиксируем поведение его потребителей.
2. **P2 — проверяемые внутренние владельцы и работа на длинной истории.** Раздельно измеряем чтение истории маршрутизации, проверку незавершённых запусков, поиск по цели Work и проверку активности процессов. При переносе используем существующие службы Core.
3. **P3 — границы обслуживания и развитие жизненного цикла.** Сверяем старые карточки с уже доступными функциями. Для общего индекса измеряем стоимость разделения чтения и записи, сохраняем режимы обслуживания. Новые публичные сценарии обосновываем отдельно.

Версии ниже задают целевой порядок. `dev`, публичный архив, установленный Core и live Runtime/MCP остаются разными проверяемыми состояниями.

## Минорные версии

### 1.4.0 — Совместимость и надёжность

Границы CLI, MCP и pf-app-server и исправления эксплуатации 1.x. Откат, outbox, локальный Runtime, корректный выбор и публикация обновления. [Milestone 1.4.0](https://github.com/WebTolk/process-forge/milestone/2)

| Приоритет | Задача | Результат | Состояние |
| --- | --- | --- | --- |
| P1 | [#121](https://github.com/WebTolk/process-forge/issues/121) | Откат пакета после обновления кандидатов | В 1.3.1 · [PR #140](https://github.com/WebTolk/process-forge/pull/140) |
| P1 | [#122](https://github.com/WebTolk/process-forge/issues/122) | Отдельная и целостная доставка каждого target | В 1.3.1 · [PR #142](https://github.com/WebTolk/process-forge/pull/142) |
| P1 | [#123](https://github.com/WebTolk/process-forge/issues/123) | Единая граница loopback для Runtime-клиентов | В 1.3.1 · [PR #147](https://github.com/WebTolk/process-forge/pull/147) |
| P1 | [RF14-CONTRACT · #133](https://github.com/WebTolk/process-forge/issues/133) | Сохранить измеримый паритет перед первым переносом активного владельца | В 1.3.1 · [PR #164](https://github.com/WebTolk/process-forge/pull/164) |
| P2 | [#126](https://github.com/WebTolk/process-forge/issues/126) | Самая новая разрешённая версия после применения политики | В 1.3.1 · [PR #166](https://github.com/WebTolk/process-forge/pull/166) |
| P2 | [#127](https://github.com/WebTolk/process-forge/issues/127) | Права POSIX при замене Core и восстановлении | Закрыта |
| P2 | [#73](https://github.com/WebTolk/process-forge/issues/73) | Проверка необоснованных литералов на текущем delta | Закрыта |
| P2 | [RF14-ENTRY · #134](https://github.com/WebTolk/process-forge/issues/134) | Устранить записываемую CLI строку повреждённой кодировки 232 307 байт | В 1.3.1 · [PR #165](https://github.com/WebTolk/process-forge/pull/165) |
| P3 | [#128](https://github.com/WebTolk/process-forge/issues/128) | Предпросмотр update apply без записей | Закрыта |

### 1.5.0 — Core вместо обратных вызовов фасада

В [вехе 1.5.0](https://github.com/WebTolk/process-forge/milestone/3) 18 задач. После приёмки [#237](https://github.com/WebTolk/process-forge/issues/237) остаётся одна задача [#235](https://github.com/WebTolk/process-forge/issues/235). Каждая карточка учитывается один раз. Подзадачи F01 и F03 выделены из [#108](https://github.com/WebTolk/process-forge/issues/108), а [#244](https://github.com/WebTolk/process-forge/issues/244) входит в план [#235](https://github.com/WebTolk/process-forge/issues/235).

Для [#235](https://github.com/WebTolk/process-forge/issues/235) приняты [измерения A0](https://github.com/WebTolk/process-forge/issues/235#issuecomment-7842150703) и [контракты A1](https://github.com/WebTolk/process-forge/issues/235#issuecomment-7904698423). [PR № 262](https://github.com/WebTolk/process-forge/pull/262) добавил поиск сессий Ledger (B1) и аренды Director (B2) в подготовленном реестре рабочего места. [PR № 263](https://github.com/WebTolk/process-forge/pull/263) добавил [выборку активных метаданных Work и очередь повторных проверок](../../ru/concepts/runtime-state-contracts.md). В подготовленной базе проекта можно проверить связи Run, назначения, закреплённого процесса, капсулы и продолжения v2 (B3). Очередь (B4) проверяется отдельно от работающего Runtime. Для каждой попытки Inspector (B5) различает прежний отказ в базе, действующее требование восстановления и приёмку результата. В Core доступны сводка прохода с повторной доставкой по исходным маршрутам (B6) и повторное чтение каталога после проверки прав и содержимого (B7). Отчёт по подготовленным метрикам учитывает срок и полноту наблюдений по каждому проекту (B8). Миграция данных (C1), подключение к приложению (C2) и сквозные проверки поставки (C3) остаются впереди.

#### Открытые задачи

| Задача | Направление | Что осталось |
| --- | --- | --- |
| [#235](https://github.com/WebTolk/process-forge/issues/235) | Состояние Runtime без повторного обхода истории | Остались миграция, подключение и сквозные проверки. |

#### Закрытые задачи

| Задача | Принятый результат |
| --- | --- |
| [#72](https://github.com/WebTolk/process-forge/issues/72) | Измерения повторных чтений в CLI, MCP и Runtime [по статическим декларациям](https://github.com/WebTolk/process-forge/issues/72#issuecomment-7837077275). |
| [#108](https://github.com/WebTolk/process-forge/issues/108) | Архитектурные доработки P37. Приняты F01, F03 и [F05](https://github.com/WebTolk/process-forge/issues/108#issuecomment-7838934776). Для F02 и F04 [измерены поиск по цели и публикация Work](../../ru/audits/work-start-profile.md) на Windows и Linux. |
| [#124](https://github.com/WebTolk/process-forge/issues/124) | Сохранена доступность запуска исполнителей при большой истории сессий. |
| [#125](https://github.com/WebTolk/process-forge/issues/125) | При запуске Work проверяются только ожидающие публикации. Доступны [явная сверка и восстановление индекса](../../ru/concepts/declarative-process-execution.md#восстановление-прерванного-запуска-work). Выбор по цели и проверка прав сохраняют чтение действующих YAML. |
| [#135](https://github.com/WebTolk/process-forge/issues/135) | Проверку контекста при поиске по проекту выполняет Core (RF15-SEARCH-CONTEXT). |
| [#136](https://github.com/WebTolk/process-forge/issues/136) | Проекция `/work-state` перенесена в Core (RF15-HOST-STATE, [PR #254](https://github.com/WebTolk/process-forge/pull/254)). |
| [#227](https://github.com/WebTolk/process-forge/issues/227) | Параллельные сигналы сессий и повторы heartbeat в одну секунду обработаны в действующем механизме. |
| [#228](https://github.com/WebTolk/process-forge/issues/228) | Статус и SHA-256 в `project-context-check` относятся к одному снимку. |
| [#229](https://github.com/WebTolk/process-forge/issues/229) | Адресное обновление кандидатов сохраняет кэш других пакетов. |
| [#230](https://github.com/WebTolk/process-forge/issues/230) | [Статус Runtime](../../ru/concepts/runtime-model.md) разделяет общие отказы и предупреждения проектов. Недоступный соседний проект не блокирует запуск в проверенном проекте с опубликованной регистрацией. |
| [#236](https://github.com/WebTolk/process-forge/issues/236) | Подготовлено [исследование версионных SQL-миграций](https://github.com/WebTolk/process-forge/issues/236#issuecomment-7840515897). Внедрение требует отдельного решения. |
| [#237](https://github.com/WebTolk/process-forge/issues/237) | [Учёт основной сессии Codex и хронология проекта](../../ru/concepts/usage-accounting.md). Явный импорт, итоги по сессии и проекту, отдельные длительности и время с учётом перекрытий. |
| [#242](https://github.com/WebTolk/process-forge/issues/242) | Core разрешает определения процессов (F01 из #108, [PR #251](https://github.com/WebTolk/process-forge/pull/251)). |
| [#243](https://github.com/WebTolk/process-forge/issues/243) | Сокращены зависимости фиксации перехода Work (F03 из #108, [PR #252](https://github.com/WebTolk/process-forge/pull/252)). |
| [#244](https://github.com/WebTolk/process-forge/issues/244) | В Core разделены [сбор метрик и отчёт](../../ru/concepts/runtime-state-contracts.md). Ошибка выбора источника исполнений одного проекта не прерывает обработку остальных маршрутов. Подключение новой выборки к службе входит в C2 задачи #235. |
| [#247](https://github.com/WebTolk/process-forge/issues/247) | Уведомления об обновлении хранятся в базе Workplace с защитой подтверждений ([PR #253](https://github.com/WebTolk/process-forge/pull/253)). |
| [#249](https://github.com/WebTolk/process-forge/issues/249) | PF Shell запускает исполнителей без видимых окон терминала на Windows и Linux. |

### 1.6.0 — Владение версиями и обслуживанием

Открыты четыре задачи по закреплению версий знаний, миграциям Workplace, применению обновлений и разделению чтения и записи в поисковом индексе. [Milestone 1.6.0](https://github.com/WebTolk/process-forge/milestone/4)

| Приоритет | Задача | Результат |
| --- | --- | --- |
| P2 | [RF16-UPDATE-APPLY · #137](https://github.com/WebTolk/process-forge/issues/137) | Ограничить CLI представлением результата после исправления истории и preview |
| P3 | [#129](https://github.com/WebTolk/process-forge/issues/129) | Удержание версий знаний активных Work с немедленным отзывом доступа |
| P3 | [#4](https://github.com/WebTolk/process-forge/issues/4) | Проверить поддерживаемые переходы Workplace, сохранение пользовательских настроек и восстановление |
| P3 | [#5](https://github.com/WebTolk/process-forge/issues/5) | Закрыта. Проверены обслуживание общего индекса через `search-index-maintain` и изоляция результатов двух проектов. |
| P3 | [RF16-SEARCH-STORAGE · #138](https://github.com/WebTolk/process-forge/issues/138) | Один внутренний SQL-срез по границе read/write с измерением стоимости |

## Связанные изменения в 1.3.1

- #141. ProcessForge получает доступные модели, уровни рассуждения и настройки по умолчанию из настроенного Codex. [PR #167](https://github.com/WebTolk/process-forge/pull/167)
- #143. Журнал событий зарегистрированного проекта можно перенести при работающем Runtime. В приёмку карточки входят параллельная работа второго проекта и восстановление после прерывания. [PR #144](https://github.com/WebTolk/process-forge/pull/144)

Обе карточки закрыты. Опубликованные сценарии описаны в документации версии. [Изменения 1.3.1](https://github.com/WebTolk/process-forge/blob/v1.3.1/docs/ru/releases/1.3.1.md)

## Порядок и критерии выхода

| Версия | Зависимость и критерий |
| --- | --- |
| 1.4.0 | Точные паритетные fixtures и обязательные дефекты 1.3 с воспроизведением на Windows/Linux. Upgrade и rollback проверены на данных предыдущего поддерживаемого стабильного релиза. Проверены штатный outbox, CLI, Garage и Forge MCP и серверный lifecycle. |
| 1.5.0 | Проверить сохранение поведения CLI, MCP и pf-app-server относительно 1.4.0. Для каждого переноса показать прежний и новый путь, сопоставимые измерения и результат на Windows и Linux. Для #235 проверить миграцию, восстановление и реальных потребителей после подключения. |
| 1.6.0 | После починки текущих update records проверить candidate/rollback и конкретный apply pipeline. Для pinned knowledge связь сохраняется до освобождения версии, отзыв действует сразу. Обслуживание Workplace и поиск сохраняют one store, UUID, dataset scope и режимы CLI. Для #4 подтвердить переходы и восстановление на поддерживаемых версиях. |

## Как принимать срез

- Указать действующий use case, владельца данных и вызов до переноса. Определить эффект, результат, ошибки, текущую запись и восстановление.
- Использовать композицию малых конкретных служб и подходящие готовые helpers. Protocol уместен при используемой границе. Зафиксировать отсутствие возврата перенесённой обязанности в фасад по настоящему входу.
- После паритета на native Windows/Linux проверить свою матрицу совместимости и оформить независимый вердикт. Путь поставки source → archive → install → Runtime → подключённый клиент применяется по затронутому контракту. [Матрица](compatibility.md)
- Сохранить issue и Work как отдельные единицы. Issue отражает общий результат и критерии. Для начала реализации выбирается отдельный точный Work с разрешённой областью, текущей базой и pin.
