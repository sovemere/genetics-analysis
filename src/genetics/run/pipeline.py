"""One analysis engine: ingest/QC, ancestry, default-on imputation, cards and save.

Ancestry runs before imputation and any finding assembly. M8.4 executes the shared
full-panel stage unless the caller explicitly supplies no_impute=True. Failures are
reported; there is no automatic direct-overlap fallback. Analysis writes private job
caches, while save() publishes the immutable run bundle.

Card matching uses original calls plus exact biallelic imputed SNVs for absent or
no-call loci, retaining native dosage quality. ClinVar, coverage and genome-structure
modules continue to consume the original array. Execution mode is separate from call_source:
an enabled run does not make an original observed call an imputed observation.
Missing allele frequencies remain unknown. Study-to-sample ancestry portability is computed
for PGS results (M9.5) and polygenic cards are scored here (M9.6). M9.13 shares the
run's 1000 Genomes placement with selected-outcome variant evidence before imputation.
M11.3 selects the HLA classifier from the same two placements once both exist, and M11.4
cards read its frozen calls with the PGx record's CPIC rows.

An imputed run reads its dose stream once, at every locus card inputs, polygenic scores and
PGx calls read. A resumable run saves that read and its other long parts as they finish
(:mod:`genetics.run.parts`), so an interrupted run of the same export picks up after them.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, ClassVar

from genetics.ancestry.context import AncestryContext, AncestryStage, infer_ancestry
from genetics.engine.cards import CardKind, KnowledgePack
from genetics.engine.carrier_scope import SOURCE as CARRIER_SCOPE_SOURCE
from genetics.engine.carrier_scope import assemble_scope_card
from genetics.engine.confidence import CallSource, ConfidenceTier
from genetics.engine.evidence import (
    AssembledCard,
    ObservationEvidence,
    PopulationFrequency,
    assemble_pack,
)
from genetics.engine.matcher import (
    MatchResult,
    MatchStatus,
    Strand,
    complement,
    match_pack,
    summarise,
)
from genetics.health.clinvar import ClinVarLookup, lookup_default
from genetics.health.coverage import assemble_coverage_card
from genetics.health.frequencies import calibrate, default_index, select_frequencies
from genetics.health.gnomad_coverage import default_coverage_index
from genetics.health.panel_frequencies import lookup as panel_lookup
from genetics.health.panel_frequencies import select_panel_frequencies
from genetics.health.secondary import default_reference, surface
from genetics.hla.calling import HLAStage
from genetics.imputation import ImputationResult, impute
from genetics.imputation.context import ImputationContext
from genetics.imputation.observations import card_input, mark_imputed
from genetics.imputation.quality import ImputationEvidence
from genetics.imputation.target import ImputationError
from genetics.ingest import IngestResult, SourceInfo, ingest
from genetics.ingest.keys import LocusKey
from genetics.ingest.schema import Chrom
from genetics.pgs.engine import DosageIndex, index_dosages
from genetics.pgs.runner import PolygenicStage
from genetics.pgx.calling import CallingStage
from genetics.privacy import NoGenotypeRepr
from genetics.qc.report import InferredSex, QCReport
from genetics.qc.sex_regions import PAR_GRCH37
from genetics.run import checks
from genetics.run.bundle import write_bundle
from genetics.run.parts import RunParts, contract
from genetics.structure.archaic import infer_archaic_cards
from genetics.structure.interpretation import infer_roh_cards
from genetics.structure.sex_chromosomes import infer_sex_chromosome_cards

__all__ = ["Analysis", "analyse", "save"]


@dataclass(frozen=True)
class Analysis(NoGenotypeRepr):
    """One completed analysis, before it is saved.

    Separate from :func:`save` so that a caller can run the pipeline and inspect the result
    without writing to the store -- which is what the offline test and any future
    ``--dry-run`` need, and what a test asserting on card content should not have to create
    a directory to do.

    Inherits the genotype-safe ``__repr__``: ``cards`` carry genotypes, and the default
    dataclass repr would print them into any traceback that happened to carry this object.
    """

    _repr_fields: ClassVar[tuple[str, ...]] = ("vendor", "n_cards")

    source: SourceInfo
    qc: QCReport
    pack: KnowledgePack
    matches: tuple[MatchResult, ...]
    cards: tuple[AssembledCard, ...]
    ancestry: AncestryContext
    clinvar: ClinVarLookup
    imputation: ImputationContext
    imputation_result: ImputationResult | None = None
    polygenic: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    """Private M9 score records by polygenic card id, saved as ``pgs.run.json``."""
    hla: Mapping[str, Any] | None = None
    pgx: Mapping[str, Any] | None = None
    parts: RunParts | None = None
    """A resumable run's saved parts, removed once :func:`save` has written the bundle."""

    @property
    def vendor(self) -> str:
        return self.source.vendor

    @property
    def n_cards(self) -> int:
        return len(self.cards)

    @property
    def status_counts(self) -> dict[MatchStatus, int]:
        """Cards per match status, including the zeros.

        Zeros are kept because this is what the CLI and the M4.5 QC banner render, and a
        status that vanishes when it is empty makes "nothing was strand-ambiguous" look
        identical to "strand ambiguity is not checked".
        """
        return summarise(self.matches)

    @property
    def tier_counts(self) -> dict[ConfidenceTier, int]:
        """Matched cards per confidence tier, including the zeros.

        Only matched cards have a tier at all; the rest are counted by
        :attr:`status_counts`, and adding them here as a sixth pseudo-tier would put "not
        on the array" on the same axis as "well established".
        """
        counts = dict.fromkeys(ConfidenceTier, 0)
        for card in self.cards:
            if card.confidence is not None:
                counts[card.confidence.tier] += 1
            elif card.computation is not None:
                tier = card.computation["reliability"]["tier"]
                if tier is not None:
                    counts[ConfidenceTier(tier)] += 1
        return counts

    @property
    def with_interpretation(self) -> int:
        return sum(1 for card in self.cards if card.has_interpretation)


UNRESOLVED_X_PLOIDY_CAVEAT = (
    "Sex could not be inferred from this export, so whether this X-chromosome locus carries "
    "one copy or two is unresolved. A call that reads as two copies of one allele may be a "
    "single copy, and the finding would then describe one allele, not two."
)
"""Added to a homozygous-looking non-PAR X call when the sex is ambiguous (M15.5, scope 1 C2).

Under ``AMBIGUOUS`` the X stays diploid-called, as for a female (``qc.metrics``), so the
matcher cannot tell the two apart; a hemizygous male call written doubled would then read as
a homozygote. PGx G6PD and polygenic scoring already treat an ambiguous X as unresolved; an
interpretation card now says so too. A heterozygous call needs no caveat: it shows two copies.
"""


def flag_unresolved_x_ploidy(
    pack: KnowledgePack, matches: tuple[MatchResult, ...], sex: InferredSex
) -> tuple[MatchResult, ...]:
    """Attach :data:`UNRESOLVED_X_PLOIDY_CAVEAT` where it applies; change nothing else."""
    if sex is not InferredSex.AMBIGUOUS:
        return matches

    def unresolved(chrom: Chrom, position: int, match: MatchResult) -> bool:
        genotype = match.observed_genotype or match.genotype
        return (
            chrom is Chrom.X
            and not any(start <= position <= end for start, end in PAR_GRCH37["X"])
            and match.status is MatchStatus.MATCHED
            and genotype is not None
            and len(set(genotype)) == 1
        )

    def flagged(match: MatchResult) -> MatchResult:
        return replace(match, caveats=(*match.caveats, UNRESOLVED_X_PLOIDY_CAVEAT))

    result = []
    for card, match in zip(pack.cards, matches, strict=True):
        if card.match is not None and match.markers:
            match = replace(
                match,
                markers=tuple(
                    flagged(marker)
                    if unresolved(variant.key.chrom, variant.key.pos_grch37, marker)
                    else marker
                    for marker, variant in zip(match.markers, card.match.variants, strict=True)
                ),
            )
        elif card.match is not None and unresolved(
            card.match.variant.key.chrom, card.match.variant.key.pos_grch37, match
        ):
            match = flagged(match)
        result.append(match)
    return tuple(result)


def _covered_card_refs(
    pack: KnowledgePack,
    clinvar: ClinVarLookup,
    covered_loci: frozenset[tuple[str, int]],
) -> dict[tuple[str, int], str]:
    """Unambiguous GRCh37 reference bases at well-covered autosomal exome card loci (review B4).

    Never guesses REF from a sorted allele pair: uses ClinVar's recorded GRCh37 ``ref`` when
    all records at a locus agree on one single base, or a carrier card's non-pathogenic
    forward-strand allele when consistent with ClinVar.
    """
    autosomes = {c.value for c in Chrom if c.is_autosome}
    clinvar_refs: dict[tuple[str, int], set[str]] = {}
    for locus in clinvar.loci:
        key = (locus["chrom"], locus["pos_grch37"])
        if key not in covered_loci or locus["chrom"] not in autosomes:
            continue
        for entry in locus["records"]:
            ref = entry.get("ref")
            if isinstance(ref, str) and len(ref) == 1 and ref in "ACGT":
                clinvar_refs.setdefault(key, set()).add(ref)
    refs: dict[tuple[str, int], str] = {
        key: next(iter(bases)) for key, bases in clinvar_refs.items() if len(bases) == 1
    }
    for card in pack.cards:
        if card.carrier is None or card.match is None:
            continue
        variant = card.match.variant.key
        key = (variant.chrom.value, variant.pos_grch37)
        if key not in covered_loci or not variant.chrom.is_autosome or len(variant.alleles) != 2:
            continue
        non_pathogenic = next(
            (a for a in variant.alleles if a != card.carrier.pathogenic_allele), None
        )
        if non_pathogenic is None or non_pathogenic not in "ACGT":
            continue
        if key in refs and refs[key] != non_pathogenic:
            refs.pop(key)
        elif key not in clinvar_refs:
            refs[key] = non_pathogenic
    return refs


def observations(
    pack: KnowledgePack,
    matches: tuple[MatchResult, ...] = (),
    frequency_records: dict[tuple[str, int], list[dict[str, Any]]] | None = None,
    imputed: dict[tuple[str, int], ImputationEvidence] | None = None,
    ancestry_context: Mapping[str, Any] | None = None,
    panel_records: dict[tuple[str, int], list[dict[str, Any]]] | None = None,
    covered_refs: Mapping[tuple[str, int], str] | None = None,
) -> dict[str, ObservationEvidence]:
    """One observation per interpretation card. See this module's docstring for why.

    A card's frequency comes from gnomAD's exomes; where a locus is absent from the exome
    sites VCF at a well-covered autosomal exome site with a known GRCh37 reference base
    (``covered_refs``, review B4), confirmed ``AC = 0`` prices the alternate SNV at ``0.0``
    and the reference base at ``1.0``; otherwise it falls back to the 1000 Genomes counts in
    ``panel_records`` under a rule that cannot price an ultra-rare allele
    (:mod:`genetics.health.panel_frequencies`, M15.5).

    Computed and impossibility cards are excluded rather than given an empty observation:
    ``assemble_card`` refuses one outright, on the grounds that a card that is not
    determinable by construction cannot carry genotype-derived runtime evidence. Keyed by
    card id because ``assemble_pack`` rejects a key naming a card the pack does not have,
    which is the check that catches this function drifting out of step with the pack.
    """
    by_id = {match.card_id: match for match in matches}

    def priced(
        locus: tuple[str, int], alleles: set[str], called: set[str]
    ) -> tuple[PopulationFrequency, ...]:
        found = select_frequencies(
            (frequency_records or {}).get(locus, []),
            alleles=alleles,
            called=called,
            covered_ref=(covered_refs or {}).get(locus),
        )
        if found:
            return found
        return select_panel_frequencies(
            (panel_records or {}).get(locus, []), alleles=alleles, called=called
        )

    def observed(
        locus: tuple[str, int], frequencies: tuple[PopulationFrequency, ...]
    ) -> ObservationEvidence:
        detail = (imputed or {}).get(locus)
        return ObservationEvidence(
            call_source=CallSource.DIRECT if detail is None else CallSource.IMPUTED,
            frequencies=frequencies,
            imputation_quality=None if detail is None else detail.card_quality,
            imputation=detail,
            ancestry_context=ancestry_context,
        )

    result: dict[str, ObservationEvidence] = {}
    for card in pack.cards:
        if card.kind is not CardKind.INTERPRETATION:
            continue
        assert card.match is not None
        match = by_id.get(card.id)
        if len(card.match.variants) > 1:
            marker_observations = []
            for i, card_variant in enumerate(card.match.variants):
                marker = match.markers[i] if match is not None else None
                called = set(marker.genotype or "") if marker is not None else set()
                frequencies = (
                    priced(
                        (card_variant.key.chrom.value, card_variant.key.pos_grch37),
                        set(card_variant.key.alleles),
                        called,
                    )
                    if marker is not None and marker.status is MatchStatus.MATCHED
                    else ()
                )
                marker_observations.append(
                    observed(
                        (card_variant.key.chrom.value, card_variant.key.pos_grch37), frequencies
                    )
                )
            result[card.id] = ObservationEvidence(
                call_source=CallSource.DIRECT,
                markers=tuple(marker_observations),
                ancestry_context=ancestry_context,
            )
            continue
        variant = card.match.variant.key
        if match is None or match.status is not MatchStatus.MATCHED:
            result[card.id] = observed((variant.chrom.value, variant.pos_grch37), ())
            continue
        called = set(match.genotype or match.observed_genotype or "")
        if match.strand is Strand.AMBIGUOUS:
            called.update(complement(match.observed_genotype or ""))
        locus = (variant.chrom.value, variant.pos_grch37)
        result[card.id] = observed(locus, priced(locus, set(variant.alleles), called))
    return result


def analyse(
    input_path: Path,
    *,
    knowledge_dir: Path | None = None,
    ancestry: AncestryStage | None = None,
    progress: Callable[[str], None] | None = None,
    no_impute: bool = False,
    polygenic: PolygenicStage | None = None,
    pgx: CallingStage | None = None,
    hla: HLAStage | None = None,
    resumable: bool = False,
    restart: bool = False,
) -> Analysis:
    """Parse, QC, infer ancestry, impute by default, then evaluate quality-aware cards.

    Writes no run bundle.

    ``resumable`` saves the run's long parts as they finish and reuses those an interrupted
    run of the same export saved (:mod:`genetics.run.parts`); ``restart`` discards them
    first. The parts' contract names the default stages' inputs and the HLA request, so a
    caller replacing a stage must not share parts between differently built stages.

    ``ancestry`` replaces the default stage, :func:`~genetics.ancestry.context.
    infer_ancestry`. ``progress`` is handed to that default and receives one line per slow
    step, since the first run on a new chip builds a reference PCA and that takes minutes; a
    replacement stage reports progress however it likes.

    Raises whatever the stages raise -- ``IngestError``, ``AnchorError``, ``AncestryError``,
    ``CardError``, ``EvidenceAssemblyError`` -- unwrapped. A pipeline-specific exception type
    here would hide which stage failed behind one name, and the CLI has to tell a bad export
    from a bad knowledge pack to say anything useful about either.
    """
    # The pack loads first, though nothing about the data requires it: `KnowledgePack.load`
    # parses a few YAML files, while `ingest` parses 677,000 rows. With the other order a
    # typo in a card file is reported after a full parse of somebody's genome, which is the
    # slowest possible way to learn about the cheapest possible mistake -- and card
    # authoring is exactly when that mistake gets made.
    if type(no_impute) is not bool:
        raise ImputationError("no_impute must be an explicit boolean.")
    pack = KnowledgePack.load(knowledge_dir)
    # Polygenic scoring files, licences and the 1000 Genomes extraction are public; verify
    # them before the export is read, so a tampered reference fails before a genome is.
    polygenic_stage = polygenic if polygenic is not None else PolygenicStage()
    polygenic_stage.prepare(pack, progress)
    pgx_stage = pgx if pgx is not None else CallingStage()
    pgx_stage.prepare()
    hla_stage = hla if hla is not None else HLAStage()
    hla_stage.prepare(progress)
    result: IngestResult = ingest(input_path)
    if type(resumable) is not bool or type(restart) is not bool:
        raise ImputationError("resumable and restart must be explicit booleans.")
    parts = (
        RunParts.open(
            contract(
                input_path,
                pack=pack,
                no_impute=no_impute,
                options={"hla_population": hla_stage.population, "hla_opt_in": hla_stage.opt_in},
            ),
            restart=restart,
            progress=progress,
        )
        if resumable
        else None
    )
    if ancestry is None:
        context = infer_ancestry(result.table, result.qc, progress=progress)
    else:
        context = ancestry(result.table, result.qc)
    from genetics.ancestry.card_match import sample_context

    placement = polygenic_stage.place(result.table, progress)
    context = replace(context, reference_population=placement)
    # M11.3: the HLA classifier is chosen from both persisted placements, never guessed.
    hla_stage.select(context.to_dict(), progress)
    card_ancestry = sample_context(placement.to_dict(), context.population.to_dict())
    imputation_result = None
    if no_impute:
        imputation_context = ImputationContext.disabled()
        if progress:
            progress("Imputation disabled by explicit --no-impute request")
    else:
        imputation_result = (
            None if parts is None else parts.imputation(result.table, result.qc.sex.inferred.value)
        )
        if imputation_result is None:
            imputation_result = impute(result.table, sex=result.qc.sex.inferred, progress=progress)
            if parts is not None:
                parts.save_imputation(imputation_result)
        if imputation_result.original is not result.table:
            raise ImputationError("Imputation returned observations for a different target.")
        imputation_context = ImputationContext.enabled(
            imputation_result.summary(), quality_aware=True
        )
    doses = (
        None
        if imputation_result is None
        else _read_doses(imputation_result, pack, polygenic_stage, pgx_stage, parts, progress)
    )
    matching_table, imputed = (
        (result.table, {})
        if imputation_result is None
        else card_input(
            pack,
            imputation_result,
            sex=result.qc.sex.inferred,
            dosages=None if doses is None else doses.iter_records(),
        )
    )
    matches = match_pack(
        pack,
        matching_table,
        reference_forward_loci=frozenset(LocusKey(Chrom(c), p) for c, p in imputed),
    )
    updated = []
    for card, match in zip(pack.cards, matches, strict=True):
        if card.match is not None:
            if match.markers:
                match = replace(
                    match,
                    markers=tuple(
                        mark_imputed(marker)
                        if (variant.key.chrom.value, variant.key.pos_grch37) in imputed
                        else marker
                        for marker, variant in zip(match.markers, card.match.variants, strict=True)
                    ),
                )
            elif (card.match.variant.key.chrom.value, card.match.variant.key.pos_grch37) in imputed:
                match = mark_imputed(match)
        updated.append(match)
    matches = flag_unresolved_x_ploidy(pack, tuple(updated), result.qc.sex.inferred)
    clinvar = lookup_default(result.table, progress=progress)
    frequency_index = default_index(progress=progress)
    coverage_index = default_coverage_index(progress=progress)
    loci = {(locus["chrom"], locus["pos_grch37"]) for locus in clinvar.loci}
    loci.update(
        (v.key.chrom.value, v.key.pos_grch37)
        for c in pack.cards
        if c.match is not None
        for v in c.match.variants
    )
    if pgx_stage.catalog is not None:
        from genetics.pgx.calling import loci as pgx_loci

        loci.update(pgx_loci(pgx_stage.catalog))
    frequency_records = frequency_index.lookup(loci) if frequency_index else {}
    covered_loci = (
        coverage_index.lookup(loci)
        if frequency_index is not None and coverage_index is not None
        else None
    )
    clinvar = calibrate(
        clinvar,
        index=frequency_index,
        records=frequency_records,
        coverage_index=coverage_index if covered_loci is not None else None,
        covered_loci=covered_loci,
    )
    clinvar = surface(clinvar, default_reference())
    covered_refs = _covered_card_refs(pack, clinvar, covered_loci) if covered_loci else {}
    panel_records = panel_lookup(
        {
            (v.key.chrom.value, v.key.pos_grch37)
            for c in pack.cards
            if c.kind is CardKind.INTERPRETATION and c.match is not None
            for v in c.match.variants
        },
        progress=progress,
    )
    cards = assemble_pack(
        pack,
        matches,
        observations(
            pack,
            matches,
            frequency_records,
            imputed,
            card_ancestry,
            panel_records,
            covered_refs,
        ),
    )
    cards = tuple(
        assemble_coverage_card(c.card, clinvar.coverage)
        if c.card.computation == "clinvar_coverage"
        else c
        for c in cards
    )
    # M11.6: counted from the carrier cards just assembled, whichever section they are in.
    assembled = cards
    cards = tuple(
        assemble_scope_card(c.card, assembled) if c.card.computation == CARRIER_SCOPE_SOURCE else c
        for c in assembled
    )
    cards = infer_roh_cards(cards, result.table, progress=progress)
    cards = infer_archaic_cards(cards, result.table, progress=progress)
    cards = infer_sex_chromosome_cards(cards, result.table)
    polygenic_cards, polygenic_records = polygenic_stage.score(
        table=result.table,
        sex=result.qc.sex.inferred,
        dosages=doses,
        ancestry=context.to_dict(),
        imputation_provenance=None if imputation_result is None else imputation_result.metadata,
        progress=progress,
        saved=None if parts is None else parts.score,
        keep=None if parts is None else parts.save_score,
    )
    cards = tuple(polygenic_cards.get(card.card_id, card) for card in cards)
    cards = tuple(replace(card, imputation_mode=imputation_context.mode) for card in cards)
    matches = tuple(card.match for card in cards)
    calls = None if parts is None else parts.calls(context.to_dict())
    if calls is None:
        if progress:
            progress("Calling SNP-tractable PGx genes with unresolved alternatives retained")
        pgx_record = pgx_stage.run(
            result.table,
            sex=result.qc.sex.inferred,
            dosages=None if doses is None else doses.iter_records,
            frequencies=frequency_records,
            covered_loci=covered_loci,
        ).to_dict()
        hla_record = hla_stage.run(result.table)
        if parts is not None:
            parts.save_calls(pgx_record, hla_record, context.to_dict())
    else:
        pgx_record, hla_record = calls
    from genetics.pgx.guidelines import assemble_guideline_card

    cards = tuple(
        replace(
            assemble_guideline_card(card.card, pgx_record),
            imputation_mode=imputation_context.mode,
        )
        if card.kind is CardKind.GUIDELINE
        else card
        for card in cards
    )
    from genetics.hla.cards import assemble_hla_card

    # M11.4: HLA cards read the frozen classifier calls, CPIC rows and saved placements.
    cards = tuple(
        replace(
            assemble_hla_card(card.card, hla_record, pgx_record, context.to_dict()),
            imputation_mode=imputation_context.mode,
        )
        if card.kind is CardKind.HLA
        else card
        for card in cards
    )
    matches = tuple(card.match for card in cards)
    return Analysis(
        source=result.source,
        qc=result.qc,
        pack=pack,
        matches=matches,
        cards=cards,
        ancestry=context,
        clinvar=clinvar,
        imputation=imputation_context,
        imputation_result=imputation_result,
        polygenic=polygenic_records,
        pgx=pgx_record,
        hla=hla_record,
        parts=parts,
    )


def _read_doses(
    imputation: ImputationResult,
    pack: KnowledgePack,
    polygenic: PolygenicStage,
    pgx: CallingStage,
    parts: RunParts | None,
    progress: Callable[[str], None] | None,
) -> DosageIndex:
    """The imputed stream read once, at every locus a later stage reads.

    Card inputs, polygenic scores and PGx calls each filtered the whole stream for their own
    loci: a parse of 81 million records, about 20 min, each time. Each now reads the records
    this pass holds for it, in stream order, so it sees what it would have filtered itself.
    """
    saved = None if parts is None else parts.doses()
    if saved is not None:
        return saved
    loci = {
        (variant.key.chrom.value, variant.key.pos_grch37)
        for card in pack.cards
        if card.match is not None
        for variant in card.match.variants
    }
    loci.update(polygenic.loci())
    if pgx.catalog is not None:
        from genetics.pgx.calling import loci as pgx_loci

        loci.update(pgx_loci(pgx.catalog))
    if progress:
        progress(
            "Reading imputed doses once for card inputs, polygenic scores and PGx "
            f"at {len(loci):,} loci"
        )
    doses = index_dosages(imputation.iter_dosages(), loci, progress)
    if parts is not None:
        parts.save_doses(doses)
    return doses


def save(
    analysis: Analysis,
    *,
    runs_root: Path | None = None,
    run_id: str | None = None,
    created_at: datetime | None = None,
    lock_path: Path | None = None,
    tools_root: Path | None = None,
    progress: Callable[[str], None] | None = None,
) -> Path:
    """Write ``analysis`` as an immutable bundle and return its directory.

    A pass-through to :func:`~genetics.run.bundle.write_bundle` with the three arguments it
    needs taken off the analysis, so a caller cannot pair one run's QC report with another
    run's cards. The remaining keywords are forwarded rather than re-defaulted: they are
    ``write_bundle``'s own, and restating its defaults here would be a second set to keep
    in step.
    """
    if analysis.imputation.mode == "enabled" and analysis.imputation_result is None:
        raise ImputationError(
            "Enabled analysis cannot be saved without its completed imputation stage."
        )
    path = write_bundle(
        qc=analysis.qc,
        cards=analysis.cards,
        pack=analysis.pack,
        ancestry=analysis.ancestry,
        clinvar=analysis.clinvar,
        imputation=analysis.imputation,
        imputation_result=analysis.imputation_result,
        polygenic=analysis.polygenic,
        pgx=analysis.pgx,
        hla=analysis.hla,
        progress=progress,
        runs_root=runs_root,
        run_id=run_id,
        created_at=created_at,
        lock_path=lock_path,
        tools_root=tools_root,
    )
    # The save just ran the deep checks, so the first read need not repeat them.
    checks.record(checks.key(path))
    if analysis.parts is not None:
        analysis.parts.discard()
    return path
