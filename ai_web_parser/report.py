"""Локальный Excel-отчёт и измерение ресурсов прогона."""

import platform
import threading
from importlib.metadata import version
from pathlib import Path
from time import monotonic

import psutil
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill

HEADERS = (
    "Название компании", "Адрес сайта", "Статус парсинга",
    "Количество обработанных страниц", "Количество полученных символов",
    "Время обработки, с", "Найденные разделы", "Ошибки",
    "Путь к сохранённым данным",
)


class Resources:
    interval = 0.1

    def __init__(self):
        self.root = psutil.Process()
        self.observed = {}
        self.peak = 0
        self.chromium_peak = 0
        self.samples = 0
        self.stop = threading.Event()

    def sample(self):
        total = chromium = 0
        for process in [self.root, *self.root.children(recursive=True)]:
            try:
                with process.oneshot():
                    key = (process.pid, process.create_time())
                    rss = process.memory_info().rss
                    cpu = process.cpu_times()
                    is_chromium = process.name().lower().startswith(("chrome", "chromium"))
                cpu = cpu.user + cpu.system
                first = self.observed.get(key, (0, 0, False))[0]
                self.observed[key] = (first, cpu, is_chromium)
                total += rss
                chromium += rss if is_chromium else 0
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        self.peak = max(self.peak, total)
        self.chromium_peak = max(self.chromium_peak, chromium)
        self.samples += 1

    def __enter__(self):
        cpu = self.root.cpu_times()
        self.observed[(self.root.pid, self.root.create_time())] = (
            cpu.user + cpu.system, cpu.user + cpu.system, False
        )
        self.start = monotonic()
        self.sample()

        def watch():
            while not self.stop.wait(self.interval):
                self.sample()

        self.worker = threading.Thread(target=watch, daemon=True)
        self.worker.start()
        return self

    def __exit__(self, *exc):
        self.stop.set()
        self.worker.join()
        self.sample()
        elapsed = monotonic() - self.start
        cpu = sum(last - first for first, last, _ in self.observed.values())
        chromium = sum(last - first for first, last, browser in self.observed.values() if browser)
        cores = psutil.cpu_count() or 1
        self.result = {
            "elapsed_seconds": round(elapsed, 3), "cpu_seconds": round(cpu, 3),
            "chromium_cpu_seconds": round(chromium, 3),
            "average_total_cpu_percent": round(100 * cpu / elapsed / cores, 3),
            "peak_working_set_mib": round(self.peak / 2**20, 2),
            "peak_chromium_working_set_mib": round(self.chromium_peak / 2**20, 2),
            "sample_interval_seconds": self.interval, "samples": self.samples,
            "logical_processors": cores,
            "system_memory_mib": round(psutil.virtual_memory().total / 2**20),
            "system": platform.platform(), "python": platform.python_version(),
            "crawl4ai": version("crawl4ai"), "playwright": version("playwright"),
        }


def export_xlsx(results, path):
    from urllib.parse import urlsplit

    path = Path(path)
    book = Workbook()
    sheet = book.active
    sheet.title = "Результаты пилота"
    sheet.append(HEADERS)
    for cell in sheet[1]:
        cell.fill = PatternFill("solid", fgColor="173753")
        cell.font = Font(color="FFFFFF", bold=True)
        cell.alignment = Alignment(wrap_text=True, vertical="center")
    for result in results:
        host = urlsplit(result["url"]).hostname
        local = f"sites/{host}/result.json"
        sheet.append((
            result["name"], result["url"], result["status"], result["page_count"],
            result["characters"], result["seconds"], ", ".join(result["sections"]),
            "\n".join(result["errors"]), local,
        ))
        for cell in sheet[sheet.max_row]:
            cell.alignment = Alignment(wrap_text=True, vertical="top")
            if isinstance(cell.value, str):
                cell.data_type = "s"
            if cell.row % 2 == 0:
                cell.fill = PatternFill("solid", fgColor="EAF3FA")
        row = sheet.max_row
        sheet.cell(row, 2).hyperlink = result["url"]
        sheet.cell(row, 9).hyperlink = local
        sheet.cell(row, 6).number_format = "0.000"
        sheet.row_dimensions[row].height = max(40, 26 * len(result["errors"]))
    for column, width in zip("ABCDEFGHI", (35, 29, 19, 24, 24, 18, 34, 51, 41)):
        sheet.column_dimensions[column].width = width
    sheet.row_dimensions[1].height = 48
    sheet.freeze_panes = "C2"
    sheet.auto_filter.ref = sheet.dimensions
    path.parent.mkdir(parents=True, exist_ok=True)
    book.save(path)
