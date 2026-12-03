# плагин alla-dev (Antigravity)

Локальный workspace-плагин Antigravity для разработки скилла `alla-launch`. Не является частью runtime скилла: нужен только инженеру и агенту разработки.

## Что внутри

| Путь | Что делает |
|---|---|
| `plugin.json` | Манифест плагина `alla-dev` |
| `mcp_config.json` | Serena MCP (`alla-serena`) для символьной навигации по Python в режиме read-only |
| `agents/qwen-executor-review.md` | Субагент-ревьюер инструкций скилла глазами исполнителя Qwen Code |
| `skills/alla-eval/SKILL.md` | Скилл работы с эталоном `tests/eval/`, дисциплиной holdout и `baseline.json` |
| `skills/alla-release/SKILL.md` | Скилл обновления lock-файлов (`uv pip compile`), `version` в `qwen-extension.json`, `RUN_SCHEMA` и `RELEASE_NOTES.md` |
| `hooks.json`, `scripts/alla_hook.py` | Хуки жизненного цикла Antigravity (см. ниже) |

## Хуки (`alla_hook.py`)

- **Защита holdout (`PreToolUse`)**:
  - `read_file` на `corpus_holdout.py` и `tests/eval/baseline.json` — запрашивает подтверждение (`ask`) с напоминанием про `tests/eval/holdout_journal.md`;
  - `edit_file` / `write_file` на `corpus_holdout.py` — блокирует (`deny`);
  - `run_command` с обращением к `corpus_holdout.py`, `run_eval.py --set holdout|all` или просмотром `holdout` в `tests/eval/baseline.json` — запрашивает подтверждение (`ask`) или блокирует (`deny`) при попытке записи.
- **Защита `.env` (`PreToolUse`)**: запрещает редактирование `.env` и `.env.*`.
- **Gate перед `git commit` и `git push` (`PreToolUse`, таймаут 300 с)**:
  - для `git commit` (без `--no-verify` / `-n` / `--dry-run`) запускает `.claude/hooks/pre_commit_check.sh` (или напрямую `ruff` и `mypy` с `mypy_baseline`) и при ошибке блокирует коммит (`deny`);
  - для `git push` запрашивает подтверждение (`ask`).
- **Контекстная подгрузка `.claude/rules/*.md` (`PostToolUse` + `PreInvocation`)**: отслеживает прочитанные/изменённые файлы и один раз за сессию подставляет подходящие по `paths:` правила через `injectSteps` (отключено для субагента `qwen-executor-review`).
- **Быстрая проверка после правки (`PostToolUse` + `PreInvocation`)**: для изменённых `.py` прогоняет `ruff check`, а при правке `skills/launch/SKILL.md`, `skills/launch/references/`, `commands/alla/`, `agents/`, `scripts/alla_skill_lib/*.py`, `test_skill_docs.py` или `test_skill_prompts.py` запускает docs/prompts-тесты и возвращает ошибки в контекст агента.
