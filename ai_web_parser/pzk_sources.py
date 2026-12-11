"""Публичные карточки Фабриканта и S.Tender для поиска ПЗК."""

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from itertools import zip_longest
from pathlib import Path, PurePosixPath
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

from . import fabrikant
from .access import AccessDenied, canonical_url
from .content import compact
from .pzk_documents import FORMATS, excerpt

MSK = timezone(timedelta(hours=3))
HTML_LIMIT = 2 * 1024 * 1024
FETCH_ERRORS = (AccessDenied, httpx.HTTPError, ValueError, OSError)
SAMOLET = "https://partner.samolet.ru"
SAMOLET_FEED = SAMOLET + "/api/tender/tenders/"
SOURCES = {"fabrikant": {fabrikant.HOST, "fabrikant.ru", "storage.fabrikant.ru"},
           "samolet": {"partner.samolet.ru"},
           "eis": {"zakupki.gov.ru", "www.zakupki.gov.ru", "tendik.ru", "tenderdata.net"},
           "rts": {"zakupki.gov.ru", "www.zakupki.gov.ru", "tendik.ru", "tenderdata.net",
                   "223.rts-tender.ru", "market-lk.rts-tender.ru", "corp.rts-tender.ru"}}
QUERY = ("ПЗК", "плита закрытия кабеля", "плита защиты кабеля", "кабель",
         "электроснабжение", "электроматериалы")
ELECTRICAL = re.compile(r"кабел|электроснаб|электромонтаж|электроматериал|электрическ\w*\s+сет|\bпзк\b", re.I)
REGION = re.compile(r"\bмосква\b|\bмосковская\s+обл(?:асть)?\b|\bобл(?:асть)?\.?\s+московская\b"
                    r"|\bмосковский регион\b", re.I)
FAB_OPEN = re.compile(r"^при[её]м заявок$", re.I)
SAMOLET_OPEN = {"CONFIRM_PARTICIPATION": "Подтверждение участия",
                "ACCEPT_PROPOSALS": "Приём предложений"}
SAMOLET_REGIONS = {49: "Москва", 14: "Московская область"}
SAMOLET_CATEGORIES = {881, 882, 980, 1217, 1442}


@dataclass(frozen=True)
class Attachment:
    name: str
    url: str
    for_lot: bool
    local_path: Path | None = None


@dataclass
class Lot:
    url: str
    number: str
    lot_number: int | None
    title: str
    organizer: str | None
    status: str
    deadline: datetime | None
    places: tuple[str, ...]
    positions: list[tuple[str, str, str | None]]
    attachments: list[Attachment]
    docs_url: str | None = None
    registry_number: str | None = None
    official_url: str | None = None
    platform: str | None = None
    document_key: str | None = None
    issues: list[str] = field(default_factory=list)
    open_verified: bool = True


def fab_search_results(data):
    soup = BeautifulSoup(data, "html.parser")
    cards = soup.select("div.border-border.relative.p-4")
    if not cards and not soup.title:
        raise ValueError("Не распознана открытая выдача Фабриканта")
    urls = []
    for card in cards:
        link = card.select_one('a[href*="/v2/trades/procedure/"]')
        text = compact(card.get_text(" "))
        if (link and re.search(r"При[её]м заявок", text, re.I)
                and not fabrikant.PRICE_REQUEST.search(text[:100])):
            try:
                urls.append(fabrikant.public_url(link["href"], "card"))
            except ValueError:
                continue
    return urls, len(cards)


async def fab_search(access, pages):
    search, groups = [], []
    for query in QUERY:
        urls = []
        for page in range(1, pages + 1):
            params = urlencode({"query": query, "page_number": page, "page_limit": 20,
                                "section_ids[]": 2, "statuses[]": 1})
            url = fabrikant.BASE + "/procedure/search?" + params
            try:
                data, _ = await access.read_public(url, limit=HTML_LIMIT)
                found, count = fab_search_results(data)
                urls.extend(found)
                search.append({"url": url, "cards": count, "candidates": len(found)})
                if count < 20:
                    break
            except FETCH_ERRORS as exc:
                search.append({"url": url, "issue": str(exc)})
                break
        groups.append(urls)
    return list(dict.fromkeys(url for group in zip_longest(*groups) for url in group if url)), search


def fab_card(data, url):
    detail = fabrikant.card_details(data, url)
    soup = BeautifulSoup(data, "html.parser")
    header = soup.find(id=detail["lot_id"])
    status = detail["status"]
    if not FAB_OPEN.fullmatch(status) or fabrikant.PRICE_REQUEST.search(detail["procedure_type"]):
        return []
    mode = fabrikant.value(soup, "procedure_purchase_mode").casefold()
    if mode and mode != "открытая форма":
        return []
    date_text = fabrikant.value(header.parent, "proposal_date_stop")
    match = re.search(r"\d{2}\.\d{2}\.\d{4}\s+\d{2}:\d{2}", date_text)
    deadline = datetime.strptime(compact(match[0]), "%d.%m.%Y %H:%M").replace(tzinfo=MSK) if match else None
    rows = []
    places = []
    for table in header.parent.select("table"):
        headings = table.select("tr th")
        if len(headings) < 3 or "Место поставки" not in headings[2].get_text(" "):
            continue
        for row in table.select("tr"):
            cells = row.find_all("td", recursive=False)
            if len(cells) < 3:
                continue
            title = compact(cells[1].get_text(" ").split("Номенклатура по классификатору", 1)[0])
            place = compact(cells[2].get_text(" "))
            places.append(place)
            rows.append((f"позиция {compact(cells[0].get_text(' '))}", title, place))
    procedure = detail["procedure"]
    docs_url = f"{fabrikant.BASE}/v2/trades/procedure/documentation/{procedure}"
    return [Lot(url, detail["number"], detail["lot_number"], detail["title"], detail["organizer"],
                status, deadline, tuple(dict.fromkeys(places)), rows, [], docs_url)]


def fab_document_url(url, procedure):
    p = urlsplit(canonical_url(url))
    if p.scheme != "https" or p.hostname not in SOURCES["fabrikant"]:
        raise ValueError("Вложение Фабриканта за пределами разрешённых адресов")
    if p.hostname == "storage.fabrikant.ru":
        if p.path.startswith("/s2/public/"):
            return p.geturl()
    elif re.fullmatch(rf"/v2/trades/procedure/documentation/download/single/{procedure}/{fabrikant.ID}", p.path):
        params = parse_qs(p.query)
        if set(params) == {"tab", "type", "page"} and all(len(values) == 1 for values in params.values()):
            if re.fullmatch(r"proc|lot\d+", params["tab"][0]) and all(
                params[key][0].isdigit() for key in ("type", "page")
            ):
                return p.geturl()
    raise ValueError("Не распознан публичный адрес приложения Фабриканта")


def fab_attachments(data, lot):
    soup = BeautifulSoup(data, "html.parser")
    tabs = soup.select('.tab-pane[id^="lot"]')
    if not tabs and not soup.select_one(".tab-pane#proc"):
        raise ValueError("Вкладки открытой документации не найдены")
    documents = []
    for tab in soup.select(f".tab-pane#proc, .tab-pane#lot{lot.lot_number}"):
        for row in tab.select("tr[data-fileidc]"):
            link = row.select_one("a.download[href]")
            cell = row.select_one(".procedure-document-file")
            if link and cell:
                url = urljoin(lot.docs_url, link["href"])
                documents.append(Attachment(cell.get_text(" ", strip=True), url,
                                            tab["id"] != "proc" or len(tabs) == 1))
    return documents


def read_json(data):
    try:
        result = json.loads(data)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("S.Tender не вернул открытые данные закупки") from exc
    if not isinstance(result, dict):
        raise ValueError("Неизвестный формат ответа S.Tender")
    return result


def samolet_relevance(row):
    name = row.get("name") or ""
    if excerpt(name) or re.search(r"\bпзк\b", name, re.I):
        return 2
    ids = {x.get("id") for x in row.get("specializations", []) if isinstance(x, dict)}
    ids.add((row.get("mainSpecialization") or {}).get("id"))
    return int(bool(ids & SAMOLET_CATEGORIES or ELECTRICAL.search(name)))


async def samolet_search(access, pages):
    search, ids = [], {}
    for state in SAMOLET_OPEN:
        for page in range(1, pages + 1):
            url = SAMOLET_FEED + "?" + urlencode({"state": state, "page": page, "limit": 30})
            try:
                data, _ = await access.read_public(url, limit=HTML_LIMIT)
                result = read_json(data)
                rows = result.get("results")
                if not isinstance(rows, list):
                    raise ValueError("В витрине S.Tender отсутствует список закупок")
                found = 0
                for row in rows:
                    if row.get("state") != state or row.get("access") != "PUBLIC":
                        continue
                    regions = [p.get("regionId") for p in row.get("projects", [])] or row.get("regions", [])
                    if regions and not set(regions).intersection(SAMOLET_REGIONS):
                        continue
                    if type(row.get("id")) is int and (rank := samolet_relevance(row)):
                        ids[row["id"]] = rank
                        found += 1
                search.append({"url": url, "cards": len(rows), "candidates": found})
                if not result.get("next"):
                    break
            except FETCH_ERRORS as exc:
                search.append({"url": url, "issue": str(exc)})
                break
    return sorted(ids, key=ids.get, reverse=True), search


def samolet_file(url):
    p = urlsplit(canonical_url(urljoin(SAMOLET, url)))
    public_file = (r"/spartner/(?:tenders|uploader)/fileserializer/[0-9a-f]+/[0-9a-f]+/[0-9a-f]+/[^/]+"
                   r"|/1cbit/[^/]+\.(?:pdf|docx|xlsx)")
    if (p.scheme != "https" or p.netloc != "partner.samolet.ru" or p.query
            or not re.fullmatch(public_file, p.path, re.I)):
        raise ValueError("Не распознан публичный адрес приложения S.Tender")
    return p.geturl()


def samolet_attachments(record, for_lot):
    for key in ("designSpecification", "planningDocumentation", "additionalDocumentation", "draftOfContract"):
        for doc in record.get(key) or []:
            if doc.get("document") and (name := doc.get("name") or doc.get("originalFilename")):
                path_suffix = PurePosixPath(urlsplit(doc["document"]).path).suffix.casefold()
                if PurePosixPath(name).suffix.casefold() not in FORMATS and path_suffix in FORMATS:
                    name += path_suffix
                yield Attachment(name, doc["document"], for_lot)


def samolet_positions(lot):
    for item in lot.get("materials") or []:
        name = " ".join(str(item.get(k) or "") for k in ("materialName", "specs", "volume", "unit"))
        yield f"материал {item.get('fullOrderPrefix') or item.get('order')}", name, None
    for group in lot.get("workGroups") or []:
        for item in group.get("workKinds") or []:
            name = " ".join(str(item.get(k) or "") for k in ("kindName", "volume", "unit"))
            yield f"работа {item.get('fullOrderPrefix') or item.get('order')}", name, None


def samolet_card(data, candidate):
    doc = read_json(data)
    if doc.get("id") != candidate or "lots" not in doc:
        raise ValueError("S.Tender не вернул карточку ожидаемой закупки")
    if doc.get("access") != "PUBLIC" or (status := doc.get("state")) not in SAMOLET_OPEN:
        return []
    deadlines = [datetime.fromisoformat(doc[key]) for key in ("confirmationEndDt", "offersEndDt") if doc.get(key)]
    if any(deadline.tzinfo is None for deadline in deadlines):
        raise ValueError("В сроке S.Tender отсутствует часовой пояс")
    deadline = min(deadlines).astimezone(MSK) if deadlines else None
    lots = doc.get("lots") or []
    common = list(samolet_attachments(doc, len(lots) == 1))
    projects = doc.get("projects") or []
    if projects:
        places = tuple(f"{SAMOLET_REGIONS.get(p.get('regionId'), 'Регион ' + str(p.get('regionId')))} — {p['name']}"
                       for p in projects)
    else:
        places = tuple(region["name"] for region in doc.get("regions") or [])
    customer = next((company.get("name") for company in doc.get("authorities") or []), None)
    url = f"{SAMOLET}/tenders/{candidate}"
    return [Lot(url, doc["shortName"], item["order"], item.get("name") or doc["name"], customer,
                SAMOLET_OPEN[status], deadline, places, list(samolet_positions(item)),
                [*samolet_attachments(item, True), *common]) for item in lots]
