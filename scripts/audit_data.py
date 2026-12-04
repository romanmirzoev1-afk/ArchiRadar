"""Локальный аудит трёх книг ArchiRadar. Скрипт пишет только агрегаты."""

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
from hashlib import file_digest
from itertools import combinations
import json
from pathlib import Path
import posixpath
import re
import sys
from tempfile import NamedTemporaryFile
import unicodedata
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import openpyxl
from openpyxl.utils import get_column_letter
import pandas as pd


ROOT = Path(__file__).resolve().parents[1]
EXPECTED_ROWS = 18_312
SOURCES = {
    "project": ("База проектные организации РФ..xlsx", 5),
    "design_1": ("Дизайнеры Архитекторы.xlsx", 1),
    "design_2": ("Дизайнеры архитекторы 2.xlsx", 1),
}
PROJECT_FIELDS = {
    "A": ("компания", "organization_name"), "B": ("телефоны", "phone"),
    "C": ("мобильные", "mobile"), "D": ("сайт", "website"),
    "E": ("e-mail", "email"), "F": ("регион", "region"), "G": ("город", "city"),
    "H": ("адрес", "address"), "I": ("сферы деятельности", "activity"),
    "K": ("facebook", "social_url"), "L": ("instagram", "social_url"),
    "M": ("vkontakte", "social_url"),
    "S": (None, "unknown_text"), "T": (None, "unknown_text"), "U": (None, "unknown_number"),
}
DESIGN_FIELDS = {
    "A": ("Регион", "region"), "B": ("Город", "city"),
    "C": ("ФИО", "person_or_profile"), "D": ("Специальность", "activity"),
    "E": ("Телефон", "phone"), "F": ("Email", "email"), "G": ("Сайт", "website"),
    "H": ("Соцсети", "social_url"), "I": (None, "social_url"), "J": (None, "social_url"),
}
MISSING_MARKERS = {
    "-", "--", "—", "–", ".", "?", "n/a", "na", "nan", "none", "null", "нет",
    "не указан", "не указана", "не указано", "отсутствует",
}
EXCEL_TYPES = {"s": "text", "inlineStr": "text", "n": "number", "d": "date",
               "b": "boolean", "f": "formula", "e": "error"}
SHEET_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
DOC_REL_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
PKG_REL_NS = "{http://schemas.openxmlformats.org/package/2006/relationships}"


def canonical(value):
    """Нормализация Unicode и пробелов без удаления смысловых отличий."""
    return " ".join(unicodedata.normalize("NFKC", str(value)).split()).casefold().replace("ё", "е")


def populated(value):
    if isinstance(value, str):
        return bool(value.strip())
    return not pd.isna(value)


def usable(value, kind):
    return (populated(value) and kind not in {"formula", "error"}
            and canonical(value) not in MISSING_MARKERS)


def ordered_counts(values):
    return dict(sorted(Counter(values).items(), key=lambda p: (-p[1], p[0])))


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def xml_sheet_metadata(path):
    """Читает признаки, недоступные на ReadOnlyWorksheet, без вывода содержимого."""
    result = {}
    with ZipFile(path) as book:
        workbook = ET.fromstring(book.read("xl/workbook.xml"))
        relationships = ET.fromstring(book.read("xl/_rels/workbook.xml.rels"))
        targets = {entry.get("Id"): entry.get("Target")
                   for entry in relationships.findall(PKG_REL_NS + "Relationship")}
        for sheet in workbook.findall(f"{SHEET_NS}sheets/{SHEET_NS}sheet"):
            target = targets[sheet.get(DOC_REL_NS + "id")]
            if "/worksheets/" not in f"/{target}":
                continue
            member = target.lstrip("/") if target.startswith("/") else posixpath.normpath(f"xl/{target}")
            root = ET.fromstring(book.read(member))
            hyperlink_nodes = root.findall(f"{SHEET_NS}hyperlinks/{SHEET_NS}hyperlink")
            directory, filename = posixpath.split(member)
            rel_member = posixpath.join(directory, "_rels", filename + ".rels")
            link_targets = {}
            if hyperlink_nodes and rel_member in book.namelist():
                link_rels = ET.fromstring(book.read(rel_member))
                link_targets = {entry.get("Id"): entry.get("Target")
                                for entry in link_rels.findall(PKG_REL_NS + "Relationship")}
            links = [(node.get("ref"), link_targets.get(node.get(DOC_REL_NS + "id")), node.get("location"))
                     for node in hyperlink_nodes]
            hidden = {"1", "true"}
            metadata = {
                "hidden_row_count": sum(row.get("hidden") in hidden for row in
                                        root.findall(f"{SHEET_NS}sheetData/{SHEET_NS}row")),
                "hidden_column_ranges": [
                    f"{get_column_letter(int(col.get('min')))}:{get_column_letter(int(col.get('max')))}"
                    for col in root.findall(f"{SHEET_NS}cols/{SHEET_NS}col") if col.get("hidden") in hidden
                ],
                "hyperlink_count": len(links),
                "merged_range_count": len(root.findall(f"{SHEET_NS}mergeCells/{SHEET_NS}mergeCell")),
            }
            result[sheet.get("name")] = metadata, links
    return result


def read_sheet(sheet, header_row, field_map, xml_metadata):
    columns = [get_column_letter(i) for i in range(1, (sheet.max_column or 0) + 1)]
    values, excel_types, row_numbers = [], [], []
    header = {}
    header_signature = None
    before_header, repeated_headers = 0, 0
    filled_rows = []
    for row_number, cells in enumerate(sheet.iter_rows(), 1):
        row = tuple(cell.value for cell in cells)
        if not any(map(populated, row)):
            continue
        filled_rows.append(row_number)
        if header_row is None:
            raise ValueError("На ранее пустом листе появились данные. Проверьте схему.")
        if row_number < header_row:
            before_header += 1
            continue
        signature = tuple(canonical(value) if populated(value) else None for value in row)
        if row_number == header_row:
            for col, value in zip(columns, signature):
                expected, _ = field_map.get(col, (None, "unmapped"))
                if value != (canonical(expected) if expected is not None else None):
                    raise ValueError(f"Изменилась схема заголовков в колонке {col}.")
                header[col] = expected
            header_signature = signature
        elif signature == header_signature:
            repeated_headers += 1
        else:
            values.append(row)
            excel_types.append(tuple(EXCEL_TYPES.get(cell.data_type, cell.data_type) for cell in cells))
            row_numbers.append(row_number)
    if header_row is not None and (not header or not all(
        col in columns for col, (label, _) in field_map.items() if label is not None
    )):
        raise ValueError("Отсутствует ожидаемый заголовок.")

    frame = pd.DataFrame(values, index=row_numbers, columns=columns, dtype=object)
    types = pd.DataFrame(excel_types, index=row_numbers, columns=columns, dtype=object)
    fields = []
    for col in columns:
        present = frame[col].map(populated).astype(bool)
        real = pd.Series(
            [usable(value, kind) for value, kind in zip(frame[col], types[col])],
            index=frame.index, dtype=bool,
        )
        kept_types = types.loc[present, col]
        fields.append({
            "column": col, "header": header.get(col), "role": field_map.get(col, (None, "unmapped"))[1],
            "filled_cells": int(present.sum()), "blank_cells": int((~present).sum()),
            "usable_cells": int(real.sum()),
            "fill_pct": round(100 * int(present.sum()) / len(frame), 2) if len(frame) else None,
            "excel_types": ordered_counts(kept_types),
            "placeholders": sum(canonical(value) in MISSING_MARKERS for value in frame.loc[present, col]),
            "formula_cells": int((kept_types == "formula").sum()),
            "error_cells": int((kept_types == "error").sum()),
            "distinct_usable_values": int(frame.loc[real, col].nunique()),
        })
    extent = sheet.max_row or 0
    return frame, types, {
        "sheet": sheet.title, "state": sheet.sheet_state,
        "declared_rows": extent, "declared_columns": len(columns),
        "nonempty_rows": len(filled_rows), "data_rows": len(frame),
        "data_columns": sum(field["filled_cells"] > 0 for field in fields),
        "blank_rows_within_bounds": extent - len(filled_rows),
        "blank_rows_after_last_value": extent - filled_rows[-1] if filled_rows else None,
        "header_row": header_row, "nonempty_rows_before_header": before_header,
        "repeated_header_rows": repeated_headers,
        "first_data_row": row_numbers[0] if row_numbers else None,
        "last_data_row": row_numbers[-1] if row_numbers else None,
        **xml_metadata, "fields": fields,
    }


DASHES = str.maketrans("−–—‑", "----")
EXTENSION = re.compile(r"(?:доб(?:авочный)?\.?|ext\.?|x|#)\s*\d{1,8}\s*$", re.I)
EMAIL_LOCAL = re.compile(r"[a-z0-9!#$%&'*+/=?^_\x60{|}~.-]{1,64}", re.I)
DOMAIN_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
MULTIPART_SUFFIX = {
    "com.ru", "net.ru", "org.ru", "pp.ru", "msk.ru", "spb.ru", "co.uk", "org.uk",
    "com.ua", "com.kz", "com.by", "com.au",
}
SHARED_SITE_DOMAINS = {
    "2gis.ru", "avito.ru", "artstation.com", "behance.net", "blogspot.com", "dzen.ru",
    "facebook.com", "github.io", "google.com", "google.ru", "houzz.com", "houzz.ru", "instagram.com", "linktr.ee",
    "livejournal.com", "mail.ru", "my1.ru", "narod.ru", "ok.ru", "pinterest.com",
    "profi.ru", "taplink.cc", "telegram.me", "tilda.ws", "t.me", "tumblr.com", "ucoz.ru",
    "vk.com", "vkontakte.ru", "wa.me", "weebly.com", "wix.com", "wixsite.com", "wordpress.com",
    "yadi.sk", "yandex.ru", "youla.ru", "youtube.com", "youtu.be",
}


def phone_token(token):
    token = token.strip().translate(DASHES)
    base, extension = EXTENSION.subn("", token)
    digits = re.sub(r"\D", "", base, flags=re.ASCII)
    if not re.fullmatch(r"\+?[\d ()\t.-]+", base.strip(), re.ASCII) or len(set(digits)) <= 1:
        return None, "invalid_fragment", bool(extension)
    compact = bool(re.fullmatch(r"\+?\d+", base.strip(), re.ASCII))
    if token.startswith("+"):
        if digits.startswith("7") and len(digits) == 11 and len(set(digits[1:])) > 1:
            return digits, "plus7_compact" if compact else "plus7_formatted", bool(extension)
        if not digits.startswith(("0", "7")) and 8 <= len(digits) <= 15:
            return digits, "other_international", bool(extension)
    elif len(digits) == 11 and digits[0] in "78" and len(set(digits[1:])) > 1:
        return "7" + digits[1:], f"prefix_{digits[0]}_" + ("compact" if compact else "formatted"), bool(extension)
    elif len(digits) == 10 and digits[0] in "3489":
        return "7" + digits, "national_10", bool(extension)
    return None, "invalid_fragment", bool(extension)


def split_phone(value, kind):
    value = str(value).strip()
    if kind == "number" and value.endswith(".0"):
        value = value[:-2]
    return [part.strip() for part in re.split(r"[,;/|\n\r]+", value) if part.strip()]


def hostname(value):
    try:
        host = value.rstrip(".").encode("idna").decode("ascii").lower()
    except UnicodeError:
        return None
    labels = host.split(".")
    if (len(host) > 253 or len(labels) < 2 or not all(DOMAIN_LABEL.fullmatch(label) for label in labels)
            or not re.fullmatch(r"[a-z]{2,63}|xn--[a-z0-9-]{2,59}", labels[-1])):
        return None
    return host


def email_token(token):
    token = re.sub(r"^mailto:", "", token.strip(), flags=re.I)
    local, sep, domain = token.rpartition("@")
    host = hostname(domain) if local and sep else None
    if (host and EMAIL_LOCAL.fullmatch(local) and ".." not in local
            and not local.startswith(".") and not local.endswith(".")):
        return f"{local.casefold()}@{host}"
    return None


def site_token(token):
    if re.search(r"\s", token):
        return None, None, "invalid_fragment", False
    explicit = re.match(r"^([a-z][a-z0-9+.-]*)://", token, re.I)
    format_name = explicit[1].casefold() if explicit else (
        "protocol_relative" if token.startswith("//") else "scheme_missing"
    )
    try:
        url = urlsplit(token if explicit or token.startswith("//") else "//" + token)
        host = hostname(url.hostname or "")
        port = url.port
    except ValueError:
        return None, None, "invalid_fragment", False
    if not host or url.username is not None or format_name not in {"http", "https", "scheme_missing", "protocol_relative"}:
        return None, None, "invalid_fragment", False
    if port == 0:
        return None, None, "invalid_fragment", False
    labels = host.split(".")
    suffix = ".".join(labels[-2:])
    base = ".".join(labels[-3:]) if suffix in MULTIPART_SUFFIX and len(labels) > 2 else suffix
    www = host.startswith("www.")
    return host.removeprefix("www."), base, format_name, www


def split_web(value):
    return [part.strip() for part in re.split(r"[\n\r|]+\s*|[;,]\s+|\s+(?=(?:https?://|www\.))",
                                               str(value).strip(), flags=re.I) if part.strip()]


def contact_profile(frame, types, columns, role):
    counters = Counter(dict.fromkeys((
        "filled_cells", "unusable_cells", "cells_with_valid", "cells_without_valid",
        "cells_with_invalid_fragment", "cells_with_multiple_valid_values", "valid_fragments",
        "invalid_fragments", "numeric_cells", "extensions", "explicit_www", "shared_site_fragments",
    ), 0))
    formats = Counter()
    row_keys = defaultdict(set)
    host_keys = defaultdict(set)
    for col in columns:
        for index, value, kind in zip(frame.index, frame[col], types[col]):
            if not populated(value):
                continue
            counters["filled_cells"] += 1
            if not usable(value, kind):
                counters["unusable_cells"] += 1
                continue
            counters["numeric_cells"] += kind == "number"
            keys, hosts, invalid = set(), set(), 0
            if role == "phone":
                for token in split_phone(value, kind):
                    key, pattern, extension = phone_token(token)
                    formats[pattern] += 1
                    counters["extensions"] += extension
                    if key is not None:
                        keys.add(key)
                        counters["valid_fragments"] += 1
                    else:
                        invalid += 1
            elif role == "email":
                for token in re.split(r"[,;/|\s]+", str(value).strip()):
                    if not token:
                        continue
                    key = email_token(token)
                    if key:
                        keys.add(key)
                        formats["idn_domain" if "xn--" in key.rsplit("@", 1)[1] else "ascii_domain"] += 1
                        counters["valid_fragments"] += 1
                    else:
                        invalid += 1
            else:
                for token in split_web(value):
                    host, base, pattern, www = site_token(token)
                    formats[pattern] += 1
                    counters["explicit_www"] += www
                    if host and base:
                        keys.add(base)
                        hosts.add(host)
                        counters["valid_fragments"] += 1
                        counters["shared_site_fragments"] += base in SHARED_SITE_DOMAINS
                    else:
                        invalid += 1
            if not keys and not invalid:
                invalid = 1
            counters["invalid_fragments"] += invalid
            counters["cells_with_invalid_fragment"] += invalid > 0
            counters["cells_with_valid"] += bool(keys)
            counters["cells_without_valid"] += not keys
            counters["cells_with_multiple_valid_values"] += len(keys) > 1
            if keys:
                row_keys[index].update(keys)
            if hosts:
                host_keys[index].update(hosts)
    return {
        **counters, "rows_with_valid": len(row_keys),
        "distinct_valid_values": len(set().union(*row_keys.values())),
        "fragment_formats": dict(sorted(formats.items())),
    }, row_keys, host_keys


REGION_LABELS = (
    "Москва", "Санкт-Петербург", "Московская область", "Ленинградская область",
    "Новосибирская область", "Свердловская область", "Краснодарский край", "Челябинская область",
    "Республика Татарстан", "Самарская область", "Пермский край", "Красноярский край",
    "Нижегородская область", "Иркутская область", "Тюменская область", "Ростовская область",
    "Хабаровский край", "Воронежская область", "Республика Башкортостан", "Волгоградская область",
    "Алтайский край", "Омская область", "Кемеровская область", "Приморский край", "Саратовская область",
    "Ставропольский край", "Ярославская область", "Удмуртская Республика", "Вологодская область",
    "Томская область", "Белгородская область", "Архангельская область", "Кировская область",
    "Калининградская область", "Калужская область", "Тульская область", "Тверская область",
    "Владимирская область", "Рязанская область", "Оренбургская область", "Пензенская область",
    "Брянская область", "Курская область", "Смоленская область", "Тамбовская область",
    "Орловская область", "Липецкая область", "Ивановская область", "Костромская область",
    "Ульяновская область", "Псковская область", "Мурманская область", "Новгородская область",
    "Курганская область", "Амурская область", "Магаданская область", "Сахалинская область",
    "Астраханская область", "Забайкальский край", "Камчатский край", "Республика Карелия",
    "Карачаево-Черкесская Республика", "Кабардино-Балкарская Республика", "Чеченская Республика",
    "Чувашская Республика", "Республика Бурятия", "Республика Дагестан", "Республика Ингушетия",
    "Республика Мордовия", "Республика Адыгея", "Республика Алтай", "Республика Коми",
    "Республика Тыва", "Республика Хакасия", "Республика Калмыкия", "Республика Марий Эл",
    "Республика Саха (Якутия)", "Республика Северная Осетия — Алания", "Республика Крым",
    "Севастополь", "Ямало-Ненецкий автономный округ", "Ханты-Мансийский автономный округ",
    "Ненецкий автономный округ", "Чукотский автономный округ", "Еврейская автономная область",
)
DISTRICTS = (
    "Центральный федеральный округ", "Северо-Западный федеральный округ", "Южный федеральный округ",
    "Северо-Кавказский федеральный округ", "Приволжский федеральный округ",
    "Уральский федеральный округ", "Сибирский федеральный округ", "Дальневосточный федеральный округ",
)
CITY_LABELS = (
    "Москва", "Санкт-Петербург", "Новосибирск", "Красноярск", "Челябинск", "Екатеринбург", "Иркутск",
    "Хабаровск", "Казань", "Пермь", "Краснодар", "Нижний Новгород", "Самара", "Уфа", "Тюмень",
    "Омск", "Ростов-на-Дону", "Воронеж", "Волгоград", "Владивосток", "Саратов", "Томск", "Ярославль",
    "Кемерово", "Тольятти", "Барнаул", "Ижевск", "Рязань", "Пенза", "Калининград", "Оренбург",
    "Тула", "Владимир", "Вологда", "Брянск", "Калуга", "Курск", "Липецк", "Тверь", "Тамбов",
    "Белгород", "Иваново", "Смоленск", "Орел", "Кострома", "Сочи", "Новороссийск", "Сургут",
    "Чебоксары", "Новокузнецк", "Ульяновск", "Ставрополь", "Мурманск", "Архангельск",
    "Астрахань", "Подольск", "Химки", "Королев", "Одинцово", "Зеленоград", "Балашиха",
    "Пушкино", "Мытищи", "Люберцы", "Реутов", "Красногорск", "Домодедово", "Жуковский",
    "Киров", "Йошкар-Ола", "Саранск", "Набережные Челны", "Нижнекамск", "Альметьевск",
    "Дзержинск", "Новочебоксарск", "Стерлитамак", "Салават", "Березники", "Волжский",
    "Ангарск", "Братск", "Димитровград", "Энгельс", "Балабаново",
)
STREET = re.compile(
    r"(?<!\w)(?:улица|ул\.|проспект|пр-т|переулок|пер\.|набережная|наб\.|"
    r"шоссе|бульвар|бул\.|проезд|площадь|пл\.|тупик|мкр\.|микрорайон)(?!\w)", re.I
)
HOUSE = re.compile(r"(?<!\w)(?:д\.|дом|вл\.|владение|корп\.|к\.|стр\.|строение)\s*\d", re.I)
LEGAL_FORM = re.compile(r"^(?:ооо|оао|зао|пао|ао|нао|ип|гуп|муп|фгуп|гбу|мбу|нко)\s+"
                        r"|\s+(?:ооо|оао|зао|пао|ао|нао|ип|гуп|муп|фгуп|гбу|мбу|нко)$")
BRANCH_MARKER = re.compile(r"\b(?:филиал(?:а|ы)?|представительство|обособленное подразделение)\b", re.I)

ACTIVITY_PATTERNS = {
    "Архитектура": r"архитект",
    "Проектирование": r"проектирован|проектн\w* (?:организац|работ|документац)",
    "Интерьеры и дизайн": r"дизайн|интерьер|декорат",
    "Ландшафт и благоустройство": r"ландшафт|благоустройств|озеленен",
    "Инженерия и коммуникации": r"инженер|коммуникаци|электромонтаж|вентиляци|отоплен|водоснабжен",
    "Строительство и ремонт": r"строительств|строительно|ремонт|реконструкц",
    "Изыскания и экспертиза": r"изыскан|экспертиз|геодези|обследован",
    "Градостроительство": r"градостроит|территориальн\w* планирован",
    "Поставки и торговля": r"поставк|торговл|продаж|оптов",
    "Производство": r"производств|изготовлен",
}
CONTACT_COVERAGE_KEYS = (
    "rows_with_phone", "rows_with_email", "rows_with_website", "rows_with_comparable_domain",
    "rows_with_phone_or_email", "rows_with_no_valid_phone_email_website",
    "rows_with_all_three_valid_channels",
)


def place_key(value):
    key = canonical(value).translate(DASHES)
    key = re.sub(r"^(?:г\.\s*|город\s+)", "", key)
    return key.strip(" ,.()")


def place_aliases():
    regions = {place_key(label): label for label in REGION_LABELS + DISTRICTS}
    for label in REGION_LABELS:
        if label.startswith("Республика "):
            name = label.removeprefix("Республика ")
            regions.update({place_key(alias): label for alias in (name, f"{name} республика", f"респ. {name}")})
        if label.endswith(" область"):
            regions[place_key(label.removesuffix(" область") + " обл.")] = label
    for alias, label in zip(("цфо", "сзфо", "юфо", "скфо", "пфо", "урфо", "сфо", "дфо"), DISTRICTS):
        regions[alias] = label
    regions.update({"спб": "Санкт-Петербург", "россия": "Россия", "рф": "Россия",
                    "центральный фо": DISTRICTS[0], "санкт петербург": "Санкт-Петербург",
                    "башкортостан республика (башкирия)": "Республика Башкортостан",
                    "башкортостан (башкирия) республика": "Республика Башкортостан",
                    "башкирия": "Республика Башкортостан",
                    "ханты-мансийский ао": "Ханты-Мансийский автономный округ",
                    "ямало-ненецкий ао": "Ямало-Ненецкий автономный округ",
                    "удмуртия": "Удмуртская Республика", "чувашия": "Чувашская Республика"})
    cities = {place_key(label): label for label in CITY_LABELS}
    cities.update({"спб": "Санкт-Петербург", "санкт петербург": "Санкт-Петербург",
                   "нижний-новгород": "Нижний Новгород"})
    return regions, cities


def values_by_row(frame, types, column):
    if column is None or column not in frame.columns:
        return {}
    return {index: value for index, value, kind in zip(frame.index, frame[column], types[column])
            if usable(value, kind)}


def geo_profile(values, aliases):
    keys = [place_key(value) for value in values.values()]
    result = ordered_counts(aliases[key] for key in keys if key in aliases)
    return {
        "usable_rows": len(keys), "distinct_cleaned_labels": len(set(keys)),
        "rows_by_safe_label": result, "other_rows": len(keys) - sum(result.values()),
        "address_markers_in_labels": sum(bool(STREET.search(key) or HOUSE.search(key)) for key in keys),
    }


def activity_profile(values):
    keys = [canonical(value) for value in values.values()]
    counts = Counter()
    unclassified = 0
    for key in keys:
        labels = [label for label, pattern in ACTIVITY_PATTERNS.items() if re.search(pattern, key)]
        counts.update(labels)
        unclassified += not labels
    specialty_labels = (
        "Дизайнер", "Архитектор", "Ландшафтный дизайнер", "Декоратор", "Дизайнер интерьера",
        "Дизайнер-архитектор", "Архитектор-дизайнер", "Дизайнер, архитектор", "Архитектор, дизайнер",
    )
    specialty = {canonical(label): label for label in specialty_labels}
    return {
        "usable_rows": len(keys), "distinct_cleaned_labels": len(set(keys)),
        "category_rows": {label: counts[label] for label in ACTIVITY_PATTERNS},
        "no_category_rows": unclassified,
        "exact_specialty_rows": ordered_counts(specialty[key] for key in keys if key in specialty),
        "multi_fragment_rows": sum(bool(re.search(r"[,;\n]|\s/\s", str(value))) for value in values.values()),
    }


def address_profile(values, source_has_field):
    return {
        "source_has_field": source_has_field,
        "usable_rows": len(values),
        "street_marker_rows": sum(bool(STREET.search(str(value))) for value in values.values()),
        "house_marker_rows": sum(bool(HOUSE.search(str(value))) for value in values.values()),
        "six_digit_token_rows": sum(bool(re.search(r"(?<!\d)\d{6}(?!\d)", str(value))) for value in values.values()),
        "trailing_number_rows": sum(bool(re.search(r"(?:\s|,)\d+[а-яa-z]?(?:[/\-]\d+[а-яa-z]?)?$",
                                                    str(value).strip(), re.I)) for value in values.values()),
        "no_digit_rows": sum(not re.search(r"\d", str(value)) for value in values.values()),
        "multiline_rows": sum(bool(re.search(r"[\n\r]", str(value))) for value in values.values()),
        "contact_like_rows": sum(bool(re.search(r"\S+@\S+|https?://", str(value), re.I)
                                      or phone_token(str(value))[0]) for value in values.values()),
    }


def normalized_name(value):
    key = re.sub(r'["«»„“”]', "", canonical(value)).translate(DASHES)
    return " ".join(key.split()).strip(" .")


def exact_signature(row, types, columns):
    return tuple((types.get(col), row.get(col)) if row.get(col) is not None else (None, None)
                 for col in columns)


def link_key(value, kind):
    if kind == "email":
        return email_token(value)
    if kind == "phone":
        return phone_token(value)[0]
    return site_token(value)[0]


def audit_hyperlinks(links, frame, layout):
    counts = Counter(dict.fromkeys((
        "links_in_data_cells", "outside_data_or_range", "internal_or_missing_target",
        "unparsed_target", "target_role_mismatch", "same_role_different_normalized_value",
        "same_role_target_only_parseable", "same_role_same_normalized_value",
    ), 0))
    per_column = defaultdict(Counter)
    row_links = defaultdict(list)
    for cell, target, location in links:
        address = re.fullmatch(r"([A-Z]+)(\d+)", cell)
        if not address or int(address[2]) not in frame.index or address[1] not in frame.columns:
            counts["outside_data_or_range"] += 1
            continue
        col, row = address[1], int(address[2])
        row_links[row].append((col, target or "", location or ""))
        counts["links_in_data_cells"] += 1
        per_column[col]["links"] += 1
        _, role = layout.get(col, (None, "unmapped"))
        expected = {"email": "email", "phone": "phone", "mobile": "phone",
                    "website": "web", "social_url": "web"}.get(role)
        if not target:
            outcome = "internal_or_missing_target"
        else:
            scheme = target.partition(":")[0].casefold()
            kind = {"mailto": "email", "tel": "phone"}.get(scheme, "web")
            normalized_target = unquote(target.split(":", 1)[1].split("?", 1)[0]) if kind != "web" else target
            target_key = link_key(normalized_target, kind)
            visible_key = link_key(str(frame.at[row, col] or "").strip(), expected) if expected else None
            per_column[col][f"{kind}_targets"] += 1
            if not target_key:
                outcome = "unparsed_target"
            elif kind != expected:
                outcome = "target_role_mismatch"
            elif not visible_key:
                outcome = "same_role_target_only_parseable"
            elif visible_key != target_key:
                outcome = "same_role_different_normalized_value"
            else:
                outcome = "same_role_same_normalized_value"
        counts[outcome] += 1
        per_column[col][outcome] += 1
    return {**counts, "by_column": {col: dict(counter) for col, counter in sorted(per_column.items())}}, row_links


def analyze_sheet(frame, types, source, links):
    project = source == "project"
    all_columns = list(frame.columns)
    layout = PROJECT_FIELDS if project else DESIGN_FIELDS
    roles = defaultdict(list)
    for col in all_columns:
        roles[layout.get(col, (None, "unmapped"))[1]].append(col)
    phone_columns = roles["phone"] + roles["mobile"]
    phone, phone_keys, _ = contact_profile(frame, types, phone_columns, "phone")
    email, email_keys, _ = contact_profile(frame, types, roles["email"], "email")
    website, website_keys, website_hosts = contact_profile(frame, types, roles["website"], "website")
    social, _, _ = contact_profile(frame, types, roles["social_url"], "website")
    per_column = {}
    for role, columns in (("phone", phone_columns), ("email", roles["email"]),
                          ("website", roles["website"]), ("website", roles["social_url"])):
        for col in columns:
            per_column[col] = contact_profile(frame, types, [col], role)[0]
    regions = values_by_row(frame, types, roles["region"][0])
    cities = values_by_row(frame, types, roles["city"][0])
    activity = values_by_row(frame, types, roles["activity"][0])
    address = values_by_row(frame, types, "H" if project else None)
    names = values_by_row(frame, types, "A" if project else "C")
    geo_regions, geo_cities = place_aliases()
    unknown = {}
    for col in roles["unknown_text"] + roles["unknown_number"]:
        values = values_by_row(frame, types, col)
        unknown[col] = {
            "usable_rows": len(values), "distinct_values": len(set(values.values())),
            "lengths": ordered_counts(len(str(value)) for value in values.values()),
            "apostrophe_followed_by_digits": sum(bool(re.fullmatch(r"'\d+", str(value))) for value in values.values()),
        }

    coverage = Counter(dict.fromkeys(CONTACT_COVERAGE_KEYS, 0))
    signals = []
    labeled_columns = [col for col in all_columns if layout.get(col, (None, None))[0] is not None]
    full_columns = all_columns if project else list(DESIGN_FIELDS)
    business_columns = labeled_columns if project else full_columns
    link_stats, row_links = audit_hyperlinks(links, frame, layout)
    for index, row, row_types in zip(frame.index, frame.to_dict("records"), types.to_dict("records")):
        record_id = (source, int(index))
        name = normalized_name(names[index]) if index in names else ""
        city = place_key(cities[index]) if index in cities else ""
        city = place_key(geo_cities[city]) if city in geo_cities else city
        if not re.fullmatch(r"[a-zа-яё][a-zа-яё .'-]*", city) or STREET.search(city):
            city = ""
        eligible_domains = website_keys[index] - SHARED_SITE_DOMAINS if index in website_keys else set()
        eligible_hosts = {
            host for host in website_hosts.get(index, set())
            if not any(host == base or host.endswith("." + base) for base in SHARED_SITE_DOMAINS)
        }
        coverage["rows_with_phone"] += index in phone_keys
        coverage["rows_with_email"] += index in email_keys
        coverage["rows_with_website"] += index in website_keys
        coverage["rows_with_comparable_domain"] += bool(eligible_domains)
        coverage["rows_with_phone_or_email"] += index in phone_keys or index in email_keys
        coverage["rows_with_no_valid_phone_email_website"] += (
            index not in phone_keys and index not in email_keys and index not in website_keys
        )
        coverage["rows_with_all_three_valid_channels"] += (
            index in phone_keys and index in email_keys and index in website_keys
        )
        raw_signature = exact_signature(row, row_types, full_columns)
        link_signature = tuple(sorted(row_links.get(index, ())))
        signals.append({
            "record_id": record_id, "source": source, "city": city,
            "branch_marker": bool(project and BRANCH_MARKER.search(name)),
            "raw_exact": {(project, raw_signature)},
            "raw_exact_with_hyperlinks": {(project, raw_signature, link_signature)},
            "operational_exact": {(project, exact_signature(row, row_types, business_columns))},
            "display_label": {name} if name else set(),
            "organization_name": {name} if name and project else set(),
            "organization_name_core": {key} if (key := LEGAL_FORM.sub("", name).strip()) and project else set(),
            "person_or_profile_label": {name} if name and not project else set(),
            "phone": phone_keys.get(index, set()), "email": email_keys.get(index, set()),
            "website_domain_all": website_keys.get(index, set()), "website_domain": eligible_domains,
            "website_host": eligible_hosts,
        })

    return {
        "contacts": {"phone": phone, "email": email, "website": website, "social": social,
                     "per_column": per_column, "coverage": dict(coverage)},
        "geo": {"region": geo_profile(regions, geo_regions), "city": geo_profile(cities, geo_cities)},
        "activity": activity_profile(activity), "address": address_profile(address, project),
        "unnamed_nonempty_fields": unknown, "hyperlink_audit": link_stats,
    }, signals


SIGNALS = (
    "raw_exact", "raw_exact_with_hyperlinks", "operational_exact", "display_label", "organization_name", "organization_name_core",
    "person_or_profile_label", "phone", "email", "website_domain_all", "website_domain", "website_host",
)
CONTACT_SIGNALS = ("phone", "email", "website_domain")
SOURCE_PAIRS = tuple(combinations(sorted(SOURCES), 2))


def pair_summary(pairs):
    return {
        "distinct_row_pairs": len(pairs),
        "distinct_left_rows": len({left for left, _ in pairs}),
        "distinct_right_rows": len({right for _, right in pairs}),
    }


def group_summary(groups):
    groups = list(groups)
    duplicates = [group for group in groups if len(group) > 1]
    return {
        "distinct_keys": len(groups),
        "rows_with_key": len(set().union(*groups)),
        "repeated_key_groups": len(duplicates),
        "distinct_rows_in_repeated_groups": len(set().union(*duplicates)),
        "excess_occurrences_by_key": sum(len(group) - 1 for group in duplicates),
        "pair_hits_by_key": sum(len(group) * (len(group) - 1) // 2 for group in duplicates),
        "max_group_rows": max(map(len, groups), default=0),
    }


def analyze_matches(frame):
    stats = {}
    pairs_by_signal = {}
    for signal in SIGNALS:
        expanded = frame[["record_id", signal]].explode(signal).dropna(subset=[signal])
        groups = expanded.groupby(signal, sort=False)["record_id"].agg(set).tolist()
        by_source = {source: [] for source in SOURCES}
        cross = {pair: set() for pair in SOURCE_PAIRS}
        cross_group_count = Counter()
        cross_key_hits = Counter()
        for group in groups:
            local = defaultdict(set)
            for record in group:
                local[record[0]].add(record)
            for source, records in local.items():
                by_source[source].append(records)
            for left, right in combinations(sorted(local), 2):
                hits = {(a, b) for a in local[left] for b in local[right]}
                pair = left, right
                cross[pair].update(hits)
                cross_group_count[pair] += 1
                cross_key_hits[pair] += len(hits)
        pairs_by_signal[signal] = cross
        stats[signal] = {
            "overall": group_summary(groups),
            "by_source": {source: group_summary(groups) for source, groups in by_source.items()},
            "cross_source": {
                "|".join(pair): {
                    "shared_keys": cross_group_count[pair], "pair_hits_by_key": cross_key_hits[pair],
                    **pair_summary(pairs),
                }
                for pair, pairs in cross.items()
            },
        }
    combined = {}
    for pair in SOURCE_PAIRS:
        phone, email, domain = (pairs_by_signal[signal][pair] for signal in CONTACT_SIGNALS)
        labels = pairs_by_signal["display_label"][pair]
        any_contact = phone | email | domain
        two_channels = (phone & email) | (phone & domain) | (email & domain)
        combined["|".join(pair)] = {
            "any_contact": pair_summary(any_contact),
            "at_least_two_contact_channels": pair_summary(two_channels),
            "phone_and_email": pair_summary(phone & email),
            "same_display_label_and_contact": pair_summary(labels & any_contact),
            "any_contact_or_same_display_label": pair_summary(any_contact | labels),
        }
    return stats, combined


def analyze_branches(frame):
    org = frame[frame["source"] == "project"]
    result = {"organization_rows_with_explicit_branch_marker": int(org["branch_marker"].sum())}
    for signal in ("organization_name", "organization_name_core"):
        matches = org.loc[org["city"] != "", ["record_id", "city", signal, *CONTACT_SIGNALS]]
        matches = matches.explode(signal).dropna(subset=[signal])
        different_city_groups = corroborated_groups = 0
        candidate_rows, corroborated_rows = set(), set()
        for _, group in matches.groupby(signal, sort=False):
            if group["city"].nunique() < 2:
                continue
            different_city_groups += 1
            candidate_rows.update(group["record_id"])
            supported = set()
            for channel in CONTACT_SIGNALS:
                contacts = group[["record_id", "city", channel]].explode(channel).dropna(subset=[channel])
                for _, similarities in contacts.groupby(channel, sort=False):
                    if similarities["city"].nunique() > 1:
                        supported.update(similarities["record_id"])
            if supported:
                corroborated_groups += 1
                corroborated_rows.update(supported)
        result[signal] = {
            "different_city_groups": different_city_groups, "distinct_rows": len(candidate_rows),
            "groups_with_shared_contact_across_cities": corroborated_groups,
            "rows_sharing_contact_across_cities": len(corroborated_rows),
        }
    return result


def read_book(path, source, fingerprint):
    xml_metadata = xml_sheet_metadata(path)
    book = openpyxl.load_workbook(path, read_only=True, keep_links=False, data_only=False)
    sheets, records = [], []
    try:
        for index, sheet in enumerate(book.worksheets):
            header_row = SOURCES[source][1] if index == 0 else None
            field_map = (PROJECT_FIELDS if source == "project" else DESIGN_FIELDS) if index == 0 else {}
            metadata, links = xml_metadata[sheet.title]
            frame, types, sheet_stats = read_sheet(sheet, header_row, field_map, metadata)
            if index == 0:
                profile, records = analyze_sheet(frame, types, source, links)
                sheet_stats.update(profile)
            sheets.append(sheet_stats)
        stat = path.stat()
        properties = book.properties
        result = {
            "source": source, "file": path.name, "size_bytes": stat.st_size, "sha256": fingerprint,
            "filesystem_mtime_utc": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
            "excel_created": properties.created.isoformat() if properties.created else None,
            "excel_modified": properties.modified.isoformat() if properties.modified else None,
            "excel_epoch": book.epoch.date().isoformat(),
            "has_creator_metadata": bool(properties.creator),
            "has_last_modified_by_metadata": bool(properties.lastModifiedBy),
            "worksheet_count": len(sheets), "data_rows": len(records), "sheets": sheets,
        }
        return result, records
    finally:
        book.close()


def input_files(raw_dir):
    available = [path for path in raw_dir.iterdir()
                 if path.is_file() and path.suffix.casefold() == ".xlsx" and not path.name.startswith("~$")]
    by_name = {unicodedata.normalize("NFC", path.name).casefold(): path for path in available}
    expected = {name.casefold() for name, _ in SOURCES.values()}
    if set(by_name) != expected or len(available) != len(expected):
        raise ValueError(f"Ожидались три согласованных книги, обнаружено файлов XLSX: {len(available)}.")
    return {source: by_name[name.casefold()] for source, (name, _) in SOURCES.items()}


def audit(raw_dir):
    paths = input_files(raw_dir)
    hashes = {source: digest(path) for source, path in paths.items()}
    books, records = [], []
    for source, path in paths.items():
        book, data = read_book(path, source, hashes[source])
        books.append(book)
        records.extend(data)
    sheets = [sheet for book in books for sheet in book["sheets"]]
    data_sheets = [sheet for sheet in sheets if sheet["header_row"] is not None]
    frame = pd.DataFrame.from_records(records, columns=[
        "record_id", "source", "city", "branch_marker", *SIGNALS,
    ])
    matches, combined_cross = analyze_matches(frame)
    branches = analyze_branches(frame)
    if paths != input_files(raw_dir) or any(digest(path) != hashes[source] for source, path in paths.items()):
        raise ValueError("Исходники изменились во время аудита. Агрегаты не записаны.")
    totals = {
        "files": len(books), "worksheets": len(sheets), "worksheets_with_data": sum(bool(s["data_rows"]) for s in sheets),
        "hidden_worksheets": sum(s["state"] != "visible" for s in sheets),
        "data_rows": len(records), "preview_expected_rows": EXPECTED_ROWS, "difference": len(records) - EXPECTED_ROWS,
        "declared_rows": sum(s["declared_rows"] for s in sheets),
        "blank_rows_within_bounds": sum(s["blank_rows_within_bounds"] for s in sheets),
        "header_rows": sum(s["header_row"] is not None for s in sheets),
        "nonempty_rows_before_header": sum(s["nonempty_rows_before_header"] for s in sheets),
        "repeated_header_rows": sum(s["repeated_header_rows"] for s in sheets),
        "fill": {
            key: sum(field[key] for s in data_sheets for field in s["fields"])
            for key in ("filled_cells", "blank_cells", "usable_cells", "placeholders", "formula_cells", "error_cells")
        },
        "contact_coverage": {
            key: sum(s["contacts"]["coverage"][key] for s in data_sheets) for key in CONTACT_COVERAGE_KEYS
        },
    }
    return {
        "statistics_version": 1,
        "runtime": {"python": sys.version.split()[0], "pandas": pd.__version__, "openpyxl": openpyxl.__version__},
        "totals": totals, "sources_unchanged_sha256": True, "files": books,
        "matches": matches, "cross_source_combined": combined_cross, "branch_indicators": branches,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw-dir", type=Path, default=ROOT / "data" / "raw")
    parser.add_argument("--output", type=Path, default=ROOT / "research" / "DATA_STATISTICS.json")
    args = parser.parse_args()
    raw_dir, output = args.raw_dir.resolve(), args.output.resolve()
    if output.is_relative_to(raw_dir) or output.is_relative_to(ROOT / "data" / "raw") or output.suffix != ".json":
        parser.error("JSON следует записывать за пределами каталога исходников.")
    try:
        report = audit(raw_dir)
        output.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(mode="w", dir=output.parent, suffix=".tmp",
                                encoding="utf-8", newline="\n", delete=False) as stream:
            temporary = Path(stream.name)
            try:
                json.dump(report, stream, ensure_ascii=False, indent=2, allow_nan=False)
                stream.write("\n")
                stream.close()
                temporary.replace(output)
            finally:
                if not stream.closed:
                    stream.close()
                temporary.unlink(missing_ok=True)
    except (OSError, ValueError) as error:
        message = str(error) if type(error) is ValueError and str(error).endswith(".") else type(error).__name__
        parser.exit(1, f"Ошибка аудита: {message}\n")
    print(f"Аудит завершён. Книг: {report['totals']['files']}, строк данных: {report['totals']['data_rows']}.")


if __name__ == "__main__":
    main()
