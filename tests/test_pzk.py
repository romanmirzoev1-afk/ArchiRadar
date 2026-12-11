import asyncio
import json
from datetime import datetime, timedelta
from io import BytesIO
from types import SimpleNamespace
from zipfile import ZipFile

import httpx
import pytest
from openpyxl import Workbook

from ai_web_parser import pzk
from ai_web_parser.access import Access, AccessDenied
from ai_web_parser.pzk_documents import document_matches, excerpt
from ai_web_parser.pzk_sources import (MSK, SAMOLET, SAMOLET_FEED, SOURCES, Attachment, Lot,
                                       fab_card, samolet_card)


DATE = datetime(2026, 12, 8, 12, tzinfo=MSK)
FILE = SAMOLET + "/1cbit/spec.xlsx"


def workbook():
    book = Workbook()
    book.active.title = "Ведомость"
    book.active.append(["Позиция", "Наименование", "Размер", "Количество"])
    book.active.append([1, "Плита защиты кабеля", "240×480×16", 792])
    output = BytesIO()
    book.save(output)
    book.close()
    return output.getvalue()


def test_samolet_discovers_generic_title_and_extracts_xlsx_through_cli(monkeypatch, tmp_path):
    later = (datetime.now(MSK) + timedelta(days=2)).isoformat()
    card = {"id": 99001, "shortName": "99001-СМР", "name": "Переустройство инженерных сетей",
            "state": "CONFIRM_PARTICIPATION", "access": "PUBLIC", "confirmationEndDt": later,
            "offersEndDt": later, "projects": [{"name": "Учебный объект", "regionId": 14}],
            "specializations": [{"id": 881}], "lots": [{"order": 1}],
            "designSpecification": [{"document": FILE, "name": "Ведомость работ"}]}
    seen = []

    class PublicAccess:
        def __init__(self, hosts):
            assert hosts == SOURCES["samolet"]

        async def close(self):
            pass

        async def read_public(self, url, *, limit, redirect=None):
            seen.append(url)
            if url == FILE:
                assert redirect(url) == url
                return workbook(), url
            if url == f"{SAMOLET_FEED}99001/":
                return json.dumps(card).encode(), url
            rows = [card, card] if "state=CONFIRM_PARTICIPATION" in url else []
            return json.dumps({"results": rows, "next": None}).encode(), url

    monkeypatch.setattr(pzk, "Access", PublicAccess)
    target = tmp_path / "pzk.json"
    assert pzk.main(["--source", "samolet", "--output", str(target), "--no-ocr"]) == 0
    report = json.loads(target.read_text(encoding="utf-8"))
    order, = report["orders"]
    assert order["title"] == "Переустройство инженерных сетей"
    assert order["places"] == ["Московская область — Учебный объект"]
    assert order["evidence"][0]["locator"] == "лист «Ведомость», строка 2"
    assert order["evidence"][0]["url"] == FILE
    assert order["evidence"][0]["document"] == "Ведомость работ.xlsx"
    assert "792" in order["evidence"][0]["excerpt"]
    assert seen.count(f"{SAMOLET_FEED}99001/") == 1


def test_fabrikant_uses_location_of_matching_row_and_exact_deadline():
    url = "https://www.fabrikant.ru/v2/trades/procedure/lot/view/TestProcedure/TestLotABCDE"
    html = """
    <div class="panel-heading">Процедурная часть № 99001</div>
    <div>
      <div class="panel-heading" data-lot-idc="TestLotABCDE" id="456">Лот №1
        <span class="kim-state-label">Прием заявок</span>
      </div>
      <div class="panel-group-element-name"><div class="col-md-8">Материалы для кабельной линии</div></div>
      <div class="panel-group-element-proposal_date_stop"><div class="col-md-8">08.12.2026 12:01</div></div>
      <table><tr><th>№</th><th>Позиция</th><th>Место поставки</th></tr>
      <tr><td>1</td><td>Плита для закрытия кабеля</td><td>Московская область</td></tr>
      <tr><td>2</td><td>Труба ПНД</td><td>Тульская область</td></tr></table>
    </div>
    """
    lot, = fab_card(html.encode(), url)
    lot.docs_url = None
    row = asyncio.run(pzk.check_lot(None, "fabrikant", lot, DATE, False, {}))
    assert row["result"] == "open_match"
    assert row["evidence"][0]["place"] == "Московская область"
    late = asyncio.run(pzk.check_lot(None, "fabrikant", lot, DATE + timedelta(minutes=1), False, {}))
    assert late["result"] == "expired"


def test_samolet_uses_project_region_and_excludes_closed_procedures():
    data = {"id": 99001, "shortName": "99001", "access": "PUBLIC", "state": "ACCEPT_PROPOSALS",
            "name": "Плита для закрытия кабеля", "lots": [{"order": 1}],
            "offersEndDt": "2026-12-09T12:00:00+03:00", "regions": [{"id": 49, "name": "Москва"}],
            "projects": [{"name": "Учебный объект", "regionId": 55}]}
    lot, = samolet_card(json.dumps(data).encode(), data["id"])
    assert asyncio.run(pzk.check_lot(None, "samolet", lot, DATE, False, {}))["result"] == "outside_region"
    data["state"] = "FINISHED"
    assert samolet_card(json.dumps(data).encode(), data["id"]) == []


def test_common_document_of_multiple_lots_requires_review():
    lot = Lot(SAMOLET + "/tenders/99001", "99001-СМР", 1, "Переустройство инженерных сетей", None,
              "Приём", DATE + timedelta(days=1), ("Москва",), [], [Attachment("ТЗ.xlsx", FILE, False)])

    async def read_public(url, *, limit, redirect):
        return workbook(), url

    access = SimpleNamespace(read_public=read_public)
    row = asyncio.run(pzk.check_lot(access, "samolet", lot, DATE, False, {}))
    assert row["result"] == "needs_review"
    assert row["unverified_evidence"][0]["document"] == "ТЗ.xlsx"


def test_fabrikant_checks_robots_after_file_redirect(monkeypatch):
    procedure = "TestProcedure"
    docs_url = f"https://www.fabrikant.ru/v2/trades/procedure/documentation/{procedure}"
    url = f"{docs_url.replace('/' + procedure, '')}/download/single/{procedure}/TestFileABCDE?tab=proc&type=0&page=1"
    redirect_url = "https://storage.fabrikant.ru/s2/public/test.pdf"
    messages = []

    def respond(request):
        messages.append(str(request.url))
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /\n" if request.url.host.startswith("storage")
                                  else "User-agent: *\nDisallow:\n")
        return httpx.Response(302, headers={"Location": redirect_url})

    async def noop(*args):
        return True

    async def run():
        access = Access(SOURCES["fabrikant"], verify_host=noop)
        await access.client.aclose()
        access.client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        monkeypatch.setattr(access, "wait", noop)
        try:
            with pytest.raises(AccessDenied, match="robots.txt"):
                await pzk.read_attachment(access, "fabrikant", SimpleNamespace(docs_url=docs_url),
                                          Attachment("ТЗ.pdf", url, True), False)
        finally:
            await access.close()

    asyncio.run(run())
    assert redirect_url not in messages


def test_docx_preserves_table_row_and_acronym_requires_context():
    output = BytesIO()
    with ZipFile(output, "w") as archive:
        archive.writestr("word/document.xml", """
        <w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>
          <w:tbl><w:tr><w:tc><w:p><w:r><w:t>Плита</w:t></w:r></w:p></w:tc>
            <w:tc><w:p><w:r><w:t>ПЗК 240×480</w:t></w:r></w:p></w:tc></w:tr></w:tbl>
        </w:body></w:document>""")
    found, unreadable = document_matches(output.getvalue(), "ТЗ.docx", False)
    assert found == [{"locator": "таблица 1, строка 1", "excerpt": "Плита ПЗК 240×480"}]
    assert not unreadable
    assert not excerpt("Ремкомплект для клапана ПЗК")
