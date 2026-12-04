import json
from pathlib import Path

import pytest

from ai_profile_extractor.__main__ import main, run
from ai_profile_extractor.inputs import InputError
from ai_profile_extractor.profile import build_profile


SITE = "https://studio.example"
CARD = f"{SITE}/projects/example"
DATE = "2026-12-04T10:00:00+03:00"


def page(url, path, **extra):
    return {
        "url": url, "final_url": url, "fetched_at": DATE, "markdown_clean": path,
        "markdown_raw": path, "stale": False, **extra,
    }


def index_at(directory, *, markdown=None, **extra):
    directory.mkdir(parents=True, exist_ok=True)
    if markdown:
        for filename, text in markdown.items():
            path = directory / filename
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
    index = directory / "result.json"
    index.write_text(json.dumps({
        "version": "0.2.0", "url": SITE, "run_at": DATE, "status": "Успех",
        "name": "Студия Пример", "city": "Москва", "pages": [], "projects": [], **extra,
    }), encoding="utf-8")
    return index


def test_batch_continues_after_missing_malformed_and_unsupported_indexes(tmp_path):
    root = tmp_path / "in"
    good = index_at(root / "good")
    original = good.read_bytes()
    index_at(root / "old", version="0.1.0")
    index_at(root / "broken").write_text("{", encoding="utf-8")
    (root / "missing").mkdir()
    out = tmp_path / "out"

    assert main([str(root), "--output", str(out)]) == 1
    summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    assert (summary["profile_count"], summary["error_count"]) == (1, 3)
    assert {row["reason"] for row in summary["sites"] if row["status"] == "error"} == {
        "Неподдерживаемая версия выгрузки", "Не удалось прочитать JSON индекса", "Индекс отсутствует",
    }
    assert (out / "good.profile.json").is_file()
    assert good.read_bytes() == original
    with pytest.raises(InputError, match="Каталог результатов"):
        run(good, good.parent / "out")


def test_stale_bad_and_missing_markdown_and_raw_fallback(tmp_path):
    (tmp_path / "outside.md").write_text("Архитектурный стиль: модернизм", encoding="utf-8")
    index = index_at(
        tmp_path / "site",
        markdown={"raw.md": "Услуги: Архитектурное проектирование", "stale.md": "Ценовой сегмент: премиум"},
        pages=[
            {**page(SITE, "../outside.md"), "markdown_raw": "raw.md"},
            page(f"{SITE}/old", "stale.md") | {"stale": True},
            page(f"{SITE}/missing", "missing.md"),
        ],
    )
    profile = build_profile(index)
    fields = profile["fields"]
    assert fields["architectural_styles"]["status"] == fields["price_segment"]["status"] == "unknown"
    assert fields["services"]["value"] == ["Архитектурное проектирование"]
    assert fields["services"]["observations"][0]["evidence"][0]["path"] == "raw.md"
    assert {item["code"] for item in profile["issues"]} == {
        "stale_page", "missing_markdown", "invalid_markdown_path",
    }


@pytest.mark.parametrize(
    ("status_line", "expected"), [
        ("Статус: построен", ["Казань"]),
        ("Статус: в работе", None),
        ("Площадь: 500 м²", None),
        ("Статус: завершён\nПроект не завершён", None),
    ],
)
def test_completed_project_requires_explicit_status(tmp_path, status_line, expected):
    index = index_at(
        tmp_path / "site",
        markdown={
            "about.md": "# О бюро\nГород офиса: Москва\n[Дом Пример](https://studio.example/projects/example)",
            "card.md": f"# Дом Пример\n{status_line}\n![Минимализм](image.jpg)\nУникальный роскошный проект",
        },
        pages=[page(SITE, "about.md"), page(CARD, "card.md")],
        projects=[{
            "name": "Дом Пример", "city": "Казань", "source_url": SITE, "url": CARD,
            "visited": True, "field_sources": {"name": SITE, "city": CARD},
        }],
    )
    fields = build_profile(index)["fields"]
    assert fields["office_city"]["value"] == "Москва"
    assert fields["price_segment"]["value"] is None
    assert fields["architectural_styles"]["value"] is None
    geography = fields["completed_project_geography"]
    assert geography["value"] == expected
    if expected:
        city, name, status = geography["observations"][0]["evidence"]
        assert (city["url"], name["url"], status["url"]) == (CARD, SITE, CARD)
        assert city["locator"]["json_pointer"] == "/projects/0/city"
        assert name["locator"]["json_pointer"] == "/projects/0/name"
        assert name["observed_at"] == DATE
        assert status["locator"]["line"] == 2


def test_completed_section_requires_project_membership(tmp_path):
    other = f"{SITE}/projects/draft"
    index = index_at(
        tmp_path / "site",
        markdown={"listing.md": (
            "# Реализованные проекты\n[Дом Пример 100 м²](/projects/example)\n"
            "# Концепции\n[Дом Черновик](/projects/draft)\n"
        )},
        pages=[page(SITE, "listing.md")],
        projects=[
            {"name": "Дом Пример", "city": "Казань", "url": CARD, "source_url": SITE},
            {"name": "Дом Черновик", "city": "Тула", "url": other, "source_url": SITE},
        ],
    )
    geography = build_profile(index)["fields"]["completed_project_geography"]
    assert geography["value"] == ["Казань"]
    assert [entry["locator"]["line"] for entry in geography["observations"][0]["evidence"][2:]] == [1, 2]


def test_unfinished_card_conflicts_with_completed_listing(tmp_path):
    index = index_at(
        tmp_path / "site",
        markdown={
            "listing.md": "# Реализованные проекты\n[Дом Пример](/projects/example)",
            "card.md": "# Дом Пример\nСтатус: строится",
        },
        pages=[page(SITE, "listing.md"), page(CARD, "card.md")],
        projects=[{"name": "Дом Пример", "city": "Казань", "url": CARD, "source_url": SITE, "visited": True}],
    )
    profile = build_profile(index)
    assert profile["fields"]["completed_project_geography"]["value"] is None
    assert {"code": "field_conflict", "location": "/projects/0"} in profile["issues"]


def test_project_name_and_image_alt_do_not_imply_building_type_or_style(tmp_path):
    index = index_at(
        tmp_path / "site",
        markdown={"listing.md": "# Проекты\n### Квартира в ЖК «Грин Парк»\n"
                 "[![Квартира в стиле неоклассика](photo.jpg)](/projects/example)"},
        pages=[page(SITE, "listing.md", sections={"Проекты": "заголовок"})],
    )
    fields = build_profile(index)["fields"]
    assert fields["building_types"]["value"] == ["Квартиры"]
    assert fields["architectural_styles"]["value"] is None


def test_fields_conflict_duplicates_and_schema(tmp_path):
    index = index_at(
        tmp_path / "site",
        markdown={"clean.md": "\n".join((
            "НазваниЕ компании: СТУДИЯ ПРИМЕР",
            "Официальный сайт: https://studio.example/",
            "Город офиса: Казань",
            "Описание компании: Разрабатываем архитектурные проекты.",
            "Специализация: Реконструкция",
            "Услуги: Проектирование; проектирование",
            "Типы объектов: Музеи, Театры",
            "Ценовой сегмент: Средний",
            "Архитектурный стиль: Конструктивизм",
        ))},
        pages=[page(SITE, "clean.md")],
    )
    out = tmp_path / "out"
    assert main([str(index), "--output", str(out)]) == 0
    result = out / "site.profile.json"
    initial = result.read_bytes()
    assert main([str(index), "--output", str(out)]) == 0
    assert result.read_bytes() == initial
    profile = json.loads(initial)
    fields = profile["fields"]
    assert fields["office_city"]["status"] == "needs_review"
    assert fields["office_city"]["value"] is None
    assert {claim["value"] for claim in fields["office_city"]["observations"]} == {"Москва", "Казань"}
    assert len(fields["company_name"]["observations"][0]["evidence"]) == 2
    assert fields["official_website"]["status"] == "observed"
    assert fields["services"]["value"] == ["Проектирование"]
    assert fields["specializations"]["value"] == ["Реконструкция"]
    assert fields["building_types"]["value"] == ["Музеи", "Театры"]
    assert fields["price_segment"]["value"] == "Средний"
    assert fields["architectural_styles"]["value"] == ["Конструктивизм"]
    assert fields["company_description"]["value"] == "Разрабатываем архитектурные проекты."
    jsonschema = pytest.importorskip("jsonschema")
    schema_file = Path(__file__).resolve().parents[1] / "openspec/changes/add-ai-profile-extractor/profile.schema.json"
    schema = json.loads(schema_file.read_text(encoding="utf-8"))
    validator = jsonschema.Draft202012Validator
    validator(schema, format_checker=validator.FORMAT_CHECKER).validate(profile)
