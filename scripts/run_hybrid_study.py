"""Локальное сравнение прямого HTML и условного Chromium на согласованных сайтах."""

import argparse
import os
import re
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit

import httpx
from bs4 import BeautifulSoup
from filelock import FileLock

from ai_web_parser.access import USER_AGENT
from ai_web_parser.content import clean_markdown, document_base
from ai_web_parser.core import analyse, atomic_write, digest, now, write_json
from ai_web_parser.report import Resources
from scripts.conditional_chromium import render
from scripts.deep_crawl_metrics import GENERIC, normalize, report_site
from scripts.deep_crawl_research import Network, crawl, load

SITES = {
    "21prospekt.ru": (),
    "74mechti.ru": ("/",),
    "5el-design.ru": ("/project-jk-na-kineshemke",),
    "abdc.spb.ru": ("/projects/",),
    "www.da-ds.ru": ("/portfolio", "/gtkvladimir_lobby_halls"),
}
PORTFOLIO = re.compile(r"(?:избранных|наши|реализованные)\s+проект|портфолио|^#+\s+проекты\b", re.I | re.M)
DETAIL_PATH = re.compile(r"^/(?:project-[^/]+|(?:portfolio|projects|proekty)/[^/]+)/?$", re.I)
DETAIL_HEADING = re.compile(r"^#+\s+(.{7,160})$", re.M)
GENERIC_DETAIL = re.compile(r"^(?:проекты|портфолио|каталог|наши работы|жилые интерьеры|все проекты)\s*$", re.I)
LINK = re.compile(r"\]\((https?://[^)\s]+)\)")


def describe(page, markdown):
    p = urlsplit(page["url"])
    if page["depth"] and re.search(r"\*\*(?:год реализации|общая площадь|краткое описание проекта)\s*:", markdown, re.I):
        explicit = re.search(r"^\*\*([^*\n]{7,110})\*\*.*(?:фото реализации|реализован)", markdown, re.I | re.M)
        if explicit:
            return dict(page, project_candidate=True, title=explicit[1].strip(" ,"))
    headings = [h.strip() for h in DETAIL_HEADING.findall(markdown)]
    shell = bool(GENERIC_DETAIL.fullmatch(page.get("title", ""))) or p.path.rstrip("/") in {"/projects", "/portfolio"}
    for heading in headings:
        if (GENERIC.fullmatch(heading) or GENERIC_DETAIL.fullmatch(heading)
                or re.match(r"^(?:политика|закажите|оставьте|о студии|наши услуги|контакты|skip to)", heading, re.I)):
            continue
        if (p.hostname == "www.da-ds.ru" and p.path == "/gtkvladimir_lobby_halls") or (
            DETAIL_PATH.fullmatch(p.path) and not shell and
            (normalize(heading) in normalize(page.get("title", "")) or
             re.search(r"площадь|м²|объект|интерьер|квартир|реконструкц|проект", heading, re.I))
        ):
            return dict(page, project_candidate=True, title=heading)
    return page


def inline_projects(markdown):
    match = re.search(r"^## [^\n]*избранных проектов[^\n]*\n(.*?)(?=^## |\Z)", markdown, re.I | re.M | re.S)
    if not match:
        return []
    cards = []
    for title, description in re.findall(
        r"^### ([^\n]+)\n([^\n]+)\nОткрыть проект\s*$", match[1], re.M
    ):
        cards.append((title.strip(), description.strip()))
    return cards


def metrics(result, directory):
    pages = [describe(page, (directory / page["clean"]).read_text(encoding="utf-8")) for page in result["pages"]]
    return report_site(dict(result, pages=pages), directory)


def candidates(result, folder, sites_paths):
    matched, why = [], "Нет слабого доступного проектного адреса"
    for path in sites_paths:
        for page in result["pages"]:
            if urlsplit(page["url"]).path != path:
                continue
            text = (folder / page["clean"]).read_text(encoding="utf-8")
            classified = describe(page, text)["project_candidate"]
            if not classified and (path != "/" or PORTFOLIO.search(text)):
                why = ("Портфолио в одном документе без распознанных карточек" if path == "/" else
                       "Доступный портфельный адрес без уверенно распознанной карточки")
                matched.append(page)
    return matched[:3], why


def save_rendered(folder, snapshots, prior):
    from crawl4ai.markdown_generation_strategy import DefaultMarkdownGenerator

    generator = DefaultMarkdownGenerator()
    pages = []
    for url, html, duration in snapshots:
        previous = prior[url]
        soup, sections, _ = analyse(html, url, previous.get("link_label", ""))
        for element in soup.select("script,style,noscript,template"):
            element.decompose()
        original = generator.generate_markdown(str(soup), document_base(soup, url), citations=False).raw_markdown.strip()
        cleaned, _ = clean_markdown(original, BeautifulSoup(html, "html.parser"))
        filename = digest(url)[:24] + ".md"
        atomic_write(folder / "raw" / filename, original)
        atomic_write(folder / "clean" / filename, cleaned)
        title = next((heading.get_text(" ", strip=True) for heading in soup.select("h1,title")), previous["title"])
        pages.append(dict(previous, title=title, sections=sections, clean=f"clean/{filename}",
                          raw=f"raw/{filename}", raw_chars=len(original), fingerprint=digest(cleaned),
                          clean_chars=len(cleaned), render_seconds=duration))
    return pages


def run_site(job):
    source, output = job
    start = source["url"]
    host = urlsplit(start).hostname
    directory = output / host
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / "comparison.json"
    with FileLock(str(directory / "run.lock"), timeout=0):
        if target.is_file():
            return host, None
        state_path = directory / "network.json"
        state = load(state_path) if state_path.is_file() else {"requests": [], "last_request_epoch": 0}
        with httpx.Client(headers={"User-Agent": USER_AGENT}, follow_redirects=False, trust_env=False) as client:
            network = Network(state_path, state, "B", source["hosts"], source, client)
            network.navigation_cap = 17
            with Resources() as initial:
                html = crawl(network, "B", start, directory / "html")
            pages, reason = candidates(html, directory / "html", SITES[host])
            browser = {"pages": [], "attempts": [], "reports": [], "fetch_seconds": 0, "wait_seconds": 0}
            network.navigation_cap = 20
            if pages and not state.get("blocked") and not html.get("deferred"):
                old_fetch, old_wait = network.fetch_time, network.waited
                with Resources() as resources:
                    started = monotonic()
                    snapshots, failures = render(network, [page["url"] for page in pages])
                    browser["pages"] = save_rendered(directory / "chromium", snapshots, {p["url"]: p for p in pages})
                    browser["seconds"] = monotonic() - started
                browser.update(reports=failures, resources=resources.result,
                               fetch_seconds=network.fetch_time - old_fetch, wait_seconds=network.waited - old_wait)
            elif not pages and not state.get("blocked") and not html.get("deferred"):
                network.fetch_time = network.waited = network.interrupted_wait = 0.0
                network.wait_events.clear()
                with Resources() as continuation:
                    html = crawl(network, "B", start, directory / "html")
                html["continued_resources"] = continuation.result
            html.update(mode="B", host=host, resources=initial.result)
            browser.update(mode="Chromium", host=host, navigation=sum(
                row["kind"] == "navigation" and row.get("loader") == "chromium" for row in state["requests"]
            ), auxiliary=sum(row["kind"] != "navigation" and row.get("loader") == "chromium" for row in state["requests"]))
            write_json(directory / "html" / "result.json", html)
            write_json(directory / "chromium" / "result.json", browser)
            write_json(target, {"host": host, "trigger": reason, "targets": [p["url"] for p in pages],
                                "blocked": state.get("blocked"), "at": now()})
    return host, None


def safe(job):
    try:
        return run_site(job)
    except Exception as exc:
        return job[0]["url"], f"{type(exc).__name__}: {exc}"


def historical(pilot, output):
    audit = []
    for entry in load(pilot / "summary.json")["sites"]:
        if entry["projects"]:
            continue
        host = entry["host"]
        directory = pilot / "crawl" / "B" / host
        result = load(directory / "result.json")
        restored, portfolio, linked, inline = [], [], set(), False
        for page in result["pages"]:
            text = (directory / page["clean"]).read_text(encoding="utf-8")
            if describe(page, text)["project_candidate"]:
                restored.append(page["url"])
            inline |= bool(inline_projects(text))
            if PORTFOLIO.search(text):
                portfolio.append(page["url"])
            linked.update(url for url in LINK.findall(text)
                          if urlsplit(url).hostname == host and DETAIL_PATH.fullmatch(urlsplit(url).path))
            inline |= bool(re.search(r"#+.*избранных проектов|/#projects\)", text, re.I))
        visited = {page["url"] for page in result["pages"]}
        reason = "Распознавание карточек" if restored else "Бюджет или приоритет" if (
            entry["nav"] >= 20 and linked - visited
        ) else "Есть признаки одностраничного портфолио" if inline else (
            "Есть раздел или признаки портфолио, причина не установлена" if portfolio or linked else
            "Портфолио не установлено по сохранённым данным"
        )
        audit.append(dict(host=host, pages=entry["pages"], nav=entry["nav"], evidence=reason,
                          portfolio=portfolio, recovered=restored, pending=sorted(linked - visited), inline=inline))
    write_json(output / "archive_audit.json", audit)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pilot", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--archive-only", action="store_true")
    args = parser.parse_args()
    os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    os.environ.setdefault("CRAWL4AI_NO_CLOUD_NOTICE", "1")
    os.environ.setdefault("CRAWL4_AI_BASE_DIRECTORY", str(args.output.resolve()))
    historical(args.pilot, args.output)
    if not args.archive_only:
        jobs = [(row, args.output) for row in load(args.pilot / "pilot_checks.json")
                if urlsplit(row["url"]).hostname in SITES and row["verification"] == "Подтверждён"]
        if len(jobs) != len(SITES):
            parser.error("Нужны пять согласованных подтверждённых сайтов")
        with ProcessPoolExecutor(max_workers=5) as pool:
            for site, error in pool.map(safe, jobs):
                print(site, error or "save", flush=True)
