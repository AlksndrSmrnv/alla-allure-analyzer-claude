---
paths:
  - "extensions/git-publish/**"
  - "tests/test_ext_git_publish.py"
---

# Расширения: git-publish

## git-publish

- `scripts/publish.py` не меняет рабочую копию, индекс и HEAD: временный индекс
  (`GIT_INDEX_FILE`) от `base`; если версия файла в базе == `sha_before` — блоб = текущий файл
  байт в байт (`hash-object --stdin`, без фильтров), иначе `git apply --cached` показанного
  патча (`--directory`, если проект — подпапка репозитория), не ложится — отказ.
- Файл ≠ `sha_after` — отказ (ушли бы чужие правки). Выгрузка разрешена только на адреса
  remote, явно перечисленные в `[git-publish].allowed_remotes` проектного
  `alla-extensions/config.toml` (пустой список запрещает `git push`, fail-closed): проверяется
  имя `remote` и нормализованные fetch/push URL (`git remote get-url --all` и `--push --all`,
  включая `insteadOf`/`pushInsteadOf`); локальные пути допускаются только при
  `allow_local = true` (тесты, стенд). Относительный SCP (`git@host:team/repo.git`),
  абсолютный SCP (`git@host:/team/repo.git`) и `ssh://` не смешиваются; пути без `%` и `//`,
  суффикс `.git` сохраняется. Все вызовы `git` идут с запретом внешних протоколов,
  редиректов и рекурсии субмодулей (`protocol.allow=never`, `protocol.ext.allow=never`,
  `http.followRedirects=false`, `http.<url>.followRedirects=false`, `push.recurseSubmodules=no`,
  `submodule.recurse=false`, `GIT_ALLOW_PROTOCOL`: пусто для локальных команд,
  `https:http:ssh` или `https:http:ssh:file` для `ls-remote`/`push`) и `GIT_TERMINAL_PROMPT=0`.
  `push --recurse-submodules=no -u -- <remote>`. Ветка `<branch_prefix><прогон>-problem-<N>`,
  занята локально или на remote — `-2`…; `git branch` без checkout; `push -u -- <remote>`;
  ссылка на MR — из строк `remote:`. Результат — `<stem>.result.json`:
  повтор после push — «уже выгружена», после неудачного push — та же локальная ветка.
- `confirm = true` в манифесте: по умолчанию модель спрашивает `ask` хука перед субагентом
  (push — внешнее действие, ревью безопасности); выключается `[git-publish] confirm = false`.
- `after_revert.py` только напоминает о ветке на сервере, ничего не удаляет.
- Тесты — на настоящем git (`test_ext_git_publish.py`, отдельный временный `HOME` для
  процесса расширения и `GIT_CONFIG_GLOBAL`/`GIT_CONFIG_NOSYSTEM` для команд самого pytest);
  поведение модели — сценарий стенда `X01` (фикстура `test_bug`, bare-remote внутри проекта).
