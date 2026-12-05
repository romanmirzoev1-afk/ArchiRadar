"""Локальный эксперимент A/B/C. Стабильный сборщик 0.2.0 остаётся отдельным."""

import argparse
import csv
import hashlib
import ipaddress
import json
import os
import re
import socket
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from queue import Empty, Queue
from threading import Thread
from time import monotonic, sleep, time
from urllib.parse import urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup
from filelock import FileLock
from protego import Protego

from ai_web_parser.access import BOT, USER_AGENT, canonical_url
from ai_web_parser.content import ASSET, SKIP, clean_markdown, document_base, images, metadata
from ai_web_parser.core import BLOCKED, analyse, atomic_write, digest, now, write_json
from ai_web_parser.report import Resources

MODES = {"A": (5, 2), "B": (20, 2), "C": (20, 3)}
AUX_LIMIT = 100
TOTAL_NAVIGATIONS = 45
STOP_STATUS = {401, 403, 429}
SITE_SECONDS = 300
MAX_WAIT_SECONDS = 60
ROBOTS_CACHE_SECONDS = 3600


class BudgetReached(Exception):
    pass


class AccessStopped(Exception):
    pass


class RobotsDenied(Exception):
    pass


class Deferred(Exception):
    """Запрос отложен, очередь и использованный бюджет сохраняются."""


def load(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def public_destination(host):
    result = Queue(maxsize=1)

    def resolve():
        try:
            result.put(socket.getaddrinfo(host, None, type=socket.SOCK_STREAM))
        except OSError:
            result.put([])

    Thread(target=resolve, daemon=True).start()
    try:
        records = result.get(timeout=5)
    except Empty as exc:
        raise OSError("Истекло время проверки DNS") from exc
    if not records:
        raise OSError("Не удалось проверить публичный DNS")
    return bool(records) and all(ipaddress.ip_address(row[4][0]).is_global for row in records)


class Network:
    def __init__(self, path, state, mode, hosts, policy, client, verify=public_destination):
        self.path, self.state, self.mode = path, state, mode
        self.hosts, self.policy, self.client, self.verify = set(hosts), policy, client, verify
        self.rules = {}
        self.waited = 0.0
        self.interrupted_wait = 0.0
        self.fetch_time = 0.0
        self.delay = max(3, policy.get("min_navigation_interval_seconds", 3))
        seconds = min(SITE_SECONDS, policy.get("site_seconds", SITE_SECONDS))
        self.started_wall = time()
        self.started_mono = monotonic()
        self.deadline_seconds = seconds
        self.wait_events = []
        self.last_monotonic = None
        self.loader = "html"
        self.navigation_cap = MODES[mode][0]
        self.last_media = ""

    def remaining(self):
        return self.deadline_seconds - max(time() - self.started_wall, monotonic() - self.started_mono)

    def check_time(self):
        if self.remaining() <= 0:
            raise Deferred("Истёк предел времени обработки")

    def cooldown(self):
        delay = max(self.delay, self.state.get("known_delay", 0))
        wall = self.state.get("last_request_epoch", 0) + delay - time()
        if self.last_monotonic is None:
            return wall
        return max(wall, self.last_monotonic + delay - monotonic())

    def persist(self):
        write_json(self.path, self.state)

    def stop(self, reason):
        self.state["blocked"] = reason
        self.persist()
        raise AccessStopped(reason)

    def check_host(self, url):
        host = urlsplit(url).hostname
        if host not in self.hosts:
            raise RobotsDenied("Хост вне согласованного списка")
        try:
            public = self.verify(host)
        except OSError as exc:
            raise AccessStopped("Не удалось проверить публичный DNS") from exc
        if not public:
            self.stop("Хост не является публичным")

    def send(self, url, kind):
        if self.state.get("blocked"):
            raise AccessStopped(self.state["blocked"])
        self.check_time()
        self.check_host(url)
        events = self.state["requests"]
        rows = [event for event in events if event["mode"] == self.mode]
        navigations = sum(row["kind"] == "navigation" for row in rows)
        total_nav = sum(row["kind"] == "navigation" for row in events)
        limit = min(MODES[self.mode][0], self.navigation_cap, self.policy.get("max_navigations_per_mode", 20))
        total_limit = min(TOTAL_NAVIGATIONS, self.policy.get("max_navigations_total", 45))
        if kind == "navigation" and (navigations >= limit or total_nav >= total_limit):
            raise BudgetReached("Исчерпан бюджет навигаций")
        if kind == "navigation" and self.loader == "chromium" and sum(
            row.get("loader") == "chromium" and row["kind"] == "navigation" for row in rows
        ) >= 3:
            raise BudgetReached("Исчерпан резерв Chromium")
        if kind != "navigation" and len(rows) - navigations >= AUX_LIMIT:
            raise BudgetReached("Исчерпан бюджет вспомогательных запросов")
        if kind in {"script", "data"} and sum(row["kind"] in {"script", "data"} for row in rows) >= 12:
            raise BudgetReached("Исчерпан бюджет ресурсов Chromium")
        if len(rows) >= 120:
            raise BudgetReached("Исчерпан общий бюджет HTTP-запросов режима")
        remaining = self.cooldown()
        if remaining > 0:
            if remaining > min(MAX_WAIT_SECONDS, self.remaining()):
                self.wait_events.append({"planned": remaining, "observed": 0, "status": "deferred"})
                raise Deferred("Обязательная пауза выходит за предел ожидания или времени обработки")
            started = monotonic()
            sleep(remaining)
            observed = monotonic() - started
            if observed > remaining + 2:
                self.waited += remaining
                self.interrupted_wait += observed - remaining
                self.wait_events.append({"planned": remaining, "observed": observed, "status": "interrupted"})
                raise Deferred("Обнаружен длительный перерыв во время ожидания")
            self.waited += observed
            if self.cooldown() > 0:
                raise Deferred("После ожидания обязательный интервал ещё не истёк")
        self.check_time()
        event = {"mode": self.mode, "kind": kind, "url": url, "at": now(), "loader": self.loader}
        events.append(event)
        self.state["last_request_epoch"] = time()
        self.last_monotonic = monotonic()
        self.persist()
        started = monotonic()
        try:
            self.check_time()
            with self.client.stream("GET", url, timeout=min(15, self.remaining())) as response:
                self.check_time()
                status = response.status_code
                event["status"] = status
                if status in STOP_STATUS or (status >= 400 and response.headers.get("retry-after")):
                    self.stop(f"HTTP {status}")
                location = response.headers.get("location") if response.is_redirect else None
                if location or status != 200:
                    return status, location, ""
                media = response.headers.get("content-type", "").casefold()
                self.last_media = media.partition(";")[0].strip()
                if kind == "navigation" and not any(x in media for x in ("text/html", "application/xhtml+xml")):
                    event["ignored"] = "не HTML"
                    return status, None, ""
                if ((kind == "script" and not any(x in media for x in ("javascript", "ecmascript"))) or
                        (kind == "data" and "json" not in media)):
                    event["ignored"] = "тип ресурса не разрешён"
                    return status, None, ""
                data = bytearray()
                maximum = 512_000 if kind in {"robots", "script", "data"} else 4_000_000
                for chunk in response.iter_bytes():
                    self.check_time()
                    if len(data) + len(chunk) > maximum:
                        event["ignored"] = "ответ превышает предел"
                        if kind == "robots":
                            self.stop("robots.txt превышает предел размера")
                        return status, None, ""
                    data.extend(chunk)
                return status, None, data.decode(response.encoding or "utf-8", errors="replace")
        finally:
            self.fetch_time += monotonic() - started
            self.persist()

    def robot_rules(self, url):
        p = urlsplit(url)
        origin = f"{p.scheme}://{p.netloc}"
        cache = self.state.setdefault("robots_cache", {})
        saved = cache.get(origin)
        if origin not in self.rules and saved and 0 <= time() - saved["time"] <= ROBOTS_CACHE_SECONDS:
            self.rules[origin] = Protego.parse(saved["text"]) if saved["text"] is not None else None
        if origin not in self.rules:
            candidate = origin + "/robots.txt"
            for _ in range(6):
                try:
                    status, location, text = self.send(candidate, "robots")
                except (httpx.HTTPError, RobotsDenied, ValueError):
                    self.stop("Не удалось получить правила robots.txt")
                if status in (404, 410):
                    self.rules[origin] = None
                    cache[origin] = {"time": time(), "text": None}
                    self.persist()
                    break
                if location:
                    candidate = canonical_url(urljoin(candidate, location))
                    continue
                if status != 200:
                    self.stop(f"Не удалось подтвердить правила robots.txt, HTTP {status}")
                if BeautifulSoup(text, "html.parser").find(["html", "title"]):
                    self.stop("Вместо robots.txt получен HTML")
                rules = Protego.parse(text)
                rate = rules.request_rate(BOT)
                self.delay = max(self.delay, rules.crawl_delay(BOT) or 0,
                                 rate.seconds / rate.requests if rate and rate.requests else 0)
                self.state["known_delay"] = max(self.delay, self.state.get("known_delay", 0))
                cache[origin] = {"time": time(), "text": text}
                self.persist()
                self.rules[origin] = rules
                break
            else:
                self.stop("Слишком много перенаправлений robots.txt")
        return self.rules[origin]

    def page(self, url):
        for _ in range(6):
            self.check_time()
            self.check_host(url)
            rules = self.robot_rules(url)
            if rules and not rules.can_fetch(url, BOT):
                raise RobotsDenied("Запрещено в robots.txt")
            status, location, text = self.send(url, "navigation")
            if location:
                url = canonical_url(urljoin(url, location))
                continue
            return url, status, text
        raise RobotsDenied("Слишком много перенаправлений страницы")


def crawl(network, mode, start, output):
    from crawl4ai.markdown_generation_strategy import DefaultMarkdownGenerator

    generator = DefaultMarkdownGenerator()
    _, max_depth = MODES[mode]
    saved = network.state.get("progress", {}).get(mode, {})
    pages, attempts = saved.get("pages", []), saved.get("attempts", [])
    links_seen = set(saved.get("links_seen", [start]))
    queue = saved.get("queue", [(start, 0, "", False)])
    started = monotonic()
    deferred = None

    def checkpoint(pending):
        network.state.setdefault("progress", {})[mode] = dict(
            pages=pages, attempts=attempts, links_seen=sorted(links_seen), queue=pending,
            seconds=saved.get("seconds", 0) + monotonic() - started,
            fetch_seconds=saved.get("fetch_seconds", 0) + network.fetch_time,
            wait_seconds=saved.get("wait_seconds", 0) + network.waited,
            interrupted_wait_seconds=saved.get("interrupted_wait_seconds", 0) + network.interrupted_wait,
            wait_events=saved.get("wait_events", []) + network.wait_events,
        )
        network.persist()

    while queue:
        # Учитываем кандидатов в карточки в общей очереди, глубина остаётся жёсткой.
        queue.sort(key=lambda row: (not row[3], row[1]))
        current = queue.pop(0)
        url, depth, label, candidate = current
        checkpoint([current, *queue])
        attempt = {"url": url, "depth": depth}
        attempts.append(attempt)
        try:
            final, status, html = network.page(url)
            attempt.update(final_url=final, http_status=status)
            links_seen.add(final)
            if status != 200 or not html:
                attempt["status"] = "нет HTML"
                continue
            soup, sections, links = analyse(html, final, label)
            titles = [x.get_text(" ", strip=True) for x in soup.select("title,h1")]
            if soup.select_one("#challenge-form") or any(BLOCKED.fullmatch(title) or re.fullmatch(
                    r"checking your browser|verify you are human|подтвердите, что вы человек", title, re.I
            ) for title in titles):
                network.stop("Экран проверки доступа")
            conversion_started = monotonic()
            markdown_soup = BeautifulSoup(html, "html.parser")
            for element in markdown_soup.select("script,style,noscript,template"):
                element.decompose()
            original = generator.generate_markdown(
                str(markdown_soup), document_base(soup, final), citations=False
            ).raw_markdown.strip()
            cleaned, _ = clean_markdown(original, soup)
            attempt["conversion_seconds"] = monotonic() - conversion_started
            key = digest(final)[:24]
            raw_file, clean_file = f"raw/{key}.md", f"clean/{key}.md"
            if not any(item["url"] == final for item in pages):
                atomic_write(output / raw_file, original)
                atomic_write(output / clean_file, cleaned)
                pages.append(dict(
                    url=final, depth=depth, at=now(), raw=raw_file, clean=clean_file,
                    raw_chars=len(original), clean_chars=len(cleaned), sections=sections,
                    fingerprint=digest(cleaned), title=titles[-1] if titles else "",
                    project_candidate=candidate, link_label=label, metadata=metadata(soup),
                    source_images=images(soup, final),
                ))
            attempt["status"] = "saved"
            if depth < max_depth:
                for target, caption, _, project in sorted(links, key=lambda x: x[3] is None):
                    p = urlsplit(target)
                    if (p.hostname in network.hosts and target not in links_seen and p.path != "/"
                            and not ASSET.search(p.path) and not SKIP.search(p.path)):
                        links_seen.add(target)
                        queue.append((target, depth + 1, caption, project is not None))
        except Deferred as exc:
            deferred = str(exc)
            attempt["status"] = deferred
            checkpoint([current, *queue])
            break
        except BudgetReached as exc:
            attempt["status"] = str(exc)
            queue.insert(0, current)
            break
        except AccessStopped as exc:
            attempt["status"] = str(exc)
            break
        except (RobotsDenied, httpx.HTTPError, ValueError) as exc:
            attempt["status"] = str(exc) if isinstance(exc, RobotsDenied) else type(exc).__name__
        finally:
            if deferred is None:
                checkpoint(queue)
    elapsed = monotonic() - started
    counts = [event for event in network.state["requests"] if event["mode"] == mode]
    return dict(pages=pages, attempts=attempts, seconds=saved.get("seconds", 0) + elapsed,
                fetch_seconds=saved.get("fetch_seconds", 0) + network.fetch_time,
                conversion_seconds=sum(a.get("conversion_seconds", 0) for a in attempts),
                wait_seconds=saved.get("wait_seconds", 0) + network.waited,
                interrupted_wait_seconds=saved.get("interrupted_wait_seconds", 0) + network.interrupted_wait,
                wait_events=saved.get("wait_events", []) + network.wait_events, deferred=deferred,
                navigation=sum(e["kind"] == "navigation" for e in counts),
                auxiliary=sum(e["kind"] != "navigation" for e in counts), blocked=network.state.get("blocked"))


def run_site(job, runner=crawl, verify=public_destination):
    start, root, policy, modes, *options = job
    retry_timeout = bool(options and options[0])
    host = urlsplit(start).hostname
    state_path = root / "state" / f"{host}.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(str(state_path) + ".lock", timeout=0):
        return _run_site(start, host, root, state_path, policy, modes, runner, verify, retry_timeout)


def _run_site(start, host, root, state_path, policy, modes, runner, verify, retry_timeout):
    config = {"url": start, "policy": policy, "limits": {k: list(v) for k, v in MODES.items()},
              "max_aux": AUX_LIMIT, "max_total": TOTAL_NAVIGATIONS}
    state = load(state_path) if state_path.exists() else {
        "config": config, "requests": [], "completed": {},
        "last_request_epoch": policy.get("last_request_epoch") or 0
    }
    if state["config"] != config:
        raise ValueError("Настройки возобновления изменились")
    for mode in modes:
        output = root / mode / host
        target = output / "result.json"
        previous_target = output / "result.before-retry.json"
        previous = None
        recorded = state["completed"].get(mode)
        if recorded:
            if not target.is_file() or hashlib.sha256(target.read_bytes()).hexdigest() != recorded:
                raise ValueError("Завершённый результат повреждён")
            result = load(target)
            if any(not (output / page[key]).is_file() for page in result["pages"] for key in ("raw", "clean")):
                raise ValueError("Отсутствует сохранённый Markdown")
            timeout = len(result["attempts"]) == 1 and result["attempts"][0]["status"] == "ReadTimeout"
            if not (retry_timeout and timeout and not result["pages"] and not state.get("blocked")):
                continue
            if not previous_target.exists():
                write_json(previous_target, result)
            elif hashlib.sha256(previous_target.read_bytes()).hexdigest() != recorded:
                raise ValueError("Исходный результат перед повтором повреждён")
            state["completed"].pop(mode)
            write_json(state_path, state)
        if previous_target.exists():
            previous = load(previous_target)
        if state.get("blocked"):
            result = dict(pages=[], attempts=[], seconds=0, fetch_seconds=0, wait_seconds=0,
                          navigation=0, auxiliary=0, blocked=state["blocked"], skipped=True)
        else:
            with Resources() as resources, httpx.Client(
                headers={"User-Agent": USER_AGENT}, timeout=15, follow_redirects=False, trust_env=False
            ) as client:
                network = Network(state_path, state, mode, policy["hosts"], policy, client, verify)
                result = runner(network, mode, start, output)
            result["resources"] = resources.result
        if previous:
            result["attempts"] = previous["attempts"] + result["attempts"]
            for key in ("seconds", "fetch_seconds", "conversion_seconds", "wait_seconds"):
                result[key] = previous.get(key, 0) + result.get(key, 0)
            if "resources" in result and "resources" in previous:
                stats, earlier = result["resources"], previous["resources"]
                for key in ("cpu_seconds", "elapsed_seconds", "samples"):
                    stats[key] += earlier[key]
                stats["peak_working_set_mib"] = max(stats["peak_working_set_mib"], earlier["peak_working_set_mib"])
                stats["average_total_cpu_percent"] = round(
                    100 * stats["cpu_seconds"] / stats["elapsed_seconds"] / stats["logical_processors"], 3
                )
        result.update(host=host, mode=mode, start=start, at=now())
        write_json(target, result)
        if result.get("deferred"):
            return host
        state.get("progress", {}).pop(mode, None)
        state["completed"][mode] = hashlib.sha256(target.read_bytes()).hexdigest()
        write_json(state_path, state)
    return host


def safe_site(job):
    try:
        return run_site(job), None
    except Exception as exc:
        host = urlsplit(job[0]).hostname
        error = type(exc).__name__
        write_json(job[1] / "errors" / f"{host}.json", {"host": host, "error": error, "at": now()})
        return host, error


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--checks", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--only")
    parser.add_argument("--skip")
    parser.add_argument("--retry-timeout", action="store_true",
                        help="Разрешить один повтор начального ReadTimeout в пределах оставшегося бюджета")
    parser.add_argument("--modes", default="ABC", choices=("A", "AB", "ABC", "B"))
    ns = parser.parse_args()
    with ns.input.open(encoding="utf-8-sig") as file:
        urls = [canonical_url(row["Адрес сайта"]) for row in csv.DictReader(file)]
    policies = {canonical_url(row["url"]): row for row in load(ns.checks)}
    expected = 20 if ns.modes == "B" else 10
    if len(urls) != expected or len({urlsplit(url).hostname for url in urls}) != expected or not set(urls) <= policies.keys():
        parser.error(f"Нужно {expected} подтверждённых уникальных сайтов и правила для каждого")
    if ns.modes == "B" and any(policies[url].get("verification") != "Подтверждён"
                            or not policies[url].get("pilot_eligible", True)
                            or urlsplit(url).hostname not in policies[url].get("hosts", []) for url in urls):
        parser.error("В режиме B все записи требуют положительного решения о принадлежности и допуске")
    os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    os.environ.setdefault("CRAWL4AI_NO_CLOUD_NOTICE", "1")
    os.environ.setdefault("CRAWL4_AI_BASE_DIRECTORY", str(ns.output.resolve()))
    if ns.retry_timeout and not ns.only:
        parser.error("Повтор доступен только для одного явно указанного домена")
    jobs = [(url, ns.output.resolve(), policies[url], ns.modes, ns.retry_timeout) for url in urls
            if (not ns.only or urlsplit(url).hostname == ns.only) and urlsplit(url).hostname != ns.skip]
    if not jobs:
        parser.error("Нет сайтов для запуска")
    with ProcessPoolExecutor(max_workers=min(5, len(jobs))) as pool:
        for host, error in pool.map(safe_site, jobs):
            print(host, error or "save", flush=True)


if __name__ == "__main__":
    main()
