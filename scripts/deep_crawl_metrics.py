"""Сводка с проверяемыми признаками из сохранённых данных, без сетевого доступа."""

import argparse
import csv
import re
import unicodedata
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

from ai_web_parser.core import write_json
from scripts.deep_crawl_research import MODES, load

GENERIC = re.compile(
    r"^(главная|(?:все |наши )?проекты|наши работы|работы|портфолио|объекты|каталог|portfolio|projects|"
    r"смотреть проект|посмотреть проект|view project|подробнее|жилые интерьеры|"
    r"общественные интерьеры|архитектура|дизайн интерьера|дизайн интерьеров|"
    r"email|e-mail|контакты|contacts|телефон|обратная связь|мы в социальных сетях)$", re.I
)
PATTERNS = {
    "materials": re.compile(r"\b(?:бетон\w*|кирпич\w*|деревянн\w*|древесин\w*|дерев[оау]\b|"
                            r"мрамор\w*|гранит\w*|керамогранит\w*|стекл\w*|травертин\w*|"
                            r"клинкер\w*|натуральн\w* камн\w*|шпон\w*|микроцемент\w*|"
                            r"гипсов\w*|сталь\w*|латун\w*|бронзов\w*|"
                            r"текстильн\w* обо\w*|декоративн\w* штукатурк\w*|"
                            r"керамическ\w* плитк\w*)\b", re.I),
    "built": re.compile(r"\b(?:реализован(?:о|а|ы|ный|ная)?|построен(?:а|о|ы|ный)?|"
                        r"сдан в эксплуатацию|введ[её]н в эксплуатацию|as built|construction completed)\b", re.I),
    "procurement": re.compile(r"\b(?:комплектаци\w*|закупк\w*|закупи\w*|поставк\w*|поставщик\w*)\b", re.I),
    "pricing": re.compile(r"\b[\d\s]{2,}\s*(?:₽|руб\.?|RUB)(?:\b|\s|$)", re.I),
    "location": re.compile(r"(?:расположение|местоположение|город|локация|адрес объекта)\s*[:—-]|\bг\.\s*[А-ЯЁ]", re.I),
}
NEGATIVE = re.compile(r"\b(?:будет|будут|планируется|не был|не реализован|не построен)\b", re.I)
HISTORICAL = re.compile(r"\b(?:памятник архитектуры|первоначальн\w*|исходное назначение|"
                        r"по проекту (?:известного |гражданского )?(?:инженера|архитектора)|"
                        r"в (?:18|19)\d\d году|[XХ][VVIІXХ]+\s*(?:век\w*|вв?\.)|"
                        r"построен(?:а|о|ы)? на (?:принцип\w*|контраст\w*|противопоставлен\w*))", re.I)
AWARD = re.compile(r"\b(?:премии|номинаци\w*|голосовани\w*|конкурс\w*)\b", re.I)
PROCUREMENT_ROLE = re.compile(
    r"\b(?:мы|бюро|команд\w*|студи\w*)\b.{0,90}\b(?:закупи\w*|постави\w*|подобра\w*|"
    r"скомплектова\w*|организова\w*|выполни\w*|участвова\w*|сопровожда\w*|отвеча\w*)\b|"
    r"^комплектаци\w*\s*[:—-]|\b(?:скомплектован\w*|закуплен\w*)\b", re.I
)
EMAIL = re.compile(r"[\w.+-]+@[a-z\d][a-z\d.-]+\.[a-z]{2,}", re.I | re.ASCII)
PHONE = re.compile(r"(?<!\d)(?:\+7|8)[ ()\d.-]{9,18}\d(?!\d)")
LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
PROJECT_ASIDE = re.compile(r"^(?:смотрите\s+)?(?:похожие|другие|следующие|рекомендуемые)\s+проекты\b|"
                           r"^(?:related|other|similar|more)\s+(?:projects?|works?)\b|"
                           r"^(?:готовы обсудить|контакты|обратная связь)\b", re.I)


def normalize(text):
    return " ".join(re.findall(r"\w+", unicodedata.normalize("NFKC", text).casefold().replace("ё", "е")))


def visible_lines(markdown):
    return [" ".join(LINK.sub(r"\1", line).strip(" #*>-|\t").split())
            for line in markdown.splitlines() if not line.lstrip().startswith("![")]


def project_prose(markdown):
    """Извлекает строки карточки, оставляя ссылки на соседей вне основания."""
    for line in markdown.splitlines():
        if line.startswith("#") and PROJECT_ASIDE.search(line.lstrip("# ").strip()):
            break
        if not line.strip() or line.lstrip().startswith(("![", "[![", "[ ![")):
            continue
        stripped = LINK.sub("", line).strip(" #*>-|\t")
        # Уцелевшая разметка вложенных ссылок не является предметным текстом.
        if stripped and not any(mark in stripped for mark in ("![", "](", "https://", "http://")):
            yield " ".join(stripped.split())


def project_title(page, markdown):
    if not page["project_candidate"] or not page["depth"]:
        return ""
    headings = re.findall(r"^#\s+([^\n]+)", markdown, re.M)
    if page["link_label"] and any(normalize(heading) == normalize(page["link_label"]) for heading in headings):
        labels = (page["link_label"], page["title"], *headings)
    else:
        labels = (page["title"], *headings, page["link_label"])
    for label in labels:
        label = " ".join(label.split())
        host = urlsplit(page["url"]).hostname
        if label.casefold().endswith(" | " + host):
            label = label[:-(len(host) + 3)]
        if label and not GENERIC.fullmatch(label) and len(label) >= 5:
            return label
    return ""


def fact_matches(field, line, regex, project):
    if not regex.search(line):
        return False
    if field == "materials":
        return len(normalize(line).split()) >= 6 and not AWARD.search(line)
    if field == "built":
        return not (NEGATIVE.search(line) or HISTORICAL.search(line))
    if field == "procurement" and project:
        return bool(PROCUREMENT_ROLE.search(line)) and not NEGATIVE.search(line)
    return True


def report_site(result, directory, request_log=()):
    loaded = [(page, (directory / page["clean"]).read_text(encoding="utf-8")) for page in result["pages"]]
    projects, names, fingerprints, paths, contacts, sections = {}, set(), set(), set(), set(), set()
    evidence, snippets = [], {}
    for page, markdown in loaded:
        sections.update(page["sections"])
        if title := project_title(page, markdown):
            name, fingerprint = normalize(title), page["fingerprint"]
            path = urlsplit(page["url"]).path.rstrip("/")
            # В каталоге одна карточка /item/<slug> может встречаться в нескольких рубриках.
            if "/item/" in path:
                path = "/item/" + path.split("/item/", 1)[1]
            # Порядок обхода стабилен. Одинаковый заголовок, путь или текст дают одну карточку.
            if name in names or fingerprint in fingerprints or path in paths:
                continue
            names.add(name)
            fingerprints.add(fingerprint)
            paths.add(path)
            projects[page["url"]] = title
            evidence.append(("project", title, page["url"], page["depth"], title))
    line_frequency = {}
    for _page, markdown in loaded:
        for line in set(visible_lines(markdown)):
            line_frequency[line] = line_frequency.get(line, 0) + 1
    counts = dict(descriptions=0, materials=0, built=0, procurement=0, pricing=0,
                  location=0, procurement_service=0)
    contact_sources = set()
    for page, markdown in loaded:
        url, depth = page["url"], page["depth"]
        title = projects.get(url)
        lines = [line for line in visible_lines(markdown) if line and line_frequency[line] == 1]
        page_contacts = {email.casefold() for email in EMAIL.findall(markdown)}
        for phone in PHONE.findall(markdown):
            digits = re.sub(r"\D", "", phone)
            if len(digits) == 11:
                page_contacts.add("7" + digits[1:])
        if page_contacts - contacts and url not in contact_sources:
            contact_sources.add(url)
            evidence.append(("contact", "", url, depth, "Опубликован телефон или адрес электронной почты"))
            contacts.update(page_contacts)
        if title:
            scope = [line for line in project_prose(markdown) if line_frequency.get(line, 1) == 1]
            description = next((line for line in scope if len(line) >= 100 and
                                len(normalize(line).split()) >= 12 and not EMAIL.search(line)), "")
            if description:
                counts["descriptions"] += 1
                evidence.append(("description", title, url, depth, description[:300]))
        for field, regex in PATTERNS.items():
            if field in {"materials", "built", "location"} and not title:
                continue
            sources = scope if title and field in {"materials", "built", "location", "procurement"} else lines
            line = next((line for line in sources if fact_matches(field, line, regex, title)), "")
            if line:
                category = "procurement_service" if field == "procurement" and not title else field
                if category in {"pricing", "procurement_service"}:
                    key = (category, normalize(line))
                    if key in snippets:
                        continue
                    snippets[key] = True
                counts[category] += 1
                evidence.append((category, title or "", url, depth, line[:300]))
    timings = {name: round(result.get(name, 0), 3) for name in
               ("seconds", "fetch_seconds", "conversion_seconds", "wait_seconds")}
    attempts = [a["status"] for a in result["attempts"] if a["status"] != "saved"]
    interrupted = next((status for status in reversed(attempts) if status == "Не удалось проверить публичный DNS"), "")
    events = [datetime.fromisoformat(event["at"]) for event in request_log if event["mode"] == result["mode"]]
    largest_gap = max(((later - earlier).total_seconds() for earlier, later in zip(events, events[1:])), default=0)
    return dict(
        host=result["host"], mode=result["mode"], status=result.get("blocked") or (
            f"прервано: {interrupted}" if interrupted else
            "сохранено с повтором" if loaded and (directory / "result.before-retry.json").is_file() else
            "сохранено" if loaded else "нет HTML: " + ", ".join(dict.fromkeys(attempts))
        ),
        pages=len(loaded), depth=max((p["depth"] for p, _ in loaded), default=0),
        nav=result["navigation"], aux=result["auxiliary"],
        raw_chars=sum(p["raw_chars"] for p, _ in loaded),
        clean_chars=sum(len(markdown) for _, markdown in loaded),
        clean_bytes=sum(len(markdown.encode("utf-8")) for _, markdown in loaded),
        duplicate_lines=sum(n - 1 for line, n in line_frequency.items() if line),
        projects=len(projects), sections=", ".join(sorted(sections)), contacts=len(contacts),
        error_count=sum(status != "Исчерпан бюджет навигаций" for status in attempts),
        max_request_gap=largest_gap,
        cpu=result.get("resources", {}).get("cpu_seconds"),
        rss=result.get("resources", {}).get("peak_working_set_mib"),
        project_ids=sorted(names), **counts, **timings,
    ), evidence


def create_report_data(root, source, output):
    rows, evidence, comparisons = [], [], []
    with source.open(encoding="utf-8-sig") as file:
        for company in csv.DictReader(file):
            host = urlsplit(company["Адрес сайта"]).hostname
            ledger = root / "state" / f"{host}.json"
            request_log = load(ledger)["requests"] if ledger.is_file() else ()
            previous = None
            for mode in MODES:
                directory = root / mode / host
                path = directory / "result.json"
                if not path.is_file():
                    rows.append({"host": host, "mode": mode, "status": "нет результата"})
                    previous = None
                    continue
                result, facts = report_site(load(path), directory, request_log)
                result["company"] = company["Название компании"]
                rows.append(result)
                evidence.extend((host, mode, *fact) for fact in facts)
                if previous:
                    comparable = previous["status"] == result["status"] == "сохранено"
                    comparisons.append(dict(
                        host=host, change=previous["mode"] + " → " + mode,
                        comparable=comparable, note="Сопоставимо" if comparable else result["status"],
                        new_projects=len(set(result["project_ids"]) - set(previous["project_ids"])) if comparable else None,
                        lost_projects=len(set(previous["project_ids"]) - set(result["project_ids"])) if comparable else None,
                        **{field: round(result[field] - previous[field], 3) if comparable else None for field in
                           ("projects", "descriptions", "materials", "built", "procurement",
                            "procurement_service", "contacts", "location", "pricing", "clean_chars", "seconds")},
                    ))
                previous = result
    write_json(output, {"rows": rows, "comparisons": comparisons, "evidence": evidence})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for argument in ("root", "source", "output"):
        parser.add_argument(argument, type=Path)
    args = parser.parse_args()
    create_report_data(args.root, args.source, args.output)
