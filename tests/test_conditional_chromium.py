import os

import httpx
import pytest

from scripts.conditional_chromium import render
from scripts.deep_crawl_research import BudgetReached, Network
from scripts.run_hybrid_study import describe


@pytest.mark.skipif(not os.environ.get("PLAYWRIGHT_BROWSERS_PATH"), reason="Требуется Chromium")
def test_offline_browser_fetches_only_authorized_resources(tmp_path):
    seen = []

    def handle(request):
        assert request.url.host == "example.test"
        seen.append(request.url.path)
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /denied.js")
        if request.url.path == "/app.js":
            return httpx.Response(200, text="document.querySelector('h1').textContent = 'Rendered Project';",
                                  headers={"Content-Type": "application/javascript"})
        if request.url.path == "/":
            return httpx.Response(200, text="""<h1>Shell</h1><script src="/app.js"></script>
                <script src="/denied.js"></script><script src="https://outside.test/no.js"></script>
                <img src="/image.jpg"><iframe src="/frame"></iframe>""",
                headers={"Content-Type": "text/html"})
        pytest.fail(f"Неожиданный сетевой запрос {request.url}")

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        state = {"requests": []}
        network = Network(tmp_path / "ledger.json", state, "B", ["example.test"], {}, client, verify=lambda _: True)
        snapshots, failures = render(network, ["https://example.test/"])
    assert snapshots and "Rendered Project" in snapshots[0][1]
    assert seen == ["/robots.txt", "/", "/app.js"]
    assert [event["kind"] for event in state["requests"]] == ["robots", "navigation", "script"]
    assert any("robots.txt" in row["reason"] for row in failures)


def test_saved_project_recognized_from_path_and_heading():
    page = {"url": "https://example.test/project-home", "title": "Проект Сосновый дом",
            "project_candidate": False, "depth": 1}
    assert describe(page, "# Проект Сосновый дом\nОписание").get("project_candidate")
    assert describe(dict(page, url="https://example.test/projects/", title="Проекты"),
                    "# Проекты\nОписание")["project_candidate"] is False


@pytest.mark.skipif(not os.environ.get("PLAYWRIGHT_BROWSERS_PATH"), reason="Требуется Chromium")
def test_browser_stops_on_429(tmp_path, monkeypatch):
    calls = []

    def handle(request):
        calls.append(request.url.path)
        return httpx.Response(404 if request.url.path == "/robots.txt" else 429)

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        net = Network(tmp_path / "ledger.json", {"requests": []}, "B", ["example.test"], {}, client,
                      verify=lambda _: True)
        monkeypatch.setattr(net, "cooldown", lambda: 0)
        snapshots, _ = render(net, ["https://example.test/", "https://example.test/project/"])
    assert snapshots == []
    assert calls == ["/robots.txt", "/"]
    assert net.state["blocked"] == "HTTP 429"


def test_shared_navigation_and_resource_caps(tmp_path, monkeypatch):
    seen = []

    def handle(request):
        seen.append(request.url.path)
        return httpx.Response(200, text="data", headers={"Content-Type": "application/javascript"})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        net = Network(tmp_path / "ledger.json", {"requests": []}, "B", ["example.test"], {}, client,
                      verify=lambda _: True)
        monkeypatch.setattr(net, "cooldown", lambda: 0)
        for _ in range(16):
            net.send("https://example.test/", "navigation")
        net.loader = "chromium"
        for _ in range(3):
            net.send("https://example.test/", "navigation")
        with pytest.raises(BudgetReached, match="Chromium"):
            net.send("https://example.test/", "navigation")
        for _ in range(12):
            net.send("https://example.test/app.js", "script")
        with pytest.raises(BudgetReached, match="ресурсов"):
            net.send("https://example.test/app.js", "script")
        net.loader = "html"
        net.send("https://example.test/", "navigation")
        with pytest.raises(BudgetReached, match="навигаций"):
            net.send("https://example.test/", "navigation")
    assert len(seen) == 32
