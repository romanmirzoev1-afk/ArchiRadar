"""Локальный CLI для запуска Bureau_Verifier на явной выборке."""

import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

from .core import verify
from .dns import Resolver, addresses
from .inputs import normalize
from .report import excel, validate
from .web import Web


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def policies(path):
    if not path:
        return {}
    result = {}
    for entry in read(path):
        url = normalize(entry["origin"])
        host = urlsplit(url).hostname
        delay = float(entry["min_interval_seconds"])
        if not (3 <= delay <= 3600) or not entry.get("access_ref") or not entry.get("checked_at"):
            raise ValueError("Нужны дата, основание допуска и минимальный интервал от 3 секунд")
        result[host] = max(delay, result.get(host, 0))
    return result


def import_observations(paths):
    if not paths:
        return None
    windows = {}
    control_ok = {}
    for batch in paths:
        present = read(batch)
        control_rows = [entry for entry in present if entry["control"]]
        for entry in present:
            key = entry["organization_id"]
            windows.setdefault(key, []).append(entry["observations"])
        for entry in control_rows:
            control_ok[entry["organization_id"]] = control_ok.get(entry["organization_id"], True) and bool(
                addresses(entry["observations"])
            )
    return {key: dict(windows=sorted(batches, key=lambda group: group[0]["observed_at"]),
                      controls_ok=bool(control_ok) and all(control_ok.values()))
            for key, batches in windows.items()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("selection", type=Path, help="Локальный JSON с выбранными строками")
    parser.add_argument("output", type=Path, help="Новый локальный каталог прогона")
    parser.add_argument("--http-policy", type=Path, help="Явный допуск HTTP для каждого хоста")
    parser.add_argument("--directory", type=Path, help="Карточки из разрешённых открытых источников")
    parser.add_argument("--decisions", type=Path, help="Локальные решения оператора по кандидатам")
    parser.add_argument("--dns-observations", type=Path, action="append", default=[], help="Локальные DNS-замеры пилота")
    parser.add_argument("--variants", action="store_true", help="Сохранить отдельные варианты адресов")
    parser.add_argument("--schema", type=Path, default=Path(__file__).with_name("verification.schema.json"))
    args = parser.parse_args()
    rows = read(args.selection)
    if not isinstance(rows, list) or not 1 <= len(rows) <= 32:
        parser.error("Нужна явная выборка от 1 до 32 строк")
    if args.output.exists():
        parser.error("Выходной каталог уже существует")
    allowed = policies(args.http_policy)
    schema = read(args.schema)
    directory = read(args.directory) if args.directory else []
    decisions = read(args.decisions) if args.decisions else []
    observations = import_observations(args.dns_observations)
    run_id = uuid4().hex
    with httpx.Client(timeout=5, trust_env=False) as client:
        resolver = Resolver(client)
        docs = list(verify(rows, run_id, resolver, Web(resolver, allowed), directory=directory, decisions=decisions,
                           observations=observations, variants=args.variants))
    for doc in docs:
        validate(doc, schema)
    controls = {(row["book"], row["sheet"], int(row["row"])) for row in rows if row.get("control")}
    control_ids = {doc["organization_id"] for doc in docs if any(
        (row["book"], row["sheet"], row["row"]) in controls for row in doc["source_rows"]
    )}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="bureau-", dir=args.output.parent) as temp:
        result = Path(temp) / "result"
        result.mkdir()
        (result / "verification.json").write_text(json.dumps(docs, ensure_ascii=False, indent=2), encoding="utf-8")
        excel(result / "verification.xlsx", docs, control_ids)
        result.rename(args.output.resolve())
    print(f"Организаций: {len(docs)}. Контрольных: {len(control_ids)}. Прогон: {run_id}")


if __name__ == "__main__":
    main()
