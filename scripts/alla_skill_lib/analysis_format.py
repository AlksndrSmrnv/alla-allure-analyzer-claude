"""Разбор и проверка анализа кластера, который написал агент.

Формат разбора::

    ЧТО СЛОМАЛОСЬ: ...
    ПРИЧИНА: <тест|приложение|окружение|данные|неизвестно> — ...
    НАБЛЮДЕНИЯ:
    - [S3] «дословная цитата из этого источника»
    НЕ ХВАТАЕТ: ... | нет
    КАК ИСПРАВИТЬ:
    1. ...
    КОД: path/to/Test.java:42 — ...   (необязательно)
    БАЗА ЗНАНИЙ: <id записи> | нет     (если задание предлагало записи)
    ПРИМЕЧАНИЕ: ...                     (последней строкой, дословно)

Цитаты наблюдений проверяются по реестру источников (``sources.py``). Готовые
разборы кода у кластеров без данных (``auto``) — без наблюдений.

Тот же парсер читает обратную связь пользователя (``feedback/NN.md``),
где ещё бывают ``НАЗВАНИЕ:`` и ``ПРИЗНАК:``.

Парсер прощает markdown-оформление (``**ПРИЧИНА:**``, ``### Что сломалось``)
и регистр. Проверяется только наличие разделов, категория и существование
файлов из строки ``КОД`` — дешёвая защита от выдуманных ссылок.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePath
from typing import Any

from alla_skill_lib.code_hints import SOURCE_EXTENSIONS, ProjectIndex

# Последняя строка файла разбора. Qwen Code перед write_file показывает текст файла и вопрос
# «Применить это изменение?»: без пояснения строка КОД читается как правка кода проекта.
ANALYSIS_NOTE = (
    "ПРИМЕЧАНИЕ: это запись отчёта Аллы в alla-reports, а не правка кода — "
    "файлы проекта не меняются."
)
CATEGORIES = ("тест", "приложение", "окружение", "данные", "неизвестно")
# Формат, который агент видит в ответах ``fix`` и в заданиях субагентов пакетного разбора.
EXPECTED_FORMAT = """\
ЧТО СЛОМАЛОСЬ: <что увидел тест, 1–2 предложения>
ПРИЧИНА: <тест|приложение|окружение|данные|неизвестно> — <предполагаемая причина>
НАБЛЮДЕНИЯ:
- [S<номер>] «<дословная цитата из этого куска данных>»
НЕ ХВАТАЕТ: <каких данных нет и какая проверка различит версии> | нет
СОГЛАСОВАННОСТЬ: одна причина | разные проблемы — <чем отличаются примеры> | недостаточно данных   (только если в данных несколько примеров)
КАК ИСПРАВИТЬ:
1. <шаг>
КОД: <путь от корня проекта>:<строка> — <что там>   (необязательно)
БАЗА ЗНАНИЙ: <id записи> | нет   (только если задание предлагало записи)
""" + ANALYSIS_NOTE + "   (последней строкой, дословно)"
# Заполнители шаблонов разбора («<чем отличаются примеры>», «<шаг>»…): строка с ними — не
# заполненный ответ. Настоящие значения в угловых скобках («<200>», «<Подтверждено>» из
# JUnit) заполнителями не считаются.
TEMPLATE_PLACEHOLDERS = frozenset(
    match.lower() for match in re.findall(r"<[^<>\n]+>", EXPECTED_FORMAT)
)
# Только слова, которые однозначно называют категорию. «сервис», «app», «test»
# и подобные не берём: «Сервис авторизации недоступен (окружение)» — это не
# приложение, а молчаливая ошибка в итогах, истории и базе знаний.
_CATEGORY_ALIASES = {
    "тестовые данные": "данные",
    "не определено": "неизвестно",
    "автотест": "тест",
    "тест": "тест",
    "приложение": "приложение",
    "окружение": "окружение",
    "инфраструктура": "окружение",
    "стенд": "окружение",
    "данные": "данные",
    "неизвестно": "неизвестно",
}
# «приложение или окружение», «тест/данные» — модель не выбрала категорию.
_AMBIGUOUS_AFTER_CATEGORY_RE = re.compile(r"^\s*(?:[/\\|]|или\b)")
_SECTIONS = {
    "что сломалось": "what",
    "причина": "cause",
    "наблюдения": "observations",
    "не хватает": "missing",
    "согласованность": "consistency",
    "как исправить": "fix",
    "код": "code",
    "база знаний": "kb",
    "примечание": "note",
    "название": "title",
    "признак": "fingerprint",
}
_FEEDBACK_SECTIONS = frozenset({"title", "fingerprint"})
_ANALYSIS_ONLY_SECTIONS = frozenset({
    "what", "observations", "missing", "consistency", "code", "kb", "note",
})
_EARLY_PROSE_SECTIONS = frozenset({"what", "cause", "observations", "missing", "consistency"})
SECTION_TITLES = {
    "what": "ЧТО СЛОМАЛОСЬ",
    "cause": "ПРИЧИНА",
    "fix": "КАК ИСПРАВИТЬ",
}
_OBSERVATION_RE = re.compile(
    r"^\s*(?:[-*•]|\d+[.)])?\s*[*_]*\[?\s*(?P<id>S\d+)\s*\]?[*_]*\s*[:—–-]?\s*(?P<rest>.*)$",
    re.IGNORECASE,
)
# После закрывающей кавычки цитаты — конец строки или пояснение: « — …», « (…)».
_AFTER_QUOTE_RE = re.compile(r"\s*$|\s+[—–(-]")
# Открывающая кавычка → закрывающая. Парные (« », “ ”) вкладываются друг в друга;
# одинаковые с двух сторон (" ' `) внутри цитаты встречаются чётное число раз.
_QUOTE_PAIRS = {"«": "»", "“": "”", "„": "“", "‘": "’", '"': '"', "'": "'", "`": "`"}
_OPEN_QUOTES = "".join(_QUOTE_PAIRS)
_CONSISTENCY_KINDS = (
    ("одна причина", "same"),
    ("разные проблемы", "different"),
    ("недостаточно данных", "insufficient"),
)
# Перечисление вариантов в начале строки «СОГЛАСОВАННОСТЬ»: «одна причина | разные проблемы»,
# «одна причина / недостаточно данных», «одна причина или разные проблемы».
_CONSISTENCY_ENUM_RE = re.compile(r"^(?:[/\\|]|или\b)", re.IGNORECASE)
_CONSISTENCY_EXPLAIN_RE = re.compile(r"^(?:[—–:.;(]|-(?=\s|$))")
_NOTHING_MISSING = {"нет", "-", "—", "ничего", "всего хватает"}
_HEADER_NAMES = "|".join(sorted(_SECTIONS, key=len, reverse=True))
# Оформление и нумерация перед именем раздела («### », «- **», «1. **»), затем
# «:» или тире с пробелами. «Код-ревью» и «Код ответа: 504» заголовком не являются.
_HEADER_RE = re.compile(
    rf"^[\s#>*_`\-•]*(?:\d+[.)]\s*)?[\s#>*_`]*(?P<name>{_HEADER_NAMES})[*_`]*\s*"
    r"(?:[:：][*_`]*\s*(?P<colon>.*)|[—–-]+(?=\s|$)\s*(?P<dash>.*)|$)",
    re.IGNORECASE,
)
_LIST_MARKER_RE = re.compile(r"(?:^|(?<=\s))(?:[-*•]|\d+[.)])(?=\s)")
# Строка, похожая на заголовок раздела (ЗАГЛАВНЫМИ), но с неизвестным названием.
_UNKNOWN_HEADER_RE = re.compile(r"^\W*\d*\W*([А-ЯЁ][А-ЯЁ ]{3,40}?)\s*[:：]")
_ID_TOKEN_RE = re.compile(r"^[a-z0-9_]{1,100}$")
_NO_KB = {"нет", "-", "—", "none", "no"}
_BOLD_RE = re.compile(r"\*\*")
_PATH_RE = re.compile(r"(?P<path>[\w.\-/\\]+\.[A-Za-z0-9]{1,8})(?::(?P<line>\d+))?")
_QUOTED_LOCATION_RE = re.compile(
    r"(?P<quote>[`\"'])(?P<content>.+?)(?P=quote)(?::(?P<line>\d+))?"
)
_LOCATION_RE = re.compile(r"(?P<path>.+?\.[A-Za-z0-9]{1,8})(?::(?P<line>\d+))?")
_LOCATION_END_RE = re.compile(r"\.[A-Za-z0-9]{1,8}(?::\d+)?(?=$|\s)")
_CONFIG_EXTENSIONS = frozenset({
    ".yaml", ".yml", ".json", ".xml", ".properties", ".conf", ".cfg", ".ini",
    ".toml", ".gradle", ".sql", ".md", ".txt", ".env", ".csv",
})
_SENTENCE_END_RE = re.compile(r"(?<=[.!?])\s")
_STEP_PREFIX_RE = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s*")
MAX_CHECKED_FILE_BYTES = 5_000_000
# Потолки полей сжатого разбора: сводка по прогону не должна раздувать контекст модели.
COMPACT_CAUSE_CHARS = 240
COMPACT_WHAT_CHARS = 160
COMPACT_STEP_CHARS = 160
COMPACT_MISSING_CHARS = 160


@dataclass(frozen=True)
class Observation:
    """Наблюдение разбора: id куска данных и дословная цитата из него."""

    source_id: str
    quote: str


@dataclass
class ClusterAnalysis:
    """Разобранный анализ кластера."""

    raw: str
    what: str = ""
    cause: str = ""
    category: str | None = None
    fix: str = ""
    code: list[str] = field(default_factory=list)
    kb_ref: str | None = None
    title: str = ""
    fingerprint: str = ""
    observations: list[Observation] = field(default_factory=list)
    # Строки раздела НАБЛЮДЕНИЯ не в формате «- [S3] «цитата»».
    bad_observations: list[str] = field(default_factory=list)
    missing: str = ""
    consistency: str = ""
    # Строки вида «ЧТО ПОШЛО НЕ ТАК:», похожие на заголовок, но не из формата.
    unrecognized: list[str] = field(default_factory=list)
    # Реестр источников кластера (id → откуда кусок данных); заполняет проверка
    # разбора нового формата, нужен отчёту для подписи цитат.
    sources: dict[str, dict[str, Any]] | None = None
    # Реестр у кластера должен быть, но не найден или повреждён: цитаты не сверены.
    sources_lost: bool = False

    @property
    def unconfirmed_by_log(self) -> bool:
        """Причина вне теста опирается только на сообщение и трейс теста, без лога.

        Для категорий «приложение», «окружение», «данные» разбора нового формата
        (есть реестр источников): ни одна цитата не из лога (скриншот — тоже симптом).
        Только статистика проверки для пилота (``review``): в отчёте пометки нет — в
        проектах без логов она стояла у каждой проблемы.
        """
        if self.sources is None or self.category in (None, "тест", "неизвестно"):
            return False
        kinds = {str(self.sources.get(item.source_id, {}).get("kind")) for item in self.observations}
        return bool(kinds) and kinds <= {"message", "trace", "image"}

    @property
    def consistency_kind(self) -> str | None:
        """``same`` | ``different`` | ``insufficient`` из «СОГЛАСОВАННОСТЬ»; иначе ``None``.

        Проверяется ведущий вариант в начале строки до «—» (или до конца строки), а не
        подстроки внутри пояснения после «—». Перечисление вариантов в начале строки
        (``|``, ``/``, ``или``, второй вариант до «—») или незаполненный заполнитель шаблона
        (``<чем отличаются примеры>``) — ``None``. Значения из данных вроде ``<200>`` или
        ``<Подтверждено>`` допустимы.
        """
        text = _one_line(self.consistency).lower()
        if not text or any(placeholder in text for placeholder in TEMPLATE_PLACEHOLDERS):
            return None
        head = text.lstrip("«\"'*_ ")
        for prefix, kind in _CONSISTENCY_KINDS:
            if not head.startswith(prefix):
                continue
            after = head[len(prefix):].lstrip("»\"'*_ ")
            if not after:
                return kind
            if _CONSISTENCY_ENUM_RE.match(after):
                return None
            if _CONSISTENCY_EXPLAIN_RE.match(after):
                return kind
            # Без разделителя пояснения («одна причина, разные проблемы» или «одна причина разные проблемы»)
            # упоминание другого варианта считаем перечислением.
            other_prefixes = [other for other, _k in _CONSISTENCY_KINDS if other != prefix]
            if any(other in after for other in other_prefixes):
                return None
            return kind
        return None

    @property
    def consistency_detail(self) -> str:
        """Чем отличаются примеры: текст после «разные проблемы —»."""
        if self.consistency_kind != "different":
            return ""
        head = _one_line(self.consistency).lstrip("«\"'*_ ")
        tail = head[len("разные проблемы"):].lstrip("»\"'*_ ")
        return tail.lstrip(" —–-:,.").strip()

    @property
    def missing_text(self) -> str:
        """«НЕ ХВАТАЕТ» по существу; «нет» и пусто — пустая строка."""
        text = _one_line(self.missing)
        return "" if text.lower().strip(" .") in _NOTHING_MISSING else text

    @property
    def cause_reason(self) -> str:
        """Текст ПРИЧИНЫ без категории в начале."""
        text = _strip_category(self.cause)
        return text or self.cause

    def compact(self) -> str:
        """Сжатый разбор для задания на общий анализ.

        Причина с категорией, первое предложение «что сломалось», чего не хватает и
        первый шаг исправления — из них сводка собирает ключевые проблемы и приоритетные
        исправления, не тратя контекст на полные разборы. Каждое поле
        обрезано: длинная причина одного кластера не должна вытеснять остальные.
        """
        lines = [f"ПРИЧИНА: {_clip(_one_line(self.cause), COMPACT_CAUSE_CHARS)}"]
        what = _clip(self.what_first_sentence(), COMPACT_WHAT_CHARS)
        if what:
            lines.append(f"ЧТО СЛОМАЛОСЬ: {what}")
        missing = _clip(self.missing_text, COMPACT_MISSING_CHARS)
        if missing:  # чего не хватает — сводка не должна выдавать причину за установленную
            lines.append(f"НЕ ХВАТАЕТ: {missing}")
        if self.consistency_kind in ("different", "insufficient"):
            # Сводка не должна выдавать неоднородную группу за одну проблему.
            lines.append(f"СОГЛАСОВАННОСТЬ: {_clip(_one_line(self.consistency), COMPACT_MISSING_CHARS)}")
        step = _clip(self.first_fix_step(), COMPACT_STEP_CHARS)
        if step:
            lines.append(f"ПЕРВЫЙ ШАГ ИСПРАВЛЕНИЯ: {step}")
        return "\n".join(lines)

    def what_first_sentence(self) -> str:
        """Первое предложение «ЧТО СЛОМАЛОСЬ» в одну строку."""
        return first_sentence(self.what)

    def first_fix_step(self) -> str:
        for line in self.fix.splitlines():
            step = _STEP_PREFIX_RE.sub("", line).strip()
            if step:
                return step
        return ""


def first_sentence(text: str) -> str:
    """Первое предложение текста в одну строку."""
    return _SENTENCE_END_RE.split(_one_line(text), maxsplit=1)[0]


def parse_analysis(text: str) -> ClusterAnalysis:
    """Разобрать текст анализа на разделы (неизвестный текст до разделов игнорируется).

    Заголовок раздела принимается один раз (кроме ``КОД``, который бывает в
    нескольких строках). Пункт списка с обычным написанием — ``- Код: …`` или
    ``2. Причина: …`` — внутри шагов исправления остаётся текстом шага.
    """
    analysis = ClusterAnalysis(raw=text.strip())
    buckets: dict[str, list[str]] = {key: [] for key in _SECTIONS.values()}
    seen: set[str] = set()
    current: str | None = None
    for raw_line in text.lstrip("\ufeff").splitlines():
        header = _match_header(raw_line, current, seen)
        if header is not None:
            current, rest = header
            seen.add(current)
            if rest:
                buckets[current].append(rest)
            continue
        if current is not None:
            buckets[current].append(raw_line.rstrip())
        if (
            len(analysis.unrecognized) < 3
            and _HEADER_RE.match(raw_line) is None
            and _UNKNOWN_HEADER_RE.match(raw_line)
        ):
            analysis.unrecognized.append(raw_line.strip()[:80])

    analysis.what = _join(buckets["what"])
    analysis.cause = _join(buckets["cause"])
    analysis.fix = _join(buckets["fix"])
    analysis.code = [
        cleaned
        for line in buckets["code"]
        if (cleaned := line.strip(" -*\ufffd"))
    ]
    analysis.category = detect_category(analysis.cause)
    analysis.kb_ref = _kb_ref(_join(buckets["kb"]))
    analysis.title = _one_line(_join(buckets["title"]))
    analysis.fingerprint = _join(buckets["fingerprint"])
    analysis.missing = _join(buckets["missing"])
    analysis.consistency = _join(buckets["consistency"])
    for line in buckets["observations"]:
        if line.strip(" -*•—–.").lower() in ("", "нет", "нету", "отсутствуют"):
            continue  # «НАБЛЮДЕНИЯ: нет» при категории «неизвестно» — значит, наблюдений нет
        observation = parse_observation(line)
        if observation is None:
            analysis.bad_observations.append(line.strip()[:120])
        else:
            analysis.observations.append(observation)
    return analysis


def parse_observation(line: str) -> Observation | None:
    """«- [S3] «цитата»» (после цитаты можно пояснение); ``None`` — не в этом формате."""
    match = _OBSERVATION_RE.match(line)
    if match is None:
        return None
    rest = match.group("rest").strip()
    if not rest or rest[0] not in _OPEN_QUOTES:
        return None
    end = _closing_quote(rest)
    if end is None:
        return None
    quote = rest[1:end].strip()
    return Observation(match.group("id").upper(), quote) if quote else None


def _not_a_quote_mark(text: str, index: int) -> bool:
    """Символ кавычки, который не открывает и не закрывает: ``can't``, ``\\"``."""
    slashes = 0
    while slashes < index and text[index - 1 - slashes] == "\\":
        slashes += 1
    if slashes % 2:  # «\"» экранирована, а «\\"» — слеш, а за ним настоящая кавычка
        return True
    before = text[index - 1] if index else ""
    after = text[index + 1] if index + 1 < len(text) else ""
    return before.isalnum() and after.isalnum()


def _closing_quote(text: str) -> int | None:
    """Позиция кавычки, закрывающей цитату, которая открыта первым символом ``text``.

    Кавычки внутри цитаты (``«key "id"»``) и в пояснении после неё
    (``«…» (поле «customer»)``, ``«…» — в `createOrder```) границу не сдвигают:
    закрывающая — парная открывающей и стоит перед концом строки или пояснением.
    """
    opening, closing = text[0], _QUOTE_PAIRS[text[0]]
    symmetric = opening == closing
    candidates: list[int] = []
    depth = 0
    inner = 0  # одинаковых кавычек внутри цитаты (у " ' `)
    for index in range(1, len(text)):
        char = text[index]
        if not symmetric and char == opening:
            depth += 1
        elif char == closing:
            if not symmetric and depth:
                depth -= 1
                continue
            if symmetric and _not_a_quote_mark(text, index):
                continue  # апостроф в слове (can't) или экранированная кавычка
            if inner % 2 == 0 and _AFTER_QUOTE_RE.match(text, index + 1):
                return index
            candidates.append(index)
            inner += 1
    # Пары не сошлись (кавычки разного вида, обрыв) — последняя подходящая кавычка.
    return candidates[-1] if candidates else None


def _match_header(
    raw_line: str,
    current: str | None,
    seen: set[str],
) -> tuple[str, str] | None:
    """(раздел, остаток строки) или None, если строка не заголовок раздела."""
    match = _HEADER_RE.match(raw_line)
    if match is None:
        return None
    key = _SECTIONS[match.group("name").lower()]
    if key in seen and key != "code":
        return None
    # Разделы обратной связи («НАЗВАНИЕ», «ПРИЗНАК») не переключают разделы разбора кластера
    # и не распознаются как невыделенная проза внутри другого раздела.
    if key in _FEEDBACK_SECTIONS:
        if seen & _ANALYSIS_ONLY_SECTIONS:
            return None
        if current is not None and not _is_styled_header(raw_line, match):
            return None
    if current == "fix" and _is_plain_list_item(raw_line, match):
        return None
    rest = match.group("colon") if match.group("colon") is not None else match.group("dash")
    cleaned = _BOLD_RE.sub("", rest or "").strip()
    # «Примечание: …» в прозе до «КАК ИСПРАВИТЬ» (или без выделения) не перехватывает раздел.
    if key == "note":
        if current is not None and "fix" not in seen:
            return None
        if current is not None and not _is_styled_header(raw_line, match) and not cleaned.lower().startswith(
            "это запись отчёта"
        ):
            return None
    # «Код: 500» и подобная проза внутри ЧТО СЛОМАЛОСЬ/ПРИЧИНА/… не переключают раздел на КОД.
    if (
        key == "code"
        and current in _EARLY_PROSE_SECTIONS
        and (not _is_styled_header(raw_line, match) or not cleaned or not _has_file_ref_syntax(cleaned))
    ):
        return None
    # Внутри КАК ИСПРАВИТЬ невыделенная проза «Код: 500 означает …» без пути к файлу тоже
    # остаётся текстом шагов (а выделенный «КОД: нет» или «Код: path/File.java:42» — раздел КОД).
    if (
        key == "code"
        and current == "fix"
        and not _is_styled_header(raw_line, match)
        and (not cleaned or not _has_file_ref_syntax(cleaned))
    ):
        return None
    return key, cleaned


def _is_styled_header(raw_line: str, match: re.Match[str]) -> bool:
    """Имя раздела написано ЗАГЛАВНЫМИ или выделено markdown-оформлением (``, **, #, __)."""
    prefix = raw_line[: match.start("name")]
    written = raw_line[match.start("name"): match.end("name")]
    if written.isupper():
        return True
    stripped_prefix = _LIST_MARKER_RE.sub("", prefix, count=1)
    return bool(re.search(r"[*_#]", stripped_prefix)) or bool(
        re.match(r"[*_]", raw_line[match.end("name"):])
    )


def _has_file_ref_syntax(text: str) -> bool:
    """В строке есть синтаксис пути к файлу (расширение или слеш), а не просто число вроде «500»."""
    for quoted in _QUOTED_LOCATION_RE.finditer(text):
        location = _LOCATION_RE.fullmatch(quoted.group("content"))
        if location is not None and _looks_like_file_ref(location.group("path")):
            return True
    legacy = _PATH_RE.search(text)
    return legacy is not None and _looks_like_file_ref(legacy.group("path"))


def _is_plain_list_item(raw_line: str, match: re.Match[str]) -> bool:
    """«- Код: …» или «2. Причина: …» без жирного и ЗАГЛАВНЫХ — шаг, а не раздел."""
    prefix = raw_line[: match.start("name")]
    if not _LIST_MARKER_RE.search(prefix):
        return False
    return not _is_styled_header(raw_line, match)


def parse_summary(analysis: ClusterAnalysis, observed: bool = False, examples: int = 1) -> str:
    """Что парсер понял в разборе: подсказка модели, когда формат не принят."""
    parts = []
    for key, title in SECTION_TITLES.items():
        value = getattr(analysis, key)
        part = f"{title} {'✓' if value else '✗'}"
        if key == "cause" and value:
            part += f" (категория: {analysis.category or 'не распознана'})"
        parts.append(part)
        if key == "cause" and observed:
            parts.append(f"НАБЛЮДЕНИЯ: {len(analysis.observations)}")
            if analysis.category == "неизвестно":  # обязателен только при «неизвестно»
                parts.append(f"НЕ ХВАТАЕТ {'✓' if analysis.missing_text else '✗'}")
            if examples > 1:
                parts.append(f"СОГЛАСОВАННОСТЬ {'✓' if analysis.consistency_kind else '✗'}")
    line = "Разобрано: " + ", ".join(parts)
    if analysis.unrecognized:
        line += (
            "\nСтроки, похожие на разделы, но не из формата (названия разделов "
            "менять нельзя): " + "; ".join(analysis.unrecognized)
        )
    return line


def _kb_ref(value: str) -> str | None:
    """id записи из строки «БАЗА ЗНАНИЙ:»; «нет», «-» и любая фраза — None."""
    words = value.strip().strip("`[]«»\"'()").split()
    if not words or words[0].lower().strip(".,") in _NO_KB:
        return None
    first = words[0].strip("`[]«»\"'().,;:").lower()
    if not _ID_TOKEN_RE.match(first):
        return None  # «подходящих записей нет», «не применимо»
    if len(words) > 1 and words[1][:1].isalnum() and not re.search(r"[_\d]", first):
        return None  # «not applicable»: у настоящих id есть «_» и хэш
    return first


def detect_category(cause: str) -> str | None:
    """Категория из начала раздела ПРИЧИНА: ``приложение — ...``, ``[тест] ...``.

    ``None``, если первое слово не категория или названо сразу две
    («приложение или окружение», «тест/данные»).
    """
    head = cause.strip().lstrip("[«\"'(*`_").lower()
    for alias in sorted(_CATEGORY_ALIASES, key=len, reverse=True):
        if head.startswith(alias):
            following = head[len(alias):len(alias) + 1]
            if following and following.isalnum():
                continue
            if _AMBIGUOUS_AFTER_CATEGORY_RE.match(head[len(alias):].lstrip("]»\"')*`_")):
                return None
            return _CATEGORY_ALIASES[alias]
    return None


def validate_analysis(
    analysis: ClusterAnalysis,
    project_root: Path,
    offered_kb: frozenset[str] = frozenset(),
    *,
    observed: bool = False,
    sources: dict[str, dict[str, Any]] | None = None,
    examples: int = 1,
    log_not_found: bool = False,
    exact_kb: Mapping[str, str] | None = None,
) -> list[str]:
    """Список проблем формата (пусто — анализ принят).

    ``observed`` — разбор по заданию с реестром источников (все кластеры, кроме ``auto``,
    чьи разборы пишет код): нужны наблюдения с цитатами, найденными в своём источнике из ``sources``
    (реестр кластера; ``None`` — реестр не найден или повреждён: цитаты не сверить, но
    это неполадка скилла, а не разбора — ошибкой не считается, отчёт помечает такие
    цитаты непроверенными), а при категории «неизвестно» — содержательный «НЕ ХВАТАЕТ».
    ``log_not_found`` — лога в задании нет, потому что в общем логе не нашлось записей
    операции теста: «НЕ ХВАТАЕТ» должен назвать лог. ``exact_kb`` — точные записи базы
    знаний кластера (id → категория): «приложение» и «данные» подтверждает сверенная цитата
    (не со скриншота) или ссылка на точную запись той же категории (:func:`category_errors`).
    """
    errors: list[str] = []
    if not analysis.what:
        errors.append("нет раздела «ЧТО СЛОМАЛОСЬ:»")
    if not analysis.cause:
        errors.append("нет раздела «ПРИЧИНА:»")
    elif analysis.category is None:
        errors.append(
            "в «ПРИЧИНА:» первым словом должна идти одна категория: "
            + " / ".join(CATEGORIES)
            + " (без «или» и «/»; например «ПРИЧИНА: окружение — стенд недоступен»)"
        )
    if not analysis.fix:
        errors.append("нет раздела «КАК ИСПРАВИТЬ:» с шагами исправления")
    code_errors = code_ref_errors(analysis, project_root)
    if observed:
        errors.extend(observation_errors(analysis, sources))
        if examples > 1:
            errors.extend(consistency_errors(analysis))
        if (
            log_not_found
            and "лог" not in analysis.missing_text.lower()
            and not _proven_without_service_log(analysis, project_root, sources, code_errors)
        ):
            errors.append(LOG_NOT_FOUND_ERROR)
        errors.extend(category_errors(analysis, sources, exact_kb or {}))
    errors.extend(code_errors)
    if analysis.kb_ref and analysis.kb_ref not in offered_kb:
        offered = ", ".join(sorted(offered_kb)) or "в задании записей не было"
        errors.append(
            f"в «БАЗА ЗНАНИЙ:» запись «{analysis.kb_ref}» не предлагалась для этого "
            f"кластера ({offered}) — укажи id из задания или «нет»"
        )
    return errors


# Категории, которые называют сбой в сервисе: нужна сверенная скриптом цитата с ним.
SERVICE_FAULT_CATEGORIES = ("приложение", "данные")
CATEGORY_UNCONFIRMED_ERROR = (
    "категорию «{category}» подтверждают только сверенная цитата из «Данных» (лог операции, "
    "сообщение об ошибке, трейс или HTTP-ответ с текстом ошибки самого сервиса) или точная "
    "запись базы знаний той же категории (пометка «ТОЧНОЕ» и строка «БАЗА ЗНАНИЙ: <id>»); "
    "в разборе есть только цитаты со скриншота — его скрипт не сверяет, и он показывает, что "
    "увидел тест, а не что сломалось в сервисе. Есть в «Данных» кусок с ошибкой сервиса, на "
    "которой держится причина, — процитируй его; нет — поставь «неизвестно» (при 502, 503 и "
    "504 — «окружение»), а чего не хватает — в «НЕ ХВАТАЕТ:»"
)
LOG_NOT_FOUND_ERROR = (
    "лог операции этого теста не найден (пометка в «Данных») — в «НЕ ХВАТАЕТ:» назови его: "
    "лог сервиса за время теста с записями его операции"
)
_ENV_KEYWORD_RE = re.compile(
    r"\b(?:"
    r"ConnectionRefused(?:Error)?|Connection\s+refused|ECONNREFUSED"
    r"|ConnectException|ConnectTimeout(?:Error)?|Connection\s+reset|ConnectionReset(?:Error)?|ECONNRESET"
    r"|UnknownHostException|Name\s+or\s+service\s+not\s+known|Could\s+not\s+resolve\s+host"
    r"|ENOTFOUND|EAI_AGAIN|NXDOMAIN|DNS"
    r"|NoRouteToHost(?:Exception)?|No\s+route\s+to\s+host|Network\s+is\s+unreachable|ENETUNREACH"
    r"|SSLHandshakeException|CertPathBuilderException|CERTIFICATE_VERIFY_FAILED"
    r"|Bad\s+Gateway|Service\s+Unavailable|Gateway\s+Timeout"
    r")\b",
    re.IGNORECASE,
)
_EXPECTED_STATUS_STRIP_RE = re.compile(
    r"(?:\b(?:expected|ожидал(?:ся|ось|ась|ись)?)"
    r"(?:\s+(?:http|status|code|код|статус|ответа|response)){0,3}"
    r"\s*[:=]?\s*(?:[<(\[\"'«]?\s*(?:502|503|504)\b"
    r"|\{[^}\n]{0,80}?\b(?:http[_-]?status|status(?:[_-]?code)?|code)\b"
    r"""["']?\s*[:=]\s*["']?(?:502|503|504)\b)"""
    r"|\.\w+:\s*(?:502|503|504)\b)",
    re.IGNORECASE,
)
_ENV_OBSERVED_STATUS_RE = re.compile(
    r"(?:"
    r"(?:\b(?:HTTP(?:/\d(?:\.\d)?)?|http[_-]?status|status(?:[_-]?code)?|статус"
    r"|код(?:\s+ответа)?|code|was|got|returned|received|actual"
    r"|получен[оа]?|вернул[оа]?|приш(?:ёл|ло|ла))\b|->|=>)"
    r"""["']?\s*[:=]?\s*[<(\["'«]?\s*(?:502|503|504)"""
    r"|(?<![.\d:-])(?:502|503|504)\s+(?:Bad|Service|Gateway)"
    r")(?![.\d-])(?!\s*(?:ms|s|sec|bytes?|kb|mb|rows?|items?|шт|мс|сек)\b)",
    re.IGNORECASE,
)
_HTTP_META_STRIP_RE = re.compile(
    r"(?:"
    r"^\s*корреляция\s*:[^\n]*"
    r"|\bкорреляция\s*:[^\n]*"
    r"|https?://[^\s\"'<>]+"
    r"|(?:^|(?<=[\s\"'«(\[]))/[^\s\"'»)\]>]+"
    r"|\b(?:X-[A-Za-z0-9-]+|Content-Type|Content-Length|Accept|Host|User-Agent|Date|Server"
    r"|Via|Cache-Control|Connection|Authorization|operUID|rqUID|traceId|trace_id|spanId"
    r"|requestId|request_id|correlationId|correlation_id)\b\s*[:=]\s*[^\s,;\"'<>]+"
    r"(?:;\s*charset=[^\s,;\"'<>]+)?"
    r"|\b(?:GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\b"
    r")",
    re.IGNORECASE | re.MULTILINE,
)
_GENERIC_HTTP_NOISE_RE = re.compile(
    r"\b(?:"
    r"http(?:/\d(?:\.\d)?)?|статус|status(?:[_-]?code)?|code|код(?:\s+ответа)?"
    r"|error|message|response|body|request|url|uri|method|метод|запрос|ответ|тело"
    r"|on|for|with|from|to"
    r"|internal\s+server\s+error|bad\s+request|unauthorized|forbidden|not\s+found"
    r"|method\s+not\s+allowed|request\s+timeout|conflict|gone|unprocessable\s+(?:entity|content)"
    r"|too\s+many\s+requests|bad\s+gateway|service\s+unavailable|gateway\s+timeout"
    r"|server\s+error|client\s+error|unknown\s+error"
    r"|[1-5]\d\d"
    r")\b",
    re.IGNORECASE,
)
MIN_QUOTE_CHARS = 8  # значимых символов (буквы и цифры) в цитате наблюдения
_ELLIPSIS_RE = re.compile(r"…|\.{3,}")
_QUOTE_NORMALIZE = str.maketrans({char: '"' for char in "«»“”„‘’`'"})
_JSON_ESCAPES = {'"': '"', "\\": "\\", "/": "/", "n": " ", "r": " ", "t": " "}
_JSON_ESCAPE_RE = re.compile(r'\\(["\\/nrt])')
_MAX_JSON_UNESCAPE_PASSES = 2
OBSERVATION_LINE = "«- [S3] «дословная цитата»»"


def normalize_quote_text(text: str) -> str:
    """Для сверки цитаты: регистр, пробелы и вид кавычек не важны."""
    return " ".join(text.translate(_QUOTE_NORMALIZE).casefold().split())


def _unescape_json_escapes(text: str) -> str:
    """Раскрыть один слой JSON-экранирования (\\\", \\\\, \\/, \\n, \\r, \\t)."""
    return _JSON_ESCAPE_RE.sub(lambda match: _JSON_ESCAPES[match.group(1)], text)


def _parts_found(parts: list[str], haystack: str) -> bool:
    """Все части цитаты идут в нормализованном тексте по порядку."""
    if not parts:
        return False
    position = 0
    for part in parts:
        found = haystack.find(part, position)
        if found < 0:
            return False
        position = found + len(part)
    return True


def quote_found(quote: str, text: str) -> bool:
    """Цитата есть в тексте: части между «…» идут в нём по порядку.

    Сначала сверяет нормализованный текст как есть; если не совпало и в источнике
    есть обратные слеши, пробует раскрыть до двух слоёв JSON-экранирования
    (``\\"``, ``\\\\``, ``\\/``, ``\\n``, ``\\r``, ``\\t``), чтобы цитата,
    скопированная из JSON-строки без экранирования, совпадала со своим куском.
    """
    parts = quote_parts(quote)
    if _parts_found(parts, normalize_quote_text(text)):
        return True
    if "\\" not in text:
        return False
    candidate = text
    for _ in range(_MAX_JSON_UNESCAPE_PASSES):
        unescaped = _unescape_json_escapes(candidate)
        if unescaped == candidate:
            return False
        if _parts_found(parts, normalize_quote_text(unescaped)):
            return True
        candidate = unescaped
    return False


def quote_parts(quote: str) -> list[str]:
    """Части цитаты между «…» без пробелов и знаков препинания по краям."""
    parts = (normalize_quote_text(part).strip(" .,;:") for part in _ELLIPSIS_RE.split(quote))
    return [part for part in parts if part]


def quotes_checked_source(analysis: ClusterAnalysis, sources: dict[str, dict[str, Any]]) -> bool:
    """Хоть одна цитата — из куска, который скрипт сверяет (не со скриншота)."""
    for observation in analysis.observations:
        record = sources.get(observation.source_id)
        if record is not None and record.get("kind") != "image":
            return True
    return False


_BENIGN_BODY_VAL_RE = re.compile(
    r"\b(?:null|none|nil|false|true|ok|success|n/a|na)\b",
    re.IGNORECASE,
)
_BUSINESS_ERROR_CODE_KEYS = frozenset({
    "errorcode",
    "error_code",
    "errcode",
    "err_code",
    "faultcode",
    "bizerrorcode",
})
_HTTP_STATUS_KEYS = frozenset({
    "status",
    "statuscode",
    "status_code",
    "httpstatus",
    "http_status",
})
_EMBEDDED_JSON_KEY_RE = re.compile(
    r'[{,]\s*"(?:error|errorCode|error_code|errorMessage|error_message|errCode|err_code'
    r'|faultCode|bizErrorCode|message|detail|details|reason|faultstring|description)"\s*:',
    re.IGNORECASE,
)
_EMBEDDED_JSON_FIELD_RE = re.compile(
    r'[{,]\s*"(error|errorCode|error_code|errorMessage|error_message|errCode|err_code'
    r'|faultCode|bizErrorCode|message|detail|details|reason|faultstring|description)"\s*:\s*'
    r'(?:"((?:[^"\\]|\\.)*)(?:"|$)|(-?\d+))',
    re.IGNORECASE,
)
_EMBEDDED_XML_FIELD_RE = re.compile(
    r"<(?:faultstring|errorMessage)\b[^>]*>\s*"
    r"(?:<!\[CDATA\[(.*?)(?:\]\]>|$)|([^<]*))"
    r"\s*(?:</(?:faultstring|errorMessage)>|$)",
    re.IGNORECASE | re.DOTALL,
)
_RESPONSE_BODY_MARKER_RE = re.compile(
    r"\b(?:response\s+body|тело\s+ответа)\s*:\s*",
    re.IGNORECASE,
)
_TRAILING_ASSERTION_RE = re.compile(
    r"(?:[;\n]\s*(?:expected|actual|but\s+was|ожидал)|\n)",
    re.IGNORECASE,
)


def _has_env_evidence(quote: str) -> bool:
    """В цитате есть сетевой сбой или фактически полученный статус 502/503/504 (не expected и не номер строки)."""
    if _ENV_KEYWORD_RE.search(quote):
        return True
    cleaned = _EXPECTED_STATUS_STRIP_RE.sub(" ", quote)
    return bool(_ENV_OBSERVED_STATUS_RE.search(cleaned))


def _bounded_json_slice(text: str) -> str:
    """Вырезать первый сбалансированный JSON-объект/массив в начале ``text`` (или до конца)."""
    opener = text[0]
    closer = "}" if opener == "{" else "]"
    depth = 0
    in_str = False
    escaped = False
    for idx, ch in enumerate(text):
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == opener:
            depth += 1
        elif ch == closer:
            depth -= 1
            if depth == 0:
                return text[: idx + 1]
    return text


def _json_obj_has_details(obj: Any, parent_key: str = "") -> bool:
    """Рекурсивно проверить значения декодированного JSON-тела ответа."""
    key_low = parent_key.casefold()
    if key_low in _HTTP_STATUS_KEYS:
        return False
    if isinstance(obj, dict):
        return any(_json_obj_has_details(val, str(k)) for k, val in obj.items())
    if isinstance(obj, list):
        return any(_json_obj_has_details(item, parent_key) for item in obj)
    if isinstance(obj, str):
        return _has_http_error_details(_BENIGN_BODY_VAL_RE.sub(" ", obj))
    if isinstance(obj, int) and not isinstance(obj, bool):
        return key_low in _BUSINESS_ERROR_CODE_KEYS and obj != 0
    return False


def _try_parse_json_details(raw: str) -> bool | None:
    """Разобрать JSON в начале ``raw`` структурно; ``None``, если фрагмент невалиден или обрезан."""
    bounded = _bounded_json_slice(raw)
    try:
        parsed = json.loads(bounded)
    except ValueError:
        return None
    return _json_obj_has_details(parsed)


def _json_values_have_details(snippet: str) -> bool:
    """Проверить значения (включая обрезанные строки и числовые бизнес-коды) в JSON-фрагменте."""
    for match in _EMBEDDED_JSON_FIELD_RE.finditer(snippet):
        key_low = match.group(1).casefold()
        str_val = match.group(2)
        if str_val is not None:
            cleaned = _BENIGN_BODY_VAL_RE.sub(" ", str_val)
            if _has_http_error_details(cleaned):
                return True
            continue
        num_val = match.group(3)
        if num_val is not None and key_low in _BUSINESS_ERROR_CODE_KEYS and int(num_val) != 0:
            return True
    return False


def _xml_values_have_details(snippet: str) -> bool:
    """Проверить значения ``<faultstring>`` / ``<errorMessage>`` (включая CDATA)."""
    for xml_match in _EMBEDDED_XML_FIELD_RE.finditer(snippet):
        raw_val = xml_match.group(1) if xml_match.group(1) is not None else xml_match.group(2)
        cleaned = _BENIGN_BODY_VAL_RE.sub(" ", raw_val or "")
        if _has_http_error_details(cleaned):
            return True
    return False


def _has_embedded_http_error_details(quote: str) -> bool:
    """Извлечь тело ответа / значение поля ошибки из сообщения или трейса и проверить его содержание."""
    body_match = _RESPONSE_BODY_MARKER_RE.search(quote)
    if body_match:
        raw_body = quote[body_match.end():].lstrip()
        if not raw_body:
            return False
        if raw_body[0] in "{[":
            parsed = _try_parse_json_details(raw_body)
            if parsed is not None:
                return parsed
            if _json_values_have_details(raw_body):
                return True
            # Обрезанный произвольный JSON без известных ключей: берём только значения после «:».
            str_vals = re.findall(r':\s*"((?:[^"\\]|\\.)*)(?:"|$)', raw_body)
            return any(_has_http_error_details(_BENIGN_BODY_VAL_RE.sub(" ", v)) for v in str_vals)
        if _EMBEDDED_XML_FIELD_RE.search(raw_body):
            return _xml_values_have_details(raw_body)
        cut = _TRAILING_ASSERTION_RE.search(raw_body)
        plain = raw_body[: cut.start()] if cut else raw_body
        return _has_http_error_details(_BENIGN_BODY_VAL_RE.sub(" ", plain))
    if _json_values_have_details(quote):
        return True
    if _xml_values_have_details(quote):
        return True
    pos = quote.find("{")
    while pos != -1:
        bounded = _bounded_json_slice(quote[pos:])
        parsed = _try_parse_json_details(bounded)
        if parsed is not None:
            if parsed and _EMBEDDED_JSON_KEY_RE.search(bounded):
                return True
            pos = quote.find("{", pos + max(1, len(bounded)))
        else:
            pos = quote.find("{", pos + 1)
    return False


def _has_http_error_details(quote: str) -> bool:
    """В цитате ответа HTTP есть осмысленные детали ошибки, а не только голый код/запрос/метаданные."""
    stripped = _HTTP_META_STRIP_RE.sub(" ", quote)
    remainder = _GENERIC_HTTP_NOISE_RE.sub(" ", stripped)
    return sum(char.isalnum() for char in remainder) >= 4


def _verified_observations(
    analysis: ClusterAnalysis,
    sources: dict[str, dict[str, Any]] | None,
) -> list[tuple[Observation, dict[str, Any]]]:
    """Сверенные не-изображения из НАБЛЮДЕНИЙ: цитата достаточной длины и найдена в своём куске."""
    if sources is None:
        return []
    result: list[tuple[Observation, dict[str, Any]]] = []
    for obs in analysis.observations:
        record = sources.get(obs.source_id)
        if record is None or record.get("kind") == "image":
            continue
        significant = sum(char.isalnum() for part in quote_parts(obs.quote) for char in part)
        if significant < MIN_QUOTE_CHARS:
            continue
        if quote_found(obs.quote, str(record.get("text") or "")):
            result.append((obs, record))
    return result


def _proven_without_service_log(
    analysis: ClusterAnalysis,
    project_root: Path,
    sources: dict[str, dict[str, Any]] | None,
    code_errors: list[str],
) -> bool:
    """Причина уже доказана данными без лога сервиса — требовать «лог» в НЕ ХВАТАЕТ не нужно."""
    category = analysis.category
    if category in (None, "неизвестно"):
        return False
    if category == "тест":
        if not code_errors and code_locations(analysis, project_root):
            return True
        # Если модель уже указала файл в КОД, но ошиблась в пути или номере строки, не добавляем
        # ложную ошибку про нехватку лога — пусть сначала поправит ссылку КОД.
        return bool(code_errors) and any(_has_file_ref_syntax(line) for line in analysis.code)
    verified = _verified_observations(analysis, sources)
    if category == "окружение":
        return any(_has_env_evidence(obs.quote) for obs, _record in verified)
    if category in SERVICE_FAULT_CATEGORIES:
        for obs, record in verified:
            if (
                record.get("kind") == "log"
                and record.get("section") == "HTTP"
                and _has_http_error_details(obs.quote)
            ):
                return True
            if (
                record.get("kind") in ("message", "trace")
                and _has_embedded_http_error_details(obs.quote)
            ):
                return True
    return False


def category_errors(
    analysis: ClusterAnalysis,
    sources: dict[str, dict[str, Any]] | None,
    exact_kb: Mapping[str, str],
) -> list[str]:
    """«приложение» и «данные» — по сверенной цитате или точной записи базы знаний.

    Сверенная цитата — лог операции, сообщение, трейс или HTTP-ответ: однозначна ли в ней
    ошибка сервиса (а не голый код 500), решает модель по заданию. Только цитаты со
    скриншота скрипт не сверяет — такую категорию он не принимает. Реестра нет (``sources``
    — ``None``) — цитаты не сверить, разбор принимается (неполадка скилла, модель её не
    исправит).
    """
    category = analysis.category
    if sources is None or category not in SERVICE_FAULT_CATEGORIES:
        return []
    if quotes_checked_source(analysis, sources):
        return []
    if analysis.kb_ref and exact_kb.get(analysis.kb_ref) == category:
        return []
    return [CATEGORY_UNCONFIRMED_ERROR.format(category=category)]


def consistency_errors(analysis: ClusterAnalysis) -> list[str]:
    """«СОГЛАСОВАННОСТЬ» обязательна, когда в задании несколько примеров."""
    options = "«одна причина», «разные проблемы — <чем отличаются примеры>» или «недостаточно данных»"
    if not analysis.consistency:
        return [f"в данных несколько примеров — добавь «СОГЛАСОВАННОСТЬ:» {options}"]
    if analysis.consistency_kind is None:
        text = _one_line(analysis.consistency).lower()
        leading = re.split(r"\s*[—–]\s*", text, maxsplit=1)[0]
        found = [f"«{prefix}»" for prefix, _kind in _CONSISTENCY_KINDS if prefix in leading]
        hint = (
            f" (в начале строки перечислены {' и '.join(found)})"
            if len(found) > 1
            else ""
        )
        return [(
            f"в «СОГЛАСОВАННОСТЬ:» выбери ровно один вариант, без перечисления и шаблонных "
            f"заполнителей в <…>{hint}: {options}"
        )]
    if analysis.consistency_kind == "different" and len(analysis.consistency_detail) < 10:
        return ["в «СОГЛАСОВАННОСТЬ: разные проблемы — …» после «—» назови, чем отличаются примеры"]
    return []


def observation_errors(
    analysis: ClusterAnalysis,
    sources: dict[str, dict[str, Any]] | None,
) -> list[str]:
    """Проблемы «НАБЛЮДЕНИЯ» и «НЕ ХВАТАЕТ» разбора нового формата.

    Совпадение цитаты подтверждает наблюдение, а не причинную связь: проверяется
    только, что строка действительно есть в названном куске данных.
    """
    errors: list[str] = []
    unknown = analysis.category == "неизвестно"
    for line in analysis.bad_observations:
        errors.append(
            f"в «НАБЛЮДЕНИЯ:» строка «{line[:80]}» не в формате {OBSERVATION_LINE}: id куска "
            "данных из задания в скобках и цитата в кавычках"
        )
    if not analysis.observations and not unknown:
        errors.append(
            "нет раздела «НАБЛЮДЕНИЯ:» с цитатами — добавь 1–3 строки "
            f"{OBSERVATION_LINE} из «Данных» задания (без наблюдений можно только с "
            "категорией «неизвестно» и «НЕ ХВАТАЕТ:»)"
        )
    if unknown and not analysis.missing_text:
        errors.append(
            "при категории «неизвестно» в «НЕ ХВАТАЕТ:» напиши, каких данных нет и какая "
            "проверка различит версии причины"
        )
    if sources is None:
        # Модель тут ничего не исправит: разбор принимается, цитаты помечаются в отчёте.
        return errors
    known = ", ".join(sorted(sources, key=lambda key: int(key[1:]) if key[1:].isdigit() else 0))
    for observation in analysis.observations:
        source_id, quote = observation.source_id, observation.quote
        short = quote if len(quote) <= 80 else quote[:79] + "…"
        record = sources.get(source_id)
        if record is None:
            errors.append(
                f"в «НАБЛЮДЕНИЯ:» источника {source_id} нет в задании "
                f"({'есть ' + known if known else 'кусков данных в задании нет'})"
            )
            continue
        significant = sum(char.isalnum() for part in quote_parts(quote) for char in part)
        if significant < MIN_QUOTE_CHARS:
            errors.append(
                f"в «НАБЛЮДЕНИЯ:» цитата «{short}» слишком короткая — возьми из {source_id} "
                f"строку не короче {MIN_QUOTE_CHARS} букв и цифр"
            )
            continue
        if record.get("kind") == "image":
            # Текст со скриншота прочитала модель — сверить его не с чем (отчёт так и пишет).
            continue
        if quote_found(quote, str(record.get("text") or "")):
            continue
        elsewhere = [key for key, other in sources.items()
                     if key != source_id and quote_found(quote, str(other.get("text") or ""))]
        if elsewhere:
            errors.append(
                f"в «НАБЛЮДЕНИЯ:» цитата «{short}» есть в {elsewhere[0]}, а не в {source_id} — "
                f"укажи [{elsewhere[0]}]"
            )
        else:
            errors.append(
                f"в «НАБЛЮДЕНИЯ:» цитаты «{short}» нет в {source_id} — скопируй строку из этого "
                "куска «Данных» задания дословно (пропуск внутри цитаты — «…»)"
            )
    return errors


def _looks_like_file_ref(raw: str) -> bool:
    normalized = raw.replace("\\", "/")
    return "/" in normalized or PurePath(normalized).suffix.lower() in (
        SOURCE_EXTENSIONS | _CONFIG_EXTENSIONS
    )


def _code_location(text: str, root: Path) -> tuple[str, str | None] | None:
    """Новые формы пути с пробелами, затем прежний поиск ссылки среди текста."""
    for quoted in _QUOTED_LOCATION_RE.finditer(text):
        location = _LOCATION_RE.fullmatch(quoted.group("content"))
        if location is None or not _looks_like_file_ref(location.group("path")):
            continue
        # Сохраняем первый legacy match, включая вызов метода с именем фикстуры.
        if _PATH_RE.search(text[:quoted.start()]):
            break
        return location.group("path"), location.group("line") or quoted.group("line")

    # Выбираем самый длинный существующий начальный путь. Описание, начинающееся
    # после имени файла, не должно стать частью пути, а несколько точек — обрезать его.
    for ending in reversed(list(_LOCATION_END_RE.finditer(text))):
        location = _LOCATION_RE.fullmatch(text[:ending.end()].strip())
        if location is None or not _looks_like_file_ref(location.group("path")):
            continue
        raw = location.group("path").replace("\\", "/")
        if not any(char.isspace() for char in raw):
            continue  # для обычного пути сохраняем прежний поиск без лишнего stat
        candidate = Path(raw)
        try:
            path = candidate if candidate.is_absolute() else root / candidate
            if path.resolve().is_file():
                # Принадлежность проекту проверяется позже: внешний существующий
                # путь нельзя заменить внутренним basename через запасной поиск.
                return raw, location.group("line")
        except (OSError, ValueError):
            continue

    legacy = _PATH_RE.search(text)
    return (legacy.group("path"), legacy.group("line")) if legacy else None


def code_locations(analysis: ClusterAnalysis, project_root: Path) -> list[tuple[str, int | None]]:
    """Места из раздела КОД, найденные в проекте: (путь от корня проекта, строка).

    Имя файла без пути разрешается, только если оно однозначно (как в ``code_ref_errors``);
    не найденные и внешние пути пропускаются.
    """
    root = project_root.resolve()
    result: list[tuple[str, int | None]] = []
    for line in analysis.code:
        location = _code_location(line, root)
        if location is None or not _looks_like_file_ref(location[0]):
            continue
        raw, number = location[0].replace("\\", "/"), location[1]
        candidate = Path(raw)
        path = candidate if candidate.is_absolute() else root / candidate
        try:
            resolved = path.resolve()
            if not resolved.is_file() and "/" not in raw:
                found = [c for c in _index(root).candidates(PurePath(raw).stem) if c.name == raw]
                if len(found) == 1:
                    resolved = (root / found[0]).resolve()
            relative = resolved.relative_to(root)
        except (OSError, ValueError):
            continue
        if resolved.is_file():
            result.append((relative.as_posix(), int(number) if number else None))
    return result


def code_ref_errors(analysis: ClusterAnalysis, project_root: Path) -> list[str]:
    """Проблемы ссылок из раздела КОД: нет файла в проекте, нет пути к файлу или строка вне файла."""
    errors: list[str] = []
    root = project_root.resolve()
    for line in analysis.code:
        location = _code_location(line, root)
        if location is None or not _looks_like_file_ref(location[0]):
            errors.append(
                f"в «КОД:» строка «{_clip(line, 80)}» не содержит пути к файлу проекта — "
                "укажи <путь от корня проекта>:<строка> или удали строку КОД"
            )
            continue
        raw, number = location
        raw = raw.replace("\\", "/")
        suffix = PurePath(raw).suffix.lower()
        candidate = Path(raw)
        path = candidate if candidate.is_absolute() else root / candidate
        try:
            resolved = path.resolve()
            inside = resolved == root or root in resolved.parents
        except (OSError, ValueError):
            inside = False
        if inside and not resolved.is_file() and "/" not in raw and suffix in SOURCE_EXTENSIONS:
            # «OrderTest.java:6» из кадра стека: без пути принимаем однозначное имя файла.
            found = [c for c in _index(root).candidates(PurePath(raw).stem) if c.name == raw]
            if len(found) > 1:
                options = ", ".join(sorted(c.as_posix() for c in found)[:3])
                errors.append(
                    f"в «КОД:» имя «{raw}» встречается в нескольких файлах ({options}) — "
                    "укажи путь относительно корня проекта"
                )
                continue
            if found:
                try:
                    resolved = (root / found[0]).resolve()
                    inside = resolved == root or root in resolved.parents
                except (OSError, ValueError):
                    inside = False
        if not inside or not resolved.is_file():
            errors.append(
                f"в «КОД:» файл «{raw}» не найден в проекте {root} — "
                "укажи путь относительно корня проекта или удали строку КОД"
            )
            continue
        total = _line_count(resolved) if number else None
        if number and total is not None and not 1 <= int(number) <= total:
            errors.append(
                f"в «КОД:» строка {number} вне файла «{raw}» (в файле {total} строк) — "
                "укажи строку, которая есть в файле"
            )
    return errors


_index_cache: dict[Path, ProjectIndex] = {}


def _index(root: Path) -> ProjectIndex:
    """Индекс исходников проекта; `next` проверяет все разборы подряд, обход диска один на процесс."""
    if root not in _index_cache:
        _index_cache[root] = ProjectIndex(root)
    return _index_cache[root]


def _line_count(path: Path) -> int | None:
    try:
        if path.stat().st_size > MAX_CHECKED_FILE_BYTES:
            return None
        return len(path.read_text(encoding="utf-8", errors="replace").splitlines())
    except OSError:
        return None


def _strip_category(cause: str) -> str:
    category = detect_category(cause)
    if category is None:
        return cause.strip()
    head = cause.strip().lstrip("[«\"'(*`_")
    for alias in sorted(_CATEGORY_ALIASES, key=len, reverse=True):
        if head.lower().startswith(alias):
            head = head[len(alias):]
            break
    return head.lstrip(" ]»\"')*`_—–-:").strip()


def _join(lines: list[str]) -> str:
    return "\n".join(lines).strip()


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"
