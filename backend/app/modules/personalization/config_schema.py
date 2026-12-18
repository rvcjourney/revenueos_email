"""The campaign objective a user defines once for a hyper-personalized campaign,
and the digest that binds a sample approval to it (ADR-0011)."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from app.modules.personalization.brand_kit import (
    MAX_URL_CHARS,
    BrandKit,
    clean_display_text,
    clean_url,
)
from app.modules.personalization.version import prompt_version_for

_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
# A sign-off is plain text: no markup, no link, no web or email address.
_NOT_PLAIN_RE = re.compile(
    r"[<>]|&[#\w]+;|https?://|www\.|@|\b[\w-]+\.(com|in|io|co|net|org|ai|app)\b",
    re.IGNORECASE,
)

Phrase = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)
]

Statement = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)
]
# A whole approved email (subject line and body), copied for its style only.
StyleExample = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1500)
]
LinkPolicy = Literal["all", "follow_ups", "none"]
# Who the email is for, as engine v2 reads the job title (playbook.persona_of).
Persona = Literal[
    "owner", "sales_head", "bd", "territory", "marketing", "country_head", "other"
]

EmailFormat = Literal["TEXT", "HTML"]
CompanySource = Literal["WEBSITE", "MANUAL"]

# The database CHECK is 32768 bytes of the jsonb text form (0053; 16384 before).
# Stay well under it so a valid-looking save is never rejected by the database
# with an opaque error.
MAX_CONFIG_BYTES = 30_000

# The fields the per-lead prompt has always received. The company profile, brand
# kit and email format must never reach that prompt, so its bytes (and
# PROMPT_VERSION, and every existing approval) stay unchanged (ADR-0016).
_OBJECTIVE_CORE_FIELDS = (
    "objective",
    "offer",
    "cta",
    "target",
    "problem_solved",
    "tone",
    "must_mention",
    "never_say",
)


def _clean(value: str) -> str:
    if _CONTROL_RE.search(value):
        raise ValueError("must not contain control characters")
    return value.strip()


class CompanyProfile(BaseModel):
    """What the company does, from its website or from text the user typed.

    Reviewed and editable by the user before it is saved; it grounds reference
    drafting (ADR-0016)."""

    model_config = ConfigDict(extra="forbid")

    source: CompanySource
    url: str | None = Field(default=None, max_length=MAX_URL_CHARS)
    company_name: str = Field(min_length=1, max_length=120)
    summary: str = Field(default="", max_length=1000)
    services: list[Annotated[str, Field(min_length=1, max_length=80)]] = Field(
        default_factory=list, max_length=8
    )
    industries: list[Annotated[str, Field(min_length=1, max_length=60)]] = Field(
        default_factory=list, max_length=6
    )
    audience: str = Field(default="", max_length=400)
    tone_of_voice: str = Field(default="", max_length=200)
    key_messages: list[Annotated[str, Field(min_length=1, max_length=150)]] = Field(
        default_factory=list, max_length=5
    )

    @field_validator("url")
    @classmethod
    def _url(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        return clean_url(value)

    @field_validator("company_name", "summary", "audience", "tone_of_voice")
    @classmethod
    def _text(cls, value: str) -> str:
        return clean_display_text(value)

    @field_validator("services", "industries", "key_messages")
    @classmethod
    def _lists(cls, value: list[str]) -> list[str]:
        return [clean_display_text(item) for item in value]


class ThinEmail(BaseModel):
    """An approved email sent as written when the website gives no fact (E2c):
    no AI writes for THIN evidence. Body paragraphs are separated by new lines."""

    model_config = ConfigDict(extra="forbid")

    personas: list[Persona] = Field(min_length=1, max_length=7)
    subject: Phrase
    body: StyleExample

    @field_validator("subject", "body")
    @classmethod
    def _text(cls, value: str) -> str:
        return _clean(value)


# The lead fact types of the evidence pack (evidence._TYPES).
FactType = Literal["GROWTH", "REACH", "CUSTOMERS", "SIZE", "OFFERING"]
# Blanks a first email template may need (engine_v2 first_email.NEEDS).
FirstEmailNeed = Literal[
    "customer_count", "new_site", "product", "covered_place", "place"
]


class FirstEmail(BaseModel):
    """An approved first email (E2-6): code fills its {blanks}, the AI writes only
    the blanks, never the email. Body paragraphs are separated by new lines."""

    model_config = ConfigDict(extra="forbid")

    key: str = Field(min_length=1, max_length=20)
    types: list[FactType] = Field(min_length=1, max_length=5)
    needs: list[FirstEmailNeed] = Field(default_factory=list, max_length=5)
    subject: Phrase
    search: Phrase
    body: StyleExample

    @field_validator("key", "subject", "search", "body")
    @classmethod
    def _text(cls, value: str) -> str:
        return _clean(value).strip()


ShortPhrase = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)
]


class ProductData(BaseModel):
    """What the sender's product is and may say (E2, engine v2 only): approved once
    per project on the platform and copied into each campaign's objective by the
    Brain. Never in code; never in the v1 prompt."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=80)
    facts: list[Statement] = Field(default_factory=list, max_length=12)
    approved_claims: list[Statement] = Field(default_factory=list, max_length=12)
    forbidden_claims: list[Statement] = Field(default_factory=list, max_length=12)
    offer: str = Field(default="", max_length=500)
    # What we can really send after a "yes"; the only offers an email may make.
    deliverables: list[Statement] = Field(default_factory=list, max_length=8)
    signup_url: str | None = Field(default=None, max_length=MAX_URL_CHARS)
    # Where the sign-up link may appear: every email, follow-ups only, or never.
    link_policy: LinkPolicy = "none"
    # A same-day sample list after a "yes" (spec 13.1); off until the owner says yes.
    sample_list_offer: bool = False
    tone: str = Field(default="", max_length=200)
    # Approved emails the writer copies the style of, never the content (E2b).
    style_examples: list[StyleExample] = Field(default_factory=list, max_length=5)
    # The words before the sign-up link on the line code adds (E2c), e.g.
    # "Try it free, no card needed:". The writer never writes the link.
    link_text: str = Field(default="", max_length=200)
    # THIN evidence: approved emails by persona (E2c), several per persona; the
    # least used recently in the workspace is sent (E2d).
    thin_emails: list[ThinEmail] = Field(default_factory=list, max_length=12)
    # Added by code after the link line of every v2 email (written, thin,
    # follow-up, fallback); empty = "Regards,\n<product name>". Line breaks
    # allowed; plain text only.
    sign_off: str = Field(default="", max_length=200)
    # E2-6: email 1 is one of these approved templates; the AI fills its blanks.
    # Without them email 1 is an approved thin_email.
    first_emails: list[FirstEmail] = Field(default_factory=list, max_length=16)
    # The roles a template's {role} may be, and buyer types that are no business.
    buyer_roles: list[ShortPhrase] = Field(default_factory=list, max_length=30)
    not_business_buyers: list[ShortPhrase] = Field(default_factory=list, max_length=40)
    # E2-7: the last words of a person or job title, never a buyer type
    # ("head", "manager"). Unset = first_email.DEFAULT_PERSON_WORDS; None keeps
    # it out of the stored config, so earlier approvals keep their digest.
    person_words: list[ShortPhrase] | None = Field(default=None, max_length=40)

    @field_validator("first_emails")
    @classmethod
    def _unique_keys(cls, value: list[FirstEmail]) -> list[FirstEmail]:
        if len({e.key for e in value}) != len(value):
            raise ValueError("first_emails keys must be unique")
        return value

    @field_validator("signup_url")
    @classmethod
    def _signup_url(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        return clean_url(value)

    @field_validator("name", "offer", "tone", "link_text")
    @classmethod
    def _text(cls, value: str) -> str:
        return _clean(value)

    @field_validator("sign_off")
    @classmethod
    def _sign_off(cls, value: str) -> str:
        value = "\n".join(line.strip() for line in _clean(value).splitlines())
        if _NOT_PLAIN_RE.search(value):
            raise ValueError("sign_off must be plain text: no HTML, links or addresses")
        return value.strip()

    @field_validator(
        "facts",
        "approved_claims",
        "forbidden_claims",
        "deliverables",
        "style_examples",
        "buyer_roles",
        "not_business_buyers",
        "person_words",
    )
    @classmethod
    def _statements(cls, value: list[str] | None) -> list[str] | None:
        return None if value is None else [_clean(item) for item in value]


class PersonalizationConfig(BaseModel):
    """What the user is trying to achieve (ADR-0011), plus the optional company
    profile, email format and brand kit that AI drafting uses (ADR-0016/0017)."""

    model_config = ConfigDict(extra="forbid")

    objective: str = Field(min_length=1, max_length=1000)
    offer: str = Field(min_length=1, max_length=1000)
    cta: str = Field(min_length=1, max_length=500)
    target: str = Field(default="", max_length=500)
    problem_solved: str = Field(default="", max_length=1000)
    tone: str = Field(default="", max_length=200)
    must_mention: list[Phrase] = Field(default_factory=list, max_length=10)
    never_say: list[Phrase] = Field(default_factory=list, max_length=10)
    email_format: EmailFormat | None = None
    company: CompanyProfile | None = None
    brand: BrandKit | None = None
    # A reviewer's notes on earlier samples (ADR-0025). Part of the stored
    # config, so the approval digest covers it and every lead's email uses it.
    feedback: str | None = Field(default=None, max_length=4000)
    # Engine v2 (E2). Both are omitted for a v1 campaign, so its stored form and
    # approval digest are byte-identical to before. `engine` is stamped by the
    # server from workspaces.defaults.email_engine.version (put_config), never
    # trusted from a client, and frozen with the campaign once it runs.
    product: ProductData | None = None
    engine: Literal["v2"] | None = None

    @field_validator("objective", "offer", "cta", "target", "problem_solved", "tone")
    @classmethod
    def _no_control_chars(cls, value: str) -> str:
        return _clean(value)

    @field_validator("feedback")
    @classmethod
    def _feedback(cls, value: str | None) -> str | None:
        return (_clean(value) or None) if value is not None else None

    @field_validator("must_mention", "never_say")
    @classmethod
    def _phrases(cls, value: list[str]) -> list[str]:
        cleaned = [_clean(item) for item in value]
        if len({item.lower() for item in cleaned}) != len(cleaned):
            raise ValueError("must not contain duplicates")
        return cleaned

    @model_validator(mode="after")
    def _within_size_budget(self) -> PersonalizationConfig:
        if config_size_bytes(self.canonical()) > MAX_CONFIG_BYTES:
            raise ValueError(
                "the objective, company details and brand settings are too large"
            )
        return self

    def canonical(self) -> dict[str, Any]:
        """The stored form. Unset optional keys are omitted, so a configuration
        saved before those keys existed, and one saved again unchanged, is
        byte-identical and therefore keeps its approval digest."""
        return self.model_dump(mode="json", exclude_none=True)

    def objective_core(self) -> dict[str, Any]:
        """Only the fields the per-lead prompt is built from."""
        full = self.canonical()
        return {name: full[name] for name in _OBJECTIVE_CORE_FIELDS}

    def generation_objective(self) -> dict[str, Any]:
        """The per-lead prompt's objective: the core, plus the reviewer's feedback
        only when there is some, so the prompt of every campaign without feedback
        is byte-identical to before (ADR-0025)."""
        core = self.objective_core()
        if self.feedback:
            core["feedback"] = self.feedback
        return core


def config_size_bytes(canonical: Mapping[str, Any]) -> int:
    """Size in the database's jsonb text form (", " and ": " separators, raw
    UTF-8), which is what the 32 KiB CHECK measures (0053)."""
    return len(
        json.dumps(canonical, ensure_ascii=False, separators=(", ", ": ")).encode(
            "utf-8"
        )
    )


def parse_config(raw: Mapping[str, Any] | None) -> PersonalizationConfig | None:
    """None when there is no objective yet; raises ValidationError when the
    stored value is not a valid objective."""
    if not raw:
        return None
    return PersonalizationConfig.model_validate(dict(raw))


def compute_approval_digest(
    *,
    config: Mapping[str, Any] | None,
    steps: Sequence[Mapping[Any, Any]],
    model: str,
) -> str:
    """Server-computed identity of everything a sample approval vouches for:
    the objective, every email step's reference content, the prompt version and
    the model. Any edit changes it, so an approval is stale without any write.
    A v2 objective carries "engine" and "product", and its own prompt version,
    so switching a campaign to v2 needs fresh sample approval."""
    email_steps = [
        {
            "position": step["position"],
            "subject": step.get("email_subject"),
            "body": step.get("email_body_html"),
            "preheader": step.get("email_preheader") or None,
            # Only when on (ADR-0021), so every existing approval stays valid.
            **({"same_thread": True} if step.get("email_same_thread") else {}),
        }
        for step in sorted(steps, key=lambda s: s["position"])
        if step["kind"] == "EMAIL"
    ]
    payload = json.dumps(
        {
            "config": dict(config) if config else None,
            "steps": email_steps,
            "prompt_version": prompt_version_for(dict(config) if config else None),
            "model": model,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
