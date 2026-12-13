"""Published non-PGS-Catalog leukocyte telomere length score (Codd et al. 2021).

Verifies the stdlib XLSX builder, HBB technical-artifact exclusion, chromosome 23 -> X
mapping, provenance-checked post-processing, ScoringFile.open_published, and PolygenicStage
preparation without PGS Catalog metadata. All synthetic fixtures are invented in memory.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import zipfile
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

import pytest

from genetics.engine.cards import KnowledgePack
from genetics.paths import reference_lock
from genetics.pgs.catalog import PgsError, fingerprint, is_published_id
from genetics.pgs.published import (
    CODD2021_LICENSE,
    CODD2021_PGS_ID,
    build_codd2021_scoring_file,
    extract_codd2021_rows,
)
from genetics.pgs.runner import PolygenicStage, locate_scoring_file
from genetics.pgs.scoring import ScoringFile
from genetics.refs import lock as refs_lock
from genetics.refs import manifest as refs_manifest
from genetics.refs import postprocess
from genetics.refs.postprocess import ProcessStatus


def _col_letter(index: int) -> str:
    out = ""
    n = index + 1
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out = chr(ord("A") + rem) + out
    return out


def _write_synthetic_xlsx(path: Path, rows: list[list[str]]) -> str:
    """Write a minimal valid OOXML workbook with sheet1 holding ``rows``."""
    strings: list[str] = []
    string_index: dict[str, int] = {}

    def intern(text: str) -> int:
        if text not in string_index:
            string_index[text] = len(strings)
            strings.append(text)
        return string_index[text]

    sheet_rows: list[str] = []
    for r_idx, row in enumerate(rows, start=1):
        cells: list[str] = []
        for c_idx, val in enumerate(row):
            if val == "":
                continue
            ref = f"{_col_letter(c_idx)}{r_idx}"
            s_idx = intern(val)
            cells.append(f'<c r="{ref}" t="s"><v>{s_idx}</v></c>')
        sheet_rows.append(f'<row r="{r_idx}">{"".join(cells)}</row>')

    ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    sst_items = "".join(f"<si><t>{escape(s)}</t></si>" for s in strings)
    sst_xml = f'<?xml version="1.0" encoding="UTF-8"?><sst xmlns="{ns}">{sst_items}</sst>'
    sheet_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<worksheet xmlns="{ns}"><sheetData>{"".join(sheet_rows)}</sheetData></worksheet>'
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/sharedStrings.xml", sst_xml)
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)
    return hashlib.sha256(path.read_bytes()).hexdigest()


_SYNTHETIC_ST1_ROWS: list[list[str]] = [
    ["Supplementary Table 1. Synthetic Codd 2021 table for unit testing."],
    [""],
    [
        "",
        "Locus",
        "Chr",
        "Sentinel snp",
        "BP_GRCh37",
        "GENE",
        "Novel/Known locus",
        "A1",
        "A2",
        "FREQ (A1)",
        "MAF",
        "Beta (95% CI)",
        "Pvalue ",
        "N_imp",
        "Beta (95% CI) Ejoint",
        "Pvalue Ejoint",
        "MR",
        "Euro Beta (95% CI)",
        "Euro Pvalue ",
    ],
    [
        "",
        "1",
        "1",
        "rs187540244",
        "11224327",
        "EXOSC10",
        "novel",
        "G",
        "A",
        "0.995",
        "0.005",
        "0.091 (0.061 , 0.120)",
        "1.2E-9",
        "455135.9",
        "0.093 (0.064 , 0.121)",
        "2.9E-10",
        "Y",
        "0.088 (0.059 , 0.118)",
        "4.9E-9",
    ],
    [
        "",
        "2",
        "1",
        "1:41236837_CT_C",
        "41236837",
        "NFYC",
        "novel",
        "CT",
        "C",
        "0.400",
        "0.400",
        "-0.015 (-0.019 , -0.011)",
        "1.0E-12",
        "460000",
        "-0.016 (-0.020 , -0.012)",
        "2.0E-13",
        "Y",
        "-0.015 (-0.019 , -0.011)",
        "1.0E-12",
    ],
    [
        "",
        "137",
        "23",
        "rs4898396",
        "154022818",
        "DKC1",
        "novel",
        "C",
        "A",
        "0.705",
        "0.295",
        "0.015 (0.011 , 0.018)",
        "7.7E-16",
        "463060.2",
        "0.015 (0.011 , 0.018)",
        "1.8E-16",
        "N",
        "0.014 (0.011 , 0.018)",
        "3.1E-14",
    ],
    [
        "",
        "NA",
        "11",
        "rs1609812",
        "5247141",
        "HBB",
        "novel",
        "G",
        "A",
        "0.160",
        "0.160",
        "-0.047 (-0.052 , -0.041)",
        "3.9E-65",
        "464716",
        "-0.045 (-0.050 , -0.040)",
        "1.0E-63",
        "N",
        "-0.046 (-0.052 , -0.041)",
        "6.3E-59",
    ],
    [
        "",
        "",
        "11",
        "rs334",
        "5248232",
        "",
        "",
        "T",
        "A",
        "0.998",
        "0.002",
        "-0.570 (-0.626 , -0.515)",
        "2.8E-90",
        "414304.5",
        "-0.553 (-0.610 , -0.496)",
        "2.2E-80",
        "N",
        "-0.665 (-0.989 , -0.342)*",
        "5.6E-5",
    ],
]


def test_extract_codd2021_rows_excludes_hbb_maps_chr23_and_parses_ejoint(tmp_path: Path) -> None:
    xlsx = tmp_path / "st1.xlsx"
    _write_synthetic_xlsx(xlsx, _SYNTHETIC_ST1_ROWS)
    rows = extract_codd2021_rows(xlsx)
    assert rows == [
        ("rs187540244", "1", "11224327", "G", "A", "0.093"),
        ("", "1", "41236837", "CT", "C", "-0.016"),
        ("rs4898396", "X", "154022818", "C", "A", "0.015"),
    ]


def test_build_codd2021_scoring_file_validates_with_open_published(tmp_path: Path) -> None:
    xlsx = tmp_path / "41588_2021_944_MOESM4_ESM.xlsx"
    _write_synthetic_xlsx(xlsx, _SYNTHETIC_ST1_ROWS)
    out = tmp_path / f"{CODD2021_PGS_ID}_GRCh37.txt.gz"
    count = build_codd2021_scoring_file(xlsx, out)
    assert count == 3
    scoring = ScoringFile.open_published(
        out,
        manifest_source="codd2021_ltl_sentinels_grch37",
        license_id=CODD2021_LICENSE,
        metadata_source=fingerprint(xlsx),
        pgs_id=CODD2021_PGS_ID,
    )
    summary = scoring.inspect()
    assert summary["pgs_id"] == CODD2021_PGS_ID
    assert summary["rows"] == 3
    assert summary["build"] == "GRCh37"
    assert summary["metadata"]["license"]["status"] == "permissive"
    assert summary["metadata"]["license"]["license_id"] == "CC-BY-4.0"
    assert summary["features"] == {"non_snv_alleles": 1}
    assert is_published_id(CODD2021_PGS_ID)


def test_postprocess_step_lifecycle_and_runner_preparation_without_pgs_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = refs_manifest.load().get("codd2021_ltl_sentinels_grch37")
    refs_root = tmp_path / "references"
    source_dir = refs_root / source.id
    xlsx = source_dir / "41588_2021_944_MOESM4_ESM.xlsx"
    sha = _write_synthetic_xlsx(xlsx, _SYNTHETIC_ST1_ROWS)

    # Pending before build when verify_only=True.
    (pending,) = postprocess.run(
        source, root=refs_root, verify_only=True, input_digests={xlsx.name: sha}
    )
    assert pending.status is ProcessStatus.PENDING

    # Build creates the derived scoring file and its provenance sidecar.
    (created,) = postprocess.run(source, root=refs_root, input_digests={xlsx.name: sha})
    assert created.status is ProcessStatus.CREATED and created.rows == 3

    # Re-running reports already-present; verify_only reports verified.
    (present,) = postprocess.run(source, root=refs_root, input_digests={xlsx.name: sha})
    assert present.status is ProcessStatus.ALREADY_PRESENT
    (verified,) = postprocess.run(
        source, root=refs_root, verify_only=True, input_digests={xlsx.name: sha}
    )
    assert verified.status is ProcessStatus.VERIFIED and verified.rows == 3

    # Write a lock matching our synthetic workbook so locate_scoring_file and PolygenicStage pass.
    lock_payload: dict[str, Any] = {
        "schema_version": 1,
        "sources": {
            source.id: {
                "version": source.version,
                "license": {
                    "id": source.license_id,
                    "standing": "permissive",
                    "authoritative": True,
                },
                "opt_in_required": False,
                "opt_in_granted": False,
                "manual_step_pending": False,
                "obligations": [],
                "files": {
                    xlsx.name: {
                        "url": source.files[0].url,
                        "sha256": sha,
                        "size_bytes": xlsx.stat().st_size,
                        "first_seen": "2026-12-13",
                    }
                },
            }
        },
    }
    (refs_root / "manifest.lock").write_text(json.dumps(lock_payload), encoding="utf-8")

    full = KnowledgePack.load(None)
    ltl_card = next(c for c in full.cards if c.id == "leukocyte_telomere_length_codd2021")
    located = locate_scoring_file(ltl_card, refs_root)
    assert isinstance(located, Path) and located.name == f"{CODD2021_PGS_ID}_GRCh37.txt.gz"

    # PolygenicStage prepares this published score even when pgs_catalog_metadata is absent.
    monkeypatch.setattr(
        "genetics.pgs.catalog.Catalog.default",
        classmethod(lambda cls: (_ for _ in ()).throw(PgsError("catalog absent"))),
    )
    stage = PolygenicStage(references_root=refs_root)
    monkeypatch.setattr(
        "genetics.pgs.runner.Plink2.discover",
        classmethod(lambda cls, **kw: object()),
    )
    monkeypatch.setattr(
        "genetics.pgs.runner.prepare_reference",
        lambda scoring, **kw: {"status": "not_run", "reason": "test panel absent"},
    )
    stage.prepare(KnowledgePack((ltl_card,), full.source_dir))
    prepared = stage.prepared[ltl_card.id]
    assert prepared.scoring is not None
    assert prepared.scoring.headers["pgs_id"] == CODD2021_PGS_ID
    assert prepared.scoring.metadata.license.status == "permissive"

    # Tampering with the derived scoring file fails provenance verification loudly.
    located.write_bytes(located.read_bytes() + b"\x00")
    with pytest.raises(PgsError, match="failed provenance verification"):
        locate_scoring_file(ltl_card, refs_root)
    (failed,) = postprocess.run(
        source, root=refs_root, verify_only=True, input_digests={xlsx.name: sha}
    )
    assert failed.status is ProcessStatus.FAILED


def test_fetched_codd2021_scoring_file_matches_published_sentinels() -> None:
    """When fetched locally, verify 195 sentinels, zero HBB rows, and exact Ejoint weights."""
    path = (
        Path(__file__).parents[2]
        / "data"
        / "references"
        / "codd2021_ltl_sentinels_grch37"
        / f"{CODD2021_PGS_ID}_GRCh37.txt.gz"
    )
    if not path.is_file():
        pytest.skip("Codd 2021 LTL scoring file not fetched on this machine")
    rows: list[list[str]] = []
    with gzip.open(path, "rt", encoding="utf-8") as stream:
        for line in stream:
            if not line.startswith("#"):
                rows.append(line.rstrip("\n").split("\t"))
    index = {name: i for i, name in enumerate(rows[0])}
    body = rows[1:]
    assert len(body) == 195
    rsids = {row[index["rsID"]] for row in body}
    assert "rs1609812" not in rsids and "rs334" not in rsids
    assert sum(1 for row in body if row[index["hm_chr"]] == "X") == 4
    weights = {
        (row[index["hm_chr"]], row[index["hm_pos"]]): (
            row[index["effect_allele"]],
            float(row[index["effect_weight"]]),
        )
        for row in body
    }
    assert weights[("1", "11224327")] == ("G", 0.093)  # EXOSC10 (rs187540244)
    assert weights[("1", "32279629")] == ("G", -0.018)  # SPOCD1 (rs6669563)
    assert weights[("X", "154022818")] == ("C", 0.015)  # DKC1 (rs4898396)
    # Also verify lock entry stands cleanly in committed manifest.lock.
    locked = refs_lock.read(reference_lock()).sources["codd2021_ltl_sentinels_grch37"]
    assert locked.license_id == "CC-BY-4.0"
