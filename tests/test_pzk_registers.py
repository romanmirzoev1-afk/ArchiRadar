import asyncio
import json
from datetime import datetime
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import pytest
from openpyxl import Workbook

from ai_web_parser import pzk
from ai_web_parser.access import AccessDenied
from ai_web_parser.pzk_registers import EIS, INDEX, MIRROR, register_card, register_file
from ai_web_parser.pzk_sources import MSK


NUMBER = "0173100000126000123"
NOTICE = f"{MIRROR}/notice/{NUMBER}"
ORIGINAL = f"{EIS}/epz/order/notice/ea20/view/common-info.html?regNumber={NUMBER}"
ATTACHMENT = f"{EIS}/44fz/filestore/public/1.0/download/priz/file.html?uid={'A' * 32}"
NOW = datetime(2026, 12, 8, 12, tzinfo=MSK)


def archive_with_pzk():
    workbook = Workbook()
    workbook.active.title = "Ведомость материалов"
    workbook.active.append(["Позиция", "Наименование", "Количество"])
    workbook.active.append([1, "Плита защиты кабеля ПЗК 240×480×16 мм", 120])
    output = BytesIO()
    workbook.save(output)
    workbook.close()
    archive = BytesIO()
    with ZipFile(archive, "w") as z:
        z.writestr("Ведомость.xlsx", output.getvalue())
    return archive.getvalue()


def eis_card(deadline="19.12.2099 18:00", place="Московская область, г. Химки", extra=""):
    return f"""<main class="wrap">
    <h1>Переустройство кабельной линии</h1><div class="sub">Электронный аукцион</div>
    <div class="card"><a href="/customer/5555555555">Заказчик из Москвы</a>
    <a href="{ORIGINAL}">Открыть в ЕИС</a></div>
    <table><tr><td>Место поставки</td><td>{place}</td></tr>
    <tr><td>Начало подачи заявок</td><td>01.12.2026 10:00 МСК</td></tr>
    <tr><td>Окончание подачи заявок</td><td>{deadline} МСК</td></tr>
    <tr><td>Электронная площадка</td><td>ООО «РТС-тендер»</td></tr></table>
    <section><h2>Позиции 1</h2><table><tr><td>1</td><td>Кабельная линия</td><td>1 усл. ед.</td></tr></table></section>
    <a href="{ATTACHMENT}">ТЗ и ведомости.zip</a>{extra}
    </main>""".encode()


def small_card(status="идёт приём предложений", place="Согласно приложению к контракту"):
    return f"""<main><h1>Поставка электроматериалов</h1><table>
    <tr><td>Площадка</td><td>РТС-маркет (витрины РТС-тендер)</td></tr>
    <tr><td>Номер на площадке</td><td>10892821</td></tr>
    <tr><td>Заказчик</td><td>ООО «Учебный филиал» ИНН 5555555555</td></tr>
    <tr><td>Регион</td><td>Москва</td></tr>
    <tr><td>Место поставки</td><td>{place}</td></tr>
    <tr><td>Статус</td><td>{status}</td></tr>
    <tr><td>Приём предложений</td><td>с 07.12.2026 10:00 МСК до 19.12.2099 18:00 МСК</td></tr>
    </table><section><h2>Позиции 1</h2><table>
    <tr><td>1</td><td>Плита закрытия кабеля ПЗК</td><td>80 шт</td></tr>
    </table></section></main>""".encode()


def test_fallback_search_reads_zip_and_deduplicates_between_platforms(tmp_path, monkeypatch):
    class PublicAccess:
        def __init__(self, hosts):
            assert "tenderdata.net" in hosts

        async def close(self):
            pass

        async def read_public(self, url, *, limit, redirect=None):
            if url == ATTACHMENT:
                assert redirect(url) == url
                return archive_with_pzk(), url
            if url.startswith(EIS):
                raise AccessDenied("robots.txt недоступен: ConnectError")
            if url.startswith(INDEX):
                data = f'<h1>Энергетика</h1><a href="/tender/eis/{NUMBER}">Переустройство кабельной линии</a>'
                return data.encode(), url
            if url == NOTICE:
                return eis_card(), url
            assert url.startswith(MIRROR + "/malye-zakupki?")
            return b'<main><form action="/malye-zakupki"></form></main>', url

    monkeypatch.setattr(pzk, "Access", PublicAccess)
    output = tmp_path / "report.json"
    assert pzk.main(["--source", "eis", "--source", "rts", "--output", str(output), "--no-ocr"]) == 0
    result = json.loads(output.read_text(encoding="utf-8"))
    order, = result["orders"]
    assert order["official_url"] == ORIGINAL
    assert order["registry_number"] == NUMBER
    assert order["deadline_msk"] == "2099-12-19T18:00:00+03:00"
    assert order["verified_via"] == "tenderdata.net"
    assert order["publications"] == [{"source": "eis", "url": NOTICE}, {"source": "rts", "url": NOTICE}]
    evidence, = order["evidence"]
    assert evidence["url"] == ATTACHMENT
    assert evidence["locator"] == "Ведомость.xlsx, лист «Ведомость материалов», строка 2"
    assert any("ConnectError" in entry.get("issue", "") for entry in result["sources"][0]["search"])


def test_rts_purchase_uses_delivery_address_and_closed_status():
    url = f"{MIRROR}/malye-zakupki/rts-10892821"
    lot, = register_card(small_card(), url, "rts", NOW)
    row = asyncio.run(pzk.check_lot(None, "rts", lot, NOW, False, {}))
    assert row["result"] == "needs_review"
    assert row["unverified_evidence"]
    lot, = register_card(small_card(place="Московская обл., г. Балашиха"), url, "rts", NOW)
    row = asyncio.run(pzk.check_lot(None, "rts", lot, NOW, False, {}))
    assert row["result"] == "open_match"
    assert row["evidence"][0]["locator"] == "позиция 1"
    assert not register_card(small_card(status="снята с площадки"), url, "rts", NOW)


def test_local_documents_are_checked_when_primary_file_is_unavailable(tmp_path):
    class Blocked:
        async def read_public(self, *args, **kwargs):
            raise AccessDenied("Диагностика доступа без скачивания")

    root = tmp_path.resolve()
    directory = root / "eis" / NUMBER
    directory.mkdir(parents=True)
    path = directory / "Ведомость.zip"
    path.write_bytes(archive_with_pzk())
    lot, = register_card(eis_card(), NOTICE, "eis", NOW)
    row = asyncio.run(pzk.check_lot(Blocked(), "eis", lot, NOW, False, {}, root))
    assert row["result"] == "open_match"
    assert Path(row["evidence"][0]["file"]) == path
    assert any("Диагностика доступа" in doc.get("issue", "") for doc in row["documents"])


def test_register_rejects_replaced_links_and_expired_notices():
    with pytest.raises(ValueError):
        register_file(ATTACHMENT.replace("zakupki.gov.ru", "example.org"), "eis")
    with pytest.raises(ValueError, match="ссылку на ожидаемое извещение"):
        register_card(eis_card().replace(NUMBER.encode(), b"0173100000126000999"), NOTICE, "eis", NOW)
    lot, = register_card(eis_card(deadline="08.12.2026 11:59"), NOTICE, "eis", NOW)
    result = asyncio.run(pzk.check_lot(None, "eis", lot, NOW, False, {}))
    assert result["result"] == "expired"


def test_eis_keeps_distinct_addresses_and_unshown_tail():
    place = 'г. Москва, ул. Учебная<br/>Тверская область, г. Тверь<div class="note">и ещё 2</div>'
    lot, = register_card(eis_card(place=place), NOTICE, "eis", NOW)
    assert lot.places == ("г. Москва, ул. Учебная", "Тверская область, г. Тверь", "и ещё 2")
    assert pzk.places_state(lot.places) == "unknown"
    lot, = register_card(eis_card(place="обл. Московская, г.о. Электросталь"), NOTICE, "eis", NOW)
    assert pzk.places_state(lot.places) == "local"
