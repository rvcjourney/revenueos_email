"""Email engine dry run (E1b, E2): writes the same fixture emails offline with
engine v1 (hp-2 writer, validator, one rewrite, then the judge on email 1 for
comparison) and engine v2 (E2-6: one code-picked fact, one AI call for the
blanks of an approved first email template, hard checks, one retry, then an
approved email), side by side, with the evidence used and the real cost of every
call in rupees. v2 prints every attempt in full (blanks, template, email,
problems) after each email, and at the end one fully filled example of every
first email template (from blanks already paid for: no extra call). No database, no
sending, no web fetch: only the model calls cost money, and each engine stops at
--max-rs.

    cd backend          # in the worker-personalization container: /app/backend
    python -m app.modules.personalization.dry_run --out /tmp/dry_run.json
    python -m app.modules.personalization.dry_run --engine v2 --limit 5
    python -m app.modules.personalization.dry_run --engine v2 --only live-
    python -m app.modules.personalization.dry_run --check-models \
        --writer-model gpt-5.4-mini

Needs PERSONALIZATION_OPENAI_API_KEY. A model without a price in
PERSONALIZATION_PRICES_USD_PER_MTOK is refused, so a cost is never shown wrong.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.modules.personalization.config_schema import PersonalizationConfig
from app.modules.personalization.context_builder import build_context
from app.modules.personalization.cost import MICROS_PER_RUPEE
from app.modules.personalization.engine_v2 import EngineV2, recent_from
from app.modules.personalization.evidence import build_pack, extract_blocks
from app.modules.personalization.first_email import fill, fillable, values_of
from app.modules.personalization.judge import PASS_MARK, judge_email
from app.modules.personalization.ports import (
    ModelError,
    PreviousEmail,
    RecentEmail,
    ResearchOutcome,
)
from app.modules.personalization.service import (
    AttemptOutcome,
    GenerationInputs,
    PersonalizationService,
)
from app.modules.personalization.text_utils import html_to_text
from app.modules.unsubscribe import compliance

# The dry run has no message, so no real unsubscribe token.
DRY_RUN_UNSUBSCRIBE = "https://api.example.com/u/<token>"

FIXTURES = Path(__file__).resolve().parents[3] / "tests" / "fixtures" / "email_engine"
WORKSPACE = uuid.UUID("00000000-0000-4000-8000-0000000000e1")


class _PackResearch:
    """Hands the writer the evidence pack's facts instead of a live fetch."""

    snippets: tuple[str, ...] = ()

    def research(self, *, workspace_id: Any, company_website: Any) -> ResearchOutcome:
        return ResearchOutcome(status="OK", snippets=self.snippets)


def load(fixtures: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    product = json.loads((fixtures / "product.json").read_text(encoding="utf-8"))
    prospects = json.loads((fixtures / "prospects.json").read_text(encoding="utf-8"))
    return product, prospects


def _rs(micros: int) -> float:
    return round(micros / MICROS_PER_RUPEE, 6)


def run(
    prospects: Sequence[Mapping[str, Any]],
    product: Mapping[str, Any],
    *,
    writer: Any,
    judge: Any,
    max_rs: float,
    pass_mark: int = PASS_MARK,
) -> list[dict[str, Any]]:
    research = _PackResearch()
    service = PersonalizationService(model=writer, research=research, min_facts=1)
    config = PersonalizationConfig.model_validate(product["objective"])
    fetched_at = datetime.now(UTC).date().isoformat()
    spent = 0
    rows: list[dict[str, Any]] = []
    for p in prospects:
        row: dict[str, Any] = {"id": p["id"], "step": p["step"]}
        rows.append(row)
        if spent >= max_rs * MICROS_PER_RUPEE:
            row["skipped"] = f"--max-rs {max_rs} reached"
            continue
        person = dict(p["person"])
        pack = build_pack(person["company"], [tuple(x) for x in p["pages"]], fetched_at)
        prev = p.get("previous")
        inputs = GenerationInputs(
            workspace_id=WORKSPACE,
            frozen_variables=person,
            objective=config,
            reference_subject=product["reference_subject"],
            reference_body_html=product["reference_body_html"],
            reference_preheader=None,
            step_position=int(p["step"]),
            previous=PreviousEmail(
                subject=prev["subject"],
                body_text=prev["body_text"],
                angle=prev.get("angle"),
                fact_ids_used=(),
                facts_used=(),
                days_since_sent=int(prev["days_since_sent"]),
            )
            if prev
            else None,
        )
        row.update(
            evidence_level=pack.level,
            site_match=pack.site_match,
            evidence=[asdict(f) for f in pack.facts],
            dropped=pack.dropped,
        )
        cost = 0
        try:
            if pack.level == "THIN":
                # Never fake personalisation: the approved segment email, no call.
                outcome: AttemptOutcome = service.reference_fallback(inputs)
                row["path"] = "segment email (THIN evidence)"
            else:
                research.snippets = tuple(f.text for f in pack.facts)
                outcome = service.attempt(inputs)
                cost += outcome.cost_micros
                row["path"] = "written"
                if outcome.kind == "REJECTED":
                    row["first_draft_rejected"] = list(outcome.failure_codes)
                    retry = replace(inputs, retry_codes=outcome.failure_codes)
                    outcome = service.attempt(retry)
                    cost += outcome.cost_micros
                    row["path"] = "written after 1 rewrite"
                    if outcome.kind == "REJECTED":
                        row["path"] = "segment email (both drafts rejected)"
                        row["failure_codes"] = list(outcome.failure_codes)
                        outcome = service.reference_fallback(retry, after=outcome)
        except ModelError as exc:
            row["error"] = f"writer: {exc.code or type(exc).__name__}"
            spent += cost
            row["cost_rs"] = _rs(cost)
            continue
        body_text = html_to_text(outcome.body_html)
        row.update(
            kind=outcome.kind,
            subject=outcome.subject,
            body_text=body_text,
            words=len(body_text.split()),
            facts_used=[f.text for f in outcome.facts_used],
            angle=outcome.angle,
        )
        if p["step"] == 1 and outcome.kind == "GENERATED":
            context = build_context(
                person, website_snippets=research.snippets, min_facts=1
            )
            try:
                verdict = judge_email(
                    judge,
                    subject=outcome.subject,
                    body_text=body_text,
                    recipient=context.recipient,
                    evidence=[
                        {"id": f.id, "source": f.source, "text": f.text}
                        for f in context.facts
                    ],
                    evidence_level=pack.level,
                    approved_claims=product["approved_claims"],
                    deliverables=product["deliverables"],
                    workspace_ref=str(WORKSPACE),
                    pass_mark=pass_mark,
                )
                cost += verdict.cost_micros
                row["judge"] = {
                    k: v for k, v in asdict(verdict).items() if k != "cost_micros"
                }
            except ModelError as exc:
                row["judge_error"] = exc.code or type(exc).__name__
        spent += cost
        row["cost_rs"] = _rs(cost)
    return rows


class _PageResearch:
    """v2 reads research like the live cache gives it: one text block per line."""

    outcome = ResearchOutcome(status="NONE")

    def research(self, *, workspace_id: Any, company_website: Any) -> ResearchOutcome:
        return self.outcome


def _research_of(pages: Sequence[Sequence[str]]) -> ResearchOutcome:
    if not pages:
        return ResearchOutcome(status="NONE")
    lines = [b for _, html in pages for b in extract_blocks(html)[0]]
    return ResearchOutcome(
        status="OK" if lines else "EMPTY",
        source_url=pages[0][0],
        text="\n".join(lines),
    )


def _previous(p: Mapping[str, Any]) -> PreviousEmail | None:
    prev = p.get("previous")
    if not prev:
        return None
    return PreviousEmail(
        subject=prev["subject"],
        body_text=prev["body_text"],
        angle=prev.get("angle"),
        fact_ids_used=(),
        facts_used=(),
        days_since_sent=int(prev["days_since_sent"]),
    )


def run_v2(
    prospects: Sequence[Mapping[str, Any]],
    product: Mapping[str, Any],
    *,
    model: Any,
    engine: EngineV2,
    max_rs: float,
    echo: Any = None,
) -> list[dict[str, Any]]:
    """Engine v2 over the fixtures, through the same service entry point as live
    sending (PersonalizationService.attempt). The batch's own emails feed the
    similarity check, as in a live chunk. Every draft (rejected ones too) is kept
    in the row and, with `echo` (print), shown in full after each email. Each
    run's accepted blanks are kept (row["_fills"]) for template_examples."""
    research = _PageResearch()
    service = PersonalizationService(
        model=model, research=research, min_facts=1, engine_v2=engine
    )
    config = PersonalizationConfig.model_validate(
        {**product["objective"], "engine": "v2"}
    )
    campaign = uuid.UUID("00000000-0000-4000-8000-0000000000e2")
    recent: list[RecentEmail] = []
    spent = 0
    rows: list[dict[str, Any]] = []
    for n, p in enumerate(prospects, 1):
        row: dict[str, Any] = {"id": p["id"], "step": p["step"]}
        rows.append(row)
        if spent >= max_rs * MICROS_PER_RUPEE:
            row["skipped"] = f"--max-rs {max_rs} reached"
            continue
        research.outcome = _research_of(p["pages"])
        inputs = GenerationInputs(
            workspace_id=WORKSPACE,
            frozen_variables=dict(p["person"]),
            objective=config,
            reference_subject=product["reference_subject"],
            reference_body_html=product["reference_body_html"],
            reference_preheader=None,
            step_position=int(p["step"]),
            previous=_previous(p),
            campaign_id=campaign,
            recent=tuple(recent),
        )
        engine.trace = []
        try:
            outcome = service.attempt(inputs)
        except ModelError as exc:
            row.update(
                error=f"v2: {exc.code or type(exc).__name__}",
                drafts=_clean(engine.trace),
            )
            if echo:
                echo(f"[{n}/{len(prospects)}] {p['id']}: ERROR {row['error']}")
            continue
        tags = dict(outcome.tags or {})
        body_text = html_to_text(outcome.body_html)
        if outcome.kind == "GENERATED":
            recent.insert(0, recent_from(outcome.subject, body_text, tags))
            why = tags.get("approved_why")
            row["path"] = (
                f"template {tags['template_key']}"
                + (" after 1 retry" if tags.get("rewrites") else "")
                if tags.get("template_key")
                else "approved thin email"
                if why == "thin"
                else "approved follow-up"
                if why == "follow_up"
                else f"approved email ({why}): "
                + ",".join(tags.get("rejected_codes") or [])
            )
        else:
            row["path"] = "segment email: " + ",".join(
                tags.get("fallback_reason") or []
            )
        spent += outcome.cost_micros
        row.update(
            evidence_level=tags.get("evidence_level"),
            site_match=tags.get("site_match"),
            evidence=outcome.research_excerpt,
            kind=outcome.kind,
            subject=outcome.subject,
            body_text=body_text,
            sent=as_sent(outcome.subject, outcome.body_html),
            words=len(body_text.split()),
            facts_used=[f"{f.id}: {f.text}" for f in outcome.facts_used],
            angle=outcome.angle,
            tags=tags,
            cost_rs=_rs(outcome.cost_micros),
            drafts=_clean(engine.trace),
            _fills=[d["ctx"] for d in engine.trace if d.get("ctx") is not None],
        )
        if echo:
            echo(show_row(n, len(prospects), row, spent))
    return rows


def _clean(trace: Sequence[Mapping[str, Any]] | None) -> list[dict[str, Any]]:
    """The trace without the FillContext objects (not JSON)."""
    return [{k: v for k, v in d.items() if k != "ctx"} for d in trace or ()]


def template_examples(
    rows: Sequence[Mapping[str, Any]], templates: Sequence[Any]
) -> list[str]:
    """One fully filled example per first email template: the first accepted
    blanks of this run that fit it, its own fact type first (no AI call). A
    template no run's blanks fit says so."""
    fills = [f for r in rows for f in r.get("_fills") or ()]
    out: list[str] = []
    for t in templates:
        example = None
        # Blanks of a fact of the template's own type first.
        for blanks, ctx in sorted(fills, key=lambda f: f[1].fact_type not in t.types):
            values = values_of(blanks, ctx)
            if fillable(t, values):
                example = (ctx.company, fill(t, values))
                break
        out.append("=" * 78)
        if example is None:
            out.append(f"template {t.key}: no blanks of this run fit it")
            continue
        company, (subject, paragraphs) = example
        out.append(f"template {t.key} ({', '.join(t.types)}) for {company}")
        out.append(f"Subject: {subject}")
        out += [f"  {p}" for p in paragraphs]
    return out


def as_sent(subject: str, body_html: str) -> str:
    """The email as the recipient gets it (plain-text part, built like
    sending.service._compose_outbound): subject, the body with greeting and link
    line, then the footer the send path adds, with the default footer text."""
    footer = compliance.build_footer_text(
        DRY_RUN_UNSUBSCRIBE, compliance.ComplianceInfo()
    )
    return f"Subject: {subject}\n\n{compliance.html_to_text(body_html)}\n\n{footer}"


def show_row(n: int, total: int, row: Mapping[str, Any], spent_micros: int) -> str:
    """One email in full: progress, every attempt (blanks, template, email,
    problems), result."""
    tags = row.get("tags") or {}
    lines = [
        "=" * 78,
        f"[{n}/{total}] {row['id']} step {row['step']} | {tags.get('persona')} | "
        f"{row.get('evidence_level')} | fact {tags.get('fact_type')} | "
        f"{row.get('path')} | Rs {row.get('cost_rs', 0):.4f} "
        f"(total Rs {_rs(spent_micros):.4f})",
    ]
    if row.get("evidence"):
        lines.append(f"evidence: {row['evidence']}")
    for d in row.get("drafts") or []:
        lines.append(f"--- {d['attempt']} | template {d.get('template') or '-'}")
        for name, value in (d.get("blanks") or {}).items():
            lines.append(f"  {name}: {value}")
        lines.append(f"  subject: {d.get('subject') or '-'}")
        lines += [f"  | {line}" for line in (d.get("body") or "").split("\n")]
        lines.append(f"  problems: {'; '.join(d['problems']) or 'none'}")
    lines.append(f">>> {row.get('kind')}: {row.get('subject')}")
    if row.get("sent"):
        lines.append(">>> as sent:")
        lines += [f"  > {line}" for line in row["sent"].split("\n")]
    if row.get("judge"):
        lines.append(f"judge (log only): {row['judge']['total']}")
    return "\n".join(lines)


def summary(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    done = [r for r in rows if "cost_rs" in r]
    written = sum(1 for r in done if r.get("kind") == "GENERATED")
    judged = [r["judge"] for r in rows if "judge" in r]
    total = sum(r["cost_rs"] for r in done)
    return {
        "emails": len(done),
        "written": written,  # approved thin emails included
        "approved_thin": sum(1 for r in done if r.get("path") == "approved thin email"),
        "approved_follow_up": sum(
            1 for r in done if r.get("path") == "approved follow-up"
        ),
        "template": sum(
            1 for r in done if str(r.get("path", "")).startswith("template")
        ),
        "approved_after_rejected_blanks": sum(
            1 for r in done if str(r.get("path", "")).startswith("approved email (")
        ),
        "fallback": len(done) - written,
        "total_rs": round(total, 6),
        "rs_per_email": round(total / len(done), 6) if done else 0,
        "judged": len(judged),
        "judge_passed": sum(1 for j in judged if j["passed"]),
        "avg_judge_score": round(sum(j["total"] for j in judged) / len(judged), 1)
        if judged
        else None,
    }


def select(
    prospects: Sequence[dict[str, Any]], only: str | None, limit: int | None
) -> list[dict[str, Any]]:
    """The fixtures to run: ids starting with `only`, then the first `limit`."""
    chosen = [p for p in prospects if not only or p["id"].startswith(only)]
    return chosen[:limit] if limit else chosen


def _priced(model: str, prices: Mapping[str, Any]) -> bool:
    return any(model.startswith(key) for key in prices)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--fixtures", type=Path, default=FIXTURES)
    parser.add_argument("--engine", choices=("v1", "v2", "both"), default="both")
    parser.add_argument(
        "--writer-model",
        help="both engines (default: PERSONALIZATION_MODEL / _V2_WRITER_MODEL)",
    )
    parser.add_argument("--judge-model", help="default: the v2 judge model setting")
    parser.add_argument("--limit", type=int, help="only the first N fixtures")
    parser.add_argument(
        "--only", help="only the fixtures whose id starts with this (e.g. live-)"
    )
    parser.add_argument(
        "--writer-max-tokens",
        type=int,
        help="v2 blanks call output cap (default: the setting)",
    )
    parser.add_argument(
        "--check-models",
        action="store_true",
        help="only ask the provider whether the key can use each model (no tokens)",
    )
    parser.add_argument("--max-rs", type=float, default=5.0)
    parser.add_argument("--pass-mark", type=int, default=PASS_MARK)
    parser.add_argument("--out", type=Path, help="write the full report (JSON) here")
    args = parser.parse_args(argv)

    # Settings need these to load; the dry run never uses any of them (no DB,
    # no Redis, no auth, no unsubscribe links). Real values, if set, are kept.
    for name, value in {
        "DATABASE_URL": "postgresql+psycopg://dry:run@127.0.0.1:9/none",
        "REDIS_URL": "redis://127.0.0.1:9/0",
        "SUPABASE_URL": "https://dry-run.invalid",
        "SUPABASE_JWT_SECRET": "dry-run-unused",
        "UNSUBSCRIBE_BASE_URL": "https://dry-run.invalid",
        "UNSUBSCRIBE_SIGNING_KEY": "dry-run-unused-signing-key",
    }.items():
        os.environ.setdefault(name, value)
    from app.core.config import get_settings
    from app.modules.personalization.openai_model import OpenAIModel

    settings = get_settings()
    key = settings.personalization_openai_api_key.get_secret_value()
    base = settings.personalization_model or "gpt-4o-mini"
    v2_writer, v2_judge = (m or base for m in settings.personalization_v2_models)
    writer_model = args.writer_model or base
    judge_model = args.judge_model or v2_judge
    v2_writer = args.writer_model or v2_writer
    prices = settings.personalization_prices_usd_per_mtok
    for name in {writer_model, judge_model, v2_writer}:
        if not _priced(name, prices):
            print(f"No price for '{name}' in PERSONALIZATION_PRICES_USD_PER_MTOK.")
            return 2
    if not key:
        print("PERSONALIZATION_OPENAI_API_KEY is not set.")
        return 2
    if args.check_models:
        return check_models(
            key,
            settings.personalization_openai_base_url,
            sorted({writer_model, judge_model, v2_writer}),
        )

    def model(name: str) -> OpenAIModel:
        return OpenAIModel(
            api_key=key,
            model=name,
            base_url=settings.personalization_openai_base_url,
            timeout_seconds=settings.personalization_request_timeout_seconds,
            max_output_tokens=settings.personalization_max_output_tokens,
        )

    product, prospects = load(args.fixtures)
    prospects = select(prospects, args.only, args.limit)
    if not prospects:
        print(f"No fixture id starts with '{args.only}'.")
        return 2
    report: dict[str, Any] = {}
    writer, judge = model(writer_model), model(judge_model)
    try:
        if args.engine in ("v1", "both"):
            rows = run(
                prospects,
                product,
                writer=writer,
                judge=judge,
                max_rs=args.max_rs,
                pass_mark=args.pass_mark,
            )
            report["v1"] = {
                "models": {"writer": writer_model, "judge": judge_model},
                "summary": summary(rows),
                "rows": rows,
            }
        if args.engine in ("v2", "both"):
            engine = EngineV2(
                writer_model=v2_writer,
                judge_model=judge_model,
                writer_max_tokens=args.writer_max_tokens
                or settings.personalization_v2_writer_max_output_tokens,
                body_words=(
                    settings.personalization_v2_body_min_words,
                    settings.personalization_v2_body_max_words,
                ),
                subject_words=(
                    settings.personalization_v2_subject_min_words,
                    settings.personalization_v2_subject_max_words,
                ),
            )
            rows = run_v2(
                prospects,
                product,
                model=writer,  # each v2 call names its own model
                engine=engine,
                max_rs=args.max_rs,
                echo=lambda line: print(line, flush=True),
            )
            config = PersonalizationConfig.model_validate(
                {**product["objective"], "engine": "v2"}
            )
            templates = config.product.first_emails if config.product else []
            print("\n".join(template_examples(rows, templates)))
            for r in rows:
                r.pop("_fills", None)
            report["v2"] = {
                "models": {
                    "writer": v2_writer,
                    "judge": judge_model,
                },
                "summary": summary(rows),
                "rows": rows,
            }
    finally:
        writer.close()
        judge.close()
    print(side_by_side(report))
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(
            json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8"
        )
    return 0


def check_models(key: str, base_url: str, names: Sequence[str]) -> int:
    """GET /models/<id> for each model: whether this key may use it (no tokens)."""
    import httpx

    ok = True
    with httpx.Client(
        base_url=base_url.rstrip("/"),
        headers={"Authorization": f"Bearer {key}"},
        timeout=15.0,
        trust_env=False,
    ) as client:
        for name in names:
            status: int | str
            try:
                status = client.get(f"/models/{name}").status_code
            except httpx.HTTPError as exc:
                status, ok = type(exc).__name__, False
            ok = ok and status == 200
            verdict = "available" if status == 200 else "NOT available"
            print(f"{name}: {verdict} ({status})")
    return 0 if ok else 1


def _cell(row: Mapping[str, Any] | None) -> str:
    if row is None:
        return ""
    j = row.get("judge")
    verdict = f" judge {j['total']} {'PASS' if j['passed'] else 'FAIL'}" if j else ""
    path = str(row.get("path", row.get("skipped", row.get("error", ""))))[:34]
    return f"{path}{verdict} Rs {row.get('cost_rs', 0):.4f}"


def side_by_side(report: Mapping[str, Any]) -> str:
    """One line per fixture: evidence level, then each engine's path, judge and
    cost; then each engine's totals."""
    engines = [e for e in ("v1", "v2") if e in report]
    by = {e: {r["id"]: r for r in report[e]["rows"]} for e in engines}
    ids = [r["id"] for r in report[engines[0]]["rows"]] if engines else []
    lines = [f"{'fixture':<24} {'lvl':<5} " + " | ".join(f"{e:<58}" for e in engines)]
    for i in ids:
        level = next(
            (
                by[e][i].get("evidence_level")
                for e in engines
                if by[e][i].get("evidence_level")
            ),
            "",
        )
        lines.append(
            f"{i:<24} {level or '':<5} "
            + " | ".join(f"{_cell(by[e].get(i)):<58}" for e in engines)
        )
    for e in engines:
        lines.append(
            json.dumps({"engine": e, **report[e]["models"], **report[e]["summary"]})
        )
    return "\n".join(lines)


if __name__ == "__main__":
    sys.exit(main())
