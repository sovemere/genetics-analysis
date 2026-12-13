"""M9.6 polygenic cards end to end, on fabricated scores, panels, cards and exports.

The export is the committed synthetic fixture; the score's five rows sit on positions it
carries. The panel is the M9.4 fixed-seed synthetic panel relabelled with real 1000 Genomes
codes. Score inputs and observations are fabricated. Authored-pack tests retain real
public study definitions and citations. No real reference payload, personal export or
private run is read.
"""

from __future__ import annotations

import gc
import gzip
import hashlib
import itertools
import json
import math
import weakref
from pathlib import Path
from typing import Any

import polars as pl
import pytest
import test_pgs_reference
from fastapi.testclient import TestClient
from test_pgs_engine import dosage
from test_pgs_portability import GWAS, Placed
from test_pgs_reference import MultiPlink, build_panel, calls
from typer.testing import CliRunner

from genetics.ancestry.context import AncestryContext
from genetics.cli.main import app
from genetics.engine.card_lint import lint_pack
from genetics.engine.cards import (
    Ancestry,
    CardError,
    Effect,
    EffectMeasure,
    Evidence,
    EvidenceTier,
    KnowledgePack,
    Replication,
    parse_file,
)
from genetics.engine.confidence import ConfidenceTier, calculate_polygenic_confidence
from genetics.engine.matcher import MatchStatus
from genetics.external.plink2 import Plink2NotFoundError
from genetics.ingest import ingest
from genetics.ingest.schema import GenotypeTable
from genetics.paths import runs_dir
from genetics.pgs import reference as pgs_reference
from genetics.pgs import runner
from genetics.pgs.cards import (
    INTERVAL_BASIS,
    NOT_A_RISK,
    assemble_polygenic_card,
    build_result,
    face_text,
    record_digest,
)
from genetics.pgs.catalog import ID_COLUMN, TERMS_COLUMN, Catalog, PgsError, ScoreMetadata
from genetics.pgs.records import ScoreRecords, encode, score_file_name
from genetics.pgs.runner import PolygenicStage, locate_scoring_file
from genetics.pgs.scoring import ScoringFile
from genetics.qc.report import InferredSex
from genetics.refs import lock as refs_lock
from genetics.run import reads
from genetics.run.bundle import (
    CARDS_NAME,
    MANIFEST_NAME,
    PGS_NAME,
    REPRODUCTIVE_POLYGENIC_FORMAT_VERSION,
    SCORE_FILES_FORMAT_VERSION,
    BundleError,
    read_bundle,
)
from genetics.run.pipeline import analyse, save
from genetics.web import WebConfig, create_app

EXPORT = Path(__file__).parents[1] / "fixtures" / "synthetic" / "ancestry_v2_male.txt"
REAL_POPS = (("CEU", "EUR"), ("KHV", "EAS"), ("YRI", "AFR"))
# (position, effect, other, weight): the fixture export calls CC, CT, CT, CT, AA here.
ROWS = [
    (284347, "C", "A", 0.4),
    (825342, "T", "C", 0.3),
    (1926295, "C", "T", -0.2),
    (2600571, "T", "C", 0.5),
    (423627, "A", "G", 0.25),
]
CEU = Placed("CEU", "EUR", [("CEU", 1.0), ("YRI", 9.0)])
DOI = "10.5555/synthetic-pgs"

CARD = f"""
schema_version: 4
cards:
  - id: synthetic_polygenic
    section: physical_health
    kind: polygenic
    title: Synthetic polygenic score
    pgs: {{id: PGS000001, source: pgs000001_grch37}}
    trait: synthetic trait
    summary: A fabricated five-variant score used only by tests.
    detail: Every weight, frequency and rate here is invented.
    evidence:
      tier: gwas
      effect: {{measure: odds_ratio, value: 1.5, ci_low: 1.4, ci_high: 1.6,
               context: per standard deviation of the synthetic score}}
      sample_size: 100000
      ancestry: [EUR]
      replication: independent
      within_family_attenuation: 0.6
    decile_outcomes:
      measure: cumulative incidence to age 80
      population: a synthetic cohort
      sample_size: 50000
      source: "{DOI}"
      base_rate: 0.1
      rates: [0.04, 0.05, 0.06, 0.07, 0.08, 0.1, 0.11, 0.13, 0.15, 0.21]
    citations:
      - {{type: doi, id: "{DOI}", title: A synthetic polygenic score study}}
"""


@pytest.fixture
def fake() -> MultiPlink:
    return MultiPlink(Path("synthetic-plink"), "synthetic-test")


@pytest.fixture
def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    monkeypatch.setattr(test_pgs_reference, "POPS", REAL_POPS)
    monkeypatch.setattr("genetics.pgs.reference.cache_dir", lambda: tmp_path / "cache")
    monkeypatch.setenv("GENETICS_DATA_DIR", str(tmp_path / "data"))
    root = tmp_path / "refs"
    build_panel(
        root,
        {
            "1": [
                (pos, other, effect, calls(30, 0.2 + i / 10, seed=i))
                for i, (pos, effect, other, _) in enumerate(ROWS)
            ]
        },
    )
    knowledge = tmp_path / "knowledge"
    knowledge.mkdir()
    (knowledge / "polygenic.yaml").write_text(CARD, encoding="utf-8")
    scoring_path = tmp_path / "score" / "synthetic-score.txt"
    scoring_path.parent.mkdir()
    scoring_path.write_text(
        "#format_version=2.0\n#pgs_id=PGS000001\n#genome_build=GRCh37\n"
        f"#variants_number={len(ROWS)}\n#weight_type=beta\n"
        "rsID\tchr_name\tchr_position\teffect_allele\tother_allele\teffect_weight\n"
        + "".join(
            f"rs{1000 + i}\t1\t{pos}\t{effect}\t{other}\t{weight}\n"
            for i, (pos, effect, other, weight) in enumerate(ROWS)
        ),
        encoding="utf-8",
    )
    catalog = Catalog(
        {
            "PGS000001": ScoreMetadata(
                "PGS000001",
                ({ID_COLUMN: "PGS000001", TERMS_COLUMN: "CC0-1.0", GWAS: "European:100"},),
            )
        },
        {"filename": "synthetic_metadata.csv", "sha256": "c" * 64, "size_bytes": 100},
        "pgs_all_metadata_scores.csv",
    )
    monkeypatch.setattr(runner, "locate_scoring_file", lambda card, root: scoring_path)
    return {"root": root, "knowledge": knowledge, "catalog": catalog, "scoring": scoring_path}


def stage(setup: dict[str, Any], fake: MultiPlink, **kwargs: Any) -> PolygenicStage:
    return PolygenicStage(
        references_root=setup["root"],
        plink=fake,
        catalog=setup["catalog"],
        workers=1,
        placement=kwargs.pop("placement", CEU),
        **kwargs,
    )


def run(setup: dict[str, Any], fake: MultiPlink, **kwargs: Any) -> Any:
    return analyse(
        EXPORT,
        knowledge_dir=setup["knowledge"],
        ancestry=lambda table, qc: AncestryContext.not_run("synthetic: no ancestry stage"),
        no_impute=True,
        polygenic=stage(setup, fake, **kwargs),
    )


def polygenic_card(analysis: Any) -> Any:
    return next(c for c in analysis.cards if c.card_id == "synthetic_polygenic")


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------


def _mutated(old: str, new: str) -> str:
    assert old in CARD
    return CARD.replace(old, new, 1)


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ("schema_version: 4", "schema_version: 3", "schema_version 4"),
        ("section: physical_health", "section: ancestry", "does not belong"),
        ("id: PGS000001,", "id: PGS1,", "PGS Catalog score ID"),
        (
            "used only by tests.",
            "used only by tests {confidence}.",
            "cannot be filled",
        ),
        (f'source: "{DOI}"', 'source: "10.5555/other"', "citations"),
        ("rates: [0.04,", "rates: [4,", "proportions"),
        ("rates: [0.04, 0.05,", "rates: [", "exactly ten"),
        ("trait: synthetic trait", "trait: ''", "trait"),
    ],
)
def test_polygenic_schema_refuses_malformed_cards(old: str, new: str, message: str) -> None:
    with pytest.raises(CardError, match=message):
        parse_file(_mutated(old, new), "polygenic.yaml")


def test_polygenic_card_parses_and_lints() -> None:
    (card,) = parse_file(CARD, "polygenic.yaml")
    assert card.pgs is not None and card.pgs.pgs_id == "PGS000001"
    assert card.decile_outcomes is not None and len(card.decile_outcomes.rates) == 10
    assert card.evidence is not None and card.evidence.within_family_attenuation == 0.6
    report = lint_pack(KnowledgePack((card,), Path(".")), resolve_variants=False)
    assert report.ok, report.issues


# ---------------------------------------------------------------------------
# Confidence: the calculator's own weights and thresholds
# ---------------------------------------------------------------------------


def evidence(**changes: Any) -> Evidence:
    base: dict[str, Any] = {
        "tier": EvidenceTier.GWAS,
        "effect": Effect(EffectMeasure.ODDS_RATIO, 4.0),
        "sample_size": 100_000,
        "ancestry": (Ancestry.EUR,),
        "replication": Replication.META_ANALYSIS,
    }
    return Evidence(**{**base, **changes})


@pytest.mark.parametrize(
    ("kwargs", "tier", "ceiling"),
    [
        ({}, ConfidenceTier.WELL_ESTABLISHED, None),
        ({"weight_coverage": 0.2}, ConfidenceTier.LIMITED, "coverage"),
        ({"weight_coverage": 0.4}, ConfidenceTier.MODERATE, "coverage"),
        ({"weighted_quality": 0.2}, ConfidenceTier.LIKELY_ARTIFACT, "imputation_quality"),
        ({"weighted_quality": 0.7}, ConfidenceTier.MODERATE, "imputation_quality"),
        ({"ancestry_match": None}, ConfidenceTier.STRONG, "ancestry"),
        ({"ancestry_match": 0.0}, ConfidenceTier.LIMITED, "ancestry"),
    ],
)
def test_polygenic_confidence_ceilings(
    kwargs: dict[str, Any], tier: ConfidenceTier, ceiling: str | None
) -> None:
    inputs: dict[str, Any] = {
        "weight_coverage": 1.0,
        "weighted_quality": 1.0,
        "unknown_quality_weight_fraction": 0.0,
        "ancestry_match": 1.0,
    }
    result = calculate_polygenic_confidence(evidence(), **{**inputs, **kwargs})
    assert result.tier is tier
    assert list(result.ceilings) == ([] if ceiling is None else [ceiling])
    weak = calculate_polygenic_confidence(evidence(tier=EvidenceTier.CANDIDATE_GENE), **inputs)
    assert weak.tier is ConfidenceTier.MODERATE and weak.ceilings == ("evidence",)


# ---------------------------------------------------------------------------
# The run: one engine, two front-ends
# ---------------------------------------------------------------------------


def test_a_run_scores_places_and_faces_the_card_without_a_point(
    setup: dict[str, Any], fake: MultiPlink
) -> None:
    analysis = run(setup, fake)
    card = polygenic_card(analysis)
    assert card.status is MatchStatus.COMPUTED
    record = analysis.polygenic["synthetic_polygenic"]
    result = card.computation["result"]
    assert result["score_sha256"] == record_digest(record)
    assert result["phase"] == "before" and result["imputation_mode"] == "disabled"
    # No point estimate leaves the private record: no sum, no point percentile.
    text = json.dumps(result)
    assert "person_sum" not in text and '"percentile"' not in text
    low, high = result["position"]["percentile_interval_95"]
    assert low < high
    # Every statement 4.5 requires is on the face.
    assert "between the" in card.summary and INTERVAL_BASIS in card.summary
    assert "Ancestry portability: matched" in card.summary
    assert "Within-family studies retain about 60%" in card.summary
    assert "against 10% overall" in card.summary and "not a prediction for you" in card.summary
    assert card.computation["reliability"]["tier"] is not None
    assert result["portability"]["ancestry_match"] == 1.0


def test_both_phases_variant_coverage_reaches_the_card_face(
    setup: dict[str, Any], fake: MultiPlink
) -> None:
    original = ingest(EXPORT).table
    last = ROWS[-1][0]
    reduced = GenotypeTable(original.frame.filter(pl.col("pos_grch37") != last), vendor="synthetic")
    prepared = stage(setup, fake)
    prepared.prepare(KnowledgePack.load(setup["knowledge"]))
    cards, records = prepared.score(
        table=reduced,
        sex=InferredSex.MALE,
        dosages=lambda: iter([dosage(last, ref="G")]),
        ancestry=AncestryContext.not_run("synthetic acceptance").to_dict(),
        imputation_provenance=None,
    )
    card = cards["synthetic_polygenic"]
    assert card.computation is not None
    coverage = card.computation["result"]["phase_coverage"]
    assert coverage["before"]["variants_covered"] == 4
    assert coverage["after"]["variants_covered"] == 5
    assert "Original array: 4/5 variants (80%)" in card.summary
    assert "After imputation: 5/5 variants (100%)" in card.summary
    assert (
        coverage["before"]["weight_fraction"]
        == records["synthetic_polygenic"]["coverage"]["before"]["weight"]["fraction"]
    )


def test_disabled_coverage_is_unavailable_not_zero(setup: dict[str, Any], fake: MultiPlink) -> None:
    card = polygenic_card(run(setup, fake))
    assert "After imputation: unavailable (disabled)" in card.summary
    assert "After imputation: 0" not in card.summary


@pytest.mark.parametrize(
    "source, dr2", [("direct", None), ("imputed_untyped", 1.0), ("imputed_untyped", None)]
)
def test_large_quality_aggregation_stays_in_unit_interval(
    setup: dict[str, Any], fake: MultiPlink, source: str, dr2: float | None
) -> None:
    analysis = run(setup, fake)
    card = polygenic_card(analysis)
    record = analysis.polygenic[card.card_id]
    # A fabricated all-equal weighted observation set isolates the accumulation
    # error seen at real-score scale. No live weights or observations are read.
    prototype = record["terms"][0]
    record["terms"] = [
        {
            **prototype,
            "row_number": i,
            "weight": 0.1,
            "before": {**prototype["before"], "source": source, "dr2": dr2},
        }
        for i in range(10000)
    ]
    record["reference_distribution"]["before"]["comparable_rows"] = list(range(10000))
    ordinary = 0.0
    for _ in range(10000):
        ordinary += 0.1
    assert ordinary > math.fsum([0.1] * 10000)
    result = assemble_polygenic_card(card.card, record)
    assert result.computation is not None
    expected = 0.0 if source != "direct" and dr2 is None else 1.0
    assert result.computation["result"]["quality"]["weighted_quality"] == expected
    assert (
        result.computation["result"]["quality"]["unknown_quality_weight_fraction"] == 1.0 - expected
    )
    # Existing display-1 snapshots are re-derived using their original arithmetic.
    legacy = build_result(card.computation["result"]["authored"], record, display_schema_version=1)
    key = "weighted_quality" if expected else "unknown_quality_weight_fraction"
    assert legacy["quality"][key] > 1.0


def test_not_fetched_unlicensed_and_unplaced_cards_still_render_with_reasons(
    setup: dict[str, Any], fake: MultiPlink, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runner, "locate_scoring_file", lambda card, root: "Not fetched. `fix`.")
    card = polygenic_card(run(setup, fake))
    assert card.status is MatchStatus.NOT_RUN and "Not fetched. `fix`." in card.summary
    assert card.computation["result"] is None and card.computation["reliability"]["tier"] is None

    monkeypatch.setattr(runner, "locate_scoring_file", lambda card, root: setup["scoring"])
    restricted = Catalog(
        {
            "PGS000001": ScoreMetadata(
                "PGS000001",
                ({ID_COLUMN: "PGS000001", TERMS_COLUMN: "CC-BY-NC-ND-4.0"},),
            )
        },
        setup["catalog"].source,
        "pgs_all_metadata_scores.csv",
    )
    setup = {**setup, "catalog": restricted}
    card = polygenic_card(run(setup, fake))
    assert card.status is MatchStatus.NOT_RUN and "opt-in" in card.summary


def test_a_missing_plink_fails_before_reference_preparation_or_ingest(
    setup: dict[str, Any], fake: MultiPlink, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Preparing one real score's reference takes minutes; a missing PLINK 2 used to
    # surface only at the first score, after every reference had been prepared.
    from genetics.run import pipeline

    reached: list[str] = []
    monkeypatch.setattr(runner, "prepare_reference", lambda *a, **k: reached.append("reference"))
    monkeypatch.setattr(pipeline, "ingest", lambda *a, **k: reached.append("ingest"))
    polygenic = stage(setup, fake, tools_root=tmp_path / "no-tools")
    polygenic.plink = None
    with pytest.raises(Plink2NotFoundError, match="genetics tools install --only plink2"):
        analyse(EXPORT, knowledge_dir=setup["knowledge"], no_impute=True, polygenic=polygenic)
    assert reached == []


def test_a_run_holds_one_reference_extraction_at_a_time(
    setup: dict[str, Any], fake: MultiPlink, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A genome-wide extraction is about 2.5 GB, and holding the pack's 14 from preparation
    # to scoring exhausted a 32 GB machine: each must be freed before the next one loads.
    again = CARD.replace("id: synthetic_polygenic", "id: synthetic_polygenic_again")
    (setup["knowledge"] / "again.yaml").write_text(again, encoding="utf-8")
    live: list[weakref.ref[Any]] = []
    held: list[int] = []
    reads: list[str] = []
    native_extract, native_read = pgs_reference.extract, pgs_reference._extract_chromosome

    def tracked(*args: Any, **kwargs: Any) -> Any:
        gc.collect()
        held.append(sum(ref() is not None for ref in live))
        extraction = native_extract(*args, **kwargs)
        live.append(weakref.ref(extraction))
        return extraction

    def counted(*args: Any) -> Any:
        reads.append(args[2])
        return native_read(*args)

    monkeypatch.setattr(pgs_reference, "extract", tracked)
    monkeypatch.setattr(runner, "extract", tracked)
    monkeypatch.setattr(pgs_reference, "_extract_chromosome", counted)
    analysis = run(setup, fake)
    # Two preparations, then two reloads; the panel is read once and the cache after that.
    assert held == [0, 0, 0, 0] and reads == ["1"]
    records = [analysis.polygenic[c] for c in ("synthetic_polygenic", "synthetic_polygenic_again")]
    assert records[0]["reference_distribution"]["status"] == "computed"
    assert records[0]["reference_distribution"] == records[1]["reference_distribution"]


def test_a_run_reads_the_dosage_stream_once_for_all_its_scores(
    setup: dict[str, Any], fake: MultiPlink
) -> None:
    """Each score once re-read the whole imputed stream: about 50 min each at acceptance."""
    again = CARD.replace("id: synthetic_polygenic", "id: synthetic_polygenic_again")
    (setup["knowledge"] / "again.yaml").write_text(again, encoding="utf-8")
    original = ingest(EXPORT).table
    last = ROWS[-1][0]
    reduced = GenotypeTable(original.frame.filter(pl.col("pos_grch37") != last), vendor="synthetic")
    # A record no score uses, before and after the one they do, and the one they use.
    stream = [dosage(last - 1, ref="G"), dosage(last, ref="G"), dosage(last + 1, ref="G")]
    opened: list[int] = []

    def dosages() -> Any:
        opened.append(1)
        return iter(stream)

    prepared = stage(setup, fake)
    prepared.prepare(KnowledgePack.load(setup["knowledge"]))
    cards, records = prepared.score(
        table=reduced,
        sex=InferredSex.MALE,
        dosages=dosages,
        ancestry=AncestryContext.not_run("synthetic acceptance").to_dict(),
        imputation_provenance=None,
    )
    assert opened == [1]
    first, second = records["synthetic_polygenic"], records["synthetic_polygenic_again"]
    assert first == second and first["after"]["status"] == "scored"
    # The digest each record keeps is the whole stream's, as a per-score read recorded it.
    streamed = hashlib.sha256()
    for record in stream:
        text = json.dumps(record.to_dict(), sort_keys=True, separators=(",", ":"))
        streamed.update(text.encode() + bytes([10]))
    assert first["dosage_stream_sha256"] == streamed.hexdigest()
    assert cards["synthetic_polygenic"].summary == cards["synthetic_polygenic_again"].summary


def test_an_interrupted_run_rescores_only_the_scores_it_had_not_saved(
    setup: dict[str, Any], fake: MultiPlink, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A genome-wide imputed score takes minutes; one finished is never computed again."""
    from genetics.paths import run_parts_dir

    again = CARD.replace("id: synthetic_polygenic", "id: synthetic_polygenic_again")
    (setup["knowledge"] / "again.yaml").write_text(again, encoding="utf-8")
    fresh = run(setup, fake)
    scored: list[str] = []
    original = runner.PolygenicStage._score_one

    def scoring(self: Any, item: Any, *args: Any, **kwargs: Any) -> Any:
        scored.append(item.card.id)
        if len(scored) == 2:
            raise KeyboardInterrupt
        return original(self, item, *args, **kwargs)

    def resumable(**kwargs: Any) -> Any:
        return analyse(
            EXPORT,
            knowledge_dir=setup["knowledge"],
            ancestry=lambda table, qc: AncestryContext.not_run("synthetic: no ancestry stage"),
            no_impute=True,
            polygenic=stage(setup, fake),
            resumable=True,
            **kwargs,
        )

    monkeypatch.setattr(runner.PolygenicStage, "_score_one", scoring)
    with pytest.raises(KeyboardInterrupt):
        resumable()
    first, second = scored
    messages: list[str] = []
    resumed = resumable(progress=messages.append)
    assert scored[2:] == [second]
    assert "Reusing the saved PGS000001 score" in messages
    assert "1 polygenic score(s)" in next(m for m in messages if m.startswith("Resuming"))
    for card_id in (first, second):
        assert resumed.polygenic[card_id] == fresh.polygenic[card_id]
        cards = [
            next(c for c in analysis.cards if c.card_id == card_id) for analysis in (resumed, fresh)
        ]
        assert cards[0].computation == cards[1].computation
        assert cards[0].summary == cards[1].summary
    saving: list[str] = []
    bundle = read_bundle(save(resumed, progress=saving.append))
    assert bundle.polygenic is not None and bundle.polygenic[first] == fresh.polygenic[first]
    assert not run_parts_dir().exists()
    # Checking a saved imputed score takes most of a minute; each one is announced.
    checks = [m for m in saving if m.startswith("Checking saved polygenic score")]
    assert len(checks) == 2 and checks[0].startswith("Checking saved polygenic score 1/2: ")


def test_a_saved_score_made_under_another_ancestry_result_is_rescored(
    setup: dict[str, Any], fake: MultiPlink, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each record carries the run's ancestry, and the bundle refuses one that differs.

    A resumed run recomputes ancestry. When it differed, by a last bit in polars' sums
    (2026-11-02), the reused scores failed the bundle check after the rest of the run.
    """
    from genetics.paths import run_parts_dir

    def resumable(reason: str, **kwargs: Any) -> Any:
        return analyse(
            EXPORT,
            knowledge_dir=setup["knowledge"],
            ancestry=lambda table, qc: AncestryContext.not_run(reason),
            no_impute=True,
            polygenic=stage(setup, fake),
            resumable=True,
            **kwargs,
        )

    resumable("synthetic: first ancestry result")  # parts saved, run never saved
    scored: list[str] = []
    original = runner.PolygenicStage._score_one

    def scoring(self: Any, item: Any, *args: Any, **kwargs: Any) -> Any:
        scored.append(item.card.id)
        return original(self, item, *args, **kwargs)

    monkeypatch.setattr(runner.PolygenicStage, "_score_one", scoring)
    messages: list[str] = []
    resumed = resumable("synthetic: another ancestry result", progress=messages.append)
    assert scored == ["synthetic_polygenic"]
    assert (
        "The saved PGS000001 score was made under a different ancestry result; rescoring"
        in messages
    )
    assert read_bundle(save(resumed)).polygenic is not None
    assert not run_parts_dir().exists()


def test_no_reference_panel_leaves_the_score_unplaced_but_recorded(
    setup: dict[str, Any], fake: MultiPlink, tmp_path: Path
) -> None:
    analysis = run({**setup, "root": tmp_path / "empty-refs"}, fake)
    card = polygenic_card(analysis)
    assert card.status is MatchStatus.NOT_RUN and "No reference distribution" in card.summary
    assert analysis.polygenic["synthetic_polygenic"]["reference_distribution"]["status"] == (
        "not_run"
    )
    assert card.computation["result"]["position"] is None


def test_saved_run_round_trips_through_bundle_cli_and_dashboard(
    setup: dict[str, Any], fake: MultiPlink, parity_check: Any
) -> None:
    analysis = run(setup, fake)
    path = save(analysis)
    bundle = read_bundle(path)
    stored = next(c for c in bundle.cards if c.card_id == "synthetic_polygenic")
    assert stored.kind == "polygenic" and stored.status == "computed"
    assert stored.confidence_tier == polygenic_card(analysis).computation["reliability"]["tier"]
    assert bundle.polygenic is not None
    assert bundle.polygenic["synthetic_polygenic"] == analysis.polygenic["synthetic_polygenic"]

    shown = CliRunner().invoke(app, ["runs", "show", bundle.run_id, "--json"])
    assert shown.exit_code == 0, shown.output
    card_json = next(c for c in json.loads(shown.stdout)["cards"] if c["kind"] == "polygenic")
    assert card_json["computation"] == stored.computation
    assert card_json["citations"][0]["id"] == DOI
    # M13.5: the only saved run with a placed score. Its chart is drawn from the
    # distribution and position that `runs card` prints.
    assert parity_check(path).drawn == 2, "one placed score, grouped by section and by tier"
    # Whether the score was compared with an ancestry-matched reference is a result, not
    # chart geometry, so the page's flag is held to the saved one.
    import dataclasses

    from genetics.testing.parity import ParityError
    from genetics.web.polygenic import PolygenicView

    build = PolygenicView.of.__func__  # type: ignore[attr-defined]

    def flipped(cls: type[PolygenicView], computation: Any) -> PolygenicView | None:
        view: PolygenicView | None = build(cls, computation)
        if view is None:
            return None
        return dataclasses.replace(view, ancestry_matched=not view.ancestry_matched)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(PolygenicView, "of", classmethod(flipped))
        with pytest.raises(ParityError, match=r"polygenic\.ancestry_matched differs"):
            parity_check(path)

    config = WebConfig(runs_root=runs_dir())
    with TestClient(create_app(config), base_url="http://127.0.0.1:8765") as client:
        page = client.get(f"/runs/{bundle.run_id}")
        assert page.status_code == 200 and 'class="pgschart pgschart-compact"' in page.text
        detail = client.get(f"/runs/{bundle.run_id}/cards/synthetic_polygenic")
        assert detail.status_code == 200
        html = detail.text
        assert 'class="pgsband"' in html and html.count('class="pgsbar"') >= 1
        assert "Absolute rates by score decile" in html and "overlaps" in html
        assert "Why this tier" in html and "Comparable weight" in html
        assert "Before and after coverage" in html
        assert "After imputation: unavailable (disabled)" in html
        # M14.5: the run's QC page lists the placed score's coverage as its card saved it.
        qc = client.get(f"/runs/{bundle.run_id}/qc")
        assert qc.status_code == 200
        assert 'href="/runs/' + bundle.run_id + '/cards/synthetic_polygenic"' in qc.text
    assert stored.computation is not None
    result = stored.computation["result"]
    before = result["phase_coverage"]["before"]
    row = reads.coverage_report(bundle)["polygenic"][0]
    assert row["card_id"] == "synthetic_polygenic" and row["placed"] is True
    assert row["pgs_id"] == result["pgs_id"] and row["phase"] == result["phase"]
    assert row["phase_coverage"] == result["phase_coverage"]
    assert row["comparable_weight_fraction"] == result["coverage"]["comparable_weight_fraction"]
    assert row["reason"] is None
    shown_fraction = f"{before['variant_fraction'] * 100:.1f}%"
    assert shown_fraction in qc.text and "unavailable: disabled" in qc.text


def test_health_pack_on_synthetic_scores_preserves_scope_and_missing_absolute_rates(
    setup: dict[str, Any], fake: MultiPlink
) -> None:
    # Exercise the shipped authoring through the shared pipeline, bundle, CLI and
    # dashboard using the fabricated five-row score. No live weights are read.
    authored = Path(__file__).parents[2] / "knowledge" / "health" / "polygenic.yaml"
    text = authored.read_text(encoding="utf-8")
    for pgs_id, source_id in (
        ("PGS000007", "pgs000007_grch37"),
        ("PGS003725", "pgs003725_grch37"),
        ("PUB_CODD2021_LTL_195", "codd2021_ltl_sentinels_grch37"),
    ):
        text = text.replace(pgs_id, "PGS000001").replace(source_id, "pgs000001_grch37")
    (setup["knowledge"] / "polygenic.yaml").write_text(text, encoding="utf-8")
    analysis = run(setup, fake)
    assert len(analysis.cards) == 3
    assert all(c.status is MatchStatus.COMPUTED for c in analysis.cards)
    assert all(c.card.decile_outcomes is None for c in analysis.cards)
    assert all(NOT_A_RISK in c.summary for c in analysis.cards)
    # The male fixture must not suppress a score whose study was in women.
    breast = next(c for c in analysis.cards if c.card_id == "breast_cancer_prs3820")
    assert any("not calibrated for male" in c for c in breast.card.caveats)
    ltl = next(c for c in analysis.cards if c.card_id == "leukocyte_telomere_length_codd2021")
    assert "proxy" in ltl.card.title.lower()
    assert any("not a physical measurement" in c for c in ltl.card.caveats)
    path = save(analysis)
    bundle = read_bundle(path)
    shown = CliRunner().invoke(app, ["runs", "show", bundle.run_id, "--json"])
    assert shown.exit_code == 0, shown.output
    cards = json.loads(shown.stdout)["cards"]
    assert {c["card_id"] for c in cards} == {c.card_id for c in analysis.cards}
    assert {c["evidence"]["effect"]["value"] for c in cards} == {1.66, 1.74, 4.54}
    cad = next(c for c in cards if c["card_id"] == "coronary_artery_disease_gps_mult")
    # Patel's overall-validation HR is 1.73 (1.70-1.76); the quoted EUR
    # subgroup with N=297,772 instead has HR 1.74 (1.71-1.78).
    assert cad["evidence"]["sample_size"] == 297772
    assert cad["evidence"]["effect"]["ci_low"] == 1.71
    assert cad["evidence"]["effect"]["ci_high"] == 1.78
    with TestClient(
        create_app(WebConfig(runs_root=runs_dir())), base_url="http://127.0.0.1:8765"
    ) as client:
        page = client.get(f"/runs/{bundle.run_id}?section=physical_health")
        assert page.status_code == 200
        assert page.text.count("Published study association:") == 3
        assert "Odds ratio 1.66" in page.text and "Hazard ratio 1.74" in page.text
        assert "Variance explained 4.54" in page.text
        assert "per study-standardized SD" in page.text
        assert "European-ancestry" in page.text and "follow-up" in page.text
        assert NOT_A_RISK in page.text
        assert page.text.count('class="pgschart pgschart-compact"') == 3
        assert page.text.count('class="pgsinterval-label"') == 3
        # Compact labels live outside the SVG, so narrowing a card cannot shrink
        # their text along with the plot coordinates.
        assert '<text class="pgslabel"' not in page.text


def _rewrite(path: Path, name: str, change: Any) -> None:
    target = path / name
    data = json.loads(target.read_text(encoding="utf-8"))
    change(data)
    target.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    manifest_path = path / MANIFEST_NAME
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["files"][name] = hashlib.sha256(target.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")


def test_mental_pack_preserves_model_scope_and_uncertainty_in_both_interfaces(
    setup: dict[str, Any], fake: MultiPlink
) -> None:
    authored = Path(__file__).parents[2] / "knowledge" / "mental_health" / "polygenic.yaml"
    text = authored.read_text(encoding="utf-8")
    for pgs_id in ("PGS000134", "PGS000140"):
        text = text.replace(pgs_id, "PGS000001").replace(
            f"{pgs_id.lower()}_grch37", "pgs000001_grch37"
        )
    (setup["knowledge"] / "polygenic.yaml").write_text(text, encoding="utf-8")
    analysis = run(setup, fake)
    assert len(analysis.cards) == 2
    assert all(c.status is MatchStatus.COMPUTED for c in analysis.cards)
    assert all(c.section.value == "mental_health" for c in analysis.cards)
    assert all(c.card.decile_outcomes is None for c in analysis.cards)
    assert all(c.card.evidence.within_family_attenuation is None for c in analysis.cards)
    assert all(NOT_A_RISK in c.summary for c in analysis.cards)
    bundle = read_bundle(save(analysis))
    shown = CliRunner().invoke(app, ["runs", "show", bundle.run_id, "--json"])
    assert shown.exit_code == 0, shown.output
    cards = json.loads(shown.stdout)["cards"]
    assert {c["evidence"]["effect"]["value"] for c in cards} == {4.6, 0.018}
    with TestClient(
        create_app(WebConfig(runs_root=runs_dir())), base_url="http://127.0.0.1:8765"
    ) as client:
        page = client.get(f"/runs/{bundle.run_id}?section=mental_health")
        assert page.status_code == 200
        assert page.text.count('class="pgschart pgschart-compact"') == 2
        assert "highest versus" in page.text and "Geisinger-only calibration" in page.text
        assert "Nagelkerke pseudo-R2" in page.text and "not a patient proportion" in page.text
        detail = client.get(f"/runs/{bundle.run_id}/cards/mental_health_help_seeking_gp_prs")
        assert detail.status_code == 200
        assert "UK Biobank-only" in detail.text and "332,629" in detail.text
        assert "23andMe" in detail.text and "not this model" in detail.text
        assert "within-family" in detail.text


@pytest.mark.parametrize("matched", [True, False])
def test_psychometric_pack_keeps_model_specific_evidence_and_no_person_estimate(
    setup: dict[str, Any], fake: MultiPlink, matched: bool
) -> None:
    authored = Path(__file__).parents[2] / "knowledge" / "psychometrics" / "polygenic.yaml"
    text = authored.read_text(encoding="utf-8")
    # Bind each phenotype to its published model and held-out UK result before
    # replacing the models with one fabricated score. Sets of effects/counts alone
    # cannot detect a swap between two cards.
    models = {
        "fluid_intelligence_ldpred2": ("PGS002135", 5092, 0.1998, 0.1733, 0.2261),
        "educational_attainment_ldpred2": ("PGS002231", 16350, 0.2008, 0.1860, 0.2154),
        "neuroticism_ldpred2": ("PGS002213", 16206, 0.2040, 0.1892, 0.2188),
    }
    definitions = {card.id: card for card in parse_file(text, str(authored))}
    assert set(definitions) == set(models)
    for card_id, (pgs_id, n, correlation, low, high) in models.items():
        definition = definitions[card_id]
        assert definition.pgs is not None and definition.evidence is not None
        assert definition.pgs.pgs_id == pgs_id
        assert definition.pgs.source == f"{pgs_id.lower()}_grch37"
        assert definition.evidence.sample_size == n
        effect = definition.evidence.effect
        assert effect.measure is EffectMeasure.PERCENT_VARIANCE_EXPLAINED
        assert effect.value == pytest.approx(round(100 * correlation**2, 2))
        assert effect.ci_low == pytest.approx(round(100 * low**2, 2))
        assert effect.ci_high == pytest.approx(round(100 * high**2, 2))
    for pgs_id, *_ in models.values():
        text = text.replace(pgs_id, "PGS000001").replace(
            f"{pgs_id.lower()}_grch37", "pgs000001_grch37"
        )
    (setup["knowledge"] / "polygenic.yaml").write_text(text, encoding="utf-8")
    placement = CEU if matched else Placed("KHV", "EAS", [("KHV", 1.0), ("CEU", 9.0)])
    analysis = run(setup, fake, placement=placement)
    assert len(analysis.cards) == 3
    assert all(c.status is MatchStatus.COMPUTED for c in analysis.cards)
    assert all(c.section.value == "psychometrics" for c in analysis.cards)
    for card in analysis.cards:
        assert card.card.evidence is not None and card.computation is not None
        assert card.card.evidence.replication is Replication.SAME_COHORT
        assert card.card.evidence.within_family_attenuation is None
        assert card.card.decile_outcomes is None
        assert "No within-family estimate" in card.summary and "unknown" in card.summary
        assert NOT_A_RISK in card.summary
        assert "96%" in card.card.evidence.effect.context
        result = card.computation["result"]
        assert set(result["position"]) == {
            "percentile_interval_95",
            "deciles",
            "score_interval",
            "basis",
        }
        assert result["portability"]["judgment"] == ("matched" if matched else "mismatched")
        if not matched:
            assert card.computation["reliability"]["tier"] == "limited"
    bundle = read_bundle(save(analysis))
    shown = CliRunner().invoke(app, ["runs", "show", bundle.run_id, "--json"])
    assert shown.exit_code == 0, shown.output
    cards = json.loads(shown.stdout)["cards"]
    assert {c["card_id"] for c in cards} == set(models)
    for card in cards:
        _, n, correlation, low, high = models[card["card_id"]]
        assert card["evidence"]["sample_size"] == n
        effect = card["evidence"]["effect"]
        assert effect["value"] == pytest.approx(round(100 * correlation**2, 2))
        assert effect["ci_low"] == pytest.approx(round(100 * low**2, 2))
        assert effect["ci_high"] == pytest.approx(round(100 * high**2, 2))
    assert all(c["evidence"]["effect"]["measure"] == "percent_variance_explained" for c in cards)
    with TestClient(
        create_app(WebConfig(runs_root=runs_dir())), base_url="http://127.0.0.1:8765"
    ) as client:
        page = client.get(f"/runs/{bundle.run_id}?section=psychometrics")
        assert page.status_code == 200
        assert page.text.count('class="pgschart pgschart-compact"') == 3
        assert page.text.count("Published study association:") == 3
        assert "No within-family estimate" in page.text
        assert "12-16%" in page.text and "neither number" in page.text
        assert "100*r-squared" in page.text and "residual" in page.text
        assert "Original array:" in page.text and "Ancestry portability:" in page.text
        for card_id, training_n in (
            ("fluid_intelligence_ldpred2", "99,976"),
            ("educational_attainment_ldpred2", "320,190"),
            ("neuroticism_ldpred2", "317,218"),
        ):
            detail = client.get(f"/runs/{bundle.run_id}/cards/{card_id}")
            assert detail.status_code == 200
            assert training_n in detail.text and "23andMe" in detail.text
            assert 'class="pgschart"' in detail.text
        cognition = client.get(f"/runs/{bundle.run_id}/cards/fluid_intelligence_ldpred2")
        assert "20191" in cognition.text and "online" in cognition.text


SUBSTANCE_MODELS = {
    "ever_smoked_ldpred2": ("PGS002126", "20160", 19926, 0.1431, 0.1295, 0.1567),
    "alcohol_frequency_ldpred2": ("PGS002152", "1558", 19981, 0.1645, 0.1509, 0.1779),
    "self_reported_addiction_ldpred2": ("PGS002124", "20401", 6380, 0.0328, 0.0082, 0.0573),
}


def _substance_pack(setup: dict[str, Any], *, substitute: bool = True) -> None:
    authored = Path(__file__).parents[2] / "knowledge" / "substance_use" / "polygenic.yaml"
    text = authored.read_text(encoding="utf-8")
    definitions = {card.id: card for card in parse_file(text, str(authored))}
    assert set(definitions) == set(SUBSTANCE_MODELS)
    # Bind published endpoints before replacing IDs with a fabricated five-row score.
    for card_id, (pgs_id, field, n, correlation, low, high) in SUBSTANCE_MODELS.items():
        definition = definitions[card_id]
        assert definition.pgs is not None and definition.evidence is not None
        assert definition.pgs.pgs_id == pgs_id
        assert definition.pgs.source == f"{pgs_id.lower()}_grch37"
        assert definition.section.value == "substance_use"
        assert {(c.type.value, c.id) for c in definition.citations} == {
            ("doi", "10.1016/j.ajhg.2021.11.008"),
            ("doi", "10.6084/m9.figshare.14074760.v2"),
            ("accession", pgs_id),
            ("url", f"https://biobank.ndph.ox.ac.uk/showcase/field.cgi?id={field}"),
        }
        evidence = definition.evidence
        assert evidence.sample_size == n
        assert evidence.replication is Replication.SAME_COHORT
        assert evidence.within_family_attenuation is None
        assert evidence.effect.measure is EffectMeasure.PERCENT_VARIANCE_EXPLAINED
        assert evidence.effect.value == pytest.approx(round(100 * correlation**2, 2))
        assert evidence.effect.ci_low == pytest.approx(round(100 * low**2, 2))
        assert evidence.effect.ci_high == pytest.approx(round(100 * high**2, 2))
        assert definition.decile_outcomes is None
        if substitute:
            text = text.replace(pgs_id, "PGS000001").replace(
                f"{pgs_id.lower()}_grch37", "pgs000001_grch37"
            )
    (setup["knowledge"] / "polygenic.yaml").write_text(text, encoding="utf-8")


@pytest.mark.parametrize("matched", [True, False])
def test_substance_pack_preserves_endpoints_direction_and_exact_evidence(
    setup: dict[str, Any], fake: MultiPlink, matched: bool
) -> None:
    _substance_pack(setup)
    placement = CEU if matched else Placed("KHV", "EAS", [("KHV", 1.0), ("CEU", 9.0)])
    analysis = run(setup, fake, placement=placement)
    assert len(analysis.cards) == 3
    for card in analysis.cards:
        assert card.status is MatchStatus.COMPUTED and card.computation is not None
        assert "No within-family estimate" in card.summary and NOT_A_RISK in card.summary
        assert "Original array:" in card.summary
        assert "After imputation: unavailable (disabled)" in card.summary
        result = card.computation["result"]
        assert result["portability"]["judgment"] == ("matched" if matched else "mismatched")
        assert '"person_sum"' not in json.dumps(result) and '"percentile"' not in json.dumps(result)
        assert card.computation["reliability"]["tier"] is not None
        if not matched:
            assert card.computation["reliability"]["tier"] == "limited"
    bundle = read_bundle(save(analysis))
    shown = CliRunner().invoke(app, ["runs", "show", bundle.run_id, "--json"])
    assert shown.exit_code == 0, shown.output
    cards = json.loads(shown.stdout)["cards"]
    assert {c["card_id"] for c in cards} == set(SUBSTANCE_MODELS)
    for card in cards:
        _, _, n, correlation, low, high = SUBSTANCE_MODELS[card["card_id"]]
        assert card["evidence"]["sample_size"] == n
        effect = card["evidence"]["effect"]
        assert effect["measure"] == "percent_variance_explained"
        assert effect["value"] == pytest.approx(round(100 * correlation**2, 2))
        assert effect["ci_low"] == pytest.approx(round(100 * low**2, 2))
        assert effect["ci_high"] == pytest.approx(round(100 * high**2, 2))
    with TestClient(
        create_app(WebConfig(runs_root=runs_dir())), base_url="http://127.0.0.1:8765"
    ) as client:
        page = client.get(f"/runs/{bundle.run_id}?section=substance_use")
        assert page.status_code == 200
        assert page.text.count('class="pgschart pgschart-compact"') == 3
        assert page.text.count("Published study association:") == 3
        assert "No within-family estimate" in page.text
        assert "Ancestry portability:" in page.text
        for card_id, (_, field, *_rest) in SUBSTANCE_MODELS.items():
            detail = client.get(f"/runs/{bundle.run_id}/cards/{card_id}")
            assert detail.status_code == 200 and 'class="pgschart"' in detail.text
            assert field in detail.text and "23andMe" in detail.text
            assert "Before and after coverage" in detail.text
        smoking = client.get(f"/runs/{bundle.run_id}/cards/ever_smoked_ldpred2").text
        assert "236,287" in smoking and "153,277" in smoking and "60.66%" in smoking
        assert "trying once or twice" in smoking
        alcohol = client.get(f"/runs/{bundle.run_id}/cards/alcohol_frequency_ldpred2").text
        assert "390,606" in alcohol and "higher values mean less frequent" in alcohol
        assert "daily or almost daily intake as 1" in alcohol and "never as 6" in alcohol
        addiction = client.get(f"/runs/{bundle.run_id}/cards/self_reported_addiction_ldpred2").text
        assert "7,577" in addiction and "118,040" in addiction and "6.03%" in addiction
        assert "99.89%" in addiction and "excluding cigarettes and coffee" in addiction
        assert "clinical" in addiction and "gambling" in addiction


def test_substance_pack_keeps_both_phase_coverage_and_imputation_quality(
    setup: dict[str, Any], fake: MultiPlink
) -> None:
    _substance_pack(setup)
    original = ingest(EXPORT).table
    last = ROWS[-1][0]
    reduced = GenotypeTable(original.frame.filter(pl.col("pos_grch37") != last), vendor="synthetic")
    prepared = stage(setup, fake)
    prepared.prepare(KnowledgePack.load(setup["knowledge"]))
    cards, records = prepared.score(
        table=reduced,
        sex=InferredSex.MALE,
        dosages=lambda: iter([dosage(last, ref="G", quality=(0.2,))]),
        ancestry=AncestryContext.not_run("synthetic acceptance").to_dict(),
        imputation_provenance=None,
    )
    assert set(cards) == set(SUBSTANCE_MODELS)
    for card_id, card in cards.items():
        assert card.computation is not None
        assert records[card_id]["imputation_mode"] == "enabled"
        assert "Original array: 4/5 variants (80%)" in card.summary
        assert "After imputation: 5/5 variants (100%)" in card.summary
        assert card.computation["result"]["quality"]["weighted_quality"] < 1


def test_substance_pack_missing_references_stays_visible_with_exact_fetch_commands(
    setup: dict[str, Any], fake: MultiPlink, monkeypatch: pytest.MonkeyPatch
) -> None:
    _substance_pack(setup, substitute=False)
    monkeypatch.setattr(runner, "locate_scoring_file", locate_scoring_file)
    analysis = run(setup, fake)
    assert len(analysis.cards) == 3
    bundle = read_bundle(save(analysis))
    shown = CliRunner().invoke(app, ["runs", "show", bundle.run_id, "--json"])
    assert shown.exit_code == 0, shown.output
    for card in json.loads(shown.stdout)["cards"]:
        pgs_id = SUBSTANCE_MODELS[card["card_id"]][0]
        assert card["status"] == "not_run"
        assert f"genetics refs fetch --only {pgs_id.lower()}_grch37" in card["summary"]
    with TestClient(
        create_app(WebConfig(runs_root=runs_dir())), base_url="http://127.0.0.1:8765"
    ) as client:
        page = client.get(f"/runs/{bundle.run_id}?section=substance_use")
        assert page.status_code == 200
        for pgs_id, *_ in SUBSTANCE_MODELS.values():
            assert f"genetics refs fetch --only {pgs_id.lower()}_grch37" in page.text


SLEEP_MODELS = {
    "evening_chronotype_ldpred2": ("PGS002209", "1180", 17895, 0.2185, 0.2045, 0.2324),
    "sleep_duration_ldpred2": ("PGS002196", "1160", 19860, 0.1451, 0.1315, 0.1587),
    "sleeplessness_ldpred2": ("PGS002149", "1200", 19978, 0.1411, 0.1275, 0.1547),
}

SLEEP_TRAITS = {
    "evening_chronotype_ldpred2": (
        "greater self-reported evening preference on an ordinal chronotype scale"
    ),
    "sleep_duration_ldpred2": (
        "longer log-transformed self-reported daily sleep duration including naps"
    ),
    "sleeplessness_ldpred2": (
        "more frequent self-reported difficulty falling asleep or waking during the night"
    ),
}


@pytest.mark.parametrize(
    ("card_id", "wrong_trait"),
    [
        (
            "evening_chronotype_ldpred2",
            "greater self-reported morning preference on an ordinal chronotype scale",
        ),
        (
            "sleep_duration_ldpred2",
            "shorter log-transformed self-reported daily sleep duration including naps",
        ),
        (
            "sleeplessness_ldpred2",
            "less frequent self-reported difficulty falling asleep or waking during the night",
        ),
    ],
)
def test_sleep_integration_rejects_reversed_display_direction(
    setup: dict[str, Any],
    fake: MultiPlink,
    monkeypatch: pytest.MonkeyPatch,
    card_id: str,
    wrong_trait: str,
) -> None:
    authored = Path(__file__).parents[2] / "knowledge" / "sleep_circadian" / "polygenic.yaml"
    read = Path.read_text

    def mutated(path: Path, *args: Any, **kwargs: Any) -> str:
        text = read(path, *args, **kwargs)
        if path == authored:
            original = f"trait: {SLEEP_TRAITS[card_id]}"
            assert text.count(original) == 1
            return text.replace(original, f"trait: {wrong_trait}", 1)
        return text

    monkeypatch.setattr(Path, "read_text", mutated)
    with pytest.raises(AssertionError, match="Wrong displayed direction"):
        test_sleep_pack_preserves_endpoints_direction_and_exact_evidence(setup, fake, True)


def _sleep_pack(setup: dict[str, Any], *, substitute: bool = True) -> None:
    authored = Path(__file__).parents[2] / "knowledge" / "sleep_circadian" / "polygenic.yaml"
    text = authored.read_text(encoding="utf-8")
    definitions = {card.id: card for card in parse_file(text, str(authored))}
    assert set(definitions) == set(SLEEP_MODELS)
    # Bind published endpoints before replacing IDs with a fabricated five-row score.
    for card_id, (pgs_id, field, n, correlation, low, high) in SLEEP_MODELS.items():
        definition = definitions[card_id]
        assert definition.pgs is not None and definition.evidence is not None
        assert definition.pgs.pgs_id == pgs_id
        assert definition.pgs.source == f"{pgs_id.lower()}_grch37"
        assert definition.section.value == "sleep_circadian"
        assert definition.trait == SLEEP_TRAITS[card_id], f"Wrong displayed direction for {card_id}"
        assert {(c.type.value, c.id) for c in definition.citations} == {
            ("doi", "10.1016/j.ajhg.2021.11.008"),
            ("doi", "10.6084/m9.figshare.14074760.v2"),
            ("accession", pgs_id),
            ("url", f"https://biobank.ndph.ox.ac.uk/showcase/field.cgi?id={field}"),
        }
        evidence = definition.evidence
        assert evidence.sample_size == n
        assert evidence.replication is Replication.SAME_COHORT
        assert evidence.within_family_attenuation is None
        assert evidence.effect.measure is EffectMeasure.PERCENT_VARIANCE_EXPLAINED
        assert evidence.effect.value == pytest.approx(round(100 * correlation**2, 2))
        assert evidence.effect.ci_low == pytest.approx(round(100 * low**2, 2))
        assert evidence.effect.ci_high == pytest.approx(round(100 * high**2, 2))
        assert definition.decile_outcomes is None
        if substitute:
            text = text.replace(pgs_id, "PGS000001").replace(
                f"{pgs_id.lower()}_grch37", "pgs000001_grch37"
            )
    (setup["knowledge"] / "polygenic.yaml").write_text(text, encoding="utf-8")


@pytest.mark.parametrize("matched", [True, False])
def test_sleep_pack_preserves_endpoints_direction_and_exact_evidence(
    setup: dict[str, Any], fake: MultiPlink, matched: bool
) -> None:
    _sleep_pack(setup)
    placement = CEU if matched else Placed("KHV", "EAS", [("KHV", 1.0), ("CEU", 9.0)])
    analysis = run(setup, fake, placement=placement)
    assert len(analysis.cards) == 3
    for card in analysis.cards:
        assert card.status is MatchStatus.COMPUTED and card.computation is not None
        assert SLEEP_TRAITS[card.card_id] in card.summary
        assert "No within-family estimate" in card.summary and NOT_A_RISK in card.summary
        assert "Original array:" in card.summary
        assert "After imputation: unavailable (disabled)" in card.summary
        result = card.computation["result"]
        assert result["portability"]["judgment"] == ("matched" if matched else "mismatched")
        assert '"person_sum"' not in json.dumps(result) and '"percentile"' not in json.dumps(result)
        assert card.computation["reliability"]["tier"] is not None
        if not matched:
            assert card.computation["reliability"]["tier"] == "limited"
    bundle = read_bundle(save(analysis))
    shown = CliRunner().invoke(app, ["runs", "show", bundle.run_id, "--json"])
    assert shown.exit_code == 0, shown.output
    cards = json.loads(shown.stdout)["cards"]
    assert {c["card_id"] for c in cards} == set(SLEEP_MODELS)
    for card in cards:
        _, _, n, correlation, low, high = SLEEP_MODELS[card["card_id"]]
        assert SLEEP_TRAITS[card["card_id"]] in card["summary"]
        assert card["evidence"]["sample_size"] == n
        assert card["evidence"]["replication"] == "same_cohort"
        assert card["evidence"]["within_family_attenuation"] is None
        field = SLEEP_MODELS[card["card_id"]][1]
        assert any(c["id"].endswith(f"id={field}") for c in card["citations"])
        stored = next(c for c in bundle.cards if c.card_id == card["card_id"])
        assert card["computation"] == stored.computation
        effect = card["evidence"]["effect"]
        assert effect["measure"] == "percent_variance_explained"
        assert effect["value"] == pytest.approx(round(100 * correlation**2, 2))
        assert effect["ci_low"] == pytest.approx(round(100 * low**2, 2))
        assert effect["ci_high"] == pytest.approx(round(100 * high**2, 2))
    with TestClient(
        create_app(WebConfig(runs_root=runs_dir())), base_url="http://127.0.0.1:8765"
    ) as client:
        page = client.get(f"/runs/{bundle.run_id}?section=sleep_circadian")
        assert page.status_code == 200
        assert page.text.count('class="pgschart pgschart-compact"') == 3
        assert page.text.count("Published study association:") == 3
        assert "No within-family estimate" in page.text
        assert "Ancestry portability:" in page.text
        for card_id, (_, field, *_rest) in SLEEP_MODELS.items():
            assert SLEEP_TRAITS[card_id] in page.text
            detail = client.get(f"/runs/{bundle.run_id}/cards/{card_id}")
            assert detail.status_code == 200 and 'class="pgschart"' in detail.text
            assert SLEEP_TRAITS[card_id] in detail.text
            assert field in detail.text and "23andMe" in detail.text
            assert "Before and after coverage" in detail.text
        chronotype = client.get(f"/runs/{bundle.run_id}/cards/evening_chronotype_ldpred2").text
        assert "349,238" in chronotype and "definitely morning (1)" in chronotype
        assert "definitely evening (4)" in chronotype and "95.23%" in chronotype
        duration = client.get(f"/runs/{bundle.run_id}/cards/sleep_duration_ldpred2").text
        assert "387,799" in duration and "natural logarithm" in duration
        assert "below 4 or above 12 hours" in duration and "including naps" in duration
        assert "97.89%" in duration and "individual hours calibration" in duration
        insomnia = client.get(f"/runs/{bundle.run_id}/cards/sleeplessness_ldpred2").text
        assert "390,618" in insomnia and "sometimes (2) and usually (3)" in insomnia
        assert "98.01%" in insomnia and "HLA capability" in insomnia
        assert "ordinal, not a binary" in insomnia


def test_sleep_pack_keeps_both_phase_coverage_and_imputation_quality(
    setup: dict[str, Any], fake: MultiPlink
) -> None:
    _sleep_pack(setup)
    original = ingest(EXPORT).table
    last = ROWS[-1][0]
    reduced = GenotypeTable(original.frame.filter(pl.col("pos_grch37") != last), vendor="synthetic")
    prepared = stage(setup, fake)
    prepared.prepare(KnowledgePack.load(setup["knowledge"]))
    cards, records = prepared.score(
        table=reduced,
        sex=InferredSex.MALE,
        dosages=lambda: iter([dosage(last, ref="G", quality=(0.2,))]),
        ancestry=AncestryContext.not_run("synthetic acceptance").to_dict(),
        imputation_provenance=None,
    )
    assert set(cards) == set(SLEEP_MODELS)
    for card_id, card in cards.items():
        assert card.computation is not None
        assert records[card_id]["imputation_mode"] == "enabled"
        assert "Original array: 4/5 variants (80%)" in card.summary
        assert "After imputation: 5/5 variants (100%)" in card.summary
        assert card.computation["result"]["quality"]["weighted_quality"] < 1


def test_sleep_pack_missing_references_stays_visible_with_exact_fetch_commands(
    setup: dict[str, Any], fake: MultiPlink, monkeypatch: pytest.MonkeyPatch
) -> None:
    _sleep_pack(setup, substitute=False)
    monkeypatch.setattr(runner, "locate_scoring_file", locate_scoring_file)
    analysis = run(setup, fake)
    assert len(analysis.cards) == 3
    bundle = read_bundle(save(analysis))
    shown = CliRunner().invoke(app, ["runs", "show", bundle.run_id, "--json"])
    assert shown.exit_code == 0, shown.output
    for card in json.loads(shown.stdout)["cards"]:
        pgs_id = SLEEP_MODELS[card["card_id"]][0]
        assert card["status"] == "not_run"
        assert f"genetics refs fetch --only {pgs_id.lower()}_grch37" in card["summary"]
    with TestClient(
        create_app(WebConfig(runs_root=runs_dir())), base_url="http://127.0.0.1:8765"
    ) as client:
        page = client.get(f"/runs/{bundle.run_id}?section=sleep_circadian")
        assert page.status_code == 200
        for pgs_id, *_ in SLEEP_MODELS.values():
            assert f"genetics refs fetch --only {pgs_id.lower()}_grch37" in page.text


FITNESS_MODELS = {
    "grip_strength_ldpred2": ("PGS002143", "46", 19855, 0.2620, 0.2490, 0.2749),
}
FITNESS_TRAITS = {
    "grip_strength_ldpred2": "greater measured hand grip strength averaged across both hands",
}


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("greater measured hand grip strength", "lesser measured hand grip strength"),
        ("id: PGS002143,", "id: PGS001927,"),
        ("sample_size: 19855", "sample_size: 391124"),
    ],
    ids=["reversed_direction", "wrong_model", "wrong_denominator"],
)
def test_fitness_binding_rejects_reversed_or_borrowed_evidence(
    setup: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    old: str,
    new: str,
) -> None:
    authored = Path(__file__).parents[2] / "knowledge" / "fitness" / "polygenic.yaml"
    read = Path.read_text

    def mutated(path: Path, *args: Any, **kwargs: Any) -> str:
        text = read(path, *args, **kwargs)
        if path == authored:
            assert old in text
            return text.replace(old, new, 1)
        return text

    monkeypatch.setattr(Path, "read_text", mutated)
    with pytest.raises(AssertionError):
        _fitness_pack(setup)


def _fitness_pack(setup: dict[str, Any], *, substitute: bool = True) -> None:
    authored = Path(__file__).parents[2] / "knowledge" / "fitness" / "polygenic.yaml"
    text = authored.read_text(encoding="utf-8")
    definitions = {card.id: card for card in parse_file(text, str(authored))}
    assert set(definitions) == set(FITNESS_MODELS)
    # Bind published endpoints before replacing IDs with a fabricated five-row score.
    for card_id, (pgs_id, _field, n, correlation, low, high) in FITNESS_MODELS.items():
        definition = definitions[card_id]
        assert definition.pgs is not None and definition.evidence is not None
        assert definition.pgs.pgs_id == pgs_id
        assert definition.pgs.source == f"{pgs_id.lower()}_grch37"
        assert definition.section.value == "fitness"
        assert definition.trait == FITNESS_TRAITS[card_id], (
            f"Wrong displayed direction for {card_id}"
        )
        assert {(c.type.value, c.id) for c in definition.citations} == {
            ("doi", "10.1016/j.ajhg.2021.11.008"),
            ("doi", "10.6084/m9.figshare.14074760.v2"),
            ("accession", pgs_id),
            ("url", "https://biobank.ndph.ox.ac.uk/showcase/field.cgi?id=46"),
            ("url", "https://biobank.ndph.ox.ac.uk/showcase/field.cgi?id=47"),
        }
        evidence = definition.evidence
        assert evidence.sample_size == n
        assert evidence.replication is Replication.SAME_COHORT
        assert evidence.within_family_attenuation is None
        assert evidence.effect.measure is EffectMeasure.PERCENT_VARIANCE_EXPLAINED
        assert evidence.effect.value == pytest.approx(round(100 * correlation**2, 2))
        assert evidence.effect.ci_low == pytest.approx(round(100 * low**2, 2))
        assert evidence.effect.ci_high == pytest.approx(round(100 * high**2, 2))
        assert definition.decile_outcomes is None
        if substitute:
            text = text.replace(pgs_id, "PGS000001").replace(
                f"{pgs_id.lower()}_grch37", "pgs000001_grch37"
            )
    (setup["knowledge"] / "polygenic.yaml").write_text(text, encoding="utf-8")


@pytest.mark.parametrize("matched", [True, False])
def test_fitness_pack_preserves_endpoints_direction_and_exact_evidence(
    setup: dict[str, Any], fake: MultiPlink, matched: bool
) -> None:
    _fitness_pack(setup)
    placement = CEU if matched else Placed("KHV", "EAS", [("KHV", 1.0), ("CEU", 9.0)])
    analysis = run(setup, fake, placement=placement)
    assert len(analysis.cards) == 1
    for card in analysis.cards:
        assert card.status is MatchStatus.COMPUTED and card.computation is not None
        assert FITNESS_TRAITS[card.card_id] in card.summary
        assert "No within-family estimate" in card.summary and NOT_A_RISK in card.summary
        assert "Original array:" in card.summary
        assert "After imputation: unavailable (disabled)" in card.summary
        result = card.computation["result"]
        assert result["portability"]["judgment"] == ("matched" if matched else "mismatched")
        assert '"person_sum"' not in json.dumps(result) and '"percentile"' not in json.dumps(result)
        assert card.computation["reliability"]["tier"] is not None
        if not matched:
            assert card.computation["reliability"]["tier"] == "limited"
    bundle = read_bundle(save(analysis))
    shown = CliRunner().invoke(app, ["runs", "show", bundle.run_id, "--json"])
    assert shown.exit_code == 0, shown.output
    cards = json.loads(shown.stdout)["cards"]
    assert {c["card_id"] for c in cards} == set(FITNESS_MODELS)
    for card in cards:
        _, _, n, correlation, low, high = FITNESS_MODELS[card["card_id"]]
        assert FITNESS_TRAITS[card["card_id"]] in card["summary"]
        assert card["evidence"]["sample_size"] == n
        assert card["evidence"]["replication"] == "same_cohort"
        assert card["evidence"]["within_family_attenuation"] is None
        field = FITNESS_MODELS[card["card_id"]][1]
        assert any(c["id"].endswith(f"id={field}") for c in card["citations"])
        stored = next(c for c in bundle.cards if c.card_id == card["card_id"])
        assert card["computation"] == stored.computation
        effect = card["evidence"]["effect"]
        assert effect["measure"] == "percent_variance_explained"
        assert effect["value"] == pytest.approx(round(100 * correlation**2, 2))
        assert effect["ci_low"] == pytest.approx(round(100 * low**2, 2))
        assert effect["ci_high"] == pytest.approx(round(100 * high**2, 2))
    with TestClient(
        create_app(WebConfig(runs_root=runs_dir())), base_url="http://127.0.0.1:8765"
    ) as client:
        page = client.get(f"/runs/{bundle.run_id}?section=fitness")
        assert page.status_code == 200
        assert page.text.count('class="pgschart pgschart-compact"') == 1
        assert page.text.count("Published study association:") == 1
        assert "No within-family estimate" in page.text
        assert "Ancestry portability:" in page.text
        for card_id, (_, field, *_rest) in FITNESS_MODELS.items():
            assert FITNESS_TRAITS[card_id] in page.text
            detail = client.get(f"/runs/{bundle.run_id}/cards/{card_id}")
            assert detail.status_code == 200 and 'class="pgschart"' in detail.text
            assert FITNESS_TRAITS[card_id] in detail.text
            assert field in detail.text and "23andMe" in detail.text
            assert "Before and after coverage" in detail.text
        grip = client.get(f"/runs/{bundle.run_id}/cards/grip_strength_ldpred2").text
        assert "388,700" in grip and "fields 46 and 47" in grip
        assert "93.14%" in grip and "below 1 kg" in grip
        assert "not raw-kilogram prediction" in grip


def test_fitness_pack_keeps_both_phase_coverage_and_imputation_quality(
    setup: dict[str, Any], fake: MultiPlink
) -> None:
    _fitness_pack(setup)
    original = ingest(EXPORT).table
    last = ROWS[-1][0]
    reduced = GenotypeTable(original.frame.filter(pl.col("pos_grch37") != last), vendor="synthetic")
    prepared = stage(setup, fake)
    prepared.prepare(KnowledgePack.load(setup["knowledge"]))
    cards, records = prepared.score(
        table=reduced,
        sex=InferredSex.MALE,
        dosages=lambda: iter([dosage(last, ref="G", quality=(0.2,))]),
        ancestry=AncestryContext.not_run("synthetic acceptance").to_dict(),
        imputation_provenance=None,
    )
    assert set(cards) == set(FITNESS_MODELS)
    for card_id, card in cards.items():
        assert card.computation is not None
        assert records[card_id]["imputation_mode"] == "enabled"
        assert "Original array: 4/5 variants (80%)" in card.summary
        assert "After imputation: 5/5 variants (100%)" in card.summary
        assert card.computation["result"]["quality"]["weighted_quality"] < 1


def test_fitness_pack_missing_references_stays_visible_with_exact_fetch_commands(
    setup: dict[str, Any], fake: MultiPlink, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fitness_pack(setup, substitute=False)
    monkeypatch.setattr(runner, "locate_scoring_file", locate_scoring_file)
    analysis = run(setup, fake)
    assert len(analysis.cards) == 1
    bundle = read_bundle(save(analysis))
    shown = CliRunner().invoke(app, ["runs", "show", bundle.run_id, "--json"])
    assert shown.exit_code == 0, shown.output
    for card in json.loads(shown.stdout)["cards"]:
        pgs_id = FITNESS_MODELS[card["card_id"]][0]
        assert card["status"] == "not_run"
        assert f"genetics refs fetch --only {pgs_id.lower()}_grch37" in card["summary"]
    with TestClient(
        create_app(WebConfig(runs_root=runs_dir())), base_url="http://127.0.0.1:8765"
    ) as client:
        page = client.get(f"/runs/{bundle.run_id}?section=fitness")
        assert page.status_code == 200
        for pgs_id, *_ in FITNESS_MODELS.values():
            assert f"genetics refs fetch --only {pgs_id.lower()}_grch37" in page.text


REPRODUCTIVE_AUTHORED = Path(__file__).parents[2] / "knowledge" / "reproductive" / "polygenic.yaml"
DING = "10.1038/s41586-023-06079-4"
PRIVE = "10.1016/j.ajhg.2021.11.008"
PRIVE_RELEASE = "10.6084/m9.figshare.14074760.v2"
MA = "10.1016/j.ajhg.2022.09.001"
DAY = "10.1038/ng.3412"
HOWE = "10.1038/s41588-022-01062-7"
REPRODUCTIVE_MODELS: dict[str, dict[str, Any]] = {
    "menarche_age_ldpred2": {
        "pgs": "PGS003508",
        "model": "cont-decay-F_menarche",
        "rows": 979739,
        "field": "2714",
        "n": 10448,
        "effect": (10, None, None),
        "replication": Replication.SAME_COHORT,
        "dois": {DING, HOWE},
        "trait": "later self-reported age at menarche",
        "face": ["10,448 held-out white British women", "only in women"],
        "detail": ["193,057", "193,808", "limited evidence", "807,244", "F_menarche"],
    },
    "menopause_age_clumped": {
        "pgs": "PGS002821",
        "model": "ExPRSweb_AgeAtMenopause_ieu-a-1004_PT_UKB_20211120",
        "rows": 159,
        "field": "3581",
        "n": 69801,
        "effect": (0.316, None, None),
        "replication": Replication.INDEPENDENT,
        "dois": {MA, DAY, HOWE},
        "trait": "later self-reported age at menopause",
        "face": ["69,801 held-out", "probably too low", "13.4-year"],
        "detail": ["69,360", "69,822", "PGS002822", "0.000705", "near 2.6%", "rs16991615"],
    },
    "first_birth_age_ldpred2": {
        "pgs": "PGS003505",
        "model": "cont-decay-F_age_first_birth",
        "rows": 979739,
        "field": "2754",
        "n": 7313,
        "effect": (5, None, None),
        "replication": Replication.SAME_COHORT,
        "dois": {DING, HOWE},
        "trait": "later self-reported age at first live birth",
        "face": ["more than one child", "52% smaller", "30-75%", "Not a fertility measure"],
        "detail": ["135,106", "135,632", "800,685", "more than one child"],
    },
    "first_sex_age_ldpred2": {
        "pgs": "PGS002156",
        "model": "portability-ldpred2_log_age_first_sex",
        "rows": 972919,
        "field": "2139",
        "n": 17510,
        "correlation": (0.2443, 0.2304, 0.2582),
        "replication": Replication.SAME_COHORT,
        "dois": {PRIVE, PRIVE_RELEASE},
        "trait": "later self-reported age at first sexual intercourse",
        "face": ["17,510 held-out", "94.03%", "never-had-sex"],
        "detail": ["342,706", "from 10 to 40", "natural logarithm", "PGS002215", "oral or anal"],
    },
    "menstrual_cycle_length_ldpred2": {
        "pgs": "PGS002129",
        "model": "portability-ldpred2_F_length_menstrual_cycle",
        "rows": 491888,
        "field": "3710",
        "n": 987,
        "correlation": (0.1022, 0.0394, 0.1641),
        "replication": Replication.SAME_COHORT,
        "dois": {PRIVE, PRIVE_RELEASE},
        "trait": "longer self-reported usual menstrual cycle length",
        "face": ["N=987", "98.96%", "had not stopped"],
        "detail": ["18,570", "from 15 to", "PGS002128", "irregular-cycle"],
    },
    "testosterone_female_ldpred2": {
        "pgs": "PGS003507",
        "model": "cont-decay-F_log_testosterone",
        "rows": 979739,
        "field": "30850",
        "n": 8475,
        "effect": (6, None, None),
        "replication": Replication.SAME_COHORT,
        "dois": {DING, PRIVE},
        "trait": "higher log serum testosterone in women",
        "face": ["8,475 held-out", "only in women", "about 2.67%", "not free testosterone"],
        "detail": ["157,915", "158,529", "616,043", "partial-r 0.1633"],
    },
    "testosterone_male_ldpred2": {
        "pgs": "PGS003559",
        "model": "cont-decay-M_log_testosterone",
        "rows": 979739,
        "field": "30850",
        "n": 8753,
        "effect": (9, None, None),
        "replication": Replication.SAME_COHORT,
        "dois": {DING, PRIVE},
        "trait": "higher log serum testosterone in men",
        "face": ["8,753 held-out", "only in men", "about 2.26%", "not free testosterone"],
        "detail": ["161,314", "161,936", "554,494", "partial-r 0.1503"],
    },
}


def _reproductive_effect(model: dict[str, Any]) -> tuple[Any, ...]:
    """The stored percentage: the catalogue's own, or 100*r-squared of the released partial-r."""
    if "effect" in model:
        return tuple(model["effect"])
    correlation, low, high = model["correlation"]
    return tuple(round(100 * value**2, 2) for value in (correlation, low, high))


def _reproductive_pack(setup: dict[str, Any], *, substitute: bool = True) -> None:
    text = REPRODUCTIVE_AUTHORED.read_text(encoding="utf-8")
    definitions = {card.id: card for card in parse_file(text, str(REPRODUCTIVE_AUTHORED))}
    assert set(definitions) == set(REPRODUCTIVE_MODELS)
    # Bind published endpoints before replacing IDs with a fabricated five-row score.
    for card_id, model in REPRODUCTIVE_MODELS.items():
        definition = definitions[card_id]
        pgs_id = model["pgs"]
        assert definition.pgs is not None and definition.evidence is not None
        assert definition.pgs.pgs_id == pgs_id
        assert definition.pgs.source == f"{pgs_id.lower()}_grch37"
        assert definition.section.value == "reproductive"
        assert definition.trait == model["trait"], f"Wrong displayed direction for {card_id}"
        assert {(c.type.value, c.id) for c in definition.citations} == {
            *{("doi", doi) for doi in model["dois"]},
            ("accession", pgs_id),
            ("url", f"https://biobank.ndph.ox.ac.uk/showcase/field.cgi?id={model['field']}"),
        }
        evidence = definition.evidence
        assert evidence.sample_size == model["n"]
        assert evidence.replication is model["replication"]
        # No model-specific estimate exists: the sibling study's figures stay in the text.
        assert evidence.within_family_attenuation is None
        effect = evidence.effect
        assert effect.measure is EffectMeasure.PERCENT_VARIANCE_EXPLAINED
        assert (effect.value, effect.ci_low, effect.ci_high) == _reproductive_effect(model)
        assert definition.decile_outcomes is None
        if substitute:
            text = text.replace(pgs_id, "PGS000001").replace(
                f"{pgs_id.lower()}_grch37", "pgs000001_grch37"
            )
    (setup["knowledge"] / "polygenic.yaml").write_text(text, encoding="utf-8")


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("trait: later self-reported age at menarche", "trait: earlier self-reported menarche"),
        ("trait: later self-reported age at menopause", "trait: earlier reported menopause"),
        ("trait: later self-reported age at first live", "trait: earlier self-reported first live"),
        ("trait: later self-reported age at first sex", "trait: earlier self-reported first sex"),
        ("trait: longer self-reported usual", "trait: shorter self-reported usual"),
        ("trait: higher log serum testosterone in women", "trait: lower log testosterone in women"),
        ("trait: higher log serum testosterone in men", "trait: lower log testosterone in men"),
        # The catalogue labels each of these with its neighbour's trait.
        ("id: PGS002129,", "id: PGS002128,"),
        ("id: PGS002156,", "id: PGS002215,"),
        # The same catalogue file under another row of the same evaluation.
        ("id: PGS002821,", "id: PGS002824,"),
        # The card for one sex scoring the other's weights.
        ("id: PGS003559,", "id: PGS003507,"),
        # Training counts and another group's result standing in for the test sample's.
        ("sample_size: 10448", "sample_size: 193057"),
        ("sample_size: 69801", "sample_size: 69360"),
        ("value: 0.316", "value: 2.5"),
        ("value: 6\n", "value: 2.67\n"),
        ("replication: independent", "replication: meta_analysis"),
    ],
)
def test_reproductive_binding_rejects_reversed_or_borrowed_evidence(
    setup: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    old: str,
    new: str,
) -> None:
    read = Path.read_text

    def mutated(path: Path, *args: Any, **kwargs: Any) -> str:
        text = read(path, *args, **kwargs)
        if path == REPRODUCTIVE_AUTHORED:
            assert old in text
            return text.replace(old, new, 1)
        return text

    monkeypatch.setattr(Path, "read_text", mutated)
    with pytest.raises(AssertionError):
        _reproductive_pack(setup)


def test_reproductive_text_stays_ascii_for_legacy_code_pages() -> None:
    """CliRunner cannot show a cp1252 crash, and these cards need no character outside ASCII."""
    assert REPRODUCTIVE_AUTHORED.read_bytes().isascii()


@pytest.mark.parametrize("matched", [True, False])
def test_reproductive_pack_preserves_endpoints_direction_and_exact_evidence(
    setup: dict[str, Any], fake: MultiPlink, matched: bool
) -> None:
    _reproductive_pack(setup)
    placement = CEU if matched else Placed("KHV", "EAS", [("KHV", 1.0), ("CEU", 9.0)])
    analysis = run(setup, fake, placement=placement)
    assert len(analysis.cards) == len(REPRODUCTIVE_MODELS)
    for card in analysis.cards:
        assert card.status is MatchStatus.COMPUTED and card.computation is not None
        assert REPRODUCTIVE_MODELS[card.card_id]["trait"] in card.summary
        assert "No within-family estimate" in card.summary and NOT_A_RISK in card.summary
        assert "Original array:" in card.summary
        assert "After imputation: unavailable (disabled)" in card.summary
        result = card.computation["result"]
        assert result["portability"]["judgment"] == ("matched" if matched else "mismatched")
        assert '"person_sum"' not in json.dumps(result) and '"percentile"' not in json.dumps(result)
        assert card.computation["reliability"]["tier"] is not None
        if not matched:
            assert card.computation["reliability"]["tier"] == "limited"
    bundle = read_bundle(save(analysis))
    assert bundle.format_version >= REPRODUCTIVE_POLYGENIC_FORMAT_VERSION
    shown = CliRunner().invoke(app, ["runs", "show", bundle.run_id, "--json"])
    assert shown.exit_code == 0, shown.output
    cards = json.loads(shown.stdout)["cards"]
    assert {c["card_id"] for c in cards} == set(REPRODUCTIVE_MODELS)
    for card in cards:
        model = REPRODUCTIVE_MODELS[card["card_id"]]
        assert model["trait"] in card["summary"]
        assert card["section"] == "reproductive"
        assert card["carrier"] is None
        assert card["evidence"]["sample_size"] == model["n"]
        assert card["evidence"]["replication"] == model["replication"].value
        assert card["evidence"]["within_family_attenuation"] is None
        assert any(c["id"].endswith(f"id={model['field']}") for c in card["citations"])
        stored = next(c for c in bundle.cards if c.card_id == card["card_id"])
        assert card["computation"] == stored.computation
        effect = card["evidence"]["effect"]
        assert effect["measure"] == "percent_variance_explained"
        assert (effect["value"], effect["ci_low"], effect["ci_high"]) == _reproductive_effect(model)
    with TestClient(
        create_app(WebConfig(runs_root=runs_dir())), base_url="http://127.0.0.1:8765"
    ) as client:
        page = client.get(f"/runs/{bundle.run_id}?section=reproductive")
        assert page.status_code == 200
        assert page.text.count('class="pgschart pgschart-compact"') == len(REPRODUCTIVE_MODELS)
        assert page.text.count("Published study association:") == len(REPRODUCTIVE_MODELS)
        assert "No within-family estimate" in page.text
        assert "Ancestry portability:" in page.text
        assert "about self." in page.text and "about offspring" in page.text
        # No carrier card, so nothing here qualifies a screen that is not on the page.
        assert "Carrier screening scope" not in page.text
        for card_id, model in REPRODUCTIVE_MODELS.items():
            assert model["trait"] in page.text
            for face in model["face"]:
                assert face in page.text, f"{card_id} face lacks {face!r}"
            detail = client.get(f"/runs/{bundle.run_id}/cards/{card_id}")
            assert detail.status_code == 200 and 'class="pgschart"' in detail.text
            assert model["trait"] in detail.text
            assert "Before and after coverage" in detail.text
            for expected in model["detail"]:
                assert expected in detail.text, f"{card_id} detail lacks {expected!r}"
            if card_id != "menopause_age_clumped":
                assert "23andMe" in detail.text


def test_reproductive_pack_keeps_both_phase_coverage_and_imputation_quality(
    setup: dict[str, Any], fake: MultiPlink
) -> None:
    _reproductive_pack(setup)
    original = ingest(EXPORT).table
    last = ROWS[-1][0]
    reduced = GenotypeTable(original.frame.filter(pl.col("pos_grch37") != last), vendor="synthetic")
    prepared = stage(setup, fake)
    prepared.prepare(KnowledgePack.load(setup["knowledge"]))
    cards, records = prepared.score(
        table=reduced,
        sex=InferredSex.MALE,
        dosages=lambda: iter([dosage(last, ref="G", quality=(0.2,))]),
        ancestry=AncestryContext.not_run("synthetic acceptance").to_dict(),
        imputation_provenance=None,
    )
    assert set(cards) == set(REPRODUCTIVE_MODELS)
    for card_id, card in cards.items():
        assert card.computation is not None
        assert records[card_id]["imputation_mode"] == "enabled"
        assert "Original array: 4/5 variants (80%)" in card.summary
        assert "After imputation: 5/5 variants (100%)" in card.summary
        assert card.computation["result"]["quality"]["weighted_quality"] < 1


def test_reproductive_pack_missing_references_stays_visible_with_exact_fetch_commands(
    setup: dict[str, Any], fake: MultiPlink, monkeypatch: pytest.MonkeyPatch
) -> None:
    _reproductive_pack(setup, substitute=False)
    monkeypatch.setattr(runner, "locate_scoring_file", locate_scoring_file)
    analysis = run(setup, fake)
    assert len(analysis.cards) == len(REPRODUCTIVE_MODELS)
    bundle = read_bundle(save(analysis))
    shown = CliRunner().invoke(app, ["runs", "show", bundle.run_id, "--json"])
    assert shown.exit_code == 0, shown.output
    for card in json.loads(shown.stdout)["cards"]:
        pgs_id = REPRODUCTIVE_MODELS[card["card_id"]]["pgs"]
        assert card["status"] == "not_run"
        assert f"genetics refs fetch --only {pgs_id.lower()}_grch37" in card["summary"]
    with TestClient(
        create_app(WebConfig(runs_root=runs_dir())), base_url="http://127.0.0.1:8765"
    ) as client:
        page = client.get(f"/runs/{bundle.run_id}?section=reproductive")
        assert page.status_code == 200
        for model in REPRODUCTIVE_MODELS.values():
            assert f"genetics refs fetch --only {model['pgs'].lower()}_grch37" in page.text


def test_a_format_before_28_cannot_hold_a_reproductive_score(
    setup: dict[str, Any], fake: MultiPlink
) -> None:
    _reproductive_pack(setup)
    path = save(run(setup, fake))
    manifest = json.loads((path / MANIFEST_NAME).read_text(encoding="utf-8"))
    manifest["format_version"] = REPRODUCTIVE_POLYGENIC_FORMAT_VERSION - 1
    (path / MANIFEST_NAME).write_text(json.dumps(manifest), encoding="utf-8")
    # Refused on the read that skips the deep checks too.
    for deep in (True, False):
        with pytest.raises(BundleError, match="format 28"):
            read_bundle(path, deep=deep)


@pytest.mark.parametrize(
    ("schema", "refused"), [(8, True), (9, False)], ids=["schema_8", "schema_9"]
)
def test_a_reproductive_score_requires_schema_9(schema: int, refused: bool) -> None:
    text = CARD.replace("schema_version: 4", f"schema_version: {schema}").replace(
        "section: physical_health", "section: reproductive"
    )
    assert "section: reproductive" in text
    if refused:
        with pytest.raises(CardError, match="requires schema_version 9"):
            parse_file(text, "polygenic.yaml")
    else:
        (card,) = parse_file(text, "polygenic.yaml")
        assert card.section.value == "reproductive" and card.carrier is None


@pytest.mark.parametrize("card_id", sorted(REPRODUCTIVE_MODELS))
def test_each_fetched_scoring_file_is_the_model_its_card_names(card_id: str) -> None:
    """Catalogue labels mislead here, so bind each card to the file's own model name."""
    model = REPRODUCTIVE_MODELS[card_id]
    path = (
        Path(__file__).parents[2]
        / "data"
        / "references"
        / f"{model['pgs'].lower()}_grch37"
        / f"{model['pgs']}_hmPOS_GRCh37.txt.gz"
    )
    if not path.is_file():
        pytest.skip("Scoring file not fetched on this machine")
    header: dict[str, str] = {}
    with gzip.open(path, "rt", encoding="utf-8") as stream:
        for line in stream:
            if not line.startswith("#"):
                break
            if "=" in line:
                key, _, value = line[1:].rstrip("\n").partition("=")
                header[key] = value
    assert header["pgs_id"] == model["pgs"]
    assert header["pgs_name"] == model["model"]
    assert int(header["variants_number"]) == model["rows"]


def test_the_menopause_weights_carry_the_published_estimates_in_years() -> None:
    """Direction and units, from Day 2015 Table 1: rs16991615 and rs11668344 in years per allele."""
    path = (
        Path(__file__).parents[2] / "data/references/pgs002821_grch37/PGS002821_hmPOS_GRCh37.txt.gz"
    )
    if not path.is_file():
        pytest.skip("Scoring file not fetched on this machine")
    with gzip.open(path, "rt", encoding="utf-8") as stream:
        rows = [line.rstrip("\n").split("\t") for line in stream if not line.startswith("#")]
    index = {name: i for i, name in enumerate(rows[0])}
    weights = {
        (row[index["hm_chr"]], row[index["hm_pos"]]): (
            row[index["effect_allele"]],
            float(row[index["effect_weight"]]),
        )
        for row in rows[1:]
    }
    assert weights[("20", "5948227")] == ("A", 0.88)
    assert weights[("19", "55833664")] == ("G", -0.41)


def _card(data: dict[str, Any]) -> dict[str, Any]:
    return next(c for c in data["cards"] if c["kind"] == "polygenic")


def test_display_one_reloads_without_reinterpreting_its_face(
    setup: dict[str, Any], fake: MultiPlink
) -> None:
    analysis = run(setup, fake)
    path = save(analysis)
    card = polygenic_card(analysis)
    record = analysis.polygenic[card.card_id]
    authored = card.computation["result"]["authored"]
    legacy = build_result(authored, record, display_schema_version=1)
    legacy_face = face_text(card.title, card.card.trait, legacy, 0.6, None)

    def old_display(data: dict[str, Any]) -> None:
        stored = _card(data)
        stored["computation"]["result"] = legacy
        stored["summary"] = legacy_face

    _rewrite(path, CARDS_NAME, old_display)
    stored = next(c for c in read_bundle(path).cards if c.card_id == card.card_id)
    assert stored.summary == legacy_face
    assert "Original array:" not in stored.summary
    assert stored.computation is not None
    assert stored.computation["result"]["schema_version"] == 1


@pytest.mark.parametrize("version", [True, 0, 3])
def test_unknown_display_versions_are_refused(
    setup: dict[str, Any], fake: MultiPlink, version: int
) -> None:
    path = save(run(setup, fake))
    _rewrite(
        path,
        CARDS_NAME,
        lambda data: _card(data)["computation"]["result"].update(schema_version=version),
    )
    with pytest.raises(BundleError, match="display schema"):
        read_bundle(path)


def tamper_cases() -> dict[str, Any]:
    def face(data: dict[str, Any]) -> None:
        _card(data)["summary"] = _card(data)["summary"].replace("between the", "at the")

    def point(data: dict[str, Any]) -> None:
        _card(data)["computation"]["result"]["position"]["percentile"] = 50.0

    def tier(data: dict[str, Any]) -> None:
        _card(data)["computation"]["reliability"]["tier"] = "well-established"

    def evidence_tier(data: dict[str, Any]) -> None:
        _card(data)["evidence"]["tier"] = "clinical_guideline"

    def status(data: dict[str, Any]) -> None:
        _card(data)["status"] = "not_run"
        _card(data)["computation"]["status"] = "not_run"

    def phase_coverage(data: dict[str, Any]) -> None:
        _card(data)["computation"]["result"]["phase_coverage"]["before"]["variants_covered"] += 1

    def record_sum(path: Path) -> None:
        _rewrite_score(path, lambda d: d["before"].update(sum=99.0))

    def record_portability(path: Path) -> None:
        _rewrite_score(path, lambda d: d["portability"].update(ancestry_match=0.1))

    def record_missing(path: Path) -> None:
        _rewrite(path, PGS_NAME, lambda d: d["files"].clear())
        _record_file(path, SCORE_FILE, None)

    def record_orphan(path: Path) -> None:
        orphan = score_file_name("extra")
        _rewrite(path, PGS_NAME, lambda d: d["files"].update(extra=orphan))
        _record_file(path, orphan, (path / SCORE_FILE).read_bytes())

    def record_unindexed(path: Path) -> None:
        _rewrite(path, PGS_NAME, lambda d: d["files"].clear())

    def record_misnamed(path: Path) -> None:
        _rewrite(path, PGS_NAME, lambda d: d["files"].update(synthetic_polygenic=CARDS_NAME))

    def record_undecodable(path: Path) -> None:
        _record_file(path, SCORE_FILE, gzip.compress(b"not json", mtime=0))

    def record_inline_schema(path: Path) -> None:
        _rewrite(path, PGS_NAME, lambda d: d.update(schema_version=1))

    def files_in_an_older_format(path: Path) -> None:
        manifest = json.loads((path / MANIFEST_NAME).read_text(encoding="utf-8"))
        manifest["format_version"] = SCORE_FILES_FORMAT_VERSION - 1
        (path / MANIFEST_NAME).write_text(json.dumps(manifest), encoding="utf-8")

    def cards(change: Any) -> Any:
        return lambda path: _rewrite(path, CARDS_NAME, change)

    return {
        f.__name__: cards(f) for f in (face, point, tier, evidence_tier, status, phase_coverage)
    } | {
        f.__name__: f
        for f in (
            record_sum,
            record_portability,
            record_missing,
            record_orphan,
            record_unindexed,
            record_misnamed,
            record_undecodable,
            record_inline_schema,
            files_in_an_older_format,
        )
    }


SCORE_FILE = score_file_name("synthetic_polygenic")


def _record_file(path: Path, name: str, data: bytes | None) -> None:
    """Write (or with ``None`` remove) a payload file and re-record its digest."""
    manifest_path = path / MANIFEST_NAME
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if data is None:
        (path / name).unlink()
        del manifest["files"][name]
    else:
        (path / name).write_bytes(data)
        manifest["files"][name] = hashlib.sha256(data).hexdigest()
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")


def _rewrite_score(path: Path, change: Any) -> None:
    data = json.loads(gzip.decompress((path / SCORE_FILE).read_bytes()))
    change(data)
    _record_file(path, SCORE_FILE, gzip.compress(encode(data), mtime=0))


def test_a_canonical_record_is_checked_on_its_stored_bytes_without_reserialising(
    setup: dict[str, Any], fake: MultiPlink, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Re-serialising a 966,283-row record to digest it took 6 s per score (2026-11-01)."""
    path = save(run(setup, fake))

    def refuse(record: Any) -> str:
        raise AssertionError("a canonical record was serialised again to digest it")

    monkeypatch.setattr("genetics.pgs.cards.record_digest", refuse)
    read_bundle(path)


def test_a_record_saved_in_other_valid_json_is_still_digested_from_its_content(
    setup: dict[str, Any], fake: MultiPlink
) -> None:
    """Format 25 wrote records unescaped; any such text is checked by its parsed content."""
    path = save(run(setup, fake))
    record = json.loads(gzip.decompress((path / SCORE_FILE).read_bytes()))
    text = json.dumps(record, sort_keys=True, indent=1, ensure_ascii=False).encode()
    assert hashlib.sha256(text).hexdigest() != hashlib.sha256(encode(record)).hexdigest()
    _record_file(path, SCORE_FILE, gzip.compress(text, mtime=0))
    read_bundle(path)
    _rewrite_score(path, lambda data: data["terms"][0].update(weight=0.125))
    with pytest.raises(BundleError, match="does not match"):
        read_bundle(path)


@pytest.mark.parametrize("case", sorted(tamper_cases()))
def test_tampered_polygenic_runs_are_refused(
    setup: dict[str, Any], fake: MultiPlink, case: str
) -> None:
    path = save(run(setup, fake))
    read_bundle(path)
    tamper_cases()[case](path)
    with pytest.raises(BundleError):
        read_bundle(path)


def test_a_record_is_saved_as_its_own_compressed_file(
    setup: dict[str, Any], fake: MultiPlink
) -> None:
    analysis = run(setup, fake)
    assert isinstance(analysis.polygenic, ScoreRecords)
    path = save(analysis)
    index = json.loads((path / PGS_NAME).read_text(encoding="utf-8"))
    assert index == {"schema_version": 2, "files": {"synthetic_polygenic": SCORE_FILE}}
    saved = (path / SCORE_FILE).read_bytes()
    assert saved == analysis.polygenic.compressed("synthetic_polygenic")
    assert json.loads(gzip.decompress(saved)) == analysis.polygenic["synthetic_polygenic"]
    manifest = json.loads((path / MANIFEST_NAME).read_text(encoding="utf-8"))
    assert manifest["files"][SCORE_FILE] == hashlib.sha256(saved).hexdigest()
    # A record parses afresh on every access, so iterating never holds two.
    assert (
        analysis.polygenic["synthetic_polygenic"] is not analysis.polygenic["synthetic_polygenic"]
    )


def test_an_older_format_cannot_carry_a_polygenic_card(
    setup: dict[str, Any], fake: MultiPlink
) -> None:
    path = save(run(setup, fake))
    from genetics.testing.imputation_snapshots import remove_card_ancestry_for_historical_fixture

    remove_card_ancestry_for_historical_fixture(path)
    manifest = json.loads((path / MANIFEST_NAME).read_text(encoding="utf-8"))
    manifest["format_version"] = 16
    del manifest["files"][PGS_NAME]
    del manifest["files"][SCORE_FILE]
    (path / MANIFEST_NAME).write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(BundleError, match="format 17"):
        read_bundle(path)


# ---------------------------------------------------------------------------
# Locating the public scoring file
# ---------------------------------------------------------------------------


def test_scoring_files_are_lock_verified(tmp_path: Path) -> None:
    (card,) = parse_file(CARD, "polygenic.yaml")
    root = tmp_path / "refs"
    reason = locate_scoring_file(card, root)
    assert isinstance(reason, str) and "genetics refs fetch --only pgs000001_grch37" in reason
    target = root / "pgs000001_grch37" / "PGS000001_hmPOS_GRCh37.txt.gz"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"synthetic scoring bytes")
    digest = hashlib.sha256(b"synthetic scoring bytes").hexdigest()
    refs_lock.write(
        root / "manifest.lock",
        refs_lock.Lock(
            sources={
                "pgs000001_grch37": refs_lock.LockedSource(
                    "latest",
                    "LicenseRef-PGS-Catalog-Per-Score",
                    {
                        target.name: refs_lock.LockedFile(
                            "https://example.invalid/x", digest, 23, "2026-10-09"
                        )
                    },
                )
            }
        ),
    )
    assert locate_scoring_file(card, root) == target
    target.write_bytes(b"tampered scoring bytes!")
    with pytest.raises(PgsError, match="does not match its lock"):
        locate_scoring_file(card, root)


def test_card_interval_and_face_never_carry_a_point(
    setup: dict[str, Any], fake: MultiPlink
) -> None:
    card = polygenic_card(run(setup, fake))
    position = card.computation["result"]["position"]
    assert set(position) == {"percentile_interval_95", "deciles", "score_interval", "basis"}
    a, b = position["score_interval"]
    assert math.isfinite(a) and math.isfinite(b) and a <= b
    assert NOT_A_RISK not in card.summary
    assert isinstance(ScoringFile, type)


def test_an_unknown_manifest_source_is_a_reason_and_a_lint_issue(tmp_path: Path) -> None:
    (card,) = parse_file(_mutated("source: pgs000001_grch37", "source: no_such_source"), "p.yaml")
    reason = locate_scoring_file(card, tmp_path)
    assert isinstance(reason, str) and "no source 'no_such_source'" in reason
    report = lint_pack(KnowledgePack((card,), Path(".")), resolve_variants=False)
    assert [issue.code for issue in report.issues] == ["pgs-source-missing"]
    (wrong,) = parse_file(_mutated("id: PGS000001,", "id: PGS000002,"), "p.yaml")
    report = lint_pack(KnowledgePack((wrong,), Path(".")), resolve_variants=False)
    assert [issue.code for issue in report.issues] == ["pgs-source-mismatch"]


def test_dashboard_geometry_keeps_the_band_and_labels_inside_the_chart(
    setup: dict[str, Any], fake: MultiPlink
) -> None:
    from genetics.web.polygenic import WIDTH, PolygenicView

    computation = polygenic_card(run(setup, fake)).computation
    view = PolygenicView.of(computation)
    assert view is not None and view.placed
    assert view.band_x >= 0 and view.band_x + view.band_width <= WIDTH and view.band_width >= 3
    counts = computation["result"]["distribution"]["histogram"]["counts"]
    assert len(view.bars) == sum(1 for c in counts if c)
    xs = [tick.x for tick in view.ticks]
    assert xs == sorted(xs) and all(b - a >= 56 for a, b in itertools.pairwise(xs))
    for tick in view.ticks:
        assert tick.anchor == (
            "start" if tick.x < 28 else "end" if tick.x > WIDTH - 28 else "middle"
        )
    # The view has no field that could hold a point estimate.
    assert not any(name == "percentile" or "sum" in name for name in vars(view))
    unplaced = PolygenicView.of({**computation, "result": None})
    assert unplaced is None


# ---------------------------------------------------------------------------
# M9.6 review regressions
# ---------------------------------------------------------------------------


def test_review_a_score_missing_from_metadata_leaves_only_its_card_unrun(
    setup: dict[str, Any], fake: MultiPlink
) -> None:
    empty = Catalog({}, setup["catalog"].source, "pgs_all_metadata_scores.csv")
    analysis = run({**setup, "catalog": empty}, fake)
    card = polygenic_card(analysis)
    assert card.status is MatchStatus.NOT_RUN and "no row for PGS000001" in card.summary
    assert "pgs_catalog_metadata" in card.summary and analysis.polygenic == {}


def test_review_within_family_estimates_above_one_are_not_called_attenuation() -> None:
    from genetics.pgs.cards import face_text

    above = face_text("T", "t", None, 1.2, "not run")
    assert "estimate about 120%" in above and "the rest reflects" not in above
    below = face_text("T", "t", None, 0.5, "not run")
    assert "retain about 50%" in below and "the rest reflects" in below


def test_review_structural_damage_is_a_bundle_error(
    setup: dict[str, Any], fake: MultiPlink, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = save(run(setup, fake))
    for error in (AttributeError, IndexError):

        def broken(*args: Any, error: type[Exception] = error, **kwargs: Any) -> None:
            raise error("synthetic structural damage")

        monkeypatch.setattr("genetics.pgs.cards.validate_stored", broken)
        with pytest.raises(BundleError, match="synthetic structural damage"):
            read_bundle(path)


def test_run_shares_one_placement_between_variants_and_polygenic_cards(
    setup: dict[str, Any],
    fake: MultiPlink,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import shutil

    for path in (Path(__file__).parents[1] / "fixtures" / "cards").glob("*.yaml"):
        shutil.copyfile(path, setup["knowledge"] / path.name)
    calls: list[str] = []

    def place_once(*args: Any, **kwargs: Any) -> Any:
        calls.append("place")
        return CEU

    monkeypatch.setattr(runner, "place_among_reference_populations", place_once)
    analysis = run(setup, fake, placement=None)
    assert calls == ["place"]
    saved_placement = analysis.ancestry.to_dict()["reference_population"]
    assert (
        analysis.polygenic["synthetic_polygenic"]["reference_distribution"]["placement"]
        == saved_placement
    )
    for card in analysis.cards:
        if card.kind.value == "interpretation":
            assert card.ancestry_comparison is not None
            assert card.ancestry_comparison["sample"]["super_population"] == "EUR"
    frozen = read_bundle(save(analysis))
    assert frozen.ancestry is not None
    assert frozen.ancestry["reference_population"] == saved_placement


def test_saved_run_cannot_swap_its_shared_population_context(
    setup: dict[str, Any],
    fake: MultiPlink,
) -> None:
    from genetics.run.bundle import ANCESTRY_NAME

    directory = save(run(setup, fake))
    path = directory / ANCESTRY_NAME
    ancestry = json.loads(path.read_text())
    ancestry["reference_population"]["population"] = "KHV"
    ancestry["reference_population"]["region"] = "EAS"
    ancestry["reference_population"]["fits"][0].update(population="KHV", region="EAS")
    text = json.dumps(ancestry)
    path.write_text(text, encoding="utf-8")
    manifest_path = directory / MANIFEST_NAME
    manifest = json.loads(manifest_path.read_text())
    manifest["files"][ANCESTRY_NAME] = hashlib.sha256(text.encode()).hexdigest()
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(BundleError, match="shared run placement"):
        read_bundle(directory)
