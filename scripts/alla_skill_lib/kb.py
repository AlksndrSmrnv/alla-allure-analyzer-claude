"""База знаний проекта: запомненные причины и рецепты в ``alla-kb/<id>.json``.

Записи создаются из обратной связи пользователя (команда ``remember``) и
лежат в репозитории автотестов — общие для команды через git. Одна запись —
один файл, ключи и списки отсортированы: так меньше конфликтов при merge.

Проблема узнаётся двумя способами:

* **точно** — стабильная сигнатура кластера (:mod:`alla_skill_lib.signature`) уже
  подтверждалась для записи;
* **по признаку** — каждая строка короткого признака ошибки (1–3 строки из
  сообщения/трейса/лога) есть в данных кластера. Сравнение без учёта чисел,
  ID, времени и пробелов. Короткий признак (а не «message + весь лог»)
  повторно совпадает, а проверка точная, без нечёткого TF-IDF — модель
  получает факт, а не догадку.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from alla_core.models.clustering import FailureCluster
from alla_core.models.testops import FailedTestSummary
from alla_core.utils.text_normalization import canonicalize_kb_error_example, normalize_text

from alla_skill_lib import workspace as ws
from alla_skill_lib.code_hints import SKIP_DIRS
from alla_skill_lib.signature import SIGNATURE_VERSION, cluster_sources, is_symptom_exception
from alla_skill_lib.signature import cluster_signature as cluster_signature

KB_DIRNAME = "alla-kb"
MAX_MATCHES = 3
# Тестов в записи — не больше: список коммитится, а для узнавания хватает недавних.
MAX_RECORD_TESTS = 50
MAX_FINGERPRINT_LINES = 3
MAX_FINGERPRINT_LINE_CHARS = 160
CATEGORY_TO_KB = {"тест": "test", "приложение": "service", "окружение": "env", "данные": "data"}
KB_TO_CATEGORY = {value: key for key, value in CATEGORY_TO_KB.items()}

_ID_RE = re.compile(r"^[a-z0-9_]{1,100}$")
_NUMBER_RE = re.compile(r"\b\d+\b|<NUM>")
# Значимые HTTP-статусы и структурированные коды ошибок сохраняются при нормализации
# признаков, чтобы «expected <200> but was <500>» не совпадало с «<201>» / «<404>»,
# а «errorCode=6» — с «errorCode=12».
_HTTP_STATUS_CODES = r"(?:20[0124]|30[12478]|40[01234589]|41[0235]|42[2349]|50[012347])"
_HTTP_STATUS_UNIT_GUARD = (
    r"(?!\s*(?:ms|s|sec|secs|seconds|min|mins|minutes|h|hours|bytes?|kb|mb|gb"
    r"|items?|rows?|records?|elements?|entries|attempts?|retries|times|шт|мс|сек)\b)"
)
_HTTP_STATUS_PREFIX_RE = re.compile(
    r"(?:"
    r"\bhttp(?:/\d(?:\.\d)?)?(?:\s+(?:status(?:\s+code)?|статус))?"
    r"|\b(?:http[_-]?status|status(?:[_-]?code)?|response[_-]?code|статус|код\s+ответа)"
    r"|\b(?:expected|actual|but\s+was|was|got|received|returned|responded(?:\s+with)?"
    r"|ожидал(?:ось|ся)?|получен[оа]?)"
    r"(?:\s+(?:is|to\s+be|status(?:\s+code)?))?"
    r"|->|[!=]="
    r")[\s:=<>\"'«(\[]*"
    rf"(?<![.\d-])(?P<val>{_HTTP_STATUS_CODES})(?![.\d-]){_HTTP_STATUS_UNIT_GUARD}",
    re.IGNORECASE,
)
_HTTP_STATUS_SUFFIX_RE = re.compile(
    rf"(?<![.\d-])(?P<val>{_HTTP_STATUS_CODES})(?![.\d-])"
    r"(?=\s*(?:[!=]=|"
    r"(?:OK|Created|Accepted|No Content|Moved Permanently|Found|Not Modified|"
    r"Bad Request|Unauthorized|Forbidden|Not Found|Method Not Allowed|Request Timeout|"
    r"Conflict|Gone|Precondition Failed|Payload Too Large|Unsupported Media Type|"
    r"Unprocessable (?:Entity|Content)|Too Many Requests|"
    r"Internal Server Error|Not Implemented|Bad Gateway|Service Unavailable|Gateway Timeout)\b))",
    re.IGNORECASE,
)
_STRUCTURED_CODE_RE = re.compile(
    r"\b(?:error[_-]?code|err[_-]?code|result[_-]?code|return[_-]?code|response[_-]?code"
    r"|status[_-]?code|http[_-]?status|fault[_-]?code|exit[_-]?code|errno|rc|code)"
    r"\b[\"']?\s*(?:=|:)\s*[\"']?(?P<val>-?\d{1,6})\b",
    re.IGNORECASE,
)
_TRUNCATION_MARKERS = ("...[обрезано]", "[…]", "…")
# Секрет как ключ со значением: password=…, "access_token": "…" (кавычка между
# ключом и разделителем), Authorization: …, «Bearer <значение>», JWT, пароль в
# URL, ключи AWS/GitHub/Slack, PEM. «token: expired» и «Authorization failed» —
# обычный текст ошибки: слово-ключ через «:» считается секретом только для
# «сильных» ключей (password, secret, api-key) или если значение похоже на
# токен (цифра или 16+ символов).
_STRONG_KEY = r"(?:passw(?:or)?d|pwd|пароль|secret|секрет|api[_-]?key|private[_-]?key)"
_WEAK_KEY = r"(?:token|токен|session[_-]?id)"
_SECRET_RE = re.compile(
    r"\bbearer\s+\S"
    r"|\b(?:authorization|cookie)[\"']?\s*[=:]"
    rf"|(?:{_STRONG_KEY}|{_WEAK_KEY})[\"']?\s*=\s*\S"
    rf"|{_STRONG_KEY}[\"']?\s*:\s*\S"
    rf"|{_WEAK_KEY}[\"']?\s*:\s*[\"']?(?=\S*\d|\S{{16}})\S+"
    rf"|(?:{_STRONG_KEY}|{_WEAK_KEY})[\"']\s*:\s*[\"']"
    r"|\beyJ[\w-]{10,}\.[\w-]{10,}"
    r"|://[^/\s:@]+:[^/\s@]+@"
    r"|\bAKIA[0-9A-Z]{16}\b"
    r"|\bgh[pousr]_[A-Za-z0-9]{20,}"
    r"|\bxox[baprs]-[A-Za-z0-9-]{10,}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----",
    re.IGNORECASE,
)
_TEST_PARAMS_RE = re.compile(r"\[.*\]\s*$", re.DOTALL)
_EMAIL_RE = re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")
_FRAME_RE = re.compile(r"^\s*(?:at\s|File\s\"|\.\.\.\s*\d+\s+more)")
_GENERIC_MESSAGE_RE = re.compile(
    r"expected|but was|assertionerror|assertion failed|ожидал|не равно", re.IGNORECASE
)
_SYMPTOM_MESSAGE_RE = re.compile(
    r"\b(?:"
    r"HttpServerErrorException|HttpClientErrorException|HttpStatusCodeException"
    r"|UnknownHttpStatusCodeException|RestClientResponseException|RestClientException"
    r"|WebClientResponseException|HTTPStatusError|HTTPError|FeignException"
    r"|SocketTimeoutException|HttpTimeoutException|ConnectTimeout(?:Error)?"
    r"|ReadTimeout(?:Error)?|TimeoutException|TimeoutError"
    r"|SocketException|ServerDisconnectedError|RemoteProtocolError"
    r"|RemoteDisconnected|ConnectionResetError|ClientResponseError|AxiosError"
    r")\b",
)
_CAUSED_BY_LOG_RE = re.compile(r"^\s*Caused by:\s*\S")
_STRONG_LOG_ERROR_RE = re.compile(
    r"\b(?:ERROR|FATAL|SEVERE|PANIC|CRITICAL)\b"
    r"|[\w.$]+(?:Exception|Error)\b"
    r'|"(?:level|loglevel|log\.level|levelname|lvl|severity)"\s*:\s*"(?:error|fatal|critical|panic|severe|err)"'
    r"|(?i:\bfail:)",
)
_BENIGN_CODE_SENTINELS = r"(?:0+|none|null|nil|ok|success|na|n/a|false)"
_ERROR_CODE_LOG_RE = re.compile(
    rf'"(?:errorCode|error_code|errCode|err_code|faultCode)"\s*:\s*'
    rf'(?:"(?!\s*(?:{_BENIGN_CODE_SENTINELS})?\s*")[^"]+"|-?0*[1-9]\d*\b)'
    rf"|\b(?:errorCode|error_code|errCode|err_code|faultCode)\s*=\s*"
    rf'(?:"(?!\s*(?:{_BENIGN_CODE_SENTINELS})?\s*")[^"]+"'
    rf"|-?0*[1-9]\d*\b"
    rf"|(?!{_BENIGN_CODE_SENTINELS}(?:$|[\s,;)\]}}]))[A-Za-z][\w.-]+)",
    re.IGNORECASE,
)
_LOG_ERROR_RE = re.compile(
    f"{_STRONG_LOG_ERROR_RE.pattern}|{_ERROR_CODE_LOG_RE.pattern}",
)
_LOG_META_LINE_RE = re.compile(r"^(?:--- \[|\[строк[аи] \d+|\[… )")
_LEADING_TS_PREFIX_RE = re.compile(
    r"^\s*\d{4}[-/.]\d{2}[-/.]\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:[.,]\d{1,6})?)?(?:Z|[+-]\d{2}:?\d{2})?\s+"
)
_CONFLICT_RE = re.compile(r"^(?:<<<<<<<|=======|>>>>>>>)", re.MULTILINE)
_TRANSLIT = dict(zip(
    "абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
    ["a", "b", "v", "g", "d", "e", "e", "zh", "z", "i", "y", "k", "l", "m", "n", "o", "p",
     "r", "s", "t", "u", "f", "h", "ts", "ch", "sh", "sch", "", "y", "", "e", "yu", "ya"],
    strict=True,
))

_KNOWN_FIELDS = frozenset({
    "id", "title", "category", "description", "resolution_steps", "error_example",
    "confirmed_signatures", "rejected_signatures", "confirmed_tests", "rejected_tests",
    "confirmed_logs", "created",
})

README = """\
# База знаний alla-launch

Запомненные причины падений и рецепты исправления для скилла Qwen Code
`alla-launch`. Одна запись — один JSON-файл. Записи создаёт команда
`remember` из обратной связи в чате; при следующих разборах скилл узнаёт
проблему по сигнатуре или по признаку (`error_example`) и подсказывает
рецепт.

Коммитьте эту папку, чтобы рецепты получила вся команда. Файлы можно править
руками: `title`, `description`, `resolution_steps`, `error_example`
(1–3 строки из текста ошибки или лога), `confirmed_tests` и `rejected_tests`
(тесты, на которых запись подтвердили или отвергли: по ним запись узнаётся и после
обновления скилла). `confirmed_logs` — отпечатки строк-ошибок логов, на которых запись
подтвердили: проблему с той же ошибкой и тем же логом скилл разбирает по записи сам, без
агента. Поле `id` не меняйте.

Папка `flaky/` — тесты, которые перезапуск подтвердил нестабильными (скилл пишет их сам
по итогу перезапуска): одна отметка — один файл, следующие разборы показывают такие
тесты как нестабильные. Снять отметку — удалить файл.

Папка `fixes/` — правки автотестов, проверенные перезапуском (скилл пишет их сам): инженер
согласился на правку, и тесты проблемы прошли с первого запуска. Та же ошибка тех же тестов в
следующих прогонах (14 дней) разбирается без агента: правка уже в коде — ждать, пока она дойдёт
до CI, правки нет — готовое предложение. Не то — скажите агенту (`reject N fix:<id>`: файл
останется с пометкой `rejected`, и та же правка не запишется снова); удалить файл — вернуть
возможность записать её заново.
"""


# ---------------------------------------------------------------------------
# Сигнатуры и признаки
# ---------------------------------------------------------------------------


def cluster_evidence(
    cluster: FailureCluster,
    tests_by_id: dict[int, FailedTestSummary],
) -> tuple[str, str, str]:
    """Сообщение, трейс и лог представителя — источник признаков."""
    return cluster_sources(cluster, tests_by_id)


def _marker_tag(index: int) -> str:
    """Буквенный маркер без цифр и пробелов — не затрагивается нормализацией чисел и дат."""
    chars: list[str] = []
    n = index + 1
    while n > 0:
        n, rem = divmod(n - 1, 26)
        chars.append(chr(ord("a") + rem))
    return f"\ue000fp{''.join(reversed(chars))}\ue001"


def _protect_codes(text: str, *, include_http: bool) -> tuple[str, dict[str, str]]:
    """Защитить значимые числовые коды (HTTP-статусы и структурированные коды ошибок)
    от замены на ``<NUM>`` / ``<#>``."""
    patterns = (
        (_STRUCTURED_CODE_RE, _HTTP_STATUS_PREFIX_RE, _HTTP_STATUS_SUFFIX_RE)
        if include_http
        else (_STRUCTURED_CODE_RE,)
    )
    spans: list[tuple[int, int]] = []
    for pattern in patterns:
        for match in pattern.finditer(text):
            spans.append(match.span("val"))
    if not spans:
        return text, {}
    spans.sort()
    merged: list[tuple[int, int]] = []
    for start, end in spans:
        if merged and start < merged[-1][1]:
            continue
        merged.append((start, end))
    replacements: dict[str, str] = {}
    parts: list[str] = []
    cursor = 0
    for idx, (start, end) in enumerate(merged):
        parts.append(text[cursor:start])
        token = _marker_tag(idx)
        replacements[token] = text[start:end]
        parts.append(token)
        cursor = end
    parts.append(text[cursor:])
    return "".join(parts), replacements


def _restore_codes(text: str, replacements: dict[str, str]) -> str:
    for token, value in replacements.items():
        text = text.replace(token, value)
    return text


def normalize_fp(text: str) -> str:
    """Нормализация для признаков: без ID/времени/волатильных чисел, пробелы схлопнуты.

    Значимые HTTP-статусы (в HTTP/status/expected-actual контексте) и структурированные коды
    ошибок (``errorCode=6``, ``"errorCode": 12``, ``code=4013``) сохраняются.
    """
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    protected, replacements = _protect_codes(normalized, include_http=True)
    protected = normalize_text(protected)
    protected = _NUMBER_RE.sub("<#>", _EMAIL_RE.sub("<EMAIL>", protected))
    return " ".join(_restore_codes(protected, replacements).split())


def store_fingerprint(fingerprint: str) -> str:
    """Признак для записи в ``alla-kb/``: без ID, дат и адресов почты.

    ``alla-kb/`` коммитится, а в тексте ошибки бывают UUID, e-mail и другие
    данные конкретного прогона. Сравнение нормализует обе стороны, поэтому
    сохранённая нормализованная строка совпадает так же, как исходная.
    Структурированные коды ошибок (например ``code=4013``) сохраняются.
    """
    raw = "\n".join(fingerprint_lines(fingerprint))
    protected, replacements = _protect_codes(raw, include_http=False)
    text = canonicalize_kb_error_example(protected)
    text = _EMAIL_RE.sub("<EMAIL>", text)
    return _restore_codes(text, replacements)


def fingerprint_lines(fingerprint: str) -> list[str]:
    """Строки признака без маркеров обрезки и оформления."""
    lines: list[str] = []
    for raw in fingerprint.splitlines():
        line = raw
        for marker in _TRUNCATION_MARKERS:
            line = line.replace(marker, " ")
        line = line.strip().strip("`").strip()
        if line:
            lines.append(line)
    return lines


def missing_fingerprint_lines(fingerprint: str, text: str) -> list[str]:
    """Строки признака, которых нет в тексте (пусто — признак совпал)."""
    return _missing_in(fingerprint, normalize_fp(text))


def _fp_line_in(needle: str, haystack: str) -> bool:
    """Подстрока признака в тексте с границей цифр по краям, чтобы ``errorCode=6`` не матчил ``60``."""
    if not needle:
        return False
    lead = needle[0].isdigit()
    trail = needle[-1].isdigit()
    if not lead and not trail:
        return needle in haystack
    prefix = r"(?<!\d)" if lead else ""
    suffix = r"(?!\d)" if trail else ""
    return re.search(f"{prefix}{re.escape(needle)}{suffix}", haystack) is not None


def _missing_in(fingerprint: str, haystack: str) -> list[str]:
    """То же для уже нормализованного текста: его нормализуют один раз на кластер."""
    return [line for line in fingerprint_lines(fingerprint) if not _fp_line_in(normalize_fp(line), haystack)]


def fingerprint_hits(fingerprint: str, text: str) -> bool:
    return bool(fingerprint_lines(fingerprint)) and not missing_fingerprint_lines(fingerprint, text)


def secret_lines(text: str) -> list[str]:
    """Строки, похожие на секреты: их нельзя класть в коммитируемый ``alla-kb/``."""
    return [line.strip() for line in text.splitlines() if _SECRET_RE.search(line)]


def _pick_log_error_line(log: str) -> str:
    """Выбрать строку ошибки из лога: предпочитает самый глубокий ``Caused by:``, затем явные
    строки ошибок (ERROR/FATAL/PANIC/JSON level error/fail:/Exception), затем INFO ``errorCode``."""
    caused_by = ""
    strong = ""
    error_code = ""
    for line in log.splitlines():
        stripped = line.strip()
        if not stripped or _LOG_META_LINE_RE.match(stripped):
            continue
        if _CAUSED_BY_LOG_RE.match(line):
            caused_by = _cut(stripped)
            continue
        if not strong:
            match = _STRONG_LOG_ERROR_RE.search(line)
            if match:
                strong = _cut(stripped if stripped.startswith("{") else line[match.start():].strip())
                continue
        if not error_code:
            match = _ERROR_CODE_LOG_RE.search(line)
            if match:
                if stripped.startswith("{"):
                    error_code = _cut(stripped)
                else:
                    tail = line[match.start():].strip()
                    if len(tail) >= 24:
                        error_code = _cut(tail)
                    else:
                        without_ts = _LEADING_TS_PREFIX_RE.sub("", stripped)
                        error_code = _cut(without_ts or stripped)
    return caused_by or strong or error_code


def default_fingerprint(message: str, trace: str, log: str) -> str:
    """Признак по умолчанию: первая строка ошибки, для общих assertion и клиентских
    симптомов-исключений — плюс строка лога."""
    first = _first_line(message) or next(
        (line.strip() for line in trace.splitlines() if line.strip() and not _FRAME_RE.match(line)),
        "",
    )
    first = _cut(first)
    lines = [first] if first else []
    generic = (
        not first
        or len(first) < 40
        or bool(_GENERIC_MESSAGE_RE.search(first))
        or bool(_SYMPTOM_MESSAGE_RE.search(first))
        or is_symptom_exception(trace)
    )
    if generic and log:
        log_line = _pick_log_error_line(log)
        if log_line:
            lines.append(log_line)
    return "\n".join(line for line in lines if line)


def _first_line(text: str) -> str:
    return next((line.strip() for line in text.splitlines() if line.strip()), "")


def _cut(line: str) -> str:
    """Обрезать до лимита по границе слова, чтобы не разрезать ID или дату."""
    if len(line) <= MAX_FINGERPRINT_LINE_CHARS:
        return line
    cut = line[:MAX_FINGERPRINT_LINE_CHARS]
    return cut[: cut.rfind(" ")].rstrip() if " " in cut else cut


# ---------------------------------------------------------------------------
# Записи и хранилище
# ---------------------------------------------------------------------------


@dataclass
class KBRecord:
    """Запись базы знаний ``alla-kb/<id>.json``."""

    id: str
    title: str
    category: str  # test | service | env | data
    description: str
    resolution_steps: list[str]
    error_example: str
    confirmed_signatures: list[str] = field(default_factory=list)
    rejected_signatures: list[str] = field(default_factory=list)
    # Тесты, на которых запись подтвердили или отвергли (``key_of_test``). Имя теста от версии
    # сигнатуры не зависит: по нему запись узнаётся, когда хэши старой версии не совпадают.
    confirmed_tests: list[str] = field(default_factory=list)
    rejected_tests: list[str] = field(default_factory=list)
    # Отпечатки строк-ошибок лога (``signature.log_errors_digest``), с которыми запись
    # подтверждали: без совпадения проблему по записи без модели не разбирают.
    confirmed_logs: list[str] = field(default_factory=list)
    created: dict[str, Any] = field(default_factory=dict)
    # Поля, добавленные руками (jira, owner, tags…): при перезаписи не теряются.
    extra: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_json(cls, data: Any) -> KBRecord:
        """Разобрать запись; любая ошибка структуры — ``ValueError``."""
        if not isinstance(data, dict):
            raise ValueError(f"запись должна быть JSON-объектом, а не {type(data).__name__}")
        for key in ("id", "title", "category"):
            if key not in data:
                raise ValueError(f"нет поля {key!r}")
        for key in ("resolution_steps", "confirmed_signatures", "rejected_signatures",
                    "confirmed_tests", "rejected_tests", "confirmed_logs"):
            if not isinstance(data.get(key, []), list):
                raise ValueError(f"поле {key!r} должно быть списком")
        if not isinstance(data.get("created", {}), dict):
            raise ValueError("поле 'created' должно быть объектом")
        if data.get("category") not in KB_TO_CATEGORY:
            raise ValueError(f"неизвестная категория {data.get('category')!r}")
        entry_id = str(data["id"])
        if not _ID_RE.match(entry_id):
            raise ValueError(f"некорректный id {entry_id!r}")
        return cls(
            id=entry_id,
            title=str(data["title"]),
            category=str(data["category"]),
            description=str(data.get("description", "")),
            resolution_steps=[str(step) for step in data.get("resolution_steps", [])],
            error_example=str(data.get("error_example", "")),
            confirmed_signatures=sorted({str(s) for s in data.get("confirmed_signatures", [])}),
            rejected_signatures=sorted({str(s) for s in data.get("rejected_signatures", [])}),
            confirmed_tests=sorted({str(t) for t in data.get("confirmed_tests", [])}),
            rejected_tests=sorted({str(t) for t in data.get("rejected_tests", [])}),
            confirmed_logs=sorted({str(d) for d in data.get("confirmed_logs", [])}),
            created=dict(data.get("created", {})),
            extra={key: value for key, value in data.items() if key not in _KNOWN_FIELDS},
        )

    def to_json(self) -> dict[str, Any]:
        return {
            **self.extra,
            "id": self.id,
            "title": self.title,
            "category": self.category,
            "description": self.description,
            "resolution_steps": self.resolution_steps,
            "error_example": self.error_example,
            "confirmed_signatures": sorted(set(self.confirmed_signatures)),
            "rejected_signatures": sorted(set(self.rejected_signatures)),
            "confirmed_tests": sorted(set(self.confirmed_tests)),
            "rejected_tests": sorted(set(self.rejected_tests)),
            "confirmed_logs": sorted(set(self.confirmed_logs)),
            "created": self.created,
        }

    def confirm(self, signature: str, tests: Iterable[str] = (), logs: Iterable[str] = ()) -> None:
        """Запись подходит ошибке с этой сигнатурой, этим тестам и логам (отпечаткам)."""
        tests = set(tests)
        self.confirmed_signatures = sorted(set(self.confirmed_signatures) | {signature})
        self.rejected_signatures = sorted(set(self.rejected_signatures) - {signature})
        self.confirmed_tests = _merge_tests(self.confirmed_tests, tests)
        self.rejected_tests = sorted(set(self.rejected_tests) - tests)
        self.confirmed_logs = _merge_tests(self.confirmed_logs, set(logs))

    def reject(self, signature: str, tests: Iterable[str] = ()) -> None:
        """Запись не подходит ошибке с этой сигнатурой и этим тестам."""
        tests = set(tests)
        self.rejected_signatures = sorted(set(self.rejected_signatures) | {signature})
        self.confirmed_signatures = sorted(set(self.confirmed_signatures) - {signature})
        self.rejected_tests = _merge_tests(self.rejected_tests, tests)
        self.confirmed_tests = sorted(set(self.confirmed_tests) - tests)


def _merge_tests(old: Iterable[str], new: set[str]) -> list[str]:
    """Старые и новые тесты (или отпечатки логов), не больше ``MAX_RECORD_TESTS``: новые
    важнее старых."""
    fresh = sorted(new)[:MAX_RECORD_TESTS]
    rest = [test for test in sorted(set(old)) if test not in new]
    return sorted([*fresh, *rest][:MAX_RECORD_TESTS])


def key_of_test(full_name: str | None, test_case_id: object = None) -> str | None:
    """Ключ теста для записи: ``full_name`` (класс и метод), иначе ``testcase:<id>`` TestOps.

    Параметры теста (``[...]`` в конце имени) в ключ не входят: на разных параметрах это та
    же проблема. ``alla-kb/`` коммитится: имя, похожее на секрет (``secret_lines``), не
    сохраняется — тогда ``testcase:<id>`` или ничего.
    """
    name = _TEST_PARAMS_RE.sub("", full_name or "").strip()
    if name and not secret_lines(name):
        return name
    if test_case_id is not None and str(test_case_id).strip():
        return f"testcase:{str(test_case_id).strip()}"
    return None


def cluster_tests(
    cluster: FailureCluster,
    tests_by_id: dict[int, FailedTestSummary],
) -> list[str]:
    """Ключи тестов кластера (``prepare``: модели ядра)."""
    keys = {
        key_of_test(test.full_name, test.test_case_id)
        for test in (tests_by_id.get(test_id) for test_id in cluster.member_test_ids)
        if test is not None
    }
    return sorted(key for key in keys if key)


def entry_tests(run: dict[str, Any], entry: dict[str, Any]) -> list[str]:
    """Ключи тестов кластера по ``run.json`` (после ``prepare``: ``remember``, отчёт)."""
    clusters = (run.get("clustering") or {}).get("clusters", [])
    members: list[Any] = next((cluster.get("member_test_ids", []) for cluster in clusters
                               if cluster.get("cluster_id") == entry.get("cluster_id")), [])
    by_id = {test.get("test_result_id"): test
             for test in (run.get("triage") or {}).get("failed_tests", [])}
    keys = {key_of_test(test.get("full_name"), test.get("test_case_id"))
            for test in (by_id.get(test_id) for test_id in members) if test is not None}
    return sorted(key for key in keys if key)


def find_kb_dir(project_root: Path) -> Path:
    """``alla-kb`` в корне git-репозитория (или в корне проекта без git)."""
    root = project_root.resolve()
    for candidate in (root, *root.parents):
        if (candidate / ".git").exists():
            return candidate / KB_DIRNAME
    return root / KB_DIRNAME


def kb_dir_for(project_root: Path, module: str = "") -> Path:
    """База знаний модуля: ``<модуль>/alla-kb``; без модуля — ``find_kb_dir``.

    Модуль — путь от корня проекта (см. ``alla_skill_lib.modules``). Кластеры
    разных модулей так не видят записей друг друга.
    """
    if not module:
        return find_kb_dir(project_root)
    return project_root.resolve() / module / KB_DIRNAME


def kb_label(project_root: Path, kb_dir: Path) -> str:
    """Как показывать базу знаний человеку: ``orders/alla-kb`` или просто ``alla-kb``."""
    try:
        return kb_dir.resolve().relative_to(project_root.resolve()).as_posix()
    except ValueError:  # корень git выше корня проекта
        return kb_dir.name


def discover_kb_dirs(project_root: Path) -> list[Path]:
    """Все папки ``alla-kb`` внутри проекта (в служебных и собранных папках не ищем)."""
    found: list[Path] = []
    for dirpath, dirnames, _filenames in os.walk(project_root):
        if KB_DIRNAME in dirnames:
            found.append(Path(dirpath) / KB_DIRNAME)
        dirnames[:] = [name for name in dirnames if name not in SKIP_DIRS and name != KB_DIRNAME]
    return sorted(found)


class ProjectKB:
    """Папка ``alla-kb`` с записями базы знаний."""

    def __init__(self, directory: Path, label: str | None = None) -> None:
        self.directory = directory
        self.label = label or directory.name  # для сообщений: ``orders/alla-kb``

    def path_for(self, entry_id: str) -> Path:
        if not _ID_RE.match(entry_id):
            raise ValueError(f"некорректный id записи {entry_id!r}: допустимы a-z, 0-9, _")
        return self.directory / f"{entry_id}.json"

    def load(self) -> tuple[list[KBRecord], list[str]]:
        """Все записи и предупреждения о пропущенных (битых) файлах."""
        records: list[KBRecord] = []
        warnings: list[str] = []
        if not self.directory.is_dir():
            return records, warnings
        for path in sorted(self.directory.glob("*.json")):
            try:
                records.append(self._read(path))
            except (OSError, ValueError, KeyError, TypeError) as exc:
                warnings.append(f"База знаний: пропущен {self.label}/{path.name} — {exc}")
        return records, warnings

    def get(self, entry_id: str) -> KBRecord | None:
        path = self.path_for(entry_id)
        if not path.is_file():
            return None
        return self._read(path)

    @staticmethod
    def _read(path: Path) -> KBRecord:
        """Запись из файла; конфликт слияния и несовпадение id — ``ValueError``."""
        text = path.read_text(encoding="utf-8-sig")
        if _CONFLICT_RE.search(text):
            raise ValueError("маркеры конфликта git — разреши конфликт в файле")
        record = KBRecord.from_json(json.loads(text))
        if record.id != path.stem:
            raise ValueError(f"id {record.id!r} не совпадает с именем файла")
        return record

    def save(self, record: KBRecord) -> Path:
        path = self.path_for(record.id)
        self.directory.mkdir(parents=True, exist_ok=True)
        readme = self.directory / "README.md"
        if not readme.exists():
            ws.write_atomic(readme, README)
        text = json.dumps(record.to_json(), ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        ws.write_atomic(path, text)
        return path


def make_entry_id(title: str, fingerprint: str) -> str:
    """id записи: транслитерация названия + хэш признака. Задаётся один раз."""
    latin = "".join(_TRANSLIT.get(char, char) for char in title.lower())
    base = re.sub(r"[^a-z0-9]+", "_", latin).strip("_")[:60] or "entry"
    suffix = hashlib.sha256(normalize_fp(fingerprint).encode("utf-8")).hexdigest()[:8]
    return f"{base}_{suffix}"


# ---------------------------------------------------------------------------
# Сопоставление кластера с базой знаний
# ---------------------------------------------------------------------------


def match_cluster(
    records: Iterable[KBRecord],
    signature: str | None,
    evidence: str,
    tests: Iterable[str] = (),
) -> list[dict[str, Any]]:
    """Снимки подходящих записей: сначала точные, затем по признаку; не больше 3."""
    exact: list[dict[str, Any]] = []
    by_fingerprint: list[dict[str, Any]] = []
    haystack = normalize_fp(evidence)  # один раз на кластер, а не на каждую запись
    tests = list(tests)
    for record in records:
        origin = record_matches(record, signature, haystack, tests)
        if origin == "exact":
            exact.append(_snapshot(record, origin))
        elif origin == "fingerprint":
            by_fingerprint.append(_snapshot(record, origin))
    return (exact + by_fingerprint)[:MAX_MATCHES]


def record_matches(
    record: KBRecord,
    signature: str | None,
    haystack: str,
    tests: Iterable[str] = (),
) -> str | None:
    """Как запись подходит кластеру: ``exact`` | ``fingerprint`` | ``None``.

    ``haystack`` — данные кластера после ``normalize_fp``, ``tests`` — ключи его тестов
    (``key_of_test``). Одно правило для подбора записей в ``prepare`` и для проверки
    известной проблемы при сборке отчёта.

    Тесты записи действуют только при смене версии (``_migrating``): у записи есть
    сигнатуры того же вида (подтверждённые или отвергнутые), и все — прежних версий. Тогда
    хэши в записи не совпадают ни с чем, и подтверждение или отказ держатся на тесте и
    признаке. Без признака тест не решает ничего — тест падает и по другим причинам.
    """
    return matches_with_hits(record, signature, record_hits(record, haystack), tests)


def record_hits(record: KBRecord, haystack: str) -> bool:
    """Признак записи есть в данных (``haystack`` — после ``normalize_fp``)."""
    return bool(fingerprint_lines(record.error_example)) and not _missing_in(
        record.error_example, haystack)


def matches_with_hits(
    record: KBRecord,
    signature: str | None,
    hits: bool,
    tests: Iterable[str] = (),
) -> str | None:
    """:func:`record_matches` по уже известному ответу «признак записи есть в данных»: ``next``
    сверяет каждый тест группы без его данных (``known_issues._exact_now``)."""
    tests = set(tests)
    if record_rejected(record, signature, tests, hits=hits):
        return None
    if signature and signature in record.confirmed_signatures:
        return "exact"
    if hits and tests & set(record.confirmed_tests) and _migrating(record.confirmed_signatures):
        return "exact"
    return "fingerprint" if hits else None


def record_rejected(
    record: KBRecord,
    signature: str | None,
    tests: Iterable[str],
    *,
    hits: bool,
) -> bool:
    """Запись отвергнута для этого кластера: по сигнатуре или, после смены версии, по тесту.

    ``hits`` — признак записи есть в данных кластера. Подтверждённая сигнатура кластера
    сильнее старого отказа по тесту: та же ошибка, что подтвердили (одно правило для
    ``prepare`` и отчёта).
    """
    if signature and signature in record.rejected_signatures:
        return True
    if signature and signature in record.confirmed_signatures:
        return False
    return (hits and bool(set(tests) & set(record.rejected_tests))
            and _migrating(record.rejected_signatures))


def _migrating(signatures: Iterable[str]) -> bool:
    """Сигнатуры записи есть, но все — прежних версий: узнавать по тестам.

    Пустой список — не смена версии: последнюю сигнатуру сняли (``remember --entry`` другой
    записи) или запись правили руками, и тесты точного узнавания не дают.
    """
    prefix = f"v{SIGNATURE_VERSION}:"
    signatures = list(signatures)
    return bool(signatures) and not any(signature.startswith(prefix) for signature in signatures)


def _snapshot(record: KBRecord, origin: str) -> dict[str, Any]:
    return {
        "id": record.id,
        "title": record.title,
        "category": KB_TO_CATEGORY[record.category],
        "description": record.description,
        "steps": record.resolution_steps,
        "fingerprint": record.error_example,
        "origin": origin,
    }
