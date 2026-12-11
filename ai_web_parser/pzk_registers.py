"""Публичные извещения ЕИС и РТС-тендера и проверка их происхождения."""

import re
from datetime import datetime
from itertools import zip_longest
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

from bs4 import BeautifulSoup

from .access import canonical_url
from .content import compact
from .pzk_documents import excerpt
from .pzk_sources import (ELECTRICAL, FETCH_ERRORS, HTML_LIMIT, MSK, QUERY, REGION, SOURCES,
                          Attachment, Lot)

EIS = "https://zakupki.gov.ru"
INDEX = "https://tendik.ru"
MIRROR = "https://tenderdata.net"
REG_NO = r"(?:\d{19}|\d{11})"
RTS_CARD = r"/malye-zakupki/rts-(?:corp-)?\d{4,12}"
RTS = re.compile(r"\bртс[\s\-‐–—]*(?:тендер|маркет)\b", re.I)
DATE = r"\d{2}\.\d{2}\.\d{4}\s+\d{2}:\d{2}"
CLOSED = re.compile(r"отменен|отменён|снят[ао]? с площадки|закупка заверш|при[её]м\s+\w+\s+заверш", re.I)
RESTRICTED = re.compile(r"по\s+(?:итогам|результатам)\s+предварительного отбора|закрыт\w+\s+(?:конкурс|аукцион|запрос)", re.I)
PROJECT = re.compile(r"(?:по адресу|адрес объекта|место поставки|место выполнения работ)\s*[:–—]?\s*"
                     r"((?:(?:г\.|город)\s*)?москва\b[^;]{0,100}|московская\s+обл(?:асть)?\b[^;]{0,100})", re.I)
MOSCOW_CITY = re.compile(r"\bг\.\s*москва\b[^;]{0,85}", re.I)
ADDRESS_PENDING = re.compile(r"^(?:в соответствии|согласно|см\.|по заявкам|не указано|не определено)\b", re.I)
CABLE_WORK = re.compile(r"\b(?:кл|ртп|ктп|ктпн|лэп|влз|бктп)[\s\-–]*\d|кабел\w*\s+лини", re.I)
SUPPLY = re.compile(r"электроснабж|электромонтаж|электроматериал|электротехническ", re.I)


def tags(node):
    return compact(node.get_text(" ")) if node else ""


def measure_date(value):
    match = re.search(DATE, value)
    return datetime.strptime(compact(match[0]), "%d.%m.%Y %H:%M").replace(tzinfo=MSK) if match else None


def official_eis(url):
    p = urlsplit(canonical_url(url))
    if p.scheme != "https" or p.hostname not in {"zakupki.gov.ru", "www.zakupki.gov.ru"}:
        return None
    if not re.fullmatch(r"/epz/order/notice/(?:[A-Za-z0-9-]+/)*[A-Za-z0-9-]+\.html", p.path):
        return None
    params = parse_qs(p.query)
    number = (params.get("regNumber") or [""])[0]
    return (p.geturl(), number) if re.fullmatch(REG_NO, number) else None


def register_file(url, source):
    p = urlsplit(canonical_url(url))
    if p.scheme != "https" or p.hostname not in SOURCES[source] - {"tendik.ru", "tenderdata.net"}:
        raise ValueError("Вложение находится за пределами проверяемых площадок")
    params = parse_qs(p.query)
    if p.hostname in {"zakupki.gov.ru", "www.zakupki.gov.ru"} and re.fullmatch(
        r"/(?:44fz|223)/filestore/public/1\.0/download/(?:priz|fz223)/file\.html", p.path
    ) and set(params) == {"uid"} and re.fullmatch(r"[A-Fa-f0-9-]{24,48}", params["uid"][0]):
        return p.geturl()
    if p.hostname.endswith(".rts-tender.ru") and re.search(r"/(?:FileDownload|DownloadFile|GetFile)\.ashx$", p.path, re.I):
        return p.geturl()
    raise ValueError("Не распознан публичный адрес приложения ЕИС или РТС-тендера")


def importance(text):
    if excerpt(text) or re.search(r"\bпзк\b", text, re.I):
        return 4
    if CABLE_WORK.search(text):
        return 3
    if SUPPLY.search(text):
        return 2
    return int(bool(ELECTRICAL.search(text)))


async def listing(access, url, cache, parser):
    if url not in cache:
        try:
            data, _ = await access.read_public(url, limit=HTML_LIMIT)
            cache[url] = parser(BeautifulSoup(data, "html.parser"))
        except FETCH_ERRORS as exc:
            cache[url] = str(exc)
    return cache[url]


def eis_listing(soup):
    results = soup.select(".search-registry-entry-block")
    if not results and not soup.select_one(".search-results__total, .search-results__empty"):
        raise ValueError("Не распознана открытая выдача ЕИС")
    rows = {}
    for row in results:
        for link in row.select('a[href*="regNumber="]'):
            if official := official_eis(urljoin(EIS, link["href"])):
                rows[official[1]] = importance(tags(row))
                break
    return rows


def tendik_listing(soup):
    if not soup.select_one("h1"):
        raise ValueError("Не распознана отраслевая выдача извещений")
    rows = {}
    for link in soup.select('a[href^="/tender/eis/"] , a[href^="/tender/eis223/"]'):
        number = link["href"].rsplit("/", 1)[-1]
        if re.fullmatch(REG_NO, number) and (rank := importance(tags(link))):
            rows[number] = rank
    return rows


def small_listing(soup):
    if not soup.select_one('form[action="/malye-zakupki"]'):
        raise ValueError("Не распознана выдача малых закупок")
    return {link["href"]: importance(tags(link)) for link in soup.select('main a[href^="/malye-zakupki/rts-"]')
            if re.fullmatch(RTS_CARD, link["href"])}


def record_search(journal, url, result):
    journal.append({"url": url, **({"issue": result} if isinstance(result, str) else {"cards": len(result)})})


async def eis_search(access, pages, cache, *, direct):
    journal, candidates = [], {}
    if direct:
        for query in QUERY:
            for page in range(1, pages + 1):
                query_string = urlencode({"searchString": query, "morphology": "on", "af": "on", "fz44": "on",
                                          "fz223": "on", "pageNumber": page, "recordsPerPage": "_10"})
                url = EIS + "/epz/order/extendedsearch/results.html?" + query_string
                result = await listing(access, url, cache, eis_listing)
                record_search(journal, url, result)
                if isinstance(result, str):
                    break
                candidates.update(result)
                if len(result) < 10:
                    break
            if isinstance(result, str):
                break

    groups = []
    for category in ("energy", "construction"):
        for region in (77, 50):
            url = f"{INDEX}/tendery/{category}/{region}"
            result = await listing(access, url, cache, tendik_listing)
            record_search(journal, url, result)
            if not isinstance(result, str):
                groups.append(result)
    for group in zip_longest(*groups):
        for number in filter(None, group):
            candidates[number] = max(candidates.get(number, 0), *(g.get(number, 0) for g in groups))
    urls = [f"{MIRROR}/notice/{number}" for number in sorted(candidates, key=candidates.get, reverse=True)]
    return urls, journal


async def rts_search(access, pages, cache):
    journal, groups = [], []
    for query in ("ПЗК", "плита закрытия кабеля", "плита защиты кабеля", "электроснабжение", "электроматериалы", "кабель"):
        for region in (77, 50):
            for page in range(1, pages + 1):
                url = MIRROR + "/malye-zakupki?" + urlencode({"q": query, "region": region, "page": page})
                result = await listing(access, url, cache, small_listing)
                record_search(journal, url, result)
                if isinstance(result, str):
                    break
                groups.append(result)
                if not result:
                    break
    small = dict.fromkeys(path for group in zip_longest(*groups) for path in group if path)
    small = sorted(small, key=lambda path: max(group.get(path, 0) for group in groups), reverse=True)
    regulated, discovery = await eis_search(access, pages, cache, direct=False)
    return [u for group in zip_longest((MIRROR + path for path in small), regulated) for u in group if u], journal + discovery


def field_rows(main):
    field = {}
    for row in main.select("table tr"):
        cells = row.find_all("td", recursive=False)
        if len(cells) >= 2:
            field.setdefault(tags(cells[0]).casefold(), cells[1])
    return field


def place_values(fields, title):
    node = next((fields[key] for key in ("место поставки", "места поставки", "место выполнения работ") if key in fields), None)
    if node:
        for line in node.find_all("br"):
            line.replace_with("\n")
        for block in node.find_all(["div", "li", "p"], recursive=False):
            block.insert_before("\n")
        lines = (compact(line) for line in node.get_text(" ").splitlines())
        confirmed = tuple(value for value in lines
                          if value not in {"", "—", "-"} and not ADDRESS_PENDING.search(value))
        if confirmed:
            return confirmed
    title_places = tuple(dict.fromkeys(m[1].strip() for m in PROJECT.finditer(title)))
    if not title_places and (city := MOSCOW_CITY.search(title)):
        return (city[0].strip(),)
    return title_places


def position_rows(main):
    heading = next((h for h in main.select("h2") if tags(h).startswith("Позиции")), None)
    table = heading.parent.select_one("table") if heading else None
    if table is None:
        return []
    return [(f"позиция {tags(cells[0])}", f"{tags(cells[1])} {tags(cells[2])}", None)
            for row in table.select("tr") if len(cells := row.find_all("td", recursive=False)) >= 3
            and tags(cells[0]).isdigit()]


def register_card(data, url, source, now):
    main = BeautifulSoup(data, "html.parser").select_one("main")
    if not main or not (title := tags(main.h1)):
        raise ValueError("Не распознана публичная карточка закупки")
    fields = field_rows(main)
    path = urlsplit(url).path
    small = bool(re.fullmatch(RTS_CARD, path))
    notes = []
    verified = True
    official = None
    if small:
        number = tags(fields.get("номер на площадке"))
        if not number.isdigit() or not path.endswith("-" + number):
            raise ValueError("Номер малой закупки не совпадает с карточкой")
        platform = tags(fields.get("площадка"))
        status = tags(fields.get("статус"))
        time_range = tags(fields.get("приём предложений") or fields.get("прием предложений"))
        start = measure_date(time_range.partition(" до ")[0])
        deadline = measure_date(time_range.partition(" до ")[2])
        customer = re.split(r"\s+ИНН\b", tags(fields.get("заказчик")), maxsplit=1)[0]
        for link in main.select('a[href^="https://"]'):
            if urlsplit(link["href"]).hostname in SOURCES["rts"] - SOURCES["eis"]:
                official = link["href"]
                break
        if not RTS.search(platform) or not re.fullmatch(r"ид[её]т при[её]м (?:заявок|предложений)", status, re.I):
            return []
        lot_number, registry = 1, None
        document_key = path.rsplit("/", 1)[-1]
    else:
        number = path.rsplit("/", 1)[-1]
        if not re.fullmatch(REG_NO, number):
            raise ValueError("Адрес не содержит реестровый номер ЕИС")
        for link in main.select('a[href*="regNumber="]'):
            if (official_link := official_eis(link["href"])) and official_link[1] == number:
                official = official_link[0]
                break
        if not official:
            raise ValueError("Зеркало не содержит ссылку на ожидаемое извещение ЕИС")
        platform = tags(fields.get("электронная площадка"))
        if not platform:
            website = main.select_one('.card .note a[href^="https://"]')
            if website and "площадка" in tags(website.parent).casefold():
                platform = tags(website)
        if source == "rts" and not RTS.search(platform):
            return []
        label = main.select_one("h1 + .sub")
        summary = tags(label)
        status = next((tags(x) for x in main.select("h1 ~ p.f .badge") if tags(x)), "")
        start = measure_date(tags(fields.get("начало подачи заявок")))
        deadline = measure_date(tags(fields.get("окончание подачи заявок")))
        if not deadline and (text := re.search(rf"заявки\s+до\s+({DATE})", summary, re.I)):
            deadline = measure_date(text[1])
        if CLOSED.search(status + " " + summary) or (status and status.casefold() != "подача заявок"):
            return []
        if not status and start is None:
            notes.append("Зеркало не показывает действующий этап подачи заявок")
            verified = False
        if RESTRICTED.search(summary):
            notes.append("Участие требует предварительного отбора или приглашения")
            verified = False
        status = status or "Подача заявок по срокам извещения"
        customer = tags(main.select_one('.card a[href^="/customer/"]'))
        lot_number, registry, document_key = (1 if len(number) == 19 else None), number, number

    if start and start > now:
        return []
    places = place_values(fields, title)
    positions = position_rows(main)
    documents = []
    for link in main.select('a[href*="/filestore/"], a[href*="DownloadFile.ashx"]'):
        try:
            file_url = register_file(urljoin(url, link["href"]), source)
        except ValueError:
            continue
        if name := tags(link):
            documents.append(Attachment(name, file_url, True))
    if not documents:
        notes.append("В открытой копии нет ссылок на файлы ТЗ и ведомостей")
    return [Lot(url, number, lot_number, title, customer or None, status, deadline, places, positions,
                documents, registry_number=registry, official_url=official, platform=platform,
                document_key=document_key, issues=notes, open_verified=verified)]
