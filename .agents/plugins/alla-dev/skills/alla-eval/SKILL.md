---
name: alla-eval
description: >-
  Workflow for working with the offline evaluation corpus in tests/eval/
  (clustering, log extraction, signatures, retry linking, task data, baseline.json,
  and holdout discipline). Use when modifying alla_core or alla_skill_lib data
  preparation, reading run_eval.py metrics, updating baseline.json, recording
  cassettes, or handling a holdout view/rotation. Do not use for live Qwen Code
  stand runs (use skill-evaluation instead).
---

# Эталон точности `tests/eval/`

`tests/eval/` проверяет офлайн-качество `prepare` (сбор, извлечение логов, кластеризация, сигнатуры, повторы, данные заданий) без вызова LLM. Полные детали и история сценариев — в `tests/eval/README.md`.

## Повседневный цикл (только `dev`)

1. Прогоняй `dev`-корпус без `--set`:
   ```bash
   .venv/bin/python tests/eval/run_eval.py --details
   ```
   - `big_launch` (320 падений) включается только с `--heavy` или `--case big_launch` (и всегда в `--write-baseline` и `test_eval_quality.py`). Сравнивая итоговые `precision` / `recall`, всегда уточняй: с `--heavy` или без.
2. Проверяй регрессию по обоим наборам через pytest (зелёный прогон **не считается** просмотром holdout):
   ```bash
   .venv/bin/python -m pytest tests/test_eval_quality.py tests/test_eval_corpus.py
   ```
3. Ключевые метрики, которые нельзя ухудшать без осознанного решения:
   - `precision` (ошибочные склейки, допуск `<= 0.001`),
   - `recall` (дробление, допуск `<= 0.001`),
   - `скрыто` (группы без видимого представителя/лога в задании),
   - `потеря док.` (пропавшие строки `evidence`),
   - `signature_shared_wrong` и `kb_auto_wrong` (ложные точные совпадения БЗ / авто-разбора),
   - лишние связи повторов и потерянные `passed_after_retry`.
   - `gates`, `near_pairs` и `signature_log_unstable` — диагностические счётчики (без направления «хуже», помогают понять, какой gate сдвинулся).

## Дисциплина `holdout` (строго)

- **Никогда не открывай** `tests/eval/corpus_holdout.py` и раздел `holdout` в `tests/eval/baseline.json` при разработке алгоритма. Не цитируй holdout-сценарии в `.claude/rules/`, `README.md` и планах.
- **Просмотром считается всё сверх зелёного `test_eval_quality`:** вывод `run_eval.py --set holdout|all`, запись baseline holdout, разбор упавшего `test_eval_quality` по holdout-сценарию, чтение `corpus_holdout.py` или раздела `holdout` в `baseline.json`.
- **Когда смотреть:** не чаще одного раза на этап (PR), после того как решения по `dev` уже приняты.
- **Если найдена ошибка в holdout:** не чини алгоритм по holdout — воспроизведи класс ошибки новым сценарием в `corpus_dev.py` со своими текстами и чини по `dev`.
- **Журнал (`tests/eval/holdout_journal.md`):** каждый просмотр или изменение holdout/его baseline требует записи (дата, коммит, кто, что было видно, зачем, повлияло ли на решение) с отпечатками:
  ```bash
  .venv/bin/python tests/eval/journal.py
  ```
  `tests/test_eval_corpus.py` проверяет совпадение отпечатков последней записи с текущим корпусом и разделом `holdout`.
- **Ротация:** после 3 просмотров (не считая создания) или сразу после решения, принятого по результату holdout, перенести holdout в `dev`, а новый написать по `tests/eval/holdout_brief.md` без знания алгоритма и `dev`-сценариев.

## Обновление `baseline.json`

- **Dev — в том же коммите с правкой алгоритма:**
  ```bash
  .venv/bin/python tests/eval/run_eval.py --write-baseline
  ```
  Фиксируй не только осознанное ухудшение, но и улучшение (иначе следующий откат его не поймает). Изменение цифр укажи в сообщении коммита.
- **Holdout — всегда отдельным коммитом** вместе с записью в `tests/eval/holdout_journal.md`:
  ```bash
  .venv/bin/python tests/eval/run_eval.py --write-baseline --set holdout
  ```

## Кассеты реальных прогонов

- Запись: `.venv/bin/python tests/eval/record.py <launch_id> <новая_папка_вне_git>` (TestOps только на чтение, токены не пишутся).
- Кассеты содержат реальные тексты/логи — **держать строго вне git** и не передавать наружу.
- Наружу можно показывать только числовую сводку `run_eval.py --cassette <dir>` (или `clustering.gates` из `run.json`).
