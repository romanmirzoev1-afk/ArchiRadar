"""Chromium получает только ответы, допущенные общим сетевым клиентом."""

import re
from time import monotonic
from urllib.parse import urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup
from playwright.sync_api import Error as BrowserError, sync_playwright

from ai_web_parser.access import BOT, USER_AGENT, canonical_url
from ai_web_parser.core import BLOCKED
from scripts.deep_crawl_research import AccessStopped, BudgetReached, Deferred, RobotsDenied

CHALLENGE = re.compile(r"checking your browser|verify you are human|подтвердите, что вы человек", re.I)


def access_screen(html):
    soup = BeautifulSoup(html, "html.parser")
    return bool(soup.select_one("#challenge-form")) or any(
        BLOCKED.fullmatch(title.get_text(" ", strip=True)) or CHALLENGE.fullmatch(title.get_text(" ", strip=True))
        for title in soup.select("title,h1")
    )


def resource(network, target, kind):
    origin = urlsplit(target)[:2]
    for _ in range(4):
        network.check_host(target)
        if urlsplit(target)[:2] != origin:
            raise RobotsDenied("Ресурс перенаправлен на другой источник")
        rules = network.robot_rules(target)
        if rules and not rules.can_fetch(target, BOT):
            raise RobotsDenied("Ресурс запрещён в robots.txt")
        status, location, content = network.send(target, kind)
        if not location:
            return status, content
        target = canonical_url(urljoin(target, location))
    raise RobotsDenied("Слишком много перенаправлений ресурса")


def render(network, urls):
    """Возвращает DOM посещённых адресов и причины отказов браузерных маршрутов."""
    completed, blocked = [], []
    network.loader = "chromium"
    with sync_playwright() as playwright:
        with playwright.chromium.launch(
            headless=True,
            args=["--proxy-server=http://127.0.0.1:9", "--proxy-bypass-list=<-loopback>",
                  "--disable-background-networking", "--dns-prefetch-disable"],
        ) as browser:
            with browser.new_context(offline=True, service_workers="block", accept_downloads=False,
                                     user_agent=USER_AGENT) as context:
                context.route_web_socket("**/*", lambda ws: ws.close())
                page = context.new_page()
                active = {"url": "", "served": False}

                def handle(route):
                    request = route.request
                    stage, original = request.resource_type, request.url
                    try:
                        target = canonical_url(original)
                        if request.method != "GET" or request.frame != page.main_frame:
                            raise RobotsDenied("Метод или фрейм вне допуска")
                        if stage == "document":
                            if target != active["url"] or active["served"]:
                                raise RobotsDenied("Переход из страницы вне плана")
                            active["served"] = True
                            final, status, content = network.page(target)
                            if final != target:
                                raise RobotsDenied("Адрес изменился при повторной навигации")
                            if status == 200 and access_screen(content):
                                network.stop("Экран проверки доступа Chromium")
                            media = "text/html"
                        elif stage in {"script", "xhr", "fetch"} and urlsplit(target)[:2] == urlsplit(active["url"])[:2]:
                            status, content = resource(network, target, "script" if stage == "script" else "data")
                            media = network.last_media
                        else:
                            raise RobotsDenied("Тип ресурса или источник вне допуска")
                        if status != 200 or not content:
                            raise RobotsDenied(f"Нет допустимого ответа HTTP {status}")
                        route.fulfill(status=200, content_type=f"{media}; charset=utf-8", body=content)
                    except (ValueError, AccessStopped, RobotsDenied, BudgetReached, Deferred, httpx.HTTPError, BrowserError) as exc:
                        blocked.append({"url": original, "type": stage, "reason": str(exc)[:190]})
                        try:
                            route.abort()
                        except BrowserError:
                            pass

                context.route("**/*", handle)
                for url in urls:
                    if network.state.get("blocked") or network.remaining() <= 2:
                        break
                    active.update(url=url, served=False)
                    started = monotonic()
                    try:
                        page.goto(url, wait_until="commit", timeout=min(20_000, int(network.remaining() * 1000)))
                        try:
                            page.wait_for_load_state("domcontentloaded", timeout=min(18_000, max(1, int(network.remaining() * 1000))))
                            page.wait_for_timeout(min(700, max(1, int(network.remaining() * 1000))))
                        except BrowserError:
                            pass
                        network.check_time()
                        html = page.content()
                        if access_screen(html):
                            network.stop("Экран проверки доступа в DOM")
                        if not network.state.get("blocked"):
                            completed.append((url, html, monotonic() - started))
                    except (AccessStopped, Deferred, BrowserError) as exc:
                        blocked.append({"url": url, "type": "document", "reason": str(exc)[:190]})
    return completed, blocked
