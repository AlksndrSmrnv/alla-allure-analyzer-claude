# Опциональные рецепты на Python 3.8+ stdlib (для крупных прогонов и сверки)

Эти короткие рецепты используют **только стандартную библиотеку Python 3.8+** (`ast`, `base64`, `collections`, `datetime`, `fnmatch`, `hashlib`, `json`, `os`, `pathlib`, `re`, `stat`, `sys`). Они **необязательны**: базовый рабочий процесс полностью работает без Python.

## Правила использования рецептов

- Запускай одноразово через shell, **только если Python 3.8+ доступен и разрешён хостом**.
- **Никаких сохраняемых скриптов** внутри `alla-skills/` или репозитория автотестов.
- **Никакой сети, установки пакетов и записи вне `alla-runs/<project>/<launch>/<run-id>/`**.
- **Никакого `eval`/`exec`** над данными из TestOps; все рецепты проверяют на симлинки **и предков корня, и каждый сегмент пути** до `resolve()` и `mkdir()`, используют `os.path.commonpath` (Python 3.8+), `open(..., "xb")` (`O_EXCL`) или атомарную замену через временный файл `O_EXCL|O_NOFOLLOW` + `os.replace` с проверкой `st_nlink == 1` (в Рецепте 5), а также выполняют key-aware маскирование секретов. *Граница гарантии:* статические проверки симлинков, `st_nlink == 1` и `O_EXCL` защищают от предсуществующих симлинков, жёстких ссылок и перезаписи в доверенном, эксклюзивно контролируемом `<run_dir>` (check-then-use; защита от конкурентной подмены директорий другим локальным процессом обеспечивается изоляцией окружения хоста).
- Если Python недоступен или запрещён — используй **Fallback без Python** под каждым рецептом и честно отмечай `validation.{structure,membership,evidence_quotes,code_locations}: "self_checked"` (а `validation.acquisition` — наихудший статус полноты `complete`/`partial`/`unavailable`).

## Навигация и запуск без чтения файла целиком (читай только строки 1–60!)

**Никогда не вызывай `read_file` на весь `stdlib-recipes.md` без `limit`** (в нём >7500 строк Python — это зря съест ~20K токенов контекста!). Все аргументы собраны в таблице ниже; запускай нужный `## Рецепт N:` напрямую из доверенного установленного файла `stdlib-recipes.md` одним изолированным вызовом (`python3 -I -B -S -c` изолирует `sys.path` от анализируемого репозитория, не пишет `.pyc`, оставляет `stdin` свободным для inline-JSON Рецепта 2, не режет код вручную через `sed` и построчно проверяет состояние Markdown-оград fail-closed; при отсутствии Python точечно найди и прочитай только раздел **Fallback без Python** под нужным рецептом):

```bash
python3 -I -B -S -c 'import pathlib, re, sys
p, n = sys.argv[1], int(sys.argv[2])
f, fc, fl, sec, hits, buf, blks = None, "", 0, False, 0, None, []
for ln in pathlib.Path(p).read_text(encoding="utf-8").splitlines():
    if f is None:
        m = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", ln)
        if m and not (m.group(1)[0] == "`" and "`" in m.group(2)):
            f, fc, fl, info = m.group(1), m.group(1)[0], len(m.group(1)), m.group(2)
            if sec and info.strip().startswith("python"):
                if f != "`" * 3 or info != "python": raise SystemExit(f"malformed python fence in recipe {n}")
                buf = []
        elif re.match(r"^ {0,3}## ", ln):
            sec = bool(re.match(rf"^ {{0,3}}## Рецепт {n}:", ln)); hits += int(sec)
    elif re.match(rf"^ {{0,3}}{re.escape(fc)}{{{fl},}}[ \t]*$", ln):
        if buf is not None: blks.append("\n".join(buf)); buf = None
        f = None
    elif buf is not None: buf.append(ln)
if f is not None or hits != 1 or len(blks) != 1: raise SystemExit(f"invalid recipe {n} block")
sys.argv = [f"recipe{n}"] + sys.argv[3:]
exec(compile(blks[0], f"recipe{n}", "exec"), {"__name__": "__main__"})' \
  "<alla_skills_real>/skills/alla-triage/references/stdlib-recipes.md" <N> [аргументы рецепта...]
```

*(Для inline-ответа L3 в Рецепте 2 передай `- <run_dir> <result_id> --level L3` в аргументах и подай JSON ответа MCP через поддерживаемый хостом in-memory `stdin`-пайп — коллизии с `python3 -I -B -S -c` нет. Не используй shell heredoc `<<'JSON'` для неочищенного сырого L3-ответа: `zsh`/`bash` материализуют heredoc во временный файл на диске; если in-memory `stdin`-пайп недоступен, используй задокументированный в `alla-fetch/SKILL.md` очищенный fallback без записи сырого L3 на диск.)*

| N | Когда нужен | Аргументы CLI |
|---|---|---|
| **1** | Сбор L0, `inventory/summary.json`, `fingerprints/active.json`, `evidence/raw/<id>-L0.json`, `launch_metadata` | `<run_dir> [<full_launch\|active_failures> [--launch-id <id>] [--project-id <id>] [page_or_spill_file ...]]` *(при флагах или путях файлов `<scope>` обязателен вторым аргументом)* |
| **2** | Разбор L1/L2/L3 (spill или inline `-` из `stdin`, в т.ч. пустой `@BeforeAll`), приоритетное сохранение ≤ 20 вложений, `--attachment`, `--save-attachments`, `--list` | `<spill\|-> <run_dir\|-> <id> [--level L1\|L2\|L3] [corr_keys]` · `--attachment <id\|name> [off] [lim] [q]` · `--save-attachments "<id\|name\|glob,...>"` · `<spill> - --list` |
| **3** | Шаг 6: механическая сверка `triage-result.json`, `manifest.json` и `[11.1]`–`[11.8]` | `<triage-result.json> <repo_root> [inventory/summary.json] [--standalone]` |
| **4** | Крупный прогон (`>20` активных падений): предварительный бакетинг для `alla-cluster` | `<fingerprints/active.json> [max_reps_per_bucket]` |
| **5** | Шаг 6: сборка `triage-result.json`, `evidence/<EID>.json` и `shards/` (читает `manifest.json`, `inventory/summary.json`, `fingerprints/active.json`, `problems/P*.json`, `diagnoses/P*.json` и опциональный `related-groups.json` в виде `[...]` или `{"related_groups": [...]}`) | `<run_dir> [repo_root] [--base-url <https://host[:port]>] [--shard-threshold <N>] [--limitation "<текст>" ...] [--limitations-file <rel_json>] [--details-status ...] [--diagnosis-status ...]` |

---

## Рецепт 1: Дедупликация страниц инвентаря, связывание повторов, метаданные запуска и сохранение L0-улик

**Аргументы:** `<run_dir> [<full_launch|active_failures> [--launch-id <id>] [--project-id <id>] [page_or_spill_file ...]]` (по умолчанию `full_launch` и чтение `<run_dir>/inventory/raw-pages/*.json`; если передаёшь `--launch-id`, `--project-id` или пути файлов, `<scope>` обязателен вторым аргументом; передавай `--launch-id` и `--project-id`, если известны, чтобы проверять идентичность метаданных запуска на L0)
**Когда полезен:**
- хост сбросил одну или несколько страниц L0 во временные spill-файлы — передай пути **всех собранных страниц** аргументами после `<scope>` (при явных аргументах `inventory/raw-pages/` не читается автоматически: в смешанном случае spill + inline временно сохрани inline-страницы и передай их вместе со spill-файлами, затем сверь `unique_results` с `pagination_ledger.unique_results` и `raw_l0_evidence_complete == true` перед удалением временных неочищенных копий; поддерживаются и чистый JSON TestOps, и обёртка MCP `{"content": [{"type": "text", "text": "..."}]}` с отказом на `isError: true`);
- либо в прогоне >20 результатов без spill и сырые страницы MCP временно сохранены в gitignored `<run_dir>/inventory/raw-pages/*.json` (удалять неочищенные `raw-pages/` разрешено **только** после проверки, что `raw_l0_evidence_complete == true` — нет ошибок записи, усечений L0 `raw_l0_truncated_ids` и неразрешённых конфликтов дублей `raw_l0_conflict_ids` — **и** `unique_results == pagination_ledger.unique_results`!).
**Выход:** `<run_dir>/inventory/summary.json` (включая `launch_metadata`: `launch_name`, `launch_closed`, `launch_created_at`, `launch_created_at_source`, `earliest_collected_result_at`, `launch_revision`, `launch_revision_source`, `launch_revision_conflict`, `observed_launch_ids`, `observed_project_ids`, `launch_identity_conflict`, `project_identity_mismatch`, а также полные `raw_l0_writes_ok`, `raw_l0_evidence_complete`, `raw_l0_truncated_ids`, `raw_l0_conflict_ids`, `raw_l0_evidence_error_count`, `raw_l0_evidence_errors`), `<run_dir>/fingerprints/active.json` (с fallback `normalized_message` из `trace`, если `message` пуст) и `<run_dir>/evidence/raw/<result_id>-L0.json` для каждого активного падения (очищенные от секретов `message` ≤ 64 КБ и `trace` ≤ 256 КБ с сохранением начала и конца при усечении после редакции, чтобы трассировки `broken`-тестов не терялись после удаления `raw-pages/`).

```python
import datetime, hashlib, json, os, pathlib, re, sys

SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
SYSTEM_SYMLINKS = frozenset({"/tmp", "/var", "/etc"})
MAX_PAGE_BYTES = 20 * 1024 * 1024
MAX_RAW_MSG_BYTES = 64 * 1024
MAX_RAW_TRACE_BYTES = 256 * 1024
MAX_RAW_PRE_REDACT_BYTES = 1024 * 1024
MAX_TOTAL_RAW_L0_BYTES = 50 * 1024 * 1024
U_WORD_ESC_RE = re.compile(r"(?<!\\)(\\+)u00([2-7][0-9a-fA-F])")
JSON_STR_END_RE = re.compile(r'(?<!\\)\\*"[ \t]{0,32}(?:[}\]]|,[ \t]{0,32}(?:\\{0,8}"|[\{\[]))')
JSON_KEY_LINE_RE = re.compile(r'(?:\\{0,8}")[^"\r\n]{1,120}(?:\\{0,8}")[ \t]{0,16}:')
SENSITIVE_KEY_RE = re.compile(r"(?i)(password|passwd|secret|token|api[-_]?key|access[-_]?token|auth|credential|private[-_]?key|cookie)")
REV_KEY_RE = re.compile(r"^(?:git[._-]?(?:commit|sha|rev(?:ision)?)|commit(?:[._-]?sha)?|vcs[._-]?rev(?:ision)?|build[._-]?rev(?:ision)?|ci[._-]?commit[._-]?sha|revision)$", re.I)
REV_VAL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/@-]{3,63}$")
PEM_BEGIN_RE = re.compile(r"-----BEGIN [A-Z0-9 ]{0,64}PRIVATE KEY-----")
PEM_END_RE = re.compile(r"-----END [A-Z0-9 ]{0,64}PRIVATE KEY-----")
SECRET_RES = (
    (re.compile(r"(?i)(bearer\s+|api-token\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1[REDACTED]"),
    (re.compile(r"(?i)(bearer\s+|api-token\s+)[A-Za-z0-9._~+/=-]+\Z"), r"\1[REDACTED]"),
    (re.compile(r"(?i)([a-z][a-z0-9+.-]{1,15}://[^/\s:@]*:)[^/\s@]+(@)"), r"\1[REDACTED]\2"),
    (re.compile(r"(?i)(https?://[^/\s:@]+:)(?![0-9]{1,5}\Z)[^/\s@]+\Z"), r"\1[REDACTED]"),
)
KV_SECRET_KEY_RE = re.compile(
    r"(?i)("
    r"(?:authorization|cookie|password|passwd|secret|credentials?|private[-_]?key|api[-_]?key|token)[A-Za-z0-9_-]{0,32}"
    r"|(?<![A-Za-z0-9])auth(?:[-_]?(?:header|value|data|key|secret|token|pass(?:word)?|cred(?:ential)?s?))?"
    r")(?![A-Za-z0-9_-])(?:\\{0,8}[\"'])?[ \t]*[:=][ \t]*"
)
KV_NEXT_PAIR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*(?::|=(?!=).)")
YAML_KEY_LINE_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]*:(?:[ \t\r\n]|$)")
YAML_BLOCK_RE = re.compile(r"^[|>][+-]?\d*[+-]?$")
FULL_LINE_KEYS = frozenset({"authorization", "proxy-authorization", "cookie", "set-cookie"})
AUTH_SCHEMES = frozenset({"bearer", "basic", "digest", "token", "apikey", "api-key", "oauth", "ntlm", "negotiate", "bot", "key", "aws4-hmac-sha256"})

def clean_utf8(text):
    if not isinstance(text, str):
        return ""
    return text.encode("utf-8", errors="replace").decode("utf-8")

def cap_utf8_text(s, max_bytes):
    s = clean_utf8(s)
    if len(s) <= max_bytes // 4:
        return s, False
    b = s.encode("utf-8")
    if len(b) <= max_bytes:
        return s, False
    return b[:max_bytes].decode("utf-8", errors="ignore"), True

def cap_utf8_head_tail(s, max_bytes):
    s = clean_utf8(s)
    if len(s) <= max_bytes // 4:
        return s, False
    b = s.encode("utf-8")
    if len(b) <= max_bytes:
        return s, False
    marker = b"\n...[TRUNCATED]...\n"
    if max_bytes <= len(marker) + 32:
        return b[:max_bytes].decode("utf-8", errors="ignore"), True
    half = (max_bytes - len(marker)) // 2
    head = b[:half].decode("utf-8", errors="ignore")
    tail = b[-half:].decode("utf-8", errors="ignore")
    return head + "\n...[TRUNCATED]...\n" + tail, True

def _decode_u_word(m):
    ch = chr(int(m.group(2), 16))
    return ch if (ch.isalnum() or ch in "_-") else m.group(0)

def _scan_quoted_val(text, start, n):
    ch = text[start]
    scan_lim = min(n, start + 65536)
    if ch == "'":
        i = start + 1
        first_eol = None
        while i < scan_lim:
            c = text[i]
            if c in "\r\n":
                if first_eol is None:
                    first_eol = i
                i += 2 if text[i : i + 2] == "\r\n" else 1
                k = i
                while k < scan_lim and text[k] in " \t":
                    k += 1
                if k < scan_lim and JSON_KEY_LINE_RE.match(text, k):
                    return first_eol, "'[REDACTED]'"
                continue
            if c == "\\" and i + 1 < scan_lim:
                i += 2
                continue
            if c == "'":
                return i + 1, "'[REDACTED]'"
            i += 1
        return (first_eol if first_eol is not None else i), "'[REDACTED]'"
    bs = 0
    while start + bs < n and text[start + bs] == "\\":
        bs += 1
    if start + bs < n and text[start + bs] == '"':
        q_tok = "\\" * bs + '"'
        i = start + bs + 1
        first_eol = None
        while i < scan_lim:
            c = text[i]
            if c in "\r\n":
                if first_eol is None:
                    first_eol = i
                i += 2 if text[i : i + 2] == "\r\n" else 1
                k = i
                while k < scan_lim and text[k] in " \t":
                    k += 1
                if bs == 0 and k < scan_lim and JSON_KEY_LINE_RE.match(text, k):
                    return first_eol, f"{q_tok}[REDACTED]{q_tok}"
                continue
            if c == "\\":
                run = 0
                while i + run < scan_lim and text[i + run] == "\\":
                    run += 1
                if i + run < scan_lim and text[i + run] == '"':
                    if (bs == 0 and run % 2 == 0) or (bs > 0 and run == bs):
                        return i + run + 1, f"{q_tok}[REDACTED]{q_tok}"
                    i += run + 1
                    continue
                i += run
                continue
            if c == '"' and bs == 0:
                return i + 1, f"{q_tok}[REDACTED]{q_tok}"
            i += 1
        return (first_eol if first_eol is not None else i), f"{q_tok}[REDACTED]{q_tok}"
    return None, None

def _consume_indented_block(text, start_pos, n, base_indent, allow_keys=False):
    last_end = start_pos
    scan = start_pos
    while scan < n:
        if text[scan : scan + 2] == "\r\n":
            nl_end = scan + 2
        elif text[scan] in "\r\n":
            nl_end = scan + 1
        else:
            break
        k = nl_end
        while k < n and text[k] in " \t":
            k += 1
        ind = k - nl_end
        if k >= n or text[k] in "\r\n":
            scan = k
            continue
        if ind <= base_indent:
            break
        if (not allow_keys) and (
            text[k] in "{}[]" or JSON_KEY_LINE_RE.match(text, k) or YAML_KEY_LINE_RE.match(text, k)
        ):
            break
        while k < n and text[k] not in "\r\n":
            k += 1
        last_end = k
        scan = k
    return last_end

def redact_kv_values(text):
    out, pos, n = [], 0, len(text)
    cached_eol = -1
    for m in KV_SECRET_KEY_RE.finditer(text):
        if m.start() < pos:
            continue
        key = m.group(1).lower()
        val_start = m.end()
        ls = text.rfind("\n", 0, m.start()) + 1
        b_ind = 0
        while ls + b_ind < m.start() and text[ls + b_ind] in " \t":
            b_ind += 1
        if text[ls + b_ind : ls + b_ind + 2] == "- ":
            b_ind += 2
        from_indented_nl = False
        if val_start < n and text[val_start] in "\r\n":
            nl_end = val_start + 2 if text[val_start : val_start + 2] == "\r\n" else val_start + 1
            pk = nl_end
            while pk < n and text[pk] in " \t":
                pk += 1
            ind_next = pk - nl_end
            pk2 = pk
            while pk2 < n and text[pk2] in " \t\r\n":
                pk2 += 1
            if pk2 < n and (
                text[pk2] in "[{"
                or (text[pk2] in "\"'\\" and not JSON_KEY_LINE_RE.match(text, pk2))
                or text[pk2].isdigit()
                or (text[pk2] == "-" and pk2 + 1 < n and text[pk2 + 1].isdigit())
            ):
                val_start = pk2
            elif (
                ind_next > b_ind
                and pk < n
                and text[pk] not in "\r\n{}[]"
                and not JSON_KEY_LINE_RE.match(text, pk)
                and not YAML_KEY_LINE_RE.match(text, pk)
            ):
                val_start = pk
                from_indented_nl = True
        out.append(text[pos:val_start])
        if val_start >= n:
            pos = n
            break
        is_full = key in FULL_LINE_KEYS or key.endswith(("authorization", "cookie")) or key.startswith(("authorization", "cookie"))
        if not is_full and text.startswith("[REDACTED]", val_start):
            after_r = val_start + 10
            if after_r >= n or text[after_r] in " \t\r\n\",;}]":
                out.append("[REDACTED]")
                pos = after_r
                continue
        ch = text[val_start]
        if ch in ("[", "{") and not text.startswith("[REDACTED]", val_start):
            open_ch = ch
            close_ch = "]" if ch == "[" else "}"
            depth, i, in_q, q_bs = 0, val_start, None, 0
            saw_escaped_delim = False
            while i < n:
                c = text[i]
                if in_q == "'":
                    if c == "\\" and i + 1 < n:
                        i += 2
                        continue
                    if c == "'":
                        in_q = None
                    i += 1
                    continue
                if in_q == '"':
                    if c == "\\":
                        run = 0
                        while i + run < n and text[i + run] == "\\":
                            run += 1
                        if i + run < n and text[i + run] == '"':
                            if (q_bs == 0 and run % 2 == 0) or (q_bs > 0 and run == q_bs):
                                in_q = None
                            i += run + 1
                            continue
                        i += run
                        continue
                    if c == '"' and q_bs == 0:
                        in_q = None
                    i += 1
                    continue
                if c == "\\":
                    run = 0
                    while i + run < n and text[i + run] == "\\":
                        run += 1
                    if i + run < n and text[i + run] == '"':
                        in_q, q_bs = '"', run
                        saw_escaped_delim = True
                        i += run + 1
                        continue
                    i += run
                    continue
                if c == '"':
                    in_q, q_bs = '"', 0
                elif c == "'":
                    in_q, q_bs = "'", 0
                elif c == open_ch:
                    depth += 1
                elif c == close_ch:
                    depth -= 1
                    if depth == 0:
                        i += 1
                        break
                i += 1
            if depth == 0:
                if saw_escaped_delim:
                    out.append('\\"[REDACTED]\\"')
                elif open_ch == "[":
                    out.append('["[REDACTED]"]')
                else:
                    out.append('{"[REDACTED]":"[REDACTED]"}')
            else:
                out.append('"[REDACTED]"')
            pos = i
        elif ch in ("\\", '"', "'"):
            q_end, q_rep = _scan_quoted_val(text, val_start, n)
            if q_end is not None:
                out.append(q_rep)
                pos = q_end
            else:
                i = val_start
                stop = "\r\n" if is_full else " \t\r\n\"',;}]"
                while i < n and text[i] not in stop:
                    i += 1
                out.append("[REDACTED]")
                pos = i
        else:
            i = val_start
            if is_full:
                if val_start > cached_eol:
                    nl_n = text.find("\n", val_start)
                    nl_r = text.find("\r", val_start)
                    if nl_n == -1:
                        cached_eol = nl_r if nl_r != -1 else n
                    elif nl_r == -1:
                        cached_eol = nl_n
                    else:
                        cached_eol = nl_n if nl_n < nl_r else nl_r
                eol = cached_eol
                m_jend = JSON_STR_END_RE.search(text, val_start, eol)
                if m_jend is not None:
                    i = m_jend.start()
                else:
                    i = eol
                    while i < n:
                        nl_end = i + 2 if text[i : i + 2] == "\r\n" else (i + 1 if text[i] in "\r\n" else i)
                        if nl_end == i or nl_end >= n or text[nl_end] not in " \t":
                            break
                        k = nl_end
                        while k < n and text[k] in " \t":
                            k += 1
                        if k >= n or text[k] in "\r\n{}[]" or JSON_KEY_LINE_RE.match(text, k):
                            break
                        while k < n and text[k] not in "\r\n":
                            k += 1
                        i = k
            else:
                while i < n and text[i] not in " \t\r\n\"',;}]":
                    i += 1
                raw_tok = text[val_start:i]
                first_tok = raw_tok.lower()
                if YAML_BLOCK_RE.fullmatch(raw_tok):
                    eol_b = i
                    while eol_b < n and text[eol_b] in " \t":
                        eol_b += 1
                    if eol_b >= n or text[eol_b] in "\r\n#":
                        while eol_b < n and text[eol_b] not in "\r\n":
                            eol_b += 1
                        i = _consume_indented_block(text, eol_b, n, b_ind, allow_keys=True)
                elif from_indented_nl:
                    while i < n and text[i] not in "\r\n{}[]":
                        i += 1
                    i = _consume_indented_block(text, i, n, b_ind, allow_keys=False)
                elif first_tok in AUTH_SCHEMES and i < n:
                    j = i
                    if text[j] in " \t":
                        while j < n and text[j] in " \t":
                            j += 1
                    elif text[j] in "\r\n":
                        nl_end = j + 2 if text[j : j + 2] == "\r\n" else j + 1
                        if nl_end < n and text[nl_end] in " \t":
                            j = nl_end
                            while j < n and text[j] in " \t":
                                j += 1
                        else:
                            j = i
                    if j > i and j < n and text[j] not in "\r\n{}[]":
                        if text[j] in ("\\", '"', "'"):
                            if not JSON_KEY_LINE_RE.match(text, j):
                                q_end, _ = _scan_quoted_val(text, j, n)
                                if q_end is not None:
                                    i = q_end
                        else:
                            k = j
                            while k < n and text[k] not in " \t\r\n\"',;}]":
                                k += 1
                            if k > j and not KV_NEXT_PAIR_RE.match(text[j:k]):
                                i = k
                    elif j > i and text.startswith("[REDACTED]", j):
                        i = j + 10
            out.append("[REDACTED]")
            pos = i
    out.append(text[pos:])
    return "".join(out)

ERR_CODE_PROTECT_RE = re.compile(
    r"(?i)("
    r"(?:\\\"|\")?\b[a-z_]{0,32}(?:error|err|fault|status|result|response)_?code(?:\\\"|\")?\s*[:=]\s*(?:\\\"|\"|')?-?\d+(?:\\\"|\"|')?"
    r"|<(?:[a-z0-9_.-]{1,32}:)?[a-z_]{0,32}(?:error|err|fault|status|result|response)_?code>\s*-?\d+\s*</"
    r"|\b(?:code|status)\s*[:=]\s*(?:\\\"|\"|')?-?\d+(?:\\\"|\"|')?"
    r"|\b(?:ora-|bea-|amq)\d+[a-z]?"
    r")"
)

def within_root(trusted_root, target):
    return os.path.commonpath([str(trusted_root), str(target.resolve())]) == str(trusted_root)

def check_ancestors_no_symlink(raw_path):
    p = pathlib.Path(os.path.abspath(str(raw_path)))
    for anc in (p, *p.parents):
        if str(anc) in SYSTEM_SYMLINKS:
            continue
        if anc.is_symlink():
            raise ValueError(f"Symlink ancestor rejected: {anc}")
    return p

def open_trusted_dir(raw_path):
    p = check_ancestors_no_symlink(raw_path)
    if not p.is_dir():
        raise ValueError(f"Untrusted directory: {raw_path}")
    return p.resolve()

def ensure_safe_subpath(trusted_root, *parts, create_dirs=False):
    cur = trusted_root
    for idx, part in enumerate(parts):
        if part in ("", ".", "..") or "/" in part or "\\" in part:
            raise ValueError(f"Unsafe path segment: {part!r}")
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"Symlink rejected: {cur}")
        if not within_root(trusted_root, cur):
            raise ValueError(f"Path escapes trusted root: {cur}")
        is_last = idx == len(parts) - 1
        if create_dirs and not is_last and not cur.exists():
            cur.mkdir()
        if cur.exists() and not within_root(trusted_root, cur):
            raise ValueError(f"Path escapes trusted root: {cur}")
    if not within_root(trusted_root, cur.parent):
        raise ValueError(f"Parent escapes trusted root: {cur.parent}")
    return cur

def redact_pem_blocks(text):
    if "PRIVATE KEY-----" not in text:
        return text
    out, pos = [], 0
    while True:
        m_b = PEM_BEGIN_RE.search(text, pos)
        if not m_b:
            out.append(text[pos:])
            return "".join(out)
        out.append(text[pos : m_b.start()])
        out.append("[REDACTED]")
        m_e = PEM_END_RE.search(text, m_b.end())
        if not m_e:
            return "".join(out)
        pos = m_e.end()

def redact(text):
    if not isinstance(text, str):
        return ""
    text = clean_utf8(text)
    if "u00" in text and "\\" in text:
        text = U_WORD_ESC_RE.sub(_decode_u_word, text)
    text = redact_pem_blocks(text)
    for rx, rep in SECRET_RES:
        text = rx.sub(rep, text)
    return redact_kv_values(text)

ORPHAN_PEM_END_RE = re.compile(r"^[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----")

def redact_bounded(s, max_bytes):
    s = clean_utf8(s)
    b = s.encode("utf-8")
    if len(b) <= MAX_RAW_PRE_REDACT_BYTES:
        red = redact(s)
        return cap_utf8_head_tail(red, max_bytes)
    half = MAX_RAW_PRE_REDACT_BYTES // 2
    head_raw = b[:half].decode("utf-8", errors="ignore")
    tail_bytes = b[-half:]
    nl_pos = tail_bytes.find(b"\n")
    if nl_pos == -1 or nl_pos >= len(tail_bytes) - 1:
        red_h = redact(head_raw)
        out, _ = cap_utf8_text(red_h, max_bytes)
        return out, True
    tail_raw = tail_bytes[nl_pos + 1 :].decode("utf-8", errors="ignore")
    if "-----END " in tail_raw and ("-----BEGIN " not in tail_raw or tail_raw.find("-----END ") < tail_raw.find("-----BEGIN ")):
        tail_raw = ORPHAN_PEM_END_RE.sub("[REDACTED]", tail_raw, count=1)
    red_h = redact(head_raw)
    red_t = redact(tail_raw)
    marker = "\n...[TRUNCATED]...\n"
    mb = len(marker.encode("utf-8"))
    out_half = max(64, (max_bytes - mb) // 2)
    h_part, _ = cap_utf8_text(red_h, out_half)
    tb = red_t.encode("utf-8")
    t_part = red_t if len(tb) <= out_half else tb[-out_half:].decode("utf-8", errors="ignore")
    return h_part + marker + t_part, True

def redact_obj(obj):
    if isinstance(obj, dict):
        return {str(k): ("[REDACTED]" if SENSITIVE_KEY_RE.search(str(k)) else redact_obj(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact_obj(x) for x in obj]
    if isinstance(obj, str):
        return redact(obj)
    return obj

def safe_id(val):
    if type(val) is not int and not isinstance(val, str):
        raise ValueError(f"Unsafe result_id type: {type(val).__name__}")
    s = str(val)
    if s in (".", "..") or not SAFE_ID_RE.fullmatch(s):
        raise ValueError(f"Unsafe result_id: {s!r}")
    return s

def to_iso(ts):
    if isinstance(ts, (int, float)) and not isinstance(ts, bool) and ts > 0:
        sec = ts / 1000.0 if ts > 1e11 else float(ts)
        return datetime.datetime.fromtimestamp(sec, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(ts, str) and ts.strip():
        s = ts.strip()
        try:
            dt = datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
            if dt.tzinfo is not None:
                return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            return s
    return None

def to_utc_comparable(ts):
    if isinstance(ts, (int, float)) and not isinstance(ts, bool) and ts > 0:
        sec = ts / 1000.0 if ts > 1e11 else float(ts)
        return datetime.datetime.fromtimestamp(sec, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(ts, str) and ts.strip():
        try:
            dt = datetime.datetime.fromisoformat(ts.strip().replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.timezone.utc)
            return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            return None
    return None

def sort_key(r):
    ts = r.get("createdDate")
    if isinstance(ts, (int, float)) and not isinstance(ts, bool):
        t_key = (0, float(ts), "")
    elif isinstance(ts, str):
        t_key = (1, 0.0, ts)
    else:
        t_key = (2, 0.0, "")
    rid = str(r.get("id", ""))
    id_key = (0, int(rid), "") if rid.isdigit() else (1, 0, rid)
    return (t_key, id_key)

def norm_err(r):
    sd = r.get("statusDetails") if isinstance(r.get("statusDetails"), dict) else {}
    raw = sd.get("message") or r.get("message") or sd.get("trace") or r.get("trace") or ""
    if not isinstance(raw, str) or not raw.strip():
        return None
    lines = [ln[:4000] for ln in raw.splitlines()[:20] if not re.match(r"^\s*(at\s+|File\s+\")", ln)]
    txt = "\n".join(lines).lower()
    protected = []
    def _save(m):
        protected.append(m.group(0))
        return f"__errcode_{len(protected) - 1}__"
    txt = ERR_CODE_PROTECT_RE.sub(_save, txt)
    txt = re.sub(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", "<uuid>", txt)
    txt = re.sub(r"\d{4}-\d{2}-\d{2}[t ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?z?", "<ts>", txt)
    txt = re.sub(r"\b(?:http-nio-\d+-exec-\d+|worker-\d+|thread-\d+|default task-\d+)\b", "<thread>", txt)
    txt = re.sub(r"\b\d{6,}\b", "<num>", txt)
    for idx, orig in enumerate(protected):
        txt = txt.replace(f"__errcode_{idx}__", orig)
    txt = re.sub(r"\s+", " ", txt).strip()
    return txt or None

def raw_kv_hash(obj):
    pairs = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            pairs.append((str(k), json.dumps(v, ensure_ascii=False, sort_keys=True)))
    elif isinstance(obj, list):
        for entry in obj:
            if isinstance(entry, dict) and not entry.get("excluded") and entry.get("name") is not None:
                pairs.append((str(entry["name"]), json.dumps(entry.get("value", ""), ensure_ascii=False, sort_keys=True)))
    pairs.sort()
    return hashlib.sha256(json.dumps(pairs, ensure_ascii=False).encode("utf-8")).hexdigest()

def kv_dict_redacted(obj):
    out = {}
    if isinstance(obj, dict):
        for k, v in obj.items():
            ks = str(k)
            val = "[REDACTED]" if SENSITIVE_KEY_RE.search(ks) else redact_obj(v)
            out[ks] = val if isinstance(val, str) else json.dumps(val, ensure_ascii=False)
    elif isinstance(obj, list):
        for entry in obj:
            if isinstance(entry, dict) and not entry.get("excluded") and entry.get("name") is not None:
                ks = str(entry["name"])
                val = "[REDACTED]" if SENSITIVE_KEY_RE.search(ks) else redact_obj(entry.get("value", ""))
                out[ks] = val if isinstance(val, str) else json.dumps(val, ensure_ascii=False)
    return out

def _split_kv_sep(s):
    c_idx = s.find(":")
    e_idx = s.find("=")
    if c_idx == -1:
        sep = "="
    elif e_idx == -1:
        sep = ":"
    else:
        sep = ":" if c_idx < e_idx else "="
    return s.split(sep, 1)

def extract_revision_candidates(obj, out_set):
    if isinstance(obj, dict):
        for k, v in obj.items():
            if REV_KEY_RE.fullmatch(str(k).strip()) and isinstance(v, str):
                cand = redact(v).strip()
                if "[REDACTED]" not in cand and REV_VAL_RE.fullmatch(cand):
                    out_set.add(cand)
    elif isinstance(obj, list):
        for entry in obj:
            if isinstance(entry, dict):
                k = entry.get("name") or entry.get("key")
                v = entry.get("value")
                if isinstance(k, str) and REV_KEY_RE.fullmatch(k.strip()) and isinstance(v, str):
                    cand = redact(v).strip()
                    if "[REDACTED]" not in cand and REV_VAL_RE.fullmatch(cand):
                        out_set.add(cand)
                elif isinstance(k, str) and (":" in k or "=" in k):
                    tk, tv = _split_kv_sep(k)
                    if REV_KEY_RE.fullmatch(tk.strip()):
                        cand = redact(tv).strip()
                        if "[REDACTED]" not in cand and REV_VAL_RE.fullmatch(cand):
                            out_set.add(cand)
            elif isinstance(entry, str) and (":" in entry or "=" in entry):
                tk, tv = _split_kv_sep(entry)
                if REV_KEY_RE.fullmatch(tk.strip()):
                    cand = redact(tv).strip()
                    if "[REDACTED]" not in cand and REV_VAL_RE.fullmatch(cand):
                        out_set.add(cand)

def unwrap_mcp_payload(obj):
    if isinstance(obj, str):
        try:
            return unwrap_mcp_payload(json.loads(obj))
        except Exception as exc:
            raise ValueError(f"Malformed JSON string payload: {exc}")
    if isinstance(obj, dict):
        if obj.get("isError") is True:
            raise ValueError("MCP tool response has isError=true")
        if "error" in obj and obj["error"] is not None and "content" not in obj and "items" not in obj and "results" not in obj:
            raise ValueError(f"MCP JSON-RPC error envelope: {redact(str(obj['error']))[:120]}")
        if isinstance(obj.get("result"), dict) and "content" not in obj:
            return unwrap_mcp_payload(obj["result"])
        if isinstance(obj.get("content"), list) and obj["content"] and all(isinstance(x, dict) and x.get("type") == "text" and isinstance(x.get("text"), str) for x in obj["content"]):
            joined = "\n".join(x["text"] for x in obj["content"]).strip()
            try:
                return unwrap_mcp_payload(json.loads(joined))
            except Exception as exc:
                raise ValueError(f"Malformed MCP text content payload: {exc}")
    if isinstance(obj, list) and obj and all(isinstance(x, dict) and x.get("type") == "text" and isinstance(x.get("text"), str) for x in obj):
        joined = "\n".join(x["text"] for x in obj).strip()
        try:
            return unwrap_mcp_payload(json.loads(joined))
        except Exception as exc:
            raise ValueError(f"Malformed MCP text list payload: {exc}")
    return obj

trusted_root = open_trusted_dir(sys.argv[1])
scope_mode = sys.argv[2] if len(sys.argv) > 2 else "full_launch"
if scope_mode not in ("full_launch", "active_failures"):
    raise SystemExit(f"Unsupported scope_mode: {scope_mode}")

expected_launch_id = None
expected_project_id = None
raw_page_args = []
arg_i = 3
while arg_i < len(sys.argv):
    tok = sys.argv[arg_i]
    if tok == "--launch-id" and arg_i + 1 < len(sys.argv):
        expected_launch_id = safe_id(sys.argv[arg_i + 1])
        arg_i += 2
    elif tok == "--project-id" and arg_i + 1 < len(sys.argv):
        expected_project_id = safe_id(sys.argv[arg_i + 1])
        arg_i += 2
    else:
        raw_page_args.append(tok)
        arg_i += 1

if raw_page_args:
    page_files = []
    for raw_arg in raw_page_args:
        fp = check_ancestors_no_symlink(raw_arg)
        if not fp.is_file() or fp.stat().st_size > MAX_PAGE_BYTES:
            raise SystemExit(f"Unsafe or oversized page/spill file: {raw_arg}")
        page_files.append(fp)
else:
    raw_dir = ensure_safe_subpath(trusted_root, "inventory", "raw-pages", create_dirs=False)
    if not raw_dir.is_dir():
        raise SystemExit("inventory/raw-pages directory not found (or pass explicit spill file paths as argv[3:])")
    page_files = []
    for p in sorted(raw_dir.glob("*.json")):
        ensure_safe_subpath(trusted_root, "inventory", "raw-pages", p.name)
        if not p.is_file() or p.stat().st_size > MAX_PAGE_BYTES:
            raise SystemExit(f"Unsafe or oversized page file: {p.name}")
        page_files.append(p)

if not page_files:
    raise SystemExit("No inventory page files found")

seen, dups, drift_conflicts = {}, 0, []
launch_names, launch_closed_vals = set(), set()
explicit_launch_created_vals = set()
launch_rev_candidates, result_rev_candidates = set(), set()
seen_launch_ids, seen_project_ids = set(), set()
launch_identity_conflict = False
project_identity_mismatch = False
earliest_ts = None

def _opt_id_str(val):
    if type(val) is int or (isinstance(val, str) and val.strip()):
        return str(val).strip()[:64]
    return None

def _extract_msg_trace(obj):
    sd = obj.get("statusDetails") if isinstance(obj.get("statusDetails"), dict) else {}
    m = sd.get("message") or obj.get("message")
    t = sd.get("trace") or obj.get("trace")
    return (m if isinstance(m, str) else ""), (t if isinstance(t, str) else "")

def _collect_launch_meta(container, is_launch_level=False):
    global launch_identity_conflict, project_identity_mismatch
    if not isinstance(container, dict):
        return
    c_lid = _opt_id_str(container.get("launchId"))
    c_pid = _opt_id_str(container.get("projectId"))
    l_obj = container.get("launch")
    l_lid = _opt_id_str(l_obj.get("id")) if isinstance(l_obj, dict) else None
    l_pid = _opt_id_str(l_obj.get("projectId")) if isinstance(l_obj, dict) else None
    for lid_v in (c_lid, l_lid):
        if lid_v is not None:
            seen_launch_ids.add(lid_v)
            if expected_launch_id is not None and lid_v != expected_launch_id:
                launch_identity_conflict = True
    for pid_v in (c_pid, l_pid):
        if pid_v is not None:
            seen_project_ids.add(pid_v)
            if expected_project_id is not None and pid_v != expected_project_id:
                project_identity_mismatch = True
                launch_identity_conflict = True
    if c_lid is not None and l_lid is not None and c_lid != l_lid:
        launch_identity_conflict = True
    if c_pid is not None and l_pid is not None and c_pid != l_pid:
        project_identity_mismatch = True
        launch_identity_conflict = True
    if launch_identity_conflict:
        return
    ln = container.get("launchName")
    if isinstance(ln, str) and ln.strip():
        launch_names.add(redact(ln.strip())[:200])
    if type(container.get("launchClosed")) is bool:
        launch_closed_vals.add(container["launchClosed"])
    lcd = to_utc_comparable(container.get("launchCreatedDate"))
    if lcd is not None:
        explicit_launch_created_vals.add(lcd)
    if isinstance(container.get("launchRevision"), str):
        extract_revision_candidates({"revision": container["launchRevision"]}, launch_rev_candidates)
    if isinstance(l_obj, dict):
        if isinstance(l_obj.get("name"), str) and l_obj["name"].strip():
            launch_names.add(redact(l_obj["name"].strip())[:200])
        if type(l_obj.get("closed")) is bool:
            launch_closed_vals.add(l_obj["closed"])
        l_cd = to_utc_comparable(l_obj.get("createdDate"))
        if l_cd is not None:
            explicit_launch_created_vals.add(l_cd)
        extract_revision_candidates(l_obj.get("tags"), launch_rev_candidates)
        extract_revision_candidates(l_obj.get("labels"), launch_rev_candidates)
        extract_revision_candidates(l_obj.get("environment"), launch_rev_candidates)
        extract_revision_candidates(l_obj, launch_rev_candidates)
    target_rev = launch_rev_candidates if is_launch_level else result_rev_candidates
    extract_revision_candidates(container.get("environment"), target_rev)
    extract_revision_candidates(container.get("labels"), target_rev)
    extract_revision_candidates(container.get("tags"), target_rev)

for p in page_files:
    payload = unwrap_mcp_payload(json.loads(p.read_text(encoding="utf-8")))
    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, dict):
        _collect_launch_meta(payload, is_launch_level=True)
        items = next((payload[k] for k in ("content", "items", "results", "data") if isinstance(payload.get(k), list)), None)
        if items is None:
            raise SystemExit(f"Malformed page envelope in {p.name}: no list field found")
    else:
        raise SystemExit(f"Malformed page payload in {p.name}")
    for item in items:
        if not isinstance(item, dict) or item.get("id") is None:
            raise SystemExit(f"Malformed result entry in {p.name}")
        rid = safe_id(item["id"])
        _collect_launch_meta(item, is_launch_level=False)
        cd = to_utc_comparable(item.get("createdDate"))
        if cd is not None and (earliest_ts is None or cd < earliest_ts):
            earliest_ts = cd
        if rid in seen:
            dups += 1
            prev = seen[rid]
            if (prev.get("status"), bool(prev.get("hidden")), bool(prev.get("muted"))) != (
                item.get("status"), bool(item.get("hidden")), bool(item.get("muted"))
            ):
                drift_conflicts.append(rid)
                seen[rid] = item
            else:
                p_msg, p_tr = _extract_msg_trace(prev)
                n_msg, n_tr = _extract_msg_trace(item)
                msg_conflict = bool(p_msg.strip() and n_msg.strip() and p_msg != n_msg)
                tr_conflict = bool(p_tr.strip() and n_tr.strip() and p_tr != n_tr)
                if msg_conflict or tr_conflict:
                    drift_conflicts.append(rid)
                if (not p_msg.strip() and n_msg.strip()) or (not p_tr.strip() and n_tr.strip()):
                    merged = dict(prev)
                    m_sd = dict(prev.get("statusDetails")) if isinstance(prev.get("statusDetails"), dict) else {}
                    if not p_msg.strip() and n_msg.strip():
                        m_sd["message"] = n_msg
                    if not p_tr.strip() and n_tr.strip():
                        m_sd["trace"] = n_tr
                    merged["statusDetails"] = m_sd
                    seen[rid] = merged
            continue
        seen[rid] = item

if len(seen_launch_ids) > 1:
    launch_identity_conflict = True
if len(seen_project_ids) > 1:
    project_identity_mismatch = True
    launch_identity_conflict = True
if project_identity_mismatch:
    print(json.dumps({
        "error": "project_identity_mismatch",
        "expected_project_id": expected_project_id,
        "observed_project_ids": sorted(seen_project_ids)[:5],
        "observed_launch_ids": sorted(seen_launch_ids)[:5],
        "raw_l0_evidence_complete": False,
    }, ensure_ascii=False))
    sys.exit(2)

def attempt_key(r):
    if r.get("historyId"):
        return ("historyId", str(r["historyId"]))
    if r.get("historyKey"):
        return ("historyKey", str(r["historyKey"]))
    tc, params, env = r.get("testCaseId"), r.get("parameters"), r.get("environment")
    if tc is not None and isinstance(params, (list, dict)) and isinstance(env, (list, dict)):
        return ("testCaseId+parameters+environment", (str(tc), raw_kv_hash(params), raw_kv_hash(env)))
    return None

finals = [r for r in seen.values() if not r.get("hidden")]
hiddens = [r for r in seen.values() if r.get("hidden")]

index = {}
for r in finals:
    if r.get("historyId"):
        index.setdefault(("historyId", str(r["historyId"])), []).append(r)
    if r.get("historyKey"):
        index.setdefault(("historyKey", str(r["historyKey"])), []).append(r)
    tc, params, env = r.get("testCaseId"), r.get("parameters"), r.get("environment")
    if tc is not None and isinstance(params, (list, dict)) and isinstance(env, (list, dict)):
        k = ("testCaseId+parameters+environment", (str(tc), raw_kv_hash(params), raw_kv_hash(env)))
        index.setdefault(k, []).append(r)

linked_by_final = {}
unlinked = {"no_key": 0, "no_final": 0, "ambiguous": 0}
for h in sorted(hiddens, key=sort_key):
    k = attempt_key(h)
    if not k:
        unlinked["no_key"] += 1
        continue
    targets = index.get(k, [])
    if not targets:
        unlinked["no_final"] += 1
    elif len(targets) > 1:
        unlinked["ambiguous"] += 1
    else:
        linked_by_final.setdefault(safe_id(targets[0]["id"]), []).append((k[0], h))

active, muted, passed_after_retry = [], [], []
raw_l0_saved, raw_l0_expected, raw_l0_bytes, raw_l0_errors = 0, 0, 0, []
raw_l0_truncated_ids = []
drift_conflict_set = set(drift_conflicts)
raw_l0_conflict_ids = sorted(drift_conflict_set)
counts = {
    "passed": 0 if scope_mode == "full_launch" else None,
    "skipped": 0 if scope_mode == "full_launch" else None,
    "muted": 0,
    "hidden": len(hiddens) if scope_mode == "full_launch" else None,
    "passed_after_retry_count": 0 if scope_mode == "full_launch" else None,
    "active_failures": 0,
}

for r in sorted(finals, key=sort_key):
    rid = safe_id(r["id"])
    st = str(r.get("status") or "").lower()
    atts = linked_by_final.get(rid, [])
    failed_atts = [h for _, h in atts if str(h.get("status") or "").lower() in ("failed", "broken")]
    if st == "passed":
        if counts["passed"] is not None:
            counts["passed"] += 1
        if failed_atts:
            raw_m = ((failed_atts[-1].get("statusDetails") or {}).get("message") or "")
            first_ln = (redact(raw_m).splitlines()[0][:240]) if isinstance(raw_m, str) and raw_m.strip() else None
            passed_after_retry.append({
                "result_id": rid,
                "test_case_id": safe_id(r["testCaseId"]) if r.get("testCaseId") is not None else None,
                "name": redact(str(r.get("name") or rid)),
                "failed_attempts": len(failed_atts),
                "sample_error": first_ln,
            })
            if counts["passed_after_retry_count"] is not None:
                counts["passed_after_retry_count"] += 1
    elif st in ("failed", "broken"):
        if r.get("muted"):
            counts["muted"] += 1
            muted.append({"result_id": rid, "name": redact(str(r.get("name") or rid)), "status": st})
        else:
            counts["active_failures"] += 1
            sd = r.get("statusDetails") if isinstance(r.get("statusDetails"), dict) else {}
            msg_raw = sd.get("message") or r.get("message")
            trace_raw = sd.get("trace") or r.get("trace")
            msg_str = msg_raw if isinstance(msg_raw, str) else ""
            trace_str = trace_raw if isinstance(trace_raw, str) else ""
            msg_red, msg_trunc = redact_bounded(msg_str, MAX_RAW_MSG_BYTES)
            tr_red, tr_trunc = redact_bounded(trace_str, MAX_RAW_TRACE_BYTES)
            if msg_trunc or tr_trunc:
                raw_l0_truncated_ids.append(rid)
            if msg_red.strip() or tr_red.strip():
                raw_l0_expected += 1
                raw_payload = json.dumps({
                    "result_id": rid,
                    "name": redact(str(r.get("name") or rid)),
                    "status": st,
                    "acquisition_level": "L0",
                    "message": msg_red or None,
                    "trace": tr_red or None,
                    "message_truncated": msg_trunc,
                    "trace_truncated": tr_trunc,
                }, ensure_ascii=False, indent=2).encode("utf-8")
                if raw_l0_bytes + len(raw_payload) <= MAX_TOTAL_RAW_L0_BYTES:
                    try:
                        raw_dest = ensure_safe_subpath(trusted_root, "evidence", "raw", f"{rid}-L0.json", create_dirs=True)
                        if raw_dest.exists():
                            existing_bytes = raw_dest.read_bytes()
                            if existing_bytes == raw_payload:
                                raw_l0_saved += 1
                                raw_l0_bytes += len(raw_payload)
                            else:
                                raw_l0_errors.append({"result_id": rid, "error": "refused_overwrite_content_diff"})
                        else:
                            with open(raw_dest, "xb") as fh:
                                fh.write(raw_payload)
                            raw_l0_saved += 1
                            raw_l0_bytes += len(raw_payload)
                    except Exception as exc:
                        raw_l0_errors.append({"result_id": rid, "error": f"write_blocked:{type(exc).__name__}"})
                else:
                    raw_l0_errors.append({"result_id": rid, "error": "raw_l0_total_bytes_limit_reached"})
            fp_msg = msg_red[:500] if msg_red.strip() else None
            if fp_msg is None and tr_red.strip():
                meaningful = [ln.strip() for ln in tr_red.splitlines() if ln.strip() and not re.match(r"^\s*(at\s+|File\s+\")", ln)]
                fp_msg = ("\n".join(meaningful[:4]) if meaningful else tr_red.strip())[:500]
            final_norm = norm_err(r)
            all_comp, diff_errors, recent_attempts = [], [], []
            total_atts = len(atts)
            for idx_a, (_, h) in enumerate(atts):
                h_norm = norm_err(h)
                same = (h_norm == final_norm) if (h_norm and final_norm) else None
                all_comp.append(same)
                h_sd = h.get("statusDetails") if isinstance(h.get("statusDetails"), dict) else {}
                h_msg = h_sd.get("message") or h.get("message") or h_sd.get("trace") or h.get("trace") or ""
                first_ln = (redact(h_msg).splitlines()[0][:240]) if isinstance(h_msg, str) and h_msg.strip() else None
                if same is False and first_ln and first_ln not in diff_errors:
                    diff_errors.append(first_ln)
                if idx_a >= total_atts - 5:
                    recent_attempts.append({
                        "result_id": safe_id(h["id"]),
                        "status": str(h.get("status") or "unknown").lower(),
                        "created_at": to_iso(h.get("createdDate")),
                        "message_first_line": first_ln,
                        "same_as_final": same,
                    })
            if any(x is False for x in all_comp):
                overall_same = False
            elif all_comp and all(x is True for x in all_comp):
                overall_same = True
            else:
                overall_same = None
            dur = r.get("duration")
            active.append({
                "result_id": rid,
                "test_case_id": safe_id(r["testCaseId"]) if r.get("testCaseId") is not None else None,
                "name": redact(str(r.get("name") or rid)),
                "full_name": redact(r.get("fullName")) if isinstance(r.get("fullName"), str) else None,
                "status": st,
                "created_at": to_iso(r.get("createdDate")),
                "duration_ms": int(dur) if type(dur) is int and dur >= 0 else None,
                "parameters": kv_dict_redacted(r.get("parameters")),
                "environment": kv_dict_redacted(r.get("environment")),
                "phase": "unknown",
                "normalized_message": fp_msg,
                "retries": {
                    "linked_by": atts[-1][0] if atts else None,
                    "hidden_attempts_count": total_atts,
                    "attempts_omitted": max(0, total_atts - 5),
                    "same_as_final": overall_same,
                    "different_attempt_errors": diff_errors[:5],
                    "recent_attempts": recent_attempts,
                },
                "acquisition_level": "L0",
                "acquisition_state": "partial",
                "evidence_ids": [],
            })
    else:
        if counts["skipped"] is not None:
            counts["skipped"] += 1

if len(seen_launch_ids) > 1:
    launch_identity_conflict = True
if len(seen_project_ids) > 1:
    project_identity_mismatch = True
    launch_identity_conflict = True

if launch_identity_conflict:
    l_created_at, l_created_src = None, "identity_conflict"
    l_rev, l_rev_src, l_rev_conflict = None, "identity_conflict", True
    l_name, l_closed = None, None
else:
    if len(explicit_launch_created_vals) == 1:
        l_created_at = next(iter(explicit_launch_created_vals))
        l_created_src = "launch_metadata"
    elif len(explicit_launch_created_vals) > 1:
        l_created_at = None
        l_created_src = "conflict"
    elif scope_mode == "full_launch" and earliest_ts is not None:
        l_created_at = earliest_ts
        l_created_src = "earliest_result_estimate"
    else:
        l_created_at = None
        l_created_src = "unavailable"

    if len(launch_rev_candidates) == 1:
        l_rev, l_rev_src, l_rev_conflict = next(iter(launch_rev_candidates)), "launch_metadata", False
    elif len(launch_rev_candidates) > 1:
        l_rev, l_rev_src, l_rev_conflict = None, "conflict", True
    elif len(result_rev_candidates) == 1:
        l_rev, l_rev_src, l_rev_conflict = next(iter(result_rev_candidates)), "result_metadata", False
    elif len(result_rev_candidates) > 1:
        l_rev, l_rev_src, l_rev_conflict = None, "conflict", True
    else:
        l_rev, l_rev_src, l_rev_conflict = None, "unavailable", False
    l_name = next(iter(launch_names)) if len(launch_names) == 1 else None
    l_closed = (False if False in launch_closed_vals else (True if True in launch_closed_vals else None))

launch_metadata = {
    "launch_name": l_name,
    "launch_closed": l_closed,
    "launch_created_at": l_created_at,
    "launch_created_at_source": l_created_src,
    "earliest_collected_result_at": earliest_ts,
    "launch_revision": l_rev,
    "launch_revision_source": l_rev_src,
    "launch_revision_conflict": l_rev_conflict,
    "observed_launch_ids": sorted(seen_launch_ids)[:5],
    "observed_project_ids": sorted(seen_project_ids)[:5],
    "launch_identity_conflict": launch_identity_conflict,
    "project_identity_mismatch": project_identity_mismatch,
}
raw_l0_writes_ok = (len(raw_l0_errors) == 0)
raw_l0_complete = (
    raw_l0_writes_ok
    and (len(raw_l0_truncated_ids) == 0)
    and (len(raw_l0_conflict_ids) == 0)
    and (not launch_identity_conflict)
)
fp_file = ensure_safe_subpath(trusted_root, "fingerprints", "active.json", create_dirs=True)
fp_file.write_text(json.dumps(active, ensure_ascii=False, indent=2), encoding="utf-8")
summary = {
    "collection_scope": scope_mode,
    "unique_results": len(seen),
    "duplicates_skipped": dups,
    "conflicting_duplicates": len(drift_conflicts),
    "drift_conflict_ids": sorted(drift_conflict_set),
    "launch_metadata": launch_metadata,
    "raw_l0_evidence_saved": raw_l0_saved,
    "raw_l0_evidence_expected": raw_l0_expected,
    "raw_l0_writes_ok": raw_l0_writes_ok,
    "raw_l0_evidence_complete": raw_l0_complete,
    "raw_l0_truncated_ids": raw_l0_truncated_ids,
    "raw_l0_conflict_ids": raw_l0_conflict_ids,
    "raw_l0_evidence_error_count": len(raw_l0_errors),
    "raw_l0_evidence_errors": raw_l0_errors,
    "counts": counts,
    "unlinked_hidden": unlinked,
    "active_result_ids": [a["result_id"] for a in active],
    "passed_after_retry": passed_after_retry,
    "muted_failures": muted,
}
sum_file = ensure_safe_subpath(trusted_root, "inventory", "summary.json", create_dirs=True)
sum_file.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
print(json.dumps({
    "scope": scope_mode,
    "unique": len(seen),
    "dups": dups,
    "conflicting_duplicates": len(drift_conflicts),
    "launch_metadata": launch_metadata,
    "raw_l0_evidence_saved": raw_l0_saved,
    "raw_l0_evidence_expected": raw_l0_expected,
    "raw_l0_writes_ok": raw_l0_writes_ok,
    "raw_l0_evidence_complete": raw_l0_complete,
    "raw_l0_truncated_count": len(raw_l0_truncated_ids),
    "raw_l0_conflict_count": len(raw_l0_conflict_ids),
    "raw_l0_evidence_error_count": len(raw_l0_errors),
    "raw_l0_evidence_errors_sample": raw_l0_errors[:10],
    "counts": counts,
    "unlinked_hidden": unlinked,
}, ensure_ascii=False))
```

**Fallback без Python:** дедуплицируй результаты по `result.id` прямо в леджере пагинации и раскладывай на `active` / `muted` / `hidden` / `passed_after_retry` вручную батчами по 10–20 записей.

---

## Рецепт 2: Безопасное извлечение из большого / spilled JSON ответа MCP (одиночный результат, выбранное вложение, второй проход сохранения или страница списка)

**Аргументы:**
- Одиночный результат (`L1`/`L2`/`L3`): `<spill_json_or_dash> <run_dir_or_dash> <expected_result_id> [--level L1|L2|L3] [comma_corr_keys]` *(сводка ≤ 8192 байт UTF-8; передай `-` вместо `<spill_json>` для чтения короткого inline JSON ответа MCP из `stdin` — например при падении в `@BeforeAll`/setup без spill-файла — и всегда передавай `--level L3` при разборе ответа L3, чтобы `acquisition_level: "L3"` и канонический `evidence/raw/<expected_result_id>-L3.json` создавались автоматически даже при пустых `scenario`/`fixtures`/`attachments` (`empty_l3_details: true`) или одном скриншоте, а наличие реальных непустых текстовых вложений отдельно отражалось в `has_text_attachments: true|false`; при передаче `<run_dir>` автоматически сохраняет ограниченную ≤ 1 МБ очищенную выдержку результата в неизменяемый `evidence/raw/<expected_result_id>-L1.json` / `-L2.json` / `-L3.json` (при новом содержимом того же уровня — версионированный `-v2.json`..`-v9.json`), очищенные текстовые вложения в `evidence/attachments/<expected_result_id>/` **в эвристическом диагностическом приоритете** — уникальные вложения раньше повторов однотипных чистых запросов без ошибок и без диагностических `WARN` (`max_p == 0`, ≤ 262 144 символов, ≥ 12 букв/цифр шаблона) и точных дублей очищенного содержимого; внутри уникальных: ошибки с прямой/1-hop корреляцией → ошибки шага падения → ошибки по расширенной корреляции → прочие не-чужие ошибки (`HTTP 4xx/5xx`, `*Exception`/`*Error`, `ERROR`/`FATAL`, ненулевые бизнес-коды, ошибки `upstream`; внутри уровня: ответы/логи → нейтральные → запросы) → прямо-коррелированные не-запросы (ответы/логи/нейтральные) → прямо-коррелированные запросы → 1-hop/расширенные совпадения → чужие ошибки → диагностические `WARN` → прочие не-запросы (ответы/логи/нейтральные) → прочие запросы → прочие, а повторные/однотипные дубли запросов уходят в конец очереди сохранения — и скриншоты в `evidence/screenshots/<expected_result_id>/`)*
- Выбранное текстовое вложение (`L3` drilldown, строго read-only — на диск ничего не пишет): `<spill_json> <run_dir_or_dash> <expected_result_id> --attachment <att_id_or_name> [offset_chars] [limit_chars] [search_query]` *(работает по префиксу до 10 МБ UTF-8, выдаёт очищенный от секретов фрагмент или совпадения поиска ≤ 16384 байт UTF-8; в режиме поиска `char_offset` — 0-индекс начала совпавшей строки, выдаётся не более одной записи на совпавшую строку; бинарные вложения, встроенные `<svg>` даже с BOM/комментариями, `data:` URI без текстового MIME или с бинарным хвостом и картинки отклоняются с явной ошибкой без дампа base64)*
- Второй проход сохранения оставшихся текстовых вложений (`L3`, если в первом проходе сработал лимит 20 файлов / 25 МБ): `<spill_json> <run_dir> <expected_result_id> --save-attachments <id_or_name_or_glob,...> [extra_selector ...]` *(принимает ID, точные имена — все точные селекторы разрешаются глобально раньше любых glob-масок — или glob-маски через запятую / отдельными аргументами, например `"TR_*,*tariff*"`; заранее резервирует слот постоянного манифеста `evidence/raw/<expected_result_id>-saved-pass-<N>.json` до записи файлов и завершается с кодом `1` при невозможности записать манифест; возвращает `manifest_saved_to` в сводке ≤ 8192 байт)*
- Страница списка (`L0` list-режим): `<spill_json> <run_dir_or_dash> [--list]` *(аргумент 3 опущен или равен `--list` — возвращает компактную очищенную сводку страницы и метаданные пагинации ≤ 4096 байт; для полной сборки `inventory/summary.json` передай этот же spill-файл напрямую в Рецепт 1)*
*(передай `-` вместо `<run_dir>` в read-only профиле `minimal` — файлы и скриншоты на диск не пишутся!)*

**Безопасность и гарантии:**
- проверка всех предков (кроме системных `/tmp`, `/var`, `/etc`) и каждого сегмента пути на симлинки **до** `resolve()` и `mkdir()`;
- уникальные пути скриншотов `evidence/screenshots/<expected_id>/shot-N.<ext>` без перезаписи, проверка магических байтов (`PNG`/`JPEG`/`GIF`/`WEBP`); *ограничение конфиденциальности: бинарные пиксели скриншотов не могут быть отредактированы регулярными выражениями — не шарь `alla-runs/` наружу без ревью, если на экране возможны секреты/ПДн*;
- редактирование секретов (включая многострочные и оборванные PEM-блоки, многострочные массивы и вложенные объекты под чувствительными ключами, `*_token`/`*_secret`/`*_password`/`api_key`/`private_key` и схемы `token=Bearer ...`) выполняется по **целому** логическому тексту **до** разбиения на строки, поиска, сохранения на диск и вывода;
- автоматическое сохранение ограниченной (≤ 1 МБ) очищенной сводки результата в неизменяемый файл по уровню сбора `evidence/raw/<expected_id>-L1.json` / `-L2.json` / `-L3.json` (`message` ≤ 64 КБ, `trace` ≤ 256 КБ, `failed_step_*` с флагами усечения, приоритетные `log_extracts` и `all_attachments`, поэтому эскалация `L1 → L2 → L3` никогда не блокирует более богатый снимок!) и **приоритетное** сохранение очищенных текстовых вложений в `evidence/attachments/<expected_id>/att-N-<slug>.txt` (без перезаписи и симлинков, до 20 вложений и 25 МБ суммарно, каждый файл строго ≤ 10 МБ UTF-8 **после** редактирования, с флагом `saved_truncated` при обрезке; при нехватке лимита оставшиеся нужные вложения добираются вторым проходом `--save-attachments` с сохранением постоянного манифеста `evidence/raw/<expected_id>-saved-pass-<N>.json`), плюс каталог `all_attachments` (до 30 приоритетных записей в stdout и до 250 в raw-снимке с `attachment_id`, `name`, `kind`, `size_bytes`, `saved_to`); для JSON-массивов `log_extracts` форматирует элементы компактно — дословные цитаты для `evidence/<EID>.json` бери из сохранённого файла или среза `--attachment`;
- разбор корневого `scenario` + `fixtures` с **независимым** сохранением `failed_step_message` / `failed_step_trace` (даже если есть result-level сообщение!), `failed_step_attachment_ids` и редактированных `secondary_failures`;
- классификация вложений по байтовому лимиту (10 МБ UTF-8), разделение границ событий для JSON-массивов, запрет 1-hop расширения на неоднозначных многооперационных строках и защита `step_corr_pairs`/`base_pairs`/1-hop/сопоставления общих логов от конфликтующих значений установленных однозначных `correlation_id`, значения корреляции длиной 1–256 символов, **приоритет отбора (в т.ч. при 12-строчном отсечении), сохранения и сжатия строк `ERROR`/исключений (`*Exception`, PascalCase `*Error` вроде `AssertionError`/`TypeError`/`XError`)/ненулевых бизнес-`*Code` (`statusCode`, `bankErrorCode`, `resultCode` и т.д.)/непустых `*errorMessage` любой длины/`HTTP 4xx–5xx` (включая `503 Service Unavailable`, HTML-страницы шлюзов `<h1>503</h1>`, `"status": 503`, `Status: 503`, `Response code: 503` и ошибки `upstream`) > диагностических `WARN` отказа/таймаута > `INFO`** (без ложных срабатываний на `statusCode: 200`/`206`, `errorCode: 0`, `error`/`*Error`/`*Exception` со значением `null`/`false`/`0.0` в KV/JSON/XML, `amount: 500`, `status=503.50`), **демотирование точных дублей очищенного содержимого (для необрезанных вложений) и повторяющихся однотипных чистых HTTP-запросов без ошибок и без диагностических `WARN` (`max_p == 0`, необрезанные ≤ 262 144 символов, ≥ 12 букв/цифр шаблона)** в конец 20-файловой очереди, эвристическое предпочтение ответов/логов и нейтральных вложений перед чистыми запросами внутри сопоставимых уровней (при сохранении приоритета коррелированных вложений операции над некоррелированными), непустая fallback-выдержка (первые 4 + последние 4 непустые строки с `fallback_excerpt: true`, включая непустой ответ вроде `[]`) для `own_attachment` без явных маркеров ошибки и **центрированное окно 600 символов** вокруг совпадения ошибки/бизнес-кода на длинных строках логов пода;
- кросс-платформенно (и для LF, и для CRLF) гарантированно **валидный JSON** (включая очистку одиноких UTF-16 суррогатов) в пределах бюджета режима (`≤ 8192` байт для сводки результата и `--save-attachments`, `≤ 16384` байт для `--attachment`, `≤ 4096` байт для `--list`) с логарифмическим усечением списков и точным флагом `truncated` на любую потерю данных.

```python
import base64, fnmatch, hashlib, json, os, pathlib, re, sys

SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
SYSTEM_SYMLINKS = frozenset({"/tmp", "/var", "/etc"})
MAX_SPILL_BYTES = 50 * 1024 * 1024
MAX_CLASSIFY_BYTES = 10 * 1024 * 1024
MAX_RAW_MSG_BYTES = 64 * 1024
MAX_RAW_TRACE_BYTES = 256 * 1024
MAX_RAW_PRE_REDACT_BYTES = 1024 * 1024
MAX_LIST_STDOUT_BYTES = 4096
MAX_STDOUT_BYTES = 8192
MAX_ATT_STDOUT_BYTES = 16384
MAX_LINE_CHARS = 600
MAX_LOG_EXTRACTS = 6
MAX_SAVED_TEXT_ATTS = 20
MAX_TOTAL_SAVED_TEXT_BYTES = 25 * 1024 * 1024
MAX_CATALOG_ATTS = 30
MAX_DETAILS_SNAP_BYTES = 1024 * 1024
MAX_DETAILS_LOG_EXTRACTS = 30
MAX_DETAILS_CATALOG_ATTS = 250
MAX_PASS_MANIFEST_BYTES = 256 * 1024
LINE_BREAK_RE = re.compile(r"\r\n|[\n\r\x0b\x0c\x1c-\x1e\x85\u2028\u2029]")
U_WORD_ESC_RE = re.compile(r"(?<!\\)(\\+)u00([2-7][0-9a-fA-F])")
IMG_MIMES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})
IMG_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp")
BIN_MIMES = frozenset({
    "application/pdf", "application/zip", "application/x-zip-compressed", "application/gzip", "application/x-gzip",
    "application/octet-stream", "application/x-tar",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
})
BIN_EXTS = (".pdf", ".zip", ".gz", ".tar", ".bin", ".exe", ".dll", ".so", ".mp4", ".webm", ".avi", ".mov", ".mp3", ".wav", ".xlsx", ".docx", ".pptx", ".bmp", ".ico")
B64_BIN_PREFIXES = ("iVBORw0KGgo", "/9j/", "R0lGOD", "UklGR", "JVBERi0", "UEsDB", "UEsFB", "UEsHC", "H4sI")
DATA_URI_SVG_RE = re.compile(r"^\s*data:image/svg\+xml\b", re.I)
DATA_URI_B64_RE = re.compile(r"^\s*data:([^,\r\n]{0,160});base64,([\s\S]*)", re.I)
DATA_URI_ANY_RE = re.compile(r"^\s*data:([^,\r\n]{0,160}),", re.I)
TEXT_DATA_URI_MIMES = frozenset({
    "text/plain", "text/html", "text/xml", "text/csv", "text/tab-separated-values",
    "application/json", "application/xml", "application/x-ndjson",
})
BIN_MIME_HINT_RE = re.compile(r"(?:^(?:image|video|audio)/|pdf|zip|gzip|octet-stream|tar|compressed|rar|7z|spreadsheet|wordprocessing|presentation)", re.I)
JSON_STR_END_RE = re.compile(r'(?<!\\)\\*"[ \t]{0,32}(?:[}\]]|,[ \t]{0,32}(?:\\{0,8}"|[\{\[]))')
JSON_KEY_LINE_RE = re.compile(r'(?:\\{0,8}")[^"\r\n]{1,120}(?:\\{0,8}")[ \t]{0,16}:')
PEM_BEGIN_RE = re.compile(r"-----BEGIN [A-Z0-9 ]{0,64}PRIVATE KEY-----")
PEM_END_RE = re.compile(r"-----END [A-Z0-9 ]{0,64}PRIVATE KEY-----")
SECRET_RES = (
    (re.compile(r"(?i)(bearer\s+|api-token\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1[REDACTED]"),
    (re.compile(r"(?i)(bearer\s+|api-token\s+)[A-Za-z0-9._~+/=-]+\Z"), r"\1[REDACTED]"),
    (re.compile(r"(?i)([a-z][a-z0-9+.-]{1,15}://[^/\s:@]*:)[^/\s@]+(@)"), r"\1[REDACTED]\2"),
    (re.compile(r"(?i)(https?://[^/\s:@]+:)(?![0-9]{1,5}\Z)[^/\s@]+\Z"), r"\1[REDACTED]"),
)
KV_SECRET_KEY_RE = re.compile(
    r"(?i)("
    r"(?:authorization|cookie|password|passwd|secret|credentials?|private[-_]?key|api[-_]?key|token)[A-Za-z0-9_-]{0,32}"
    r"|(?<![A-Za-z0-9])auth(?:[-_]?(?:header|value|data|key|secret|token|pass(?:word)?|cred(?:ential)?s?))?"
    r")(?![A-Za-z0-9_-])(?:\\{0,8}[\"'])?[ \t]*[:=][ \t]*"
)
KV_NEXT_PAIR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*(?::|=(?!=).)")
YAML_KEY_LINE_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]*:(?:[ \t\r\n]|$)")
YAML_BLOCK_RE = re.compile(r"^[|>][+-]?\d*[+-]?$")
FULL_LINE_KEYS = frozenset({"authorization", "proxy-authorization", "cookie", "set-cookie"})
AUTH_SCHEMES = frozenset({"bearer", "basic", "digest", "token", "apikey", "api-key", "oauth", "ntlm", "negotiate", "bot", "key", "aws4-hmac-sha256"})

def clean_utf8(text):
    if not isinstance(text, str):
        return ""
    return text.encode("utf-8", errors="replace").decode("utf-8")

def _decode_u_word(m):
    ch = chr(int(m.group(2), 16))
    return ch if (ch.isalnum() or ch in "_-") else m.group(0)

def _scan_quoted_val(text, start, n):
    ch = text[start]
    scan_lim = min(n, start + 65536)
    if ch == "'":
        i = start + 1
        first_eol = None
        while i < scan_lim:
            c = text[i]
            if c in "\r\n":
                if first_eol is None:
                    first_eol = i
                i += 2 if text[i : i + 2] == "\r\n" else 1
                k = i
                while k < scan_lim and text[k] in " \t":
                    k += 1
                if k < scan_lim and JSON_KEY_LINE_RE.match(text, k):
                    return first_eol, "'[REDACTED]'"
                continue
            if c == "\\" and i + 1 < scan_lim:
                i += 2
                continue
            if c == "'":
                return i + 1, "'[REDACTED]'"
            i += 1
        return (first_eol if first_eol is not None else i), "'[REDACTED]'"
    bs = 0
    while start + bs < n and text[start + bs] == "\\":
        bs += 1
    if start + bs < n and text[start + bs] == '"':
        q_tok = "\\" * bs + '"'
        i = start + bs + 1
        first_eol = None
        while i < scan_lim:
            c = text[i]
            if c in "\r\n":
                if first_eol is None:
                    first_eol = i
                i += 2 if text[i : i + 2] == "\r\n" else 1
                k = i
                while k < scan_lim and text[k] in " \t":
                    k += 1
                if bs == 0 and k < scan_lim and JSON_KEY_LINE_RE.match(text, k):
                    return first_eol, f"{q_tok}[REDACTED]{q_tok}"
                continue
            if c == "\\":
                run = 0
                while i + run < scan_lim and text[i + run] == "\\":
                    run += 1
                if i + run < scan_lim and text[i + run] == '"':
                    if (bs == 0 and run % 2 == 0) or (bs > 0 and run == bs):
                        return i + run + 1, f"{q_tok}[REDACTED]{q_tok}"
                    i += run + 1
                    continue
                i += run
                continue
            if c == '"' and bs == 0:
                return i + 1, f"{q_tok}[REDACTED]{q_tok}"
            i += 1
        return (first_eol if first_eol is not None else i), f"{q_tok}[REDACTED]{q_tok}"
    return None, None

def _consume_indented_block(text, start_pos, n, base_indent, allow_keys=False):
    last_end = start_pos
    scan = start_pos
    while scan < n:
        if text[scan : scan + 2] == "\r\n":
            nl_end = scan + 2
        elif text[scan] in "\r\n":
            nl_end = scan + 1
        else:
            break
        k = nl_end
        while k < n and text[k] in " \t":
            k += 1
        ind = k - nl_end
        if k >= n or text[k] in "\r\n":
            scan = k
            continue
        if ind <= base_indent:
            break
        if (not allow_keys) and (
            text[k] in "{}[]" or JSON_KEY_LINE_RE.match(text, k) or YAML_KEY_LINE_RE.match(text, k)
        ):
            break
        while k < n and text[k] not in "\r\n":
            k += 1
        last_end = k
        scan = k
    return last_end

def redact_kv_values(text):
    out, pos, n = [], 0, len(text)
    cached_eol = -1
    for m in KV_SECRET_KEY_RE.finditer(text):
        if m.start() < pos:
            continue
        key = m.group(1).lower()
        val_start = m.end()
        ls = text.rfind("\n", 0, m.start()) + 1
        b_ind = 0
        while ls + b_ind < m.start() and text[ls + b_ind] in " \t":
            b_ind += 1
        if text[ls + b_ind : ls + b_ind + 2] == "- ":
            b_ind += 2
        from_indented_nl = False
        if val_start < n and text[val_start] in "\r\n":
            nl_end = val_start + 2 if text[val_start : val_start + 2] == "\r\n" else val_start + 1
            pk = nl_end
            while pk < n and text[pk] in " \t":
                pk += 1
            ind_next = pk - nl_end
            pk2 = pk
            while pk2 < n and text[pk2] in " \t\r\n":
                pk2 += 1
            if pk2 < n and (
                text[pk2] in "[{"
                or (text[pk2] in "\"'\\" and not JSON_KEY_LINE_RE.match(text, pk2))
                or text[pk2].isdigit()
                or (text[pk2] == "-" and pk2 + 1 < n and text[pk2 + 1].isdigit())
            ):
                val_start = pk2
            elif (
                ind_next > b_ind
                and pk < n
                and text[pk] not in "\r\n{}[]"
                and not JSON_KEY_LINE_RE.match(text, pk)
                and not YAML_KEY_LINE_RE.match(text, pk)
            ):
                val_start = pk
                from_indented_nl = True
        out.append(text[pos:val_start])
        if val_start >= n:
            pos = n
            break
        is_full = key in FULL_LINE_KEYS or key.endswith(("authorization", "cookie")) or key.startswith(("authorization", "cookie"))
        if not is_full and text.startswith("[REDACTED]", val_start):
            after_r = val_start + 10
            if after_r >= n or text[after_r] in " \t\r\n\",;}]":
                out.append("[REDACTED]")
                pos = after_r
                continue
        ch = text[val_start]
        if ch in ("[", "{") and not text.startswith("[REDACTED]", val_start):
            open_ch = ch
            close_ch = "]" if ch == "[" else "}"
            depth, i, in_q, q_bs = 0, val_start, None, 0
            saw_escaped_delim = False
            while i < n:
                c = text[i]
                if in_q == "'":
                    if c == "\\" and i + 1 < n:
                        i += 2
                        continue
                    if c == "'":
                        in_q = None
                    i += 1
                    continue
                if in_q == '"':
                    if c == "\\":
                        run = 0
                        while i + run < n and text[i + run] == "\\":
                            run += 1
                        if i + run < n and text[i + run] == '"':
                            if (q_bs == 0 and run % 2 == 0) or (q_bs > 0 and run == q_bs):
                                in_q = None
                            i += run + 1
                            continue
                        i += run
                        continue
                    if c == '"' and q_bs == 0:
                        in_q = None
                    i += 1
                    continue
                if c == "\\":
                    run = 0
                    while i + run < n and text[i + run] == "\\":
                        run += 1
                    if i + run < n and text[i + run] == '"':
                        in_q, q_bs = '"', run
                        saw_escaped_delim = True
                        i += run + 1
                        continue
                    i += run
                    continue
                if c == '"':
                    in_q, q_bs = '"', 0
                elif c == "'":
                    in_q, q_bs = "'", 0
                elif c == open_ch:
                    depth += 1
                elif c == close_ch:
                    depth -= 1
                    if depth == 0:
                        i += 1
                        break
                i += 1
            if depth == 0:
                if saw_escaped_delim:
                    out.append('\\"[REDACTED]\\"')
                elif open_ch == "[":
                    out.append('["[REDACTED]"]')
                else:
                    out.append('{"[REDACTED]":"[REDACTED]"}')
            else:
                out.append('"[REDACTED]"')
            pos = i
        elif ch in ("\\", '"', "'"):
            q_end, q_rep = _scan_quoted_val(text, val_start, n)
            if q_end is not None:
                out.append(q_rep)
                pos = q_end
            else:
                i = val_start
                stop = "\r\n" if is_full else " \t\r\n\"',;}]"
                while i < n and text[i] not in stop:
                    i += 1
                out.append("[REDACTED]")
                pos = i
        else:
            i = val_start
            if is_full:
                if val_start > cached_eol:
                    nl_n = text.find("\n", val_start)
                    nl_r = text.find("\r", val_start)
                    if nl_n == -1:
                        cached_eol = nl_r if nl_r != -1 else n
                    elif nl_r == -1:
                        cached_eol = nl_n
                    else:
                        cached_eol = nl_n if nl_n < nl_r else nl_r
                eol = cached_eol
                m_jend = JSON_STR_END_RE.search(text, val_start, eol)
                if m_jend is not None:
                    i = m_jend.start()
                else:
                    i = eol
                    while i < n:
                        nl_end = i + 2 if text[i : i + 2] == "\r\n" else (i + 1 if text[i] in "\r\n" else i)
                        if nl_end == i or nl_end >= n or text[nl_end] not in " \t":
                            break
                        k = nl_end
                        while k < n and text[k] in " \t":
                            k += 1
                        if k >= n or text[k] in "\r\n{}[]" or JSON_KEY_LINE_RE.match(text, k):
                            break
                        while k < n and text[k] not in "\r\n":
                            k += 1
                        i = k
            else:
                while i < n and text[i] not in " \t\r\n\"',;}]":
                    i += 1
                raw_tok = text[val_start:i]
                first_tok = raw_tok.lower()
                if YAML_BLOCK_RE.fullmatch(raw_tok):
                    eol_b = i
                    while eol_b < n and text[eol_b] in " \t":
                        eol_b += 1
                    if eol_b >= n or text[eol_b] in "\r\n#":
                        while eol_b < n and text[eol_b] not in "\r\n":
                            eol_b += 1
                        i = _consume_indented_block(text, eol_b, n, b_ind, allow_keys=True)
                elif from_indented_nl:
                    while i < n and text[i] not in "\r\n{}[]":
                        i += 1
                    i = _consume_indented_block(text, i, n, b_ind, allow_keys=False)
                elif first_tok in AUTH_SCHEMES and i < n:
                    j = i
                    if text[j] in " \t":
                        while j < n and text[j] in " \t":
                            j += 1
                    elif text[j] in "\r\n":
                        nl_end = j + 2 if text[j : j + 2] == "\r\n" else j + 1
                        if nl_end < n and text[nl_end] in " \t":
                            j = nl_end
                            while j < n and text[j] in " \t":
                                j += 1
                        else:
                            j = i
                    if j > i and j < n and text[j] not in "\r\n{}[]":
                        if text[j] in ("\\", '"', "'"):
                            if not JSON_KEY_LINE_RE.match(text, j):
                                q_end, _ = _scan_quoted_val(text, j, n)
                                if q_end is not None:
                                    i = q_end
                        else:
                            k = j
                            while k < n and text[k] not in " \t\r\n\"',;}]":
                                k += 1
                            if k > j and not KV_NEXT_PAIR_RE.match(text[j:k]):
                                i = k
                    elif j > i and text.startswith("[REDACTED]", j):
                        i = j + 10
            out.append("[REDACTED]")
            pos = i
    out.append(text[pos:])
    return "".join(out)

def redact_pem_blocks(text):
    if "PRIVATE KEY-----" not in text:
        return text
    out, pos = [], 0
    while True:
        m_b = PEM_BEGIN_RE.search(text, pos)
        if not m_b:
            out.append(text[pos:])
            return "".join(out)
        out.append(text[pos : m_b.start()])
        out.append("[REDACTED]")
        m_e = PEM_END_RE.search(text, m_b.end())
        if not m_e:
            return "".join(out)
        pos = m_e.end()

def redact(text):
    if not isinstance(text, str):
        return ""
    text = clean_utf8(text)
    if "u00" in text and "\\" in text:
        text = U_WORD_ESC_RE.sub(_decode_u_word, text)
    text = redact_pem_blocks(text)
    for rx, rep in SECRET_RES:
        text = rx.sub(rep, text)
    return redact_kv_values(text)

def cap_utf8_text(s, max_bytes):
    s = clean_utf8(s)
    if len(s) <= max_bytes // 4:
        return s, False
    b = s.encode("utf-8")
    if len(b) <= max_bytes:
        return s, False
    return b[:max_bytes].decode("utf-8", errors="ignore"), True

def safe_slug(name, max_len=40):
    s = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._-")
    if not s or s in (".", ".."):
        s = "attachment"
    return s[:max_len]

def check_ancestors_no_symlink(raw_path):
    p = pathlib.Path(os.path.abspath(str(raw_path)))
    for anc in (p, *p.parents):
        if str(anc) in SYSTEM_SYMLINKS:
            continue
        if anc.is_symlink():
            raise ValueError(f"Symlink ancestor rejected: {anc}")
    return p

def within_root(trusted_root, target):
    return os.path.commonpath([str(trusted_root), str(target.resolve())]) == str(trusted_root)

def ensure_safe_subpath(trusted_root, *parts, create_dirs=False):
    cur = trusted_root
    for idx, part in enumerate(parts):
        if part in ("", ".", "..") or "/" in part or "\\" in part:
            raise ValueError(f"Unsafe segment: {part!r}")
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"Symlink rejected: {cur}")
        if not within_root(trusted_root, cur):
            raise ValueError(f"Path escapes trusted root: {cur}")
        is_last = idx == len(parts) - 1
        if create_dirs and not is_last and not cur.exists():
            cur.mkdir()
        if cur.exists() and not within_root(trusted_root, cur):
            raise ValueError(f"Path escapes trusted root: {cur}")
    if not within_root(trusted_root, cur.parent):
        raise ValueError(f"Parent escapes trusted root: {cur.parent}")
    return cur

def detect_image_ext(blob):
    if blob.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if blob.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if blob.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if len(blob) >= 12 and blob[:4] == b"RIFF" and blob[8:12] == b"WEBP":
        return ".webp"
    return None

def looks_like_binary_base64(content):
    stripped = content.lstrip()
    head = stripped[:96]
    if not any(head.startswith(p) for p in B64_BIN_PREFIXES):
        return False
    sample = re.sub(r"\s+", "", stripped[:512])
    if len(sample) < 4 or not re.fullmatch(r"[A-Za-z0-9+/=]+", sample):
        return False
    pad_len = (len(sample) // 4) * 4
    if pad_len < 4:
        return False
    try:
        blob = base64.b64decode(sample[:pad_len], validate=True)
    except Exception:
        return False
    return (
        detect_image_ext(blob) is not None
        or blob.startswith((b"%PDF-", b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08", b"\x1f\x8b"))
    )

def is_inline_svg(text):
    s = text[:262144].lstrip("\ufeff \t\r\n")
    for _ in range(32):
        if s.startswith("<!--"):
            end = s.find("-->", 4)
            if end == -1:
                return bool(re.search(r"<svg(?:\s|>|/)", text[:262144], re.I))
            s = s[end + 3 :].lstrip(" \t\r\n")
        elif s.startswith("<?"):
            end = s.find("?>", 2)
            if end == -1:
                return False
            s = s[end + 2 :].lstrip(" \t\r\n")
        elif s[:9].lower() == "<!doctype":
            end = s.find(">", 9)
            if end == -1:
                return False
            s = s[end + 1 :].lstrip(" \t\r\n")
        else:
            break
    return bool(re.match(r"<svg(?:\s|>|/)", s, re.I))

def classify_binary_attachment(mime, name, content):
    nl = name.lower()
    head_clean = content[:2048].lstrip("\ufeff")
    if mime == "image/svg+xml" or nl.endswith(".svg") or DATA_URI_SVG_RE.match(head_clean) or is_inline_svg(content):
        return "svg_excluded"
    if mime in IMG_MIMES or nl.endswith(IMG_EXTS):
        return "raster_image"
    m_du = DATA_URI_B64_RE.match(head_clean)
    if m_du:
        du_mime = m_du.group(1).split(";", 1)[0].strip().lower()
        if du_mime == "image/svg+xml":
            return "svg_excluded"
        return "binary_data_uri"
    m_any = DATA_URI_ANY_RE.match(head_clean)
    if m_any:
        du_mime = m_any.group(1).split(";", 1)[0].strip().lower()
        if du_mime == "image/svg+xml":
            return "svg_excluded"
        if (not du_mime) or BIN_MIME_HINT_RE.search(du_mime) or (not du_mime.startswith("text/") and du_mime not in TEXT_DATA_URI_MIMES):
            return "binary_data_uri"
    if mime.startswith(("image/", "video/", "audio/")) or mime in BIN_MIMES or (mime and BIN_MIME_HINT_RE.search(mime)) or nl.endswith(BIN_EXTS):
        return "binary_mime_or_ext"
    if "\x00" in content:
        return "null_bytes"
    if looks_like_binary_base64(content):
        return "binary_base64_signature"
    return None

def is_unique_token(val):
    if len(val) >= 10 and val.isdigit():
        return True
    return len(val) >= 8 and any(c.isalpha() for c in val) and any(c.isdigit() for c in val)

def unwrap_mcp_payload(obj):
    if isinstance(obj, str):
        try:
            return unwrap_mcp_payload(json.loads(obj))
        except Exception as exc:
            raise ValueError(f"Malformed JSON string payload: {exc}")
    if isinstance(obj, dict):
        if obj.get("isError") is True:
            raise ValueError("MCP tool response has isError=true")
        if "error" in obj and obj["error"] is not None and "content" not in obj and "items" not in obj and "results" not in obj:
            raise ValueError(f"MCP JSON-RPC error envelope: {redact(str(obj['error']))[:120]}")
        if isinstance(obj.get("result"), dict) and "content" not in obj:
            return unwrap_mcp_payload(obj["result"])
        if isinstance(obj.get("content"), list) and obj["content"] and all(isinstance(x, dict) and x.get("type") == "text" and isinstance(x.get("text"), str) for x in obj["content"]):
            joined = "\n".join(x["text"] for x in obj["content"]).strip()
            try:
                return unwrap_mcp_payload(json.loads(joined))
            except Exception as exc:
                raise ValueError(f"Malformed MCP text content payload: {exc}")
    if isinstance(obj, list) and obj and all(isinstance(x, dict) and x.get("type") == "text" and isinstance(x.get("text"), str) for x in obj):
        joined = "\n".join(x["text"] for x in obj).strip()
        try:
            return unwrap_mcp_payload(json.loads(joined))
        except Exception as exc:
            raise ValueError(f"Malformed MCP text list payload: {exc}")
    return obj

def render_json(obj):
    return json.dumps(obj, ensure_ascii=False, indent=2) + "\n"

def worst_case_bytes(obj):
    return len(render_json(obj).replace("\n", "\r\n").encode("utf-8", errors="replace"))

def emit_bounded_json(obj, max_bytes, trim_list_key=None):
    if trim_list_key and isinstance(obj.get(trim_list_key), list) and worst_case_bytes(obj) > max_bytes:
        orig_list = obj[trim_list_key]
        obj["truncated"] = True
        lo, hi = 0, len(orig_list)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            obj[trim_list_key] = orig_list[:mid]
            if worst_case_bytes(obj) <= max_bytes:
                lo = mid
            else:
                hi = mid - 1
        obj[trim_list_key] = orig_list[:lo]
    if worst_case_bytes(obj) > max_bytes:
        obj = {"error": str(obj.get("error") or "output_budget_exceeded")[:80], "truncated": True}
    sys.stdout.write(render_json(obj))

def compute_slice_lines(red_text, offset, sub, total_lines):
    total_chars = len(red_text)
    eff_off = min(offset, total_chars)
    mid_crlf = eff_off > 0 and eff_off < total_chars and red_text[eff_off - 1] == "\r" and red_text[eff_off] == "\n"
    prefix_breaks = len(LINE_BREAK_RE.findall(red_text[:eff_off]))
    if mid_crlf:
        prefix_breaks = max(0, prefix_breaks - 1)
    if not sub:
        base = min(max(1, total_lines), prefix_breaks + 1)
        return base, base
    start_line = prefix_breaks + 1
    breaks = len(LINE_BREAK_RE.findall(sub))
    if sub.endswith("\r\n") or (sub and LINE_BREAK_RE.fullmatch(sub[-1])):
        breaks -= 1
    end_line = min(max(1, total_lines), start_line + max(0, breaks))
    return start_line, end_line

if len(sys.argv) < 2:
    print(json.dumps({"error": "missing spill_json argument"}))
    sys.exit(2)

list_mode = len(sys.argv) < 4 or sys.argv[3] == "--list"
att_mode = (not list_mode) and len(sys.argv) >= 5 and sys.argv[4] == "--attachment"
save_mode = (not list_mode) and (not att_mode) and len(sys.argv) >= 5 and sys.argv[4] == "--save-attachments"
expected_id = None
if not list_mode:
    expected_id = str(sys.argv[3])
    if expected_id in (".", "..") or not SAFE_ID_RE.fullmatch(expected_id):
        print(json.dumps({"error": "unsafe expected_id"}))
        sys.exit(2)

requested_level = None
corr_arg = None
if not list_mode and not att_mode and not save_mode:
    rem_args = sys.argv[4:]
    i_a = 0
    while i_a < len(rem_args):
        a_tok = rem_args[i_a]
        if a_tok == "--level":
            if i_a + 1 >= len(rem_args) or rem_args[i_a + 1] not in ("L1", "L2", "L3"):
                print(json.dumps({"error": "invalid_level"}))
                sys.exit(2)
            requested_level = rem_args[i_a + 1]
            i_a += 2
        elif a_tok.startswith("--level="):
            lv_v = a_tok.split("=", 1)[1]
            if lv_v not in ("L1", "L2", "L3"):
                print(json.dumps({"error": "invalid_level"}))
                sys.exit(2)
            requested_level = lv_v
            i_a += 1
        elif a_tok.startswith("--"):
            print(json.dumps({"error": f"unknown_flag:{a_tok[:40]}"}))
            sys.exit(2)
        elif corr_arg is None:
            corr_arg = a_tok
            i_a += 1
        else:
            print(json.dumps({"error": "unexpected_extra_argument"}))
            sys.exit(2)

raw_save_args = []
if save_mode:
    if len(sys.argv) < 3 or sys.argv[2] == "-":
        print(json.dumps({"error": "save_attachments_requires_run_dir"}))
        sys.exit(2)
    raw_save_args = [s.strip() for s in sys.argv[5:] if s.strip()]
    if not raw_save_args:
        print(json.dumps({"error": "missing_save_selectors"}))
        sys.exit(2)

att_selector = None
att_offset = 0
att_limit = 4000
att_query = None
if att_mode:
    if len(sys.argv) < 6 or not sys.argv[5]:
        print(json.dumps({"error": "missing_attachment_selector"}))
        sys.exit(2)
    att_selector = str(sys.argv[5])
    if len(sys.argv) >= 7:
        try:
            att_offset = int(sys.argv[6])
            if att_offset < 0:
                raise ValueError("negative offset")
        except Exception:
            print(json.dumps({"error": "invalid_offset_chars"}))
            sys.exit(2)
    if len(sys.argv) >= 8:
        try:
            att_limit = int(sys.argv[7])
            if att_limit < 1:
                raise ValueError("non-positive limit")
        except Exception:
            print(json.dumps({"error": "invalid_limit_chars"}))
            sys.exit(2)
    if len(sys.argv) >= 9 and sys.argv[8]:
        att_query = str(sys.argv[8])

if sys.argv[1] == "-":
    raw_bytes = sys.stdin.buffer.read(MAX_SPILL_BYTES + 1)
    if len(raw_bytes) > MAX_SPILL_BYTES:
        print(json.dumps({"error": "spill_too_large", "size_bytes": len(raw_bytes)}))
        sys.exit(2)
else:
    try:
        spill_path = check_ancestors_no_symlink(sys.argv[1])
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}))
        sys.exit(2)
    if not spill_path.is_file():
        print(json.dumps({"error": "invalid spill_path"}))
        sys.exit(2)
    if spill_path.stat().st_size > MAX_SPILL_BYTES:
        print(json.dumps({"error": "spill_too_large", "size_bytes": spill_path.stat().st_size}))
        sys.exit(2)
    raw_bytes = spill_path.read_bytes()
try:
    raw_text = raw_bytes.decode("utf-8")
except UnicodeDecodeError:
    print(json.dumps({"error": "invalid_utf8_input"}))
    sys.exit(2)

trusted_out = None
if (not list_mode) and (not att_mode) and len(sys.argv) > 2 and sys.argv[2] != "-":
    try:
        out_p = check_ancestors_no_symlink(sys.argv[2])
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}))
        sys.exit(2)
    if not out_p.is_dir():
        print(json.dumps({"error": "invalid out_dir"}))
        sys.exit(2)
    trusted_out = out_p.resolve()

try:
    raw = unwrap_mcp_payload(json.loads(raw_text))
except Exception as exc:
    print(json.dumps({"error": f"mcp_or_json_error: {redact(str(exc))[:160]}"}))
    sys.exit(2)

if list_mode:
    if isinstance(raw, list):
        items = raw
        meta = {}
    elif isinstance(raw, dict):
        items = next((raw[k] for k in ("content", "items", "results", "data") if isinstance(raw.get(k), list)), None)
        if items is None:
            print(json.dumps({"error": "malformed_list_envelope"}))
            sys.exit(2)
        meta = raw
    else:
        print(json.dumps({"error": "malformed_list_payload"}))
        sys.exit(2)
    counts = {"active": 0, "passed": 0, "skipped": 0, "muted": 0, "hidden": 0}
    compact_items = []
    was_list_trunc = False
    KNOWN_STATUSES = frozenset({"passed", "failed", "broken", "skipped", "unknown"})
    for idx_e, entry in enumerate(items):
        if not isinstance(entry, dict):
            print(json.dumps({"error": f"malformed_list_entry_at_{idx_e}"}))
            sys.exit(2)
        ev_id_obj = entry.get("id")
        if (type(ev_id_obj) is not int and not isinstance(ev_id_obj, str)) or not SAFE_ID_RE.fullmatch(str(ev_id_obj)):
            print(json.dumps({"error": f"unsafe_result_id_at_{idx_e}"}))
            sys.exit(2)
        raw_eid = str(ev_id_obj)
        st_raw = str(entry.get("status") or "").lower()
        st = st_raw if st_raw in KNOWN_STATUSES else "unknown"
        hid = bool(entry.get("hidden"))
        mut = bool(entry.get("muted"))
        if hid:
            counts["hidden"] += 1
        elif st == "passed":
            counts["passed"] += 1
        elif st in ("failed", "broken"):
            if mut:
                counts["muted"] += 1
            else:
                counts["active"] += 1
        else:
            counts["skipped"] += 1
        sd = entry.get("statusDetails") if isinstance(entry.get("statusDetails"), dict) else {}
        raw_m = sd.get("message") or entry.get("message") or ""
        if isinstance(raw_m, str) and raw_m.strip():
            red_lines = redact(raw_m).splitlines()
            if len(red_lines) > 1:
                was_list_trunc = True
            head = red_lines[0]
        else:
            head = None
        if head and len(head) > 120:
            was_list_trunc = True
            head = head[:120]
        nm = redact(str(entry.get("name") or raw_eid))
        if len(nm) > 80:
            was_list_trunc = True
            nm = nm[:80]
        compact_items.append({
            "id": raw_eid,
            "name": nm,
            "status": st,
            "hidden": hid,
            "muted": mut,
            "message_head": head,
        })
    def _nonneg_int(val):
        return val if (type(val) is int and val >= 0) else None
    list_out = {
        "mode": "list",
        "total_elements": _nonneg_int(meta.get("totalElements")),
        "total_pages": _nonneg_int(meta.get("totalPages")),
        "page_number": _nonneg_int(meta.get("number")),
        "page_size": _nonneg_int(meta.get("size")),
        "items_on_page": len(compact_items),
        "status_counts": counts,
        "items": compact_items,
        "truncated": was_list_trunc,
    }
    if worst_case_bytes(list_out) > MAX_LIST_STDOUT_BYTES:
        list_out["truncated"] = True
        lo, hi = 0, len(compact_items)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            list_out["items"] = compact_items[:mid]
            if worst_case_bytes(list_out) <= MAX_LIST_STDOUT_BYTES:
                lo = mid
            else:
                hi = mid - 1
        list_out["items"] = compact_items[:lo]
        if worst_case_bytes(list_out) > MAX_LIST_STDOUT_BYTES:
            list_out = {"mode": "list", "items_on_page": len(compact_items), "status_counts": counts, "truncated": True}
    sys.stdout.write(render_json(list_out))
    sys.exit(0)

if isinstance(raw, list):
    items = raw
elif isinstance(raw, dict):
    items = next((raw[k] for k in ("content", "items", "results", "data") if isinstance(raw.get(k), list)), None)
    if items is None:
        items = [raw] if raw.get("id") is not None else []
else:
    items = []
def _valid_item_id(v):
    return (type(v) is int or isinstance(v, str)) and SAFE_ID_RE.fullmatch(str(v)) is not None

if any(not isinstance(x, dict) or not _valid_item_id(x.get("id")) for x in items):
    print(json.dumps({"error": "malformed_result_entry"}))
    sys.exit(2)
item = next((x for x in items if str(x.get("id")) == expected_id), None)
if item is None:
    print(json.dumps({"error": f"result_id {expected_id} not found"}))
    sys.exit(2)

def safe_att_id(aid_raw):
    red = redact(str(aid_raw))
    if len(red) <= 64:
        return red
    digest = hashlib.sha256(str(aid_raw).encode("utf-8", errors="replace")).hexdigest()[:16]
    return f"{red[:47]}-{digest}"

def assign_unique_att_ids(entries):
    used = set()
    out_ids = []
    for idx, (aid_raw, _) in enumerate(entries):
        cand = safe_att_id(aid_raw)
        if cand in used:
            digest = hashlib.sha256(f"{idx}:{aid_raw}".encode("utf-8", errors="replace")).hexdigest()[:16]
            sfx = f"#{idx}-{digest}"
            cand = f"{cand[: max(0, 64 - len(sfx))]}{sfx}"
        used.add(cand)
        out_ids.append(cand)
    return out_ids

def _validate_step_attachments(raw_sa):
    if raw_sa is None:
        return True
    if not isinstance(raw_sa, list):
        return False
    return all(isinstance(a, (dict, int, str)) for a in raw_sa)

def _validate_steps_tree(nodes, depth=0):
    if depth > 64:
        return False
    if not isinstance(nodes, list):
        return False
    for st in nodes:
        if not isinstance(st, dict):
            return False
        if not _validate_step_attachments(st.get("attachments")):
            return False
        sub = st.get("steps")
        if sub is not None and not _validate_steps_tree(sub, depth + 1):
            return False
    return True

for fk in ("attachments", "scenario", "fixtures"):
    fv = item.get(fk)
    if fv is not None and not isinstance(fv, (dict, list)):
        print(json.dumps({"error": f"malformed_field:{fk}"}))
        sys.exit(2)

raw_sc = item.get("scenario")
if isinstance(raw_sc, list):
    if not _validate_steps_tree(raw_sc):
        print(json.dumps({"error": "malformed_scenario_structure"}))
        sys.exit(2)
elif isinstance(raw_sc, dict):
    if not _validate_step_attachments(raw_sc.get("attachments")):
        print(json.dumps({"error": "malformed_scenario_structure"}))
        sys.exit(2)
    for sk in ("steps", "content"):
        sv = raw_sc.get(sk)
        if sv is not None and not _validate_steps_tree(sv):
            print(json.dumps({"error": "malformed_scenario_structure"}))
            sys.exit(2)

raw_fx = item.get("fixtures")
if isinstance(raw_fx, list):
    if not _validate_steps_tree(raw_fx):
        print(json.dumps({"error": "malformed_fixtures_structure"}))
        sys.exit(2)
elif isinstance(raw_fx, dict):
    for fv_sub in raw_fx.values():
        if fv_sub is None:
            continue
        if isinstance(fv_sub, dict):
            if not _validate_steps_tree([fv_sub]):
                print(json.dumps({"error": "malformed_fixtures_structure"}))
                sys.exit(2)
        elif not _validate_steps_tree(fv_sub):
            print(json.dumps({"error": "malformed_fixtures_structure"}))
            sys.exit(2)

atts = item.get("attachments") or {}
att_entries = [(str(k), v) for k, v in atts.items()] if isinstance(atts, dict) else [(str(v.get("id") if isinstance(v, dict) and v.get("id") is not None else i), v) for i, v in enumerate(atts if isinstance(atts, list) else [])]
for _, att_chk in att_entries:
    if not isinstance(att_chk, dict):
        print(json.dumps({"error": "malformed_attachment_entry"}))
        sys.exit(2)
    c_chk = att_chk.get("content")
    if c_chk is not None and not isinstance(c_chk, str):
        print(json.dumps({"error": "malformed_attachment_content"}))
        sys.exit(2)
att_disp_ids = assign_unique_att_ids(att_entries)
raw_to_disp_aid = {aid_raw: att_disp_ids[i] for i, (aid_raw, _) in enumerate(att_entries)}

if att_mode:
    parsed_atts = []
    for idx, (aid_raw, att) in enumerate(att_entries):
        if not isinstance(att, dict):
            continue
        raw_name = str(att.get("name") or f"att-{idx}")
        aid_disp = att_disp_ids[idx]
        name_disp = redact(raw_name)[:80]
        mime = str(att.get("contentType") or att.get("type") or "").split(";", 1)[0].strip().lower()
        content = att.get("content")
        if isinstance(content, str):
            b_kind = classify_binary_attachment(mime, raw_name, content)
            a_kind = b_kind or "text"
        else:
            b_kind = None
            a_kind = "metadata_only"
        parsed_atts.append({
            "idx": idx,
            "aid_raw": aid_raw,
            "aid": aid_disp,
            "raw_name": raw_name,
            "name": name_disp,
            "mime": redact(mime)[:64],
            "content": content,
            "bin_kind": b_kind,
            "kind": a_kind,
        })
    sel_low = att_selector.lower()
    tiers = (
        [a for a in parsed_atts if a["aid_raw"] == att_selector],
        [a for a in parsed_atts if a["aid"] == att_selector],
        [a for a in parsed_atts if a["raw_name"] == att_selector or a["name"] == att_selector],
        [a for a in parsed_atts if a["raw_name"].lower() == sel_low or a["name"].lower() == sel_low],
    )
    matched_atts = next((t for t in tiers if t), [])
    if not matched_atts:
        emit_bounded_json({
            "error": "attachment_not_found",
            "selector": redact(att_selector)[:80],
            "available": [{"attachment_id": a["aid"], "name": a["name"], "kind": a["kind"]} for a in parsed_atts],
        }, MAX_ATT_STDOUT_BYTES, trim_list_key="available")
        sys.exit(2)
    if len(matched_atts) > 1:
        emit_bounded_json({
            "error": "ambiguous_attachment_selector",
            "selector": redact(att_selector)[:80],
            "matches": [{"attachment_id": a["aid"], "name": a["name"], "kind": a["kind"]} for a in matched_atts],
        }, MAX_ATT_STDOUT_BYTES, trim_list_key="matches")
        sys.exit(2)
    target = matched_atts[0]
    if not isinstance(target["content"], str):
        emit_bounded_json({
            "error": "attachment_has_no_content",
            "attachment_id": target["aid"],
            "name": target["name"],
        }, MAX_ATT_STDOUT_BYTES)
        sys.exit(2)
    if target["bin_kind"] is not None:
        emit_bounded_json({
            "error": "binary_attachment_not_text",
            "attachment_id": target["aid"],
            "name": target["name"],
            "reason": target["bin_kind"],
            "mime": target["mime"],
        }, MAX_ATT_STDOUT_BYTES)
        sys.exit(2)
    capped_raw, source_trunc = cap_utf8_text(target["content"], MAX_CLASSIFY_BYTES)
    red_text = redact(capped_raw)
    total_chars = len(red_text)
    total_lines = len(red_text.splitlines())
    if att_query is None:
        req_lim = min(att_limit, 12000)
        chunk = red_text[att_offset : att_offset + req_lim]
        start_line, end_line = compute_slice_lines(red_text, att_offset, chunk, total_lines)
        next_off = (att_offset + len(chunk)) if (att_offset + len(chunk) < total_chars) else None
        att_out = {
            "mode": "attachment_slice",
            "result_id": expected_id,
            "attachment_id": target["aid"],
            "name": target["name"],
            "mime": target["mime"],
            "total_chars": total_chars,
            "total_lines": total_lines,
            "offset_chars": att_offset,
            "returned_chars": len(chunk),
            "start_line": start_line,
            "end_line": end_line,
            "has_more": next_off is not None,
            "next_offset": next_off,
            "truncated": source_trunc or (next_off is not None),
            "content": chunk,
        }
        if worst_case_bytes(att_out) > MAX_ATT_STDOUT_BYTES:
            att_out["truncated"] = True
            att_out["has_more"] = True
            lo, hi = 0, len(chunk)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                sub = chunk[:mid]
                sl, el = compute_slice_lines(red_text, att_offset, sub, total_lines)
                att_out["content"] = sub
                att_out["returned_chars"] = mid
                att_out["start_line"] = sl
                att_out["end_line"] = el
                att_out["next_offset"] = (att_offset + mid) if (att_offset + mid < total_chars) else None
                att_out["has_more"] = att_out["next_offset"] is not None
                if worst_case_bytes(att_out) <= MAX_ATT_STDOUT_BYTES:
                    lo = mid
                else:
                    hi = mid - 1
            sub = chunk[:lo]
            sl, el = compute_slice_lines(red_text, att_offset, sub, total_lines)
            att_out["content"] = sub
            att_out["returned_chars"] = lo
            att_out["start_line"] = sl
            att_out["end_line"] = el
            att_out["next_offset"] = (att_offset + lo) if (att_offset + lo < total_chars) else None
            att_out["has_more"] = att_out["next_offset"] is not None
        emit_bounded_json(att_out, MAX_ATT_STDOUT_BYTES)
        sys.exit(0)
    q_low = att_query.lower()
    win_lim = min(att_limit, 2000)
    char_budget = min(att_limit, 12000)
    matches = []
    used_chars = 0
    total_matches = 0
    next_match_offset = None
    budget_exhausted = False
    search_trunc = source_trunc
    pos_c = 0
    for lineno, raw_ln in enumerate(red_text.splitlines(True), 1):
        ln = raw_ln[:-2] if raw_ln.endswith("\r\n") else (raw_ln[:-1] if raw_ln and LINE_BREAK_RE.fullmatch(raw_ln[-1]) else raw_ln)
        ln_start = pos_c
        pos_c += len(raw_ln)
        if pos_c <= att_offset:
            continue
        rel_start = max(0, att_offset - ln_start)
        idx_m = ln.lower().find(q_low, rel_start)
        if idx_m == -1:
            continue
        total_matches += 1
        if budget_exhausted:
            continue
        if len(ln) <= win_lim:
            snippet = ln
        else:
            search_trunc = True
            if win_lim <= 3:
                snippet = ln[idx_m : idx_m + win_lim]
            else:
                wb = win_lim - 2
                st_i = max(0, idx_m - wb // 3)
                en_i = st_i + wb
                if en_i > len(ln):
                    en_i = len(ln)
                    st_i = max(0, en_i - wb)
                snippet = ("…" if st_i > 0 else "") + ln[st_i:en_i] + ("…" if en_i < len(ln) else "")
        if matches and used_chars + len(snippet) > char_budget:
            next_match_offset = ln_start
            search_trunc = True
            budget_exhausted = True
            continue
        if not matches and len(snippet) > char_budget:
            snippet = snippet[:char_budget]
            search_trunc = True
        matches.append({"line": lineno, "char_offset": ln_start, "text": snippet})
        used_chars += len(snippet)
    att_out = {
        "mode": "attachment_search",
        "result_id": expected_id,
        "attachment_id": target["aid"],
        "name": target["name"],
        "mime": target["mime"],
        "query": redact(att_query)[:120],
        "total_chars": total_chars,
        "total_lines": total_lines,
        "offset_chars": att_offset,
        "total_matches": total_matches,
        "returned_matches": len(matches),
        "has_more": next_match_offset is not None,
        "next_offset": next_match_offset,
        "truncated": search_trunc or (next_match_offset is not None),
        "matches": matches,
    }
    if worst_case_bytes(att_out) > MAX_ATT_STDOUT_BYTES:
        att_out["truncated"] = True
        orig_matches = list(matches)
        if len(orig_matches) > 1:
            lo, hi = 1, len(orig_matches)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                att_out["matches"] = orig_matches[:mid]
                att_out["returned_matches"] = mid
                att_out["next_offset"] = orig_matches[mid]["char_offset"] if mid < len(orig_matches) else next_match_offset
                att_out["has_more"] = att_out["next_offset"] is not None
                if worst_case_bytes(att_out) <= MAX_ATT_STDOUT_BYTES:
                    lo = mid
                else:
                    hi = mid - 1
            att_out["matches"] = orig_matches[:lo]
            att_out["returned_matches"] = lo
            att_out["next_offset"] = orig_matches[lo]["char_offset"] if lo < len(orig_matches) else next_match_offset
            att_out["has_more"] = att_out["next_offset"] is not None
        if worst_case_bytes(att_out) > MAX_ATT_STDOUT_BYTES and att_out["matches"]:
            full_t0 = att_out["matches"][0]["text"]
            lo, hi = 1, len(full_t0)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                att_out["matches"][0]["text"] = full_t0[:mid] + "…"
                if worst_case_bytes(att_out) <= MAX_ATT_STDOUT_BYTES:
                    lo = mid
                else:
                    hi = mid - 1
            att_out["matches"][0]["text"] = full_t0[:lo] + "…"
    emit_bounded_json(att_out, MAX_ATT_STDOUT_BYTES)
    sys.exit(0)

if save_mode:
    def _sel_exact(sel, aid_raw, aid_disp, raw_name, name_disp):
        sl = sel.lower()
        return (
            sel == aid_raw or sel == aid_disp
            or sel == raw_name or sel == name_disp
            or sl == raw_name.lower() or sl == name_disp.lower()
        )
    def _sel_glob(sel, aid_raw, aid_disp, raw_name, name_disp):
        sl = sel.lower()
        return any(fnmatch.fnmatchcase(cand.lower(), sl) for cand in (aid_raw, aid_disp, raw_name, name_disp))

    att_meta = []
    for idx, (aid_raw, att) in enumerate(att_entries):
        if not isinstance(att, dict):
            continue
        raw_name = str(att.get("name") or f"att-{idx}")
        aid_disp = att_disp_ids[idx]
        name_disp = redact(raw_name)[:80]
        att_meta.append((idx, aid_raw, aid_disp, raw_name, name_disp, att))

    if len(raw_save_args) == 1:
        full_arg = raw_save_args[0]
        if any(_sel_exact(full_arg, a_r, a_d, r_n, n_d) for _, a_r, a_d, r_n, n_d, _ in att_meta):
            save_selectors = [full_arg]
        else:
            save_selectors = [s.strip() for s in full_arg.split(",") if s.strip()]
    else:
        save_selectors = raw_save_args
    if not save_selectors:
        print(json.dumps({"error": "missing_save_selectors"}))
        sys.exit(2)

    # Reserve AND create permanent manifest file handle BEFORE writing any attachment files
    m_dest = None
    m_fh = None
    try:
        for pass_num in range(1, 100):
            cand_m = ensure_safe_subpath(trusted_out, "evidence", "raw", f"{expected_id}-saved-pass-{pass_num}.json", create_dirs=True)
            try:
                m_fh = open(cand_m, "xb")
                m_dest = cand_m
                break
            except FileExistsError:
                continue
    except Exception as exc:
        emit_bounded_json({
            "mode": "save_attachments",
            "result_id": expected_id,
            "manifest_saved_to": None,
            "saved_total": 0,
            "saved": [],
            "skipped_existing": [],
            "unmatched_selectors": [],
            "errors": [{"attachment_id": "_manifest", "name": f"{expected_id}-saved-pass", "error": f"write_blocked:{type(exc).__name__}"}],
            "truncated": True,
        }, MAX_STDOUT_BYTES)
        sys.exit(1)
    if m_dest is None or m_fh is None:
        emit_bounded_json({
            "mode": "save_attachments",
            "result_id": expected_id,
            "manifest_saved_to": None,
            "saved_total": 0,
            "saved": [],
            "skipped_existing": [],
            "unmatched_selectors": [],
            "errors": [{"attachment_id": "_manifest", "name": f"{expected_id}-saved-pass", "error": "pass_manifest_limit_reached"}],
            "truncated": True,
        }, MAX_STDOUT_BYTES)
        sys.exit(1)

    selected_idx = []
    seen_sel_idx = set()
    unmatched = []
    exact_matched_sels = set()
    # Pass 1: resolve ALL exact ID/name selectors globally before ANY glob expansion
    for sel_i, sel in enumerate(save_selectors):
        exact_hits = [entry for entry in att_meta if _sel_exact(sel, entry[1], entry[2], entry[3], entry[4])]
        if exact_hits:
            exact_matched_sels.add(sel_i)
            for entry in exact_hits:
                if entry[0] not in seen_sel_idx:
                    seen_sel_idx.add(entry[0])
                    selected_idx.append(entry)
    # Pass 2: expand glob selectors after all exact targets are queued
    for sel_i, sel in enumerate(save_selectors):
        if sel_i in exact_matched_sels:
            continue
        if any(ch in sel for ch in "*?["):
            hits = [entry for entry in att_meta if _sel_glob(sel, entry[1], entry[2], entry[3], entry[4])]
        else:
            hits = []
        if not hits:
            unmatched.append(redact(sel)[:80])
            continue
        for entry in hits:
            if entry[0] not in seen_sel_idx:
                seen_sel_idx.add(entry[0])
                selected_idx.append(entry)
    saved_list, skipped_existing, save_errs = [], [], []
    sv_cnt, sv_bytes = 0, 0
    sv_trunc = False
    for idx, aid_raw, aid_disp, raw_name, name_disp, att in selected_idx:
        mime = str(att.get("contentType") or att.get("type") or "").split(";", 1)[0].strip().lower()
        content = att.get("content")
        if not isinstance(content, str) or content == "":
            save_errs.append({"attachment_id": aid_disp, "name": name_disp, "error": "attachment_has_no_content"})
            continue
        bin_kind = classify_binary_attachment(mime, raw_name, content)
        if bin_kind is not None:
            save_errs.append({"attachment_id": aid_disp, "name": name_disp, "error": f"binary_attachment_not_text:{bin_kind}"})
            continue
        if sv_cnt >= MAX_SAVED_TEXT_ATTS:
            sv_trunc = True
            save_errs.append({"attachment_id": aid_disp, "name": name_disp, "error": "saved_attachment_limit_reached"})
            continue
        capped_c, raw_c = cap_utf8_text(content, MAX_CLASSIFY_BYTES)
        red_c, red_c_cap = cap_utf8_text(redact(capped_c), MAX_CLASSIFY_BYTES)
        sz_cap = raw_c or red_c_cap
        if sz_cap:
            sv_trunc = True
        red_b = red_c.encode("utf-8")
        if sv_bytes + len(red_b) > MAX_TOTAL_SAVED_TEXT_BYTES:
            sv_trunc = True
            save_errs.append({"attachment_id": aid_disp, "name": name_disp, "error": "saved_total_bytes_limit_reached"})
            continue
        try:
            fname = f"att-{idx}-{safe_slug(name_disp)}.txt"
            dest = ensure_safe_subpath(trusted_out, "evidence", "attachments", expected_id, fname, create_dirs=True)
            if dest.exists():
                same_c = None
                try:
                    same_c = (dest.read_bytes() == red_b)
                except Exception:
                    same_c = False
                ex_e = {"attachment_id": aid_disp, "name": name_disp, "existing_path": str(dest.relative_to(trusted_out)), "same_content": same_c}
                if sz_cap:
                    ex_e["saved_truncated"] = True
                skipped_existing.append(ex_e)
            else:
                with open(dest, "xb") as fh:
                    fh.write(red_b)
                sv_cnt += 1
                sv_bytes += len(red_b)
                entry_s = {"attachment_id": aid_disp, "name": name_disp, "saved_to": str(dest.relative_to(trusted_out)), "size_bytes": len(red_b)}
                if sz_cap:
                    entry_s["saved_truncated"] = True
                saved_list.append(entry_s)
        except Exception as exc:
            sv_trunc = True
            save_errs.append({"attachment_id": aid_disp, "name": name_disp, "error": f"write_blocked:{type(exc).__name__}"})

    manifest_saved_to = None
    pass_manifest = {
        "mode": "save_attachments",
        "result_id": expected_id,
        "selectors": [redact(s)[:120] for s in save_selectors[:50]],
        "saved_total": len(saved_list),
        "saved": saved_list,
        "skipped_existing": list(skipped_existing),
        "unmatched_selectors": list(unmatched),
        "errors": list(save_errs),
        "truncated": sv_trunc,
        "manifest_truncated": False,
    }
    m_bytes = json.dumps(pass_manifest, ensure_ascii=False, indent=2).encode("utf-8")
    if len(m_bytes) > MAX_PASS_MANIFEST_BYTES:
        pass_manifest["manifest_truncated"] = True
        for mk in ("unmatched_selectors", "skipped_existing", "errors"):
            if len(m_bytes) > MAX_PASS_MANIFEST_BYTES and pass_manifest[mk]:
                orig_ml = pass_manifest[mk]
                lo, hi = 0, len(orig_ml)
                while lo < hi:
                    mid = (lo + hi + 1) // 2
                    pass_manifest[mk] = orig_ml[:mid]
                    if len(json.dumps(pass_manifest, ensure_ascii=False, indent=2).encode("utf-8")) <= MAX_PASS_MANIFEST_BYTES:
                        lo = mid
                    else:
                        hi = mid - 1
                pass_manifest[mk] = orig_ml[:lo]
                m_bytes = json.dumps(pass_manifest, ensure_ascii=False, indent=2).encode("utf-8")
    manifest_failed = False
    try:
        try:
            m_fh.write(m_bytes)
            m_fh.flush()
        finally:
            m_fh.close()
        manifest_saved_to = str(m_dest.relative_to(trusted_out))
    except Exception as exc:
        manifest_failed = True
        sv_trunc = True
        save_errs.append({"attachment_id": "_manifest", "name": m_dest.name, "error": f"write_blocked:{type(exc).__name__}"})

    sv_out = {
        "mode": "save_attachments",
        "result_id": expected_id,
        "manifest_saved_to": manifest_saved_to,
        "saved_total": len(saved_list),
        "saved": saved_list,
        "skipped_existing": skipped_existing,
        "unmatched_selectors": unmatched,
        "errors": save_errs,
        "truncated": sv_trunc,
    }
    for trim_k in ("unmatched_selectors", "skipped_existing", "errors", "saved"):
        if worst_case_bytes(sv_out) > MAX_STDOUT_BYTES and sv_out[trim_k]:
            orig_l = sv_out[trim_k]
            sv_out["truncated"] = True
            lo, hi = 0, len(orig_l)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                sv_out[trim_k] = orig_l[:mid]
                if worst_case_bytes(sv_out) <= MAX_STDOUT_BYTES:
                    lo = mid
                else:
                    hi = mid - 1
            sv_out[trim_k] = orig_l[:lo]
    emit_bounded_json(sv_out, MAX_STDOUT_BYTES)
    sys.exit(1 if manifest_failed else 0)

default_keys = "operUID,rqUID,requestId,request_id,correlationId,corrId,corr,traceId,trace_id,traceparent"
corr_keys = [k.strip() for k in (corr_arg if corr_arg is not None else default_keys).split(",") if k.strip()]
key_alt = "|".join(re.escape(k) for k in corr_keys)
PAIR_RES = (
    re.compile(rf'(?:\\"|")({key_alt})(?:\\"|")\s*:\s*(?:\\"|")([A-Za-z0-9_.:/-]{{1,256}})(?:\\"|")', re.I),
    re.compile(rf'(?<![A-Za-z0-9_])({key_alt})\s*[:=]\s*[\'"]?([A-Za-z0-9_.:/-]{{1,256}})[\'"]?', re.I),
    re.compile(rf"<(?:[A-Za-z0-9_.-]+:)?({key_alt})>\s*([A-Za-z0-9_.:/-]{{1,256}})\s*</", re.I),
)

def extract_pairs(text):
    pairs = []
    for rx in PAIR_RES:
        for m in rx.finditer(text):
            pairs.append((m.group(1).lower(), m.group(2)))
    return pairs

was_truncated = False

def clip(s, limit):
    global was_truncated
    if len(s) > limit:
        was_truncated = True
        return s[:limit]
    return s

def step_att_ids(st):
    ids = []
    for a in st.get("attachments") or []:
        if isinstance(a, dict) and a.get("id") is not None:
            raw_s = str(a["id"])
            ids.append(raw_to_disp_aid.get(raw_s, safe_att_id(raw_s)))
        elif isinstance(a, (int, str)):
            raw_s = str(a)
            ids.append(raw_to_disp_aid.get(raw_s, safe_att_id(raw_s)))
    return ids

def find_failed_node(steps, prefix=(), inherited_atts=()):
    for st in steps or []:
        if not isinstance(st, dict):
            continue
        name = str(st.get("name") or "<step>")
        path = prefix + (name,)
        cur_atts = inherited_atts + tuple(step_att_ids(st))
        sub = find_failed_node(st.get("steps"), path, cur_atts)
        if sub:
            return sub
        if str(st.get("status") or "").lower() in ("failed", "broken"):
            ssd = st.get("statusDetails") if isinstance(st.get("statusDetails"), dict) else {}
            n_msg = ssd.get("message") or st.get("message") or ""
            n_tr = ssd.get("trace") or st.get("trace") or ""
            return (" / ".join(path), str(n_msg), str(n_tr), list(dict.fromkeys(cur_atts)))
    return None

def scenario_roots(sc):
    if isinstance(sc, list):
        return sc
    if isinstance(sc, dict):
        if any(sc.get(k) is not None for k in ("name", "status", "statusDetails", "message", "attachments")):
            return [sc]
        return sc.get("steps") or sc.get("content") or []
    return []

def fixture_buckets(fx):
    before, after = [], []
    if isinstance(fx, dict):
        for k, v in fx.items():
            lst = v if isinstance(v, list) else ([v] if isinstance(v, dict) else [])
            (after if any(t in k.lower() for t in ("after", "teardown")) else before).extend(lst)
    elif isinstance(fx, list):
        for entry in fx:
            if not isinstance(entry, dict):
                continue
            t = str(entry.get("type") or entry.get("phase") or "").lower()
            (after if any(w in t for w in ("after", "teardown")) else before).append(entry)
    return before, after

before_fx, after_fx = fixture_buckets(item.get("fixtures"))
setup_node = find_failed_node(before_fx)
test_node = find_failed_node(scenario_roots(item.get("scenario")))
teardown_node = find_failed_node(after_fx)

secondary = []
if test_node:
    phase, primary_node = "test", test_node
    if teardown_node:
        s_txt = teardown_node[0] + (f": {teardown_node[1].splitlines()[0]}" if teardown_node[1].strip() else "")
        secondary.append({"phase": "teardown", "summary": clip(redact(s_txt), 180)})
elif setup_node:
    phase, primary_node = "setup", setup_node
    if teardown_node:
        s_txt = teardown_node[0] + (f": {teardown_node[1].splitlines()[0]}" if teardown_node[1].strip() else "")
        secondary.append({"phase": "teardown", "summary": clip(redact(s_txt), 180)})
elif teardown_node:
    phase, primary_node = "teardown", teardown_node
else:
    phase, primary_node = "unknown", None

failed_step = clip(redact(primary_node[0]), 200) if primary_node else None
all_step_atts = primary_node[3] if primary_node else []
if len(all_step_atts) > 6:
    was_truncated = True
failed_step_atts = all_step_atts[:6]

sd = item.get("statusDetails") if isinstance(item.get("statusDetails"), dict) else {}
res_msg_raw = str(sd.get("message") or item.get("message") or "")
res_trace_raw = str(sd.get("trace") or item.get("trace") or "")
node_msg_raw = primary_node[1] if primary_node else ""
node_trace_raw = primary_node[2] if primary_node else ""

msg_pre, msg_pre_t = cap_utf8_text(res_msg_raw or node_msg_raw, MAX_RAW_PRE_REDACT_BYTES)
tr_pre, tr_pre_t = cap_utf8_text(res_trace_raw or node_trace_raw, MAX_RAW_PRE_REDACT_BYTES)
msg, msg_post_t = cap_utf8_text(redact(msg_pre), MAX_RAW_MSG_BYTES)
trace, tr_post_t = cap_utf8_text(redact(tr_pre), MAX_RAW_TRACE_BYTES)
step_msg = None
step_trace = None
step_msg_trunc = False
step_trace_trunc = False
if node_msg_raw and node_msg_raw != res_msg_raw:
    sm_pre, sm_pre_t = cap_utf8_text(node_msg_raw, MAX_RAW_PRE_REDACT_BYTES)
    step_msg, sm_post_t = cap_utf8_text(redact(sm_pre), MAX_RAW_MSG_BYTES)
    step_msg_trunc = sm_pre_t or sm_post_t
if node_trace_raw and node_trace_raw != res_trace_raw:
    st_pre, st_pre_t = cap_utf8_text(node_trace_raw, MAX_RAW_PRE_REDACT_BYTES)
    step_trace, st_post_t = cap_utf8_text(redact(st_pre), MAX_RAW_TRACE_BYTES)
    step_trace_trunc = st_pre_t or st_post_t

def single_valued_keys(pairs):
    by_k = {}
    for k, v in pairs:
        by_k.setdefault(k, set()).add(v)
    return frozenset(k for k, vs in by_k.items() if len(vs) == 1)

def has_key_conflict(pairs, trusted_pairs, single_keys):
    return bool(single_keys) and any(k in single_keys and (k, v) not in trusted_pairs for k, v in pairs)

seed_pairs = frozenset(extract_pairs(f"{msg}\n{trace}\n{step_msg or ''}\n{step_trace or ''}"))
single_val_seed_keys = single_valued_keys(seed_pairs)
step_corr_pairs = set()
text_atts, screenshots, shot_errors, att_errors, all_attachments = [], [], [], [], []

for idx, (aid_raw, att) in enumerate(att_entries):
    if not isinstance(att, dict):
        continue
    aid = att_disp_ids[idx]
    if len(redact(aid_raw)) > 64:
        was_truncated = True
    raw_name = str(att.get("name") or f"att-{idx}")
    name = clip(redact(raw_name), 80)
    mime = str(att.get("contentType") or att.get("type") or "").split(";", 1)[0].strip().lower()
    content = att.get("content")
    if not isinstance(content, str) or content == "":
        sz_raw = att.get("contentLength") if att.get("contentLength") is not None else att.get("size")
        sz_val = sz_raw if (type(sz_raw) is int and sz_raw >= 0) else (0 if content == "" else None)
        all_attachments.append({"attachment_id": aid, "name": name, "kind": "metadata_only", "size_bytes": sz_val, "total_lines": None, "saved_to": None})
        continue
    bin_kind = classify_binary_attachment(mime, raw_name, content)
    if bin_kind == "svg_excluded":
        all_attachments.append({"attachment_id": aid, "name": name, "kind": "svg_excluded", "size_bytes": len(content.encode("utf-8", errors="replace")), "total_lines": None, "saved_to": None})
        continue
    if bin_kind == "raster_image":
        saved_shot = None
        shot_sz = len(content)
        if trusted_out is None:
            shot_errors.append({"attachment_id": aid, "name": name, "error": "skipped_read_only_mode"})
        elif len(screenshots) >= 3:
            was_truncated = True
        elif len(content) > 7_000_000:
            was_truncated = True
            shot_errors.append({"attachment_id": aid, "name": name, "error": "base64_too_large"})
        else:
            try:
                blob = base64.b64decode(content, validate=True)
            except Exception:
                blob = None
                was_truncated = True
                shot_errors.append({"attachment_id": aid, "name": name, "error": "invalid_base64"})
            if blob is not None:
                shot_sz = len(blob)
                vext = detect_image_ext(blob)
                if not vext or len(blob) > 5_242_880:
                    was_truncated = True
                    shot_errors.append({"attachment_id": aid, "name": name, "error": "invalid_raster_signature_or_size"})
                else:
                    try:
                        dest = ensure_safe_subpath(trusted_out, "evidence", "screenshots", expected_id, f"shot-{idx}{vext}", create_dirs=True)
                        if dest.exists():
                            was_truncated = True
                            shot_errors.append({"attachment_id": aid, "name": name, "error": "refused_overwrite"})
                        else:
                            with open(dest, "xb") as fh:
                                fh.write(blob)
                            saved_shot = str(dest.relative_to(trusted_out))
                            screenshots.append({
                                "attachment_id": aid,
                                "name": name,
                                "failed_step": aid in all_step_atts,
                                "saved_to": saved_shot,
                            })
                    except Exception as exc:
                        was_truncated = True
                        shot_errors.append({"attachment_id": aid, "name": name, "error": f"write_blocked:{type(exc).__name__}"})
        all_attachments.append({"attachment_id": aid, "name": name, "kind": "image", "size_bytes": shot_sz, "total_lines": None, "saved_to": saved_shot})
        continue
    if bin_kind is not None:
        all_attachments.append({"attachment_id": aid, "name": name, "kind": "binary", "size_bytes": len(content.encode("utf-8", errors="replace")), "total_lines": None, "saved_to": None})
        continue
    raw_size_bytes = len(content.encode("utf-8", errors="replace"))
    capped_content, raw_size_capped = cap_utf8_text(content, MAX_CLASSIFY_BYTES)
    red_full = redact(capped_content)
    red_content, red_size_capped = cap_utf8_text(red_full, MAX_CLASSIFY_BYTES)
    size_capped = raw_size_capped or red_size_capped
    if size_capped:
        was_truncated = True
    has_own_corr = False
    own_att_pairs = frozenset()
    if raw_size_capped:
        kind = "truncated_unclassified"
    else:
        by_key = {}
        for k, v in extract_pairs(red_full):
            by_key.setdefault(k, set()).add(v)
        max_per_key = max((len(vs) for vs in by_key.values()), default=0)
        if max_per_key <= 1:
            kind = "own_attachment"
            has_own_corr = bool(by_key)
            own_att_pairs = frozenset((k, v) for k, vs in by_key.items() for v in vs)
            if aid in all_step_atts and own_att_pairs and not has_key_conflict(own_att_pairs, seed_pairs, single_val_seed_keys):
                step_corr_pairs.update(own_att_pairs)
        elif max_per_key <= 3:
            kind = "ambiguous_multi_op"
        else:
            kind = "shared_log"
    cat_pos = len(all_attachments)
    cat_entry = {
        "attachment_id": aid,
        "name": name,
        "kind": kind,
        "size_bytes": raw_size_bytes,
        "total_lines": len(red_content.splitlines()),
        "saved_to": None,
    }
    if size_capped:
        cat_entry["saved_truncated"] = True
    all_attachments.append(cat_entry)
    text_atts.append((aid, name, red_content, kind, idx, cat_pos, has_own_corr, own_att_pairs, size_capped))

OK_CODES = frozenset({
    "0", "00", "000", "0000",
    "ok", "success", "succeeded", "passed", "accepted", "true", "false", "null", "none", "nil",
})
HTTP_OK_CODES = frozenset({"200", "201", "202", "204", "206"})
ZERO_NUM_RE = re.compile(r"^[+-]?0+(?:\.0+)?$")
ERR_CODE_KEY_RE = re.compile(r"(?:err|error|fault)_?code$", re.I)
BIZ_CODE_KV_RE = re.compile(
    r'(?:\\{0,4}["\'])?\b([A-Za-z0-9_]{0,64}(?:status|result|return|response|err|error|fault)_?code)\b(?:\\{0,4}["\'])?[ \t]{0,16}[:=][ \t]{0,16}(?:\\{0,4}["\'])?([+-]?[A-Za-z0-9][A-Za-z0-9_.-]{0,39})(?:\\{0,4}["\'])?',
    re.I,
)
BIZ_CODE_SP_RE = re.compile(
    r'\b([A-Za-z0-9_]{0,64}(?:status|result|return|response|err|error|fault)_?code)[ \t]{1,16}([+-]?\d[A-Za-z0-9_.-]{0,39}|[A-Z]{1,8}[-_]\d[A-Za-z0-9_.-]{0,31})\b',
    re.I,
)
BIZ_CODE_XML_RE = re.compile(
    r'<(?:[A-Za-z0-9_.-]{1,64}:)?([A-Za-z0-9_]{0,64}(?:status|result|return|response|err|error|fault)_?code)\b[^<>\r\n]{0,512}>[ \t]{0,32}([+-]?[A-Za-z0-9][A-Za-z0-9_.-]{0,39})[ \t]{0,32}</',
    re.I,
)
BIZ_ERR_MSG_KEY_RE = re.compile(
    r'(?:(?<!\\)\\{1,4})?["\']?\b[A-Za-z0-9_]{0,64}(?:err|error|fault)_?(?:message|msg|text|desc(?:ription)?|string)\b(?:(?<!\\)\\{1,4})?["\']?[ \t]{0,16}[:=][ \t]{0,16}',
    re.I,
)
BIZ_ERR_MSG_XML_OPEN_RE = re.compile(
    r'<(?:[A-Za-z0-9_.-]{1,64}:)?[A-Za-z0-9_]{0,64}(?:err|error|fault)_?(?:message|msg|text|desc(?:ription)?|string)\b[^<>\r\n]{0,512}>',
    re.I,
)
BIZ_FAIL_STATUS_RE = re.compile(
    r'(?:\\{0,4}["\'])?\b(?:status|state|result|outcome)\b(?:\\{0,4}["\'])?[ \t]{0,16}[:=][ \t]{0,16}(?:\\{0,4}["\'])?(?:FAILED|ERROR|REJECTED|DECLINED|DENIED|FAULT|ABORTED|TIMEOUT|TIMED_OUT|UNSUCCESSFUL|UNAVAILABLE)(?:\\{0,4}["\'])?\b',
    re.I,
)
HTTP_ERR_STATUS_RE = re.compile(
    r"(?:\bHTTP(?:/[0-9.]+)?[ \t]+[45]\d\d(?![\w]|\.\d)"
    r"|\b(?:400[ \t]+Bad[ \t]+Request|401[ \t]+Unauthorized|403[ \t]+Forbidden|404[ \t]+Not[ \t]+Found"
    r"|405[ \t]+Method[ \t]+Not[ \t]+Allowed|408[ \t]+Request[ \t]+Time-?out|409[ \t]+Conflict"
    r"|413[ \t]+(?:Payload|Request[ \t]+Entity)[ \t]+Too[ \t]+Large|415[ \t]+Unsupported[ \t]+Media[ \t]+Type"
    r"|422[ \t]+Unprocessable[ \t]+(?:Entity|Content)|429[ \t]+Too[ \t]+Many[ \t]+Requests"
    r"|500[ \t]+Internal[ \t]+Server[ \t]+Error|501[ \t]+Not[ \t]+Implemented|502[ \t]+Bad[ \t]+Gateway"
    r"|503[ \t]+Service[ \t]+(?:Temporarily[ \t]+)?Unavailable|504[ \t]+Gateway[ \t]+Time-?out"
    r"|505[ \t]+HTTP[ \t]+Version[ \t]+Not[ \t]+Supported)\b"
    r"|(?:\\{0,4}[\"'])?\b(?:(?:http|response)[-_\t ]?)?status(?:[ \t]+code)?\b(?:\\{0,4}[\"'])?[ \t]{0,16}[:=][ \t]{0,16}(?:\\{0,4}[\"'])?[45]\d\d(?![\w]|\.\d)(?:\\{0,4}[\"'])?"
    r"|(?:\\{0,4}[\"'])?\b(?:http|response)[ \t]+code\b(?:\\{0,4}[\"'])?[ \t]{0,16}[:=][ \t]{0,16}(?:\\{0,4}[\"'])?[45]\d\d(?![\w]|\.\d)(?:\\{0,4}[\"'])?"
    r"|\b(?:(?:http|response)[ \t]+)?status(?:[ \t]+code)?[ \t]{1,16}[45]\d\d(?![\w]|\.\d)"
    r"|\b(?:http|response)[ \t]+code[ \t]{1,16}[45]\d\d(?![\w]|\.\d)"
    r"|<(?:[A-Za-z0-9_.-]{1,64}:)?(?:(?:http|response)[-_]?)?status\b[^<>\r\n]{0,512}>[ \t]{0,32}[45]\d\d[ \t]{0,32}</"
    r"|<(?:title|h[1-3])\b[^<>\r\n]{0,128}>[ \t]{0,32}[45]\d\d(?![\w]|\.\d)[^<>\r\n]{0,80}</(?:title|h[1-3])>)",
    re.I,
)
_OK_VAL_LA = (
    r"(?!(?:\\{0,4}[\"'])?[ \t]{0,16}[:=][ \t]{0,16}(?:"
    r"(?:\\{0,4}\")(?:null|none|nil|false|[+-]?0+(?:\.0+)?|ok|success)?(?:\\{0,4}\")"
    r"|'(?:null|none|nil|false|[+-]?0+(?:\.0+)?|ok|success)?'"
    r"|(?:null|none|nil|false|[+-]?0+(?:\.0+)?|ok|success)(?:(?=[ \t]*(?:[,}\]);|\"'\\/\r\n]|$))|(?=[ \t]+[A-Za-z_][A-Za-z0-9_.-]*[ \t]*[:=]))"
    r"|\[\s{0,16}\]|\{\s{0,16}\})"
    r"|(?:[ \t][^<>\r\n]{0,128})?>[ \t]{0,16}(?:(?:null|none|nil|false|[+-]?0+(?:\.0+)?|ok|success)[ \t]{0,16}</|(?=<|\r|\n|$)))"
)
err_re = re.compile(
    r"(?:\b(?:FATAL|SEVERE|CRITICAL|PANIC|Traceback)\b"
    r"|(?<!<\/)\bERROR\b" + _OK_VAL_LA +
    r"|(?<!<\/)\b[A-Za-z0-9_]{0,64}Exception\b" + _OK_VAL_LA +
    r"|(?<!<\/)(?-i:\b[A-Z][A-Za-z0-9_]{0,64}Error\b)" + _OK_VAL_LA +
    r"|Caused[ \t]+by:"
    r"|(?-i:\"s\"[ \t]{0,8}:[ \t]{0,8}\"[EF]\")"
    r"|\"(?:level|lvl)\"[ \t]{0,8}:[ \t]{0,8}(?:3|4|5|50|60)(?=[,\s}])"
    r"|(?-i:\bAMQ\d{4}[EST]:)"
    r"|####<[^<>\r\n]{1,120}>[ \t]{0,8}<(?:Error|Critical|Alert|Emergency)>"
    r"|(?-i:\bBEA-(?!000000\b)\d{6}\b)"
    r"|\b(?:connection[ \t]+(?:refused|reset|closed|timed?[ \t]*out)|socket[ \t]+closed|disk[ \t]+full|out[ \t]+of[ \t]+memory|broken[ \t]+pipe|deadlock|segmentation[ \t]+fault|upstream[ \t]+(?:connect[ \t]+error|timed?[ \t]*out|prematurely[ \t]+closed)|no[ \t]+healthy[ \t]+upstream)\b)",
    re.I,
)
WARN_LEVEL_RE = re.compile(r"\b(?:WARN|WARNING)\b", re.I)
WARN_REASON_RE = re.compile(r"\b(?:rejected|timed out|declined|denied|blocked|refused|unauthorized|forbidden)\b", re.I)
RESP_NAME_RE = re.compile(
    r"(?i)(?:^|[\s._/-])(?:resp(?:onse)?|rs|tr[_-]?rs|reply|answer|stderr|trace|stacktrace|error|err|exception|ответ)(?:$|[\s._/-]|\d)"
    r"|\.err$"
    r"|(?:http|api|soap|grpc|rest|feign|tr)[_-]?(?:resp(?:onse)?|rs)(?:body|headers?)?\b"
    r"|\bresponse(?:body|headers?)\b"
)
GENERIC_LOG_NAME_RE = re.compile(
    r"(?i)(?:^|[\s._/-])(?:result|output|stdout|log|logs|pod|service|app|journal)(?:$|[\s._/-]|\d)"
    r"|\.(?:log|out)$"
)
REQ_NAME_RE = re.compile(
    r"(?i)(?:^|[\s._/-])(?:req(?:uest)?|rq|tr[_-]?rq|curl|запрос)(?:$|[\s._/-]|\d)"
    r"|(?:http|api|soap|grpc|rest|feign|tr)[_-]?(?:req(?:uest)?|rq)(?:body|headers?|payload)?\b"
    r"|\brequest(?:body|headers?|payload)\b"
)
HTTP_REQ_START_RE = re.compile(
    r"^(?:(?:GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS)[ \t]+\S+(?:[ \t]+HTTP/[0-9.]+)?(?=[ \t\r\n]|$)|curl[ \t]+-|Request[ \t]+(?:method|URI|URL)[ \t]*:)",
    re.I,
)
HTTP_RESP_SECTION_RE = re.compile(
    r"(?im)^[ \t]*(?:HTTP(?:/[0-9.]+)?[ \t]+[1-5]\d\d(?![\w]|\.\d)"
    r"|(?:HTTP[ \t]+)?Response(?:[ \t]+(?:status|code|body|headers))?[ \t]*:"
    r"|(?:HTTP[ \t]+)?Status(?:[ \t]+code)?[ \t]*:[ \t]*[1-5]\d\d(?![\w]|\.\d))"
)
REQ_NORM_HDR_ID_RE = re.compile(r"(?im)^([ \t]*(?:X-Request-Id|X-Correlation-Id|X-Trace-Id|X-B3-TraceId|X-B3-SpanId|Traceparent|Idempotency-Key)[ \t]*:[ \t]*)\S+")
REQ_NORM_HTTP_DATE_RE = re.compile(r"(?im)^([ \t]*Date[ \t]*:[ \t]*).+$")
REQ_NORM_ISO_TS_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d{1,9})?(?:Z|[+-]\d{2}:?\d{2})?\b", re.I)
REQ_NORM_UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
REQ_NORM_HEX_RE = re.compile(r"\b[0-9a-f]{16,64}\b", re.I)
REQ_NORM_NUM_RE = re.compile(r"\b\d{10,19}\b")

def classify_att_role(name, content):
    if RESP_NAME_RE.search(name):
        return 0
    scan_window = content[:262144]
    if HTTP_RESP_SECTION_RE.search(scan_window) or (len(content) > 262144 and HTTP_RESP_SECTION_RE.search(content[-65536:])):
        return 0
    head = content[:4096]
    first_nonempty = ""
    for ln in head.splitlines():
        st = ln.strip()
        if st:
            first_nonempty = st
            break
    if first_nonempty and HTTP_REQ_START_RE.match(first_nonempty):
        return 2
    if REQ_NAME_RE.search(name):
        return 2
    if GENERIC_LOG_NAME_RE.search(name) or first_nonempty.lower().startswith(("<!doctype html", "<html")):
        return 0
    return 1

def make_exact_key(text, size_capped):
    if size_capped:
        return None
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()

def make_req_template_key(text):
    if len(text) > 262144:
        return None
    s = text
    for rx in PAIR_RES:
        s = rx.sub(lambda m: m.group(0)[: m.start(2) - m.start(0)] + "<C>" + m.group(0)[m.end(2) - m.start(0) :], s)
    s = REQ_NORM_HDR_ID_RE.sub(r"\1<C>", s)
    s = REQ_NORM_HTTP_DATE_RE.sub(r"\1<D>", s)
    s = REQ_NORM_ISO_TS_RE.sub("<T>", s)
    s = REQ_NORM_UUID_RE.sub("<U>", s)
    s = REQ_NORM_HEX_RE.sub("<H>", s)
    s = REQ_NORM_NUM_RE.sub("<N>", s)
    s = re.sub(r"\s+", " ", s).strip()
    skeleton = re.sub(r"<[CDUHTN]>", "", s)
    if sum(ch.isalnum() for ch in skeleton) < 12:
        return None
    return hashlib.sha256(s.encode("utf-8", errors="replace")).hexdigest()

def _is_ok_code(key, val):
    v = val.strip().lower()
    if not v or v in OK_CODES or ZERO_NUM_RE.fullmatch(v):
        return True
    v_norm = re.sub(r"\.0+$", "", v)
    if v_norm in HTTP_OK_CODES and not ERR_CODE_KEY_RE.search(key):
        return True
    return False

def _is_ok_msg(val):
    v = val.rstrip("\\").strip().lower()
    return (not v) or (v in OK_CODES) or bool(ZERO_NUM_RE.fullmatch(v))

def find_warn_span(ln):
    m_lvl = WARN_LEVEL_RE.search(ln)
    if not m_lvl:
        return None
    m_rsn = WARN_REASON_RE.search(ln, m_lvl.end())
    if not m_rsn:
        return None
    return m_rsn.span()

def find_nonzero_biz_span(ln):
    for rx in (BIZ_CODE_KV_RE, BIZ_CODE_SP_RE, BIZ_CODE_XML_RE):
        for m in rx.finditer(ln):
            if not _is_ok_code(m.group(1), m.group(2)):
                return m.span()
    n = len(ln)
    pos = 0
    no_more_sq = False
    no_more_dq = False
    while pos < n:
        m = BIZ_ERR_MSG_KEY_RE.search(ln, pos)
        if not m:
            break
        p = m.end()
        if p >= n:
            break
        ch = ln[p]
        val = ""
        next_pos = p
        if ch == "'":
            if not no_more_sq:
                end_q = ln.find("'", p + 1)
                if end_q == -1:
                    no_more_sq = True
                else:
                    cand = ln[p + 1 : end_q]
                    if "\n" not in cand and "\r" not in cand:
                        val = cand
                    next_pos = end_q + 1
        else:
            bs = 0
            while p + bs < n and ln[p + bs] == "\\" and bs < 4:
                bs += 1
            if p + bs < n and ln[p + bs] == '"':
                if not no_more_dq:
                    i = p + bs + 1
                    found_end = -1
                    while i < n and ln[i] not in "\r\n":
                        if bs == 0:
                            if ln[i] == "\\":
                                i += 2
                                continue
                            if ln[i] == '"':
                                found_end = i
                                break
                            i += 1
                        else:
                            if ln[i] == "\\":
                                run = 0
                                while i + run < n and ln[i + run] == "\\":
                                    run += 1
                                if i + run < n and ln[i + run] == '"' and run == bs:
                                    found_end = i
                                    break
                                i += run
                                continue
                            i += 1
                    if found_end == -1:
                        if ln.find('"', p + bs + 1) == -1:
                            no_more_dq = True
                    else:
                        val = ln[p + bs + 1 : found_end]
                        next_pos = found_end + bs + 1
            else:
                i = p
                while i < n and ln[i] not in " \t\r\n\"',;}\])|":
                    i += 1
                val = ln[p:i]
                next_pos = i
        if val and not _is_ok_msg(val):
            return (m.start(), min(next_pos, m.start() + 256))
        pos = max(p, next_pos)
    for m in BIZ_ERR_MSG_XML_OPEN_RE.finditer(ln):
        end_lt = ln.find("<", m.end())
        if end_lt == -1:
            break
        if ln[end_lt : end_lt + 2] != "</":
            continue
        val = ln[m.end() : end_lt]
        if "\n" not in val and "\r" not in val and not _is_ok_msg(val):
            return (m.start(), min(end_lt + 2, m.start() + 256))
    return None

def line_priority(ln):
    if err_re.search(ln) or HTTP_ERR_STATUS_RE.search(ln) or BIZ_FAIL_STATUS_RE.search(ln) or find_nonzero_biz_span(ln) is not None:
        return 2
    if find_warn_span(ln) is not None:
        return 1
    return 0

def clip_line_window(red_ln, limit=MAX_LINE_CHARS, corr_vals=()):
    global was_truncated
    if len(red_ln) <= limit:
        return red_ln
    was_truncated = True
    span = find_nonzero_biz_span(red_ln)
    if span is None:
        m = BIZ_FAIL_STATUS_RE.search(red_ln) or HTTP_ERR_STATUS_RE.search(red_ln) or err_re.search(red_ln)
        if m:
            span = m.span()
    if span is None:
        span = find_warn_span(red_ln)
    if span is None and corr_vals:
        for val in corr_vals:
            pos = red_ln.find(val)
            if pos != -1:
                span = (pos, pos + len(val))
                break
    if span is None or span[1] <= limit - 20:
        return red_ln[: limit - 1] + "…"
    win_budget = max(20, limit - 2)
    start = max(0, span[0] - win_budget // 3)
    end = start + win_budget
    if end > len(red_ln):
        end = len(red_ln)
        start = max(0, end - win_budget)
    return ("…" if start > 0 else "") + red_ln[start:end] + ("…" if end < len(red_ln) else "")

def open_log_events(content, max_events=50000):
    whole = content.strip()
    if whole.startswith("[") and whole.endswith("]"):
        try:
            if isinstance(json.loads(whole), list):
                def _arr_gen():
                    global was_truncated
                    dec = json.JSONDecoder()
                    pos = content.find("[") + 1
                    n = len(content)
                    emitted = 0
                    lineno = 1
                    last_pos = 0
                    while pos < n:
                        while pos < n and content[pos] in " \t\r\n,":
                            pos += 1
                        if pos >= n or content[pos] == "]":
                            break
                        if emitted >= max_events:
                            was_truncated = True
                            return
                        lineno += len(LINE_BREAK_RE.findall(content[last_pos:pos]))
                        last_pos = pos
                        obj, end = dec.raw_decode(content, pos)
                        yield lineno, redact(json.dumps(obj, ensure_ascii=False))
                        emitted += 1
                        pos = end
                return True, _arr_gen()
        except Exception:
            pass
    def _line_gen():
        global was_truncated
        emitted = 0
        for lineno, ln in enumerate(content.splitlines(), 1):
            if emitted >= max_events:
                was_truncated = True
                return
            st = ln.strip()
            if st.startswith("[") and st.endswith("]"):
                try:
                    parsed = json.loads(st)
                    if isinstance(parsed, list):
                        for elem in parsed:
                            if emitted >= max_events:
                                was_truncated = True
                                return
                            yield lineno, redact(json.dumps(elem, ensure_ascii=False))
                            emitted += 1
                        continue
                except Exception:
                    pass
            yield lineno, ln
            emitted += 1
    return False, _line_gen()

def event_is_ambiguous_multi_op(ev_pairs):
    by_k = {}
    for k, v in ev_pairs:
        s = by_k.setdefault(k, set())
        s.add(v)
        if len(s) > 1:
            return True
    return False

def line_matches_pairs(ln, pairs):
    ln_pairs = set(extract_pairs(ln))
    if ln_pairs & pairs:
        return True
    for _, val in pairs:
        if is_unique_token(val) and re.search(rf"(?<![A-Za-z0-9_-]){re.escape(val)}(?![A-Za-z0-9_-])", ln):
            return True
    return False

direct_pairs = seed_pairs | frozenset(step_corr_pairs)
single_val_direct_keys = single_valued_keys(direct_pairs)
trusted_own_pairs = set(direct_pairs)
for _, _, _, kind_t, _, _, _, own_p_t, _ in text_atts:
    if kind_t != "own_attachment" or not own_p_t:
        continue
    if not has_key_conflict(own_p_t, direct_pairs, single_val_direct_keys):
        trusted_own_pairs.update(own_p_t)
base_pairs = frozenset(trusted_own_pairs)
single_val_base_keys = single_valued_keys(base_pairs)
direct_hop1_discovered = set()
hop1_discovered = set()
for aid, name, content, kind, _, _, _, _, _ in text_atts:
    if kind == "own_attachment":
        continue
    _, ev_iter = open_log_events(content)
    for _, ev_text in ev_iter:
        if direct_pairs and line_matches_pairs(ev_text, direct_pairs):
            ev_pairs = extract_pairs(ev_text)
            if (
                (not event_is_ambiguous_multi_op(ev_pairs))
                and (not has_key_conflict(ev_pairs, direct_pairs, single_val_direct_keys))
                and (not has_key_conflict(ev_pairs, base_pairs, single_val_base_keys))
            ):
                direct_hop1_discovered.update(ev_pairs)
                hop1_discovered.update(ev_pairs)
        elif base_pairs and line_matches_pairs(ev_text, base_pairs):
            ev_pairs = extract_pairs(ev_text)
            if (
                (not event_is_ambiguous_multi_op(ev_pairs))
                and (not has_key_conflict(ev_pairs, direct_pairs, single_val_direct_keys))
                and (not has_key_conflict(ev_pairs, base_pairs, single_val_base_keys))
            ):
                hop1_discovered.update(ev_pairs)
direct_hop1_pairs = frozenset(
    p for p in direct_hop1_discovered
    if p not in direct_pairs
    and not (p[0] in single_val_direct_keys)
    and not (p[0] in single_val_base_keys and p not in base_pairs)
)
final_pairs = base_pairs | frozenset(
    p for p in hop1_discovered
    if not (p[0] in single_val_direct_keys and p not in direct_pairs)
    and not (p[0] in single_val_base_keys and p not in base_pairs)
)
corr_vals = tuple(sorted({v for _, v in final_pairs if len(v) >= 4}, key=len, reverse=True))

log_extracts = []
extract_prios = []
extract_line_keys = []
extract_tiers = []
att_rank_rows = []
for ex_pos, (aid, name, content, kind, orig_idx, cat_pos, has_own_corr, own_att_pairs, att_size_capped) in enumerate(text_atts):
    lines = content.splitlines()
    is_whole_array, ev_iter = open_log_events(content)
    fallback_excerpt = False
    direct_same_event_err = False
    direct_att_err = False
    direct_any = False
    direct_h1_err = False
    direct_h1_any = False
    expanded_err = False
    expanded_any = False
    att_has_conflict = (kind == "own_attachment") and has_key_conflict(own_att_pairs, direct_pairs, single_val_direct_keys)
    if kind == "own_attachment":
        cands_by_idx = {}
        prev_lines = []
        after_rem = 0
        head_nonempty, tail_nonempty = [], []
        nonempty_count = 0
        for ev_i, (lineno, ev_text) in enumerate(ev_iter):
            prio = line_priority(ev_text)
            has_txt = bool(ev_text.strip())
            ev_m_dir = (not att_has_conflict) and bool(direct_pairs and line_matches_pairs(ev_text, direct_pairs))
            ev_m_h1 = (not att_has_conflict) and (not ev_m_dir) and bool(direct_hop1_pairs and line_matches_pairs(ev_text, direct_hop1_pairs))
            if ev_m_dir:
                direct_any = True
                if prio >= 2:
                    direct_same_event_err = True
            elif ev_m_h1:
                direct_h1_any = True
                if prio >= 2:
                    direct_h1_err = True
            ev_rank = 3 if ev_m_dir else (2 if ev_m_h1 else 0)
            if has_txt:
                nonempty_count += 1
                if len(head_nonempty) < 4:
                    head_nonempty.append((ev_i, ev_rank, lineno, ev_text))
                tail_nonempty.append((ev_i, ev_rank, lineno, ev_text))
                if len(tail_nonempty) > 4:
                    tail_nonempty.pop(0)
            if prio > 0:
                cands_by_idx[ev_i] = (ev_rank, prio, lineno, ev_text)
                if prio == 2 and not is_whole_array:
                    for p_i, p_rk, p_ln, p_txt in prev_lines:
                        cands_by_idx.setdefault(p_i, (p_rk, 0, p_ln, p_txt))
                    after_rem = 2
            elif after_rem > 0 and has_txt and not is_whole_array:
                cands_by_idx.setdefault(ev_i, (ev_rank, 0, lineno, ev_text))
                after_rem -= 1
            if has_txt:
                prev_lines.append((ev_i, ev_rank, lineno, ev_text))
                if len(prev_lines) > 2:
                    prev_lines.pop(0)
        if cands_by_idx:
            candidates = [cands_by_idx[k] for k in sorted(cands_by_idx)]
        else:
            seen_ev = set()
            candidates = []
            for e_i, e_rk, ln_no, txt in head_nonempty + tail_nonempty:
                if e_i not in seen_ev:
                    seen_ev.add(e_i)
                    candidates.append((e_rk, 0, ln_no, txt))
            if not candidates and content.strip():
                candidates = [(0, 0, 1, content.strip())]
            fallback_excerpt = bool(candidates)
            if nonempty_count > len(candidates):
                was_truncated = True
        own_max_p = max((c[1] for c in candidates), default=-1)
        whole_s = content.strip()
        is_single_struct = False
        if whole_s.startswith("{") and whole_s.endswith("}"):
            try:
                is_single_struct = isinstance(json.loads(whole_s), dict)
            except Exception:
                is_single_struct = False
        elif whole_s.startswith("<") and whole_s.endswith(">") and not is_whole_array:
            is_single_struct = True
        if (not att_has_conflict) and direct_pairs and line_matches_pairs(content, direct_pairs):
            direct_any = True
            if own_max_p >= 2 and not direct_same_event_err:
                if is_single_struct:
                    direct_same_event_err = True
                else:
                    direct_att_err = True
        elif (not att_has_conflict) and direct_hop1_pairs and line_matches_pairs(content, direct_hop1_pairs):
            direct_h1_any = True
            if own_max_p >= 2 and is_single_struct:
                direct_h1_err = True
    else:
        candidates = []
        for lineno, ev_text in ev_iter:
            ev_pairs_cur = extract_pairs(ev_text)
            if has_key_conflict(ev_pairs_cur, direct_pairs, single_val_direct_keys) or has_key_conflict(ev_pairs_cur, base_pairs, single_val_base_keys):
                continue
            prio = line_priority(ev_text)
            if direct_pairs and line_matches_pairs(ev_text, direct_pairs):
                direct_any = True
                if prio >= 2:
                    direct_same_event_err = True
                candidates.append((3, prio, lineno, ev_text))
            elif direct_hop1_pairs and line_matches_pairs(ev_text, direct_hop1_pairs):
                direct_h1_any = True
                if prio >= 2:
                    direct_h1_err = True
                candidates.append((2, prio, lineno, ev_text))
            elif final_pairs and line_matches_pairs(ev_text, final_pairs):
                expanded_any = True
                if prio >= 2:
                    expanded_err = True
                candidates.append((1, prio, lineno, ev_text))
    if len(candidates) > 12:
        was_truncated = True
        candidates.sort(key=lambda x: (-x[1], -x[0], x[2]))
        candidates = sorted(candidates[:12], key=lambda x: x[2])
    picked = [[lineno, clip_line_window(ln, MAX_LINE_CHARS, corr_vals)] for _, _, lineno, ln in candidates]
    prios = [prio for _, prio, _, _ in candidates]
    line_keys = [(prio, rk) for rk, prio, _, _ in candidates]
    op_matched = bool(picked) if kind != "own_attachment" else None
    all_attachments[cat_pos]["operation_matched"] = op_matched
    all_attachments[cat_pos]["has_diag"] = (not fallback_excerpt) and (max(prios, default=-1) >= 1) and (op_matched is not False)
    log_extracts.append({
        "attachment_id": aid,
        "name": name,
        "kind": kind,
        "total_lines": len(lines),
        "saved_to": None,
        "operation_matched": op_matched,
        "fallback_excerpt": fallback_excerpt,
        "lines": picked,
    })
    extract_prios.append(prios)
    extract_line_keys.append(line_keys)
    max_p = max(prios, default=-1)
    is_step = aid in all_step_atts
    role_rank = classify_att_role(name, content)
    has_foreign_direct_corr = att_has_conflict
    tier = (
        0  if (is_step and (direct_same_event_err or direct_att_err)) else
        1  if direct_same_event_err else
        2  if direct_att_err else
        3  if direct_h1_err else
        4  if (is_step and max_p >= 2 and not has_foreign_direct_corr) else
        5  if expanded_err else
        6  if (max_p >= 2 and not has_foreign_direct_corr) else
        7  if (is_step and direct_any and role_rank < 2) else
        8  if (direct_any and role_rank < 2) else
        9  if (is_step and direct_any) else
        10 if direct_any else
        11 if direct_h1_any else
        12 if expanded_any else
        13 if (max_p >= 2) else
        14 if (max_p >= 1 and (is_step or not has_foreign_direct_corr)) else
        15 if (is_step and role_rank < 2) else
        16 if (kind == "own_attachment" and has_own_corr and role_rank < 2) else
        17 if (kind == "own_attachment" and role_rank < 2) else
        18 if is_step else
        19 if (kind == "own_attachment" and has_own_corr) else
        20 if (kind == "own_attachment") else
        21
    )
    extract_tiers.append(tier)
    exact_k = make_exact_key(content, att_size_capped)
    req_k = make_req_template_key(content) if (role_rank == 2 and max_p == 0 and not att_size_capped) else None
    att_rank_rows.append(((tier, role_rank, -max_p, len(content), orig_idx), ex_pos, cat_pos, orig_idx, aid, name, content, tier, role_rank, max_p, exact_k, req_k))

seen_exact_keys = set()
seen_req_keys = set()
extract_dup_ranks = [0] * len(text_atts)
extract_role_ranks = [1] * len(text_atts)
save_candidates = []
for row in sorted(att_rank_rows, key=lambda r: r[0]):
    _, ex_pos, cat_pos, orig_idx, aid, name, content, tier, role_rank, max_p, exact_k, req_k = row
    if exact_k is not None and exact_k in seen_exact_keys:
        dup_rank = 2
    elif req_k is not None and req_k in seen_req_keys:
        dup_rank = 1
    else:
        dup_rank = 0
    if exact_k is not None:
        seen_exact_keys.add(exact_k)
    if req_k is not None:
        seen_req_keys.add(req_k)
    extract_dup_ranks[ex_pos] = dup_rank
    extract_role_ranks[ex_pos] = role_rank
    save_candidates.append(((dup_rank, tier, role_rank, -max_p, len(content), orig_idx), ex_pos, cat_pos, orig_idx, aid, name, content))

has_att_content = any(
    isinstance(a, dict) and isinstance(a.get("content"), str) and bool(a["content"])
    for _, a in att_entries
)
has_l2_struct = (
    bool(att_entries)
    or bool(scenario_roots(item.get("scenario")))
    or bool(before_fx)
    or bool(after_fx)
)
inferred_level = "L3" if has_att_content else ("L2" if has_l2_struct else "L1")
lvl_ord = {"L1": 1, "L2": 2, "L3": 3}
det_level = requested_level if (requested_level and lvl_ord[requested_level] >= lvl_ord[inferred_level]) else inferred_level
has_text_attachments = bool(save_candidates)
empty_l3_details = (det_level == "L3") and (not has_att_content) and (not has_l2_struct)

saved_text_count = 0
saved_text_bytes = 0
unsaved_text_atts = 0
details_saved_to = None
details_superseded_previous = False
details_write_failed = False
if trusted_out is not None:
    save_candidates.sort(key=lambda t: t[0])
    for _, ex_pos, cat_pos, orig_idx, aid, name, red_content in save_candidates:
        if saved_text_count >= MAX_SAVED_TEXT_ATTS:
            was_truncated = True
            unsaved_text_atts += 1
            att_errors.append({"attachment_id": aid, "name": name, "error": "saved_attachment_limit_reached"})
            continue
        red_bytes = red_content.encode("utf-8")
        if saved_text_bytes + len(red_bytes) > MAX_TOTAL_SAVED_TEXT_BYTES:
            was_truncated = True
            unsaved_text_atts += 1
            att_errors.append({"attachment_id": aid, "name": name, "error": "saved_total_bytes_limit_reached"})
            continue
        try:
            fname = f"att-{orig_idx}-{safe_slug(name)}.txt"
            dest = ensure_safe_subpath(trusted_out, "evidence", "attachments", expected_id, fname, create_dirs=True)
            if dest.exists():
                was_truncated = True
                unsaved_text_atts += 1
                att_errors.append({"attachment_id": aid, "name": name, "error": "refused_overwrite"})
            else:
                with open(dest, "xb") as fh:
                    fh.write(red_bytes)
                rel_p = str(dest.relative_to(trusted_out))
                all_attachments[cat_pos]["saved_to"] = rel_p
                log_extracts[ex_pos]["saved_to"] = rel_p
                saved_text_count += 1
                saved_text_bytes += len(red_bytes)
        except Exception as exc:
            was_truncated = True
            unsaved_text_atts += 1
            att_errors.append({"attachment_id": aid, "name": name, "error": f"write_blocked:{type(exc).__name__}"})

    ranked_se = sorted(
        enumerate(zip(log_extracts, extract_prios, extract_tiers, extract_dup_ranks, extract_role_ranks)),
        key=lambda t: (0 if t[1][0].get("saved_to") else 1, t[1][3], t[1][2], t[1][4], -max(t[1][1], default=-1), bool(t[1][0]["fallback_excerpt"]), -len(t[1][0]["lines"]), t[0]),
    )
    snap_extracts = [t[1][0] for t in ranked_se[:MAX_DETAILS_LOG_EXTRACTS]]
    snap_keep_ids = {ex["attachment_id"] for ex in snap_extracts}
    ranked_sa = sorted(
        enumerate(all_attachments),
        key=lambda t: (0 if t[1].get("saved_to") else 1, 0 if t[1]["attachment_id"] in snap_keep_ids else 1, t[0]),
    )
    snap_atts = [t[1] for t in ranked_sa[:MAX_DETAILS_CATALOG_ATTS]]
    det_trunc = (len(snap_extracts) < len(log_extracts)) or (len(snap_atts) < len(all_attachments))
    details_snap = {
        "result_id": expected_id,
        "acquisition_level": det_level,
        "requested_level": requested_level,
        "inferred_level": inferred_level,
        "has_text_attachments": has_text_attachments,
        "empty_l3_details": empty_l3_details,
        "phase": phase,
        "failed_step_path": redact(primary_node[0])[:1000] if primary_node else None,
        "failed_step_message": step_msg,
        "failed_step_message_truncated": step_msg_trunc,
        "failed_step_trace": step_trace,
        "failed_step_trace_truncated": step_trace_trunc,
        "failed_step_attachment_ids": all_step_atts[:20],
        "secondary_failures": secondary,
        "message": msg or None,
        "trace": trace or None,
        "message_truncated": msg_pre_t or msg_post_t,
        "trace_truncated": tr_pre_t or tr_post_t,
        "own_correlation_pairs": [{"key": k[:40], "value": redact(v)[:80]} for k, v in sorted(base_pairs)[:20]],
        "operation_correlation_pairs": [{"key": k[:40], "value": redact(v)[:80]} for k, v in sorted(final_pairs)[:40]],
        "screenshots": screenshots,
        "total_attachments_count": len(all_attachments),
        "total_log_extracts_count": len(log_extracts),
        "all_attachments": snap_atts,
        "log_extracts": snap_extracts,
        "details_truncated": det_trunc,
    }
    det_bytes = json.dumps(details_snap, ensure_ascii=False, indent=2).encode("utf-8")
    if len(det_bytes) > MAX_DETAILS_SNAP_BYTES:
        details_snap["details_truncated"] = True
        was_truncated = True
        for d_k in ("log_extracts", "all_attachments"):
            if len(det_bytes) > MAX_DETAILS_SNAP_BYTES and details_snap[d_k]:
                orig_dl = details_snap[d_k]
                lo, hi = 0, len(orig_dl)
                while lo < hi:
                    mid = (lo + hi + 1) // 2
                    details_snap[d_k] = orig_dl[:mid]
                    if len(json.dumps(details_snap, ensure_ascii=False, indent=2).encode("utf-8")) <= MAX_DETAILS_SNAP_BYTES:
                        lo = mid
                    else:
                        hi = mid - 1
                details_snap[d_k] = orig_dl[:lo]
                det_bytes = json.dumps(details_snap, ensure_ascii=False, indent=2).encode("utf-8")
        for f_name, t_flag in (
            ("trace", "trace_truncated"),
            ("failed_step_trace", "failed_step_trace_truncated"),
            ("message", "message_truncated"),
            ("failed_step_message", "failed_step_message_truncated"),
        ):
            while len(det_bytes) > MAX_DETAILS_SNAP_BYTES and details_snap.get(f_name) and len(details_snap[f_name]) > 1024:
                details_snap[f_name] = details_snap[f_name][: len(details_snap[f_name]) // 2]
                details_snap[t_flag] = True
                det_bytes = json.dumps(details_snap, ensure_ascii=False, indent=2).encode("utf-8")
    try:
        saved_ver = False
        for ver in range(1, 10):
            det_fname = f"{expected_id}-{det_level}.json" if ver == 1 else f"{expected_id}-{det_level}-v{ver}.json"
            det_dest = ensure_safe_subpath(trusted_out, "evidence", "raw", det_fname, create_dirs=True)
            if det_dest.exists():
                if det_dest.read_bytes() == det_bytes:
                    details_saved_to = str(det_dest.relative_to(trusted_out))
                    details_superseded_previous = (ver > 1)
                    saved_ver = True
                    break
                continue
            with open(det_dest, "xb") as fh:
                fh.write(det_bytes)
            details_saved_to = str(det_dest.relative_to(trusted_out))
            details_superseded_previous = (ver > 1)
            saved_ver = True
            break
        if not saved_ver:
            was_truncated = True
            details_write_failed = True
            att_errors.append({"attachment_id": "_details", "name": f"{expected_id}-{det_level}.json", "error": "details_version_limit_reached"})
    except Exception as exc:
        was_truncated = True
        details_write_failed = True
        att_errors.append({"attachment_id": "_details", "name": f"{expected_id}-{det_level}.json", "error": f"write_blocked:{type(exc).__name__}"})

trace_lines = trace.splitlines()
step_trace_lines = step_trace.splitlines() if step_trace else []
if len(log_extracts) > MAX_LOG_EXTRACTS:
    was_truncated = True
ranked = sorted(
    enumerate(zip(log_extracts, extract_prios, extract_tiers, extract_line_keys, extract_dup_ranks, extract_role_ranks)),
    key=lambda t: (t[1][4], t[1][2], t[1][5], -max(t[1][1], default=-1), bool(t[1][0]["fallback_excerpt"]), -len(t[1][0]["lines"]), t[0]),
)[:MAX_LOG_EXTRACTS]
log_extracts = [t[1][0] for t in ranked]
extract_line_keys = [t[1][3] for t in ranked]
if len(all_attachments) > MAX_CATALOG_ATTS:
    was_truncated = True
    keep_ids = {ex["attachment_id"] for ex in log_extracts}
    ranked_cat = sorted(
        enumerate(all_attachments),
        key=lambda t: (0 if t[1]["attachment_id"] in keep_ids else 1, 0 if t[1].get("saved_to") else 1, t[0]),
    )[:MAX_CATALOG_ATTS]
    all_attachments = [t[1] for t in ranked_cat]
if len(trace_lines) > 15 or len(step_trace_lines) > 8 or len(base_pairs) > 8 or len(shot_errors) > 5 or len(att_errors) > 5 or len(secondary) > 3:
    was_truncated = True

out = {
    "result_id": expected_id,
    "acquisition_level": det_level,
    "requested_level": requested_level,
    "inferred_level": inferred_level,
    "has_text_attachments": has_text_attachments,
    "empty_l3_details": empty_l3_details,
    "phase": phase,
    "details_saved_to": details_saved_to,
    "details_superseded_previous": details_superseded_previous,
    "failed_step_path": failed_step,
    "failed_step_message": clip(step_msg, 300) if step_msg else None,
    "failed_step_trace_head": clip("\n".join(step_trace_lines[:8]), 400) if step_trace else None,
    "failed_step_attachment_ids": failed_step_atts,
    "secondary_failures": secondary[:3],
    "message": clip(msg, 500),
    "trace_head": clip("\n".join(trace_lines[:15]), 800),
    "own_correlation_pairs": [{"key": clip(k, 40), "value": clip(redact(v), 80)} for k, v in sorted(base_pairs)[:8]],
    "screenshots": screenshots,
    "screenshot_errors": shot_errors[:5],
    "attachment_errors": att_errors[:5],
    "unsaved_text_attachments": unsaved_text_atts,
    "all_attachments": all_attachments,
    "log_extracts": log_extracts,
    "truncated": was_truncated,
}

extract_line_keys = extract_line_keys[:MAX_LOG_EXTRACTS]
def _drop_line_prio(target_prio):
    best = None
    for ex_idx in range(len(out["log_extracts"]) - 1, -1, -1):
        lk = extract_line_keys[ex_idx]
        for pos in range(len(lk) - 1, -1, -1):
            if lk[pos][0] == target_prio:
                cand_rk = lk[pos][1]
                if best is None or cand_rk < best[0]:
                    best = (cand_rk, ex_idx, pos)
                    if cand_rk == 0:
                        break
        if best is not None and best[0] == 0:
            break
    if best is None:
        return False
    _, ex_idx, pos = best
    ex = out["log_extracts"][ex_idx]
    ex["lines"].pop(pos)
    extract_line_keys[ex_idx].pop(pos)
    if not ex["lines"]:
        ex["fallback_excerpt"] = False
    return True

while worst_case_bytes(out) > MAX_STDOUT_BYTES:
    out["truncated"] = True
    if _drop_line_prio(0):
        continue
    empty_idx = next((i for i in range(len(out["log_extracts"]) - 1, -1, -1) if not out["log_extracts"][i]["lines"]), None)
    if empty_idx is not None:
        out["log_extracts"].pop(empty_idx)
        extract_line_keys.pop(empty_idx)
        continue
    active_ids = {ex["attachment_id"] for ex in out["log_extracts"]}
    extra_cat = next((i for i in range(len(out["all_attachments"]) - 1, -1, -1) if out["all_attachments"][i]["attachment_id"] not in active_ids), None)
    if extra_cat is not None:
        out["all_attachments"].pop(extra_cat)
        continue
    if out["all_attachments"]:
        out["all_attachments"].pop()
        continue
    if _drop_line_prio(1) or _drop_line_prio(2):
        continue
    if out["log_extracts"]:
        out["log_extracts"].pop()
        extract_line_keys.pop()
        continue
    shrunk = False
    for field in ("failed_step_trace_head", "trace_head", "failed_step_message", "message"):
        if out.get(field) and len(out[field]) > 80:
            out[field] = out[field][: len(out[field]) // 2]
            shrunk = True
            break
    if shrunk:
        continue
    for k in ("attachment_errors", "screenshot_errors", "screenshots", "own_correlation_pairs", "secondary_failures", "failed_step_attachment_ids"):
        if out[k]:
            out[k].pop()
            shrunk = True
            break
    if shrunk:
        continue
    out = {"result_id": expected_id, "phase": phase, "truncated": True, "error": "output_budget_exceeded"}
    break

sys.stdout.write(render_json(out))
sys.exit(1 if details_write_failed else 0)
```

**Fallback без Python:** если файл недоступен для ограниченного чтения или содержит одну гигантскую JSON-строку с base64 — не открывай его целиком, выставь `acquisition_state: "spilled_inaccessible"` и продолжай диагностику по `L1`, коду автотестов и внешнему скиллу логов.

---

## Рецепт 3: Полная механическая сверка инвариантов `triage-result.json` и `manifest.json`

**Аргументы:** `<triage-result.json> <repo_root> [inventory/summary.json] [--standalone]` *(по умолчанию режим fail-closed для каталога прогона `workspace`/`isolated`: соседний `manifest.json` и все снимки цитат `evidence/<EID>.json` обязательны; флаг `--standalone` предназначен строго для проверки изолированных фикстур-примеров без каталога прогона)*
**Что реально проверяет:**
- ключевые структурные инварианты канонического `triage-result.json` (`schema_version == "1.0"`, `analysis_only == true`, безопасный `run_id`/`project_id`/`launch_id` без `.`/`..`, обязательные ключи/типы, канонические `problem_id` `^P[0-9]{3,}$` и `evidence_id` `^E[0-9]{2,}$` с отказом на воркер-локальные `P001-E01`, допустимые enum) и выдачу `checks.structure` *(полная JSON Schema Draft 2020-12 проверка дополнительно требует валидатор схемы, если доступен)*;
- строгую обязательную проверку соседнего `<run_dir>/manifest.json` по `manifest.schema.json` (`additionalProperties: false` на всех вложенных объектах, все 8 обязательных полей верхнего уровня, типы/enum и согласованность `run_id`/`scope`/`retired_problem_ids` с `triage-result.json`) — без `--standalone` отсутствие `manifest.json` является ошибкой валидации; выдаёт отдельный `checks.manifest` *(в `triage-result.json` `validation` ключ `manifest` не добавляется)*;
- проверку симлинков предков и каждого сегмента пути (`os.path.commonpath`, Python 3.8+) с отказом на секреты `.env*`/`*.pem`/`*.key`/`*secret*`/`*credential*`/`.git/*`;
- полную валидацию обязательных полей внутри шардов (`results` и `evidence`, включая `name`, `source_type`, `source_ref`, `correlation`, `verification`), отсутствие дублей внутри `members_ref`, запрет непустых inline-списков в шард-режиме;
- полную scope-aware проверку популяции (уникальность ID внутри `muted_failures` и `passed_after_retry`, отсутствие пересечений между ними и `results`, `passed >= passed_after_retry_count`, запрет `passed_after_retry > 0` при `hidden == 0`, сверку всех счётчиков и `active_result_ids` с `inventory/summary.json`);
- владение **всех** ссылок `evidence_ids`, обязательный непустой `rationale_evidence_ids` (`minItems: 1`) у каждого `patch_hint`, обязательные `location_ref`/`verification_hint` и совпадение пути `autotest_code` доказательства с `location_ref.path` для `target: "autotest"`, универсальный guard против голых `HTTP 500` / `expected ... but was ...` при `application`/`data` независимо от `source_type`, `inspected: true`, `1 <= line_start <= line_end <= nlines`, уникальные `code_locations[].id`, `len(problem_ids) >= 2` в `related_groups`;
- регистрозависимую проверку дословности цитат и строгую привязку снапшотов `evidence/<EID>.json` по **непустым** `(evidence_id, result_id, source_ref)` с выдачей строго допустимых схемой статусов (`mechanically_checked` / `not_checked` / `not_applicable` / `failed`);
- в дисковом режиме (без `--standalone`, а также при наличии `manifest.json` с `host_profile` `workspace`/`isolated`) при `active_failures > 0` проверяет все подпункты инварианта 11 (`[11.1]`–`[11.8]` из [security-and-invariants.md](security-and-invariants.md), с указанием точного `[11.x]` в каждом сообщении об ошибке): доказательность `application`/`data` (`[11.1]`), контракт `unknown`/`unresolved_remainder` (`[11.2]`), обязательный L3 и политику отказа `skipped_budget`/`skipped_unsafe` + `manifest.warnings` для техсбоев (`[11.3]`), наличие и валидность `fingerprints/active.json`, `diagnoses/P<NNN>.json` и канонического `evidence/raw/<rid>-L3.json` (`[11.4]`), закрытие `needs_more_details[]` (`[11.5]`), валидацию всех указанных `application_log` с каноническим `source_ref` (без принудительного цитирования посторонних логов непричастных сервисов; на `unknown` — честное объяснение отсутствия/нерелевантности лога в `missing_evidence`) (`[11.6]`), структурную проверку `coverage.limitations` (отдельная строка с `problem_id`, `result_id`, статусом и непустой причиной — без скрытых списков ключевых слов!) + `coverage.details != "complete"` и `validation.acquisition` (`[11.7]`), а также целостность `manifest.json` (`[11.8]`).

```python
import datetime, json, os, pathlib, re, sys

MAX_SHARD_BYTES = 10 * 1024 * 1024
MAX_EVIDENCE_SNAP_BYTES = 256 * 1024
MAX_FP_BYTES = 20 * 1024 * 1024
MAX_SOURCE_BYTES = 2 * 1024 * 1024
MAX_SHOT_BYTES = 6 * 1024 * 1024
MAX_AGGREGATE_ATT_BYTES = 32 * 1024 * 1024
SYSTEM_SYMLINKS = frozenset({"/tmp", "/var", "/etc"})
SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
CANONICAL_EID_RE = re.compile(r"^E[0-9]{2,}$")
PROBLEM_ID_RE = re.compile(r"^P[0-9]{3,}$")
RG_ID_RE = re.compile(r"^RG[0-9]{3,}$")
SHARD_REF_RE = re.compile(r"^shards/[A-Za-z0-9][A-Za-z0-9_.-]*\.json$")
ISO_DT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)$")
BARE_ERROR_RE = re.compile(
    r"^[ \t]*(?:"
    r"(?:(?:java\.lang\.AssertionError|org\.opentest4j\.AssertionFailedError|AssertionError)[ \t]*:[ \t]*)?"
    r"(?:1[ \t]+expectation[ \t]+failed\.?[ \t]*)?"
    r"(?:status[ \t]+code[ \t]+is[ \t]+not[ \t]+\d+[ \t]*(?:\([^)\r\n]*\)[ \t]*)?==>[ \t]*)?"
    r"expected(?:[ \t]+status(?:[ \t]+code)?)?[ \t]*:?[ \t]*(?:<[^<>\r\n]+>|[^\s<>\r\n]+)[ \t]+but[ \t]+was[ \t]*:?[ \t]*(?:<[^<>\r\n]+>|[^\s<>\r\n]+)\.?"
    r"|(?:http(?:/[0-9.]+)?[ \t]+)?(?:status(?:[ \t]+code)?[ \t]*[:=]?[ \t]*)?[45]\d\d(?:[ \t]+[a-z][a-z -]{2,35})?\.?"
    r")[ \t]*$",
    re.I,
)
SENSITIVE_NAME_RE = re.compile(r"(?i)(^\.env(\.|$)|\.pem$|\.key$|id_rsa|secret|credential)")
SOURCE_TYPES = frozenset({"status_message", "stack_trace", "step_error", "testops_log", "http_exchange", "screenshot_visible_text", "application_log", "autotest_code"})
CORR_ENUM = frozenset({"exact", "transitive", "time_window", "not_applicable"})
VERIF_ENUM = frozenset({"mechanically_checked", "self_checked", "not_checked"})
VAL_STATE_ENUM = frozenset({"mechanically_checked", "self_checked", "not_checked", "failed", "not_applicable"})
CAT_ENUM = frozenset({"test", "application", "environment", "data", "unknown"})
CONS_ENUM = frozenset({"consistent", "mixed_problems", "insufficient_evidence"})
CONF_ENUM = frozenset({"high", "medium", "low"})
GROUPING_ENUM = frozenset({"matching_operation_errors", "matching_exception_and_step", "matching_code_defect", "symptom_only", "singleton", "unresolved_remainder"})
NEXT_ACTION_ENUM = frozenset({"fix_autotest", "investigate_application_bug", "check_environment", "check_test_data", "collect_more_evidence"})
APP_LOGS_STATUS_ENUM = frozenset({"matched", "no_match", "ambiguous", "unavailable", "unconfigured", "denied", "error", "invalid_response", "not_needed"})
PATCH_TARGET_ENUM = frozenset({"autotest", "application", "environment", "test_data"})
CODE_ROLE_ENUM = frozenset({"assertion_site", "defect_site", "locator_definition", "request_construction", "fixture_setup", "wait_logic", "helper"})
FAIL_STATUS_ENUM = frozenset({"failed", "broken"})
REV_MATCH_ENUM = frozenset({"match", "mismatch", "unknown"})
COL_SCOPE_ENUM = frozenset({"full_launch", "active_failures", "partial"})
COMP_ENUM = frozenset({"complete", "partial", "unavailable"})
ACQ_LEVEL_ENUM = frozenset({"L0", "L1", "L2", "L3"})
ACQ_STATE_ENUM = frozenset({"complete", "partial", "truncated", "spilled_accessible", "spilled_inaccessible", "unavailable", "skipped_budget", "skipped_unsafe"})
L3_REFUSAL_STATES = frozenset({"skipped_budget", "skipped_unsafe"})
TECH_FAIL_STATES = frozenset({"unavailable", "spilled_inaccessible"})
TEXT_ATT_KINDS = frozenset({"own_attachment", "shared_log", "ambiguous_multi_op", "truncated_unclassified"})
NON_TEXT_ATT_KINDS = frozenset({"metadata_only", "image", "binary", "svg_excluded"})
_RU_LOG_NOUN = r"(?<![A-Za-zА-Яа-яЁё0-9_])(?:лог(?:а|у|е|и|ов|ам|ами|ах|ом)?|журнал(?:а|у|е|ы|ов|ам|ами|ах|ом)?)(?![A-Za-zА-Яа-яЁё0-9_])"
LOG_NOUN_RE = re.compile(rf"(?i)(?:(?<![A-Za-zА-Яа-яЁё0-9_])(?:logs?|journals?|audit)(?![A-Za-zА-Яа-яЁё0-9_])|{_RU_LOG_NOUN})")
LOG_FILE_HINT_RE = re.compile(r"(?i)[A-Za-z0-9_.-]+\.(?:log|ndjson|out|err)(?![A-Za-z0-9_])")
LOG_MISS_RE = re.compile(r"(?i)(?<![A-Za-zА-Яа-яЁё0-9_])(?:не\s+найд\w*|не\s+наш[её]л|не\s+нашл\w*|отсутств\w*|не\s+содерж\w*|не\s+обнаруж\w*|(?<!не )пуст(?:о[йе]?|ая?|ы[ейх]?|ого|ому|ым|ом|ую|ыми)?|not\s+found|could\s+not\s+find|cannot\s+find|failed\s+to\s+find|unable\s+to\s+find|did(?:n't|\s+not)\s+find|missing|no\s+(?:matching\s+)?(?:records?|entr(?:y|ies)|events?|lines?|messages?)|(?:do(?:es)?\s+not|doesn't|don't)\s+contain|absent|(?<!not )(?<!non-)(?<!non )empty)(?![A-Za-zА-Яа-яЁё0-9_])")
MISSING_LOG_DOC_RE = re.compile(r"(?i)(?<![A-Za-zА-Яа-яЁё0-9_])(?:no_match|no\s+match|no\s+(?:matching\s+)?(?:logs?|journals?|records?|entr(?:y|ies)|events?)|not\s+(?:available|saved|collected|captured|recorded|attached|present|found)|unavailable|не\s+(?:сохранен\w*|прилож\w*|передан\w*|собран\w*|попал\w*|доступн\w*|записан\w*)|нет\s+(?:совпаден\w*|запис\w*|лог\w*|журнал\w*)|без\s+(?:лог\w*|журнал\w*|запис\w*|совпаден\w*))(?![A-Za-zА-Яа-яЁё0-9_])")
ATTACHED_LOG_ME_RE = re.compile(rf"(?i)(?:(?:приложен\w*|вложен\w*|прочита\w*)[^.\n]{{0,30}}{_RU_LOG_NOUN}|attached\s+[^\n.]{{0,20}}\b(?:log|logs|journal)\b|attachment[^\n.]{{0,20}}\b(?:log|logs|journal)\b|\bL3\b)")
_RU_ATTACHED_LOG = rf"(?:приложен\w*|вложен\w*|сохран[её]н\w*)[ \t]+(?:[^\n.,;:]{{0,20}}(?:{_RU_LOG_NOUN}|файл\w*|вложени\w*)|[A-Za-z0-9_.-]{{1,40}}\.(?:log|txt|ndjson|out|err)\b)"
_RU_REQ_VERB = r"(?<![A-Za-zА-Яа-яЁё0-9_])(?:прочитать|прочитай(?:те)?|открыть|открой(?:те)?|добрать|добери(?:те)?|изучить|изучи(?:те)?|проверить|проверь(?:те)?|посмотреть|посмотри(?:те)?|проанализировать|проанализируй(?:те)?)(?![A-Za-zА-Яа-яЁё0-9_])"
_RU_MODAL = r"(?<![A-Za-zА-Яа-яЁё0-9_])(?:надо|нужно|необходимо|требуется|следует|стоит)(?![A-Za-zА-Яа-яЁё0-9_])"
_EN_ATTACHED_LOG = r"\b(?:the[ \t]+)?(?:attached|saved|uploaded|testops)[ \t]+(?:[^\n.,;:]{0,18}\b(?:logs?|journals?|attachments?|files?)\b|[A-Za-z0-9_.-]{1,40}\.(?:log|txt|ndjson|out|err)\b)"
_EN_IMP_VERB = r"\b(?:open|inspect|check|fetch|review|examine)\b"
_EN_READ_COMPLETED_RE = re.compile(
    r"(?i)^\s*read\b[^\n;:]{0,55}\b(?:attached|saved|uploaded|testops)\b[^\n;:]{0,55}"
    r"(?:\band\s+(?:found|saw|confirmed|verified|observed|determined|noted|checked)\b|\b(?:was|were|is|are)\s+(?:unrelated|irrelevant|empty|clean|other)\b)"
)
UNREAD_SAVED_LOG_ME_RE = re.compile(
    rf"(?i)("
    rf"{_RU_REQ_VERB}[ \t]+[^\n.,;:]{{0,25}}{_RU_ATTACHED_LOG}"
    rf"|{_RU_ATTACHED_LOG}[^\n.,;:]{{0,25}}(?:{_RU_MODAL}[ \t]+)?{_RU_REQ_VERB}"
    rf"|(?<![A-Za-zА-Яа-яЁё0-9_])(?:добрать|добери(?:те)?|выполнить|выполни(?:те)?|запросить|запроси(?:те)?|провести|проведи(?:те)?)[ \t]+[^\n.,;:]{{0,15}}\bL3\b"
    rf"|(?:(?:^|[;:.][ \t]*)|\b(?:need(?:s)?[ \t]+to|must|should|please|to)[ \t]+)(?:{_EN_IMP_VERB}|\bread\b)[ \t]+[^\n.,;:]{{0,20}}{_EN_ATTACHED_LOG}"
    rf"|{_EN_ATTACHED_LOG}[^\n.,;:]{{0,20}}\b(?:need(?:s)?[ \t]+to[ \t]+be|must[ \t]+be|should[ \t]+be)[ \t]+(?:read|opened|inspected|checked|reviewed)\b"
    rf"|(?:(?:^|[;:.][ \t]*)|\b(?:need(?:s)?[ \t]+to|must|should|to)[ \t]+)(?:fetch|run|collect)[ \t]+[^\n.,;:]{{0,15}}\bL3\b"
    rf")"
)
UNRELATED_LOG_DOC_RE = re.compile(
    r"(?i)(?:(?<![A-Za-zА-Яа-яЁё0-9_])(?:"
    r"посторонн\w*|сторонн\w*|непричастн\w*|нерелевант\w*"
    r"|не\s+относ\w*|не\s+связан\w*|не\s+име\w*\s+отношени\w*"
    r"|unrelated|irrelevant|not\s+related|not\s+relevant|bystander"
    r")(?![A-Za-zА-Яа-яЁё0-9_])"
    r"|(?:приложен\w*|вложен\w*|сохран[её]н\w*|только)[^\n.;:]{0,40}(?:другого\s+сервис\w*|других\s+сервис\w*)"
    r"|\b(?:attached|saved|only)\b[^\n.;:]{0,35}\b(?:(?:are|is)\s+)?(?:from\s+)?other\s+services?\b)"
)
_META_NOUN_EN = r"(?:(?:correlation|trace|request|oper(?:ation)?|user|session|order)[_-]?id|oper[_-]?uid|rq[_-]?uid|(?:correlation|trace|request|oper(?:ation)?|user|session|order)?[ \t]*(?:id|ids|header|headers|field|fields|param|params|parameter|parameters|details?|info|information|data|context|value|values|metadata))"
_META_NOUN_RU = r"(?:(?:correlation|trace|request|oper(?:ation)?|user|session|order)[_-]?id|oper[_-]?uid|rq[_-]?uid|(?:correlation|trace|request)?[ \t]*(?:id|идентификатор\w*|заголов\w*|пол[еяй]\w*|параметр\w*|детал\w*|данн\w*|контекст\w*|метаданн\w*)(?:[ \t]+(?:запроса|операции|корреляции|трассировки|пользователя|сессии))?)"
FALSE_MISS_OBJ_RE = re.compile(
    rf"(?i)(?:\b(?:missing|absent|no)[ \t]+{_META_NOUN_EN}\b"
    rf"|\b{_META_NOUN_EN}[ \t]+(?:(?:is|are|was|were)[ \t]+)?(?:missing|absent|not[ \t]+found|unavailable|empty)\b"
    rf"|(?<![A-Za-zА-Яа-яЁё0-9_])(?:отсутству\w*|нет|не\s+найд\w*|не\s+указан\w*)[ \t]+{_META_NOUN_RU}(?![A-Za-zА-Яа-яЁё0-9_])"
    rf"|(?<![A-Za-zА-Яа-яЁё0-9_]){_META_NOUN_RU}[ \t]+(?:отсутству\w*|не\s+найд\w*|не\s+указан\w*)(?![A-Za-zА-Яа-яЁё0-9_]))"
)
EXT_LOG_PREFIX_RE = re.compile(
    r"(?i)(?:^(?:loki|kibana|opensearch|elasticsearch|grafana|splunk|datadog|graylog|jaeger|tempo|seq|sentry|cloudwatch|journalctl|kubectl)(?:[:/\s·]|$)|^[a-z][a-z0-9+.-]{1,15}://|^[A-Za-z0-9_.-]+/event/)"
)
ATTACHMENT_HINT_RE = re.compile(
    rf"(?i)("
    r"[A-Za-z0-9_.-]+\.(?:log|txt|json|xml|ndjson|out|err|csv|html)(?![A-Za-z0-9_])"
    r"|[A-Za-z0-9_.-]*\*[A-Za-z0-9_.-]*"
    r"|(?<![A-Za-z0-9_-])[A-Za-z]{1,16}[_-][A-Za-z0-9_-]*\d[A-Za-z0-9_-]*(?![A-Za-z0-9_-])"
    rf"|(?<![A-Za-zА-Яа-яЁё0-9_])(?:attachment|attachments|log|logs|journal|stderr|stdout|вложени[еяюй]|вложений|вложениях)(?![A-Za-zА-Яа-яЁё0-9_])|{_RU_LOG_NOUN}"
    r")"
)
ENV_DIRECT_RE = re.compile(r"(?i)(?:UnknownHostException|ConnectException|Connection\s+refused|EAI_AGAIN|ENOTFOUND|no\s+such\s+host|\b50[234]\b|Bad\s+Gateway|Service\s+Unavailable|Gateway\s+Timeout)")
TIMEOUT_FAIL_RE = re.compile(r"(?i)(?:SocketTimeoutException|TimeoutException|Read\s+timed\s+out|timed?\s*out|таймаут)")
NON_GATEWAY_HTTP_RE = re.compile(r"(?i)(?:expected(?:[ \t]+status(?:[ \t]+code)?)?[ \t]*:?[ \t]*<?\d{3}>?[ \t]+but[ \t]+was[ \t]*:?[ \t]*<?(4\d\d|500|501|50[5-9]|5[1-9]\d)>?|\bhttp(?:/[0-9.]+)?[ \t]+(4\d\d|500|501|50[5-9]|5[1-9]\d)\b|\bstatus(?:[ \t]*code)?[ \t]*[:=][ \t]*(4\d\d|500|501|50[5-9]|5[1-9]\d)\b)")
HTTP_ONLY_NAME_RE = re.compile(r"(?i)^(?:att-\d+-)?http[-_]?(?:req|request|resp|response)(?:\.[a-z0-9]+)*$")
RUNNER_ONLY_NAME_RE = re.compile(r"(?i)^(?:att-\d+-)?(?:junit|pytest|testng|allure|gradle|maven|mvn|runner|console|webdriver|selenium|playwright|browser[-_]?console|test[-_]?runner)(?:[._-].*)?$")
ACTION_MARKER_RE = re.compile(r"(?i)(?:^(?:att-\d+-)?action(?:\s*\([^)]*\))?(?:\.txt)?$|(?<![A-Za-zА-Яа-яЁё0-9_-])(?:marker|маркер)(?![A-Za-zА-Яа-яЁё0-9_-])|(?<![A-Za-zА-Яа-яЁё0-9_-])(?:pod|log|logs)[-_ ]?collector(?![-_ ]?(?:service|app|backend|server|worker)|[A-Za-z0-9_])|сбор\s+логов|collect(?:ing)?\s+(?:pod\s+)?logs|(?<![A-Za-zА-Яа-яЁё0-9_-])action(?![A-Za-zА-Яа-яЁё0-9_-]).*(?:сбор|collect|pod|log|лог)|(?:сбор|collect|pod|log|лог).*(?<![A-Za-zА-Яа-яЁё0-9_-])action(?![A-Za-zА-Яа-яЁё0-9_-]))")
DB_DUMP_NAME_RE = re.compile(r"(?i)(?:\.(?:sql|csv|tsv)(?![A-Za-z0-9_])|(?:db|database|sql|table|pg|postgres|mysql|oracle|mongo)[-_ ]?(?:dump|state|snapshot|export|query|result)|[-_.](?:table|dump|query|result|export|snapshot)(?:[-_.]\d+)?\.(?:txt|sql|csv|tsv)$|дамп\s*бд|выгрузка\s*бд)")
PAYLOAD_OR_DOC_NAME_RE = re.compile(r"(?i)(?:\.(?:html?|xml|ya?ml|ini|conf|properties|toml)(?![A-Za-z0-9_])|[-_.](?:trr[qs]|rq|rs|req|resp|request|response|payload|body|headers?)(?:[-_.]\d+)?\.(?:json|xml|txt|ya?ml)$|^(?:att-\d+-)?(?:trr[qs]|soap[-_]?(?:req|resp|rq|rs)|page[-_]?source|dom[-_]?(?:dump|snapshot)|env[-_]?info)(?:[._\s-].*)?$|^(?:att-\d+-)?(?:rq|rs|req|resp|request|response|payload|body|headers?|environment)(?:[._\s-](?!.*(?:service|pod|app|backend|server|worker|log(?![a-z0-9_]))).*)?$)")
APP_LOG_NAME_RE = re.compile(r"(?i)(?:\.(?:log|ndjson|out|err)(?![A-Za-z0-9_])|(?<![A-Za-zА-Яа-яЁё0-9])(?:log|logs|journal|journals|pod|service|app|application|backend|server|worker|audit|stdout|stderr|лог(?:а|у|е|и|ов)?|журнал(?:а|у|е|ы|ов)?|под(?:а|ы|ов)?|сервис(?:а|ы|ов)?)(?![A-Za-zА-Яа-яЁё0-9]))")
APP_LOG_LINE_RE = re.compile(r"(?i)(?:\b(?:ERROR|FATAL|SEVERE|CRITICAL|PANIC|WARN|WARNING|INFO|DEBUG|TRACE|Traceback)\b|\b[A-Za-z0-9_]*Exception\b|Caused\s+by:|panic:|\"(?:level|severity|@l|logger|log_level|loglevel|lvl|log\.level)\"\s*:|(?-i:\"s\"\s*:\s*\"[EFWID]\d?\")|(?-i:\bAMQ\d{4}[ESTWI]:)|####<[^<>\r\n]{1,120}>\s*<(?:Error|Warning|Notice|Info|Critical|Alert|Emergency)>|(?-i:\bBEA-(?!000000\b)\d{6}\b)|\b(?:stdout|stderr)\s+[FP]\b|\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}|\b\d{2}:\d{2}:\d{2}[.,]\d{3}\b)")
APP_LOG_DIAG_RE = re.compile(r"(?i)(?:\b(?:ERROR|FATAL|SEVERE|CRITICAL|PANIC|WARN|WARNING|Traceback|failed|refused|reset|rejected|denied|timeout|timed\s+out|deadlock|segfault)\b|\b(?:disk\s+full|out\s+of\s+memory|broken\s+pipe|segmentation\s+fault)\b|\b[A-Za-z0-9_]*Exception\b|Caused\s+by:|panic:|\"(?:level|lvl)\"\s*:\s*(?:3|4|5|50|60)(?=[,\s}])|(?-i:\"s\"\s*:\s*\"[EFW]\")|(?-i:\bAMQ\d{4}[ESTW]:)|####<[^<>\r\n]{1,120}>\s*<(?:Error|Warning|Critical|Alert|Emergency)>|(?-i:\bBEA-(?!000000\b)\d{6}\b)|(?:error|err|fault|status|result|return|response)_?code[\"']?\s*[:=]\s*[\"']?(?!0\b|000\b|20[0-4]\b|null\b|none\b|ok\b|success\b|false\b)[A-Za-z0-9_-]+|\bHTTP(?:/[0-9.]+)?\s+[45]\d\d\b)")
SQL_DUMP_LINE_RE = re.compile(r"(?im)^[ \t]*(?:SELECT\s+|INSERT\s+INTO\s+|CREATE\s+TABLE\s+|DROP\s+TABLE\s+|ALTER\s+TABLE\s+|COPY\s+\S+\s+FROM\s+|--\s*PostgreSQL\b)")
SQL_LOG_OVERRIDE_RE = re.compile(r"(?m)^[ \t]*(?:\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}\S*[ \t]+(?:\[[^\]]+\][ \t]+)?(?:ERROR|FATAL|SEVERE|CRITICAL|PANIC|WARN|WARNING|INFO|DEBUG|TRACE)\b|\d{2}:\d{2}:\d{2}[.,]\d{3}[ \t]+(?:\[[^\]]+\][ \t]+)?(?:ERROR|FATAL|SEVERE|CRITICAL|PANIC|WARN|WARNING|INFO|DEBUG|TRACE)\b|(?:ERROR|FATAL|SEVERE|CRITICAL|PANIC|WARN|WARNING|INFO|DEBUG|TRACE)(?:[:|\[]|[ \t]+\S)|Traceback\s+\(most\s+recent|Caused\s+by:|AMQ\d{4}[ESTWI]:|####<[^<>\r\n]{1,120}>\s*<)")
PSQL_FOOTER_RE = re.compile(r"(?m)^[ \t]*\(\d+\s+rows?\)[ \t]*$")
JSON_LOG_LOGGER_KEYS = frozenset({"severity", "@l", "logger", "log_level", "loglevel", "lvl", "log.level", "@mt", "@x", "thread", "thread_name"})
JSON_LOG_STRONG_KEYS = JSON_LOG_LOGGER_KEYS | frozenset({"stack_trace", "stacktrace"})
CRI_LINE_PREFIX_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?[ \t]+(?:stdout|stderr)[ \t]+[FP][ \t]+")
STACK_CONT_RE = re.compile(r"^[ \t]*(?:Caused\s+by:|at\s+|\.\.\.\s+\d+\s+more|DETAIL:|HINT:|CONTEXT:|STATEMENT:)")
LOG_EVENT_START_RE = re.compile(r"^(?:\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}|\d{2}:\d{2}:\d{2}[.,]\d{3}|\[[A-Za-z0-9_.:/-]+\][ \t]+(?:\d{4}-\d{2}-\d{2}|ERROR|FATAL|WARN|INFO|DEBUG|TRACE))")
JSON_LOG_LEVEL_VALS = frozenset({"trace", "debug", "info", "warn", "warning", "error", "err", "fatal", "severe", "critical", "panic", "emerg", "alert", "notice"})
JSON_LOG_TS_KEYS = frozenset({"timestamp", "ts", "@timestamp", "time", "datetime", "t"})
JSON_LOG_MSG_KEYS = frozenset({"message", "msg", "@mt", "log", "text"})
JSON_LOG_MSG_SIGNAL_RE = re.compile(r"(?:\b(?:ERROR|FATAL|SEVERE|CRITICAL|PANIC|WARN|WARNING|INFO|DEBUG|TRACE|Traceback)\b|\b[A-Za-z0-9_]*Exception\b|Caused\s+by:|\bAMQ\d{4}[ESTWI]:|####<[^<>\r\n]{1,120}>\s*<|(?i:\b(?:connection\s+(?:refused|reset|closed|timed?\s*out)|timed?\s*out|timeout|broken\s+pipe|deadlock|disk\s+full|out\s+of\s+memory|socket\s+closed|panic:)\b))")
LINE_RANGE_SPEC_RE = re.compile(r"(?i)^(?:строк[аи]|стр\.?|lines?)\s+(\d{1,9})(?:\s*[-–]\s*(\d{1,9}))?$")
MALFORMED_ATT_REF_RE = re.compile(r"(?i)(?:^\s*(?:attachment|вложени[ея]?)\s*[:=-]|^\s*(?:att(?:achment)?[-_]\d+|вложение[-_]\d+)|evidence/attachments/)")
CORR_BASE_KEYS = ("operUID", "rqUID", "requestId", "request_id", "correlationId", "corrId", "corr", "traceId", "trace_id", "traceparent")
THREAD_TOK_RE = re.compile(r"(?i)(?:\[([A-Za-z0-9_.:/-]*\d[A-Za-z0-9_.:/-]*)\]|\b((?:http-nio-\d+-exec-\d+|worker-\d+|thread-\d+|default\s+task-\d+|pool-\d+-thread-\d+))\b)")
LIM_WRAPPER_WORD_RE = re.compile(
    r"(?i)(?<![A-Za-zА-Яа-яЁё0-9_])(?:"
    r"result_id|problem_id|results?|problems?|state|status|reason|for|rid|pid|id"
    r"|результат(?:а|у|ом|е|ы|ов|ам|ами|ах)?"
    r"|проблем(?:а|ы|е|у|ой)?"
    r"|статус(?:а|у|ом|е)?"
    r"|причин(?:а|ы|е|у|ой)?"
    r"|для"
    r")(?![A-Za-zА-Яа-яЁё0-9_])"
)
BARE_REF_ID_RE = re.compile(r"(?<![A-Za-z0-9_-])(?:P[0-9]{3,}|RG[0-9]{3,}|E[0-9]{2,})(?![A-Za-z0-9_-])")
CONTRADICTORY_RAW_REF_RE = re.compile(r"(?i)^(?:attachment\b|вложение\b|evidence/attachments/|screenshot\b|скриншот\b|loki\b|kibana\b|opensearch\b)")
EXPLICIT_RAW_FILE_RE = re.compile(r"(evidence/raw/[A-Za-z0-9_.-]+\.json)")
EXPLICIT_LVL_RE = re.compile(r"(?<![A-Za-z0-9_])(L[0-3])(?![A-Za-z0-9_])", re.I)
_BARE_UNIT = (
    r"(?:"
    r"(?:(?:java\.lang\.AssertionError|org\.opentest4j\.AssertionFailedError|AssertionError)[ \t]*:[ \t]*)?"
    r"(?:1[ \t]+expectation[ \t]+failed\.?[ \t]*)?"
    r"(?:status[ \t]+code[ \t]+is[ \t]+not[ \t]+\d+[ \t]*(?:\([^)\r\n]*\)[ \t]*)?==>[ \t]*)?"
    r"expected(?:[ \t]+status(?:[ \t]+code)?)?[ \t]*:?[ \t]*(?:<[^<>\r\n]+>|[^\s<>\r\n;]+)[ \t]+but[ \t]+was[ \t]*:?[ \t]*(?:<[^<>\r\n]+>|[^\s<>\r\n;]+)\.?"
    r"|(?:http(?:/[0-9.]+)?[ \t]+)?(?:status(?:[ \t]*code)?[ \t]*[:=]?[ \t]*)?[45]\d\d"
    r"(?:[ \t]+(?:Internal Server Error|Bad Gateway|Service Unavailable|Gateway Timeout|Bad Request|Unauthorized|Forbidden|Not Found|Method Not Allowed|Conflict|Unprocessable Entity|Too Many Requests|Not Implemented|HTTP Version Not Supported))?\.?"
    r")"
)
BARE_ERROR_REPEAT_RE = re.compile(rf"^{_BARE_UNIT}(?:[\s,;|•·./…—–-]+{_BARE_UNIT})*$", re.I)

def _is_bare_error_quote(quote):
    if not isinstance(quote, str):
        return True
    cleaned = re.sub(r"\[REDACTED\]", " ", quote)
    segs = []
    for raw_seg in re.split(r"[\r\n]+|\.\.\.|…|[;|]+", cleaned):
        s = re.sub(r"\s+", " ", raw_seg).strip()
        if s and s not in segs:
            segs.append(s)
    if not segs:
        return True
    return all(bool(BARE_ERROR_RE.match(seg) or BARE_ERROR_REPEAT_RE.fullmatch(seg)) for seg in segs)

def norm_code_path(path_s):
    if not isinstance(path_s, str):
        return ""
    p_norm = path_s.strip().replace("\\", "/")
    while p_norm.startswith("./"):
        p_norm = p_norm[2:]
    return p_norm

def _parse_code_line_range(spec):
    m = LINE_RANGE_SPEC_RE.fullmatch(spec.strip())
    if not m:
        return None
    s_ln = int(m.group(1))
    e_ln = int(m.group(2)) if m.group(2) is not None else s_ln
    return (s_ln, e_ln)

def extract_code_ref(src_ref):
    if not isinstance(src_ref, str):
        return ("", None)
    s = src_ref.strip()
    lr = None
    if "·" in s:
        left, right = s.rsplit("·", 1)
        lr_p = _parse_code_line_range(right.strip())
        if lr_p is not None:
            lr = lr_p
            s = left.strip()
    m_par = re.search(r"\s+\(([^()]+)\)\s*$", s)
    if m_par and lr is None:
        lr_p = _parse_code_line_range(m_par.group(1).strip())
        if lr_p is not None:
            lr = lr_p
            s = s[: m_par.start()].strip()
    m_frag = re.search(r"#([^\s/]+)$", s)
    if m_frag:
        frag = m_frag.group(1)
        m_fl = re.fullmatch(r"L(\d{1,9})(?:[-–]L?(\d{1,9}))?", frag, re.I)
        if m_fl:
            if lr is None:
                s_ln = int(m_fl.group(1))
                e_ln = int(m_fl.group(2)) if m_fl.group(2) is not None else s_ln
                lr = (s_ln, e_ln)
            s = s[: m_frag.start()].strip()
        elif re.match(r"L\d", frag, re.I):
            return ("", None)
        else:
            s = s[: m_frag.start()].strip()
    m_col = re.search(r":(\d{1,9})(?:[-–](\d{1,9}))?$", s)
    if m_col and lr is None:
        s_ln = int(m_col.group(1))
        e_ln = int(m_col.group(2)) if m_col.group(2) is not None else s_ln
        lr = (s_ln, e_ln)
        s = s[: m_col.start()].strip()
    return (norm_code_path(s), lr)

def extract_code_ref_path(src_ref):
    return extract_code_ref(src_ref)[0]

def check_ancestors_no_symlink(raw_path):
    p = pathlib.Path(os.path.abspath(str(raw_path)))
    for anc in (p, *p.parents):
        if str(anc) in SYSTEM_SYMLINKS:
            continue
        if anc.is_symlink():
            raise ValueError(f"Symlink ancestor rejected: {anc}")
    return p

def within_root(trusted_root, target):
    return os.path.commonpath([str(trusted_root), str(target.resolve())]) == str(trusted_root)

def safe_check_file(base_raw, rel_path, max_bytes, *, check_sensitive=False):
    base_p = check_ancestors_no_symlink(base_raw)
    if not base_p.is_dir():
        raise ValueError("Untrusted base directory")
    trusted = base_p.resolve()
    p = pathlib.Path(rel_path)
    if p.is_absolute() or ".." in p.parts:
        raise ValueError(f"Unsafe relative path: {rel_path}")
    cur = trusted
    for part in p.parts:
        if check_sensitive and (part == ".git" or SENSITIVE_NAME_RE.search(part)):
            raise ValueError(f"Sensitive path rejected: {rel_path}")
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"Symlink rejected: {rel_path}")
    if not cur.is_file() or not within_root(trusted, cur):
        raise ValueError(f"File not found inside root: {rel_path}")
    sz = cur.stat().st_size
    if sz > max_bytes:
        raise ValueError(f"File exceeds size cap ({max_bytes}B): {rel_path}")
    return cur, sz

def safe_read_file(base_raw, rel_path, max_bytes, *, check_sensitive=False):
    cur, _ = safe_check_file(base_raw, rel_path, max_bytes, check_sensitive=check_sensitive)
    return cur.read_text(encoding="utf-8", errors="replace")

def quote_in_source(quote, source_text):
    norm = lambda s: re.sub(r"\s+", " ", s).strip()
    src = norm(source_text)
    parts = [p.strip() for p in re.split(r"…|\.\.\.", norm(quote)) if p.strip()]
    pos = 0
    for part in parts:
        idx = src.find(part, pos)
        if idx == -1:
            return False
        pos = idx + len(part)
    return bool(parts)

standalone_mode = False
pos_args = []
for a in sys.argv[1:]:
    if a == "--standalone":
        standalone_mode = True
    else:
        pos_args.append(a)
if len(pos_args) < 2:
    raise SystemExit("Usage: <triage-result.json> <repo_root> [inventory/summary.json] [--standalone]")
triage_raw = check_ancestors_no_symlink(pos_args[0])
repo_raw = check_ancestors_no_symlink(pos_args[1])
inv_raw = check_ancestors_no_symlink(pos_args[2]) if len(pos_args) > 2 else None
if not triage_raw.is_file() or not repo_raw.is_dir():
    raise SystemExit("Invalid triage-result.json or repo_root path")
run_dir_raw = triage_raw.parent

data = json.loads(triage_raw.read_text(encoding="utf-8"))
errors = []

# 0. Ключевые структурные инварианты канонического triage-result.json
if not isinstance(data, dict):
    raise SystemExit("triage-result.json must be a JSON object")
if data.get("schema_version") != "1.0":
    errors.append(f"invalid schema_version: {data.get('schema_version')!r}")
if data.get("analysis_only") is not True:
    errors.append(f"analysis_only must be true, got {data.get('analysis_only')!r}")
if not isinstance(data.get("run_id"), str) or not SAFE_ID_RE.fullmatch(data["run_id"]):
    errors.append(f"invalid run_id: {data.get('run_id')!r}")
if not isinstance(data.get("generated_at"), str) or not data["generated_at"].strip():
    errors.append("missing generated_at")
for req_dict in ("scope", "coverage", "validation"):
    if not isinstance(data.get(req_dict), dict):
        errors.append(f"missing or invalid object: {req_dict}")
for req_list in ("results", "problems", "evidence", "related_groups", "passed_after_retry", "muted_failures"):
    if not isinstance(data.get(req_list), list):
        errors.append(f"missing or invalid array: {req_list}")
if "shards" not in data:
    errors.append("missing required key: shards")
elif data["shards"] is not None and not isinstance(data["shards"], dict):
    errors.append("shards must be null or object")

cov = data.get("coverage") if isinstance(data.get("coverage"), dict) else {}
scope = data.get("scope") if isinstance(data.get("scope"), dict) else {}
val_obj = data.get("validation") if isinstance(data.get("validation"), dict) else {}
extra_val = set(val_obj) - {"structure", "membership", "evidence_quotes", "code_locations", "acquisition"}
if extra_val:
    errors.append(f"validation has unexpected keys (do not copy checks.manifest here): {sorted(extra_val)}")
for vk in ("structure", "membership", "evidence_quotes", "code_locations"):
    if val_obj.get(vk) not in VAL_STATE_ENUM:
        errors.append(f"invalid validation.{vk}: {val_obj.get(vk)!r}")
if val_obj.get("acquisition") not in COMP_ENUM:
    errors.append(f"[11.7] invalid validation.acquisition: {val_obj.get('acquisition')!r}")
if "project_id" not in scope:
    errors.append("missing required key: scope.project_id")
elif scope.get("project_id") is not None and (not isinstance(scope.get("project_id"), str) or not SAFE_ID_RE.fullmatch(scope["project_id"])):
    errors.append(f"invalid scope.project_id: {scope.get('project_id')!r}")
if not isinstance(scope.get("launch_id"), str) or not SAFE_ID_RE.fullmatch(scope["launch_id"]):
    errors.append(f"invalid scope.launch_id: {scope.get('launch_id')!r}")
col_scope = scope.get("collection_scope")
if col_scope not in COL_SCOPE_ENUM:
    errors.append(f"invalid scope.collection_scope: {col_scope!r}")
if scope.get("revision_match") not in REV_MATCH_ENUM:
    errors.append(f"invalid scope.revision_match: {scope.get('revision_match')!r}")
for rk in ("repo_revision", "launch_revision"):
    if rk not in scope:
        errors.append(f"missing required key: scope.{rk}")
    elif scope[rk] is not None and not isinstance(scope[rk], str):
        errors.append(f"invalid scope.{rk}: expected string or null")
if "repo_dirty" not in scope:
    errors.append("missing required key: scope.repo_dirty")
elif scope["repo_dirty"] is not None and type(scope["repo_dirty"]) is not bool:
    errors.append(f"invalid scope.repo_dirty: expected boolean or null, got {scope['repo_dirty']!r}")
for ck in ("inventory", "details", "diagnosis"):
    if cov.get(ck) not in COMP_ENUM:
        pfx_c = "[11.7] " if ck == "details" else ""
        errors.append(f"{pfx_c}invalid coverage.{ck}: {cov.get(ck)!r}")
for lk in ("limitations", "warnings"):
    if not isinstance(cov.get(lk), list) or not all(isinstance(x, str) for x in cov[lk]):
        pfx_l = "[11.7] " if lk == "limitations" else ""
        errors.append(f"{pfx_l}invalid coverage.{lk}: expected list of strings")

problems = data.get("problems") if isinstance(data.get("problems"), list) else []
related = data.get("related_groups") if isinstance(data.get("related_groups"), list) else []
shards = data.get("shards") if isinstance(data.get("shards"), dict) else None

# 1. Загрузка results и evidence (inline или строго валидируемые шарды)
if shards is None:
    results = data.get("results") if isinstance(data.get("results"), list) else []
    evidence = data.get("evidence") if isinstance(data.get("evidence"), list) else []
else:
    if (isinstance(data.get("results"), list) and data["results"]) or (isinstance(data.get("evidence"), list) and data["evidence"]):
        errors.append("sharded mode requires empty top-level results[] and evidence[]")
    results, evidence = [], []
    if not isinstance(shards.get("results_files"), list) or not shards["results_files"]:
        errors.append("sharded mode requires non-empty shards.results_files")
    if "evidence_files" not in shards or not isinstance(shards.get("evidence_files"), list):
        errors.append("sharded mode requires shards.evidence_files list")
    for rel in (shards.get("results_files") if isinstance(shards.get("results_files"), list) else []):
        if not isinstance(rel, str) or not SHARD_REF_RE.fullmatch(rel):
            errors.append(f"invalid shard path: {rel}")
            continue
        try:
            chunk = json.loads(safe_read_file(run_dir_raw, rel, MAX_SHARD_BYTES))
            if not isinstance(chunk, list):
                errors.append(f"results shard must be list: {rel}")
                continue
            results.extend(chunk)
        except Exception as exc:
            errors.append(f"results shard error ({rel}): {exc}")
    for rel in (shards.get("evidence_files") if isinstance(shards.get("evidence_files"), list) else []):
        if not isinstance(rel, str) or not SHARD_REF_RE.fullmatch(rel):
            errors.append(f"invalid shard path: {rel}")
            continue
        try:
            chunk = json.loads(safe_read_file(run_dir_raw, rel, MAX_SHARD_BYTES))
            if not isinstance(chunk, list):
                errors.append(f"evidence shard must be list: {rel}")
                continue
            evidence.extend(chunk)
        except Exception as exc:
            errors.append(f"evidence shard error ({rel}): {exc}")

# 2. Scope-aware уравнения покрытия и популяции
active = cov.get("active_failures", -1)
s_counts = cov.get("diagnosed_count", 0) + cov.get("provisional_count", 0) + cov.get("unresolved_count", 0)
if active != s_counts:
    errors.append(f"coverage equation mismatch: active={active} != sum={s_counts}")

uniq = cov.get("unique_results", -1)
if uniq < active:
    errors.append(f"unique_results={uniq} < active_failures={active}")

par_list = data.get("passed_after_retry") if isinstance(data.get("passed_after_retry"), list) else []
muted_list = data.get("muted_failures") if isinstance(data.get("muted_failures"), list) else []
par_count = cov.get("passed_after_retry_count")
passed_count = cov.get("passed")
if isinstance(passed_count, int) and passed_count < max(par_count if isinstance(par_count, int) else 0, len(par_list)):
    errors.append(f"passed={passed_count} < passed_after_retry ({par_count}/{len(par_list)})")
if cov.get("hidden") == 0 and ((isinstance(par_count, int) and par_count > 0) or len(par_list) > 0):
    errors.append(f"hidden=0 contradicts non-zero passed_after_retry ({par_count}/{len(par_list)})")

if col_scope == "full_launch":
    pop_keys = ("passed", "skipped", "muted", "hidden", "active_failures")
    if not all(isinstance(cov.get(k), int) for k in pop_keys):
        errors.append("full_launch requires integer values for passed/skipped/muted/hidden/active_failures")
    else:
        total_pop = sum(cov[k] for k in pop_keys)
        if uniq != total_pop:
            errors.append(f"full_launch unique_results={uniq} != total population ({total_pop})")
    if isinstance(par_count, int) and par_count != len(par_list):
        errors.append(f"full_launch passed_after_retry_count={par_count} != len(passed_after_retry)={len(par_list)}")
    if isinstance(cov.get("muted"), int) and cov["muted"] != len(muted_list):
        errors.append(f"full_launch muted={cov['muted']} != len(muted_failures)={len(muted_list)}")
else:
    if isinstance(par_count, int) and par_count < len(par_list):
        errors.append("passed_after_retry_count < len(passed_after_retry)")
    if isinstance(cov.get("muted"), int) and cov["muted"] < len(muted_list):
        errors.append("muted count < len(muted_failures)")

# 3. Полная валидация каждого result (включая элементы шардов)
res_map = {}
for idx, r in enumerate(results):
    if not isinstance(r, dict):
        errors.append(f"results[{idx}] is not an object")
        continue
    rid = r.get("result_id")
    if not isinstance(rid, str) or not SAFE_ID_RE.fullmatch(rid):
        errors.append(f"results[{idx}] invalid result_id: {rid!r}")
        continue
    if not isinstance(r.get("name"), str) or not r["name"].strip():
        errors.append(f"result {rid} missing required non-empty name")
    if r.get("status") not in ("failed", "broken"):
        errors.append(f"result {rid} has non-failure status: {r.get('status')!r}")
    if "test_case_id" in r and r["test_case_id"] is not None and (not isinstance(r["test_case_id"], str) or not SAFE_ID_RE.fullmatch(r["test_case_id"])):
        errors.append(f"result {rid} invalid test_case_id: {r['test_case_id']!r}")
    if "full_name" in r and r["full_name"] is not None and not isinstance(r["full_name"], str):
        errors.append(f"result {rid} full_name must be string or null")
    if "hidden_attempts" in r and (type(r["hidden_attempts"]) is not int or r["hidden_attempts"] < 0):
        errors.append(f"result {rid} hidden_attempts must be int >= 0, got {r['hidden_attempts']!r}")
    if "retry_same_as_final" in r and r["retry_same_as_final"] is not None and type(r["retry_same_as_final"]) is not bool:
        errors.append(f"result {rid} retry_same_as_final must be boolean or null")
    if rid in res_map:
        errors.append(f"duplicate result_id in results[]: {rid}")
    res_map[rid] = r
if len(res_map) != active:
    errors.append(f"len(results)={len(res_map)} != active_failures={active}")

if inv_raw is not None:
    if not inv_raw.is_file():
        errors.append("invalid inventory summary path")
    else:
        inv = json.loads(inv_raw.read_text(encoding="utf-8"))
        if inv.get("unique_results") != uniq:
            errors.append(f"triage unique_results={uniq} != inventory {inv.get('unique_results')}")
        ic = inv.get("counts", {})
        for k in ("passed", "skipped", "muted", "hidden", "passed_after_retry_count", "active_failures"):
            if ic.get(k) is not None and cov.get(k) != ic.get(k):
                errors.append(f"coverage.{k}={cov.get(k)} != inventory {ic.get(k)}")
        if "active_result_ids" not in inv or not isinstance(inv["active_result_ids"], list):
            errors.append("inventory/summary.json missing active_result_ids list")
        elif set(inv["active_result_ids"]) != set(res_map):
            errors.append("results[] IDs do not match inventory/summary.json active_result_ids")

muted_ids = set()
for idx, x in enumerate(muted_list):
    rid = x.get("result_id") if isinstance(x, dict) else None
    if not isinstance(rid, str) or not SAFE_ID_RE.fullmatch(rid):
        errors.append(f"muted_failures[{idx}]: invalid result_id")
    elif rid in muted_ids:
        errors.append(f"duplicate result_id in muted_failures[]: {rid}")
    else:
        muted_ids.add(rid)
    if isinstance(x, dict):
        if x.get("status") not in FAIL_STATUS_ENUM:
            errors.append(f"muted_failures[{idx}]: invalid status {x.get('status')!r}")
        if not isinstance(x.get("name"), str) or not x["name"].strip():
            errors.append(f"muted_failures[{idx}]: missing name")
par_ids = set()
for idx, x in enumerate(par_list):
    rid = x.get("result_id") if isinstance(x, dict) else None
    if not isinstance(rid, str) or not SAFE_ID_RE.fullmatch(rid):
        errors.append(f"passed_after_retry[{idx}]: invalid result_id")
    elif rid in par_ids:
        errors.append(f"duplicate result_id in passed_after_retry[]: {rid}")
    else:
        par_ids.add(rid)
    if isinstance(x, dict):
        if not isinstance(x.get("name"), str) or not x["name"].strip():
            errors.append(f"passed_after_retry[{idx}]: missing name")
        fa = x.get("failed_attempts")
        if type(fa) is not int or fa < 1:
            errors.append(f"passed_after_retry[{idx}]: failed_attempts must be int >= 1, got {fa!r}")
        if "test_case_id" in x and x["test_case_id"] is not None and (not isinstance(x["test_case_id"], str) or not SAFE_ID_RE.fullmatch(x["test_case_id"])):
            errors.append(f"passed_after_retry[{idx}]: invalid test_case_id {x['test_case_id']!r}")
        if "sample_error" in x and x["sample_error"] is not None and not isinstance(x["sample_error"], str):
            errors.append(f"passed_after_retry[{idx}]: sample_error must be string or null")
if muted_ids & par_ids:
    errors.append(f"muted_failures overlaps passed_after_retry: {sorted(muted_ids & par_ids)}")
if set(res_map) & (muted_ids | par_ids):
    errors.append(f"active results overlap muted/passed_after_retry: {sorted(set(res_map) & (muted_ids | par_ids))}")

basis_counts = {"direct_evidence": 0, "provisional_bucket": 0, "unresolved": 0}
for r in res_map.values():
    b = r.get("assignment_basis")
    if b in basis_counts:
        basis_counts[b] += 1
    else:
        errors.append(f"result {r['result_id']} invalid assignment_basis: {b!r}")
if (basis_counts["direct_evidence"] != cov.get("diagnosed_count")
        or basis_counts["provisional_bucket"] != cov.get("provisional_count")
        or basis_counts["unresolved"] != cov.get("unresolved_count")):
    errors.append(f"assignment_basis counts {basis_counts} != coverage counts")

# 4. Полная валидация evidence[] (включая элементы шардов и канонический формат E001)
ev_map = {}
for idx, e in enumerate(evidence):
    if not isinstance(e, dict):
        errors.append(f"evidence[{idx}] is not an object")
        continue
    eid = e.get("evidence_id")
    if not isinstance(eid, str) or not CANONICAL_EID_RE.fullmatch(eid):
        errors.append(f"evidence[{idx}] invalid canonical evidence_id (expected ^E[0-9]{{2,}}$): {eid!r}")
        continue
    if eid in ev_map:
        errors.append(f"duplicate evidence_id: {eid}")
    if not isinstance(e.get("result_id"), str) or not SAFE_ID_RE.fullmatch(e["result_id"]):
        errors.append(f"{eid}: invalid result_id")
    if e.get("source_type") not in SOURCE_TYPES:
        errors.append(f"{eid}: invalid or missing source_type")
    if not isinstance(e.get("source_ref"), str) or not e["source_ref"].strip():
        errors.append(f"{eid}: missing required source_ref")
    if e.get("correlation") not in CORR_ENUM:
        errors.append(f"{eid}: invalid or missing correlation")
    if e.get("verification") not in VERIF_ENUM:
        errors.append(f"{eid}: invalid or missing verification")
    if "note" in e and e["note"] is not None and not isinstance(e["note"], str):
        errors.append(f"{eid}: note must be string or null")
    q_str = e.get("quote")
    if not isinstance(q_str, str):
        errors.append(f"{eid}: quote must be string")
    else:
        unred_q = re.sub(r"\[REDACTED\]", "", q_str)
        alnum = sum(ch.isalnum() for ch in unred_q)
        if alnum < 8:
            errors.append(f"{eid}: quote too short ({alnum} unredacted alnum chars)")
        if len(q_str) > 400:
            errors.append(f"{eid}: quote exceeds maxLength 400 ({len(q_str)} chars)")
    ev_map[eid] = e

# 5. Проблемы: структура, владение, шарды members_ref, вложенные evidence_ids, code_locations, patch_hints
prob_map = {}
prob_members_map = {}
assigned_owner = {}
code_checked = False
for p in problems:
    if not isinstance(p, dict):
        errors.append("problem entry is not an object")
        continue
    pid = p.get("problem_id")
    if not isinstance(pid, str) or not PROBLEM_ID_RE.fullmatch(pid):
        errors.append(f"invalid problem_id: {pid!r}")
        continue
    if pid in prob_map:
        errors.append(f"duplicate problem_id: {pid}")
    prob_map[pid] = p
    if p.get("category") not in CAT_ENUM:
        errors.append(f"{pid}: invalid category {p.get('category')!r}")
    if p.get("grouping_basis") not in GROUPING_ENUM:
        errors.append(f"{pid}: invalid grouping_basis {p.get('grouping_basis')!r}")
    if p.get("consistency") not in CONS_ENUM:
        errors.append(f"{pid}: invalid consistency {p.get('consistency')!r}")
    if p.get("confidence") not in CONF_ENUM:
        errors.append(f"{pid}: invalid confidence {p.get('confidence')!r}")
    if p.get("suggested_next_action") not in NEXT_ACTION_ENUM:
        errors.append(f"{pid}: invalid suggested_next_action {p.get('suggested_next_action')!r}")
    if "app_logs_status" in p and p.get("app_logs_status") not in APP_LOGS_STATUS_ENUM:
        errors.append(f"{pid}: invalid app_logs_status {p.get('app_logs_status')!r}")
    if "consistency_notes" in p and p["consistency_notes"] is not None and not isinstance(p["consistency_notes"], str):
        errors.append(f"{pid}: consistency_notes must be string or null")
    for req_plist in ("member_result_ids", "provisional_result_ids", "representative_result_ids", "evidence_ids", "code_locations", "patch_hints", "missing_evidence"):
        if not isinstance(p.get(req_plist), list):
            errors.append(f"{pid}: missing or invalid list {req_plist}")
    if "members_ref" not in p:
        errors.append(f"{pid}: missing required key members_ref")
    if "cause" not in p:
        pfx_cu = "[11.2] " if p.get("category") == "unknown" else ""
        errors.append(f"{pfx_cu}{pid}: missing required key cause")
    if not isinstance(p.get("title"), str) or not p["title"].strip():
        errors.append(f"{pid}: missing title")
    if not isinstance(p.get("symptom"), str) or not p["symptom"].strip():
        errors.append(f"{pid}: missing symptom")
    if not isinstance(p.get("recommendations"), list) or not p["recommendations"] or not all(isinstance(r, str) and r.strip() for r in p["recommendations"]):
        errors.append(f"{pid}: recommendations must be non-empty list of non-empty strings")
    if isinstance(p.get("missing_evidence"), list) and not all(isinstance(m, str) and m.strip() for m in p["missing_evidence"]):
        errors.append(f"{pid}: missing_evidence entries must be non-empty strings")
    if shards is not None:
        if (isinstance(p.get("member_result_ids"), list) and p["member_result_ids"]) or (isinstance(p.get("provisional_result_ids"), list) and p["provisional_result_ids"]):
            errors.append(f"{pid}: sharded mode forbids non-empty inline membership")
        mref = p.get("members_ref")
        if not isinstance(mref, str) or not SHARD_REF_RE.fullmatch(mref):
            errors.append(f"{pid}: sharded mode requires valid shards/ members_ref")
            m_list, pr_list = [], []
        else:
            try:
                mdata = json.loads(safe_read_file(run_dir_raw, mref, MAX_SHARD_BYTES))
                if mdata.get("problem_id") != pid:
                    errors.append(f"{pid}: members_ref problem_id mismatch ({mdata.get('problem_id')})")
                m_list = mdata.get("member_result_ids")
                pr_list = mdata.get("provisional_result_ids")
                if not isinstance(m_list, list) or not isinstance(pr_list, list):
                    errors.append(f"{pid}: members_ref arrays malformed")
                    m_list, pr_list = [], []
            except Exception as exc:
                errors.append(f"{pid}: members_ref error ({mref}): {exc}")
                m_list, pr_list = [], []
    else:
        if p.get("members_ref") is not None:
            errors.append(f"{pid}: inline mode forbids members_ref")
        m_list = p.get("member_result_ids") if isinstance(p.get("member_result_ids"), list) else []
        pr_list = p.get("provisional_result_ids") if isinstance(p.get("provisional_result_ids"), list) else []

    if len(m_list) != len(set(m_list)):
        errors.append(f"{pid}: duplicate entries inside member_result_ids")
    if len(pr_list) != len(set(pr_list)):
        errors.append(f"{pid}: duplicate entries inside provisional_result_ids")
    members, prov = set(m_list), set(pr_list)
    if members & prov:
        errors.append(f"{pid}: overlap between member and provisional result_ids")
    both = members | prov
    if not both:
        errors.append(f"{pid}: empty problem membership")
    if p.get("total_affected_count") != len(both):
        errors.append(f"{pid}: total_affected_count={p.get('total_affected_count')} != {len(both)}")
    rep_list = p.get("representative_result_ids") if isinstance(p.get("representative_result_ids"), list) else []
    if len(rep_list) != len(set(rep_list)):
        errors.append(f"{pid}: duplicate entries inside representative_result_ids")
    for rr in rep_list:
        if not isinstance(rr, str) or not SAFE_ID_RE.fullmatch(rr):
            errors.append(f"{pid}: invalid representative_result_id {rr!r}")
    prob_members_map[pid] = (list(m_list), list(pr_list), list(rep_list))
    reps = set(rep_list)
    if not reps.issubset(both):
        errors.append(f"{pid}: representative_result_ids not subset of problem members")

    for rid in both:
        if rid in assigned_owner:
            errors.append(f"result_id {rid} assigned to both {assigned_owner[rid][0]} and {pid}")
        assigned_owner[rid] = (pid, "member" if rid in members else "provisional")

    def check_ev_ownership(eid, ctx):
        if not isinstance(eid, str) or eid not in ev_map:
            errors.append(f"{pid}: {ctx} references unknown or invalid evidence_id {eid!r}")
            return None
        ev = ev_map[eid]
        if ev.get("result_id") not in both:
            errors.append(f"{pid}: {ctx} references foreign evidence {eid} (result_id={ev.get('result_id')})")
        return ev

    ev_id_list = p.get("evidence_ids") if isinstance(p.get("evidence_ids"), list) else []
    p_evs = [ev for eid in ev_id_list if (ev := check_ev_ownership(eid, "problem")) is not None]
    cat = p.get("category")
    if cat == "unknown":
        if p.get("cause") is not None:
            errors.append(f"[11.2] {pid}: category=unknown requires cause=null")
        if not p.get("missing_evidence"):
            errors.append(f"[11.2] {pid}: category=unknown requires non-empty missing_evidence")
    else:
        if not p.get("cause"):
            errors.append(f"{pid}: category={cat} requires non-empty cause")
        if not p_evs:
            errors.append(f"{pid}: category={cat} requires >=1 evidence")
        if cat in ("application", "data"):
            non_shot = [e for e in p_evs if e.get("source_type") != "screenshot_visible_text"]
            if not non_shot:
                errors.append(f"[11.1] {pid}: category={cat} cannot rely solely on screenshots")
            elif all(_is_bare_error_quote(e.get("quote", "")) for e in non_shot):
                errors.append(f"[11.1] {pid}: category={cat} cannot rely solely on bare assertion or bare HTTP status")

    loc_map = {}
    loc_list = p.get("code_locations") if isinstance(p.get("code_locations"), list) else []
    for loc in loc_list:
        if not isinstance(loc, dict):
            errors.append(f"{pid}: code_location must be object")
            continue
        code_checked = True
        extra_cl = set(loc) - {"id", "path", "line_start", "line_end", "symbol", "role", "summary", "repo_revision", "inspected", "evidence_ids"}
        if extra_cl:
            errors.append(f"{pid}: code_location has unexpected keys {sorted(extra_cl)}")
        lid = loc.get("id")
        if not isinstance(lid, str) or not lid.strip():
            errors.append(f"{pid}: code_location missing valid non-empty string id: {lid!r}")
        elif lid in loc_map:
            errors.append(f"{pid}: duplicate code_location id {lid}")
        else:
            loc_map[lid] = loc
        if loc.get("role") not in CODE_ROLE_ENUM:
            errors.append(f"{pid}: code_location {lid} invalid or missing role: {loc.get('role')!r}")
        if not isinstance(loc.get("path"), str) or not loc["path"].strip():
            errors.append(f"{pid}: code_location {lid} missing non-empty path")
            continue
        if loc.get("inspected") is not True:
            errors.append(f"{pid}: code_location {lid} must have inspected=true")
        for eid in (loc.get("evidence_ids") if isinstance(loc.get("evidence_ids"), list) else []):
            check_ev_ownership(eid, f"code_location {lid}")
        ls, le = loc.get("line_start"), loc.get("line_end")
        if type(ls) is not int or ls < 1:
            errors.append(f"{pid}: invalid line_start {ls} in {loc.get('path')}")
        elif le is not None and (type(le) is not int or le < ls):
            errors.append(f"{pid}: reversed/invalid line range {ls}..{le} in {loc.get('path')}")
        try:
            text = safe_read_file(repo_raw, loc["path"], MAX_SOURCE_BYTES, check_sensitive=True)
            nlines = len(text.splitlines())
            if type(ls) is int and (ls > nlines or (type(le) is int and le > nlines)):
                errors.append(f"{pid}: line out of range in {loc['path']} (max {nlines})")
        except Exception as exc:
            errors.append(f"{pid}: code_location error: {exc}")

    hint_list = p.get("patch_hints") if isinstance(p.get("patch_hints"), list) else []
    for hint in hint_list:
        if not isinstance(hint, dict):
            errors.append(f"{pid}: patch_hint must be object")
            continue
        extra_h = set(hint) - {"target", "intent", "location_ref", "rationale_evidence_ids", "verification_hint", "confidence"}
        if extra_h:
            errors.append(f"{pid}: patch_hint has unexpected keys {sorted(extra_h)}")
        if hint.get("target") not in PATCH_TARGET_ENUM:
            errors.append(f"{pid}: invalid patch_hint target {hint.get('target')!r}")
        if not isinstance(hint.get("intent"), str) or not hint["intent"].strip():
            errors.append(f"{pid}: patch_hint requires non-empty intent")
        if hint.get("confidence") not in CONF_ENUM:
            errors.append(f"{pid}: invalid or missing patch_hint confidence {hint.get('confidence')!r}")
        if hint.get("target") == "autotest":
            if not isinstance(hint.get("location_ref"), str) or not hint["location_ref"].strip():
                errors.append(f"{pid}: autotest patch_hint requires non-empty location_ref")
            if not isinstance(hint.get("verification_hint"), str) or not hint["verification_hint"].strip():
                errors.append(f"{pid}: autotest patch_hint requires non-empty verification_hint")
        elif "verification_hint" in hint and hint["verification_hint"] is not None and not isinstance(hint["verification_hint"], str):
            errors.append(f"{pid}: patch_hint verification_hint must be string or null")
        loc_ref = hint.get("location_ref")
        if loc_ref is not None and not isinstance(loc_ref, str):
            errors.append(f"{pid}: patch_hint location_ref must be string or null, got {type(loc_ref).__name__}")
            loc_ref = None
        if loc_ref and loc_ref not in loc_map:
            errors.append(f"{pid}: patch_hint references unknown location_ref {loc_ref}")
        rat_ids = hint.get("rationale_evidence_ids")
        if not isinstance(rat_ids, list) or not rat_ids:
            errors.append(f"{pid}: patch_hint requires non-empty rationale_evidence_ids (minItems: 1)")
            hint_evs = []
        else:
            seen_rat = set()
            hint_evs = []
            for r_idx, eid in enumerate(rat_ids):
                if not isinstance(eid, str) or not CANONICAL_EID_RE.fullmatch(eid):
                    errors.append(f"{pid}: patch_hint rationale_evidence_ids[{r_idx}] invalid canonical evidence_id: {eid!r}")
                    continue
                if eid in seen_rat:
                    errors.append(f"{pid}: duplicate entry in patch_hint rationale_evidence_ids: {eid}")
                    continue
                seen_rat.add(eid)
                ev_item = check_ev_ownership(eid, "patch_hint")
                if ev_item is not None:
                    hint_evs.append(ev_item)
        if hint.get("target") == "autotest" and isinstance(loc_ref, str) and loc_ref in loc_map:
            expected_path = norm_code_path(loc_map[loc_ref].get("path", ""))
            code_matches = [
                ev for ev in hint_evs
                if ev.get("source_type") == "autotest_code" and extract_code_ref_path(ev.get("source_ref", "")) == expected_path
            ]
            if not code_matches:
                errors.append(f"{pid}: autotest patch_hint rationale_evidence_ids must include autotest_code evidence matching location_ref path {expected_path!r}")

# 6. Поэлементная сверка results[] ↔ ownership + assignment_basis
if set(assigned_owner) != set(res_map):
    errors.append(f"assigned IDs mismatch results[]: missing={len(set(res_map)-set(assigned_owner))}, extra={len(set(assigned_owner)-set(res_map))}")
for rid, r in res_map.items():
    owner = assigned_owner.get(rid)
    if not owner:
        continue
    owner_pid, slot = owner
    if r.get("assignment") != owner_pid:
        errors.append(f"result {rid}: assignment={r.get('assignment')} != owning problem {owner_pid}")
        continue
    cat = prob_map[owner_pid].get("category")
    expected_basis = "provisional_bucket" if slot == "provisional" else ("unresolved" if cat == "unknown" else "direct_evidence")
    if r.get("assignment_basis") != expected_basis:
        errors.append(f"result {rid}: assignment_basis={r.get('assignment_basis')} != expected {expected_basis}")

# 7. Целостность related_groups[]
seen_in_rg = set()
seen_rg_ids = set()
for rg_idx, rg in enumerate(related):
    if not isinstance(rg, dict):
        errors.append(f"related_groups[{rg_idx}]: must be object")
        continue
    extra_rg = set(rg) - {"group_id", "problem_ids", "shared_cause", "rationale"}
    if extra_rg:
        errors.append(f"related_groups[{rg_idx}]: unexpected keys {sorted(extra_rg)}")
    gid = rg.get("group_id")
    if not isinstance(gid, str) or not RG_ID_RE.fullmatch(gid):
        errors.append(f"related_groups[{rg_idx}]: invalid or missing group_id (expected ^RG[0-9]{{3,}}$): {gid!r}")
        gid_lbl = f"related_groups[{rg_idx}]"
    else:
        if gid in seen_rg_ids:
            errors.append(f"duplicate related_groups group_id: {gid}")
        seen_rg_ids.add(gid)
        gid_lbl = gid
    if not isinstance(rg.get("shared_cause"), str) or not rg["shared_cause"].strip():
        errors.append(f"{gid_lbl}: missing required non-empty shared_cause")
    if not isinstance(rg.get("rationale"), str) or not rg["rationale"].strip():
        errors.append(f"{gid_lbl}: missing required non-empty rationale")
    pids = rg.get("problem_ids")
    if not isinstance(pids, list) or len(pids) < 2 or len(pids) != len(set(pids)):
        errors.append(f"{gid_lbl}: requires >=2 unique problem_ids")
        continue
    rg_cats = set()
    for pid in pids:
        if pid not in prob_map:
            errors.append(f"{gid_lbl}: unknown problem_id {pid}")
            continue
        if pid in seen_in_rg:
            errors.append(f"problem_id {pid} in multiple related_groups")
        seen_in_rg.add(pid)
        p = prob_map[pid]
        if p.get("category") == "unknown" or p.get("consistency") == "mixed_problems":
            errors.append(f"{gid_lbl}: ineligible problem {pid} ({p.get('category')}/{p.get('consistency')})")
        rg_cats.add(p.get("category"))
    if len(rg_cats) > 1:
        errors.append(f"{gid_lbl}: mixes categories {sorted(rg_cats)}")

# 8. Согласованность validation.acquisition
rank = {"unavailable": 0, "partial": 1, "complete": 2}
expected_acq = min((cov.get("inventory", "unavailable"), cov.get("details", "unavailable")), key=lambda x: rank.get(x, 0))
if val_obj.get("acquisition") != expected_acq:
    errors.append(f"[11.7] validation.acquisition={val_obj.get('acquisition')} != expected {expected_acq}")

# 9. Валидация соседнего manifest.json по manifest.schema.json (если присутствует)
manifest_status = "not_applicable"
manifest_host_profile = None
manifest_obj = None
manifest_path = run_dir_raw / "manifest.json"
if manifest_path.is_symlink() or manifest_path.exists():
    m_errs = []
    def _chk_obj(obj, req, allowed, ctx):
        if not isinstance(obj, dict):
            m_errs.append(f"manifest.{ctx}: must be object")
            return False
        extra = set(obj) - allowed
        if extra:
            m_errs.append(f"manifest.{ctx}: unexpected keys {sorted(extra)}")
        miss = req - set(obj)
        if miss:
            m_errs.append(f"manifest.{ctx}: missing required keys {sorted(miss)}")
        return True

    def _is_int(v):
        return type(v) is int

    try:
        m = json.loads(safe_read_file(run_dir_raw, "manifest.json", MAX_SHARD_BYTES))
        if isinstance(m, dict):
            manifest_obj = m
            if isinstance(m.get("host_profile"), str):
                manifest_host_profile = m["host_profile"]
        root_req = {"schema_version", "run_id", "created_at", "host_profile", "capabilities", "scope", "pagination_ledger", "warnings"}
        root_all = root_req | {"config_sources", "retired_problem_ids", "stages"}
        if _chk_obj(m, root_req, root_all, "root"):
            if m.get("schema_version") != "1.0":
                m_errs.append(f"manifest.schema_version must be '1.0', got {m.get('schema_version')!r}")
            if not isinstance(m.get("run_id"), str) or not SAFE_ID_RE.fullmatch(m["run_id"]):
                m_errs.append(f"manifest.run_id invalid: {m.get('run_id')!r}")
            elif m["run_id"] != data.get("run_id"):
                m_errs.append(f"manifest.run_id ({m['run_id']}) != triage run_id ({data.get('run_id')})")
            ca = m.get("created_at")
            if not isinstance(ca, str) or not ISO_DT_RE.fullmatch(ca):
                m_errs.append(f"manifest.created_at must be ISO 8601 date-time, got {ca!r}")
            else:
                try:
                    datetime.datetime.fromisoformat(ca.replace("Z", "+00:00"))
                except ValueError:
                    m_errs.append(f"manifest.created_at is not a valid calendar date-time: {ca!r}")
            if m.get("host_profile") not in ("minimal", "workspace", "isolated"):
                m_errs.append(f"manifest.host_profile invalid: {m.get('host_profile')!r}")
            if not isinstance(m.get("warnings"), list) or not all(isinstance(w, str) for w in m["warnings"]):
                m_errs.append("manifest.warnings must be list of strings")
            if "config_sources" in m and (not isinstance(m["config_sources"], list) or not all(isinstance(x, str) for x in m["config_sources"])):
                m_errs.append("manifest.config_sources must be list of strings")
            if "retired_problem_ids" in m:
                rids = m["retired_problem_ids"]
                if not isinstance(rids, list) or len(rids) != len(set(rids)) or not all(isinstance(x, str) and PROBLEM_ID_RE.fullmatch(x) for x in rids):
                    m_errs.append("manifest.retired_problem_ids must be list of unique PNNN IDs")
                else:
                    leaked_ret = set(rids) & set(prob_map)
                    if leaked_ret:
                        m_errs.append(f"manifest.retired_problem_ids still present in triage problems: {sorted(leaked_ret)}")
            caps = m.get("capabilities")
            cap_req = {"mcp_search", "bounded_responses", "spill_to_disk", "writable_workspace", "isolated_workers", "python_stdlib", "app_logs_skill"}
            if _chk_obj(caps, cap_req, cap_req, "capabilities"):
                for bk in ("bounded_responses", "spill_to_disk", "writable_workspace", "isolated_workers", "python_stdlib"):
                    if type(caps.get(bk)) is not bool:
                        m_errs.append(f"manifest.capabilities.{bk} must be boolean")
                ms = caps.get("mcp_search")
                ms_req = {"available", "tool_name"}
                ms_all = ms_req | {"launch_tool_name", "project_param", "project_required", "page_param", "size_param", "expand_param", "aql_param", "partial_expand_verified"}
                if _chk_obj(ms, ms_req, ms_all, "capabilities.mcp_search"):
                    if type(ms.get("available")) is not bool:
                        m_errs.append("manifest.capabilities.mcp_search.available must be boolean")
                    for sk in ("tool_name", "launch_tool_name", "project_param", "page_param", "size_param", "expand_param", "aql_param"):
                        if sk in ms and ms[sk] is not None and not isinstance(ms[sk], str):
                            m_errs.append(f"manifest.capabilities.mcp_search.{sk} must be string or null")
                    for bk in ("project_required", "partial_expand_verified"):
                        if bk in ms and ms[bk] is not None and type(ms[bk]) is not bool:
                            m_errs.append(f"manifest.capabilities.mcp_search.{bk} must be boolean or null")
                als = caps.get("app_logs_skill")
                als_req = {"configured", "skill_name"}
                als_all = als_req | {"read_only_verified"}
                if _chk_obj(als, als_req, als_all, "capabilities.app_logs_skill"):
                    if type(als.get("configured")) is not bool:
                        m_errs.append("manifest.capabilities.app_logs_skill.configured must be boolean")
                    if als.get("skill_name") is not None and not isinstance(als.get("skill_name"), str):
                        m_errs.append("manifest.capabilities.app_logs_skill.skill_name must be string or null")
                    if "read_only_verified" in als and als["read_only_verified"] is not None and type(als["read_only_verified"]) is not bool:
                        m_errs.append("manifest.capabilities.app_logs_skill.read_only_verified must be boolean or null")
            mscope = m.get("scope")
            ms_sreq = {"project_id", "launch_id", "collection_scope"}
            ms_sall = ms_sreq | {"launch_name", "launch_url", "launch_closed", "launch_created_at", "repo_revision", "repo_dirty", "launch_revision", "revision_match"}
            if _chk_obj(mscope, ms_sreq, ms_sall, "scope"):
                if mscope.get("project_id") is not None and (not isinstance(mscope["project_id"], str) or not SAFE_ID_RE.fullmatch(mscope["project_id"])):
                    m_errs.append(f"manifest.scope.project_id invalid: {mscope.get('project_id')!r}")
                if not isinstance(mscope.get("launch_id"), str) or not SAFE_ID_RE.fullmatch(mscope["launch_id"]):
                    m_errs.append(f"manifest.scope.launch_id invalid: {mscope.get('launch_id')!r}")
                if mscope.get("collection_scope") not in ("pending", "full_launch", "active_failures", "partial"):
                    m_errs.append(f"manifest.scope.collection_scope invalid: {mscope.get('collection_scope')!r}")
                if "revision_match" in mscope and mscope["revision_match"] not in REV_MATCH_ENUM:
                    m_errs.append(f"manifest.scope.revision_match invalid: {mscope.get('revision_match')!r}")
                for sk in ("launch_name", "launch_url", "launch_created_at", "repo_revision", "launch_revision"):
                    if sk in mscope and mscope[sk] is not None and not isinstance(mscope[sk], str):
                        m_errs.append(f"manifest.scope.{sk} must be string or null")
                for bk in ("launch_closed", "repo_dirty"):
                    if bk in mscope and mscope[bk] is not None and type(mscope[bk]) is not bool:
                        m_errs.append(f"manifest.scope.{bk} must be boolean or null")
                if mscope.get("launch_id") != scope.get("launch_id") or mscope.get("project_id") != scope.get("project_id"):
                    m_errs.append("manifest.scope project_id/launch_id mismatch with triage-result.json")
                if mscope.get("collection_scope") != scope.get("collection_scope"):
                    m_errs.append(f"manifest.scope.collection_scope ({mscope.get('collection_scope')}) != triage ({scope.get('collection_scope')})")
                for shared_k in ("revision_match", "repo_revision", "repo_dirty", "launch_revision"):
                    if shared_k in mscope:
                        if shared_k not in scope:
                            m_errs.append(f"manifest.scope.{shared_k} present but missing in triage.scope")
                        elif type(mscope[shared_k]) is not type(scope[shared_k]) or mscope[shared_k] != scope[shared_k]:
                            m_errs.append(f"manifest.scope.{shared_k} ({mscope[shared_k]!r}) != triage.scope.{shared_k} ({scope[shared_k]!r})")
            pl = m.get("pagination_ledger")
            pl_req = {"pages_fetched", "requested_page_size", "unique_results", "duplicate_ids_skipped", "completeness", "stopped_reason"}
            pl_all = pl_req | {"effective_page_size", "reported_total_elements", "reported_total_pages", "conflicting_duplicates"}
            if _chk_obj(pl, pl_req, pl_all, "pagination_ledger"):
                for ik, mn in (("pages_fetched", 0), ("requested_page_size", 1), ("unique_results", 0), ("duplicate_ids_skipped", 0)):
                    if not _is_int(pl.get(ik)) or pl[ik] < mn:
                        m_errs.append(f"manifest.pagination_ledger.{ik} must be int >= {mn}")
                if _is_int(pl.get("unique_results")) and pl["unique_results"] != uniq:
                    m_errs.append(f"manifest.pagination_ledger.unique_results ({pl['unique_results']}) != triage coverage.unique_results ({uniq})")
                if "conflicting_duplicates" in pl and (not _is_int(pl["conflicting_duplicates"]) or pl["conflicting_duplicates"] < 0):
                    m_errs.append("manifest.pagination_ledger.conflicting_duplicates must be int >= 0 (non-null)")
                for ik, mn in (("effective_page_size", 1), ("reported_total_elements", 0), ("reported_total_pages", 0)):
                    if ik in pl and pl[ik] is not None and (not _is_int(pl[ik]) or pl[ik] < mn):
                        m_errs.append(f"manifest.pagination_ledger.{ik} must be int >= {mn} or null")
                if pl.get("completeness") not in ("pending", "complete", "partial", "unavailable"):
                    m_errs.append(f"manifest.pagination_ledger.completeness invalid: {pl.get('completeness')!r}")
                elif pl.get("completeness") != cov.get("inventory"):
                    m_errs.append(f"manifest.pagination_ledger.completeness ({pl.get('completeness')}) != coverage.inventory ({cov.get('inventory')})")
                if pl.get("stopped_reason") not in ("pending", "last_page_reached", "empty_page", "repeated_page_no_new_ids", "page_budget_reached", "context_budget_reached", "mcp_error"):
                    m_errs.append(f"manifest.pagination_ledger.stopped_reason invalid: {pl.get('stopped_reason')!r}")
                elif pl.get("stopped_reason") == "pending":
                    m_errs.append("manifest.pagination_ledger.stopped_reason cannot remain 'pending' in finished run")
            if "stages" in m:
                st = m["stages"]
                st_enums = {
                    "fetch_inventory": ("pending", "done", "partial", "failed"),
                    "cluster_initial": ("pending", "done", "partial", "failed", "skipped"),
                    "diagnose": ("pending", "done", "partial", "failed", "skipped"),
                    "relate": ("pending", "done", "skipped", "failed"),
                    "report": ("pending", "done", "partial", "failed"),
                }
                if _chk_obj(st, set(), set(st_enums), "stages"):
                    for sk, allowed_vals in st_enums.items():
                        if sk in st and st[sk] not in allowed_vals:
                            m_errs.append(f"manifest.stages.{sk} invalid: {st[sk]!r}")
    except Exception as exc:
        m_errs.append(f"manifest.json error: {exc}")
    errors.extend(f"[11.8] {me}" for me in m_errs)
    manifest_status = "mechanically_checked" if not m_errs else "failed"
elif not standalone_mode:
    errors.append("[11.8] manifest.json: missing required sibling manifest in disk-backed run (use --standalone only for isolated fixtures)")
    manifest_status = "failed"

# 9b. Обязательная эскалация L3, needs_more_details, происхождение application_log и coverage.limitations / acquisition
disk_backed_run = (not standalone_mode) or (manifest_host_profile in ("workspace", "isolated"))

has_prot = None
expand_supported = None
expand_explicitly_unsupported = None
l3_capable = None
if isinstance(manifest_obj, dict) and isinstance(manifest_obj.get("capabilities"), dict):
    caps_m = manifest_obj["capabilities"]
    ms_m = caps_m.get("mcp_search") if isinstance(caps_m.get("mcp_search"), dict) else {}
    has_prot = any(caps_m.get(k) is True for k in ("bounded_responses", "spill_to_disk", "isolated_workers"))
    exp_p = ms_m.get("expand_param")
    expand_supported = (ms_m.get("available") is True) and isinstance(exp_p, str) and bool(exp_p.strip())
    expand_explicitly_unsupported = (ms_m.get("available") is False) or ("expand_param" in ms_m and not (isinstance(exp_p, str) and bool(exp_p.strip())))
    l3_capable = has_prot and expand_supported

def _tok_in(tok, text):
    return bool(re.search(rf"(?<![A-Za-z0-9_-])(?<![A-Za-z0-9_.]\.){re.escape(tok)}(?![A-Za-z0-9_-])(?!\.[A-Za-z0-9_.])", text))

def _has_nonempty_reason(line, tokens):
    rem = line
    for t in tokens:
        rem = re.sub(rf"(?<![A-Za-z0-9_-])(?<![A-Za-z0-9_.]\.){re.escape(t)}(?![A-Za-z0-9_-])(?!\.[A-Za-z0-9_.])", " ", rem)
    rem = BARE_REF_ID_RE.sub(" ", rem)
    rem = LIM_WRAPPER_WORD_RE.sub(" ", rem)
    alnum = [ch.lower() for ch in rem if ch.isalnum()]
    return len(alnum) >= 4 and len(set(alnum)) >= 3

def _has_log_search_signal(sig_texts, me_texts):
    for t in sig_texts:
        if isinstance(t, str) and t.strip():
            tn = re.sub(r"\s+", " ", t)
            if LOG_NOUN_RE.search(tn) and LOG_MISS_RE.search(tn):
                return True
    for m in me_texts:
        if isinstance(m, str) and m.strip():
            mn = re.sub(r"\s+", " ", m)
            if ATTACHED_LOG_ME_RE.search(mn) or (LOG_NOUN_RE.search(mn) and LOG_MISS_RE.search(mn)):
                return True
    return False

def _has_ambiguous_l0_signal(sig_texts):
    for t in sig_texts:
        if not isinstance(t, str) or not t.strip():
            continue
        if ENV_DIRECT_RE.search(t):
            continue
        if NON_GATEWAY_HTTP_RE.search(t) or TIMEOUT_FAIL_RE.search(t) or BARE_ERROR_RE.match(t.strip()):
            return True
    return False

fp_map = {}
fp_loaded = False
fp_dir = run_dir_raw / "fingerprints"
fp_file = fp_dir / "active.json"
if fp_dir.is_symlink() or fp_file.is_symlink():
    errors.append("[11.4] fingerprints/active.json is a symlink")
elif fp_file.exists():
    try:
        fps_raw = json.loads(safe_read_file(run_dir_raw, "fingerprints/active.json", MAX_FP_BYTES))
        if not isinstance(fps_raw, list):
            errors.append("[11.4] fingerprints/active.json must be a JSON list")
        else:
            fp_loaded = True
            for fp_idx, fp in enumerate(fps_raw):
                if not isinstance(fp, dict):
                    errors.append(f"[11.4] fingerprints/active.json[{fp_idx}] must be an object")
                    continue
                frid = fp.get("result_id")
                if not isinstance(frid, str) or not SAFE_ID_RE.fullmatch(frid):
                    errors.append(f"[11.4] fingerprints/active.json[{fp_idx}] invalid result_id: {frid!r}")
                    continue
                if frid in fp_map:
                    errors.append(f"[11.4] fingerprints/active.json duplicate result_id: {frid}")
                    continue
                if fp.get("acquisition_level") not in ACQ_LEVEL_ENUM:
                    errors.append(f"[11.4] fingerprints/active.json[{frid}] invalid acquisition_level: {fp.get('acquisition_level')!r}")
                if fp.get("acquisition_state") not in ACQ_STATE_ENUM:
                    errors.append(f"[11.4] fingerprints/active.json[{frid}] invalid acquisition_state: {fp.get('acquisition_state')!r}")
                fp_map[frid] = fp
    except Exception as exc:
        errors.append(f"[11.4] fingerprints/active.json error: {exc}")
elif disk_backed_run and active > 0:
    errors.append("[11.4] fingerprints/active.json: missing required fingerprints file in disk-backed run (use --standalone only for isolated fixtures)")

def _validate_diag_obj(pid_d, d_obj, p_obj):
    if d_obj.get("schema_version") != "1.0":
        errors.append(f"[11.4] diagnoses/{pid_d}.json: invalid or missing schema_version")
    if d_obj.get("problem_id") != pid_d:
        errors.append(f"[11.4] diagnoses/{pid_d}.json: problem_id mismatch ({d_obj.get('problem_id')!r})")
    d_cat = d_obj.get("category")
    if d_cat not in CAT_ENUM:
        errors.append(f"[11.4] diagnoses/{pid_d}.json: invalid or missing category {d_cat!r}")
    elif d_cat != p_obj.get("category"):
        errors.append(f"[11.4] diagnoses/{pid_d}.json: category ({d_cat}) != triage problem category ({p_obj.get('category')})")
    if d_obj.get("consistency") not in CONS_ENUM:
        errors.append(f"[11.4] diagnoses/{pid_d}.json: invalid or missing consistency")
    if d_obj.get("confidence") not in CONF_ENUM:
        errors.append(f"[11.4] diagnoses/{pid_d}.json: invalid or missing confidence")
    if d_obj.get("suggested_next_action") not in NEXT_ACTION_ENUM:
        errors.append(f"[11.4] diagnoses/{pid_d}.json: invalid or missing suggested_next_action")
    if not isinstance(d_obj.get("title"), str) or not d_obj["title"].strip():
        errors.append(f"[11.4] diagnoses/{pid_d}.json: missing non-empty title")
    if not isinstance(d_obj.get("symptom"), str) or not d_obj["symptom"].strip():
        errors.append(f"[11.4] diagnoses/{pid_d}.json: missing non-empty symptom")
    if "cause" not in d_obj:
        errors.append(f"[11.4] diagnoses/{pid_d}.json: missing required key cause")
    elif d_cat == "unknown" and d_obj["cause"] is not None:
        errors.append(f"[11.2] diagnoses/{pid_d}.json: category=unknown requires cause=null")
    elif d_cat in CAT_ENUM and d_cat != "unknown" and (not isinstance(d_obj["cause"], str) or not d_obj["cause"].strip()):
        errors.append(f"[11.4] diagnoses/{pid_d}.json: category={d_cat} requires non-empty cause")
    for dk in ("inspected_result_ids", "evidence", "code_locations", "patch_hints", "missing_evidence"):
        if not isinstance(d_obj.get(dk), list):
            errors.append(f"[11.4] diagnoses/{pid_d}.json: missing or invalid list {dk}")
    if d_cat == "unknown":
        if isinstance(d_obj.get("missing_evidence"), list) and not d_obj["missing_evidence"]:
            errors.append(f"[11.2] diagnoses/{pid_d}.json: category=unknown requires non-empty missing_evidence")
    elif d_cat in CAT_ENUM:
        if isinstance(d_obj.get("inspected_result_ids"), list) and not d_obj["inspected_result_ids"]:
            errors.append(f"[11.4] diagnoses/{pid_d}.json: category={d_cat} requires non-empty inspected_result_ids")
        if isinstance(d_obj.get("evidence"), list) and not d_obj["evidence"]:
            errors.append(f"[11.4] diagnoses/{pid_d}.json: category={d_cat} requires non-empty evidence")
    if isinstance(d_obj.get("inspected_result_ids"), list):
        m_d, pr_d, _ = prob_members_map.get(pid_d, ([], [], []))
        both_d = set(m_d) | set(pr_d)
        seen_ins = set()
        for ins_rid in d_obj["inspected_result_ids"]:
            if not isinstance(ins_rid, str) or not SAFE_ID_RE.fullmatch(ins_rid):
                errors.append(f"[11.4] diagnoses/{pid_d}.json: invalid inspected_result_id {ins_rid!r}")
            elif ins_rid in seen_ins:
                errors.append(f"[11.4] diagnoses/{pid_d}.json: duplicate inspected_result_id {ins_rid}")
            else:
                seen_ins.add(ins_rid)
                if both_d and ins_rid not in both_d:
                    errors.append(f"[11.4] diagnoses/{pid_d}.json: inspected_result_id {ins_rid} does not belong to {pid_d}")
    if d_obj.get("consistency") == "mixed_problems":
        if not isinstance(d_obj.get("consistency_notes"), str) or not d_obj["consistency_notes"].strip():
            errors.append(f"[11.4] diagnoses/{pid_d}.json: mixed_problems requires non-empty consistency_notes")
        sc_d = d_obj.get("split_candidates")
        if not isinstance(sc_d, list) or len(sc_d) < 2:
            errors.append(f"[11.4] diagnoses/{pid_d}.json: mixed_problems requires split_candidates with >=2 items")
    if "needs_more_details" in d_obj and not isinstance(d_obj["needs_more_details"], list):
        errors.append(f"[11.5] diagnoses/{pid_d}.json: needs_more_details must be a list (not null)")
    if not isinstance(d_obj.get("recommendations"), list) or not d_obj["recommendations"]:
        errors.append(f"[11.4] diagnoses/{pid_d}.json: recommendations must be non-empty list")

diag_map = {}
diag_dir = run_dir_raw / "diagnoses"
if diag_dir.is_symlink():
    errors.append("[11.4] diagnoses directory is a symlink")
else:
    for pid, p in prob_map.items():
        diag_file = diag_dir / f"{pid}.json"
        if diag_file.is_symlink():
            errors.append(f"[11.4] diagnoses/{pid}.json is a symlink")
            continue
        if diag_file.exists():
            try:
                diag_obj = json.loads(safe_read_file(run_dir_raw, f"diagnoses/{pid}.json", MAX_SHARD_BYTES))
                if not isinstance(diag_obj, dict):
                    errors.append(f"[11.4] diagnoses/{pid}.json must be a JSON object")
                else:
                    _validate_diag_obj(pid, diag_obj, p)
                    diag_map[pid] = diag_obj
            except Exception as exc:
                errors.append(f"[11.4] diagnoses/{pid}.json error: {exc}")
        elif disk_backed_run and p.get("grouping_basis") != "unresolved_remainder":
            errors.append(f"[11.4] diagnoses/{pid}.json: missing required diagnosis file in disk-backed run (use --standalone only for isolated fixtures)")

ev_root_dir = run_dir_raw / "evidence"
raw_ev_dir = ev_root_dir / "raw"
att_root_dir = ev_root_dir / "attachments"
shot_root_dir = ev_root_dir / "screenshots"
raw_dir_ok = not (ev_root_dir.is_symlink() or raw_ev_dir.is_symlink())
if raw_ev_dir.is_symlink():
    errors.append("[11.4] evidence/raw directory is a symlink")
if att_root_dir.is_symlink():
    errors.append("[11.4] evidence/attachments directory is a symlink")
if shot_root_dir.is_symlink():
    errors.append("[11.4] evidence/screenshots directory is a symlink")

def _is_non_app_log_name(anm):
    return bool(
        HTTP_ONLY_NAME_RE.match(anm)
        or RUNNER_ONLY_NAME_RE.match(anm)
        or ACTION_MARKER_RE.search(anm)
        or DB_DUMP_NAME_RE.search(anm)
        or PAYLOAD_OR_DOC_NAME_RE.search(anm)
    )

def _is_app_log_name_candidate(anm, ak):
    if _is_non_app_log_name(anm):
        return False
    return bool(APP_LOG_NAME_RE.search(anm) or ak in ("shared_log", "ambiguous_multi_op", "truncated_unclassified"))

def _is_json_log_obj(obj):
    if not isinstance(obj, dict):
        return False
    low_map = {k.lower(): v for k, v in obj.items() if isinstance(k, str)}
    if any(k in JSON_LOG_LOGGER_KEYS for k in low_map):
        return True
    if "level" in low_map:
        lv = low_map["level"]
        if isinstance(lv, str) and lv.strip().lower() in JSON_LOG_LEVEL_VALS:
            return True
        if type(lv) is int and 0 <= lv <= 60:
            return True
    if isinstance(obj.get("s"), str) and obj["s"] in ("E", "F", "W", "I", "D1", "D2") and any(k in obj for k in ("t", "c", "msg")):
        return True
    st_v = low_map.get("status", low_map.get("statuscode", low_map.get("httpstatus")))
    is_http_err_env = (
        ("path" in low_map and (st_v is not None or "error" in low_map))
        or (type(st_v) is int and 100 <= st_v <= 599 and any(k in low_map for k in ("error", "title", "detail", "instance", "errors")))
    )
    if is_http_err_env:
        return False
    if any(k in JSON_LOG_STRONG_KEYS for k in low_map):
        return True
    if any(k in JSON_LOG_TS_KEYS for k in low_map):
        for mk in JSON_LOG_MSG_KEYS:
            mv = low_map.get(mk)
            if isinstance(mv, str) and JSON_LOG_MSG_SIGNAL_RE.search(mv):
                return True
    return False

def _build_corr_res(extra_keys=()):
    keys = list(dict.fromkeys(list(CORR_BASE_KEYS) + [k for k in extra_keys if isinstance(k, str) and k.strip()]))
    ka = "|".join(re.escape(k) for k in keys)
    return (
        re.compile(rf'(?:\\"|")({ka})(?:\\"|")\s*:\s*(?:\\"|")([A-Za-z0-9_.:/-]{{1,256}})(?:\\"|")', re.I),
        re.compile(rf'(?<![A-Za-z0-9_])({ka})\s*[:=]\s*[\'"]?([A-Za-z0-9_.:/-]{{1,256}})[\'"]?', re.I),
        re.compile(rf"<(?:[A-Za-z0-9_.-]+:)?({ka})>\s*([A-Za-z0-9_.:/-]{{1,256}})\s*</", re.I),
    )

BASE_CORR_RES = _build_corr_res()

def _extract_corr_pairs(text, corr_res=BASE_CORR_RES):
    pairs = []
    for rx in corr_res:
        for m in rx.finditer(text):
            pairs.append((m.group(1).lower(), m.group(2)))
    return pairs

def _is_unique_corr_val(val):
    if len(val) >= 10 and val.isdigit():
        return True
    return len(val) >= 8 and any(c.isalpha() for c in val) and any(c.isdigit() for c in val)

def _line_matches_op_pairs(ln, op_pairs, corr_res=BASE_CORR_RES):
    if not op_pairs:
        return False
    if set(_extract_corr_pairs(ln, corr_res)) & op_pairs:
        return True
    for _, val in op_pairs:
        if _is_unique_corr_val(val) and re.search(rf"(?<![A-Za-z0-9_-]){re.escape(val)}(?![A-Za-z0-9_-])", ln):
            return True
    return False

def _classify_text_kind(txt, corr_res=BASE_CORR_RES):
    by_k = {}
    for k, v in _extract_corr_pairs(txt, corr_res):
        by_k.setdefault(k, set()).add(v)
    mx = max((len(vs) for vs in by_k.values()), default=0)
    if mx <= 1:
        return "own_attachment"
    return "ambiguous_multi_op" if mx <= 3 else "shared_log"

def _line_thread_tokens(ln):
    out_t = set()
    for m in THREAD_TOK_RE.finditer(ln):
        tok = m.group(1) or m.group(2)
        if tok:
            out_t.add(tok.lower())
    return out_t

def _has_foreign_corr(text, op_pairs, op_keys, corr_res):
    if not op_pairs:
        return False
    pairs = _extract_corr_pairs(text, corr_res)
    return any(k in op_keys and (k, v) not in op_pairs for k, v in pairs)

def _check_json_array_event(text, quote, op_pairs, op_keys, corr_res):
    st = text.strip()
    if not (st.startswith("[") and st.endswith("]") and len(st) <= 1048576):
        return None
    try:
        arr = json.loads(st)
    except Exception:
        return None
    if not isinstance(arr, list):
        return None
    for elem in arr:
        raw_e = elem if isinstance(elem, str) else json.dumps(elem, ensure_ascii=False)
        compact_e = elem if isinstance(elem, str) else json.dumps(elem, ensure_ascii=False, separators=(",", ":"))
        if quote_in_source(quote, raw_e) or quote_in_source(quote, compact_e):
            if _has_foreign_corr(raw_e, op_pairs, op_keys, corr_res):
                continue
            if op_pairs and _line_matches_op_pairs(raw_e, op_pairs, corr_res):
                return True
    return False

def _single_line_matches_op(lines, idx, op_pairs, op_keys, matched_lns, corr_res):
    ln = lines[idx]
    if _has_foreign_corr(ln, op_pairs, op_keys, corr_res):
        return False
    if op_pairs and _line_matches_op_pairs(ln, op_pairs, corr_res):
        return True
    if (idx + 1) in matched_lns:
        return True
    if not op_pairs:
        return False
    thrs = _line_thread_tokens(ln)
    if thrs and APP_LOG_DIAG_RE.search(ln):
        seen_thr = 0
        for bi in range(idx - 1, max(-1, idx - 6), -1):
            bln = lines[bi]
            b_thrs = _line_thread_tokens(bln)
            if not (thrs & b_thrs):
                continue
            seen_thr += 1
            if _has_foreign_corr(bln, op_pairs, op_keys, corr_res):
                break
            if _line_matches_op_pairs(bln, op_pairs, corr_res):
                return True
            if seen_thr >= 2:
                break
    body_ln = CRI_LINE_PREFIX_RE.sub("", ln)
    if STACK_CONT_RE.match(body_ln):
        for bi in range(idx - 1, max(-1, idx - 16), -1):
            bln = lines[bi]
            b_thrs = _line_thread_tokens(bln)
            if thrs:
                if b_thrs and not (thrs & b_thrs):
                    continue
                if not b_thrs and LOG_EVENT_START_RE.match(CRI_LINE_PREFIX_RE.sub("", bln)):
                    break
            elif b_thrs and not _line_matches_op_pairs(bln, op_pairs, corr_res) and _has_foreign_corr(bln, op_pairs, op_keys, corr_res):
                break
            if _has_foreign_corr(bln, op_pairs, op_keys, corr_res):
                break
            if _line_matches_op_pairs(bln, op_pairs, corr_res):
                return True
            b_body = CRI_LINE_PREFIX_RE.sub("", bln)
            if not STACK_CONT_RE.match(b_body) and LOG_EVENT_START_RE.match(b_body):
                break
    return False

def _lines_match_operation(rec, cited_indices, quote, op_pairs, corr_res):
    if rec["kind"] not in ("shared_log", "ambiguous_multi_op", "truncated_unclassified"):
        return True
    if rec["op_unmatched"]:
        return False
    op_keys = {k for k, _ in op_pairs}
    if _has_foreign_corr(quote, op_pairs, op_keys, corr_res):
        return False
    whole_arr_res = _check_json_array_event(rec["text"], quote, op_pairs, op_keys, corr_res)
    if whole_arr_res is not None:
        return whole_arr_res
    lines = rec["lines"]
    matched_lns = rec["matched_lines"]
    if not cited_indices:
        return False
    for idx in cited_indices:
        ln_arr = _check_json_array_event(lines[idx], quote, op_pairs, op_keys, corr_res)
        if ln_arr is not None:
            if not ln_arr:
                return False
            continue
        if not _single_line_matches_op(lines, idx, op_pairs, op_keys, matched_lns, corr_res):
            return False
    return True

def _looks_like_app_log_content(txt):
    s = txt.strip()
    if sum(ch.isalnum() for ch in s) < 8:
        return False
    if s.startswith("<") and s.endswith(">"):
        return False
    if SQL_DUMP_LINE_RE.search(s) and (PSQL_FOOTER_RE.search(s) or not SQL_LOG_OVERRIDE_RE.search(s)):
        return False
    if len(s) <= 524288 and ((s.startswith("{") and s.endswith("}")) or (s.startswith("[") and s.endswith("]"))):
        try:
            parsed = json.loads(s)
            if isinstance(parsed, dict):
                return _is_json_log_obj(parsed)
            if isinstance(parsed, list):
                if not parsed:
                    return False
                if any(isinstance(x, dict) for x in parsed[:50]):
                    return any(_is_json_log_obj(x) for x in parsed[:50])
        except Exception:
            pass
    return bool(APP_LOG_LINE_RE.search(s))

att_bytes_used = 0
def _load_registered_l3(rid, fp_item=None):
    global att_bytes_used
    meta = {"canonical_snap": False, "snaps": [], "all_text_records": [], "app_log_records": [], "valid_app_log_targets": [], "unbacked_app_cands": [], "op_pairs": set(), "corr_res": BASE_CORR_RES}
    if not (raw_dir_ok and raw_ev_dir.is_dir()):
        return meta
    canon_name = f"{rid}-L3.json"
    canon_file = raw_ev_dir / canon_name
    if canon_file.is_symlink():
        errors.append(f"[11.4] evidence/raw/{canon_name} is a symlink")
        return meta
    if not canon_file.exists():
        for v in range(2, 10):
            vf = raw_ev_dir / f"{rid}-L3-v{v}.json"
            if vf.is_symlink() or vf.exists():
                errors.append(f"[11.4] evidence/raw/{rid}-L3-v{v}.json present without required canonical evidence/raw/{canon_name}")
                break
        return meta
    cand_names = [canon_name] + [f"{rid}-L3-v{v}.json" for v in range(2, 10)]
    registered_by_path = {}
    extract_by_aid = {}
    catalog_by_aid = {}
    catalog_by_name = {}
    pass2_saved_aids = set()
    pass2_saved_names = set()
    unbacked_app_raw = []
    op_pairs = set()
    if isinstance(fp_item, dict) and isinstance(fp_item.get("correlation_ids"), list):
        for cp in fp_item["correlation_ids"]:
            if isinstance(cp, dict) and isinstance(cp.get("key"), str) and cp.get("value") is not None:
                kv, vv = cp["key"].strip().lower(), str(cp["value"]).strip()
                if kv and vv:
                    op_pairs.add((kv, vv))
    for cn in cand_names:
        cf = raw_ev_dir / cn
        if cf.is_symlink():
            errors.append(f"[11.4] evidence/raw/{cn} is a symlink")
            continue
        if not cf.exists():
            continue
        try:
            sn = json.loads(safe_read_file(run_dir_raw, f"evidence/raw/{cn}", MAX_SHARD_BYTES))
        except Exception as exc:
            errors.append(f"[11.4] evidence/raw/{cn} error: {exc}")
            continue
        if not isinstance(sn, dict) or str(sn.get("result_id")) != rid:
            errors.append(f"[11.4] evidence/raw/{cn}: invalid L3 snapshot or result_id mismatch")
            continue
        if sn.get("acquisition_level") != "L3":
            errors.append(f"[11.4] evidence/raw/{cn}: acquisition_level must be 'L3', got {sn.get('acquisition_level')!r}")
            continue
        if not isinstance(sn.get("all_attachments"), list):
            errors.append(f"[11.4] evidence/raw/{cn}: missing required all_attachments list")
            continue
        if "has_text_attachments" in sn and type(sn["has_text_attachments"]) is not bool:
            errors.append(f"[11.4] evidence/raw/{cn}: has_text_attachments must be boolean")
        if "empty_l3_details" in sn and type(sn["empty_l3_details"]) is not bool:
            errors.append(f"[11.4] evidence/raw/{cn}: empty_l3_details must be boolean")
        if "requested_level" in sn and sn["requested_level"] is not None and sn["requested_level"] not in ("L1", "L2", "L3"):
            errors.append(f"[11.4] evidence/raw/{cn}: invalid requested_level {sn['requested_level']!r}")
        if cn == canon_name:
            meta["canonical_snap"] = True
        meta["snaps"].append(sn)
        for pk in ("own_correlation_pairs", "operation_correlation_pairs"):
            for cp in (sn.get(pk) if isinstance(sn.get(pk), list) else []):
                if isinstance(cp, dict) and isinstance(cp.get("key"), str) and cp.get("value") is not None:
                    kv, vv = cp["key"].strip().lower(), str(cp["value"]).strip()
                    if kv and vv:
                        op_pairs.add((kv, vv))
        for ex_it in (sn.get("log_extracts") if isinstance(sn.get("log_extracts"), list) else []):
            if isinstance(ex_it, dict) and ex_it.get("attachment_id") is not None:
                extract_by_aid[str(ex_it["attachment_id"])] = ex_it
        for a in sn["all_attachments"]:
            if not isinstance(a, dict):
                errors.append(f"[11.4] evidence/raw/{cn}: all_attachments entry must be object")
                continue
            ak = a.get("kind")
            anm = str(a.get("name") or "").strip()
            aaid = str(a.get("attachment_id") or "").strip()
            sv_to = a.get("saved_to")
            if ak not in (TEXT_ATT_KINDS | NON_TEXT_ATT_KINDS):
                errors.append(f"[11.4] evidence/raw/{cn}: unknown attachment kind {ak!r} for {anm or aaid}")
                continue
            if ak == "image":
                if isinstance(sv_to, str) and sv_to.strip():
                    if not sv_to.startswith(f"evidence/screenshots/{rid}/"):
                        errors.append(f"[11.4] evidence/raw/{cn}: image saved_to must be under evidence/screenshots/{rid}/, got {sv_to!r}")
                    else:
                        try:
                            safe_check_file(run_dir_raw, sv_to, MAX_SHOT_BYTES, check_sensitive=True)
                        except Exception as exc:
                            errors.append(f"[11.4] evidence/raw/{cn}: invalid screenshot saved_to {sv_to!r}: {exc}")
                continue
            if ak in NON_TEXT_ATT_KINDS:
                if isinstance(sv_to, str) and sv_to.strip():
                    errors.append(f"[11.4] evidence/raw/{cn}: non-text attachment ({ak}) must not have saved_to {sv_to!r}")
                continue
            is_app_cand = _is_app_log_name_candidate(anm, ak)
            cat_meta = {
                "aid": aaid,
                "name": anm,
                "kind": ak,
                "is_app_cand": is_app_cand,
                "cat_op_matched": a.get("operation_matched") if "operation_matched" in a else None,
                "cat_has_diag": a.get("has_diag") if isinstance(a.get("has_diag"), bool) else None,
            }
            if aaid:
                catalog_by_aid[aaid] = cat_meta
            if anm:
                catalog_by_name.setdefault(anm.lower(), []).append(cat_meta)
            if isinstance(sv_to, str) and sv_to.strip():
                if not sv_to.startswith(f"evidence/attachments/{rid}/"):
                    errors.append(f"[11.4] evidence/raw/{cn}: text saved_to must be under evidence/attachments/{rid}/, got {sv_to!r}")
                else:
                    registered_by_path[sv_to] = dict(cat_meta, saved_to=sv_to)
                    if cn != canon_name:
                        if aaid:
                            pass2_saved_aids.add(aaid)
                        if anm:
                            pass2_saved_names.add(anm.lower())
            elif is_app_cand:
                ex_m = extract_by_aid.get(aaid)
                is_unm = (cat_meta["cat_op_matched"] is False) or (isinstance(ex_m, dict) and ex_m.get("operation_matched") is False)
                if not is_unm:
                    unbacked_app_raw.append({"aid": aaid, "name": anm, "ex": ex_m, "cat_has_diag": cat_meta["cat_has_diag"]})

    # Also load registered attachments from second-pass manifests evidence/raw/<rid>-saved-pass-<N>.json
    for pass_n in range(1, 100):
        pm_name = f"{rid}-saved-pass-{pass_n}.json"
        pm_file = raw_ev_dir / pm_name
        if pm_file.is_symlink():
            errors.append(f"[11.4] evidence/raw/{pm_name} is a symlink")
            continue
        if not pm_file.exists():
            continue
        try:
            pm = json.loads(safe_read_file(run_dir_raw, f"evidence/raw/{pm_name}", MAX_SHARD_BYTES))
            if not isinstance(pm, dict) or str(pm.get("result_id")) != rid:
                errors.append(f"[11.4] evidence/raw/{pm_name}: invalid saved-pass manifest or result_id mismatch")
                continue
            for lst_k, p_key in (("saved", "saved_to"), ("skipped_existing", "existing_path")):
                for entry_p in (pm.get(lst_k) if isinstance(pm.get(lst_k), list) else []):
                    if not isinstance(entry_p, dict):
                        continue
                    if lst_k == "skipped_existing" and entry_p.get("same_content") is not True:
                        continue
                    sv_p = entry_p.get(p_key)
                    if not isinstance(sv_p, str) or not sv_p.strip():
                        continue
                    if not sv_p.startswith(f"evidence/attachments/{rid}/"):
                        errors.append(f"[11.4] evidence/raw/{pm_name}: unsafe attachment path {sv_p!r}")
                        continue
                    enm = str(entry_p.get("name") or "").strip()
                    eaid = str(entry_p.get("attachment_id") or "").strip()
                    prev_rec = registered_by_path.get(sv_p)
                    cat_m = catalog_by_aid.get(eaid) if eaid else None
                    if cat_m is None and (not eaid) and enm and len(catalog_by_name.get(enm.lower(), [])) == 1:
                        cand_cm = catalog_by_name[enm.lower()][0]
                        if not cand_cm.get("aid"):
                            cat_m = cand_cm
                    rec_name = enm or (prev_rec["name"] if prev_rec else (cat_m["name"] if cat_m else pathlib.Path(sv_p).name))
                    rec_kind = prev_rec["kind"] if prev_rec else (cat_m["kind"] if cat_m else None)
                    rec_aid = eaid or (prev_rec["aid"] if prev_rec else (cat_m["aid"] if cat_m else ""))
                    is_ac = prev_rec["is_app_cand"] if prev_rec else (cat_m["is_app_cand"] if cat_m else None)
                    registered_by_path[sv_p] = {
                        "aid": rec_aid,
                        "name": rec_name,
                        "kind": rec_kind,
                        "saved_to": sv_p,
                        "is_app_cand": is_ac,
                        "cat_op_matched": prev_rec["cat_op_matched"] if prev_rec else (cat_m["cat_op_matched"] if cat_m else None),
                        "cat_has_diag": prev_rec["cat_has_diag"] if prev_rec else (cat_m["cat_has_diag"] if cat_m else None),
                    }
                    if rec_aid:
                        pass2_saved_aids.add(rec_aid)
                    if rec_name:
                        pass2_saved_names.add(rec_name.lower())
        except Exception as exc:
            errors.append(f"[11.4] evidence/raw/{pm_name} error: {exc}")

    corr_res = _build_corr_res([k for k, _ in op_pairs]) if op_pairs else BASE_CORR_RES
    meta["op_pairs"] = op_pairs
    meta["corr_res"] = corr_res

    # Validate & read registered text paths with sensitive-path check and aggregate memory cap (not cached globally)
    for sv_p, rec in registered_by_path.items():
        try:
            _, f_sz = safe_check_file(run_dir_raw, sv_p, MAX_SHARD_BYTES, check_sensitive=True)
            if att_bytes_used + f_sz > MAX_AGGREGATE_ATT_BYTES:
                errors.append(f"[11.4] aggregate attachment validation byte cap ({MAX_AGGREGATE_ATT_BYTES}B) exceeded at {sv_p}")
                continue
            txt = safe_read_file(run_dir_raw, sv_p, MAX_SHARD_BYTES, check_sensitive=True)
            att_bytes_used += f_sz
        except Exception as exc:
            errors.append(f"[11.4] registered attachment error ({sv_p}): {exc}")
            continue
        rec_kind = rec["kind"] or _classify_text_kind(txt, corr_res)
        rec_is_ac = rec["is_app_cand"] if rec["is_app_cand"] is not None else _is_app_log_name_candidate(rec["name"], rec_kind)
        ex_m = extract_by_aid.get(rec["aid"])
        rec_lines = txt.splitlines()
        matched_lns = set()
        if isinstance(ex_m, dict) and isinstance(ex_m.get("lines"), list):
            for l_it in ex_m["lines"]:
                if isinstance(l_it, list) and l_it and type(l_it[0]) is int:
                    matched_lns.add(l_it[0])
        is_multi_op = rec_kind in ("shared_log", "ambiguous_multi_op", "truncated_unclassified")
        ex_op_m = ex_m.get("operation_matched") if isinstance(ex_m, dict) else None
        cat_op_m = rec.get("cat_op_matched")
        op_m_known = ex_op_m if ex_op_m is not None else cat_op_m
        if is_multi_op:
            if op_m_known is False:
                op_unmatched = True
            elif op_m_known is True:
                op_unmatched = False
            elif op_pairs:
                op_unmatched = not any(_line_matches_op_pairs(ln, op_pairs, corr_res) for ln in rec_lines)
            else:
                op_unmatched = True
        else:
            op_unmatched = False
        if op_unmatched:
            has_diag = False
        elif is_multi_op:
            ex_has_diag = (
                isinstance(ex_m, dict)
                and (ex_m.get("fallback_excerpt") is False)
                and any(isinstance(li, list) and len(li) >= 2 and bool(APP_LOG_DIAG_RE.search(str(li[1]))) for li in (ex_m.get("lines") or []))
            )
            if rec.get("cat_has_diag") is not None:
                has_diag = rec["cat_has_diag"] or ex_has_diag
            elif isinstance(ex_m, dict):
                has_diag = ex_has_diag
            elif op_pairs:
                has_diag = any(_line_matches_op_pairs(ln, op_pairs, corr_res) and bool(APP_LOG_DIAG_RE.search(ln)) for ln in rec_lines)
            else:
                has_diag = False
        elif isinstance(ex_m, dict):
            has_diag = (ex_m.get("fallback_excerpt") is False and bool(ex_m.get("lines"))) or bool(APP_LOG_DIAG_RE.search(txt))
        elif rec.get("cat_has_diag") is not None:
            has_diag = rec["cat_has_diag"] or bool(APP_LOG_DIAG_RE.search(txt))
        else:
            has_diag = bool(APP_LOG_DIAG_RE.search(txt))
        is_non_app = _is_non_app_log_name(rec["name"])
        looks_log = _looks_like_app_log_content(txt)
        is_valid_target = (not is_non_app) and looks_log
        is_app_log = is_valid_target and rec_is_ac
        rec_full = dict(rec)
        rec_full["kind"] = rec_kind
        rec_full["is_app_cand"] = rec_is_ac
        rec_full["text"] = txt
        rec_full["lines"] = rec_lines
        rec_full["total_lines"] = max(1, len(rec_lines))
        rec_full["matched_lines"] = matched_lns
        rec_full["is_non_app_log"] = is_non_app
        rec_full["looks_like_log"] = looks_log
        rec_full["is_valid_app_log_target"] = is_valid_target
        rec_full["is_app_log"] = is_app_log
        rec_full["has_diag"] = has_diag
        rec_full["op_unmatched"] = op_unmatched
        meta["all_text_records"].append(rec_full)
        if is_valid_target:
            meta["valid_app_log_targets"].append(rec_full)
        if is_app_log:
            meta["app_log_records"].append(rec_full)
    for uc in unbacked_app_raw:
        if uc["aid"]:
            if uc["aid"] in pass2_saved_aids:
                continue
        elif uc["name"] and uc["name"].lower() in pass2_saved_names:
            continue
        meta["unbacked_app_cands"].append(uc)
    return meta

def _parse_line_range(spec):
    m = LINE_RANGE_SPEC_RE.fullmatch(spec.strip())
    if not m:
        return None
    s_ln = int(m.group(1))
    e_ln = int(m.group(2)) if m.group(2) is not None else s_ln
    return (s_ln, e_ln)

def _extract_att_ref(sref):
    s = str(sref or "").strip()
    m_p = re.match(r"^(evidence/attachments/[A-Za-z0-9_.-]+/[^\s·:(]+)(.*)$", s)
    if m_p:
        path_v = m_p.group(1).lower()
        tail = m_p.group(2).strip()
        if not tail:
            return ("path", path_v, None)
        if tail.startswith("·"):
            lr = _parse_line_range(tail[1:].strip())
            return ("path", path_v, lr) if lr is not None else ("malformed", "", None)
        if tail.startswith("(") and tail.endswith(")"):
            lr = _parse_line_range(tail[1:-1].strip())
            return ("path", path_v, lr) if lr is not None else ("malformed", "", None)
        m_c = re.fullmatch(r":(\d{1,9})(?:[-–](\d{1,9}))?", tail)
        if m_c:
            s_ln = int(m_c.group(1))
            e_ln = int(m_c.group(2)) if m_c.group(2) is not None else s_ln
            return ("path", path_v, (s_ln, e_ln))
        return ("malformed", "", None)
    m_a = re.match(r"(?i)^(?:attachment|вложение)\s+(.+)$", s)
    if not m_a:
        return ("none", "", None)
    body = m_a.group(1).strip()
    lr = None
    if "·" in body:
        left, right = body.rsplit("·", 1)
        lr = _parse_line_range(right.strip())
        if lr is None:
            return ("malformed", "", None)
        body = left.strip()
    else:
        m_par = re.search(r"\s+\(([^()]+)\)\s*$", body)
        if m_par:
            lr_p = _parse_line_range(m_par.group(1).strip())
            if lr_p is not None:
                lr = lr_p
                body = body[: m_par.start()].strip()
        if lr is None:
            m_col = re.search(r":(\d{1,9})(?:[-–](\d{1,9}))?$", body)
            if m_col:
                s_ln = int(m_col.group(1))
                e_ln = int(m_col.group(2)) if m_col.group(2) is not None else s_ln
                lr = (s_ln, e_ln)
                body = body[: m_col.start()].strip()
    body = body.strip().strip("\"'`")
    return ("name", body.lower(), lr) if body else ("malformed", "", None)

def _ref_matches_record(ref_kind, ref_val, rec):
    if not ref_val or ref_kind not in ("path", "name"):
        return False
    rel_l = rec["saved_to"].lower()
    base_l = pathlib.Path(rec["saved_to"]).name.lower()
    nm_l = rec["name"].lower()
    if ref_kind == "path":
        return ref_val == rel_l
    return ref_val in {x for x in (rel_l, base_l, nm_l) if x}

def _line_range_ok(lr, rec):
    if lr is None:
        return True
    s_ln, e_ln = lr
    return 1 <= s_ln <= e_ln <= rec["total_lines"]

def _cited_line_indices(quote, rec, lr):
    lines = rec["lines"]
    if not lines:
        return []
    if lr is not None:
        s_i = max(0, lr[0] - 1)
        e_i = min(len(lines), lr[1])
        if not quote_in_source(quote, "\n".join(lines[s_i:e_i])):
            return []
        search_range = range(s_i, e_i)
    else:
        if not quote_in_source(quote, rec["text"]):
            return []
        search_range = range(len(lines))
    norm_s = lambda x: re.sub(r"\s+", " ", x).strip()
    parts = [p.strip() for p in re.split(r"…|\.\.\.", norm_s(quote)) if p.strip()]
    if not parts:
        return []
    sr_list = list(search_range)
    norm_lines = [norm_s(lines[i]) for i in sr_list]
    spans = []
    chunks = []
    cur_pos = 0
    for idx_in_sr, nl in zip(sr_list, norm_lines):
        if not nl:
            continue
        if chunks:
            chunks.append(" ")
            cur_pos += 1
        st_c = cur_pos
        chunks.append(nl)
        cur_pos += len(nl)
        spans.append((st_c, cur_pos, idx_in_sr))
    full_norm = "".join(chunks)
    pos = 0
    found_idxs = []
    for part in parts:
        hit_c = full_norm.find(part, pos)
        if hit_c == -1:
            return []
        end_c = hit_c + len(part)
        for st_c, en_c, line_idx in spans:
            if en_c > hit_c and st_c < end_c:
                if line_idx not in found_idxs:
                    found_idxs.append(line_idx)
        pos = end_c
    return found_idxs

def _ev_bound_to_record(ev, rec, op_pairs=frozenset(), corr_res=BASE_CORR_RES):
    ref_kind, ref_val, lr = _extract_att_ref(ev.get("source_ref"))
    if not _ref_matches_record(ref_kind, ref_val, rec) or not _line_range_ok(lr, rec):
        return False
    q = ev.get("quote", "")
    c_idxs = _cited_line_indices(q, rec, lr)
    if not c_idxs:
        return False
    return _lines_match_operation(rec, c_idxs, q, op_pairs, corr_res)

def _sref_hints_attachment(sref, rec):
    st = str(sref or "").strip()
    sl = st.lower()
    if MALFORMED_ATT_REF_RE.search(st) or re.match(r"(?i)^(?:attachment|вложени|att-\d+)", sl):
        return True
    nm_l = rec["name"].lower()
    base_l = pathlib.Path(rec["saved_to"]).name.lower()
    if any(x and sl.startswith(x) for x in (nm_l, base_l)):
        return True
    if EXT_LOG_PREFIX_RE.search(st):
        return False
    if any(x and x in sl for x in (nm_l, base_l)):
        return True
    return False

def _diagnose_att_source_ref(pid_d, rid_d, ev, all_recs, op_pairs, corr_res):
    eid_d = ev.get("evidence_id", "?")
    sref = str(ev.get("source_ref") or "").strip()
    q = ev.get("quote", "")
    ref_kind, ref_val, lr = _extract_att_ref(sref)
    if ref_kind == "malformed":
        return f"[11.6] {pid_d}/{rid_d} ({eid_d}): malformed attachment source_ref {sref!r}; expected 'attachment <exact_name> [· строки N–M]' or 'evidence/attachments/{rid_d}/<file> [· строки N–M]'"
    quote_hits = [r for r in all_recs if quote_in_source(q, r["text"])]
    if ref_kind == "none":
        if MALFORMED_ATT_REF_RE.search(sref):
            return f"[11.6] {pid_d}/{rid_d} ({eid_d}): malformed attachment source_ref {sref!r}; expected 'attachment <exact_name> [· строки N–M]' or 'evidence/attachments/{rid_d}/<file> [· строки N–M]'"
        hinted = [r for r in all_recs if _sref_hints_attachment(sref, r)]
        if hinted:
            hit = next((r for r in hinted if r in quote_hits), hinted[0])
            return f"[11.6] {pid_d}/{rid_d} ({eid_d}): invalid attachment source_ref format {sref!r} — references registered attachment {hit['name']!r} ({hit['saved_to']}); use canonical 'attachment {hit['name']} · строки ...' or '{hit['saved_to']}'"
        return None
    name_hits = [r for r in all_recs if _ref_matches_record(ref_kind, ref_val, r)]
    if not name_hits:
        reg_list = ", ".join(r["name"] for r in all_recs[:5]) or "none"
        return f"[11.6] {pid_d}/{rid_d} ({eid_d}): attachment source_ref {sref!r} references unregistered attachment {ref_val!r} for {rid_d} (registered: {reg_list})"
    matched_with_quote = [r for r in name_hits if quote_in_source(q, r["text"])]
    if not matched_with_quote:
        if quote_hits:
            return f"[11.6] {pid_d}/{rid_d} ({eid_d}): source_ref {sref!r} points to {name_hits[0]['name']!r}, but quote was found only in {quote_hits[0]['name']!r} (cross-file mismatch)"
        return f"[11.6] {pid_d}/{rid_d} ({eid_d}): quote not found verbatim in referenced attachment {name_hits[0]['name']!r} ({name_hits[0]['saved_to']})"
    in_bounds = [r for r in matched_with_quote if _line_range_ok(lr, r)]
    if not in_bounds:
        r0 = matched_with_quote[0]
        return f"[11.6] {pid_d}/{rid_d} ({eid_d}): source_ref {sref!r} has invalid line range {lr[0]}-{lr[1]} for {r0['name']!r} (valid 1..{r0['total_lines']})"
    in_slice = [(r, _cited_line_indices(q, r, lr)) for r in in_bounds]
    in_slice = [(r, idxs) for r, idxs in in_slice if idxs]
    if not in_slice:
        r0 = in_bounds[0]
        if lr is not None:
            return f"[11.6] {pid_d}/{rid_d} ({eid_d}): quote not found within cited lines {lr[0]}-{lr[1]} of {r0['name']!r}"
        return f"[11.6] {pid_d}/{rid_d} ({eid_d}): quote not found verbatim in referenced attachment {r0['name']!r} ({r0['saved_to']})"
    valid_op = [r for r, idxs in in_slice if r["is_valid_app_log_target"] and (not r["op_unmatched"]) and _lines_match_operation(r, idxs, q, op_pairs, corr_res)]
    if valid_op:
        return None
    unmatched_bound = [r for r, _ in in_slice if r["op_unmatched"]]
    if unmatched_bound:
        return f"[11.6] {pid_d}/{rid_d} ({eid_d}): source_type='application_log' references shared attachment {unmatched_bound[0]['name']!r} with operation_matched=false (do not quote foreign operations)"
    foreign_op = [r for r, idxs in in_slice if r["is_valid_app_log_target"] and not _lines_match_operation(r, idxs, q, op_pairs, corr_res)]
    if foreign_op:
        return f"[11.6] {pid_d}/{rid_d} ({eid_d}): source_type='application_log' cites foreign or uncorrelated operation in multi-operation attachment {foreign_op[0]['name']!r}"
    non_app = in_slice[0][0]
    return f"[11.6] {pid_d}/{rid_d} ({eid_d}): source_type='application_log' references non-application-log attachment {non_app['name']!r}; use testops_log/http_exchange or omit application_log when no failing-service log is attached"

required_limitations = []
required_warnings = []
for pid, p in prob_map.items():
    m_list_p, pr_list_p, rep_list_p = prob_members_map.get(pid, ([], [], []))
    both_p = set(m_list_p) | set(pr_list_p)
    check_ids = rep_list_p if rep_list_p else (m_list_p if m_list_p else pr_list_p)
    cat_p = p.get("category")
    gb_p = p.get("grouping_basis")
    diag_obj = diag_map.get(pid)
    p_ev_ids_seen = []
    for eid in (p.get("evidence_ids") if isinstance(p.get("evidence_ids"), list) else []):
        if isinstance(eid, str) and eid in ev_map and eid not in p_ev_ids_seen:
            p_ev_ids_seen.append(eid)
    all_p_ev_ids = list(p_ev_ids_seen)
    for cl_p in (p.get("code_locations") if isinstance(p.get("code_locations"), list) else []):
        if isinstance(cl_p, dict) and isinstance(cl_p.get("evidence_ids"), list):
            for eid in cl_p["evidence_ids"]:
                if isinstance(eid, str) and eid in ev_map and eid not in all_p_ev_ids:
                    all_p_ev_ids.append(eid)
    for ph_p in (p.get("patch_hints") if isinstance(p.get("patch_hints"), list) else []):
        if isinstance(ph_p, dict) and isinstance(ph_p.get("rationale_evidence_ids"), list):
            for eid in ph_p["rationale_evidence_ids"]:
                if isinstance(eid, str) and eid in ev_map and eid not in all_p_ev_ids:
                    all_p_ev_ids.append(eid)
    p_evs = [ev_map[eid] for eid in p_ev_ids_seen]
    all_p_evs = [ev_map[eid] for eid in all_p_ev_ids]
    if gb_p == "unresolved_remainder":
        ur_errs = []
        if cat_p != "unknown":
            ur_errs.append(f"[11.2] {pid}: unresolved_remainder requires category='unknown', got {cat_p!r}")
        if p.get("consistency") != "insufficient_evidence":
            ur_errs.append(f"[11.2] {pid}: unresolved_remainder requires consistency='insufficient_evidence'")
        if p.get("cause") is not None:
            ur_errs.append(f"[11.2] {pid}: unresolved_remainder requires cause=null")
        if p.get("confidence") != "low":
            ur_errs.append(f"[11.2] {pid}: unresolved_remainder requires confidence='low'")
        if p.get("evidence_ids") or all_p_ev_ids:
            ur_errs.append(f"[11.2] {pid}: unresolved_remainder requires empty evidence_ids (including code_locations/patch_hints)")
        if p.get("code_locations"):
            ur_errs.append(f"[11.2] {pid}: unresolved_remainder requires empty code_locations")
        if p.get("patch_hints"):
            ur_errs.append(f"[11.2] {pid}: unresolved_remainder requires empty patch_hints")
        if not p.get("missing_evidence"):
            ur_errs.append(f"[11.2] {pid}: unresolved_remainder requires non-empty missing_evidence")
        if p.get("app_logs_status") != "not_needed":
            ur_errs.append(f"[11.2] {pid}: unresolved_remainder requires app_logs_status='not_needed', got {p.get('app_logs_status')!r}")
        if diag_obj is not None:
            ur_errs.append(f"[11.2] {pid}: unresolved_remainder cannot coexist with diagnoses/{pid}.json")
        errors.extend(ur_errs)
        required_limitations.append((pid, None, "unresolved_remainder"))
        if not ur_errs:
            continue

    diag_req_l3_rids = set()
    if isinstance(diag_obj, dict) and diag_obj.get("needs_more_details") is not None:
        nmd = diag_obj["needs_more_details"]
        if not isinstance(nmd, list):
            errors.append(f"[11.5] diagnoses/{pid}.json: needs_more_details must be a list")
        else:
            for n_idx, req in enumerate(nmd):
                if not isinstance(req, dict):
                    errors.append(f"[11.5] diagnoses/{pid}.json: needs_more_details[{n_idx}] must be an object")
                    continue
                extra_n = set(req) - {"result_id", "requested_level", "reason"}
                if extra_n:
                    errors.append(f"[11.5] diagnoses/{pid}.json: needs_more_details[{n_idx}] has unexpected keys {sorted(extra_n)}")
                req_rid = req.get("result_id")
                req_lvl = req.get("requested_level")
                req_rsn = req.get("reason")
                if not isinstance(req_rid, str) or not SAFE_ID_RE.fullmatch(req_rid):
                    errors.append(f"[11.5] diagnoses/{pid}.json: needs_more_details[{n_idx}] invalid result_id {req_rid!r}")
                    continue
                if req_rid not in both_p:
                    errors.append(f"[11.5] diagnoses/{pid}.json: needs_more_details[{n_idx}] references foreign result_id {req_rid}")
                if req_lvl not in ("L1", "L2", "L3"):
                    errors.append(f"[11.5] diagnoses/{pid}.json: needs_more_details[{n_idx}] invalid requested_level {req_lvl!r}")
                    continue
                if not isinstance(req_rsn, str) or not req_rsn.strip():
                    errors.append(f"[11.5] diagnoses/{pid}.json: needs_more_details[{n_idx}] requires non-empty reason")
                elif req_lvl == "L3" and not ATTACHMENT_HINT_RE.search(req_rsn):
                    errors.append(f"[11.5] diagnoses/{pid}.json: needs_more_details[{n_idx}] L3 reason must name or identify the target log/attachment (e.g., '*.log'/'*.txt'/'*.json', glob '*mask*', ID like 'TR_42', or 'log'/'attachment'/'лог'/'вложение')")
                if req_lvl == "L3":
                    diag_req_l3_rids.add(req_rid)
                if fp_loaded:
                    fp_req = fp_map.get(req_rid)
                    if fp_req is None:
                        errors.append(f"[11.4] {pid}: needs_more_details result_id {req_rid} missing from fingerprints/active.json")
                        continue
                    st_r = fp_req.get("acquisition_state")
                    if st_r == "skipped_unsafe" and has_prot is True:
                        errors.append(f"[11.3] {pid}/{req_rid}: acquisition_state='skipped_unsafe' contradicts manifest.capabilities (L3 protection is enabled)")
                    if st_r in L3_REFUSAL_STATES:
                        required_limitations.append((pid, req_rid, st_r))
                    else:
                        errors.append(f"[11.5] {pid}: pending needs_more_details ({req_lvl}) for {req_rid} remains unresolved without permitted refusal (skipped_budget/skipped_unsafe); got state={st_r!r}")
                else:
                    required_limitations.append((pid, req_rid, "skipped_budget"))

    sig_texts = [p.get("symptom") or ""]
    if isinstance(diag_obj, dict):
        sig_texts.append(diag_obj.get("symptom") or "")
    me_texts = list(p.get("missing_evidence") or [])
    if isinstance(diag_obj, dict) and isinstance(diag_obj.get("missing_evidence"), list):
        me_texts.extend(diag_obj["missing_evidence"])
    if fp_loaded:
        validated_att_rids = set()
        for rid in check_ids:
            fp_s = fp_map.get(rid)
            if isinstance(fp_s, dict):
                sig_texts.append(fp_s.get("normalized_message") or "")
                sig_texts.append(fp_s.get("failed_step_path") or "")
    log_search_triggered = _has_log_search_signal(sig_texts, me_texts)
    ambiguous_l0_triggered = _has_ambiguous_l0_signal(sig_texts)
    mandatory_l3 = (cat_p == "unknown") or log_search_triggered or ambiguous_l0_triggered or bool(diag_req_l3_rids)

    if fp_loaded:
        validated_att_rids = set()
        for rid in check_ids:
            fp_it = fp_map.get(rid)
            if fp_it is None:
                errors.append(f"[11.4] {pid}: representative {rid} missing from fingerprints/active.json")
                continue
            lvl = fp_it.get("acquisition_level")
            st = fp_it.get("acquisition_state")
            if st == "skipped_unsafe" and has_prot is True:
                errors.append(f"[11.3] {pid}/{rid}: acquisition_state='skipped_unsafe' contradicts manifest.capabilities (L3 protection is enabled)")
            if lvl == "L3" and st not in L3_REFUSAL_STATES and l3_capable is False:
                errors.append(f"[11.3] {pid}/{rid}: acquisition_level='L3' (state={st}) contradicts manifest.capabilities (has_prot={has_prot}, expand_supported={expand_supported})")
            if st in L3_REFUSAL_STATES:
                required_limitations.append((pid, rid, st))
            elif st in TECH_FAIL_STATES:
                required_limitations.append((pid, rid, st))
                required_warnings.append((pid, rid, st))
            elif st == "truncated" or (lvl == "L3" and st == "partial"):
                required_limitations.append((pid, rid, st))

            if mandatory_l3 or (rid in diag_req_l3_rids):
                if st in L3_REFUSAL_STATES:
                    pass
                elif st == "unavailable":
                    if lvl != "L3" and expand_explicitly_unsupported is not True:
                        errors.append(f"[11.3] {pid}/{rid}: 'unavailable' at {lvl} cannot bypass mandatory L3 without expand_param=null/unavailable MCP; run L3 or record skipped_budget/skipped_unsafe")
                elif st == "spilled_inaccessible":
                    if lvl != "L3" or l3_capable is False:
                        errors.append(f"[11.3] {pid}/{rid}: 'spilled_inaccessible' at {lvl} cannot bypass mandatory L3; run L3 or record skipped_budget/skipped_unsafe")
                elif lvl != "L3":
                    if l3_capable is True:
                        errors.append(f"[11.3] {pid}: mandatory L3 required for {rid} (category={cat_p}, level={lvl}, state={st}); run L3 or record skipped_budget")
                    else:
                        errors.append(f"[11.3] {pid}: mandatory L3 at {lvl} for {rid} requires permitted refusal state (skipped_unsafe/skipped_budget), got {st!r}")

            if lvl == "L3" and st not in (L3_REFUSAL_STATES | TECH_FAIL_STATES):
                a_meta = _load_registered_l3(rid, fp_it)
                if disk_backed_run and not a_meta["canonical_snap"]:
                    errors.append(f"[11.4] {pid}/{rid}: acquisition_level='L3' requires canonical evidence/raw/{rid}-L3.json in disk-backed run")
                diag_app_logs = [r for r in a_meta["app_log_records"] if (not r["op_unmatched"]) and r["has_diag"]]
                def _unbacked_is_diag(u):
                    if u.get("cat_has_diag") is True:
                        return True
                    if u.get("cat_has_diag") is False:
                        return False
                    ex_u = u.get("ex")
                    if not isinstance(ex_u, dict):
                        return True
                    if ex_u.get("fallback_excerpt") is True:
                        return False
                    return any(isinstance(li, list) and len(li) >= 2 and bool(APP_LOG_DIAG_RE.search(str(li[1]))) for li in (ex_u.get("lines") or []))
                unbacked_diag = [u for u in a_meta["unbacked_app_cands"] if _unbacked_is_diag(u)]
                relevant_unbacked = unbacked_diag if unbacked_diag else (list(a_meta["unbacked_app_cands"]) if log_search_triggered else [])
                if diag_app_logs:
                    relevant_app_logs = diag_app_logs
                elif log_search_triggered and not unbacked_diag:
                    relevant_app_logs = [r for r in a_meta["app_log_records"] if not r["op_unmatched"]]
                else:
                    relevant_app_logs = []
                valid_bound_targets = [r for r in a_meta["valid_app_log_targets"] if not r["op_unmatched"]]
                rep_has_bound_log = any(
                    e.get("source_type") == "application_log"
                    and e.get("result_id") == rid
                    and any(_ev_bound_to_record(e, rec, a_meta["op_pairs"], a_meta["corr_res"]) for rec in valid_bound_targets)
                    for e in p_evs
                )
                ref_diag_errs = []
                for ev_r in all_p_evs:
                    if ev_r.get("result_id") == rid and ev_r.get("source_type") == "application_log":
                        d_err = _diagnose_att_source_ref(pid, rid, ev_r, a_meta["all_text_records"], a_meta["op_pairs"], a_meta["corr_res"])
                        if d_err:
                            ref_diag_errs.append(d_err)
                errors.extend(ref_diag_errs)
                validated_att_rids.add(rid)
                has_direct_env = (cat_p == "environment") and any(
                    isinstance(t, str) and ENV_DIRECT_RE.search(t)
                    for t in (sig_texts + [e.get("quote") for e in p_evs])
                )
                only_surface_evs = all(e.get("source_type") in ("status_message", "stack_trace", "step_error", "screenshot_visible_text") for e in p_evs)
                me_p = p.get("missing_evidence") if isinstance(p.get("missing_evidence"), list) else []
                def _clause_is_unread_req(cl_txt):
                    for sub in re.split(r"(?:[;]+|,[ \t]*(?=(?:please|need|must|should|open|inspect|check|fetch|review|examine|read|прочитай|прочитать|проверь|проверить|открой|открыть|изучи|изучить|добери|добрать|надо|нужно|необходимо)\b))", cl_txt, flags=re.I):
                        s_c = re.sub(r"\s+", " ", sub).strip()
                        if not s_c or _EN_READ_COMPLETED_RE.search(s_c):
                            continue
                        if UNREAD_SAVED_LOG_ME_RE.search(s_c):
                            return True
                    return False
                def _me_docs_absent_or_unrelated_log(items):
                    for m in items:
                        if not isinstance(m, str):
                            continue
                        for raw_cl in re.split(r"(?:[.!?]+(?=\s|$)|[\r\n]+)", m):
                            cl = re.sub(r"\s+", " ", raw_cl).strip()
                            if not cl or _clause_is_unread_req(cl):
                                continue
                            cl_clean = FALSE_MISS_OBJ_RE.sub(" ", cl)
                            if (LOG_NOUN_RE.search(cl) or LOG_FILE_HINT_RE.search(cl)) and (
                                LOG_MISS_RE.search(cl_clean) or MISSING_LOG_DOC_RE.search(cl_clean) or UNRELATED_LOG_DOC_RE.search(cl)
                            ):
                                return True
                    return False
                has_unread_saved_contradiction = any(
                    _clause_is_unread_req(re.sub(r"\s+", " ", raw_cl).strip())
                    for m in me_p if isinstance(m, str)
                    for raw_cl in re.split(r"(?:[.!?]+(?=\s|$)|[\r\n]+)", m)
                )
                saved_log_targets = a_meta["valid_app_log_targets"]
                all_unbacked = a_meta["unbacked_app_cands"]
                if saved_log_targets and has_unread_saved_contradiction and (cat_p == "unknown" or fp_it.get("operation_log_status") == "missing"):
                    rel_names = ", ".join(r["name"] for r in saved_log_targets[:4])
                    errors.append(f"[11.6] {pid}/{rid}: saved L3 application log(s) ({rel_names}) already exist on disk — inspect them instead of asking to read attached logs in missing_evidence (cite only a relevant failing-service log, or state in missing_evidence that the attached log is unrelated and the failing service's log is absent)")
                elif fp_it.get("operation_log_status") == "missing":
                    if cat_p == "unknown" and relevant_unbacked and rep_has_bound_log:
                        ub_names = ", ".join(u["name"] or u["aid"] for u in relevant_unbacked[:4])
                        errors.append(f"[11.6] {pid}/{rid}: L3 snapshot lists diagnostic application log attachment(s) without saved file on disk ({ub_names}; save via Recipe 2 or --save-attachments)")
                    elif (saved_log_targets or all_unbacked) and (not rep_has_bound_log) and (cat_p == "unknown" or (only_surface_evs and not has_direct_env)):
                        if (relevant_app_logs or all_unbacked or cat_p == "unknown") and not _me_docs_absent_or_unrelated_log(me_p):
                            errors.append(f"[11.6] {pid}/{rid}: operation_log_status='missing' with attached application log(s) requires missing_evidence documenting the absent failing-service log/operation or that attached logs are unrelated (mention a log/journal/file e.g. 'лог'/'log'/'*.log' and absence/irrelevance e.g. 'не приложен'/'отсутствует'/'посторонний'/'не относится'/'missing'/'unrelated'; do NOT cite unrelated service logs)")
                elif cat_p == "unknown" and not ref_diag_errs:
                    if relevant_unbacked:
                        ub_names = ", ".join(u["name"] or u["aid"] for u in relevant_unbacked[:4])
                        errors.append(f"[11.6] {pid}/{rid}: L3 snapshot lists application log attachment(s) without saved file on disk ({ub_names}; save via Recipe 2 or --save-attachments, or set operation_log_status='missing' with absent/unrelated log documentation if confirmed unrelated)")
                    elif all_unbacked and not rep_has_bound_log and not _me_docs_absent_or_unrelated_log(me_p):
                        ub_names = ", ".join(u["name"] or u["aid"] for u in all_unbacked[:4])
                        errors.append(f"[11.6] {pid}/{rid}: L3 snapshot lists unsaved application log candidate(s) ({ub_names}) on category='unknown' — save/inspect via Recipe 2 (--save-attachments/--attachment) or document in missing_evidence that the failing service's log is absent/unrelated")
                    elif saved_log_targets and not rep_has_bound_log:
                        rel_names = ", ".join(r["name"] for r in (relevant_app_logs or saved_log_targets)[:4])
                        if not _me_docs_absent_or_unrelated_log(me_p):
                            errors.append(f"[11.6] {pid}/{rid}: category='unknown' with saved L3 log(s) ({rel_names}) and no bound 'application_log' evidence requires missing_evidence documenting that the failing service's log is absent or that the attached log(s) are unrelated (do NOT cite unrelated service logs just to pass validation; if an attached log actually explains the failure, cite it with source_type='application_log')")
                a_meta["all_text_records"].clear()
                a_meta["app_log_records"].clear()
                a_meta["valid_app_log_targets"].clear()

        # Also validate EVERY cited application_log on ANY result_id not yet validated above (non-representatives, L0/L1/L2 reps, code_locations/patch_hints evidence)!
        extra_app_rids = sorted({
            e.get("result_id") for e in all_p_evs
            if e.get("source_type") == "application_log"
            and isinstance(e.get("result_id"), str)
            and e.get("result_id") not in validated_att_rids
        })
        for ex_rid in extra_app_rids:
            ex_fp = fp_map.get(ex_rid)
            if not isinstance(ex_fp, dict):
                ex_fp = {"result_id": ex_rid}
            ex_canon = raw_ev_dir / f"{ex_rid}-L3.json"
            ex_evs = [e for e in all_p_evs if e.get("result_id") == ex_rid and e.get("source_type") == "application_log"]
            has_att_like = any(_extract_att_ref(e.get("source_ref"))[0] != "none" or MALFORMED_ATT_REF_RE.search(str(e.get("source_ref") or "")) for e in ex_evs)
            has_l3_disk = ex_fp.get("acquisition_level") == "L3" or ex_canon.is_file() or ex_canon.is_symlink()
            if has_l3_disk or has_att_like:
                ex_meta = _load_registered_l3(ex_rid, ex_fp) if has_l3_disk else {"all_text_records": [], "app_log_records": [], "valid_app_log_targets": [], "op_pairs": set(), "corr_res": BASE_CORR_RES}
                for ev_x in ex_evs:
                    d_err = _diagnose_att_source_ref(pid, ex_rid, ev_x, ex_meta["all_text_records"], ex_meta["op_pairs"], ex_meta["corr_res"])
                    if d_err:
                        errors.append(d_err)
                ex_meta["all_text_records"].clear()
                ex_meta["app_log_records"].clear()
                ex_meta["valid_app_log_targets"].clear()

seen_req_lims = []
for item_l in required_limitations:
    if item_l not in seen_req_lims:
        seen_req_lims.append(item_l)
if seen_req_lims:
    if cov.get("details") == "complete":
        summary_inc = ", ".join(f"{p}/{r or '-'}:{s}" for p, r, s in seen_req_lims[:5])
        errors.append(f"[11.7] coverage.details cannot be 'complete' with skipped/incomplete details: {summary_inc}")
    lims = cov.get("limitations") if isinstance(cov.get("limitations"), list) else []
    all_req_rids = {r for _, r, _ in seen_req_lims if r}
    used_lim_idxs = set()
    used_lim_norms = set()
    for pid_l, rid_l, st_l in seen_req_lims:
        need_toks = [pid_l, st_l] + ([rid_l] if rid_l else [])
        other_rids = (all_req_rids - {rid_l}) if rid_l else set()
        matched_idx = None
        matched_norm = None
        for idx_l, ln in enumerate(lims):
            if idx_l in used_lim_idxs or not isinstance(ln, str):
                continue
            ln_norm = re.sub(r"\s+", " ", ln).strip().lower()
            if ln_norm in used_lim_norms:
                continue
            if not all(_tok_in(t, ln) for t in need_toks):
                continue
            if other_rids and any(_tok_in(orid, ln) for orid in other_rids):
                continue
            if _has_nonempty_reason(ln, need_toks):
                matched_idx = idx_l
                matched_norm = ln_norm
                break
        if matched_idx is None:
            rid_hint = f"'{rid_l}', " if rid_l else ""
            errors.append(f"[11.7] coverage.limitations missing distinct entry for {pid_l} (result={rid_l or '-'}, state={st_l}): expected a separate line containing '{pid_l}', {rid_hint}'{st_l}' and a non-empty reason (≥4 alnum chars, ≥3 distinct after stripping IDs/state)")
        else:
            used_lim_idxs.add(matched_idx)
            used_lim_norms.add(matched_norm)

if cov.get("diagnosis") == "complete" and (
    (type(cov.get("provisional_count")) is int and cov["provisional_count"] > 0)
    or any(p.get("grouping_basis") == "unresolved_remainder" for p in prob_map.values())
):
    errors.append("[11.7] coverage.diagnosis cannot be 'complete' with provisional or unresolved_remainder assignments")

if required_warnings and isinstance(manifest_obj, dict):
    m_warns = manifest_obj.get("warnings") if isinstance(manifest_obj.get("warnings"), list) else []
    seen_req_w = []
    for item_w in required_warnings:
        if item_w not in seen_req_w:
            seen_req_w.append(item_w)
    used_warn_idxs = set()
    for pid_w, rid_w, st_w in seen_req_w:
        matched_w_idx = next(
            (
                idx_w for idx_w, wn in enumerate(m_warns)
                if idx_w not in used_warn_idxs
                and isinstance(wn, str)
                and _tok_in(st_w, wn)
                and _tok_in(rid_w, wn)
            ),
            None,
        )
        if matched_w_idx is None:
            errors.append(f"[11.3] manifest.warnings missing distinct technical failure entry for {pid_w}/{rid_w} ({st_w})")
        else:
            used_warn_idxs.add(matched_w_idx)

# 10. Реальная проверка цитат с привязкой к непустым (evidence_id, result_id, source_ref)
ev_dir = run_dir_raw / "evidence"
if ev_dir.is_symlink():
    errors.append("evidence directory is a symlink")
    has_any_ev_snap = False
else:
    has_any_ev_snap = ev_dir.is_dir() and any(ev_dir.glob("E*.json"))
require_quote_snapshots = disk_backed_run or has_any_ev_snap

quotes_verified = 0
verified_eids = set()
quote_errors = False
for eid, ev in ev_map.items():
    snap_rel = f"evidence/{eid}.json"
    if (run_dir_raw / snap_rel).exists():
        ev_rid = ev.get("result_id")
        ev_ref = ev.get("source_ref")
        if not isinstance(ev_rid, str) or not ev_rid.strip() or not isinstance(ev_ref, str) or not ev_ref.strip():
            errors.append(f"{eid}: missing provenance fields required for snapshot check")
            quote_errors = True
            continue
        try:
            snap = json.loads(safe_read_file(run_dir_raw, snap_rel, MAX_EVIDENCE_SNAP_BYTES))
            if not isinstance(snap, dict) or set(snap.keys()) != {"evidence_id", "result_id", "source_ref", "source_text"}:
                errors.append(f"{eid}: snapshot {snap_rel} must be a 4-key object (evidence_id, result_id, source_ref, source_text)")
                quote_errors = True
            elif snap.get("evidence_id") != eid or snap.get("result_id") != ev_rid or snap.get("source_ref") != ev_ref or not isinstance(snap.get("source_text"), str):
                errors.append(f"{eid}: snapshot identity/provenance mismatch in {snap_rel}")
                quote_errors = True
            elif not quote_in_source(ev["quote"], snap.get("source_text", "")):
                errors.append(f"{eid}: quote not found in {snap_rel}")
                quote_errors = True
            elif ev.get("source_type") == "autotest_code":
                rel_code_p, code_lr = extract_code_ref(ev_ref)
                if not rel_code_p:
                    errors.append(f"{eid}: invalid autotest_code source_ref {ev_ref!r}")
                    quote_errors = True
                else:
                    try:
                        repo_txt = safe_read_file(repo_raw, rel_code_p, MAX_SOURCE_BYTES, check_sensitive=True)
                        scoped_repo = repo_txt
                        if code_lr is not None:
                            r_lines = repo_txt.splitlines()
                            if code_lr[0] < 1 or code_lr[1] < code_lr[0] or code_lr[1] > len(r_lines):
                                errors.append(f"{eid}: autotest_code line range {code_lr[0]}-{code_lr[1]} out of bounds for {rel_code_p!r} (max {len(r_lines)})")
                                quote_errors = True
                                continue
                            scoped_repo = "\n".join(r_lines[code_lr[0] - 1 : code_lr[1]])
                        unred_lit = re.sub(r"\[REDACTED\]|\.\.\.|…", "", ev["quote"])
                        if sum(ch.isalnum() for ch in unred_lit) < 8:
                            errors.append(f"{eid}: autotest_code quote lacks >=8 unredacted literal alnum chars")
                            quote_errors = True
                        else:
                            q_check = ev["quote"].replace("[REDACTED]", "...") if "[REDACTED]" in ev["quote"] else ev["quote"]
                            if not quote_in_source(q_check, scoped_repo):
                                errors.append(f"{eid}: autotest_code quote not found in repo file {rel_code_p!r}" + (f" lines {code_lr[0]}-{code_lr[1]}" if code_lr else ""))
                                quote_errors = True
                            else:
                                quotes_verified += 1
                                verified_eids.add(eid)
                    except Exception as exc:
                        errors.append(f"{eid}: autotest_code repo provenance error ({rel_code_p}): {exc}")
                        quote_errors = True
            elif ev.get("source_type") in ("status_message", "stack_trace", "step_error"):
                ev_st = ev.get("source_type")
                ref_s = ev_ref.strip()
                ref_l = ref_s.lower()
                if CONTRADICTORY_RAW_REF_RE.search(ref_s):
                    errors.append(f"{eid}: contradictory source_ref {ev_ref!r} for source_type={ev_st!r}")
                    quote_errors = True
                elif (ev_st == "status_message" and ("statusdetails.trace" in ref_l or "failed_step_trace" in ref_l)) or (ev_st == "stack_trace" and ("statusdetails.message" in ref_l or "failed_step_message" in ref_l)):
                    errors.append(f"{eid}: contradictory field reference {ev_ref!r} for source_type={ev_st!r}")
                    quote_errors = True
                else:
                    m_rf = EXPLICIT_RAW_FILE_RE.search(ref_s)
                    lvls_in_ref = {lv.upper() for lv in EXPLICIT_LVL_RE.findall(ref_s)}
                    if len(lvls_in_ref) > 1:
                        errors.append(f"{eid}: contradictory acquisition levels {sorted(lvls_in_ref)} in source_ref {ev_ref!r}")
                        quote_errors = True
                        continue
                    def _raw_fields_for(st_k, rl):
                        if "failed_step_message" in rl:
                            return (("failed_step_message",), False)
                        if "failed_step_trace" in rl:
                            return (("failed_step_trace",), False)
                        if "secondary_failures" in rl:
                            return ((), st_k == "step_error")
                        if "statusdetails.message" in rl:
                            return (("message",), False)
                        if "statusdetails.trace" in rl:
                            return (("trace",), False)
                        if st_k == "status_message":
                            return (("message", "failed_step_message") if "step" in rl else ("message",), False)
                        if st_k == "stack_trace":
                            return (("trace", "failed_step_trace"), False)
                        allow_s = not any(k in rl for k in ("statusdetails", "failed_step_message", "failed_step_trace"))
                        return (("failed_step_message", "failed_step_trace", "failed_step") + (("message", "trace") if "statusdetails" in rl else ()), allow_s)
                    def _quote_in_raw_obj(robj, st_k, rl, q_val):
                        flds, a_sec = _raw_fields_for(st_k, rl)
                        for fk in flds:
                            v = robj.get(fk)
                            if isinstance(v, str) and quote_in_source(q_val, v):
                                return True
                        if a_sec:
                            for sf in (robj.get("secondary_failures") if isinstance(robj.get("secondary_failures"), list) else []):
                                if isinstance(sf, dict) and isinstance(sf.get("summary"), str) and quote_in_source(q_val, sf["summary"]):
                                    return True
                        return False
                    if m_rf:
                        raw_rel = m_rf.group(1)
                        try:
                            raw_obj = json.loads(safe_read_file(run_dir_raw, raw_rel, MAX_SHARD_BYTES))
                            if not isinstance(raw_obj, dict) or str(raw_obj.get("result_id")) != ev_rid:
                                errors.append(f"{eid}: referenced raw file {raw_rel!r} result_id mismatch")
                                quote_errors = True
                            elif lvls_in_ref and str(raw_obj.get("acquisition_level") or "").upper() not in lvls_in_ref:
                                errors.append(f"{eid}: referenced raw file {raw_rel!r} acquisition_level contradicts {sorted(lvls_in_ref)}")
                                quote_errors = True
                            elif not _quote_in_raw_obj(raw_obj, ev_st, ref_l, ev["quote"]):
                                errors.append(f"{eid}: quote not found in allowed fields of referenced raw file {raw_rel!r}")
                                quote_errors = True
                            else:
                                quotes_verified += 1
                                verified_eids.add(eid)
                        except Exception as exc:
                            errors.append(f"{eid}: referenced raw file error ({raw_rel}): {exc}")
                            quote_errors = True
                    elif lvls_in_ref and raw_dir_ok and raw_ev_dir.is_dir():
                        req_lvl = next(iter(lvls_in_ref))
                        cands_l = [f"{ev_rid}-{req_lvl}.json"] + [f"{ev_rid}-{req_lvl}-v{v}.json" for v in range(2, 10)]
                        existing_l = [cn for cn in cands_l if (raw_ev_dir / cn).exists() and not (raw_ev_dir / cn).is_symlink()]
                        if not existing_l:
                            errors.append(f"{eid}: source_ref {ev_ref!r} cites {req_lvl} but no evidence/raw/{ev_rid}-{req_lvl}*.json exists")
                            quote_errors = True
                        else:
                            matched_l = False
                            for cn in existing_l:
                                try:
                                    robj = json.loads(safe_read_file(run_dir_raw, f"evidence/raw/{cn}", MAX_SHARD_BYTES))
                                    if isinstance(robj, dict) and str(robj.get("result_id")) == ev_rid and str(robj.get("acquisition_level") or req_lvl).upper() == req_lvl and _quote_in_raw_obj(robj, ev_st, ref_l, ev["quote"]):
                                        matched_l = True
                                        break
                                except Exception:
                                    pass
                            if not matched_l:
                                errors.append(f"{eid}: quote not found in allowed fields of {req_lvl} raw snapshot for {ev_rid}")
                                quote_errors = True
                            else:
                                quotes_verified += 1
                                verified_eids.add(eid)
                    else:
                        quotes_verified += 1
                        verified_eids.add(eid)
            else:
                quotes_verified += 1
                verified_eids.add(eid)
        except Exception as exc:
            errors.append(f"{eid}: source snapshot error: {exc}")
            quote_errors = True
    elif require_quote_snapshots:
        errors.append(f"{eid}: missing required quote snapshot {snap_rel}")
        quote_errors = True

for eid, ev in ev_map.items():
    if ev.get("verification") == "mechanically_checked" and eid not in verified_eids:
        errors.append(f"{eid}: evidence.verification='mechanically_checked' is not backed by verified snapshot evidence/{eid}.json")
        quote_errors = True

if not ev_map:
    quote_status = "not_applicable"
elif quote_errors:
    quote_status = "failed"
elif quotes_verified == len(ev_map):
    quote_status = "mechanically_checked"
else:
    quote_status = "not_checked"

if val_obj.get("evidence_quotes") == "mechanically_checked" and quote_status != "mechanically_checked":
    errors.append(f"validation.evidence_quotes='mechanically_checked' is not backed by verified snapshots (status={quote_status})")
    quote_status = "failed"

print(json.dumps({
    "ok": not errors,
    "checks": {
        "structure": "mechanically_checked" if not errors else "failed",
        "membership": "mechanically_checked" if not errors else "failed",
        "code_locations": ("mechanically_checked" if not errors else "failed") if code_checked else "not_applicable",
        "evidence_quotes": quote_status if not errors else "failed",
        "manifest": manifest_status,
    },
    "evidence_quotes_note": "requires manual verification before setting self_checked" if quote_status == "not_checked" else None,
    "errors": errors,
}, ensure_ascii=False, indent=2))
sys.exit(0 if not errors else 1)
```

**Fallback без Python:** проверь все 11 инвариантов вручную по таблице из [security-and-invariants.md](security-and-invariants.md) и честно укажи `self_checked` в объекте `validation`.

---

## Рецепт 4: Предварительный бакетинг и стратифицированная выборка (`alla-cluster`)

**Аргументы:** `<fingerprints/active.json> [max_reps_per_bucket]` (по умолчанию `3`)
**Когда полезен:** при >20 активных падениях — механически раскладывает `fingerprints/active.json` на первичные бакеты без потери и дублирования ID, соблюдая ключевые hard gates (фаза, шаг, коды бизнес-ошибок, `host:port`, регистрозависимые UI-локаторы, исключение DNS), и предлагает стратифицированных представителей (`typical`, `different`, `informative`) для ревью моделью `alla-cluster`.
**Важно:** это не замена TF-IDF и не финальный диагноз — бакеты проверяет и уточняет `alla-cluster`.

```python
import collections, json, os, pathlib, re, sys

SYSTEM_SYMLINKS = frozenset({"/tmp", "/var", "/etc"})
MAX_FP_BYTES = 20 * 1024 * 1024
DNS_RE = re.compile(r"(?i)(UnknownHostException|ENOTFOUND|EAI_AGAIN|no such host|server misbehaving|could not resolve host|failed to lookup address)")
HOST_PORT_RE = re.compile(r"(?i)(?:https?://|host=['\"]?)([a-z0-9.-]+(?::\d{2,5})?)")
LOCATOR_RE = re.compile(r"(?:By\.\w+\(|locator\(|Selector\(|element\s*\(\s*)[\"'`]([^\"'`]{1,120})[\"'`]")
ERR_CODE_RE = re.compile(r"(?i)(?:\\\"|\")?([a-z_]*(?:error|err|fault)_?code)(?:\\\"|\")?\s*[:=]\s*(?:\\\"|\"|')?([a-z0-9_-]{1,32})(?:\\\"|\"|')?")
HTTP_STATUS_RE = re.compile(r"(?i)\b(?:expected\s*:?\s*<\d+>\s*but\s+was\s*:?\s*<(\d{3})>|http(?:/[0-9.]+)?\s+(\d{3})|status(?:\s*code)?\s*[:=]?\s*(\d{3}))\b")

def check_ancestors_no_symlink(raw_path):
    p = pathlib.Path(os.path.abspath(str(raw_path)))
    for anc in (p, *p.parents):
        if str(anc) in SYSTEM_SYMLINKS:
            continue
        if anc.is_symlink():
            raise ValueError(f"Symlink ancestor rejected: {anc}")
    return p

def norm_msg(msg, is_dns):
    if not isinstance(msg, str) or not msg.strip():
        return ""
    s = " ".join(msg.splitlines()[:6])
    if is_dns:
        s = re.sub(r"(?i)(?:UnknownHostException:\s*|EAI_AGAIN\s+|lookup\s+|resolve host:\s*)([a-z0-9.-]+)", "<dns_host>", s)
        s = re.sub(r"https?://[^\s\"']+", "<dns_url>", s)
    s = re.sub(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", "<uuid>", s, flags=re.I)
    s = re.sub(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?Z?", "<ts>", s)
    s = re.sub(r"\b(?:http-nio-\d+-exec-\d+|worker-\d+|thread-\d+|default task-\d+)\b", "<thread>", s, flags=re.I)
    s = re.sub(r"\b\d{6,}\b", "<num>", s)
    return re.sub(r"\s+", " ", s).strip().lower()[:180]

fp_path = check_ancestors_no_symlink(sys.argv[1])
max_reps = max(1, int(sys.argv[2])) if len(sys.argv) > 2 else 3
if not fp_path.is_file() or fp_path.stat().st_size > MAX_FP_BYTES:
    raise SystemExit("Invalid or oversized fingerprints file")

fps = json.loads(fp_path.read_text(encoding="utf-8"))
if not isinstance(fps, list):
    raise SystemExit("fingerprints/active.json must be a JSON list")

buckets = collections.OrderedDict()
for fp in fps:
    rid = str(fp["result_id"])
    msg = fp.get("normalized_message") or ""
    is_dns = bool((fp.get("resources") or {}).get("is_dns_failure") or DNS_RE.search(msg))
    hosts = () if is_dns else tuple(sorted(set(
        [h.lower() for h in ((fp.get("resources") or {}).get("hosts") or [])]
        + [m.group(1).lower() for m in HOST_PORT_RE.finditer(msg)]
    )))
    locators = tuple(sorted(set(
        list((fp.get("resources") or {}).get("locators") or [])
        + [m.group(1) for m in LOCATOR_RE.finditer(msg)]
    )))
    bcodes = tuple(sorted(set(
        [c.lower() for c in (fp.get("business_error_codes") or [])]
        + [f"{m.group(1).lower()}={m.group(2).lower()}" for m in ERR_CODE_RE.finditer(msg) if m.group(2).lower() not in ("0", "000", "ok", "success", "null", "none", "false")]
    )))
    statuses = tuple(sorted(set(g for m in HTTP_STATUS_RE.finditer(msg) for g in m.groups() if g)))
    root_exc = ((fp.get("exception") or {}).get("root") or "").strip()
    phase = fp.get("phase") or "unknown"
    step = (fp.get("failed_step_path") or "").strip()
    op_log = fp.get("operation_log_status") or "not_inspected"
    nmsg = norm_msg(msg, is_dns)
    if not nmsg and not root_exc and not step:
        key = ("singleton", rid)
    else:
        key = (phase, step, root_exc, bcodes, statuses, hosts, locators, op_log == "missing", nmsg)
    buckets.setdefault(key, []).append(fp)

out_buckets = []
for idx, (key, items) in enumerate(sorted(buckets.items(), key=lambda kv: (-len(kv[1]), kv[1][0]["result_id"])), 1):
    # Стратифицированный выбор: первый (typical), самый далёкий по сьюту/имени (different), самый информативный (informative)
    reps = []
    seen_rep = set()
    def add_rep(fp_item, role):
        r = str(fp_item["result_id"])
        if r not in seen_rep and len(reps) < max_reps:
            seen_rep.add(r)
            reps.append({"result_id": r, "role": role})
    add_rep(items[0], "typical")
    if len(items) > 1:
        first_suite = (items[0].get("full_name") or items[0].get("name") or "").rsplit(".", 1)[0]
        diff = next((x for x in reversed(items[1:]) if (x.get("full_name") or x.get("name") or "").rsplit(".", 1)[0] != first_suite), items[-1])
        add_rep(diff, "different")
    if len(items) > 2:
        info = max(items, key=lambda x: (len(x.get("correlation_ids") or []), (x.get("retries") or {}).get("hidden_attempts_count", 0), len(x.get("normalized_message") or "")))
        add_rep(info, "informative")
    if len(items) <= max_reps:
        for it in items:
            add_rep(it, "stratified_probe")
    rep_ids = [r["result_id"] for r in reps]
    all_ids = [str(x["result_id"]) for x in items]
    prov_ids = [r for r in all_ids if r not in set(rep_ids)]
    raw_label = next((s.strip() for s in (items[0].get("normalized_message"), items[0].get("name")) if isinstance(s, str) and s.strip()), all_ids[0])
    out_buckets.append({
        "bucket_id": f"B{idx:03d}",
        "count": len(all_ids),
        "label": raw_label.splitlines()[0][:120],
        "member_result_ids": rep_ids,
        "provisional_result_ids": prov_ids,
        "representative_roles": reps,
    })

print(json.dumps({"total_active": len(fps), "bucket_count": len(out_buckets), "buckets": out_buckets}, ensure_ascii=False, indent=2))
```

**Fallback без Python:** группируй падения батчами по 10–20 записей по таблице hard gates из [`../../alla-cluster/references/clustering-rubric.md`](../../alla-cluster/references/clustering-rubric.md) и проверяй, что ни один `result_id` не потерян и не продублирован.

---

## Рецепт 5: Детерминированная сборка канонического `triage-result.json`, `evidence/<EID>.json` и шардов (`alla-triage`)

**Аргументы:** `<run_dir> [repo_root] [--base-url <https://host[:port]>] [--shard-threshold <N>] [--limitation <text> ...] [--limitations-file <rel_json_in_run_dir>] [--details-status <complete|partial|unavailable>] [--diagnosis-status <complete|partial|unavailable>]` *(по умолчанию `shard_threshold=100`; требует в `<run_dir>` файлы `manifest.json`, `inventory/summary.json`, `fingerprints/active.json` при `active_failures > 0`, активные `problems/P*.json`, `diagnoses/P*.json` для всех не-`unresolved_remainder` групп и опциональный `related-groups.json`)*
**Когда полезен:** Шаг 6 в профилях `workspace`/`isolated` — детерминированно собирает канонический `triage-result.json` (или канонические байт-ограниченные `shards/` при `active_failures > shard_threshold`), исключает `manifest.retired_problem_ids`, переназначает воркер-локальные `P<NNN>-E<NN>` в глобальные `E001`, `E002`, … с дедупликацией по каноническому ключу `(result_id, source_ref, quote)` (падает при конфликте `source_type`), подставляет глобальные ID во все три места (`problems[].evidence_ids`, `code_locations[].evidence_ids`, `patch_hints[].rationale_evidence_ids`), редактирует секреты и строго по `source_type`/`source_ref` (канонические форматы для всех 8 `source_type`, правило `-L0`..`-L3` в имени `evidence/raw/<rid>-L*.json` и требование `quote` ≥ 8 нескрытых букв/цифр, ≤ 400 символов описаны в [`../../alla-diagnose/references/code-and-evidence.md`](../../alla-diagnose/references/code-and-evidence.md), раздел 3) генерирует компактные `evidence/<EID>.json` (без перекрёстного подбора из чужих источников; скриншоты/внешние логи без предсохранённого снимка выводит в `unresolved_evidence_snapshots`), строит URL только от явного `--base-url`, заполняет `results[]`, `passed_after_retry[]` и `muted_failures[]` из `inventory/summary.json`, сворачивает `app_logs_calls` → `app_logs_status`, при переданном `repo_root` автоматически проверяет совпадение номеров строк стек-трейсов с текущим кодом репозитория (при расхождении добавляет предупреждение о возможном запуске тестов из другой версии кода в `coverage.warnings` и выводит `stack_line_mismatches`), и вычисляет `coverage` и `validation.acquisition` (ставя `structure`/`membership`/`code_locations`/`evidence_quotes` в `"not_checked"` до запуска Рецепта 3).

```python
import ast, datetime, json, os, pathlib, re, stat, sys

MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_FP_BYTES = 20 * 1024 * 1024
MAX_SHARD_JSON_BYTES = 8 * 1024 * 1024
MAX_EVIDENCE_SNAP_BYTES = 256 * 1024
MAX_SOURCE_BYTES = 2 * 1024 * 1024
MAX_CODE_SNAP_CHARS = 8192
MAX_GENERAL_SNAP_CHARS = 131072
SHARD_CHUNK_SIZE = 100
SYSTEM_SYMLINKS = frozenset({"/tmp", "/var", "/etc"})
SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
PROBLEM_ID_RE = re.compile(r"^P[0-9]{3,}$")
RG_ID_RE = re.compile(r"^RG[0-9]{3,}$")
ORIGIN_RE = re.compile(r"^https?://[A-Za-z0-9.-]+(?::\d{1,5})?$")
URL_ORIGIN_RE = re.compile(r"^(https?://[A-Za-z0-9.-]+(?::\d{1,5})?)(?:/|$)")
SENSITIVE_NAME_RE = re.compile(r"(?i)(^\.env(\.|$)|\.pem$|\.key$|id_rsa|secret|credential)")
APP_LOGS_ORDER = ("ambiguous", "denied", "invalid_response", "error", "unavailable", "unconfigured", "no_match", "not_needed")
INCOMPLETE_REP_STATES = frozenset({"skipped_budget", "skipped_unsafe", "unavailable", "spilled_inaccessible", "truncated"})
COMP_RANK = {"unavailable": 0, "partial": 1, "complete": 2}
SOURCE_TYPES = frozenset({"status_message", "stack_trace", "step_error", "testops_log", "http_exchange", "screenshot_visible_text", "application_log", "autotest_code"})
CORR_RANK = {"exact": 3, "transitive": 2, "time_window": 1, "not_applicable": 0}
CAT_ENUM = frozenset({"test", "application", "environment", "data", "unknown"})
CONS_ENUM = frozenset({"consistent", "mixed_problems", "insufficient_evidence"})
CONF_ENUM = frozenset({"high", "medium", "low"})
GROUPING_ENUM = frozenset({"matching_operation_errors", "matching_exception_and_step", "matching_code_defect", "symptom_only", "singleton", "unresolved_remainder"})
NEXT_ACTION_ENUM = frozenset({"fix_autotest", "investigate_application_bug", "check_environment", "check_test_data", "collect_more_evidence"})
PATCH_TARGET_ENUM = frozenset({"autotest", "application", "environment", "test_data"})
CODE_ROLE_ENUM = frozenset({"assertion_site", "defect_site", "locator_definition", "request_construction", "fixture_setup", "wait_logic", "helper"})
FAIL_STATUS_ENUM = frozenset({"failed", "broken"})
LINE_RANGE_SPEC_RE = re.compile(r"(?i)^(?:строк[аи]|стр\.?|lines?)\s+(\d{1,9})(?:\s*[-–]\s*(\d{1,9}))?$")
LIM_WRAPPER_WORD_RE = re.compile(
    r"(?i)(?<![A-Za-zА-Яа-яЁё0-9_])(?:"
    r"result_id|problem_id|results?|problems?|state|status|reason|for|rid|pid|id"
    r"|результат(?:а|у|ом|е|ы|ов|ам|ами|ах)?"
    r"|проблем(?:а|ы|е|у|ой)?"
    r"|статус(?:а|у|ом|е)?"
    r"|причин(?:а|ы|е|у|ой)?"
    r"|для"
    r")(?![A-Za-zА-Яа-яЁё0-9_])"
)
BARE_REF_ID_RE = re.compile(r"(?<![A-Za-z0-9_-])(?:P[0-9]{3,}|RG[0-9]{3,}|E[0-9]{2,})(?![A-Za-z0-9_-])")
CONTRADICTORY_RAW_REF_RE = re.compile(r"(?i)^(?:attachment\b|вложение\b|evidence/attachments/|screenshot\b|скриншот\b|loki\b|kibana\b|opensearch\b)")
EXPLICIT_RAW_FILE_RE = re.compile(r"(evidence/raw/[A-Za-z0-9_.-]+\.json)")
EXPLICIT_LVL_RE = re.compile(r"(?<![A-Za-z0-9_])(L[0-3])(?![A-Za-z0-9_])", re.I)
def _redact_keep_nl(m):
    return "[REDACTED]" + ("\n" * m.group(0).count("\n"))

def _redact_xml_keep_nl(m):
    return m.group(1) + "[REDACTED]" + ("\n" * m.group(2).count("\n")) + m.group(3)

YAML_BLOCK_RE = re.compile(r"^[|>][+-]?\d*[+-]?$")
SECRET_RES = (
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"), _redact_keep_nl),
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*"), _redact_keep_nl),
    (re.compile(r"(?i)(bearer\s+|api-token\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1[REDACTED]"),
    (re.compile(r"(?i)(bearer\s+|api-token\s+)[A-Za-z0-9._~+/=-]+\Z"), r"\1[REDACTED]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"), "[REDACTED]"),
    (re.compile(r"(?i)([a-z][a-z0-9+.-]{1,15}://[^/\s:@]*:)[^/\s@]+(@)"), r"\1[REDACTED]\2"),
    (re.compile(r"(?i)(<[A-Za-z0-9_.:-]*(?:password|passwd|secret|token|api[-_]?key|credential)[A-Za-z0-9_.-]*>)([\s\S]{1,4096}?)(</[A-Za-z0-9_.:-]+>)"), _redact_xml_keep_nl),
)
KV_SECRET_KEY_RE = re.compile(
    r"(?i)(?:"
    r"(authorization|proxy-authorization|set-cookie|cookie)(?![A-Za-z0-9_-])(?:\\{0,8}[\"'])?[ \t]*[:=][ \t]*"
    r"|((?:password|passwd|secret|credentials?|private[-_]?key|api[-_]?key|token)[A-Za-z0-9_-]{0,32}"
    r"|(?<![A-Za-z0-9])auth(?:[-_]?(?:header|value|data|key|secret|token|pass(?:word)?|cred(?:ential)?s?))?)"
    r"(?![A-Za-z0-9_-])(?:\\{0,8}[\"'])?(?:[ \t]*:[ \t]*[A-Za-z0-9_.<>\[\]?]+(?:[ \t]*\|[ \t]*[A-Za-z0-9_.<>\[\]?]+){0,3}[ \t]*=[ \t]*|[ \t]*[:=][ \t]*)"
    r")"
)
FULL_LINE_KEYS = frozenset({"authorization", "proxy-authorization", "cookie", "set-cookie"})
AUTH_SCHEMES = frozenset({"bearer", "basic", "digest", "token", "apikey", "api-key", "oauth", "ntlm", "negotiate", "bot", "key", "aws4-hmac-sha256"})

def fail(msg, code=1):
    print(json.dumps({"ok": False, "error": msg}, ensure_ascii=False, indent=2))
    sys.exit(code)

def clean_utf8(text):
    if not isinstance(text, str):
        return ""
    return text.encode("utf-8", errors="replace").decode("utf-8")

def _line_indent(text, idx):
    ls = text.rfind("\n", 0, idx) + 1
    k = ls
    while k < len(text) and text[k] in " \t":
        k += 1
    return k - ls

def _consume_indented_lines(text, start_i, base_ind, n):
    i = start_i
    consumed = False
    while i < n:
        if text[i : i + 2] == "\r\n":
            nl_next = i + 2
        elif text[i] in "\r\n":
            nl_next = i + 1
        else:
            break
        if nl_next >= n:
            break
        k = nl_next
        while k < n and text[k] in " \t":
            k += 1
        if k >= n or text[k] in "\r\n":
            break
        if (k - nl_next) <= base_ind:
            break
        while k < n and text[k] not in "\r\n":
            k += 1
        i = k
        consumed = True
    return i, consumed

def _scan_one_quoted(text, start, n):
    ch = text[start]
    esc = (ch == "\\")
    qch = '"' if esc else ch
    q_tok = '\\"' if esc else qch
    i = start + len(q_tok)
    while i < n:
        if text[i] in "\r\n":
            break
        if esc and text[i : i + 2] == '\\"':
            i += 2
            break
        if (not esc) and text[i] == "\\" and i + 1 < n:
            if text[i + 1 : i + 3] == "\r\n":
                i += 3
                continue
            i += 2
            continue
        if (not esc) and text[i] == qch:
            i += 1
            break
        i += 1
    return i, q_tok

def redact_kv_values(text):
    out, pos, n = [], 0, len(text)
    while pos < n:
        m = KV_SECRET_KEY_RE.search(text, pos)
        if not m:
            break
        key_l = (m.group(1) or m.group(2)).lower()
        val_start = m.end()
        out.append(text[pos:val_start])
        if val_start >= n or text[val_start] in ",;}]":
            pos = val_start
            continue
        ch = text[val_start]
        if key_l in FULL_LINE_KEYS and ch not in ("'", '"') and not (ch == "\\" and val_start + 1 < n and text[val_start + 1] == '"'):
            i = val_start
            while i < n and text[i] not in "\r\n":
                i += 1
            out.append("[REDACTED]")
            pos = i
            continue
        if text.startswith("[REDACTED]", val_start):
            out.append("[REDACTED]")
            pos = val_start + 10
            continue
        if ch in "\r\n" or (ch == "\\" and val_start + 1 < n and text[val_start + 1] in "\r\n"):
            base_ind = _line_indent(text, m.start())
            start_i = val_start + (1 if ch == "\\" else 0)
            i, consumed = _consume_indented_lines(text, start_i, base_ind, n)
            if consumed:
                out.append("[REDACTED]" + ("\n" * text[val_start:i].count("\n")))
                pos = i
            else:
                pos = val_start
            continue
        if text[val_start : val_start + 3] in ('"""', "'''"):
            tq = text[val_start : val_start + 3]
            end_tq = text.find(tq, val_start + 3)
            i = (end_tq + 3) if end_tq != -1 else n
            out.append(f"{tq}[REDACTED]{tq}" + ("\n" * text[val_start:i].count("\n")))
            pos = i
            continue
        if ch == "(":
            j = val_start + 1
            depth = 1
            while j < n and depth > 0:
                if text[j : j + 3] in ('"""', "'''"):
                    tq_in = text[j : j + 3]
                    etq = text.find(tq_in, j + 3)
                    j = (etq + 3) if etq != -1 else n
                    continue
                if text[j] in ("'", '"'):
                    j, _ = _scan_one_quoted(text, j, n)
                    continue
                if text[j] == "(":
                    depth += 1
                elif text[j] == ")":
                    depth -= 1
                j += 1
            if depth == 0:
                out.append("([REDACTED])" + ("\n" * text[val_start:j].count("\n")))
                pos = j
                continue
        if ch in ("'", '"') or (ch == "\\" and val_start + 1 < n and text[val_start + 1] == '"'):
            i, q_tok = _scan_one_quoted(text, val_start, n)
            # Consume backslash/plus-continued multiline quoted concatenations ("a" \\\n "b")
            while i < n:
                k = i
                while k < n and text[k] in " \t":
                    k += 1
                if k < n and text[k] == "+":
                    k += 1
                    while k < n and text[k] in " \t":
                        k += 1
                if k < n and text[k] == "\\" and k + 1 < n and text[k + 1] in "\r\n":
                    k += 3 if text[k + 1 : k + 3] == "\r\n" else 2
                    while k < n and text[k] in " \t":
                        k += 1
                    if k < n and text[k : k + 3] in ('"""', "'''"):
                        tq2 = text[k : k + 3]
                        etq2 = text.find(tq2, k + 3)
                        i = (etq2 + 3) if etq2 != -1 else n
                        continue
                    if k < n and text[k] in ("'", '"'):
                        i, _ = _scan_one_quoted(text, k, n)
                        continue
                break
            out.append(f"{q_tok}[REDACTED]{q_tok}" + ("\n" * text[val_start:i].count("\n")))
            pos = i
        else:
            i = val_start
            while i < n and text[i] not in " \t\r\n\"',;}])":
                i += 1
            raw_tok = text[val_start:i]
            tok_l = raw_tok.lower()
            if YAML_BLOCK_RE.fullmatch(raw_tok):
                eol_y = i
                while eol_y < n and text[eol_y] in " \t":
                    eol_y += 1
                if eol_y < n and text[eol_y] in "\r\n#":
                    while eol_y < n and text[eol_y] not in "\r\n":
                        eol_y += 1
                    base_ind = _line_indent(text, m.start())
                    i_end, consumed_y = _consume_indented_lines(text, eol_y, base_ind, n)
                    if consumed_y:
                        i = i_end
            elif tok_l in AUTH_SCHEMES and i < n and text[i] in " \t":
                j = i
                while j < n and text[j] in " \t":
                    j += 1
                while j < n and text[j] not in " \t\r\n\"',;}])":
                    j += 1
                i = j
            out.append("[REDACTED]" + ("\n" * text[val_start:i].count("\n")))
            pos = i
    out.append(text[pos:])
    return "".join(out)

def redact(text):
    if not isinstance(text, str):
        return ""
    s = clean_utf8(text)
    for rx, rep in SECRET_RES:
        s = rx.sub(rep, s)
    return redact_kv_values(s)

def redact_opt(val):
    return redact(val) if isinstance(val, str) else val

def check_ancestors_no_symlink(raw_path):
    p = pathlib.Path(os.path.abspath(str(raw_path)))
    for anc in (p, *p.parents):
        if str(anc) in SYSTEM_SYMLINKS:
            continue
        if anc.is_symlink():
            raise ValueError(f"Symlink ancestor rejected: {anc}")
    return p

def within_root(trusted_root, target):
    return os.path.commonpath([str(trusted_root), str(target.resolve())]) == str(trusted_root)

def safe_read_file(base_trusted, rel_path, max_bytes=MAX_FILE_BYTES, *, check_sensitive=False):
    p = pathlib.Path(rel_path)
    if p.is_absolute() or ".." in p.parts:
        raise ValueError(f"Unsafe relative path: {rel_path}")
    cur = base_trusted
    for part in p.parts:
        if check_sensitive and (part == ".git" or SENSITIVE_NAME_RE.search(part)):
            raise ValueError(f"Sensitive path rejected: {rel_path}")
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"Symlink rejected: {rel_path}")
    if not cur.is_file() or not within_root(base_trusted, cur):
        raise ValueError(f"File not found inside root: {rel_path}")
    sz = cur.stat().st_size
    if sz > max_bytes:
        raise ValueError(f"File exceeds size cap ({max_bytes}B): {rel_path}")
    return cur.read_text(encoding="utf-8", errors="replace")

def ensure_safe_subpath(trusted_root, *parts, create_dirs=False):
    cur = trusted_root
    for idx, part in enumerate(parts):
        if part in ("", ".", "..") or "/" in part or "\\" in part:
            raise ValueError(f"Unsafe path segment: {part!r}")
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"Symlink rejected: {cur}")
        if not within_root(trusted_root, cur):
            raise ValueError(f"Path escapes root: {cur}")
        is_last = idx == len(parts) - 1
        if create_dirs and not is_last and not cur.exists():
            cur.mkdir()
        if cur.exists() and not within_root(trusted_root, cur):
            raise ValueError(f"Path escapes root: {cur}")
    return cur

_tmp_seq = 0
def safe_write_json(trusted_root, obj, *parts, max_bytes=MAX_SHARD_JSON_BYTES):
    global _tmp_seq
    try:
        dest = ensure_safe_subpath(trusted_root, *parts, create_dirs=True)
        try:
            st = os.lstat(str(dest))
            if not stat.S_ISREG(st.st_mode):
                raise ValueError(f"Refused unsafe write target (non-regular): {dest}")
            if st.st_nlink > 1:
                raise ValueError(f"Refused hard-linked write target (nlink={st.st_nlink}): {dest}")
        except FileNotFoundError:
            pass
        payload = (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        if len(payload) > max_bytes:
            raise ValueError(f"Serialized JSON exceeds byte cap ({len(payload)}B > {max_bytes}B)")
        tmp_path = None
        fd = None
        for _ in range(100):
            _tmp_seq += 1
            cand = dest.parent / f".alla-tmp-{os.getpid()}-{_tmp_seq}.json"
            try:
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                fd = os.open(str(cand), flags, 0o644)
                tmp_path = cand
                break
            except FileExistsError:
                continue
        if fd is None or tmp_path is None:
            raise ValueError("Unable to allocate atomic temp file")
        try:
            fh = os.fdopen(fd, "wb")
            fd = None
            with fh:
                fh.write(payload)
                fh.flush()
            os.replace(str(tmp_path), str(dest))
            tmp_path = None
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if tmp_path is not None:
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
        return str(dest.relative_to(trusted_root))
    except (ValueError, OSError) as exc:
        fail(f"write error ({'/'.join(parts)}): {exc}")

def quote_in_source(quote, source_text):
    norm = lambda s: re.sub(r"\s+", " ", s).strip()
    src = norm(source_text)
    parts = [p.strip() for p in re.split(r"…|\.\.\.", norm(quote)) if p.strip()]
    pos = 0
    for part in parts:
        idx = src.find(part, pos)
        if idx == -1:
            return False
        pos = idx + len(part)
    return bool(parts)

def _parse_line_range(spec):
    m = LINE_RANGE_SPEC_RE.fullmatch(spec.strip())
    if not m:
        return None
    s_ln = int(m.group(1))
    e_ln = int(m.group(2)) if m.group(2) is not None else s_ln
    return (s_ln, e_ln)

def extract_code_ref(src_ref):
    if not isinstance(src_ref, str):
        return ("", None)
    s = src_ref.strip()
    lr = None
    if "·" in s:
        left, right = s.rsplit("·", 1)
        lr_p = _parse_line_range(right.strip())
        if lr_p is not None:
            lr = lr_p
            s = left.strip()
    m_par = re.search(r"\s+\(([^()]+)\)\s*$", s)
    if m_par and lr is None:
        lr_p = _parse_line_range(m_par.group(1).strip())
        if lr_p is not None:
            lr = lr_p
            s = s[: m_par.start()].strip()
    m_frag = re.search(r"#([^\s/]+)$", s)
    if m_frag:
        frag = m_frag.group(1)
        m_fl = re.fullmatch(r"L(\d{1,9})(?:[-–]L?(\d{1,9}))?", frag, re.I)
        if m_fl:
            if lr is None:
                s_ln = int(m_fl.group(1))
                e_ln = int(m_fl.group(2)) if m_fl.group(2) is not None else s_ln
                lr = (s_ln, e_ln)
            s = s[: m_frag.start()].strip()
        elif re.match(r"L\d", frag, re.I):
            return ("", None)
        else:
            s = s[: m_frag.start()].strip()
    m_col = re.search(r":(\d{1,9})(?:[-–](\d{1,9}))?$", s)
    if m_col and lr is None:
        s_ln = int(m_col.group(1))
        e_ln = int(m_col.group(2)) if m_col.group(2) is not None else s_ln
        lr = (s_ln, e_ln)
        s = s[: m_col.start()].strip()
    s = s.replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    return (s, lr)

def extract_att_ref(sref):
    s = str(sref or "").strip()
    m_p = re.match(r"^(evidence/attachments/[A-Za-z0-9_.-]+/[^\s·:(]+)(.*)$", s)
    if m_p:
        path_v = m_p.group(1).lower()
        tail = m_p.group(2).strip()
        if not tail:
            return ("path", path_v, None)
        if tail.startswith("·"):
            lr = _parse_line_range(tail[1:].strip())
            return ("path", path_v, lr) if lr is not None else ("malformed", "", None)
        if tail.startswith("(") and tail.endswith(")"):
            lr = _parse_line_range(tail[1:-1].strip())
            return ("path", path_v, lr) if lr is not None else ("malformed", "", None)
        m_c = re.fullmatch(r":(\d{1,9})(?:[-–](\d{1,9}))?", tail)
        if m_c:
            s_ln = int(m_c.group(1))
            e_ln = int(m_c.group(2)) if m_c.group(2) is not None else s_ln
            return ("path", path_v, (s_ln, e_ln))
        return ("malformed", "", None)
    m_a = re.match(r"(?i)^(?:attachment|вложение)\s+(.+)$", s)
    if not m_a:
        return (None, "", None)
    body = m_a.group(1).strip()
    lr = None
    if "·" in body:
        left, right = body.rsplit("·", 1)
        lr = _parse_line_range(right.strip())
        if lr is None:
            return ("malformed", "", None)
        body = left.strip()
    else:
        m_par = re.search(r"\s+\(([^()]+)\)\s*$", body)
        if m_par:
            lr_p = _parse_line_range(m_par.group(1).strip())
            if lr_p is not None:
                lr = lr_p
                body = body[: m_par.start()].strip()
        if lr is None:
            m_col = re.search(r":(\d{1,9})(?:[-–](\d{1,9}))?$", body)
            if m_col:
                s_ln = int(m_col.group(1))
                e_ln = int(m_col.group(2)) if m_col.group(2) is not None else s_ln
                lr = (s_ln, e_ln)
                body = body[: m_col.start()].strip()
    body = body.strip().strip("\"'`")
    return ("name", body.lower(), lr) if body else ("malformed", "", None)

def fold_app_logs_status(calls):
    if not isinstance(calls, list) or not calls:
        return "not_needed"
    statuses = [c.get("status") for c in calls if isinstance(c, dict) and isinstance(c.get("status"), str)]
    if not statuses:
        return "not_needed"
    if "matched" in statuses:
        return "matched"
    for cand in APP_LOGS_ORDER:
        if cand in statuses:
            return cand
    return "not_needed"

def clean_origin(url_val):
    if not isinstance(url_val, str) or not url_val.strip():
        return None
    s = url_val.strip().rstrip("/")
    if not s.startswith(("http://", "https://")):
        return None
    parts = s.split("/", 3)
    if len(parts) < 3 or "@" in parts[2]:
        return None
    m = URL_ORIGIN_RE.match(s)
    if not m:
        return None
    orig = m.group(1)
    host_port = orig.split("://", 1)[1]
    if ":" in host_port:
        port_s = host_port.rsplit(":", 1)[1]
        if not port_s.isdigit() or not (1 <= int(port_s) <= 65535):
            return None
    return orig

def tok_in(tok, text):
    return bool(re.search(rf"(?<![A-Za-z0-9_-])(?<![A-Za-z0-9_.]\.){re.escape(tok)}(?![A-Za-z0-9_-])(?!\.[A-Za-z0-9_.])", text))

def has_nonempty_reason(line, tokens):
    rem = line
    for t in tokens:
        rem = re.sub(rf"(?<![A-Za-z0-9_-])(?<![A-Za-z0-9_.]\.){re.escape(t)}(?![A-Za-z0-9_-])(?!\.[A-Za-z0-9_.])", " ", rem)
    rem = BARE_REF_ID_RE.sub(" ", rem)
    rem = LIM_WRAPPER_WORD_RE.sub(" ", rem)
    alnum = [ch.lower() for ch in rem if ch.isalnum()]
    return len(alnum) >= 4 and len(set(alnum)) >= 3

# Parse CLI args
pos_args = []
base_url_arg = None
shard_threshold = 100
cli_limitations = []
limitations_file = None
details_override = None
diagnosis_override = None
i = 1
while i < len(sys.argv):
    a = sys.argv[i]
    if a == "--base-url":
        if i + 1 >= len(sys.argv):
            fail("missing value for --base-url", 2)
        base_url_arg = sys.argv[i + 1].strip().rstrip("/")
        if not ORIGIN_RE.fullmatch(base_url_arg) or clean_origin(base_url_arg) != base_url_arg:
            fail("invalid --base-url (expected http(s)://host[:port] without credentials or path)", 2)
        i += 2
    elif a == "--shard-threshold":
        if i + 1 >= len(sys.argv):
            fail("missing value for --shard-threshold", 2)
        try:
            shard_threshold = int(sys.argv[i + 1])
            if shard_threshold < 1:
                raise ValueError("non-positive")
        except Exception:
            fail("invalid --shard-threshold (must be int >= 1)", 2)
        i += 2
    elif a == "--limitation":
        if i + 1 >= len(sys.argv):
            fail("missing value for --limitation", 2)
        if sys.argv[i + 1].strip():
            cli_limitations.append(redact(sys.argv[i + 1].strip()))
        i += 2
    elif a == "--limitations-file":
        if i + 1 >= len(sys.argv):
            fail("missing value for --limitations-file", 2)
        limitations_file = sys.argv[i + 1]
        i += 2
    elif a == "--details-status":
        if i + 1 >= len(sys.argv) or sys.argv[i + 1] not in COMP_RANK:
            fail("invalid --details-status (expected complete|partial|unavailable)", 2)
        details_override = sys.argv[i + 1]
        i += 2
    elif a == "--diagnosis-status":
        if i + 1 >= len(sys.argv) or sys.argv[i + 1] not in COMP_RANK:
            fail("invalid --diagnosis-status (expected complete|partial|unavailable)", 2)
        diagnosis_override = sys.argv[i + 1]
        i += 2
    elif a.startswith("--"):
        fail(f"unknown flag: {redact(a.split('=', 1)[0])}", 2)
    else:
        pos_args.append(a)
        i += 1

if len(pos_args) < 1 or len(pos_args) > 2:
    fail("usage: <run_dir> [repo_root] [--base-url URL] [--shard-threshold N] [--limitation TEXT] ...", 2)

try:
    run_dir_p = check_ancestors_no_symlink(pos_args[0])
    if not run_dir_p.is_dir():
        fail(f"invalid run_dir: {pos_args[0]}", 2)
    trusted_run = run_dir_p.resolve()
    trusted_repo = None
    if len(pos_args) == 2 and pos_args[1] != "-":
        repo_p = check_ancestors_no_symlink(pos_args[1])
        if not repo_p.is_dir():
            fail(f"invalid repo_root: {pos_args[1]}", 2)
        trusted_repo = repo_p.resolve()
except ValueError as exc:
    fail(str(exc), 2)

if limitations_file is not None:
    try:
        lf_raw = pathlib.Path(limitations_file)
        if lf_raw.is_absolute():
            lf_checked = check_ancestors_no_symlink(limitations_file)
            if not within_root(trusted_run, lf_checked):
                fail(f"--limitations-file must stay inside run_dir: {limitations_file}", 2)
            rel_lf = str(lf_checked.resolve().relative_to(trusted_run))
        else:
            rel_lf = limitations_file
        lf_data = json.loads(safe_read_file(trusted_run, rel_lf, MAX_SOURCE_BYTES, check_sensitive=True))
        if not isinstance(lf_data, list) or not all(isinstance(x, str) for x in lf_data):
            fail("limitations file must be a JSON array of strings", 2)
        cli_limitations.extend(redact(x.strip()) for x in lf_data if x.strip())
    except Exception as exc:
        fail(f"limitations file error: {exc}", 2)

# 1. Load manifest.json and inventory/summary.json
try:
    manifest = json.loads(safe_read_file(trusted_run, "manifest.json"))
except Exception as exc:
    fail(f"manifest.json error: {exc}")
if not isinstance(manifest, dict):
    fail("manifest.json must be a JSON object")
run_id = manifest.get("run_id")
if not isinstance(run_id, str) or not SAFE_ID_RE.fullmatch(run_id):
    fail(f"invalid manifest.run_id: {run_id!r}")
m_scope = manifest.get("scope") if isinstance(manifest.get("scope"), dict) else {}
m_pl = manifest.get("pagination_ledger") if isinstance(manifest.get("pagination_ledger"), dict) else {}
launch_id = m_scope.get("launch_id")
project_id = m_scope.get("project_id")
col_scope = m_scope.get("collection_scope")
if not isinstance(launch_id, str) or not SAFE_ID_RE.fullmatch(launch_id):
    fail(f"invalid manifest.scope.launch_id: {launch_id!r}")
if project_id is not None and (not isinstance(project_id, str) or not SAFE_ID_RE.fullmatch(project_id)):
    fail(f"invalid manifest.scope.project_id: {project_id!r}")
if col_scope not in ("full_launch", "active_failures", "partial"):
    fail(f"manifest.scope.collection_scope must be finalized (not {col_scope!r})")
inv_comp = m_pl.get("completeness")
if inv_comp not in COMP_RANK:
    fail(f"manifest.pagination_ledger.completeness must be finalized (not {inv_comp!r})")
if m_pl.get("stopped_reason") in (None, "pending"):
    fail("manifest.pagination_ledger.stopped_reason cannot be 'pending'")

try:
    inv = json.loads(safe_read_file(trusted_run, "inventory/summary.json"))
except Exception as exc:
    fail(f"inventory/summary.json error (mandatory for Recipe 5): {exc}")
if not isinstance(inv, dict):
    fail("inventory/summary.json must be a JSON object")
inv_counts = inv.get("counts") if isinstance(inv.get("counts"), dict) else {}
unique_results = inv.get("unique_results")
if type(unique_results) is not int or unique_results < 0:
    fail(f"inventory/summary.json invalid unique_results: {unique_results!r}")
if m_pl.get("unique_results") != unique_results:
    fail(f"manifest.pagination_ledger.unique_results ({m_pl.get('unique_results')}) != inventory ({unique_results})")
active_failures = inv_counts.get("active_failures")
if type(active_failures) is not int or active_failures < 0:
    fail(f"inventory/summary.json invalid counts.active_failures: {active_failures!r}")
active_ids_inv = inv.get("active_result_ids")
if not isinstance(active_ids_inv, list) or len(active_ids_inv) != active_failures:
    fail("inventory/summary.json active_result_ids missing or length mismatch with active_failures")
active_ids_inv = [str(x) for x in active_ids_inv]
if len(set(active_ids_inv)) != len(active_ids_inv):
    fail("inventory/summary.json contains duplicate active_result_ids")

# 2. Load fingerprints/active.json
fp_map = {}
fp_path = trusted_run / "fingerprints" / "active.json"
if active_failures > 0 or fp_path.exists() or fp_path.is_symlink():
    try:
        fps_raw = json.loads(safe_read_file(trusted_run, "fingerprints/active.json", MAX_FP_BYTES))
    except Exception as exc:
        fail(f"fingerprints/active.json error: {exc}")
    if not isinstance(fps_raw, list):
        fail("fingerprints/active.json must be a JSON list")
    for idx_f, fp in enumerate(fps_raw):
        if not isinstance(fp, dict):
            fail(f"fingerprints/active.json[{idx_f}] must be an object")
        frid = fp.get("result_id")
        if not isinstance(frid, str) or not SAFE_ID_RE.fullmatch(frid):
            fail(f"fingerprints/active.json[{idx_f}] invalid result_id: {frid!r}")
        if frid in fp_map:
            fail(f"fingerprints/active.json duplicate result_id: {frid}")
        if fp.get("status") not in FAIL_STATUS_ENUM:
            fail(f"fingerprints/active.json[{frid}] invalid status: {fp.get('status')!r}")
        fp_map[frid] = fp
if set(fp_map) != set(active_ids_inv):
    fail(f"fingerprints/active.json IDs ({len(fp_map)}) != inventory active_result_ids ({len(active_ids_inv)})")

# 3. Resolve scope & strict single trusted origin policy
m_lurl = m_scope.get("launch_url")
if base_url_arg is not None:
    expected_lurl = f"{base_url_arg}/launch/{launch_id}"
    allowed_lurls = {expected_lurl}
    if project_id is not None:
        allowed_lurls.add(f"{base_url_arg}/project/{project_id}/launches/{launch_id}")
        allowed_lurls.add(f"{base_url_arg}/project/{project_id}/launch/{launch_id}")
    m_lurl_norm = None
    if m_lurl is not None:
        m_lurl_norm = m_lurl[:-1] if isinstance(m_lurl, str) and m_lurl.endswith("/") else m_lurl
        if not isinstance(m_lurl_norm, str) or clean_origin(m_lurl_norm) != base_url_arg or m_lurl_norm not in allowed_lurls:
            fail("manifest.scope.launch_url conflicts with trusted --base-url or expected launch/project path")
    trusted_origin = base_url_arg
    launch_url = m_lurl_norm if m_lurl_norm is not None else expected_lurl
else:
    if m_lurl is not None:
        fail("manifest.scope.launch_url cannot be trusted without explicit --base-url; pass --base-url <origin> or set launch_url=null")
    trusted_origin = None
    launch_url = None

launch_meta = inv.get("launch_metadata") if isinstance(inv.get("launch_metadata"), dict) else {}
l0_meta_ok = not (launch_meta.get("launch_identity_conflict") is True or launch_meta.get("project_identity_mismatch") is True)
def pick_scope_val(key, default=None):
    if key in m_scope and m_scope[key] is not None:
        return m_scope[key]
    if l0_meta_ok and key in launch_meta and launch_meta[key] is not None:
        return launch_meta[key]
    return default

scope_obj = {
    "project_id": project_id,
    "launch_id": launch_id,
    "launch_name": redact_opt(pick_scope_val("launch_name")),
    "launch_url": launch_url,
    "launch_closed": pick_scope_val("launch_closed"),
    "launch_created_at": pick_scope_val("launch_created_at"),
    "collection_scope": col_scope,
    "repo_revision": m_scope["repo_revision"] if "repo_revision" in m_scope else None,
    "repo_dirty": m_scope["repo_dirty"] if "repo_dirty" in m_scope else None,
    "launch_revision": m_scope["launch_revision"] if "launch_revision" in m_scope else pick_scope_val("launch_revision"),
    "revision_match": m_scope["revision_match"] if "revision_match" in m_scope else "unknown",
}

# 4. Load active problems/P*.json (excluding manifest.retired_problem_ids) & diagnoses/P*.json
retired_pids = set(manifest.get("retired_problem_ids") or [])
prob_dir = trusted_run / "problems"
if prob_dir.is_symlink():
    fail("problems directory is a symlink")
diag_dir = trusted_run / "diagnoses"
if diag_dir.is_symlink():
    fail("diagnoses directory is a symlink")

problem_files = []
if prob_dir.is_dir():
    for entry in prob_dir.iterdir():
        if entry.is_dir():
            continue
        if not re.fullmatch(r"P[0-9]{3,}\.json", entry.name):
            continue
        if entry.is_symlink():
            fail(f"problems/{entry.name} is a symlink")
        pid_f = entry.stem
        if pid_f in retired_pids:
            continue
        problem_files.append((int(pid_f[1:]), pid_f, entry.name))
problem_files.sort()

if active_failures > 0 and not problem_files:
    fail("active_failures > 0 but no active problems/P*.json found")

# Helper: strictly provenance-bound & redacted source_text resolution for evidence/<EID>.json
raw_ev_cache = {}
def load_raw_snaps_for_rid(rid):
    if rid in raw_ev_cache:
        return raw_ev_cache[rid]
    snaps = []
    att_recs = []
    seen_att_p = set()
    had_raw_file = False
    raw_dir = trusted_run / "evidence" / "raw"
    if raw_dir.is_dir() and not raw_dir.is_symlink():
        cand_files = []
        for lvl in ("L3", "L2", "L1", "L0"):
            cand_files.append((f"{rid}-{lvl}.json", lvl))
            for v in range(2, 10):
                cand_files.append((f"{rid}-{lvl}-v{v}.json", lvl))
        for cn, lvl in cand_files:
            cf = raw_dir / cn
            if cf.is_file() and not cf.is_symlink():
                had_raw_file = True
                try:
                    sn = json.loads(safe_read_file(trusted_run, f"evidence/raw/{cn}"))
                    if isinstance(sn, dict) and str(sn.get("result_id")) == rid:
                        sn_lvl = str(sn.get("acquisition_level") or lvl).upper()
                        snaps.append((cn, lvl, sn_lvl, sn))
                        for a in (sn.get("all_attachments") if isinstance(sn.get("all_attachments"), list) else []):
                            sv = a.get("saved_to") if isinstance(a, dict) else None
                            if isinstance(sv, str) and sv.startswith(f"evidence/attachments/{rid}/") and sv not in seen_att_p:
                                seen_att_p.add(sv)
                                att_recs.append({"name": str(a.get("name") or "").strip(), "saved_to": sv})
                except Exception:
                    pass
        for pn in range(1, 100):
            pmn = f"{rid}-saved-pass-{pn}.json"
            pmf = raw_dir / pmn
            if pmf.is_file() and not pmf.is_symlink():
                try:
                    pm = json.loads(safe_read_file(trusted_run, f"evidence/raw/{pmn}"))
                    if isinstance(pm, dict) and str(pm.get("result_id")) == rid:
                        for lk, pk in (("saved", "saved_to"), ("skipped_existing", "existing_path")):
                            for e_p in (pm.get(lk) if isinstance(pm.get(lk), list) else []):
                                if not isinstance(e_p, dict) or (lk == "skipped_existing" and e_p.get("same_content") is not True):
                                    continue
                                sv = e_p.get(pk)
                                if isinstance(sv, str) and sv.startswith(f"evidence/attachments/{rid}/") and sv not in seen_att_p:
                                    seen_att_p.add(sv)
                                    att_recs.append({"name": str(e_p.get("name") or "").strip(), "saved_to": sv})
                except Exception:
                    pass
    raw_ev_cache[rid] = (snaps, att_recs, had_raw_file)
    return snaps, att_recs, had_raw_file

def _snap_fits_bytes(eid, rid, sref, src_txt):
    probe = json.dumps({"evidence_id": eid, "result_id": rid, "source_ref": sref, "source_text": src_txt}, ensure_ascii=False, indent=2) + "\n"
    return len(probe.encode("utf-8")) <= MAX_EVIDENCE_SNAP_BYTES

def clip_source_window(text, quote, *, max_chars=MAX_GENERAL_SNAP_CHARS, pad_lines=25, always_minimize=False):
    lines = text.splitlines()
    parts = [p.strip() for p in re.split(r"…|\.\.\.", re.sub(r"\s+", " ", quote).strip()) if p.strip()]
    if not parts or not lines:
        return None
    if (not always_minimize) and len(text) <= max_chars and len(text.encode("utf-8")) <= MAX_EVIDENCE_SNAP_BYTES - 4096:
        return text if quote_in_source(quote, text) else None
    # Map whitespace-normalized line spans so multiline citations resolve accurately!
    spans = []
    chunks = []
    cur_c = 0
    for idx_l, raw_ln in enumerate(lines):
        nl = re.sub(r"\s+", " ", raw_ln).strip()
        if not nl:
            continue
        if chunks:
            chunks.append(" ")
            cur_c += 1
        st_c = cur_c
        chunks.append(nl)
        cur_c += len(nl)
        spans.append((st_c, cur_c, idx_l))
    full_norm = "".join(chunks)
    pos = 0
    hit_s, hit_e = None, None
    for part in parts:
        hc = full_norm.find(part, pos)
        if hc == -1:
            hit_s = None
            break
        ec = hc + len(part)
        for st_c, en_c, l_idx in spans:
            if en_c > hc and st_c < ec:
                if hit_s is None:
                    hit_s = l_idx
                hit_e = l_idx
        pos = ec
    if hit_s is not None and hit_e is not None:
        for cur_pad in (pad_lines, min(pad_lines, 5), 1, 0):
            win = "\n".join(lines[max(0, hit_s - cur_pad) : min(len(lines), hit_e + cur_pad + 1)]) + "\n"
            if len(win) <= max_chars and len(win.encode("utf-8")) <= MAX_EVIDENCE_SNAP_BYTES - 4096 and quote_in_source(quote, win):
                return win
        # Fallback for oversized physical lines (> max_chars): whitespace-tolerant regex match inside matched slice!
        slice_txt = "\n".join(lines[hit_s : hit_e + 1])
        pat0 = r"\s+".join(re.escape(w) for w in parts[0].split())
        pat_l = r"\s+".join(re.escape(w) for w in parts[-1].split())
        m0 = re.search(pat0, slice_txt)
        if m0:
            m1 = re.search(pat_l, slice_txt[m0.start():])
            if m1:
                raw_s = m0.start()
                raw_e = m0.start() + m1.end()
                for pad_c in (2048, 512, 128, 32, 0):
                    c_win = slice_txt[max(0, raw_s - pad_c) : min(len(slice_txt), raw_e + pad_c)]
                    if len(c_win) <= max_chars and len(c_win.encode("utf-8")) <= MAX_EVIDENCE_SNAP_BYTES - 4096 and quote_in_source(quote, c_win):
                        return c_win
    p0, p_last = parts[0], parts[-1]
    pos0 = text.find(p0)
    if pos0 != -1:
        pos1 = text.find(p_last, pos0)
        end_p = (pos1 + len(p_last)) if pos1 != -1 else (pos0 + len(p0))
        for pad_c in (2048, 512, 128, 0):
            c_win = text[max(0, pos0 - pad_c) : min(len(text), end_p + pad_c)]
            if len(c_win) <= max_chars and len(c_win.encode("utf-8")) <= MAX_EVIDENCE_SNAP_BYTES - 4096 and quote_in_source(quote, c_win):
                return c_win
    return None

def _slice_lines(text, lr):
    if lr is None:
        return text
    lines = text.splitlines()
    s_ln, e_ln = lr
    if s_ln < 1 or e_ln < s_ln or e_ln > len(lines):
        return None
    return "\n".join(lines[s_ln - 1 : e_ln]) + "\n"

def load_presaved_snap(eid, rid, sref, quote, local_eids):
    ev_cur = trusted_run / "evidence" / f"{eid}.json"
    if ev_cur.is_file() and not ev_cur.is_symlink():
        try:
            raw_ev_bytes = ev_cur.stat().st_size
            raw_ev_str = safe_read_file(trusted_run, f"evidence/{eid}.json")
            sn = json.loads(raw_ev_str)
            if isinstance(sn, dict) and sn.get("evidence_id") == eid and sn.get("result_id") == rid and sn.get("source_ref") == sref:
                stxt = sn.get("source_text")
                if isinstance(stxt, str):
                    red_st = redact(stxt)
                    cw = clip_source_window(red_st, quote)
                    if cw is not None and _snap_fits_bytes(eid, rid, sref, cw):
                        exact_4_keys = (set(sn.keys()) == {"evidence_id", "result_id", "source_ref", "source_text"})
                        need_rw = (cw != stxt) or (not exact_4_keys) or (raw_ev_bytes > MAX_EVIDENCE_SNAP_BYTES)
                        return cw, need_rw
        except Exception:
            pass
    for lid in local_eids:
        if lid != eid and isinstance(lid, str) and SAFE_ID_RE.fullmatch(lid):
            lf = trusted_run / "evidence" / f"{lid}.json"
            if lf.is_file() and not lf.is_symlink():
                try:
                    sn = json.loads(safe_read_file(trusted_run, f"evidence/{lid}.json"))
                    if isinstance(sn, dict) and sn.get("result_id") == rid and sn.get("source_ref") == sref:
                        stxt = sn.get("source_text")
                        if isinstance(stxt, str):
                            red_st = redact(stxt)
                            cw = clip_source_window(red_st, quote)
                            if cw is not None and _snap_fits_bytes(eid, rid, sref, cw):
                                return cw, True
                except Exception:
                    pass
    return None, False

def resolve_source_text(ev_obj, local_eids):
    eid = ev_obj["evidence_id"]
    rid = ev_obj["result_id"]
    stype = ev_obj["source_type"]
    sref = ev_obj["source_ref"]
    quote = ev_obj["quote"]

    # Strict provenance dispatch by source_type and source_ref (no cross-source fallback!)
    if stype == "autotest_code":
        if trusted_repo is None:
            return None, False
        rel_code, code_lr = extract_code_ref(sref)
        if not rel_code:
            return None, False
        try:
            raw_txt = safe_read_file(trusted_repo, rel_code, MAX_SOURCE_BYTES, check_sensitive=True)
        except Exception:
            return None, False
        red_txt = redact(raw_txt)
        scoped = _slice_lines(red_txt, code_lr)
        if scoped is None or not quote_in_source(quote, scoped):
            return None, False
        cw = clip_source_window(scoped, quote, max_chars=MAX_CODE_SNAP_CHARS, pad_lines=10, always_minimize=True)
        if cw is not None and _snap_fits_bytes(eid, rid, sref, cw):
            return cw, True
        return None, False

    if stype == "screenshot_visible_text":
        return load_presaved_snap(eid, rid, sref, quote, local_eids)

    snaps, att_recs, had_raw_file = load_raw_snaps_for_rid(rid)

    if stype in ("application_log", "testops_log", "http_exchange"):
        ref_k, ref_v, ref_lr = extract_att_ref(sref)
        if ref_k == "malformed":
            return None, False
        if ref_k in ("path", "name"):
            matched_atts = []
            for ar in att_recs:
                rel_l = ar["saved_to"].lower()
                base_l = pathlib.Path(ar["saved_to"]).name.lower()
                nm_l = ar["name"].lower()
                if (ref_k == "path" and ref_v == rel_l) or (ref_k == "name" and ref_v in (rel_l, base_l, nm_l)):
                    matched_atts.append(ar)
            for ar in matched_atts:
                try:
                    raw_att = safe_read_file(trusted_run, ar["saved_to"], MAX_FILE_BYTES, check_sensitive=True)
                except Exception:
                    continue
                red_att = redact(raw_att)
                scoped = _slice_lines(red_att, ref_lr)
                if scoped is None or not quote_in_source(quote, scoped):
                    continue
                cw = clip_source_window(scoped, quote)
                if cw is not None and _snap_fits_bytes(eid, rid, sref, cw):
                    return cw, True
            return None, False
        return load_presaved_snap(eid, rid, sref, quote, local_eids)

    if stype in ("status_message", "stack_trace", "step_error"):
        sref_s = sref.strip()
        sref_l = sref_s.lower()
        if CONTRADICTORY_RAW_REF_RE.search(sref_s):
            return None, False
        if (stype == "status_message" and ("statusdetails.trace" in sref_l or "failed_step_trace" in sref_l)) or (stype == "stack_trace" and ("statusdetails.message" in sref_l or "failed_step_message" in sref_l)):
            return None, False
        m_rf = EXPLICIT_RAW_FILE_RE.search(sref_s)
        lvls_in_ref = {lv.upper() for lv in EXPLICIT_LVL_RE.findall(sref_s)}
        if len(lvls_in_ref) > 1:
            return None, False
        target_snaps = snaps
        if m_rf:
            req_rel = m_rf.group(1)
            target_snaps = [x for x in target_snaps if f"evidence/raw/{x[0]}" == req_rel]
            if lvls_in_ref:
                req_lvl = next(iter(lvls_in_ref))
                target_snaps = [x for x in target_snaps if x[1] == req_lvl and x[2] == req_lvl]
        elif lvls_in_ref:
            req_lvl = next(iter(lvls_in_ref))
            target_snaps = [x for x in target_snaps if x[1] == req_lvl and x[2] == req_lvl]
        if "failed_step_message" in sref_l:
            fields = ("failed_step_message",)
        elif "failed_step_trace" in sref_l:
            fields = ("failed_step_trace",)
        elif "secondary_failures" in sref_l:
            fields = ()
        elif "statusdetails.message" in sref_l:
            fields = ("message",)
        elif "statusdetails.trace" in sref_l:
            fields = ("trace",)
        elif stype == "status_message":
            fields = ("message", "failed_step_message") if "step" in sref_l else ("message",)
        elif stype == "stack_trace":
            fields = ("trace", "failed_step_trace")
        else:
            fields = ("failed_step_message", "failed_step_trace", "failed_step") + (("message", "trace") if "statusdetails" in sref_l else ())
        allow_sec = (stype == "step_error") and ("secondary_failures" in sref_l or not any(k in sref_l for k in ("statusdetails", "failed_step_message", "failed_step_trace")))
        for _, _, _, sn in target_snaps:
            for fk in fields:
                val = sn.get(fk)
                if isinstance(val, str) and val:
                    red_v = redact(val)
                    if quote_in_source(quote, red_v):
                        cw = clip_source_window(red_v, quote)
                        if cw is not None and _snap_fits_bytes(eid, rid, sref, cw):
                            return cw, True
            if allow_sec:
                for sf in (sn.get("secondary_failures") if isinstance(sn.get("secondary_failures"), list) else []):
                    if isinstance(sf, dict) and isinstance(sf.get("summary"), str):
                        red_sf = redact(sf["summary"])
                        if quote_in_source(quote, red_sf) and _snap_fits_bytes(eid, rid, sref, red_sf):
                            return red_sf, True
        if (not had_raw_file) and (not m_rf) and (not lvls_in_ref):
            return load_presaved_snap(eid, rid, sref, quote, local_eids)
        return None, False

    return None, False

# 5. Merge problems + diagnoses, validate contracts, remap evidence IDs deterministically
global_evidence = []
ev_by_id = {}
ev_dedup_map = {}
ev_local_aliases = {}
local_to_global_report = {}
assembled_problems = []
assigned_owner = {}
has_unresolved_remainder = False
diag_nmd_rids = {}

for _, pid, pfname in problem_files:
    try:
        prob = json.loads(safe_read_file(trusted_run, f"problems/{pfname}"))
    except Exception as exc:
        fail(f"problems/{pfname} error: {exc}")
    if not isinstance(prob, dict) or prob.get("problem_id") != pid:
        fail(f"problems/{pfname}: problem_id mismatch")
    gb_prob = prob.get("grouping_basis")
    if gb_prob not in GROUPING_ENUM:
        fail(f"problems/{pfname}: invalid grouping_basis {gb_prob!r}")
    m_ids = [str(x) for x in (prob.get("member_result_ids") or [])]
    pr_ids = [str(x) for x in (prob.get("provisional_result_ids") or [])]
    rep_ids = [str(x) for x in (prob.get("representative_result_ids") or [])]
    if len(m_ids) != len(set(m_ids)) or len(pr_ids) != len(set(pr_ids)):
        fail(f"{pid}: duplicate result_ids in member/provisional lists")
    if len(rep_ids) != len(set(rep_ids)):
        fail(f"{pid}: duplicate entries in representative_result_ids")
    if set(m_ids) & set(pr_ids):
        fail(f"{pid}: overlap between member_result_ids and provisional_result_ids")
    both_ids = set(m_ids) | set(pr_ids)
    if not both_ids:
        fail(f"{pid}: empty problem membership")
    if not set(rep_ids).issubset(both_ids):
        fail(f"{pid}: representative_result_ids not subset of problem members")
    for rid in both_ids:
        if rid not in fp_map:
            fail(f"{pid}: unknown active result_id {rid} (not in fingerprints/active.json)")
        if rid in assigned_owner:
            fail(f"result_id {rid} assigned to both {assigned_owner[rid][0]} and {pid}")
        assigned_owner[rid] = (pid, "member" if rid in set(m_ids) else "provisional")

    df_path = diag_dir / f"{pid}.json"
    if df_path.is_symlink():
        fail(f"diagnoses/{pid}.json is a symlink")
    if df_path.exists():
        if gb_prob == "unresolved_remainder" or prob.get("level") == "unresolved_bucket":
            fail(f"{pid}: unresolved_remainder/unresolved_bucket cluster cannot coexist with diagnoses/{pid}.json")
        try:
            diag = json.loads(safe_read_file(trusted_run, f"diagnoses/{pid}.json"))
        except Exception as exc:
            fail(f"diagnoses/{pid}.json error: {exc}")
        if not isinstance(diag, dict) or diag.get("problem_id") != pid or diag.get("schema_version") != "1.0":
            fail(f"diagnoses/{pid}.json: invalid object, schema_version, or problem_id mismatch")
        d_cat = diag.get("category")
        if d_cat not in CAT_ENUM:
            fail(f"diagnoses/{pid}.json: invalid category {d_cat!r}")
        if diag.get("consistency") not in CONS_ENUM:
            fail(f"diagnoses/{pid}.json: invalid consistency {diag.get('consistency')!r}")
        if diag.get("confidence") not in CONF_ENUM:
            fail(f"diagnoses/{pid}.json: invalid confidence {diag.get('confidence')!r}")
        if diag.get("suggested_next_action") not in NEXT_ACTION_ENUM:
            fail(f"diagnoses/{pid}.json: invalid suggested_next_action {diag.get('suggested_next_action')!r}")
        if not isinstance(diag.get("title"), str) or not diag["title"].strip():
            fail(f"diagnoses/{pid}.json: missing non-empty title")
        if not isinstance(diag.get("symptom"), str) or not diag["symptom"].strip():
            fail(f"diagnoses/{pid}.json: missing non-empty symptom")
        if "cause" not in diag:
            fail(f"diagnoses/{pid}.json: missing required key cause")
        if d_cat == "unknown":
            if diag["cause"] is not None:
                fail(f"diagnoses/{pid}.json: category=unknown requires cause=null")
            if not isinstance(diag.get("missing_evidence"), list) or not diag["missing_evidence"]:
                fail(f"diagnoses/{pid}.json: category=unknown requires non-empty missing_evidence")
        else:
            if not isinstance(diag["cause"], str) or not diag["cause"].strip():
                fail(f"diagnoses/{pid}.json: category={d_cat} requires non-empty cause")
        if not isinstance(diag.get("missing_evidence"), list) or not all(isinstance(x, str) and x.strip() for x in diag["missing_evidence"]):
            fail(f"diagnoses/{pid}.json: missing_evidence must be a list of non-empty strings")
        if not isinstance(diag.get("recommendations"), list) or not diag["recommendations"] or not all(isinstance(r, str) and r.strip() for r in diag["recommendations"]):
            fail(f"diagnoses/{pid}.json: recommendations must be non-empty list of strings")
        ins_rids = diag.get("inspected_result_ids")
        if not isinstance(ins_rids, list) or len(ins_rids) != len(set(ins_rids)):
            fail(f"diagnoses/{pid}.json: inspected_result_ids must be list of unique result_ids")
        if d_cat != "unknown" and not ins_rids:
            fail(f"diagnoses/{pid}.json: category={d_cat} requires non-empty inspected_result_ids")
        for ins_r in ins_rids:
            if not isinstance(ins_r, str) or ins_r not in both_ids:
                fail(f"diagnoses/{pid}.json: inspected_result_id {ins_r!r} does not belong to {pid}")

        local_to_global = {}
        prob_eids = []
        raw_evs = diag.get("evidence")
        if not isinstance(raw_evs, list):
            fail(f"diagnoses/{pid}.json: evidence must be a list")
        if d_cat != "unknown" and not raw_evs:
            fail(f"diagnoses/{pid}.json: category={d_cat} requires non-empty evidence")
        for ev_idx, ev in enumerate(raw_evs):
            if not isinstance(ev, dict):
                fail(f"diagnoses/{pid}.json: evidence[{ev_idx}] must be an object")
            loc_id = ev.get("evidence_id")
            ev_rid = ev.get("result_id")
            ev_stype = ev.get("source_type")
            ev_sref = ev.get("source_ref")
            ev_quote_raw = ev.get("quote")
            ev_corr = ev.get("correlation")
            if not isinstance(loc_id, str) or not loc_id.strip():
                fail(f"diagnoses/{pid}.json: evidence[{ev_idx}] missing evidence_id")
            if not isinstance(ev_rid, str) or ev_rid not in both_ids:
                fail(f"diagnoses/{pid}.json: evidence[{ev_idx}] result_id {ev_rid!r} does not belong to {pid}")
            if ev_stype not in SOURCE_TYPES:
                fail(f"diagnoses/{pid}.json: evidence[{ev_idx}] invalid source_type {ev_stype!r}")
            if not isinstance(ev_sref, str) or not ev_sref.strip():
                fail(f"diagnoses/{pid}.json: evidence[{ev_idx}] missing source_ref")
            if redact(ev_sref) != ev_sref:
                fail(f"diagnoses/{pid}.json: evidence[{ev_idx}] source_ref contains sensitive/unredacted secret pattern")
            if "note" in ev and ev["note"] is not None and not isinstance(ev["note"], str):
                fail(f"diagnoses/{pid}.json: evidence[{ev_idx}] note must be string or null")
            if not isinstance(ev_quote_raw, str):
                fail(f"diagnoses/{pid}.json: evidence[{ev_idx}] quote must be string")
            ev_quote = redact(ev_quote_raw)
            unred_ev_q = re.sub(r"\[REDACTED\]", "", ev_quote)
            if sum(ch.isalnum() for ch in unred_ev_q) < 8 or len(ev_quote) > 400:
                fail(f"diagnoses/{pid}.json: evidence[{ev_idx}] quote must have >=8 unredacted alnum chars and <=400 chars")
            if ev_corr not in CORR_RANK:
                fail(f"diagnoses/{pid}.json: evidence[{ev_idx}] invalid correlation {ev_corr!r}")
            if loc_id in local_to_global:
                fail(f"diagnoses/{pid}.json: duplicate local evidence_id {loc_id!r}")
            # Canonical deduplication key: (result_id, source_ref, quote); reject conflicting source_type!
            dkey = (ev_rid, ev_sref, ev_quote)
            if dkey in ev_dedup_map:
                geid = ev_dedup_map[dkey]
                existing_ev = ev_by_id[geid]
                if existing_ev["source_type"] != ev_stype:
                    fail(f"diagnoses/{pid}.json: conflicting source_type for duplicate evidence ({ev_rid}, {ev_sref!r}): {existing_ev['source_type']!r} vs {ev_stype!r}")
                if CORR_RANK[ev_corr] > CORR_RANK[existing_ev["correlation"]]:
                    existing_ev["correlation"] = ev_corr
                if (not isinstance(existing_ev.get("note"), str) or not existing_ev["note"].strip()) and isinstance(ev.get("note"), str) and ev["note"].strip():
                    existing_ev["note"] = redact(ev["note"])
            else:
                geid = f"E{len(global_evidence) + 1:03d}"
                ev_dedup_map[dkey] = geid
                ver_v = ev.get("verification")
                if ver_v == "mechanically_checked":
                    ver_v = "self_checked"
                elif ver_v not in ("self_checked", "not_checked"):
                    ver_v = "self_checked"
                canon_ev = {
                    "evidence_id": geid,
                    "result_id": ev_rid,
                    "source_type": ev_stype,
                    "source_ref": ev_sref,
                    "quote": ev_quote,
                    "correlation": ev_corr,
                    "verification": ver_v,
                }
                if "note" in ev:
                    canon_ev["note"] = redact_opt(ev["note"])
                global_evidence.append(canon_ev)
                ev_by_id[geid] = canon_ev
            local_to_global[loc_id] = geid
            ev_local_aliases.setdefault(geid, []).append(loc_id)
            if geid not in prob_eids:
                prob_eids.append(geid)
        local_to_global_report[pid] = dict(local_to_global)

        def remap_ids(id_list, ctx):
            out_r = []
            for raw_id in id_list:
                if raw_id not in local_to_global:
                    fail(f"diagnoses/{pid}.json: {ctx} references unknown local evidence_id {raw_id!r}")
                gid = local_to_global[raw_id]
                if gid not in out_r:
                    out_r.append(gid)
            return out_r

        remapped_locs = []
        seen_cl_ids = set()
        for l_idx, loc in enumerate(diag.get("code_locations") or []):
            if not isinstance(loc, dict):
                fail(f"diagnoses/{pid}.json: code_locations[{l_idx}] must be an object")
            lid = loc.get("id")
            if not isinstance(lid, str) or not lid.strip() or lid in seen_cl_ids:
                fail(f"diagnoses/{pid}.json: code_locations[{l_idx}] invalid or duplicate id {lid!r}")
            seen_cl_ids.add(lid)
            if not isinstance(loc.get("path"), str) or not loc["path"].strip():
                fail(f"diagnoses/{pid}.json: code_location {lid} missing non-empty path")
            if type(loc.get("line_start")) is not int or loc["line_start"] < 1:
                fail(f"diagnoses/{pid}.json: code_location {lid} invalid line_start {loc.get('line_start')!r}")
            if loc.get("line_end") is not None and (type(loc.get("line_end")) is not int or loc["line_end"] < loc["line_start"]):
                fail(f"diagnoses/{pid}.json: code_location {lid} invalid line_end {loc.get('line_end')!r}")
            if loc.get("role") not in CODE_ROLE_ENUM:
                fail(f"diagnoses/{pid}.json: code_location {lid} invalid or missing role {loc.get('role')!r}")
            if loc.get("inspected") is not True:
                fail(f"diagnoses/{pid}.json: code_location {lid} must have inspected=true")
            cl = {k: loc[k] for k in ("id", "path", "line_start", "line_end", "symbol", "role", "summary", "repo_revision", "inspected") if k in loc}
            if "summary" in cl:
                cl["summary"] = redact_opt(cl["summary"])
            if "evidence_ids" in loc and isinstance(loc["evidence_ids"], list):
                cl["evidence_ids"] = remap_ids(loc["evidence_ids"], f"code_location {lid}")
            remapped_locs.append(cl)

        remapped_hints = []
        for h_idx, h in enumerate(diag.get("patch_hints") or []):
            if not isinstance(h, dict):
                fail(f"diagnoses/{pid}.json: patch_hints[{h_idx}] must be an object")
            if h.get("target") not in PATCH_TARGET_ENUM:
                fail(f"diagnoses/{pid}.json: patch_hints[{h_idx}] invalid target {h.get('target')!r}")
            if not isinstance(h.get("intent"), str) or not h["intent"].strip():
                fail(f"diagnoses/{pid}.json: patch_hints[{h_idx}] requires non-empty intent")
            if h.get("confidence") not in CONF_ENUM:
                fail(f"diagnoses/{pid}.json: patch_hints[{h_idx}] invalid confidence {h.get('confidence')!r}")
            if h.get("target") == "autotest":
                if not isinstance(h.get("location_ref"), str) or h["location_ref"] not in seen_cl_ids:
                    fail(f"diagnoses/{pid}.json: autotest patch_hints[{h_idx}] requires valid location_ref")
                if not isinstance(h.get("verification_hint"), str) or not h["verification_hint"].strip():
                    fail(f"diagnoses/{pid}.json: autotest patch_hints[{h_idx}] requires non-empty verification_hint")
            elif h.get("location_ref") is not None and (not isinstance(h["location_ref"], str) or h["location_ref"] not in seen_cl_ids):
                fail(f"diagnoses/{pid}.json: patch_hints[{h_idx}] invalid location_ref {h.get('location_ref')!r}")
            if "verification_hint" in h and h["verification_hint"] is not None and not isinstance(h["verification_hint"], str):
                fail(f"diagnoses/{pid}.json: patch_hints[{h_idx}] verification_hint must be string or null")
            rat = h.get("rationale_evidence_ids")
            if not isinstance(rat, list) or not rat:
                fail(f"diagnoses/{pid}.json: patch_hints[{h_idx}] requires non-empty rationale_evidence_ids")
            ch = {k: h[k] for k in ("target", "intent", "location_ref", "verification_hint", "confidence") if k in h}
            ch["intent"] = redact(ch["intent"])
            if "verification_hint" in ch:
                ch["verification_hint"] = redact_opt(ch["verification_hint"])
            ch["rationale_evidence_ids"] = remap_ids(rat, f"patch_hints[{h_idx}]")
            remapped_hints.append(ch)

        p_obj = {
            "problem_id": pid,
            "title": redact(diag["title"]),
            "category": d_cat,
            "member_result_ids": m_ids,
            "provisional_result_ids": pr_ids,
            "representative_result_ids": rep_ids,
            "total_affected_count": len(both_ids),
            "members_ref": None,
            "grouping_basis": gb_prob,
            "consistency": diag["consistency"],
            "symptom": redact(diag["symptom"]),
            "cause": redact_opt(diag["cause"]),
            "confidence": diag["confidence"],
            "evidence_ids": prob_eids,
            "code_locations": remapped_locs,
            "patch_hints": remapped_hints,
            "missing_evidence": [redact(x) for x in (diag.get("missing_evidence") or []) if isinstance(x, str)],
            "recommendations": [redact(x) for x in diag["recommendations"]],
            "suggested_next_action": diag["suggested_next_action"],
            "app_logs_status": fold_app_logs_status(diag.get("app_logs_calls")),
        }
        if "consistency_notes" in diag:
            if diag["consistency_notes"] is not None and not isinstance(diag["consistency_notes"], str):
                fail(f"diagnoses/{pid}.json: consistency_notes must be string or null")
            p_obj["consistency_notes"] = redact_opt(diag["consistency_notes"])
        nmd_list = diag.get("needs_more_details")
        if isinstance(nmd_list, list):
            for req in nmd_list:
                if isinstance(req, dict) and isinstance(req.get("result_id"), str) and req["result_id"] in fp_map:
                    diag_nmd_rids.setdefault(pid, []).append(req["result_id"])
        assembled_problems.append(p_obj)
    elif gb_prob == "unresolved_remainder" or prob.get("level") == "unresolved_bucket":
        has_unresolved_remainder = True
        lbl = redact(str(prob.get("label") or pid).strip())
        assembled_problems.append({
            "problem_id": pid,
            "title": f"Неразобранная группа: {lbl[:100]}",
            "category": "unknown",
            "member_result_ids": m_ids,
            "provisional_result_ids": pr_ids,
            "representative_result_ids": rep_ids,
            "total_affected_count": len(both_ids),
            "members_ref": None,
            "grouping_basis": "unresolved_remainder",
            "consistency": "insufficient_evidence",
            "symptom": lbl,
            "cause": None,
            "confidence": "low",
            "evidence_ids": [],
            "code_locations": [],
            "patch_hints": [],
            "missing_evidence": ["Группа отмечена как unresolved_remainder и не проходила глубокую диагностику."],
            "recommendations": ["Провести отдельный разбор этой группы или повторить запуск с расширенным бюджетом."],
            "suggested_next_action": "collect_more_evidence",
            "app_logs_status": "not_needed",
        })
    else:
        fail(f"missing diagnoses/{pid}.json for problem {pid} (level={prob.get('level')!r}, grouping_basis={gb_prob!r}); only explicit unresolved_remainder/unresolved_bucket clusters may omit a diagnosis")

if set(assigned_owner) != set(fp_map):
    missing_ids = sorted(set(fp_map) - set(assigned_owner))
    fail(f"unassigned active result_ids not covered by problems/P*.json: {missing_ids[:10]}")

# 6. Populate results[] from inventory + fingerprints + assembled problems
prob_cat_map = {p["problem_id"]: p["category"] for p in assembled_problems}
prob_cons_map = {p["problem_id"]: p["consistency"] for p in assembled_problems}
results_list = []
diagnosed_count = 0
provisional_count = 0
unresolved_count = 0
for rid in active_ids_inv:
    fp = fp_map[rid]
    owner_pid, slot = assigned_owner[rid]
    cat_o = prob_cat_map[owner_pid]
    if slot == "provisional":
        basis = "provisional_bucket"
        provisional_count += 1
    elif cat_o == "unknown":
        basis = "unresolved"
        unresolved_count += 1
    else:
        basis = "direct_evidence"
        diagnosed_count += 1
    ret = fp.get("retries") if isinstance(fp.get("retries"), dict) else {}
    res_name = fp.get("name")
    if not isinstance(res_name, str) or not res_name.strip():
        fail(f"fingerprints/active.json[{rid}] missing required non-empty name")
    tc_r = fp.get("test_case_id")
    if tc_r is not None and (not isinstance(tc_r, str) or not SAFE_ID_RE.fullmatch(tc_r)):
        fail(f"fingerprints/active.json[{rid}] invalid test_case_id {tc_r!r}")
    fn_r = fp.get("full_name")
    if fn_r is not None and not isinstance(fn_r, str):
        fail(f"fingerprints/active.json[{rid}] full_name must be string or null")
    ha_raw = ret.get("hidden_attempts_count", 0)
    if type(ha_raw) is not int or ha_raw < 0:
        fail(f"fingerprints/active.json[{rid}] retries.hidden_attempts_count must be int >= 0, got {ha_raw!r}")
    rsf_raw = ret.get("same_as_final")
    if rsf_raw is not None and type(rsf_raw) is not bool:
        fail(f"fingerprints/active.json[{rid}] retries.same_as_final must be boolean or null")
    res_url = f"{trusted_origin}/launch/{launch_id}/tree/{rid}" if trusted_origin is not None else None
    results_list.append({
        "result_id": rid,
        "test_case_id": tc_r,
        "name": redact(res_name),
        "full_name": redact_opt(fn_r),
        "status": fp["status"],
        "url": res_url,
        "hidden_attempts": ha_raw,
        "retry_same_as_final": rsf_raw,
        "assignment": owner_pid,
        "assignment_basis": basis,
    })

# 7. Populate passed_after_retry[] and muted_failures[] from inventory/summary.json
if "passed_after_retry" not in inv or not isinstance(inv["passed_after_retry"], list):
    fail("inventory/summary.json requires passed_after_retry list")
par_raw = inv["passed_after_retry"]
par_out = []
for idx_p, item_p in enumerate(par_raw):
    if not isinstance(item_p, dict):
        fail(f"inventory passed_after_retry[{idx_p}] must be an object")
    prid = item_p.get("result_id")
    if not isinstance(prid, str) or not SAFE_ID_RE.fullmatch(prid):
        fail(f"inventory passed_after_retry[{idx_p}] invalid result_id {prid!r}")
    pname = item_p.get("name")
    if not isinstance(pname, str) or not pname.strip():
        fail(f"inventory passed_after_retry[{idx_p}] missing non-empty name")
    if "failed_attempts" not in item_p or type(item_p["failed_attempts"]) is not int or item_p["failed_attempts"] < 1:
        fail(f"inventory passed_after_retry[{idx_p}] requires integer failed_attempts >= 1, got {item_p.get('failed_attempts')!r}")
    ptc = item_p.get("test_case_id")
    if ptc is not None and (not isinstance(ptc, str) or not SAFE_ID_RE.fullmatch(ptc)):
        fail(f"inventory passed_after_retry[{idx_p}] invalid test_case_id {ptc!r}")
    pse = item_p.get("sample_error")
    if pse is not None and not isinstance(pse, str):
        fail(f"inventory passed_after_retry[{idx_p}] sample_error must be string or null")
    par_out.append({
        "result_id": prid,
        "test_case_id": ptc,
        "name": redact(pname),
        "url": f"{trusted_origin}/launch/{launch_id}/tree/{prid}" if trusted_origin is not None else None,
        "failed_attempts": item_p["failed_attempts"],
        "sample_error": redact_opt(pse),
    })

if "muted_failures" not in inv or not isinstance(inv["muted_failures"], list):
    fail("inventory/summary.json requires muted_failures list")
muted_raw = inv["muted_failures"]
muted_out = []
for idx_m, item_m in enumerate(muted_raw):
    if not isinstance(item_m, dict):
        fail(f"inventory muted_failures[{idx_m}] must be an object")
    mrid = item_m.get("result_id")
    if not isinstance(mrid, str) or not SAFE_ID_RE.fullmatch(mrid):
        fail(f"inventory muted_failures[{idx_m}] invalid result_id {mrid!r}")
    mname = item_m.get("name")
    if not isinstance(mname, str) or not mname.strip():
        fail(f"inventory muted_failures[{idx_m}] missing non-empty name")
    if item_m.get("status") not in FAIL_STATUS_ENUM:
        fail(f"inventory muted_failures[{idx_m}] invalid status {item_m.get('status')!r}")
    muted_out.append({
        "result_id": mrid,
        "name": redact(mname),
        "status": item_m["status"],
        "url": f"{trusted_origin}/launch/{launch_id}/tree/{mrid}" if trusted_origin is not None else None,
    })

# 8. Optional related-groups.json (strictly validated against schema)
related_groups = []
rg_path = trusted_run / "related-groups.json"
if rg_path.is_symlink():
    fail("related-groups.json is a symlink")
elif rg_path.exists():
    try:
        rg_raw = json.loads(safe_read_file(trusted_run, "related-groups.json"))
    except Exception as exc:
        fail(f"related-groups.json error: {exc}")
    if isinstance(rg_raw, dict) and isinstance(rg_raw.get("related_groups"), list):
        rg_list = rg_raw["related_groups"]
    elif isinstance(rg_raw, list):
        rg_list = rg_raw
    else:
        fail("related-groups.json must be a JSON list or {'related_groups': [...]}")
    active_pid_set = set(prob_cat_map)
    seen_rg_ids = set()
    seen_rg_pids = set()
    for idx_g, rg in enumerate(rg_list):
        if not isinstance(rg, dict):
            fail(f"related-groups.json[{idx_g}] must be an object")
        gid = rg.get("group_id")
        if not isinstance(gid, str) or not RG_ID_RE.fullmatch(gid) or gid in seen_rg_ids:
            fail(f"related-groups.json[{idx_g}] invalid or duplicate group_id {gid!r}")
        seen_rg_ids.add(gid)
        sc_rg = rg.get("shared_cause")
        rat_rg = rg.get("rationale")
        if not isinstance(sc_rg, str) or not sc_rg.strip():
            fail(f"related-groups.json[{gid}] missing non-empty shared_cause")
        if not isinstance(rat_rg, str) or not rat_rg.strip():
            fail(f"related-groups.json[{gid}] missing non-empty rationale")
        gpids = rg.get("problem_ids")
        if not isinstance(gpids, list) or len(gpids) < 2 or len(gpids) != len(set(gpids)):
            fail(f"related-groups.json[{gid}] requires >=2 unique problem_ids")
        cats_g = set()
        for gp in gpids:
            if not isinstance(gp, str) or gp not in active_pid_set:
                fail(f"related-groups.json[{gid}] references unknown or retired problem_id: {gp!r}")
            if gp in seen_rg_pids:
                fail(f"related-groups.json[{gid}] problem_id {gp} appears in multiple related_groups")
            seen_rg_pids.add(gp)
            if prob_cat_map[gp] == "unknown" or prob_cons_map[gp] == "mixed_problems":
                fail(f"related-groups.json[{gid}] ineligible problem {gp}")
            cats_g.add(prob_cat_map[gp])
        if len(cats_g) > 1:
            fail(f"related-groups.json[{gid}] mixes categories {sorted(cats_g)}")
        related_groups.append({
            "group_id": gid,
            "problem_ids": list(gpids),
            "shared_cause": redact(sc_rg),
            "rationale": redact(rat_rg),
        })

# 9. Write bounded & redacted evidence/<EID>.json snapshots
written_snaps = []
existing_snaps = []
unresolved_snaps = []
for ev_obj in global_evidence:
    eid = ev_obj["evidence_id"]
    src_txt, need_write = resolve_source_text(ev_obj, ev_local_aliases.get(eid, []))
    if src_txt is None:
        unresolved_snaps.append({"evidence_id": eid, "result_id": ev_obj["result_id"], "source_type": ev_obj["source_type"], "source_ref": ev_obj["source_ref"]})
    elif need_write:
        snap_payload = {"evidence_id": eid, "result_id": ev_obj["result_id"], "source_ref": ev_obj["source_ref"], "source_text": src_txt}
        rel_w = safe_write_json(trusted_run, snap_payload, "evidence", f"{eid}.json", max_bytes=MAX_EVIDENCE_SNAP_BYTES)
        written_snaps.append(rel_w)
    else:
        existing_snaps.append(f"evidence/{eid}.json")

# 10. Compute coverage, limitations, pending_limitations & validation
limitations = []
for ln in cli_limitations:
    if ln not in limitations:
        limitations.append(ln)

req_lim_items = []
details_hard_incomplete = has_unresolved_remainder
has_soft_incomplete = has_unresolved_remainder or (provisional_count > 0)
all_reps_unavailable = bool(assembled_problems)
for p_obj in assembled_problems:
    pid = p_obj["problem_id"]
    if p_obj["grouping_basis"] == "unresolved_remainder":
        req_lim_items.append((pid, None, "unresolved_remainder"))
        continue
    for req_rid in diag_nmd_rids.get(pid, []):
        st_r = fp_map[req_rid].get("acquisition_state")
        if st_r in ("skipped_budget", "skipped_unsafe"):
            details_hard_incomplete = True
            has_soft_incomplete = True
            if (pid, req_rid, st_r) not in req_lim_items:
                req_lim_items.append((pid, req_rid, st_r))
    check_ids = p_obj["representative_result_ids"] or p_obj["member_result_ids"] or p_obj["provisional_result_ids"]
    for rid in check_ids:
        fp = fp_map[rid]
        lvl = fp.get("acquisition_level")
        st = fp.get("acquisition_state")
        if st not in ("unavailable", "skipped_unsafe"):
            all_reps_unavailable = False
        need_lim = (st in INCOMPLETE_REP_STATES) or (lvl == "L3" and st == "partial")
        if need_lim:
            details_hard_incomplete = True
            has_soft_incomplete = True
            if (pid, rid, st) not in req_lim_items:
                req_lim_items.append((pid, rid, st))
        elif st == "partial":
            has_soft_incomplete = True

pending_limitations = []
all_req_rids_lim = {r for _, r, _ in req_lim_items if r}
used_lim_idxs = set()
used_lim_norms = set()
for pid_l, rid_l, st_l in req_lim_items:
    need_toks = [pid_l, st_l] + ([rid_l] if rid_l else [])
    other_rids = (all_req_rids_lim - {rid_l}) if rid_l else set()
    matched_idx = None
    matched_norm = None
    for idx_l, ln in enumerate(limitations):
        if idx_l in used_lim_idxs:
            continue
        ln_norm = re.sub(r"\s+", " ", ln).strip().lower()
        if ln_norm in used_lim_norms:
            continue
        if not all(tok_in(t, ln) for t in need_toks):
            continue
        if other_rids and any(tok_in(orid, ln) for orid in other_rids):
            continue
        if has_nonempty_reason(ln, need_toks):
            matched_idx = idx_l
            matched_norm = ln_norm
            break
    if matched_idx is None:
        pending_limitations.append({"problem_id": pid_l, "result_id": rid_l, "state": st_l})
    else:
        used_lim_idxs.add(matched_idx)
        used_lim_norms.add(matched_norm)

if active_failures == 0:
    details_status = "complete"
elif all_reps_unavailable and not has_unresolved_remainder and all(fp_map[r].get("acquisition_level") == "L0" for r in active_ids_inv):
    details_status = "unavailable"
elif has_soft_incomplete:
    details_status = "partial"
else:
    details_status = "complete"
if details_override is not None:
    if details_hard_incomplete and details_override == "complete":
        fail("--details-status complete contradicts skipped/failed/truncated/L3-partial/unresolved_remainder states")
    details_status = details_override

if active_failures == 0:
    diag_status = "complete"
elif has_unresolved_remainder and diagnosed_count == 0 and provisional_count == 0 and all(p["grouping_basis"] == "unresolved_remainder" for p in assembled_problems):
    diag_status = "unavailable"
elif provisional_count > 0 or has_unresolved_remainder:
    diag_status = "partial"
else:
    diag_status = "complete"
if diagnosis_override is not None:
    if (provisional_count > 0 or has_unresolved_remainder) and diagnosis_override == "complete":
        fail("--diagnosis-status complete contradicts provisional or unresolved_remainder assignments")
    diag_status = diagnosis_override

expected_acq = min((inv_comp, details_status), key=lambda x: COMP_RANK[x])
cov_warnings = [redact(w) for w in (manifest.get("warnings") or []) if isinstance(w, str)]

# 10b. Detect stack-trace line mismatches against current repo_root (version-drift warning when launch_revision is absent or mismatched)
SRC_EXTS = frozenset({".java", ".kt", ".kts", ".scala", ".groovy", ".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".cs", ".go"})
SKIP_REPO_DIRS = frozenset({".git", ".hg", ".svn", "node_modules", ".venv", "venv", "site-packages", "dist-packages", "vendor", "third_party", "target", "build", "dist", "out", "__pycache__", "alla-runs", ".idea", ".gradle", ".tox", ".mypy_cache", ".pytest_cache"})
DEP_SEGMENTS = frozenset({"site-packages", "dist-packages", "node_modules", "vendor", "third_party", ".venv", "venv"})
JVM_FW_PREFIXES = (
    "java.", "javax.", "jakarta.", "sun.", "jdk.", "com.sun.", "org.junit.", "junit.", "org.testng.", "org.opentest4j.",
    "org.hamcrest.", "org.assertj.", "org.mockito.", "org.apache.", "org.springframework.", "io.restassured.", "io.qameta.",
    "com.codeborne.selenide.", "org.openqa.selenium.", "com.microsoft.playwright.", "kotlin.", "kotlinx.", "groovy.", "scala.",
    "okhttp3.", "retrofit2.", "reactor.", "io.netty.", "ch.qos.logback.", "org.slf4j.", "com.fasterxml.",
)
SYNTH_METHOD_NAMES = frozenset({"<init>", "<clinit>", "<module>", "<lambda>", "<listcomp>", "<dictcomp>", "<setcomp>", "<genexpr>", "invoke", "invokesuspend", "call", "run", "apply", "accept", "anonymous"})
CONTROL_KW_NAMES = frozenset({"if", "for", "while", "switch", "catch", "return", "throw", "new", "super", "this", "else", "do", "try", "case", "yield", "assert", "synchronized", "typeof", "sizeof", "await", "when", "class", "interface", "enum", "record", "object", "function", "func"})
JVM_SYNTH_CLS_RE = re.compile(r"(?:\$\d+|\$\$|lambda\$|access\$)", re.I)
JVM_FRAME_RE = re.compile(r"\bat[ \t]+([A-Za-z0-9_.$<>]{1,220})\.([A-Za-z0-9_$<>]{1,120})\(([A-Za-z0-9_.-]{1,160}\.(?:java|kt|kts|scala|groovy)):(\d{1,7})\)")
PY_FRAME_RE = re.compile(r'File[ \t]+"([^"\r\n]{1,300}\.py)",[ \t]+line[ \t]+(\d{1,7})(?:,[ \t]+in[ \t]+([A-Za-z0-9_<>]{1,120}))?')
JS_FRAME_RE = re.compile(r"\bat[ \t]+(?:async[ \t]+)?(?:([A-Za-z0-9_$.]{1,160})[ \t]+\()?([^()\s\r\n]{1,300}\.(?:[cm]?[jt]sx?)):(\d{1,7})(?::\d{1,7})?\)?")
CS_FRAME_RE = re.compile(r"(?:\bat[ \t]+([A-Za-z0-9_.<>]{1,220})\.([A-Za-z0-9_<>]{1,120})\([^\r\n]{0,300}\)[ \t]+)?\bin[ \t]+((?:[A-Za-z]:)?[^\r\n:*?<>|\"]{1,300}\.cs):line[ \t]+(\d{1,7})\b")
GO_FRAME_RE = re.compile(r"(?:^|[\s(])([A-Za-z0-9_./\\-]{1,300}\.go):(\d{1,7})(?=\s|:|\)|$)")
GO_CALL_HDR_RE = re.compile(r"^[ \t]*[A-Za-z0-9_./-]+\.(?:\(\*?[A-Za-z0-9_]+\)\.)?([A-Za-z_][A-Za-z0-9_]*)\(")
KT_FUN_RE = re.compile(r"^[ \t]*(?:(?:public|private|protected|internal|override|open|final|suspend|inline|tailrec|operator|infix|external|actual|expect)[ \t]+)*fun[ \t]+(?:<[^>\n]+>[ \t]+)?(?:[A-Za-z0-9_<>?., \t]+\.)?([A-Za-z_][A-Za-z0-9_]*)[ \t]*\(")
JAVA_METH_RE = re.compile(r"^(?:(?:public|protected|private|static|final|synchronized|abstract|default|override|virtual|async|internal|sealed) )*(?:<[^>\n]{1,120}> )?(?:void|[A-Za-z_][A-Za-z0-9_.<>,?\[\]]{0,100}(?: [A-Za-z0-9_.<>,?\[\]]{1,40}){0,2}) ([A-Za-z_][A-Za-z0-9_]{0,100}) ?\([^;=\n]{0,300}\)(?: throws [A-Za-z0-9_., ]{1,160})?(?: \{)?$")
JS_FUNC_RE = re.compile(r"^[ \t]*(?:export[ \t]+(?:default[ \t]+)?)?(?:async[ \t]+)?function[ \t]+([A-Za-z_$][A-Za-z0-9_$]*)[ \t]*\(")
JS_ARROW_RE = re.compile(r"^[ \t]*(?:export[ \t]+)?(?:const|let|var)[ \t]+([A-Za-z_$][A-Za-z0-9_$]*)[ \t]*=[ \t]*(?:async[ \t]+)?(?:\([^)\n]*\)|[A-Za-z_$][A-Za-z0-9_$]*)[ \t]*(?::[ \t]*[^=\n]+)?=>[ \t]*\{")
GO_FUNC_RE = re.compile(r"^[ \t]*func[ \t]+(?:\([^)\n]*\)[ \t]+)?([A-Za-z_][A-Za-z0-9_]*)[ \t]*\(")
LOMBOK_PROP_RE = re.compile(r"@(?:Data|Getter|Setter|Value)\b")
LOMBOK_BUILDER_RE = re.compile(r"@(?:Super)?Builder\b")
LOMBOK_EQ_RE = re.compile(r"@(?:Data|Value|EqualsAndHashCode)\b")
LOMBOK_TS_RE = re.compile(r"@(?:Data|Value|ToString)\b")
LOMBOK_LOG_RE = re.compile(r"@(?:Slf4j|Log4j2|Log)\b")
KT_DATA_RE = re.compile(r"\bdata[ \t]+class\b")
GEN_ACCESSOR_RE = re.compile(r"^(?:get([A-Z][A-Za-z0-9_]*)|set([A-Z][A-Za-z0-9_]*)|is([A-Z][A-Za-z0-9_]*)|with([A-Z][A-Za-z0-9_]*)|component\d+|copy|builder|toString|equals|hashCode|canEqual|log)$")
VERSION_WARN_RE = re.compile(
    r"(?i)(?:\[stack-line-drift\]"
    r"|другой\s+верси\w*\s+кода[^\n]{0,60}[A-Za-z0-9_.-]+\.[A-Za-z]{1,6}:\d+"
    r"|(?:строк\w*(?:\s+(?:в|из))?\s+(?:стек[- ]?трейс\w*|стек\w*|трассиров\w*)|stack[- ]?trace\s+lines?)[^\n.]{0,65}(?:не\s+совпад\w*|расход\w*|сдвин\w*|mismatch\w*|drift\w*|другой\s+верси\w*)"
    r"|(?:не\s+совпад\w*|расход\w*|сдвин\w*|mismatch\w*|drift\w*|другой\s+верси\w*)[^\n.]{0,65}(?:строк\w*(?:\s+(?:в|из))?\s+(?:стек[- ]?трейс\w*|стек\w*|трассиров\w*)|stack[- ]?trace\s+lines?))"
)

def _scan_c_style_lines(lines, ext):
    """Linear character-level lexer for C-style comments, strings/templates, and brace depths."""
    allow_backtick = ext in {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".go"}
    allow_triple_dq = ext in {".java", ".kt", ".kts", ".groovy", ".scala"}
    raw_backtick = ext == ".go"
    comment_only = []
    brace_events = []  # per line: list of (depth_after_open_or_close, kind)
    code_lines = []
    in_blk = False
    in_str = None  # '"', "'", '`', '"""'
    depth = 0
    for raw_ln in lines:
        n = len(raw_ln)
        i_c = 0
        has_code = False
        has_cmt = False
        ev_ln = []
        code_buf = []
        while i_c < n:
            ch = raw_ln[i_c]
            nxt = raw_ln[i_c + 1] if i_c + 1 < n else ""
            if in_blk:
                has_cmt = True
                if ch == "*" and nxt == "/":
                    in_blk = False
                    i_c += 2
                    code_buf.append(" ")
                    continue
                i_c += 1
                continue
            if in_str is not None:
                has_code = True
                if in_str == '"""':
                    if raw_ln[i_c : i_c + 3] == '"""':
                        in_str = None
                        i_c += 3
                        code_buf.append(" ")
                        continue
                    if ext != ".kt" and ext != ".kts" and ch == "\\" and i_c + 1 < n:
                        i_c += 2
                        continue
                    i_c += 1
                    continue
                if ch == "\\" and not (in_str == "`" and raw_backtick) and i_c + 1 < n:
                    i_c += 2
                    continue
                if ch == in_str:
                    in_str = None
                    code_buf.append(" ")
                i_c += 1
                continue
            if ch in " \t\r":
                code_buf.append(ch)
                i_c += 1
                continue
            if ch == "/" and nxt == "/":
                has_cmt = True
                break
            if ch == "/" and nxt == "*":
                has_cmt = True
                in_blk = True
                i_c += 2
                continue
            if allow_triple_dq and raw_ln[i_c : i_c + 3] == '"""':
                has_code = True
                in_str = '"""'
                i_c += 3
                code_buf.append(" ")
                continue
            if ch in ('"', "'") or (allow_backtick and ch == "`"):
                has_code = True
                in_str = ch
                i_c += 1
                code_buf.append(" ")
                continue
            has_code = True
            code_buf.append(ch)
            if ch == "{":
                depth += 1
                ev_ln.append((depth, "{"))
            elif ch == "}":
                ev_ln.append((depth, "}"))
                depth = max(0, depth - 1)
            i_c += 1
        # Single-line quotes (not backtick/triple) reset at EOL defensively
        if in_str in ('"', "'"):
            in_str = None
        comment_only.append(has_cmt and not has_code)
        brace_events.append(ev_ln)
        code_lines.append("".join(code_buf))
    return comment_only, brace_events, (in_blk or in_str is not None or depth != 0), "\n".join(code_lines)

def _compute_c_func_spans(lines, comment_only, brace_events, decl_starts):
    """Map each declaration start line to exact balanced { ... } (start_line, end_line, name)."""
    spans = []
    nlines = len(lines)
    for start_ln, name in decl_starts:
        open_depth = None
        open_ln = None
        for probe_ln in range(start_ln, min(nlines, start_ln + 3) + 1):
            for d_val, kind in brace_events[probe_ln - 1]:
                if kind == "{":
                    open_depth = d_val
                    open_ln = probe_ln
                    break
            if open_depth is not None:
                break
            if probe_ln > start_ln and lines[probe_ln - 1].strip() and not comment_only[probe_ln - 1] and ";" in lines[probe_ln - 1]:
                break
        if open_depth is None:
            continue
        end_ln = None
        seen_open = False
        for scan_ln in range(open_ln, nlines + 1):
            for d_val, kind in brace_events[scan_ln - 1]:
                if not seen_open:
                    if scan_ln == open_ln and kind == "{" and d_val == open_depth:
                        seen_open = True
                    continue
                if kind == "}" and d_val == open_depth:
                    end_ln = scan_ln
                    break
            if end_ln is not None:
                break
        if end_ln is not None:
            spans.append((start_ln, end_ln, name))
    return spans

def detect_stack_line_mismatches():
    if trusted_repo is None or not assembled_problems:
        return []
    inspected_paths = set()
    for p_o in assembled_problems:
        for cl in p_o.get("code_locations") or []:
            if isinstance(cl, dict) and isinstance(cl.get("path"), str) and cl["path"].strip():
                p_cl = cl["path"].strip().replace("\\", "/")
                while p_cl.startswith("./"):
                    p_cl = p_cl[2:]
                if p_cl:
                    inspected_paths.add(p_cl)
    repo_files_walked = [False]
    repo_files = set(inspected_paths)
    by_base = {}
    def _index_path(rp):
        by_base.setdefault(rp.rsplit("/", 1)[-1].lower(), set()).add(rp)
    for ip in sorted(repo_files):
        _index_path(ip)
    def _ensure_repo_walk():
        if repo_files_walked[0]:
            return
        repo_files_walked[0] = True
        count_f = 0
        base_depth = len(trusted_repo.parts)
        for root_s, dirs, files in os.walk(str(trusted_repo), followlinks=False):
            rp_dir = pathlib.Path(root_s)
            depth = len(rp_dir.parts) - base_depth
            dirs[:] = [
                d for d in sorted(dirs)
                if d not in SKIP_REPO_DIRS and not d.startswith(".") and not (rp_dir / d).is_symlink() and depth < 12
            ]
            for fn in sorted(files):
                if count_f >= 5000:
                    return
                if fn.startswith(".") or SENSITIVE_NAME_RE.search(fn):
                    continue
                ext = pathlib.Path(fn).suffix.lower()
                if ext not in SRC_EXTS:
                    continue
                fp_c = rp_dir / fn
                if fp_c.is_symlink():
                    continue
                rel_p = str(fp_c.relative_to(trusted_repo)).replace("\\", "/")
                if rel_p not in repo_files:
                    repo_files.add(rel_p)
                    _index_path(rel_p)
                count_f += 1

    def _resolve_jvm_frame(cls_q, fname):
        if any(cls_q.startswith(px) for px in JVM_FW_PREFIXES):
            return None
        cls_outer = cls_q.split("$", 1)[0]
        pkg_suffix = (cls_outer.rsplit(".", 1)[0].replace(".", "/") + "/" + fname).lower() if "." in cls_outer else fname.lower()
        for pass_w in (False, True):
            if pass_w:
                _ensure_repo_walk()
            cands = by_base.get(fname.lower(), set())
            if "." in cls_outer:
                hits = [rp for rp in cands if rp.lower() == pkg_suffix or rp.lower().endswith("/" + pkg_suffix)]
                if len(hits) == 1:
                    return hits[0]
            elif len(cands) == 1:
                return next(iter(cands))
        return None

    def _resolve_path_frame(raw_p):
        norm = raw_p.strip().replace("\\", "/")
        low = norm.lower()
        if low.startswith(("/usr/lib/", "/library/frameworks/", "/lib/python", "<frozen ", "<string>")):
            return None
        is_abs = norm.startswith("/") or bool(re.match(r"^[A-Za-z]:/", norm))
        segs = [s for s in norm.split("/") if s and s not in (".", "..") and not re.fullmatch(r"[A-Za-z]:", s)]
        if not segs or any(s.lower() in DEP_SEGMENTS for s in segs):
            return None
        f_segs = [s.lower() for s in segs]
        bname = f_segs[-1]
        repo_name_l = trusted_repo.name.lower()
        for pass_w in (False, True):
            if pass_w:
                _ensure_repo_walk()
            cands = by_base.get(bname, set())
            if not cands:
                continue
            exact_hits = []
            suffix_hits = []
            for rp in cands:
                r_segs = [s.lower() for s in rp.split("/") if s]
                if not r_segs or any(s in DEP_SEGMENTS for s in r_segs):
                    continue
                if len(r_segs) == len(f_segs) and f_segs == r_segs:
                    exact_hits.append(rp)
                elif is_abs and len(f_segs) > len(r_segs) and f_segs[-len(r_segs):] == r_segs:
                    if len(r_segs) >= 2 or (len(f_segs) >= 2 and f_segs[-2] == repo_name_l):
                        suffix_hits.append((len(r_segs), rp))
                elif (not is_abs) and len(r_segs) > len(f_segs) and r_segs[-len(f_segs):] == f_segs:
                    suffix_hits.append((len(f_segs), rp))
            if exact_hits:
                return exact_hits[0] if len(exact_hits) == 1 else None
            if not pass_w:
                # Defer non-exact suffix matches until full repo walk so an exact root/sibling file is not shadowed by an inspected path!
                continue
            if suffix_hits:
                max_len = max(m[0] for m in suffix_hits)
                best = [rp for ln_m, rp in suffix_hits if ln_m == max_len]
                if len(best) == 1:
                    return best[0]
                return None
        return None

    def _extract_frames(text):
        frames = []
        prev_go_meth = None
        for ln_f in text.splitlines()[:2000]:
            if len(frames) >= 500:
                break
            if len(ln_f) > 2048:
                prev_go_meth = None
                continue
            matched_go = False
            for m in JVM_FRAME_RE.finditer(ln_f):
                cls_q, meth, fname, lno = m.group(1), m.group(2), m.group(3), int(m.group(4))
                synth = bool(JVM_SYNTH_CLS_RE.search(cls_q)) or ("$" in meth) or (meth.lower() in SYNTH_METHOD_NAMES) or meth.lower().startswith("lambda")
                frames.append(("jvm", cls_q, fname, lno, None if synth else meth))
            for m in PY_FRAME_RE.finditer(ln_f):
                rp_raw, lno, meth = m.group(1), int(m.group(2)), m.group(3)
                synth = (not meth) or (meth.lower() in SYNTH_METHOD_NAMES)
                frames.append(("py", "", rp_raw, lno, None if synth else meth))
            for m in JS_FRAME_RE.finditer(ln_f):
                meth_raw, rp_raw, lno = m.group(1), m.group(2), int(m.group(3))
                meth = meth_raw.rsplit(".", 1)[-1] if meth_raw else None
                synth = (not meth) or ("$" in meth) or (meth.lower() in SYNTH_METHOD_NAMES)
                frames.append(("js", "", rp_raw, lno, None if synth else meth))
            for m in CS_FRAME_RE.finditer(ln_f):
                meth, rp_raw, lno = m.group(2), m.group(3), int(m.group(4))
                synth = (not meth) or ("<" in meth) or (meth.lower() in SYNTH_METHOD_NAMES)
                frames.append(("cs", "", rp_raw, lno, None if synth else meth))
            for m in GO_FRAME_RE.finditer(ln_f):
                matched_go = True
                frames.append(("go", "", m.group(1), int(m.group(2)), prev_go_meth))
            if matched_go:
                prev_go_meth = None
            else:
                mg_h = GO_CALL_HDR_RE.match(ln_f)
                prev_go_meth = mg_h.group(1) if (mg_h and mg_h.group(1).lower() not in SYNTH_METHOD_NAMES) else None
        return frames

    file_cache = {}
    def _load_repo_src(rel_p):
        if rel_p in file_cache:
            return file_cache[rel_p]
        try:
            txt = safe_read_file(trusted_repo, rel_p, MAX_SOURCE_BYTES, check_sensitive=True)
            lines = txt.splitlines()
            ext = pathlib.Path(rel_p).suffix.lower()
            spans = []
            unbalanced = False
            if ext == ".py":
                str_lines = set()
                parsed_ok = False
                try:
                    tree = ast.parse(txt)
                    parsed_ok = True
                    for node in ast.walk(tree):
                        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                            end_ln = getattr(node, "end_lineno", None)
                            if end_ln is not None:
                                spans.append((node.lineno, end_ln, node.name))
                        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                            sl_s = getattr(node, "lineno", None)
                            sl_e = getattr(node, "end_lineno", None)
                            if sl_s is not None and sl_e is not None and sl_e > sl_s:
                                str_lines.update(range(sl_s, sl_e + 1))
                except SyntaxError:
                    unbalanced = True
                comment_only = [
                    (idx_l not in str_lines) and bool(raw_ln.strip().startswith("#"))
                    for idx_l, raw_ln in enumerate(lines, 1)
                ]
                all_decl_names = {nm for _, _, nm in spans}
                info = {"text": txt, "lines": lines, "ext": ext, "comment_only": comment_only, "spans": spans, "decl_names": all_decl_names, "parsed_ok": parsed_ok, "unbalanced": unbalanced}
            else:
                comment_only, brace_events, unbalanced, code_only_text = _scan_c_style_lines(lines, ext)
                decl_starts = []
                for li, raw_ln in enumerate(lines, 1):
                    if comment_only[li - 1] or len(raw_ln) > 512:
                        continue
                    nm_d = None
                    if ext in {".kt", ".kts"}:
                        mk = KT_FUN_RE.match(raw_ln)
                        if mk:
                            nm_d = mk.group(1)
                    elif ext in {".java", ".cs", ".groovy", ".scala"}:
                        norm_ln = re.sub(r"[ \t]+", " ", raw_ln.strip())
                        mj = JAVA_METH_RE.match(norm_ln)
                        if mj:
                            nm_d = mj.group(1)
                    elif ext in {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"}:
                        mf = JS_FUNC_RE.match(raw_ln) or JS_ARROW_RE.match(raw_ln)
                        if mf:
                            nm_d = mf.group(1)
                    elif ext == ".go":
                        mg = GO_FUNC_RE.match(raw_ln)
                        if mg:
                            nm_d = mg.group(1)
                    if nm_d and nm_d not in CONTROL_KW_NAMES:
                        decl_starts.append((li, nm_d))
                spans = [] if unbalanced else _compute_c_func_spans(lines, comment_only, brace_events, decl_starts)
                all_decl_names = {nm for _, _, nm in spans}
                info = {
                    "text": txt, "code_text": code_only_text, "lines": lines, "ext": ext, "comment_only": comment_only,
                    "spans": spans, "decl_names": all_decl_names, "parsed_ok": not unbalanced, "unbalanced": unbalanced,
                    "has_lombok_prop": bool(LOMBOK_PROP_RE.search(code_only_text)) if ext == ".java" else False,
                    "has_lombok_builder": bool(LOMBOK_BUILDER_RE.search(code_only_text)) if ext == ".java" else False,
                    "has_lombok_eq": bool(LOMBOK_EQ_RE.search(code_only_text)) if ext == ".java" else False,
                    "has_lombok_ts": bool(LOMBOK_TS_RE.search(code_only_text)) if ext == ".java" else False,
                    "has_lombok_log": bool(LOMBOK_LOG_RE.search(code_only_text)) if ext == ".java" else False,
                    "has_kt_data": bool(KT_DATA_RE.search(code_only_text)) if ext in {".kt", ".kts"} else False,
                }
        except Exception:
            info = None
        file_cache[rel_p] = info
        return info

    def _check_frame(rel_p, line_no, meth):
        info = _load_repo_src(rel_p)
        if info is None:
            return None
        lines = info["lines"]
        nlines = len(lines)
        if line_no < 1 or line_no > nlines:
            return ("line_out_of_bounds", f"{rel_p}:{line_no} (в файле {nlines} строк)")
        raw_ln = lines[line_no - 1]
        if not raw_ln.strip():
            return ("blank_or_comment_line", f"{rel_p}:{line_no} (пустая строка)")
        if (not info["unbalanced"]) and info["comment_only"][line_no - 1]:
            return ("blank_or_comment_line", f"{rel_p}:{line_no} (строка-комментарий)")
        if not meth or not info["parsed_ok"]:
            return None
        ext = info["ext"]
        if ext == ".py" and raw_ln.lstrip().startswith("@"):
            return None
        code_search_txt = info.get("code_text", info["text"])
        def _is_generated_accessor(m_name):
            mg_a = GEN_ACCESSOR_RE.match(m_name)
            if not mg_a:
                return False
            prop = next((g for g in mg_a.groups() if g), None)
            if ext == ".java":
                if prop:
                    return bool(info.get("has_lombok_prop"))
                if m_name == "builder":
                    return bool(info.get("has_lombok_builder"))
                if m_name in ("equals", "hashCode", "canEqual"):
                    return bool(info.get("has_lombok_eq"))
                if m_name == "toString":
                    return bool(info.get("has_lombok_ts"))
                if m_name == "log":
                    return bool(info.get("has_lombok_log"))
                return False
            if ext in {".kt", ".kts"}:
                if prop:
                    prop_l = prop[0].lower() + prop[1:]
                    return bool(re.search(rf"\b(?:val|var)[ \t]+{re.escape(prop_l)}\b", code_search_txt))
                return bool(info.get("has_kt_data"))
            return False

        spans = info["spans"]
        enclosing = [(e_ln - s_ln, s_ln, e_ln, nm) for s_ln, e_ln, nm in spans if s_ln <= line_no <= e_ln]
        if enclosing:
            enclosing.sort()
            _, enc_s, _, enc_nm = enclosing[0]
            if enc_nm != meth:
                if ext in {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"} and meth not in info["decl_names"]:
                    if not re.search(rf"\b{re.escape(meth)}\b", code_search_txt):
                        return ("symbol_missing", f"{rel_p}:{line_no} (метод/функция {meth} не найден(а) в файле)")
                    return None
                return ("enclosing_method_differs", f"{rel_p}:{line_no} (в {enc_nm}() на строках {enc_s}..{enclosing[0][2]}, ожидался {meth}())")
            return None
        m_starts = [s_ln for s_ln, _, nm in spans if nm == meth]
        if m_starts and line_no < min(m_starts):
            return ("line_before_method_def", f"{rel_p}:{line_no} (до объявления {meth}() на строке {min(m_starts)})")
        if (not m_starts) and (not _is_generated_accessor(meth)) and not re.search(rf"\b{re.escape(meth)}\b", code_search_txt):
            return ("symbol_missing", f"{rel_p}:{line_no} (метод/функция {meth} не найден(а) в файле)")
        return None

    ev_by_id = {e["evidence_id"]: e for e in global_evidence}
    found = []
    seen_m = set()
    for p_o in assembled_problems:
        if p_o.get("grouping_basis") == "unresolved_remainder":
            continue
        pid_c = p_o["problem_id"]
        cand_rids = (p_o.get("representative_result_ids") or p_o.get("member_result_ids") or [])[:5]
        trace_blobs = []
        for rid_c in cand_rids:
            snaps_c, _, _ = load_raw_snaps_for_rid(rid_c)
            for tk in ("trace", "failed_step_trace"):
                for _, _, _, sn_c in snaps_c:
                    tv = sn_c.get(tk)
                    if isinstance(tv, str) and tv.strip():
                        trace_blobs.append((rid_c, tv))
                        break
        for eid_c in p_o.get("evidence_ids") or []:
            ev_c = ev_by_id.get(eid_c)
            if ev_c and ev_c.get("source_type") in ("stack_trace", "step_error") and isinstance(ev_c.get("quote"), str):
                trace_blobs.append((ev_c["result_id"], ev_c["quote"]))
        for rid_c, blob in trace_blobs:
            for kind_f, cls_q, raw_ref, lno, meth in _extract_frames(blob):
                rel_p = _resolve_jvm_frame(cls_q, raw_ref) if kind_f == "jvm" else _resolve_path_frame(raw_ref)
                if not rel_p:
                    continue
                chk = _check_frame(rel_p, lno, meth)
                if chk is None:
                    continue
                key_m = (pid_c, rel_p, lno, meth or "", chk[0])
                if key_m in seen_m:
                    continue
                seen_m.add(key_m)
                found.append({
                    "problem_id": pid_c,
                    "result_id": rid_c,
                    "path": rel_p,
                    "stack_line": lno,
                    "method": meth,
                    "reason": chk[0],
                    "detail": redact(chk[1]),
                })
                if len(found) >= 20:
                    return found
    return found

stack_line_mismatches = detect_stack_line_mismatches()
if stack_line_mismatches and not any(VERSION_WARN_RE.search(w) for w in cov_warnings):
    ex_str = "; ".join(m["detail"] for m in stack_line_mismatches[:3])
    if scope_obj["launch_revision"] is None:
        cov_warnings.append(redact(f"[stack-line-drift] Возможен запуск тестов из другой версии кода: ревизия в запуске не указана (revision_match=unknown), а номера строк стек-трейса не совпадают с текущим кодом репозитория ({ex_str}). Проверьте актуальность ветки/коммита перед использованием code_locations и patch_hints."))
    elif scope_obj["revision_match"] == "mismatch":
        cov_warnings.append(redact(f"[stack-line-drift] Ревизия запуска не совпадает с рабочей копией (revision_match=mismatch), и номера строк стек-трейса расходятся с текущим кодом ({ex_str}). Проверьте актуальность code_locations и patch_hints."))
    else:
        cov_warnings.append(redact(f"[stack-line-drift] Номера строк стек-трейса не совпадают с текущим кодом репозитория ({ex_str}) при revision_match={scope_obj['revision_match']} (repo_dirty={scope_obj['repo_dirty']}): тесты могли быть собраны из другой или локально изменённой версии кода."))

cov_obj = {
    "inventory": inv_comp,
    "details": details_status,
    "diagnosis": diag_status,
    "reported_results": m_pl.get("reported_total_elements"),
    "unique_results": unique_results,
    "passed": inv_counts.get("passed"),
    "skipped": inv_counts.get("skipped"),
    "muted": inv_counts.get("muted"),
    "hidden": inv_counts.get("hidden"),
    "passed_after_retry_count": inv_counts.get("passed_after_retry_count"),
    "active_failures": active_failures,
    "diagnosed_count": diagnosed_count,
    "provisional_count": provisional_count,
    "unresolved_count": unresolved_count,
    "limitations": limitations,
    "warnings": cov_warnings,
}

# 11. Sharding (active_failures > shard_threshold, chunked by BOTH count AND exact serialized UTF-8 byte cap!)
def chunk_by_count_and_bytes(items, max_items, max_bytes):
    chunks = []
    cur = []
    cur_est = 4
    def _ser_len(arr):
        return len((json.dumps(arr, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    for it in items:
        single_len = _ser_len([it])
        if single_len > max_bytes:
            fail(f"single shard item exceeds byte cap ({single_len}B > {max_bytes}B)")
        s_it = json.dumps(it, ensure_ascii=False, indent=2)
        it_delta = len(s_it.encode("utf-8")) + 2 * (s_it.count("\n") + 1) + 2
        if cur:
            too_many = len(cur) >= max_items
            near_cap = (cur_est + it_delta) > (max_bytes - 4096)
            if too_many or (near_cap and _ser_len(cur + [it]) > max_bytes):
                chunks.append(cur)
                cur = []
                cur_est = 4
        cur.append(it)
        cur_est += it_delta
    if cur:
        chunks.append(cur)
    return chunks

sharded = active_failures > shard_threshold
if sharded:
    res_files = []
    for c_idx, chunk in enumerate(chunk_by_count_and_bytes(results_list, SHARD_CHUNK_SIZE, MAX_SHARD_JSON_BYTES), 1):
        res_files.append(safe_write_json(trusted_run, chunk, "shards", f"results-{c_idx:03d}.json"))
    ev_files = []
    for c_idx, chunk in enumerate(chunk_by_count_and_bytes(global_evidence, SHARD_CHUNK_SIZE, MAX_SHARD_JSON_BYTES), 1):
        ev_files.append(safe_write_json(trusted_run, chunk, "shards", f"evidence-{c_idx:03d}.json"))
    for p_obj in assembled_problems:
        pid = p_obj["problem_id"]
        m_rel = safe_write_json(trusted_run, {
            "problem_id": pid,
            "member_result_ids": p_obj["member_result_ids"],
            "provisional_result_ids": p_obj["provisional_result_ids"],
        }, "shards", f"members-{pid}.json")
        p_obj["member_result_ids"] = []
        p_obj["provisional_result_ids"] = []
        p_obj["members_ref"] = m_rel
    shards_obj = {"results_files": res_files, "evidence_files": ev_files}
    root_results, root_evidence = [], []
else:
    shards_obj = None
    root_results, root_evidence = results_list, global_evidence

triage_doc = {
    "schema_version": "1.0",
    "analysis_only": True,
    "run_id": run_id,
    "generated_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "scope": scope_obj,
    "coverage": cov_obj,
    "shards": shards_obj,
    "results": root_results,
    "problems": assembled_problems,
    "evidence": root_evidence,
    "related_groups": related_groups,
    "passed_after_retry": par_out,
    "muted_failures": muted_out,
    "validation": {
        "structure": "not_checked",
        "membership": "not_checked",
        "evidence_quotes": "not_checked",
        "code_locations": "not_checked",
        "acquisition": expected_acq,
    },
}

out_rel = safe_write_json(trusted_run, triage_doc, "triage-result.json")
print(json.dumps({
    "ok": True,
    "triage_path": out_rel,
    "sharded": sharded,
    "active_failures": active_failures,
    "problems_count": len(assembled_problems),
    "evidence_count": len(global_evidence),
    "evidence_snapshots_written": len(written_snaps),
    "evidence_snapshots_reused": len(existing_snaps),
    "unresolved_evidence_snapshots": unresolved_snaps,
    "pending_limitations": pending_limitations,
    "stack_line_mismatches": stack_line_mismatches,
    "local_to_global_map": local_to_global_report,
}, ensure_ascii=False, indent=2))
```

**Fallback без Python (и профиль `minimal`):** в `workspace`/`isolated` без Python собери `triage-result.json` вручную строго по [`../../../schemas/triage-result.schema.json`](../../../schemas/triage-result.schema.json) и разделу 1 в [reporting.md](reporting.md) (ремаппинг `P<NNN>-E<NN>` → `E001`.. с дедупликацией по `(result_id, source_ref, quote)` во всех трёх полях ссылок, сохранение очищенных 4-польных `evidence/<EID>.json`, `validation.{structure,membership,evidence_quotes,code_locations}: "self_checked"` и честный `validation.acquisition`); в профиле `minimal` держи эквивалентную структуру только в памяти без записи на диск.
