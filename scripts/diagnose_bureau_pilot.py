"""Воспроизводит DNS-диагностику 29 проблемных строк пилота ArchiRadar."""

import argparse
import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from openpyxl import load_workbook

from bureau_verifier.dns import Resolver, addresses
from bureau_verifier.inputs import normalize, public_name


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def write(path, data):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def prepare(root, output):
    if (output / "selection.json").exists():
        raise ValueError("Подготовленная выборка уже существует")
    old = root / "data/processed/expand_bureau_pilot"
    registry = read(old / "registry_verified.json")
    problem = [row for row in registry if "DNS" in row["evidence"]]
    registry_by_host = {row["host"]: row for row in registry}
    controls = [registry_by_host[row["host"]] for row in read(old / "pilot_checks.json")[:3]]
    if len(problem) != 29 or len(controls) != 3 or any(r["verification"] != "Подтверждён" for r in controls):
        raise ValueError("Нужен исходный набор пилота с 29 ошибками DNS и тремя подтверждёнными контролями")
    report = root / "outputs/expand_bureau_pilot/ArchiRadar_Bureau_Pilot_20.xlsx"
    book = load_workbook(report, read_only=True, data_only=True)
    try:
        index = {(r[1], r[4], r[5]) for r in list(book["Реестр 100"].values)[1:]}
    finally:
        book.close()
    if any((r["host"], r["verification"], r["evidence"]) not in index for r in problem):
        raise ValueError("Строки диагностики не совпали с Excel-отчётом")

    paths = {p.name: p for p in (root / "data/raw").glob("*.xlsx")}
    books = {name: load_workbook(path, read_only=True, data_only=True) for name, path in paths.items()}
    rows = []
    try:
        for i, record in enumerate(problem + controls, 1):
            column = 4 if "проектные" in record["book"].casefold() else 7
            number = int(record["row"])
            raw = books[record["book"]][record["sheet"]].cell(number, column).value
            rows.append(dict(record, row=number, organization_id=f"pilot-{i:02}", raw_url=raw,
                             old_host=urlsplit(record["url"]).hostname, source_normalized=normalize(raw),
                             control=i > 29))
    finally:
        for book in books.values():
            book.close()
    first = []
    checks = (
        lambda url: url.path not in ("", "/"),
        lambda url: url.hostname.startswith("www."),
        lambda url: url.scheme == "http",
    )
    for predicate in checks:
        first += [row for row in rows[:29] if row not in first and predicate(urlsplit(row["url"]))][:2]
    first += [row for row in rows[:29] if row not in first][:6-len(first)]
    output.mkdir(parents=True, exist_ok=True)
    write(output / "selection.json", first + rows[-3:] + [row for row in rows[:29] if row not in first])
    write(output / "source_hashes.json", {name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in paths.items()})
    policy = [dict(origin=row.get("checked_url") or row["url"],
                   min_interval_seconds=max(3, row.get("min_navigation_interval_seconds", 3)),
                   access_ref="local:pilot_checks.json", checked_at=row["verified_at"]) for row in rows[-3:]]
    write(output / "approved-controls.json", policy)
    return rows


def measure(rows, output, stage):
    tags = {"subset": "initial-mini", "rest": "initial-rest", "followup": "followup"}
    target = output / f"dns-{tags[stage]}.json"
    if target.exists():
        raise ValueError("Замер для этого этапа уже существует")
    if len(rows) != 32:
        raise ValueError("Выборка должна содержать 29 проблемных и три контрольных строки")
    if stage == "subset":
        selected = rows[:9]
    elif stage == "rest":
        previous = read(output / "dns-initial-mini.json")
        if len(previous) != 9 or sum(bool(addresses(r["observations"])) for r in previous if r["control"]) != 3:
            raise ValueError("Сначала нужен завершённый пробный DNS-замер с тремя успешными контролями")
        selected = rows[9:]
    else:
        previous = read(output / "dns-initial-mini.json") + read(output / "dns-initial-rest.json")
        if len(previous) != 32:
            raise ValueError("Сначала нужны полные результаты первого окна")
        deadlines = [
            datetime.fromisoformat(r["observed_at"]) + timedelta(seconds=r["negative_ttl_seconds"])
            for row in previous for r in row["observations"] if "negative_ttl_seconds" in r
        ]
        if deadlines and datetime.now(timezone.utc) < max(deadlines):
            raise ValueError(f"Отрицательный TTL последнего ответа истечёт в {max(deadlines).isoformat()}")
        selected = sorted(rows, key=lambda row: not row["control"])

    with httpx.Client(timeout=5, trust_env=False) as client:
        resolver = Resolver(client)
        measurements = []
        for row in selected:
            host = row["old_host"]
            if not public_name(host):
                raise ValueError("В выборке есть непубличное имя")
            system = resolver.query(host)
            observed = system if addresses(system) else system + resolver.query(host, "cloudflare")
            measurements.append(dict(organization_id=row["organization_id"], control=row["control"], observations=observed))
        write(target, measurements)
    return selected


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("prepare", "subset", "rest", "followup"))
    parser.add_argument("root", type=Path, help="Рабочее дерево с исходниками и локальными результатами пилота")
    args = parser.parse_args()
    output = args.root / "data/processed/bureau_verifier/pilot"
    rows = prepare(args.root, output) if args.stage == "prepare" else measure(
        read(output / "selection.json"), output, args.stage,
    )
    print(f"Этап {args.stage}. Записей: {len(rows)}")


if __name__ == "__main__":
    main()
