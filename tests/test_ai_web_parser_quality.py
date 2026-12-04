import asyncio

from bs4 import BeautifulSoup
from protego import Protego

from ai_web_parser import Site
from ai_web_parser.access import Access
from ai_web_parser.content import clean_markdown, images, metadata, project_records, project_row
from ai_web_parser.core import analyse, crawl
from test_ai_web_parser import MockAccess, MockBrowser


def test_context_uses_real_contact_and_service_and_rejects_generic_works():
    sections = analyse(
        '<main><h1>Офисы</h1><a href="mailto:info@example.org">Почта</a></main>',
        "https://example.org/ofisy", "Офисы",
    )[1]
    assert set(sections) == {"Контакты"}
    sections = analyse(
        "<main><h2>Что можем сделать для вас?</h2>"
        "<p>Разрабатываем градостроительные проекты и ведём авторский надзор.</p>"
        "<h2>Этапы работы</h2><a href='/services'>Обсудить ваш проект</a></main>",
        "https://example.org/", "",
    )[1]
    assert set(sections) == {"Услуги"}
    assert "Контакты" in analyse(
        '<main><h3>Адрес и контакты</h3></main><footer><a href="tel:+79000000000">Позвонить</a></footer>',
        "https://example.org/", "",
    )[1]


def test_portfolio_button_uses_nearby_title():
    html = """<div><img src="/park.jpg"><div class="teaser"><div class="title">Парк на реке</div>
        <a href="/portfolio/park">Смотреть проект</a></div></div>"""
    card = analyse(html, "https://example.org/portfolio", "")[2][0][3]
    assert card["name"] == "Парк на реке"
    assert card["url"] == "https://example.org/portfolio/park"


def test_project_fields_stay_within_card_and_are_absent_when_unknown():
    html = """
      <article><a href="/portfolio/card-1"><h3>Дом на холме</h3></a>
        <p>Площадь: 121,5 м² • Город: Казань • Год: 2024</p></article>
      <article><a href="/portfolio/p181"><h3>Летний павильон</h3></a></article>
      <footer>Город: Самара, 2025</footer>
    """
    # Для карточки с нестандартным путём используем типичный проектный slug.
    html = html.replace("card-1", "p182")
    _, sections, links = analyse(html, "https://example.org/portfolio", "")
    first, second = [link[3] for link in links]
    assert sections["Проекты"] == "Дом на холме"
    assert (first["city"], first["year"], first["area_m2"]) == ("Казань", 2024, 121.5)
    assert all(value == "https://example.org/portfolio" for value in first["field_sources"].values())
    assert (second["city"], second["year"], second["area_m2"]) == (None, None, None)


def test_clean_preserves_project_facts_link_images_and_business_contacts():
    raw = """* [Главная](https://example.org/)
* [Услуги](https://example.org/services)
# Дом в Казани
Площадь: 121,5 м². Год: 2024.
![Северный фасад](https://example.org/facade.jpg)
[Почта](mailto:info@example.org)
Контактный телефон: 8 (4922) 53-10-15
Отправляя заявку, я соглашаюсь с политикой обработки данных.
* [Услуги](https://example.org/services)"""
    cleaned, removed = clean_markdown(raw, BeautifulSoup("", "html.parser"))
    assert [item["line"] for item in removed] == [1, 2, 8, 9]
    assert all(label in cleaned for label in (
        "Дом в Казани", "121,5 м²", "2024", "Северный фасад",
        "mailto:info@example.org", "8 (4922) 53-10-15",
    ))


def test_meta_and_image_urls_with_descriptions():
    soup = BeautifulSoup("""
      <meta name="description" content="Галерея проекта">
      <meta property="og:title" content="Общественный центр">
      <img src="/preview.jpg" data-src="/original.jpg" alt="Южный фасад">
      <img srcset="/small.jpg 320w, /big.jpg 640w">
      <div style="background-image:url('/cover.jpg')"></div>
    """, "html.parser")
    assert metadata(soup) == {"meta_description": "Галерея проекта", "og_title": "Общественный центр"}
    result = {image["url"]: image for image in images(soup, "https://example.org/page")}
    assert len(result) == 5
    assert result["https://example.org/original.jpg"]["description"] == "Южный фасад"
    assert result["https://example.org/big.jpg"]["description"] is None


def test_html_base_and_project_date_are_not_a_city():
    html = """<base href="https://example.org/">
        <a href="portfolio/p181">Дом в Московской области, 2026 г.</a>"""
    _, _, links = analyse(html, "https://example.org/portfolio/", "")
    project = links[0][3]
    assert project["url"] == "https://example.org/portfolio/p181"
    assert project["year"] == 2026 and project["city"] is None
    title = "Дом в Московской области, 2026 г."
    assert project_row(title, project["url"], project["url"], title)["city"] is None
    assert project_row("Квартира, г. Санкт-Петербург", project["url"], project["url"], "")["city"] == "Санкт-Петербург"
    encoded = analyse('<a href="/portfolio/ЖК.html">Квартира ЖК</a>', "https://example.org/", "")[2]
    assert encoded[0][0] == "https://example.org/portfolio/%D0%96%D0%9A.html"
    assert project_records([
        {"name": "3-комнатные квартиры"}, {"name": "Трёхкомнатная квартира в ЖК «Сад»"}
    ]) == [{"name": "Трёхкомнатная квартира в ЖК «Сад»"}]


def test_card_priority_and_separate_markdown(tmp_path):
    base = "https://example.org/"
    html = """<a href="/about">О нас</a><a href="/services">Услуги</a>
        <a href="/contacts">Контакты</a><a href="/portfolio">Портфолио</a>
        <a href="/portfolio/p181">Дом на холме</a>"""
    browser = MockBrowser({
        base: (html, "[Главная](https://example.org/)\nНезависимое архитектурное бюро", 200),
        base + "portfolio/p181": ("<h1>Дом на холме</h1><p>Площадь: 125 м²</p>", "Дом на холме", 200),
        base + "about": ("<h1>О бюро</h1>", "О бюро", 200),
        base + "services": ("<h1>Услуги</h1>", "Услуги", 200),
        base + "contacts": ("<h1>Контакты</h1><p>Почта: info@example.org</p>", "Контакты", 200),
        base + "portfolio": ("<h1>Портфолио</h1>", "Портфолио", 200),
    })
    result = asyncio.run(crawl(Site(base), tmp_path, browser, access_type=MockAccess))
    assert browser.visits[:2] == [base, base + "portfolio/p181"] and len(browser.visits) == 5
    page = result["pages"][0]
    directory = tmp_path / "sites/example.org"
    assert "Главная" in (directory / page["markdown_raw"]).read_text(encoding="utf-8")
    assert "Главная" not in (directory / page["markdown_clean"]).read_text(encoding="utf-8")
    card, = result["projects"]
    assert card["visited"] and card["area_m2"] == 125
    assert set(result["timing_seconds"]) == {"load", "wait", "transform"}


def test_robots_delay_is_measured_separately(monkeypatch):
    class FakeClock:
        time = 3.0

        async def sleep(self, seconds):
            self.time += seconds

    clock = FakeClock()
    monkeypatch.setattr("ai_web_parser.access.monotonic", lambda: clock.time)
    monkeypatch.setattr("ai_web_parser.access.asyncio.sleep", clock.sleep)

    async def verify():
        access = Access(["example.org"], delay=3)
        try:
            access.rules["https://example.org"] = Protego.parse("User-agent: *\nCrawl-delay: 10\n")
            await access.wait()
            clock.time += 2
            await access.wait()
            assert access.wait_seconds == 8
            assert access.last == 13
        finally:
            await access.close()

    asyncio.run(verify())
