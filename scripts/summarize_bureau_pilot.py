"""Локальная сводка новых сайтов с фактами, проверкой сети и статусом реестра."""

import argparse
from collections import Counter
from pathlib import Path
from statistics import median
from urllib.parse import urlsplit

from ai_web_parser.core import write_json
from scripts.deep_crawl_metrics import report_site
from scripts.deep_crawl_research import load


def summarize(root, baseline):
    sites, evidence, registry = [], [], load(root / "registry_verified.json")
    for source in load(root / "pilot_checks.json"):
        host = urlsplit(source["url"]).hostname
        directory = root / "crawl" / "B" / host
        path = directory / "result.json"
        ledger_path = root / "crawl" / "state" / (host + ".json")
        ledger = load(ledger_path) if ledger_path.is_file() else {}
        events = ledger.get("requests", [])
        row = dict(host=host, company=source["company"], category=source["category"], city=source["city"],
                   techniques="HTML", status="нет результата", url=source["url"])
        if path.is_file():
            result = load(path)
            metrics, facts = report_site(result, directory, events)
            row.update(metrics)
            row["interrupted_wait"] = round(result.get("interrupted_wait_seconds", 0), 2)
            row["status"] = result.get("deferred") or row["status"]
            row["outcomes"] = ", ".join(sorted({a["status"] for a in result["attempts"] if a["status"] != "saved"}))
            row["budget_ok"] = (row["nav"] == sum(e["kind"] == "navigation" for e in events) <= 20
                                and row["aux"] == sum(e["kind"] == "robots" for e in events) <= 100
                                and len(events) <= 120 and row["depth"] <= 2)
            row["useful"] = bool(row["projects"] or row["sections"] or row["contacts"])
            evidence.extend((host, *fact) for fact in facts)
        else:
            row["outcomes"] = load(root / "crawl" / "errors" / (host + ".json"))["error"] if (
                root / "crawl" / "errors" / (host + ".json")
            ).exists() else ""
        sites.append(row)
    sample_hosts = {urlsplit(row["url"]).hostname.removeprefix("www.") for row in sites}
    for entry in registry:
        entry["selected"] = entry["host"] in sample_hosts
    valid = [row for row in sites if "pages" in row]
    metrics = {k: round(sum(r.get(k, 0) or 0 for r in valid), 3) for k in (
        "pages", "nav", "aux", "projects", "descriptions", "materials", "built", "procurement",
        "contacts", "location", "seconds", "fetch_seconds", "conversion_seconds", "wait_seconds", "clean_chars",
        "clean_bytes", "cpu", "error_count"
    )}
    historical_dir = baseline / "B" / "solo-ds.ru"
    _, solo_facts = report_site(load(historical_dir / "result.json"), historical_dir)
    solo = {title: [fragment for field, name, url, _, fragment in solo_facts
                    if field == "materials" and urlsplit(url).path.endswith(slug)]
            for title, slug in (("Оливковое настроение", "/p29"), ("Игра цвета", "/p31"))}
    return dict(sites=sites, evidence=evidence, registry=registry, solo=solo,
                comparison=load(root / "renderer_comparison.json"),
                summary=dict(**metrics, sites=len(sites), useful=sum(r["useful"] for r in valid),
                             budget_verified=sum(r["budget_ok"] for r in valid),
                             statuses=Counter(r["status"] for r in sites),
                             identity=Counter(r["verification"] for r in registry),
                             max_ram=max((r["rss"] or 0 for r in valid), default=0),
                             median_seconds=round(median(r["seconds"] for r in valid), 2) if valid else 0))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("pilot", "baseline", "output"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    write_json(args.output, summarize(args.pilot, args.baseline))
