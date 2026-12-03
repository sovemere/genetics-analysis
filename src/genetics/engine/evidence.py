"""Assemble matched cards into renderable evidence records (roadmap M3.4).

Matching, authored evidence, runtime reference evidence, and rendering deliberately meet
in one place.  A UI or CLI receiving four loosely-related objects can pair the wrong
frequency with a card, forget a computed caveat, or quietly omit an unresolved match.
An :class:`AssembledCard` carries the complete, immutable record instead.

The cardinality rule is load-bearing: :func:`assemble_pack` returns exactly one record per
card, in knowledge-pack order.  Low confidence, an absent marker, a no-call, and an
impossibility are display states, never filters (AGENTS.md 0.1A and 3.2).
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, ClassVar

from genetics.engine.cards import Card, CardKind, KnowledgePack
from genetics.engine.citations import Citation
from genetics.engine.confidence import CallSource, ConfidenceResult, calculate_confidence
from genetics.engine.matcher import MatchResult, MatchStatus, Strand, complement, marker_card
from genetics.engine.sections import Section
from genetics.engine.serialization import marker_payload
from genetics.imputation.quality import ImputationEvidence
from genetics.privacy import NoGenotypeRepr


class EvidenceAssemblyError(ValueError):
    """Raised when cards, matches, or runtime evidence cannot be paired honestly."""


@dataclass(frozen=True)
class PopulationFrequency:
    """Allele frequency and enough provenance to interpret it later.

    M7.2 supplies these from gnomAD.  M3.4 defines the boundary now so a bare float cannot
    lose which allele, population, or release it described while travelling to a run
    bundle.  ``frequency`` is a proportion, never a percentage.
    """

    allele: str
    frequency: float
    population: str
    source: str

    def __post_init__(self) -> None:
        allele = self.allele.strip().upper()
        population = self.population.strip()
        source = self.source.strip()
        if allele not in {"A", "C", "G", "T"}:
            raise EvidenceAssemblyError(
                "population frequency allele must be one of A/C/G/T; indels are not "
                "matchable by default (AGENTS.md 4.2)"
            )
        value = self.frequency
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise EvidenceAssemblyError("population frequency must be a number from 0 to 1")
        if not math.isfinite(float(value)) or not 0.0 <= float(value) <= 1.0:
            raise EvidenceAssemblyError(
                f"population frequency must be finite and between 0 and 1; got {value!r}"
            )
        if not population:
            raise EvidenceAssemblyError(
                "population frequency needs a population label; an unlabeled frequency "
                "cannot support ancestry-aware confidence"
            )
        if not source:
            raise EvidenceAssemblyError(
                "population frequency needs a source release for run-bundle provenance"
            )
        object.__setattr__(self, "allele", allele)
        object.__setattr__(self, "frequency", float(value))
        object.__setattr__(self, "population", population)
        object.__setattr__(self, "source", source)


@dataclass(frozen=True)
class ObservationEvidence(NoGenotypeRepr):
    """Runtime inputs that are not authored by a knowledge card.

    Frequencies are per allele rather than a caller-selected singleton. For a matched
    genotype, assembly deterministically uses the rarest observed allele, so a common
    reference frequency cannot conceal a rare heterozygous call and an unobserved rare
    alternate cannot weaken a common homozygous call. ``call_source`` is mandatory;
    imputed observations require numeric quality or explicit native unestimated
    imputation detail. Direct observations forbid imputation quality/detail.
    """

    _repr_fields: ClassVar[tuple[str, ...]] = ("call_source",)

    call_source: CallSource
    frequencies: tuple[PopulationFrequency, ...] = ()
    imputation_quality: float | None = None
    ancestry_match: float | None = None
    markers: tuple[ObservationEvidence, ...] = ()
    imputation: ImputationEvidence | None = None
    ancestry_context: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.call_source, CallSource):
            raise EvidenceAssemblyError(
                "call_source must be CallSource.DIRECT or CallSource.IMPUTED"
            )
        try:
            markers = tuple(self.markers)
        except TypeError:
            raise EvidenceAssemblyError(
                "marker evidence must be an iterable of observations"
            ) from None
        if any(not isinstance(m, ObservationEvidence) or m.markers for m in markers):
            raise EvidenceAssemblyError("marker evidence must contain scalar observations")
        object.__setattr__(self, "markers", markers)
        if markers and self.frequencies:
            raise EvidenceAssemblyError(
                "multi-marker frequencies must remain attached to each locus"
            )
        try:
            frequencies = tuple(self.frequencies)
        except TypeError:
            raise EvidenceAssemblyError(
                "frequencies must be an iterable of PopulationFrequency records"
            ) from None
        if not all(isinstance(item, PopulationFrequency) for item in frequencies):
            raise EvidenceAssemblyError("frequencies must contain PopulationFrequency records")
        if len({item.allele for item in frequencies}) != len(frequencies):
            raise EvidenceAssemblyError("frequencies contain the same allele more than once")
        contexts = {(item.population, item.source) for item in frequencies}
        if len(contexts) > 1:
            raise EvidenceAssemblyError(
                "frequencies must use one population and source so their values are comparable"
            )
        if sum(item.frequency for item in frequencies) > 1.0 + 1e-12:
            raise EvidenceAssemblyError(
                "frequencies from one locus/population cannot sum to more than 1"
            )
        object.__setattr__(self, "frequencies", frequencies)

        for name in ("imputation_quality", "ancestry_match"):
            value = getattr(self, name)
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, int | float):
                raise EvidenceAssemblyError(f"{name} must be a number from 0 to 1, or None")
            numeric = float(value)
            if not math.isfinite(numeric) or not 0.0 <= numeric <= 1.0:
                raise EvidenceAssemblyError(
                    f"{name} must be finite and between 0 and 1; got {value!r}"
                )
            object.__setattr__(self, name, numeric)
        if self.imputation is not None and (
            not isinstance(self.imputation, ImputationEvidence)
            or self.call_source is not CallSource.IMPUTED
            or self.markers
            or self.imputation_quality != self.imputation.card_quality
        ):
            raise EvidenceAssemblyError("imputation detail and observation quality disagree")
        if (
            self.call_source is CallSource.IMPUTED
            and self.imputation_quality is None
            and self.imputation is None
        ):
            raise EvidenceAssemblyError("an imputed observation requires imputation_quality")
        if self.call_source is CallSource.DIRECT and self.imputation_quality is not None:
            raise EvidenceAssemblyError(
                "a directly genotyped observation cannot carry imputation_quality"
            )


@dataclass(frozen=True)
class AssembledCard(NoGenotypeRepr):
    """One renderable card result, including unresolved and impossible states.

    This object contains a :class:`MatchResult`, whose genotype may be personal data, so
    its repr exposes identifiers and status only.  The full values remain available to
    the local UI, CLI JSON boundary, and future run-bundle serializer.
    """

    _repr_fields: ClassVar[tuple[str, ...]] = ("card_id", "section", "status")

    card_id: str
    section: Section
    kind: CardKind
    title: str
    status: MatchStatus
    summary: str
    detail: str
    card: Card
    match: MatchResult
    observation: ObservationEvidence | None
    confidence: ConfidenceResult | None
    frequencies: tuple[PopulationFrequency, ...]
    confidence_frequency: PopulationFrequency | None
    citations: tuple[Citation, ...]
    authored_caveats: tuple[str, ...]
    computed_caveats: tuple[str, ...]
    computation: Mapping[str, Any] | None = None
    multi_marker: Mapping[str, Any] | None = None
    risk_context: str | None = None
    imputation_mode: str | None = None
    ancestry_comparison: Mapping[str, Any] | None = None
    carrier: Mapping[str, Any] | None = None
    """A carrier card's declaration and derived state (M11.5); None for every other card."""

    @property
    def has_interpretation(self) -> bool:
        return self.status.has_interpretation


def computed_card(
    card: Card,
    status: MatchStatus,
    summary: str,
    *,
    caveats: tuple[str, ...],
    source: str | None,
    reason: str | None,
    result: Any,
    reliability: Any,
    method_evidence: Mapping[str, Any] | None,
    match_reason: str | None = None,
) -> AssembledCard:
    """A card whose result is a stage's computation rather than a genotype it matched.

    No observation, confidence or frequency: what the card says is in ``computation``, under
    the same six keys for every such card. The match carries only the status and a reason,
    which is ``summary`` unless ``match_reason`` says otherwise.
    """
    return AssembledCard(
        card_id=card.id,
        section=card.section,
        kind=card.kind,
        title=card.title,
        status=status,
        summary=summary,
        detail=card.detail or "",
        card=card,
        match=MatchResult(card.id, status, summary if match_reason is None else match_reason),
        observation=None,
        confidence=None,
        frequencies=(),
        confidence_frequency=None,
        citations=card.citations,
        authored_caveats=card.caveats,
        computed_caveats=caveats,
        computation={
            "source": source,
            "status": status.value,
            "reason": reason,
            "result": result,
            "reliability": reliability,
            "method_evidence": method_evidence,
        },
    )


def _template_values(
    card: Card,
    match: MatchResult,
    confidence: ConfidenceResult,
    frequency: PopulationFrequency | None = None,
    ancestry_comparison: Mapping[str, Any] | None = None,
) -> dict[str, object]:
    """Build the closed template context validated by ``cards.py``.

    A self-complementary site can match because both strand readings give the same
    outcome while still having no honest card-oriented genotype.  In that case the value
    displayed is explicitly the observed array reading; the match caveat explains why no
    strand was chosen.
    """

    assert card.match is not None
    variant = card.match.variants[0]
    effect = card.evidence.effect if card.evidence is not None else None
    from genetics.engine.ppv import CLINICAL_NOTICE, confirmation_text

    ppv = confidence.empirical_ppv
    return {
        "ancestry": (
            ancestry_comparison["text"]
            if ancestry_comparison is not None
            else "Ancestry: not recorded; study-to-sample agreement is unknown."
        ),
        "genotype": match.genotype or match.observed_genotype or "unresolved",
        "rsid": match.observed_rsid or variant.rsid,
        # M3.5 requires knowledge cards to use current dbSNP identifiers.  When the export
        # carries a retired name, the matcher has already established merge equivalence;
        # the card's validated identifier is therefore the current one.
        "rsid_current": variant.rsid,
        "gene": card.gene or "",
        "chrom": variant.key.chrom.value,
        "pos": variant.key.pos_grch37,
        "effect_value": effect.value if effect is not None else "",
        "effect_units": (effect.units or "") if effect is not None else "",
        "sample_size": card.evidence.sample_size if card.evidence is not None else "",
        "confidence": confidence.tier.value,
        "frequency": (
            f"{100 * frequency.frequency:g}% ({frequency.allele}; {frequency.population})"
            if frequency is not None
            else "unknown; no usable allele-specific frequency"
        ),
        "ppv": (
            confirmation_text(ppv.estimate, ppv.population_frequency_ceiling)
            + " "
            + ppv.applies_to
            + " "
            + CLINICAL_NOTICE
            if ppv is not None
            else "No empirical PPV assigned to this observation."
        ),
    }


def render_template(template: str, values: Mapping[str, object]) -> str:
    """Render a schema-validated plain ``str.format`` template.

    Public so card lint and production assembly exercise the exact same renderer.  Lint
    supplies synthetic values to reach every outcome; assembly supplies a real match.
    """

    try:
        return template.format_map(values)
    except (KeyError, ValueError) as exc:  # defensive: schema validation should prevent it
        raise EvidenceAssemblyError(
            "a validated card template could not be rendered; treat this as an engine bug"
        ) from exc


def _confidence_frequency(
    card: Card,
    match: MatchResult,
    observation: ObservationEvidence,
) -> tuple[PopulationFrequency | None, tuple[str, ...]]:
    """Select the rarest called allele, and report any observed allele with no frequency.

    Returns ``(frequency, missing)``. Incomplete reference coverage is a *fact about the
    reference*, reported rather than raised: gnomAD does not list every allele of every
    variant, and a strand-ambiguous site legitimately adds a complemented allele the
    reference never reported. Raising lost the whole pack -- every other card included --
    to one absent row, which is the filtering AGENTS.md 0.1A forbids arriving as an
    exception instead of as a policy. ``None`` frequency is the conservative path unless
    a measured rare companion already triggers the artifact gate:
    :func:`calculate_confidence` caps an unknown frequency at ``moderate``, so nothing is
    scored as common on the strength of a missing number.
    """

    assert card.match is not None
    declared = set(card.match.variant.key.alleles)
    for item in observation.frequencies:
        if item.allele not in declared:
            raise EvidenceAssemblyError(
                f"frequency allele {item.allele!r} is not declared by card {card.id!r}; "
                "using it would attach another variant's calibration"
            )
    if match.status is not MatchStatus.MATCHED:
        return None, ()

    genotype = match.genotype or match.observed_genotype
    if genotype is None:
        raise EvidenceAssemblyError(
            f"matched card {card.id!r} has no observed genotype for frequency calibration"
        )
    called = set(genotype)
    if match.strand is Strand.AMBIGUOUS:
        # A homozygous A/T or C/G observation has two equally valid strand readings.
        # The matcher may still return MATCHED when both map to the same outcome, but the
        # observation reliability must cover both possible alleles. Otherwise a common
        # observed A/A could conceal a rare complemented T/T call and evade the rarity
        # inversion. Heterozygotes are unchanged because their complement has the same set.
        assert match.observed_genotype is not None
        called.update(complement(match.observed_genotype))
    return select_observed_frequency(called, observation.frequencies)


def select_observed_frequency(
    called: set[str], frequencies: tuple[PopulationFrequency, ...]
) -> tuple[PopulationFrequency | None, tuple[str, ...]]:
    """Share rarity selection between live assembly and saved imputed observations.

    Incomplete coverage stays unknown unless a known observed allele already enters
    the rare-call band. Unobserved alleles never supply the selected frequency.
    """
    by_allele = {item.allele: item for item in frequencies}
    missing = tuple(sorted(called - set(by_allele)))
    if missing:
        # A missing companion allele cannot erase a measured rare observation.
        known = [by_allele[allele] for allele in called if allele in by_allele]
        if known:
            rarest = min(known, key=lambda item: item.frequency)
            from genetics.engine.confidence import RARE_CALL_FREQUENCY_CEILING

            if rarest.frequency < RARE_CALL_FREQUENCY_CEILING:
                return rarest, missing
        return None, missing
    return (
        min((by_allele[allele] for allele in called), key=lambda item: item.frequency),
        (),
    )


def assemble_card(
    card: Card,
    match: MatchResult,
    observation: ObservationEvidence | None = None,
) -> AssembledCard:
    """Combine one card and its match without suppressing any display state."""

    if match.card_id != card.id:
        raise EvidenceAssemblyError(
            f"cannot assemble card {card.id!r} with match for {match.card_id!r}"
        )
    if card.kind is CardKind.COMPUTED:
        if observation is not None or match.status is not MatchStatus.NOT_RUN:
            raise EvidenceAssemblyError("computed cards require the computation assembler")
        from genetics.structure.interpretation import assemble_roh_card

        if card.computation == "clinvar_coverage":
            from genetics.health.coverage import assemble_coverage_card

            return assemble_coverage_card(card, None, reason=match.reason)
        if card.computation == "carrier_screening_scope":
            from genetics.engine.carrier_scope import assemble_scope_card

            return assemble_scope_card(card, None, reason=match.reason)
        if card.computation == "sex_chromosome_profile":
            from genetics.structure.sex_interpretation import assemble_sex_chromosome_card

            return assemble_sex_chromosome_card(card, None, reason=match.reason)
        if card.computation != "long_roh":
            from genetics.structure.archaic_interpretation import assemble_archaic_card

            return assemble_archaic_card(card, None, reason=match.reason)
        return assemble_roh_card(card, None, reason=match.reason)
    if card.kind is CardKind.GUIDELINE:
        if observation is not None or match.status is not MatchStatus.NOT_RUN:
            raise EvidenceAssemblyError("guideline cards require the guideline assembler")
        from genetics.pgx.guidelines import assemble_guideline_card

        return assemble_guideline_card(card, None)
    if card.kind is CardKind.HLA:
        if observation is not None or match.status is not MatchStatus.NOT_RUN:
            raise EvidenceAssemblyError("HLA-linked cards require the HLA card assembler")
        from genetics.hla.cards import assemble_hla_card

        return assemble_hla_card(card, None)
    if card.kind is CardKind.POLYGENIC:
        if observation is not None or match.status is not MatchStatus.NOT_RUN:
            raise EvidenceAssemblyError("polygenic cards require the polygenic assembler")
        from genetics.pgs.cards import assemble_polygenic_card

        return assemble_polygenic_card(card, None, reason=match.reason)
    if card.kind is CardKind.IMPOSSIBILITY:
        if match.status is not MatchStatus.NOT_DETERMINABLE:
            raise EvidenceAssemblyError(
                f"impossibility card {card.id!r} must have a not_determinable match"
            )
        if observation is not None:
            raise EvidenceAssemblyError(
                f"impossibility card {card.id!r} cannot carry genotype-derived runtime "
                "evidence; it is not determinable by construction"
            )
        impossibility_values = {"gene": card.gene or ""}
        assert card.summary is not None and card.detail is not None
        return AssembledCard(
            card_id=card.id,
            section=card.section,
            kind=card.kind,
            title=card.title,
            status=match.status,
            summary=render_template(card.summary, impossibility_values),
            detail=render_template(card.detail, impossibility_values),
            card=card,
            match=match,
            observation=None,
            confidence=None,
            frequencies=(),
            confidence_frequency=None,
            citations=card.citations,
            authored_caveats=card.caveats,
            computed_caveats=match.caveats,
        )

    assert card.match is not None  # interpretation-card schema invariant
    is_multi = len(card.match.variants) > 1
    if (
        match.status is MatchStatus.MATCHED
        and match.outcome is not None
        and match.outcome.overrides_evidence
    ):
        card = replace(card, evidence=match.outcome.evidence)
    elif is_multi and match.status is not MatchStatus.MATCHED:
        card = replace(card, evidence=None)
    from genetics.ancestry.card_match import compare, display

    comparison = None
    if observation is not None and observation.ancestry_context is not None:
        comparison = compare(card.evidence, observation.ancestry_context)
        observation = replace(
            observation,
            ancestry_match=comparison["ancestry_match"],
            markers=tuple(
                replace(
                    m,
                    ancestry_match=comparison["ancestry_match"],
                    ancestry_context=observation.ancestry_context,
                )
                for m in observation.markers
            ),
        )
    if is_multi:
        assembled = _assemble_multi(card, match, observation)
        return replace(
            assembled,
            ancestry_comparison=comparison,
            summary=display(assembled.summary, comparison),
            detail=display(assembled.detail, comparison),
        )
    if observation is None:
        raise EvidenceAssemblyError(
            f"interpretation card {card.id!r} requires ObservationEvidence; silently "
            "assuming a direct call could score an imputed observation as perfect"
        )
    observed = observation
    confidence_frequency, unpriced_alleles = _confidence_frequency(card, match, observed)

    if match.status is MatchStatus.NOT_DETERMINABLE:
        raise EvidenceAssemblyError(
            f"interpretation card {card.id!r} cannot have a not_determinable match; that "
            "status belongs to impossibility cards"
        )

    from genetics.engine.carrier import carrier_record

    if match.status is not MatchStatus.MATCHED:
        # There is no personal finding to score or outcome template to render.  The match
        # reason is already written for the card face and remains distinct across absent,
        # no-call, conflict, mismatch, indel, ploidy, and strand states.
        return AssembledCard(
            card_id=card.id,
            section=card.section,
            kind=card.kind,
            title=card.title,
            status=match.status,
            summary=display(match.reason, comparison),
            detail=display(match.reason, comparison),
            ancestry_comparison=comparison,
            card=card,
            match=match,
            observation=observed,
            confidence=None,
            frequencies=observed.frequencies,
            confidence_frequency=None,
            citations=card.citations,
            authored_caveats=card.caveats,
            computed_caveats=match.caveats,
            carrier=carrier_record(card, match),
        )

    if match.outcome is None:
        raise EvidenceAssemblyError(
            f"matched interpretation card {card.id!r} lacks evidence or an outcome"
        )
    confidence = calculate_confidence(
        card.evidence,
        population_allele_frequency=(
            confidence_frequency.frequency if confidence_frequency is not None else None
        ),
        call_source=observed.call_source,
        imputation_quality=observed.imputation_quality,
        imputation_quality_unknown=observed.call_source is CallSource.IMPUTED
        and observed.imputation_quality is None,
        ancestry_match=observed.ancestry_match,
        variant_ancestry=comparison is not None,
        carrier_finding=card.carrier is not None,
    )
    template_values = _template_values(card, match, confidence, confidence_frequency, comparison)
    computed_caveats = match.caveats
    if observed.call_source is CallSource.IMPUTED:
        computed_caveats += (
            "Imputed observation; dosage quality is "
            + (
                "unknown, so confidence is capped at limited."
                if observed.imputation_quality is None
                else f"DR2 {observed.imputation_quality:g}; low quality lowers confidence "
                "without hiding the finding."
            ),
            "DR2 is reference-model dosage quality, not this person's genotype probability.",
        )
    if card.evidence is None:
        computed_caveats += (
            "No applicable phenotype effect is estimated for this outcome; confidence is "
            "limited by missing association evidence. Observation rarity and quality still apply.",
        )
    if unpriced_alleles:
        # Said on the card face rather than swallowed: the rarity inversion is the most
        # important thing this interface communicates (AGENTS.md 4.1), so a reader is owed
        # the fact that it could not be applied here and which allele was missing.
        computed_caveats = (
            *computed_caveats,
            "No population frequency was available for "
            + ", ".join(unpriced_alleles)
            + (
                "; a measured rare allele still triggers the likely-artifact gate."
                if confidence_frequency is not None
                else ", so the rarity check could not be applied and confidence is capped."
            ),
        )
    return AssembledCard(
        card_id=card.id,
        section=card.section,
        kind=card.kind,
        title=card.title,
        status=match.status,
        summary=display(render_template(match.outcome.summary, template_values), comparison),
        detail=display(render_template(match.outcome.detail, template_values), comparison),
        ancestry_comparison=comparison,
        card=card,
        match=match,
        observation=observed,
        confidence=confidence,
        frequencies=observed.frequencies,
        confidence_frequency=confidence_frequency,
        citations=card.citations,
        authored_caveats=card.caveats,
        computed_caveats=computed_caveats,
        risk_context=match.outcome.risk_context,
        carrier=carrier_record(card, match),
    )


def _assemble_multi(
    card: Card, match: MatchResult, observation: ObservationEvidence | None
) -> AssembledCard:
    """Keep locus evidence separate and inherit the weakest marker's calibration."""
    assert card.match is not None
    if observation is None or len(observation.markers) != len(card.match.variants):
        raise EvidenceAssemblyError("multi-marker cards require evidence for every marker")
    if len(match.markers) != len(card.match.variants):
        raise EvidenceAssemblyError("multi-marker matches require every marker observation")
    assembled = tuple(
        assemble_card(marker_card(card, i), marker, observed)
        for i, (marker, observed) in enumerate(zip(match.markers, observation.markers, strict=True))
    )
    payload = {
        "schema_version": 2,
        "phase": "unphased",
        "haplotypes": dict(card.match.haplotypes),
        "diplotypes": dict(card.match.diplotypes),
        "markers": [marker_payload(item) for item in assembled],
        "candidate_diplotypes": list(match.candidate_diplotypes),
    }
    confidence = None
    if match.status is MatchStatus.MATCHED:
        confidences = [a.confidence for a in assembled if a.confidence is not None]
        if len(confidences) != len(assembled):
            raise EvidenceAssemblyError(
                "a resolved diplotype requires every marker to be calibrated"
            )
        confidence = max(confidences, key=lambda c: (c.tier.rank, -c.score))
    summary = detail = match.reason
    if confidence is not None and match.outcome is not None:
        from genetics.ancestry.card_match import compare

        comparison = (
            compare(card.evidence, observation.ancestry_context)
            if observation.ancestry_context is not None
            else None
        )
        values = _template_values(card, match, confidence, ancestry_comparison=comparison)
        summary = render_template(match.outcome.summary, values)
        detail = render_template(match.outcome.detail, values)
    caveats = tuple(dict.fromkeys(note for a in assembled for note in a.computed_caveats))
    if confidence is not None:
        caveats += (
            "Diplotype reliability uses the weakest marker; frequencies remain locus-specific.",
        )
    risk = match.outcome.risk_context if match.outcome is not None else None
    return AssembledCard(
        card_id=card.id,
        section=card.section,
        kind=card.kind,
        title=card.title,
        status=match.status,
        summary=summary,
        detail=detail,
        card=card,
        match=match,
        observation=None,
        confidence=confidence,
        frequencies=(),
        confidence_frequency=None,
        citations=card.citations,
        authored_caveats=card.caveats,
        computed_caveats=caveats,
        multi_marker=payload,
        risk_context=risk,
    )


def assemble_pack(
    pack: KnowledgePack,
    matches: Sequence[MatchResult],
    observations: Mapping[str, ObservationEvidence] | None = None,
) -> tuple[AssembledCard, ...]:
    """Return one assembled record per card, in pack order, or refuse misalignment."""

    if len(matches) != len(pack.cards):
        raise EvidenceAssemblyError(
            f"knowledge pack has {len(pack.cards)} cards but received {len(matches)} matches; "
            "assembling a partial result would silently drop a card"
        )

    supplied = observations or {}
    known_ids = {card.id for card in pack.cards}
    extras = sorted(set(supplied) - known_ids)
    if extras:
        raise EvidenceAssemblyError("runtime evidence names unknown card(s): " + ", ".join(extras))

    assembled: list[AssembledCard] = []
    for card, match in zip(pack.cards, matches, strict=True):
        if match.card_id != card.id:
            raise EvidenceAssemblyError(
                f"match order diverges at card {card.id!r}: got {match.card_id!r}. "
                "Pairing by accident would attach evidence to the wrong person-level claim."
            )
        assembled.append(assemble_card(card, match, supplied.get(card.id)))
    return tuple(assembled)
