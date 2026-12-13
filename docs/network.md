# Распределённая и удалённая работа

Укажите в паспорте `tracker.url`, `tracker.workspace`, `tracker.project` (UUID), `repository.url` (Git HTTPS), `repository.api_url`, `repository.repository` (owner/name) и `repository.approval_ref` (полная ссылка на защищённую ветку). Сверьте их с независимыми [настройками процесса](adapters.md), включая `SIMPLE_PM_GITEA_APPROVAL_REF` и `SIMPLE_PM_OWNER_ACTORS`. Для Git используйте штатный менеджер учётных данных. Проверьте состояния и метки до запуска.

Добавьте UUID задачи в `plane_item`. Зафиксируйте план и задания одним коммитом в истории ветки утверждения. После решения владельца создайте документ командой `python -m simple_pm approve plans/demo.yaml --actor owner --confirm DEMO@1 --revision FULL_SHA` и разместите её JSON-вывод в защищённой ветке, например как `approvals/demo.json`. Право записи ветки должно принадлежать утверждающим лицам. Команда не создаёт и не отправляет коммиты.

Запишите явное решение владельца из чата или Plane в документе утверждения. По запросу владельца можно вручную дать ссылку на черновик в Plane. После записи утверждения выполните `python -m simple_pm network publish tasks/demo.yaml --approval approvals/demo.json --actor owner --revision FULL_SHA --request-id publish-01`. Карточка получает ссылки на точную версию и утверждение и переходит в Approved / Ready без запуска.

```text
python -m simple_pm network start tasks/demo.yaml --approval approvals/demo.json --actor dev --revision FULL_SHA --request-id start-01 --client codex --role developer
python -m simple_pm network transfer tasks/demo.yaml --approval approvals/demo.json --actor dev --revision HANDOFF_SHA --request-id transfer-01 --run start-01 --recipient qa --result exchanges/handoff.yaml --client codex
python -m simple_pm network start tasks/demo.yaml --approval approvals/demo.json --actor qa --revision HANDOFF_SHA --request-id check-01 --client opencode --role tester
python -m simple_pm network finish tasks/demo.yaml --approval approvals/demo.json --actor qa --revision REPORT_SHA --request-id finish-01 --run check-01 --result exchanges/result.yaml --checked-revision CODE_SHA --client opencode --role tester
```

Пример разбит на четыре команды. Между ними есть работа исполнителей. Все значения с суффиксом `_SHA` замените полными идентификаторами уже опубликованных коммитов, пути — путями внутри Git. После первой команды разработчик сохраняет код и документ передачи с полями `summary`, `next_step` и `exports`. Получатель во второй копии выполняет третью команду с SHA передачи. До четвёртой команды он проверяет код и сохраняет протокол. Протокол содержит `reviewer` со значением `qa`, логическое `passed: true`, `verified_revision` со значением SHA кода и категории `exports`. При предложенном запросе на слияние передайте в `finish` также `--pr NUM`. SQLite при передаче между копиями не используется. В режиме remote самопроверка требует `remote_self_check: true` в утверждённом паспорте.

После явной ручной приёмки в Plane пример завершается командой `python -m simple_pm network accept tasks/demo.yaml --approval approvals/demo.json --actor owner --revision REPORT_SHA --request-id accept-01`. При возврате используйте `return` и отдельный ID. Для других вариантов см. [условия приёмки](workflows.md).

Укажите разрешённые имена владельцев в `SIMPLE_PM_OWNER_ACTORS` через запятую. В режиме `manual_plane` сначала запишите решение владельца в Plane, затем вызовите `accept` или `return` с SHA проверенного пакета. Для `confirmed_merge` передайте `--pr` и настройте `allowed_merger_ids`. После сбоя синхронизации повторите тот же запрос и ID. При обнаружении конфликтующего состояния сверьте карточку и последний удалённый журнал.

Перед отправкой файлов в Git соблюдайте политику обмена. Проверка категорий в Simple PM действует при регистрации передачи и результата. Она не заменяет ограничения записи репозитория.
