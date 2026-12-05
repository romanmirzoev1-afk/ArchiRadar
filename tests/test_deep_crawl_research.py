import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from scripts import deep_crawl_research as study
from scripts.deep_crawl_metrics import report_site
from scripts.verify_bureau_sites import brand
from bs4 import BeautifulSoup


@pytest.fixture(autouse=True)
def fast_clock(monkeypatch):
    elapsed = [0]
    monkeypatch.setattr(study, "time", lambda: 100 + elapsed[0])
    monkeypatch.setattr(study, "monotonic", lambda: 100 + elapsed[0])
    monkeypatch.setattr(study, "sleep", lambda seconds: elapsed.__setitem__(0, elapsed[0] + seconds))
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    monkeypatch.setenv("CRAWL4_AI_BASE_DIRECTORY", str(study.Path.cwd()))
    return elapsed


def test_local_stand_records_robots_and_halts_on_429(tmp_path, fast_clock):
    visits = []

    class Fixture(BaseHTTPRequestHandler):
        def do_GET(self):
            visits.append(self.path)
            status, body = {
                "/robots.txt": (200, b"User-agent: *\nDisallow: /hidden\nCrawl-delay: 7"),
                "/": (200, b"<h1>Architecture</h1>"),
                "/rate": (429, b""),
            }[self.path]
            self.send_response(status)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as server, httpx.Client(trust_env=False) as client:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            state = {"requests": []}
            network = study.Network(tmp_path / "ledger.json", state, "A", ["127.0.0.1"],
                                    {}, client, verify=lambda _: True)
            assert network.page(base + "/")[1] == 200
            with pytest.raises(study.RobotsDenied):
                network.page(base + "/hidden")
            with pytest.raises(study.AccessStopped, match="429"):
                network.page(base + "/rate")
            with pytest.raises(study.AccessStopped):
                network.page(base + "/")
            assert visits == ["/robots.txt", "/", "/rate"]
            assert fast_clock[0] == 14
            assert [r["kind"] for r in state["requests"]] == ["robots", "navigation", "navigation"]
        finally:
            server.shutdown()
            thread.join()


def test_redirect_outside_allowlist_does_not_send(tmp_path):
    visits = []

    def handle(request):
        visits.append(request.url.host)
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="")
        return httpx.Response(302, headers={"location": "https://outside.example/"})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        network = study.Network(tmp_path / "ledger.json", {"requests": []}, "A",
                                ["example.org"], {}, client, verify=lambda _: True)
        with pytest.raises(study.RobotsDenied):
            network.page("https://example.org/")
        assert visits == ["example.org", "example.org"]


def test_independent_limits_and_global_block(tmp_path, monkeypatch):
    monkeypatch.setattr(study, "AUX_LIMIT", 1)
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200))) as client:
        state = {"requests": []}
        network = study.Network(tmp_path / "ledger.json", state, "A", ["example.org"],
                                {}, client, verify=lambda _: True)
        for _ in range(5):
            network.send("https://example.org/", "navigation")
        with pytest.raises(study.BudgetReached):
            network.send("https://example.org/", "navigation")
        network.send("https://example.org/robots.txt", "robots")
        with pytest.raises(study.BudgetReached):
            network.send("https://example.org/robots.txt", "robots")
        assert len(state["requests"]) == 6
        state["blocked"] = "HTTP 429"
        network.mode = "B"
        with pytest.raises(study.AccessStopped):
            network.send("https://example.org/", "navigation")


def test_source_ceiling_applies_across_modes(tmp_path):
    endpoint = "https://example.org/"
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(200, text="")

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        state = {"requests": []}
        network = study.Network(tmp_path / "ledger.json", state, "A", ["example.org"],
                                {"max_navigations_total": 7}, client, verify=lambda _: True)
        for _ in range(5):
            network.send(endpoint, "navigation")
        network.mode = "B"
        for _ in range(2):
            network.send(endpoint, "navigation")
        network.mode = "C"
        with pytest.raises(study.BudgetReached):
            network.send(endpoint, "navigation")
        assert len(calls) == 7


def test_long_source_pause_defers_without_leaking_request(tmp_path, fast_clock):
    seen = []

    def handle(request):
        seen.append(request.url.path)
        return httpx.Response(200, text="User-agent: *\nCrawl-delay: 80")

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        state = {"requests": []}
        network = study.Network(tmp_path / "ledger.json", state, "B", ["example.org"],
                                {}, client, verify=lambda _: True)
        with pytest.raises(study.Deferred, match="Обязательная пауза"):
            network.page("https://example.org/")
        assert seen == ["/robots.txt"] and fast_clock[0] == 0
        assert state["known_delay"] == 80
        fast_clock[0] = 80
        restarted = study.Network(tmp_path / "ledger.json", state, "B", ["example.org"],
                                  {}, client, verify=lambda _: True)
        assert restarted.page("https://example.org/")[1] == 200
        assert seen == ["/robots.txt", "/"]


def test_resume_after_host_sleep_restores_frontier(tmp_path, fast_clock, monkeypatch):
    endpoint = "https://example.org/"
    seen = []

    def handle(request):
        seen.append(request.url.path)
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, text='<h1>Title</h1><a href="/about">About</a>',
                              headers={"content-type": "text/html"})

    prior_sleep = study.sleep
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        state = {"requests": []}
        network = study.Network(tmp_path / "ledger.json", state, "B", ["example.org"],
                                {}, client, verify=lambda _: True)
        end = [0]
        monkeypatch.setattr(study, "monotonic", lambda: end[0])

        def jump(seconds):
            prior_sleep(seconds + 25_620)
            end[0] += seconds + 25_620

        monkeypatch.setattr(study, "sleep", jump)
        first = study.crawl(network, "B", endpoint, tmp_path)
        assert first["deferred"] and seen == ["/robots.txt"]
        assert first["wait_events"][0]["observed"] > 25_000
        assert state["progress"]["B"]["queue"][0][0] == endpoint
        def resume_sleep(seconds):
            prior_sleep(seconds)
            end[0] += seconds

        monkeypatch.setattr(study, "sleep", resume_sleep)
        restarted = study.Network(tmp_path / "ledger.json", state, "B", ["example.org"],
                                  {}, client, verify=lambda _: True)
        result = study.crawl(restarted, "B", endpoint, tmp_path)
        assert not result["deferred"] and result["navigation"] == 2
        assert seen == ["/robots.txt", "/robots.txt", "/", "/about"]


def test_brand_matches_company_signal_without_generic_words():
    doc = BeautifulSoup('<title>Студия Дизайна Acme</title>', "html.parser")
    assert brand({"company": "Архитектурное бюро ACME"}, doc)[0] == "acme"
    assert brand({"company": "Архитектурное бюро Bell"}, doc)[0] == ""


def test_private_destination_never_reaches_transport(tmp_path):
    def unexpected_request(_):
        pytest.fail("Запрос к непубличному адресу передан транспорту")

    with httpx.Client(transport=httpx.MockTransport(unexpected_request)) as client:
        state = {"requests": []}
        network = study.Network(tmp_path / "ledger.json", state, "A", ["example.org"],
                                {}, client, verify=lambda _: False)
        with pytest.raises(study.AccessStopped, match="публичным"):
            network.page("https://example.org/")
        assert not state["requests"]


def test_resume_preserves_finished_domain_and_isolates_error(tmp_path, monkeypatch):
    executed = []

    def runner(network, mode, start, output):
        if "broken" in start:
            raise RuntimeError("interrupted")
        executed.append((start, mode))
        return {"pages": [], "attempts": []}

    run = study.run_site
    monkeypatch.setattr(study, "run_site", lambda job: run(job, runner=runner))

    def job(host):
        return (f"https://{host}/", tmp_path, {"hosts": [host]}, "A")

    assert study.safe_site(job("broken.example"))[1] == "RuntimeError"
    assert study.safe_site(job("working.example"))[1] is None
    assert study.safe_site(job("working.example"))[1] is None
    assert executed == [("https://working.example/", "A")]
    assert (tmp_path / "errors/broken.example.json").is_file()


def test_retry_empty_timeout_once_keeps_original_ledger(tmp_path):
    modes = []

    def runner(network, mode, start, output):
        modes.append(mode)
        mark = len(modes)
        network.state["requests"].append({"kind": "navigation", "mode": mode, "url": start})
        network.persist()
        return {"pages": [], "attempts": [{"status": "ReadTimeout"}], "seconds": mark}

    job = ("https://example.org/", tmp_path, {"hosts": ["example.org"]}, "C")
    study.run_site(job, runner=runner)
    study.run_site((*job, True), runner=runner)
    study.run_site((*job, True), runner=runner)
    root = tmp_path / "C/example.org"
    assert study.load(root / "result.before-retry.json")["seconds"] == 1
    updated = study.load(root / "result.json")
    assert updated["seconds"] == 3 and len(updated["attempts"]) == 2
    assert len(study.load(tmp_path / "state/example.org.json")["requests"]) == 2
    assert modes == ["C", "C"]


def test_markdown_and_depth_from_fixture(tmp_path):
    url = "https://example.org/"

    def handle(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, text="<h1>Portfolio</h1><p>Concrete.</p>",
                              headers={"content-type": "text/html"})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        network = study.Network(tmp_path / "ledger.json", {"requests": []}, "A",
                                ["example.org"], {}, client, verify=lambda _: True)
        result = study.crawl(network, "A", url, tmp_path)
    assert result["navigation"] == result["auxiliary"] == 1
    page = result["pages"][0]
    assert page["depth"] == 0
    assert "Concrete" in (tmp_path / page["clean"]).read_text(encoding="utf-8")


@pytest.mark.parametrize(("mode", "expected"), [("B", 2), ("C", 3)])
def test_policy_depth_reaches_third_transition_only_in_c(tmp_path, mode, expected):
    successors = {"/": "/portfolio/", "/portfolio/": "/portfolio/culture/",
                  "/portfolio/culture/": "/portfolio/culture/library/"}

    def handle(request):
        path = request.url.path
        if path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *")
        link = f'<a href="{successors[path]}">Library projects</a>' if path in successors else ""
        return httpx.Response(200, text=f"<h1>Library</h1>{link}", headers={"content-type": "text/html"})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        network = study.Network(tmp_path / "ledger.json", {"requests": []}, mode,
                                ["example.org"], {}, client, verify=lambda _: True)
        result = study.crawl(network, mode, "https://example.org/", tmp_path)
    assert [page["depth"] for page in result["pages"]] == list(range(expected + 1))


def test_metrics_deduplicate_and_filter_historical_and_award_claims(tmp_path):
    pages = []
    for index, (url, title, text) in enumerate((
        ("/arts/item/theatre", "Утренний театр", "Театр построен в 1916 году по проекту инженера.\n"
         "Мы выполнили комплектацию и организовали поставки.\n"
         "Победители премии деревянной архитектуры в другой номинации."),
        ("/project-duplicate", "Утренний театр", "Зеркало страницы с другим текстом."),
        ("/restoration/item/theatre", "Утренний драматический театр", "Та же карточка из другой рубрики."),
        ("/library", "Библиотека Лесная", "В читальном зале пол облицевали натуральным камнем и уложили шпон.\n"
         "Объект реализован и введён в эксплуатацию в 2024 году.\n"),
    )):
        path = tmp_path / f"{index}.md"
        path.write_text(text, encoding="utf-8")
        pages.append(dict(
            url="https://example.org" + url, project_candidate=True, depth=1, title=title,
            link_label="", fingerprint=str(index), clean=path.name, raw_chars=len(text), sections={}
        ))
    result = dict(host="example.org", mode="B", pages=pages, attempts=[], navigation=4, auxiliary=1)
    summary, _ = report_site(result, tmp_path)
    assert summary["projects"] == 2
    assert summary["materials"] == summary["built"] == summary["procurement"] == 1


@pytest.mark.parametrize("heading", ["Смотрите похожие проекты", "Другие проекты"])
def test_neighbour_materials_are_not_assigned_to_current_project(tmp_path, heading):
    markdown = (
        "# Текущий проект\nВ проекте прихожую отделали натуральным камнем и уложили шпон.\n"
        "[Мягкий мрамор на фасадах соседнего проекта](/portfolio/other)\n"
        f"## {heading}\nИспользовали дерево для пола в другом проекте.\n"
    )
    (tmp_path / "project.md").write_text(markdown, encoding="utf-8")
    page = dict(url="https://example.org/portfolio/current", project_candidate=True, depth=1,
                title="Текущий проект", link_label="", fingerprint="current", clean="project.md",
                raw_chars=len(markdown), sections={})
    result = dict(host="example.org", mode="B", pages=[page], attempts=[], navigation=1, auxiliary=1)
    _, evidence = report_site(result, tmp_path)
    facts = [row[-1] for row in evidence if row[0] == "materials"]
    assert len(facts) == 1 and "камнем" in facts[0] and "мрамор" not in facts[0]
