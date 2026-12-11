"""Запуск по одному адресу, CSV или построение отчёта из индексов."""

import argparse
import asyncio
import csv
import json
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from .access import canonical_url
from .browser import Browser
from .core import DEFAULT_OUTPUT, Site, crawl, write_json

INPUT = ("Название компании", "Адрес сайта", "Город", "Источник записи")


def read_sites(path):
    with path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames != list(INPUT):
            raise ValueError(f"Колонки CSV: {', '.join(INPUT)}")
        sites = [Site(row[INPUT[1]], row[INPUT[0]], row[INPUT[2]], row[INPUT[3]]) for row in reader]
    hosts = [urlsplit(canonical_url(site.url)).hostname for site in sites]
    if not sites or len(hosts) != len(set(hosts)):
        raise ValueError("CSV должен содержать уникальные хосты и хотя бы один сайт")
    return sites


async def run(sites, output, checks, tag, delay):
    from .report import Resources

    with Resources() as resources:
        async with Browser(output) as browser:
            for site in sites:
                start = canonical_url(site.url)
                allowed = checks.get(start, {})
                result = await crawl(
                    site, output, browser, hosts=allowed.get("hosts"), delay=delay
                )
                print(f'{result["url"]} | {result["status"]} | '
                      f'{result["page_count"]} стр. | {result["seconds"]} с', flush=True)
    path = output / "resources.json"
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    data[tag] = {**resources.result, "sites": len(sites)}
    write_json(path, data)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv == ["--menu"] or (not argv and sys.stdin is not None and sys.stdin.isatty()):
        from .menu import select_args

        try:
            argv = select_args()
        except (EOFError, KeyboardInterrupt):
            print("\nЗапуск отменён.")
            return
        if argv is None:
            return
    if argv[:1] == ["contracts"]:
        from .contracts import main as contracts_main

        raise SystemExit(contracts_main(argv[1:]))
    if argv[:1] == ["pzk"]:
        from .pzk import main as pzk_main

        raise SystemExit(pzk_main(argv[1:]))
    if argv[:1] == ["tenders"]:
        from .rad import main as tender_main

        raise SystemExit(tender_main(argv[1:]))
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="Для меню запустите в терминале без аргументов или укажите --menu.",
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--url")
    source.add_argument("--csv", type=Path)
    source.add_argument("--report", metavar="CSV", type=Path)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--logs", type=Path, default=Path("logs/ai_web_parser_v02"))
    parser.add_argument("--checks", type=Path)
    parser.add_argument("--only", metavar="ДОМЕН")
    parser.add_argument("--skip", metavar="ДОМЕН")
    parser.add_argument("--tag", default="последний запуск")
    parser.add_argument("--delay", type=float, default=3)
    args = parser.parse_args(argv)
    try:
        sites = read_sites(args.report or args.csv) if args.report or args.csv else [Site(args.url)]
        if args.report:
            from .report import export_xlsx

            results = []
            for site in sites:
                host = urlsplit(canonical_url(site.url)).hostname
                index = args.output / "sites" / host / "result.json"
                results.append(json.loads(index.read_text(encoding="utf-8")))
            export_xlsx(results, args.output / "report.xlsx")
            return
        checks = {}
        if args.checks:
            checks = {
                canonical_url(item["url"]): item
                for item in json.loads(args.checks.read_text(encoding="utf-8"))
            }
        sites = [site for site in sites
                 if not args.only or urlsplit(canonical_url(site.url)).hostname == args.only]
        sites = [site for site in sites
                 if not args.skip or urlsplit(canonical_url(site.url)).hostname != args.skip]
        if not sites:
            raise ValueError("Нет адресов для запуска")
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    args.output.mkdir(parents=True, exist_ok=True)
    args.logs.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("CRAWL4_AI_BASE_DIRECTORY", str(args.output.resolve()))
    os.environ.setdefault("CRAWL4AI_NO_CLOUD_NOTICE", "1")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    logging.basicConfig(
        filename=args.logs / f"{stamp}.log", encoding="utf-8", level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    try:
        asyncio.run(run(sites, args.output, checks, args.tag, args.delay))
    except Exception:
        logging.exception("Ошибка запуска")
        raise


if __name__ == "__main__":
    main()
