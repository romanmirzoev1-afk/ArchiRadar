"""Контекст сайта, поля портфолио и консервативная очистка Markdown."""

import re
from urllib.parse import unquote, urljoin, urlsplit


STRONG = {
    "О компании": r"о (нас|компании|бюро|студии)|about(?: us)?|команда|коллектив",
    "Проекты": r"портфолио|наши (работы|проекты)|реализованные проекты|проекты|portfolio|projects",
    "Услуги": r"услуги(?: .{1,40})?|services?|чем занимаемся|что можем сделать для вас|что входит в стоимость",
    "Контакты": r"контакты|адрес и контакты|contacts?|контактная информация|офисы|как связаться",
}
PATH_HINTS = {
    "О компании": {"about", "o-nas", "team", "kollektiv"},
    "Проекты": {"portfolio", "projects", "mnu-projet", "mnu-postroiki", "arhitektura"},
    "Услуги": {"services", "uslugi", "design", "top-catalog"},
    "Контакты": {"contact", "contacts", "kontakty", "ofisy"},
}
PROFILE = re.compile(
    r"(?:(?:архитектур\w*|проектн\w*|дизайн)[ -]+(?:бюро|мастерская|студия)|"
    r"(?:бюро|студия|мастерская)\s+(?:архитектур\w*|дизайна)|"
    r"дизайн интерьера.{1,55}[-—|]\s*студия|архбюро|design studio)", re.I
)
SERVICE = re.compile(
    r"разрабатыва(?:ем|ет)|проектиру(?:ем|ет)|предлага(?:ем|ет)|"
    r"проектирование\s+(?:жилых|общественных|загородных|домов|зданий|интерьер\w*)|"
    r"архитектурное проектирование|авторский надзор|комплектаци[яию]|"
    r"дизайн интерьера\s*(?:\+|под ключ)|разработка (?:проект\w*|документации)|"
    r"реставраци[яию]|эскизное и рабочее проектирование|полный производственный цикл", re.I
)
CONTACT = re.compile(
    r"(?:mailto:|tel:|[\w.+-]+@[\w.-]+\.[a-zа-я]{2,}|"
    r"(?<!\d)(?:\+?7|8)[ -]*\(?\d{3,5}\)?[ -]*(?:\d[ -]*){5,7}(?!\d)|"
    r"(?:^|\b)(?:адрес|наш офис)\s*[:—]|(?:г\.|город)\s+[А-ЯЁ].{0,55}\b(?:ул\.|улица|офис))",
    re.I,
)
PROJECT_WORD = re.compile(
    r"(?:\b(?:жк|квартира|коттедж|жилой дом|таунхаус|ресторан|филармония|театр|"
    r"концепция \d+|усадьба|офис продаж|парк|реновация|амфитеатр|индивидуальный дом)\b)", re.I
)
SPECIFIC_SLUG = re.compile(r"(?:eskiznyj-proekt|proekt-fasadov|zhk[-_]|^p\d+$|^alias\d+$)", re.I)
CATEGORY = re.compile(
    r"^(?:все(?: проекты)?|частные(?: интерьеры)?|общественные(?: интерьеры)?|архитектура|реализованные(?: проекты)?|жилые дома|жилые интерьеры|"
    r"квартиры|дома|коммерческие помещения|коммерция|гостиницы|объекты культуры|реставрация|"
    r"коммерческие интерьеры|проекты|портфолио|смотреть проект|наши работы|"
    r"общественные архитектурные проекты|[\d –-]+)$", re.I
)
SKIP = re.compile(
    r"(?:^|/)(?:blog(?:-masonry)?|policy|privacy|video|reviews|partners|events|sort|category)(?:/|$)", re.I
)
ASSET = re.compile(r"\.(?:pdf|jpe?g|png|gif|webp|svg|ico|avif|zip|rar|docx?|xlsx?|mp4|webm|mov)$", re.I)
NAVIGATION = re.compile(
    r"^(?:главная|главное меню|текущее меню|меню|наверх|прокрутить вверх|"
    r"о нас|о компании|о студии|команда|портфолио|проекты|наши работы|услуги|контакты|"
    r"главная страница|блог|партнёры|партнеры|события|home|about|portfolio|projects|services|contacts)$",
    re.I,
)
NOTICE = re.compile(
    r"^(?:нажимая (?:на )?кнопку|отправляя (?:заявку|сведения|данную форму)|"
    r"я соглашаюсь|я согласен|согласие на обработку|политика конфиденциальности|"
    r"политика обработки персональных данных|this site is protected by recaptcha|"
    r"введите (?:код|текст с картинки)|как вас зовут\?|ваши контакты:|"
    r"этот сайт использует файлы cookie|мы используем (?:файлы )?cookie|"
    r"копирование материалов запрещено|все права защищены|подписаться на рассылку)",
    re.I,
)
AREA = re.compile(r"(?<!\d)(\d{1,6}(?:[.,]\d{1,3})?)\s*(?:м\s*(?:²|2|\^2)|кв\.?\s*м\.?|m²|m2)(?!\w)", re.I)
YEAR = re.compile(r"(?<!\d)(19\d{2}|20[0-3]\d)(?!\d)")
CITY = re.compile(
    r"(?:[Гг]ород\s*[:—]?\s*|[Лл]окация\s*[:—]\s*|"
    r"(?:^|(?<!\d{4})[\s,•])г\s*\.\s*)((?:(?:Нижний|Великий|Старый|Новый|Верхняя|Нижняя) )?"
    r"[А-ЯЁ][а-яё]+(?:-[А-ЯЁа-яё][а-яё]+)*)"
)
HTML_SPACE = re.compile(r"\s+")
MARKDOWN_LINK = re.compile(r"^\s*(?:[-*+]\s+)?\[([^\[\]]+)\]\([^\n]+\)\s*$")
FORM_LABEL = re.compile(
    r"^(?:обратный звонок|заказать звонок|оставить заявку|ваше имя\s*\*?|"
    r"имя\s*\*|телефон\s*\*|e-mail\s*\*|email\s*\*|текст сообщения\s*[:*]?|"
    r"отправить|отправить заявку|обсудить (?:ваш )?проект)$", re.I
)
ROOM_CATEGORY = re.compile(r"^\d[ -]*[-–]?[ -]*комнатные квартиры$", re.I)


def compact(value):
    return HTML_SPACE.sub(" ", value or "").strip()


def hints(value, path=""):
    value = compact(value).strip(" .?!:—").lower()
    chunks = {x.rstrip("-").removesuffix(".html") for x in unquote(path.lower()).strip("/").split("/")}
    return [label for label, pattern in STRONG.items()
            if re.fullmatch(pattern, value, re.I) or chunks & PATH_HINTS[label]]


def project_link(path, text, image=False, from_catalog=False):
    if ASSET.search(path) or SKIP.search(path):
        return False
    title = compact(text)
    if len(title) < 4 or CATEGORY.fullmatch(title) or NAVIGATION.fullmatch(title) or PROFILE.search(title):
        return False
    parts = unquote(path).strip("/").lower().split("/")
    if not parts[-1]:
        return False
    if "item" in parts or SPECIFIC_SLUG.search(parts[-1]):
        return True
    if set(hints(title, path)) & {"О компании", "Услуги", "Контакты"}:
        return False
    if parts[0] in PATH_HINTS["Проекты"] and len(parts) > 1:
        return len(parts) > 2 or image or bool(PROJECT_WORD.search(title))
    return image and (bool(PROJECT_WORD.search(title)) or from_catalog)


def direct_text(soup):
    proxy = soup.select_one("main") or soup.body or soup
    return [
        compact(" ".join(el.stripped_strings))
        for el in proxy.select("p,h1,h2,h3,h4,li,[class*=descr],[class*=title],[class*=text]")
        if not el.find_parent(["nav", "footer", "form", "header"])
        and 10 <= len(compact(el.get_text(" ", strip=True))) <= 500
    ]


def classify(soup, url, label, cards):
    meta = metadata(soup)
    path = urlsplit(url).path
    blocks = direct_text(soup)
    evidence = {}
    headings = [compact(el.get_text(" ", strip=True)) for el in soup.select("h1,h2,h3,h4")
                if not el.find_parent(["nav", "footer", "form", "header"])]
    company = next((value for value in [meta["meta_description"], meta["og_title"], *headings, *blocks]
                    if value and PROFILE.search(value)), None)
    if company or "О компании" in hints(label, path):
        evidence["О компании"] = (company or label or path)[:200]
    if cards:
        evidence["Проекты"] = cards[0]["name"][:200]
    service = next((text for text in headings + blocks if SERVICE.search(text)), None)
    strong = next((text for text in headings if "Услуги" in hints(text)), None)
    if service and (strong or len(service) > 20):
        evidence["Услуги"] = (strong or service)[:200]
    elif strong and "Услуги" in hints(label, path) and "Контакты" not in hints(label, path):
        evidence["Услуги"] = strong[:200]
    contact_heading = next((t for t in headings if "Контакты" in hints(t)), None)
    if "Контакты" in hints(label, path) or contact_heading:
        scope = soup.body or soup
        if CONTACT.search(scope.get_text("\n", strip=True)) or scope.select_one('a[href^="tel:"], a[href^="mailto:"]'):
            evidence["Контакты"] = (contact_heading or label or path)[:200]
    return evidence


def metadata(soup):
    selectors = {"meta_description": 'meta[name="description" i]', "og_title": 'meta[property="og:title" i]'}
    return {key: (compact(tag.get("content")) or None) if (tag := soup.select_one(selector)) else None
            for key, selector in selectors.items()}


def document_base(soup, url):
    base = soup.select_one("base[href]")
    return urljoin(url, base["href"]) if base else url


def images(soup, base):
    base = document_base(soup, base)
    result = {}

    def add(candidate, description, kind):
        url = urljoin(base, candidate)
        p = urlsplit(url)
        if p.scheme in {"http", "https"} and p.hostname and not p.username and not p.password:
            if url not in result or (description and not result[url]["description"]):
                result[url] = {"url": url, "description": description, "source": kind}

    for tag in soup.select("img, picture source, [data-original], [data-src], [style*=background-image]"):
        description = compact(tag.get("alt") or tag.get("title")) or None
        for key in ("src", "data-original", "data-src"):
            if tag.get(key):
                add(tag[key], description, key)
        for key in ("srcset", "data-srcset"):
            for entry in re.split(r",\s*", tag.get(key, "")):
                if entry.strip() and not entry.startswith("data:"):
                    add(entry.split()[0], description, key)
        for value in re.findall(r"url\(\s*['\"]?([^)'\"]+)['\"]?\s*\)", tag.get("style", "")):
            add(value.strip(), description, "background-image")
    return list(result.values())


def project_row(title, url, source, text, *, visited=False):
    title = compact(title).strip(" |•")
    if len(title) < 4 or CATEGORY.fullmatch(title):
        return None
    context = compact(title + " " + text)
    areas = {m.replace(",", ".") for m in AREA.findall(context)}
    years = set(YEAR.findall(title) or re.findall(
        r"(?:год(?: реализации| проекта)?\s*[:—]?\s*|\b)(19\d{2}|20[0-3]\d)\s*(?:г\.|год\b)", context, re.I
    ) or re.findall(r"год(?: реализации| проекта)?\s*[:—]\s*(19\d{2}|20[0-3]\d)", context, re.I))
    cities = {x.strip() for x in CITY.findall(context)}
    if not cities:
        cities = set(re.findall(
            r"м\s*[²2]\s*(?:[•,]\s*)?([А-ЯЁ][а-яё-]+(?:-[А-ЯЁ][а-яё-]+)?)(?=\s*(?:[•,]|$))", context
        ))
    result = {
        "name": title[:240], "city": next(iter(cities)) if len(cities) == 1 else None,
        "year": int(next(iter(years))) if len(years) == 1 else None,
        "area_m2": float(next(iter(areas))) if len(areas) == 1 else None,
        "url": url, "source_url": source, "visited": visited,
    }
    result["field_sources"] = {key: source for key in ("name", "city", "year", "area_m2") if result[key] is not None}
    return result


def project_records(items):
    """Исключает подписи фильтров по типу жилья из итогового списка карточек."""
    return [item for item in items if not ROOM_CATEGORY.fullmatch(item["name"])]


def clean_markdown(text, soup):
    """Удаляет целые строки интерфейса и оставляет содержательные блоки на месте."""
    nav_labels = {
        compact(a.get_text(" ", strip=True)).casefold()
        for a in soup.select("nav a[href], header a[href], footer a[href]")
        if len(compact(a.get_text(" ", strip=True))) <= 35
    } if soup else set()
    kept, removed = [], []
    for number, line in enumerate(text.splitlines(), 1):
        value = line.strip()
        link = MARKDOWN_LINK.fullmatch(value)
        label = compact(link[1]) if link else value
        plain = re.sub(r"^[-*+>*#\s]+|\*{1,3}$", "", label).strip()
        reason = None
        if not CONTACT.search(line) and not re.search(r"t\.me/|wa\.me/|whatsapp:|!\[", line, re.I):
            if link and (NAVIGATION.fullmatch(plain) or plain.casefold() in nav_labels):
                if not PROJECT_WORD.search(plain) or NAVIGATION.fullmatch(plain):
                    reason = "навигация"
            elif (NOTICE.search(plain) or FORM_LABEL.fullmatch(plain)) and not AREA.search(line) and not re.search(
                r"\b(?:проектировал\w*|реализован\w*|площадь)\b", plain, re.I
            ):
                reason = "служебный текст"
            elif re.fullmatch(r"(?:\[\s*\]\([^)]+\)\s*)+", value):
                reason = "пустые ссылки интерфейса"
        if reason:
            removed.append({"line": number, "reason": reason})
        else:
            kept.append(line)
    return "\n".join(kept).strip(), removed
