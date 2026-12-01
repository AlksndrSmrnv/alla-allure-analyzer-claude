"""Действие ``publish`` расширения git-publish: применённая правка → новая ветка на remote.

Рабочая копия, индекс и текущая ветка инженера не меняются: коммит собирается во
временном индексе git (``GIT_INDEX_FILE``) от базового коммита, а в него попадает ровно
правка из отметки ``apply`` — чужие незакоммиченные изменения того же файла и других
файлов в коммит не уходят. Ветка создаётся локально без checkout и пушится на remote.

Выгрузка разрешена только на адреса remote, явно перечисленные в
``[git-publish].allowed_remotes`` проектного ``alla-extensions/config.toml`` (пустой список
запрещает выгрузку). Все команды git запускаются с запретом внешних протоколов
(``protocol.allow=never``, ``protocol.ext.allow=never``, ``GIT_ALLOW_PROTOCOL``).

Запускает скилл (``alla_skill.py extensions action git-publish publish --context …``):
контекст события ``after_apply`` — в ``ALLA_CONTEXT``. Сообщение коммита — файл
``<stem>.message.txt`` рядом с контекстом (его пишет субагент); результат —
``<stem>.result.json``, по нему повтор не создаёт вторую ветку, а хук ``after_revert``
напоминает о ветке на сервере.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

GIT_TIMEOUT = 30
NETWORK_TIMEOUT = 90
MAX_BRANCH_SUFFIX = 20
MESSAGE_LIMIT = 5000
URL_RE = re.compile(r"https?://\S+")
_HOST_LABEL_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_LOCAL_GIT_OPTIONS = (
    "-c", "protocol.allow=never",
    "-c", "protocol.ext.allow=never",
    "-c", "protocol.file.allow=never",
    "-c", "http.followRedirects=false",
    "-c", "submodule.recurse=false",
)


class PublishError(Exception):
    """Выгрузка невозможна; текст — для пользователя."""


def remote_git_options(allow_local: bool, remote_urls: tuple[str, ...] = ()) -> tuple[str, ...]:
    """Опции git для сетевых команд: только https/http/ssh (и file при allow_local), без редиректов и субмодулей."""
    options: list[str] = [
        "-c", "protocol.allow=never",
        "-c", "protocol.ext.allow=never",
        "-c", "protocol.https.allow=always",
        "-c", "protocol.http.allow=always",
        "-c", "protocol.ssh.allow=always",
        "-c", f"protocol.file.allow={'always' if allow_local else 'never'}",
        "-c", "http.followRedirects=false",
        "-c", "push.recurseSubmodules=no",
        "-c", "submodule.recurse=false",
    ]
    for url in remote_urls:
        if url.lower().startswith(("http://", "https://")):
            options.extend(("-c", f"http.{url}.followRedirects=false"))
    return tuple(options)


def git(
    repo: Path,
    *args: str,
    env: dict[str, str] | None = None,
    data: bytes | None = None,
    timeout: int = GIT_TIMEOUT,
    check: bool = True,
    allow_remote: bool = False,
    allow_local: bool = False,
    remote_urls: tuple[str, ...] = (),
) -> subprocess.CompletedProcess[bytes]:
    options = remote_git_options(allow_local, remote_urls) if allow_remote else _LOCAL_GIT_OPTIONS
    allow_protocol = (
        ("https:http:ssh:file" if allow_local else "https:http:ssh")
        if allow_remote
        else ""
    )
    run_env = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GCM_INTERACTIVE": "never",
        "GIT_ALLOW_PROTOCOL": allow_protocol,
        **(env or {}),
    }
    try:
        result = subprocess.run(
            ["git", *options, "-C", str(repo), *args],
            input=data,
            stdin=subprocess.DEVNULL if data is None else None,
            capture_output=True,
            env=run_env,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise PublishError(f"git {args[0]} не ответил за {timeout} с") from exc
    except OSError as exc:
        raise PublishError(f"git не запускается: {exc}") from exc
    if check and result.returncode != 0:
        raise PublishError(f"git {args[0]}: {_tail(result.stderr) or f'код {result.returncode}'}")
    return result


def out(result: subprocess.CompletedProcess[bytes]) -> str:
    return result.stdout.decode("utf-8", "replace").strip()


def _tail(stderr: bytes, lines: int = 3) -> str:
    text = stderr.decode("utf-8", "replace").strip().splitlines()
    return " / ".join(line.strip() for line in text[-lines:])


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical_host(raw_host: str) -> str:
    host = raw_host.strip()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if not host or host.endswith(".") or "%" in host:
        raise ValueError
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        ascii_host = host.encode("idna").decode("ascii").lower()
        if re.fullmatch(r"[0-9.]+", ascii_host) or any(
            not _HOST_LABEL_RE.fullmatch(label) for label in ascii_host.split(".")
        ):
            raise ValueError from None
        return ascii_host
    compressed = address.compressed
    return f"[{compressed}]" if address.version == 6 else compressed


def _canonical_repo_path(raw_path: str) -> str:
    """Точный путь репозитория без ``//``, ``..``, percent-encoding и удаления ``.git``."""
    if not raw_path or "?" in raw_path or "#" in raw_path or "%" in raw_path:
        raise ValueError
    path = raw_path if raw_path.startswith("/") else "/" + raw_path
    if "//" in path:
        raise ValueError
    stripped = path[:-1] if len(path) > 1 and path.endswith("/") else path
    segments = stripped[1:].split("/")
    if not segments or any(segment in ("", ".", "..") for segment in segments):
        raise ValueError
    return "/" + "/".join(segments)


def canonical_remote_url(raw: str, *, allow_local: bool, repo: Path) -> str:
    """Нормализованный адрес remote git; внешние протоколы и пароли в URL запрещены."""
    if not isinstance(raw, str):
        raise PublishError("адрес remote должен быть строкой")
    url = raw.strip()
    if not url or any(ord(ch) <= 32 for ch in url) or url.startswith("-") or "\\" in url:
        raise PublishError(f"недопустимый адрес remote «{raw}»")

    if "://" in url:
        scheme_prefix = url.split("://", 1)[0]
        if "::" in scheme_prefix:
            raise PublishError(f"недопустимый адрес remote «{raw}»")
        try:
            parts = urlsplit(url)
        except ValueError:
            raise PublishError(f"недопустимый адрес remote «{raw}»") from None
        scheme = parts.scheme.lower()
        if scheme == "file":
            if not allow_local:
                raise PublishError(
                    f"локальный адрес remote «{raw}» запрещён "
                    "(поддерживаются https://, http://, ssh:// и git@host:path)"
                )
            if parts.netloc not in ("", "localhost") or parts.query or parts.fragment or not parts.path:
                raise PublishError(f"недопустимый локальный адрес remote «{raw}»")
            resolved = Path(unquote(parts.path)).resolve()
            return f"file://{resolved.as_posix()}"
        if scheme not in ("https", "http", "ssh"):
            raise PublishError(
                f"протокол «{scheme}» в адресе remote «{raw}» запрещён "
                "(поддерживаются только https, http и ssh)"
            )
        try:
            if not parts.netloc or parts.password is not None or parts.query or parts.fragment:
                raise ValueError
            if scheme in ("https", "http") and parts.username is not None:
                raise ValueError
            if parts.netloc.endswith(":"):
                raise ValueError
            host = _canonical_host(parts.hostname or "")
            port = parts.port
            if port is None:
                port = {"https": 443, "http": 80, "ssh": 22}[scheme]
            if not 1 <= port <= 65535:
                raise ValueError
            path = _canonical_repo_path(parts.path)
            user_part = f"{parts.username}@" if parts.username else ""
            return f"{scheme}://{user_part}{host}:{port}{path}"
        except (ValueError, UnicodeError):
            raise PublishError(f"недопустимый адрес remote «{raw}»") from None

    if "::" in url:
        raise PublishError(f"недопустимый адрес remote «{raw}»")

    is_windows_drive = len(url) >= 2 and url[0].isalpha() and url[1] == ":"
    if not url.startswith(("/", ".")) and not is_windows_drive and ":" in url:
        user = ""
        rest = url
        if "@" in url:
            user, _, rest = url.partition("@")
            if not user or ":" in user or "/" in user or "@" in rest:
                raise PublishError(f"в адресе remote «{raw}» нельзя указывать пароль")
        host_raw, sep, path_raw = rest.partition(":")
        if not sep or "/" in host_raw or ":" in path_raw:
            raise PublishError(f"недопустимый адрес remote «{raw}»")
        try:
            host = _canonical_host(host_raw)
            is_abs_scp = path_raw.startswith("/")
            path = _canonical_repo_path(path_raw)
        except (ValueError, UnicodeError):
            raise PublishError(f"недопустимый адрес remote «{raw}»") from None
        user_part = f"{user}@" if user else ""
        # SCP и ssh:// держим раздельно (относительный SCP: scp-rel://, абсолютный SCP: scp-abs://),
        # чтобы формы с разным разбором пути в git никогда не смешивались.
        scheme = "scp-abs" if is_abs_scp else "scp-rel"
        return f"{scheme}://{user_part}{host}:22{path}"

    if not allow_local:
        raise PublishError(
            f"локальный адрес remote «{raw}» запрещён "
            "(поддерживаются https://, http://, ssh:// и git@host:path)"
        )
    candidate = Path(url)
    resolved = candidate.resolve() if candidate.is_absolute() else (repo / candidate).resolve()
    return f"file://{resolved.as_posix()}"


def check_remote_name(remote: str) -> str:
    """Имя remote из настроек: не URL, не флаг и без управляющих символов."""
    cleaned = remote.strip()
    if (
        not cleaned
        or cleaned.startswith("-")
        or any(ord(ch) <= 32 for ch in cleaned)
        or "://" in cleaned
        or "::" in cleaned
        or "\\" in cleaned
    ):
        raise PublishError(f"недопустимое имя remote «{remote}»")
    return cleaned


def verify_allowed_remote(top: Path, remote: str, settings: dict[str, Any]) -> tuple[bool, tuple[str, ...]]:
    """Проверить имя remote и то, что все его fetch/push URL входят в allowed_remotes."""
    allow_local = bool(settings.get("allow_local", False))
    raw_allowed = settings.get("allowed_remotes")
    if not isinstance(raw_allowed, list) or not raw_allowed:
        raise PublishError(
            "выгрузка запрещена: укажи разрешённые адреса remote в "
            'alla-extensions/config.toml: [git-publish] allowed_remotes = ["https://..."]'
        )
    allowed = {
        canonical_remote_url(str(entry), allow_local=allow_local, repo=top)
        for entry in raw_allowed
    }
    remote_name = check_remote_name(remote)
    fetch_res = git(top, "remote", "get-url", "--all", "--", remote_name, check=False)
    if fetch_res.returncode != 0:
        raise PublishError(
            f"в репозитории нет remote «{remote_name}». Укажи нужный в "
            'alla-extensions/config.toml: [git-publish] remote = "…"'
        )
    push_res = git(top, "remote", "get-url", "--push", "--all", "--", remote_name, check=False)
    if push_res.returncode != 0:
        raise PublishError(f"не удалось определить push URL для remote «{remote_name}»")
    fetch_urls = [line.strip() for line in out(fetch_res).splitlines() if line.strip()]
    push_urls = [line.strip() for line in out(push_res).splitlines() if line.strip()]
    if not fetch_urls or not push_urls:
        raise PublishError(f"у remote «{remote_name}» не задан URL")
    all_urls = tuple(dict.fromkeys((*fetch_urls, *push_urls)))
    for url in all_urls:
        canonical = canonical_remote_url(url, allow_local=allow_local, repo=top)
        if canonical not in allowed:
            raise PublishError(
                f"remote «{remote_name}» ({url}) не входит в разрешённые "
                "[git-publish].allowed_remotes в alla-extensions/config.toml"
            )
    # Гарантируем, что http.<url>.followRedirects в .git/config не обходит запрет редиректов.
    for url in all_urls:
        if url.lower().startswith(("http://", "https://")):
            effective = out(git(
                top, "config", "--get-urlmatch", "http.followRedirects", url,
                check=False, allow_remote=True, allow_local=allow_local, remote_urls=all_urls,
            )).lower()
            if effective != "false":
                raise PublishError(
                    f"в настройках git включены HTTP-перенаправления для {url} — "
                    "удалите http.*.followRedirects"
                )
    return allow_local, all_urls


def publish(context: dict[str, Any], context_file: Path) -> list[str]:
    problem = context.get("problem") or {}
    record = problem.get("record")
    if not isinstance(record, dict):
        raise PublishError("правка не применялась командой apply — выгружать нечего")
    settings = context["settings"]
    project = Path(context["project_root"])
    remote = check_remote_name(str(settings["remote"]))
    stem = context_file.stem
    result_file = context_file.with_name(f"{stem}.result.json")
    message_file = context_file.with_name(f"{stem}.message.txt")

    top = Path(out(git(project, "rev-parse", "--show-toplevel"))).resolve()
    target = (project / str(record["file"])).resolve()
    if not target.is_relative_to(top):
        raise PublishError(f"{record['file']} вне репозитория git {top}")
    rel = target.relative_to(top).as_posix()
    current = target.read_bytes()
    if sha256(current) != record["sha_after"]:
        raise PublishError(
            f"{record['file']} менялся после apply — в ветку ушли бы чужие правки. "
            "Выгрузи правку вручную."
        )
    allow_local, remote_urls = verify_allowed_remote(top, remote, settings)

    previous = _load(result_file)
    if previous.get("sha_after") == record["sha_after"] and previous.get("branch"):
        branch, commit = str(previous["branch"]), str(previous["commit"])
        if previous.get("pushed"):
            return [f"Эта правка уже выгружена в ветку {branch} (коммит {commit[:8]}) на {remote}."]
        if out(git(top, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False)) != commit:
            raise PublishError(
                f"локальная ветка {branch} от прошлой попытки изменилась — выгрузи правку вручную"
            )
    else:
        base = out(git(top, "rev-parse", "--verify", f"{settings['base']}^{{commit}}"))
        built = build_commit(top, project, base, rel, current, record, problem, _message(
            message_file, context
        ))
        if built is None:
            return [f"Правка уже есть в {settings['base']} — выгружать нечего."]
        commit = built
        branch = free_branch(
            top, remote, _branch_name(settings, context, problem),
            allow_local=allow_local, remote_urls=remote_urls,
        )
        git(top, "branch", branch, commit)
        _save(result_file, {"branch": branch, "commit": commit, "remote": remote,
                            "sha_after": record["sha_after"], "pushed": False, "url": None})

    push = git(
        top, "push", "--recurse-submodules=no", "-u", "--", remote,
        f"refs/heads/{branch}:refs/heads/{branch}",
        timeout=NETWORK_TIMEOUT, check=False, allow_remote=True,
        allow_local=allow_local, remote_urls=remote_urls,
    )
    if push.returncode != 0:
        raise PublishError(
            f"push в {remote} не прошёл ({_tail(push.stderr)}). Коммит {commit[:8]} лежит в "
            f"локальной ветке {branch}; повторить выгрузку можно той же командой."
        )
    url = _merge_request_url(push.stderr)
    _save(result_file, {"branch": branch, "commit": commit, "remote": remote,
                        "sha_after": record["sha_after"], "pushed": True, "url": url})
    current_branch = out(git(top, "rev-parse", "--abbrev-ref", "HEAD", check=False)) or "?"
    lines = [f"Правка выгружена в новую ветку {branch} на {remote} (коммит {commit[:8]})."]
    if url:
        lines.append(f"Создать merge request: {url}")
    lines.append(
        f"Локально ничего не изменилось: правка осталась незакоммиченной в ветке {current_branch}."
    )
    return lines


def build_commit(
    top: Path,
    project: Path,
    base: str,
    rel: str,
    current: bytes,
    record: dict[str, Any],
    problem: dict[str, Any],
    message: str,
) -> str | None:
    """Коммит «база + правка» во временном индексе; None — правка в базе уже есть."""
    listed = out(git(top, "ls-tree", base, "--", rel))
    if not listed:
        raise PublishError(f"файла {rel} нет в базовом коммите — выгрузи правку вручную")
    mode, _, blob = listed.split(maxsplit=3)[:3]
    base_bytes = git(top, "cat-file", "blob", blob).stdout
    with tempfile.TemporaryDirectory(prefix="alla-git-publish-") as tmp:
        env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
        git(top, "read-tree", base, env=env)
        if sha256(base_bytes) == record["sha_before"]:
            # В базе — ровно версия до правки: файл после apply и есть «база + правка», байт в байт.
            new_blob = out(git(top, "hash-object", "-w", "--stdin", data=current))
            git(top, "update-index", "--cacheinfo", f"{mode},{new_blob},{rel}", env=env)
        else:
            # В базе файл другой (незакоммиченные правки инженера, другая база, autocrlf):
            # кладём только показанный пользователю diff.
            args = ["apply", "--cached", "--whitespace=nowarn"]
            prefix = project.resolve().relative_to(top).as_posix()
            if prefix != ".":
                args.append(f"--directory={prefix}")
            applied = git(top, *args, str(problem["patch_path"]), env=env, check=False)
            if applied.returncode != 0:
                raise PublishError(
                    f"в базовом коммите {rel} отличается от версии до правки, и правка на него "
                    f"не ложится ({_tail(applied.stderr, 1)}). Выгрузи правку вручную."
                )
        tree = out(git(top, "write-tree", env=env))
    if tree == out(git(top, "rev-parse", f"{base}^{{tree}}")):
        return None
    committed = git(top, "commit-tree", tree, "-p", base, "-F", "-", data=message.encode("utf-8"),
                    check=False)
    if committed.returncode != 0:
        stderr = committed.stderr.decode("utf-8", "replace")
        if "user.email" in stderr or "tell me who you are" in stderr.lower():
            raise PublishError(
                "git не знает автора коммита. Пользователю нужно задать git config user.name "
                "и user.email"
            )
        raise PublishError(f"git commit-tree: {_tail(committed.stderr)}")
    return out(committed)


def free_branch(
    top: Path,
    remote: str,
    wanted: str,
    *,
    allow_local: bool = False,
    remote_urls: tuple[str, ...] = (),
) -> str:
    """Имя ветки, которой нет ни локально, ни на remote: ``wanted``, ``wanted-2``…"""
    for number in range(1, MAX_BRANCH_SUFFIX + 1):
        name = wanted if number == 1 else f"{wanted}-{number}"
        if git(top, "check-ref-format", "--branch", name, check=False).returncode != 0:
            raise PublishError(f"«{name}» — недопустимое имя ветки; поправь branch_prefix")
        local = git(top, "rev-parse", "--verify", "--quiet", f"refs/heads/{name}", check=False)
        if local.returncode == 0:
            continue
        remote_heads = git(
            top, "ls-remote", "--heads", "--", remote, f"refs/heads/{name}",
            timeout=NETWORK_TIMEOUT, check=False, allow_remote=True,
            allow_local=allow_local, remote_urls=remote_urls,
        )
        if remote_heads.returncode != 0:
            raise PublishError(f"нет связи с {remote}: {_tail(remote_heads.stderr)}")
        if not out(remote_heads):
            return name
    raise PublishError(f"ветки {wanted}…-{MAX_BRANCH_SUFFIX} уже заняты — выгрузи правку вручную")


def _branch_name(settings: dict[str, Any], context: dict[str, Any], problem: dict[str, Any]) -> str:
    return f"{settings['branch_prefix']}{context.get('launch_id')}-problem-{problem.get('number')}"


def _message(message_file: Path, context: dict[str, Any]) -> str:
    problem = context.get("problem") or {}
    trailer = f"alla: прогон {context.get('launch_id')}, проблема {problem.get('number')}"
    try:
        text = message_file.read_text(encoding="utf-8-sig", errors="replace").strip()
    except OSError:
        text = ""
    if not text:
        why = " ".join(str((problem.get("proposal") or {}).get("why") or "").split())
        text = f"fix(autotest): правка автотеста для проблемы {problem.get('number')}"
        if why:
            text += f"\n\n{why}"
    text = text[:MESSAGE_LIMIT]
    return (text if trailer in text else f"{text}\n\n{trailer}") + "\n"


def _merge_request_url(stderr: bytes) -> str | None:
    """Ссылку на создание MR/PR печатают GitLab, GitHub и Bitbucket в строках ``remote:``."""
    for line in stderr.decode("utf-8", "replace").splitlines():
        if line.startswith("remote:"):
            match = URL_RE.search(line)
            if match:
                return match.group(0)
    return None


def _load(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save(path: Path, data: dict[str, Any]) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main() -> int:
    context_file = Path(os.environ["ALLA_CONTEXT"])
    context = json.loads(context_file.read_text(encoding="utf-8"))
    try:
        lines = publish(context, context_file)
    except (PublishError, OSError) as exc:
        print("STATUS: error")
        print(f"Правку не выгрузил: {exc}")
        return 1
    print("STATUS: ok")
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
