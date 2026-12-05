"""Подсчёт прироста по сохранённым данным обоих сборщиков."""

import argparse
import re
from pathlib import Path
from urllib.parse import urlsplit

from ai_web_parser.core import write_json
from scripts.deep_crawl_metrics import normalize
from scripts.deep_crawl_research import load
from scripts.run_hybrid_study import DETAIL_PATH, LINK, SITES, inline_projects, metrics


def details(result, directory):
    values, facts = metrics(result, directory)
    cards = {normalize(row[1]): row for row in facts if row[0] == "project"}
    descriptions = {normalize(row[1]) for row in facts if row[0] == "description"}
    links = set()
    for page in result["pages"]:
        text = (directory / page["clean"]).read_text(encoding="utf-8")
        known_card = next((row for row in cards.values() if row[2] == page["url"]), None)
        if known_card:
            title = known_card[1]
            eligible = text.split("Краткое описание проекта", 1)[0].replace("**", "")
            year = re.search(r"^\s*Год реализации:\s*((?:19|20)\d{2})\s*(?:г\.|год)?", eligible, re.I | re.M)
            area = re.search(r"^\s*(?:Общая )?площадь(?: объекта)?:\s*([\d ,.]+\s*(?:кв\.?\s*м\.?|м²|м2))",
                             eligible, re.I | re.M)
            role = re.search(r"Работы дизайн-студии:\s*\n((?:\s*[-–•][^\n]*\n)+)", eligible, re.I)
            for field, proof in (("year", year[0].strip() if year else ""),
                                 ("area", area[0].strip() if area else ""),
                                 ("procurement", "Работы дизайн-студии — комплектация" if role and
                                  re.search(r"^\s*[-–•]\s*комплектац", role[1], re.I | re.M) else "")):
                if proof and not any(row[0] == field and row[1] == title for row in facts):
                    facts.append((field, title, page["url"], page["depth"], proof))
        for title, description in inline_projects(text):
            name = normalize(title)
            if name not in cards:
                cards[name] = ("project", title, page["url"], page["depth"], title)
                facts.extend([cards[name], ("description", title, page["url"], page["depth"], description)])
                descriptions.add(name)
        links.update(url for url in LINK.findall(text)
                     if urlsplit(url).hostname == result["host"] and DETAIL_PATH.fullmatch(urlsplit(url).path))
    values.update(projects=len(cards), descriptions=len(descriptions),
                  built=len({normalize(row[1]) for row in facts if row[0] in {"built", "year"}}),
                  procurement=len({normalize(row[1]) for row in facts if row[0] == "procurement"}),
                  area=sum(row[0] == "area" for row in facts))
    return values, cards, facts, links


def summarize(output):
    rows, evidence, pairs = [], [], []
    for host in SITES:
        directory = output / host
        if not (directory / "comparison.json").exists():
            rows.append(dict(host=host, status="нет результата"))
            continue
        index = load(directory / "comparison.json")
        state = load(directory / "network.json")
        results = [load(directory / stage / "result.json") for stage in ("html", "chromium")]
        html, browser = results
        h_values, h_cards, h_facts, h_links = details(html, directory / "html")
        c_values, c_cards, c_facts, c_links = details(browser, directory / "chromium")
        urls = {row[2]: title for title, row in h_cards.items()
                if sum(item[2] == row[2] for item in h_cards.values()) == 1}
        aliases = {title: urls.get(row[2], title) for title, row in c_cards.items()}
        html_facts = {(field, normalize(title), normalize(snippet)) for field, title, _, _, snippet in h_facts}
        added = []
        added_projects = set()
        for field, title, url, depth, snippet in c_facts:
            key = normalize(title)
            identity = aliases.get(key, key)
            if field == "project" and identity in h_cards:
                continue
            if field == "project":
                added_projects.add(identity)
            if field in {"contact", "pricing", "procurement_service"} and any(
                old[0] == field for old in h_facts
            ):
                continue
            same_fact = any(kind == field and name == identity and (
                normalize(snippet) in content or content in normalize(snippet)
            ) for kind, name, content in html_facts)
            # Новое основание той же категории проверяют вручную по двум фрагментам.
            if same_fact:
                continue
            added.append((field, title, url, depth, snippet))
        evidence.extend((host, "HTML", *fact) for fact in h_facts)
        evidence.extend((host, "Chromium — проверка прироста", *fact) for fact in added)
        html_pages = {page["url"]: page for page in html["pages"]}
        for page in browser["pages"]:
            url = page["url"]
            original = html_pages[url]
            pairs.append(dict(
                host=host, url=url, depth=page["depth"], html_chars=original["clean_chars"],
                chromium_chars=page["clean_chars"],
                equal=page["fingerprint"] == original["fingerprint"],
            ))
        events = state["requests"]
        counts = {stage: sum(e["kind"] == "navigation" and e.get("loader") == stage for e in events)
                  for stage in ("html", "chromium")}
        aux = {stage: sum(e["kind"] != "navigation" and e.get("loader") == stage for e in events)
               for stage in ("html", "chromium")}
        h_resources, c_resources = html.get("resources", {}), browser.get("resources", {})
        additional = html.get("continued_resources", {})
        rows.append(dict(
            host=host, status=index.get("blocked") or ("отложено" if html.get("deferred") else "сохранено"),
            trigger=index["trigger"], targets=len(index["targets"]), paired=len(browser["pages"]),
            html_pages=len(html["pages"]), html_projects=h_values["projects"], new_projects=len(added_projects),
            html_descriptions=h_values["descriptions"], new_descriptions=sum(f[0] == "description" for f in added),
            html_materials=h_values["materials"], new_materials=sum(f[0] == "materials" for f in added),
            html_contacts=h_values["contacts"], html_realized=h_values["built"],
            html_procurement=h_values["procurement"], html_chars=h_values["clean_chars"],
            html_area=h_values["area"], new_other_facts=sum(f[0] not in {"project", "description", "materials"} for f in added),
            chromium_chars=c_values["clean_chars"], new_candidate_links=len(c_links - h_links),
            html_nav=counts["html"], chromium_nav=counts["chromium"], html_aux=aux["html"], chromium_aux=aux["chromium"],
            html_time=round(html["seconds"], 2), chromium_time=round(browser.get("seconds", 0), 2),
            html_wait=round(html["wait_seconds"], 2), chromium_wait=round(browser["wait_seconds"], 2),
            html_cpu=round(h_resources.get("cpu_seconds", 0) + additional.get("cpu_seconds", 0), 2),
            chromium_cpu=c_resources.get("cpu_seconds"),
            html_ram=max(h_resources.get("peak_working_set_mib", 0), additional.get("peak_working_set_mib", 0)),
            chromium_ram=c_resources.get("peak_working_set_mib"), denied=len(browser.get("reports", [])),
            requests_ok=sum(counts.values()) <= 20 and counts["chromium"] <= 3 and sum(aux.values()) <= 100,
        ))
    write_json(output / "study_summary.json", {"sites": rows, "evidence": evidence, "pairs": pairs,
                                               "archive": load(output / "archive_audit.json")})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    summarize(parser.parse_args().output)
