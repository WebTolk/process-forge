# Где ProcessForge создаёт и проверяет схемы

[English](../../audits/sql-schema-inventory.md) · [Проект решения](sql-schema-migrations.md) · [Сопоставление с другими системами](sql-schema-comparison.md)

Статическая сверка [v1.4.0](https://github.com/WebTolk/process-forge/tree/eaa84da91316a922798672944b4c90e43b59db4a)
(`eaa84da91316a922798672944b4c90e43b59db4a`) и [dev](https://github.com/WebTolk/process-forge/tree/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3)
(`b32ba6e7a7ffd2699335a4eadca98fd5a99056a3`) по [#236](https://github.com/WebTolk/process-forge/issues/236).
Далее описаны действующие пути. Переходы между версиями схем предлагаются
отдельно. Точки входа инициализации и обслуживания проверены по исходникам,
без обновления рабочей установки.

## Чистая установка

1. Оператор [сверяет ZIP с внешним манифестом](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/docs/ru/getting-started/installation.md#L11-L88) по имени,
   размеру и SHA-256, распаковывает его в отдельный каталог, готовит Python
   и проверяет `version`. Файловое обновление [предполагает установленный Core](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/file_update.py#L163-L178) с собственным манифестом и отдельный установщик.
2. [workplace-init](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/tools/processforge.py#L1903-L1979) сначала строит план. При `--apply`
   [HostRegistry.initialize_new_workplace](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/runtime/host_registry.py#L207-L227) создаёт пустой реестр,
   если нет признаков прежнего состояния и это подтверждено под допуском
   Workplace. При наличии `workplace.yaml` этот путь пропускается.
   До записи запланированных файлов настройка сохраняет событие
   [workplace.initialization.started](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/resources/workplace_events.py#L64-L71). При записи без действующего
   SQL-селектора [History](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/history/store.py#L77-L163) может вызвать
   [HostRegistry.ensure](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/runtime/host_registry.py#L325-L393) под допуском. Метод может опубликовать
   реестр из проверенного прежнего состояния JSON при полном охвате проектов.
   Если сохранилось свидетельство идентичности ранее установленного реестра,
   а база утрачена, настройка блокируется. При наличии отдельной прежней
   истории возможен отказ `history_migration_required` уже после публикации
   реестра. Перед продолжением сверить привязку и оставшуюся историю.
3. [project-onboard](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/tools/processforge.py#L3895-L3925) передаёт управление
   [инициализации проекта](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/project/initialization.py#L276-L315). До первого обращения к журналам
   [публикуются идентичность и привязка](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/tools/processforge.py#L3648-L3684).
   [Подтверждённое новое хранилище](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/fresh_project.py#L475-L514) можно создать или завершить
   по закреплённым данным. [Обычный вход записи](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/first_write.py#L54-L98) проверяет
   готовность и может завершить предусмотренную инициализацию.
   [first-run](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/tools/processforge.py#L4020-L4059) вызывает настройку Workplace и проекта по очереди,
   останавливаясь при отказе первой.

## Обновление и восстановление

1. Для ZIP [core-update plan и apply](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/tools/processforge.py#L22037-L22088) используют
   [проверку содержимого архива](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/update.py#L306-L332) и [план](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/update.py#L766-L853) с исходным
   манифестом, учётом изменений и конфликтов. [Применение](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/update.py#L943-L978)
   требует подтверждения. При обновлении из канала
   [проверенный кандидат](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/core_candidate.py#L180-L212) даёт закреплённый архив и
   [внешний установщик](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/core_candidate.py#L429-L502). [Канальный запуск](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/core_candidate.py#L342-L423)
   проверяет поддерживаемые параметры и ожидаемую версию. При тайм-ауте
   применения сохранить установщик и архив. Пока завершение исполнителя
   не подтверждено, [другой писатель Core](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/file_update.py#L291-L365) не допускается.
2. [Файловая операция](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/file_update.py#L1110-L1150) резервирует Core и при заданном Workplace
   координируется с запуском Runtime. [Проверка остановки](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/file_update.py#L426-L474)
   относится к выбранному Workplace. Несколько установок и автономные
   клиенты Garage требуют отдельного учёта. Эта проверка не доказывает
   отсутствия всех возможных подключений к БД.
3. До замены сохраняются [план и контрольные манифесты](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/file_update.py#L843-L895),
   [проверенные копии файлов или сведения об отсутствии](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/file_update.py#L916-L960).
   После пофайловой замены [исполнитель](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/file_update.py#L1026-L1085) сверяет новый комплект,
   публикует `processforge-core.manifest.json` и фиксирует
   `write_manifest`. Только затем при наличии плана выполняется
   [изменение файлов Workplace](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/update.py#L621-L678) с резервированием и собственным
   журналом. Поддержаны `copy_if_missing` и
   `append_registry_entry_if_missing`, например для
   [драйверов Runtime](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/updates/migrations/1.1.0-workplace-runtime-drivers.yaml#L1-L12). При успехе сохраняется
   [last-apply.json](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/file_update.py#L1079-L1089) и снимается признак незавершённости.
   Результат `file_only` ничего не говорит о версиях схем проектов.
4. [core-update repair](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/update.py#L1012-L1058) классифицирует состояние.
   `safe_to_rollback` означает предварительную оценку по записям, без
   фактического отката. До публикации [явное продолжение](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/file_update.py#L614-L744)
   с `--resume --archive ORIGINAL.zip --confirm` требует тот же выбор
   Workplace, проверенные план, архив, копии и
   [допустимые байты целей](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/file_update.py#L761-L784). Если шаг `write_manifest` уже
   записан, PF возвращает `manual_repair_required`. Даже при обрыве между заменой
   манифеста и отметкой проверка [прежних байтов](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/file_update.py#L676-L708) не пропустит
   изменившийся манифест. Сохранить материалы и проверить уже выполненные
   операции Workplace. Автоматического отката SQL здесь нет.
5. [Управляемый путь](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/tools/pf_cli/core_update_lifecycle.py#L69-L104) с `--manage-runtime` после предварительных
   проверок вызывает [защищённую остановку](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/tools/pf_runtime/service.py#L1891-L1939), выполняет файловую
   операцию и только при успехе запускает Runtime из обновлённого Core.
   [Проверяются](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/tools/pf_cli/core_update_lifecycle.py#L147-L216) готовность, PID и загруженный `build_id`.
   При ошибке запуска или идентификации возможны код 2 и
   `runtime_lifecycle` при уже заменённых файлах. Оператору нужно проверить
   Runtime перед новым запуском. Без этого флага установщик этим циклом
   не управляет.

## Карта SQL

[Общий формат](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/database/schema.py#L16-L56) использует `pf_store_meta` с UUID хранилища,
областью, владельцем и версией формата и `pf_schema_versions` с версией
и суммой каждого пространства. `SchemaDefinition` хеширует каноническое
JSON-представление имени, версии и упорядоченных операторов.
Хеш файла SQL и фактическую структуру объектов нужно проверять отдельно.

- [inspect](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/database/schema.py#L77-L143) относит отсутствующую или старую версию требуемого
  пространства к `migration_required`, более новую или иную сумму при
  равной версии к `unsupported`. Отсутствие самой базы различается отдельно.
- [initialize](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/database/schema.py#L145-L183) создаёт файл исключительно по свободному пути, задаёт
  `application_id`, `user_version`, идентичность и начальные пространства.
- [apply](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/database/schema.py#L185-L239) проверяет идентичность и добавляет недостающие пространства.
  Известная пара версии и суммы должна совпадать, иначе
  `database_schema_unsupported`. Наличие `migration_required` не означает,
  что этот метод может выполнить повышение версии.

| Хранилище | Создание, идентичность и изменения |
|---|---|
| Исполнение проекта | [Профиль project_main](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/executions/composition.py#L80-L94) задаёт по умолчанию `.pf/data/pf.sqlite3`. [Привязка](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/executions/composition.py#L120-L205) в `.pf/data/execution-storage.json` связывает `project.id`, UUID, профиль и относительный путь. [Инициализация](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/executions/composition.py#L211-L286) фиксирует намерение до создания `execution@1` и `execution_migration@1`, затем заполняет состояние. [Восстановление](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/executions/composition.py#L333-L368) сверяет начатую операцию. [Офлайн-импорт](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/execution_migration.py#L588-L613) по проверенному плану [создаёт цель или добавляет пространства](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/execution_migration.py#L730-L749). |
| События проекта и входящие хуки | При новой раскладке [project_journals@1](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/project_journals.py#L35-L49) включает DDL событий, сырых записей, метаданные и учёт импорта. [Регистрация](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/project_journals.py#L307-L344) через `_register` и запись UUID обоих доменов выполняются в одной транзакции. [Консолидация](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/project_database.py#L445-L475) добавляет пространство через `apply`. Копирование и проверка записей остаются отдельной работой. |
| Реестр Host | [HostRegistry](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/runtime/host_registry.py#L89-L115) открывает `runtime/pf-runtime-host/registry.sqlite3` с областью `workplace` и нормализованным абсолютным путём Workplace в качестве владельца. [Создание](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/runtime/host_registry.py#L384-L451) инициализирует `host_registry@1` во временной базе, переводит её в режим журнала `DELETE`, публикует файл, `registry-identity`, селектор `state.json` и признак `published`. Проверять и привязку, и завершение публикации. |
| История | [History](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/history/store.py#L77-L163) выбирает базу исполнений проекта или реестр Host. На разрешённой записи `_prepare` регистрирует недостающие пространства `scoped_history@1` и для Workplace [workplace_journals@1](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/history/workplace.py#L29-L46). Для прежних источников может понадобиться явный импорт. [UUID доменов](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/history/workplace.py#L60-L90) привязаны к ID Workplace для raw и к источнику учёта для accounting. Импорт отдельно закрепляет [состав входов](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/history/source_checkpoint.py#L124-L139) и [контрольную точку](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/history/registry_checkpoint.py#L254-L268) в `workplace_history_inputs@1` и `workplace_history_checkpoint@1`. |
| Уведомления обновлений | Только в сравнённом dev. При первой записи в реестр Host [хранилище](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/notification_store.py#L127-L158) под допуском Workplace сверяет привязку и ревизию, регистрирует [update_notifications@1](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/notification_store.py#L24-L44) и сохраняет строки с метаданными. Перенос старого файла рассмотрен ниже. |
| Описания Work | [work@1 и work_migration@1](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/work/schema.py#L273-L293), [work_selection@1](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/work/selection_schema.py#L132-L150) и `work_boundary@1` описывают SQL. [Репозиторий](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/work/repository.py#L61-L99) и [индекс границ](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/work/boundary_index.py#L66-L87) проверяют готовые структуры. В рассмотренных продуктовых путях не найдено штатного создания этих пространств. [Инициализация в тестах](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/tests/work/test_work_repository.py#L110-L133) не подтверждает переключения стадий Run и Assignment с [Work YAML](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/docs/ru/concepts/execution-storage.md#L51-L62). |

### Собственные правила DDL

- [Отдельные журналы](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/composition.py#L242-L306) прежней раскладки находятся в
  `.pf/runtime/events/events.sqlite3` и `.pf/runtime/agent-events/hooks.sqlite3`
  в проекте, а также `runtime/agent-events/hooks.sqlite3` в Workplace.
  [Адаптер SQLite](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/sqlite_storage.py#L245-L291) на разрешённой записи в пустую базу создаёт
  `journal_metadata` и таблицы [событий](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/process_event_journal.py#L20-L39) или [сырых записей](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/raw_hook_journal.py#L21-L36).
  У каждого формата свой `application_id` и `user_version`.
  [Добавление идентичности](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/storage_migration.py#L1687-L1708) сохраняет эти признаки, создаёт
  общие служебные таблицы и регистрирует только `store_identity@1`.
  [Привязки](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/storage_migration.py#L191-L221) в `data/storage-identities.json` соответствующей
  области, UUID, исходную схему и состояние импорта сверять отдельно.
- [Отдельная база учёта](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/accounting/storage.py#L172-L206) `data/accounting/accounting.sqlite3` имеет
  собственный DDL, проверку колонок и версию 1. [Служба](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/accounting/composition.py#L222-L292) выбирает
  хранилище Host с `origin_id` из `data/accounting/identity.json` либо
  адаптер чтения прежней базы. [Экспорт](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/accounting/workplace_repository.py#L67-L91) создаёт файл учёта
  без остального содержимого Host. При [переносе в Host](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/history/workplace.py#L448-L475) старые
  файлы raw и accounting после проверки защищаются от прежних писателей
  установкой `user_version=2`.
- [Search](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/resources/local_search.py#L974-L978) использует производный FTS5-файл
  `runtime/search/local-resource-search.sqlite` в Workplace или
  `.pf/runtime/local-resource-search/search.sqlite` в проекте.
  [Версия схемы 6 и формат идентичности ресурсов 1](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/resources/local_search.py#L49-L56) хранятся
  в метаданных самого индекса. [Создание и проверка](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/resources/local_search.py#L1095-L1182) используют
  собственный DDL. При распознанном несовпадении версии
  [перестройка](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/resources/local_search.py#L1441-L1460) заменяет определённые производные таблицы,
  сохраняя оболочку. [Первая сборка в Workplace](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/fresh_workplace.py#L21-L49) имеет
  отдельную процедуру. [Временный индекс сверки импорта](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/journal_scan.py#L864-L881) существует
  до закрытия соединения и не требует цепочки обновлений.
- [Восстановление](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/backup.py#L541-L583) проверяет копию и создаёт отдельный файл.
  Переключение привязки остаётся у владельца. [Операция для одного журнала событий](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/project_event_coordinator.py#L649-L688) допускается при [специальных условиях](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/docs/ru/concepts/execution-storage.md#L188-L234).
  Этот допуск не распространяется автоматически на импорт запусков.
  При [неизвестной активности](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/remediation.py#L221-L249) вид и область остаются
  неопределёнными.

### Доказательства за пределами текущей схемы

[План консолидации](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/project_database.py#L156-L176) закрепляет сумму объявления
`project_journals`. При [обычной записи](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/first_write.py#L89-L114) без квитанции
свежего создания [expected_journal_id](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/project_journals.py#L136-L183) сверяет проект и сумму
из плана с текущим объявлением, затем получает UUID каждого источника.
После смены объявления даже успешно завершённый DDL может привести
к отказу `project_journal_plan_conflict`.

При включённом архивировании [объединённая база проекта](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/raw_hook_journal.py#L201-L220)
[хранит ссылку](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/raw_hook_journal.py#L263-L283) на каждый сохранённый пакет хука.
[Чтение записи](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/raw_hook_journal.py#L350-L379) разрешает [ссылку по SHA-256](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/project_journals.py#L344-L371).
Отсутствие объекта может привести к `raw_archive_unavailable`, подмена
содержимого к `raw_archive_content_changed`. Сохранять [архив проекта](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/docs/ru/concepts/hook-journal-sqlite.md#L11-L16)
и [архив Workplace](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/docs/ru/concepts/hook-journal-sqlite.md#L98-L107) вместе с данными их владельцев.

## Изменения относительно 1.4.0

В проверенных версиях совпадают [механизм схем 1.4.0](https://github.com/WebTolk/process-forge/blob/eaa84da91316a922798672944b4c90e43b59db4a/src/processforge_core/database/schema.py#L185-L239) и
[механизм dev](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/database/schema.py#L185-L239), [публикация файлов 1.4.0](https://github.com/WebTolk/process-forge/blob/eaa84da91316a922798672944b4c90e43b59db4a/src/processforge_core/maintenance/file_update.py#L1026-L1076) и
[публикация dev](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/file_update.py#L1026-L1085). Порядок [first-run в 1.4.0](https://github.com/WebTolk/process-forge/blob/eaa84da91316a922798672944b4c90e43b59db4a/tools/processforge.py#L3992-L4018)
сохранён. В Windows [проектный запуск](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/project/runtime_launchers.py#L62-L110) передаёт потоки через
`subprocess.call` вместо [прежнего вызова](https://github.com/WebTolk/process-forge/blob/eaa84da91316a922798672944b4c90e43b59db4a/src/processforge_core/project/runtime_launchers.py#L64-L102) `os.spawnv`.
[Адресное обновление кандидатов](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/candidate_publication.py#L157-L196) объединяет предложения
одного сайта с актуальным кэшем до публикации уведомлений.

В 1.4.0 [обработчик](https://github.com/WebTolk/process-forge/blob/eaa84da91316a922798672944b4c90e43b59db4a/tools/processforge.py#L20835-L20895) использует
[файл уведомлений](https://github.com/WebTolk/process-forge/blob/eaa84da91316a922798672944b4c90e43b59db4a/src/processforge_core/maintenance/documents.py#L186-L188) `runtime/update/notifications.json`.
В dev [#247](https://github.com/WebTolk/process-forge/issues/247) добавляет
описанное выше пространство реестра. Для старого файла есть
[явный перенос](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/notifications.py#L174-L251) с подтверждением остановки писателей.
После SQL-фиксации и сверки суммы сохраняется `.json.migrated` и снимается
исходный файл. Прерванное завершение допускает повтор после проверки
сохранённой суммы и документа. Следовать [инструкции обновления](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/docs/ru/getting-started/update-system.md#L16-L43).
Это пример изменения владельца данных с отдельным протоколом восстановления.
