import asyncio
import csv
import json
import os
import threading
from time import monotonic
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from openpyxl import load_workbook

from ai_web_parser import Site
from ai_web_parser.__main__ import INPUT, read_sites
from ai_web_parser.access import Access, AccessDenied, canonical_url
from ai_web_parser.browser import Browser
from ai_web_parser.core import analyse, crawl
from ai_web_parser.report import HEADERS, export_xlsx


def test_csv_and_url(tmp_path):
    p = tmp_path / "input.csv"
    with p.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(INPUT)
        writer.writerow(("Бюро", "https://example.org/", "", "тест"))
    assert read_sites(p) == [Site("https://example.org/", "Бюро", "", "тест")]
    assert canonical_url("https://EXAMPLE.org/?utm_source=a&id=2#p") == "https://example.org/?id=2"
    with pytest.raises(ValueError):
        canonical_url("https://user:pass@example.org")


def test_sections_with_fragment():
    _, evidence, _ = analyse(
        '<a href="#about">О нас</a><section id="about">Описание компании</section>'
        '<h2>Портфолио</h2>', "https://example.org/", "",
    )
    assert set(evidence) == {"О компании", "Проекты"}


async def public(_host):
    return True


def test_robots():
    async def verify():
        access = Access(["example.org"], verify_host=public)
        await access.client.aclose()
        access.client = httpx.AsyncClient(transport=httpx.MockTransport(
            lambda req: httpx.Response(200, text=(
                "User-agent: *\nDisallow: /hidden/*\nAllow: /hidden/about$\n"
                "Crawl-delay: 5\nRequest-rate: 2/20\n"
            )) if req.url.host == "example.org" and req.url.scheme == "https"
            else httpx.Response(503)
        ))
        try:
            rules = await access.check("https://example.org/hidden/about")
            assert rules.crawl_delay("ArchiRadarBot") == 5
            with pytest.raises(AccessDenied, match="Запрещено"):
                await access.check("https://example.org/hidden/other")
            with pytest.raises(AccessDenied, match="503"):
                await access.check("http://example.org/")
            with pytest.raises(AccessDenied, match="Хост"):
                await access.check("https://other.example/")
        finally:
            await access.close()
    asyncio.run(verify())


class MockAccess:
    def __init__(self, _hosts, _delay):
        pass

    async def check(self, url):
        if "/forbidden" in url:
            raise AccessDenied("Запрещено в robots.txt")

    async def close(self):
        pass


class MockBrowser:
    def __init__(self, pages):
        self.pages = pages
        self.visits = []

    async def fetch(self, url, _access, budget):
        self.visits.append(url)
        budget[0] -= 1
        value = self.pages[url]
        if isinstance(value, Exception):
            raise value
        html, markdown, status = value
        result = SimpleNamespace(
            status_code=status, success=status == 200, html=html, markdown=markdown,
            redirected_url=url, url=url, error_message=None,
        )
        return result, [], []


def test_walk_repeat_dedup_and_report(tmp_path):
    start = "https://example.org/"
    html = (
        '<h1>Главная</h1><a href="/about">О нас</a><a href="/about#more">О нас</a>'
        '<a href="/projects">Проекты</a><a href="/services">Услуги</a>'
        '<a href="/contact">Контакты</a><a href="https://other.example/">Внешний</a>'
    )
    root = (html, "Главная", 200)
    dup = ("<main><h1>Портфолио</h1><p>Описание.</p></main>", "Бюро. Описание.", 200)
    browser = MockBrowser({
        start: root, start + "about": dup, start + "projects": dup,
        start + "services": ("<h2>Услуги</h2>", "Наши услуги", 200),
        start + "contact": ('<h2>Контакты</h2><a href="mailto:info@example.org">Email</a>', "Контакты бюро", 200),
    })
    site = Site(start, "Бюро")
    result = asyncio.run(crawl(site, tmp_path, browser, access_type=MockAccess))
    assert len(browser.visits) == 5
    assert result["page_count"] == 4
    assert set(result["sections"]) == {"О компании", "Проекты", "Контакты", "Услуги"}
    index = tmp_path / "sites/example.org/result.json"
    assert json.loads(index.read_text(encoding="utf-8"))["requests"] == 5
    copies = set(index.parent.glob("pages/*.md"))
    orphan = index.parent / "pages" / ("0" * 64 + ".md")
    orphan.write_text("Незавершённая запись", encoding="utf-8")
    repeat = asyncio.run(crawl(site, tmp_path, browser, access_type=MockAccess))
    assert repeat["page_count"] == 4
    assert set(index.parent.glob("pages/*.md")) == copies
    export_xlsx([repeat], tmp_path / "report.xlsx")
    book = load_workbook(tmp_path / "report.xlsx")
    assert next(book.active.values) == HEADERS
    assert (tmp_path / book.active["I2"].hyperlink.target).is_file()
    book.close()
    browser.pages[start] = TimeoutError("Тайм-аут")
    failed = asyncio.run(crawl(site, tmp_path, browser, access_type=MockAccess))
    assert failed["page_count"] == 0 and failed["errors"]
    assert all(p["stale"] for p in failed["pages"])
    assert set(index.parent.glob("pages/*.md")) == copies
    browser.pages[start] = html + "<p>Новые сведения</p>", "Главная. Новые сведения", 200
    updated = asyncio.run(crawl(site, tmp_path, browser, access_type=MockAccess))
    assert updated["page_count"] == 4 and len(set(index.parent.glob("pages/*.md"))) == 4
    assert all(not p["stale"] for p in updated["pages"])


@pytest.mark.parametrize("reason", [429, "Just a moment…"])
def test_limits_and_stop(tmp_path, reason):
    start = "https://example.org/"
    restriction = ("<h1>Just a moment...</h1>", "Проверка", 200) if isinstance(reason, str) else (
        "", "", 429
    )
    browser = MockBrowser({
        start: ('<a href="/a">A</a><a href="/forbidden">Доступ</a>', "Главная", 200),
        start + "a": ('<a href="/b">B</a>', "Первый", 200),
        start + "b": ('<a href="/c">C</a>', "Второй", 200),
        start + "c": restriction,
    })
    result = asyncio.run(crawl(Site(start), tmp_path, browser, access_type=MockAccess))
    assert result["requests"] == 3 and max(p["depth"] for p in result["pages"]) == 2
    assert all("forbidden" not in url and not url.endswith("/c") for url in browser.visits)
    browser.pages[start] = restriction
    result = asyncio.run(crawl(Site(start), tmp_path, browser, access_type=MockAccess))
    assert result["attempts"][0]["status"] == "blocked" and result["requests"] == 1


@pytest.mark.skipif(not os.environ.get("PLAYWRIGHT_BROWSERS_PATH"), reason="Требуется Chromium")
def test_chromium_checks_redirect_before_request(tmp_path, monkeypatch):
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.path)
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "/forbidden")
                self.end_headers()
            else:
                body = (b"<h1>Checked page</h1>" + b"<p>Synthetic paragraph.</p>" * 14
                        + b'<img alt="Synthetic facade" src="/image.jpg">')
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(body)

    class LocalAccess(MockAccess):
        hosts = {"127.0.0.1"}
        wait_seconds = 0.0

        async def wait(self):
            start = monotonic()
            await asyncio.sleep(0.02)
            self.wait_seconds += monotonic() - start

    monkeypatch.setattr("ai_web_parser.browser.canonical_url", lambda url: url)
    monkeypatch.setenv("CRAWL4_AI_BASE_DIRECTORY", str(tmp_path))
    monkeypatch.setenv("CRAWL4AI_NO_CLOUD_NOTICE", "1")
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever)
    worker.start()
    base = f"http://127.0.0.1:{server.server_port}"

    async def verify():
        async with Browser(Path(tmp_path)) as browser:
            result, denied, _ = await browser.fetch(base + "/redirect", LocalAccess(None, 0), [5])
            assert not result.success and denied[0][0] == base + "/forbidden"
            page, denied, _ = await browser.fetch(base + "/ok", LocalAccess(None, 0), [5])
            assert page.success and not denied
            assert "Synthetic paragraph." in page.markdown.raw_markdown
            assert browser.last_timing["wait"] >= 0.02
            assert browser.last_timing["load"] > 0
            assert browser.last_timing["transform"] >= 0

    try:
        asyncio.run(verify())
        assert seen == ["/redirect", "/ok"]
    finally:
        server.shutdown()
        worker.join()
        server.server_close()
