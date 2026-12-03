"""The card schema (roadmap M3.1, AGENTS.md 3 "Cards are data, not code").

A card is a declarative record: what to match, what each genotype means, what the evidence
is, and where it came from. The engine evaluates cards; adding a finding means adding a
knowledge-pack entry with sources, not writing a module.

Validation is strict and happens at load, on the same reasoning as
:mod:`genetics.refs.manifest`: this is a hand-authored format, and a typo that survives to
render time produces a confident, wrong, personal claim -- the failure AGENTS.md 6 opens
with. Unknown keys are rejected everywhere rather than ignored, because in a format with
optional fields a silently-ignored key is indistinguishable from one that had no effect.

Evidence/template primitives live in :mod:`genetics.engine.card_fields` and kind-specific
declarations (variant matching, carrier status, polygenic, HLA) in
:mod:`genetics.engine.card_declarations`.  This module owns :class:`Card`,
:func:`parse_file`, :class:`KnowledgePack`, and re-exports the schema vocabulary.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

import yaml

from genetics.engine import sections
from genetics.engine.card_declarations import (
    CARRIER_SECTIONS as CARRIER_SECTIONS,
)
from genetics.engine.card_declarations import (
    COMPUTATION_SECTIONS as COMPUTATION_SECTIONS,
)
from genetics.engine.card_declarations import (
    HLA_NONE as HLA_NONE,
)
from genetics.engine.card_declarations import (
    HLA_PHASES as HLA_PHASES,
)
from genetics.engine.card_declarations import (
    HLA_SECTIONS as HLA_SECTIONS,
)
from genetics.engine.card_declarations import (
    POLYGENIC_SECTIONS as POLYGENIC_SECTIONS,
)
from genetics.engine.card_declarations import (
    CardVariant as CardVariant,
)
from genetics.engine.card_declarations import (
    CarrierDeclaration as CarrierDeclaration,
)
from genetics.engine.card_declarations import (
    CarrierState as CarrierState,
)
from genetics.engine.card_declarations import (
    DecileOutcomes as DecileOutcomes,
)
from genetics.engine.card_declarations import (
    HlaAlternative as HlaAlternative,
)
from genetics.engine.card_declarations import (
    HlaCpic as HlaCpic,
)
from genetics.engine.card_declarations import (
    HlaSelector as HlaSelector,
)
from genetics.engine.card_declarations import (
    HlaTerm as HlaTerm,
)
from genetics.engine.card_declarations import (
    Inheritance as Inheritance,
)
from genetics.engine.card_declarations import (
    Match as Match,
)
from genetics.engine.card_declarations import (
    PgsDeclaration as PgsDeclaration,
)
from genetics.engine.card_declarations import (
    hla_pattern_matches as hla_pattern_matches,
)
from genetics.engine.card_fields import (
    _ID_RE,
    _available_vars,
    _check_template,
    _mapping,
    _outcome_name,
    _reject_unknown,
    _require,
    _string_list,
)
from genetics.engine.card_fields import (
    TEMPLATE_VARS as TEMPLATE_VARS,
)
from genetics.engine.card_fields import (
    Ancestry as Ancestry,
)
from genetics.engine.card_fields import (
    CardError as CardError,
)
from genetics.engine.card_fields import (
    CardKind as CardKind,
)
from genetics.engine.card_fields import (
    Effect as Effect,
)
from genetics.engine.card_fields import (
    EffectMeasure as EffectMeasure,
)
from genetics.engine.card_fields import (
    Evidence as Evidence,
)
from genetics.engine.card_fields import (
    EvidenceTier as EvidenceTier,
)
from genetics.engine.card_fields import (
    Outcome as Outcome,
)
from genetics.engine.card_fields import (
    Replication as Replication,
)
from genetics.engine.card_fields import (
    TemplateVar as TemplateVar,
)
from genetics.engine.card_fields import (
    parse_method_evidence as parse_method_evidence,
)
from genetics.engine.citations import Citation, CitationError, CitationType
from genetics.engine.sections import Section, UnknownSectionError
from genetics.ingest.keys import VariantKey
from genetics.paths import repo_root

SCHEMA_VERSION: Final[int] = 9
"""Bumped when a change would make an older reader misinterpret a card file. A reader that
does not recognise the version refuses rather than guessing -- the same contract
``manifest.yaml`` uses, and for the same reason: run bundles record the knowledge-pack
version, and a bundle must be re-readable months later or fail clearly (M4.2)."""

# ---------------------------------------------------------------------------
# Cards
# ---------------------------------------------------------------------------

_FORBIDDEN_CARD_KEYS: Final[dict[str, str]] = {
    "confidence": "confidence is computed from evidence, frequency and ancestry (M3.3)",
    "tier": "put the source's strength in evidence.tier; the card's tier is computed (M3.3)",
    "score": "scores are computed (M3.3, M9.2)",
    "reliability": "reliability is the computed confidence tier (M3.3)",
}

_CARD_KEYS: Final[frozenset[str]] = frozenset(
    {
        "id",
        "section",
        "kind",
        "title",
        "gene",
        "match",
        "outcomes",
        "evidence",
        "citations",
        "caveats",
        "impossibility_reason",
        "summary",
        "detail",
        "computation",
        "method_evidence",
        "pgs",
        "trait",
        "decile_outcomes",
        "hla",
        "carrier",
        "screening_scope",
    }
)

_POLYGENIC_KEYS: Final[frozenset[str]] = frozenset(
    {
        "id",
        "section",
        "kind",
        "title",
        "pgs",
        "trait",
        "summary",
        "detail",
        "evidence",
        "decile_outcomes",
        "citations",
        "caveats",
    }
)

_HLA_KEYS: Final[frozenset[str]] = frozenset(
    {
        "id",
        "section",
        "kind",
        "title",
        "gene",
        "hla",
        "outcomes",
        "evidence",
        "citations",
        "caveats",
    }
)


@dataclass(frozen=True)
class Card:
    """One knowledge-pack entry."""

    id: str
    section: Section
    kind: CardKind
    title: str
    citations: tuple[Citation, ...] = ()
    caveats: tuple[str, ...] = ()
    gene: str | None = None

    # Interpretation cards.
    match: Match | None = None
    outcomes: Mapping[str, Outcome] = field(default_factory=dict)
    evidence: Evidence | None = None

    # Impossibility cards.
    impossibility_reason: str | None = None
    summary: str | None = None
    detail: str | None = None
    computation: str | None = None
    method_evidence: Mapping[str, Any] | None = None

    # Polygenic cards.
    pgs: PgsDeclaration | None = None
    trait: str | None = None
    decile_outcomes: DecileOutcomes | None = None

    # HLA-linked cards.
    hla: HlaSelector | None = None

    # Carrier status (single-marker interpretation cards, M11.5).
    carrier: CarrierDeclaration | None = None

    # The section-level carrier statement's declaration (computed card, M11.6).
    screening_scope: Mapping[str, Any] | None = None

    @property
    def variant_key(self) -> VariantKey | None:
        return self.match.variant.key if self.match and len(self.match.variants) == 1 else None

    @classmethod
    def parse(cls, raw: Any, where: str) -> Card:
        data = _mapping(raw, where)

        for forbidden, why in _FORBIDDEN_CARD_KEYS.items():
            if forbidden in data:
                raise CardError(
                    f"{where}: a card may not set {forbidden!r} -- {why}. AGENTS.md 6: "
                    "confidence is computed, not authored. Authoring it would let one card "
                    "override the rarity inversion that 4.1 calls the most important thing "
                    "the interface communicates."
                )
        _reject_unknown(data, _CARD_KEYS, where)

        card_id = str(_require(data, "id", where)).strip()
        if not _ID_RE.fullmatch(card_id):
            raise CardError(
                f"{where}: id {card_id!r} must be lowercase letters, digits and underscores "
                "-- it appears in CLI arguments, URLs and run bundles."
            )
        where = f"{where} ({card_id})"

        try:
            section = sections.get(str(_require(data, "section", where))).section
        except UnknownSectionError as exc:
            raise CardError(f"{where}: {exc}") from None

        kind_text = str(_require(data, "kind", where)).strip().lower()
        try:
            kind = CardKind(kind_text)
        except ValueError:
            known = ", ".join(k.value for k in CardKind)
            raise CardError(f"{where}: unknown kind {kind_text!r}. Known: {known}.") from None

        title = str(_require(data, "title", where)).strip()
        if not title:
            raise CardError(f"{where}: title is empty")
        if "carrier" in data and kind is not CardKind.INTERPRETATION:
            raise CardError(f"{where}: carrier belongs to a single-marker interpretation card")

        citations = cls._parse_citations(data.get("citations"), where, kind)
        caveats = _string_list(data.get("caveats") or [], f"{where}.caveats")
        gene = str(data["gene"]).strip() if data.get("gene") else None

        if kind is CardKind.GUIDELINE:
            from genetics.pgx.catalog import TRACTABLE

            _reject_unknown(
                data, {"id", "section", "kind", "title", "gene", "citations", "caveats"}, where
            )
            if section is not Section.PHARMACOGENOMICS or gene not in TRACTABLE:
                raise CardError(f"{where}: guideline cards require a SNP-tractable PGx gene")
            return cls(
                id=card_id,
                section=section,
                kind=kind,
                title=title,
                gene=gene,
                citations=citations,
                caveats=caveats,
            )
        if kind is CardKind.COMPUTED:
            for forbidden in ("match", "outcomes", "evidence", "impossibility_reason", "gene"):
                if forbidden in data:
                    raise CardError(f"{where}: computed cards cannot carry {forbidden!r}")
            computation = data.get("computation")
            if (
                not isinstance(computation, str)
                or COMPUTATION_SECTIONS.get(computation) is not section
            ):
                raise CardError(
                    f"{where}: unsupported computation or section; "
                    "computed measurements require their declared section"
                )
            method = parse_method_evidence(_require(data, "method_evidence", where), where)
            summary = _require(data, "summary", where)
            detail = _require(data, "detail", where)
            if not isinstance(summary, str) or not isinstance(detail, str):
                raise CardError(f"{where}: summary and detail must be text")
            _check_template(summary, where, frozenset())
            _check_template(detail, where, frozenset())
            scope = None
            if data["computation"] == "carrier_screening_scope":
                from genetics.engine.carrier_scope import parse_declaration

                scope = parse_declaration(
                    _require(data, "screening_scope", where), f"{where}.screening_scope"
                )
                if not any(
                    c.type is CitationType.DOI and c.id == scope["reference"]["citation"]
                    for c in citations
                ):
                    raise CardError(f"{where}: the reference list must be one of its citations")
            elif "screening_scope" in data:
                raise CardError(f"{where}: screening_scope belongs to the carrier scope card")
            return cls(
                id=card_id,
                section=section,
                kind=kind,
                title=title,
                citations=citations,
                caveats=caveats,
                summary=summary,
                detail=detail,
                computation=str(data["computation"]),
                method_evidence=dict(method),
                screening_scope=scope,
            )
        for name in ("computation", "method_evidence", "screening_scope"):
            if name in data:
                raise CardError(f"{where}: {name} belongs to a computed card")
        if kind is CardKind.HLA:
            return cls._parse_hla(data, where, card_id, section, title, citations, caveats, gene)
        if "hla" in data:
            raise CardError(f"{where}: hla belongs to an HLA-linked card")
        if kind is CardKind.POLYGENIC:
            return cls._parse_polygenic(data, where, card_id, section, title, citations, caveats)
        for name in ("pgs", "trait", "decile_outcomes"):
            if name in data:
                raise CardError(f"{where}: {name} belongs to a polygenic card")
        if kind is CardKind.IMPOSSIBILITY:
            return cls._parse_impossibility(
                data, where, card_id, section, title, citations, caveats, gene
            )
        return cls._parse_interpretation(
            data, where, card_id, section, title, citations, caveats, gene
        )

    # -- kind-specific -----------------------------------------------------

    @staticmethod
    def _parse_citations(raw: Any, where: str, kind: CardKind) -> tuple[Citation, ...]:
        if raw is None:
            entries: Sequence[Any] = []
        elif isinstance(raw, Sequence) and not isinstance(raw, str):
            entries = raw
        else:
            raise CardError(f"{where}.citations: expected a list")

        try:
            citations = tuple(
                Citation.parse(c, f"{where}.citations[{i}]") for i, c in enumerate(entries)
            )
        except CitationError as exc:
            raise CardError(str(exc)) from None

        if kind is not CardKind.IMPOSSIBILITY and not citations:
            raise CardError(
                f"{where}: an interpretation card needs at least one citation. AGENTS.md 3: "
                "a card without a citation does not render."
            )
        return citations

    @classmethod
    def _parse_polygenic(
        cls,
        data: Mapping[str, Any],
        where: str,
        card_id: str,
        section: Section,
        title: str,
        citations: tuple[Citation, ...],
        caveats: tuple[str, ...],
    ) -> Card:
        """A score card. Its face is computed (M9.6); the author supplies what it measures.

        ``summary`` and ``detail`` describe the score and admit no placeholders: the
        person-specific statements -- reference position as an interval, coverage,
        portability, within-family attenuation and absolute rates by decile -- are written
        by the engine so that none of them can be left off.
        """
        _reject_unknown(data, _POLYGENIC_KEYS, where)
        if section not in POLYGENIC_SECTIONS:
            raise CardError(f"{where}: a polygenic score does not belong in {section.value}")
        pgs = PgsDeclaration.parse(_require(data, "pgs", where), f"{where}.pgs")
        trait = _require(data, "trait", where)
        summary = _require(data, "summary", where)
        detail = _require(data, "detail", where)
        for name, value in (("trait", trait), ("summary", summary), ("detail", detail)):
            if not isinstance(value, str) or not value.strip():
                raise CardError(f"{where}: {name} must be nonempty text")
        _check_template(summary, f"{where}.summary", frozenset())
        _check_template(detail, f"{where}.detail", frozenset())
        evidence = Evidence.parse(_require(data, "evidence", where), f"{where}.evidence")
        deciles = data.get("decile_outcomes")
        return cls(
            id=card_id,
            section=section,
            kind=CardKind.POLYGENIC,
            title=title,
            citations=citations,
            caveats=caveats,
            evidence=evidence,
            summary=summary,
            detail=detail,
            pgs=pgs,
            trait=trait.strip(),
            decile_outcomes=None
            if deciles is None
            else DecileOutcomes.parse(deciles, f"{where}.decile_outcomes", citations),
        )

    @classmethod
    def _parse_hla(
        cls,
        data: Mapping[str, Any],
        where: str,
        card_id: str,
        section: Section,
        title: str,
        citations: tuple[Citation, ...],
        caveats: tuple[str, ...],
        gene: str | None,
    ) -> Card:
        """An HLA claim. Its outcomes are authored; its call and reliability are not.

        Only ``{gene}`` is a placeholder: the engine writes the classifier call, the
        alternative it carried, the reliability and any CPIC rows onto the face, so no
        template can leave one of them off or restate it wrongly. Every outcome states a
        disease or adverse-reaction risk, so every outcome needs literal ``risk_context``.
        """
        _reject_unknown(data, _HLA_KEYS, where)
        if section not in HLA_SECTIONS:
            raise CardError(f"{where}: an HLA card belongs in immunogenetics or pharmacogenomics")
        if gene is None:
            raise CardError(f"{where}: an HLA card names its gene, such as HLA-B")
        selector = HlaSelector.parse(_require(data, "hla", where), f"{where}.hla", section)
        evidence = Evidence.parse(_require(data, "evidence", where), f"{where}.evidence")
        available = frozenset({"gene"})
        raw_outcomes = _mapping(_require(data, "outcomes", where), f"{where}.outcomes")
        outcomes: dict[str, Outcome] = {}
        for raw_name, body in raw_outcomes.items():
            name = _outcome_name(raw_name, f"{where}.outcomes")
            if name in outcomes:
                raise CardError(f"{where}.outcomes: {name!r} is defined twice")
            outcomes[name] = Outcome.parse(body, f"{where}.outcomes.{raw_name}", available)
            if outcomes[name].risk_context is None:
                raise CardError(
                    f"{where}: every HLA outcome states a risk, so it requires risk_context"
                )
        referenced = set(selector.states.values())
        if referenced != set(outcomes):
            raise CardError(
                f"{where}: outcomes must be exactly the ones the states name "
                f"({', '.join(sorted(referenced))})"
            )
        return cls(
            id=card_id,
            section=section,
            kind=CardKind.HLA,
            title=title,
            citations=citations,
            caveats=caveats,
            gene=gene,
            outcomes=outcomes,
            evidence=evidence,
            hla=selector,
        )

    @classmethod
    def _parse_impossibility(
        cls,
        data: Mapping[str, Any],
        where: str,
        card_id: str,
        section: Section,
        title: str,
        citations: tuple[Citation, ...],
        caveats: tuple[str, ...],
        gene: str | None,
    ) -> Card:
        """An impossibility card explains why something cannot be determined.

        Citations are *not* required here, and that is deliberate rather than an oversight.
        The claim is about the assay -- an array does not measure methylation -- not about
        the person, and demanding a DOI for it pushes an author toward citing something
        tangentially related, which is worse for a reader than citing nothing. The
        substantive requirement is ``impossibility_reason``: the card has to say why.
        """
        for forbidden in ("match", "outcomes", "evidence"):
            if forbidden in data:
                raise CardError(
                    f"{where}: an impossibility card cannot carry {forbidden!r}. It matches "
                    "no genotype by construction -- that is what makes it an impossibility."
                )

        reason = str(_require(data, "impossibility_reason", where)).strip()
        if not reason:
            raise CardError(f"{where}: impossibility_reason is empty")

        summary = str(_require(data, "summary", where))
        detail = str(_require(data, "detail", where))
        # `gene` is carried rather than dropped: AGENTS.md 3.2's own examples are gene-named
        # (SMN1 copy number, RHD, CYP2D6 hybrids), so naming one is legitimate here. It was
        # being parsed and then silently discarded -- a key accepted with no effect, which
        # this module's docstring calls out as indistinguishable from one that was ignored.
        available = _available_vars(CardKind.IMPOSSIBILITY, has_gene=gene is not None)
        _check_template(summary, f"{where}.summary", available)
        _check_template(detail, f"{where}.detail", available)

        return cls(
            id=card_id,
            section=section,
            kind=CardKind.IMPOSSIBILITY,
            title=title,
            citations=citations,
            caveats=caveats,
            gene=gene,
            impossibility_reason=reason,
            summary=summary,
            detail=detail,
        )

    @classmethod
    def _parse_interpretation(
        cls,
        data: Mapping[str, Any],
        where: str,
        card_id: str,
        section: Section,
        title: str,
        citations: tuple[Citation, ...],
        caveats: tuple[str, ...],
        gene: str | None,
    ) -> Card:
        for forbidden in ("impossibility_reason", "summary", "detail"):
            if forbidden in data:
                raise CardError(
                    f"{where}: {forbidden!r} belongs to an impossibility card. An "
                    "interpretation card's text lives per outcome, because that is what "
                    "differs between genotypes."
                )

        match = Match.parse(_require(data, "match", where), f"{where}.match")
        evidence = Evidence.parse(_require(data, "evidence", where), f"{where}.evidence")

        available = _available_vars(CardKind.INTERPRETATION, has_gene=gene is not None)
        if len(match.variants) > 1:
            # No scalar marker can honestly describe a multi-marker observation.
            available -= {"genotype", "rsid", "rsid_current", "chrom", "pos", "frequency"}
        raw_outcomes = _mapping(_require(data, "outcomes", where), f"{where}.outcomes")
        outcomes: dict[str, Outcome] = {}
        for raw_name, body in raw_outcomes.items():
            name = _outcome_name(raw_name, f"{where}.outcomes")
            if name in outcomes:
                # Names are stripped so they line up with the genotype map, which means two
                # distinct YAML keys can collapse into one here. A dict comprehension kept
                # the last quietly, so one of the two outcomes -- with its own summary and
                # detail -- would simply never render.
                raise CardError(
                    f"{where}.outcomes: {name!r} is defined twice (names are trimmed, so "
                    f"{raw_name!r} collides with an earlier key). One of the two would be "
                    "silently discarded."
                )
            outcomes[name] = Outcome.parse(body, f"{where}.outcomes.{raw_name}", available)
            if section is Section.PHYSICAL_HEALTH and outcomes[name].risk_context is None:
                raise CardError(f"{where}: health outcomes require absolute-risk context")

        carrier = None
        if "carrier" in data:
            if section not in CARRIER_SECTIONS:
                raise CardError(
                    f"{where}: a carrier declaration belongs in reproductive or physical health"
                )
            carrier = CarrierDeclaration.parse(data["carrier"], f"{where}.carrier")
            carrier.check(match, outcomes, f"{where}.carrier")
        elif section is Section.REPRODUCTIVE:
            raise CardError(
                f"{where}: a reproductive interpretation card is a carrier card and declares "
                "carrier: its condition, inheritance, pathogenic allele and typed scope"
            )

        referenced = set(match.genotypes.values()) | set(match.diplotypes.values())
        unknown = sorted(referenced - set(outcomes))
        if unknown:
            raise CardError(
                f"{where}: genotypes map to undefined outcome(s) {', '.join(unknown)}. "
                f"Defined: {', '.join(sorted(outcomes)) or 'none'}."
            )
        unused = sorted(set(outcomes) - referenced)
        if unused:
            raise CardError(
                f"{where}: outcome(s) {', '.join(unused)} are defined but no genotype maps "
                "to them. Usually a renamed outcome or a typo in the genotype map -- either "
                "way some genotype is rendering text nobody intended."
            )

        return cls(
            id=card_id,
            section=section,
            kind=CardKind.INTERPRETATION,
            title=title,
            citations=citations,
            caveats=caveats,
            gene=gene,
            match=match,
            outcomes=outcomes,
            evidence=evidence,
            carrier=carrier,
        )


# ---------------------------------------------------------------------------
# The pack
# ---------------------------------------------------------------------------

_FILE_KEYS: Final[frozenset[str]] = frozenset({"schema_version", "cards"})


def parse_file(text: str, where: str) -> tuple[Card, ...]:
    """Parse one knowledge file's contents.

    ``yaml.safe_load`` only, as everywhere else in this project: knowledge files are
    committed data, and ``yaml.load`` would make a data file able to construct objects.
    """
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise CardError(f"{where}: not valid YAML -- {exc}") from None

    if raw is None:
        raise CardError(f"{where}: file is empty")
    data = _mapping(raw, where)
    _reject_unknown(data, _FILE_KEYS, where)

    version = _require(data, "schema_version", where)
    if type(version) is not int or version not in {1, 2, 3, 4, 5, 6, 7, 8, SCHEMA_VERSION}:
        raise CardError(
            f"{where}: schema_version {version!r} is not {SCHEMA_VERSION}. A reader that "
            "does not recognise the version refuses rather than guessing at the fields."
        )

    entries = _require(data, "cards", where)
    if not isinstance(entries, Sequence) or isinstance(entries, str):
        raise CardError(f"{where}.cards: expected a list")
    if not entries:
        raise CardError(f"{where}.cards: file declares no cards")

    if version == 1:
        for entry in entries:
            match = _mapping(entry, where).get("match")
            variants = match.get("variants") if isinstance(match, Mapping) else None
            if isinstance(variants, list) and len(variants) > 1:
                raise CardError(f"{where}: multi-marker cards require schema_version 2")
            if isinstance(match, Mapping) and "strand" in match:
                raise CardError(f"{where}: explicit strand policy requires schema_version 2")
    if version < 9 and any(
        isinstance(entry, Mapping)
        and str(entry.get("kind", "")).strip().lower() == "polygenic"
        and str(entry.get("section", "")).strip().lower() == Section.REPRODUCTIVE.value
        for entry in entries
    ):
        raise CardError(f"{where}: a reproductive polygenic card requires schema_version 9")
    if version < 8 and any(
        isinstance(entry, Mapping)
        and ("screening_scope" in entry or entry.get("computation") == "carrier_screening_scope")
        for entry in entries
    ):
        raise CardError(f"{where}: carrier screening scope requires schema_version 8")
    if version < 7 and any(isinstance(entry, Mapping) and "carrier" in entry for entry in entries):
        raise CardError(f"{where}: carrier declarations require schema_version 7")
    if version < 6 and any(
        isinstance(entry, Mapping) and str(entry.get("kind", "")).strip().lower() == "hla"
        for entry in entries
    ):
        raise CardError(f"{where}: HLA-linked cards require schema_version 6")
    if version < 5 and any(
        isinstance(entry, Mapping) and str(entry.get("kind", "")).strip().lower() == "guideline"
        for entry in entries
    ):
        raise CardError(f"{where}: guideline cards require schema_version 5")
    if version < 4 and any(
        isinstance(entry, Mapping) and str(entry.get("kind", "")).strip().lower() == "polygenic"
        for entry in entries
    ):
        raise CardError(f"{where}: polygenic cards require schema_version 4")
    if version < 3:
        for entry in entries:
            outcomes = _mapping(entry, where).get("outcomes")
            if isinstance(outcomes, Mapping) and any(
                isinstance(o, Mapping) and "evidence" in o for o in outcomes.values()
            ):
                raise CardError(f"{where}: outcome-specific evidence requires schema_version 3")

    return tuple(Card.parse(entry, f"{where}.cards[{i}]") for i, entry in enumerate(entries))


@dataclass(frozen=True)
class KnowledgePack:
    """Every card, loaded and validated."""

    cards: tuple[Card, ...]
    source_dir: Path

    def __len__(self) -> int:
        return len(self.cards)

    def by_id(self, card_id: str) -> Card | None:
        return next((c for c in self.cards if c.id == card_id), None)

    def in_section(self, section: Section) -> tuple[Card, ...]:
        return tuple(c for c in self.cards if c.section is section)

    @property
    def empty_sections(self) -> tuple[Section, ...]:
        """Sections with no cards, in render order.

        Surfaced rather than inferred at render time: the definition of done requires every
        section to show either cards or an explicit "nothing determinable here, because X",
        and a caller cannot produce the second without being told which sections need it.
        """
        return tuple(s for s in sections.SECTION_ORDER if not self.in_section(s))

    @classmethod
    def load(cls, directory: Path | None = None) -> KnowledgePack:
        root = directory if directory is not None else default_knowledge_dir()
        if not root.is_dir():
            raise CardError(f"knowledge directory not found: {root}")

        # A card file saved as .yml would be skipped by the glob below and the card would
        # simply not exist -- no error, no card, and "the card is missing" looks exactly
        # like "the card did not match", which is the failure mode this whole schema is
        # organised against. Refuse rather than widen the glob: one extension keeps the
        # duplicate-id check and the lint target unambiguous.
        # Matched case-insensitively on purpose. `rglob("*.yaml")` is case-insensitive on
        # Windows and case-*sensitive* on Linux, so a file committed as `traits.YAML` loads
        # on the author's machine and is silently skipped in CI -- no error, no card, which
        # is the very failure this guard was written for, reintroduced by the guard's own
        # glob.
        strays = sorted(
            p.relative_to(root).as_posix()
            for p in root.rglob("*")
            if p.is_file() and p.suffix.lower() in {".yaml", ".yml"} and p.suffix != ".yaml"
        )
        if strays:
            raise CardError(
                f"{root}: card files must end in a lowercase .yaml, found "
                f"{', '.join(strays)}. Anything else is skipped silently on at least one "
                "platform, and its cards would simply not exist."
            )

        cards: list[Card] = []
        origin: dict[str, Path] = {}
        # Sorted so a duplicate-id error names the same two files on every machine.
        for path in sorted(root.rglob("*.yaml")):
            rel = path.relative_to(root).as_posix()
            for card in parse_file(path.read_text(encoding="utf-8"), rel):
                if card.id in origin:
                    raise CardError(
                        f"duplicate card id {card.id!r} in {rel} and "
                        f"{origin[card.id].relative_to(root).as_posix()}. Ids address cards "
                        "from the CLI and from run bundles, so they have to be unique."
                    )
                origin[card.id] = path
                cards.append(card)

        from genetics.engine.carrier_scope import check_pack

        check_pack(cards, str(root))
        return cls(cards=tuple(cards), source_dir=root)


def default_knowledge_dir() -> Path:
    """The reviewable checkout corpus, or its installed-wheel copy.

    Committed, unlike references and run bundles: cards are the reviewable corpus, and
    AGENTS.md 3 wants them readable as a diff. Hatch includes the same directory at
    ``genetics/knowledge`` so the installed CLI does not lose its engine data.
    """
    checkout = repo_root() / "knowledge"
    if checkout.is_dir():
        return checkout
    return Path(__file__).resolve().parents[1] / "knowledge"
