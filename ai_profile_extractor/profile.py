import re
import unicodedata
from urllib.parse import urljoin, urlsplit

from . import __version__
from .inputs import PARSER_VERSION, read_index, read_pages, timestamp, web_url


FIELD_LABELS = {
    "company_name": ("название компании", "название бюро", "название студии", "компания", "бюро"),
    "official_website": ("официальный сайт", "сайт"),
    "office_city": ("город офиса", "город расположения офиса", "офис в городе"),
    "completed_project_geography": (),
    "company_description": ("описание компании", "о компании", "о бюро", "о студии"),
    "specializations": ("специализация", "специализации", "направления работы"),
    "services": ("услуги", "наши услуги"),
    "building_types": ("тип объекта", "типы объектов", "типология", "назначение объекта"),
    "price_segment": ("ценовой сегмент", "ценовая категория"),
    "architectural_styles": ("архитектурный стиль", "архитектурные стили", "стиль объекта", "стиль"),
}
LIST_FIELDS = {
    "completed_project_geography", "specializations", "services", "building_types",
    "architectural_styles",
}
MARKDOWN_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
HEADING = re.compile(r"^\s*#{1,6}\s+")
SERVICE_HEADING = re.compile(r"^(?:(?:наши|дополнительные)\s+)?услуги(?:\s+(?:архитектурного\s+)?бюро)?$", re.I)
BULLET = re.compile(r"^\s*(?:[-+*]|\d+[.)])\s+")
ABOUT = re.compile(r"^(?:о нас|о компании|о бюро|о студии|about(?: us)?)$", re.I)
OFFICE = re.compile(r"^(?:наш\s+)?офис\s*[:–—-]\s*(?:г\.\s*)?([^,.;\d]+?)(?:\s*[,.;]|$)", re.I)
OFFICE_IN = re.compile(r"^(?:наш\s+)?офис\s+в\s+(?:городе\s+|г\.\s*)?(.+)$", re.I)
OFFICE_ADDRESS = re.compile(r"^(?:г\.\s*)?([^,]+),.{1,70}\bофис\s+\d+\b", re.I)
CITY = re.compile(r"^[^\W\d_]+(?:[- ][^\W\d_]+){0,3}$", re.UNICODE)
COMPLETED = re.compile(
    r"^(?:(?:статус(?: проекта)?\s*[:–—-]|проект)\s*)?"
    r"(?:реализован[оа]?|заверш[её]н[оа]?|построен[оа]?|сдан[оа]?)\s*[.!]?$",
    re.I,
)
COMPLETED_SECTION = re.compile(
    r"^(?:реальные\s+)?реализованные\s+(?:дизайн[- ]?)?проекты\b", re.I,
)
PENDING = re.compile(
    r"(?:не\s+(?:реализован|заверш[её]н|построен)|в процессе|в работе|в разработке|"
    r"строится|концепция|планируется|under construction|not completed)", re.I,
)
PRACTICE = {
    "Архитектурное проектирование": r"\bархитектурн\w+\s+проектирован\w+",
    "Дизайн интерьеров": r"\bдизайн(?:[- ]проект\w*)?\s*[- ]\s*интерьер\w+",
    "Ландшафтное проектирование": r"\bландшафтн\w+\s+(?:проектирован\w+|дизайн\w*)",
    "Градостроительство": r"\bградостроительств\w+",
}
SERVICE = {
    **PRACTICE,
    "Авторский надзор": r"\bавторск\w+\s+(?:надзор\w*|сопровожден\w+)",
    "Комплектация": r"\bкомплектаци\w+\b",
    "Рабочее проектирование": r"\bрабоч\w+\s+проектирован\w+",
}
BUILDING = {
    "Квартиры": r"\bквартир(?:а|ы|е|у|ой|ам|ах|ами)?\b",
    "Жилые дома": r"\b(?:жилых|жилые|жилого|жилой)\s+(?:дом\w*|здани\w+)\b",
    "Общественные здания": r"\bобщественн\w+[, ]+(?:жилых[, ]+)?здани\w+\b",
    "Коммерческие помещения": r"\bкоммерческ\w+\s+помещени\w+\b",
    "Театры": r"\bтеатр(?:а|е|ы|ов)?\b",
    "Парки": r"^(?:парк(?:и)?\b|(?:реконструкция|благоустройство|концепция)\s+парка\b)",
}
STYLE = {
    "Минимализм": r"\bв стиле\s+(?:\w+\s+){0,2}минимализм(?:а)?\b",
    "Конструктивизм": r"\bв стиле\s+конструктивизм(?:а)?\b",
    "Неоклассика": r"\bв стиле\s+неоклассик[аи]\b",
    "Лофт": r"\bв стиле\s+лофт[а]?\b",
}


def clean_text(line):
    line = BULLET.sub("", HEADING.sub("", line.strip()))
    line = MARKDOWN_LINK.sub(r"\1", IMAGE.sub("", line))
    return line.replace("**", "").replace("__", "").strip()


def normalized(value):
    return " ".join(unicodedata.normalize("NFKC", value).casefold().replace("ё", "е").split())


def usable(value):
    return isinstance(value, str) and normalized(value) not in {"", "-", "—", "нет данных", "н/д", "не указано"}


def evidence(source_type, url, date, path="result.json", *, pointer=None, line=None, excerpt=None):
    return {
        "source_type": source_type, "url": url, "observed_at": date, "path": path,
        "locator": {"line": line} if line is not None else {"json_pointer": pointer},
        "excerpt": excerpt[:240] if excerpt else None,
    }


def add(observations, field, value, *sources):
    if not usable(value):
        return
    value = " ".join(value.split())
    if field == "office_city":
        value = re.sub(r"^г\.\s*", "", value, flags=re.I)
        if not CITY.fullmatch(value):
            return
    if field == "official_website":
        value = web_url(value)
        if not value:
            return
        parts = urlsplit(value)
        host = parts.netloc.lower()
        key = (host.removeprefix("www."), parts.path.rstrip("/"), parts.query)
    else:
        key = normalized(value)
    claim = observations[field].setdefault(key, {"value": value, "kind": "observed", "evidence": []})
    for source in sources:
        if source not in claim["evidence"]:
            claim["evidence"].append(source)


def list_values(value):
    return [part.strip(" .") for part in re.split(r"[,;•]", value) if part.strip(" .")]


def add_matches(observations, field, patterns, text, source):
    for label, pattern in patterns.items():
        if re.search(pattern, text, re.I):
            add(observations, field, label, source)


def text_observations(pages, observations):
    lookup = {label: field for field, labels in FIELD_LABELS.items() for label in labels}
    descriptions = []
    for page in pages:
        section = None
        section_level = 7
        sections = page.data.get("sections")
        sections = sections if isinstance(sections, dict) else {}
        portfolio_page = "Проекты" in sections
        services_page = "Услуги" in sections
        single_section = len(sections) == 1
        for number, line in enumerate(page.lines, 1):
            if line.lstrip().startswith("!["):
                continue
            text = clean_text(line)
            if not text:
                continue
            source = evidence("page_text", page.url, page.date, page.path, line=number, excerpt=line)
            heading = HEADING.match(line)
            if heading:
                level = heading[0].count("#")
                new_section = lookup.get(normalized(text))
                if ABOUT.fullmatch(text):
                    new_section = "company_description"
                elif SERVICE_HEADING.fullmatch(text):
                    new_section = "services"
                if new_section or level <= section_level:
                    section, section_level = new_section, level
            label, separator, value = text.partition(":")
            field = lookup.get(normalized(label)) if separator else None
            if field == "company_description":
                if usable(value):
                    descriptions.append((0, value.strip(), source))
            elif field:
                if field == "official_website":
                    link = re.search(r"https?://[^\s)>\]]+", line)
                    value = link[0].rstrip(".,;") if link else value
                values = list_values(value) if field in LIST_FIELDS else [value]
                for item in values:
                    add(observations, field, item, source)
            elif office := OFFICE.fullmatch(text):
                add(observations, "office_city", office[1], source)
            elif "Контакты" in sections and ((office := OFFICE_IN.fullmatch(text)) or (office := OFFICE_ADDRESS.match(text))):
                add(observations, "office_city", office[1], source)
            elif section in LIST_FIELDS and BULLET.match(line) and not re.search(r"https?://", line):
                add(observations, section, text, source)
            elif section == "company_description" and len(text) >= 70 and not HEADING.match(line):
                descriptions.append((1, text, source))
                section = None
            service_context = section == "services" or (
                services_page and (single_section or re.search(r"\b(?:мы предлагаем|наша студия предлагает|наши услуги)\b", text, re.I))
            )
            practice_context = (
                field is None and (len(text) <= 100 or re.search(
                    r"\b(?:мы занимаемся|мы проектируем|специализируемся|коллектив архитекторов)\b",
                    text, re.I,
                ))
            )
            if service_context and field is None:
                add_matches(observations, "services", SERVICE, text, source)
            if "О компании" in sections and practice_context and (
                HEADING.match(line) or re.match(r"^(?:архитектурное проектирование|дизайн интерьеров?)\b", text, re.I)
                or "коллектив архитекторов" in text.casefold()
            ):
                add_matches(observations, "specializations", PRACTICE, text, source)
                add_matches(observations, "building_types", BUILDING, text, source)
            if portfolio_page and field is None and (HEADING.match(line) or line.lstrip().startswith("[")):
                add_matches(observations, "building_types", BUILDING, text, source)
                add_matches(observations, "architectural_styles", STYLE, text, source)
        metadata = page.data.get("metadata")
        if "О компании" in sections and isinstance(metadata, dict):
            description = metadata.get("meta_description")
            if usable(description):
                descriptions.append((2, description, evidence(
                    "page_metadata", page.url, page.date,
                    pointer=f"/pages/{page.number}/metadata/meta_description",
                )))
    if descriptions:
        _, value, source = min(descriptions, key=lambda item: item[0])
        add(observations, "company_description", value, source)
        for _, other, other_source in descriptions:
            if other_source != source and normalized(other) == normalized(value):
                add(observations, "company_description", other, other_source)


def page_addresses(page):
    aliases = page.data.get("aliases")
    candidates = aliases if isinstance(aliases, list) else []
    return [address for value in [page.url, page.data.get("url"), *candidates] if (address := web_url(value))]


def links_to(line, page_url, project_url):
    if not project_url:
        return False
    for target in re.findall(r"\]\(([^)\s]+)\)", line):
        try:
            if urljoin(page_url or "", target) == project_url:
                return True
        except ValueError:
            continue
    return False


def project_geography(projects, pages, observations, issues):
    by_url = {address: page for page in pages for address in page_addresses(page)}
    for number, project in enumerate(projects):
        name, city = project.get("name"), project.get("city")
        if not usable(name) or not usable(city):
            continue
        card = by_url.get(web_url(project.get("url"))) if project.get("visited") is True else None
        listing = by_url.get(web_url(project.get("source_url")))
        sources = project.get("field_sources")
        if not isinstance(sources, dict):
            sources = {}
        city_url = web_url(sources.get("city")) or web_url(project.get("source_url"))
        name_url = web_url(sources.get("name")) or web_url(project.get("source_url"))
        city_page, name_page = by_url.get(city_url), by_url.get(name_url)
        if city_page is None or name_page is None:
            continue
        materials = {p.number: p for p in (card, listing, name_page, city_page) if p is not None}
        status_evidence = []
        contradicted = False
        for material in materials.values():
            status_lines = completion_lines(
                material, name, web_url(project.get("url")), whole_card=card is material and card is not listing,
            )
            if status_lines is None:
                contradicted = True
                continue
            status_evidence.extend(
                evidence(
                    "project_card" if material is card else "project_listing",
                    material.url, material.date, material.path, line=line_number, excerpt=line,
                ) for line_number, line in status_lines
            )
        if not status_evidence:
            continue
        if contradicted:
            issues.append({"code": "field_conflict", "location": f"/projects/{number}"})
            continue
        city_source = "project_card" if city_page is card else "project_listing"
        name_source = "project_card" if name_page is card else "project_listing"
        add(
            observations, "completed_project_geography", city,
            evidence(city_source, city_url, city_page.date, pointer=f"/projects/{number}/city"),
            evidence(name_source, name_url, name_page.date, pointer=f"/projects/{number}/name"),
            *status_evidence,
        )


def completion_lines(page, name, project_url, *, whole_card):
    """Ищет явный статус и строки, связывающие его с конкретным проектом."""
    project = normalized(name)
    in_project = whole_card
    status_lines = []
    completed_group = None
    for number, line in enumerate(page.lines, 1):
        text = clean_text(line)
        heading = HEADING.match(line)
        if heading and not whole_card:
            if in_project:
                break
            level = heading[0].count("#")
            if completed_group and level <= completed_group[0]:
                completed_group = None
            if COMPLETED_SECTION.match(text):
                completed_group = (level, (number, line))
            in_project = normalized(text) == project
        link_label = re.match(r"^\s*(?:[-*]\s+)?\[\s*([^\]]+)\]\(", line)
        if completed_group and (in_project or link_label):
            matches = in_project or links_to(line, page.url, project_url) or (
                link_label and normalized(link_label[1]) == project
            )
            if matches and not status_lines:
                status_lines = [completed_group[1], (number, line)]
        if not in_project:
            continue
        if PENDING.search(text) and (
            normalized(text).startswith(("статус", "проект")) or PENDING.fullmatch(text)
        ):
            return None
        if COMPLETED.fullmatch(text) or (whole_card and re.match(r"^заверш[её]нный проект\b", text, re.I)):
            status_lines = [(number, line)]
    return status_lines


def build_profile(index):
    result = read_index(index)
    issues = []
    pages = read_pages(index, result, issues)
    input_url = web_url(result.get("url"))
    if result.get("status") != "Успех" or not pages:
        issues.append({"code": "partial_collection", "location": "/status"})
    observations = {field: {} for field in FIELD_LABELS}
    for field, key in (("company_name", "name"), ("office_city", "city"), ("official_website", "url")):
        add(observations, field, result.get(key), evidence("input_record", input_url, None, pointer=f"/{key}"))

    text_observations(pages, observations)
    project_geography(result["projects"], pages, observations, issues)
    fields = {}
    for field, claims in observations.items():
        items = list(claims.values())
        for item in items:
            for source in item["evidence"]:
                if "json_pointer" in source["locator"]:
                    source["path"] = index.name
        if not items:
            status, value = "unknown", None
        elif field in LIST_FIELDS:
            status, value = "observed", [item["value"] for item in items]
        elif len(items) == 1:
            status, value = "observed", items[0]["value"]
        else:
            status, value = "needs_review", None
            issues.append({"code": "field_conflict", "location": f"/fields/{field}"})
        fields[field] = {"value": value, "status": status, "observations": items}
    return {
        "schema_version": "0.1.0", "profile_id": index.parent.name,
        "extractor_version": __version__,
        "source": {"parser_version": PARSER_VERSION, "input_url": input_url, "run_at": timestamp(result.get("run_at"))},
        "fields": fields, "issues": issues,
    }
