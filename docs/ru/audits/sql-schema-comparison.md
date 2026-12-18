# Как Joomla и Laravel обновляют схемы

[English](../../audits/sql-schema-comparison.md) · [Решение для PF](sql-schema-migrations.md) · [Карта PF](sql-schema-inventory.md)

Разбор для [#236](https://github.com/WebTolk/process-forge/issues/236).
Поведение сторонних продуктов проверено по исходникам и документации.
Практический опыт проведён только на SQLite и описан в решении.

## Joomla 6.1.2

Сопоставлены [исходники 6.1.2](https://github.com/joomla/joomla-cms/tree/c623e73b17c749f4644cb5634f59ca683b69d17b)
и [правила манифеста расширения](https://manual.joomla.org/docs/building-extensions/install-update/installation/manifest/).
Установка CMS и установка расширения используют разные точки входа.

1. При установке CMS [контроллер](https://github.com/joomla/joomla-cms/blob/c623e73b17c749f4644cb5634f59ca683b69d17b/installation/src/Controller/InstallationController.php#L153-L190) выбирает
   `base`, `supports` и `extensions`. [DatabaseModel](https://github.com/joomla/joomla-cms/blob/c623e73b17c749f4644cb5634f59ca683b69d17b/installation/src/Model/DatabaseModel.php#L295-L318) находит
   `installation/sql/<сервер>/<имя>.sql`, [разбирает и выполняет запросы](https://github.com/joomla/joomla-cms/blob/c623e73b17c749f4644cb5634f59ca683b69d17b/installation/src/Model/DatabaseModel.php#L406-L441).
   Затем [ConfigurationModel](https://github.com/joomla/joomla-cms/blob/c623e73b17c749f4644cb5634f59ca683b69d17b/installation/src/Model/ConfigurationModel.php#L81-L124) берёт наибольшую версию
   из каталога обновлений `com_admin` для этого сервера, находит ID
   `files_joomla` и добавляет запись в `#__schemas`. Пустой набор здесь
   прерывает настройку. Проигрывать старые изменения поверх полной схемы
   не нужно.
2. При установке расширения [InstallerAdapter](https://github.com/joomla/joomla-cms/blob/c623e73b17c749f4644cb5634f59ca683b69d17b/libraries/src/Installer/InstallerAdapter.php#L464-L480) выполняет SQL
   установки. [При наличии секции обновлений](https://github.com/joomla/joomla-cms/blob/c623e73b17c749f4644cb5634f59ca683b69d17b/libraries/src/Installer/InstallerAdapter.php#L821-L843) он вызывает
   [setSchemaVersion](https://github.com/joomla/joomla-cms/blob/c623e73b17c749f4644cb5634f59ca683b69d17b/libraries/src/Installer/Installer.php#L1164-L1212). Для подходящего `schemapath` метод
   сортирует имена без `.sql` через `version_compare`, удаляет прежнюю запись
   и записывает последнюю версию. Руководство описывает отсутствие записи
   при отсутствии файлов. В этой версии метода для объявленного пустого
   каталога нет отдельной проверки перед `end($files)`. Не следует полагаться
   на этот случай как на безопасную инициализацию.
3. При обновлении CMS [finaliseUpgrade](https://github.com/joomla/joomla-cms/blob/c623e73b17c749f4644cb5634f59ca683b69d17b/administrator/components/com_joomlaupdate/src/Model/UpdateModel.php#L928-L954) открывает
   [joomla.xml](https://github.com/joomla/joomla-cms/blob/c623e73b17c749f4644cb5634f59ca683b69d17b/administrator/manifests/files/joomla.xml#L9-L20) и задаёт корень. [Вызов установщика](https://github.com/joomla/joomla-cms/blob/c623e73b17c749f4644cb5634f59ca683b69d17b/administrator/components/com_joomlaupdate/src/Model/UpdateModel.php#L1064-L1075)
   передаёт `update/schemas` и ID расширения. В манифесте указаны отдельные
   каталоги для MySQL и PostgreSQL. [parseSchemaUpdates](https://github.com/joomla/joomla-cms/blob/c623e73b17c749f4644cb5634f59ca683b69d17b/libraries/src/Installer/Installer.php#L1226-L1318)
   выбирает каталог драйвера, сортирует версии и читает `version_id` по
   `extension_id`. При пустом результате берёт `0.0.0` и готовит вставку.
   При исключении чтения `ExecutionFailureException` исходная версия тоже
   `0.0.0`, но флаг обновления существующей записи сохраняется.
   При отсутствии каталога для драйвера в манифесте или отсутствии файлов
   метод возвращает ноль.
4. Для каждой более новой версии [цикл](https://github.com/joomla/joomla-cms/blob/c623e73b17c749f4644cb5634f59ca683b69d17b/libraries/src/Installer/Installer.php#L1302-L1364) читает файл,
   разбирает его через `splitSql` и выполняет операторы по очереди.
   Ошибка чтения или обычная ошибка SQL возвращает `false`. Исключение
   составляет оператор с явным маркером `CAN FAIL`. Только после файла
   [updateSchemaTable](https://github.com/joomla/joomla-cms/blob/c623e73b17c749f4644cb5634f59ca683b69d17b/libraries/src/Installer/Installer.php#L1379-L1417) меняет запись или вставляет её.
   Если второй файл остановился на третьем операторе, отметка первого
   сохраняется. Эффекты первых двух операторов второго файла могли
   сохраниться. Повтор начнёт этот файл сначала. Метод не объединяет все
   операторы и отметку в одну транзакцию.

Версия продукта здесь 6.1.2, старший [файл MySQL](https://github.com/joomla/joomla-cms/blob/c623e73b17c749f4644cb5634f59ca683b69d17b/administrator/components/com_admin/sql/updates/mysql/6.1.0-2026-03-13.sql#L1-L11)
имеет версию `6.1.0-2026-03-13` и меняет данные. Условие отбора использует
[сравнение версий PHP](https://www.php.net/manual/en/function.version-compare.php).
Номер выпуска и версия схемы имеют разный смысл.

## Laravel 13

Использованы [framework 13.x](https://github.com/laravel/framework/tree/3add6c500f8620159d74c6b0132cbdf32b832685)
и [шаблон приложения](https://github.com/laravel/laravel/blob/238e7861b16b8ee97a20488fc239e4c614e2793e/composer.json#L34-L65). Например, после получения исходников
оператор запускает `composer run setup`. Скрипт ставит зависимости, при
необходимости создаёт `.env`, генерирует ключ и вызывает
`php artisan migrate --force`. [Настройки подключения](https://github.com/laravel/laravel/blob/238e7861b16b8ee97a20488fc239e4c614e2793e/config/database.php#L19-L40)
берутся из окружения с SQLite по умолчанию. Выбор соединения предшествует
проверке репозитория. Подключение может открыться при первом запросе.
При создании проекта отдельный сценарий создаёт файл SQLite и запускает
`migrate --graceful`. Для уже развёрнутого приложения команду вызывает
ответственный за развёртывание после подготовки окружения и доступа к БД.

1. [MigrateCommand](https://github.com/laravel/framework/blob/3add6c500f8620159d74c6b0132cbdf32b832685/src/Illuminate/Database/Console/Migrations/MigrateCommand.php#L82-L158) проверяет подтверждение, выбирает
   соединение через `usingConnection`, вызывает `prepareDatabase` и при
   отсутствии таблицы учёта запускает `migrate:install`. Если миграции ещё
   не записаны и выключен `--pretend`, [загрузчик](https://github.com/laravel/framework/blob/3add6c500f8620159d74c6b0132cbdf32b832685/src/Illuminate/Database/Console/Migrations/MigrateCommand.php#L293-L325) ищет дамп
   схемы соединения. При подходящем файле он удаляет пустой репозиторий
   перед загрузкой. Далее выполняются оставшиеся миграции, если не задан
   `--schema-only`. Для некоторых отсутствующих баз предусмотрена
   [отдельная ветвь создания](https://github.com/laravel/framework/blob/3add6c500f8620159d74c6b0132cbdf32b832685/src/Illuminate/Database/Console/Migrations/MigrateCommand.php#L165-L230).
2. [Migrator](https://github.com/laravel/framework/blob/3add6c500f8620159d74c6b0132cbdf32b832685/src/Illuminate/Database/Migrations/Migrator.php#L132-L182) получает [файлы по имени](https://github.com/laravel/framework/blob/3add6c500f8620159d74c6b0132cbdf32b832685/src/Illuminate/Database/Migrations/Migrator.php#L607-L617),
   сортирует ключи, в `pendingMigrations` исключает имена из
   [getRan](https://github.com/laravel/framework/blob/3add6c500f8620159d74c6b0132cbdf32b832685/src/Illuminate/Database/Migrations/DatabaseMigrationRepository.php#L40-L46) и явного списка пропуска, загружает файлы.
   [runPending](https://github.com/laravel/framework/blob/3add6c500f8620159d74c6b0132cbdf32b832685/src/Illuminate/Database/Migrations/Migrator.php#L191-L228) выбирает следующий номер группы.
   В режиме `--step` он увеличивается после каждого прохода цикла.
3. [runUp](https://github.com/laravel/framework/blob/3add6c500f8620159d74c6b0132cbdf32b832685/src/Illuminate/Database/Migrations/Migrator.php#L241-L270) загружает PHP-миграцию. В режиме имитации
   или при `shouldRun() == false` запись о применении не появляется.
   В обычном случае [вызывается метод](https://github.com/laravel/framework/blob/3add6c500f8620159d74c6b0132cbdf32b832685/src/Illuminate/Database/Migrations/Migrator.php#L530-L541) `up()`, например
   [создание таблиц пользователей](https://github.com/laravel/laravel/blob/238e7861b16b8ee97a20488fc239e4c614e2793e/database/migrations/0001_01_01_000000_create_users_table.php#L12-L35).
   [Транзакция](https://github.com/laravel/framework/blob/3add6c500f8620159d74c6b0132cbdf32b832685/src/Illuminate/Database/Migrations/Migrator.php#L444-L468) охватывает вызов при поддержке
   со стороны грамматики и включённом [withinTransaction](https://github.com/laravel/framework/blob/3add6c500f8620159d74c6b0132cbdf32b832685/src/Illuminate/Database/Migrations/Migration.php#L12-L21).
   [Базовая грамматика](https://github.com/laravel/framework/blob/3add6c500f8620159d74c6b0132cbdf32b832685/src/Illuminate/Database/Schema/Grammars/Grammar.php#L30-L38) отключает это свойство,
   [PostgreSQL](https://github.com/laravel/framework/blob/3add6c500f8620159d74c6b0132cbdf32b832685/src/Illuminate/Database/Schema/Grammars/PostgresGrammar.php#L20-L29) включает.
4. После возврата из вызова [репозиторий](https://github.com/laravel/framework/blob/3add6c500f8620159d74c6b0132cbdf32b832685/src/Illuminate/Database/Migrations/DatabaseMigrationRepository.php#L112-L139) сохраняет
   имя и номер группы. Если транзакция миграции уже зафиксирована, а
   процесс завершился до записи имени, следующий запуск снова выберет
   этот файл. Номер группы сам по себе не доказывает состояние таблиц.

[Документация](https://laravel.com/docs/13.x/migrations) описывает дамп и
`--isolated`. Нужен общий кэш с атомарной блокировкой.
[Команда](https://github.com/laravel/framework/blob/3add6c500f8620159d74c6b0132cbdf32b832685/src/Illuminate/Console/Command.php#L279-L304) при занятой [блокировке](https://github.com/laravel/framework/blob/3add6c500f8620159d74c6b0132cbdf32b832685/src/Illuminate/Console/CacheCommandMutex.php#L43-L61)
может выйти с кодом успеха без исполнения. В режиме `--graceful` даже
перехваченное исключение может стать предупреждением с кодом 0.
Проверять надо целевую БД.

## Что заимствовать для PF

| Механизм | Решение и причина |
|---|---|
| Каталог для диалекта Joomla | Принять. Другой диалект не должен попадать исполнителю SQLite. |
| Полная схема Joomla и дамп Laravel | Адаптировать. Нужна проверенная базовая версия с доказанным покрытием шагов. Случайный дамп рабочей базы может содержать частные данные. |
| Версия из имени и значение по умолчанию при потере строки | Отклонить. Отсутствие записи не объясняет происхождения таблиц. Нужны привязка, отпечаток и явная цепочка переходов. |
| Сортировка и отбор ожидающих шагов | Адаптировать. Номер шага и зависимости задаёт подписанный или иным образом доверенный манифест. Сортировка файлов не решает коллизии. |
| Журнал имён и групп | Адаптировать. Принимать шаг только вместе с проверкой результата и хешами. Группа полезна для диагностики. |
| Произвольный PHP, пропуск обязательного шага, игнорирование ошибок | Отклонить. Нужны воспроизводимые ограниченные операции и явный отказ при невозможности достичь цели. |
| Отдельная команда, исключение конкурентов, учёт транзакций | Адаптировать. Нужны резервация конкретной БД, совместимость писателей и проверка после повторного открытия. Код выхода не заменяет эти факты. |

## Чему можно доверять после сбоя

Только SQLite используется PF в рассмотренных ревизиях. Другие строки
описывают ограничения возможных будущих драйверов.

| СУБД и версия | Граница фиксации и способ проверки |
|---|---|
| SQLite [3.45.1](https://www.sqlite.org/releaselog/3_45_1.html) в опыте | [BEGIN IMMEDIATE](https://www.sqlite.org/lang_transaction.html) занимает единственное место писателя или получает `SQLITE_BUSY`. Обычные DDL, проверку и отметку одной базы можно зафиксировать вместе. [В WAL](https://www.sqlite.org/lang_attach.html) после сбоя нельзя рассчитывать на общую фиксацию нескольких файлов. Проверять каждый файл при повторном открытии. |
| MySQL 8.4, InnoDB | [Implicit commit](https://dev.mysql.com/doc/refman/8.4/en/implicit-commit.html) завершает транзакцию перед обычным DDL и обычно после. [Атомарность поддерживаемого DDL](https://dev.mysql.com/doc/refman/8.4/en/atomic-ddl.html) относится к одной операции. Следующая запись шага фиксируется отдельно. `CREATE/DROP TEMPORARY TABLE` не вызывает такую фиксацию, но и не отменяется обычным rollback. На `ALTER TABLE` исключение не распространяется. Требуется сверка каждого объекта. |
| MariaDB 11.4 | [Собственные правила](https://mariadb.com/docs/server/reference/sql-statements/transactions/sql-statements-that-cause-an-implicit-commit) фиксируют предыдущую работу даже при ошибке DDL. Исключения для создания и удаления временной таблицы не распространяются на её `TRUNCATE`. [Устойчивость после сбоя](https://mariadb.com/docs/server/reference/sql-statements/data-definition/atomic-ddl) с 10.6.1 зависит от операции. Например, в 11.4 нельзя считать `CREATE OR REPLACE TABLE` атомарной заменой. Проверять старый и новый объект до повтора. |
| PostgreSQL 18 | Обычный `CREATE INDEX` можно объединить с отметкой в [транзакции](https://www.postgresql.org/docs/18/tutorial-transactions.html). [CREATE INDEX CONCURRENTLY](https://www.postgresql.org/docs/18/sql-createindex.html#SQL-CREATEINDEX-CONCURRENTLY) выполняется вне такого блока, использует несколько транзакций и два прохода. При отказе возможен невалидный индекс с затратами на обновление, а иногда и проверкой уникальности. Проверить определение и валидность, затем отдельно согласовать удаление и повтор или конкурентную перестройку. |

Для [перестройки SQLite](https://www.sqlite.org/lang_altertable.html#making_other_kinds_of_table_schema_changes)
сохранить определения зависимых объектов, подготовить новую таблицу,
скопировать проверенные строки, удалить старую, переименовать новую,
восстановить индексы, триггеры и представления. Если требуется отключение
[внешних ключей](https://www.sqlite.org/foreignkeys.html), сделать это до
транзакции на выделенном соединении, проверить результат
`foreign_key_check` до фиксации и восстановить режим после завершения
или отката. Изменение настройки внутри транзакции не действует.
Проверка строк и сохранности данных при такой перестройке обязательна.

В опыте не моделировалась гонка записи с контрольной точкой WAL.
[SQLite описывает отдельный дефект](https://www.sqlite.org/wal.html#the_wal_reset_bug),
исправленный в 3.51.3 и отдельных более ранних ветках. Перед внедрением
нужно проверить сборку, наличие исправления и режим конкурентного доступа.
