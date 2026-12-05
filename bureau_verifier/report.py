"""Проверка ссылок и локальный Excel-отчёт."""

from collections import Counter

from jsonschema import Draft202012Validator
from openpyxl import Workbook


def validate(document, schema):
    Draft202012Validator(schema, format_checker=Draft202012Validator.FORMAT_CHECKER).validate(document)
    for field in ("evidence", "candidates", "review_queue"):
        objects = document[field]
        if len({item["id"] for item in objects}) != len(objects):
            raise ValueError(f"Повтор идентификатора в {field}")
    evidence_ids = {item["id"] for item in document["evidence"]}
    candidate_ids = {item["id"] for item in document["candidates"]}

    def check(value):
        if isinstance(value, dict):
            if not set(value.get("evidence_ids", [])) <= evidence_ids:
                raise ValueError("Ссылка на отсутствующее основание")
            for key, child in value.items():
                if key.endswith("candidate_id") and child and child not in candidate_ids:
                    raise ValueError("Ссылка на отсутствующий кандидат")
                check(child)
        elif isinstance(value, list):
            for item in value:
                check(item)

    check(document)


def excel(path, docs, controls):
    book = Workbook()
    summary = book.active
    summary.title = "Итоги"
    registry = book.create_sheet("Реестр")
    review = book.create_sheet("Ручная проверка")
    candidates = book.create_sheet("Кандидаты")
    evidence = book.create_sheet("Наблюдения")
    sources = book.create_sheet("Исходные строки")

    def add(sheet, *values):
        sheet.append(list(values))
        for cell in sheet[sheet.max_row]:
            if isinstance(cell.value, str):
                cell.data_type = "s"

    add(summary, "Раздел", "Значение", "Количество")
    add(registry, "ID", "Организация", "Исходный URL", "Проверенный URL", "Доступность", "Принадлежность",
        "Профиль", "Балл", "Правила", "Город офиса", "Специализация", "Дата", "Основания", "Прогон")
    add(review, "ID организации", "Задача", "Кандидат", "Причина и действие", "Приоритет", "Статус",
        "Следующая сверка", "Решение", "Автор", "Дата", "Основания", "Обоснование решения")
    add(candidates, "ID организации", "Кандидат", "URL", "Источник", "Конечный URL", "Доступность",
        "Парковка", "Принадлежность", "Балл", "Решение", "Основания")
    add(evidence, "ID организации", "Наблюдение", "Кандидат", "Тип", "Дата", "Имя", "URL", "Источник",
        "Пояснение", "Ответ DNS", "Тип DNS", "Резолвер", "Ответы", "TTL", "Ошибка ОС", "мс", "HTTP", "Шаг", "Переход")
    add(sources, "ID организации", "Книга", "Лист", "Строка", "Исходный URL")
    counts = Counter()

    def join(items):
        return ", ".join(items)

    for document in docs:
        oid = document["organization_id"]
        initial = next((c for c in document["candidates"] if c["id"] == document["initial_candidate_id"]), {})
        match = initial.get("ownership", {})
        profile = document["profile"]
        counts["Доступность", initial.get("availability", "not_checked")] += 1
        counts["Принадлежность", match.get("status", "unestablished")] += 1
        counts["Профиль", profile["status"]] += 1
        if initial and oid not in controls:
            for dns in document["dns_diagnostics"]:
                if dns["candidate_id"] == initial["id"]:
                    counts["Причина DNS", dns["cause"]] += 1
                    counts["Длительность DNS", dns["duration"]] += 1
        refs = set(initial.get("evidence_ids", [])) | set(profile["office_city"]["evidence_ids"]) | set(profile["specialization"]["evidence_ids"])
        add(registry, oid, document["organization_name"], document["source_rows"][0]["raw_url"],
            initial.get("final_url"), initial.get("availability", "not_checked"),
            match.get("status", "unestablished"), profile["status"], match.get("score"),
            match.get("rule_version"), join(profile["office_city"]["observed"]),
            join(profile["specialization"]["observed"]), document["checked_at"],
            join(sorted(refs)), document["run_id"])
        for task in document["review_queue"]:
            decision = task["decision"] or {}
            add(review, oid, task["id"], task["candidate_id"], task["reason"], task["priority"], task["status"],
                task["next_check_at"], decision.get("outcome"), decision.get("author"), decision.get("decided_at"),
                join(task["evidence_ids"]), decision.get("rationale"))
        for candidate in document["candidates"]:
            add(candidates, oid, candidate["id"], candidate["url"], candidate["source"], candidate["final_url"],
                candidate["availability"], candidate["parking"], candidate["ownership"]["status"],
                candidate["ownership"]["score"], candidate["decision"], join(candidate["evidence_ids"]))
        for item in document["evidence"]:
            fields = ("id", "candidate_id", "kind", "observed_at", "query_name", "url", "source_ref", "summary",
                      "rcode", "rrtype", "resolver", "answers", "negative_ttl_seconds", "os_error", "elapsed_ms",
                      "http_status", "hop", "redirect_to")
            add(evidence, oid, *(join(item.get(key, [])) if key == "answers" else item.get(key) for key in fields))
        for row in document["source_rows"]:
            add(sources, oid, *(row[field] for field in ("book", "sheet", "row", "raw_url")))

    add(summary, "Прогон", docs[0]["run_id"])
    add(summary, "Дата", docs[-1]["checked_at"])
    add(summary, "Выборка", "Организации", len(docs))
    add(summary, "Выборка", "Контроли", len(controls))
    for (metric, value), count in sorted(counts.items()):
        add(summary, metric, value, count)
    for sheet in book:
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = sheet.dimensions
        for column in sheet.columns:
            longest = max(len(str(cell.value or "")) for cell in column)
            sheet.column_dimensions[column[0].column_letter].width = min(58, max(13, longest + 2))
    book.save(path)
