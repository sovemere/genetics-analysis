"""Card schema primitives: evidence vocabulary, templates, outcomes, and validation helpers.

Shared by :mod:`genetics.engine.card_declarations` and :mod:`genetics.engine.cards` so
the declarative card format validates every field with located :class:`CardError` messages.
"""

from __future__ import annotations

import math
import re
import string
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final

_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9][a-z0-9_]*$")
"""Card ids appear in CLI arguments (``genetics card <run> <card-id>``), URLs and run
bundles. Restricting them to lowercase-and-underscore keeps all three trivially safe."""


class CardError(ValueError):
    """Raised for any structural or semantic problem in a card file."""


# ---------------------------------------------------------------------------
# Evidence vocabulary
# ---------------------------------------------------------------------------


class EvidenceTier(StrEnum):
    """Strength of the *source*, authored.

    Deliberately not called "confidence" and deliberately not sharing its vocabulary. The
    computed output of M3.3 runs ``well-established`` to ``likely-artifact``; this runs
    over study designs. Two ladders with one name would be conflated within a week, and the
    conflation would read as though a card could set its own confidence -- which is the one
    thing this schema exists to prevent.

    Ordered strongest to weakest; :attr:`rank` is what M3.3 consumes.
    """

    CLINICAL_GUIDELINE = "clinical_guideline"
    """CPIC, ACMG. A body has reviewed the evidence and issued a recommendation."""

    EXPERT_CURATED = "expert_curated"
    """ClinVar expert-panel review, PharmGKB level 1A. Curated, not merely deposited."""

    FUNCTIONAL = "functional"
    """The mechanism is established experimentally, not only statistically."""

    COHORT = "cohort"
    """A population cohort with prospectively ascertained clinical outcomes."""

    GWAS = "gwas"
    """Genome-wide significant in a properly powered association study."""

    CANDIDATE_GENE = "candidate_gene"
    """Pre-GWAS candidate-gene literature. Its own tier because it is largely
    non-replicable, and a card resting on it should be visibly weak rather than merely
    old. Not banned -- AGENTS.md 0.1A labels rather than filters -- but it must show."""

    ANECDOTAL = "anecdotal"
    """Case reports, small series, consumer-genomics folklore with a traceable source."""

    @property
    def rank(self) -> int:
        """0 is strongest. An ordinal, not a score -- M3.3 owns the weighting."""
        return _TIER_ORDER.index(self)


_TIER_ORDER: Final[tuple[EvidenceTier, ...]] = (
    EvidenceTier.CLINICAL_GUIDELINE,
    EvidenceTier.EXPERT_CURATED,
    EvidenceTier.FUNCTIONAL,
    EvidenceTier.COHORT,
    EvidenceTier.GWAS,
    EvidenceTier.CANDIDATE_GENE,
    EvidenceTier.ANECDOTAL,
)


class Replication(StrEnum):
    """Whether anyone else has seen it. Orthogonal to :class:`EvidenceTier` on purpose.

    A well-powered GWAS finding that nobody has replicated and a candidate-gene claim
    replicated across four cohorts are different animals, and one field cannot say both.
    """

    META_ANALYSIS = "meta_analysis"
    INDEPENDENT = "independent"
    """Replicated in a cohort independent of the discovery sample."""

    SAME_COHORT = "same_cohort"
    """Re-analysed in the same data. Not replication, and named so it cannot be mistaken
    for it."""

    NONE = "none"
    CONFLICTING = "conflicting"
    """Replication attempted and disagreed. Distinct from NONE, and worse."""


class EffectMeasure(StrEnum):
    """What the effect number *is*. AGENTS.md requires effect size with units."""

    ODDS_RATIO = "odds_ratio"
    HAZARD_RATIO = "hazard_ratio"
    RISK_RATIO = "risk_ratio"
    BETA = "beta"
    MEAN_DIFFERENCE = "mean_difference"
    PERCENT_VARIANCE_EXPLAINED = "percent_variance_explained"
    PENETRANCE = "penetrance"
    PROPORTION = "proportion"

    @property
    def requires_units(self) -> bool:
        """True where the number is meaningless without them.

        A beta of 0.3 is 0.3 *of something*. A ratio is dimensionless, and inventing units
        for it would be noise -- so units are not merely optional for those, they are
        refused, which keeps ``units: ""`` and ``units: "OR"`` out of the corpus.
        """
        return self in {EffectMeasure.BETA, EffectMeasure.MEAN_DIFFERENCE}

    @property
    def is_proportion(self) -> bool:
        return self in {EffectMeasure.PENETRANCE, EffectMeasure.PROPORTION}

    @property
    def is_ratio(self) -> bool:
        return self in {
            EffectMeasure.ODDS_RATIO,
            EffectMeasure.HAZARD_RATIO,
            EffectMeasure.RISK_RATIO,
        }


class Ancestry(StrEnum):
    """Study population, in the 1000 Genomes super-population vocabulary.

    M9.13 compares selected outcome evidence to the run's additional 1000 Genomes
    placement, whose region comes directly from the panel's labels. AADR regions are
    sampling countries and are never converted into these codes; an AADR decline is
    a separate gate. UNKNOWN and unspecified MULTI cannot establish agreement.

    PRS portability (M9.5) uses a finer, cited Morales/PGS Catalog mapping instead:
    EAS includes KHV, which Morales describes as South East Asian. Both evaluation
    paths share the placement, but neither borrows the other's study vocabulary or
    confidence policy. See genetics.ancestry.card_match and genetics.pgs.portability.
    """

    AFR = "AFR"
    AMR = "AMR"
    EAS = "EAS"
    EUR = "EUR"
    SAS = "SAS"
    MULTI = "MULTI"
    """Explicitly multi-ancestry, e.g. a trans-ethnic meta-analysis."""

    UNKNOWN = "UNKNOWN"
    """The source does not say. Recorded rather than guessed -- an unstated population is
    a real and common property of the literature, and M9.5 must be able to see it."""


class CardKind(StrEnum):
    GUIDELINE = "guideline"
    HLA = "hla"
    """A claim about imputed HLA alleles, read from the frozen M11.3 classifier calls (M11.4).
    Authored evidence and outcomes, like an interpretation; the call, the matched
    alternative, the reliability and any CPIC rows are written by :mod:`genetics.hla.cards`,
    never a template."""
    INTERPRETATION = "interpretation"
    COMPUTED = "computed"
    POLYGENIC = "polygenic"
    """A PGS Catalog score evaluated by the M9 engine and placed in a reference distribution.
    Authored evidence and citations, like an interpretation; a computed measurement, like a
    computed card. Its face is built by :mod:`genetics.pgs.cards`, never a template, so the
    statements AGENTS.md 4.5 requires there cannot be authored away (M9.6)."""
    IMPOSSIBILITY = "impossibility"
    """AGENTS.md 3.2: rendered as an explicit "not determinable" card rather than silently
    omitted, so a reader who has heard of a test elsewhere learns why this tool does not
    do it."""


# ---------------------------------------------------------------------------
# Templates
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TemplateVar:
    """A placeholder a card template may use, and where its value comes from."""

    name: str
    description: str
    milestone: str | None = None
    """Set when the value is not available yet. A template naming it is refused rather
    than rendered blank -- the same rule M2.1 applies to post-processing steps, where a
    declared-but-unimplemented step reports as outstanding instead of as done."""

    @property
    def available(self) -> bool:
        return self.milestone is None


_TEMPLATE_VARS: Final[tuple[TemplateVar, ...]] = (
    TemplateVar("genotype", "The sorted allele pair from the normalized table, e.g. 'AG'."),
    TemplateVar("rsid", "The rsID the card matched, as the export wrote it."),
    TemplateVar("rsid_current", "The rsID after dbSNP merge resolution (M1.7)."),
    TemplateVar("gene", "The card's gene symbol."),
    TemplateVar("chrom", "Chromosome."),
    TemplateVar("pos", "GRCh37 position."),
    TemplateVar("effect_value", "The authored effect size."),
    TemplateVar("effect_units", "Its units, empty for dimensionless measures."),
    TemplateVar("sample_size", "Sample size of the source study."),
    # M3.3 supplies this through ConfidenceResult. The remaining entries are declared but
    # not yet suppliable, so authors see the responsible milestone instead of a bare
    # "unknown placeholder".
    TemplateVar("confidence", "The computed confidence tier."),
    TemplateVar("frequency", "Selected allele frequency and population, or explicit unknown."),
    TemplateVar("ppv", "Scoped empirical confirmation benchmark, or explicit unavailable."),
    # M9.5 settled the mapping and what *declined* means, for PGS results. Single-marker
    # cards still need the run's own 1000 Genomes placement and a decision on whether the
    # M9.13 supplies a selected-study comparison, including explicit unknown states.
    TemplateVar("ancestry", "Selected-study comparison with the run's 1000 Genomes placement."),
    TemplateVar("imputation_quality", "Per-variant r2/DR2.", milestone="M8.5"),
    TemplateVar("percentile", "Placement in the reference distribution.", milestone="M9.4"),
)

TEMPLATE_VARS: Final[dict[str, TemplateVar]] = {v.name: v for v in _TEMPLATE_VARS}


_MATCH_VARS: Final[frozenset[str]] = frozenset(
    {
        "genotype",
        "rsid",
        "rsid_current",
        "chrom",
        "pos",
        "effect_value",
        "effect_units",
        "sample_size",
        "confidence",
        "frequency",
        "ppv",
    }
)
"""Placeholders that need a matched variant and an evidence block behind them. An
impossibility card has neither by construction, so naming one there renders blank."""


def _available_vars(kind: CardKind, *, has_gene: bool) -> frozenset[str]:
    """What *this* card can actually fill in.

    The global registry answers "does this placeholder exist and is the milestone built".
    It cannot answer "can this card supply it", and review found the gap open in both
    directions: an impossibility card accepted ``{genotype}``, which it can never have, and
    any card could name ``{gene}`` without declaring one. Both render blank, which is
    exactly what the milestone gate above exists to prevent -- the same rule, left
    unapplied to the per-card case.
    """
    usable = {name for name, var in TEMPLATE_VARS.items() if var.available}
    if kind is not CardKind.INTERPRETATION:
        usable -= _MATCH_VARS
    if not has_gene:
        usable.discard("gene")
    return frozenset(usable)


def _check_template(text: str, where: str, available: frozenset[str] | None = None) -> None:
    """Validate placeholder names, and refuse format specs.

    ``str.format`` syntax rather than Jinja deliberately: knowledge files are data, and a
    template language that can call methods and index attributes is more power than a card
    needs. Restricting to bare ``{name}`` also means the whole check is a parse, with no
    evaluation of anything.
    """
    if not text.strip():
        raise CardError(f"{where}: template is empty")

    try:
        parsed = list(string.Formatter().parse(text))
    except ValueError as exc:
        raise CardError(
            f"{where}: malformed template -- {exc}. A literal brace is written doubled."
        ) from None

    for _literal, name, spec, conversion in parsed:
        if name is None:
            continue
        if name == "":
            raise CardError(f"{where}: positional placeholder {{}} is not allowed; name it")
        if spec or conversion:
            raise CardError(
                f"{where}: placeholder {{{name}}} carries a format spec or conversion. "
                "Card templates are plain named substitutions; format the value in code "
                "where the formatting can be tested."
            )
        var = TEMPLATE_VARS.get(name)
        if var is None:
            usable = ", ".join(sorted(v.name for v in _TEMPLATE_VARS if v.available))
            raise CardError(f"{where}: unknown placeholder {{{name}}}. Available now: {usable}.")
        if not var.available:
            raise CardError(
                f"{where}: placeholder {{{name}}} is supplied by {var.milestone}, which has "
                "not been built. A card that names it would render blank."
            )
        if available is not None and name not in available:
            why = (
                "an impossibility card matches no variant and carries no evidence"
                if name in _MATCH_VARS
                else f"this card declares no {name!r}"
            )
            raise CardError(
                f"{where}: placeholder {{{name}}} cannot be filled by this card -- {why}, "
                "so it would render blank. Available here: "
                f"{', '.join(sorted(available)) or 'none'}."
            )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _require(mapping: Mapping[str, Any], key: str, where: str) -> Any:
    if key not in mapping:
        raise CardError(f"{where}: missing required key {key!r}")
    return mapping[key]


def _reject_unknown(raw: Mapping[str, Any], allowed: Iterable[str], where: str) -> None:
    unexpected = sorted(set(raw) - set(allowed))
    if unexpected:
        raise CardError(
            f"{where}: unexpected key(s) {', '.join(unexpected)}. "
            f"Accepted: {', '.join(sorted(allowed))}."
        )


def _mapping(raw: Any, where: str) -> Mapping[str, Any]:
    if not isinstance(raw, Mapping):
        raise CardError(f"{where}: expected a mapping, got {type(raw).__name__}")
    return raw


def _outcome_name(raw: Any, where: str) -> str:
    """An outcome name, refusing anything YAML did not hand back as a string.

    ``yes`` and ``no`` are the most natural names in the world for a binary trait, and
    unquoted they are **booleans** under YAML 1.1 -- as are ``on``, ``off``, ``true`` and
    ``false``; ``null`` and ``~`` become None, and a bare number becomes an int. Coercing
    with ``str()`` would "work": ``genotypes: {GG: no}`` and ``outcomes: {no: ...}`` both
    become ``"False"`` and match each other, so the card renders with an outcome named
    ``False`` and nobody finds out. Quote one side and not the other and they stop
    matching, with an error blaming an outcome the author can see is right there.

    So the coercion is refused rather than performed, and the message says what to type.
    """
    if isinstance(raw, str):
        name = raw.strip()
        if not name:
            raise CardError(f"{where}: outcome name is empty")
        return name

    if raw is True:
        literal = " -- yes/true/on are YAML 1.1 booleans"
    elif raw is False:
        literal = " -- no/false/off are YAML 1.1 booleans"
    elif raw is None:
        literal = " -- null and ~ are YAML nulls"
    else:
        literal = ""

    raise CardError(
        f"{where}: outcome names must be quoted strings; YAML read this one as "
        f"{type(raw).__name__} {raw!r}{literal}. Put it in quotes."
    )


def _number(raw: Any, where: str, field_name: str) -> float:
    """A YAML scalar that is genuinely a number.

    ``float(raw)`` alone was used for the confidence interval while every other numeric
    field carried an ``isinstance`` guard, and the two failure modes it let through both
    escaped the loader's contract: ``"1.2 (approx)"`` raised an unlocated ``ValueError``
    naming neither the file nor the key, and a list raised ``TypeError`` -- which is not a
    ``ValueError`` at all, so it slipped past every ``except CardError`` in the call chain.
    A malformed card must produce a located :class:`CardError`.
    """
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        raise CardError(f"{where}: {field_name} must be a number, got {type(raw).__name__}")
    value = float(raw)
    if not math.isfinite(value):
        raise CardError(f"{where}: {field_name} must be finite, got {raw!r}")
    return value


def parse_method_evidence(raw: Any, where: str) -> dict[str, Any]:
    """Validate authored and saved computed-method metadata with the same contract."""
    method = _mapping(raw, where)
    fields = {
        "tier",
        "replication",
        "populations",
        "sample_sizes",
        "measure",
        "units",
        "effect_size",
    }
    _reject_unknown(method, frozenset(fields), where)
    for name in fields - {"populations", "sample_sizes"}:
        value = _require(method, name, where)
        if not isinstance(value, str) or not value.strip():
            raise CardError(f"{where}: method_evidence.{name} must be nonempty text")
    populations = _require(method, "populations", where)
    if (
        not isinstance(populations, list)
        or not populations
        or any(not isinstance(p, str) or not p.strip() for p in populations)
    ):
        raise CardError(f"{where}: method_evidence.populations needs nonempty text")
    sizes = _require(method, "sample_sizes", where)
    if not isinstance(sizes, list) or not sizes or any(type(n) is not int or n < 1 for n in sizes):
        raise CardError(f"{where}: method_evidence.sample_sizes needs positive integers")
    if len(sizes) != len(populations):
        raise CardError(f"{where}: each study population needs its own sample size")
    return dict(method)


def _string_list(raw: Any, where: str) -> tuple[str, ...]:
    if not isinstance(raw, Sequence) or isinstance(raw, str):
        raise CardError(f"{where}: expected a list of strings")
    out: list[str] = []
    for i, item in enumerate(raw):
        text = str(item).strip()
        if not text:
            raise CardError(f"{where}[{i}]: empty string")
        out.append(text)
    return tuple(out)


# ---------------------------------------------------------------------------
# Effect, evidence, and outcomes
# ---------------------------------------------------------------------------

_EFFECT_KEYS: Final[frozenset[str]] = frozenset(
    {"measure", "value", "units", "ci_low", "ci_high", "context"}
)


@dataclass(frozen=True)
class Effect:
    """An effect size with its units and, where published, its interval."""

    measure: EffectMeasure
    value: float
    units: str | None = None
    ci_low: float | None = None
    ci_high: float | None = None
    context: str | None = None

    @classmethod
    def parse(cls, raw: Any, where: str) -> Effect:
        data = _mapping(raw, where)
        _reject_unknown(data, _EFFECT_KEYS, where)

        measure_text = str(_require(data, "measure", where)).strip().lower()
        try:
            measure = EffectMeasure(measure_text)
        except ValueError:
            known = ", ".join(m.value for m in EffectMeasure)
            raise CardError(f"{where}: unknown measure {measure_text!r}. Known: {known}.") from None

        # Through `_number` rather than hand-rolled, so the point estimate and the interval
        # bounds six lines below cannot drift apart. They already had: the finite check was
        # written twice with two different messages, and the next numeric rule would have
        # been applied to one and not the other.
        value = _number(_require(data, "value", where), where, "value")

        units = str(data["units"]).strip() if data.get("units") else None
        if measure.requires_units and not units:
            raise CardError(
                f"{where}: {measure.value} needs 'units' -- a bare {value} is not an effect "
                "size, and AGENTS.md requires effect size *with units*."
            )
        if units and not measure.requires_units:
            raise CardError(
                f"{where}: {measure.value} is dimensionless; drop 'units'. Allowing it here "
                "is how 'units: OR' and 'units: \"\"' get into the corpus."
            )

        context = str(data["context"]).strip() if data.get("context") else None
        if measure is EffectMeasure.PROPORTION and not context:
            raise CardError(
                f"{where}: proportion needs 'context' naming its numerator and denominator; "
                "a bare fraction can be mistaken for penetrance"
            )

        if measure.is_proportion and not 0.0 <= value <= 1.0:
            raise CardError(
                f"{where}: {measure.value} must be between 0 and 1, got {value}. "
                "A percentage typed as a proportion is the usual cause."
            )
        if measure.is_ratio and value <= 0:
            raise CardError(f"{where}: {measure.value} must be positive, got {value}")
        if measure is EffectMeasure.PERCENT_VARIANCE_EXPLAINED and not 0.0 <= value <= 100.0:
            raise CardError(
                f"{where}: percent_variance_explained must be between 0 and 100, got {value}"
            )

        low, high = data.get("ci_low"), data.get("ci_high")
        if (low is None) != (high is None):
            raise CardError(f"{where}: give both ci_low and ci_high, or neither")
        if low is not None and high is not None:
            ci_low = _number(low, where, "ci_low")
            ci_high = _number(high, where, "ci_high")
            if ci_low > ci_high:
                raise CardError(f"{where}: ci_low {ci_low} exceeds ci_high {ci_high}")
            if measure.is_ratio and ci_low <= 0:
                raise CardError(f"{where}: {measure.value} interval bounds must be positive")
            if measure.is_proportion and not 0.0 <= ci_low <= ci_high <= 1.0:
                raise CardError(f"{where}: {measure.value} interval must stay between 0 and 1")
            if (
                measure is EffectMeasure.PERCENT_VARIANCE_EXPLAINED
                and not 0.0 <= ci_low <= ci_high <= 100.0
            ):
                raise CardError(
                    f"{where}: percent_variance_explained interval must stay between 0 and 100"
                )
            if not ci_low <= value <= ci_high:
                raise CardError(
                    f"{where}: value {value} lies outside its own interval "
                    f"[{ci_low}, {ci_high}] -- one of the three is transcribed wrong."
                )
            return cls(measure, value, units, ci_low, ci_high, context)

        return cls(measure, value, units, context=context)


_EVIDENCE_KEYS: Final[frozenset[str]] = frozenset(
    {"tier", "effect", "sample_size", "ancestry", "replication", "within_family_attenuation"}
)


@dataclass(frozen=True)
class Evidence:
    """What is known, and how well. All inputs to M3.3; none of them is a confidence."""

    tier: EvidenceTier
    effect: Effect
    sample_size: int
    ancestry: tuple[Ancestry, ...]
    replication: Replication
    within_family_attenuation: float | None = None
    """Fraction of the population effect that survives a within-sibship design, where
    anyone has run one. Population GWAS estimates absorb assortative mating, population
    stratification and indirect parental effects; for education and height the within-family
    estimate is roughly half. M9.6 puts this on the card face when it is known."""

    @classmethod
    def parse(cls, raw: Any, where: str) -> Evidence:
        data = _mapping(raw, where)
        _reject_unknown(data, _EVIDENCE_KEYS, where)

        tier_text = str(_require(data, "tier", where)).strip().lower()
        try:
            tier = EvidenceTier(tier_text)
        except ValueError:
            known = ", ".join(t.value for t in _TIER_ORDER)
            raise CardError(
                f"{where}: unknown evidence tier {tier_text!r}. Known: {known}. "
                "Note this is the strength of the source, not the card's confidence, "
                "which is computed (M3.3)."
            ) from None

        replication_text = str(_require(data, "replication", where)).strip().lower()
        try:
            replication = Replication(replication_text)
        except ValueError:
            known = ", ".join(r.value for r in Replication)
            raise CardError(
                f"{where}: unknown replication status {replication_text!r}. Known: {known}."
            ) from None

        size = _require(data, "sample_size", where)
        if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
            raise CardError(f"{where}: sample_size must be a positive integer")

        ancestry_raw = _string_list(_require(data, "ancestry", where), f"{where}.ancestry")
        if not ancestry_raw:
            raise CardError(
                f"{where}: ancestry must name at least one population. Use UNKNOWN if the "
                "source does not say -- that is a fact about the study, and M9.5's portability "
                "reads it."
            )
        ancestry: list[Ancestry] = []
        for label in ancestry_raw:
            try:
                ancestry.append(Ancestry(label.strip().upper()))
            except ValueError:
                known = ", ".join(a.value for a in Ancestry)
                raise CardError(
                    f"{where}.ancestry: unknown population {label!r}. Known: {known}. "
                    "The mapping onto a sample's inferred ancestry is M9.5's "
                    "(genetics.pgs.portability)."
                ) from None

        attenuation = data.get("within_family_attenuation")
        if attenuation is not None:
            if isinstance(attenuation, bool) or not isinstance(attenuation, int | float):
                raise CardError(f"{where}: within_family_attenuation must be a number")
            attenuation = float(attenuation)
            if not 0.0 < attenuation <= 1.5:
                raise CardError(
                    f"{where}: within_family_attenuation is a fraction of the population "
                    f"effect, so it belongs in (0, 1.5]; got {attenuation}. A percentage "
                    "written as 40 rather than 0.4 is the usual cause."
                )

        return cls(
            tier=tier,
            effect=Effect.parse(_require(data, "effect", where), f"{where}.effect"),
            sample_size=size,
            ancestry=tuple(dict.fromkeys(ancestry)),
            replication=replication,
            within_family_attenuation=attenuation,
        )


_OUTCOME_KEYS: Final[frozenset[str]] = frozenset({"summary", "detail", "risk_context", "evidence"})


@dataclass(frozen=True)
class Outcome:
    """What one group of genotypes means.

    Templates live per outcome rather than per card -- the roadmap sketch put
    ``summary_template``/``detail_template`` on the card, but the interpretation is exactly
    what differs between genotypes, so a card-level template would have to reconstruct it
    through placeholders and lose the ability to say anything genotype-specific.
    """

    summary: str
    detail: str
    risk_context: str | None = None
    evidence: Evidence | None = None
    overrides_evidence: bool = False

    @classmethod
    def parse(cls, raw: Any, where: str, available: frozenset[str] | None = None) -> Outcome:
        data = _mapping(raw, where)
        _reject_unknown(data, _OUTCOME_KEYS, where)
        summary = str(_require(data, "summary", where))
        detail = str(_require(data, "detail", where))
        overrides = "evidence" in data
        evidence = (
            Evidence.parse(data["evidence"], f"{where}.evidence")
            if overrides and data["evidence"] is not None
            else None
        )
        if overrides and evidence is None and available is not None:
            available -= {"effect_value", "effect_units", "sample_size"}
        _check_template(summary, f"{where}.summary", available)
        _check_template(detail, f"{where}.detail", available)
        risk = data.get("risk_context")
        if risk is not None:
            if not isinstance(risk, str) or not risk.strip():
                raise CardError(f"{where}.risk_context: expected nonempty text")
            _check_template(risk, f"{where}.risk_context", frozenset())
        return cls(
            summary=summary,
            detail=detail,
            risk_context=risk,
            evidence=evidence,
            overrides_evidence=overrides,
        )
