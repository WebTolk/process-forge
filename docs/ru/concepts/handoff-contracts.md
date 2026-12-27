# Передача и возврат результата

Пакет передачи хранится в `.pf/handoffs/<handoff-id>/`.

В пакет входят `handoff.yaml`, `handoff.md`, `input-manifest.yaml`,
`expected-output.yaml` и `return-package.yaml`. Текущий статус передачи
хранится в `handoff.yaml`. При наличии подходящего агента команда
`handoff-status` может показать `ready` без записи этого статуса в файл.

`handoff-return` проверяет каждый переданный путь к артефакту и сохраняет
список и время возврата в записи передачи и в пакете возврата. Список
может быть пустым. Пакет возврата создаётся со статусом `pending` и при
возврате получает статус `returned`. Команда `handoff-finalize` позволяет
завершить передачу в состоянии `accepted` или `in_progress` без возврата.
Тогда пакет остаётся в состоянии `pending`. Для подтверждения возврата
сверьте обе записи, включая время и порядок путей к артефактам.

Handoff state координирует Agent Director, а не Process Execution Inspector.
Inspector может сообщить, создала ли назначенная worker task runtime proof и
required outputs; он не принимает, не возвращает, не финализирует и не
маршрутизирует handoffs. См.
[Граница Director, Ledger, Inspector и Worker](director-ledger-inspector-boundary.md).
