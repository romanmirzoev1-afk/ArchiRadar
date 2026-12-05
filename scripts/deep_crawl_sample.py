"""Подбирает местных кандидатов без запросов к сайтам или внешним сервисам."""

import argparse
import csv
import re
from collections import Counter
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

from openpyxl import load_workbook

from ai_web_parser.access import canonical_url
from scripts.deep_crawl_research import load

SHARED = {"vk.com", "t.me", "taplink.cc", "taplink.ru", "instagram.com", "facebook.com",
          "dzen.ru", "profi.ru", "behance.net", "houzz.ru", "tilda.ws", "yandex.ru", "gmail.com",
          "mail.ru", "pinterest.com", "yell.ru", "2gis.ru", "avito.ru", "youtube.com", "ok.ru"}
BRAND = re.compile(r"студи|бюро|мастерск|агентств|studio|architects\b|design bureau", re.I)


def host_key(host):
    return host.casefold().removeprefix("www.")


def identity(name, city):
    name = re.sub(r"\b(?:ооо|ип|оао|ао)\b", "", name.casefold())
    return ("".join(re.findall(r"\w+", name)), city.casefold().strip())


def category(name, activity):
    content = f"{name}, {activity}".casefold()
    architecture = re.search(r"архитектур|проектн|проектирован|architect", content)
    interior = re.search(r"интерьер|дизайн|design", content)
    return "Смешанная" if architecture and interior else (
        "Архитектура" if architecture else "Дизайн" if interior else "Не указана"
    )


def source_rows(raw):
    for path in sorted(raw.glob("*.xlsx")):
        primary = "проектные" in path.name.casefold()
        book = load_workbook(path, read_only=True, data_only=True)
        try:
            for sheet in book.worksheets:
                for number, row in enumerate(sheet.iter_rows(max_col=9, values_only=True), 1):
                    if number < (6 if primary else 2):
                        continue
                    name, website, region, city, activity = (
                        (row[0], row[3], row[5], row[6], row[8]) if primary
                        else (row[2], row[6], "", row[1], row[3])
                    )
                    if not name or not website or (not primary and not BRAND.search(str(name))):
                        continue
                    site = str(website).strip()
                    if any(ch in site for ch in ("@", "\n", " ", ";", ",")):
                        continue
                    try:
                        canonical = canonical_url(site if "://" in site else "https://" + site)
                    except ValueError:
                        continue
                    host = host_key(urlsplit(canonical).hostname)
                    specialty = category(name, activity or "")
                    if any(host == shared or host.endswith("." + shared) for shared in SHARED):
                        continue
                    if not city or specialty == "Не указана" or "." not in host:
                        continue
                    yield dict(company=str(name).strip(), url=canonical, host=host, city=str(city).strip(),
                               region=str(region or "").strip(), category=specialty, book=path.name,
                               sheet=sheet.title, row=number)
        finally:
            book.close()


def generate(raw, checks, output):
    policies = {host_key(urlsplit(row["url"]).hostname): row for row in load(checks)}
    grouped = {}
    for row in source_rows(raw):
        grouped.setdefault(row["host"], []).append(row)
    candidates, verified = [], []
    for host, rows in grouped.items():
        known = policies.get(host)
        if known:
            row = next((r for r in rows if known["source"].endswith(f"строка {r['row']}")
                        and known["source"].startswith(r["book"])), None)
            if row:
                verified.append(dict(row, url=known["url"], verification="Подтверждён",
                                     evidence=known["official_site_evidence"], verified_at=known["checked_at"]))
        elif len({identity(r["company"], r["city"]) for r in rows}) == 1:
            candidates.append(dict(rows[0], verification="Требуется проверка сайта",
                                   evidence="Соответствие организации и домена по исходной строке", verified_at=""))
    selected = verified[:]
    regions = Counter(row["region"] or row["city"] for row in selected)
    categories = Counter(row["category"] for row in selected)
    books = Counter(row["book"] for row in selected)
    seen = {identity(row["company"], row["city"]) for row in selected}
    while len(selected) < 100 and candidates:
        row = min(candidates, key=lambda x: (
            categories[x["category"]], regions[x["region"] or x["city"]], books[x["book"]], x["host"]
        ))
        candidates.remove(row)
        key = identity(row["company"], row["city"])
        if key in seen:
            continue
        selected.append(row)
        seen.add(key)
        regions[row["region"] or row["city"]] += 1
        categories[row["category"]] += 1
        books[row["book"]] += 1
    fields = ("company", "url", "host", "city", "region", "category", "book", "sheet", "row",
              "verification", "evidence", "verified_at", "selected_at")
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=fields)
        writer.writeheader()
        writer.writerows(dict(row, selected_at=date.today().isoformat()) for row in selected)
    print(len(selected), len(verified), len({r["city"] for r in selected}), dict(categories), dict(books))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for argument in ("raw", "checks", "output"):
        parser.add_argument(argument, type=Path)
    args = parser.parse_args()
    generate(args.raw, args.checks, args.output)
