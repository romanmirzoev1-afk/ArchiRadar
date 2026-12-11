"""Поиск открытых заказов на ПЗК в Москве и Московской области."""

import argparse
import asyncio
import re
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

from .access import Access
from .core import write_json
from .pzk_documents import FORMATS, document_matches, excerpt
from .pzk_registers import eis_search, register_card, register_file, rts_search
from .pzk_sources import (FETCH_ERRORS, HTML_LIMIT, MSK, REGION, SAMOLET_FEED, SOURCES, Attachment,
                          fab_attachments, fab_card, fab_document_url, fab_search,
                          samolet_card, samolet_file, samolet_search)
from .rad import FILE_LIMIT

OUTPUT = Path("data/processed/tender_intelligence/pzk.json")
DOC_LIMIT = 8
PRIORITY = re.compile(r"ведомост|спецификац|тех\.?\s*задан|(?<![а-яa-z])(?:тз|вор)(?![а-яa-z])|смет", re.I)
CONTACT = re.compile(r"[\w.+-]+@[\w.-]+\.[a-zа-я]{2,}|(?<!\d)(?:\+7|8)[ -]?\(?\d{3}\)?(?:[ -]?\d){7}(?!\d)", re.I)
PLACE_UNKNOWN = {"", "не указано", "не определено", "по заявкам", "—", "-"}
REGISTERS = {"eis", "rts"}
OTHER_REGION = re.compile(r"\b(?:область|обл\.|край|республика|санкт[ -]петербург)\b", re.I)


def places_state(places):
    local = [address for address in places if REGION.search(address)]
    if local and len(local) == len(places):
        return "local"
    if local or not places or any(p.casefold() in PLACE_UNKNOWN for p in places):
        return "unknown"
    return "outside"


def card_evidence(lot, region):
    for locator, value, address in [("название лота", lot.title, None), *lot.positions]:
        if match := excerpt(value):
            state = places_state((address,)) if address else region
            yield (state == "local", {"url": lot.url, "locator": locator, "excerpt": match,
                                      "place": address or None})


async def read_attachment(access, source, lot, document, ocr):
    if document.local_path:
        with document.local_path.open("rb") as handle:
            data = handle.read(FILE_LIMIT + 1)
        if len(data) > FILE_LIMIT:
            raise ValueError("Локальное вложение превышает лимит размера")
    else:
        def validate(url):
            if source == "samolet":
                return samolet_file(url)
            if source in REGISTERS:
                return register_file(url, source)
            return fab_document_url(url, lot.docs_url.rsplit("/", 1)[-1])

        url = validate(document.url)
        data, _ = await access.read_public(url, limit=FILE_LIMIT, redirect=validate)
    return await asyncio.to_thread(document_matches, data, document.name, ocr)


def local_attachments(root, source, lot):
    if not root or not lot.document_key:
        return
    folder = (root / source / lot.document_key).resolve()
    if not folder.is_relative_to(root) or not folder.is_dir():
        return
    for path in sorted(folder.iterdir()):
        resolved = path.resolve()
        if resolved.is_relative_to(folder) and path.is_file() and path.suffix.casefold() in FORMATS:
            yield Attachment(path.name, str(resolved), True, resolved)


async def check_lot(access, source, lot, now, ocr, cache, documents_dir=None):
    region = places_state(lot.places)
    if source in REGISTERS and region == "outside" and any(not OTHER_REGION.search(place) for place in lot.places):
        region = "unknown"
    row = {"url": lot.url, "number": lot.number, "lot_number": lot.lot_number, "title": lot.title,
           "organizer": lot.organizer, "status": lot.status,
           "deadline_msk": lot.deadline.isoformat() if lot.deadline else None, "places": lot.places,
           "evidence": [], "unverified_evidence": [], "documents": [], "issues": list(lot.issues)}
    if source in REGISTERS:
        row.update(official_url=lot.official_url, registry_number=lot.registry_number,
                   platform=lot.platform, verified_via=urlsplit(lot.url).hostname,
                   document_key=lot.document_key)
    if lot.deadline and lot.deadline <= now:
        return {**row, "result": "expired"}
    if region == "outside":
        return {**row, "result": "outside_region"}
    if not lot.deadline:
        row["issues"].append("Нет точного срока подачи заявок")
    if region == "unknown":
        row["issues"].append("География лота отсутствует или охватывает несколько регионов")

    evidence = list(card_evidence(lot, region))
    documents = lot.attachments
    if lot.docs_url:
        try:
            if lot.docs_url not in cache:
                cache[lot.docs_url], _ = await access.read_public(lot.docs_url, limit=HTML_LIMIT)
            documents = fab_attachments(cache[lot.docs_url], lot)
        except FETCH_ERRORS as exc:
            row["issues"].append(f"Перечень приложений: {exc}")
    documents = sorted(dict.fromkeys([*documents, *local_attachments(documents_dir, source, lot)]), key=lambda doc: (
        Path(doc.name).suffix.casefold() not in FORMATS, doc.local_path is None, not PRIORITY.search(doc.name)
    ))
    if len(documents) > DOC_LIMIT:
        row["issues"].append(f"В лоте {len(documents)} приложений, проверяются первые {DOC_LIMIT}")

    for document in documents[:DOC_LIMIT]:
        entry = {"name": document.name, "url": document.url}
        row["documents"].append(entry)
        try:
            if Path(document.name).suffix.casefold() not in FORMATS:
                raise ValueError("Формат приложения не поддерживается")
            key = (document.url, document.name)
            if key not in cache:
                try:
                    cache[key] = await read_attachment(access, source, lot, document, ocr)
                except FETCH_ERRORS as exc:
                    cache[key] = str(exc)
            result = cache[key]
            if isinstance(result, str):
                raise ValueError(result)
            matches, unreadable = result
            entry["matches"] = len(matches)
            if unreadable:
                entry["issue"] = f"Пропущено страниц или файлов без доступного текста: {unreadable}"
            for match in matches:
                location = {"file": document.url} if document.local_path else {"url": document.url}
                evidence.append((document.for_lot and region == "local",
                                 {**match, **location, "document": document.name}))
        except FETCH_ERRORS as exc:
            entry["issue"] = str(exc)

    for verified, item in evidence:
        item["excerpt"] = CONTACT.sub("[контакт скрыт]", item["excerpt"])
        row["evidence" if verified and lot.deadline and lot.open_verified else "unverified_evidence"].append(item)
    if row["evidence"]:
        row["result"] = "open_match"
    elif row["unverified_evidence"] or row["issues"] or any("issue" in doc for doc in row["documents"]):
        row["result"] = "needs_review"
    else:
        row["result"] = "no_match"
    return row


async def collect_source(source, pages, limit, ocr, now, access, documents_dir=None, registry_cache=None):
    if source == "eis":
        candidates, search = await eis_search(access, pages, registry_cache, direct=True)
    elif source == "rts":
        candidates, search = await rts_search(access, pages, registry_cache)
    else:
        finder = fab_search if source == "fabrikant" else samolet_search
        candidates, search = await finder(access, pages)
    rows = []
    cache = {}
    seen = set()
    for candidate in candidates[:limit]:
        url = f"{SAMOLET_FEED}{candidate}/" if source == "samolet" else candidate
        try:
            if source in REGISTERS:
                if url not in registry_cache:
                    registry_cache[url], _ = await access.read_public(url, limit=HTML_LIMIT)
                lots = register_card(registry_cache[url], url, source, now)
            else:
                data, _ = await access.read_public(url, limit=HTML_LIMIT)
                lots = fab_card(data, url) if source == "fabrikant" else samolet_card(data, candidate)
            if not lots:
                rows.append({"url": url, "result": "not_open_or_unavailable"})
            for lot in lots:
                key = (lot.number, lot.lot_number)
                if key not in seen:
                    seen.add(key)
                    rows.append(await check_lot(access, source, lot, now, ocr, cache, documents_dir))
        except (*FETCH_ERRORS, KeyError, TypeError, AttributeError) as exc:
            rows.append({"url": url, "result": "needs_review", "issues": [str(exc)]})
    return {"source": source, "candidate_count": len(candidates), "checked_cards": min(limit, len(candidates)),
            "search": search, "lots": rows}


def merge_orders(reports, checked):
    by_notice = {}
    orders = []
    for report in reports:
        for row in report["lots"]:
            if row["result"] != "open_match":
                continue
            if datetime.fromisoformat(row["deadline_msk"]) <= checked:
                row["result"] = "expired"
                continue
            source = report["source"]
            number = row.get("registry_number")
            key = (number, row["lot_number"]) if number else None
            origin = {"source": source, "url": row["url"]}
            if key is not None and key in by_notice:
                order = by_notice[key]
                order["publications"].append(origin)
                order["deadline_msk"] = min(order["deadline_msk"], row["deadline_msk"])
                for field in ("evidence", "documents", "issues", "unverified_evidence"):
                    order[field].extend(item for item in row[field] if item not in order[field])
                continue
            order = {"source": source, **row}
            if key is not None:
                for field in ("evidence", "documents", "issues", "unverified_evidence"):
                    order[field] = row[field].copy()
                order["publications"] = [origin]
                by_notice[key] = order
            orders.append(order)
    return sorted(orders, key=lambda row: row["deadline_msk"])


async def collect(sources, pages, limit, ocr, documents_dir=None):
    start = datetime.now(MSK)

    async def read(group):
        # У ЕИС и РТС есть общие зеркала. Один клиент сохраняет общий лимит частоты.
        access = Access(set().union(*(SOURCES[source] for source in group)))
        registry_cache = {}
        try:
            return [await collect_source(source, pages, limit, ocr, start, access, documents_dir, registry_cache)
                    for source in group]
        finally:
            await access.close()

    groups = [(source,) for source in sources if source not in REGISTERS]
    if registers := tuple(source for source in sources if source in REGISTERS):
        groups.append(registers)
    reports = [report for group in await asyncio.gather(*(read(group) for group in groups)) for report in group]
    checked = datetime.now(MSK)
    return {"checked_at": checked.isoformat(), "region": "Москва и Московская область",
            "orders": merge_orders(reports, checked), "sources": reports}


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__, prog="python -m ai_web_parser pzk")
    parser.add_argument("--source", choices=SOURCES, action="append", help="По умолчанию все площадки")
    parser.add_argument("--pages", type=int, choices=range(1, 4), default=1)
    parser.add_argument("--limit", type=int, choices=range(1, 31), default=12, help="Карточек на площадку")
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--documents-dir", type=Path, help="Локальные приложения ЕИС и РТС по идентификаторам")
    parser.add_argument("--no-ocr", action="store_true", help="Пропустить распознавание сканов PDF")
    args = parser.parse_args(argv)
    sources = tuple(dict.fromkeys(args.source or SOURCES))
    root = args.documents_dir.resolve(strict=True) if args.documents_dir and args.documents_dir.is_dir() else None
    if args.documents_dir and root is None:
        parser.error("Каталог --documents-dir должен существовать")
    report = asyncio.run(collect(sources, args.pages, args.limit, not args.no_ocr, root))
    write_json(args.output, report)
    for item in report["sources"]:
        hits = sum(row["result"] == "open_match" for row in item["lots"])
        print(f"{item['source']}: карточек {item['checked_cards']}, открытых совпадений {hits}")
    print(args.output)
    return int(not any("cards" in search for item in report["sources"] for search in item["search"]))
