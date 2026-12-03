---
name: alla-release
description: >-
  Runbook for updating locked Python dependencies (requirements*.in/txt via uv),
  bumping qwen-extension.json version or workspace.RUN_SCHEMA, writing
  RELEASE_NOTES.md, and running the offline setup/install smoke script for
  allure-alla-extension. Use when touching dependencies, release notes, run
  directory schema, or preparing a user-facing release of alla.
---

# Зависимости и выпуск `allure-alla-extension`

Используй этот чек-лист при обновлении зависимостей, несовместимом изменении формата папки разбора или подготовке пользовательских изменений расширения.

## 1. Обновление зависимостей (`requirements*.txt`)

Lock-файлы `requirements.txt` (runtime) и `requirements-dev.txt` (dev/CI) содержат точные версии `==` и хеши всех колёс; **вручную их не правят**.

1. Обнови диапазоны в `requirements.in` и/или `requirements-dev.in` (`ruff` и `mypy` закреплены точными версиями — при обновлении сразу исправляй их новые замечания).
2. Выбери дату `--exclude-newer` не новее 3 дней назад (`YYYY-MM-DD`) и пересобери оба lock-файла из корня репозитория одной датой:
   ```bash
   uv pip compile requirements.in --universal --python-version 3.11 --generate-hashes --only-binary :all: --exclude-newer <YYYY-MM-DD> -o requirements.txt
   uv pip compile requirements-dev.in -c requirements.txt --universal --python-version 3.11 --generate-hashes --only-binary :all: --exclude-newer <YYYY-MM-DD> -o requirements-dev.txt
   ```
3. Переустанови `.venv` строго по хешам и проверь формат lock-файлов:
   ```bash
   .venv/bin/pip install --require-hashes -r requirements-dev.txt
   .venv/bin/python -m pytest tests/test_skill_units.py
   ```
   (`test_skill_units.py` проверяет `==` и хеши каждой записи.)

## 2. Версия расширения (`qwen-extension.json`)

- Qwen Code (`0.28.4`) при `qwen extensions update allure-alla-extension` обновляет локальную копию **только если изменилось поле `version`** в `qwen-extension.json` (иначе отвечает `already up to date`).
- Если изменились runtime-файлы расширения (`skills/`, `commands/`, `agents/`, `scripts/`, `extensions/`, `QWENCODE.md`, `requirements.txt`), подними `version` в `qwen-extension.json` и прогони:
  ```bash
  .venv/bin/python -m pytest tests/test_extension_manifest.py
  ```

## 3. Схема папки разбора (`RUN_SCHEMA`)

- Совместимость со старыми папками разбора, историей и отметками применения не поддерживается.
- При любом несовместимом изменении `run.json` или структуры папки разбора подними `RUN_SCHEMA` в `scripts/alla_skill_lib/workspace.py` (старая папка не откроется, `prepare` создаст новую).

## 4. `RELEASE_NOTES.md`

- Добавляй запись с датой **только при изменении поведения для пользователя** (простым русским языком: что изменилось и какие действия нужны после обновления).
- Внутренние рефакторинги, тесты и dev-инструменты без влияния на пользователя в `RELEASE_NOTES.md` не добавляй.
- Не забудь синхронизировать относящиеся к изменению `skills/launch/references/*.md` и файлы правил в `.claude/rules/`.

## 5. Финальная проверка перед коммитом

1. Линт, типы и полный прогон тестов:
   ```bash
   .venv/bin/ruff check scripts extensions tests
   .venv/bin/mypy scripts extensions
   .venv/bin/python -m pytest
   ```
2. Если менялись `setup`, `requirements.txt`, `qwen-extension.json` или `alla_skill.py` и доступен локальный wheelhouse, проверь offline smoke-установку:
   ```bash
   ALLA_WHEELHOUSE=/local/wheels bash .github/scripts/skill_setup_smoke.sh
   ```
   Если wheelhouse локально нет — явно отметь `skill_setup_smoke.sh` как непроверенный локально (выполнится отдельным job в CI).
3. Сообщение коммита — по-английски в стиле `fix(scope): ...` / `feat(scope): ...` / `chore(deps): ...`.
