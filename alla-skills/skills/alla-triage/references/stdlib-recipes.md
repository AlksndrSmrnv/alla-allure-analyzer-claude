# Опциональные рецепты на Python 3.8+ stdlib (для крупных прогонов и сверки)

Эти короткие рецепты используют **только стандартную библиотеку Python 3.8+** (`base64`, `collections`, `datetime`, `hashlib`, `json`, `os`, `pathlib`, `re`, `sys`). Они **необязательны**: базовый рабочий процесс полностью работает без Python.

## Правила использования рецептов

- Запускай одноразово через shell, **только если Python 3.8+ доступен и разрешён хостом**.
- **Никаких сохраняемых скриптов** внутри `alla-skills/` или репозитория автотестов.
- **Никакой сети, установки пакетов и записи вне `alla-runs/<project>/<launch>/<run-id>/`**.
- **Никакого `eval`/`exec`** над данными из TestOps; все рецепты проверяют на симлинки **и предков корня, и каждый сегмент пути** до `resolve()` и `mkdir()`, используют `os.path.commonpath` (Python 3.8+) и выполняют key-aware рекурсивное маскирование секретов во всех полях.
- Если Python недоступен или запрещён — используй **Fallback без Python** под каждым рецептом и честно отмечай `validation.*: "self_checked"`.

## Навигация по рецептам (читай только нужный раздел!)

Не читай этот файл целиком по частям — найди нужный заголовок `## Рецепт N:` (он уникален в файле) и прочитай только его:

| Раздел | Когда нужен |
|---|---|
| Рецепт 1 | Крупный прогон (`>20` результатов) или сброшенные хостом spill-файлы страниц L0: дедупликация, связывание повторов и запись `inventory/summary.json` |
| Рецепт 2 | Хост сбросил большой ответ MCP во временный spill-файл: безопасное ограниченное извлечение (одиночный результат `<expected_result_id>` или страница списка `--list`) |
| Рецепт 3 | Шаг 6 (профили `workspace`/`isolated`): механическая проверка инвариантов `triage-result.json` и соседнего `manifest.json` |
| Рецепт 4 | Крупный прогон (`>20` активных падений): предварительный бакетинг и стратифицированная выборка для `alla-cluster` |

---

## Рецепт 1: Дедупликация страниц инвентаря, связывание повторов и детекция дрейфа

**Аргументы:** `<run_dir> [full_launch|active_failures] [page_or_spill_file ...]` (по умолчанию `full_launch` и чтение `<run_dir>/inventory/raw-pages/*.json`)
**Когда полезен:**
- хост сбросил одну или несколько страниц L0 во временные spill-файлы — передай пути **всех собранных страниц** аргументами после `<scope>` (при явных аргументах `inventory/raw-pages/` не читается автоматически: в смешанном случае spill + inline временно сохрани inline-страницы и передай их вместе со spill-файлами, затем сверь `unique_results` с `pagination_ledger.unique_results` и удали временные копии; поддерживаются и чистый JSON TestOps, и обёртка MCP `{"content": [{"type": "text", "text": "..."}]}` с отказом на `isError: true`);
- либо в прогоне >20 результатов без spill и сырые страницы MCP временно сохранены в gitignored `<run_dir>/inventory/raw-pages/*.json` (после того как Рецепт 1 записал очищенные `summary.json` и `active.json`, удали или санитизируй `raw-pages/`).
**Выход:** `<run_dir>/inventory/summary.json`, `<run_dir>/fingerprints/active.json` (не-редактированный SHA-256 ключ для точного связывания повторов + усиленная key-aware рекурсивная редакция секретов на выходе, сравнение `same_as_final` по **всем** попыткам с защитой `errorCode` в JSON/экранированном JSON/XML).

```python
import datetime, hashlib, json, os, pathlib, re, sys

SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
SYSTEM_SYMLINKS = frozenset({"/tmp", "/var", "/etc"})
SENSITIVE_KEY_RE = re.compile(r"(?i)(password|passwd|secret|token|api[-_]?key|access[-_]?token|auth|credential|private[-_]?key|cookie)")
SECRET_RES = (
    (re.compile(r"(?i)(bearer\s+|api-token\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1[REDACTED]"),
    (re.compile(r"(https?://[^/\s:@]+:)[^/\s@]+(@)"), r"\1[REDACTED]\2"),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"), "[REDACTED]"),
)
KV_SECRET_KEY_RE = re.compile(
    r"(?i)(?:\\*\"|')?\b((?:proxy-)?authorization|(?:set-)?cookie|password|passwd|secret|api[-_]?key|access[-_]?token|token|credential|auth)\b(?:\\*\"|')?\s*[:=]\s*"
)
FULL_LINE_KEYS = frozenset({"authorization", "proxy-authorization", "cookie", "set-cookie"})

def redact_kv_values(text):
    out, pos, n = [], 0, len(text)
    for m in KV_SECRET_KEY_RE.finditer(text):
        if m.start() < pos:
            continue
        key = m.group(1).lower()
        val_start = m.end()
        out.append(text[pos:val_start])
        if val_start >= n:
            pos = n
            break
        ch = text[val_start]
        if ch == "[":
            depth, i, in_q, esc = 0, val_start, None, False
            while i < n and text[i] not in "\r\n":
                c = text[i]
                if in_q:
                    if esc:
                        esc = False
                    elif c == "\\":
                        esc = True
                    elif c == in_q:
                        in_q = None
                else:
                    if c in ('"', "'"):
                        in_q = c
                    elif c == "[":
                        depth += 1
                    elif c == "]":
                        depth -= 1
                        if depth == 0:
                            i += 1
                            break
                i += 1
            out.append('["[REDACTED]"]')
            pos = i
        elif ch in ("\\", '"'):
            bs = 0
            while val_start + bs < n and text[val_start + bs] == "\\":
                bs += 1
            if val_start + bs < n and text[val_start + bs] == '"':
                q_tok = "\\" * bs + '"'
                i = val_start + bs + 1
                while i < n and text[i] not in "\r\n":
                    if text[i] == "\\":
                        run = 0
                        while i + run < n and text[i + run] == "\\":
                            run += 1
                        if i + run < n and text[i + run] == '"':
                            if (bs == 0 and run % 2 == 0) or (bs > 0 and run == bs):
                                i += run + 1
                                break
                            i += run + 1
                            continue
                        i += run
                        continue
                    if text[i] == '"' and bs == 0:
                        i += 1
                        break
                    i += 1
                out.append(f"{q_tok}[REDACTED]{q_tok}")
                pos = i
            else:
                i = val_start
                stop = "\r\n" if key in FULL_LINE_KEYS else " \t\r\n\"',;}]"
                while i < n and text[i] not in stop:
                    i += 1
                out.append("[REDACTED]")
                pos = i
        elif ch == "'":
            i = val_start + 1
            while i < n and text[i] not in "\r\n":
                if text[i] == "\\" and i + 1 < n:
                    i += 2
                    continue
                if text[i] == "'":
                    i += 1
                    break
                i += 1
            out.append("'[REDACTED]'")
            pos = i
        else:
            i = val_start
            stop = "\r\n" if key in FULL_LINE_KEYS else " \t\r\n\"',;}]"
            while i < n and text[i] not in stop:
                i += 1
            out.append("[REDACTED]")
            pos = i
    out.append(text[pos:])
    return "".join(out)
ERR_CODE_PROTECT_RE = re.compile(
    r"(?i)("
    r"(?:\\\"|\")?[a-z_]*(?:error|err|fault)_?code(?:\\\"|\")?\s*[:=]\s*(?:\\\"|\"|')?-?\d+(?:\\\"|\"|')?"
    r"|<(?:[a-z0-9_.-]+:)?[a-z_]*(?:error|err|fault)_?code>\s*-?\d+\s*</"
    r"|\b(?:code|status)\s*[:=]\s*(?:\\\"|\"|')?-?\d+(?:\\\"|\"|')?"
    r"|\b(?:ora-|bea-|amq)\d+[a-z]?"
    r")"
)
MAX_PAGE_BYTES = 20 * 1024 * 1024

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
        return text
    text = redact_kv_values(text)
    for rx, rep in SECRET_RES:
        text = rx.sub(rep, text)
    return text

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
    if isinstance(ts, (int, float)) and ts > 0:
        sec = ts / 1000.0 if ts > 1e11 else float(ts)
        return datetime.datetime.fromtimestamp(sec, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(ts, str) and ts.strip():
        return ts.strip()
    return None

def sort_key(r):
    ts = r.get("createdDate")
    if isinstance(ts, (int, float)):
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
    lines = [ln for ln in raw.splitlines()[:20] if not re.match(r"^\s*(at\s+|File\s+\")", ln)]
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

if len(sys.argv) > 3:
    page_files = []
    for raw_arg in sys.argv[3:]:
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
for p in page_files:
    payload = unwrap_mcp_payload(json.loads(p.read_text(encoding="utf-8")))
    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, dict):
        items = next((payload[k] for k in ("content", "items", "results", "data") if isinstance(payload.get(k), list)), None)
        if items is None:
            raise SystemExit(f"Malformed page envelope in {p.name}: no list field found")
    else:
        raise SystemExit(f"Malformed page payload in {p.name}")
    for item in items:
        if not isinstance(item, dict) or item.get("id") is None:
            raise SystemExit(f"Malformed result entry in {p.name}")
        rid = safe_id(item["id"])
        if rid in seen:
            dups += 1
            prev = seen[rid]
            if (prev.get("status"), bool(prev.get("hidden")), bool(prev.get("muted"))) != (
                item.get("status"), bool(item.get("hidden")), bool(item.get("muted"))
            ):
                drift_conflicts.append(rid)
                seen[rid] = item
            continue
        seen[rid] = item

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
            msg = (r.get("statusDetails") or {}).get("message") or r.get("message")
            final_norm = norm_err(r)
            all_comp, diff_errors, recent_attempts = [], [], []
            total_atts = len(atts)
            for idx_a, (_, h) in enumerate(atts):
                h_norm = norm_err(h)
                same = (h_norm == final_norm) if (h_norm and final_norm) else None
                all_comp.append(same)
                h_msg = (h.get("statusDetails") or {}).get("message") or h.get("message") or ""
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
                "duration_ms": int(dur) if isinstance(dur, int) and dur >= 0 else None,
                "parameters": kv_dict_redacted(r.get("parameters")),
                "environment": kv_dict_redacted(r.get("environment")),
                "phase": "unknown",
                "normalized_message": redact(msg)[:500] if isinstance(msg, str) else None,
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

fp_file = ensure_safe_subpath(trusted_root, "fingerprints", "active.json", create_dirs=True)
fp_file.write_text(json.dumps(active, ensure_ascii=False, indent=2), encoding="utf-8")
summary = {
    "collection_scope": scope_mode,
    "unique_results": len(seen),
    "duplicates_skipped": dups,
    "conflicting_duplicates": len(drift_conflicts),
    "drift_conflict_ids": sorted(set(drift_conflicts)),
    "counts": counts,
    "unlinked_hidden": unlinked,
    "active_result_ids": [a["result_id"] for a in active],
    "passed_after_retry": passed_after_retry,
    "muted_failures": muted,
}
sum_file = ensure_safe_subpath(trusted_root, "inventory", "summary.json", create_dirs=True)
sum_file.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
print(json.dumps({"scope": scope_mode, "unique": len(seen), "dups": dups, "conflicting_duplicates": len(drift_conflicts), "counts": counts, "unlinked_hidden": unlinked}, ensure_ascii=False))
```

**Fallback без Python:** дедуплицируй результаты по `result.id` прямо в леджере пагинации и раскладывай на `active` / `muted` / `hidden` / `passed_after_retry` вручную батчами по 10–20 записей.

---

## Рецепт 2: Безопасное извлечение из большого / spilled JSON ответа MCP (одиночный результат или страница списка)

**Аргументы:**
- Одиночный результат (`L1`/`L2`/`L3`): `<spill_json> <run_dir_or_dash> <expected_result_id> [comma_corr_keys]`
- Страница списка (`L0` list-режим): `<spill_json> <run_dir_or_dash> [--list]` *(аргумент 3 опущен или равен `--list` — возвращает компактную очищенную сводку страницы и метаданные пагинации ≤ 4096 байт; для полной сборки `inventory/summary.json` передай этот же spill-файл напрямую в Рецепт 1)*
*(передай `-` вместо `<run_dir>` в read-only профиле `minimal` — скриншоты на диск не пишутся!)*

**Безопасность и гарантии:**
- проверка всех предков (кроме системных `/tmp`, `/var`, `/etc`) и каждого сегмента пути на симлинки **до** `resolve()` и `mkdir()`;
- уникальные пути скриншотов `evidence/screenshots/<expected_id>/shot-N.<ext>` без перезаписи, проверка магических байтов (`PNG`/`JPEG`/`GIF`/`WEBP`); *ограничение конфиденциальности: бинарные пиксели скриншотов не могут быть отредактированы регулярными выражениями — не шарь `alla-runs/` наружу без ревью, если на экране возможны секреты/ПДн*;
- разбор корневого `scenario` + `fixtures` с **независимым** сохранением `failed_step_message` / `failed_step_trace` (даже если есть result-level сообщение!), `failed_step_attachment_ids` и редактированных `secondary_failures`;
- классификация вложений по байтовому лимиту (10 МБ UTF-8), разделение границ событий для JSON-массивов, запрет 1-hop расширения на неоднозначных многооперационных строках, значения корреляции длиной 1–256 символов и **приоритет отбора и сжатия строк `ERROR`/`errorCode`/`errorMessage`/`HTTP 4xx–5xx` > `WARN` > `INFO`** (ранние `INFO` вытесняются первыми при сжатии до бюджета байт!);
- кросс-платформенно (и для LF, и для CRLF) гарантированно **валидный JSON ≤ 4096 байт UTF-8** с точным флагом `truncated` на любую потерю данных.

```python
import base64, json, os, pathlib, re, sys

SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
SYSTEM_SYMLINKS = frozenset({"/tmp", "/var", "/etc"})
MAX_SPILL_BYTES = 50 * 1024 * 1024
MAX_CLASSIFY_BYTES = 10 * 1024 * 1024
MAX_STDOUT_BYTES = 4096
SECRET_RES = (
    (re.compile(r"(?i)(bearer\s+|api-token\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1[REDACTED]"),
    (re.compile(r"(https?://[^/\s:@]+:)[^/\s@]+(@)"), r"\1[REDACTED]\2"),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"), "[REDACTED]"),
)
KV_SECRET_KEY_RE = re.compile(
    r"(?i)(?:\\*\"|')?\b((?:proxy-)?authorization|(?:set-)?cookie|password|passwd|secret|api[-_]?key|access[-_]?token|token|credential|auth)\b(?:\\*\"|')?\s*[:=]\s*"
)
FULL_LINE_KEYS = frozenset({"authorization", "proxy-authorization", "cookie", "set-cookie"})

def redact_kv_values(text):
    out, pos, n = [], 0, len(text)
    for m in KV_SECRET_KEY_RE.finditer(text):
        if m.start() < pos:
            continue
        key = m.group(1).lower()
        val_start = m.end()
        out.append(text[pos:val_start])
        if val_start >= n:
            pos = n
            break
        ch = text[val_start]
        if ch == "[":
            depth, i, in_q, esc = 0, val_start, None, False
            while i < n and text[i] not in "\r\n":
                c = text[i]
                if in_q:
                    if esc:
                        esc = False
                    elif c == "\\":
                        esc = True
                    elif c == in_q:
                        in_q = None
                else:
                    if c in ('"', "'"):
                        in_q = c
                    elif c == "[":
                        depth += 1
                    elif c == "]":
                        depth -= 1
                        if depth == 0:
                            i += 1
                            break
                i += 1
            out.append('["[REDACTED]"]')
            pos = i
        elif ch in ("\\", '"'):
            bs = 0
            while val_start + bs < n and text[val_start + bs] == "\\":
                bs += 1
            if val_start + bs < n and text[val_start + bs] == '"':
                q_tok = "\\" * bs + '"'
                i = val_start + bs + 1
                while i < n and text[i] not in "\r\n":
                    if text[i] == "\\":
                        run = 0
                        while i + run < n and text[i + run] == "\\":
                            run += 1
                        if i + run < n and text[i + run] == '"':
                            if (bs == 0 and run % 2 == 0) or (bs > 0 and run == bs):
                                i += run + 1
                                break
                            i += run + 1
                            continue
                        i += run
                        continue
                    if text[i] == '"' and bs == 0:
                        i += 1
                        break
                    i += 1
                out.append(f"{q_tok}[REDACTED]{q_tok}")
                pos = i
            else:
                i = val_start
                stop = "\r\n" if key in FULL_LINE_KEYS else " \t\r\n\"',;}]"
                while i < n and text[i] not in stop:
                    i += 1
                out.append("[REDACTED]")
                pos = i
        elif ch == "'":
            i = val_start + 1
            while i < n and text[i] not in "\r\n":
                if text[i] == "\\" and i + 1 < n:
                    i += 2
                    continue
                if text[i] == "'":
                    i += 1
                    break
                i += 1
            out.append("'[REDACTED]'")
            pos = i
        else:
            i = val_start
            stop = "\r\n" if key in FULL_LINE_KEYS else " \t\r\n\"',;}]"
            while i < n and text[i] not in stop:
                i += 1
            out.append("[REDACTED]")
            pos = i
    out.append(text[pos:])
    return "".join(out)

def redact(text):
    if not isinstance(text, str):
        return ""
    text = redact_kv_values(text)
    for rx, rep in SECRET_RES:
        text = rx.sub(rep, text)
    return text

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
    return len(render_json(obj).replace("\n", "\r\n").encode("utf-8"))

list_mode = len(sys.argv) < 4 or sys.argv[3] == "--list"
expected_id = None
if not list_mode:
    expected_id = str(sys.argv[3])
    if expected_id in (".", "..") or not SAFE_ID_RE.fullmatch(expected_id):
        print(json.dumps({"error": "unsafe expected_id"}))
        sys.exit(2)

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

trusted_out = None
if len(sys.argv) > 2 and sys.argv[2] != "-":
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
    raw = unwrap_mcp_payload(json.loads(spill_path.read_text(encoding="utf-8")))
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
    while worst_case_bytes(list_out) > MAX_STDOUT_BYTES:
        list_out["truncated"] = True
        if list_out["items"]:
            list_out["items"].pop()
            continue
        list_out = {"mode": "list", "items_on_page": len(compact_items), "status_counts": counts, "truncated": True}
        break
    sys.stdout.write(render_json(list_out))
    sys.exit(0)

default_keys = "operUID,rqUID,requestId,request_id,correlationId,corrId,corr,traceId,trace_id,traceparent"
corr_keys = [k.strip() for k in (sys.argv[4] if len(sys.argv) > 4 else default_keys).split(",") if k.strip()]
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
            ids.append(clip(redact(str(a["id"])), 64))
        elif isinstance(a, (int, str)):
            ids.append(clip(redact(str(a)), 64))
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

msg = redact(res_msg_raw or node_msg_raw)
trace = redact(res_trace_raw or node_trace_raw)
step_msg = redact(node_msg_raw) if (node_msg_raw and node_msg_raw != res_msg_raw) else None
step_trace = redact(node_trace_raw) if (node_trace_raw and node_trace_raw != res_trace_raw) else None

atts = item.get("attachments") or {}
att_entries = [(str(k), v) for k, v in atts.items()] if isinstance(atts, dict) else [(str(v.get("id") if isinstance(v, dict) and v.get("id") is not None else i), v) for i, v in enumerate(atts if isinstance(atts, list) else [])]

own_pairs = set(extract_pairs(f"{res_msg_raw}\n{res_trace_raw}\n{node_msg_raw}\n{node_trace_raw}"))
text_atts, screenshots, shot_errors = [], [], []

for idx, (aid_raw, att) in enumerate(att_entries):
    if not isinstance(att, dict):
        continue
    aid = clip(redact(aid_raw), 64)
    name = clip(redact(str(att.get("name") or f"att-{idx}")), 80)
    mime = str(att.get("contentType") or att.get("type") or "").lower()
    content = att.get("content")
    if not isinstance(content, str):
        continue
    if mime == "image/svg+xml" or name.lower().endswith(".svg"):
        continue
    is_img_hint = mime in ("image/png", "image/jpeg", "image/gif", "image/webp") or name.lower().endswith((".png", ".jpg", ".jpeg", ".gif", ".webp"))
    if is_img_hint:
        if trusted_out is None:
            shot_errors.append({"attachment_id": aid, "name": name, "error": "skipped_read_only_mode"})
            continue
        if len(screenshots) >= 3:
            was_truncated = True
            continue
        if len(content) > 7_000_000:
            shot_errors.append({"attachment_id": aid, "name": name, "error": "base64_too_large"})
            continue
        try:
            blob = base64.b64decode(content, validate=True)
        except Exception:
            shot_errors.append({"attachment_id": aid, "name": name, "error": "invalid_base64"})
            continue
        vext = detect_image_ext(blob)
        if not vext or len(blob) > 5_242_880:
            shot_errors.append({"attachment_id": aid, "name": name, "error": "invalid_raster_signature_or_size"})
            continue
        try:
            dest = ensure_safe_subpath(trusted_out, "evidence", "screenshots", expected_id, f"shot-{idx}{vext}", create_dirs=True)
            if dest.exists():
                shot_errors.append({"attachment_id": aid, "name": name, "error": "refused_overwrite"})
                continue
            with open(dest, "xb") as fh:
                fh.write(blob)
            screenshots.append({
                "attachment_id": aid,
                "name": name,
                "failed_step": aid in all_step_atts,
                "saved_to": str(dest.relative_to(trusted_out)),
            })
        except Exception as exc:
            shot_errors.append({"attachment_id": aid, "name": name, "error": f"write_blocked:{type(exc).__name__}"})
        continue
    if len(content.encode("utf-8")) > MAX_CLASSIFY_BYTES:
        was_truncated = True
        text_atts.append((aid, name, content[: MAX_CLASSIFY_BYTES // 2], "truncated_unclassified"))
        continue
    by_key = {}
    for k, v in extract_pairs(content):
        by_key.setdefault(k, set()).add(v)
    max_per_key = max((len(vs) for vs in by_key.values()), default=0)
    if max_per_key <= 1:
        kind = "own_attachment"
        for k, vs in by_key.items():
            for v in vs:
                own_pairs.add((k, v))
    elif max_per_key <= 3:
        kind = "ambiguous_multi_op"
    else:
        kind = "shared_log"
    text_atts.append((aid, name, content, kind))

err_re = re.compile(
    r"(?:\b(?:ERROR|FATAL|SEVERE|CRITICAL|PANIC|Exception|Caused by:|Traceback|errorCode|faultCode|bizErrorCode|errorMessage|error_message|errMsg)\b"
    r"|\bHTTP(?:/[0-9.]+)?\s+[45]\d\d\b)",
    re.I,
)
warn_re = re.compile(r"\b(WARN|WARNING)\b.*\b(rejected|timed out|declined|denied|blocked|refused|unauthorized|forbidden)\b", re.I)

def line_priority(ln):
    if err_re.search(ln):
        return 2
    if warn_re.search(ln):
        return 1
    return 0

def iter_log_events(content, max_events=50000):
    global was_truncated
    whole = content.strip()
    if whole.startswith("[") and whole.endswith("]"):
        try:
            parsed = json.loads(whole)
            if isinstance(parsed, list):
                dec = json.JSONDecoder()
                pos = content.find("[") + 1
                n = len(content)
                emitted = 0
                while pos < n:
                    while pos < n and content[pos] in " \t\r\n,":
                        pos += 1
                    if pos >= n or content[pos] == "]":
                        break
                    if emitted >= max_events:
                        was_truncated = True
                        return
                    lineno = content.count("\n", 0, pos) + 1
                    obj, end = dec.raw_decode(content, pos)
                    yield lineno, json.dumps(obj, ensure_ascii=False)
                    emitted += 1
                    pos = end
                return
        except Exception:
            pass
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
                    for item in parsed:
                        if emitted >= max_events:
                            was_truncated = True
                            return
                        yield lineno, json.dumps(item, ensure_ascii=False)
                        emitted += 1
                    continue
            except Exception:
                pass
        yield lineno, ln
        emitted += 1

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

base_pairs = frozenset(own_pairs)
hop1_discovered = set()
for aid, name, content, kind in text_atts:
    if kind == "own_attachment":
        continue
    for _, ev_text in iter_log_events(content):
        if base_pairs and line_matches_pairs(ev_text, base_pairs):
            ev_pairs = extract_pairs(ev_text)
            if not event_is_ambiguous_multi_op(ev_pairs):
                hop1_discovered.update(ev_pairs)
final_pairs = base_pairs | frozenset(hop1_discovered)

log_extracts = []
extract_prios = []
for aid, name, content, kind in text_atts:
    lines = content.splitlines()
    candidates = []
    for lineno, ev_text in iter_log_events(content):
        prio = line_priority(ev_text)
        matched = (final_pairs and line_matches_pairs(ev_text, final_pairs)) if kind != "own_attachment" else (prio > 0)
        if matched:
            candidates.append((prio, lineno, ev_text))
    if len(candidates) > 12:
        was_truncated = True
        candidates.sort(key=lambda x: (-x[0], x[1]))
        candidates = sorted(candidates[:12], key=lambda x: x[1])
    picked = [[lineno, clip(redact(ln), 200)] for _, lineno, ln in candidates]
    prios = [prio for prio, _, _ in candidates]
    log_extracts.append({
        "attachment_id": aid,
        "name": name,
        "kind": kind,
        "total_lines": len(lines),
        "operation_matched": bool(picked) if kind != "own_attachment" else None,
        "lines": picked,
    })
    extract_prios.append(prios)

trace_lines = trace.splitlines()
step_trace_lines = step_trace.splitlines() if step_trace else []
if len(log_extracts) > 4:
    was_truncated = True
    ranked = sorted(
        enumerate(zip(log_extracts, extract_prios)),
        key=lambda t: (-max(t[1][1], default=-1), -len(t[1][0]["lines"]), t[0]),
    )[:4]
    ranked.sort(key=lambda t: t[0])
    log_extracts = [t[1][0] for t in ranked]
    extract_prios = [t[1][1] for t in ranked]
if len(trace_lines) > 15 or len(step_trace_lines) > 8 or len(base_pairs) > 8 or len(shot_errors) > 5 or len(secondary) > 3:
    was_truncated = True

out = {
    "result_id": expected_id,
    "phase": phase,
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
    "log_extracts": log_extracts,
    "truncated": was_truncated,
}

extract_prios = extract_prios[:4]
while worst_case_bytes(out) > MAX_STDOUT_BYTES:
    out["truncated"] = True
    shrunk = False
    for drop_prio in (0, 1, 2):
        for ex_idx in range(len(out["log_extracts"]) - 1, -1, -1):
            ex = out["log_extracts"][ex_idx]
            pr = extract_prios[ex_idx]
            for pos in range(len(pr) - 1, -1, -1):
                if pr[pos] == drop_prio:
                    ex["lines"].pop(pos)
                    pr.pop(pos)
                    shrunk = True
                    break
            if shrunk:
                break
        if shrunk:
            break
    if shrunk:
        continue
    if out["log_extracts"]:
        out["log_extracts"].pop()
        extract_prios.pop()
        continue
    for field in ("failed_step_trace_head", "trace_head", "failed_step_message", "message"):
        if out.get(field) and len(out[field]) > 80:
            out[field] = out[field][: len(out[field]) // 2]
            shrunk = True
            break
    if shrunk:
        continue
    for k in ("screenshot_errors", "screenshots", "own_correlation_pairs", "secondary_failures", "failed_step_attachment_ids"):
        if out[k]:
            out[k].pop()
            shrunk = True
            break
    if shrunk:
        continue
    out = {"result_id": expected_id, "phase": phase, "truncated": True, "error": "output_budget_exceeded"}
    break

sys.stdout.write(render_json(out))
```

**Fallback без Python:** если файл недоступен для ограниченного чтения или содержит одну гигантскую JSON-строку с base64 — не открывай его целиком, выставь `acquisition_state: "spilled_inaccessible"` и продолжай диагностику по `L1`, коду автотестов и внешнему скиллу логов.

---

## Рецепт 3: Полная механическая сверка инвариантов `triage-result.json` и `manifest.json`

**Аргументы:** `<triage-result.json> <repo_root> [inventory/summary.json]`
**Что реально проверяет:**
- ключевые структурные инварианты канонического `triage-result.json` (`schema_version == "1.0"`, `analysis_only == true`, безопасный `run_id`/`project_id`/`launch_id` без `.`/`..`, обязательные ключи/типы, канонические `problem_id` `^P[0-9]{3,}$` и `evidence_id` `^E[0-9]{2,}$` с отказом на воркер-локальные `P001-E01`, допустимые enum) и выдачу `checks.structure` *(полная JSON Schema Draft 2020-12 проверка дополнительно требует валидатор схемы, если доступен)*;
- при наличии `<run_dir>/manifest.json` — строгую проверку манифеста по `manifest.schema.json` (`additionalProperties: false` на всех вложенных объектах, все 8 обязательных полей верхнего уровня, типы/enum и согласованность `run_id`/`scope`/`retired_problem_ids` с `triage-result.json`) с выдачей отдельного `checks.manifest` *(в `triage-result.json` `validation` ключ `manifest` не добавляется)*;
- проверку симлинков предков и каждого сегмента пути (`os.path.commonpath`, Python 3.8+) с отказом на секреты `.env*`/`*.pem`/`*.key`/`*secret*`/`*credential*`/`.git/*`;
- полную валидацию обязательных полей внутри шардов (`results` и `evidence`, включая `name`, `source_type`, `source_ref`, `correlation`, `verification`), отсутствие дублей внутри `members_ref`, запрет непустых inline-списков в шард-режиме;
- полную scope-aware проверку популяции (уникальность ID внутри `muted_failures` и `passed_after_retry`, отсутствие пересечений между ними и `results`, `passed >= passed_after_retry_count`, запрет `passed_after_retry > 0` при `hidden == 0`, сверку всех счётчиков и `active_result_ids` с `inventory/summary.json`);
- владение **всех** ссылок `evidence_ids`, обязательный непустой `rationale_evidence_ids` (`minItems: 1`) у каждого `patch_hint`, обязательные `location_ref`/`verification_hint` и совпадение пути `autotest_code` доказательства с `location_ref.path` для `target: "autotest"`, универсальный guard против голых `HTTP 500` / `expected ... but was ...` при `application`/`data` независимо от `source_type`, `inspected: true`, `1 <= line_start <= line_end <= nlines`, уникальные `code_locations[].id`, `len(problem_ids) >= 2` в `related_groups`;
- регистрозависимую проверку дословности цитат и строгую привязку снапшотов `evidence/<EID>.json` по **непустым** `(evidence_id, result_id, source_ref)` с выдачей строго допустимых схемой статусов (`mechanically_checked` / `not_checked` / `not_applicable` / `failed`).

```python
import datetime, json, os, pathlib, re, sys

MAX_SHARD_BYTES = 10 * 1024 * 1024
MAX_SOURCE_BYTES = 2 * 1024 * 1024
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

def safe_read_file(base_raw, rel_path, max_bytes, *, check_sensitive=False):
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
    if cur.stat().st_size > max_bytes:
        raise ValueError(f"File exceeds size cap ({max_bytes}B): {rel_path}")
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

triage_raw = check_ancestors_no_symlink(sys.argv[1])
repo_raw = check_ancestors_no_symlink(sys.argv[2])
inv_raw = check_ancestors_no_symlink(sys.argv[3]) if len(sys.argv) > 3 else None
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

# 9. Реальная проверка цитат с привязкой к непустым (evidence_id, result_id, source_ref)
quotes_verified = 0
for eid, ev in ev_map.items():
    snap_rel = f"evidence/{eid}.json"
    if (run_dir_raw / snap_rel).exists():
        ev_rid = ev.get("result_id")
        ev_ref = ev.get("source_ref")
        if not isinstance(ev_rid, str) or not ev_rid.strip() or not isinstance(ev_ref, str) or not ev_ref.strip():
            errors.append(f"{eid}: missing provenance fields required for snapshot check")
            continue
        try:
            snap = json.loads(safe_read_file(run_dir_raw, snap_rel, MAX_SHARD_BYTES))
            if snap.get("evidence_id") != eid or snap.get("result_id") != ev_rid or snap.get("source_ref") != ev_ref:
                errors.append(f"{eid}: snapshot identity/provenance mismatch in {snap_rel}")
            elif not quote_in_source(ev["quote"], snap.get("source_text", "")):
                errors.append(f"{eid}: quote not found in {snap_rel}")
            else:
                quotes_verified += 1
        except Exception as exc:
            errors.append(f"{eid}: source snapshot error: {exc}")

if not ev_map:
    quote_status = "not_applicable"
elif quotes_verified == len(ev_map):
    quote_status = "mechanically_checked"
else:
    quote_status = "not_checked"

# 10. Валидация соседнего manifest.json по manifest.schema.json (если присутствует)
manifest_status = "not_applicable"
if (run_dir_raw / "manifest.json").exists():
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
                ms_all = ms_req | {"project_param", "project_required", "page_param", "size_param", "expand_param", "aql_param", "partial_expand_verified"}
                if _chk_obj(ms, ms_req, ms_all, "capabilities.mcp_search"):
                    if type(ms.get("available")) is not bool:
                        m_errs.append("manifest.capabilities.mcp_search.available must be boolean")
                    for sk in ("tool_name", "project_param", "page_param", "size_param", "expand_param", "aql_param"):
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
