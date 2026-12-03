"""Restartable tabular post-download transforms: dbSNP indices and ClinVar anchors.

Large tabular transforms use restartable Parquet chunks.  A killed process can leave a
chunk or final ``.part`` file, but never a file bearing the declared output name.  The
next run resumes after the last checkpoint and compacts the chunks atomically.  Seeking
inside gzip/bzip2 still requires decompression from the start, but completed rows are not
parsed or written again.
"""

from __future__ import annotations

import bz2
import csv
import gzip
import json
import os
import re
import shutil
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

import polars as pl

from genetics.refs.provenance import (
    PolarsType,
    ProcessError,
    ProcessProgressCallback,
    ProcessProgressEvent,
    ProcessResult,
    ProcessStatus,
    _expected_provenance,
    _inside,
    _write_json_atomic,
    _write_provenance,
    provenance_path,
    validate_provenance,
)

if TYPE_CHECKING:
    from genetics.refs.manifest import PostProcess

_RSID = re.compile(r"rs[1-9][0-9]*\Z")
_CHROMS = (*tuple(str(n) for n in range(1, 23)), "X", "Y", "MT")
_CHROM_SET = frozenset(_CHROMS)
_PARQUET_CHUNK_ROWS = 250_000
_STATE_VERSION = 2

VARIANT_INDEX_SCHEMA: Final[Mapping[str, PolarsType]] = {
    "rsid": pl.String,
    "chrom": pl.String,
    "pos_grch37": pl.UInt32,
    "ref": pl.String,
    "alts": pl.List(pl.String),
}
MERGE_TABLE_SCHEMA: Final[Mapping[str, PolarsType]] = {
    "retired_rsid": pl.String,
    "current_rsid": pl.String,
}
UNRESOLVABLE_MERGE_SCHEMA: Final[Mapping[str, PolarsType]] = {
    "retired_rsid": pl.String,
    "status": pl.String,
    "targets": pl.List(pl.String),
}
_MERGE_SOURCE_SCHEMA: Final[Mapping[str, PolarsType]] = {
    "retired_rsid": pl.String,
    "status": pl.String,
    "current_rsid": pl.String,
    "targets": pl.List(pl.String),
}


def _part_path(output: Path) -> Path:
    return output.with_name(f".{output.name}.part")


def _chunk_dir(output: Path) -> Path:
    return output.with_name(f".{output.name}.chunks")


def _validate_parquet(path: Path, schema: Mapping[str, PolarsType]) -> int:
    try:
        actual = pl.read_parquet_schema(path)
        expected = dict(schema)
        if actual != expected:
            raise ProcessError(
                f"{path.name}: schema is {dict(actual)}, expected {expected}; refusing "
                "to treat an incompatible artifact as complete"
            )
        return int(pl.scan_parquet(path).select(pl.len()).collect().item())
    except ProcessError:
        raise
    except (OSError, pl.exceptions.PolarsError) as exc:
        raise ProcessError(f"{path.name}: unreadable Parquet output ({exc})") from exc


@dataclass(frozen=True)
class _Checkpoint:
    processed: int
    chunks: int
    input_complete: bool
    output_promoted: bool


def _read_state(
    staging: Path,
    input_path: Path,
    provenance: Mapping[str, Any] | None,
    schema: Mapping[str, PolarsType],
) -> _Checkpoint:
    state_path = staging / "state.json"
    if not state_path.is_file():
        if any(staging.iterdir()):
            raise ProcessError(
                f"{staging}: contains chunk work without a checkpoint; refusing to "
                "guess which records are durable"
            )
        return _Checkpoint(0, 0, False, False)
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
        stat = input_path.stat()
        if raw.get("schema_version") != _STATE_VERSION:
            raise ProcessError("checkpoint schema version changed")
        if raw.get("input_size") != stat.st_size:
            raise ProcessError("input size changed")
        if raw.get("provenance") != provenance:
            raise ProcessError("input digest, transform version, or parameters changed")
        processed = int(raw["processed_records"])
        chunks = int(raw["chunks"])
        input_complete = raw["input_complete"]
        output_promoted = raw["output_promoted"]
        if processed < 0 or chunks < 0:
            raise ProcessError("negative checkpoint value")
        if not isinstance(input_complete, bool) or not isinstance(output_promoted, bool):
            raise ProcessError("checkpoint completion flags are malformed")
        if output_promoted and not input_complete:
            raise ProcessError("checkpoint promotes output before input completion")
        expected = {f"part-{n:08d}.parquet" for n in range(chunks)}
        actual = {p.name for p in staging.glob("part-*.parquet")}
        missing = expected - actual
        if missing:
            raise ProcessError(f"checkpoint chunk(s) are missing: {sorted(missing)}")
        chunk_rows = sum(_validate_parquet(staging / name, schema) for name in sorted(expected))
        if chunk_rows != processed:
            raise ProcessError(
                f"checkpoint records {processed} row(s), but its chunks contain {chunk_rows}"
            )
        # A kill between chunk promotion and checkpoint promotion leaves exactly this
        # shape. The checkpoint is authoritative, so those implementation-owned orphan
        # chunks are safe to discard and regenerate.
        for orphan in actual - expected:
            (staging / orphan).unlink()
        for orphan_part in staging.glob(".part-*.parquet.part"):
            orphan_part.unlink()
        return _Checkpoint(processed, chunks, input_complete, output_promoted)
    except (
        KeyError,
        OSError,
        TypeError,
        UnicodeError,
        ValueError,
        json.JSONDecodeError,
        ProcessError,
    ) as exc:
        raise ProcessError(
            f"{state_path}: cannot safely resume this transform ({exc}); remove the "
            "step's hidden chunk directory to rebuild it"
        ) from exc


def _checkpoint(
    staging: Path,
    input_path: Path,
    processed: int,
    chunks: int,
    provenance: Mapping[str, Any] | None,
    *,
    input_complete: bool = False,
    output_promoted: bool = False,
) -> None:
    stat = input_path.stat()
    _write_json_atomic(
        staging / "state.json",
        {
            "schema_version": _STATE_VERSION,
            "input_size": stat.st_size,
            "processed_records": processed,
            "chunks": chunks,
            "input_complete": input_complete,
            "output_promoted": output_promoted,
            "provenance": provenance,
        },
    )


def _cleanup_chunked_state(output: Path) -> None:
    """Remove only implementation-owned state after provenance is durable."""
    staging = _chunk_dir(output)
    if staging.is_dir():
        shutil.rmtree(staging)
    _part_path(output).unlink(missing_ok=True)


def _recover_promoted_output(
    output: Path,
    *,
    input_path: Path,
    schema: Mapping[str, PolarsType],
    provenance: Mapping[str, Any],
) -> int | None:
    """Finish provenance after a kill between output promotion and sidecar commit."""
    staging = _chunk_dir(output)
    if not output.is_file() or not staging.is_dir():
        return None
    try:
        checkpoint = _read_state(staging, input_path, provenance, schema)
        if not checkpoint.output_promoted:
            return None
        rows = _validate_parquet(output, schema)
        if rows != checkpoint.processed:
            return None
    except ProcessError:
        return None
    _write_provenance(output, provenance, rows)
    _cleanup_chunked_state(output)
    return rows


def _resume(records: Iterable[tuple[Any, ...]], processed: int) -> Iterator[tuple[Any, ...]]:
    iterator = iter(records)
    for seen in range(processed):
        try:
            next(iterator)
        except StopIteration:
            raise ProcessError(
                f"checkpoint claims {processed} records but input ended after {seen}"
            ) from None
    yield from iterator


def _write_chunked_parquet(
    records: Iterable[tuple[Any, ...]],
    *,
    input_path: Path,
    output: Path,
    schema: Mapping[str, PolarsType],
    chunk_rows: int = _PARQUET_CHUNK_ROWS,
    progress: ProcessProgressCallback | None = None,
    step_name: str = "post-process",
    provenance: Mapping[str, Any] | None = None,
    retain_staging: bool = False,
) -> int:
    """Write an iterable to Parquet with atomic chunks and a restart checkpoint."""
    if chunk_rows <= 0:
        raise ValueError("chunk_rows must be positive")
    staging = _chunk_dir(output)
    staging.mkdir(parents=True, exist_ok=True)
    try:
        checkpoint = _read_state(staging, input_path, provenance, schema)
    except ProcessError:
        # Staging is private implementation state beside the declared output. A stale
        # checkpoint must never be resumed against a different public input.
        shutil.rmtree(staging)
        staging.mkdir(parents=True)
        checkpoint = _Checkpoint(0, 0, False, False)
    processed = checkpoint.processed
    chunk_number = checkpoint.chunks
    names = list(schema)
    batch: list[tuple[Any, ...]] = []

    def flush() -> None:
        nonlocal chunk_number
        if not batch:
            return
        final = staging / f"part-{chunk_number:08d}.parquet"
        part = _part_path(final)
        pl.DataFrame(batch, schema=schema, orient="row").write_parquet(part)
        _validate_parquet(part, schema)
        os.replace(part, final)
        chunk_number += 1
        _checkpoint(staging, input_path, processed, chunk_number, provenance)
        if progress is not None:
            progress(ProcessProgressEvent(step_name, processed))
        batch.clear()

    if not checkpoint.input_complete:
        for record in _resume(records, processed):
            if len(record) != len(names):
                raise ProcessError(
                    f"transform emitted {len(record)} values for {len(names)} columns"
                )
            batch.append(record)
            processed += 1
            if len(batch) >= chunk_rows:
                flush()
        flush()
        _checkpoint(
            staging,
            input_path,
            processed,
            chunk_number,
            provenance,
            input_complete=True,
        )

    chunks = sorted(staging.glob("part-*.parquet"))
    part_output = _part_path(output)
    part_output.unlink(missing_ok=True)
    if chunks:
        pl.scan_parquet(chunks).sink_parquet(part_output, maintain_order=True, mkdir=True)
    else:
        pl.DataFrame(schema=schema).write_parquet(part_output)
    rows = _validate_parquet(part_output, schema)
    if rows != processed:
        raise ProcessError(
            f"{output.name}: compacted {rows} rows but checkpoint records {processed}"
        )
    os.replace(part_output, output)
    _checkpoint(
        staging,
        input_path,
        processed,
        chunk_number,
        provenance,
        input_complete=True,
        output_promoted=True,
    )
    if not retain_staging:
        _cleanup_chunked_state(output)
    return rows


def _canonical_chrom(accession: str) -> str | None:
    stem = accession.partition(".")[0]
    if stem == "NC_012920":
        return "MT"
    if not stem.startswith("NC_"):
        return None
    try:
        number = int(stem[3:])
    except ValueError:
        return None
    if 1 <= number <= 22:
        return str(number)
    return {23: "X", 24: "Y"}.get(number)


def _vcf_records(path: Path) -> Iterator[tuple[str, str, int, str, list[str]]]:
    with gzip.open(path, "rt", encoding="utf-8", newline="") as handle:
        for line_number, line in enumerate(handle, start=1):
            if line.startswith("#"):
                continue
            fields = line.rstrip("\r\n").split("\t", 5)
            if len(fields) != 6:
                raise ProcessError(f"{path.name}: malformed VCF record at line {line_number}")
            accession, pos_text, rsid, ref, alt_text, _ = fields
            chrom = _canonical_chrom(accession)
            if chrom is None:
                continue
            if not _RSID.fullmatch(rsid):
                raise ProcessError(
                    f"{path.name}: non-current rsID field at line {line_number}; "
                    "the variant index cannot guess an identifier"
                )
            try:
                pos = int(pos_text)
            except ValueError:
                raise ProcessError(
                    f"{path.name}: non-integer VCF position at line {line_number}"
                ) from None
            if not 0 < pos < 2**32:
                raise ProcessError(f"{path.name}: invalid VCF position at line {line_number}")
            # VCF uses a lone ``.`` ALT to mean that no alternate allele is specified.
            # dbSNP includes such non-variant RefSNP placements in its release VCF; they
            # are valid VCF records, but cannot contribute an allele-bearing variant to
            # this index. A dot inside a comma-delimited ALT list is not that sentinel
            # and remains malformed, as does an actually empty field.
            if alt_text == ".":
                continue
            alts = alt_text.split(",")
            if not ref or any(not alt or alt == "." for alt in alts):
                raise ProcessError(f"{path.name}: empty allele at line {line_number}")
            yield rsid, chrom, pos, ref, alts


def _merge_records(path: Path) -> Iterator[tuple[str, str, str | None, list[str]]]:
    previous_retired = 0
    with bz2.open(path, "rt", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            try:
                raw = json.loads(line)
                retired_number = int(raw["refsnp_id"])
                merged_into = raw["merged_snapshot_data"]["merged_into"]
                if not isinstance(merged_into, Sequence) or isinstance(merged_into, str):
                    raise TypeError("merged_into is not an array")
                target_numbers = [int(value) for value in merged_into]
            except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
                raise ProcessError(
                    f"{path.name}: malformed RefSNP merge object at line {line_number} ({exc})"
                ) from exc
            if retired_number <= 0 or any(target <= 0 for target in target_numbers):
                raise ProcessError(f"{path.name}: non-positive rsID at line {line_number}")
            # NCBI publishes refsnp-merged in ascending refsnp_id order. Enforcing that
            # streaming invariant detects duplicate IDs (and a publisher ordering
            # change) in constant memory; a full string group-by over tens of millions
            # of records is not a production-safe uniqueness check.
            if retired_number <= previous_retired:
                relation = "duplicate" if retired_number == previous_retired else "out-of-order"
                raise ProcessError(
                    f"{path.name}: {relation} retired rsID rs{retired_number} at line {line_number}"
                )
            previous_retired = retired_number
            retired = f"rs{retired_number}"
            targets = [f"rs{target}" for target in target_numbers]
            if len(targets) == 1:
                if targets[0] == retired:
                    raise ProcessError(
                        f"{path.name}: self-merge at line {line_number} for {retired}"
                    )
                yield retired, "resolved", targets[0], targets
            elif not targets:
                yield retired, "no-current-target", None, targets
            else:
                yield retired, "multiple-current-targets", None, targets


@dataclass(frozen=True)
class _AnchorSide:
    chrom: str
    pos: int
    gene: str


def _clinvar_pairs(path: Path) -> Iterator[tuple[str, _AnchorSide, _AnchorSide]]:
    """Yield dual-build rows from AlleleID-grouped ``variant_summary``.

    ClinVar publishes this table in AlleleID order, with the assembly rows for an allele
    adjacent. Checking that order lets this stay streaming rather than retaining millions
    of clinical rows. If the publisher changes the order, extraction fails visibly.
    """
    with gzip.open(path, "rt", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle, delimiter="\t")
        required = {
            "#AlleleID",
            "Type",
            "GeneSymbol",
            "RS# (dbSNP)",
            "Assembly",
            "Chromosome",
            "Start",
            "Stop",
            "ReferenceAlleleVCF",
            "AlternateAlleleVCF",
        }
        missing = sorted(required - set(reader.fieldnames or ()))
        if missing:
            raise ProcessError(f"{path.name}: missing ClinVar column(s): {', '.join(missing)}")
        current_allele: int | None = None
        current_rsid: str | None = None
        builds: dict[str, dict[tuple[str, int], set[str]]] = {}

        def completed() -> tuple[str, _AnchorSide, _AnchorSide] | None:
            def unique_side(assembly: str) -> _AnchorSide | None:
                placements = builds.get(assembly, {})
                if len(placements) != 1:
                    return None
                (chrom, pos), genes = next(iter(placements.items()))
                gene = "|".join(sorted(gene for gene in genes if gene != "-")) or "-"
                return _AnchorSide(chrom=chrom, pos=pos, gene=gene)

            side37 = unique_side("GRCh37")
            side38 = unique_side("GRCh38")
            if (
                current_rsid is None
                or side37 is None
                or side38 is None
                or side37.chrom != side38.chrom
            ):
                return None
            return current_rsid, side37, side38

        for line_number, row in enumerate(reader, start=2):
            try:
                allele_id = int(row["#AlleleID"])
            except ValueError:
                raise ProcessError(f"{path.name}: invalid AlleleID at line {line_number}") from None
            if current_allele is not None and allele_id < current_allele:
                raise ProcessError(
                    f"{path.name}: AlleleID order changed at line {line_number}; "
                    "cannot pair assemblies with the streaming extractor"
                )
            if current_allele is not None and allele_id != current_allele:
                candidate = completed()
                if candidate is not None:
                    yield candidate
                current_rsid = None
                builds = {}
            current_allele = allele_id

            assembly = row["Assembly"]
            if assembly not in {"GRCh37", "GRCh38"}:
                continue
            chrom = row["Chromosome"]
            if chrom not in _CHROM_SET:
                continue
            # Current ClinVar exports retain the legacy allele columns but populate them
            # with ``na``. The assembly-normalized VCF columns carry the actual bases.
            ref = row["ReferenceAlleleVCF"]
            alt = row["AlternateAlleleVCF"]
            if row["Type"] != "single nucleotide variant" or len(ref) != 1 or len(alt) != 1:
                continue
            raw_rsid = row["RS# (dbSNP)"].strip()
            if not raw_rsid.isdigit() or raw_rsid == "0":
                continue
            try:
                start, stop = int(row["Start"]), int(row["Stop"])
            except ValueError:
                raise ProcessError(
                    f"{path.name}: invalid ClinVar coordinate at line {line_number}"
                ) from None
            if start != stop or start <= 0:
                continue
            rsid = f"rs{int(raw_rsid)}"
            if current_rsid is not None and current_rsid != rsid:
                raise ProcessError(f"{path.name}: AlleleID {allele_id} carries multiple rsIDs")
            current_rsid = rsid
            gene = row["GeneSymbol"].strip() or "-"
            placements = builds.setdefault(assembly, {})
            placements.setdefault((chrom, start), set()).add(gene)

        candidate = completed()
        if candidate is not None:
            yield candidate


def _select_anchors(
    candidates: Iterable[tuple[str, _AnchorSide, _AnchorSide]], count: int
) -> list[tuple[str, _AnchorSide, _AnchorSide]]:
    if count <= 0:
        raise ProcessError("extract_build_anchors count must be positive")
    seen: dict[str, tuple[_AnchorSide, _AnchorSide]] = {}
    ambiguous: set[str] = set()
    for candidate in candidates:
        rsid, side37, side38 = candidate
        # An unchanged coordinate has no discriminatory power and, because check_build
        # tests GRCh37 first, would incorrectly count a GRCh38 file as a GRCh37 match.
        if side37.pos == side38.pos:
            continue
        if rsid in ambiguous:
            continue
        previous = seen.get(rsid)
        if previous is not None:
            previous37, previous38 = previous
            same_placements = (previous37.chrom, previous37.pos) == (side37.chrom, side37.pos) and (
                previous38.chrom,
                previous38.pos,
            ) == (side38.chrom, side38.pos)
            if not same_placements:
                # A RefSNP can be represented by multiple ClinVar alleles or alternate
                # loci. It is unsuitable as a build discriminator unless its placement
                # is unique across the whole source, so remove it rather than choosing
                # one locus arbitrarily or aborting extraction of every other anchor.
                ambiguous.add(rsid)
                del seen[rsid]
            continue
        seen[rsid] = (side37, side38)
    by_chrom: dict[str, list[tuple[str, _AnchorSide, _AnchorSide]]] = {
        chrom: [] for chrom in _CHROMS
    }
    for rsid, (side37, side38) in seen.items():
        candidate = (rsid, side37, side38)
        rows = by_chrom[side37.chrom]
        rows.append(candidate)
        # Only low rsIDs can survive the final choice. Bound memory even if ClinVar grows
        # to millions of paired records.
        if len(rows) > count * 2:
            rows.sort(key=lambda item: int(item[0][2:]))
            del rows[count:]
    for rows in by_chrom.values():
        rows.sort(key=lambda item: int(item[0][2:]))
    selected: list[tuple[str, _AnchorSide, _AnchorSide]] = []
    offset = 0
    while len(selected) < count:
        added = False
        for chrom in _CHROMS:
            rows = by_chrom[chrom]
            if offset < len(rows):
                selected.append(rows[offset])
                added = True
                if len(selected) == count:
                    break
        if not added:
            break
        offset += 1
    if len(selected) < count:
        raise ProcessError(
            f"ClinVar supplied only {len(selected)} unambiguous dual-build SNV anchors; "
            f"manifest requested {count}"
        )
    return selected


def _run_parquet(
    declared: PostProcess,
    source_dir: Path,
    *,
    records: Callable[[Path], Iterable[tuple[Any, ...]]],
    schema: Mapping[str, PolarsType],
    verify_only: bool,
    progress: ProcessProgressCallback | None,
    input_sha256: str,
) -> ProcessResult:
    input_path = _inside(source_dir, declared.params["input"], label="input")
    output = _inside(source_dir, declared.params["output"], label="output")
    if not input_path.is_file():
        return ProcessResult(
            declared.step,
            ProcessStatus.FAILED,
            str(declared.params["output"]),
            detail=f"input {input_path.name} is missing",
        )
    expected_provenance = _expected_provenance(declared, input_path, input_sha256)
    if output.is_file():
        try:
            rows = _validate_parquet(output, schema)
            validate_provenance(output, expected=expected_provenance, actual_rows=rows)
        except ProcessError as exc:
            if verify_only:
                return ProcessResult(
                    declared.step,
                    ProcessStatus.FAILED,
                    str(declared.params["output"]),
                    detail=str(exc),
                )
        else:
            if not verify_only:
                _cleanup_chunked_state(output)
            status = ProcessStatus.VERIFIED if verify_only else ProcessStatus.ALREADY_PRESENT
            return ProcessResult(declared.step, status, str(declared.params["output"]), rows)
    if verify_only:
        # Not built yet is not the same as broken. `refs status` already reports this
        # state as "processing-required" and stays green; reporting FAILED here made
        # `refs verify` exit non-zero and call every checksum-verified download of a
        # 28 GB source broken, so the two commands disagreed about whether the tree was
        # healthy. A *present* artifact that does not validate still fails, above.
        return ProcessResult(
            declared.step,
            ProcessStatus.PENDING,
            str(declared.params["output"]),
            detail="not built yet; run `genetics refs fetch` for this source",
        )
    try:
        recovered_rows = _recover_promoted_output(
            output,
            input_path=input_path,
            schema=schema,
            provenance=expected_provenance,
        )
        if recovered_rows is not None:
            return ProcessResult(
                declared.step,
                ProcessStatus.CREATED,
                str(declared.params["output"]),
                recovered_rows,
                detail="recovered a promoted output and completed its provenance",
            )
        rows = _write_chunked_parquet(
            records(input_path),
            input_path=input_path,
            output=output,
            schema=schema,
            progress=progress,
            step_name=declared.step,
            provenance=expected_provenance,
            retain_staging=True,
        )
        _write_provenance(output, expected_provenance, rows)
        _cleanup_chunked_state(output)
    except (OSError, pl.exceptions.PolarsError, ProcessError) as exc:
        return ProcessResult(
            declared.step,
            ProcessStatus.FAILED,
            str(declared.params["output"]),
            detail=str(exc),
        )
    return ProcessResult(declared.step, ProcessStatus.CREATED, str(declared.params["output"]), rows)


def _run_merges(
    declared: PostProcess,
    source_dir: Path,
    *,
    verify_only: bool,
    progress: ProcessProgressCallback | None,
    input_sha256: str,
    records: Callable[[Path], Iterable[tuple[Any, ...]]] = _merge_records,
) -> ProcessResult:
    """Classify every dbSNP merge without inventing a target for ambiguous records."""
    input_path = _inside(source_dir, declared.params["input"], label="input")
    output = _inside(source_dir, declared.params["output"], label="output")
    unresolved_output = _inside(
        source_dir, declared.params["unresolvable_output"], label="unresolvable output"
    )
    if not input_path.is_file():
        return ProcessResult(
            declared.step,
            ProcessStatus.FAILED,
            str(declared.params["output"]),
            detail=f"input {input_path.name} is missing",
        )

    expected = _expected_provenance(declared, input_path, input_sha256)
    unresolved_expected = _expected_provenance(
        declared, input_path, input_sha256, output_param="unresolvable_output"
    )
    if output.is_file() and unresolved_output.is_file():
        try:
            rows = _validate_parquet(output, MERGE_TABLE_SCHEMA)
            unresolved_rows = _validate_parquet(unresolved_output, UNRESOLVABLE_MERGE_SCHEMA)
            validate_provenance(output, expected=expected, actual_rows=rows)
            validate_provenance(
                unresolved_output,
                expected=unresolved_expected,
                actual_rows=unresolved_rows,
            )
        except ProcessError as exc:
            if verify_only:
                return ProcessResult(
                    declared.step,
                    ProcessStatus.FAILED,
                    str(declared.params["output"]),
                    detail=str(exc),
                )
        else:
            if not verify_only:
                classified = output.with_name(f".{output.name}.classified.parquet")
                classified.unlink(missing_ok=True)
                provenance_path(classified).unlink(missing_ok=True)
                _cleanup_chunked_state(classified)
            status = ProcessStatus.VERIFIED if verify_only else ProcessStatus.ALREADY_PRESENT
            return ProcessResult(
                declared.step,
                status,
                str(declared.params["output"]),
                rows,
                detail=f"{unresolved_rows} unresolvable merge record(s)",
            )
    elif verify_only:
        # See the note on the single-output verify branches: absent is pending work, not
        # damage.
        missing = [path.name for path in (output, unresolved_output) if not path.is_file()]
        return ProcessResult(
            declared.step,
            ProcessStatus.PENDING,
            str(declared.params["output"]),
            detail=(
                f"not built yet ({', '.join(missing)}); run `genetics refs fetch` for this source"
            ),
        )

    classified = output.with_name(f".{output.name}.classified.parquet")
    classified_expected = {**expected, "output": classified.name}
    completed = False
    try:
        try:
            classified_rows = _validate_parquet(classified, _MERGE_SOURCE_SCHEMA)
            validate_provenance(
                classified,
                expected=classified_expected,
                actual_rows=classified_rows,
            )
        except ProcessError:
            recovered_rows = _recover_promoted_output(
                classified,
                input_path=input_path,
                schema=_MERGE_SOURCE_SCHEMA,
                provenance=classified_expected,
            )
            if recovered_rows is None:
                classified_rows = _write_chunked_parquet(
                    records(input_path),
                    input_path=input_path,
                    output=classified,
                    schema=_MERGE_SOURCE_SCHEMA,
                    progress=progress,
                    step_name=declared.step,
                    provenance=classified_expected,
                    retain_staging=True,
                )
                _write_provenance(classified, classified_expected, classified_rows)
                _cleanup_chunked_state(classified)
            else:
                classified_rows = recovered_rows
            validate_provenance(
                classified,
                expected=classified_expected,
                actual_rows=classified_rows,
            )
        source = pl.scan_parquet(classified)
        resolved_part = _part_path(output)
        unresolved_part = _part_path(unresolved_output)
        resolved_part.unlink(missing_ok=True)
        unresolved_part.unlink(missing_ok=True)
        source.filter(pl.col("status") == "resolved").select(
            "retired_rsid", "current_rsid"
        ).sink_parquet(resolved_part, maintain_order=True, mkdir=True)
        source.filter(pl.col("status") != "resolved").select(
            "retired_rsid", "status", "targets"
        ).sink_parquet(unresolved_part, maintain_order=True, mkdir=True)
        rows = _validate_parquet(resolved_part, MERGE_TABLE_SCHEMA)
        unresolved_rows = _validate_parquet(unresolved_part, UNRESOLVABLE_MERGE_SCHEMA)
        if rows + unresolved_rows != classified_rows:
            raise ProcessError(
                f"{classified.name}: classified {classified_rows} record(s), but the "
                f"outputs contain {rows + unresolved_rows}"
            )
        os.replace(resolved_part, output)
        os.replace(unresolved_part, unresolved_output)
        _write_provenance(output, expected, rows)
        _write_provenance(unresolved_output, unresolved_expected, unresolved_rows)
        validate_provenance(output, expected=expected, actual_rows=rows)
        validate_provenance(
            unresolved_output,
            expected=unresolved_expected,
            actual_rows=unresolved_rows,
        )
        completed = True
    except (OSError, pl.exceptions.PolarsError, ProcessError) as exc:
        return ProcessResult(
            declared.step,
            ProcessStatus.FAILED,
            str(declared.params["output"]),
            detail=str(exc),
        )
    finally:
        if completed:
            classified.unlink(missing_ok=True)
            provenance_path(classified).unlink(missing_ok=True)
            _cleanup_chunked_state(classified)
    return ProcessResult(
        declared.step,
        ProcessStatus.CREATED,
        str(declared.params["output"]),
        rows,
        detail=f"{unresolved_rows} unresolvable merge record(s)",
    )


def _run_anchors(
    declared: PostProcess,
    source_dir: Path,
    *,
    verify_only: bool,
    input_sha256: str,
) -> ProcessResult:
    from genetics.qc.build_anchors import load_anchors

    input_path = _inside(source_dir, declared.params["input"], label="input")
    output = _inside(source_dir, declared.params["output"], label="output")
    count = int(declared.params.get("count", 200))
    expected_provenance = _expected_provenance(declared, input_path, input_sha256)
    if not input_path.is_file():
        return ProcessResult(
            declared.step,
            ProcessStatus.FAILED,
            str(declared.params["output"]),
            detail=f"input {input_path.name} is missing",
        )
    if output.is_file():
        try:
            # One validation, not two. `load_anchors` already runs `validate_provenance`
            # and already enforces `expected_count`, so calling both here hashed and
            # row-counted the artifact twice on every fetch and every verify, and stated
            # the count rule in two places that could disagree.
            anchors = load_anchors(
                output,
                expected_count=count,
                expected_provenance=expected_provenance,
            )
        except (OSError, TypeError, ValueError, ProcessError) as exc:
            if verify_only:
                return ProcessResult(
                    declared.step,
                    ProcessStatus.FAILED,
                    str(declared.params["output"]),
                    detail=f"{output.name}: invalid build-anchor output ({exc})",
                )
        else:
            status = ProcessStatus.VERIFIED if verify_only else ProcessStatus.ALREADY_PRESENT
            return ProcessResult(
                declared.step, status, str(declared.params["output"]), len(anchors)
            )
    if verify_only:
        # Not built yet is not the same as broken. `refs status` already reports this
        # state as "processing-required" and stays green; reporting FAILED here made
        # `refs verify` exit non-zero and call every checksum-verified download of a
        # 28 GB source broken, so the two commands disagreed about whether the tree was
        # healthy. A *present* artifact that does not validate still fails, above.
        return ProcessResult(
            declared.step,
            ProcessStatus.PENDING,
            str(declared.params["output"]),
            detail="not built yet; run `genetics refs fetch` for this source",
        )
    try:
        selected = _select_anchors(_clinvar_pairs(input_path), count)
        source_text = (
            f"ClinVar rolling {input_path.name} public export (input sha256 {input_sha256})"
        )
        payload = {
            "schema_version": 1,
            "source": source_text,
            "anchors": [
                {
                    "rsid": rsid,
                    "chrom": side37.chrom,
                    "pos_grch37": side37.pos,
                    "pos_grch38": side38.pos,
                    "gene": side37.gene,
                    "source": source_text,
                }
                for rsid, side37, side38 in selected
            ],
        }
        _write_json_atomic(output, payload)
        _write_provenance(output, expected_provenance, count)
        if len(load_anchors(output, expected_count=count)) != count:
            raise ProcessError(f"{output.name}: generated anchor count changed during validation")
    except (OSError, ProcessError, ValueError) as exc:
        return ProcessResult(
            declared.step,
            ProcessStatus.FAILED,
            str(declared.params["output"]),
            detail=str(exc),
        )
    return ProcessResult(
        declared.step, ProcessStatus.CREATED, str(declared.params["output"]), count
    )
