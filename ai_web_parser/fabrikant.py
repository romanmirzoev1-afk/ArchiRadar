"""Ограниченный сбор по открытым коммерческим закупкам Фабриканта."""

import asyncio
import json
import re
from itertools import zip_longest
from pathlib import Path
from urllib.parse import urlencode, urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

from .access import Access, AccessDenied, canonical_url
from .content import compact
from .core import now, write_json
from .rad import DEFAULT_TERMS, FILE_LIMIT, RESULT, matches
from .rad_protocol import COMPANY, Decision, interpret, named_decision, pdf_text

HOST = "www.fabrikant.ru"
BASE = "https://" + HOST
ID = r"[A-Za-z0-9_-]{10,40}"
ROUTES = {
    "card": rf"/v2/trades/procedure/(?:view/{ID}|lot/view/{ID}/{ID})/?",
    "list": rf"/v2/trades/protocol/{ID}/?",
    "pdf": rf"/v2/trades/protocol/pdf/{ID}/{ID}/?",
    "feed": rf"/v2/trades/protocol/ajax/get-protocols/public/{ID}/?",
}
LIGHTING = (*DEFAULT_TERMS, "осветитель", "светов")
DEFAULT_QUERIES = ("светильники", "освещение", "прожекторы")
FINISHED = re.compile(r"закончено|завершено", re.I)
PRICE_REQUEST = re.compile(r"мониторинг цен|сбор (?:коммерческих|ценовых) предложений|запрос стоимости", re.I)
DATE = re.compile(r"\b\d{2}\.\d{2}\.\d{4}\b")
SOLE_DECISION = re.compile(
    r"(?<!не )\bзаключить\s+договор\s+с\s+единственным\s+участником\s+" + COMPANY, re.I,
)
SOLE_CHECKBOX = re.compile(r"\bзаключить\s+договор\s+с\s+единственным\s+участником\s+да\b", re.I)
NAMED_DECISION = re.compile(r"(?<!не )\bпризнать\s+победителем\s+" + COMPANY, re.I)


def public_url(href, kind, procedure=None):
    p = urlsplit(canonical_url(urljoin(BASE, href)))
    if p.scheme != "https" or p.hostname not in {HOST, "fabrikant.ru"} or p.query:
        raise ValueError("Ожидается публичный адрес Фабриканта")
    if not re.fullmatch(ROUTES[kind], p.path) or (procedure and procedure not in p.path.split("/")):
        raise ValueError("Адрес Фабриканта не относится к открытому маршруту текущей процедуры")
    return BASE + p.path.rstrip("/")


def value(node, key):
    field = node.select_one(f".panel-group-element-{key} .col-md-8")
    return compact(field.get_text(" ")) if field else ""


def search_cards(data, terms):
    soup = BeautifulSoup(data, "html.parser")
    cards = soup.select("div.border-border.relative.p-4")
    urls = []
    for card in cards:
        link = card.select_one('a[href*="/v2/trades/procedure/"]')
        label = compact(card.get_text(" "))
        if not link or "Коммерческие закупки" not in label or not FINISHED.search(label):
            continue
        title = link.get_text(" ")
        if PRICE_REQUEST.search(label[:70]) or PRICE_REQUEST.search(title) or not matches(title, terms):
            continue
        try:
            urls.append(public_url(link["href"], "card"))
        except ValueError:
            continue
    return list(dict.fromkeys(urls)), len(cards)


def card_details(data, url):
    soup = BeautifulSoup(data, "html.parser")
    path = urlsplit(url).path.split("/")
    lot_address = "/lot/view/" in url
    procedure = path[-2] if lot_address else path[-1]
    link = soup.select_one(f'a[href="/v2/trades/protocol/{procedure}"]')
    heading = next((h for h in soup.select(".panel-heading")
                    if "Процедурная часть" in h.get_text(" ")), None)
    number = re.search(r"№\s*(\d{5,})", heading.get_text(" ")) if heading else None
    lots = soup.select(".panel-heading[data-lot-idc]")
    if lot_address:
        lots = [lot for lot in lots if lot["data-lot-idc"] == path[-1]]
    if not number or len(lots) != 1:
        raise ValueError("Не удалось однозначно определить лот. Для многолотовой закупки укажите ссылку на лот")
    header = lots[0]
    lot = re.search(r"Лот\s*№\s*(\d+)", header.get_text(" "), re.I)
    status = header.select_one(".kim-state-label")
    if not lot or not status or not header.get("id", "").isdigit():
        raise ValueError("В карточке отсутствует номер или статус лота")
    organizer = soup.select_one(".panel-group-element-procedure_organizer .col-md-8")
    first_line = organizer.find("div", recursive=False) if organizer else None
    inn = re.search(r"\bИНН\s+(\d{10})\b", compact(organizer.get_text(" "))) if organizer else None
    return {
        "procedure": procedure, "number": number[1], "lot_number": int(lot[1]), "lot_id": header["id"],
        "title": value(header.parent, "name") or value(soup, "procedure_common_name"),
        "status": compact(status.get_text(" ")),
        "section": value(soup, "purchase_section"),
        "procedure_type": value(soup, "purchase_category_custom"),
        "publication_date": first_date(value(soup, "date_publication")),
        "deadline": first_date(value(header.parent, "proposal_date_stop")),
        "organizer": compact(first_line.get_text(" ")) if first_line else None,
        "organizer_inn": inn[1] if inn else None,
        "protocol_list": public_url(link["href"], "list", procedure) if link else None,
    }


def first_date(text):
    date = DATE.search(text)
    return date[0] if date else None


def final_tabs(data, lot_number, lot_id):
    section = BeautifulSoup(data, "html.parser").select_one(f"div#lot-{lot_number}")
    tabs = []
    if section:
        for link in section.select("a[aria-controls][onclick]"):
            if not RESULT.search(link.get_text(" ")):
                continue
            pattern = rf"appendContent\(\s*{lot_id},\s*'([a-z_]+)',\s*1,\s*false,\s*'([a-zA-Z0-9_-]*)'\s*\)"
            match = re.fullmatch(pattern, link["onclick"].strip())
            if match:
                tabs.append({"lot_id": lot_id, "type": match[1], "page": "1", "lotStage": match[2]})
    return tabs


def final_files(data, procedure):
    fragment = json.loads(data)["html"]
    soup = BeautifulSoup(fragment, "html.parser")
    files = {}
    for link in soup.select('.protocol-form-container a[href*="/protocol/pdf/"]'):
        scope = link.find_parent(class_="protocol-form-container")
        try:
            url = public_url(link["href"], "pdf", procedure)
        except ValueError:
            continue
        files[url] = scope
    return files


def html_outcome(scope):
    """Читать только таблицу результатов, где отметка и имя находятся в одной строке."""
    flags = scope.select('[class$="_enter_contract_one_participant"] .checkbox-label')
    if any(compact(flag.get_text(" ")).casefold() == "да" for flag in flags):
        return []
    outcomes = []
    for status in scope.select('[class$="_winners"] .winner-place-text'):
        if not re.fullmatch(r"Признан[а]?\s+победител\w+", compact(status.get_text(" ")), re.I):
            continue
        cells = status.find_parent("tr").find_all("td", recursive=False)
        if not cells:
            continue
        participant = compact(cells[0].get_text(" "))
        company = re.search(r"Краткое наименование\s+" + COMPANY, participant, re.I)
        if company:
            item = named_decision(company, "winner", None, "html")
            inn = re.search(r"\bИНН\s+(\d{10})\b", participant)
            outcomes.append((Decision("winner", item.name, f"{item.name}. Признан победителем", method="html"),
                             inn[1] if inn else None))
        elif re.search(r"порядковый номер участника\s+\d+|участник\s+№\s*\d+", participant, re.I):
            outcomes.append((Decision("anonymous_result", evidence=participant[:160], method="html"), None))
    return outcomes


def interpret_final(pages, scope, number, lot):
    if not re.search(rf"(?<!\d){number}\s*[-–]\s*{lot}(?!\d)", pages[0][0][:750]):
        return Decision("needs_review", reason="В заголовке PDF не подтверждена пара процедуры и лота"), None
    read = interpret(pages, (number,), lot)
    if read.kind in {"winner", "sole_supplier"}:
        for index, (text, method) in enumerate(pages, 1):
            direct = SOLE_DECISION.search(text)
            if direct:
                return named_decision(direct, "sole_supplier", index, method), None
            checkbox = SOLE_CHECKBOX.search(text)
            explicit = NAMED_DECISION.search(text, checkbox.end()) if checkbox else None
            if explicit and re.fullmatch(r"\s+Решение\s+", text[checkbox.end():explicit.start()], re.I):
                item = named_decision(explicit, "sole_supplier", index, method)
                return Decision(item.kind, item.name, text[checkbox.start():explicit.end()], index, method), None
    if read.kind == "sole_supplier":
        return read, None
    official = html_outcome(scope)
    if len(official) == 1 and read.kind in {"winner", "needs_review", "anonymous_result"}:
        outcome, inn = official[0]
        if read.name and outcome.name and read.name.casefold() != outcome.name.casefold():
            return Decision("needs_review", reason="Имена в PDF и таблице результатов расходятся"), None
        if not read.name or outcome.name:
            return outcome, inn
    if len(official) > 1:
        return Decision("needs_review", reason="Таблица содержит несколько отмеченных победителей"), None
    if read.kind == "needs_review":
        for index, (text, method) in enumerate(pages, 1):
            negative = re.search(r"нет допущенных участников|все заявки на участие (?:в закупке )?отклонены|"
                                 r"не поступило (?:ни одной )?заявк\w*|заявок не поступило", text, re.I)
            if negative:
                return Decision("no_award", evidence=negative[0], page=index, method=method), None
    return read, None


async def checked_read(access, url, kind, *, procedure=None, form=None):
    # POST используется только для чтения публичной вкладки, параметры взяты из её открытого HTML.
    if (kind == "feed") != (form is not None):
        raise ValueError("Параметры запроса чтения допускаются только для публичной вкладки итогов")
    return await access.read_public(
        public_url(url, kind, procedure), read_form=form, limit=FILE_LIMIT if kind == "pdf" else 2 * 1024 * 1024,
        redirect=lambda target: public_url(target, kind, procedure),
    )


async def check_lot(access, url, terms, use_ocr):
    row = {"url": url, "result": "needs_review", "name": None, "protocol": None, "issues": []}
    try:
        html, final_url = await checked_read(access, url, "card")
        row.update(card_details(html, final_url), url=final_url)
        if (row["section"] not in {"Коммерческие закупки", "Коммерческие процедуры"}
                or not matches(row["title"], terms)
                or PRICE_REQUEST.search(row["procedure_type"] + " " + row["title"])):
            row["result"] = "filtered_out"
            return row
        if not FINISHED.search(row["status"]):
            row["result"] = "not_completed"
            return row
        files = {}
        if row["protocol_list"]:
            procedure = row["procedure"]
            html, _ = await checked_read(access, row["protocol_list"], "list", procedure=procedure)
            tabs = final_tabs(html, row["lot_number"], row["lot_id"])
            if len(tabs) > 2:
                raise ValueError("У лота несколько типов итоговых протоколов")
            for form in tabs:
                fragment, _ = await checked_read(access, "/v2/trades/protocol/ajax/get-protocols/public/" + procedure,
                                                  "feed", procedure=procedure, form=form)
                files.update(final_files(fragment, procedure))
        if not files:
            row["result"] = "no_public_protocol"
            return row
        if len(files) != 1:
            raise ValueError("Опубликовано несколько итоговых PDF для лота")
        (url, scope), = files.items()
        row["protocol"] = url
        row["decision_date"] = first_date(value(scope, "date_publication"))
        pdf, _ = await checked_read(access, url, "pdf", procedure=row["procedure"])
        if not pdf.startswith(b"%PDF-"):
            raise ValueError("Ссылка вернула ответ без открытого PDF")
        pages = await asyncio.to_thread(pdf_text, pdf, use_ocr)
        decision, inn = interpret_final(pages, scope, row["number"], row["lot_number"])
        row.update(result=decision.kind, name=decision.name, inn=inn, evidence=decision.evidence,
                   evidence_page=decision.page, evidence_method=decision.method)
        if decision.reason:
            row["issues"].append(decision.reason)
    except (AccessDenied, httpx.HTTPError, ValueError, OSError, TypeError, KeyError) as exc:
        row["issues"].append(str(exc))
    return row


async def collect(urls, snapshots, queries, terms, limit, ocr):
    access = Access({HOST, "fabrikant.ru"})
    try:
        sources = []
        candidates = []
        for path in snapshots:
            with path.open("rb") as stream:
                data = stream.read(FILE_LIMIT + 1)
            if len(data) > FILE_LIMIT:
                raise ValueError(f"Снимок превышает 12 МиБ: {path}")
            found, cards = search_cards(data, terms)
            candidates.append(found)
            sources.append({"file": str(path), "cards": cards, "matches": len(found)})
        for query in queries:
            params = urlencode({"charset": "utf-8", "page_number": 1, "page_limit": 20, "query": query,
                                "section_ids[]": 2, "statuses[]": 4})
            url = BASE + "/procedure/search?" + params
            try:
                data, _ = await access.read_public(url, limit=2 * 1024 * 1024)
                found, cards = search_cards(data, terms)
                sources.append({"url": url, "cards": cards, "matches": len(found)})
                candidates.append(found)
            except (AccessDenied, httpx.HTTPError, ValueError) as exc:
                sources.append({"url": url, "issue": str(exc)})
        urls = list(dict.fromkeys([*urls, *(u for group in zip_longest(*candidates) for u in group if u)]))
        lots = [await check_lot(access, url, terms, ocr) for url in urls[:limit]]
        return {"source": "Фабрикант", "checked_at": now(), "query": queries, "search": sources,
                "candidate_count": len(urls), "limit": limit, "lots": lots}
    finally:
        await access.close()


def run(args, parser):
    queries = tuple(dict.fromkeys(compact(term) for term in (args.query or ())))
    if not queries and not args.lot_url and not args.search_html:
        queries = DEFAULT_QUERIES
    if len(queries) > 5 or any(not re.match(r"\w", q) or len(q) > 120 for q in queries):
        parser.error("Укажите до пяти поисковых фраз длиной до 120 символов")
    if args.limit > 12:
        parser.error("Для пилота Фабриканта лимит составляет 12 карточек")
    terms = tuple(dict.fromkeys((*LIGHTING, *(q.casefold().replace("ё", "е") for q in queries))))
    try:
        urls = [public_url(url, "card") for url in args.lot_url]
        report = asyncio.run(collect(urls, args.search_html, queries, terms, args.limit, not args.no_ocr))
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    path = args.output or Path("data/processed/tender_intelligence/fabrikant.json")
    write_json(path, report)
    named = sum(bool(row["name"]) for row in report["lots"])
    print(f"Фабрикант: проверено {len(report['lots'])}, именных итогов {named}. {path}")
    return int(not report["lots"] and any("issue" in item for item in report["search"]))
