"""Tests for gnomAD r2.1 exomes coverage index and covered-absence gating (review B4).

All coverage tables, VCFs, and genotypes here are invented synthetic fixtures.
"""

from __future__ import annotations

import copy
import gzip
import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from genetics.engine.cards import KnowledgePack
from genetics.engine.confidence import RARE_CALL_EMPIRICAL_PPV, ConfidenceTier
from genetics.engine.evidence import assemble_card
from genetics.engine.matcher import match_pack
from genetics.health.clinvar import ClinVarIndex, ClinVarLookup, validate_lookup
from genetics.health.frequencies import (
    COVERED_ABSENCE_SOURCE,
    POLICY,
    POLICY_WITH_COVERAGE,
    FrequencyError,
    FrequencyIndex,
    calibrate,
    parse_record,
    reliability,
    select_frequencies,
    validate_calibration,
)
from genetics.health.gnomad_coverage import (
    COVERAGE_HEADER,
    COVERAGE_SOURCE,
    MIN_OVER_20_FRACTION,
    CoverageError,
    CoverageIndex,
    validate_coverage_provenance,
)
from genetics.ingest.keys import MergeTable
from genetics.ingest.schema import NORMALIZED_SCHEMA, GenotypeTable
from genetics.refs import manifest, postprocess
from genetics.run.pipeline import _covered_card_refs, observations


def _cov_row(chrom: str, pos: int, over_20: float) -> str:
    return "\t".join(
        (
            chrom,
            str(pos),
            "40.0",
            "38",
            "0.99",
            "0.98",
            "0.95",
            "0.90",
            f"{over_20:.4f}",
            "0.75",
            "0.60",
            "0.20",
            "0.01",
        )
    )


def _write_cov_tsv(tmp_path: Path, rows: list[str], name: str = "coverage.tsv.bgz") -> Path:
    path = tmp_path / name
    with gzip.open(path, "wt", encoding="utf-8") as handle:
        handle.write("\t".join(COVERAGE_HEADER) + "\n")
        for line in rows:
            handle.write(line + "\n")
    return path


def _build_cov(tmp_path: Path, rows: list[str], *, name: str = "coverage.tsv.bgz") -> CoverageIndex:
    path = _write_cov_tsv(tmp_path, rows, name=name)
    return CoverageIndex.build(
        path,
        output=tmp_path / "gnomad_exome_coverage.sqlite",
        version="r2.1",
        input_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
    )


def _write_sites_vcf(tmp_path: Path, rows: list[str]) -> FrequencyIndex:
    path = tmp_path / "synthetic-sites.vcf.bgz"
    declarations = [
        f'##INFO=<ID={name},Number={number},Type={kind},Description="Synthetic">'
        for name, number, kind in (
            ("AF", "A", "Float"),
            ("AC", "A", "Integer"),
            ("AN", "1", "Integer"),
            ("nhomalt", "A", "Integer"),
        )
    ]
    with gzip.open(path, "wt", encoding="utf-8") as handle:
        handle.write(
            "\n".join(
                [
                    "##fileformat=VCFv4.2",
                    "##contig=<ID=1,length=249250621,assembly=gnomAD_GRCh37>",
                    *declarations,
                    "\t".join(("#CHROM", "POS", "ID", "REF", "ALT", "QUAL", "FILTER", "INFO")),
                    *rows,
                ]
            )
            + "\n"
        )
    return FrequencyIndex.build(
        path,
        output=tmp_path / "gnomad_frequencies.sqlite",
        version="r2.1.1",
        input_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
    )


def test_coverage_index_merges_autosomal_intervals_and_excludes_low_depth_and_sex_chroms(
    tmp_path: Path,
) -> None:
    rows = [
        _cov_row("1", 100, 0.80),
        _cov_row("1", 101, 0.95),
        _cov_row("1", 102, 0.99),
        _cov_row("1", 103, 0.7999),  # below threshold
        _cov_row("1", 104, 0.90),  # new interval after low-depth gap
        _cov_row("1", 110, 0.90),  # new interval after coordinate gap
        _cov_row("X", 200, 0.99),  # sex chrom excluded
        _cov_row("Y", 300, 0.99),  # sex chrom excluded
    ]
    index = _build_cov(tmp_path, rows)

    assert index.provenance["records"] == 8
    assert index.provenance["intervals"] == 3
    assert index.provenance["covered_bases"] == 5
    assert index.provenance["max_interval_length"] == 2
    assert index.provenance["min_over_20"] == MIN_OVER_20_FRACTION

    found = index.lookup(
        [
            ("1", 99),
            ("1", 100),
            ("1", 101),
            ("1", 102),
            ("1", 103),
            ("1", 104),
            ("1", 109),
            ("1", 110),
            ("X", 200),
            ("Y", 300),
        ]
    )
    assert found == frozenset({("1", 100), ("1", 101), ("1", 102), ("1", 104), ("1", 110)})


@pytest.mark.privacy
def test_coverage_lookup_never_modifies_public_reference_cache(tmp_path: Path) -> None:
    index = _build_cov(tmp_path, [_cov_row("7", 1000, 0.95), _cov_row("7", 1001, 0.95)])
    before = {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in tmp_path.iterdir()
        if p.is_file()
    }
    assert index.lookup([("7", 1000), ("7", 9999)]) == frozenset({("7", 1000)})
    after = {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in tmp_path.iterdir()
        if p.is_file()
    }
    assert after == before
    with closing(sqlite3.connect(index.path)) as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert tables == {"covered_intervals"}


@pytest.mark.parametrize(
    ("content", "match"),
    [
        ("wrong\theader\n", "unexpected column header"),
        ("\t".join(COVERAGE_HEADER) + "\n", "no data rows"),
        ("\t".join(COVERAGE_HEADER) + "\n1\t100\tonly_three\n", "wrong column count"),
        (
            "\t".join(COVERAGE_HEADER)
            + "\n"
            + _cov_row("1", 100, 0.9)
            + "\n"
            + _cov_row("1", 100, 0.9)
            + "\n",
            "positions must increase",
        ),
        (
            "\t".join(COVERAGE_HEADER)
            + "\n"
            + _cov_row("1", 100, 0.9)
            + "\n"
            + _cov_row("2", 10, 0.9)
            + "\n"
            + _cov_row("1", 200, 0.9)
            + "\n",
            "not grouped",
        ),
        (
            "\t".join(COVERAGE_HEADER) + "\n" + _cov_row("1", 100, 1.5) + "\n",
            "outside \\[0, 1\\]",
        ),
        (
            "\t".join(COVERAGE_HEADER)
            + "\n1\t+100\t40.0\t38\t0.9\t0.9\t0.9\t0.9\t0.9\t0.8\t0.6\t0.2\t0.0\n",
            "invalid position",
        ),
        (
            "\t".join(COVERAGE_HEADER)
            + "\n1\t1_000\t40.0\t38\t0.9\t0.9\t0.9\t0.9\t0.9\t0.8\t0.6\t0.2\t0.0\n",
            "invalid position",
        ),
    ],
)
def test_malformed_coverage_files_fail_loudly(tmp_path: Path, content: str, match: str) -> None:
    path = tmp_path / "bad.tsv.bgz"
    with gzip.open(path, "wt", encoding="utf-8") as handle:
        handle.write(content)
    with pytest.raises(CoverageError, match=match):
        CoverageIndex.build(
            path,
            output=tmp_path / "out.sqlite",
            version="r2.1",
            input_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
        )


def test_postprocess_builds_and_verifies_coverage_index(tmp_path: Path) -> None:
    source_dir = tmp_path / COVERAGE_SOURCE
    source_dir.mkdir()
    tsv = _write_cov_tsv(
        source_dir,
        [_cov_row("7", 500, 0.92), _cov_row("7", 501, 0.93)],
        name="gnomad.exomes.coverage.summary.tsv.bgz",
    )
    sha = hashlib.sha256(tsv.read_bytes()).hexdigest()
    parsed = manifest.loads(
        json.dumps(
            {
                "schema_version": 1,
                "sources": [
                    {
                        "id": COVERAGE_SOURCE,
                        "name": "Synthetic gnomAD coverage",
                        "tier": "A",
                        "required": True,
                        "version": "r2.1",
                        "homepage": "https://gnomad.broadinstitute.org/downloads",
                        "license": "LicenseRef-gnomAD-Open-Access",
                        "post_process": [
                            {
                                "step": "build_gnomad_coverage_index",
                                "params": {
                                    "input": tsv.name,
                                    "output": "gnomad_exome_coverage.sqlite",
                                },
                            }
                        ],
                        "files": [
                            {
                                "url": "https://example.org/coverage.tsv.bgz",
                                "filename": tsv.name,
                                "size_bytes": tsv.stat().st_size,
                                "sha256": sha,
                            }
                        ],
                    }
                ],
            }
        )
    )
    source = parsed.get(COVERAGE_SOURCE)

    pending = postprocess.run(source, root=tmp_path, verify_only=True)
    assert pending[0].status is postprocess.ProcessStatus.PENDING

    created = postprocess.run(source, root=tmp_path)
    assert created[0].status is postprocess.ProcessStatus.CREATED
    assert created[0].rows == 1

    verified = postprocess.run(source, root=tmp_path, verify_only=True)
    assert verified[0].status is postprocess.ProcessStatus.VERIFIED
    assert verified[0].rows == 1

    postprocess.assert_registry_is_honest()


def test_select_frequencies_covered_absence_never_overrides_filtered_records() -> None:
    # Covered invariant site with no sites VCF row: ALT=0.0, REF=1.0.
    inferred = select_frequencies([], alleles={"A", "G"}, called={"A", "G"}, covered_ref="A")
    by_allele = {f.allele: f for f in inferred}
    assert by_allele["A"].frequency == 1.0
    assert by_allele["G"].frequency == 0.0
    assert by_allele["G"].population == "global"
    assert by_allele["G"].source == COVERED_ABSENCE_SOURCE

    # Without coverage, absent stays unknown.
    assert select_frequencies([], alleles={"A", "G"}, called={"A", "G"}) == ()

    # Present filtered sites row MUST stay unknown even if covered_ref is supplied.
    filtered = parse_record("7\t1000\t.\tA\tG\t.\tRF\tAC=1;AN=200000;AF=0.000005;nhomalt=0")
    assert (
        select_frequencies([filtered], alleles={"A", "G"}, called={"A", "G"}, covered_ref="A") == ()
    )


def test_clinvar_calibration_distinguishes_covered_absence_from_uncovered_and_filtered(
    tmp_path: Path,
) -> None:
    sites_index = _write_sites_vcf(
        tmp_path,
        [
            # Locus 300 is present in sites VCF but FILTER=RF -> must stay unknown even if covered.
            "7\t300\t.\tA\tG\t.\tRF\tAC=1;AN=200000;AF=0.000005;nhomalt=0",
        ],
    )
    cov_index = _build_cov(
        tmp_path,
        [
            _cov_row("7", 100, 0.92),  # covered, absent from sites -> likely-artifact (16%)
            _cov_row("7", 300, 0.95),  # covered, FILTER=RF -> stays unknown
            _cov_row("7", 400, 0.40),  # low depth (< 0.80) -> stays unknown
            _cov_row("13", 200, 0.95),  # covered BRCA2, absent from sites -> likely-artifact (4.2%)
        ],
    )

    clinvar_vcf = tmp_path / "clinvar.vcf.gz"
    with gzip.open(clinvar_vcf, "wt", encoding="utf-8") as handle:
        handle.write(
            "\n".join(
                [
                    "##fileformat=VCFv4.1",
                    "##fileDate=2026-01-01",
                    "##reference=GRCh37",
                    "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO",
                    "7\t100\t101\tA\tG\t.\t.\tCLNSIG=Pathogenic",
                    "13\t200\t102\tA\tG\t.\t.\tGENEINFO=BRCA2:675;CLNSIG=Pathogenic",
                    "7\t300\t103\tA\tG\t.\t.\tCLNSIG=Pathogenic",
                    "7\t400\t104\tA\tG\t.\t.\tCLNSIG=Pathogenic",
                ]
            )
            + "\n"
        )
    clinvar_index = ClinVarIndex.build(
        clinvar_vcf,
        output=tmp_path / "clinvar.sqlite",
        version="2026-01-01",
    )
    a1, a2 = "A", "G"
    sample = GenotypeTable(
        pl.DataFrame(
            [
                {
                    "rsid": f"rs{pos}",
                    "chrom": chrom,
                    "pos_grch37": pos,
                    "a1": a1,
                    "a2": a2,
                    "genotype": a1 + a2,
                    "call_status": "called",
                }
                for chrom, pos in [("7", 100), ("13", 200), ("7", 300), ("7", 400)]
            ],
            schema=NORMALIZED_SCHEMA,
        ),
        vendor="synthetic",
    )
    lookup = clinvar_index.lookup(sample)

    site_records = sites_index.lookup([("7", 100), ("13", 200), ("7", 300), ("7", 400)])
    calibrated = calibrate(
        lookup, index=sites_index, records=site_records, coverage_index=cov_index
    )
    raw = calibrated.to_dict()

    assert raw["frequency_reference"]["policy"] == POLICY_WITH_COVERAGE
    assert raw["frequency_reference"]["coverage_provenance"] == dict(cov_index.provenance)
    assert raw["frequency_reference"]["counts"] == {
        "likely-artifact": 2,
        "frequency_screen_passed": 0,
        "unknown": 2,
        "not_applicable": 0,
    }

    by_pos = {(loc["chrom"], loc["pos_grch37"]): loc for loc in raw["loci"]}
    # Covered + absent -> likely-artifact, 16% general PPV
    r100 = by_pos[("7", 100)]["records"][0]["reliability"]
    assert by_pos[("7", 100)]["exome_covered"] is True
    assert r100["tier"] == "likely-artifact"
    assert r100["frequency"] == 0.0
    assert r100["empirical_ppv"]["estimate"] == RARE_CALL_EMPIRICAL_PPV
    assert "well-covered autosomal site" in r100["reason"]

    # Covered BRCA2 + absent -> likely-artifact, 4.2% BRCA PPV
    r200 = by_pos[("13", 200)]["records"][0]["reliability"]
    assert by_pos[("13", 200)]["exome_covered"] is True
    assert r200["tier"] == "likely-artifact"
    assert r200["frequency"] == 0.0
    assert r200["empirical_ppv"]["estimate"] == 0.042

    # Covered + FILTER=RF -> stays unknown
    r300 = by_pos[("7", 300)]["records"][0]["reliability"]
    assert by_pos[("7", 300)]["exome_covered"] is True
    assert r300["tier"] == "unknown"
    assert r300["frequency"] is None

    # Low coverage -> stays unknown
    r400 = by_pos[("7", 400)]["records"][0]["reliability"]
    assert by_pos[("7", 400)]["exome_covered"] is False
    assert r400["tier"] == "unknown"

    # Full validation succeeds (schema 3 and schema 4 secondary surfacing), and tampering fails.
    validate_calibration(raw)
    validate_lookup(raw)
    from genetics.health.secondary import default_reference, surface

    surfaced = surface(calibrated, default_reference()).to_dict()
    assert surfaced["schema_version"] == 4
    validate_lookup(surfaced)

    flipped = copy.deepcopy(raw)
    flipped["loci"][0]["exome_covered"] = False
    with pytest.raises(FrequencyError):
        validate_calibration(flipped)

    bad_policy = copy.deepcopy(raw)
    bad_policy["frequency_reference"]["policy"] = POLICY
    with pytest.raises(FrequencyError):
        validate_calibration(bad_policy)

    # Without coverage_index, calibrate stays at legacy POLICY with no exome_covered keys.
    without_cov = calibrate(lookup, index=sites_index, records=site_records).to_dict()
    assert without_cov["frequency_reference"]["policy"] == POLICY
    assert "coverage_provenance" not in without_cov["frequency_reference"]
    assert all("exome_covered" not in loc for loc in without_cov["loci"])
    assert without_cov["frequency_reference"]["counts"]["unknown"] == 4
    validate_calibration(without_cov)


def test_card_observations_use_covered_absence_for_carrier_alt_and_ref() -> None:
    pack = KnowledgePack.load(Path(__file__).parents[2] / "knowledge")
    card = pack.by_id("cftr_g542x_carrier")
    assert card is not None and card.match is not None and card.carrier is not None
    variant = card.match.variant
    locus = (variant.key.chrom.value, variant.key.pos_grch37)
    single = KnowledgePack((card,), pack.source_dir)

    covered_refs = _covered_card_refs(single, ClinVarLookup.not_run(), frozenset({locus}))
    assert covered_refs == {locus: "G"}

    def _run_pair(pair: str) -> Any:
        table = GenotypeTable(
            pl.DataFrame(
                [
                    {
                        "rsid": variant.rsid,
                        "chrom": variant.key.chrom.value,
                        "pos_grch37": variant.key.pos_grch37,
                        "a1": pair[0],
                        "a2": pair[1],
                        "genotype": pair,
                        "call_status": "called",
                    }
                ],
                schema=NORMALIZED_SCHEMA,
            ),
            vendor="synthetic",
        )
        match = match_pack(single, table, merges=MergeTable.empty())[0]
        obs = observations(single, (match,), frequency_records={}, covered_refs=covered_refs)
        return assemble_card(card, match, obs[card.id])

    # Heterozygous ALT at well-covered invariant exome site -> 0.0 -> likely-artifact + PPV.
    carrier_hit = _run_pair("GT")
    assert carrier_hit.confidence is not None
    assert carrier_hit.confidence.tier is ConfidenceTier.LIKELY_ARTIFACT
    assert carrier_hit.confidence.inputs.population_allele_frequency == 0.0
    assert carrier_hit.confidence.empirical_ppv is not None

    # Homozygous REF at well-covered invariant exome site -> REF priced at 1.0 (not unknown).
    ref_call = _run_pair("GG")
    assert ref_call.confidence is not None
    assert ref_call.confidence.inputs.population_allele_frequency == 1.0

    # Confirm reliability directly refuses covered inference on an indel.
    indel_entry = {"status": "alternate_observed", "ref": "AT", "alts": ["A"], "info": {}}
    assert reliability(indel_entry, [], covered=True)["tier"] == "unknown"


def test_sex_chromosome_loci_cannot_be_marked_exome_covered(tmp_path: Path) -> None:
    """Review R1: autosomal-only exome coverage is enforced on write and on read."""
    sites_index = _write_sites_vcf(
        tmp_path, ["7\t100\t.\tA\tG\t.\tPASS\tAC=10;AN=200000;AF=0.00005;nhomalt=0"]
    )
    cov_index = _build_cov(tmp_path, [_cov_row("7", 100, 0.95)])

    clinvar_vcf = tmp_path / "clinvar-x.vcf.gz"
    with gzip.open(clinvar_vcf, "wt", encoding="utf-8") as handle:
        handle.write(
            "\n".join(
                [
                    "##fileformat=VCFv4.1",
                    "##fileDate=2026-01-01",
                    "##reference=GRCh37",
                    "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO",
                    "X\t500\t201\tA\tG\t.\t.\tCLNSIG=Pathogenic",
                ]
            )
            + "\n"
        )
    clinvar_index = ClinVarIndex.build(
        clinvar_vcf, output=tmp_path / "clinvar-x.sqlite", version="2026-01-01"
    )
    a1, a2 = "A", "G"
    sample = GenotypeTable(
        pl.DataFrame(
            [
                {
                    "rsid": "rs500",
                    "chrom": "X",
                    "pos_grch37": 500,
                    "a1": a1,
                    "a2": a2,
                    "genotype": a1 + a2,
                    "call_status": "called",
                }
            ],
            schema=NORMALIZED_SCHEMA,
        ),
        vendor="synthetic",
    )
    lookup = clinvar_index.lookup(sample)

    # Even if a caller injects ("X", 500) in covered_loci, calibrate keeps X uncovered.
    calibrated = calibrate(
        lookup,
        index=sites_index,
        records={},
        coverage_index=cov_index,
        covered_loci=frozenset({("X", 500)}),
    ).to_dict()
    assert calibrated["loci"][0]["exome_covered"] is False
    assert calibrated["loci"][0]["records"][0]["reliability"]["tier"] == "unknown"
    validate_calibration(calibrated)

    # _covered_card_refs also ignores non-autosomes.
    assert (
        _covered_card_refs(KnowledgePack((), Path("synthetic")), lookup, frozenset({("X", 500)}))
        == {}
    )

    # A tampered saved ClinVar snapshot claiming exome_covered=True on X is refused.
    tampered = copy.deepcopy(calibrated)
    tampered["loci"][0]["exome_covered"] = True
    tampered["loci"][0]["records"][0]["reliability"] = reliability(
        lookup.loci[0]["records"][0], [], covered=True
    )
    tampered["frequency_reference"]["counts"]["likely-artifact"] = 1
    tampered["frequency_reference"]["counts"]["unknown"] = 0
    with pytest.raises(FrequencyError):
        validate_calibration(tampered)


@pytest.mark.parametrize(
    "overrides",
    [
        {"intervals": 0, "covered_bases": 1, "max_interval_length": 0},
        {"intervals": 0, "covered_bases": 0, "max_interval_length": 1},
        {"intervals": 2, "covered_bases": 1, "max_interval_length": 0},
        {"records": 5, "intervals": 1, "covered_bases": 6, "max_interval_length": 5},
        {"records": 10, "intervals": 2, "covered_bases": 5, "max_interval_length": 4},
    ],
)
def test_coverage_provenance_rejects_inconsistent_counts(
    tmp_path: Path, overrides: dict[str, int]
) -> None:
    """Review R2: provenance counts must satisfy basic interval-count invariants."""
    index = _build_cov(tmp_path, [_cov_row("7", 100, 0.9), _cov_row("7", 101, 0.9)])
    bad = {**index.provenance, **overrides}
    with pytest.raises(CoverageError):
        validate_coverage_provenance(bad)

    # Extra keys in the provenance sidecar are also rejected on open().
    sidecar = index.path.with_name(index.path.name + ".provenance.json")
    payload = json.loads(sidecar.read_text(encoding="utf-8"))
    payload["unexpected"] = True
    sidecar.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(CoverageError):
        CoverageIndex.open(index.path, expected={})
