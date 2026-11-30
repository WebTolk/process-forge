# PF Runtime MCP facade

Для просмотра состояния существующего сервиса рабочего места доступен
[локальный терминальный монитор Runtime](runtime-monitor.md).

Точные идентификаторы Work/контекста, проверка материала и текущего доступа
описаны в [чтении ресурсов Work](work-resources.md).

Карта загруженных CLI/MCP-операций, точные параметры и дополнительные нативные
операции воркеров и сессий описаны в [карте действий](action-discovery.md).

Уровни детализации, защиту данных и локальный экспорт описывает
[контракт диагностики](diagnostics.md). Stdout MCP содержит только JSON-RPC.

`tools/pf_runtime/mcp_server.py` обслуживает MCP по stdio. Процессом
владеет host (MCP-клиент), который запускает Python и управляет потоками ввода
и вывода. Сервер не регистрируется как Windows scheduled task или фоновая служба.

**pf-app-server** — служба Runtime для координации Work и настроенных проходов
Director и Inspector.
Контекст Garage и управляемая Work не требуют работающего app-server.
В Forge stdio-фасад передаёт запросы этой существующей службе, которая исполняет
их на своём загруженном Core. При недоступном Runtime возвращается ошибка
backend, без перехода на локальный Core. См.
[MCP-соединения и обновление Core](mcp-updates.md), [Garage Core](garage-core.md) и
[требования](../requirements.md).

## Справка по реализации: транспорт stdio

При запуске сервер задаёт UTF-8 для стандартных текстовых stdin и stdout
независимо от локали и `PYTHONIOENCODING`. Уже настроенные на UTF-8 потоки
сохраняют кодировку, в том числе входной поток, который читали до запуска.
Кодовые точки Unicode-путей сохраняются: имена файлов не транслитерируются
и не нормализуются. Встроенные текстовые потоки без `reconfigure` сохраняют
поведение и принадлежность. Входной поток с другой кодировкой нужно настроить
до чтения; предоставленный `reconfigure` должен принимать стандартные именованные
аргументы `encoding` и `errors`. Ошибки настройки передаются вызывающему коду.

Транспорт проверяет структуру JSON-RPC 2.0 и объявленную схему аргументов
инструмента до выполнения запроса. Ошибки разбора JSON, структуры запроса и
параметров имеют разные коды. Уведомления не создают ответов, в том числе при
ошибке выполнения; явно заданный `id: null` остаётся запросом.

## Инструменты проекта и Work

Для чтения контекста проекта можно передать `project_root`. При обращении к
известной Work передавайте вместе `run_id`, `assignment_id` и `context_id`.
Для поиска незавершённой Work используйте `pf.continuation.status`, для её
точного возобновления — `pf.continuation.resume`. Для чтения данных сессии нужна
её привязка в Ledger через `--session`, `PF_MCP_SESSION_ID` или `session_id`.
Те же правила действуют при обработке запроса в Forge. [Выбор Work](work-continuation.md)

Инициализация использует ту же службу ядра, что и CLI. Если проект наследует
режим `organized` от Workplace или явно выбирает его, применение плана
готовит конфигурацию поддерживаемых хуков.
[Настройка и поддерживаемые клиенты](../guides/forge-init-hooks.md)

Доступные tools: `pf.context`, `pf.project_state`,
`pf.project_initialization.status`, `pf.project_initialization.initialize`,
`pf.project_initialization.repair`, `pf.work_state`, `pf.work.state`,
`pf.work.start`, `pf.work.transition`, `pf.work.search`, `pf.work.resolve`,
`pf.continuation.create`, `pf.continuation.status`, `pf.continuation.resume`,
`pf.work.cancel`,
`pf.resolve`, `pf.search`, `pf.workplace_state`, `pf.session_context`,
`pf.session_chat` и `pf.session_activity`.

Дополнительные `pf.actions.*`, `pf.runtime_driver.*`, `pf.worker.*`,
`pf.session.heartbeat` и `pf.chat.record` описаны в [карте действий](action-discovery.md).
Фактический список инструментов подключённого MCP возвращает `tools/list`.
`pf.actions.list` и `pf.actions.describe` показывают контракт действия и
предварительную применимость. Рабочий маршрут повторно проверяет разрешения
при выполнении.

`pf.context`, `pf.project_state`, `pf.project_initialization.status`,
`pf.work_state`, `pf.work.state`, `pf.resolve` и `pf.search` являются Garage
read-операциями и могут работать от `project_root`. `pf.work.start` и
`pf.work.transition` являются Garage-scoped governed mutations и также могут
работать от `project_root`. Для `pf.workplace_state` и трёх инструментов
`pf.session_*` нужна существующая Ledger-сессия, даже если передан
`project_root`. Инструменты сессии возвращают ограниченные представления.

`pf.resolve` читает metadata выбранного ресурса из resolved context текущего
проекта, а не заставляет агента искать workplace или угадывать приватные пути.
`pf.search` ищет только по fresh snapshot-authorized local corpus и не
переходит к workspace или web scan.

`pf.project_initialization.initialize` и `pf.project_initialization.repair` —
governed maintenance actions. Они используют тот же Core service, что CLI
onboarding/repair. Для записи нужна существующая Ledger-сессия, привязанная к
этому проекту, и точное JSON-значение `apply: true`. При отсутствии этого
значения возвращается `apply_required`.

`pf.work.start` — предпочтительный переход от Garage-понимания к governed work.
Агент передаёт непустой `objective` и при необходимости явный `process_id`.
Если допустим один процесс, PF выбирает его. При нескольких допустимых
процессах без явного выбора PF возвращает `process_choice_required` с
кандидатами: выберите предложенный id и повторите start с `process_id`.
`default` — рекомендация, а не автоматический выбор. Уже начатый Work
сохраняет закреплённый процесс; повторный start не переключает его.

ProcessForge закрепляет определение процесса, выбирает начальную стадию и
создаёт или переиспользует Run и Assignment. Для возобновления по точным
идентификаторам используйте инструменты продолжения. Далее агент вызывает
`pf.work.state` и `pf.work.transition(outcome, evidence, notes)` до
`run_completed`. Следующая стадия не является входным параметром агента.
Session id может связать telemetry, но сам факт session не меняет
`mode: garage` на `mode: forge`.

Session-scoped failures возвращают стабильные machine-readable error codes. Для
`missing_session` payload также содержит ограниченный remediation object:
использовать Garage tools, если операция не требует Ledger session, либо
попросить оператора проверить настроенную host-интеграцию перед повторным
вызовом Forge-only tool. Обычный проектный агент не должен устанавливать hooks
или запускать Runtime как способ исправления. Ручной `session-start` остаётся
операторской диагностикой и не должен создавать вымышленные production session
ids.

Для разрешенного результата `pf.search` поле `local_path` является приватным
runtime navigation value. Оно не записывается в public snapshot, capsules,
reports или registries. Значение выдается только после snapshot authorization,
fresh-snapshot validation, path-ref containment и проверки, что файл принадлежит
authorized root результата.

`pf.work.search` и `pf.work.resolve` дополнительно требуют точные `run_id`,
`assignment_id` и `context_id`. Они пересекают закреплённые разрешения с текущими
правами проекта и ограничениями стадии. См. [ресурсы Work](work-resources.md).
Старые капсулы при этом не обновляются автоматически.

После повторного подключения сверяйте Run/Assignment/context с сохранённой
передачей работы. Общий выбор текущей Work после завершения может указать на
другой незавершённый Run. Идентификатор сессии не заменяет идентификаторы Work.

Перечень инструментов здесь описывает текущий исходный код. Установленный MCP
может предлагать более ранний набор: проверяйте объявленные инструменты и
происхождение запущенной сборки. Тесты исходного сервера, новое соединение с
установленным сервером и вызовы через реальное подключение приложения —
разные уровни свидетельств.

`pf.work_state` возвращает сводку совместимости с полями `project`, `work`,
`context` и `session`. `pf.work.state` с точными идентификаторами возвращает
текущий этап, готовность, обязательства и требования к свидетельствам Work.
PF выводит это состояние из канонических Run и Assignment и закреплённого процесса.

MCP не является API приёма хуков и не раскрывает их сырые данные.
`pf.session_chat` показывает только trusted redacted private transcript для той
же сессии Ledger. См. [чтение данных сессии](session-reads.md) и
[Hooks и события](hooks-events.md).

Укажите команду Python и аргументы в настройках MCP-клиента. После
переподключения проверьте список инструментов. [Подключение клиента](../getting-started/runtime-autostart.md#подключение-mcp-клиента-по-stdio)

Для оператора доступны `pf server` и `python bin/pf-server.py`: start, run,
status, stop, restart. Защищённая остановка требует свободных работников,
запросов и планировщика, а также поддержки текущим владельцем; `--force` явно
обходит эту проверку. Status использует ограниченную проекцию
[монитора](runtime-monitor.md) без записи. Команды управляют workplace Runtime;
обновление файлов Core не перезагружает MCP stdio, которым владеет хост.

## Справка по реализации: тело HTTP-запроса Runtime

Существующий локальный HTTP-адаптер Runtime принимает в POST JSON-объект
размером не более 1 МиБ в байтах. `Content-Length` должен содержать десятичные
цифры ASCII; пробелы по краям допустимы. Отсутствующая, пустая или нулевая
длина сохраняет прежнее поведение — пустой объект. Некорректная или чрезмерная
длина отклоняется до чтения; короткое тело — до разбора JSON и вызова обработчика.
JSON-числа должны оставаться конечными после преобразования во float:
`NaN`, `Infinity`, `-Infinity` и переполнение отклоняются, в том числе во
вложенных значениях. Конечные числа, целые и строки сохраняют обычную семантику JSON.

Эти отказы используют существующий ответ HTTP 400. Причины ошибок:
`invalid Content-Length`, `incomplete request body` и
`request JSON numbers must be finite`; прежние сообщения о превышении размера
и JSON, отличном от объекта, сохранены. Проверки bearer и остановки предшествуют
чтению тела. Команда `python tools/smoke_runtime_http_body.py` выполняет проверки
с инертными потоками и изолированным HTTP-сервером; это не приёмка установленного Runtime.
