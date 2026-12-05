"""Автономное сравнение сохранённых индексов и совпадающих адресов."""

import argparse
import re
from pathlib import Path
from statistics import median
from urllib.parse import urlsplit

from ai_web_parser.access import canonical_url
from ai_web_parser.core import write_json
from scripts.deep_crawl_metrics import EMAIL, PHONE, normalize, report_site, visible_lines
from scripts.deep_crawl_research import load


def key(url):
    p = urlsplit(canonical_url(url))
    return p.hostname, p.path.rstrip("/"), p.query


def words(text):
    return set(normalize(" ".join(visible_lines(text))).split())


def count_contacts(texts):
    contacts = {m.casefold() for text in texts for m in EMAIL.findall(text)}
    for text in texts:
        for value in PHONE.findall(text):
            number = re.sub(r"\D", "", value)
            if len(number) == 11:
                contacts.add("7" + number[1:])
    return len(contacts)


def compare(html_root, browser_root, output):
    rows = []
    for target in sorted((html_root / "A").glob("*/result.json")):
        host = target.parent.name
        chrome_directory = browser_root / host
        chrome = load(chrome_directory / "result.json")
        html = load(target)
        b_target = html_root / "B" / host / "result.json"
        broad = load(b_target)
        h_stats, _ = report_site(html, target.parent)
        b_stats, _ = report_site(broad, b_target.parent)
        a_pages = {key(p["url"]): (p, target.parent / p["clean"]) for p in html["pages"]}
        c_pages = {key(p["final_url"]): (p, chrome_directory / p["markdown_clean"]) for p in chrome["pages"]
                   if not p.get("stale")}
        comparisons = []
        for address in sorted(a_pages.keys() & c_pages.keys()):
            a, a_path = a_pages[address]
            c, c_path = c_pages[address]
            wa = words(a_path.read_text(encoding="utf-8-sig"))
            wc = words(c_path.read_text(encoding="utf-8-sig"))
            score = len(wa & wc) / len(wa | wc) if wa or wc else 0
            comparisons.append(dict(url=c["final_url"], html_words=len(wa), chromium_words=len(wc),
                                    similarity=round(score, 4), only_chromium=len(wc - wa)))
        c_projects = {key(p["url"]) for p in chrome["projects"] if p.get("visited")}
        rows.append(dict(
            host=host, html_A_pages=len(a_pages), html_B_pages=b_stats["pages"], chromium_pages=len(c_pages),
            paired_pages=len(comparisons), html_A_projects=h_stats["projects"], html_B_projects=b_stats["projects"],
            chromium_projects=len(c_projects), html_A_contacts=h_stats["contacts"], html_B_contacts=b_stats["contacts"],
            chromium_contacts=count_contacts(p.read_text(encoding="utf-8-sig") for _, p in c_pages.values()),
            html_A_sections=h_stats["sections"], html_B_sections=b_stats["sections"],
            chromium_sections=", ".join(sorted(chrome["sections"])),
            html_A_clean_chars=h_stats["clean_chars"], html_B_clean_chars=b_stats["clean_chars"],
            chromium_clean_chars=chrome["clean_characters"], html_A_seconds=round(html["seconds"], 2),
            html_B_seconds=round(broad["seconds"], 2), chromium_seconds=chrome["seconds"],
            median_shared_text=round(median(p["similarity"] for p in comparisons), 4) if comparisons else None,
            comparisons=comparisons,
        ))
    write_json(output, rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("html", "chromium", "output"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    compare(args.html, args.chromium, args.output)
