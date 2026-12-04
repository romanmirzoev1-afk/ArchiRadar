import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit


PARSER_VERSION = "0.2.0"


class InputError(ValueError):
    """Выгрузку сайта невозможно обработать."""


def local_path(path):
    if path.as_posix().startswith("//"):
        raise InputError("Требуется локальный путь")
    resolved = path.resolve()
    if resolved.as_posix().startswith("//"):
        raise InputError("Требуется локальный путь")
    return resolved


def site_indexes(source):
    if source.is_file():
        return [source]
    if source.is_dir():
        if (source / "result.json").is_file():
            return [source / "result.json"]
        return sorted(
            (directory / "result.json" for directory in source.iterdir() if directory.is_dir()),
            key=lambda index: (index.parent.name.casefold(), index.parent.name),
        )
    raise InputError("Входной файл или каталог отсутствует")


def read_index(index):
    try:
        index_path = local_path(index)
        if not index_path.is_relative_to(index.parent.resolve()):
            raise InputError("Индекс ведёт за пределы каталога сайта")
        result = json.loads(index_path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError as error:
        raise InputError("Индекс отсутствует") from error
    except InputError:
        raise
    except (ValueError, OSError, RuntimeError) as error:
        raise InputError("Не удалось прочитать JSON индекса") from error
    if not isinstance(result, dict):
        raise InputError("Индекс должен быть JSON-объектом")
    if result.get("version") != PARSER_VERSION:
        raise InputError("Неподдерживаемая версия выгрузки")
    for key in ("pages", "projects"):
        records = result.get(key)
        if not isinstance(records, list) or not all(isinstance(item, dict) for item in records):
            raise InputError(f"В индексе ожидается массив объектов {key}")
    return result


def web_url(value):
    if not isinstance(value, str) or not value.startswith(("https://", "http://")):
        return None
    if any(ord(char) < 33 or ord(char) > 126 or char in '<>"{}|\\^' for char in value):
        return None
    try:
        return value if urlsplit(value).hostname else None
    except ValueError:
        return None


def timestamp(value):
    if not isinstance(value, str) or "T" not in value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed.isoformat() if parsed.tzinfo else None


@dataclass(frozen=True)
class Page:
    number: int
    data: dict
    url: str | None
    date: str | None
    path: str | None
    lines: tuple[str, ...]


def read_pages(index, result, issues):
    root = index.parent.resolve()
    pages = []
    for number, data in enumerate(result["pages"]):
        if data.get("stale"):
            issues.append({"code": "stale_page", "location": f"/pages/{number}"})
            continue
        candidates = (
            ("markdown_clean", data.get("markdown_clean")),
            ("markdown_raw", data.get("markdown_raw") or data.get("markdown")),
        )
        lines, relative = (), None
        for key, name in candidates:
            location = f"/pages/{number}/{key}"
            if not isinstance(name, str) or not name.strip():
                issues.append({"code": "missing_markdown", "location": location})
                continue
            try:
                path = Path(name)
                if path.anchor:
                    raise InputError("Ожидается относительный путь")
                path = local_path(root / path)
                if not path.is_relative_to(root):
                    raise InputError("Путь ведёт за пределы каталога сайта")
                lines = tuple(path.read_text(encoding="utf-8-sig").splitlines())
            except UnicodeError:
                issues.append({"code": "missing_markdown", "location": location})
                continue
            except (RuntimeError, ValueError):
                issues.append({"code": "invalid_markdown_path", "location": location})
                continue
            except OSError:
                issues.append({"code": "missing_markdown", "location": location})
                continue
            relative = path.relative_to(root).as_posix()
            break
        pages.append(Page(
            number, data, web_url(data.get("final_url")) or web_url(data.get("url")),
            timestamp(data.get("fetched_at")), relative, lines,
        ))
    return pages
