# Опциональные рецепты на Python 3.8+ stdlib (для крупных прогонов и сверки)

Эти короткие рецепты используют **только стандартную библиотеку Python 3.8+** (`base64`, `collections`, `datetime`, `fnmatch`, `hashlib`, `json`, `os`, `pathlib`, `re`, `sys`). Они **необязательны**: базовый рабочий процесс полностью работает без Python.

## Правила использования рецептов

- Запускай одноразово через shell, **только если Python 3.8+ доступен и разрешён хостом**.
- **Никаких сохраняемых скриптов** внутри `alla-skills/` или репозитория автотестов.
- **Никакой сети, установки пакетов и записи вне `alla-runs/<project>/<launch>/<run-id>/`**.
- **Никакого `eval`/`exec`** над данными из TestOps; все рецепты проверяют на симлинки **и предков корня, и каждый сегмент пути** до `resolve()` и `mkdir()`, используют `os.path.commonpath` (Python 3.8+) и `open(..., "xb")` (`O_EXCL`), а также выполняют key-aware рекурсивное маскирование секретов во всех полях. *Граница гарантии:* статические проверки симлинков и `O_EXCL` защищают от предсуществующих симлинков и перезаписи в доверенном, эксклюзивно контролируемом `<run_dir>` (check-then-use; защита от конкурентной подмены директорий другим локальным процессом обеспечивается изоляцией окружения хоста).
- Если Python недоступен или запрещён — используй **Fallback без Python** под каждым рецептом и честно отмечай `validation.*: "self_checked"`.

## Навигация по рецептам (читай только нужный раздел!)

Не читай этот файл целиком по частям — найди нужный заголовок `## Рецепт N:` (он уникален в файле) и прочитай только его:

| Раздел | Когда нужен |
|---|---|
| Рецепт 1 | Крупный прогон (`>20` результатов) или сброшенные хостом spill-файлы страниц L0: дедупликация, связывание повторов, извлечение `launch_metadata`, сохранение очищенных `evidence/raw/<id>-L0.json` и запись `inventory/summary.json` |
| Рецепт 2 | Хост сбросил большой ответ MCP во временный spill-файл: безопасное ограниченное извлечение (сводка + `evidence/raw/<id>-L1|L2|L3.json` + приоритетное сохранение вложений, `--attachment` drilldown, `--save-attachments` второй проход с манифестом `-saved-pass-N.json` или страница списка `--list`) |
| Рецепт 3 | Шаг 6 (профили `workspace`/`isolated`): механическая проверка инвариантов `triage-result.json` и соседнего `manifest.json` |
| Рецепт 4 | Крупный прогон (`>20` активных падений): предварительный бакетинг и стратифицированная выборка для `alla-cluster` |

---

## Рецепт 1: Дедупликация страниц инвентаря, связывание повторов, метаданные запуска и сохранение L0-улик

**Аргументы:** `<run_dir> [full_launch|active_failures] [--launch-id <id>] [--project-id <id>] [page_or_spill_file ...]` (по умолчанию `full_launch` и чтение `<run_dir>/inventory/raw-pages/*.json`; передавай `--launch-id` и `--project-id`, если известны, чтобы проверять идентичность метаданных запуска на L0)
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
U_WORD_ESC_RE = re.compile(r"(\\+)u00([2-7][0-9a-fA-F])")
JSON_STR_END_RE = re.compile(r'\\*"\s*(?:[}\]]|,\s*(?:\\*"|[\{\[]))')
JSON_KEY_LINE_RE = re.compile(r'(?:\\*")[^"\r\n]{1,120}(?:\\*")\s*:')
SENSITIVE_KEY_RE = re.compile(r"(?i)(password|passwd|secret|token|api[-_]?key|access[-_]?token|auth|credential|private[-_]?key|cookie)")
REV_KEY_RE = re.compile(r"^(?:git[._-]?(?:commit|sha|rev(?:ision)?)|commit(?:[._-]?sha)?|vcs[._-]?rev(?:ision)?|build[._-]?rev(?:ision)?|ci[._-]?commit[._-]?sha|revision)$", re.I)
REV_VAL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/@-]{3,63}$")
SECRET_RES = (
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"), "[REDACTED]"),
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*"), "[REDACTED]"),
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

def redact(text):
    if not isinstance(text, str):
        return ""
    text = clean_utf8(text)
    if "u00" in text and "\\" in text:
        text = U_WORD_ESC_RE.sub(_decode_u_word, text)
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
- Одиночный результат (`L1`/`L2`/`L3`): `<spill_json_or_dash> <run_dir_or_dash> <expected_result_id> [--level L1|L2|L3] [comma_corr_keys]` *(сводка ≤ 8192 байт UTF-8; передай `-` вместо `<spill_json>` для чтения короткого inline JSON ответа MCP из `stdin` — например при падении в `@BeforeAll`/setup без spill-файла — и всегда передавай `--level L3` при разборе ответа L3, чтобы `acquisition_level: "L3"` и канонический `evidence/raw/<expected_result_id>-L3.json` создавались автоматически даже при пустых `scenario`/`fixtures`/`attachments` (`empty_l3_details: true`) или одном скриншоте, а наличие реальных непустых текстовых вложений отдельно отражалось в `has_text_attachments: true|false`; при передаче `<run_dir>` автоматически сохраняет ограниченную ≤ 1 МБ очищенную выдержку результата в неизменяемый `evidence/raw/<expected_result_id>-L1.json` / `-L2.json` / `-L3.json` (при новом содержимом того же уровня — версионированный `-v2.json`..`-v9.json`), очищенные текстовые вложения в `evidence/attachments/<expected_result_id>/` **в строгом порядке приоритета** — шаг падения с ошибкой/прямой корреляцией → прямое совпадение `correlation_id` результата/шага + ошибка в том же событии → прямое совпадение `correlation_id` результата/шага → 1-hop от прямого `correlation_id` → расширенные корреляции из других вложений → прочие ошибки → `own_attachment` → прочие — и скриншоты в `evidence/screenshots/<expected_result_id>/`)*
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
- классификация вложений по байтовому лимиту (10 МБ UTF-8), разделение границ событий для JSON-массивов, запрет 1-hop расширения на неоднозначных многооперационных строках, значения корреляции длиной 1–256 символов, **приоритет отбора и сжатия строк `ERROR`/ненулевой бизнес-`*Code` (`statusCode`, `bankErrorCode`, `resultCode` и т.д.)/непустой `*errorMessage`/`HTTP 4xx–5xx` > `WARN` > `INFO`** (без ложных срабатываний на `statusCode: 200`/`errorCode: 0`/`errorMessage: null`), непустая fallback-выдержка (первые 4 + последние 4 непустые строки с `fallback_excerpt: true`, включая непустой ответ вроде `[]`) для `own_attachment` без явных маркеров ошибки и **центрированное окно 600 символов** вокруг совпадения ошибки/бизнес-кода на длинных строках логов пода;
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
U_WORD_ESC_RE = re.compile(r"(\\+)u00([2-7][0-9a-fA-F])")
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
JSON_STR_END_RE = re.compile(r'\\*"\s*(?:[}\]]|,\s*(?:\\*"|[\{\[]))')
JSON_KEY_LINE_RE = re.compile(r'(?:\\*")[^"\r\n]{1,120}(?:\\*")\s*:')
SECRET_RES = (
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"), "[REDACTED]"),
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*"), "[REDACTED]"),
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

def redact(text):
    if not isinstance(text, str):
        return ""
    text = clean_utf8(text)
    if "u00" in text and "\\" in text:
        text = U_WORD_ESC_RE.sub(_decode_u_word, text)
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

seed_pairs = frozenset(extract_pairs(f"{msg}\n{trace}\n{step_msg or ''}\n{step_trace or ''}"))
own_pairs = set(seed_pairs)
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
            for k, vs in by_key.items():
                for v in vs:
                    own_pairs.add((k, v))
                    if aid in all_step_atts:
                        step_corr_pairs.add((k, v))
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
    text_atts.append((aid, name, red_content, kind, idx, cat_pos, has_own_corr))

OK_CODES = frozenset({
    "0", "00", "000", "0000",
    "ok", "success", "succeeded", "passed", "accepted", "true", "false", "null", "none", "nil",
})
HTTP_OK_CODES = frozenset({"200", "201", "202", "204"})
ZERO_NUM_RE = re.compile(r"^[+-]?0+(?:\.0+)?$")
ERR_CODE_KEY_RE = re.compile(r"(?:err|error|fault)_?code$", re.I)
BIZ_CODE_KV_RE = re.compile(
    r'(?:\\*["\'])?\b([A-Za-z0-9_]*(?:status|result|return|response|err|error|fault)_?code)\b(?:\\*["\'])?\s*[:=]\s*(?:\\*["\'])?([+-]?[A-Za-z0-9][A-Za-z0-9_.-]{0,39})(?:\\*["\'])?',
    re.I,
)
BIZ_CODE_SP_RE = re.compile(
    r'\b([A-Za-z0-9_]*(?:status|result|return|response|err|error|fault)_?code)\s+([+-]?\d[A-Za-z0-9_.-]{0,39}|[A-Z]{1,8}[-_]\d[A-Za-z0-9_.-]{0,31})\b',
    re.I,
)
BIZ_CODE_XML_RE = re.compile(
    r'<(?:[A-Za-z0-9_.-]+:)?([A-Za-z0-9_]*(?:status|result|return|response|err|error|fault)_?code)\b[^>]*>\s*([+-]?[A-Za-z0-9][A-Za-z0-9_.-]{0,39})\s*</',
    re.I,
)
BIZ_ERR_MSG_RE = re.compile(
    r'(?:\\*["\'])?\b[A-Za-z0-9_]*(?:err|error|fault)_?(?:message|msg|text|desc(?:ription)?|string)\b(?:\\*["\'])?\s*[:=]\s*'
    r'(?:(?:\\*")([^\r\n"]+)(?:\\*")|\'([^\r\n\']+)\'|([^\s"\',;}\]]+))',
    re.I,
)
BIZ_ERR_MSG_XML_RE = re.compile(
    r'<(?:[A-Za-z0-9_.-]+:)?[A-Za-z0-9_]*(?:err|error|fault)_?(?:message|msg|text|desc(?:ription)?|string)\b[^>]*>\s*([^<\r\n]+?)\s*</',
    re.I,
)
BIZ_FAIL_STATUS_RE = re.compile(
    r'(?:\\*["\'])?\b(?:status|state|result|outcome)\b(?:\\*["\'])?\s*[:=]\s*(?:\\*["\'])?(?:FAILED|ERROR|REJECTED|DECLINED|DENIED|FAULT|ABORTED|TIMEOUT|TIMED_OUT|UNSUCCESSFUL)(?:\\*["\'])?\b',
    re.I,
)
err_re = re.compile(
    r"(?:\b(?:ERROR|FATAL|SEVERE|CRITICAL|PANIC|Traceback)\b"
    r"|\b[A-Za-z0-9_]*Exception\b"
    r"|Caused\s+by:"
    r"|(?-i:\"s\"\s*:\s*\"[EF]\")"
    r"|\"(?:level|lvl)\"\s*:\s*(?:3|4|5|50|60)(?=[,\s}])"
    r"|(?-i:\bAMQ\d{4}[EST]:)"
    r"|####<[^<>\r\n]{1,120}>\s*<(?:Error|Critical|Alert|Emergency)>"
    r"|(?-i:\bBEA-(?!000000\b)\d{6}\b)"
    r"|\b(?:connection\s+(?:refused|reset|closed|timed?\s*out)|socket\s+closed|disk\s+full|out\s+of\s+memory|broken\s+pipe|deadlock|segmentation\s+fault)\b"
    r"|\bHTTP(?:/[0-9.]+)?\s+[45]\d\d\b)",
    re.I,
)
warn_re = re.compile(r"\b(WARN|WARNING)\b.*\b(rejected|timed out|declined|denied|blocked|refused|unauthorized|forbidden)\b", re.I)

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

def find_nonzero_biz_span(ln):
    for rx in (BIZ_CODE_KV_RE, BIZ_CODE_SP_RE, BIZ_CODE_XML_RE):
        for m in rx.finditer(ln):
            if not _is_ok_code(m.group(1), m.group(2)):
                return m.span()
    for m in BIZ_ERR_MSG_RE.finditer(ln):
        val = m.group(1) or m.group(2) or m.group(3) or ""
        if not _is_ok_msg(val):
            return m.span()
    for m in BIZ_ERR_MSG_XML_RE.finditer(ln):
        if not _is_ok_msg(m.group(1)):
            return m.span()
    return None

def line_priority(ln):
    if err_re.search(ln) or BIZ_FAIL_STATUS_RE.search(ln) or find_nonzero_biz_span(ln) is not None:
        return 2
    if warn_re.search(ln):
        return 1
    return 0

def clip_line_window(red_ln, limit=MAX_LINE_CHARS, corr_vals=()):
    global was_truncated
    if len(red_ln) <= limit:
        return red_ln
    was_truncated = True
    span = find_nonzero_biz_span(red_ln)
    if span is None:
        m = BIZ_FAIL_STATUS_RE.search(red_ln) or err_re.search(red_ln) or warn_re.search(red_ln)
        if m:
            span = m.span()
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
base_pairs = frozenset(own_pairs)
direct_hop1_discovered = set()
hop1_discovered = set()
for aid, name, content, kind, _, _, _ in text_atts:
    if kind == "own_attachment":
        continue
    _, ev_iter = open_log_events(content)
    for _, ev_text in ev_iter:
        if direct_pairs and line_matches_pairs(ev_text, direct_pairs):
            ev_pairs = extract_pairs(ev_text)
            if not event_is_ambiguous_multi_op(ev_pairs):
                direct_hop1_discovered.update(ev_pairs)
                hop1_discovered.update(ev_pairs)
        elif base_pairs and line_matches_pairs(ev_text, base_pairs):
            ev_pairs = extract_pairs(ev_text)
            if not event_is_ambiguous_multi_op(ev_pairs):
                hop1_discovered.update(ev_pairs)
direct_hop1_pairs = frozenset(direct_hop1_discovered) - direct_pairs
final_pairs = base_pairs | frozenset(hop1_discovered)
corr_vals = tuple(sorted({v for _, v in final_pairs if len(v) >= 4}, key=len, reverse=True))

log_extracts = []
extract_prios = []
extract_line_keys = []
extract_tiers = []
save_candidates = []
for ex_pos, (aid, name, content, kind, orig_idx, cat_pos, has_own_corr) in enumerate(text_atts):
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
    if kind == "own_attachment":
        cands_by_idx = {}
        prev_lines = []
        after_rem = 0
        head_nonempty, tail_nonempty = [], []
        nonempty_count = 0
        for ev_i, (lineno, ev_text) in enumerate(ev_iter):
            prio = line_priority(ev_text)
            has_txt = bool(ev_text.strip())
            ev_m_dir = bool(direct_pairs and line_matches_pairs(ev_text, direct_pairs))
            ev_m_h1 = (not ev_m_dir) and bool(direct_hop1_pairs and line_matches_pairs(ev_text, direct_hop1_pairs))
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
        if direct_pairs and line_matches_pairs(content, direct_pairs):
            direct_any = True
            if own_max_p >= 2 and not direct_same_event_err:
                if is_single_struct:
                    direct_same_event_err = True
                else:
                    direct_att_err = True
        elif direct_hop1_pairs and line_matches_pairs(content, direct_hop1_pairs):
            direct_h1_any = True
            if own_max_p >= 2 and is_single_struct:
                direct_h1_err = True
    else:
        candidates = []
        for lineno, ev_text in ev_iter:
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
        candidates.sort(key=lambda x: (-x[0], -x[1], x[2]))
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
    tier = (
        0 if (is_step and (direct_same_event_err or direct_any or max_p >= 2)) else
        1 if direct_same_event_err else
        2 if direct_att_err else
        3 if direct_any else
        4 if direct_h1_err else
        5 if direct_h1_any else
        6 if expanded_err else
        7 if expanded_any else
        8 if (max_p >= 2) else
        9 if is_step else
        10 if (kind == "own_attachment" and (max_p >= 1 or has_own_corr)) else
        11 if (kind == "own_attachment") else
        12
    )
    extract_tiers.append(tier)
    save_candidates.append(((tier, -max_p, len(content), orig_idx), ex_pos, cat_pos, orig_idx, aid, name, content))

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
        enumerate(zip(log_extracts, extract_prios, extract_tiers)),
        key=lambda t: (0 if t[1][0].get("saved_to") else 1, t[1][2], -max(t[1][1], default=-1), bool(t[1][0]["fallback_excerpt"]), -len(t[1][0]["lines"]), t[0]),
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
    enumerate(zip(log_extracts, extract_prios, extract_tiers, extract_line_keys)),
    key=lambda t: (t[1][2], -max(t[1][1], default=-1), bool(t[1][0]["fallback_excerpt"]), -len(t[1][0]["lines"]), t[0]),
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
- в дисковом режиме (без `--standalone`, а также при наличии `manifest.json` с `host_profile` `workspace`/`isolated`) при `active_failures > 0` обязательны `<run_dir>/fingerprints/active.json`, валидные `<run_dir>/diagnoses/P<NNN>.json` (для всех проблем кроме валидного `unresolved_remainder` по `reporting.md`) и канонический `<run_dir>/evidence/raw/<rid>-L3.json` (для L3-представителей; включая пустые `@BeforeAll`/setup-ответы, создаваемые Рецептом 2 с `--level L3` через spill-файл или `stdin` `-`): проверяет обязательный L3 независимо от финальной категории (поиск в логе/журнале, голый `HTTP 4xx`/`500` кроме `502`/`503`/`504`, таймаут, `unknown`, запрос L3 в `needs_more_details[]`), политику отказа **строго** из 2 статусов (`skipped_budget`/`skipped_unsafe` с запретом `skipped_unsafe` при наличии защиты хоста и запретом успешного L3 без защиты/`expand`; технические сбои `unavailable`/`spilled_inaccessible` проверяются отдельно с записью на каждый `result_id` в `manifest.warnings`), запрет оставлять незакрытые `needs_more_details[]` без допустимого отказа, позитивную классификацию реальных логов приложения (исключая служебные маркеры `Action`/сбора логов подов, дампы БД/SQL, HTML, тела `TrRq`/`TrRs`, HTTP и логи раннера, а также здоровые `INFO`-логи других сервисов, общие логи с `operation_matched: false` или честно отмеченные `operation_log_status == "missing"`), точную привязку `source_type == "application_log"` для улик успешно собранных L3-представителей к релевантному зарегистрированному вложению (с каноническим форматом и диапазоном строк `source_ref`, понятными ошибками формата, незарегистрированного файла, `operation_matched: false` и кросс-файлового несовпадения, с `check_sensitive=True` и общим лимитом чтения ≤ 32 МБ), отдельные строки отказов/сбоев на каждый результат в `coverage.limitations` и `coverage.details != "complete"` (`validation.acquisition != "complete"`).

```python
import datetime, json, os, pathlib, re, sys

MAX_SHARD_BYTES = 10 * 1024 * 1024
MAX_FP_BYTES = 20 * 1024 * 1024
MAX_SOURCE_BYTES = 2 * 1024 * 1024
MAX_SHOT_BYTES = 6 * 1024 * 1024
MAX_AGGREGATE_ATT_BYTES = 32 * 1024 * 1024
SYSTEM_SYMLINKS = frozenset({"/tmp", "/var", "/etc"})
SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
CANONICAL_EID_RE = re.compile(r"^E[0-9]{2,}$")
PROBLEM_ID_RE = re.compile(r"^P[0-9]{3,}$")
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
NON_GATEWAY_HTTP_RE = re.compile(r"(?i)(?:expected(?:[ \t]+status(?:[ \t]+code)?)?[ \t]*:?[ \t]*<?\d{3}>?[ \t]+but[ \t]+was[ \t]*:?[ \t]*<?(4\d\d|500|501|505|5[1-9]\d)>?|\bhttp(?:/[0-9.]+)?[ \t]+(4\d\d|500|501|505|5[1-9]\d)\b|\bstatus(?:[ \t]*code)?[ \t]*[:=][ \t]*(4\d\d|500|501|505|5[1-9]\d)\b)")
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
STATE_REASON_RES = {
    "skipped_budget": re.compile(r"(?i)(?:бюджет|лимит|ограничен|контекст|токен|вызов|исчерпан|\b(?:budget|limit|quota|context|token|cap|exhausted)\b|\b\d+/\d+\b)"),
    "skipped_unsafe": re.compile(r"(?i)(?:защит|небезопас|опасн|без\s+огранич|\b(?:bounded|spill|isolated|unsafe|protection|unbounded|minimal)\b)"),
    "unavailable": re.compile(r"(?i)(?:недоступ|не\s+поддерж|ошибк|сбой|отсутств|\b(?:expand|unavailable|unsupported|error|failed|mcp)\b)"),
    "spilled_inaccessible": re.compile(r"(?i)(?:нечитаем|недоступ|разбор|парс|бит\w*|\b(?:spill|inaccessible|unreadable|parse|corrupt)\b)"),
    "truncated": re.compile(r"(?i)(?:обрез|усеч|неполн|лимит|вложени|\b(?:truncated|truncation|partial|limit|exceeded|unsaved|cap)\b)"),
    "partial": re.compile(r"(?i)(?:обрез|усеч|неполн|лимит|вложени|\b(?:truncated|truncation|partial|limit|exceeded|unsaved|cap)\b)"),
    "unresolved_remainder": re.compile(r"(?i)(?:бюджет|лимит|контекст|не\s+разобран|остаток|не\s+диагност|\b(?:budget|limit|context|unresolved|remainder|uninspected)\b)"),
}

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
    errors.append(f"invalid validation.acquisition: {val_obj.get('acquisition')!r}")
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
        errors.append(f"invalid coverage.{ck}: {cov.get(ck)!r}")
for lk in ("limitations", "warnings"):
    if not isinstance(cov.get(lk), list) or not all(isinstance(x, str) for x in cov[lk]):
        errors.append(f"invalid coverage.{lk}: expected list of strings")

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
    alnum = sum(ch.isalnum() for ch in str(e.get("quote", "")))
    if alnum < 8:
        errors.append(f"{eid}: quote too short ({alnum} alnum chars)")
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
    for req_plist in ("member_result_ids", "provisional_result_ids", "representative_result_ids", "evidence_ids", "code_locations", "patch_hints", "missing_evidence"):
        if not isinstance(p.get(req_plist), list):
            errors.append(f"{pid}: missing or invalid list {req_plist}")
    if "members_ref" not in p:
        errors.append(f"{pid}: missing required key members_ref")
    if "cause" not in p:
        errors.append(f"{pid}: missing required key cause")
    if not isinstance(p.get("title"), str) or not p["title"].strip():
        errors.append(f"{pid}: missing title")
    if not isinstance(p.get("symptom"), str) or not p["symptom"].strip():
        errors.append(f"{pid}: missing symptom")
    if not isinstance(p.get("recommendations"), list) or not p["recommendations"]:
        errors.append(f"{pid}: recommendations must be non-empty list")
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
    prob_members_map[pid] = (list(m_list), list(pr_list), list(rep_list))
    reps = set(rep_list)
    if not reps.issubset(both):
        errors.append(f"{pid}: representative_result_ids not subset of problem members")

    for rid in both:
        if rid in assigned_owner:
            errors.append(f"result_id {rid} assigned to both {assigned_owner[rid][0]} and {pid}")
        assigned_owner[rid] = (pid, "member" if rid in members else "provisional")

    def check_ev_ownership(eid, ctx):
        if eid not in ev_map:
            errors.append(f"{pid}: {ctx} references unknown evidence_id {eid}")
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
            errors.append(f"{pid}: category=unknown requires cause=null")
        if not p.get("missing_evidence"):
            errors.append(f"{pid}: category=unknown requires non-empty missing_evidence")
    else:
        if not p.get("cause"):
            errors.append(f"{pid}: category={cat} requires non-empty cause")
        if not p_evs:
            errors.append(f"{pid}: category={cat} requires >=1 evidence")
        if cat in ("application", "data"):
            non_shot = [e for e in p_evs if e.get("source_type") != "screenshot_visible_text"]
            if not non_shot:
                errors.append(f"{pid}: category={cat} cannot rely solely on screenshots")
            elif all(BARE_ERROR_RE.match(e.get("quote", "")) for e in non_shot):
                errors.append(f"{pid}: category={cat} cannot rely solely on bare assertion or bare HTTP status")

    def norm_code_path(path_s):
        if not isinstance(path_s, str):
            return ""
        p_norm = path_s.strip().replace("\\", "/")
        while p_norm.startswith("./"):
            p_norm = p_norm[2:]
        return p_norm

    def extract_code_ref_path(src_ref):
        if not isinstance(src_ref, str):
            return ""
        s = src_ref.strip()
        s = re.split(r"\s+·\s+", s, maxsplit=1)[0].strip()
        s = re.sub(r"\s+\((?:lines?|строк[аи]?|стр\.?)\b[^)]*\)\s*$", "", s, flags=re.I)
        s = re.sub(r"#[^\s/]+$", "", s)
        s = re.sub(r":\d+(?:[-–]\d+)?$", "", s)
        return norm_code_path(s)

    loc_map = {}
    loc_list = p.get("code_locations") if isinstance(p.get("code_locations"), list) else []
    for loc in loc_list:
        if not isinstance(loc, dict):
            errors.append(f"{pid}: code_location must be object")
            continue
        code_checked = True
        lid = loc.get("id")
        if not isinstance(lid, str) or not lid.strip():
            errors.append(f"{pid}: code_location missing valid non-empty string id: {lid!r}")
        elif lid in loc_map:
            errors.append(f"{pid}: duplicate code_location id {lid}")
        else:
            loc_map[lid] = loc
        if loc.get("inspected") is not True:
            errors.append(f"{pid}: code_location {lid} must have inspected=true")
        for eid in (loc.get("evidence_ids") if isinstance(loc.get("evidence_ids"), list) else []):
            check_ev_ownership(eid, f"code_location {lid}")
        ls, le = loc.get("line_start"), loc.get("line_end")
        if not isinstance(ls, int) or ls < 1:
            errors.append(f"{pid}: invalid line_start {ls} in {loc.get('path')}")
        elif le is not None and (not isinstance(le, int) or le < ls):
            errors.append(f"{pid}: reversed/invalid line range {ls}..{le} in {loc.get('path')}")
        try:
            text = safe_read_file(repo_raw, loc["path"], MAX_SOURCE_BYTES, check_sensitive=True)
            nlines = len(text.splitlines())
            if isinstance(ls, int) and (ls > nlines or (isinstance(le, int) and le > nlines)):
                errors.append(f"{pid}: line out of range in {loc['path']} (max {nlines})")
        except Exception as exc:
            errors.append(f"{pid}: code_location error: {exc}")

    hint_list = p.get("patch_hints") if isinstance(p.get("patch_hints"), list) else []
    for hint in hint_list:
        if not isinstance(hint, dict):
            errors.append(f"{pid}: patch_hint must be object")
            continue
        if hint.get("target") not in PATCH_TARGET_ENUM:
            errors.append(f"{pid}: invalid patch_hint target {hint.get('target')!r}")
        if hint.get("target") == "autotest":
            if not isinstance(hint.get("location_ref"), str) or not hint["location_ref"].strip():
                errors.append(f"{pid}: autotest patch_hint requires non-empty location_ref")
            if not isinstance(hint.get("verification_hint"), str) or not hint["verification_hint"].strip():
                errors.append(f"{pid}: autotest patch_hint requires non-empty verification_hint")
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
for rg in related:
    pids = rg.get("problem_ids", [])
    if len(pids) < 2 or len(pids) != len(set(pids)):
        errors.append(f"{rg.get('group_id')}: requires >=2 unique problem_ids")
    rg_cats = set()
    for pid in pids:
        if pid not in prob_map:
            errors.append(f"{rg['group_id']}: unknown problem_id {pid}")
            continue
        if pid in seen_in_rg:
            errors.append(f"problem_id {pid} in multiple related_groups")
        seen_in_rg.add(pid)
        p = prob_map[pid]
        if p.get("category") == "unknown" or p.get("consistency") == "mixed_problems":
            errors.append(f"{rg['group_id']}: ineligible problem {pid} ({p.get('category')}/{p.get('consistency')})")
        rg_cats.add(p.get("category"))
    if len(rg_cats) > 1:
        errors.append(f"{rg['group_id']}: mixes categories {sorted(rg_cats)}")

# 8. Согласованность validation.acquisition
rank = {"unavailable": 0, "partial": 1, "complete": 2}
expected_acq = min((cov.get("inventory", "unavailable"), cov.get("details", "unavailable")), key=lambda x: rank.get(x, 0))
if val_obj.get("acquisition") != expected_acq:
    errors.append(f"validation.acquisition={val_obj.get('acquisition')} != expected {expected_acq}")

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
    errors.extend(m_errs)
    manifest_status = "mechanically_checked" if not m_errs else "failed"
elif not standalone_mode:
    errors.append("manifest.json: missing required sibling manifest in disk-backed run (use --standalone only for isolated fixtures)")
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
    return bool(re.search(rf"(?<![A-Za-z0-9_]){re.escape(tok)}(?![A-Za-z0-9_])", text))

def _has_state_reason(line, state_tok, tokens):
    rem = line
    for t in tokens:
        rem = re.sub(rf"(?<![A-Za-z0-9_]){re.escape(t)}(?![A-Za-z0-9_])", " ", rem)
    rx = STATE_REASON_RES.get(state_tok)
    if rx is None:
        return sum(ch.isalnum() for ch in rem) >= 4
    return bool(rx.search(rem))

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
    errors.append("fingerprints/active.json is a symlink")
elif fp_file.exists():
    try:
        fps_raw = json.loads(safe_read_file(run_dir_raw, "fingerprints/active.json", MAX_FP_BYTES))
        if not isinstance(fps_raw, list):
            errors.append("fingerprints/active.json must be a JSON list")
        else:
            fp_loaded = True
            for fp_idx, fp in enumerate(fps_raw):
                if not isinstance(fp, dict):
                    errors.append(f"fingerprints/active.json[{fp_idx}] must be an object")
                    continue
                frid = fp.get("result_id")
                if not isinstance(frid, str) or not SAFE_ID_RE.fullmatch(frid):
                    errors.append(f"fingerprints/active.json[{fp_idx}] invalid result_id: {frid!r}")
                    continue
                if frid in fp_map:
                    errors.append(f"fingerprints/active.json duplicate result_id: {frid}")
                    continue
                if fp.get("acquisition_level") not in ACQ_LEVEL_ENUM:
                    errors.append(f"fingerprints/active.json[{frid}] invalid acquisition_level: {fp.get('acquisition_level')!r}")
                if fp.get("acquisition_state") not in ACQ_STATE_ENUM:
                    errors.append(f"fingerprints/active.json[{frid}] invalid acquisition_state: {fp.get('acquisition_state')!r}")
                fp_map[frid] = fp
    except Exception as exc:
        errors.append(f"fingerprints/active.json error: {exc}")
elif disk_backed_run and active > 0:
    errors.append("fingerprints/active.json: missing required fingerprints file in disk-backed run (use --standalone only for isolated fixtures)")

def _validate_diag_obj(pid_d, d_obj, p_obj):
    if d_obj.get("schema_version") != "1.0":
        errors.append(f"diagnoses/{pid_d}.json: invalid or missing schema_version")
    if d_obj.get("problem_id") != pid_d:
        errors.append(f"diagnoses/{pid_d}.json: problem_id mismatch ({d_obj.get('problem_id')!r})")
    d_cat = d_obj.get("category")
    if d_cat not in CAT_ENUM:
        errors.append(f"diagnoses/{pid_d}.json: invalid or missing category {d_cat!r}")
    elif d_cat != p_obj.get("category"):
        errors.append(f"diagnoses/{pid_d}.json: category ({d_cat}) != triage problem category ({p_obj.get('category')})")
    if d_obj.get("consistency") not in CONS_ENUM:
        errors.append(f"diagnoses/{pid_d}.json: invalid or missing consistency")
    if d_obj.get("confidence") not in CONF_ENUM:
        errors.append(f"diagnoses/{pid_d}.json: invalid or missing confidence")
    if d_obj.get("suggested_next_action") not in NEXT_ACTION_ENUM:
        errors.append(f"diagnoses/{pid_d}.json: invalid or missing suggested_next_action")
    if not isinstance(d_obj.get("title"), str) or not d_obj["title"].strip():
        errors.append(f"diagnoses/{pid_d}.json: missing non-empty title")
    if not isinstance(d_obj.get("symptom"), str) or not d_obj["symptom"].strip():
        errors.append(f"diagnoses/{pid_d}.json: missing non-empty symptom")
    if "cause" not in d_obj:
        errors.append(f"diagnoses/{pid_d}.json: missing required key cause")
    elif d_cat == "unknown" and d_obj["cause"] is not None:
        errors.append(f"diagnoses/{pid_d}.json: category=unknown requires cause=null")
    elif d_cat in CAT_ENUM and d_cat != "unknown" and (not isinstance(d_obj["cause"], str) or not d_obj["cause"].strip()):
        errors.append(f"diagnoses/{pid_d}.json: category={d_cat} requires non-empty cause")
    for dk in ("inspected_result_ids", "evidence", "code_locations", "patch_hints", "missing_evidence"):
        if not isinstance(d_obj.get(dk), list):
            errors.append(f"diagnoses/{pid_d}.json: missing or invalid list {dk}")
    if d_cat == "unknown":
        if isinstance(d_obj.get("missing_evidence"), list) and not d_obj["missing_evidence"]:
            errors.append(f"diagnoses/{pid_d}.json: category=unknown requires non-empty missing_evidence")
    elif d_cat in CAT_ENUM:
        if isinstance(d_obj.get("inspected_result_ids"), list) and not d_obj["inspected_result_ids"]:
            errors.append(f"diagnoses/{pid_d}.json: category={d_cat} requires non-empty inspected_result_ids")
        if isinstance(d_obj.get("evidence"), list) and not d_obj["evidence"]:
            errors.append(f"diagnoses/{pid_d}.json: category={d_cat} requires non-empty evidence")
    if d_obj.get("consistency") == "mixed_problems":
        if not isinstance(d_obj.get("consistency_notes"), str) or not d_obj["consistency_notes"].strip():
            errors.append(f"diagnoses/{pid_d}.json: mixed_problems requires non-empty consistency_notes")
        sc_d = d_obj.get("split_candidates")
        if not isinstance(sc_d, list) or len(sc_d) < 2:
            errors.append(f"diagnoses/{pid_d}.json: mixed_problems requires split_candidates with >=2 items")
    if "needs_more_details" in d_obj and not isinstance(d_obj["needs_more_details"], list):
        errors.append(f"diagnoses/{pid_d}.json: needs_more_details must be a list (not null)")
    if not isinstance(d_obj.get("recommendations"), list) or not d_obj["recommendations"]:
        errors.append(f"diagnoses/{pid_d}.json: recommendations must be non-empty list")

diag_map = {}
diag_dir = run_dir_raw / "diagnoses"
if diag_dir.is_symlink():
    errors.append("diagnoses directory is a symlink")
else:
    for pid, p in prob_map.items():
        diag_file = diag_dir / f"{pid}.json"
        if diag_file.is_symlink():
            errors.append(f"diagnoses/{pid}.json is a symlink")
            continue
        if diag_file.exists():
            try:
                diag_obj = json.loads(safe_read_file(run_dir_raw, f"diagnoses/{pid}.json", MAX_SHARD_BYTES))
                if not isinstance(diag_obj, dict):
                    errors.append(f"diagnoses/{pid}.json must be a JSON object")
                else:
                    _validate_diag_obj(pid, diag_obj, p)
                    diag_map[pid] = diag_obj
            except Exception as exc:
                errors.append(f"diagnoses/{pid}.json error: {exc}")
        elif disk_backed_run and p.get("grouping_basis") != "unresolved_remainder":
            errors.append(f"diagnoses/{pid}.json: missing required diagnosis file in disk-backed run (use --standalone only for isolated fixtures)")

ev_root_dir = run_dir_raw / "evidence"
raw_ev_dir = ev_root_dir / "raw"
att_root_dir = ev_root_dir / "attachments"
shot_root_dir = ev_root_dir / "screenshots"
raw_dir_ok = not (ev_root_dir.is_symlink() or raw_ev_dir.is_symlink())
if raw_ev_dir.is_symlink():
    errors.append("evidence/raw directory is a symlink")
if att_root_dir.is_symlink():
    errors.append("evidence/attachments directory is a symlink")
if shot_root_dir.is_symlink():
    errors.append("evidence/screenshots directory is a symlink")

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
        errors.append(f"evidence/raw/{canon_name} is a symlink")
        return meta
    if not canon_file.exists():
        for v in range(2, 10):
            vf = raw_ev_dir / f"{rid}-L3-v{v}.json"
            if vf.is_symlink() or vf.exists():
                errors.append(f"evidence/raw/{rid}-L3-v{v}.json present without required canonical evidence/raw/{canon_name}")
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
            errors.append(f"evidence/raw/{cn} is a symlink")
            continue
        if not cf.exists():
            continue
        try:
            sn = json.loads(safe_read_file(run_dir_raw, f"evidence/raw/{cn}", MAX_SHARD_BYTES))
        except Exception as exc:
            errors.append(f"evidence/raw/{cn} error: {exc}")
            continue
        if not isinstance(sn, dict) or str(sn.get("result_id")) != rid:
            errors.append(f"evidence/raw/{cn}: invalid L3 snapshot or result_id mismatch")
            continue
        if sn.get("acquisition_level") != "L3":
            errors.append(f"evidence/raw/{cn}: acquisition_level must be 'L3', got {sn.get('acquisition_level')!r}")
            continue
        if not isinstance(sn.get("all_attachments"), list):
            errors.append(f"evidence/raw/{cn}: missing required all_attachments list")
            continue
        if "has_text_attachments" in sn and type(sn["has_text_attachments"]) is not bool:
            errors.append(f"evidence/raw/{cn}: has_text_attachments must be boolean")
        if "empty_l3_details" in sn and type(sn["empty_l3_details"]) is not bool:
            errors.append(f"evidence/raw/{cn}: empty_l3_details must be boolean")
        if "requested_level" in sn and sn["requested_level"] is not None and sn["requested_level"] not in ("L1", "L2", "L3"):
            errors.append(f"evidence/raw/{cn}: invalid requested_level {sn['requested_level']!r}")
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
                errors.append(f"evidence/raw/{cn}: all_attachments entry must be object")
                continue
            ak = a.get("kind")
            anm = str(a.get("name") or "").strip()
            aaid = str(a.get("attachment_id") or "").strip()
            sv_to = a.get("saved_to")
            if ak not in (TEXT_ATT_KINDS | NON_TEXT_ATT_KINDS):
                errors.append(f"evidence/raw/{cn}: unknown attachment kind {ak!r} for {anm or aaid}")
                continue
            if ak == "image":
                if isinstance(sv_to, str) and sv_to.strip():
                    if not sv_to.startswith(f"evidence/screenshots/{rid}/"):
                        errors.append(f"evidence/raw/{cn}: image saved_to must be under evidence/screenshots/{rid}/, got {sv_to!r}")
                    else:
                        try:
                            safe_check_file(run_dir_raw, sv_to, MAX_SHOT_BYTES, check_sensitive=True)
                        except Exception as exc:
                            errors.append(f"evidence/raw/{cn}: invalid screenshot saved_to {sv_to!r}: {exc}")
                continue
            if ak in NON_TEXT_ATT_KINDS:
                if isinstance(sv_to, str) and sv_to.strip():
                    errors.append(f"evidence/raw/{cn}: non-text attachment ({ak}) must not have saved_to {sv_to!r}")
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
                    errors.append(f"evidence/raw/{cn}: text saved_to must be under evidence/attachments/{rid}/, got {sv_to!r}")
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
            errors.append(f"evidence/raw/{pm_name} is a symlink")
            continue
        if not pm_file.exists():
            continue
        try:
            pm = json.loads(safe_read_file(run_dir_raw, f"evidence/raw/{pm_name}", MAX_SHARD_BYTES))
            if not isinstance(pm, dict) or str(pm.get("result_id")) != rid:
                errors.append(f"evidence/raw/{pm_name}: invalid saved-pass manifest or result_id mismatch")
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
                        errors.append(f"evidence/raw/{pm_name}: unsafe attachment path {sv_p!r}")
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
            errors.append(f"evidence/raw/{pm_name} error: {exc}")

    corr_res = _build_corr_res([k for k, _ in op_pairs]) if op_pairs else BASE_CORR_RES
    meta["op_pairs"] = op_pairs
    meta["corr_res"] = corr_res

    # Validate & read registered text paths with sensitive-path check and aggregate memory cap (not cached globally)
    for sv_p, rec in registered_by_path.items():
        try:
            _, f_sz = safe_check_file(run_dir_raw, sv_p, MAX_SHARD_BYTES, check_sensitive=True)
            if att_bytes_used + f_sz > MAX_AGGREGATE_ATT_BYTES:
                errors.append(f"aggregate attachment validation byte cap ({MAX_AGGREGATE_ATT_BYTES}B) exceeded at {sv_p}")
                continue
            txt = safe_read_file(run_dir_raw, sv_p, MAX_SHARD_BYTES, check_sensitive=True)
            att_bytes_used += f_sz
        except Exception as exc:
            errors.append(f"registered attachment error ({sv_p}): {exc}")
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

def _sref_hints_attachment(sref, rec, already_bound, has_rel_logs):
    if already_bound:
        return False
    sl = sref.lower().strip()
    if MALFORMED_ATT_REF_RE.search(sref) or re.match(r"(?i)^(?:attachment|вложени|att-\d+)", sl):
        return True
    nm_l = rec["name"].lower()
    base_l = pathlib.Path(rec["saved_to"]).name.lower()
    if any(x and (sl.startswith(x) or (has_rel_logs and x in sl)) for x in (nm_l, base_l)):
        return True
    return False

def _diagnose_att_source_ref(pid_d, rid_d, ev, all_recs, op_pairs, corr_res, *, already_bound=False, has_rel_logs=False):
    eid_d = ev.get("evidence_id", "?")
    sref = str(ev.get("source_ref") or "").strip()
    q = ev.get("quote", "")
    ref_kind, ref_val, lr = _extract_att_ref(sref)
    if ref_kind == "malformed":
        return f"{pid_d}/{rid_d} ({eid_d}): malformed attachment source_ref {sref!r}; expected 'attachment <exact_name> [· строки N–M]' or 'evidence/attachments/{rid_d}/<file> [· строки N–M]'"
    quote_hits = [r for r in all_recs if quote_in_source(q, r["text"])]
    if ref_kind == "none":
        if MALFORMED_ATT_REF_RE.search(sref):
            return f"{pid_d}/{rid_d} ({eid_d}): malformed attachment source_ref {sref!r}; expected 'attachment <exact_name> [· строки N–M]' or 'evidence/attachments/{rid_d}/<file> [· строки N–M]'"
        hinted = [r for r in quote_hits if _sref_hints_attachment(sref, r, already_bound, has_rel_logs)]
        if hinted:
            hit = hinted[0]
            return f"{pid_d}/{rid_d} ({eid_d}): invalid attachment source_ref format {sref!r} — quote matches registered attachment {hit['name']!r} ({hit['saved_to']}); use canonical 'attachment {hit['name']} · строки ...' or '{hit['saved_to']}'"
        return None
    name_hits = [r for r in all_recs if _ref_matches_record(ref_kind, ref_val, r)]
    if not name_hits:
        reg_list = ", ".join(r["name"] for r in all_recs[:5]) or "none"
        return f"{pid_d}/{rid_d} ({eid_d}): attachment source_ref {sref!r} references unregistered attachment {ref_val!r} for {rid_d} (registered: {reg_list})"
    matched_with_quote = [r for r in name_hits if quote_in_source(q, r["text"])]
    if not matched_with_quote:
        if quote_hits:
            return f"{pid_d}/{rid_d} ({eid_d}): source_ref {sref!r} points to {name_hits[0]['name']!r}, but quote was found only in {quote_hits[0]['name']!r} (cross-file mismatch)"
        return f"{pid_d}/{rid_d} ({eid_d}): quote not found verbatim in referenced attachment {name_hits[0]['name']!r} ({name_hits[0]['saved_to']})"
    in_bounds = [r for r in matched_with_quote if _line_range_ok(lr, r)]
    if not in_bounds:
        r0 = matched_with_quote[0]
        return f"{pid_d}/{rid_d} ({eid_d}): source_ref {sref!r} has invalid line range {lr[0]}-{lr[1]} for {r0['name']!r} (valid 1..{r0['total_lines']})"
    in_slice = [(r, _cited_line_indices(q, r, lr)) for r in in_bounds]
    in_slice = [(r, idxs) for r, idxs in in_slice if idxs]
    if not in_slice:
        r0 = in_bounds[0]
        if lr is not None:
            return f"{pid_d}/{rid_d} ({eid_d}): quote not found within cited lines {lr[0]}-{lr[1]} of {r0['name']!r}"
        return f"{pid_d}/{rid_d} ({eid_d}): quote not found verbatim in referenced attachment {r0['name']!r} ({r0['saved_to']})"
    valid_op = [r for r, idxs in in_slice if r["is_valid_app_log_target"] and (not r["op_unmatched"]) and _lines_match_operation(r, idxs, q, op_pairs, corr_res)]
    if valid_op:
        return None
    unmatched_bound = [r for r, _ in in_slice if r["op_unmatched"]]
    if unmatched_bound:
        return f"{pid_d}/{rid_d} ({eid_d}): source_type='application_log' references shared attachment {unmatched_bound[0]['name']!r} with operation_matched=false (do not quote foreign operations)"
    foreign_op = [r for r, idxs in in_slice if r["is_valid_app_log_target"] and not _lines_match_operation(r, idxs, q, op_pairs, corr_res)]
    if foreign_op:
        return f"{pid_d}/{rid_d} ({eid_d}): source_type='application_log' cites foreign or uncorrelated operation in multi-operation attachment {foreign_op[0]['name']!r}"
    non_app = in_slice[0][0]
    return f"{pid_d}/{rid_d} ({eid_d}): source_type='application_log' references non-application-log attachment {non_app['name']!r}; use testops_log/http_exchange or omit application_log when no failing-service log is attached"

required_limitations = []
required_warnings = []
for pid, p in prob_map.items():
    m_list_p, pr_list_p, rep_list_p = prob_members_map.get(pid, ([], [], []))
    both_p = set(m_list_p) | set(pr_list_p)
    check_ids = rep_list_p if rep_list_p else (m_list_p if m_list_p else pr_list_p)
    cat_p = p.get("category")
    gb_p = p.get("grouping_basis")
    diag_obj = diag_map.get(pid)
    p_evs = [ev_map[eid] for eid in (p.get("evidence_ids") if isinstance(p.get("evidence_ids"), list) else []) if eid in ev_map]
    if gb_p == "unresolved_remainder":
        ur_errs = []
        if cat_p != "unknown":
            ur_errs.append(f"{pid}: unresolved_remainder requires category='unknown', got {cat_p!r}")
        if p.get("consistency") != "insufficient_evidence":
            ur_errs.append(f"{pid}: unresolved_remainder requires consistency='insufficient_evidence'")
        if p.get("cause") is not None:
            ur_errs.append(f"{pid}: unresolved_remainder requires cause=null")
        if p.get("confidence") != "low":
            ur_errs.append(f"{pid}: unresolved_remainder requires confidence='low'")
        if p.get("evidence_ids"):
            ur_errs.append(f"{pid}: unresolved_remainder requires empty evidence_ids")
        if not p.get("missing_evidence"):
            ur_errs.append(f"{pid}: unresolved_remainder requires non-empty missing_evidence")
        if p.get("app_logs_status") != "not_needed":
            ur_errs.append(f"{pid}: unresolved_remainder requires app_logs_status='not_needed', got {p.get('app_logs_status')!r}")
        if diag_obj is not None:
            ur_errs.append(f"{pid}: unresolved_remainder cannot coexist with diagnoses/{pid}.json")
        errors.extend(ur_errs)
        required_limitations.append((pid, None, "unresolved_remainder"))
        if not ur_errs:
            continue

    diag_req_l3_rids = set()
    if isinstance(diag_obj, dict) and diag_obj.get("needs_more_details") is not None:
        nmd = diag_obj["needs_more_details"]
        if not isinstance(nmd, list):
            errors.append(f"diagnoses/{pid}.json: needs_more_details must be a list")
        else:
            for n_idx, req in enumerate(nmd):
                if not isinstance(req, dict):
                    errors.append(f"diagnoses/{pid}.json: needs_more_details[{n_idx}] must be an object")
                    continue
                extra_n = set(req) - {"result_id", "requested_level", "reason"}
                if extra_n:
                    errors.append(f"diagnoses/{pid}.json: needs_more_details[{n_idx}] has unexpected keys {sorted(extra_n)}")
                req_rid = req.get("result_id")
                req_lvl = req.get("requested_level")
                req_rsn = req.get("reason")
                if not isinstance(req_rid, str) or not SAFE_ID_RE.fullmatch(req_rid):
                    errors.append(f"diagnoses/{pid}.json: needs_more_details[{n_idx}] invalid result_id {req_rid!r}")
                    continue
                if req_rid not in both_p:
                    errors.append(f"diagnoses/{pid}.json: needs_more_details[{n_idx}] references foreign result_id {req_rid}")
                if req_lvl not in ("L1", "L2", "L3"):
                    errors.append(f"diagnoses/{pid}.json: needs_more_details[{n_idx}] invalid requested_level {req_lvl!r}")
                    continue
                if not isinstance(req_rsn, str) or not req_rsn.strip():
                    errors.append(f"diagnoses/{pid}.json: needs_more_details[{n_idx}] requires non-empty reason")
                elif req_lvl == "L3" and not ATTACHMENT_HINT_RE.search(req_rsn):
                    errors.append(f"diagnoses/{pid}.json: needs_more_details[{n_idx}] L3 reason must name or identify the target log/attachment")
                if req_lvl == "L3":
                    diag_req_l3_rids.add(req_rid)
                if fp_loaded:
                    fp_req = fp_map.get(req_rid)
                    if fp_req is None:
                        errors.append(f"{pid}: needs_more_details result_id {req_rid} missing from fingerprints/active.json")
                        continue
                    st_r = fp_req.get("acquisition_state")
                    if st_r == "skipped_unsafe" and has_prot is True:
                        errors.append(f"{pid}/{req_rid}: acquisition_state='skipped_unsafe' contradicts manifest.capabilities (L3 protection is enabled)")
                    if st_r in L3_REFUSAL_STATES:
                        required_limitations.append((pid, req_rid, st_r))
                    else:
                        errors.append(f"{pid}: pending needs_more_details ({req_lvl}) for {req_rid} remains unresolved without permitted refusal (skipped_budget/skipped_unsafe); got state={st_r!r}")
                else:
                    required_limitations.append((pid, req_rid, "skipped_budget"))

    sig_texts = [p.get("symptom") or ""]
    if isinstance(diag_obj, dict):
        sig_texts.append(diag_obj.get("symptom") or "")
    me_texts = list(p.get("missing_evidence") or [])
    if isinstance(diag_obj, dict) and isinstance(diag_obj.get("missing_evidence"), list):
        me_texts.extend(diag_obj["missing_evidence"])
    if fp_loaded:
        for rid in check_ids:
            fp_s = fp_map.get(rid)
            if isinstance(fp_s, dict):
                sig_texts.append(fp_s.get("normalized_message") or "")
                sig_texts.append(fp_s.get("failed_step_path") or "")
    log_search_triggered = _has_log_search_signal(sig_texts, me_texts)
    ambiguous_l0_triggered = _has_ambiguous_l0_signal(sig_texts)
    mandatory_l3 = (cat_p == "unknown") or log_search_triggered or ambiguous_l0_triggered or bool(diag_req_l3_rids)

    if fp_loaded:
        for rid in check_ids:
            fp_it = fp_map.get(rid)
            if fp_it is None:
                errors.append(f"{pid}: representative {rid} missing from fingerprints/active.json")
                continue
            lvl = fp_it.get("acquisition_level")
            st = fp_it.get("acquisition_state")
            if st == "skipped_unsafe" and has_prot is True:
                errors.append(f"{pid}/{rid}: acquisition_state='skipped_unsafe' contradicts manifest.capabilities (L3 protection is enabled)")
            if lvl == "L3" and st not in L3_REFUSAL_STATES and l3_capable is False:
                errors.append(f"{pid}/{rid}: acquisition_level='L3' (state={st}) contradicts manifest.capabilities (has_prot={has_prot}, expand_supported={expand_supported})")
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
                        errors.append(f"{pid}/{rid}: 'unavailable' at {lvl} cannot bypass mandatory L3 without expand_param=null/unavailable MCP; run L3 or record skipped_budget/skipped_unsafe")
                elif st == "spilled_inaccessible":
                    if lvl != "L3" or l3_capable is False:
                        errors.append(f"{pid}/{rid}: 'spilled_inaccessible' at {lvl} cannot bypass mandatory L3; run L3 or record skipped_budget/skipped_unsafe")
                elif lvl != "L3":
                    if l3_capable is True:
                        errors.append(f"{pid}: mandatory L3 required for {rid} (category={cat_p}, level={lvl}, state={st}); run L3 or record skipped_budget")
                    else:
                        errors.append(f"{pid}: mandatory L3 at {lvl} for {rid} requires permitted refusal state (skipped_unsafe/skipped_budget), got {st!r}")

            if lvl == "L3" and st not in (L3_REFUSAL_STATES | TECH_FAIL_STATES):
                a_meta = _load_registered_l3(rid, fp_it)
                if disk_backed_run and not a_meta["canonical_snap"]:
                    errors.append(f"{pid}/{rid}: acquisition_level='L3' requires canonical evidence/raw/{rid}-L3.json in disk-backed run")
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
                rep_has_bound_log = any(
                    e.get("source_type") == "application_log"
                    and e.get("result_id") == rid
                    and any(_ev_bound_to_record(e, rec, a_meta["op_pairs"], a_meta["corr_res"]) for rec in relevant_app_logs)
                    for e in p_evs
                )
                ref_diag_errs = []
                for ev_r in p_evs:
                    if ev_r.get("result_id") == rid and ev_r.get("source_type") == "application_log":
                        d_err = _diagnose_att_source_ref(
                            pid, rid, ev_r, a_meta["all_text_records"], a_meta["op_pairs"], a_meta["corr_res"],
                            already_bound=rep_has_bound_log, has_rel_logs=bool(relevant_app_logs),
                        )
                        if d_err:
                            ref_diag_errs.append(d_err)
                errors.extend(ref_diag_errs)
                if fp_it.get("operation_log_status") == "missing":
                    has_direct_env = (cat_p == "environment") and any(
                        isinstance(t, str) and ENV_DIRECT_RE.search(t)
                        for t in (sig_texts + [e.get("quote") for e in p_evs])
                    )
                    only_surface_evs = all(e.get("source_type") in ("status_message", "stack_trace", "step_error", "screenshot_visible_text") for e in p_evs)
                    if (relevant_app_logs or relevant_unbacked) and (not rep_has_bound_log) and (cat_p == "unknown" or (only_surface_evs and not has_direct_env)):
                        me_p = p.get("missing_evidence") if isinstance(p.get("missing_evidence"), list) else []
                        if not any(
                            isinstance(m, str)
                            and (LOG_NOUN_RE.search(re.sub(r"\s+", " ", m)) or LOG_FILE_HINT_RE.search(m))
                            and (LOG_MISS_RE.search(re.sub(r"\s+", " ", m)) or MISSING_LOG_DOC_RE.search(re.sub(r"\s+", " ", m)))
                            for m in me_p
                        ):
                            errors.append(f"{pid}/{rid}: operation_log_status='missing' with attached application log(s) requires missing_evidence documenting the absent failing-service log/operation")
                else:
                    if relevant_app_logs and not rep_has_bound_log and not ref_diag_errs:
                        rel_names = ", ".join(r["name"] for r in relevant_app_logs[:4])
                        errors.append(f"{pid}/{rid}: attached TestOps application log(s) at L3 ({rel_names}) require source_type='application_log' evidence verbatim-bound to a registered saved attachment of {rid} (matching relevant log, or operation_log_status='missing' if the failing service's log is absent)")
                    elif relevant_unbacked and not rep_has_bound_log:
                        ub_names = ", ".join(u["name"] or u["aid"] for u in relevant_unbacked[:4])
                        errors.append(f"{pid}/{rid}: L3 snapshot lists application log attachment(s) without saved file on disk ({ub_names}; save via Recipe 2 or --save-attachments)")
                a_meta["all_text_records"].clear()
                a_meta["app_log_records"].clear()
                a_meta["valid_app_log_targets"].clear()

seen_req_lims = []
for item_l in required_limitations:
    if item_l not in seen_req_lims:
        seen_req_lims.append(item_l)
if seen_req_lims:
    if cov.get("details") == "complete":
        summary_inc = ", ".join(f"{p}/{r or '-'}:{s}" for p, r, s in seen_req_lims[:5])
        errors.append(f"coverage.details cannot be 'complete' with skipped/incomplete details: {summary_inc}")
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
            if _has_state_reason(ln, st_l, need_toks):
                matched_idx = idx_l
                matched_norm = ln_norm
                break
        if matched_idx is None:
            errors.append(f"coverage.limitations missing distinct specific entry for {pid_l} (result={rid_l or '-'}, state={st_l}) with substantive reason")
        else:
            used_lim_idxs.add(matched_idx)
            used_lim_norms.add(matched_norm)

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
            errors.append(f"manifest.warnings missing distinct technical failure entry for {pid_w}/{rid_w} ({st_w})")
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
            snap = json.loads(safe_read_file(run_dir_raw, snap_rel, MAX_SHARD_BYTES))
            if snap.get("evidence_id") != eid or snap.get("result_id") != ev_rid or snap.get("source_ref") != ev_ref:
                errors.append(f"{eid}: snapshot identity/provenance mismatch in {snap_rel}")
                quote_errors = True
            elif not quote_in_source(ev["quote"], snap.get("source_text", "")):
                errors.append(f"{eid}: quote not found in {snap_rel}")
                quote_errors = True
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
