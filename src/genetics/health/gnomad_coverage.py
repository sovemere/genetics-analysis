"""Public gnomAD r2.1 exomes coverage index for autosomal site-absence gating (review B4).

The gnomAD sites VCF lists only variant sites; an absent row cannot by itself distinguish
an invariant site (confirmed AC=0 across ~125,748 exomes) from an uncovered intronic or
intergenic site.  This module streams the public gnomAD r2.1 exomes coverage summary TSV
once, collapses well-covered autosomal positions (``over_20 >= 0.80``, i.e. at least
~200,000 sequenced alleles at >=20x depth -- twice ``RESOLVING_ALLELE_NUMBER``) into
contiguous closed intervals, and stores them in a read-only SQLite index.

The index is built from the entire public coverage file.  Sample coordinates are queried
in memory through ``PRAGMA temp_store=MEMORY``; no sample-selected cache is ever written
into the reference tree.
"""

from __future__ import annotations

import gzip
import json
import math
import os
import re
import sqlite3
import zlib
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from genetics.health.clinvar import _hashes
from genetics.health.frequencies import FrequencyError
from genetics.ingest.schema import Chrom
from genetics.paths import references_dir

COVERAGE_SOURCE: Final[str] = "gnomad_exomes_r2_1_coverage_grch37"
COVERAGE_INDEX_VERSION: Final[int] = 1
MIN_OVER_20_FRACTION: Final[float] = 0.80
"""Minimum fraction of the 125,748 gnomAD r2.1 exome samples with >=20x depth at an
autosomal site.  At 0.80 on an autosome, over 201,000 alleles are sequenced at >=20x,
more than twice :data:`genetics.health.frequencies.RESOLVING_ALLELE_NUMBER`."""

COVERAGE_HEADER: Final[tuple[str, ...]] = (
    "chrom",
    "pos",
    "mean",
    "median",
    "over_1",
    "over_5",
    "over_10",
    "over_15",
    "over_20",
    "over_25",
    "over_30",
    "over_50",
    "over_100",
)
_OVER_20_INDEX: Final[int] = COVERAGE_HEADER.index("over_20")
_VALID_CHROMS: Final[frozenset[str]] = frozenset(c.value for c in Chrom if c is not Chrom.PAR)
COVERAGE_PROVENANCE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "source",
        "version",
        "build",
        "filename",
        "sha256",
        "index_schema_version",
        "min_over_20",
        "records",
        "intervals",
        "covered_bases",
        "max_interval_length",
    }
)
PROGRESS_ROWS: Final[int] = 1_000_000


class CoverageError(FrequencyError):
    """Invalid public gnomAD coverage file, index, or provenance."""


@contextmanager
def _building_database(path: Path) -> Iterator[sqlite3.Connection]:
    try:
        with closing(sqlite3.connect(path)) as db:
            yield db
    except sqlite3.Error as exc:
        raise CoverageError("gnomAD coverage index database is malformed or unreadable") from exc


def _parse_over_20(value: str) -> float:
    try:
        numeric = float(value)
    except ValueError:
        raise CoverageError("gnomAD coverage over_20 value is not numeric") from None
    if not math.isfinite(numeric) or not 0.0 <= numeric <= 1.0:
        raise CoverageError("gnomAD coverage over_20 value is outside [0, 1]")
    return numeric


def _iter_covered_intervals(
    path: Path,
    *,
    min_over_20: float = MIN_OVER_20_FRACTION,
    progress: Callable[[str], None] | None = None,
) -> tuple[list[tuple[str, int, int]], int, int]:
    """Stream the bgzipped coverage summary and merge contiguous well-covered autosomal bases.

    Returns ``(intervals, total_rows, covered_bases)``.  Validates the header, coordinate
    monotonicity within each chromosome block, and ``over_20`` bounds across all rows.
    Only autosomal (1-22) bases meeting ``over_20 >= min_over_20`` are emitted.
    """
    if (
        isinstance(min_over_20, bool)
        or not isinstance(min_over_20, int | float)
        or not math.isfinite(min_over_20)
        or not 0.0 < float(min_over_20) <= 1.0
    ):
        raise CoverageError("min_over_20 must be a finite fraction in (0, 1]")

    intervals: list[tuple[str, int, int]] = []
    seen_chroms: set[str] = set()
    prev_chrom: str | None = None
    prev_pos = 0
    run_chrom: str | None = None
    run_start = 0
    run_end = 0
    rows = 0
    covered_bases = 0

    try:
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            header_line = handle.readline()
            if not header_line:
                raise CoverageError("gnomAD coverage summary is empty")
            columns = tuple(header_line.rstrip("\r\n").split("\t"))
            if columns != COVERAGE_HEADER:
                raise CoverageError("gnomAD coverage summary has an unexpected column header")

            for line in handle:
                fields = line.rstrip("\r\n").split("\t")
                if len(fields) != len(COVERAGE_HEADER):
                    raise CoverageError("gnomAD coverage summary row has wrong column count")
                chrom_text = fields[0]
                if chrom_text not in _VALID_CHROMS:
                    raise CoverageError("gnomAD coverage summary has an invalid chromosome")
                pos_text = fields[1]
                if not pos_text.isascii() or not pos_text.isdigit():
                    raise CoverageError("gnomAD coverage summary has an invalid position")
                pos = int(pos_text)
                if pos <= 0 or pos > 2**32 - 1:
                    raise CoverageError("gnomAD coverage summary position is out of range")

                if chrom_text != prev_chrom:
                    if chrom_text in seen_chroms:
                        raise CoverageError("gnomAD coverage summary chromosomes are not grouped")
                    seen_chroms.add(chrom_text)
                    prev_chrom = chrom_text
                    prev_pos = pos
                else:
                    if pos <= prev_pos:
                        raise CoverageError("gnomAD coverage summary positions must increase")
                    prev_pos = pos

                over_20 = _parse_over_20(fields[_OVER_20_INDEX])
                rows += 1
                if progress and rows % PROGRESS_ROWS == 0:
                    progress(f"gnomAD coverage index: {rows:,} rows")

                if Chrom(chrom_text).is_autosome and over_20 >= min_over_20:
                    covered_bases += 1
                    if run_chrom == chrom_text and pos == run_end + 1:
                        run_end = pos
                    else:
                        if run_chrom is not None:
                            intervals.append((run_chrom, run_start, run_end))
                        run_chrom = chrom_text
                        run_start = pos
                        run_end = pos
    except (OSError, EOFError, UnicodeError, zlib.error) as exc:
        raise CoverageError("gnomAD coverage summary could not be read") from exc

    if rows == 0:
        raise CoverageError("gnomAD coverage summary contains no data rows")
    if run_chrom is not None:
        intervals.append((run_chrom, run_start, run_end))
    return intervals, rows, covered_bases


def validate_coverage_provenance(provenance: Any) -> None:
    """Validate a saved coverage-index provenance mapping."""
    if (
        not isinstance(provenance, Mapping)
        or set(provenance) != COVERAGE_PROVENANCE_KEYS
        or provenance["source"] != COVERAGE_SOURCE
        or provenance["version"] != "r2.1"
        or provenance["build"] != "GRCh37"
        or type(provenance["index_schema_version"]) is not int
        or provenance["index_schema_version"] != COVERAGE_INDEX_VERSION
        or not isinstance(provenance["filename"], str)
        or not provenance["filename"]
        or not isinstance(provenance["sha256"], str)
        or not re.fullmatch(r"[0-9a-f]{64}", provenance["sha256"])
        or isinstance(provenance["min_over_20"], bool)
        or not isinstance(provenance["min_over_20"], int | float)
        or not math.isclose(float(provenance["min_over_20"]), MIN_OVER_20_FRACTION, abs_tol=1e-12)
        or type(provenance["records"]) is not int
        or provenance["records"] <= 0
        or type(provenance["intervals"]) is not int
        or provenance["intervals"] < 0
        or type(provenance["covered_bases"]) is not int
        or provenance["covered_bases"] < 0
        or provenance["covered_bases"] > provenance["records"]
        or type(provenance["max_interval_length"]) is not int
        or provenance["max_interval_length"] < 0
    ):
        raise CoverageError("Saved gnomAD coverage provenance is malformed")
    intervals = provenance["intervals"]
    covered_bases = provenance["covered_bases"]
    max_len = provenance["max_interval_length"]
    if intervals == 0:
        if covered_bases != 0 or max_len != 0:
            raise CoverageError("Saved gnomAD coverage provenance is inconsistent")
    elif covered_bases < intervals or max_len > covered_bases - intervals:
        raise CoverageError("Saved gnomAD coverage provenance is inconsistent")


@dataclass(frozen=True)
class CoverageIndex:
    """Read-only interval index over well-covered autosomal gnomAD r2.1 exome sites."""

    path: Path
    provenance: Mapping[str, Any]

    @classmethod
    def open(
        cls, path: Path, *, expected: Mapping[str, Any], sidecar: Path | None = None
    ) -> CoverageIndex:
        try:
            provenance_path = sidecar or path.with_name(path.name + ".provenance.json")
            saved = json.loads(provenance_path.read_text(encoding="utf-8"))
            if (
                not isinstance(saved, dict)
                or set(saved) != {"provenance", "index_sha256"}
                or not isinstance(saved.get("provenance"), dict)
                or not isinstance(saved.get("index_sha256"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", saved["index_sha256"])
            ):
                raise ValueError
            provenance = saved["provenance"]
            validate_coverage_provenance(provenance)
            if any(provenance.get(k) != v for k, v in expected.items()):
                raise ValueError
            if _hashes(path)[0] != saved["index_sha256"]:
                raise ValueError
            return cls(path, provenance)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise CoverageError(
                "gnomAD coverage index or provenance is invalid; rebuild references"
            ) from exc

    @classmethod
    def build(
        cls,
        tsv_path: Path,
        *,
        output: Path,
        version: str,
        input_sha256: str,
        min_over_20: float = MIN_OVER_20_FRACTION,
        progress: Callable[[str], None] | None = None,
    ) -> CoverageIndex:
        """Build or reuse the compact interval index for the entire public coverage file."""
        contract = {
            "source": COVERAGE_SOURCE,
            "version": version,
            "build": "GRCh37",
            "filename": tsv_path.name,
            "sha256": input_sha256,
            "index_schema_version": COVERAGE_INDEX_VERSION,
            "min_over_20": float(min_over_20),
        }
        if output.is_file():
            sidecar = output.with_name(output.name + ".provenance.json")
            pending = sidecar.with_name(sidecar.name + ".tmp")
            if pending.is_file():
                try:
                    recovered = cls.open(output, expected=contract, sidecar=pending)
                except CoverageError:
                    if not sidecar.is_file():
                        raise
                else:
                    os.replace(pending, sidecar)
                    return recovered
            return cls.open(output, expected=contract)

        intervals, rows, covered_bases = _iter_covered_intervals(
            tsv_path, min_over_20=min_over_20, progress=progress
        )
        max_len = max((end - start for _, start, end in intervals), default=0)

        stage = output.with_name(output.name + ".building")
        if stage.exists():
            stage.unlink()
        output.parent.mkdir(parents=True, exist_ok=True)
        with _building_database(stage) as db:
            db.execute(
                "CREATE TABLE covered_intervals ("
                "chrom TEXT NOT NULL, "
                "start INTEGER NOT NULL, "
                "end INTEGER NOT NULL, "
                "PRIMARY KEY (chrom, start)"
                ") WITHOUT ROWID"
            )
            db.executemany("INSERT INTO covered_intervals VALUES (?, ?, ?)", intervals)
            db.commit()

        provenance = {
            **contract,
            "records": rows,
            "intervals": len(intervals),
            "covered_bases": covered_bases,
            "max_interval_length": max_len,
        }
        sidecar = output.with_name(output.name + ".provenance.json")
        temporary_sidecar = sidecar.with_name(sidecar.name + ".tmp")
        temporary_sidecar.write_text(
            json.dumps({"provenance": provenance, "index_sha256": _hashes(stage)[0]}, indent=2)
            + "\n",
            encoding="utf-8",
        )
        os.replace(stage, output)
        os.replace(temporary_sidecar, sidecar)
        return cls(output, provenance)

    def lookup(self, loci: Iterable[tuple[str, int]]) -> frozenset[tuple[str, int]]:
        """Return the subset of ``loci`` lying in well-covered autosomal exome intervals.

        Only memory-only TEMP tables receive sample loci; the index opens read-only.
        """
        queried = list(loci)
        if not queried or self.provenance["intervals"] == 0:
            return frozenset()
        max_len = int(self.provenance["max_interval_length"])
        covered: set[tuple[str, int]] = set()
        try:
            with closing(sqlite3.connect(f"{self.path.as_uri()}?mode=ro", uri=True)) as db:
                db.execute("PRAGMA temp_store=MEMORY")
                db.execute("CREATE TEMP TABLE loci (chrom TEXT, pos INTEGER, UNIQUE(chrom, pos))")
                db.executemany("INSERT OR IGNORE INTO loci VALUES (?, ?)", queried)
                for chrom, pos in db.execute(
                    "SELECT DISTINCT l.chrom, l.pos "
                    "FROM loci l JOIN covered_intervals i "
                    "ON i.chrom = l.chrom "
                    "AND i.start <= l.pos "
                    "AND i.start >= l.pos - ? "
                    "AND i.end >= l.pos",
                    (max_len,),
                ):
                    covered.add((chrom, pos))
        except (sqlite3.Error, ValueError) as exc:
            raise CoverageError("gnomAD coverage index is unreadable") from exc
        return frozenset(covered)


def default_coverage_index(
    *, progress: Callable[[str], None] | None = None
) -> CoverageIndex | None:
    """Open or build the pinned gnomAD r2.1 exome coverage index if installed; else None."""
    from genetics.refs.manifest import load

    source = load().get(COVERAGE_SOURCE)
    item = source.files[0]
    path = references_dir() / source.id / item.filename
    if not path.is_file():
        return None
    sha, md5 = _hashes(path)
    if (item.md5 and md5 != item.md5) or (item.sha256 and sha != item.sha256):
        raise CoverageError(
            "gnomAD coverage summary does not match its pinned checksum; verify references"
        )
    step = next(s for s in source.post_process if s.step == "build_gnomad_coverage_index")
    return CoverageIndex.build(
        path,
        output=path.with_name(step.params["output"]),
        version=source.version,
        input_sha256=sha,
        progress=progress,
    )
