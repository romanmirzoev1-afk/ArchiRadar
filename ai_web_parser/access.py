"""Адреса, правила robots.txt и частота обращений."""

import asyncio
import ipaddress
import re
import socket
from time import monotonic
from urllib.parse import quote, unquote_plus, urljoin, urlsplit, urlunsplit

import httpx
from protego import Protego

BOT = "ArchiRadarBot"
USER_AGENT = f"{BOT}/0.1"
TRACKING = {"gclid", "fbclid", "yclid", "_openstat", "ymclid"}


def canonical_url(value):
    p = urlsplit(value.strip())
    host = p.hostname
    if p.scheme not in {"http", "https"} or not host or p.username or p.password:
        raise ValueError("Ожидается публичный адрес HTTP(S)")
    host = host.encode("idna").decode("ascii").lower().rstrip(".")
    if p.port not in {None, 80 if p.scheme == "http" else 443}:
        raise ValueError("Нестандартный порт")
    if not re.fullmatch(r"[a-z0-9.-]+", host) or "." not in host:
        raise ValueError("Ожидается публичное доменное имя")
    query = [
        item for item in p.query.split("&") if item
        and (key := unquote_plus(item.partition("=")[0]).lower()) not in TRACKING
        and not key.startswith("utm_")
    ]
    path = quote(p.path or "/", safe="/%:@!$&'()*+,;=-._~")
    path = re.sub(r"%[0-9a-fA-F]{2}", lambda match: match[0].upper(), path)
    return urlunsplit((p.scheme, host, path, "&".join(query), ""))


async def public_host(host):
    addresses = await asyncio.wait_for(
        asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM), 8
    )
    return bool(addresses) and all(ipaddress.ip_address(a[4][0]).is_global for a in addresses)


class AccessDenied(Exception):
    pass


class Access:
    def __init__(self, hosts, delay=3, verify_host=public_host):
        self.hosts = frozenset(hosts)
        self.delay = max(3, delay)
        self.verify_host = verify_host
        self.rules = {}
        self.last = None
        self.wait_seconds = 0.0
        self.dns = {}
        self.client = httpx.AsyncClient(
            headers={"User-Agent": USER_AGENT}, timeout=12, follow_redirects=False
        )

    async def close(self):
        await self.client.aclose()

    async def read_public(self, url, *, limit, redirect=None, read_form=None):
        """Прочитать ограниченный ответ. Маршрут перенаправления проверяет вызывающий."""
        method = "POST" if read_form is not None else "GET"
        headers = {"X-Requested-With": "XMLHttpRequest"} if read_form is not None else None
        for _ in range(3):
            await self.check(url)
            await self.wait()
            async with self.client.stream(method, url, data=read_form, headers=headers) as response:
                if response.is_redirect and response.headers.get("location") and redirect and method == "GET":
                    url = redirect(urljoin(url, response.headers["location"]))
                    continue
                if response.status_code != 200:
                    raise AccessDenied(f"HTTP {response.status_code}")
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(data) + len(chunk) > limit:
                        raise ValueError("Ответ превышает лимит размера")
                    data.extend(chunk)
                return bytes(data), url
        raise AccessDenied("Слишком много перенаправлений")

    async def check_host(self, url):
        host = urlsplit(url).hostname
        if host not in self.hosts:
            raise AccessDenied(f"Хост вне разрешённого списка: {host}")
        if host not in self.dns:
            try:
                self.dns[host] = await self.verify_host(host)
            except (OSError, TimeoutError) as exc:
                raise AccessDenied(f"Не удалось подтвердить публичный DNS: {host}") from exc
        if not self.dns[host]:
            raise AccessDenied(f"Хост не является публичным: {host}")

    async def _robots(self, origin):
        from urllib.parse import urljoin

        url = f"{origin}/robots.txt"
        for _ in range(6):
            await self.check_host(url)
            try:
                async with self.client.stream("GET", url) as response:
                    status = response.status_code
                    if status in {404, 410}:
                        return None
                    if response.is_redirect and response.headers.get("location"):
                        url = canonical_url(urljoin(url, response.headers["location"]))
                        continue
                    if status != 200:
                        raise AccessDenied(f"robots.txt HTTP {status}")
                    data = bytearray()
                    async for chunk in response.aiter_bytes():
                        data.extend(chunk)
                        if len(data) > 512_000:
                            raise AccessDenied("robots.txt превышает 500 КиБ")
                    return Protego.parse(data.decode("utf-8-sig", errors="replace"))
            except (httpx.HTTPError, ValueError) as exc:
                raise AccessDenied(f"robots.txt недоступен: {type(exc).__name__}") from exc
        raise AccessDenied("Слишком много перенаправлений robots.txt")

    async def check(self, url):
        await self.check_host(url)
        p = urlsplit(url)
        origin = f"{p.scheme}://{p.netloc}"
        if origin not in self.rules:
            try:
                self.rules[origin] = await self._robots(origin)
            except AccessDenied as exc:
                self.rules[origin] = exc
        rules = self.rules[origin]
        if isinstance(rules, AccessDenied):
            raise rules
        if rules and not rules.can_fetch(url, BOT):
            raise AccessDenied("Запрещено в robots.txt")
        return rules

    async def wait(self):
        delay = self.delay
        for rules in self.rules.values():
            if not isinstance(rules, Protego):
                continue
            rate = rules.request_rate(BOT)
            delay = max(delay, rules.crawl_delay(BOT) or 0)
            if rate and rate.requests:
                delay = max(delay, rate.seconds / rate.requests)
        if self.last is not None:
            remaining = self.last + delay - monotonic()
            if remaining > 0:
                before = monotonic()
                await asyncio.sleep(remaining)
                self.wait_seconds += monotonic() - before
        self.last = monotonic()
