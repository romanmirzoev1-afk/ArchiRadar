import asyncio
from io import BytesIO
from zipfile import ZipFile

import httpx
import pytest

from ai_web_parser.access import Access
from ai_web_parser.rad import BASE, CARD, DEFAULT_TERMS, card_data, check_lot, search_saved
from ai_web_parser.rad_protocol import interpret, read_protocol

NUMBER = "39900000001"
CARD_URL = BASE + CARD + "?LotCard.lotEntity=LT%3Asynthetic1"
PDF_URL = BASE + "/etp/downloadppf?uuid=dbfilesynthetic1"
HTML_CARD = """
<title>Лот №1 - 39900000001 (ЕИС) / RAD99999999 (ЭТП) - Запрос котировок</title>
<h1 class="lotSubjectTitle">Поставка линейных светильников</h1>
<div class="rangeStage finished inactive">Завершен прием заявок</div>
<div class="rangeStage finished">Завершена процедура</div>
<table>
<tr><td>Протокол заседания по подведению итогов</td><td>№2 (действующая)</td>
<td>1 дек. 2026</td><td>
<a href="/etp/downloadppf?uuid=dbfilesynthetic1">Итоги.pdf</a>
<a href="/etp/downloadppf?uuid=dbfilesynthetic2">Итоги.docx</a>
</td></tr>
<tr><td>Протокол подведения итогов</td><td>№1 (недействующая)</td>
<td>30 нояб. 2026</td><td><a href="/etp/downloadppf?uuid=dbfilesynthetic3">Итоги.pdf</a></td></tr>
<tr><td>Протокол рассмотрения заявок</td><td>№1 (действующая)</td>
<td>30 нояб. 2026</td><td><a href="/etp/downloadppf?uuid=dbfilesynthetic4">Участники.pdf</a></td></tr>
</table>
"""


def test_search_saved_filters_subjects_and_deduplicates():
    cards = """
    <div class="searchResultsCard">
      <a class="blueTitle" href="/etp/app/LotCard/page?LotCard.lotEntity=LT%3Asynthetic1">Лот</a>
      <span class="lotSubjectSearch">Монтаж системы освещения</span>
    </div>
    """
    other = cards.replace("synthetic1", "synthetic2").replace("системы освещения", "насосов")
    external = cards.replace('href="/etp', 'href="https://example.com/etp')
    assert search_saved(cards + cards + other + external, DEFAULT_TERMS) == ([CARD_URL], 4)


def test_card_reads_only_current_final_version_and_prefers_its_pdf():
    card = card_data(HTML_CARD)
    assert card["numbers"] == (NUMBER, "RAD99999999")
    assert card["status"] == "Завершена процедура"
    assert [(file["url"], file["published"]) for file in card["protocols"]] == [(PDF_URL, "1 дек. 2026")]


@pytest.mark.parametrize(("resolution", "kind", "name"), [
    ("Признать победителем ООО «Свет Тест»", "winner", "ООО «Свет Тест»"),
    ("Победителем признан участник с номером заявки N2 771234, получившей первый номер: "
     "Индивидуальный предприниматель Тестов Иван Иванович", "winner", "ИП Тестов Иван Иванович"),
    ("Участник, которому присвоен первый порядковый номер присвоен второй (победитель) "
     "порядковый номер ОБЩЕСТВО С ОГРАНИЧЕННОЙ ОТВЕТСТВЕННОСТЬЮ "
     "Заявка N2771234, - ”СВЕТ ТЕСТ”", "winner", "ООО «СВЕТ ТЕСТ»"),
    ("Заключить договор на поставку светильников с ООО «Свет Тест» "
     "(г. Тестовый), как с единственным участником закупки", "sole_supplier", "ООО «Свет Тест»"),
    ("Заключить договор с единственным участником закупки, соответствующим требованиям "
     "документации о закупке – ООО «Свет Тест»", "sole_supplier", "ООО «Свет Тест»"),
    ("Заключить договор с участником № 771234", "anonymous_result", None),
    ("Поступила заявка ООО «Свет Тест»; к участию допущен", "needs_review", None),
    ("Не признать победителем ООО «Свет Тест»", "needs_review", None),
    ("Не подано ни одной заявки", "no_award", None),
    ("Лот №2. Признать победителем ООО «Свет Тест»", "needs_review", None),
    ("Признать победителем ООО «Свет Тест». Признать победителем АО «Тест-два»", "needs_review", None),
])
def test_decisions_require_explicit_award_for_the_correct_lot(resolution, kind, name):
    pages = [(f"Протокол подведения итогов {NUMBER}. {resolution}", "pdf_text")]
    result = interpret(pages, (NUMBER,), 1)
    assert (result.kind, result.name) == (kind, name)
    if name:
        assert result.page == 1 and result.evidence
        assert interpret(pages, ("39900000002",), 1).name is None


def test_fetch_checks_robots_before_opening_protocol():
    requested = []

    def respond(request):
        requested.append(str(request.url))
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /etp/downloadppf")
        return httpx.Response(200, text=HTML_CARD)

    async def verify_host(host):
        return True

    async def run():
        access = Access({"tender.lot-online.ru"}, verify_host=verify_host)
        await access.client.aclose()
        access.client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        try:
            return await check_lot(access, CARD_URL, DEFAULT_TERMS, use_ocr=False)
        finally:
            await access.close()

    row = asyncio.run(run())
    assert row["result"] == "needs_review"
    assert row["name"] is None
    assert row["issues"] == ["Протокол: Запрещено в robots.txt"]
    assert requested == [BASE + "/robots.txt", CARD_URL]


def test_docx_preserves_words_split_into_runs():
    data = BytesIO()
    with ZipFile(data, "w") as archive:
        archive.writestr("word/document.xml", f"""
        <w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
          <w:body>
            <w:p><w:r><w:t>Протокол подведения итогов {NUMBER}</w:t></w:r></w:p>
            <w:p><w:r><w:t>Признать побе</w:t></w:r><w:r><w:t>дителем ООО «Свет Тест»</w:t></w:r></w:p>
          </w:body>
        </w:document>
        """)
    result = read_protocol(data.getvalue(), (NUMBER,), 1)
    assert (result.kind, result.name, result.method) == ("winner", "ООО «Свет Тест»", "docx")
