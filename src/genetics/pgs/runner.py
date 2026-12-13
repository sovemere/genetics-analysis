"""The polygenic stage of ``genetics run`` (M9.6): one engine, two front-ends.

Every polygenic card in the knowledge pack is scored by the same M9.2-M9.5 functions
``genetics pgs score`` uses, so the dashboard and the CLI read one computation. Public work
-- locating and lock-verifying the scoring file, the licence gate, the 1000 Genomes
extraction -- happens in :meth:`PolygenicStage.prepare`, which the pipeline calls *before*
reading the export, so a tampered reference fails before a genome is parsed (the M9.4 review
rule). The 1000 Genomes placement is made once per run and shared by every score.

The stage keeps only each verified panel between the two steps, not the extraction. A
genome-wide score's extraction is about 2.5 GB in memory; holding the pack's 14 from
preparation to scoring reached 23 GB with ten loaded and exhausted a 32 GB machine
(2026-10-30). Scoring therefore reloads each from the extraction cache that preparation
wrote, one at a time. Each card's private record is kept compressed for the same reason
(:mod:`genetics.pgs.records`): holding them parsed, a run reached 15 GB at the seventh score.

Absent is not wrong: a scoring file that is not fetched, metadata that is not fetched, or a
licence that needs an opt-in leaves the card ``not_run`` with the reason and the fix. A file
that is present and disagrees with its lock digest raises, as every reference does.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from genetics.ancestry.context import PopulationResult, place_among_reference_populations
from genetics.engine.cards import Card, CardKind, KnowledgePack
from genetics.engine.evidence import AssembledCard
from genetics.external.plink2 import Plink2
from genetics.imputation.dosages import DosageRecord
from genetics.ingest.schema import GenotypeTable
from genetics.paths import reference_lock, reference_manifest, references_dir
from genetics.pgs.cards import assemble_polygenic_card
from genetics.pgs.catalog import Catalog, PgsError, fingerprint, is_published_id
from genetics.pgs.engine import DosageIndex, index_dosages, score
from genetics.pgs.records import ScoreRecords
from genetics.pgs.reference import (
    Panel,
    PreparedReference,
    attach_reference,
    extract,
    prepare_reference,
)
from genetics.pgs.scoring import ScoringFile
from genetics.qc.report import InferredSex
from genetics.refs import lock as refs_lock
from genetics.refs import manifest as refs_manifest
from genetics.refs.postprocess import (
    ProcessError,
    _expected_provenance,
    _inside,
    validate_provenance,
)


@dataclass(frozen=True)
class Prepared:
    """One card's public inputs, verified before any personal data is read."""

    card: Card
    scoring: ScoringFile | None = None
    reference: Panel | Mapping[str, str] | None = None
    """The verified panel, whose extraction is cached on disk, or why there is none."""
    reason: str | None = None


def _panel_only(reference: PreparedReference | Mapping[str, str]) -> Panel | Mapping[str, str]:
    return reference.panel if isinstance(reference, PreparedReference) else reference


def locate_scoring_file(card: Card, root: Path) -> Path | str:
    """The card's lock-verified scoring file, or why it is not available."""
    assert card.pgs is not None
    fetch = f"`genetics refs fetch --only {card.pgs.source}`"
    try:
        source = refs_manifest.load(reference_manifest()).get(card.pgs.source)
    except refs_manifest.ManifestError:
        return f"The reference manifest has no source {card.pgs.source!r}."
    try:
        locked = refs_lock.read(root / reference_lock().name).sources.get(card.pgs.source)
    except (refs_lock.LockError, OSError, UnicodeDecodeError) as exc:
        raise PgsError("The reference lock cannot be read.") from exc
    files = [f for f in source.files if f.filename.startswith(card.pgs.pgs_id)]
    if len(files) == 1:
        path = root / card.pgs.source / files[0].filename
        if locked is None or files[0].filename not in locked.files or not path.is_file():
            return f"The {card.pgs.pgs_id} scoring file is not fetched and locked. {fetch}."
        if fingerprint(path)["sha256"] != locked.files[files[0].filename].sha256:
            raise PgsError(
                f"The {card.pgs.pgs_id} scoring file does not match its lock; refetch it."
            )
        return path
    derived = [
        step
        for step in source.post_process
        if isinstance(step.params.get("output"), str)
        and str(step.params["output"]).startswith(card.pgs.pgs_id)
    ]
    if len(files) == 0 and len(derived) == 1:
        step = derived[0]
        input_name = str(step.params.get("input", "")).strip()
        output_name = str(step.params["output"])
        if not input_name:
            raise PgsError(
                f"Manifest source {card.pgs.source!r} derived step lacks an input filename."
            )
        source_dir = root / card.pgs.source
        try:
            input_path = _inside(source_dir, input_name, label="input")
            output_path = _inside(source_dir, output_name, label="output")
        except ProcessError as exc:
            raise PgsError(str(exc)) from exc
        if locked is None or input_name not in locked.files or not input_path.is_file():
            return f"The {card.pgs.pgs_id} scoring source is not fetched and locked. {fetch}."
        locked_sha = locked.files[input_name].sha256
        if fingerprint(input_path)["sha256"] != locked_sha:
            raise PgsError(
                f"The {card.pgs.pgs_id} scoring source does not match its lock; refetch it."
            )
        if not output_path.is_file():
            return f"The {card.pgs.pgs_id} scoring file is not built yet. {fetch}."
        try:
            validate_provenance(
                output_path, expected=_expected_provenance(step, input_path, locked_sha)
            )
        except ProcessError as exc:
            raise PgsError(
                f"The derived {card.pgs.pgs_id} scoring file failed provenance verification: {exc}"
            ) from exc
        return output_path
    raise PgsError(f"Manifest source {card.pgs.source!r} must hold exactly one scoring file.")


def open_verified_published(
    path: Path,
    *,
    pgs_id: str | None = None,
    expected_build: str | None = "GRCh37",
    lock_path: Path | None = None,
) -> ScoringFile:
    """Open a published non-PGS-Catalog scoring file after lock and provenance verification."""
    _, headers, _ = ScoringFile._open_checked(path, pgs_id=pgs_id)
    resolved_id = headers["pgs_id"]
    if not is_published_id(resolved_id):
        raise PgsError("open_verified_published requires a PUB_... score identifier.")
    manifest = refs_manifest.load(reference_manifest())
    matches = []
    for source in manifest.sources:
        matched_step = next(
            (
                step
                for step in source.post_process
                if str(step.params.get("output", "")) == path.name
                and str(step.params.get("output", "")).startswith(resolved_id)
            ),
            None,
        )
        matched_file = next(
            (
                item
                for item in source.files
                if item.filename == path.name and item.filename.startswith(resolved_id)
            ),
            None,
        )
        if matched_step is not None or matched_file is not None:
            matches.append((source, matched_step, matched_file))
    if len(matches) != 1:
        raise PgsError(
            f"Published scoring file {path.name!r} ({resolved_id}) must match exactly one "
            "source in manifest.yaml."
        )
    source, matched_step, matched_file = matches[0]
    if not source.license.authoritative:
        raise PgsError(
            f"Manifest source {source.id!r} does not carry an authoritative licence "
            f"({source.license_id!r})."
        )
    candidate_lock = lock_path or (
        path.parent.parent / reference_lock().name
        if (path.parent.parent / reference_lock().name).is_file()
        else reference_lock()
    )
    try:
        locked = refs_lock.read(candidate_lock).sources.get(source.id)
    except (refs_lock.LockError, OSError, UnicodeDecodeError) as exc:
        raise PgsError("The reference lock cannot be read.") from exc
    if matched_step is not None:
        input_name = str(matched_step.params.get("input", "")).strip()
        if not input_name:
            raise PgsError(f"Manifest source {source.id!r} derived step lacks an input filename.")
        input_path = _inside(path.parent, input_name, label="input")
        if locked is None or input_name not in locked.files or not input_path.is_file():
            raise PgsError(
                f"Published scoring source {source.id!r} is not fetched and locked beside "
                f"{path.name}."
            )
        locked_sha = locked.files[input_name].sha256
        if fingerprint(input_path)["sha256"] != locked_sha:
            raise PgsError(f"The {resolved_id} scoring source does not match its lock; refetch it.")
        try:
            validate_provenance(
                path, expected=_expected_provenance(matched_step, input_path, locked_sha)
            )
        except ProcessError as exc:
            raise PgsError(
                f"The derived {resolved_id} scoring file failed provenance verification: {exc}"
            ) from exc
        meta_path = input_path
    else:
        assert matched_file is not None
        if locked is None or matched_file.filename not in locked.files:
            raise PgsError(f"Published scoring file {path.name!r} is not locked in manifest.lock.")
        if fingerprint(path)["sha256"] != locked.files[matched_file.filename].sha256:
            raise PgsError(f"The {resolved_id} scoring file does not match its lock; refetch it.")
        meta_path = path
    return ScoringFile.open_published(
        path,
        manifest_source=source.id,
        license_id=source.license_id,
        metadata_source=fingerprint(meta_path),
        pgs_id=pgs_id or resolved_id,
        expected_build=expected_build,
    )


@dataclass
class PolygenicStage:
    """Prepare (public, before ingest) and score (after imputation) every polygenic card."""

    references_root: Path | None = None
    tools_root: Path | None = None
    plink: Plink2 | None = None
    catalog: Catalog | None = None
    workers: int | None = None
    placement: PopulationResult | None = None
    """Injected only by tests; otherwise placed once per run from the export."""
    prepared: dict[str, Prepared] = field(default_factory=dict)
    _run_target: GenotypeTable | None = field(default=None, init=False, repr=False)
    _run_placement: PopulationResult | None = field(default=None, init=False, repr=False)

    def prepare(self, pack: KnowledgePack, progress: Callable[[str], None] | None = None) -> None:
        self.prepared.clear()
        cards = [c for c in pack.cards if c.kind is CardKind.POLYGENIC]
        if not cards:
            return
        root = self.references_root if self.references_root is not None else references_dir()
        catalog = self.catalog
        catalog_reason = None
        if catalog is None:
            try:
                catalog = Catalog.default()
            except (PgsError, ProcessError) as exc:
                catalog_reason = (
                    f"PGS Catalog metadata is not available ({exc}). "
                    "`genetics refs fetch --only pgs_catalog_metadata`."
                )
        for card in cards:
            assert card.pgs is not None
            published = is_published_id(card.pgs.pgs_id)
            if not published and catalog is None:
                self.prepared[card.id] = Prepared(card, reason=catalog_reason)
                continue
            located = locate_scoring_file(card, root)
            if isinstance(located, str):
                self.prepared[card.id] = Prepared(card, reason=located)
                continue
            if published:
                source = refs_manifest.load(reference_manifest()).get(card.pgs.source)
                if not source.license.authoritative:
                    raise PgsError(
                        f"Published score {card.pgs.pgs_id} requires an authoritative manifest "
                        f"licence (got {source.license_id!r})."
                    )
                meta_path = located
                for step in source.post_process:
                    if str(step.params.get("output", "")) == located.name and step.params.get(
                        "input"
                    ):
                        meta_path = root / card.pgs.source / str(step.params["input"])
                        break
                scoring = ScoringFile.open_published(
                    located,
                    manifest_source=source.id,
                    license_id=source.license_id,
                    metadata_source=fingerprint(meta_path),
                    pgs_id=card.pgs.pgs_id,
                )
            else:
                assert catalog is not None
                if card.pgs.pgs_id not in catalog.scores:
                    # Absent, not wrong: a metadata release older than the card. One card's
                    # missing row must not abort every other finding in the run (M9.6 review).
                    self.prepared[card.id] = Prepared(
                        card,
                        reason=(
                            f"The fetched PGS Catalog metadata has no row for {card.pgs.pgs_id}; "
                            "it predates the score or was not refreshed. "
                            "`genetics refs fetch --only pgs_catalog_metadata`."
                        ),
                    )
                    continue
                scoring = ScoringFile.open(located, catalog, pgs_id=card.pgs.pgs_id)
            terms = scoring.metadata.license
            if terms.status != "permissive":
                # `genetics pgs score --allow-restricted` is the explicit opt-in; a run has none.
                self.prepared[card.id] = Prepared(
                    card,
                    reason=f"The score's licence is {terms.status} and needs an explicit "
                    f"opt-in, which a run does not give: {terms.reason}",
                )
                continue
            scoring.inspect()
            if self.plink is None:
                # Every prepared score runs through the pinned PLINK 2. Find it before the
                # reference preparation, which takes minutes per score: a missing install
                # was reported only at the first score, after all of them.
                self.plink = Plink2.discover(tools_root=self.tools_root)
            if progress:
                progress(f"Preparing public reference for {card.pgs.pgs_id}")
            # No local keeps the extraction, or it would live on into the next score's.
            reference = _panel_only(
                prepare_reference(
                    scoring, references_root=root, workers=self.workers, progress=progress
                )
            )
            self.prepared[card.id] = Prepared(card, scoring, reference)

    def place(
        self, table: GenotypeTable, progress: Callable[[str], None] | None = None
    ) -> PopulationResult:
        """One run placement shared with variant cards, even without runnable PRS."""
        if self.placement is not None:
            return self.placement
        if self._run_target is not table or self._run_placement is None:
            placed = place_among_reference_populations(
                table,
                references_root=self.references_root,
                tools_root=self.tools_root,
                progress=progress,
            )
            self._run_target = table
            self._run_placement = placed
        return self._run_placement

    def score(
        self,
        *,
        table: GenotypeTable,
        sex: InferredSex,
        dosages: Callable[[], Iterator[DosageRecord]] | DosageIndex | None,
        ancestry: Mapping[str, Any],
        imputation_provenance: Mapping[str, Any] | None,
        progress: Callable[[str], None] | None = None,
        saved: Callable[[str], bytes | None] | None = None,
        keep: Callable[[str, bytes], None] | None = None,
    ) -> tuple[dict[str, AssembledCard], ScoreRecords]:
        """Assembled polygenic cards and their private score records, by card id.

        ``dosages`` is the run's stream, read here once, or the index a run already read.
        ``saved`` returns a card's compressed record from an interrupted run, if it saved
        one, and ``keep`` saves each record as it is scored (:mod:`genetics.run.parts`).
        A saved record is reused only if it carries this run's ``ancestry``: the bundle
        refuses a record whose ancestry differs from the run's, and finding that out at
        the save, after the rest of the run, would cost the run.
        """
        cards: dict[str, AssembledCard] = {}
        records = ScoreRecords()
        placement = self.placement or (self._run_placement if self._run_target is table else None)
        if placement is None and any(
            isinstance(p.reference, Panel) for p in self.prepared.values()
        ):
            placement = self.place(table, progress)
        index = (
            dosages
            if dosages is None or isinstance(dosages, DosageIndex)
            else self._index_dosages(dosages, progress)
        )
        for item in self.prepared.values():
            if item.scoring is None:
                cards[item.card.id] = assemble_polygenic_card(item.card, None, reason=item.reason)
                continue
            stored = None if saved is None else saved(item.card.id)
            if stored is not None:
                pgs_id = item.scoring.headers["pgs_id"]
                try:
                    record = records.restore(item.card.id, stored)
                except PgsError:
                    if progress:
                        progress(f"The saved {pgs_id} score cannot be decoded; rescoring")
                else:
                    if record.get("ancestry") == ancestry:
                        if progress:
                            progress(f"Reusing the saved {pgs_id} score")
                        cards[item.card.id] = assemble_polygenic_card(item.card, record)
                        continue
                    records.discard(item.card.id)
                    if progress:
                        progress(
                            f"The saved {pgs_id} score was made under a different ancestry "
                            "result; rescoring"
                        )
            cards[item.card.id] = self._score_one(
                item,
                records,
                table=table,
                sex=sex,
                dosages=index,
                ancestry=ancestry,
                imputation_provenance=imputation_provenance,
                placement=placement,
                progress=progress,
            )
            if keep is not None:
                keep(item.card.id, records.compressed(item.card.id))
        return cards, records

    def loci(self) -> set[tuple[str, int]]:
        """Every locus a prepared score reads.

        One more parse of each scoring file (about 14 s for a 966,283-row score); reading
        the dosage stream once per score cost about 50 min each.
        """
        loci: set[tuple[str, int]] = set()
        for item in self.prepared.values():
            if item.scoring is not None:
                loci.update(
                    (row.chrom, row.position)
                    for row in item.scoring.iter_variants()
                    if row.chrom is not None and row.position is not None
                )
        return loci

    def _index_dosages(
        self,
        dosages: Callable[[], Iterator[DosageRecord]],
        progress: Callable[[str], None] | None,
    ) -> DosageIndex | None:
        """The run's dosage stream read once, at every locus a prepared score uses."""
        scorings = sum(1 for item in self.prepared.values() if item.scoring is not None)
        if not scorings:
            return None
        loci = self.loci()
        if progress:
            progress(f"Reading native dosage evidence once for {scorings} polygenic scores")
        return index_dosages(dosages(), loci, progress)

    def _score_one(
        self,
        item: Prepared,
        records: ScoreRecords,
        *,
        table: GenotypeTable,
        sex: InferredSex,
        dosages: DosageIndex | None,
        ancestry: Mapping[str, Any],
        imputation_provenance: Mapping[str, Any] | None,
        placement: PopulationResult | None,
        progress: Callable[[str], None] | None,
    ) -> AssembledCard:
        """Score one card and keep its record only compressed.

        A genome-wide record is about 1.9 GB parsed. Its result, its parsed form and the
        extraction are all locals here, freed on return before the next card is scored.
        """
        assert item.scoring is not None
        if progress:
            progress(f"Scoring {item.scoring.headers['pgs_id']} with pinned PLINK")
        native = self.plink or Plink2.discover(tools_root=self.tools_root)
        result = score(
            item.scoring,
            table=table,
            dosages=dosages,
            sex=sex,
            no_impute=dosages is None,
            plink=native,
            ancestry=ancestry,
            imputation_provenance=imputation_provenance,
            progress=progress,
        )
        result = attach_reference(
            result,
            item.scoring,
            table=table,
            prepared=self._reload(item, progress),
            references_root=self.references_root,
            tools_root=self.tools_root,
            plink=native,
            placement=placement,
            progress=progress,
        )
        # The JSON form, so the card is assembled from exactly what the bundle persists.
        record = records.add(item.card.id, result.to_dict())
        return assemble_polygenic_card(item.card, record)

    def _reload(
        self, item: Prepared, progress: Callable[[str], None] | None
    ) -> PreparedReference | Mapping[str, str] | None:
        """The score's extraction, read back from the cache ``prepare`` wrote.

        The key binds the cache to this score and the verified panel's lock digests. A cache
        removed since then is re-extracted, verifying each VCF against its lock again.
        """
        if not isinstance(item.reference, Panel):
            return item.reference
        assert item.scoring is not None
        extraction = extract(item.scoring, item.reference, workers=self.workers, progress=progress)
        if isinstance(extraction, str):
            return {"status": "not_run", "reason": extraction}
        return PreparedReference(item.reference, extraction)
