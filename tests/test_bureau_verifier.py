import json
import subprocess
from pathlib import Path

import httpx
import pytest
from bs4 import BeautifulSoup
from openpyxl import load_workbook

from bureau_verifier.core import verify
from bureau_verifier.dns import Resolver, _doh, addresses, classify
from bureau_verifier.identity import evaluate
from bureau_verifier.inputs import group_rows, normalize
from bureau_verifier.report import excel, validate
from bureau_verifier.web import Web


@pytest.mark.parametrize(("payload", "expected"), [
    ({"Status": 3, "Authority": [{"type": 6, "TTL": 900, "data": "a b 1 2 3 4 120"}]}, "NXDOMAIN"),
    ({"Status": 0, "Answer": [{"type": 5, "data": "alias.example."}]}, "NODATA"),
    ({"Status": 2}, "SERVFAIL"),
])
def test_dns_negative_codes(payload, expected):
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=payload))
    with httpx.Client(transport=transport) as client:
        observation = _doh("example.com", "A", client)
    assert observation["rcode"] == expected
    if expected == "NXDOMAIN":
        assert observation["negative_ttl_seconds"] == 120


def test_dns_timeout_and_error(monkeypatch):
    def fail(host, family):
        if family == "A":
            raise subprocess.TimeoutExpired("powershell", 9)
        raise OSError("No resolver")

    monkeypatch.setattr("bureau_verifier.dns._windows", fail)
    results = Resolver().query("example.com")
    assert [r["rcode"] for r in results] == ["TIMEOUT", "RESOLVER_ERROR"]
    assert all(r["resolver"] == "system" and r["observed_at"] for r in results)
    assert not addresses(results)


@pytest.mark.parametrize("value", ["", "ftp://example.com", "https://@example.com", "https://a.com b.com"])
def test_invalid_address(value):
    with pytest.raises(ValueError):
        normalize(value)


def test_idn_path_port_and_grouping():
    assert normalize("  ПРИМЕР.РФ:443/офис?x=1#about  ") == "https://xn--e1afmkfd.xn--p1ai/%D0%BE%D1%84%D0%B8%D1%81?x=1"
    assert normalize("https://example.com:8443/path") == "https://example.com:8443/path"
    first = dict(company="Бюро", city="Город", book="a.xlsx", sheet="Лист", row=1, raw_url="example.com/a")
    other = dict(first, row=3, raw_url="example.com/b")
    groups = group_rows([first, dict(first, row=2), other])
    assert len(groups) == 2
    assert [len(group["sources"]) for group in groups] == [2, 1]


class FixtureDNS:
    def __init__(self, address="93.184.216.34"):
        self.address = address

    def query(self, host):
        return [dict(observed_at="2026-12-05T05:00:00+00:00", query_name=host, rrtype="A",
                     resolver="system", rcode="NOERROR", elapsed_ms=1, answers=[self.address])]


def test_ttl_and_controls():
    def window(minute):
        return [dict(rrtype=family, resolver=route, rcode="NXDOMAIN", answers=[],
                     observed_at=f"2026-12-05T05:{minute}:00+00:00", negative_ttl_seconds=900)
                for route in ["system", "cloudflare"] for family in ["A", "AAAA"]]

    assert classify([window("00"), window("14")], controls_ok=True, historical=True)[:2] == ("domain", "undetermined")
    assert classify([window("00"), window("16")], controls_ok=True, historical=True)[:2] == ("domain", "permanent")
    assert classify([window("00"), window("16")], controls_ok=False, historical=True)[:2] == ("undetermined", "undetermined")


def test_unauthorized_redirect_and_private_address():
    calls = []

    def send(url, ip):
        calls.append(url)
        if url.endswith("/robots.txt"):
            return 404, None, "text/plain", ""
        return 301, "https://other.example/new", "text/html", ""

    def note(*args, **kwargs):
        return "e1"

    web = Web(FixtureDNS(), {"first.example": 0}, send)
    assert web.examine("https://first.example/", note)[:2] == ("blocked_by_policy", "https://other.example/new")
    assert calls == ["https://first.example/robots.txt", "https://first.example/"]
    blocked = Web(FixtureDNS("192.168.10.1"), {"first.example": 0}, send)
    assert blocked.examine("https://first.example/", note)[0] == "blocked_by_policy"
    assert len(calls) == 2


def test_identity_conflict_and_parking():
    record = dict(company="Бюро Сфера", city="Москва", inn="1000000000", identity_source_ref="local:test")
    note = lambda *args, **kwargs: "e1"
    port = '<title>Бюро Сфера</title><p>ИНН: 1000000000</p><address>г. Казань</address>'
    assert evaluate(record, "https://example.com/", BeautifulSoup(port, "html.parser"), note)[1]["status"] == "review"
    parked = BeautifulSoup("<title>This domain is for sale</title>", "html.parser")
    assert evaluate(record, "https://example.com/", parked, note)[0] == "detected"
    assert evaluate(record, "https://example.com/", None, note)[1]["score"] is None


def test_directory_and_export(tmp_path):
    row = dict(company="=Сфера", city="Москва", organization_id="org", book="a.xlsx",
               sheet="Лист", row=1, raw_url="bad address")
    directory = [dict(organization_id="org", url="example.com", source_ref="https://catalog.example/card",
                      observed_at="2026-12-05T05:00:00+00:00")]
    dns = FixtureDNS()
    document, = verify([row], "sample", dns, Web(dns, {}), directory=directory)
    schema = json.loads((Path(__file__).parents[1] / "bureau_verifier" / "verification.schema.json").read_text(encoding="utf-8"))
    validate(document, schema)
    assert document["initial_candidate_id"] is None
    assert document["recommended_candidate_id"] is None
    assert document["candidates"][0]["decision"] == "pending"
    assert any(e["source_ref"] == directory[0]["source_ref"] for e in document["evidence"])
    assert any(q["candidate_id"] == document["candidates"][0]["id"] for q in document["review_queue"])
    path = tmp_path / "report.xlsx"
    excel(path, [document], set())
    with path.open("rb") as stream:
        book = load_workbook(stream)
        assert book["Реестр"]["B2"].data_type == "s"
        assert book["Реестр"]["B2"].value == row["company"]
        assert book["Кандидаты"].max_row == 2
        book.close()


def test_recommendation_requires_identity_and_human_decision():
    row = dict(company="Бюро Сфера", city="Москва", organization_id="org", book="a.xlsx",
               sheet="Лист", row=1, raw_url="old.example", inn="1000000000", identity_source_ref="local:test")
    reference = "https://catalog.example/card"
    date = "2026-12-05T05:00:00+00:00"
    entries = [dict(organization_id="org", url="new.example", source_ref=reference, observed_at=date)]
    decisions = [dict(organization_id="org", url="new.example", outcome="recommended",
                      author="Оператор", rationale="Сверены название, город и ИНН",
                      source_ref="local:test-review", decided_at=date)]

    def send(url, ip):
        if url.endswith("/robots.txt"):
            return 404, None, "text/plain", ""
        return 200, None, "text/html", "<title>Бюро Сфера</title><p>ИНН: 1000000000</p><address>г. Москва</address>"

    dns = FixtureDNS()
    web = Web(dns, {"new.example": 0}, send)
    document, = verify([row], "sample", dns, web, directory=entries, decisions=decisions)
    assert document["initial_candidate_id"] == "c1"
    assert document["recommended_candidate_id"] == "c2"
    assert document["candidates"][1]["ownership"]["score"] == 95
    assert document["source_rows"][0]["raw_url"] == "old.example"
    with pytest.raises(ValueError, match="подтверждённой принадлежностью"):
        list(verify([row], "sample", dns, Web(dns, {}), directory=entries, decisions=decisions))
