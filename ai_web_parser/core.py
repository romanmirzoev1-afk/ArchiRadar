"""Поиск разделов, обход и сохранение последней версии страниц."""

import hashlib
import json
import logging
import re
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic
from urllib.parse import unquote, urljoin, urlsplit

from bs4 import BeautifulSoup
from filelock import FileLock

from .access import Access, AccessDenied, canonical_url
from .browser import Browser
from .content import (
    ASSET, CONTACT, PROFILE, SKIP, CATEGORY, clean_markdown, classify, compact, document_base, hints,
    images, metadata, project_link, project_records, project_row,
)

VERSION = "0.2.0"
DEFAULT_OUTPUT = Path("data/processed/ai_web_parser_v02")
BLOCKED = re.compile(
    r"^(just a moment[.!]*|captcha|attention required|access denied|проверка браузера|"
    r"доступ (ограничен|запрещ[её]н)|проверка безопасности|вход в аккаунт)$", re.I
)
LOG = logging.getLogger("ai_web_parser")


@dataclass(frozen=True)
class Site:
    url: str
    name: str = ""
    city: str = ""
    source: str = ""


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def atomic_write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        dir=path.parent, encoding="utf-8", mode="w", delete=False, suffix=".tmp"
    ) as handle:
        temp = Path(handle.name)
        try:
            handle.write(text)
            handle.close()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def write_json(path, payload):
    atomic_write(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def analyse(html, final, label):
    soup = BeautifulSoup(html or "", "html.parser")
    links = []
    anchors = {}
    path = urlsplit(final).path
    base = document_base(soup, final)
    in_catalog = "Проекты" in hints("", path)
    for anchor in soup.select("a[href]"):
        href = anchor["href"].strip()
        picture = anchor.select_one("img,[data-original],[data-src],[style*=background-image]")
        text = compact(anchor.get_text(" ", strip=True) or
                       (picture.get("alt", "") if picture else "") or anchor.get("title", ""))[:200]
        joined = urljoin(final if href.startswith("#") else base, href)
        try:
            target = canonical_url(joined)
        except ValueError:
            continue
        if target == final and urlsplit(joined).fragment:
            # Якорь подтверждается заголовком или текстом целевого блока.
            found = soup.find(id=unquote(urlsplit(joined).fragment))
            if found and found.get_text(" ", strip=True):
                anchors.setdefault(text, found)
        elif target != final:
            target_path = urlsplit(target).path
            candidate = None
            caption = text
            if re.fullmatch(r"смотреть проект|посмотреть проект|view project", text, re.I):
                # У кнопок портфолио заголовок часто расположен рядом, вне ссылки.
                for block in (anchor.parent, anchor.parent.parent):
                    if not block or len(block.select("a[href]")) != 1:
                        continue
                    title = block.select_one("h2,h3,h4,.title,.label,[class*=__title]")
                    if title and compact(title.get_text(" ", strip=True)):
                        caption = compact(title.get_text(" ", strip=True))
                        picture = picture or block.select_one("img,[data-original],[data-src]")
                        break
            if (
                urlsplit(target).hostname == urlsplit(final).hostname
                and project_link(target_path, caption, picture is not None, in_catalog)
            ):
                title = anchor.select_one("h2,h3,h4,[class*=__title]")
                context = anchor.get_text(" ", strip=True)
                parent = anchor.parent
                for _ in range(3):
                    if not parent or parent.name in {"body", "main", "nav", "footer", "header"}:
                        break
                    value = compact(parent.get_text(" ", strip=True))
                    if len(value) > 400 or any(
                        urljoin(base, other["href"]) != joined
                        for other in parent.select("a[href]")
                    ):
                        break
                    title = title or parent.select_one("h2,h3,h4,[class*=__title]")
                    context = value
                    parent = parent.parent
                project_title = title.get_text(" ", strip=True) if title else caption
                candidate = project_row(project_title, target, final, context)
            links.append((target, text, hints(text, target_path), candidate))
    cards = [project for _, _, _, project in links if project]
    evidence = classify(soup, final, label, cards)
    if "Проекты" not in evidence:
        heading = next((el.get_text(" ", strip=True) for el in soup.select("h1,h2,h3")
                        if re.fullmatch(r"портфолио|наши проекты", el.get_text(" ", strip=True), re.I)), None)
        if heading:
            evidence["Проекты"] = heading
        elif in_catalog and any("Проекты" in clue and urlsplit(target).path != "/" and text
                                for target, text, clue, _ in links):
            evidence["Проекты"] = label or "Каталог проектов"
    for text, found in anchors.items():
        value = found.get_text(" ", strip=True)
        for section in hints(text):
            if section == "О компании" or (section == "Контакты" and CONTACT.search(value)):
                evidence.setdefault(section, text)
    return soup, evidence, links


async def collect_site(site, output, *, hosts=None, delay=3):
    """Собрать один сайт и вернуть текущий индекс. Принимает Site или URL."""
    site = Site(site) if isinstance(site, str) else site
    async with Browser(Path(output)) as browser:
        return await crawl(site, Path(output), browser, hosts=hosts, delay=delay)


async def crawl(site, output, browser, *, hosts=None, delay=3, access_type=Access):
    start = canonical_url(site.url)
    host = urlsplit(start).hostname
    directory = output / "sites" / host
    directory.mkdir(parents=True, exist_ok=True)
    with FileLock(directory / ".write.lock", timeout=0):
        return await _crawl(site, start, directory, browser, hosts, delay, access_type)


async def _crawl(site, start, directory, browser, hosts, delay, access_type):
    host = urlsplit(start).hostname
    hosts = set(hosts or [host])
    hosts.add(host)
    access = access_type(hosts, delay)
    started = monotonic()
    index = directory / "result.json"
    run_at = now()
    previous_index = json.loads(index.read_text(encoding="utf-8")) if index.exists() else None
    if previous_index and not previous_index.get("version"):
        await access.close()
        raise ValueError(f"Контрольный индекс 0.1: выберите другую папку вывода ({index})")
    old = previous_index["pages"] if previous_index else []
    queue = [(start, 0, "", [], None)]
    pages = {}
    visited = set()
    attempts = []
    budget = [5]
    found = set()
    projects = {}
    visited_details = False
    try:
        while queue and budget[0] and len(attempts) < 5:
            queue.sort(key=lambda item: (
                not (item[4] and not visited_details),
                not bool(set(item[3]) - found),
                bool(item[4]), not bool(item[3]), item[1],
            ))
            url, depth, label, _, project_hint = queue.pop(0)
            if url in visited:
                continue
            visited.add(url)
            attempt = {"url": url, "depth": depth, "attempted_at": now()}
            attempts.append(attempt)
            processing = None
            timing = {"load": 0.0, "transform": 0.0, "wait": 0.0}
            try:
                access_started = monotonic()
                try:
                    await access.check(url)
                finally:
                    timing["load"] += monotonic() - access_started
                try:
                    result, denied, blocked = await browser.fetch(url, access, budget)
                finally:
                    for key, value in getattr(browser, "last_timing", {}).items():
                        timing[key] += value
                processing = monotonic()
                status = (blocked or [result.status_code])[-1]
                attempt.update(http_status=status, navigation_denied=denied)
                if status in {401, 403, 429}:
                    attempt.update(status="blocked", error=f"HTTP {status}")
                    break
                if denied:
                    raise AccessDenied(denied[-1][1])
                reason = result.error_message or ""
                if reason.startswith("Blocked by anti-bot protection") and "Near-empty content" not in reason:
                    attempt.update(status="blocked", error=reason)
                    break
                if not result.success or (status and status >= 400):
                    raise RuntimeError(f"HTTP {status}" if status and status >= 400
                                       else (reason or "Ошибка Crawl4AI"))
                final = canonical_url(result.redirected_url or result.url)
                visited.add(final)
                soup, evidence, links = analyse(result.html, final, label)
                titles = [el.get_text(" ", strip=True) for el in soup.select("title,h1")]
                if any(BLOCKED.fullmatch(title) for title in titles):
                    attempt.update(status="blocked", error="Экран проверки или авторизации")
                    break
                same_site = [link for link in links if urlsplit(link[0]).hostname in hosts]
                for _, _, _, candidate in same_site:
                    if candidate and candidate["url"] not in projects:
                        projects[candidate["url"]] = candidate
                if project_hint:
                    content = soup.select_one("main,article") or soup.body or soup
                    headings = [el.get_text(" ", strip=True) for level in ("h1", "h2")
                                for el in content.select(level) if el.get_text(" ", strip=True)
                                and not el.find_parent(["nav", "footer", "header", "form"])]
                    title_exclusion = re.compile(r"^(?:обратный звонок|по направлению|по статусу|напишите нам)$", re.I)
                    heading = next((text for text in headings if not title_exclusion.fullmatch(text)), "")
                    # Карточка может отдавать общий H1. В этом случае пригодна подпись исходной ссылки.
                    meta_title = metadata(soup)["og_title"] or (soup.title.get_text(" ", strip=True) if soup.title else "")
                    placeholder = re.search(
                        r"^(?:экскурсия|заявка|бесплатная консультация|контакты|видео|дизайн интерьера)\s*(?:$|[|—-])",
                        (heading or meta_title).strip(), re.I
                    )
                    variants = {
                        target for target, caption, _, _ in links
                        if caption.casefold() == "смотреть проект"
                    }
                    specific_title = any(
                        len(el.get_text(" ", strip=True)) > 4
                        and not CATEGORY.fullmatch(el.get_text(" ", strip=True))
                        and not PROFILE.search(el.get_text(" ", strip=True))
                        for el in content.select("h1")
                    )
                    name_from_catalog = not heading or bool(PROFILE.search(heading) or CATEGORY.fullmatch(heading))
                    if name_from_catalog:
                        heading = project_hint["name"]
                    chunks = [el.get_text(" ", strip=True) for el in content.select("h1,h2,p,dt,dd,li")
                              if not el.find_parent(["header", "nav", "footer", "form"])]
                    card = None if placeholder or (len(variants) > 1 and not specific_title) else project_row(
                        heading, final, final, " ".join(chunks[:30]), visited=True
                    )
                    if card:
                        if name_from_catalog:
                            card["field_sources"]["name"] = project_hint["source_url"]
                        for key in ("city", "year", "area_m2"):
                            if card[key] is None and project_hint[key] is not None:
                                card[key] = project_hint[key]
                                card["field_sources"][key] = project_hint["source_url"]
                        projects.pop(url, None)
                        projects[final] = card
                        visited_details = True
                        evidence["Проекты"] = card["name"]
                    else:
                        projects.pop(url, None)
                if depth < 2:
                    queued = {item[0] for item in queue}
                    for link, caption, clues, candidate in sorted(same_site, key=lambda x: x[3] is None):
                        link_path = urlsplit(link).path
                        if link_path == "/" and urlsplit(link).hostname == host:
                            continue
                        if link in visited or link in queued or ASSET.search(link_path) or SKIP.search(link_path):
                            continue
                        queue.append((link, depth + 1, caption, clues, candidate))
                        queued.add(link)
                markdown = result.markdown
                text = (getattr(markdown, "raw_markdown", markdown) or "").strip()
                visible = " ".join(
                    item.get_text(" ", strip=True) for item in
                    soup.select("main,article")[:1]
                ) or soup.get_text(" ", strip=True)
                if not text or not visible.strip():
                    attempt.update(status="empty", error="Пустое содержимое")
                    continue
                fingerprint = digest(" ".join(visible.split()))
                rel = f"pages/{digest(text)}.md"
                match = next(
                    (p for p in pages.values() if fingerprint == p["fingerprint"] or rel == p["markdown"]),
                    None,
                )
                if match is not None:
                    match["aliases"] = sorted(set(match["aliases"]) | {url, final})
                    match["sections"].update(evidence)
                    attempt.update(status="duplicate", final_url=final)
                else:
                    cleaned, removed = clean_markdown(text, soup)
                    clean_rel = f"clean/{digest(cleaned)}.md"
                    if not (directory / rel).exists():
                        atomic_write(directory / rel, text + "\n")
                    if not (directory / clean_rel).exists():
                        atomic_write(directory / clean_rel, cleaned + "\n")
                    pages[fingerprint] = dict(
                        url=url, final_url=final, aliases=sorted({url, final}),
                        fetched_at=now(), depth=depth, sections=evidence, markdown=rel,
                        markdown_raw=rel, markdown_clean=clean_rel, clean_characters=len(cleaned),
                        removed_lines=removed, metadata=metadata(soup), images=images(soup, final),
                        characters=len(text), fingerprint=fingerprint, stale=False,
                    )
                    attempt.update(status="saved", final_url=final)
                found.update(evidence)
            except AccessDenied as exc:
                attempt.update(status="skipped", error=str(exc))
                if "robots.txt HTTP 429" in str(exc):
                    break
            except Exception as exc:
                attempt.update(status="error", error=str(exc).splitlines()[0][:400] or type(exc).__name__)
            finally:
                if processing is not None:
                    timing["transform"] += monotonic() - processing
                attempt["timing_seconds"] = {key: round(value, 6) for key, value in timing.items()}
                LOG.info("%s %s %s", attempt.get("status", "interrupted"), url, attempt.get("error", ""))
    finally:
        await access.close()
    current = list(pages.values())
    covered = {alias for p in current for alias in p["aliases"]}
    current_files = {p["markdown"] for p in current}
    previous = [
        {**p, "stale": True} for p in old
        if p["fingerprint"] not in pages and p["markdown"] not in current_files
        and not covered.intersection(p["aliases"])
    ]
    errors = [f'{a["url"]} — {a["error"]}' for a in attempts if "error" in a]
    status = ("Частично" if errors else "Успех") if current else (
        "Пропуск" if attempts and all(a["status"] in {"blocked", "skipped"} for a in attempts)
        else "Ошибка"
    )
    result = dict(
        version=VERSION, name=site.name, url=start, city=site.city, source=site.source,
        run_at=run_at, status=status, seconds=round(monotonic() - started, 3),
        page_count=len(current), characters=sum(p["characters"] for p in current),
        sections=sorted(found), errors=errors, requests=5 - budget[0],
        attempts=attempts, pages=current + previous, projects=project_records(projects.values()),
        clean_characters=sum(p["clean_characters"] for p in current),
        timing_seconds={key: round(sum(a["timing_seconds"][key] for a in attempts), 3)
                        for key in ("load", "transform", "wait")},
    )
    write_json(index, result)
    used = {p[key] for p in result["pages"] for key in ("markdown", "markdown_clean") if key in p}
    # Убираем устаревшие файлы и остатки прерванной записи после публикации индекса.
    for folder in ("pages", "clean"):
        for path in (directory / folder).glob("*.md"):
            if re.fullmatch(r"[a-f0-9]{64}\.md", path.name) and f"{folder}/{path.name}" not in used:
                path.unlink(missing_ok=True)
    return result
