"""Формирование проверяемых результатов по явной выборке."""

from collections import Counter
from urllib.parse import urlsplit

from .dns import addresses, classify, now
from .identity import blank_match, contact_link, evaluate, profile_for
from .inputs import group_rows, normalize, public_name, variant_urls


def _state(url, source, ident):
    return dict(id=ident, url=url, source=source, availability="not_checked", parking="unknown",
                final_url=None, ownership=blank_match(), decision="pending", evidence_ids=[])


def verify(rows, run_id, resolver, web, *, directory=(), decisions=(), observations=None, variants=False):
    groups = group_rows(rows)
    hosts = Counter(urlsplit(g["url"]).hostname for g in groups if g["url"])
    directories = {}
    for entry in directory:
        directories.setdefault(entry["organization_id"], []).append(entry)
    reviewed = {}
    for decision in decisions:
        reviewed.setdefault(decision["organization_id"], []).append(decision)
    unknown = (directories.keys() | reviewed.keys()) - {g["id"] for g in groups}
    if unknown:
        raise ValueError("Карточка каталога не относится к выбранной организации")
    for group in groups:
        observations_for_row = (observations or {}).get(group["id"])
        shared = group["url"] and hosts[urlsplit(group["url"]).hostname] > 1
        yield check(group, run_id, resolver, web, directories.get(group["id"], ()), reviewed.get(group["id"], ()),
                    observations_for_row, variants, shared)


def check(group, run_id, resolver, web, directory, decisions, prior, variants, shared):
    row = group["row"]
    url = group["url"]
    evidence, candidates, diagnostics, queue = [], [], [], []
    profile = profile_for(row)
    recommended = None

    def add(kind, summary, **fields):
        source_ref = fields.pop("source_ref", fields.get("url") or fields.get("query_name") or "local:input")
        observed_at = fields.pop("observed_at", now())
        ident = f"e{len(evidence)+1}"
        evidence.append(dict(id=ident, observed_at=observed_at, kind=kind, summary=summary,
                             source_ref=source_ref, **fields))
        return ident

    def review(reason, ident=None, refs=()):
        queue.append(dict(id=f"q{len(queue)+1}", reason=reason, priority="high" if ident is None else "normal",
                          status="open", candidate_id=ident, next_check_at=None, evidence_ids=list(refs), decision=None))

    choices = [(url, "input", {})] if url else []
    if url and variants:
        choices.extend((candidate, "variant", {}) for candidate in variant_urls(url))
    if len(directory) > 3:
        raise ValueError("На организацию допускаются до трёх карточек открытых источников")
    for entry in directory:
        if not entry.get("source_ref") or not entry.get("observed_at"):
            raise ValueError("Нужны ссылка на разрешённый источник и дата наблюдения")
        choices.append((normalize(entry["url"]), "directory", entry))

    if group["issue"]:
        review(group["issue"], refs=[add("input", group["issue"])])
    if shared:
        review("Общий хост у нескольких организаций. Сверить принадлежность и возможный дубль",
               refs=[add("input", "Один хост указан у нескольких организаций")])

    seen = {}
    for candidate_url, source, entry in choices:
        if candidate_url in seen:
            if source == "directory":
                candidate = seen[candidate_url]
                candidate["evidence_ids"].append(add(
                    "directory", "Адрес обнаружен в разрешённой карточке",
                    candidate_id=candidate["id"], source_ref=entry["source_ref"], observed_at=entry["observed_at"],
                ))
            continue
        ident = f"c{len(candidates)+1}"
        candidate = _state(candidate_url, source, ident)
        candidates.append(candidate)
        seen[candidate_url] = candidate

        def note(kind, summary, **fields):
            ref = add(kind, summary, candidate_id=ident, **fields)
            candidate["evidence_ids"].append(ref)
            return ref

        if entry:
            note("directory", "Адрес обнаружен в разрешённой карточке",
                 source_ref=entry["source_ref"], observed_at=entry["observed_at"])

        host = urlsplit(candidate_url).hostname
        has_history = source == "input" and "DNS" in row.get("evidence", "")
        historical_ref = None
        if has_history:
            historical_ref = note("input", "Историческое сообщение пилота об ошибке DNS",
                                  **({"observed_at": row["verified_at"]} if row.get("verified_at") else {}))
        dns_start = len(candidate["evidence_ids"])
        if not public_name(host):
            windows = []
            cause, duration, summary = "input", "permanent", "Зарезервированное непубличное имя"
            status, final, soup = "blocked_by_policy", None, None
        else:
            use_prior = source == "input" and prior and all(
                w and all(r["query_name"] == host for r in w) for w in prior["windows"]
            )
            windows = prior["windows"] if use_prior else [resolver.query(host)]
            for window in windows:
                for record in window:
                    note("dns", record["rcode"], **record)
            ips = addresses(windows[-1])
            cause, duration, summary = classify(windows, controls_ok=prior["controls_ok"] if use_prior else True,
                                               historical=has_history)
            status, final, soup = ("not_checked" if ips else
                                   "unreachable" if duration == "permanent" else "unknown"), None, None
            if host in web.allowed_hosts and ips:
                status, final, soup = web.examine(candidate_url, note)
        dns_refs = ([historical_ref] if historical_ref else []) + candidate["evidence_ids"][dns_start:]
        diagnostics.append(dict(candidate_id=ident, cause=cause, duration=duration,
                                historical_cause="undetermined" if has_history else "not_applicable",
                                summary=summary, evidence_ids=dns_refs))

        if final and urlsplit(final).hostname != host:
            candidate.update(availability=status, final_url=final)
            review("Междоменное перенаправление требует сверки", ident, candidate["evidence_ids"])
            if final not in seen and not any(final == choice[0] for choice in choices):
                choices.append((final, "redirect", {}))
            continue
        contact_url, contact_soup = None, None
        if contact := contact_link(final or candidate_url, soup):
            _, contact_url, contact_soup = web.examine(contact, note, max_redirects=0)
        parking, ownership, detected_profile = evaluate(
            row, final or candidate_url, soup, note, contact_url=contact_url, contact_soup=contact_soup,
        )
        candidate.update(availability=status, parking=parking, ownership=ownership, final_url=final)
        if source == "input":
            profile = detected_profile
        if parking in {"detected", "suspected"}:
            review("Признаки парковки домена", ident, candidate["evidence_ids"])
        elif ownership["status"] != "confirmed" or source != "input":
            review("Проверить принадлежность сайта" if source == "input" else "Решить, рекомендовать ли кандидат",
                   ident, candidate["evidence_ids"])
        if source == "input" and detected_profile["status"] == "review":
            profile_refs = detected_profile["office_city"]["evidence_ids"] + detected_profile["specialization"]["evidence_ids"]
            review("Сверить город офиса или специализацию", ident, profile_refs)

    for decision in decisions:
        candidate = seen.get(normalize(decision["url"]))
        if not candidate or candidate["source"] == "input" or candidate["decision"] != "pending":
            raise ValueError("Решение должно относиться к отдельному кандидату без предыдущего решения")
        outcome = decision["outcome"]
        if outcome == "recommended":
            if recommended or candidate["ownership"]["status"] != "confirmed":
                raise ValueError("Для рекомендации нужен один кандидат с подтверждённой принадлежностью")
            recommended = candidate["id"]
        elif outcome != "rejected":
            raise ValueError("Недействительный итог ручной сверки")
        ident = candidate["id"]
        ref = add("manual", "Решение по кандидату", candidate_id=ident, source_ref=decision["source_ref"],
                  observed_at=decision["decided_at"])
        candidate["evidence_ids"].append(ref)
        candidate["decision"] = outcome
        review("Решение по кандидату на официальный сайт", ident, [ref])
        queue[-1].update(status="resolved", decision=dict(
            author=decision["author"], decided_at=decision["decided_at"], outcome=outcome,
            rationale=decision["rationale"], evidence_ids=[ref],
        ))
        for task in queue[:-1]:
            if task["candidate_id"] == ident and task["reason"] == "Решить, рекомендовать ли кандидат":
                task.update(status="resolved", decision=queue[-1]["decision"])

    return dict(schema_version="0.1.0", run_id=run_id, organization_id=group["id"],
                organization_name=row["company"], checked_at=now(), source_rows=group["sources"],
                normalized_url=url, normalization_issues=[group["issue"]] if group["issue"] else [],
                initial_candidate_id=candidates[0]["id"] if url else None,
                recommended_candidate_id=recommended, profile=profile, candidates=candidates,
                evidence=evidence, dns_diagnostics=diagnostics, review_queue=queue)
