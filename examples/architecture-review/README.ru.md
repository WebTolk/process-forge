# Архитектурное ревью 1.0.0

[English](README.md)

За две стадии рецензент проверяет архитектурное предложение по согласованным
критериям и выносит решение. Назначение `planning_only` разрешает читать
предложение и работать с артефактами ревью. Изменять продукт нельзя.

## Начните новое ревью

1. В корне проекта создайте `architecture-proposal.md`. Опишите вопрос,
   ограничения и предлагаемое решение. Сохраните этот вход неизменным до
   завершения ревью.
2. Скопируйте [определение](architecture-review.yaml) в
   `processes/custom/architecture-review.yaml` проекта. Добавьте
   `architecture-review` в список `processes.allowed` в `.pf/process-forge.yaml`.
   Сохраните остальные процессы и прежний выбор по умолчанию. Если задан
   только `process`, включите этот ID в список и укажите его в `default`.
   Если обе настройки отсутствуют, добавьте в манифест и прежний процесс.

   ```yaml
   processes:
     allowed: [task-batch-execution, architecture-review]
     default: task-batch-execution
   ```

   Перед тем как явно задать `task-batch-execution` по умолчанию, убедитесь,
   что активный профиль ресурсов предоставляет `process_coordination`,
   `repository_read`, `reporting` и `artifact_review`.
   При нескольких вариантах запуск новой Work без ID процесса возвращает
   `process_choice_required`. Поле `default` задаёт рекомендацию.
3. Проверьте [права и результаты](scope.json). В примере заключение пишут на
   английском, артефакты сохраняют в новом каталоге
   `.pf/artifacts/architecture-review/`. Для повторного ревью укажите другую
   цель и замените этот каталог во всех путях в копии файла настроек. Передайте
   копию в команду. Сохраните прежние доказательства.

Запустите команды из корня поставки PF. Подставьте пути к проекту и Workplace.
Начинайте Work только после успешного обновления контекста. Если в профиле
нет нужных возможностей, верните прежние настройки и снова обновите контекст.

```text
python bin/pf.py project-context-refresh --project-root "<project>" --workplace "<workplace>" --reason "Enable architecture review" --apply
python bin/pf.py work-start --project-root "<project>" --workplace "<workplace>" --process-id architecture-review --scope-file examples/architecture-review/scope.json --objective "Review the proposed design" --json
```

При вызове `pf.work.state` передайте путь к проекту в `project_root`, а также
полученные `run_id`, `assignment_id` и `context.id` (как `context_id`).
Проверьте закреплённую версию, капсулу, готовность,
разрешения и стадию. Перед ревью сравните контрольную сумму предложения с
суммой обязательного источника в капсуле. Если предложение изменилось,
начните новое ревью с отдельными путями. Состояние готовности само по себе
не гарантирует, что содержимое файла сохранилось.

## Зафиксируйте решение

**1. Определите рамки.** На стадии `frame-review` запишите вопрос и применимые
критерии в `review-brief.md`. Подтвердите их и передайте следующие
доказательства с исходом `completed`.

```json
[
  {"kind": "artifact", "status": "ready", "artifact_id": "review-brief", "path": ".pf/artifacts/architecture-review/review-brief.md"},
  {"kind": "gate", "gate_id": "criteria-confirmed", "status": "passed", "path": ".pf/artifacts/architecture-review/review-brief.md"}
]
```

**2. Вынесите решение.** Когда PF вернёт стадию `decide-review`, проверьте
первый документ и составьте `verdict.md`. По каждому критерию приведите
выводы, укажите замечания и обоснуйте один вердикт. Выберите `approve`,
если выполнены все критерии и нет блокирующих замечаний. Выберите
`request-changes`, если предложение требует доработки. Перед передачей
доказательств сверьте вердикт в документе с выбранным исходом.

```json
[
  {"kind": "artifact", "status": "ready", "artifact_id": "review-verdict", "path": ".pf/artifacts/architecture-review/verdict.md"},
  {"kind": "gate", "gate_id": "review-verified", "status": "passed", "path": ".pf/artifacts/architecture-review/verdict.md"}
]
```

Для каждой стадии сохраните её массив в отдельном JSON-файле в каталоге
ревью. Если вы меняли пути, исправьте их и в доказательствах. Укажите файл,
исход стадии и содержательную заметку для передачи результата.

```text
python bin/pf.py work-transition --project-root "<project>" --workplace "<workplace>" --run "<run_id>" --assignment "<assignment_id>" --context-id "<context.id>" --outcome "<outcome>" --evidence-file "<evidence.json>" --notes "<handoff>" --json
```

Оба решения завершают ревью с `run_completed`. Сверьте `stage_history[-1].outcome`
в выбранном назначении с заключением. Ответ `pf.work.state` не содержит
истории стадий. PF допускает доказательства
без пути. Указывайте путь, чтобы PF проверил наличие файла и записал его
контрольную сумму. Содержание оценивает рецензент.
Подробнее о [доказательствах и повторах](../../docs/ru/concepts/declarative-process-execution.md).
