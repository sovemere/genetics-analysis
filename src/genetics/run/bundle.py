"""The run bundle format (roadmap M4.1).

A bundle is the saved record of one analysis: what was run, against which knowledge pack,
which reference releases and which tool builds, what QC found, and every scored card. It
is written outside the repository, it is never rewritten, and it is readable without the
code that produced it.

Format constants, payload types, and serialization live in
:mod:`genetics.run.bundle_format`, and format-gated consistency checks live in
:mod:`genetics.run.bundle_validation`.  This module owns :func:`write_bundle`,
:func:`read_bundle`, and re-exports the bundle API.
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from genetics import __version__ as ENGINE_VERSION
from genetics.engine.cards import KnowledgePack
from genetics.engine.evidence import AssembledCard
from genetics.engine.observation_snapshot import validate_imputation_snapshot
from genetics.imputation import snapshot as imputation_snapshot
from genetics.imputation.context import ImputationContext
from genetics.imputation.target import ImputationError
from genetics.paths import reference_lock, tools_dir
from genetics.pgs.catalog import PgsError
from genetics.pgs.records import ScoreRecords, is_score_file_name, score_file_name
from genetics.privacy import assert_no_genotype
from genetics.qc.report import QCReport
from genetics.run.bundle_format import (
    ANCESTRY_FORMAT_VERSION as ANCESTRY_FORMAT_VERSION,
)
from genetics.run.bundle_format import (
    ANCESTRY_KEYS as ANCESTRY_KEYS,
)
from genetics.run.bundle_format import (
    ANCESTRY_NAME as ANCESTRY_NAME,
)
from genetics.run.bundle_format import (
    ANCESTRY_POSITIONS_FORMAT_VERSION as ANCESTRY_POSITIONS_FORMAT_VERSION,
)
from genetics.run.bundle_format import (
    BUNDLE_FORMAT_VERSION as BUNDLE_FORMAT_VERSION,
)
from genetics.run.bundle_format import (
    CARD_KEYS as CARD_KEYS,
)
from genetics.run.bundle_format import (
    CARDS_NAME as CARDS_NAME,
)
from genetics.run.bundle_format import (
    CARRIER_FORMAT_VERSION as CARRIER_FORMAT_VERSION,
)
from genetics.run.bundle_format import (
    CARRIER_SCOPE_FORMAT_VERSION as CARRIER_SCOPE_FORMAT_VERSION,
)
from genetics.run.bundle_format import (
    CLINVAR_NAME as CLINVAR_NAME,
)
from genetics.run.bundle_format import (
    EVIDENCE_FORMAT_VERSION as EVIDENCE_FORMAT_VERSION,
)
from genetics.run.bundle_format import (
    GUIDELINE_REFERENCE_FORMAT_VERSION as GUIDELINE_REFERENCE_FORMAT_VERSION,
)
from genetics.run.bundle_format import (
    HLA_CARD_FORMAT_VERSION as HLA_CARD_FORMAT_VERSION,
)
from genetics.run.bundle_format import (
    HLA_FORMAT_VERSION as HLA_FORMAT_VERSION,
)
from genetics.run.bundle_format import (
    HLA_NAME as HLA_NAME,
)
from genetics.run.bundle_format import (
    HLA_SELECTION_FORMAT_VERSION as HLA_SELECTION_FORMAT_VERSION,
)
from genetics.run.bundle_format import (
    IMPUTATION_NAME as IMPUTATION_NAME,
)
from genetics.run.bundle_format import (
    IMPUTATION_PROVENANCE_NAME as IMPUTATION_PROVENANCE_NAME,
)
from genetics.run.bundle_format import (
    INCOMING_PREFIX as INCOMING_PREFIX,
)
from genetics.run.bundle_format import (
    MANIFEST_KEYS as MANIFEST_KEYS,
)
from genetics.run.bundle_format import (
    MANIFEST_NAME as MANIFEST_NAME,
)
from genetics.run.bundle_format import (
    PAYLOAD_FILES as PAYLOAD_FILES,
)
from genetics.run.bundle_format import (
    PGS_FORMAT_VERSION as PGS_FORMAT_VERSION,
)
from genetics.run.bundle_format import (
    PGS_NAME as PGS_NAME,
)
from genetics.run.bundle_format import (
    PGX_FORMAT_VERSION as PGX_FORMAT_VERSION,
)
from genetics.run.bundle_format import (
    PGX_NAME as PGX_NAME,
)
from genetics.run.bundle_format import (
    QC_NAME as QC_NAME,
)
from genetics.run.bundle_format import (
    REPRODUCTIVE_POLYGENIC_FORMAT_VERSION as REPRODUCTIVE_POLYGENIC_FORMAT_VERSION,
)
from genetics.run.bundle_format import (
    SCORE_FILES_FORMAT_VERSION as SCORE_FILES_FORMAT_VERSION,
)
from genetics.run.bundle_format import (
    BundleError as BundleError,
)
from genetics.run.bundle_format import (
    BundleIntegrityError as BundleIntegrityError,
)
from genetics.run.bundle_format import (
    BundleVersionError as BundleVersionError,
)
from genetics.run.bundle_format import (
    RunBundle as RunBundle,
)
from genetics.run.bundle_format import (
    StoredCard as StoredCard,
)
from genetics.run.bundle_format import (
    _card_payload as _card_payload,
)
from genetics.run.bundle_format import (
    _digest as _digest,
)
from genetics.run.bundle_format import (
    _load_json,
    _mapping,
    _reference_provenance,
    _reject_unknown,
    _render,
    _require,
)
from genetics.run.bundle_format import (
    _tool_provenance as _tool_provenance,
)
from genetics.run.bundle_format import (
    _write_text as _write_text,
)
from genetics.run.bundle_format import (
    check_run_id as check_run_id,
)
from genetics.run.bundle_format import (
    citation_payload as citation_payload,
)
from genetics.run.bundle_format import (
    evidence_payload as evidence_payload,
)
from genetics.run.bundle_format import (
    knowledge_provenance as knowledge_provenance,
)
from genetics.run.bundle_format import (
    new_run_id as new_run_id,
)
from genetics.run.bundle_format import (
    payload_name as payload_name,
)
from genetics.run.bundle_format import (
    read_manifest as read_manifest,
)
from genetics.run.bundle_format import (
    required_payload_files as required_payload_files,
)
from genetics.run.bundle_format import (
    resolve_runs_root as resolve_runs_root,
)
from genetics.run.bundle_validation import (
    _array_observations,
    _check_card_ancestry,
    _check_hla_ancestry,
    _check_hla_cards,
    _check_polygenic_section_format,
    _hla_schema,
    _read_score_files,
)
from genetics.run.bundle_validation import (
    _check_ancestry_positions as _check_ancestry_positions,
)
from genetics.run.bundle_validation import (
    _check_carriers as _check_carriers,
)
from genetics.run.bundle_validation import (
    _check_guidelines as _check_guidelines,
)
from genetics.run.bundle_validation import (
    _check_polygenic as _check_polygenic,
)
from genetics.run.bundle_validation import (
    _stored_card as _stored_card,
)

if TYPE_CHECKING:
    from genetics.ancestry.context import AncestryContext
    from genetics.health.clinvar import ClinVarLookup
    from genetics.imputation import ImputationResult


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------


def write_bundle(
    *,
    qc: QCReport,
    cards: Sequence[AssembledCard],
    pack: KnowledgePack,
    ancestry: AncestryContext,
    clinvar: ClinVarLookup | None = None,
    imputation: ImputationContext | None = None,
    imputation_result: ImputationResult | None = None,
    polygenic: Mapping[str, Mapping[str, Any]] | None = None,
    hla: Mapping[str, Any] | None = None,
    pgx: Mapping[str, Any] | None = None,
    progress: Callable[[str], None] | None = None,
    runs_root: Path | None = None,
    run_id: str | None = None,
    created_at: datetime | None = None,
    lock_path: Path | None = None,
    tools_root: Path | None = None,
) -> Path:
    """Write one immutable bundle and return its directory.

    The payload is built under ``.incoming-<run_id>`` in the same directory and promoted
    by a single rename, so an interrupted write leaves something visibly unfinished rather
    than a run id with a truncated ``cards.run.json`` under it. The staging directory is a
    sibling and not a system temp directory for two reasons: a rename across filesystems
    is a copy that can fail halfway, and the system temp directory is not one of the paths
    :mod:`genetics.paths` registers as genotype-bearing.

    ``ancestry`` is required rather than defaulted, for the reason the pipeline refuses to
    assemble a card without an observation: a bundle whose ancestry nobody stated would
    record a default as though somebody had.
    """
    root = resolve_runs_root(runs_root)
    stamp = (created_at or datetime.now(UTC)).astimezone(UTC)
    # `run_id or new_run_id(...)` would treat an explicit "" as "not supplied" and quietly
    # generate one, so a caller passing a blank --run-id would get a bundle under a name it
    # did not choose instead of an error. Falsy is not the same as absent.
    identifier = new_run_id(stamp) if run_id is None else run_id
    check_run_id(identifier)

    destination = root / identifier
    if destination.parent != root:
        # Belt and braces behind _check_run_id, and cheap. The failure this catches is a
        # join that lands somewhere other than where the caller was told it would: it is
        # `root` that _resolve_root proved to be outside the checkout, so a destination
        # that is not directly under it inherits none of that.
        raise BundleError(f"run id {identifier!r} does not resolve to a directory under {root}")
    if destination.exists():
        raise BundleError(
            f"run {identifier!r} already exists at {destination}. A bundle is immutable: "
            "overwriting one would change what a saved analysis said after somebody read it."
        )

    staging = root / f"{INCOMING_PREFIX}{identifier}"
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)

    try:
        try:
            execution = (imputation or ImputationContext.not_recorded()).to_dict()
            # Revalidate even a mapping changed after its context was constructed.
            execution = ImputationContext.from_dict(execution).to_dict()
        except (ImputationError, TypeError) as exc:
            raise BundleError("Imputation execution record is invalid") from exc
        card_payloads = []
        for card in cards:
            if card.imputation_mode is not None and card.imputation_mode != execution["mode"]:
                raise BundleError("Card imputation mode disagrees with its run")
            payload = _card_payload(card)
            if execution["card_input"] == "original_array" and not _array_observations(payload):
                raise BundleError("Array-only card execution has an imputed observation")
            try:
                validate_imputation_snapshot(
                    payload, require_detail=execution["schema_version"] == 2
                )
            except ValueError as exc:
                raise BundleError(str(exc)) from exc
            payload["imputation_mode"] = (
                None if execution["mode"] == "not_recorded" else execution["mode"]
            )
            card_payloads.append(payload)
        _write_text(staging / IMPUTATION_NAME, _render(execution))
        try:
            imputation_record, dosage_hashes = imputation_snapshot.publish(
                staging, execution, imputation_result, card_payloads, progress
            )
        except ImputationError as exc:
            raise BundleError(str(exc)) from exc
        _write_text(staging / IMPUTATION_PROVENANCE_NAME, _render(imputation_record))
        _write_text(staging / QC_NAME, _render(qc.to_dict()))
        from genetics.pgx.guidelines import saved_form

        saved_payloads = [saved_form(p) if p["kind"] == "guideline" else p for p in card_payloads]
        _write_text(
            staging / CARDS_NAME,
            _render({"cards": saved_payloads}),
        )
        _check_card_ancestry(card_payloads, ancestry.to_dict(), BUNDLE_FORMAT_VERSION)
        _check_carriers(card_payloads, BUNDLE_FORMAT_VERSION)
        ancestry_text = _render(ancestry.to_dict())
        # Scanned like the QC report and for the same reason: it is a derived summary with
        # no business carrying a call. A haplogroup name implies genotypes at its defining
        # sites, but it is not written as one, and a decline sentence that quoted a row
        # would be a defect this should catch.
        assert_no_genotype(ancestry_text, context="run bundle ancestry record")
        _write_text(staging / ANCESTRY_NAME, ancestry_text)
        from genetics.health.clinvar import ClinVarLookup, validate_lookup

        clinvar_payload = (
            clinvar
            or ClinVarLookup.not_run("ClinVar lookup was not supplied to the bundle writer.")
        ).to_dict()
        validate_lookup(clinvar_payload)
        for card in cards:
            if (
                card.computation is not None
                and card.computation.get("source") == "clinvar_coverage"
                and card.computation.get("result") != clinvar_payload.get("coverage")
            ):
                raise BundleError("ClinVar coverage card disagrees with supplied lookup")
        _write_text(staging / CLINVAR_NAME, _render(clinvar_payload))
        try:
            scores = ScoreRecords.of(polygenic)
            score_files = {key: score_file_name(key) for key in sorted(scores)}
        except (PgsError, TypeError, ValueError) as exc:
            raise BundleError(f"{PGS_NAME}: a score record cannot be saved: {exc}") from exc
        _check_polygenic(card_payloads, scores, ancestry.to_dict(), BUNDLE_FORMAT_VERSION, progress)
        for key, name in score_files.items():
            (staging / name).write_bytes(scores.compressed(key))
        _write_text(staging / PGS_NAME, _render({"schema_version": 2, "files": score_files}))
        from genetics.pgx.calling import CallingError, unavailable, validate_execution

        pgx_payload = (
            dict(pgx)
            if pgx is not None
            else unavailable(
                "PGx calling was not supplied to the bundle writer.", sex=qc.sex.inferred.value
            ).to_dict()
        )
        recorded = imputation_record["status"] == "recorded"
        if progress and recorded:
            progress("Checking the PGx calls against every saved imputed dose")
        try:
            validate_execution(
                pgx_payload,
                sex=qc.sex.inferred.value,
                imputation_mode=execution["mode"],
                native_dosages=imputation_snapshot.iter_saved(staging, imputation_record, progress)
                if recorded
                else None,
            )
        except (CallingError, ImputationError) as exc:
            raise BundleError(str(exc)) from exc
        # The saved forms, so what a reader will rebuild is what is checked here.
        _check_guidelines(saved_payloads, pgx_payload, BUNDLE_FORMAT_VERSION)
        _write_text(staging / PGX_NAME, _render(pgx_payload))

        from genetics.hla.calling import unavailable as hla_unavailable
        from genetics.hla.calling import validate as validate_hla
        from genetics.hla.models import HLAError

        hla_payload = dict(hla) if hla is not None else hla_unavailable("not-supplied")
        try:
            validate_hla(hla_payload, schema_version=_hla_schema(BUNDLE_FORMAT_VERSION))
        except HLAError as exc:
            raise BundleError("HLA sample evidence is invalid.") from exc
        _check_hla_ancestry(hla_payload, ancestry.to_dict())
        _check_hla_cards(
            card_payloads, hla_payload, pgx_payload, ancestry.to_dict(), BUNDLE_FORMAT_VERSION
        )
        _write_text(staging / HLA_NAME, _render(hla_payload))

        manifest = {
            "format_version": BUNDLE_FORMAT_VERSION,
            "run_id": identifier,
            "created_at": stamp.isoformat().replace("+00:00", "Z"),
            "provenance": {
                "engine_version": ENGINE_VERSION,
                "knowledge": knowledge_provenance(pack),
                "references": _reference_provenance(lock_path or reference_lock()),
                "tools": _tool_provenance(tools_root or tools_dir()),
                "input": {
                    "vendor": qc.vendor,
                    "source_path": qc.source_path,
                    "markers": qc.call_rates.total_markers,
                },
            },
            "counts": {
                "cards": len(cards),
                "with_interpretation": sum(1 for card in cards if card.has_interpretation),
            },
            "files": {name: _digest(staging / name) for name in PAYLOAD_FILES}
            | dosage_hashes
            | {name: _digest(staging / name) for name in score_files.values()},
        }
        manifest_text = _render(manifest)

        # The manifest is the file a person pastes into a bug report, so it is the one
        # that must never carry a genotype. cards.run.json deliberately is not scanned: it
        # holds per-card genotypes by design, and a guard that fails on correct output is
        # a guard someone switches off -- M0.3's lesson, applied to the one boundary here
        # where scanning everything would be the obvious move.
        assert_no_genotype(manifest_text, context="run bundle manifest")
        qc_text = (staging / QC_NAME).read_text(encoding="utf-8")
        assert_no_genotype(qc_text, context="run bundle QC report")
        _write_text(staging / MANIFEST_NAME, manifest_text)

        # Checked again immediately before the rename. Between the check above and here a
        # concurrent writer could have claimed the id; on POSIX a rename onto an empty
        # directory would then succeed silently, where Windows raises. Narrowing the
        # window is all that is available, so the divergence is at least documented.
        if destination.exists():
            raise BundleError(f"run {identifier!r} was created concurrently at {destination}")
        os.rename(staging, destination)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise

    return destination


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


def read_bundle(
    path: Path,
    *,
    deep: bool = True,
    progress: Callable[[str], None] | None = None,
) -> RunBundle:
    """Read a bundle, checking its format version and its payload digests.

    The version is checked *before* anything else is parsed. A bundle from a future
    format would otherwise fail on whichever field happened to change first, and M4.2
    requires "this was written by a newer version" to be distinguishable from "this file
    is damaged" -- they have completely different remedies.

    ``deep=False`` skips the four checks that dominate the cost of opening an imputed run:
    the saved doses, the score records, the PGx calls against every dose, and the ClinVar
    lookup. Those verdicts depend only on the payload bytes and the engine, so only a caller
    holding a record that these exact bytes passed under this exact engine may skip them;
    see :mod:`genetics.run.checks`. Everything else still runs, digests included.
    ``progress`` hears the deep checks, which take about an hour on an imputed run.
    """
    directory = Path(path)
    if not directory.is_dir():
        raise BundleError(f"not a run bundle directory: {directory}")

    manifest = read_manifest(directory)
    declared = _require(manifest, "format_version", MANIFEST_NAME)
    if not isinstance(declared, int) or isinstance(declared, bool):
        raise BundleError(f"{MANIFEST_NAME}: format_version must be an integer")
    if declared < 1:
        raise BundleError(f"{MANIFEST_NAME}: format_version must be 1 or greater, got {declared}")
    if declared > BUNDLE_FORMAT_VERSION:
        raise BundleVersionError(
            f"bundle at {directory} declares format_version {declared}; this engine "
            f"implements {BUNDLE_FORMAT_VERSION}. Use the version of the tool that wrote it."
        )
    # An *older* bundle is read, not refused. Equality here was wrong in a way that only
    # shows up later: adding any payload key bumps the version, M5, M8 and M9 all add
    # payload, and bundles are immutable -- so the first bump would have orphaned every run
    # a user had already saved, permanently, with no migration path even possible. What
    # makes reading an old bundle safe is a contract rather than machinery: **payload keys
    # may be added, never removed and never repurposed.** A v1 bundle therefore carries
    # everything a later reader requires, and can carry nothing a later reader does not
    # know -- which is also why _reject_unknown below stays strict rather than being
    # relaxed for old bundles. A key whose meaning changes gets a new name instead.
    _reject_unknown(manifest, MANIFEST_KEYS, MANIFEST_NAME)

    recorded = _mapping(_require(manifest, "files", MANIFEST_NAME), f"{MANIFEST_NAME}.files")
    missing = sorted(set(required_payload_files(declared)) - set(recorded))
    if missing:
        raise BundleError(f"{MANIFEST_NAME}.files: no digest recorded for {', '.join(missing)}")
    for name, expected in sorted(recorded.items()):
        target = directory / payload_name(name, f"{MANIFEST_NAME}.files")
        if declared >= 16 and target.is_symlink():
            raise BundleIntegrityError("Saved payloads cannot be symbolic links")
        if not target.is_file():
            raise BundleIntegrityError(f"{name} is recorded in the manifest but absent from {path}")
        actual = _digest(target)
        if actual != expected:
            raise BundleIntegrityError(
                f"{name} does not match the digest recorded when this run was saved "
                f"(expected {expected}, got {actual}). The bundle has been modified or "
                "truncated since; a run's results are not editable after the fact."
            )

    cards_raw = _load_json(directory / CARDS_NAME)
    _reject_unknown(cards_raw, frozenset({"cards"}), CARDS_NAME)
    entries = _require(cards_raw, "cards", CARDS_NAME)
    if not isinstance(entries, Sequence) or isinstance(entries, str):
        raise BundleError(f"{CARDS_NAME}.cards: expected a list")
    if declared < 15:
        for entry in entries:
            if not isinstance(entry, Mapping):
                continue
            observations = [entry.get("observation")]
            multi = entry.get("multi_marker")
            if isinstance(multi, Mapping) and isinstance(multi.get("markers"), list):
                observations.extend(
                    m.get("observation") for m in multi["markers"] if isinstance(m, Mapping)
                )
            if any(isinstance(o, Mapping) and "imputation" in o for o in observations):
                raise BundleError("Dosage observation evidence requires bundle format 15")
    if declared < 11 and any(
        isinstance(e, Mapping)
        and (e.get("multi_marker") is not None or e.get("risk_context") is not None)
        for e in entries
    ):
        raise BundleError("multi-marker and absolute-risk records require bundle format 11")
    coverage_entries = [
        e
        for e in entries
        if isinstance(e, Mapping)
        and isinstance(e.get("computation"), Mapping)
        and e["computation"].get("source") == "clinvar_coverage"
    ]
    if coverage_entries and declared < 13:
        raise BundleError("ClinVar coverage cards require bundle format 13")
    if declared < 12 and any(
        isinstance(e, Mapping)
        and isinstance(e.get("multi_marker"), Mapping)
        and e["multi_marker"].get("schema_version") == 2
        for e in entries
    ):
        raise BundleError("multi-marker schema 2 requires bundle format 12")
    if declared < 12 and any(
        isinstance(e, Mapping)
        and isinstance(e.get("confidence"), Mapping)
        and isinstance(e["confidence"].get("inputs"), Mapping)
        and any(
            key in e["confidence"]["inputs"] and e["confidence"]["inputs"][key] is None
            for key in ("evidence_tier", "effect_measure", "effect_value", "replication")
        )
        for e in entries
    ):
        raise BundleError("absent phenotype calibration requires bundle format 12")

    ancestry: Mapping[str, Any] | None = None
    clinvar: Mapping[str, Any] | None = None
    imputation: Mapping[str, Any] | None = None
    imputation_provenance: Mapping[str, Any] | None = None
    if declared >= 14:
        try:
            imputation = ImputationContext.from_dict(
                _load_json(directory / IMPUTATION_NAME)
            ).to_dict()
        except (ImputationError, TypeError) as exc:
            raise BundleError("Saved imputation execution record is invalid") from exc
        expected_mode = None if imputation["mode"] == "not_recorded" else imputation["mode"]
        if declared < 15 and imputation["schema_version"] == 2:
            raise BundleError("Quality-aware imputation requires bundle format 15")
        if any(
            not isinstance(e, Mapping)
            or "imputation_mode" not in e
            or e["imputation_mode"] != expected_mode
            for e in entries
        ):
            raise BundleError("Saved card imputation mode disagrees with its run")
        if imputation["card_input"] == "original_array" and any(
            not _array_observations(e) for e in entries
        ):
            raise BundleError("Array-only card execution has an imputed observation")
        for entry in entries:
            try:
                validate_imputation_snapshot(
                    entry, require_detail=imputation["schema_version"] == 2
                )
            except ValueError as exc:
                raise BundleError(str(exc)) from exc
    elif any(isinstance(e, Mapping) and e.get("imputation_mode") is not None for e in entries):
        raise BundleError("Recorded imputation modes require bundle format 14")
    if declared >= 16:
        assert imputation is not None
        imputation_provenance = _load_json(directory / IMPUTATION_PROVENANCE_NAME)
        if deep:
            if progress and imputation_provenance.get("status") == "recorded":
                progress(
                    "Running this imputed run's deep checks, about an hour. Reads skip them "
                    "once they pass, until the engine changes."
                )
            try:
                imputation_snapshot.validate_snapshot(
                    directory, imputation_provenance, imputation, entries, recorded, progress
                )
            except ImputationError as exc:
                raise BundleError(str(exc)) from exc
    elif any(
        name in {IMPUTATION_PROVENANCE_NAME, *imputation_snapshot.CATALOG_NAMES}
        or imputation_snapshot.is_dosage_name(name)
        for name in recorded
    ):
        raise BundleError("Full dosage provenance requires bundle format 16")
    if declared >= ANCESTRY_FORMAT_VERSION:
        ancestry = _load_json(directory / ANCESTRY_NAME)
        _reject_unknown(
            ancestry,
            ANCESTRY_KEYS | ({"reference_population"} if declared >= 18 else frozenset()),
            ANCESTRY_NAME,
        )
        for key in sorted(ANCESTRY_KEYS):
            _mapping(_require(ancestry, key, ANCESTRY_NAME), f"{ANCESTRY_NAME}.{key}")
        _check_ancestry_positions(ancestry, declared)
    _check_card_ancestry(entries, ancestry, declared)
    _check_polygenic_section_format(entries, declared)
    _check_carriers(entries, declared)
    if declared >= 7:
        from genetics.health.clinvar import ClinVarError, validate_lookup

        clinvar = _load_json(directory / CLINVAR_NAME)
        if declared < 13 and clinvar.get("schema_version") == 5:
            raise BundleError("ClinVar quantitative coverage requires bundle format 13")
        if declared < 8 and clinvar.get("schema_version") == 2:
            raise BundleError("ClinVar frequency calibration requires bundle format 8")
        if declared < 9 and clinvar.get("schema_version") == 3:
            raise BundleError("ClinVar PPV presentation requires bundle format 9")
        if declared < 10 and clinvar.get("schema_version") == 4:
            raise BundleError("ClinVar ACMG surfacing requires bundle format 10")
        if deep:
            try:
                validate_lookup(clinvar)
            except ClinVarError as exc:
                raise BundleError(str(exc)) from exc

    polygenic: Mapping[str, Mapping[str, Any]] | None = None
    score_names = {name for name in recorded if is_score_file_name(name)}
    if score_names and declared < SCORE_FILES_FORMAT_VERSION:
        raise BundleError(
            f"Per-card score files require bundle format {SCORE_FILES_FORMAT_VERSION}"
        )
    if declared >= SCORE_FILES_FORMAT_VERSION:
        polygenic = _read_score_files(directory, score_names)
        if deep:
            _check_polygenic(entries, polygenic, ancestry, declared, progress)
    elif declared >= PGS_FORMAT_VERSION:
        stored = _load_json(directory / PGS_NAME)
        _reject_unknown(stored, frozenset({"schema_version", "scores"}), PGS_NAME)
        if stored.get("schema_version") != 1:
            raise BundleError(f"{PGS_NAME}: unsupported schema_version")
        scores = _mapping(_require(stored, "scores", PGS_NAME), f"{PGS_NAME}.scores")
        polygenic = {
            str(key): _mapping(value, f"{PGS_NAME}.scores.{key}") for key, value in scores.items()
        }
        if deep:
            _check_polygenic(entries, polygenic, ancestry, declared, progress)
    elif any(isinstance(e, Mapping) and e.get("kind") == "polygenic" for e in entries):
        raise BundleError(f"Polygenic cards require bundle format {PGS_FORMAT_VERSION}")

    for entry in coverage_entries:
        if entry["computation"].get("result") != (
            None if clinvar is None else clinvar.get("coverage")
        ):
            raise BundleError("ClinVar coverage card disagrees with saved lookup")

    pgx = None
    if declared >= PGX_FORMAT_VERSION:
        from genetics.pgx.calling import CallingError, validate_execution

        pgx = _load_json(directory / PGX_NAME)
        if deep:
            saved_doses = (imputation_provenance or {}).get("status") == "recorded"
            if progress and saved_doses:
                progress("Checking the PGx calls against every saved imputed dose")
            try:
                validate_execution(
                    pgx,
                    sex=_load_json(directory / QC_NAME)["sex"]["inferred"],
                    imputation_mode=(imputation or {}).get("mode", "not_recorded"),
                    native_dosages=imputation_snapshot.iter_saved(
                        directory, imputation_provenance, progress
                    )
                    if saved_doses and imputation_provenance is not None
                    else None,
                )
            except (CallingError, ImputationError, KeyError, TypeError) as exc:
                raise BundleError("Saved PGx record is inconsistent with its run.") from exc

    hla = None
    if declared >= HLA_FORMAT_VERSION:
        from genetics.hla.calling import validate as validate_hla
        from genetics.hla.models import HLAError

        hla = _load_json(directory / HLA_NAME)
        try:
            validate_hla(hla, schema_version=_hla_schema(declared))
        except HLAError as exc:
            raise BundleError("Saved HLA evidence is invalid.") from exc
        _check_hla_ancestry(hla, ancestry)

    entries = _check_guidelines(entries, pgx, declared)
    _check_hla_cards(entries, hla, pgx, ancestry, declared)
    return RunBundle(
        path=directory,
        run_id=str(_require(manifest, "run_id", MANIFEST_NAME)),
        format_version=declared,
        created_at=str(_require(manifest, "created_at", MANIFEST_NAME)),
        provenance=_mapping(
            _require(manifest, "provenance", MANIFEST_NAME), f"{MANIFEST_NAME}.provenance"
        ),
        qc=_load_json(directory / QC_NAME),
        cards=tuple(
            _stored_card(entry, f"{CARDS_NAME}.cards[{i}]") for i, entry in enumerate(entries)
        ),
        ancestry=ancestry,
        clinvar=clinvar,
        imputation=imputation,
        imputation_provenance=imputation_provenance,
        polygenic=polygenic,
        pgx=pgx,
        hla=hla,
    )
