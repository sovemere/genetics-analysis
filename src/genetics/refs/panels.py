"""PLINK 2 reference-panel transforms: 1000 Genomes PCA subset and AADR modern panel.

Both steps shell out to PLINK 2 for format conversion, LD pruning, and merging (AGENTS.md
4.9), and both read public reference archives with no personal export.  Shared filter and
pruning settings live here so the two reference spaces remain comparable.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from genetics.refs import provenance
from genetics.refs.provenance import (
    ProcessError,
    ProcessProgressCallback,
    ProcessProgressEvent,
    ProcessResult,
    ProcessStatus,
    _expected_provenance,
    _inside,
    _write_provenance,
    provenance_path,
    validate_provenance,
)

if TYPE_CHECKING:
    from genetics.external.plink2 import Plink2
    from genetics.refs.manifest import PostProcess, Source

# ---------------------------------------------------------------------------
# build_pca_marker_subset (M5.3)
# ---------------------------------------------------------------------------
#
# The one step here that shells out. Everything in tabular.py is Python and Polars over
# text; this is four PLINK 2 invocations per chromosome and a merge, because AGENTS.md 4.9
# put format conversion, LD pruning and merging inside one native binary rather than inside
# htslib.
#
# What it produces is the marker set a reference PCA is computed on: common, autosomal,
# biallelic ACGT SNPs, outside the known long-range LD regions, thinned so that no two
# markers left standing are in strong linkage. Each of those four words is doing work, and
# the reasons are on the constants below.
#
# It is deliberately *not* restricted to a consumer array's markers, though the roadmap's
# phrasing for M5.3 invites that. Two reasons. The artifact stops being a function of
# public data the moment an export chooses its contents -- see the note on the registry
# entry. And the restriction is better applied where the export already is: the eigenvector
# build can intersect this subset with the array and prune again, whereas a subset built
# against one person's chip would be wrong for the next person's.

_PCA_LONG_RANGE_LD_GRCH37: Final[tuple[tuple[str, int, int, str], ...]] = (
    ("2", 135_000_000, 137_000_000, "LCT"),
    ("6", 25_000_000, 35_000_000, "MHC"),
    ("8", 8_000_000, 12_000_000, "inv8p23"),
    ("17", 40_000_000, 45_000_000, "inv17q21"),
)
"""Regions excluded before pruning, in GRCh37 coordinates.

Long-range LD confounds a PCA rather than merely adding noise to it: a single haplotype
block spanning tens of megabases contributes enough correlated markers to claim a principal
component outright, and the resulting axis separates inversion carriers from non-carriers
while looking exactly like an ancestry axis. Price et al. (2008, Am J Hum Genet) is the
standard reference for excluding them.

**This is the conservative core of that list, not the whole of it.** The four here -- the
lactase region, the MHC, and the 8p23 and 17q21.31 inversions -- are the ones whose extents
are not in doubt. Reproducing the full table from memory is exactly the sort of
plausible-looking fabrication AGENTS.md 6 forbids, and the cost of stopping short is a few
thousand markers out of hundreds of thousands. Extend it from the paper, not from recall.
"""

_PCA_DEFAULTS: Final[Mapping[str, Any]] = {
    # Rare variants are the wrong input to a PCA twice over: their loadings are dominated
    # by drift rather than by shared ancestry, and a consumer array carries few of them
    # well. 5% is the usual floor.
    "maf": 0.05,
    # 1000 Genomes phase 3 is called at essentially 100%, so this is a tripwire for a
    # damaged input rather than a filter that does routine work.
    "max_missing": 0.02,
    # Window, step and r^2 for --indep-pairwise. A physical window rather than a variant
    # count, so the thinning does not get denser wherever the panel does.
    "window": "200kb",
    "step": 1,
    "r2": 0.2,
}
"""Effective settings when the manifest declares none.

Recorded in the provenance sidecar under ``settings`` rather than left implicit. The
alternative -- relying on ``transform_version`` alone -- means a changed default silently
leaves every existing artifact looking current, and this is an artifact somebody waits
hours for and will not rebuild on a hunch.
"""

_CHROM_IN_FILENAME: Final[re.Pattern[str]] = re.compile(r"\.chr([0-9]{1,2}|X|Y|MT|M)\.", re.I)
"""Which chromosome a panel file holds, read from the name the manifest pins.

Reading the name is safe here only because the manifest pins it and the fetcher verifies
the file's digest against that entry, so the name is as trustworthy as the bytes. It is
still cross-checked: each conversion passes ``--chr N`` for the N the name claims, so a
file whose contents disagree yields no variants and fails loudly instead of contributing
the wrong chromosome's markers.
"""


@dataclass(frozen=True)
class _PcaSettings:
    """Resolved filter and pruning settings for one run."""

    maf: float
    max_missing: float
    window: str
    step: int
    r2: float

    @classmethod
    def resolve(cls, params: Mapping[str, Any]) -> _PcaSettings:
        merged = {**_PCA_DEFAULTS, **{k: v for k, v in params.items() if k in _PCA_DEFAULTS}}
        try:
            settings = cls(
                maf=float(merged["maf"]),
                max_missing=float(merged["max_missing"]),
                window=str(merged["window"]),
                step=int(merged["step"]),
                r2=float(merged["r2"]),
            )
        except (TypeError, ValueError) as exc:
            raise ProcessError(f"build_pca_marker_subset: unusable settings ({exc})") from None
        if not 0.0 <= settings.maf < 0.5:
            raise ProcessError(f"maf must be in [0, 0.5), got {settings.maf}")
        if not 0.0 <= settings.max_missing <= 1.0:
            raise ProcessError(f"max_missing must be in [0, 1], got {settings.max_missing}")
        if not 0.0 < settings.r2 <= 1.0:
            raise ProcessError(f"r2 must be in (0, 1], got {settings.r2}")
        if settings.step < 1:
            raise ProcessError(f"step must be at least 1, got {settings.step}")
        return settings

    def as_dict(self) -> dict[str, Any]:
        return {
            "maf": self.maf,
            "max_missing": self.max_missing,
            "window": self.window,
            "step": self.step,
            "r2": self.r2,
            "long_range_ld_excluded": [
                f"{chrom}:{start}-{end}" for chrom, start, end, _ in _PCA_LONG_RANGE_LD_GRCH37
            ],
        }


@dataclass(frozen=True)
class _PanelInput:
    chrom: int
    path: Path
    sha256: str


_PGEN_COMPANIONS: Final[tuple[str, ...]] = (".pvar", ".psam")
"""A pgen is a fileset, not a file. All three are promoted and all three are digested."""


def _companion(output: Path, suffix: str) -> Path:
    return output.with_name(output.stem + suffix)


def _pvar_variants(pvar: Path) -> int:
    """Count data lines in a .pvar. Header lines start with ``#``, comments with ``##``."""
    try:
        with pvar.open("r", encoding="utf-8") as handle:
            return sum(1 for line in handle if line.strip() and not line.startswith("#"))
    except OSError as exc:
        raise ProcessError(f"{pvar.name}: cannot count variants ({exc})") from exc


def _autosomal_panel_inputs(
    source: Source, source_dir: Path, input_digests: Mapping[str, str] | None
) -> tuple[_PanelInput, ...]:
    """The source's per-autosome genotype VCFs, in chromosome order, with their digests."""
    found: list[_PanelInput] = []
    for item in source.files:
        match = _CHROM_IN_FILENAME.search(item.filename)
        if match is None:
            continue
        token = match.group(1).upper()
        if not token.isdigit() or not 1 <= int(token) <= 22:
            continue
        path = _inside(source_dir, item.filename, label="input")
        if not path.is_file():
            raise ProcessError(f"panel input {item.filename} is missing; fetch this source first")
        digest = (input_digests or {}).get(item.filename) or provenance._sha256(path)
        found.append(_PanelInput(chrom=int(token), path=path, sha256=digest))
    if not found:
        raise ProcessError(
            "no per-autosome genotype VCF found in this source. The filenames the manifest "
            "pins are what identifies them, and none matched `.chr<1-22>.`"
        )
    return tuple(sorted(found, key=lambda item: item.chrom))


def _panel_input_digest(inputs: Sequence[_PanelInput]) -> str:
    """One digest over the ordered set, so any chromosome changing invalidates the whole."""
    joined = "\n".join(f"{item.path.name} {item.sha256}" for item in inputs)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


def _write_long_range_ld_bed(path: Path) -> None:
    """Write the exclusion regions for ``--exclude bed1`` (1-based, fully closed)."""
    lines = [
        f"{chrom}\t{start}\t{end}\t{label}"
        for chrom, start, end, label in _PCA_LONG_RANGE_LD_GRCH37
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


def _pca_work_dir(output: Path) -> Path:
    """Scratch beside the output, hidden and named after it, as the chunked steps are."""
    return output.with_name(f".{output.name}.work")


def _prune_one_chromosome(
    plink: Plink2,
    item: _PanelInput,
    *,
    work: Path,
    exclusions: Path,
    settings: _PcaSettings,
    stamp: str,
) -> Path:
    """Filter, prune and extract one chromosome. Returns the pruned fileset's prefix.

    **Restartable per chromosome.** On real 1000 Genomes each pass is minutes and there are
    twenty-two of them, so losing the lot to an interrupted run three hours in is not a
    theoretical cost. The stamp binds a finished chromosome to the input digest and the
    settings that produced it, so a rerun with either changed redoes the work rather than
    trusting a file that merely exists -- which is the distinction the M2.3 chunk state
    already had to learn.
    """
    pruned = work / f"pruned{item.chrom}"
    marker = work / f"pruned{item.chrom}.stamp"
    written = all(pruned.with_suffix(s).is_file() for s in (".pgen", *_PGEN_COMPANIONS))
    if written and marker.is_file() and marker.read_text(encoding="utf-8").strip() == stamp:
        return pruned

    converted = work / f"chr{item.chrom}"
    plink.run(
        [
            "--vcf",
            str(item.path),
            "--chr",
            str(item.chrom),
            "--snps-only",
            "just-acgt",
            "--min-alleles",
            "2",
            "--max-alleles",
            "2",
            "--maf",
            str(settings.maf),
            "--geno",
            str(settings.max_missing),
            # **1000 Genomes phase 3 carries no variant IDs at all.** Not "some are
            # missing": measured on the real release, a full scan of the chromosome 1 VCF
            # found zero non-`.` IDs in any record, and all 530,434 markers surviving this
            # step's filters carried `.` likewise. That breaks two later
            # steps, and only one of them announces itself: `--indep-pairwise` refuses a
            # panel with non-unique IDs outright (exit 7), while M5.4's `--score` joins the
            # sample to the reference weights *by ID* and would simply match nothing.
            #
            # So IDs are synthesised deterministically from the site itself. chrom:pos:
            # ref:alt is unique by construction for the biallelic ACGT SNPs this step
            # keeps, reproducible from the panel alone, and -- because M5.2's harmonizer
            # copies `panel_id` into the sample's VCF -- automatically shared by both sides
            # of the join. `--set-all-var-ids` rather than `--set-missing-var-ids`: with
            # every ID missing the two are equivalent here, and setting all of them keeps
            # the artifact independent of whatever dbSNP build a future release might carry.
            "--set-all-var-ids",
            "@:#:$r:$a",
            # Applied at load, before --snps-only has filtered anything, so an indel with a
            # long allele would otherwise abort the whole conversion. Such sites get `.`
            # and are dropped by the filters below regardless.
            "--new-id-max-allele-len",
            "23",
            "missing",
            # Duplicate *records* -- same position, same alleles -- survive the above with
            # identical synthesised IDs. Excluding every copy rather than keeping the first
            # is the same rule the matcher applies to duplicate probes: with nothing to
            # choose between them, choosing is manufacturing an answer.
            "--rm-dup",
            "exclude-all",
            "--exclude",
            "bed1",
            str(exclusions),
            "--make-pgen",
            # --pmerge-list requires position-sorted inputs and says so; this is what
            # guarantees it rather than hoping the panel was written in order.
            "--sort-vars",
        ],
        out=converted,
    )
    plink.run(
        [
            "--pfile",
            str(converted),
            "--indep-pairwise",
            settings.window,
            str(settings.step),
            str(settings.r2),
        ],
        out=converted,
    )
    plink.run(
        [
            "--pfile",
            str(converted),
            "--extract",
            str(converted.with_suffix(".prune.in")),
            "--make-pgen",
        ],
        out=pruned,
    )
    marker.write_text(stamp + "\n", encoding="utf-8", newline="\n")
    for suffix in (".pgen", ".pvar", ".psam", ".prune.in", ".prune.out"):
        converted.with_suffix(suffix).unlink(missing_ok=True)
    return pruned


def _merge_pruned(plink: Plink2, prefixes: Sequence[Path], *, work: Path) -> Path:
    """Combine the per-chromosome pruned filesets into one. Returns the merged prefix."""
    if len(prefixes) == 1:
        return prefixes[0]
    listing = work / "merge-list.txt"
    listing.write_text(
        "\n".join(str(prefix) for prefix in prefixes) + "\n", encoding="utf-8", newline="\n"
    )
    merged = work / "merged"
    plink.run(["--pmerge-list", str(listing), "pfile", "--make-pgen"], out=merged)
    return merged


def _promote_fileset(prefix: Path, output: Path) -> None:
    """Move a finished pgen fileset onto the declared output name.

    ``os.replace`` per file, after every one of them exists. The module's invariant is that
    a killed run never leaves a file bearing the declared output name; building under a
    scratch prefix and moving at the end is what keeps that true for a transform whose tool
    writes wherever it is pointed.
    """
    sources = {suffix: prefix.with_suffix(suffix) for suffix in (".pgen", *_PGEN_COMPANIONS)}
    missing = [s for s, path in sources.items() if not path.is_file()]
    if missing:
        raise ProcessError(f"{output.name}: PLINK did not write {', '.join(sorted(missing))}")
    for suffix, path in sources.items():
        os.replace(path, _companion(output, suffix) if suffix != ".pgen" else output)


def _run_pca_subset(
    declared: PostProcess,
    source: Source,
    source_dir: Path,
    *,
    verify_only: bool,
    progress: ProcessProgressCallback | None,
    input_digests: Mapping[str, str] | None,
) -> ProcessResult:
    from genetics.external.plink2 import Plink2, Plink2Error

    output_name = str(declared.params["output"])
    output = _inside(source_dir, output_name, label="output")
    if output.suffix != ".pgen":
        return ProcessResult(
            declared.step,
            ProcessStatus.FAILED,
            output_name,
            detail=f"output must name a .pgen fileset, got {output_name!r}",
        )

    try:
        settings = _PcaSettings.resolve(declared.params)
        inputs = _autosomal_panel_inputs(source, source_dir, input_digests)
    except ProcessError as exc:
        if verify_only and not output.is_file():
            return ProcessResult(declared.step, ProcessStatus.PENDING, output_name, detail=str(exc))
        return ProcessResult(declared.step, ProcessStatus.FAILED, output_name, detail=str(exc))

    combined = _panel_input_digest(inputs)
    expected = {
        **_expected_provenance(
            declared,
            inputs[0].path,
            combined,
            input_filename=f"{len(inputs)} autosomal genotype VCFs",
        ),
        "settings": settings.as_dict(),
    }

    if output.is_file():
        try:
            recorded = validate_provenance(
                output,
                expected=expected,
                expected_step=declared.step,
                expected_transform_version=declared.definition.transform_version,
            )
            _validate_companions(output, recorded)
        except ProcessError as exc:
            if verify_only:
                return ProcessResult(
                    declared.step, ProcessStatus.FAILED, output_name, detail=str(exc)
                )
        else:
            status = ProcessStatus.VERIFIED if verify_only else ProcessStatus.ALREADY_PRESENT
            return ProcessResult(declared.step, status, output_name, int(recorded["rows"]))

    if verify_only:
        # Not built is not broken -- the same distinction `_run_anchors` draws, and for the
        # same reason: `refs verify` must not call a checksum-clean 16.75 GB download
        # unhealthy because an hours-long transform has not been asked for yet.
        return ProcessResult(
            declared.step,
            ProcessStatus.PENDING,
            output_name,
            detail="not built yet; run `genetics refs fetch` for this source",
        )

    work = _pca_work_dir(output)
    try:
        plink = Plink2.discover()
        work.mkdir(parents=True, exist_ok=True)
        exclusions = work / "long-range-ld.bed"
        _write_long_range_ld_bed(exclusions)
        stamp = hashlib.sha256(
            json.dumps({"input": combined, "settings": settings.as_dict()}, sort_keys=True).encode(
                "utf-8"
            )
        ).hexdigest()

        prefixes: list[Path] = []
        seen = 0
        for item in inputs:
            prefix = _prune_one_chromosome(
                plink,
                item,
                work=work,
                exclusions=exclusions,
                settings=settings,
                stamp=stamp,
            )
            prefixes.append(prefix)
            seen += _pvar_variants(_companion(prefix.with_suffix(".pgen"), ".pvar"))
            if progress is not None:
                progress(ProcessProgressEvent(declared.step, seen))

        merged = _merge_pruned(plink, prefixes, work=work)
        _promote_fileset(merged, output)
        rows = _pvar_variants(_companion(output, ".pvar"))
        if rows == 0:
            raise ProcessError(f"{output.name}: pruning left no markers")
        _write_provenance(
            output,
            {**expected, "companions": _companion_digests(output)},
            rows,
        )
        validate_provenance(output, expected=expected, actual_rows=rows)
    except (OSError, Plink2Error, ProcessError, ValueError) as exc:
        # Leave nothing bearing the declared name. A half-promoted fileset is worse than no
        # fileset: it satisfies every "is it there?" check `refs status` makes while being
        # unreadable, and the sidecar that would have caught that is the part not written.
        for suffix in (".pgen", *_PGEN_COMPANIONS):
            _companion(output, suffix).unlink(missing_ok=True)
        provenance_path(output).unlink(missing_ok=True)
        return ProcessResult(declared.step, ProcessStatus.FAILED, output_name, detail=str(exc))

    # The work directory is removed only here, on success, because it holds a second copy of
    # every marker in the artifact. A failed run keeps it so that a rerun resumes from the
    # chromosomes that finished -- which the stamps are what make safe.
    shutil.rmtree(work, ignore_errors=True)
    return ProcessResult(declared.step, ProcessStatus.CREATED, output_name, rows)


def _companion_digests(output: Path) -> dict[str, str]:
    return {suffix: provenance._sha256(_companion(output, suffix)) for suffix in _PGEN_COMPANIONS}


def _validate_companions(output: Path, recorded: Mapping[str, Any]) -> None:
    """Check the .pvar and .psam against the digests the sidecar recorded.

    ``validate_provenance`` hashes the artifact it is pointed at, and for a pgen that is one
    third of the thing. A .psam swapped for one listing different samples would leave the
    .pgen byte-identical and every downstream projection silently mislabelled.
    """
    stored = recorded.get("companions")
    if not isinstance(stored, Mapping):
        raise ProcessError(f"{provenance_path(output).name}: records no companion digests")
    for suffix in _PGEN_COMPANIONS:
        path = _companion(output, suffix)
        if not path.is_file():
            raise ProcessError(f"{output.stem}{suffix} is missing")
        if stored.get(suffix) != provenance._sha256(path):
            raise ProcessError(f"{path.name} does not match the digest recorded for it")


# ---------------------------------------------------------------------------
# build_modern_reference_panel (M5.9)
# ---------------------------------------------------------------------------
#
# The second step here that shells out, and a near-twin of `build_pca_marker_subset` from
# `--maf` onward: the same filters, the same long-range LD exclusions, the same
# `--indep-pairwise`. What differs is where the genotypes come from. 1000 Genomes ships
# VCFs that PLINK reads directly; AADR ships David Reich's lab format, which PLINK does not
# read at all, so `genetics.ancestry.modern_panel` does the selection and the transpose and
# hands PLINK a binary fileset.
#
# The settings are shared rather than copied. Two panels pruned at different r^2 produce
# coordinates that are not comparable in the one way that matters -- a marker retained in
# one space and dropped in the other changes what a component means -- and a second copy of
# the defaults is how that starts.

_MODERN_PANEL_MIN_GROUP: Final = 20
"""Default floor on a population's size, and the same number as
:data:`~genetics.ancestry.populations.MIN_POPULATION_SAMPLES`.

It has to be. A group admitted here and then dropped by the model is work done to no
purpose; a group the model would admit that this step never wrote is a population it looks
for and does not find. `test_panel_floor_matches_the_model` holds the two equal.

**This is the binding constraint on which regions the panel can name, and it is worth
knowing which way.** The Levant sits just under it -- Lebanese_Muslim at 11,
Lebanese_Christian at 9, Jordanian at 12, Egyptian at 18, Assyrian and Armenian at 15 -- so
a Lebanese sample is named a neighbour (Druze, Turkish) rather than itself. Lowering it to
15 admits 133 groups over 6,221 individuals and to 10 admits 221 over 7,194. The floor
exists because a population's radius is a median over its own members' distances and the
fit statistic divides by it: a radius fitted to nine points is a tight, arbitrary target,
and a confident population call from nothing is the failure M5.5 was built to avoid.
"""

_AADR_SUFFIXES: Final[tuple[str, ...]] = (".snp", ".ind", ".geno", ".anno")
"""The EIGENSTRAT trio plus the annotation sheet, located by extension.

By extension rather than by full name because the release version is in every filename and
the manifest already pins them: `v66.p1_HO.aadr.patch.PUB.geno` names its release, its
patch level and its snpset, and a step matching that string would need editing for a
version bump that changes nothing it depends on. What it does depend on -- that there is
exactly one of each -- is checked.
"""


def aadr_input_paths(source: Source, source_dir: Path) -> dict[str, Path]:
    """The four AADR files, keyed by suffix, each required to be on disk.

    Public because M5.8's ancestry stage reads the same four files this step builds from --
    the annotation sheet for population localities, and the EIGENSTRAT trio for ancient
    affinity. A second locator would be a second answer to "which file is the ``.anno``",
    and the manifest already names exactly one of each.
    """
    found: dict[str, Path] = {}
    for item in source.files:
        suffix = Path(item.filename).suffix.lower()
        if suffix not in _AADR_SUFFIXES:
            continue
        if suffix in found:
            raise ProcessError(
                f"this source names more than one {suffix} file ({found[suffix].name} and "
                f"{item.filename}); the modern panel cannot choose between them."
            )
        path = _inside(source_dir, item.filename, label="input")
        if not path.is_file():
            raise ProcessError(f"panel input {item.filename} is missing; fetch this source first")
        found[suffix] = path
    missing = [suffix for suffix in _AADR_SUFFIXES if suffix not in found]
    if missing:
        raise ProcessError(
            f"this source has no {', '.join(missing)} file. The modern panel needs the "
            "EIGENSTRAT trio and the annotation sheet; a source carrying only some of them "
            "is a partial fetch rather than a different layout."
        )
    return {suffix: found[suffix] for suffix in _AADR_SUFFIXES}


def _aadr_inputs(
    source: Source, source_dir: Path, input_digests: Mapping[str, str] | None
) -> tuple[dict[str, Path], str]:
    """The four AADR files and one digest over the set.

    Digested in :data:`_AADR_SUFFIXES` order rather than the manifest's, so reordering the
    manifest does not invalidate a built artifact -- the same reason
    :func:`_panel_input_digest` sorts by chromosome.
    """
    paths = aadr_input_paths(source, source_dir)
    # Keyed by the manifest's filename, which is what `input_digests` is keyed by; the
    # duplicate-suffix refusal above guarantees one filename per suffix.
    filenames = {Path(item.filename).suffix.lower(): item.filename for item in source.files}
    digests = {
        suffix: (input_digests or {}).get(filenames[suffix]) or provenance._sha256(path)
        for suffix, path in paths.items()
    }
    joined = "\n".join(f"{paths[s].name} {digests[s]}" for s in _AADR_SUFFIXES)
    digest = hashlib.sha256(joined.encode("utf-8")).hexdigest()
    return paths, digest


def _resolve_min_group(params: Mapping[str, Any]) -> int:
    raw = params.get("min_group", _MODERN_PANEL_MIN_GROUP)
    if isinstance(raw, bool) or not isinstance(raw, (int, str)):
        raise ProcessError(f"min_group must be a whole number, got {raw!r}")
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise ProcessError(f"min_group must be a whole number, got {raw!r}") from None
    if isinstance(raw, str) and str(value) != raw.strip():
        raise ProcessError(f"min_group must be a whole number, got {raw!r}")
    if value < 2:
        raise ProcessError(
            f"min_group must be at least 2, got {value}; a population of one has a radius of "
            "zero, and every sample that came near it would fit perfectly."
        )
    return value


def _prune_modern_panel(
    plink: Plink2, prefix: Path, *, work: Path, exclusions: Path, settings: _PcaSettings
) -> Path:
    """Filter and prune the written fileset. Returns the pruned pgen's prefix.

    One pass rather than the per-chromosome loop `build_pca_marker_subset` runs. That loop
    exists to make a multi-hour job restartable; this one is minutes, because the whole
    panel is 5,553 samples over 579,720 markers where 1000 Genomes is 2,504 samples over
    eighty million sites.
    """
    filtered = work / "filtered"
    plink.run(
        [
            "--bfile",
            str(prefix),
            "--snps-only",
            "just-acgt",
            "--min-alleles",
            "2",
            "--max-alleles",
            "2",
            "--maf",
            str(settings.maf),
            "--geno",
            str(settings.max_missing),
            # Unlike 1000 Genomes, the Human Origins .snp carries a real rsID for every
            # marker -- 579,720 autosomal rows, all unique, none `.` -- so nothing is
            # synthesised here and `--set-all-var-ids` would only replace good identifiers
            # with worse ones. `--rm-dup` stays: uniqueness in the source is not uniqueness
            # after `--snps-only` has finished, and a duplicated ID is what makes M5.4's
            # `--score` join the wrong row rather than fail.
            "--rm-dup",
            "exclude-all",
            "--exclude",
            "bed1",
            str(exclusions),
            "--make-pgen",
            "--sort-vars",
        ],
        out=filtered,
    )
    plink.run(
        [
            "--pfile",
            str(filtered),
            "--indep-pairwise",
            settings.window,
            str(settings.step),
            str(settings.r2),
        ],
        out=filtered,
    )
    pruned = work / "pruned"
    plink.run(
        [
            "--pfile",
            str(filtered),
            "--extract",
            str(filtered.with_suffix(".prune.in")),
            "--make-pgen",
        ],
        out=pruned,
    )
    return pruned


def _run_modern_panel(
    declared: PostProcess,
    source: Source,
    source_dir: Path,
    *,
    verify_only: bool,
    progress: ProcessProgressCallback | None,
    input_digests: Mapping[str, str] | None,
) -> ProcessResult:
    from genetics.ancestry.eigenstrat import EigenstratError
    from genetics.ancestry.modern_panel import (
        ModernPanelError,
        open_panel_genotypes,
        select_modern_panel,
        write_plink_fileset,
    )
    from genetics.external.plink2 import Plink2, Plink2Error

    output_name = str(declared.params["output"])
    output = _inside(source_dir, output_name, label="output")
    if output.suffix != ".pgen":
        return ProcessResult(
            declared.step,
            ProcessStatus.FAILED,
            output_name,
            detail=f"output must name a .pgen fileset, got {output_name!r}",
        )

    try:
        settings = _PcaSettings.resolve(declared.params)
        min_group = _resolve_min_group(declared.params)
        inputs, combined = _aadr_inputs(source, source_dir, input_digests)
    except ProcessError as exc:
        if verify_only and not output.is_file():
            return ProcessResult(declared.step, ProcessStatus.PENDING, output_name, detail=str(exc))
        return ProcessResult(declared.step, ProcessStatus.FAILED, output_name, detail=str(exc))

    expected = {
        **_expected_provenance(
            declared,
            inputs[".geno"],
            combined,
            input_filename="AADR EIGENSTRAT trio and annotation sheet",
        ),
        "settings": {**settings.as_dict(), "min_group": min_group},
    }

    if output.is_file():
        try:
            recorded = validate_provenance(
                output,
                expected=expected,
                expected_step=declared.step,
                expected_transform_version=declared.definition.transform_version,
            )
            _validate_companions(output, recorded)
        except ProcessError as exc:
            if verify_only:
                return ProcessResult(
                    declared.step, ProcessStatus.FAILED, output_name, detail=str(exc)
                )
        else:
            status = ProcessStatus.VERIFIED if verify_only else ProcessStatus.ALREADY_PRESENT
            return ProcessResult(declared.step, status, output_name, int(recorded["rows"]))

    if verify_only:
        return ProcessResult(
            declared.step,
            ProcessStatus.PENDING,
            output_name,
            detail="not built yet; run `genetics refs fetch` for this source",
        )

    work = _pca_work_dir(output)
    try:
        plink = Plink2.discover()
        work.mkdir(parents=True, exist_ok=True)
        panel = select_modern_panel(
            inputs[".snp"], inputs[".ind"], inputs[".geno"], inputs[".anno"], min_group=min_group
        )
        selection: dict[str, Any] = {
            "n_present_day": panel.n_present_day,
            "n_flagged_label": panel.n_flagged_label,
            "n_pseudo_haploid": panel.n_pseudo_haploid,
            "n_small_group": panel.n_small_group,
            "n_individuals": panel.n_individuals,
            "n_groups": panel.n_groups,
            "min_heterozygosity": round(panel.min_heterozygosity, 6),
            # The membership itself, not only its size. A release that renamed a group or
            # dropped one would otherwise leave an artifact whose sample count matched and
            # whose populations did not -- and the population set is the key
            # `genetics.ancestry.populations.coverage_for` looks a coverage statement up by.
            "groups": list(panel.groups),
        }
        if progress is not None:
            progress(ProcessProgressEvent(declared.step, panel.n_individuals))
        packed = open_panel_genotypes(panel, inputs[".ind"], inputs[".geno"])
        bed, _, _ = write_plink_fileset(panel, packed, work / "selected")
        exclusions = work / "long-range-ld.bed"
        _write_long_range_ld_bed(exclusions)
        pruned = _prune_modern_panel(
            plink, bed.with_suffix(""), work=work, exclusions=exclusions, settings=settings
        )
        _promote_fileset(pruned, output)
        rows = _pvar_variants(_companion(output, ".pvar"))
        if rows == 0:
            raise ProcessError(f"{output.name}: pruning left no markers")
        _write_provenance(
            output,
            {**expected, "selection": selection, "companions": _companion_digests(output)},
            rows,
        )
        validate_provenance(output, expected=expected, actual_rows=rows)
    except (
        OSError,
        EigenstratError,
        ModernPanelError,
        Plink2Error,
        ProcessError,
        ValueError,
    ) as exc:
        # Leave nothing bearing the declared name, for the reason `_run_pca_subset` gives:
        # a half-promoted fileset satisfies every "is it there?" check while being
        # unreadable, and the sidecar that would catch it is the part not written.
        for suffix in (".pgen", *_PGEN_COMPANIONS):
            _companion(output, suffix).unlink(missing_ok=True)
        provenance_path(output).unlink(missing_ok=True)
        return ProcessResult(declared.step, ProcessStatus.FAILED, output_name, detail=str(exc))

    # Holds the ~800 MB selected fileset, so it goes on success only -- a failed run keeps
    # it, which is what makes the failure diagnosable.
    shutil.rmtree(work, ignore_errors=True)
    return ProcessResult(declared.step, ProcessStatus.CREATED, output_name, rows)
