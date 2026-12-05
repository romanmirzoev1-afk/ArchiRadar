"""Наблюдения DNS с указанием источника и кода ответа."""

import ipaddress
import json
import re
import subprocess
from datetime import datetime, timezone
from time import monotonic

import httpx

TYPES = ("A", "AAAA")
NEGATIVE = {"NXDOMAIN", "NODATA"}
DUAL_QUERIES = {(resolver, rrtype) for resolver in ("system", "cloudflare") for rrtype in TYPES}
RCODES = {0: "NOERROR", 1: "FORMERR", 2: "SERVFAIL", 3: "NXDOMAIN", 5: "REFUSED"}
WINDOWS_CODES = {
    "DNS_ERROR_RCODE_NAME_ERROR": "NXDOMAIN",
    "DNS_INFO_NO_RECORDS": "NODATA",
    "DNS_ERROR_RCODE_SERVER_FAILURE": "SERVFAIL",
    "RCODE_SERVER_FAILURE": "SERVFAIL",
    "DNS_ERROR_RCODE_REFUSED": "REFUSED",
    "ERROR_TIMEOUT": "TIMEOUT",
    "WSAETIMEDOUT": "TIMEOUT",
    "DNS_ERROR_TIMEOUT": "TIMEOUT",
}
WINDOWS_QUERY = """
$ErrorActionPreference = 'Stop'
try {
    $rows = @(Resolve-DnsName -Name '%s.' -Type %s -DnsOnly -NoHostsFile -QuickTimeout)
    @{rows=@($rows | Select-Object Name,Type,TTL,Section,IPAddress,NameHost,MinimumTTL)} |
        ConvertTo-Json -Compress -Depth 4
} catch {
    @{error=($_.FullyQualifiedErrorId -split ',')[0]} | ConvertTo-Json -Compress
}
"""


def now():
    return datetime.now(timezone.utc).isoformat()


def public_ip(value):
    address = ipaddress.ip_address(value)
    return address.is_global and not address.is_multicast


def _is_address(value, family):
    try:
        return ipaddress.ip_address(value).version == (4 if family == "A" else 6)
    except ValueError:
        return False


def _windows(host, family):
    command = WINDOWS_QUERY % (host, family)
    process = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
        capture_output=True, timeout=9, check=True,
    )
    result = json.loads(process.stdout)
    if error := result.get("error"):
        return dict(rcode=WINDOWS_CODES.get(error, "RESOLVER_ERROR"), os_error=error, answers=[])
    rows = result["rows"]
    answers = [row["IPAddress"] for row in rows
               if row.get("IPAddress") and _is_address(row["IPAddress"], family)]
    aliases = [row["NameHost"] for row in rows if row.get("NameHost")]
    ttl = [min(row["TTL"], row["MinimumTTL"]) for row in rows
           if row.get("TTL") is not None and row.get("MinimumTTL") is not None]
    result = dict(rcode="NOERROR" if answers else "NODATA", answers=answers + aliases)
    if ttl:
        result["negative_ttl_seconds"] = min(ttl)
    return result


def _doh(host, family, client):
    response = client.get(
        "https://cloudflare-dns.com/dns-query",
        params={"name": host + ".", "type": family},
        headers={"Accept": "application/dns-json"},
    )
    response.raise_for_status()
    data = response.json()
    rcode = RCODES.get(data["Status"], str(data["Status"]))
    rows = data.get("Answer", [])
    addresses = [row["data"] for row in rows if _is_address(row["data"], family)]
    aliases = [row["data"] for row in rows if row["type"] == 5]
    result = dict(rcode="NODATA" if rcode == "NOERROR" and not addresses else rcode,
                  answers=addresses + aliases)
    ttl = [min(row["TTL"], int(row["data"].split()[-1]))
           for row in data.get("Authority", []) if row["type"] == 6]
    if ttl:
        result["negative_ttl_seconds"] = min(ttl)
    return result


class Resolver:
    """Кэш наблюдений в пределах одного прогона."""

    def __init__(self, client=None):
        self.client = client
        self.cache = {}

    def query(self, host, route="system"):
        if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,252}", host) or route not in {"system", "cloudflare"}:
            raise ValueError("Недействительное DNS-имя или маршрут")
        key = (host, route)
        if key not in self.cache:
            self.cache[key] = [self._observe(host, family, route) for family in TYPES]
        return self.cache[key]

    def _observe(self, host, family, route):
        started = monotonic()
        observed_at = now()
        try:
            result = _windows(host, family) if route == "system" else _doh(host, family, self.client)
        except (subprocess.TimeoutExpired, httpx.TimeoutException):
            result = dict(rcode="TIMEOUT", answers=[])
        except (OSError, ValueError, KeyError, subprocess.SubprocessError, httpx.HTTPError) as error:
            result = dict(rcode="RESOLVER_ERROR", os_error=type(error).__name__, answers=[])
        return dict(result, observed_at=observed_at, query_name=host, rrtype=family,
                    resolver=route, elapsed_ms=round((monotonic() - started) * 1000))


def addresses(observations):
    return list(dict.fromkeys(
        value for row in observations for value in row["answers"]
        if _is_address(value, row["rrtype"])
    ))


def classify(windows, *, controls_ok, historical):
    """Отдельно оценивает причину и длительность наблюдаемой ошибки."""
    current = windows[-1]
    if not controls_ok:
        return "undetermined", "undetermined", "Контрольные запросы не подтвердили условия измерения"
    if addresses(current):
        routes = {r["resolver"] for r in current if addresses([r])}
        if routes == {"cloudflare"} and any(r["resolver"] == "system" for r in current):
            return "network_or_resolver", "undetermined", "Ответ получен только по независимому маршруту"
        if len(windows) > 1 and not addresses(windows[-2]):
            return "undetermined", "temporary", "Разрешение того же имени восстановилось между окнами"
        return ("undetermined", "undetermined" if historical else "not_applicable",
                "Имя разрешается в текущем окне")
    if len(windows) > 1:
        previous = windows[-2]
        current_states = {row["rcode"] for row in current}
        previous_states = {row["rcode"] for row in previous}
        since = min(datetime.fromisoformat(row["observed_at"]) for row in current)
        age = [(since - datetime.fromisoformat(row["observed_at"])).total_seconds()
               - row["negative_ttl_seconds"] for row in previous if "negative_ttl_seconds" in row]
        if ({(row["resolver"], row["rrtype"]) for row in current} >= DUAL_QUERIES
                and {(row["resolver"], row["rrtype"]) for row in previous} >= DUAL_QUERIES
                and current_states == previous_states and len(current_states) == 1 and current_states <= NEGATIVE
                and (min(age) >= 0 if age else
                     (since - datetime.fromisoformat(previous[-1]["observed_at"])).total_seconds() >= 86400)):
            return "domain", "permanent", "Оба маршрута подтвердили отсутствие имени или A/AAAA после TTL"
    states = {r["rcode"] for r in current}
    if ({(r["resolver"], r["rrtype"]) for r in current} >= DUAL_QUERIES
            and len(states) == 1 and states <= NEGATIVE):
        return "domain", "undetermined", "Оба маршрута дали отрицательный ответ в текущем окне"
    return "undetermined", "undetermined", "Причина требует независимого или повторного измерения"
