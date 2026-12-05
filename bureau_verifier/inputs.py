"""Чтение выбранных записей, нормализация и консервативная дедупликация."""

import hashlib
import ipaddress
import re
import unicodedata
from urllib.parse import quote, urlsplit, urlunsplit

LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")


def normalize(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Адрес отсутствует")
    value = value.strip()
    if any(c.isspace() or ord(c) < 32 or c == "\\" for c in value):
        raise ValueError("Неоднозначный адрес")
    if value.startswith("//"):
        value = "https:" + value
    elif "://" not in value:
        value = "https://" + value
    try:
        parts = urlsplit(value)
        if parts.scheme not in {"https", "http"} or "@" in parts.netloc:
            raise ValueError
        host = (parts.hostname or "").rstrip(".").encode("idna").decode("ascii").lower()
        port = parts.port
    except (UnicodeError, ValueError) as error:
        raise ValueError("Нужен корректный HTTP(S)-адрес без учётных данных") from error
    if len(host) > 253 or not all(LABEL.fullmatch(label) for label in host.split(".")):
        raise ValueError("Недействительное доменное имя")
    if "." not in host or host.rsplit(".", 1)[-1].isdigit():
        raise ValueError("Нужно публичное доменное имя")
    default_port = 443 if parts.scheme == "https" else 80
    authority = f"{host}:{port}" if port is not None and port != default_port else host
    if port == 0:
        raise ValueError("Недействительный порт")
    path = quote(parts.path or "/", safe="/%!$&'()*+,;=:@-._~")
    query = quote(parts.query, safe="!$&'()*+,;=:@/?%-._~[]")
    return urlunsplit((parts.scheme, authority, path, query, ""))


def text_key(value):
    normalized = unicodedata.normalize("NFKC", value or "").casefold().replace("ё", "е")
    return " ".join(re.findall(r"[^\W_]+", normalized))


def variant_urls(url):
    parts = urlsplit(url)
    host = parts.hostname
    if parts.port is None:
        alternate = host.removeprefix("www.") if host.startswith("www.") else "www." + host
        yield parts._replace(netloc=alternate).geturl()
        scheme = "http" if parts.scheme == "https" else "https"
        yield parts._replace(scheme=scheme).geturl()
    if parts.path != "/" or parts.query:
        yield parts._replace(path="/", query="").geturl()


def group_rows(rows):
    groups = {}
    seen_ids = set()
    for row in rows:
        try:
            url, issue = normalize(row.get("raw_url")), None
        except ValueError as error:
            url, issue = None, str(error)
        oid = row.get("organization_id")
        name, city = text_key(row["company"]), text_key(row.get("city"))
        source = (row["book"], row["sheet"], int(row["row"]))
        key = ("id", oid) if oid else ("exact", name, city, url) if (name and city and url) else ("row", *source)
        if key in groups:
            existing = groups[key]
            if (existing["name_key"], existing["city_key"], existing["url"]) != (name, city, url):
                raise ValueError("Один идентификатор организации связан с конфликтующими записями")
        else:
            oid = oid or "org-" + hashlib.sha256(repr(key).encode()).hexdigest()[:20]
            if oid in seen_ids:
                raise ValueError("Повтор идентификатора организации")
            seen_ids.add(oid)
            groups[key] = dict(row=row, id=oid, url=url, issue=issue, sources=[],
                               name_key=name, city_key=city)
        s = dict(book=source[0], sheet=source[1], row=source[2], raw_url=row.get("raw_url"))
        if s not in groups[key]["sources"]:
            groups[key]["sources"].append(s)
    return list(groups.values())


def public_name(host):
    """Исключает имена, зарезервированные для локального применения."""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return not host.endswith((".localhost", ".local", ".internal", ".invalid", ".test", ".home.arpa", ".onion"))
    return False
