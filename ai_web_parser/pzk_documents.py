"""Локальный поиск плит закрытия кабеля в закупочных документах."""

import io
import re
from pathlib import PurePath
from zipfile import BadZipFile, ZipFile

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

from .content import compact
from .rad_protocol import docx_root, pdf_text

FORMATS = {".pdf", ".docx", ".xlsx", ".zip"}
PLATE = re.compile(
    r"\bплит\w*\b[^;.!?]{0,80}?\b(?:закрыти[яею]|закрыван\w*|защит\w*)\s+(?:для\s+)?кабел\w*"
    r"|\bплит\w*\s+(?:п[з3]к|pzk)\b"
    r"|\b(?:п[з3]к|pzk)\b\s*[:(—-]?\s*(?:\d{2,4}\s*[xх×*]\s*\d{2,4}|плит\w*\b)", re.I,
)
WORD = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def excerpt(value):
    text = compact(value)
    match = PLATE.search(text)
    if match:
        start = max(0, match.start() - 24)
        end = min(len(text), match.end() + 85)
        return ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")
    return None


def word_rows(data):
    body = docx_root(data).find(WORD + "body")
    if body is None:
        raise ValueError("В DOCX отсутствует основная часть документа")
    paragraphs = tables = 0
    for element in body:
        if element.tag == WORD + "p":
            paragraphs += 1
            yield f"абзац {paragraphs}", "".join(node.text or "" for node in element.iter(WORD + "t"))
        elif element.tag == WORD + "tbl":
            tables += 1
            for index, row in enumerate(element.findall(WORD + "tr"), 1):
                cells = [" ".join("".join(t.text or "" for t in p.iter(WORD + "t"))
                                  for p in cell.iter(WORD + "p")) for cell in row.findall(WORD + "tc")]
                yield f"таблица {tables}, строка {index}", " ".join(cells)


def sheet_rows(data):
    with ZipFile(io.BytesIO(data)) as archive:
        members = archive.infolist()
        if len(members) > 400 or sum(member.file_size for member in members) > 24 * 1024 * 1024:
            raise ValueError("Распакованный XLSX превышает лимит")
    book = load_workbook(io.BytesIO(data), read_only=True, data_only=True, keep_links=False)
    try:
        count = 0
        for sheet in book.worksheets:
            # Метаданные размеров бывают неверны в ведомостях сторонних генераторов.
            sheet.reset_dimensions()
            for index, row in enumerate(sheet.iter_rows(values_only=True), 1):
                count += 1
                if count > 20_000 or len(row) > 256:
                    raise ValueError("Ведомость превышает лимит строк или столбцов")
                yield f"лист «{sheet.title}», строка {index}", " ".join(str(v) for v in row if v is not None)
    finally:
        book.close()


def document_matches(data, name, use_ocr):
    suffix = PurePath(name).suffix.casefold()
    try:
        unreadable = 0
        if suffix == ".zip":
            return archive_matches(data, use_ocr)
        if suffix == ".pdf":
            if not data.startswith(b"%PDF-"):
                raise ValueError("Ссылка не вернула PDF")
            pages = pdf_text(data, use_ocr, minimum_text=1, max_pages=150, allow_partial=True)
            unreadable = sum(not text for text, _ in pages)
            blocks = ((f"страница {i}", text) for i, (text, _) in enumerate(pages, 1))
        elif suffix == ".docx":
            blocks = word_rows(data)
        elif suffix == ".xlsx":
            blocks = sheet_rows(data)
        else:
            raise ValueError("Формат приложения не поддерживается")
        matches = []
        for locator, value in blocks:
            if match := excerpt(value):
                matches.append({"locator": locator, "excerpt": match})
                if len(matches) == 12:
                    break
        return matches, unreadable
    except (BadZipFile, InvalidFileException, KeyError, IndexError, RuntimeError, SyntaxError) as exc:
        raise ValueError("Не удалось прочитать приложение указанного формата") from exc


def archive_matches(data, use_ocr):
    matches = []
    skipped = 0
    with ZipFile(io.BytesIO(data)) as archive:
        members = [item for item in archive.infolist() if not item.is_dir()]
        supported = [item for item in members if PurePath(item.filename).suffix.casefold() in {".pdf", ".docx", ".xlsx"}]
        if not supported:
            raise ValueError("В ZIP нет PDF, DOCX или XLSX")
        if len(members) > 200 or len(supported) > 24 or sum(m.file_size for m in supported) > 24 * 1024 * 1024:
            raise ValueError("Содержимое ZIP превышает лимит")
        skipped += len(members) - len(supported)
        for item in supported:
            try:
                found, unreadable = document_matches(archive.read(item), item.filename, use_ocr)
                skipped += unreadable
            except (BadZipFile, ValueError, RuntimeError, NotImplementedError):
                skipped += 1
                continue
            matches.extend({**match, "locator": f"{item.filename}, {match['locator']}"} for match in found)
    return matches[:12], skipped
