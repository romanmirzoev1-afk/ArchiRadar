import asyncio

import pytest

from ai_web_parser import contracts, menu


PARAMS = {"contractDateFrom": "04.12.2026", "contractDateTo": "10.12.2026",
          "contractPriceFrom": "1000", "customerPlace": "50000000000",
          "contractStageList": "0", "contractInputNameContractNumber": "Т-1"}
FORM = "".join(f'<input name="{key}" value="{value}">' for key, value in PARAMS.items())
FORM += '<li id="customerPlace_50000000000">Московская область</li>'
NUMBER = "1000000000026000001"
BOX = f"""
<div class="search-registry-entry-block">
  <div class="registry-entry__header-mid__number">
    <a href="{contracts.CARD_PATH}?reestrNumber={NUMBER}">№ {NUMBER}</a>
  </div>
  <div class="registry-entry__header-mid__title">Исполнение</div>
  <span class="data-block__title">Заключение контракта</span><span>04.12.2026</span>
  <span class="price-block__value">2 100,10 ₽</span>
  <a class="registry-entry__body-href">Тестовый заказчик</a>
  <div class="lots-wrap-content__body__val">Светильник</div>
</div>"""
DETAIL = """
<span class="section__title">Предмет контракта</span><span>Уличные светильники</span>
<div><h2>Информация о поставщиках</h2><table>
<tr><td>Тестовый поставщик ИНН: 0000000000</td><td>Адрес</td></tr>
</table></div>"""


def test_filters_match_controls_and_rows():
    rows, more = contracts.read_listing(FORM + BOX, PARAMS)
    assert not more and rows[0]["signed"] == "2026-12-04"
    assert rows[0]["url"].endswith(NUMBER)
    for key in ("contractInputNameContractNumber", "customerPlace", "contractStageList"):
        with pytest.raises(ValueError, match="фильтр"):
            contracts.read_listing(FORM.replace(key, "unknown") + BOX, PARAMS)
    with pytest.raises(ValueError, match="Дата"):
        contracts.read_listing(FORM + BOX.replace("04.12.2026", "03.12.2026"), PARAMS)
    with pytest.raises(ValueError, match="Цена"):
        contracts.read_listing(FORM + BOX.replace("2 100,10", "0,10"), PARAMS)


def test_blocked_unknown_and_empty_are_distinct():
    assert contracts.read_listing(FORM + "<p>Ничего не найдено</p>", PARAMS) == ([], False)
    with pytest.raises(ValueError, match="форму"):
        contracts.read_listing("<title>Проверяем, что вы не робот</title>", PARAMS)
    with pytest.raises(ValueError, match="распознать"):
        contracts.read_listing(FORM + "<p>10 записей</p>", PARAMS)


@pytest.mark.parametrize(("limit", "expected"), [(1, "partial"), (3, "complete")])
def test_card_details_limit_and_duplicate_on_next_page(limit, expected):
    seen = []

    async def fetch(url):
        seen.append(url)
        if contracts.CARD_PATH in url:
            return DETAIL
        if "pageNumber=1" in url:
            return FORM + BOX + '<a class="paginator-button-next"></a>'
        return FORM + BOX + BOX.replace(NUMBER, "1000000000026000002")

    report = {"contracts": []}
    assert asyncio.run(contracts.collect(fetch, PARAMS, limit, report)) == expected
    records = report["contracts"]
    assert len(records) == min(limit, 2)
    assert records[0]["subject"] == "Уличные светильники"
    assert records[0]["suppliers"] == [{"name": "Тестовый поставщик", "inn": "0000000000"}]
    assert sum(contracts.CARD_PATH in url for url in seen) == len(records)


def test_menu_dispatches_query_without_credentials(monkeypatch):
    answers = iter(["4", "светильник", "2026-12-04", "2026-12-10", "", "1000",
                    "", "Исполнение", "", "2"])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    command, *args = menu.select_args()
    assert command == "contracts"
    received = {}

    async def mock_search(opts):
        received.update(contracts.query_params(opts))
        return 0

    monkeypatch.setattr(contracts, "search", mock_search)
    assert contracts.main(args) == 0
    assert received["contractStageList"] == "0"
    assert received["searchString"] == "светильник"
    assert received["contractDateFrom"] == "04.12.2026"
    assert received["contractPriceFrom"] == "1000"
