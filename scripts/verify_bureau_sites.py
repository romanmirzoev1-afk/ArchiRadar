"""Проверка бренда на главной странице без обхода и сохранения страниц."""

import argparse
import csv
import json
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from bs4 import BeautifulSoup

from ai_web_parser.access import USER_AGENT
from ai_web_parser.core import now, write_json
from scripts.deep_crawl_research import Network, load

GENERIC = re.compile(
    r"\b(?:ип|ооо|ао|архитектур\w*|дизайн\w*|проектн\w*|проектирован\w*|студи\w*|"
    r"мастерск\w*|компани\w*|бюро|интерьер\w*|проект|объединени\w*|"
    r"architects?|architecture|studio|design|interiors?|bureau|group|"
    r"ремонт\w*|строитель\w*)\b", re.I
)


def words(text):
    return re.findall(r"[^\W_]+", text.casefold().replace("ё", "е"))


def brand(row, soup):
    name = " ".join(words(GENERIC.sub(" ", row["company"])))
    if len(name) < 3 or name.isdigit():
        return "", ""
    signals = []
    for selector in ('title', 'meta[property="og:title"]', 'meta[property="og:site_name"]',
                     'h1', 'header img[alt]', 'footer'):
        for element in soup.select(selector)[:6]:
            value = element.get("content") or element.get("alt") or element.get_text(" ", strip=True)
            signals.append((selector, value[:450]))
    pattern = r"(?<!\w)" + re.escape(name) + r"(?!\w)"
    for selector, value in signals:
        normalized = " ".join(words(value))
        simplified = " ".join(words(GENERIC.sub(" ", value)))
        if re.search(pattern, normalized) or re.search(pattern, simplified):
            return name, f"Название «{name}» в {selector}"
    # Фирменное написание может отличаться пробелом или пунктуацией.
    compact_name = name.replace(" ", "")
    if len(compact_name) >= 5:
        for selector, value in signals:
            signal = " ".join(words(GENERIC.sub(" ", value)))
            if signal.replace(" ", "") == compact_name:
                return name, f"Совпадает фирменное название в {selector}"
    preview = next((" ".join(words(value))[:120] for selector, value in signals if selector == "title"), "")
    return "", preview


def verify(row, folder):
    if row["verification"] == "Подтверждён":
        return row
    path = folder / "verification" / (row["host"] + ".json")
    record = path.with_suffix(".complete.json")
    if record.is_file():
        return load(record)
    if path.is_file():
        return dict(row, verification="Прервано", evidence="Есть незавершённый журнал проверки")
    parsed = urlsplit(row["url"])
    hosts = [row["host"], "www." + row["host"]]
    root = f"{parsed.scheme}://{parsed.hostname}/"
    policy = dict(min_navigation_interval_seconds=3, max_navigations_per_mode=2, site_seconds=45)
    state = {"requests": []}
    result = dict(row, verification="Не подтверждён", verified_at=now())
    try:
        with httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=15, trust_env=False) as client:
            network = Network(path, state, "A", hosts, policy, client)
            final, status, html = network.page(root)
            result.update(checked_url=final, hosts=hosts, http_status=status)
            if status == 200 and html:
                soup = BeautifulSoup(html, "html.parser")
                if soup.select_one("#challenge-form,[data-sitekey],title") and (
                    soup.select_one("#challenge-form") or re.search(
                        r"captcha|just a moment|access denied|проверка браузера",
                        soup.title.get_text() if soup.title else "", re.I
                    )
                ):
                    result.update(verification="Доступ ограничен", evidence="Экран проверки доступа")
                else:
                    name, evidence = brand(row, soup)
                    result.update(verification="Подтверждён" if name else "На ручную сверку",
                                  evidence=evidence or "На главной не найдено совпадение бренда")
            else:
                result.update(evidence=f"Главная страница HTTP {status}")
            result.update(min_navigation_interval_seconds=network.delay,
                          last_request_epoch=state.get("last_request_epoch"))
    except Exception as exc:
        result.update(evidence=str(exc) if type(exc).__module__ == Network.__module__ else type(exc).__name__)
    write_json(record, result)
    return result


def select(rows, maximum=20):
    confirmed = [row for row in rows if row["verification"] == "Подтверждён"
                 and row.get("checked_url") and row.get("pilot_eligible", True)]
    category, city, chosen = Counter(), Counter(), []
    while confirmed and len(chosen) < maximum:
        row = min(confirmed, key=lambda x: (category[x["category"]], city[x["city"]],
                                            x.get("min_navigation_interval_seconds", 3), x["host"]))
        confirmed.remove(row)
        if row.get("min_navigation_interval_seconds", 3) > 60:
            continue
        chosen.append(row)
        category[row["category"]] += 1
        city[row["city"]] += 1
    return chosen


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("registry", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--review", type=Path)
    args = parser.parse_args()
    with args.registry.open(encoding="utf-8-sig") as file:
        rows = list(csv.DictReader(file))
    if len(rows) != 100 or len({r["host"] for r in rows}) != 100:
        parser.error("Нужен исходный реестр из 100 уникальных доменов")
    with ThreadPoolExecutor(max_workers=8) as pool:
        verified = list(pool.map(lambda row: verify(row, args.output), rows))
    if args.review:
        review = load(args.review)
        if not set(review) <= {row["host"] for row in verified if row.get("checked_url")}:
            parser.error("Решение ручной сверки относится к записи без проверенной главной страницы")
        for row in verified:
            if row["host"] in review:
                decision = review[row["host"]]
                row.update(verification=decision["verification"], evidence=decision["evidence"],
                           pilot_eligible=decision.get("pilot_eligible", True),
                           verified_at=decision.get("verified_at", row["verified_at"]),
                           last_request_epoch=decision.get("last_request_epoch", row.get("last_request_epoch")))
    write_json(args.output / "registry_verified.json", verified)
    pilot = select(verified)
    with (args.output / "pilot_input.csv").open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(["Название компании", "Адрес сайта", "Город", "Источник записи"])
        writer.writerows((r["company"], r["checked_url"], r["city"], f"{r['book']} / {r['sheet']} / {r['row']}")
                         for r in pilot)
    write_json(args.output / "pilot_checks.json", [
        {**r, "url": r["checked_url"]} for r in pilot
    ])
    print(json.dumps({"registry": Counter(r["verification"] for r in verified), "pilot": len(pilot)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
