"""Post-processing step registry, provenance sidecars, and shared artifact utilities.

This module owns the declarative step table (:data:`STEPS`), the result/error types,
strict source-directory containment, atomic JSON writing, and SHA-256 provenance
validation shared across every post-download transform in :mod:`genetics.refs`.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import tempfile
import zlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, TypeAlias

import polars as pl

if TYPE_CHECKING:
    from genetics.refs.manifest import PostProcess, Source


@dataclass(frozen=True)
class Step:
    """One named transformation a source may declare."""

    name: str
    summary: str
    required_params: tuple[str, ...] = ()
    optional_params: tuple[str, ...] = ()
    implemented: bool = False
    milestone: str = ""
    output_is_genotype_derived: bool = False
    transform_version: int = 1
    workspace_multiplier: float = 0.0


_STEPS: tuple[Step, ...] = (
    Step(
        name="verify_publisher_md5",
        summary="Check a payload against the publisher's separately fetched md5.",
        required_params=("md5_url",),
        milestone="M2.2",
    ),
    Step(
        name="extract_zip",
        summary="Unpack a zip archive into the source's directory.",
        optional_params=("members",),
        milestone="M2.2",
    ),
    Step(
        name="extract_tar",
        summary="Unpack a tar/tar.gz archive into the source's directory.",
        optional_params=("members",),
        milestone="M2.2",
    ),
    Step(
        name="subset_vcf_to_array_positions",
        summary="Stream a sites VCF into a lookup table for selected array/card loci.",
        required_params=("output",),
        optional_params=("info_fields",),
        milestone="M7.2",
        output_is_genotype_derived=True,
    ),
    Step(
        name="build_gnomad_frequency_index",
        summary="Build a complete public GRCh37 sites frequency index; no sample subset.",
        required_params=("input", "output"),
        implemented=True,
        milestone="M7.2",
        workspace_multiplier=0.75,
    ),
    Step(
        name="build_gnomad_coverage_index",
        summary="Collapse well-covered autosomal gnomAD exome bases into an interval index.",
        required_params=("input", "output"),
        implemented=True,
        milestone="v1.1",
        workspace_multiplier=0.25,
    ),
    Step(
        name="extract_rsid_merge_table",
        summary="Extract retired-to-current rsID mappings from dbSNP RefSNP JSON.",
        required_params=("input", "output", "unresolvable_output"),
        implemented=True,
        milestone="M2.3",
        workspace_multiplier=4.0,
    ),
    Step(
        name="extract_dbsnp_variant_index",
        summary="Extract current rsID, GRCh37 locus and alleles from the dbSNP VCF.",
        required_params=("input", "output"),
        implemented=True,
        milestone="M3.5",
        transform_version=2,
        workspace_multiplier=4.0,
    ),
    Step(
        name="extract_build_anchors",
        summary="Pair verified GRCh37/GRCh38 coordinates from ClinVar variant_summary.",
        required_params=("input", "output"),
        optional_params=("count",),
        implemented=True,
        milestone="M2.3",
        transform_version=2,
        workspace_multiplier=0.1,
    ),
    Step(
        name="build_pca_marker_subset",
        summary="Build the LD-pruned marker subset used for PCA projection.",
        required_params=("output",),
        optional_params=("maf", "max_missing", "window", "step", "r2"),
        implemented=True,
        milestone="M5.3",
        # 2: variant IDs are synthesised as chrom:pos:ref:alt. Every artifact built before
        # this carried `.` for every marker, which no downstream step can join on.
        transform_version=2,
        # Was True until M5.3 implemented it, and the change is a decision rather than a
        # correction of a typo. The flag means "this transform reads a genotype export",
        # which is what forces an output outside the checkout. The roadmap's phrasing --
        # "on array-overlapping markers" -- is what made that look true here: an array's
        # marker list has to come from somebody's export.
        #
        # This implementation does not take one. It prunes the *panel* and nothing else,
        # so the artifact is a function of public 1000 Genomes data alone and carries no
        # information about any user; the array intersection moves to the eigenvector
        # build, where an export is genuinely in hand. That also matches what the manifest
        # entry already said out loud -- "writing a separate PCA subset beside it is not
        # [forbidden]" -- and is the reading the two had to be reconciled to.
        #
        # If this step is ever given an array marker list, the flag goes back to True and
        # the output moves out of the repository with it.
        output_is_genotype_derived=False,
        # Per-chromosome filtered pgens, their pruned copies, and the merged result all
        # live in the work directory at once. Conservative on purpose: under-reporting the
        # disk a multi-hour transform needs is the expensive direction to be wrong in.
        workspace_multiplier=1.0,
    ),
    Step(
        name="build_modern_reference_panel",
        summary="Select AADR's present-day individuals and LD-prune them into a PCA panel.",
        required_params=("output",),
        optional_params=("maf", "max_missing", "window", "step", "r2", "min_group"),
        implemented=True,
        milestone="M5.9",
        transform_version=1,
        # Same reasoning as `build_pca_marker_subset`, and it has to be re-argued rather
        # than inherited: this reads an *archive* of public present-day genotypes and no
        # user export at all. The array intersection stays where it belongs, in the
        # eigenvector build, so what lands under `data/references/` is a function of AADR
        # and of the settings recorded beside it.
        output_is_genotype_derived=False,
        # The .bed the selection writes is ~800 MB and the pruned pgen is smaller again;
        # both live in the work directory at once, beside the archive they came from.
        workspace_multiplier=0.5,
    ),
    Step(
        name="convert_to_bref3",
        summary="Convert an imputation reference panel to Beagle's bref3 format.",
        required_params=("output",),
        optional_params=("chromosomes", "memory_mb"),
        implemented=True,
        milestone="M8.2",
        workspace_multiplier=1.5,
    ),
    Step(
        name="prepare_genetic_maps",
        summary="Validate/extract complete GRCh37 HapMap PLINK genetic maps.",
        required_params=("input", "output"),
        implemented=True,
        milestone="M8.2",
        workspace_multiplier=4.0,
    ),
    Step(
        name="parse_pgs_score_licenses",
        summary="Extract each PGS Catalog score's machine-readable terms of use.",
        required_params=("output",),
        optional_params=("input",),
        implemented=True,
        milestone="M9.1",
    ),
    Step(
        name="build_codd2021_ltl_score",
        summary=(
            "Extract Codd et al. 2021 Supplementary Table 1 LTL sentinels "
            "into a format-2.0 scoring file."
        ),
        required_params=("input", "output"),
        implemented=True,
        milestone="v1.2",
        workspace_multiplier=1.0,
    ),
    Step(
        name="parse_pharmgkb_annotations",
        summary="Validate complete ClinPGx archives and ingest their tables without extraction.",
        required_params=("output",),
        implemented=True,
        milestone="M10.1",
        workspace_multiplier=30.0,
    ),
    Step(
        name="parse_cpic_database",
        summary="Read CPIC data without executing SQL; compare COPY and inserts dumps.",
        required_params=("output",),
        implemented=True,
        milestone="M10.1",
        workspace_multiplier=50.0,
    ),
)

STEPS: Final[dict[str, Step]] = {step.name: step for step in _STEPS}


class UnknownStepError(ValueError):
    """Raised for a post-processing step the registry does not define."""


class ProcessError(RuntimeError):
    """A declared transform could not produce a trustworthy output."""


class ProcessStatus(StrEnum):
    CREATED = "created"
    ALREADY_PRESENT = "already-present"
    VERIFIED = "verified"
    PENDING = "pending"
    FAILED = "failed"


@dataclass(frozen=True)
class ProcessResult:
    step: str
    status: ProcessStatus
    output: str | None = None
    rows: int | None = None
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.status not in {ProcessStatus.FAILED}


@dataclass(frozen=True)
class ProcessProgressEvent:
    step: str
    processed_rows: int


ProcessProgressCallback = Callable[[ProcessProgressEvent], None]
PolarsType: TypeAlias = pl.DataType | type[pl.DataType]

_PROVENANCE_VERSION = 2


def get(name: str) -> Step:
    """Look up a step, or raise :class:`UnknownStepError`."""
    try:
        return STEPS[name]
    except KeyError:
        known = ", ".join(sorted(STEPS))
        raise UnknownStepError(
            f"unknown post-processing step {name!r}. Define it in "
            f"genetics.refs.postprocess first. Known steps: {known}."
        ) from None


def estimated_workspace_bytes(source: Source) -> int:
    """Conservative scratch/output allowance for executable declared transforms."""
    sizes = {item.filename: item.size_bytes for item in source.files}
    total = 0
    for declared in source.post_process:
        definition = declared.definition
        if not definition.implemented:
            continue
        if "input" in declared.params:
            size = sizes.get(str(declared.params["input"]))
        else:
            # A step that names no input consumes the whole source; `build_pca_marker_subset`
            # reads all 22 autosomal VCFs. Falling through to `None` here reported a 16.75 GB
            # transform as needing no scratch space at all, which is the one answer that
            # cannot be right.
            known = [item.size_bytes for item in source.files if item.size_bytes is not None]
            size = sum(known) if known else None
        if size is not None:
            total += int(size * definition.workspace_multiplier)
    return total


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while block := handle.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


_DIGEST_CACHE: dict[tuple[str, int, int], str] = {}
"""Per-process memo for artifact digests, keyed by path, size and mtime.

Verification hashes the *whole* artifact, and the artifacts here are the largest files the
project produces -- the dbSNP variant index runs to tens of gigabytes. Every resolver
lookup and every ``MergeTable.default()`` re-validates, so ``genetics cards lint`` was
hashing tens of GB to read thirty-one rows, and a matcher run did it twice more. The check
itself is not weakened: the first read in a process is a real hash, and any rewrite the
transform performs changes size or mtime and so misses the memo. What is dropped is
re-hashing bytes this process already read and nothing has touched since.
"""


def _cached_sha256(path: Path) -> str:
    stat = path.stat()
    key = (str(path.resolve()), stat.st_size, stat.st_mtime_ns)
    cached = _DIGEST_CACHE.get(key)
    if cached is None:
        cached = _sha256(path)
        _DIGEST_CACHE[key] = cached
    return cached


def provenance_path(output: Path) -> Path:
    """Sidecar binding a derived reference artifact to its exact transform input."""
    return output.with_name(f"{output.name}.provenance.json")


def _expected_provenance(
    declared: PostProcess,
    input_path: Path,
    input_sha256: str,
    *,
    output_param: str = "output",
    input_filename: str | None = None,
) -> dict[str, Any]:
    """Build the contract a sidecar is checked against.

    ``input_filename`` overrides the name recorded for the input. It exists for
    ``build_pca_marker_subset``, whose input is 22 files rather than one: there the digest
    is taken over the ordered ``(name, sha256)`` list and the label names the set. The
    binding is the digest either way; the name is what a person reads.
    """
    definition = declared.definition
    # A JSON round trip rejects non-serializable params and gives a stable primitive tree.
    params = json.loads(json.dumps(dict(declared.params), sort_keys=True))
    return {
        "schema_version": _PROVENANCE_VERSION,
        "step": declared.step,
        "transform_version": definition.transform_version,
        "input": {
            "filename": input_filename if input_filename is not None else input_path.name,
            "sha256": input_sha256,
        },
        "params": params,
        # The basename, matching what :func:`_read_provenance` compares against. The
        # sidecar sits beside its artifact, so the directory is already established by
        # where the file is; recording the manifest-relative path here instead meant any
        # output with a directory component was written successfully and then rejected on
        # every subsequent read -- an artifact permanently reported FAILED for a mismatch
        # between two spellings of its own name.
        "output": Path(str(declared.params[output_param])).name,
    }


def declared_artifact_provenance(
    source_id: str,
    step_name: str,
    *,
    output_param: str = "output",
    output_name: str | None = None,
) -> dict[str, Any]:
    """Return the current manifest+lock contract for a default derived artifact.

    A provenance sidecar is self-consistent evidence, not an external authority: someone
    can copy an artifact and its perfectly valid sidecar from another release.  Default
    runtime consumers use this helper to bind that sidecar to the step parameters in the
    committed manifest and to the exact input SHA recorded by the committed lock.  Tests
    and explicit custom artifact APIs can continue validating generic self-provenance.
    """
    from genetics import paths
    from genetics.refs import lock as lockfile
    from genetics.refs import manifest as manifest_mod

    try:
        source = manifest_mod.load(paths.reference_manifest()).get(source_id)
        candidates = [
            declared
            for declared in source.post_process
            if declared.step == step_name
            and output_param in declared.params
            and (output_name is None or str(declared.params[output_param]) == output_name)
        ]
        if len(candidates) != 1:
            raise ProcessError(
                f"{source_id}: expected exactly one {step_name!r} declaration for "
                f"{output_param}={output_name!r}, found {len(candidates)}"
            )
        declared = candidates[0]
        if declared.step == "convert_to_bref3":
            from genetics.refs.imputation import declared_panel_provenance

            return declared_panel_provenance(source, declared)
        if declared.step in {"parse_pharmgkb_annotations", "parse_cpic_database"}:
            from genetics.pgx.sources import expected_provenance

            pgx_locked = lockfile.read(paths.reference_lock()).sources.get(source_id)
            if (
                pgx_locked is None
                or pgx_locked.version != source.version
                or pgx_locked.license_id != source.license.id
                or (source.license.needs_opt_in and not pgx_locked.opt_in_granted)
            ):
                raise ProcessError(
                    "PGx source version/license/opt-in does not match manifest.lock."
                )
            records = []
            for pgx_remote in sorted(source.files, key=lambda f: f.filename):
                item = pgx_locked.files.get(pgx_remote.filename)
                if (
                    item is None
                    or item.url != pgx_remote.url
                    or (pgx_remote.sha256 is not None and pgx_remote.sha256 != item.sha256)
                    or (
                        pgx_remote.size_bytes is not None
                        and pgx_remote.size_bytes != item.size_bytes
                    )
                ):
                    raise ProcessError("PGx locked file identity differs from the manifest.")
                records.append(
                    {
                        "filename": pgx_remote.filename,
                        "sha256": item.sha256,
                        "size_bytes": item.size_bytes,
                    }
                )
            return expected_provenance(declared, source, records)
        input_name = str(declared.params["input"])
        remote = next((item for item in source.files if item.filename == input_name), None)
        if remote is None:
            raise ProcessError(
                f"{source_id}: declared input {input_name!r} is not a lock-pinned download"
            )

        locked = lockfile.read(paths.reference_lock())
        locked_source = locked.sources.get(source_id)
        if locked_source is None:
            raise ProcessError(
                f"{source_id}: manifest.lock has no source entry; run refs fetch first"
            )
        if locked_source.version != source.version:
            raise ProcessError(
                f"{source_id}: manifest.lock records version {locked_source.version!r}, "
                f"but manifest.yaml declares {source.version!r}"
            )
        locked_file = locked_source.files.get(input_name)
        if locked_file is None:
            raise ProcessError(
                f"{source_id}: manifest.lock has no digest for {input_name!r}; run refs fetch first"
            )
        if locked_file.url != remote.url:
            raise ProcessError(
                f"{source_id}: manifest.lock URL for {input_name!r} does not match manifest.yaml"
            )
        if remote.sha256 is not None and locked_file.sha256 != remote.sha256:
            raise ProcessError(
                f"{source_id}: locked SHA for {input_name!r} does not match manifest.yaml"
            )
    except ProcessError:
        raise
    except (OSError, ValueError) as exc:
        raise ProcessError(f"cannot establish declared provenance for {source_id}: {exc}") from exc

    source_dir = (paths.references_dir() / source_id).resolve()
    input_path = _inside(source_dir, input_name, label="input")
    expected = _expected_provenance(
        declared,
        input_path,
        locked_file.sha256,
        output_param=output_param,
    )
    if declared.step == "prepare_genetic_maps":
        expected.update(source_id=source.id, source_version=source.version, build="GRCh37")
    return expected


def _read_provenance(output: Path) -> dict[str, Any]:
    sidecar = provenance_path(output)
    try:
        raw = json.loads(sidecar.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ProcessError(f"{sidecar.name}: missing or malformed artifact provenance") from exc
    if not isinstance(raw, dict):
        raise ProcessError(f"{sidecar.name}: artifact provenance must be an object")
    input_record = raw.get("input")
    input_filename = input_record.get("filename") if isinstance(input_record, dict) else None
    digest = input_record.get("sha256") if isinstance(input_record, dict) else None
    output_digest = raw.get("output_sha256")
    if (
        raw.get("schema_version") != _PROVENANCE_VERSION
        or not isinstance(raw.get("step"), str)
        or not isinstance(raw.get("transform_version"), int)
        or not isinstance(raw.get("params"), dict)
        or raw.get("output") != output.name
        or not isinstance(input_filename, str)
        or not input_filename
        or not isinstance(digest, str)
        or re.fullmatch(r"[0-9a-f]{64}", digest) is None
        or not isinstance(output_digest, str)
        or re.fullmatch(r"[0-9a-f]{64}", output_digest) is None
        or not isinstance(raw.get("rows"), int)
        or raw["rows"] < 0
    ):
        raise ProcessError(f"{sidecar.name}: incomplete artifact provenance")
    return raw


def _artifact_rows(output: Path) -> int:
    """Return the logical row count for a provenance-bearing artifact."""
    try:
        if output.suffix == ".parquet":
            return int(pl.scan_parquet(output).select(pl.len()).collect().item())
        if output.suffix == ".json":
            payload = json.loads(output.read_text(encoding="utf-8"))
            anchors = payload.get("anchors") if isinstance(payload, dict) else None
            if isinstance(anchors, list):
                return len(anchors)
            if isinstance(payload, dict) and payload.get("kind") == "pgs_score_licenses":
                scores = payload.get("scores")
                if isinstance(scores, dict):
                    return len(scores)
                raise ProcessError("Malformed PGS metadata row count")
            if isinstance(payload, dict) and payload.get("kind") in {"bref3_panel", "genetic_maps"}:
                if type(payload.get("rows")) is not int or payload["rows"] < 0:
                    raise ProcessError("Malformed prepared-reference row count")
                return int(payload["rows"])
            if isinstance(payload, dict) and payload.get("kind") in {"pgx_cpic", "pgx_annotations"}:
                from genetics.pgx.sources import validate_source

                return validate_source(payload)
        if output.suffixes[-2:] == [".txt", ".gz"]:
            with gzip.open(output, "rt", encoding="utf-8-sig", newline="") as handle:
                saw_header = False
                count = 0
                for line in handle:
                    if line.startswith("#"):
                        continue
                    if not saw_header:
                        saw_header = True
                        continue
                    count += 1
                if not saw_header:
                    raise ProcessError("Scoring artifact has no column header")
                return count
        if output.suffix == ".pgen":
            from genetics.refs.panels import _companion, _pvar_variants

            # A pgen is opaque binary whose variant count lives in the companion .pvar, so
            # "rows" is read from there. That is not a workaround: it also means a .pvar
            # swapped for one of a different length fails provenance, which hashing the
            # .pgen alone would never notice.
            return _pvar_variants(_companion(output, ".pvar"))
    except (
        OSError,
        EOFError,
        zlib.error,
        UnicodeError,
        json.JSONDecodeError,
        pl.exceptions.PolarsError,
    ) as exc:
        raise ProcessError(f"{output.name}: cannot count artifact rows ({exc})") from exc
    raise ProcessError(f"{output.name}: unsupported provenance-bearing artifact format")


def validate_provenance(
    output: Path,
    *,
    expected: Mapping[str, Any] | None = None,
    expected_step: str | None = None,
    expected_transform_version: int | None = None,
    actual_rows: int | None = None,
) -> dict[str, Any]:
    """Validate a sidecar against its artifact and optional manifest/input contract."""
    raw = _read_provenance(output)
    try:
        output_sha256 = _cached_sha256(output)
    except OSError as exc:
        raise ProcessError(f"{output.name}: cannot hash artifact ({exc})") from exc
    if raw["output_sha256"] != output_sha256:
        raise ProcessError(
            f"{provenance_path(output).name}: output digest does not match {output.name}"
        )
    rows = _artifact_rows(output) if actual_rows is None else actual_rows
    if raw["rows"] != rows:
        raise ProcessError(
            f"{provenance_path(output).name}: records {raw['rows']} row(s), "
            f"but {output.name} contains {rows}"
        )
    if expected_step is not None and raw["step"] != expected_step:
        raise ProcessError(
            f"{provenance_path(output).name}: expected step {expected_step!r}, "
            f"found {raw['step']!r}"
        )
    if (
        expected_transform_version is not None
        and raw["transform_version"] != expected_transform_version
    ):
        raise ProcessError(
            f"{provenance_path(output).name}: expected transform version "
            f"{expected_transform_version}, found {raw['transform_version']}"
        )
    if expected is not None:
        observed = {key: raw.get(key) for key in expected}
        if observed != dict(expected):
            raise ProcessError(
                f"{provenance_path(output).name}: artifact is stale for the current "
                "input, transform version, or parameters"
            )
    return raw


def _write_provenance(output: Path, expected: Mapping[str, Any], rows: int) -> None:
    _write_json_atomic(
        provenance_path(output),
        {
            **expected,
            "schema_version": _PROVENANCE_VERSION,
            "rows": rows,
            "output_sha256": _sha256(output),
        },
    )


def _inside(source_dir: Path, relative: object, *, label: str) -> Path:
    """Resolve a manifest path strictly inside its source directory."""
    text = str(relative)
    source_dir = source_dir.resolve()
    target = (source_dir / text).resolve()
    if source_dir not in target.parents:
        raise ProcessError(
            f"{label} {text!r} resolves to {target}, outside source directory {source_dir}"
        )
    return target


def _write_json_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    # A predictable scratch path may already be a symlink or hardlink. Opening
    # it with write_text truncates its other target before os.replace can help.
    # mkstemp creates an exclusive file beside the destination; replacement also
    # detaches any existing hardlinked destination without modifying its peers.
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    part = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, indent=2, sort_keys=True, allow_nan=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(part, path)
    finally:
        part.unlink(missing_ok=True)
