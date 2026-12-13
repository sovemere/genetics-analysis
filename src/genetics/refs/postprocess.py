"""Declared and executable post-download processing steps.

The manifest is the plan; this module is the executor.  A step is only marked
``implemented`` when :func:`run` has a real implementation, and fetch/verify both report
its output state.  Outputs are written beside the public source payload, through a
strict containment check, and promoted with ``os.replace`` only after validation.

The step registry and provenance contract live in :mod:`genetics.refs.provenance`,
restartable tabular transforms in :mod:`genetics.refs.tabular`, and PLINK 2 reference-panel
builds in :mod:`genetics.refs.panels`.  This module dispatches :func:`run` and re-exports
the shared API.

No step here reads a genotype export.  Outputs are derived solely from public reference
data and therefore stay under ``data/references``.  Future steps marked
``output_is_genotype_derived`` must instead be given a cache root outside the repository.
"""

from __future__ import annotations

import csv
import os
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING

import polars as pl

from genetics.refs import provenance as _provenance
from genetics.refs.panels import (
    _MODERN_PANEL_MIN_GROUP as _MODERN_PANEL_MIN_GROUP,
)
from genetics.refs.panels import (
    _resolve_min_group as _resolve_min_group,
)
from genetics.refs.panels import (
    _run_modern_panel,
    _run_pca_subset,
)
from genetics.refs.panels import (
    _write_long_range_ld_bed as _write_long_range_ld_bed,
)
from genetics.refs.panels import (
    aadr_input_paths as aadr_input_paths,
)
from genetics.refs.provenance import (
    _DIGEST_CACHE as _DIGEST_CACHE,
)
from genetics.refs.provenance import (
    _PROVENANCE_VERSION as _PROVENANCE_VERSION,
)
from genetics.refs.provenance import (
    STEPS as STEPS,
)
from genetics.refs.provenance import (
    PolarsType as PolarsType,
)
from genetics.refs.provenance import (
    ProcessError as ProcessError,
)
from genetics.refs.provenance import (
    ProcessProgressCallback as ProcessProgressCallback,
)
from genetics.refs.provenance import (
    ProcessProgressEvent as ProcessProgressEvent,
)
from genetics.refs.provenance import (
    ProcessResult as ProcessResult,
)
from genetics.refs.provenance import (
    ProcessStatus as ProcessStatus,
)
from genetics.refs.provenance import (
    Step as Step,
)
from genetics.refs.provenance import (
    UnknownStepError as UnknownStepError,
)
from genetics.refs.provenance import (
    _artifact_rows as _artifact_rows,
)
from genetics.refs.provenance import (
    _cached_sha256 as _cached_sha256,
)
from genetics.refs.provenance import (
    _expected_provenance as _expected_provenance,
)
from genetics.refs.provenance import (
    _inside as _inside,
)
from genetics.refs.provenance import (
    _sha256 as _sha256,
)
from genetics.refs.provenance import (
    _write_json_atomic as _write_json_atomic,
)
from genetics.refs.provenance import (
    _write_provenance as _write_provenance,
)
from genetics.refs.provenance import (
    declared_artifact_provenance as declared_artifact_provenance,
)
from genetics.refs.provenance import (
    estimated_workspace_bytes as estimated_workspace_bytes,
)
from genetics.refs.provenance import (
    get as get,
)
from genetics.refs.provenance import (
    provenance_path as provenance_path,
)
from genetics.refs.provenance import (
    validate_provenance as validate_provenance,
)
from genetics.refs.tabular import (
    MERGE_TABLE_SCHEMA as MERGE_TABLE_SCHEMA,
)
from genetics.refs.tabular import (
    UNRESOLVABLE_MERGE_SCHEMA as UNRESOLVABLE_MERGE_SCHEMA,
)
from genetics.refs.tabular import (
    VARIANT_INDEX_SCHEMA as VARIANT_INDEX_SCHEMA,
)
from genetics.refs.tabular import (
    _AnchorSide as _AnchorSide,
)
from genetics.refs.tabular import (
    _clinvar_pairs as _clinvar_pairs,
)
from genetics.refs.tabular import (
    _merge_records as _merge_records,
)
from genetics.refs.tabular import (
    _part_path as _part_path,
)
from genetics.refs.tabular import (
    _run_anchors,
    _run_merges,
)
from genetics.refs.tabular import (
    _run_parquet as _run_parquet,
)
from genetics.refs.tabular import (
    _select_anchors as _select_anchors,
)
from genetics.refs.tabular import (
    _vcf_records as _vcf_records,
)
from genetics.refs.tabular import (
    _write_chunked_parquet as _write_chunked_parquet,
)

if TYPE_CHECKING:
    from genetics.refs.manifest import PostProcess, Source

# Retained as an explicit attribute for callers/tests referencing ``postprocess.os``.
_OS_MODULE = os


def _run_pgs_licenses(
    declared: PostProcess,
    source_dir: Path,
    input_name: str,
    *,
    verify_only: bool,
    input_sha256: str,
) -> ProcessResult:
    from genetics.pgs.catalog import Catalog, PgsError

    output_name = str(declared.params["output"])
    output = _inside(source_dir, output_name, label="output")
    input_path = _inside(source_dir, input_name, label="input")
    expected = _expected_provenance(declared, input_path, input_sha256)
    if not input_path.is_file():
        return ProcessResult(
            declared.step, ProcessStatus.FAILED, output_name, detail="Missing PGS metadata archive."
        )
    if output.suffix != ".json":
        raise ProcessError("PGS metadata output must be JSON.")
    if output.is_file():
        try:
            catalog = Catalog.load(output, expected_provenance=expected)
        except PgsError:
            if verify_only:
                return ProcessResult(
                    declared.step,
                    ProcessStatus.FAILED,
                    output_name,
                    detail="Invalid PGS metadata index.",
                )
        else:
            return ProcessResult(
                declared.step,
                ProcessStatus.VERIFIED if verify_only else ProcessStatus.ALREADY_PRESENT,
                output_name,
                len(catalog.scores),
            )
    if verify_only:
        return ProcessResult(
            declared.step,
            ProcessStatus.PENDING,
            output_name,
            detail="PGS metadata not processed; run refs fetch for this source.",
        )
    catalog = Catalog.from_archive(input_path)
    if catalog.source["sha256"] != input_sha256:
        raise ProcessError("PGS metadata differs from the verified download.")
    _write_json_atomic(output, catalog.to_json())
    _write_provenance(output, expected, len(catalog.scores))
    Catalog.load(output, expected_provenance=expected)
    return ProcessResult(declared.step, ProcessStatus.CREATED, output_name, len(catalog.scores))


def _run_codd2021_ltl_score(
    declared: PostProcess,
    source: Source,
    source_dir: Path,
    input_name: str,
    *,
    verify_only: bool,
    input_sha256: str,
) -> ProcessResult:
    from genetics.pgs.catalog import PgsError, fingerprint
    from genetics.pgs.published import CODD2021_PGS_ID, build_codd2021_scoring_file
    from genetics.pgs.scoring import ScoringFile

    output_name = str(declared.params["output"])
    output = _inside(source_dir, output_name, label="output")
    input_path = _inside(source_dir, input_name, label="input")
    expected = _expected_provenance(declared, input_path, input_sha256)
    if not input_path.is_file():
        return ProcessResult(
            declared.step,
            ProcessStatus.FAILED,
            output_name,
            detail="Missing Codd 2021 supplementary tables workbook.",
        )
    if output.is_file():
        try:
            validate_provenance(output, expected=expected)
            summary = ScoringFile.open_published(
                output,
                manifest_source=source.id,
                license_id=source.license_id,
                metadata_source=fingerprint(input_path),
                pgs_id=CODD2021_PGS_ID,
            ).inspect()
        except (PgsError, ProcessError) as exc:
            if verify_only:
                return ProcessResult(
                    declared.step,
                    ProcessStatus.FAILED,
                    output_name,
                    detail=f"Invalid derived Codd 2021 LTL scoring file: {exc}",
                )
        else:
            return ProcessResult(
                declared.step,
                ProcessStatus.VERIFIED if verify_only else ProcessStatus.ALREADY_PRESENT,
                output_name,
                int(summary["rows"]),
            )
    if verify_only:
        return ProcessResult(
            declared.step,
            ProcessStatus.PENDING,
            output_name,
            detail="Codd 2021 LTL score not built yet; run refs fetch for this source.",
        )
    if _provenance._sha256(input_path) != input_sha256:
        raise ProcessError("Codd 2021 supplementary workbook differs from the verified download.")
    try:
        rows = build_codd2021_scoring_file(input_path, output)
        _write_provenance(output, expected, rows)
        validate_provenance(output, expected=expected)
        ScoringFile.open_published(
            output,
            manifest_source=source.id,
            license_id=source.license_id,
            metadata_source=fingerprint(input_path),
            pgs_id=CODD2021_PGS_ID,
        ).inspect()
    except PgsError as exc:
        raise ProcessError(str(exc)) from exc
    return ProcessResult(declared.step, ProcessStatus.CREATED, output_name, rows)


def run(
    source: Source,
    *,
    root: Path,
    verify_only: bool = False,
    progress: ProcessProgressCallback | None = None,
    input_digests: Mapping[str, str] | None = None,
) -> tuple[ProcessResult, ...]:
    """Run or verify every declared transform for one source, in manifest order."""
    source_dir = (root / source.id).resolve()
    results: list[ProcessResult] = []
    for declared in source.post_process:
        definition = declared.definition
        if not definition.implemented:
            results.append(
                ProcessResult(
                    declared.step,
                    ProcessStatus.PENDING,
                    detail=(f"owned by {definition.milestone or 'an unassigned milestone'}"),
                )
            )
            continue
        if definition.output_is_genotype_derived:
            results.append(
                ProcessResult(
                    declared.step,
                    ProcessStatus.FAILED,
                    detail="genotype-derived transforms require an outside-repository cache root",
                )
            )
            continue
        try:
            if declared.step in {"parse_pharmgkb_annotations", "parse_cpic_database"}:
                from genetics.pgx.sources import run_ingestion

                results.append(
                    run_ingestion(
                        declared,
                        source,
                        source_dir,
                        verify_only=verify_only,
                        input_digests=input_digests,
                    )
                )
                if results[-1].status is ProcessStatus.FAILED:
                    break
                continue
            if declared.step in {"convert_to_bref3", "prepare_genetic_maps"}:
                from genetics.refs.imputation import run_preparation

                results.append(
                    run_preparation(
                        declared,
                        source,
                        source_dir,
                        verify_only=verify_only,
                        progress=progress,
                        input_digests=input_digests,
                    )
                )
                if results[-1].status is ProcessStatus.FAILED:
                    break
                continue
            if declared.step == "build_pca_marker_subset":
                # Routed before the input resolution below, which assumes one named input
                # file: this step's input is the whole set of per-autosome VCFs and its
                # provenance digest is taken over all of them together.
                #
                # Inside the try, not before it. The executor catches what it can predict,
                # and this is the net for what it cannot -- an unreadable companion file
                # caught mid-validation, say. Dispatching ahead of the try would have made
                # this the one step whose unexpected failure escaped `run()` as a traceback
                # instead of a FAILED result, and `refs fetch` would have died on it rather
                # than reporting it.
                results.append(
                    _run_pca_subset(
                        declared,
                        source,
                        source_dir,
                        verify_only=verify_only,
                        progress=progress,
                        input_digests=input_digests,
                    )
                )
                if results[-1].status is ProcessStatus.FAILED:
                    break
                continue
            if declared.step == "build_modern_reference_panel":
                # Routed here for the reason the step above is: four named inputs rather
                # than one, and a provenance digest taken over the set.
                results.append(
                    _run_modern_panel(
                        declared,
                        source,
                        source_dir,
                        verify_only=verify_only,
                        progress=progress,
                        input_digests=input_digests,
                    )
                )
                if results[-1].status is ProcessStatus.FAILED:
                    break
                continue
            input_name = str(
                declared.params.get("input", "pgs_all_metadata.tar.gz")
                if declared.step == "parse_pgs_score_licenses"
                else declared.params["input"]
            )
            input_path = _inside(source_dir, input_name, label="input")
            input_sha256 = (input_digests or {}).get(input_name)
            if input_sha256 is None and input_path.is_file():
                input_sha256 = _provenance._sha256(input_path)
            if input_sha256 is None:
                input_sha256 = "0" * 64  # executor returns the clearer missing-input error
            if declared.step == "parse_pgs_score_licenses":
                result = _run_pgs_licenses(
                    declared,
                    source_dir,
                    input_name,
                    verify_only=verify_only,
                    input_sha256=input_sha256,
                )
            elif declared.step == "build_codd2021_ltl_score":
                result = _run_codd2021_ltl_score(
                    declared,
                    source,
                    source_dir,
                    input_name,
                    verify_only=verify_only,
                    input_sha256=input_sha256,
                )
            elif declared.step == "build_gnomad_frequency_index":
                from genetics.health.frequencies import INDEX_VERSION, SOURCE, FrequencyIndex

                output_name = str(declared.params["output"])
                output = _inside(source_dir, output_name, label="output")
                if not input_path.is_file():
                    result = ProcessResult(
                        declared.step,
                        ProcessStatus.FAILED,
                        output_name,
                        detail="gnomAD source payload is missing",
                    )
                elif verify_only and not output.is_file():
                    result = ProcessResult(
                        declared.step,
                        ProcessStatus.PENDING,
                        output_name,
                        detail="not built yet; run `genetics refs fetch` for this source",
                    )
                else:
                    present = output.is_file()
                    expected = {
                        "source": SOURCE,
                        "version": source.version,
                        "build": "GRCh37",
                        "filename": input_path.name,
                        "sha256": input_sha256,
                        "index_schema_version": INDEX_VERSION,
                    }
                    callback = (
                        (
                            lambda message, step_name=declared.step: progress(
                                ProcessProgressEvent(
                                    step_name,
                                    int(message.rsplit(":", 1)[-1].split()[0].replace(",", ""))
                                    if message.startswith("gnomAD frequency index:")
                                    else 0,
                                )
                            )
                        )
                        if progress
                        else None
                    )
                    index = (
                        FrequencyIndex.open(output, expected=expected)
                        if verify_only
                        else FrequencyIndex.build(
                            input_path,
                            output=output,
                            version=source.version,
                            input_sha256=input_sha256,
                            progress=callback,
                        )
                    )
                    status = (
                        ProcessStatus.VERIFIED
                        if verify_only
                        else ProcessStatus.ALREADY_PRESENT
                        if present
                        else ProcessStatus.CREATED
                    )
                    result = ProcessResult(
                        declared.step, status, output_name, int(index.provenance["records"])
                    )
            elif declared.step == "build_gnomad_coverage_index":
                from genetics.health.gnomad_coverage import (
                    COVERAGE_INDEX_VERSION,
                    COVERAGE_SOURCE,
                    MIN_OVER_20_FRACTION,
                    CoverageIndex,
                )

                output_name = str(declared.params["output"])
                output = _inside(source_dir, output_name, label="output")
                if not input_path.is_file():
                    result = ProcessResult(
                        declared.step,
                        ProcessStatus.FAILED,
                        output_name,
                        detail="gnomAD coverage payload is missing",
                    )
                elif verify_only and not output.is_file():
                    result = ProcessResult(
                        declared.step,
                        ProcessStatus.PENDING,
                        output_name,
                        detail="not built yet; run `genetics refs fetch` for this source",
                    )
                else:
                    present = output.is_file()
                    expected = {
                        "source": COVERAGE_SOURCE,
                        "version": source.version,
                        "build": "GRCh37",
                        "filename": input_path.name,
                        "sha256": input_sha256,
                        "index_schema_version": COVERAGE_INDEX_VERSION,
                        "min_over_20": MIN_OVER_20_FRACTION,
                    }
                    callback = (
                        (
                            lambda message, step_name=declared.step: progress(
                                ProcessProgressEvent(
                                    step_name,
                                    int(message.rsplit(":", 1)[-1].split()[0].replace(",", ""))
                                    if message.startswith("gnomAD coverage index:")
                                    else 0,
                                )
                            )
                        )
                        if progress
                        else None
                    )
                    cov_index = (
                        CoverageIndex.open(output, expected=expected)
                        if verify_only
                        else CoverageIndex.build(
                            input_path,
                            output=output,
                            version=source.version,
                            input_sha256=input_sha256,
                            progress=callback,
                        )
                    )
                    status = (
                        ProcessStatus.VERIFIED
                        if verify_only
                        else ProcessStatus.ALREADY_PRESENT
                        if present
                        else ProcessStatus.CREATED
                    )
                    result = ProcessResult(
                        declared.step, status, output_name, int(cov_index.provenance["intervals"])
                    )
            elif declared.step == "extract_rsid_merge_table":
                result = _run_merges(
                    declared,
                    source_dir,
                    verify_only=verify_only,
                    progress=progress,
                    input_sha256=input_sha256,
                    records=_merge_records,
                )
            elif declared.step == "extract_dbsnp_variant_index":
                result = _run_parquet(
                    declared,
                    source_dir,
                    records=_vcf_records,
                    schema=VARIANT_INDEX_SCHEMA,
                    verify_only=verify_only,
                    progress=progress,
                    input_sha256=input_sha256,
                )
            elif declared.step == "extract_build_anchors":
                result = _run_anchors(
                    declared,
                    source_dir,
                    verify_only=verify_only,
                    input_sha256=input_sha256,
                )
            else:  # pragma: no cover - guarded by assert_registry_is_honest.
                result = ProcessResult(
                    declared.step,
                    ProcessStatus.FAILED,
                    detail="step is marked implemented but has no executor",
                )
        except (
            EOFError,
            OSError,
            TypeError,
            UnicodeError,
            ValueError,
            csv.Error,
            pl.exceptions.PolarsError,
            ProcessError,
        ) as exc:
            result = ProcessResult(
                declared.step,
                ProcessStatus.FAILED,
                output=(str(declared.params["output"]) if "output" in declared.params else None),
                detail=str(exc),
            )
        results.append(result)
        if result.status is ProcessStatus.FAILED:
            break
    return tuple(results)


def assert_registry_is_honest() -> None:
    """Fail if a step claims implementation without an executor branch."""
    executable = {
        "extract_rsid_merge_table",
        "extract_dbsnp_variant_index",
        "extract_build_anchors",
        "build_pca_marker_subset",
        "build_modern_reference_panel",
        "build_gnomad_frequency_index",
        "build_gnomad_coverage_index",
        "convert_to_bref3",
        "prepare_genetic_maps",
        "parse_pgs_score_licenses",
        "build_codd2021_ltl_score",
        "parse_pharmgkb_annotations",
        "parse_cpic_database",
    }
    claimed = {name for name, step in STEPS.items() if step.implemented}
    if claimed != executable:
        raise AssertionError(
            f"post-process registry/executor drift: claimed={sorted(claimed)}, "
            f"executable={sorted(executable)}"
        )
