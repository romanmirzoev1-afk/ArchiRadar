"""Поиск заключённых контрактов 44-ФЗ в публичной ЕИС без языковой модели."""

import argparse
import asyncio
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from time import monotonic
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

from bs4 import BeautifulSoup
from playwright.async_api import Error as BrowserError, async_playwright
from protego import Protego

from .access import Access, AccessDenied
from .core import now, write_json

ORIGIN = "https://zakupki.gov.ru"
SEARCH = ORIGIN + "/epz/contract/search/results.html"
CARD_PATH = "/epz/contract/contractCard/common-info.html"
STAGES = ("Исполнение", "Исполнение завершено", "Исполнение прекращено", "Аннулировано")
DEFAULT_REPORT = Path("data/processed/tender_intelligence/contracts.json")


def text(node):
    return " ".join(node.stripped_strings) if node else ""


def query_params(args):
    params = {"fz44": "on", "contractDateFrom": args.start.strftime("%d.%m.%Y"),
              "contractDateTo": args.end.strftime("%d.%m.%Y"), "recordsPerPage": "_10"}
    for key, value in (("searchString", args.query), ("contractPriceFrom", args.min_price),
                       ("contractPriceTo", args.max_price), ("customerPlace", args.region),
                       ("contractInputNameContractNumber", args.number)):
        if value is not None and value != "":
            params[key] = str(value)
    if args.stage:
        index = STAGES.index(args.stage)
        params.update({f"contractStageList_{index}": "on", "contractStageList": str(index)})
    return params


def read_listing(html, params):
    soup = BeautifulSoup(html, "html.parser")
    if not soup.select_one("#quickSearchForm_header, [name=contractDateFrom]"):
        raise ValueError("ЕИС не вернула форму поиска. " + text(soup.title))
    for name, value in params.items():
        if name in {"fz44", "recordsPerPage"} or name.startswith("contractStageList_"):
            continue
        if name == "customerPlace":
            region = soup.find("li", id=f"customerPlace_{value}")
            if not text(region):
                raise ValueError(f"ЕИС не распознала фильтр региона {value}")
            continue
        field = soup.find(attrs={"name": name})
        if field is None or field.get("value", "").replace("\xa0", " ").strip() != value:
            raise ValueError(f"Форма ЕИС не подтвердила фильтр {name}")
    start = datetime.strptime(params["contractDateFrom"], "%d.%m.%Y").date()
    end = datetime.strptime(params["contractDateTo"], "%d.%m.%Y").date()
    rows = []
    for box in soup.select(".search-registry-entry-block"):
        link = box.select_one(".registry-entry__header-mid__number a[href]")
        if not link:
            raise ValueError("Не найден реестровый номер")
        url = urljoin(ORIGIN, link["href"])
        parts = urlsplit(url)
        number = text(link).removeprefix("№").strip()
        if (parts.scheme != "https" or parts.netloc != "zakupki.gov.ru" or parts.path != CARD_PATH
                or not re.fullmatch(r"\d{19}", number)
                or parse_qs(parts.query).get("reestrNumber") != [number]):
            raise ValueError("Некорректная ссылка на контракт")
        signed = next((el.find_next_sibling() for el in box.select(".data-block__title")
                       if text(el) == "Заключение контракта"), None)
        signed_date = datetime.strptime(text(signed), "%d.%m.%Y").date()
        if not start <= signed_date <= end:
            raise ValueError("Дата заключения за пределами запроса")
        stage = text(box.select_one(".registry-entry__header-mid__title"))
        if "contractStageList" in params and stage != STAGES[int(params["contractStageList"])]:
            raise ValueError("Статус контракта не совпадает с фильтром")
        price = text(box.select_one(".price-block__value"))
        if "contractPriceFrom" in params or "contractPriceTo" in params:
            rubles = re.fullmatch(r"([\d\s]+(?:,\d+)?)\s*₽", price)
            if not rubles:
                raise ValueError("Не удалось подтвердить цену в рублях")
            value = Decimal("".join(rubles[1].split()).replace(",", "."))
            if ("contractPriceFrom" in params and value < Decimal(params["contractPriceFrom"])
                    or "contractPriceTo" in params and value > Decimal(params["contractPriceTo"])):
                raise ValueError("Цена контракта за пределами запроса")
        rows.append(dict(number=number, url=url, signed=signed_date.isoformat(), stage=stage,
                         customer=text(box.select_one(".registry-entry__body-href")),
                         item=text(box.select_one(".lots-wrap-content__body__val")),
                         price=price))
    if not rows and not re.search(r"поиск.{0,30}не найден|ничего не найден|\b0 записей\b",
                                  soup.get_text(" ", strip=True), re.I):
        raise ValueError("Не удалось распознать результаты поиска")
    return rows, bool(soup.select_one("a.paginator-button-next"))


def details(html):
    soup = BeautifulSoup(html, "html.parser")
    fields = {text(el): text(el.find_next_sibling()) for el in soup.select(".section__title")}
    if not fields:
        raise ValueError("ЕИС не вернула реквизиты карточки")
    heading = soup.find(lambda el: el.name == "h2" and "Информация о поставщиках" in text(el))
    table = heading.parent.find("table") if heading else None
    suppliers = []
    for tr in table.select("tr") if table else ():
        cell = tr.find("td")
        if not cell:
            continue
        name, _, ids = text(cell).partition("ИНН")
        inn = re.search(r"\b(?:\d{12}|\d{10})\b", ids)
        if name.strip():
            suppliers.append({"name": name.strip(), "inn": inn[0] if inn else None})
    return {"subject": fields.get("Предмет контракта"), "suppliers": suppliers,
            "customer_inn": fields.get("ИНН")}


async def collect(fetch, params, limit, report):
    seen = set()
    for page in range(1, limit + 1):
        url = SEARCH + "?" + urlencode({**params, "pageNumber": page})
        rows, more = read_listing(await fetch(url), params)
        before = len(seen)
        for i, row in enumerate(rows):
            if row["number"] in seen:
                continue
            seen.add(row["number"])
            report["contracts"].append(row)
            row.update(details(await fetch(row["url"])))
            if len(seen) == limit:
                return "partial" if more or i + 1 < len(rows) else "complete"
        if not more:
            return "complete" if seen else "empty"
        if len(seen) == before:
            raise ValueError("Страница выдачи повторилась")
    return "partial"


async def search(args):
    params = query_params(args)
    report = {"observed_at": now(), "search_url": SEARCH + "?" + urlencode(params),
              "filters": params, "limit": args.limit, "contracts": []}
    access = Access({"zakupki.gov.ru"})
    try:
        async with async_playwright() as pw:
            browser = await pw.chromium.launch()
            ctx = await browser.new_context(accept_downloads=False, service_workers="block")
            page = await ctx.new_page()
            # Разрешаем браузеру штатно открыть публичный текст правил.
            async def same_site(route):
                if urlsplit(route.request.url).netloc == "zakupki.gov.ru":
                    await route.continue_()
                else:
                    await route.abort()

            await ctx.route("**/*", same_site)
            robots = ORIGIN + "/robots.txt"
            await access.check_host(robots)
            await page.goto(robots, wait_until="domcontentloaded")
            await page.locator("pre").wait_for(timeout=20000)
            rules = await page.locator("pre").inner_text()
            if page.url != robots or not re.search(r"^user-agent\s*:", rules, re.I | re.M):
                raise AccessDenied("Не удалось прочитать правила ЕИС")
            access.rules[ORIGIN] = Protego.parse(rules)
            access.last = monotonic()
            await ctx.unroute("**/*", same_site)

            async def documents_only(route):
                request = route.request
                if (request.method == "GET" and request.resource_type == "document"
                        and request.frame == page.main_frame and request.url == target):
                    await route.continue_()
                else:
                    await route.abort()

            target = None
            await ctx.route("**/*", documents_only)

            async def fetch(url):
                nonlocal target
                target = url
                await access.check(url)
                await access.wait()
                response = await page.goto(url, wait_until="domcontentloaded")
                if not response or response.status != 200 or page.url != url:
                    raise AccessDenied("Не удалось открыть выбранную страницу ЕИС")
                if "не робот" in (await page.title()).lower():
                    raise AccessDenied("ЕИС запросила проверку доступа")
                return await page.content()

            report["status"] = await collect(fetch, params, args.limit, report)
    except (BrowserError, AccessDenied, ValueError, OSError, TimeoutError) as exc:
        report.update(status="error", error=str(exc))
    finally:
        await access.close()
    write_json(args.output, report)
    print(f'{report["status"]} | {len(report["contracts"])} контрактов | {args.output}')
    for row in report["contracts"]:
        print(f'{row["signed"]} | {row["price"]} | {row.get("subject") or row["item"]} | {row["url"]}')
    if "error" in report:
        print(report["error"])
    return int(report["status"] == "error")


def money(value):
    try:
        amount = Decimal(value)
    except InvalidOperation as exc:
        raise argparse.ArgumentTypeError("Ожидается сумма в рублях") from exc
    if not amount.is_finite() or amount < 0:
        raise argparse.ArgumentTypeError("Ожидается неотрицательная сумма в рублях")
    return format(amount, "f")


def main(argv=None):
    today = datetime.now(timezone(timedelta(hours=3))).date()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--from", dest="start", type=date.fromisoformat)
    parser.add_argument("--to", dest="end", type=date.fromisoformat, default=today)
    parser.add_argument("--query")
    parser.add_argument("--min-price", type=money)
    parser.add_argument("--max-price", type=money)
    parser.add_argument("--stage", choices=STAGES)
    parser.add_argument("--number")
    parser.add_argument("--region", help="Код местоположения заказчика из справочника ЕИС")
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--output", type=Path, default=DEFAULT_REPORT)
    args = parser.parse_args(argv)
    args.start = args.start or args.end - timedelta(days=6)
    if args.start > args.end or not 1 <= args.limit <= 100:
        parser.error("Проверьте даты и лимит (1–100 контрактов)")
    if args.min_price and args.max_price and Decimal(args.min_price) > Decimal(args.max_price):
        parser.error("Минимальная цена превышает максимальную")
    if args.region and not re.fullmatch(r"\d{2}0{9}", args.region):
        parser.error("Укажите 11-значный код региона КЛАДР из поля customerPlace формы ЕИС")
    return asyncio.run(search(args))
