# Система обновлений

Команды предназначены оператору. Запускайте их из установленного дистрибутива
Python-окружением из [инструкции установки](installation.md). Workplace и
проекты должны находиться отдельно от заменяемого Core. Агент обычного
проекта не должен обновлять Core или чинить необязательную инфраструктуру
ради обхода затруднений в задаче.

| Исходная ситуация | Следующий шаг |
|---|---|
| Установлена версия 1.3.1 | [Воспользуйтесь установщиком из проверенного ZIP](../releases/1.4.0-migration.md) |
| Найдена версия Core в канале | Подготовьте и проверьте архив, затем [просмотрите план](#обновите-установленное-ядро) |
| Уже есть проверенный ZIP | Перейдите к [обновлению ядра](#обновите-установленное-ядро) из локального архива |
| Нужен дополнительный пакет процессов | [Установите и активируйте пакет](#установите-опциональный-официальный-пакет-процессов) |

## Найдите и проверьте обновление

В чистом Workplace команда поиска обновлений использует Update URL установленного
Core. Для другой установки передайте её каталог в `update candidates refresh
--core-root`. При проверке и применении укажите тот же каталог через `--core-root`.
Эти команды подготавливают выбранного кандидата. Перед подтверждением
выберите порядок действий для его типа.

```bash
python bin/pf.py update entity-sources rebuild --workplace <workplace>
python bin/pf.py update candidates refresh --workplace <workplace>
python bin/pf.py update candidates list --workplace <workplace>
python bin/pf.py update notifications list --workplace <workplace>
python bin/pf.py update changelog show --workplace <workplace> --candidate <candidate-id>
python bin/pf.py update stage --workplace <workplace> --candidate <candidate-id>
python bin/pf.py update verify --workplace <workplace> --candidate <candidate-id>
```

Для воспроизводимых локальных проверок используйте URL `file:///` для манифеста
и артефакта. Для удалённых серверов нужны HTTPS, доверенные сертификаты,
контрольные суммы sha256 и проверка источника релиза и миграционных указаний.
См. [требования](../requirements.md).

## Установите опциональный официальный пакет процессов

Включите доверенный источник релизов в `registries/update-sources.yaml` рабочего
места. Ограничьте его точным типом и ID пакета, например
`subjects: [{type: process_package, ids: [processforge.official.joomla-content-management]}]`.
В `package.yaml` внешнего пакета указываются те же `type` и `id`. Для первой
установки явно выберите этот ID.

```bash
python bin/pf.py update candidates refresh --workplace <workplace> --install-pack processforge.official.joomla-content-management
python bin/pf.py update candidates list --workplace <workplace>
python bin/pf.py update stage --workplace <workplace> --candidate <candidate-id>
python bin/pf.py update verify --workplace <workplace> --candidate <candidate-id>
python bin/pf.py update apply --workplace <workplace> --candidate <candidate-id> --confirm
python bin/pf.py pack-activate --workplace <workplace> --id processforge.official.joomla-content-management --apply
```

PF проверяет архив и публикует его в `packs/official/joomla-content-management/`
текущего Core. Реестр установок хранит версию и путь к манифесту. Активация
действует в выбранном Workplace. Последующие проверки используют источник
установленного пакета. Откат восстанавливает прежние файлы и запись в реестре.
При обновлении Core PF сохраняет файлы пакета и останавливает установку при
конфликте с путём, которым владеет архив Core. Существующий Work сохраняет
закреплённое определение процесса.

Если в Workplace уже есть копия под `packages/`, явный выбор позволяет
установить тот же релиз в официальный каталог. Откат восстанавливает прежнюю
регистрацию. Для обновлений используется ID пакета. Для Work используется
ID процесса.

Для поддерживаемого пакета команда `update rollback --workplace <workplace> --candidate <candidate-id>`
возвращает зафиксированное предыдущее состояние. Выполняйте её только для
отмены обновления пакета. Сохраняйте запись о применении и резервную копию.

## Обновите установленное ядро

Для подготовленного кандидата `processforge_core` команда `update verify`
сверяет SHA-256 архива с записью канала и версию кандидата с версией в корневом
`processforge-core.manifest.json`. Для просмотра плана и установки в
выбранный каталог используйте один подготовленный архив.

```bash
python bin/pf.py update apply --workplace <workplace> --candidate <candidate-id> --core-root <installed-core> --confirm --dry-run
python bin/pf.py update apply --workplace <workplace> --candidate <candidate-id> --core-root <installed-core> --confirm
```

Канальная команда передаёт замену файлов тому же внешнему установщику Core,
который используется для явного ZIP-архива. Если опустить
`--core-root`, целью будет текущий дистрибутив. Для управляемого Runtime
добавьте к применению `--manage-runtime`. Для восстановления Core используйте
`core-update status` и `core-update repair` с исходным архивом. Команда
`update rollback` обслуживает пакеты Workplace.

Установленный клиент 1.3.1 может отклонить ZIP ядра при проверке канала с
ошибкой `artifact subject id mismatch`. Сверьте архив целевого релиза с
опубликованным SHA-256 и выполните описанное ниже обновление из файла.

Перед запуском установщика канальная команда сверяет установленную версию
с исходной версией кандидата. Установщики с поддержкой
`--expected-installed-version` повторяют проверку под блокировкой записи.
Дождитесь завершения обновления, прежде чем возобновлять работу
других процессов с Core.

Не распаковывайте релиз поверх проектной `.pf/`. Сделайте резервные копии
установки и изменяемых данных. При замене файлов остановите PF и другие
процессы записи перед применением, а после проверки запустите нужную версию.
В Forge добавьте к применению `--manage-runtime`, чтобы updater выполнил
управляемую остановку и запуск Runtime рабочего места.

Для переданного оператором ZIP обновление из файла работает без сети.
Распакуйте проверенный целевой архив вне установленного Core. Следующие команды
запускаются из распакованного дистрибутива с сохранённым исходным ZIP. Перед
применением просмотрите конфликты и запланированные изменения файлов Workplace.

```bash
python bin/pf.py core-update plan --core-root <installed-processforge> --archive <release-archive.zip> --workplace-root <workplace>
python bin/pf.py core-update apply --core-root <installed-processforge> --archive <release-archive.zip> --workplace-root <workplace> --confirm
python bin/pf.py core-update status --core-root <installed-processforge>
python bin/pf.py doctor-workplace --root <workplace>
```

Updater проверяет манифест управляемых файлов, создаёт резервные копии и
журнал операции. После публикации манифеста Core установщик применяет
запланированные операции с файлами Workplace, если они объявлены в архиве,
подходят к переходу версий и задан `--workplace-root`. Остальное обслуживание
Workplace и миграцию журналов проекта выполняйте отдельно.
Используйте `workplace-init` для первичной настройки. Если замена файлов
прервана, изучите `core-update status` и используйте `core-update repair`.
[Данные Workplace и проекта](../concepts/core-update-manifest.md)

При прерывании обновления из канала сохраните установщик и архив по путям
`CORE_INSTALLER` и `CORE_ARCHIVE`. Убедитесь, что установщик завершился,
проверьте состояние операции и при необходимости выполните
[восстановление с сохранённым ZIP](../releases/1.4.0-migration.md#3-если-замена-прервалась).

В старом публичном дистрибутиве 1.0.2 ещё нет такого updater. Для первого
управляемого перехода используется updater из распакованного целевого
дистрибутива с явными путями установленного Core и workplace. Исторический
[переход 1.0.2 → 1.1.0](../../../updates/migrations/1.1.0-stable-release.md)
описан отдельно; его утверждения о конкретной версии не гарантируют отсутствие
миграций в последующих релизах. Временные данные проекта храните под его
`.pf/tmp/`, отдельно от заменяемой установки.

## Проверьте каждый подключённый проект

После проверки Core и Workplace выполните оценку установленным CLI:

```bash
python bin/pf.py project-upgrade-check --project-root <project>
```

Команда использует установленный индекс обновлений и записывает
`.pf/artifacts/processforge-update-assessment.md`. Она не мигрирует
конфигурацию автоматически и не подтверждает перенос данных журналов.
До изменений прочитайте оценку и указания целевого релиза.

Начните с [проверки хранилищ](../releases/1.4.0-migration.md#4-проверьте-данные-существующих-проектов).
Команды импорта ниже нужны только для указанных старых форматов. Объединение
проектных баз и перенос истории выполняйте по соответствующим указаниям
диагностики. Историю Workplace проверяйте один раз, историю проектов отдельно.

Старый проект с legacy-журналами отказывает обычной записи с
`storage_migration_required`. Новый проект сразу создаёт SQL-журналы и миграции
не требует. После остановки PF и остальных писателей выполните:

```bash
python bin/pf.py journal-maintenance import --project-root <project> --workplace <workplace> --apply
python tools/migrate-storage.py --project-root <project> --workplace-root <workplace> --apply --offline-confirmed --json
```

Первая команда импортирует события и raw-hook журналы, вторая переносит
execution snapshots и закрепляет стабильные UUID поддерживаемых хранилищ.
Это отдельные операции: замена Core и обновление контекста их не выполняют.
Для продолжения прерванной второй команды повторите точные корни с
`--resume --offline-confirmed`. Сохраняйте исходные журналы, планы и backups.
Проверки, причины отказов и восстановление описаны в
[обслуживании SQLite-журналов](../concepts/sqlite-journal-maintenance.md).
Другие журналы NDJSON не становятся устаревшими только из-за формата.

После необходимых миграций обновите и проверьте текущий контекст:

```bash
python bin/pf.py project-context-refresh --project-root <project>
python bin/pf.py project-context-check --project-root <project>
python bin/pf.py doctor-project --project-root <project>
```

Существующие капсулы остаются привязаны к исходному контексту. Обновление
снимка не разрешает молча переписывать или расширять капсулы. Если требуется
передача работы, выполните её через управляемый Work. Индексы ресурсов
обновляйте по их текущему состоянию. Внутри проекта используйте
`python .pf/runtime/bin/pf.py` вместо пути launcher относительно дистрибутива.
