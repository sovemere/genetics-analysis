"""Card kind-specific declarations: variant matching, carrier status, PGS, and HLA.

Extracted from :mod:`genetics.engine.cards` so each declarative substructure owns its own
validation without inflating the top-level card parser and pack loader.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from itertools import combinations_with_replacement, product
from typing import Any, Final

from genetics.engine.card_fields import (
    _ID_RE,
    CardError,
    Outcome,
    _check_template,
    _mapping,
    _number,
    _outcome_name,
    _reject_unknown,
    _require,
    _string_list,
)
from genetics.engine.citations import Citation
from genetics.engine.sections import Section
from genetics.ingest.keys import VariantKey
from genetics.ingest.schema import INDEL_ALLELES, NO_CALL_TOKEN, Chrom

# ---------------------------------------------------------------------------
# Matching
# ---------------------------------------------------------------------------

_VARIANT_KEYS: Final[frozenset[str]] = frozenset({"rsid", "chrom", "pos_grch37", "alleles"})
_RSID_RE: Final[re.Pattern[str]] = re.compile(r"^rs[1-9]\d*$")


@dataclass(frozen=True)
class CardVariant:
    """One variant a card matches on, keyed both ways."""

    rsid: str
    key: VariantKey

    @property
    def genotypes(self) -> tuple[str, ...]:
        """Every genotype string constructible from the declared alleles.

        Always the sorted *pair*: the normalized table writes a haploid call doubled
        (male X, Y, MT), and carries ploidy in ``call_status`` because the genotype string
        cannot -- see :mod:`genetics.ingest.schema`. So there is one genotype vocabulary
        here, not one per chromosome, and a card does not have to know the sample's sex to
        be exhaustive.
        """
        # VariantKey sorts its alleles, so a <= b holds and each pair comes out already in
        # the sorted form the normalized table writes.
        alleles = self.key.alleles
        return tuple(f"{a}{b}" for i, a in enumerate(alleles) for b in alleles[i:])

    @classmethod
    def parse(cls, raw: Any, where: str) -> CardVariant:
        data = _mapping(raw, where)
        _reject_unknown(data, _VARIANT_KEYS, where)

        rsid = str(_require(data, "rsid", where)).strip()
        if not _RSID_RE.fullmatch(rsid):
            raise CardError(f"{where}: rsid must look like 'rs1815739', got {rsid!r}")

        chrom_text = str(_require(data, "chrom", where)).strip().upper()
        try:
            chrom = Chrom(chrom_text)
        except ValueError:
            known = ", ".join(c.value for c in Chrom)
            raise CardError(
                f"{where}: unknown chromosome {chrom_text!r}. Known: {known}. "
                "Vendor codes 23-26 are never valid here."
            ) from None

        pos = _require(data, "pos_grch37", where)
        if isinstance(pos, bool) or not isinstance(pos, int) or pos <= 0:
            raise CardError(f"{where}: pos_grch37 must be a positive integer")

        alleles = _string_list(_require(data, "alleles", where), f"{where}.alleles")
        upper = tuple(a.upper() for a in alleles)
        if len(set(upper)) < 2:
            raise CardError(
                f"{where}.alleles: a variant needs at least two distinct alleles; "
                f"got {list(alleles)}. A monomorphic locus has nothing to interpret."
            )
        for allele in upper:
            if allele in INDEL_ALLELES:
                raise CardError(
                    f"{where}.alleles: indel allele {allele!r} is not matchable "
                    "(AGENTS.md 4.2). The file records no sequence and either state may be "
                    "the reference, so a wrong guess reports the opposite genotype rather "
                    "than failing. M1.6 models the whitelist; nothing wires it up yet."
                )
            if allele == NO_CALL_TOKEN:
                raise CardError(
                    f"{where}.alleles: {NO_CALL_TOKEN!r} is the vendor's no-call token, not "
                    "an allele. Uncalled markers are the engine's business, not a card's."
                )
            if not re.fullmatch(r"[ACGT]", allele):
                raise CardError(f"{where}.alleles: {allele!r} is not a single base A/C/G/T")

        return cls(rsid=rsid, key=VariantKey(chrom, pos, upper))


_MATCH_KEYS: Final[frozenset[str]] = frozenset(
    {"variants", "genotypes", "haplotypes", "diplotypes", "strand"}
)


@dataclass(frozen=True)
class Match:
    """Which variant, and what each genotype means.

    ``genotypes`` maps a sorted allele pair to an outcome *name*, resolved against the
    card's ``outcomes``. Names rather than inline text because several genotypes usually
    share one interpretation -- a dominant trait says the same thing for ``AA`` and ``AG``
    -- and inlining would duplicate the prose, which is how two copies drift apart.
    """

    variants: tuple[CardVariant, ...]
    genotypes: Mapping[str, str]
    haplotypes: Mapping[str, str] = field(default_factory=dict)
    diplotypes: Mapping[str, str] = field(default_factory=dict)
    forward_only: bool = False

    @property
    def variant(self) -> CardVariant:
        """The single variant; refuse accidental first-marker interpretation."""
        if len(self.variants) != 1:
            raise CardError("multi-marker matching has no single variant")
        return self.variants[0]

    def compatible_pairs(self, genotypes: Sequence[str | None]) -> tuple[str, ...]:
        """Every haplotype pair compatible with the complete unphased observation."""
        if len(genotypes) != len(self.variants):
            raise CardError("diplotype matching requires one observation per marker")
        pairs = []
        for pair in self.diplotypes:
            left, right = pair.split("/")
            sequences = (self.haplotypes[left], self.haplotypes[right])
            if all(
                "".join(sorted((sequences[0][i], sequences[1][i]))) == genotype
                for i, genotype in enumerate(genotypes)
            ):
                pairs.append(pair)
        return tuple(pairs)

    @classmethod
    def parse(cls, raw: Any, where: str) -> Match:
        data = _mapping(raw, where)
        _reject_unknown(data, _MATCH_KEYS, where)

        raw_variants = _require(data, "variants", where)
        if not isinstance(raw_variants, Sequence) or isinstance(raw_variants, str):
            raise CardError(f"{where}.variants: expected a list")
        if not raw_variants:
            raise CardError(f"{where}.variants: a card must match at least one variant")
        variants = tuple(
            CardVariant.parse(v, f"{where}.variants[{i}]") for i, v in enumerate(raw_variants)
        )
        if len(variants) > 1:
            return cls._multi(data, variants, where)
        if "haplotypes" in data or "diplotypes" in data:
            raise CardError(f"{where}: haplotypes/diplotypes require multiple variants")
        strand = data.get("strand", "infer")
        if not isinstance(strand, str) or strand not in {"infer", "forward_only"}:
            raise CardError(f"{where}: strand must be infer or forward_only")

        raw_map = _mapping(_require(data, "genotypes", where), f"{where}.genotypes")
        expected = set(variants[0].genotypes)
        seen: dict[str, str] = {}
        for key, outcome in raw_map.items():
            genotype = "".join(sorted(str(key).strip().upper()))
            if genotype not in expected:
                raise CardError(
                    f"{where}.genotypes: {str(key)!r} is not constructible from alleles "
                    f"{'/'.join(variants[0].key.alleles)}. Expected one of "
                    f"{', '.join(sorted(expected))}."
                )
            if genotype in seen:
                raise CardError(
                    f"{where}.genotypes: {genotype!r} is mapped twice. Genotypes are sorted "
                    "before comparison, so 'AG' and 'GA' are the same key."
                )
            seen[genotype] = _outcome_name(outcome, f"{where}.genotypes.{genotype}")

        missing = sorted(expected - set(seen))
        if missing:
            raise CardError(
                f"{where}.genotypes: no outcome for {', '.join(missing)}. Every genotype "
                "the declared alleles can produce needs one: an unmapped genotype renders "
                "nothing, and a reader cannot tell that from 'the variant was not found'. "
                "If there is genuinely nothing to say, say that in an outcome."
            )

        return cls(variants=variants, genotypes=seen, forward_only=strand == "forward_only")

    @classmethod
    def _multi(
        cls, data: Mapping[str, Any], variants: tuple[CardVariant, ...], where: str
    ) -> Match:
        """Enumerate phase possibilities, never infer phase from common haplotypes.

        All possible haplotypes must be represented, including rare fourth alleles.
        This supports small SNP diplotypes, not PGx star alleles or structural variation.
        """
        if "genotypes" in data:
            raise CardError(
                f"{where}: multi-marker cards need haplotypes/diplotypes, not genotypes"
            )
        if "strand" in data:
            raise CardError(
                f"{where}: per-card strand policy is supported for scalar matching only"
            )
        if not 2 <= len(variants) <= 4:
            raise CardError(f"{where}: small SNP diplotypes support two to four markers")
        if len({v.key.locus for v in variants}) != len(variants):
            raise CardError(f"{where}: repeated marker position")
        if len({v.key.chrom for v in variants}) != 1:
            raise CardError(f"{where}: haplotypes must lie on one chromosome")
        if any(set(v.key.alleles) in ({"A", "T"}, {"C", "G"}) for v in variants):
            raise CardError(f"{where}: diplotypes require strand-unambiguous markers")
        if any(not v.key.chrom.is_autosome for v in variants):
            raise CardError(f"{where}: diploid SNP diplotypes require autosomal markers")
        if any(len(v.key.alleles) != 2 for v in variants):
            raise CardError(f"{where}: small SNP diplotypes require biallelic markers")
        expected = {"".join(p) for p in product(*(v.key.alleles for v in variants))}
        haplotypes: dict[str, str] = {}
        for raw_name, raw_sequence in _mapping(_require(data, "haplotypes", where), where).items():
            name = _outcome_name(raw_name, where)
            if not _ID_RE.fullmatch(name) or name in haplotypes:
                raise CardError(f"{where}: invalid or duplicate haplotype name")
            if not isinstance(raw_sequence, str) or raw_sequence not in expected:
                raise CardError(f"{where}: haplotype alleles must follow the declared marker order")
            haplotypes[name] = raw_sequence
        if set(haplotypes.values()) != expected or len(haplotypes) != len(expected):
            raise CardError(
                f"{where}: every possible haplotype needs one name, including rare ones"
            )
        expected_pairs = {
            "/".join(pair) for pair in combinations_with_replacement(sorted(haplotypes), 2)
        }
        diplotypes: dict[str, str] = {}
        for raw_pair, raw_outcome in _mapping(_require(data, "diplotypes", where), where).items():
            if not isinstance(raw_pair, str):
                raise CardError(f"{where}: diplotype keys must be named pairs")
            pair = "/".join(sorted(raw_pair.split("/")))
            if pair not in expected_pairs or pair in diplotypes:
                raise CardError(f"{where}: invalid or duplicate diplotype pair")
            diplotypes[pair] = _outcome_name(raw_outcome, where)
        if set(diplotypes) != expected_pairs:
            raise CardError(f"{where}: every diplotype needs an outcome")
        return cls(variants, {}, haplotypes, diplotypes)


# ---------------------------------------------------------------------------
# Carrier status (M11.5)
# ---------------------------------------------------------------------------

CARRIER_SECTIONS: Final[frozenset[Section]] = frozenset(
    {Section.REPRODUCTIVE, Section.PHYSICAL_HEALTH}
)
"""Where a carrier declaration may sit. Reproductive is its home; physical health holds a
recessive condition whose two-copy state is the self-relevant claim (HFE C282Y), so the
same card joins the carrier panel instead of being written twice."""

_CARRIER_KEYS: Final[frozenset[str]] = frozenset(
    {"condition", "inheritance", "variant", "pathogenic_allele", "clinvar", "typed_scope"}
)


class Inheritance(StrEnum):
    """How the condition a carrier card names is inherited.

    Autosomal recessive only. An X-linked carrier claim needs the M6.4 sex call and
    PAR-aware ploidy before a call can mean anything, and the X-linked conditions carrier
    screening names (fragile X, Duchenne, haemophilia A) are repeat expansions, deletions
    and inversions this array cannot type in any case. A value is added when a card needs
    it, with its own ploidy rule, rather than accepted now and honoured by nothing.
    """

    AUTOSOMAL_RECESSIVE = "autosomal_recessive"


class CarrierState(StrEnum):
    """How many copies of the declared pathogenic allele a matched call carries.

    Derived from the call and the declaration, never authored: a carrier card's outcome
    names are free text, so a state read from them would be only as right as the names.
    """

    NON_CARRIER = "non_carrier"
    CARRIER = "carrier"
    TWO_COPIES = "two_copies"

    @classmethod
    def of(cls, copies: int) -> CarrierState:
        return (cls.NON_CARRIER, cls.CARRIER, cls.TWO_COPIES)[copies]


@dataclass(frozen=True)
class CarrierDeclaration:
    """The recessive condition a single-marker card types, and how much of it (schema 7).

    This is what makes the carrier panel data rather than prose: M11.6's section-level
    statement reads the set of these, not the outcome text. ``typed_scope`` is the card's
    own statement of what it does not see -- the gene's other pathogenic variants -- and is
    rendered on the card face, because "no variant found" read without it is the false
    reassurance carrier screening from an array is known for.
    """

    condition: str
    inheritance: Inheritance
    variant: str
    """The typed allele as a reader knows it: HGVS plus the legacy name, if any."""
    pathogenic_allele: str
    """The forward-strand GRCh37 base that is pathogenic. One of the card's two alleles."""
    clinvar: int
    """ClinVar VariationID classifying that allele. Checked against the pinned release by
    the native reference test, not here: this module is offline."""
    typed_scope: str

    def copies(self, genotype: str) -> int:
        return genotype.count(self.pathogenic_allele)

    def state(self, genotype: str) -> CarrierState:
        return CarrierState.of(self.copies(genotype))

    def to_dict(self) -> dict[str, Any]:
        return {
            "condition": self.condition,
            "inheritance": self.inheritance.value,
            "variant": self.variant,
            "pathogenic_allele": self.pathogenic_allele,
            "clinvar": self.clinvar,
            "typed_scope": self.typed_scope,
        }

    @classmethod
    def parse(cls, raw: Any, where: str) -> CarrierDeclaration:
        data = _mapping(raw, where)
        _reject_unknown(data, _CARRIER_KEYS, where)
        text: dict[str, str] = {}
        for key in ("condition", "variant", "typed_scope"):
            value = _require(data, key, where)
            if not isinstance(value, str) or not value.strip():
                raise CardError(f"{where}.{key}: expected nonempty text")
            text[key] = value.strip()
        # Literal on purpose: the scope sentence is the same for every reader of this card.
        _check_template(text["typed_scope"], f"{where}.typed_scope", frozenset())
        inheritance_text = _require(data, "inheritance", where)
        try:
            inheritance = Inheritance(str(inheritance_text).strip().lower())
        except ValueError:
            raise CardError(
                f"{where}.inheritance: {inheritance_text!r} is not supported. Only "
                "autosomal_recessive is; an X-linked carrier claim needs sex-aware ploidy "
                "that no carrier card implements."
            ) from None
        allele = _require(data, "pathogenic_allele", where)
        if not isinstance(allele, str) or not re.fullmatch(r"[ACGT]", allele.strip().upper()):
            raise CardError(f"{where}.pathogenic_allele: expected one base A/C/G/T")
        clinvar = _require(data, "clinvar", where)
        if isinstance(clinvar, bool) or not isinstance(clinvar, int) or clinvar <= 0:
            raise CardError(f"{where}.clinvar: expected a positive ClinVar VariationID")
        return cls(
            condition=text["condition"],
            inheritance=inheritance,
            variant=text["variant"],
            pathogenic_allele=allele.strip().upper(),
            clinvar=clinvar,
            typed_scope=text["typed_scope"],
        )

    def check(self, match: Match, outcomes: Mapping[str, Outcome], where: str) -> None:
        """Bind the declaration to the genotype map it describes.

        Each copy count must have exactly one outcome, and the three counts three different
        outcomes, so the derived state always names one outcome. Outcome names are free
        text, so this cannot see a map that sends the heterozygote to the no-copy *prose*;
        the committed cards' direction is bound by ``tests/engine/test_carrier.py``, which
        reads each outcome's face against the state the call derives.
        """
        if len(match.variants) != 1:
            raise CardError(f"{where}: a carrier declaration types exactly one marker")
        key = match.variant.key
        if not key.chrom.is_autosome:
            raise CardError(f"{where}: autosomal_recessive requires an autosomal marker")
        if len(key.alleles) != 2 or self.pathogenic_allele not in key.alleles:
            raise CardError(
                f"{where}: pathogenic_allele must be one of the marker's two declared alleles"
            )
        if not match.forward_only:
            raise CardError(
                f"{where}: carrier cards require strand: forward_only. A complemented "
                "reading at a multiallelic site can turn another alternate into a carrier "
                "claim, and the vendor reports the forward strand."
            )
        by_copies: dict[int, set[str]] = {}
        for genotype, outcome in match.genotypes.items():
            by_copies.setdefault(self.copies(genotype), set()).add(outcome)
        names = [by_copies.get(n, set()) for n in (0, 1, 2)]
        if any(len(group) != 1 for group in names) or len(set().union(*names)) != 3:
            raise CardError(
                f"{where}: zero, one and two copies of {self.pathogenic_allele} must each map "
                "to their own outcome"
            )
        missing = sorted(name for name, outcome in outcomes.items() if outcome.risk_context is None)
        if missing:
            raise CardError(
                f"{where}: carrier outcomes state carrier frequency and couple-level risk, "
                f"so {', '.join(missing)} requires risk_context"
            )


# ---------------------------------------------------------------------------
# Polygenic cards (M9.6)
# ---------------------------------------------------------------------------

_PGS_ID_RE: Final[re.Pattern[str]] = re.compile(r"^(?:PGS[0-9]{6}|PUB_[A-Z0-9]+(?:_[A-Z0-9]+)+)$")
COMPUTATION_SECTIONS: Final[dict[str, Section]] = {
    "long_roh": Section.GENOME_STRUCTURE,
    "neanderthal_f4": Section.GENOME_STRUCTURE,
    "denisovan_f4": Section.GENOME_STRUCTURE,
    "sex_chromosome_profile": Section.GENOME_STRUCTURE,
    "clinvar_coverage": Section.PHYSICAL_HEALTH,
    "carrier_screening_scope": Section.REPRODUCTIVE,
}
"""Every computed measurement and its one section, for authored and saved cards alike."""
_DECILE_KEYS: Final[frozenset[str]] = frozenset(
    {"measure", "population", "sample_size", "source", "base_rate", "rates", "context"}
)
POLYGENIC_SECTIONS: Final[frozenset[Section]] = frozenset(
    {
        Section.PHYSICAL_HEALTH,
        Section.MENTAL_HEALTH,
        Section.PSYCHOMETRICS,
        Section.TRAITS,
        Section.NUTRITION,
        Section.SUBSTANCE_USE,
        Section.SLEEP_CIRCADIAN,
        Section.FITNESS,
        Section.REPRODUCTIVE,
    }
)
"""Where a polygenic score can be a finding. Not ancestry, genome structure,
pharmacogenomics or immunogenetics, whose claims are not polygenic sums.

Reproductive joined at schema 9 (M11.7) for reproductive timing and sex hormones. Its carrier
claims are still not polygenic sums: an interpretation card there must declare ``carrier``,
and a carrier card must match one marker."""


@dataclass(frozen=True)
class PgsDeclaration:
    """Which public score a polygenic card evaluates, and which manifest entry fetches it.

    The source is named rather than inferred from the ID so the scoring file is located and
    lock-verified like every other reference; the metadata CSV still decides its licence
    (AGENTS.md 4.8).
    """

    pgs_id: str
    source: str

    @classmethod
    def parse(cls, raw: Any, where: str) -> PgsDeclaration:
        data = _mapping(raw, where)
        _reject_unknown(data, frozenset({"id", "source"}), where)
        pgs_id = str(_require(data, "id", where)).strip()
        source = str(_require(data, "source", where)).strip()
        if not _PGS_ID_RE.fullmatch(pgs_id):
            raise CardError(
                f"{where}: id must be a PGS Catalog score ID such as PGS000001 "
                "or a published score ID such as PUB_CODD2021_LTL_195"
            )
        if not _ID_RE.fullmatch(source):
            raise CardError(f"{where}: source must name a reference manifest entry id")
        return cls(pgs_id, source)


@dataclass(frozen=True)
class DecileOutcomes:
    """Absolute outcome rates by score decile, from one cited study (AGENTS.md 4.5).

    ``rates[i]`` is the outcome rate in the (i+1)th decile of that study's score
    distribution; ``base_rate`` is the same measure across the whole study. Both are
    proportions. A relative effect without these is "top decile" with no base rate beside
    it, which 4.5 calls meaningless.
    """

    measure: str
    population: str
    sample_size: int
    source: str
    base_rate: float
    rates: tuple[float, ...]
    context: str | None = None

    @classmethod
    def parse(cls, raw: Any, where: str, citations: tuple[Citation, ...]) -> DecileOutcomes:
        data = _mapping(raw, where)
        _reject_unknown(data, _DECILE_KEYS, where)
        text: dict[str, str] = {}
        for key in ("measure", "population", "source"):
            value = _require(data, key, where)
            if not isinstance(value, str) or not value.strip():
                raise CardError(f"{where}: {key} must be nonempty text")
            text[key] = value.strip()
        if text["source"] not in {c.id for c in citations}:
            raise CardError(
                f"{where}: source {text['source']!r} must be the id of one of this card's "
                "citations, so the rates can be checked against the paper they came from."
            )
        size = _require(data, "sample_size", where)
        if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
            raise CardError(f"{where}: sample_size must be a positive integer")
        base = _number(_require(data, "base_rate", where), where, "base_rate")
        raw_rates = _require(data, "rates", where)
        if not isinstance(raw_rates, list) or len(raw_rates) != 10:
            raise CardError(f"{where}: rates must list exactly ten deciles, lowest first")
        rates = tuple(_number(r, f"{where}.rates[{i}]", "rate") for i, r in enumerate(raw_rates))
        if any(not 0.0 <= value <= 1.0 for value in (base, *rates)):
            raise CardError(
                f"{where}: rates and base_rate are proportions in [0, 1]; a percentage "
                "written as 12 rather than 0.12 is the usual cause."
            )
        context = data.get("context")
        if context is not None and (not isinstance(context, str) or not context.strip()):
            raise CardError(f"{where}: context must be nonempty text when present")
        return cls(
            measure=text["measure"],
            population=text["population"],
            sample_size=size,
            source=text["source"],
            base_rate=base,
            rates=rates,
            context=None if context is None else context.strip(),
        )


# ---------------------------------------------------------------------------
# HLA-linked cards (M11.4)
# ---------------------------------------------------------------------------

HLA_SECTIONS: Final[frozenset[Section]] = frozenset(
    {Section.IMMUNOGENETICS, Section.PHARMACOGENOMICS}
)
"""Where an HLA card may sit. Pharmacogenomics cards bind a frozen CPIC lookup."""

HLA_PHASES: Final[frozenset[str]] = frozenset({"heterodimer", "genotype"})
"""Why phase does not change a multi-locus claim. ``heterodimer``: the claim is about an
alpha/beta molecule, which forms whether its chains are encoded in cis or in trans.
``genotype``: the cited estimate is defined by unphased allele content at those loci. A
claim that needs cis phase has no value here, because HIBAG calls each locus separately and
unphased: it is not determinable from these calls, so it cannot be authored."""

HLA_NONE: Final[str] = "none"
"""The state in which no alternative is carried."""

_HLA_PATTERN_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9]{2,3}(?::[0-9]{2,3}[A-Z]?)?$")


def hla_pattern_matches(pattern: str, allele: str) -> bool:
    """A two-field pattern is one allele; a one-field pattern is its group's expressed alleles.

    A null allele (suffix ``N``) is not expressed, so it carries no antigen or heterodimer of
    its group, and a group claim such as B27 must not count it. A card that needs a null
    allele names it as a two-field pattern.
    """
    if ":" in pattern:
        return allele == pattern
    return allele.split(":", 1)[0] == pattern and not allele.endswith("N")


@dataclass(frozen=True)
class HlaTerm:
    """One locus and the alleles that satisfy it."""

    locus: str
    alleles: tuple[str, ...]

    @classmethod
    def parse(cls, raw: Any, where: str) -> HlaTerm:
        from genetics.hla.models import LOCI

        data = _mapping(raw, where)
        _reject_unknown(data, frozenset({"locus", "alleles"}), where)
        locus = _require(data, "locus", where)
        if locus not in LOCI:
            raise CardError(f"{where}: locus must be one of {', '.join(LOCI)}")
        raw_alleles = _require(data, "alleles", where)
        if not isinstance(raw_alleles, list) or any(not isinstance(a, str) for a in raw_alleles):
            raise CardError(
                f"{where}.alleles: quote every allele; unquoted, YAML 1.1 reads 57:01 as a "
                "base-60 integer and 05 as the number 5"
            )
        alleles = _string_list(raw_alleles, f"{where}.alleles")
        if not alleles or len(set(alleles)) != len(alleles):
            raise CardError(f"{where}: alleles must be a nonempty list without repeats")
        for allele in alleles:
            if not _HLA_PATTERN_RE.fullmatch(allele):
                raise CardError(
                    f"{where}: {allele!r} is not a two-field allele such as '57:01' or a "
                    "one-field group such as '27'; the classifier calls two fields"
                )
        return cls(locus=str(locus), alleles=alleles)


@dataclass(frozen=True)
class HlaAlternative:
    """Alleles that must all be carried, each met by a different allele of its locus."""

    name: str
    terms: tuple[HlaTerm, ...]

    @property
    def loci(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(t.locus for t in self.terms))

    @classmethod
    def parse(cls, raw: Any, where: str) -> HlaAlternative:
        data = _mapping(raw, where)
        _reject_unknown(data, frozenset({"name", "all_of"}), where)
        name = _require(data, "name", where)
        if not isinstance(name, str) or not name.strip() or name != name.strip():
            raise CardError(f"{where}: name must be nonempty text without outer spaces")
        if name == HLA_NONE:
            raise CardError(f"{where}: {HLA_NONE!r} names the state where nothing is carried")
        raw_terms = _require(data, "all_of", where)
        if not isinstance(raw_terms, list) or not 1 <= len(raw_terms) <= 6:
            raise CardError(f"{where}.all_of: expected one to six locus terms")
        terms = tuple(
            HlaTerm.parse(term, f"{where}.all_of[{i}]") for i, term in enumerate(raw_terms)
        )
        for locus in {t.locus for t in terms}:
            if sum(t.locus == locus for t in terms) > 2:
                raise CardError(
                    f"{where}: HLA-{locus} is named more than twice; a diploid locus has "
                    "two alleles to meet its terms"
                )
        return cls(name=name, terms=terms)


@dataclass(frozen=True)
class HlaCpic:
    """The frozen CPIC lookup a pharmacogenomics HLA card's carrier state selects."""

    gene: str
    allele: str

    def lookup(self, carried: bool) -> str:
        return f"{self.allele} {'positive' if carried else 'negative'}"


@dataclass(frozen=True)
class HlaSelector:
    """Ordered alternatives; the first one carried selects the state, else ``none``."""

    alternatives: tuple[HlaAlternative, ...]
    states: Mapping[str, str]
    phase: str | None = None
    cpic: HlaCpic | None = None

    @property
    def loci(self) -> tuple[str, ...]:
        from genetics.hla.models import LOCI

        named = {locus for alt in self.alternatives for locus in alt.loci}
        return tuple(locus for locus in LOCI if locus in named)

    @classmethod
    def parse(cls, raw: Any, where: str, section: Section) -> HlaSelector:
        data = _mapping(raw, where)
        _reject_unknown(data, frozenset({"alternatives", "states", "phase", "cpic"}), where)
        raw_alternatives = _require(data, "alternatives", where)
        if not isinstance(raw_alternatives, list) or not 1 <= len(raw_alternatives) <= 6:
            raise CardError(f"{where}.alternatives: expected one to six alternatives")
        alternatives = tuple(
            HlaAlternative.parse(alt, f"{where}.alternatives[{i}]")
            for i, alt in enumerate(raw_alternatives)
        )
        names = [alt.name for alt in alternatives]
        if len(set(names)) != len(names):
            raise CardError(f"{where}.alternatives: names must be unique")
        multi_locus = any(len(alt.loci) > 1 for alt in alternatives)
        phase = data.get("phase")
        if multi_locus and phase not in HLA_PHASES:
            raise CardError(
                f"{where}.phase: an alternative spans loci, so declare why unphased calls "
                f"suffice ({', '.join(sorted(HLA_PHASES))}). HIBAG does not phase loci, and a "
                "claim that needs cis phase cannot be evaluated from its calls."
            )
        if not multi_locus and phase is not None:
            raise CardError(f"{where}.phase: only an alternative spanning loci declares phase")
        raw_states = _mapping(_require(data, "states", where), f"{where}.states")
        states: dict[str, str] = {}
        for key, value in raw_states.items():
            if not isinstance(key, str):
                raise CardError(f"{where}.states: keys must be alternative names")
            states[key] = _outcome_name(value, f"{where}.states")
        if set(states) != {*names, HLA_NONE}:
            raise CardError(
                f"{where}.states: map every alternative and {HLA_NONE!r} to an outcome, "
                "including the state where nothing is carried"
            )
        cpic = None
        raw_cpic = data.get("cpic")
        if (raw_cpic is not None) != (section is Section.PHARMACOGENOMICS):
            raise CardError(
                f"{where}.cpic: a pharmacogenomics HLA card binds its frozen CPIC lookup, and "
                "no other section's card may"
            )
        if raw_cpic is not None:
            cpic_data = _mapping(raw_cpic, f"{where}.cpic")
            _reject_unknown(cpic_data, frozenset({"gene", "allele"}), f"{where}.cpic")
            gene = _require(cpic_data, "gene", f"{where}.cpic")
            allele = _require(cpic_data, "allele", f"{where}.cpic")
            only = alternatives[0].terms[0]
            if (
                len(alternatives) != 1
                or len(alternatives[0].terms) != 1
                or len(only.alleles) != 1
                or ":" not in only.alleles[0]
                or gene != f"HLA-{only.locus}"
                or allele != f"*{only.alleles[0]}"
                or states[names[0]] == states[HLA_NONE]
            ):
                raise CardError(
                    f"{where}.cpic: a CPIC-bound card is one two-field allele at one locus, "
                    "named as CPIC names it (gene HLA-B, allele '*57:01'), with distinct "
                    "carrier and none outcomes"
                )
            cpic = HlaCpic(gene=str(gene), allele=str(allele))
        return cls(alternatives=alternatives, states=states, phase=phase, cpic=cpic)

    def to_dict(self) -> dict[str, Any]:
        """The authored form, which :meth:`parse` reads back to an equal selector."""
        return {
            "alternatives": [
                {
                    "name": alt.name,
                    "all_of": [{"locus": t.locus, "alleles": list(t.alleles)} for t in alt.terms],
                }
                for alt in self.alternatives
            ],
            "states": dict(self.states),
            **({} if self.phase is None else {"phase": self.phase}),
            **(
                {}
                if self.cpic is None
                else {"cpic": {"gene": self.cpic.gene, "allele": self.cpic.allele}}
            ),
        }
