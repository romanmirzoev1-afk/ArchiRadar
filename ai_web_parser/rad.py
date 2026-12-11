"""Поиск по сохранённой выдаче РАД и проверка публичных итогов."""

import argparse
import asyncio
import re
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

from .access import Access, AccessDenied, canonical_url
from .content import compact
from .core import now, write_json
from .rad_protocol import read_protocol

HOST = "tender.lot-online.ru"
BASE = "https://" + HOST
CARD = "/etp/app/LotCard/page"
FILE = "/etp/downloadppf"
DEFAULT_TERMS = ("освещ", "светильник", "светотех", "прожектор", "светодиод")
RESULT = re.compile(r"подведени[еяю]\s+итогов|итогов(?:ый|ого)\s+протокол", re.I)
NUMBER = re.compile(r"\b(?:RAD\d+|\d{11})\b", re.I)
FILE_LIMIT = 12 * 1024 * 1024


def public_url(href, path):
    url = canonical_url(urljoin(BASE, href))
    parsed = urlsplit(url)
    section_card = path == CARD and re.fullmatch(r"/etp/app/section/[a-zA-Z0-9_-]+/LotCard/page", parsed.path)
    if parsed.scheme != "https" or parsed.hostname != HOST or (parsed.path != path and not section_card):
        raise ValueError(f"Ожидается публичный адрес РАД {path}")
    query = {
        CARD: r"LotCard\.lotEntity=LT(?:%3A|:)[a-zA-Z0-9]+",
        FILE: r"uuid=dbfile[a-zA-Z0-9]+",
    }
    if not re.fullmatch(query[path], parsed.query):
        raise ValueError("Неподдерживаемые параметры адреса РАД")
    return url


def matches(title, terms):
    normalized = compact(title).casefold().replace("ё", "е")
    return any(re.search(r"\b" + re.escape(term), normalized) for term in terms)


def search_saved(html, terms):
    soup = BeautifulSoup(html, "html.parser")
    cards = soup.select(".searchResultsCard")
    urls = []
    for card in cards:
        subject = card.select_one(".lotSubjectSearch")
        link = card.select_one("a.blueTitle[href]")
        if not subject or not link or not matches(subject.get_text(" "), terms):
            continue
        try:
            urls.append(public_url(link["href"], CARD))
        except ValueError:
            continue
    return list(dict.fromkeys(urls)), len(cards)


def card_data(html):
    soup = BeautifulSoup(html, "html.parser")
    heading = soup.select_one("h1.lotSubjectTitle")
    if not heading or not soup.title:
        raise ValueError("В ответе нет открытой карточки лота РАД")
    card_title = compact(soup.title.get_text(" "))
    lot_label = re.search(r"\bлот\s*№?\s*(\d+)", card_title, re.I)
    numbers = tuple(dict.fromkeys(NUMBER.findall(card_title)))
    if not lot_label or not numbers:
        raise ValueError("В карточке отсутствует идентификатор лота")
    title = compact(heading.get_text(" "))
    status = soup.select_one(".rangeStage.finished:not(.inactive)")
    protocols = {}
    for row in soup.select("tr"):
        cells = row.find_all("td", recursive=False)
        if len(cells) < 4:
            continue
        label = compact(cells[0].get_text(" "))
        version = compact(cells[1].get_text(" "))
        if not RESULT.search(label) or not re.search(r"\(действующ\w+\)", version, re.I):
            continue
        files = []
        for link in row.select("a[href]"):
            try:
                url = public_url(link["href"], FILE)
            except ValueError:
                continue
            files.append((url, compact(link.get_text(" "))))
        pdf_stems = {Path(name).stem.casefold() for _, name in files if name.casefold().endswith(".pdf")}
        for url, filename in files:
            if filename.casefold().endswith((".doc", ".docx")) and Path(filename).stem.casefold() in pdf_stems:
                continue
            protocols[url] = {"url": url, "label": label, "version": version, "filename": filename,
                              "published": compact(cells[2].get_text(" "))}
    return {
        "title": title,
        "numbers": numbers,
        "lot_number": int(lot_label[1]),
        "status": compact(status.get_text(" ")) if status else None,
        "procedure": card_title,
        "protocols": list(protocols.values()),
    }


async def fetch(access, url, path, limit):
    return await access.read_public(url, limit=limit, redirect=lambda target: public_url(target, path))


async def check_lot(access, url, terms, use_ocr):
    row = {"url": url, "result": "needs_review", "name": None, "evidence": None, "issues": []}
    try:
        html, final_url = await fetch(access, url, CARD, 2 * 1024 * 1024)
        row.update(card_data(html), url=final_url)
    except (AccessDenied, httpx.HTTPError, ValueError) as exc:
        row["issues"].append(f"Карточка: {exc}")
        return row
    if not matches(row["title"], terms) or re.search(r"\b(?:RFI|запрос информации)\b", row["procedure"], re.I):
        row["result"] = "filtered_out"
        return row
    if not row["status"] or "завершена процедура" not in row["status"].casefold():
        row["result"] = "not_completed"
        return row
    if not row["protocols"]:
        row["result"] = "no_public_protocol"
        return row
    if len(row["protocols"]) != 1:
        row["issues"].append("В карточке несколько действующих итоговых файлов")
        return row
    protocol = row["protocols"][0]
    try:
        data, final_url = await fetch(access, protocol["url"], FILE, FILE_LIMIT)
        protocol["url"] = final_url
        result = await asyncio.to_thread(
            read_protocol, data, row["numbers"], row["lot_number"], use_ocr=use_ocr,
        )
        row.update(result=result.kind, name=result.name, evidence=result.evidence,
                   evidence_page=result.page, evidence_method=result.method)
        if result.reason:
            row["issues"].append(result.reason)
    except (AccessDenied, httpx.HTTPError, ValueError, OSError) as exc:
        row["issues"].append(f"Протокол: {exc}")
    return row


async def collect(urls, terms, use_ocr):
    access = Access({HOST})
    try:
        return [await check_lot(access, url, terms, use_ocr) for url in urls]
    finally:
        await access.close()


def main(argv):
    parser = argparse.ArgumentParser(
        prog="python -m ai_web_parser tenders",
        description="Поиск лотов РАД и Фабриканта и проверка открытых итоговых протоколов.",
    )
    parser.add_argument("--source", choices=("rad", "fabrikant"), default="rad")
    parser.add_argument("--search-html", action="append", type=Path, default=[], metavar="HTML")
    parser.add_argument("--lot-url", action="append", default=[], metavar="URL")
    parser.add_argument("--query", action="append", metavar="СЛОВО")
    parser.add_argument("--limit", type=int, choices=range(1, 21), default=8, metavar="1–20")
    parser.add_argument("--no-ocr", action="store_true", help="Читать только текстовый слой PDF")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    if args.source == "fabrikant":
        from .fabrikant import run

        return run(args, parser)
    args.output = args.output or Path("data/processed/tender_intelligence/rad.json")
    if not args.search_html and not args.lot_url:
        parser.error("Укажите сохранённую выдачу (--search-html) или публичную карточку (--lot-url)")
    terms = tuple(dict.fromkeys(compact(term).casefold().replace("ё", "е")
                               for term in (args.query or DEFAULT_TERMS)))
    if any(not re.match(r"\w", term) for term in terms):
        parser.error("Запрос должен начинаться с буквы или цифры")
    try:
        urls = [public_url(url, CARD) for url in args.lot_url]
        snapshots = []
        for path in args.search_html:
            with path.open("rb") as stream:
                html = stream.read(FILE_LIMIT + 1)
            if len(html) > FILE_LIMIT:
                raise ValueError(f"Снимок превышает 12 МиБ: {path}")
            found, cards = search_saved(html, terms)
            snapshots.append({"file": str(path), "cards": cards, "matches": len(found)})
            urls.extend(found)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    urls = list(dict.fromkeys(urls))
    lots = asyncio.run(collect(urls[:args.limit], terms, not args.no_ocr))
    write_json(args.output, {
        "source": "РАД", "checked_at": now(), "query": terms, "snapshots": snapshots,
        "candidate_count": len(urls), "limit": args.limit, "lots": lots,
    })
    named = sum(bool(row["name"]) for row in lots)
    print(f"РАД: кандидатов {len(urls)}, проверено {len(lots)}, именных итогов {named}. {args.output}")
    return int(not lots and any(not item["cards"] for item in snapshots))
