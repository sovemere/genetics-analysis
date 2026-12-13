"""Builders for published non-PGS-Catalog polygenic scoring files.

Each builder transforms a pinned, permissively licensed primary-literature supplementary
table into a validated PGS format-2.0 scoring file so the shared M9 engine evaluates it
with the exact same coverage, reference-distribution, and portability rules.
"""

from __future__ import annotations

import gzip
import math
import os
import re
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Final

from genetics.pgs.catalog import PgsError

CODD2021_PGS_ID: Final = "PUB_CODD2021_LTL_195"
CODD2021_LICENSE: Final = "CC-BY-4.0"
CODD2021_DOI: Final = "10.1038/s41588-021-00944-6"
CODD2021_GWAS_ANCESTRY: Final = "Multi-ancestry (including European):100"
"""Codd et al. 2021 ran the UK Biobank LTL GWAS across all 464,716 participants (predominantly
European plus smaller non-European groups) without publishing exact per-ancestry shares for
that GWAS subset in Supplementary Table 1; portability therefore retains an indeterminate
share rather than inventing a split."""

_SHEET_NS: Final = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
_REL_NS: Final = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG_REL_NS: Final = {"r": "http://schemas.openxmlformats.org/package/2006/relationships"}
_EXPECTED_SHEET_NAME: Final = "Supplementary Table 1"
_ALLELE_RE: Final = re.compile(r"^[ACGT]+$")
_RSID_RE: Final = re.compile(r"^rs[1-9][0-9]*$")
_WEIGHT_RE: Final = re.compile(r"^\s*([+-]?\d+(?:\.\d+)?)\s*\(")
_AUTOSOMES: Final = frozenset(str(i) for i in range(1, 23))
_HBB_EXCLUDED: Final = frozenset({"rs1609812", "rs334"})


def _col_index(cell_ref: str) -> int:
    letters = "".join(ch for ch in cell_ref if ch.isalpha())
    if not letters:
        raise PgsError(f"Malformed spreadsheet cell reference {cell_ref!r}.")
    index = 0
    for ch in letters:
        index = index * 26 + (ord(ch.upper()) - ord("A") + 1)
    return index - 1


def _resolve_sheet1_path(archive: zipfile.ZipFile) -> str:
    """Resolve ``Supplementary Table 1`` from workbook metadata when present."""
    names = set(archive.namelist())
    if "xl/workbook.xml" not in names:
        return "xl/worksheets/sheet1.xml"
    wb = ET.fromstring(archive.read("xl/workbook.xml"))
    sheets = wb.findall(".//m:sheet", _SHEET_NS)
    target_sheet = next(
        (s for s in sheets if s.attrib.get("name", "").strip() == _EXPECTED_SHEET_NAME),
        None,
    )
    if target_sheet is None:
        raise PgsError(f"Workbook has no sheet named {_EXPECTED_SHEET_NAME!r}.")
    rel_id = target_sheet.attrib.get(f"{{{_REL_NS}}}id")
    if rel_id and "xl/_rels/workbook.xml.rels" in names:
        rels = ET.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
        for rel in rels.findall("r:Relationship", _PKG_REL_NS):
            if rel.attrib.get("Id") == rel_id:
                target = rel.attrib.get("Target", "").lstrip("/")
                return target if target.startswith("xl/") else f"xl/{target}"
    return "xl/worksheets/sheet1.xml"


def _read_xlsx_sheet1(path: Path) -> list[list[str]]:
    """Read Supplementary Table 1 using stdlib XML parsing only."""
    try:
        with zipfile.ZipFile(path) as archive:
            shared: list[str] = []
            if "xl/sharedStrings.xml" in archive.namelist():
                sst = ET.fromstring(archive.read("xl/sharedStrings.xml"))
                for si in sst.findall("m:si", _SHEET_NS):
                    shared.append("".join(t.text or "" for t in si.findall(".//m:t", _SHEET_NS)))
            sheet_path = _resolve_sheet1_path(archive)
            root = ET.fromstring(archive.read(sheet_path))
    except (OSError, KeyError, zipfile.BadZipFile, ET.ParseError) as exc:
        raise PgsError(f"Cannot read Codd 2021 Supplementary Table 1 workbook: {exc}") from exc

    rows: list[list[str]] = []
    for row in root.findall(".//m:sheetData/m:row", _SHEET_NS):
        cells: dict[int, str] = {}
        for cell in row.findall("m:c", _SHEET_NS):
            idx = _col_index(cell.attrib.get("r", ""))
            cell_type = cell.attrib.get("t")
            value_el = cell.find("m:v", _SHEET_NS)
            inline_el = cell.find("m:is", _SHEET_NS)
            if value_el is not None and value_el.text is not None:
                if cell_type == "s":
                    try:
                        cells[idx] = shared[int(value_el.text)]
                    except (ValueError, IndexError) as exc:
                        raise PgsError(
                            f"Invalid shared string index {value_el.text!r} in workbook."
                        ) from exc
                else:
                    cells[idx] = value_el.text
            elif inline_el is not None:
                cells[idx] = "".join(t.text or "" for t in inline_el.findall(".//m:t", _SHEET_NS))
            else:
                cells[idx] = ""
        if cells:
            width = max(cells) + 1
            rows.append([cells.get(i, "") for i in range(width)])
    return rows


def _parse_ejoint_beta(raw: str, label: str) -> str:
    match = _WEIGHT_RE.match(raw)
    if match is None:
        raise PgsError(f"Codd 2021 row {label}: cannot parse Ejoint beta from {raw!r}.")
    token = match.group(1)
    value = float(token)
    if not math.isfinite(value):
        raise PgsError(f"Codd 2021 row {label}: nonfinite Ejoint beta.")
    return token


def extract_codd2021_rows(xlsx_path: Path) -> list[tuple[str, str, str, str, str, str]]:
    """Extract ``(rsid, chrom, pos, effect_allele, other_allele, ejoint_beta)`` rows.

    Excludes the two HBB rows (``rs1609812``, ``rs334``, locus ``NA``) that Codd et al.
    explicitly report as a technical artifact of using HBB as the qPCR control gene.
    Maps chromosome ``23`` to ``X``.
    """
    rows = _read_xlsx_sheet1(xlsx_path)
    header_idx: int | None = None
    col_map: dict[str, int] = {}
    required = {
        "Locus",
        "Chr",
        "Sentinel snp",
        "BP_GRCh37",
        "GENE",
        "A1",
        "A2",
        "Beta (95% CI) Ejoint",
    }
    for idx, row in enumerate(rows[:10]):
        mapping = {cell.strip(): pos for pos, cell in enumerate(row) if cell.strip()}
        if required <= mapping.keys():
            header_idx = idx
            col_map = mapping
            break
    if header_idx is None:
        raise PgsError("Codd 2021 Supplementary Table 1 lacks expected header columns.")

    extracted: list[tuple[str, str, str, str, str, str]] = []
    seen_loci: set[tuple[str, str, tuple[str, str]]] = set()
    current_locus = ""
    current_gene = ""
    excluded_hbb: set[str] = set()

    for line_no, row in enumerate(rows[header_idx + 1 :], start=header_idx + 2):
        if not any(cell.strip() for cell in row):
            continue

        def field(name: str, _row: list[str] = row) -> str:
            idx = col_map[name]
            return _row[idx].strip() if idx < len(_row) else ""

        if field("Locus"):
            current_locus = field("Locus")
            current_gene = field("GENE")
        elif field("GENE"):
            current_gene = field("GENE")

        snp = field("Sentinel snp")
        if current_locus.upper() == "NA" or current_gene.upper() == "HBB" or snp in _HBB_EXCLUDED:
            excluded_hbb.add(snp)
            continue

        raw_chrom = field("Chr").upper()
        if raw_chrom == "23":
            chrom = "X"
        elif raw_chrom in _AUTOSOMES or raw_chrom == "X":
            chrom = raw_chrom
        else:
            raise PgsError(
                f"Codd 2021 row {line_no} ({snp}): unsupported chromosome {raw_chrom!r}."
            )

        pos = field("BP_GRCh37")
        if not (pos.isascii() and pos.isdigit()) or int(pos) <= 0:
            raise PgsError(f"Codd 2021 row {line_no} ({snp}): invalid GRCh37 position {pos!r}.")

        a1 = field("A1").upper()
        a2 = field("A2").upper()
        if not (_ALLELE_RE.fullmatch(a1) and _ALLELE_RE.fullmatch(a2)) or a1 == a2:
            raise PgsError(f"Codd 2021 row {line_no} ({snp}): invalid alleles {a1!r}/{a2!r}.")

        weight = _parse_ejoint_beta(field("Beta (95% CI) Ejoint"), f"{line_no} ({snp})")
        rsid = snp if _RSID_RE.fullmatch(snp) else ""
        allele_pair = (a1, a2) if a1 <= a2 else (a2, a1)
        key = (chrom, pos, allele_pair)
        if key in seen_loci:
            raise PgsError(f"Codd 2021 row {line_no} ({snp}): duplicate variant {key}.")
        seen_loci.add(key)
        extracted.append((rsid, chrom, pos, a1, a2, weight))

    if not extracted:
        raise PgsError("Codd 2021 Supplementary Table 1 yielded no score variants.")
    missing_hbb = sorted(_HBB_EXCLUDED - excluded_hbb)
    if missing_hbb:
        raise PgsError(
            "Codd 2021 Supplementary Table 1 did not contain the expected HBB artifact rows "
            f"to exclude: {', '.join(missing_hbb)}."
        )
    return extracted


def build_codd2021_scoring_file(xlsx_path: Path, output_path: Path) -> int:
    """Write a PGS format-2.0 gzipped scoring file from Codd 2021 Supplementary Table 1."""
    rows = extract_codd2021_rows(xlsx_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    header_lines = [
        "###PUBLISHED POLYGENIC SCORE FILE (PGS Catalog format 2.0 compatible)",
        "#format_version=2.0",
        f"#pgs_id={CODD2021_PGS_ID}",
        "#pgs_name=Codd2021_LTL_195_Ejoint",
        "#trait_reported=Leukocyte telomere length (log-transformed, Z-standardized T/S ratio)",
        "#genome_build=GRCh37",
        f"#variants_number={len(rows)}",
        "#weight_type=Beta",
        "#HmPOS_build=GRCh37",
        f"#citation_doi={CODD2021_DOI}",
        f"#license={CODD2021_LICENSE}",
        f"#gwas_ancestry={CODD2021_GWAS_ANCESTRY}",
        "\t".join(
            [
                "rsID",
                "chr_name",
                "chr_position",
                "effect_allele",
                "other_allele",
                "effect_weight",
                "hm_source",
                "hm_rsID",
                "hm_chr",
                "hm_pos",
            ]
        ),
    ]
    fd, tmp_name = tempfile.mkstemp(
        dir=output_path.parent, prefix=f".{output_path.name}.", suffix=".tmp"
    )
    tmp_path = Path(tmp_name)
    try:
        os.close(fd)
        with gzip.open(tmp_path, "wt", encoding="utf-8", newline="\n") as handle:
            for line in header_lines:
                handle.write(line + "\n")
            for rsid, chrom, pos, a1, a2, weight in rows:
                handle.write(
                    "\t".join(
                        [rsid, chrom, pos, a1, a2, weight, "Codd2021_ST1_GRCh37", rsid, chrom, pos]
                    )
                    + "\n"
                )
        os.replace(tmp_path, output_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return len(rows)
