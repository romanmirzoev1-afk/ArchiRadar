"""Локальное чтение протоколов РАД и проверка резолюций."""

import io
import json
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

from bs4 import BeautifulSoup

from .content import compact

COMPANY_FORM = (
    r"(?P<form>ООО|000|АО|ПАО|НАО|ЗАО|ОАО|МУП|ГУП|"
    r"Общество\s+с\s+ограниченной\s+ответственностью|Акционерное\s+общество)"
)
COMPANY_TITLE = r'["«“”„](?P<company>[^"»«“”„]{1,140})["»“”]'
COMPANY = COMPANY_FORM + r"\s*" + COMPANY_TITLE
BUSINESS = (
    r"(?P<ip>индивидуальн\w+\s+предпринимател\w+|ИП)\s+"
    r"(?P<person>(?:[А-ЯЁ][а-яё-]+\s+){2}[А-ЯЁ][а-яё-]+)"
)
NAME = rf"(?:{COMPANY}|{BUSINESS})"
WINNER = re.compile(
    r"(?<!не )\b(?:победител\w+\s+(?:признан[ао]?|является|определ[её]н[ао]?)|"
    r"признать\s+победител\w+)\s*:?\s*"
    rf"(?:участник\w*\s*(?:с\s+номером\s+заявки|№|N[°2o]?).{{0,150}}?:\s*)?{NAME}",
    re.I,
)
RANKED_WINNER = re.compile(
    r"участник,\s+которому\s+присвоен\s+первый\s+порядковый\s+номер\s+"
    r"(?:присвоен\s+второй\s+)?\(победитель\)\s+"
    r"(?:порядковый\s+номер\s+)?"
    + COMPANY_FORM + r"\s*(?:заявка\s+[N№][\d°]+\s*,?\s*[-–]?\s*)?" + COMPANY_TITLE,
    re.I,
)
SOLE = re.compile(
    r"(?<!не )\bзаключить\s+(?:с\s+единственным\s+участником\s+)?договор\b"
    rf"[^;]{{0,720}}?\bс\s+(?:единственным\s+участником\s+)?{NAME}",
    re.I,
)
SOLE_DESIGNATED = re.compile(
    r"(?<!не )\bзаключить\s+договор\s+с\s+единственным\s+участником"
    r"(?:\s+закупки)?(?:,\s+соответствующ\w+\s+требованиям\s+[^.;–—]{1,180}?)?"
    rf"\s*[–—-]\s*{NAME}",
    re.I,
)
SOLE_MARKER = re.compile(r"\bединственн\w+\s+участник\w*\b", re.I)
SOLE_TAIL = re.compile(r"^\s*(?:\([^)]{0,180}\)\s*)?,?\s*как\s+с\s+единственным\s+участником\b", re.I)
ANONYMOUS = re.compile(
    r"(?<!не )\b(?:заключить\s+договор\s+с\s+|победител\w+\s+признан\s+)участник\w*\s+"
    r"(?:с\s+номером\s+заявки\s+)?(?:№|N[°2o]?)?\s*\d{4,}\b",
    re.I,
)
NO_AWARD = re.compile(
    r"\b(?:не\s+подано\s+ни\s+одной\s+заявки|не\s+поступило\s+ни\s+одной\s+заявки|"
    r"не\s+подано\s+заявок|(?:по\s+окончании|на\s+момент\s+окончания)\s+срока\s+подачи\s+заявок\s+"
    r"(?:не\s+поступило|не\s+подано)|отменить\s+(?:закупку|процедуру)|"
    r"отказаться\s+от\s+заключения\s+договора|договор\s+не\s+заключать)\b",
    re.I,
)
FINAL = re.compile(r"\bподведени[еяю]\s+итогов\b|\bитоговый\s+протокол\b", re.I)
LOT = re.compile(r"\bлот(?:а|у|е)?\s*(?:№|N[°2o]?)?\s*(\d{1,3})(?!\d)", re.I)


@dataclass(frozen=True)
class Decision:
    kind: str
    name: str | None = None
    evidence: str | None = None
    page: int | None = None
    method: str | None = None
    reason: str | None = None


def named_decision(match, kind, page, method):
    if match.groupdict().get("company"):
        form = match["form"].upper()
        if form.startswith("ОБЩЕСТВО") or form == "000":
            form = "ООО"
        elif form.startswith("АКЦИОНЕРНОЕ"):
            form = "АО"
        name = f'{form} «{compact(match["company"])}»'
    else:
        name = "ИП " + compact(match["person"]).title()
    return Decision(kind, name, match[0], page, method)


def interpret(pages, numbers, lot_number):
    joined = " ".join(text for text, _ in pages)
    if not FINAL.search(joined):
        return Decision("needs_review", reason="Не найден признак итогового протокола")
    if not any(re.search(rf"(?<!\w){re.escape(number)}(?!\w)", joined, re.I) for number in numbers):
        return Decision("needs_review", reason="В протоколе не найден номер закупки с карточки")
    lots = {int(number) for number in LOT.findall(joined)}
    if lots - {lot_number} or (lot_number != 1 and not lots):
        return Decision("needs_review", reason="Решение нельзя однозначно связать с лотом")

    named, anonymous, negative = [], [], []
    for index, (text, method) in enumerate(pages, 1):
        page = index if method in {"pdf_text", "windows_ocr"} else None
        for match in SOLE.finditer(text):
            before_name = text[match.start():match.start("form" if match["company"] else "ip")]
            qualifier = SOLE_TAIL.match(text[match.end():])
            if SOLE_MARKER.search(before_name) or qualifier:
                item = named_decision(match, "sole_supplier", page, method)
                evidence = item.evidence + (qualifier[0] if qualifier else "")
                named.append(Decision(item.kind, item.name, evidence, page, method))
        named.extend(named_decision(match, "sole_supplier", page, method)
                     for match in SOLE_DESIGNATED.finditer(text))
        named.extend(named_decision(match, "winner", page, method) for match in WINNER.finditer(text))
        named.extend(named_decision(match, "winner", page, method) for match in RANKED_WINNER.finditer(text))
        anonymous.extend(Decision("anonymous_result", evidence=match[0], page=page, method=method)
                         for match in ANONYMOUS.finditer(text))
        negative.extend(Decision("no_award", evidence=match[0], page=page, method=method)
                        for match in NO_AWARD.finditer(text))

    if len({item.name.casefold() for item in named}) > 1 or (negative and (named or anonymous)):
        return Decision("needs_review", reason="В протоколе найдены противоречивые решения")
    if named:
        return next((item for item in named if item.kind == "sole_supplier"), named[0])
    if anonymous:
        return anonymous[0]
    if negative:
        return negative[0]
    return Decision("needs_review", reason="Однозначное решение с именем или номером заявки не найдено")


def pdf_text(data, use_ocr, *, minimum_text=45, max_pages=40, allow_partial=False):
    try:
        from pypdf import PdfReader
        from pypdf.errors import PyPdfError
    except ImportError as exc:
        raise ValueError("Для PDF установите компонент проекта .[tenders]") from exc
    try:
        reader = PdfReader(io.BytesIO(data))
        if len(reader.pages) > max_pages:
            raise ValueError(f"PDF длиннее {max_pages} страниц")
        pages = [compact(page.extract_text() or "") for page in reader.pages]
    except (PyPdfError, RecursionError, IndexError) as exc:
        raise ValueError("Не удалось прочитать PDF") from exc
    missing = [index for index, text in enumerate(pages)
               if len(re.findall(r"\w", text)) < minimum_text]
    if not missing:
        return [(text, "pdf_text") for text in pages]
    partial = [(text, "no_text" if index in missing else "pdf_text")
               for index, text in enumerate(pages)] if allow_partial else None
    if not use_ocr:
        if partial is not None:
            return partial
        raise ValueError("У части страниц нет текстового слоя, OCR отключён")
    if len(pages) > 12:
        if partial is not None:
            return partial
        raise ValueError("Для OCR поддерживаются протоколы до 12 страниц")
    methods = ["pdf_text"] * len(pages)
    with TemporaryDirectory(prefix="archiradar-rad-") as directory:
        root = Path(directory)
        document = root / "protocol.pdf"
        document.write_bytes(data)
        try:
            converted = windows_ocr(root, document, len(pages))
        except ValueError:
            if partial is not None:
                return partial
            raise
    for index in missing:
        pages[index] = compact(converted[index])
        methods[index] = "windows_ocr"
    return list(zip(pages, methods, strict=True))


def windows_ocr(root, document, page_count):
    render = shutil.which("pdftoppm")
    powershell = shutil.which("powershell.exe")
    if not render or not powershell:
        raise ValueError("Для скана нужны Poppler и Windows PowerShell с русским Windows OCR")
    try:
        subprocess.run(
            [render, "-l", str(page_count), "-scale-to", "2400", "-png",
             str(document), str(root / "page")],
            check=True, capture_output=True, timeout=25,
        )
        recognizer = Path(__file__).with_name("rad_ocr.ps1")
        result = subprocess.run(
            [powershell, "-NoProfile", "-NonInteractive", "-File", str(recognizer), str(root)],
            check=True, capture_output=True, timeout=35,
        )
        pages = json.loads(result.stdout.decode("utf-8-sig"))
        if not isinstance(pages, list) or len(pages) != page_count:
            raise ValueError("Windows OCR вернул неполный протокол")
    except (subprocess.SubprocessError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("Ошибка локального OCR. Проверьте Poppler и пакет русского распознавания Windows") from exc
    return pages


def docx_root(data):
    try:
        with ZipFile(io.BytesIO(data)) as archive:
            part = archive.getinfo("word/document.xml")
            if part.file_size > 4 * 1024 * 1024:
                raise ValueError("Текстовая часть DOCX превышает 4 МиБ")
            xml = archive.read(part)
        if re.search(rb"<!\s*(?:DOCTYPE|ENTITY)\b", xml, re.I):
            raise ValueError("В текстовой части DOCX присутствуют определения XML")
        return ElementTree.fromstring(xml)
    except (BadZipFile, KeyError, ElementTree.ParseError, RuntimeError, NotImplementedError) as exc:
        raise ValueError("Не удалось прочитать DOCX") from exc


def docx_text(data):
    root = docx_root(data)
    word = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    paragraphs = ["".join(node.text or "" for node in paragraph.iter(word + "t"))
                  for paragraph in root.iter(word + "p")]
    return compact(" ".join(paragraphs))


def read_protocol(data, numbers, lot_number, *, use_ocr=True):
    if data.startswith(b"%PDF-"):
        pages = pdf_text(data, use_ocr)
    elif data.startswith(b"PK\x03\x04"):
        pages = [(docx_text(data), "docx")]
    elif data.lstrip().startswith(b"<"):
        soup = BeautifulSoup(data, "html.parser")
        pages = [(compact(soup.get_text(" ", strip=True)), "html")]
    else:
        raise ValueError("Неподдерживаемый формат итогового файла")
    return interpret(pages, numbers, lot_number)
