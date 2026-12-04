import argparse
import json
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile

from .inputs import InputError, local_path, site_indexes
from .profile import FIELD_LABELS, build_profile


def write_json(path, data):
    with NamedTemporaryFile(
        mode="w", encoding="utf-8", newline="\n", dir=path.parent, delete=False,
    ) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(data, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
        except BaseException:
            stream.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def run(source, output):
    source, output = local_path(source), local_path(output)
    indexes = site_indexes(source)
    if not indexes:
        raise InputError("Во входном каталоге нет сайтов")
    input_root = source if source.is_dir() else source.parent
    roots = {input_root, *(local_path(index.parent) for index in indexes)}
    if any(output.is_relative_to(root) or root.is_relative_to(output) for root in roots):
        raise InputError("Каталог результатов должен быть отделён от входных выгрузок")
    output.mkdir(parents=True, exist_ok=True)

    field_statuses = {
        field: dict.fromkeys(("observed", "estimate", "unknown", "needs_review"), 0)
        for field in FIELD_LABELS
    }
    results = []
    for index in indexes:
        site = index.parent.name
        try:
            profile = build_profile(index)
            filename = f"{site}.profile.json"
            write_json(output / filename, profile)
        except (InputError, OSError) as error:
            reason = str(error) if isinstance(error, InputError) else "Не удалось записать профиль"
            results.append({"site": site, "status": "error", "reason": reason})
            continue
        for field, data in profile["fields"].items():
            field_statuses[field][data["status"]] += 1
        results.append({
            "site": site, "status": "success", "profile": filename,
            "issues": profile["issues"],
            "unknown_fields": [field for field, data in profile["fields"].items() if data["status"] == "unknown"],
        })
    successful = sum(result["status"] == "success" for result in results)
    summary = {
        "site_count": len(results), "profile_count": successful,
        "error_count": len(results) - successful, "field_statuses": field_statuses, "sites": results,
    }
    write_json(output / "summary.json", summary)
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description="Собрать профили бюро из локальной выгрузки AI_Web_Parser 0.2.0.")
    parser.add_argument("source", type=Path, help="result.json, каталог сайта или каталог сайтов")
    parser.add_argument("--output", type=Path, required=True, help="отдельный каталог для результатов")
    args = parser.parse_args(argv)
    try:
        summary = run(args.source, args.output)
    except (InputError, OSError, RuntimeError) as error:
        print(f"Ошибка обработки: {error}", file=sys.stderr)
        return 2
    print(f"Профилей: {summary['profile_count']} из {summary['site_count']}. Сводка: summary.json.")
    return int(summary["error_count"] != 0)


if __name__ == "__main__":
    raise SystemExit(main())
