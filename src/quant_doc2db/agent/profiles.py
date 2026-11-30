"""Explicit extraction scopes, distinct from the frozen financial reconciliation contract."""

from dataclasses import dataclass

from quant_doc2db.contracts.agent import RecordKind, TaskKind


@dataclass(frozen=True)
class Profile:
    task: TaskKind
    assertion: str
    required: tuple[str, ...]
    optional: tuple[str, ...] = ()


PROFILES: dict[RecordKind, Profile] = {
    "financial_metric": Profile(
        "financial",
        "reported_fact",
        ("subject", "metric", "period", "value", "unit"),
        ("currency", "scope"),
    ),
    "mda_driver": Profile(
        "financial", "explanation", ("subject", "metric", "direction", "driver"), ("period",)
    ),
    "policy_change": Profile(
        "financial", "explanation", ("subject", "policy", "change"), ("effective_date", "impact")
    ),
    "restatement": Profile(
        "financial",
        "explanation",
        ("subject", "period", "reason"),
        ("metric", "before", "after", "unit"),
    ),
    "pledge": Profile(
        "announcement",
        "reported_fact",
        ("subject", "pledgor", "event_status"),
        ("pledgee", "shares", "unit", "event_date", "proportion"),
    ),
    "material_contract": Profile(
        "announcement",
        "reported_fact",
        ("subject", "contract_subject", "event_status"),
        ("counterparty", "amount", "unit", "currency", "event_date"),
    ),
    "earnings_guidance": Profile(
        "announcement",
        "forecast",
        ("subject", "period", "metric", "event_status"),
        ("lower", "upper", "unit", "reason"),
    ),
    "control_change": Profile(
        "announcement",
        "reported_fact",
        ("subject", "previous_controller", "new_controller", "event_status"),
        ("event_date",),
    ),
    "target_price": Profile(
        "research", "forecast", ("subject", "institution", "price", "currency"), ("horizon",)
    ),
    "rating": Profile(
        "research", "opinion", ("subject", "institution", "rating"), ("previous_rating",)
    ),
    "earnings_forecast": Profile(
        "research",
        "forecast",
        ("subject", "institution", "metric", "period", "value", "unit"),
        ("currency",),
    ),
    "news_sentiment": Profile("news", "opinion", ("subject", "sentiment", "reason")),
    "concept": Profile("news", "opinion", ("subject", "concept", "relationship")),
}

NUMERIC_FIELDS = frozenset(
    {"value", "amount", "shares", "proportion", "price", "lower", "upper", "before", "after"}
)
INTERPRETED_FIELDS = frozenset(
    {
        "metric",
        "direction",
        "sentiment",
        "concept",
        "relationship",
        "reason",
        "driver",
        "change",
        "impact",
        "policy",
    }
)


def profile_catalog(kind: TaskKind) -> dict[str, object]:
    return {
        name: {
            "required": list(p.required),
            "optional": list(p.optional),
            "assertion_kind": p.assertion,
            "numeric_fields": sorted(set(p.required + p.optional) & NUMERIC_FIELDS),
            "numeric_contract": (
                "Numeric field.value contains ONLY a printed number, e.g. shares='100' "
                "with unit='万股', amount='20' with unit='万元'. Never put unit text in a "
                "numeric value. For a printed range '10至20万元', lower='10', upper='20', "
                "unit='万元'; each field can cite the same full sentence. No arithmetic."
            ),
            "optional_contract": "Omit undisclosed optional fields; never invent defaults.",
        }
        for name, p in PROFILES.items()
        if kind == "auto" or p.task == kind
    }
