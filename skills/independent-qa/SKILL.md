---
name: independent-qa
description: Проверяет точную ревизию и оформляет протокол приёмочных проверок.
---

# independent-qa

## Вход

Задание, SHA изменений, критерии и доступ к тестовой среде.

## Действия

Команды Simple PM ниже запускайте как `python -m simple_pm --root ROOT КОМАНДА`. Имена прописными обозначают реальные пути и идентификаторы.

1. Получите задание от разработчика и сверьте точный SHA. В сетевом режиме начните собственный запуск командой `network start TASK --approval APPROVAL --actor TESTER --revision INPUT_SHA --request-id UUID --client CLIENT --role tester`. CLIENT принимает `codex` или `opencode`. Для локальной передачи начните `start TASK --actor TESTER --revision INPUT_SHA --request-id UUID --role tester`. При явно разрешённой самопроверке в режиме remote продолжайте уже активный запуск и обозначьте отсутствие независимого тестирования в протоколе.
2. Выполните проверки по профилю проекта. Сохраните команды, фактический результат, статус каждого критерия и проверенный SHA.
3. Если есть сбой, подготовьте воспроизведение и передайте работу обратно разработчику по навыку task-handoff. Команду `finish` при сбое не вызывайте.
4. После успешной проверки сохраните YAML протокола. Для сетевого режима вызовите `network finish TASK --approval APPROVAL --actor TESTER --revision RESULT_SHA --request-id NEW_UUID --run RUN --result RESULT --checked-revision CHECKED_SHA --client CLIENT --role tester`. RESULT_SHA содержит протокол, CHECKED_SHA указывает на проверенный код. В локальном режиме используйте `finish TASK RESULT --actor TESTER --run RUN`.

## Проверяемый результат

Протокол с режимом проверки, SHA и перечисленными дефектами. При расхождении ревизий остановите подачу.

## Пример

Если CSV в другой кодировке вызывает сбой, приложите синтетический вход и команду воспроизведения.
