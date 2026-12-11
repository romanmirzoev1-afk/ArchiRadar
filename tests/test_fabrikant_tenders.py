import asyncio

import httpx
import pytest
from bs4 import BeautifulSoup

from ai_web_parser.access import Access, AccessDenied
from ai_web_parser.fabrikant import (
    BASE, LIGHTING, checked_read, final_tabs, interpret_final, public_url, search_cards,
)

PROCEDURE = "synthetic0001"
NUMBER = "9999901"
CARD = "/v2/trades/procedure/view/" + PROCEDURE
FEED = "/v2/trades/protocol/ajax/get-protocols/public/" + PROCEDURE
HEADER = f"Протокол рассмотрения заявок и подведения итогов № {NUMBER}-1. "


def test_search_rejects_price_monitors_and_nonpublic_addresses():
    record = (f'<div class="border-border relative p-4">Запрос оферт № {NUMBER} Закончено '
              f'Коммерческие закупки <a href="{CARD}">Поставка светильников</a></div>')
    html = record + record.replace("Запрос оферт", "Мониторинг цен") + record.replace(
        'href="/v2', 'href="https://example.com/v2')
    assert search_cards(html, LIGHTING) == ([BASE + CARD], 3)
    with pytest.raises(ValueError):
        public_url(FEED + "?write=true", "feed", PROCEDURE)


def test_only_final_tabs_for_requested_lot():
    data = """
    <div id="lot-1">
      <a aria-controls="a" onclick="appendContent(120, 'all', 1, false, '')">Все</a>
      <a aria-controls="b" onclick="appendContent(120, 'summing_up', 1, false, '')">Протокол подведения итогов</a>
      <a aria-controls="c" onclick="appendContent(121, 'summing_up', 1, false, '')">Итоговый протокол</a>
    </div>
    """
    assert final_tabs(data, 1, "120") == [{"lot_id": "120", "type": "summing_up", "page": "1", "lotStage": ""}]


def test_named_row_is_tied_to_winning_status_and_correct_pdf():
    scope = BeautifulSoup("""
        <div class="panel-group sample_winners"><table>
        <tr><td>Краткое наименование ООО «Тест Один» ИНН 9900000001</td>
            <td><div class="winner-place-text">Признан победителем</div></td></tr>
        <tr><td>Краткое наименование ООО «Тест Два»</td><td>Допущен</td></tr>
        </table></div>
    """, "html.parser")
    decision, inn = interpret_final([(HEADER, "pdf_text")], scope, NUMBER, 1)
    assert (decision.kind, decision.name, inn) == ("winner", "ООО «Тест Один»", "9900000001")
    assert interpret_final([(HEADER, "pdf_text")], scope, NUMBER, 2)[0].name is None


def test_sole_supplier_takes_priority_over_anonymous_winner_row():
    scope = BeautifulSoup("""
        <div class="sample_winners"><table><tr><td>Порядковый номер участника 1</td>
        <td><div class="winner-place-text">Признан победителем</div></td></tr></table></div>
    """, "html.parser")
    decision, _ = interpret_final([(HEADER + "Заключить договор с единственным участником ООО «Тест»",
                                    "pdf_text")], scope, NUMBER, 1)
    assert (decision.kind, decision.name) == ("sole_supplier", "ООО «Тест»")

    pages = [(HEADER + "Заключить договор с единственным участником Да "
              "Решение Признать победителем ООО «Тест»", "pdf_text")]
    decision, _ = interpret_final(pages, scope, NUMBER, 1)
    assert (decision.kind, decision.name) == ("sole_supplier", "ООО «Тест»")


def test_public_feed_checks_robots_before_post():
    seen = []

    def respond(request):
        seen.append((request.method, request.url.path))
        return httpx.Response(200, text="User-agent: *\nDisallow: /v2/trades/protocol/ajax/")

    async def verify_host(host):
        return True

    async def exercise():
        access = Access({"www.fabrikant.ru"}, verify_host=verify_host)
        await access.client.aclose()
        access.client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        try:
            with pytest.raises(AccessDenied, match="robots.txt"):
                await checked_read(access, FEED, "feed", procedure=PROCEDURE, form={"lot_id": "120"})
        finally:
            await access.close()

    asyncio.run(exercise())
    assert seen == [("GET", "/robots.txt")]
