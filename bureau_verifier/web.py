"""Ограниченная проверка HTTP с учётом правил источника."""

import http.client
import re
import socket
import ssl
from time import monotonic, sleep
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup
from protego import Protego

from .dns import addresses, now, public_ip
from .inputs import normalize, public_name

BOT = "ArchiRadarBot"
CHALLENGE = re.compile(r"just a moment|captcha|проверка браузера|access denied", re.I)
MAX_BYTES = 512_000
STOP = {401, 403, 429}


def request(url, ip):
    """Соединяется с ранее проверенным IP, сохраняя исходные Host и TLS SNI."""
    p = urlsplit(url)
    secure = p.scheme == "https"
    port = p.port or (443 if secure else 80)
    if not public_ip(ip):
        raise ValueError("Непубличный IP")
    conn = http.client.HTTPConnection(p.hostname, port, timeout=7)

    def connect():
        raw = socket.create_connection((ip, port), timeout=7)
        try:
            if raw.getpeername()[0] != ip and not _same_ip(raw.getpeername()[0], ip):
                raise OSError("Фактический адрес подключения не совпал с DNS")
            conn.sock = ssl.create_default_context().wrap_socket(raw, server_hostname=p.hostname) if secure else raw
        except BaseException:
            raw.close()
            raise

    conn.connect = connect
    try:
        target = p.path + ("?" + p.query if p.query else "")
        conn.request("GET", target, headers={
            "User-Agent": BOT + "/0.1", "Accept-Encoding": "identity", "Connection": "close",
        })
        response = conn.getresponse()
        body = response.read(MAX_BYTES + 1)
        if len(body) > MAX_BYTES:
            body = b""
        charset = response.headers.get_content_charset() or "utf-8"
        try:
            decoded = body.decode(charset, errors="replace")
        except LookupError:
            decoded = body.decode("utf-8", errors="replace")
        return response.status, response.getheader("Location"), response.headers.get_content_type(), decoded
    finally:
        conn.close()


def _same_ip(left, right):
    from ipaddress import ip_address

    return ip_address(left) == ip_address(right)


class Web:
    def __init__(self, resolver, allowed_hosts, send=request):
        self.resolver = resolver
        self.allowed_hosts = allowed_hosts
        self.send = send
        self.last = {}
        self.rules = {}
        self.stopped = set()

    def _fetch(self, url, host, ip, delay, evidence, *, hop=None, robots=False):
        gap = delay - (monotonic() - self.last.get(host, -1e9))
        if gap > 15:
            evidence("http", "Пауза источника превышает предел ожидания", url=url)
            return None
        if gap > 0:
            sleep(gap)
        self.last[host] = monotonic()
        started = monotonic()
        try:
            status, target, content_type, body = self.send(url, ip)
        except (OSError, ValueError, http.client.HTTPException) as error:
            evidence("http", "Ошибка TLS" if isinstance(error, ssl.SSLError) else "Ошибка соединения",
                     url=url, os_error=type(error).__name__, elapsed_ms=round((monotonic()-started)*1000))
            return None
        fields = dict(url=url, http_status=status, elapsed_ms=round((monotonic()-started)*1000))
        if hop is not None:
            fields["hop"] = hop
        if target:
            try:
                fields["redirect_to"] = normalize(urljoin(url, target))
            except ValueError:
                evidence("http", "Недопустимый адрес перенаправления", **fields)
                return None
        evidence("http", "Ответ robots.txt" if robots else "Ответ сайта", **fields)
        if status in STOP:
            self.stopped.add(host)
        return status, fields.get("redirect_to"), content_type, body

    def examine(self, initial_url, evidence, *, max_redirects=3):
        url = initial_url
        visited = set()
        for hop in range(max_redirects + 1):
            p = urlsplit(url)
            host = p.hostname
            port = p.port or (443 if p.scheme == "https" else 80)
            if (not public_name(host) or host not in self.allowed_hosts
                    or port != (443 if p.scheme == "https" else 80)):
                evidence("http", "Назначение отсутствует в разрешённых правилах доступа", url=url, hop=hop)
                return "blocked_by_policy", url, None
            if host in self.stopped:
                return "restricted", url, None
            if url in visited:
                evidence("http", "Циклическое перенаправление", url=url, hop=hop)
                return "unknown", url, None
            visited.add(url)
            records = self.resolver.query(host)
            ips = addresses(records)
            for record in records:
                evidence("dns", record["rcode"], **record)
            if not ips or not all(public_ip(ip) for ip in ips):
                evidence("http", "Публичный адрес не подтверждён", url=url, hop=hop)
                return ("blocked_by_policy" if ips else "unknown"), url, None
            ip = ips[0]
            key = (p.scheme, p.netloc)
            delay = self.allowed_hosts[host]
            if key not in self.rules:
                robots_url = p._replace(path="/robots.txt", query="").geturl()
                result = self._fetch(robots_url, host, ip, delay, evidence, robots=True)
                rules = None
                if result and result[0] == 200 and result[2] == "text/plain" and result[3]:
                    rules = Protego.parse(result[3])
                elif result and result[0] in {404, 410}:
                    rules = Protego.parse("")
                self.rules[key] = rules
            rules = self.rules[key]
            if rules is None or not rules.can_fetch(url, BOT):
                evidence("http", "Доступ по robots.txt не разрешён", url=url, hop=hop)
                return ("restricted" if host in self.stopped else "blocked_by_policy"), url, None
            delay = max(delay, rules.crawl_delay(BOT) or 0)
            rate = rules.request_rate(BOT)
            if rate and rate.requests:
                delay = max(delay, rate.seconds / rate.requests)
            result = self._fetch(url, host, ip, delay, evidence, hop=hop)
            if result is None:
                return "unknown", url, None
            status, target, media_type, body = result
            if status in {301, 302, 303, 307, 308} and target:
                if hop == max_redirects:
                    evidence("http", "Исчерпан лимит перенаправлений", url=url, hop=hop)
                    return "unknown", url, None
                url = target
                continue
            if status in STOP:
                return "restricted", url, None
            if not 200 <= status < 300:
                return "unreachable", url, None
            if media_type not in {"text/html", "application/xhtml+xml"} or not body:
                return "reachable", url, None
            soup = BeautifulSoup(body, "html.parser")
            title = soup.title.get_text(" ", strip=True) if soup.title else ""
            if CHALLENGE.search(title) or soup.select_one("#challenge-form"):
                self.stopped.add(host)
                evidence("site", "Экран проверки доступа", url=url)
                return "restricted", url, None
            return "reachable", url, soup
