"""Email engine dry run (E1b): writes the fixture emails offline from saved pages,
with the live writer (hp-2), validator, one rewrite, the judge (email 1 only) and
the real cost of every call in rupees. No database, no sending, no web fetch:
only the model calls cost money, and the run stops at --max-rs.

    cd backend
    python -m app.modules.personalization.dry_run --out dry_run.json
    python -m app.modules.personalization.dry_run --writer-model gpt-4o \
        --out dry_run_4o.json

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
from app.modules.personalization.evidence import build_pack
from app.modules.personalization.judge import PASS_MARK, judge_email
from app.modules.personalization.ports import ModelError, PreviousEmail, ResearchOutcome
from app.modules.personalization.service import (
    AttemptOutcome,
    GenerationInputs,
    PersonalizationService,
)
from app.modules.personalization.text_utils import html_to_text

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


def summary(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    done = [r for r in rows if "cost_rs" in r]
    judged = [r["judge"] for r in rows if "judge" in r]
    total = sum(r["cost_rs"] for r in done)
    return {
        "emails": len(done),
        "total_rs": round(total, 6),
        "rs_per_email": round(total / len(done), 6) if done else 0,
        "judged": len(judged),
        "judge_passed": sum(1 for j in judged if j["passed"]),
        "avg_judge_score": round(sum(j["total"] for j in judged) / len(judged), 1)
        if judged
        else None,
    }


def _priced(model: str, prices: Mapping[str, Any]) -> bool:
    return any(model.startswith(key) for key in prices)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--fixtures", type=Path, default=FIXTURES)
    parser.add_argument("--writer-model", help="default: PERSONALIZATION_MODEL")
    parser.add_argument("--judge-model", default="gpt-4o-mini")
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
    writer_model = args.writer_model or settings.personalization_model or "gpt-4o-mini"
    prices = settings.personalization_prices_usd_per_mtok
    for name in (writer_model, args.judge_model):
        if not _priced(name, prices):
            print(f"No price for '{name}' in PERSONALIZATION_PRICES_USD_PER_MTOK.")
            return 2
    if not key:
        print("PERSONALIZATION_OPENAI_API_KEY is not set.")
        return 2

    def model(name: str) -> OpenAIModel:
        return OpenAIModel(
            api_key=key,
            model=name,
            base_url=settings.personalization_openai_base_url,
            timeout_seconds=settings.personalization_request_timeout_seconds,
            max_output_tokens=settings.personalization_max_output_tokens,
        )

    product, prospects = load(args.fixtures)
    writer, judge = model(writer_model), model(args.judge_model)
    try:
        rows = run(
            prospects,
            product,
            writer=writer,
            judge=judge,
            max_rs=args.max_rs,
            pass_mark=args.pass_mark,
        )
    finally:
        writer.close()
        judge.close()
    for r in rows:
        j = r.get("judge")
        verdict = f"judge {j['total']} {'PASS' if j['passed'] else 'FAIL'}" if j else ""
        print(
            f"{r['id']:<26} {r.get('evidence_level', ''):<5} "
            f"{r.get('path', r.get('skipped', r.get('error', ''))):<38} "
            f"{verdict:<15} Rs {r.get('cost_rs', 0):.4f}"
        )
    totals = summary(rows)
    print(json.dumps({"writer": writer_model, "judge": args.judge_model, **totals}))
    if args.out:
        args.out.write_text(
            json.dumps({"summary": totals, "rows": rows}, ensure_ascii=False, indent=1),
            encoding="utf-8",
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
