"""Загрузка одной страницы Crawl4AI с проверкой запросов Chromium."""

import os
from time import monotonic
from urllib.parse import urlsplit

from .access import AccessDenied, USER_AGENT, canonical_url


class Browser:
    def __init__(self, base):
        os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
        self.base = base

    async def __aenter__(self):
        from crawl4ai import AsyncWebCrawler, BrowserConfig, CacheMode, CrawlerRunConfig

        self.config = CrawlerRunConfig(
            cache_mode=CacheMode.BYPASS, check_robots_txt=False, page_timeout=20_000,
            word_count_threshold=1, delay_before_return_html=0.5,
            remove_overlay_elements=False, max_retries=0, verbose=False,
        )
        self.crawler = AsyncWebCrawler(
            config=BrowserConfig(
                headless=True, user_agent=USER_AGENT, enable_stealth=False,
                ignore_https_errors=False, accept_downloads=False, verbose=False,
            ),
            base_directory=str(self.base),
        )
        await self.crawler.__aenter__()
        return self

    async def __aexit__(self, *exc):
        await self.crawler.__aexit__(*exc)

    async def fetch(self, url, access, budget):
        denied = []
        block_status = []
        session = None

        async def hook(page, context, **kwargs):
            nonlocal session
            session = await context.new_cdp_session(page)
            await session.send("Network.enable")
            await session.send("Network.setBypassServiceWorker", {"bypass": True})
            frame = (await session.send("Page.getFrameTree"))["frameTree"]["frame"]["id"]

            async def paused(event):
                request_id = {"requestId": event["requestId"]}
                attempted = event["request"]["url"]
                kind = event["resourceType"]
                try:
                    target = canonical_url(attempted)
                    if kind == "Document":
                        if event["frameId"] != frame:
                            raise AccessDenied("Вложенный документ")
                        if event["request"]["method"] != "GET":
                            raise AccessDenied("Переход с отправкой формы")
                        if budget[0] <= 0:
                            raise AccessDenied("Исчерпан бюджет загрузок")
                        await access.check(attempted)
                        await access.wait()
                        budget[0] -= 1
                    elif (
                        kind not in {"Script", "Stylesheet", "XHR", "Fetch"}
                        or event["request"]["method"] != "GET"
                        or urlsplit(target).hostname not in access.hosts
                    ):
                        raise AccessDenied("Ресурс вне обхода")
                    else:
                        await access.check(attempted)
                    await session.send("Fetch.continueRequest", request_id)
                except (AccessDenied, ValueError) as exc:
                    if kind == "Document" and event["frameId"] == frame:
                        denied.append((attempted, str(exc)))
                    await session.send("Fetch.failRequest", {**request_id, "errorReason": "BlockedByClient"})

            def response(event):
                if event.get("type") == "Document" and event.get("frameId") == frame:
                    status = int(event["response"]["status"])
                    if status in {401, 403, 429}:
                        block_status.append(status)

            # Запросы во всплывающих окнах блокируются на уровне контекста.
            async def route_request(route):
                request = route.request
                try:
                    same_page = request.frame.page == page
                    if request.is_navigation_request():
                        same_page = same_page and request.frame == page.main_frame and request.method == "GET"
                except Exception:
                    same_page = False
                if same_page:
                    await route.continue_()
                else:
                    await route.abort()

            await context.route("**/*", route_request)
            session.on("Fetch.requestPaused", paused)
            session.on("Network.responseReceived", response)
            await session.send("Fetch.enable", {"patterns": [{"urlPattern": "*"}]})
            return page

        strategy = self.crawler.crawler_strategy
        original_crawl = strategy.crawl
        download_seconds = 0.0
        self.last_timing = {"load": 0.0, "transform": 0.0, "wait": 0.0}

        async def timed_crawl(*args, **kwargs):
            nonlocal download_seconds
            start = monotonic()
            try:
                return await original_crawl(*args, **kwargs)
            finally:
                download_seconds += monotonic() - start

        strategy.set_hook("on_page_context_created", hook)
        strategy.crawl = timed_crawl
        before = monotonic()
        wait_before = getattr(access, "wait_seconds", 0.0)
        try:
            result = await self.crawler.arun(url=url, config=self.config)
        finally:
            elapsed = monotonic() - before
            waiting = getattr(access, "wait_seconds", 0.0) - wait_before
            self.last_timing = {
                "load": max(0.0, download_seconds - waiting),
                "transform": max(0.0, elapsed - download_seconds),
                "wait": waiting,
            }
            strategy.crawl = original_crawl
            strategy.set_hook("on_page_context_created", None)
        if session is None:
            raise RuntimeError("Crawl4AI не подключил ограничитель навигации")
        return result, denied, block_status
