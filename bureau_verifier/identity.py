"""Оценка принадлежности сайта и соответствия профилю."""

import re
from urllib.parse import urljoin, urlsplit

from .inputs import normalize, text_key

VERSION = "match-0.1"
GENERIC = re.compile(r"\b(?:ип|ооо|ао|архитектур\w*|дизайн\w*|проектн\w*|студи\w*|"
                     r"мастерск\w*|компани\w*|бюро|architects?|architecture|studio|design|group)\b")
PARKED = re.compile(r"домен(?:ное имя)? (?:выставлен[о]? на продажу|прода[её]тся|припаркован)"
                    r"|(?:this )?domain (?:is for sale|is parked)|buy this domain", re.I)
INN = re.compile(r"\bИНН\s*[:№]?\s*(\d{12}|\d{10})\b", re.I)
EMAIL = re.compile(r"[\w.+-]+@[\w.-]+\.[a-z]{2,}", re.I)
ARCH = re.compile(r"архитектур|проектирован|architect", re.I)
DESIGN = re.compile(r"дизайн|интерьер|interior|design", re.I)
CITY = re.compile(r"(?:\bгород\s+|\bг\.\s*)[А-ЯЁ][а-яё-]+(?:\s+(?!(?:ул|пр|пер|дом)\b)[А-ЯЁ][а-яё-]+){0,2}")
CONTACT = re.compile(r"^(?:контакты|contact(?: us|s)?)$", re.I)
OTHER = re.compile(r"кадастровые услуги|грузоперевозки|бухгалтерские услуги|геодезические услуги", re.I)


def contact_link(url, soup):
    if soup is None or soup.select_one("address, [itemprop='address'], #contacts"):
        return None
    for link in soup.select("a[href]"):
        if not CONTACT.fullmatch(link.get_text(" ", strip=True)):
            continue
        try:
            target = normalize(urljoin(url, link["href"]))
        except ValueError:
            continue
        if target != url and urlsplit(target)[:2] == urlsplit(url)[:2]:
            return target
    return None


def blank_match():
    return dict(status="unestablished", score=None, rule_version=VERSION, signals=[], evidence_ids=[])


def field(expected, observed, ids):
    known = list(dict.fromkeys(observed))
    wanted = {text_key(x) for x in expected}
    hits = {text_key(x) for x in known}
    status = "unknown" if not hits or not wanted else (
        "match" if hits == wanted else "review" if hits & wanted else "mismatch"
    )
    return dict(status=status, expected=expected, observed=known, evidence_ids=ids)


def profile_for(row, cities=(), activities=(), city_ids=(), activity_ids=(), *, attributable=False):
    city = field([row["city"]] if row.get("city") else [], cities, list(city_ids))
    expected = {
        "архитектура": ["Архитектура"],
        "дизайн": ["Дизайн"],
        "смешанная": ["Архитектура", "Дизайн"],
    }.get(text_key(row.get("category")), [])
    specialty = field(expected, activities, list(activity_ids))
    if not attributable:
        status = "review" if cities or activities else "unknown"
    elif list(activities) == ["Вне целевых направлений"]:
        status = "out_of_scope"
    elif city["status"] in {"mismatch", "review"} or specialty["status"] in {"mismatch", "review"}:
        status = "review"
    elif activities and (city["status"] == "match" or not city["expected"]):
        status = "in_scope"
    else:
        status = "unknown"
    return dict(status=status, office_city=city, specialization=specialty)


def evaluate(row, url, soup, evidence, *, contact_url=None, contact_soup=None):
    if soup is None:
        return "unknown", blank_match(), profile_for(row)
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    visible = soup.get_text(" ", strip=True)[:120_000]
    if PARKED.search(title) or PARKED.search(visible[:4000]):
        host = urlsplit(url).hostname
        clear = PARKED.search(title) or host.casefold() in visible[:4000].casefold()
        code = evidence("site", "Предложение продажи домена или шаблон парковки", url=url)
        match = blank_match()
        match.update(status="review" if not clear else "unestablished", evidence_ids=[code])
        return ("detected" if clear else "suspected"), match, profile_for(row)

    ids = []
    signals = []
    conflict = False

    def signal(code, points, message, where=url):
        ref = evidence("site", message, url=where)
        signals.append(dict(code=code, points=points, evidence_ids=[ref]))
        ids.append(ref)
        return ref

    wanted = GENERIC.sub(" ", text_key(row["company"]))
    wanted = " ".join(wanted.split())
    headings = [title] + [e.get_text(" ", strip=True) for e in soup.select("h1, header, footer")[:10]]
    name_matches = len(wanted) >= 3 and not wanted.isdigit() and any(
        f" {wanted} " in f" {text_key(value)} " for value in headings
    )
    if name_matches:
        signal("distinct_name", 25, "Отличительное название на главной странице")
    contact_text = contact_soup.get_text(" ", strip=True)[:120_000] if contact_soup else ""
    identity_text = visible + " " + contact_text
    inns = set(INN.findall(identity_text))
    expected_inn = str(row.get("inn") or "")
    contacts = {x.casefold() for x in EMAIL.findall(identity_text)}
    known = {x.casefold() for x in row.get("verified_contacts", [])}
    if expected_inn and inns and (expected_inn not in inns or len(inns) > 1):
        signal("identity_conflict", 0, "Расхождение ИНН", contact_url if INN.search(contact_text) else url)
        conflict = True
    strong = bool((expected_inn and expected_inn in inns) or (contacts & known))
    source_ref = row.get("identity_source_ref") or ""
    source_host = urlsplit(source_ref).hostname
    identity_host = urlsplit(url).hostname
    independent = strong and bool(source_ref) and (
        source_host is None or source_host.removeprefix("www.") != identity_host.removeprefix("www.")
    )
    if strong:
        on_contacts = expected_inn in INN.findall(contact_text) or bool(
            {x.casefold() for x in EMAIL.findall(contact_text)} & known
        )
        signal("verified_identifier", 60, "Совпадает ИНН или подтверждённый контакт", contact_url if on_contacts else url)
        if independent:
            ids.append(evidence("input", "Независимое основание сверки идентификатора",
                                source_ref=row["identity_source_ref"], url=url))
    contacts_page = contact_soup if contact_soup else soup
    blocks = [el.get_text(" ", strip=True) for el in contacts_page.select("address, [itemprop='address'], #contacts")[:10]]
    if contact_soup and not blocks:
        blocks = [contact_text[:4000]]
    cities = [re.sub(r"^(?:город\s+|г\.\s*)", "", match) for block in blocks for match in CITY.findall(block)]
    cities.extend(el.get_text(" ", strip=True) for el in contacts_page.select("[itemprop='addressLocality']")[:10])
    cities = [city for city in cities if city]
    city_ids = []
    if cities:
        city_match = field([row["city"]] if row.get("city") else [], cities, [])["status"]
        if city_match in {"mismatch", "review"}:
            conflict = True
        city_ids.append(signal("office_city", 10 if city_match == "match" else 0,
                               "Город указан в контактном блоке: " + ", ".join(dict.fromkeys(cities)),
                               contact_url or url))
    activities = [label for rule, label in ((ARCH, "Архитектура"), (DESIGN, "Дизайн"))
                  if rule.search(visible)]
    if not activities and any(OTHER.search(value) for value in headings):
        activities = ["Вне целевых направлений"]
    activity_ids = []
    if activities:
        points = 0 if activities == ["Вне целевых направлений"] else 5
        activity_ids.append(signal("specialization", points, "На странице есть признаки: " + ", ".join(activities)))
    score = sum(s["points"] for s in signals)
    status = "confirmed" if score >= 80 and independent and not conflict else (
        "review" if conflict or score >= 25 else "unestablished"
    )
    match = dict(status=status, score=score, rule_version=VERSION, signals=signals, evidence_ids=ids)
    profile = profile_for(row, cities, activities, city_ids, activity_ids, attributable=status == "confirmed")
    return "no_signals", match, profile
