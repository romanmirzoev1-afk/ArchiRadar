import sys

import pytest

from ai_web_parser import __main__ as cli
from ai_web_parser import menu, pzk, rad


def enter(monkeypatch, *answers):
    remaining = iter(answers)
    monkeypatch.setattr("builtins.input", lambda prompt: next(remaining))


def test_terminal_menu_passes_selected_sources_to_pzk(monkeypatch, capsys):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    enter(monkeypatch, "1", "3, 5", "3, 4 3")
    calls = []
    monkeypatch.setattr(pzk, "main", lambda args: calls.append(args) or 0)

    with pytest.raises(SystemExit) as result:
        cli.main([])

    assert result.value.code == 0
    assert calls == [["--source", "eis", "--source", "rts"]]
    assert "Выберите один или несколько номеров" in capsys.readouterr().out


@pytest.mark.parametrize(("answers", "expected"), [
    (("1", ""), ["pzk"]),
    (("2", "1"), ["tenders", "--source", "fabrikant"]),
    (("2", "2", "1", "https://example.org/lot"), [
        "tenders", "--source", "rad", "--lot-url", "https://example.org/lot",
    ]),
    (("2", "2", "2", '"data/raw/rad results.html"'), [
        "tenders", "--source", "rad", "--search-html", "data/raw/rad results.html",
    ]),
    (("3", "1", "https://example.org"), ["--url", "https://example.org"]),
    (("3", "2", '"data/raw/input sites.csv"'), ["--csv", "data/raw/input sites.csv"]),
    (("3", "3", "sites.csv"), ["--report", "sites.csv"]),
    (("1", "0", "0"), None),
])
def test_menu_choices(monkeypatch, answers, expected):
    enter(monkeypatch, *answers)
    assert menu.select_args() == expected


@pytest.mark.parametrize("error", [EOFError, KeyboardInterrupt])
def test_menu_handles_interrupted_input(monkeypatch, capsys, error):
    def interrupt():
        raise error()

    monkeypatch.setattr(menu, "select_args", interrupt)
    assert cli.main(["--menu"]) is None
    assert "Запуск отменён." in capsys.readouterr().out


def test_existing_tender_command_does_not_open_menu(monkeypatch):
    enter(monkeypatch)
    calls = []
    monkeypatch.setattr(rad, "main", lambda args: calls.append(args) or 0)

    with pytest.raises(SystemExit) as result:
        cli.main(["tenders", "--source", "rad", "--search-html", "rad.html"])

    assert result.value.code == 0
    assert calls == [["--source", "rad", "--search-html", "rad.html"]]


def test_noninteractive_launch_without_args_keeps_usage_error(monkeypatch):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    enter(monkeypatch)

    with pytest.raises(SystemExit) as result:
        cli.main([])

    assert result.value.code == 2
