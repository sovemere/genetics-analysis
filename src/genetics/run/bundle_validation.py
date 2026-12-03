"""Saved-bundle consistency validators and StoredCard deserialization.

Extracted from :mod:`genetics.run.bundle` so format-gated cross-checks (ancestry, PGS,
PGx guidelines, HLA, carrier status, and computed cards) live apart from the top-level
bundle writer and reader.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from genetics.engine.cards import (
    COMPUTATION_SECTIONS,
    CardError,
    parse_method_evidence,
)
from genetics.engine.observation_snapshot import validate_imputation_snapshot
from genetics.pgs.catalog import PgsError
from genetics.pgs.records import ScoreRecords, score_file_name
from genetics.run.bundle_format import (
    ANCESTRY_NAME,
    ANCESTRY_POSITIONS_FORMAT_VERSION,
    CARD_KEYS,
    CARDS_NAME,
    CARRIER_FORMAT_VERSION,
    CARRIER_SCOPE_FORMAT_VERSION,
    GUIDELINE_REFERENCE_FORMAT_VERSION,
    HLA_CARD_FORMAT_VERSION,
    HLA_SELECTION_FORMAT_VERSION,
    PGS_NAME,
    REPRODUCTIVE_POLYGENIC_FORMAT_VERSION,
    BundleError,
    StoredCard,
    _load_json,
    _mapping,
    _reject_unknown,
    _require,
)


def _check_ancestry_positions(ancestry: Mapping[str, Any], version: int) -> None:
    """Reference positions are a format-29 record (M14.2). A placement's ``scale`` and its
    fits' ``centroid`` are lists of numbers, one per component, or absent before 29."""
    for part in ("population", "reference_population"):
        placement = ancestry.get(part)
        if not isinstance(placement, Mapping):
            continue
        raw_fits = placement.get("fits")
        fits: list[Any] = raw_fits if isinstance(raw_fits, list) else []
        vectors = [
            placement.get("scale"),
            *(fit.get("centroid") for fit in fits if isinstance(fit, Mapping)),
        ]
        present = [vector for vector in vectors if vector is not None]
        if present and version < ANCESTRY_POSITIONS_FORMAT_VERSION:
            raise BundleError(
                f"Reference positions in {ANCESTRY_NAME}.{part} require bundle format "
                f"{ANCESTRY_POSITIONS_FORMAT_VERSION}"
            )
        for vector in present:
            if (
                not isinstance(vector, list)
                or not vector
                or not all(
                    isinstance(value, int | float) and not isinstance(value, bool)
                    for value in vector
                )
            ):
                raise BundleError(f"{ANCESTRY_NAME}.{part} holds a malformed reference position")


def _check_card_ancestry(
    entries: Sequence[Any], ancestry: Mapping[str, Any] | None, version: int
) -> None:
    from genetics.ancestry.card_match import sample_context, validate_card

    placement = None if ancestry is None else ancestry.get("reference_population")
    has_comparison = any(e.get("ancestry_comparison") is not None for e in entries)
    if version < 18 and has_comparison:
        raise BundleError("Card ancestry comparison requires bundle format 18")
    if placement is None:
        if has_comparison:
            raise BundleError("Card ancestry comparison requires the saved run placement")
        return
    try:
        sample = sample_context(
            placement, ancestry["population"] if ancestry is not None else None, require_fits=True
        )
        for entry in entries:
            validate_card(entry, sample)
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        raise BundleError("Invalid or inconsistent saved card ancestry context") from exc


def _array_observations(data: Mapping[str, Any]) -> bool:
    """The original-array claim applies to scalar and multi-marker observations."""
    observations = [data.get("observation")]
    multi = data.get("multi_marker")
    if isinstance(multi, Mapping):
        markers = multi.get("markers", ())
        if not isinstance(markers, Sequence) or isinstance(markers, str | bytes):
            return False
        for marker in markers:
            if not isinstance(marker, Mapping):
                return False
            observations.append(marker.get("observation"))
    return all(
        observation is None
        or (isinstance(observation, Mapping) and observation.get("call_source") == "direct")
        for observation in observations
    )


def _polygenic_shape(data: Mapping[str, Any], computation: Mapping[str, Any], where: str) -> None:
    """Structure only; :func:`_check_polygenic` re-derives the content from its record."""
    from genetics.engine.cards import POLYGENIC_SECTIONS

    if (
        data.get("kind") != "polygenic"
        or computation.get("source") != "polygenic_score"
        or data.get("section") not in {s.value for s in POLYGENIC_SECTIONS}
        or computation.get("method_evidence") is not None
        or data.get("evidence") is None
        or any(
            data.get(k) is not None
            for k in ("variant", "observation", "confidence", "gene", "impossibility_reason")
        )
    ):
        raise BundleError(f"{where}: inconsistent polygenic card")
    for key in ("result", "reason", "reliability"):
        _require(computation, key, where)
    reliability = _mapping(computation["reliability"], where)
    if not isinstance(reliability.get("reason"), str) or not reliability["reason"].strip():
        raise BundleError(f"{where}: polygenic reliability needs a reason")
    if data.get("status") not in {"computed", "not_run"}:
        raise BundleError(f"{where}: invalid polygenic card status")


def _check_guidelines(
    entries: Sequence[Any], pgx: Mapping[str, Any] | None, version: int
) -> list[Any]:
    """Check every guideline card against the PGx record; return the cards as read.

    From format 26 a guideline card's result is saved by reference and returned rebuilt.
    """
    from genetics.pgx.guidelines import restore_stored, validate_stored

    checked = list(entries)
    for index, entry in enumerate(checked):
        if isinstance(entry, Mapping) and entry.get("kind") == "guideline":
            if version < 20:
                raise BundleError("Guideline cards require bundle format 20")
            try:
                if version >= GUIDELINE_REFERENCE_FORMAT_VERSION:
                    checked[index] = restore_stored(entry, pgx)
                else:
                    validate_stored(entry, pgx)
            except (ValueError, KeyError, TypeError, AttributeError, IndexError) as exc:
                raise BundleError("Saved guideline card disagrees with its PGx evidence.") from exc
    return checked


def _check_polygenic(
    entries: Sequence[Any],
    scores: Mapping[str, Any],
    ancestry: Mapping[str, Any] | None,
    version: int,
    progress: Callable[[str], None] | None = None,
) -> None:
    """Each polygenic card must be reproduced by its own stored score record, and no
    record may sit in the bundle without the card that displays it.

    Each record is parsed once and dropped before the next: a genome-wide record is about
    1.9 GB parsed, and :class:`ScoreRecords` parses a fresh copy on every access. That is
    most of a minute per imputed genome-wide score, hence ``progress``.
    """
    from genetics.pgs.cards import validate_stored

    polygenic = {
        e["card_id"]: e for e in entries if isinstance(e, Mapping) and e.get("kind") == "polygenic"
    }
    if not set(scores) <= set(polygenic):
        raise BundleError(f"{PGS_NAME}: a score record has no polygenic card")
    for index, (card_id, entry) in enumerate(polygenic.items(), start=1):
        if progress:
            progress(f"Checking saved polygenic score {index}/{len(polygenic)}: {card_id}")
        try:
            text_sha256 = None
            record: Mapping[str, Any] | None
            if isinstance(scores, ScoreRecords) and card_id in scores:
                record, text_sha256 = scores.parsed(card_id)
            else:
                record = scores.get(card_id)
            validate_stored(entry, record, text_sha256=text_sha256)
        except (PgsError, KeyError, TypeError, ValueError, AttributeError, IndexError) as exc:
            # Every structural failure is damage to this bundle, never a raw traceback.
            raise BundleError(f"{CARDS_NAME}: polygenic card {card_id!r}: {exc}") from exc
        if record is not None:
            _check_shared_pgs_placement(record, ancestry, version)


def _read_score_files(directory: Path, recorded: set[str]) -> ScoreRecords:
    """Format 25+: the schema-2 index, and exactly the per-card files it names.

    ``recorded`` is every score file the manifest digests, already checked against those
    digests: an unindexed file is refused as firmly as a missing one.
    """
    stored = _load_json(directory / PGS_NAME)
    _reject_unknown(stored, frozenset({"schema_version", "files"}), PGS_NAME)
    if stored.get("schema_version") != 2:
        raise BundleError(f"{PGS_NAME}: unsupported schema_version")
    files = _mapping(_require(stored, "files", PGS_NAME), f"{PGS_NAME}.files")
    try:
        expected = {str(key): score_file_name(str(key)) for key in files}
    except PgsError as exc:
        raise BundleError(f"{PGS_NAME}.files: {exc}") from exc
    if dict(files) != expected or set(expected.values()) != recorded:
        raise BundleError(f"{PGS_NAME}.files disagrees with the score files the manifest records")
    try:
        return ScoreRecords(
            {key: (directory / name).read_bytes() for key, name in expected.items()}
        )
    except OSError as exc:
        raise BundleError(f"{PGS_NAME}: a score file cannot be read") from exc


def _check_shared_pgs_placement(
    record: Mapping[str, Any], ancestry: Mapping[str, Any] | None, version: int
) -> None:
    """A new run must use the same frozen placement/gate for variants and every PRS."""
    placement = None if ancestry is None else ancestry.get("reference_population")
    if version < 18 or placement is None:
        return
    block = record.get("reference_distribution")
    if record.get("ancestry") != ancestry or (
        isinstance(block, Mapping)
        and block.get("status") == "computed"
        and block.get("placement") != placement
    ):
        raise BundleError("Saved polygenic ancestry disagrees with the shared run placement")


def _hla_schema(version: int) -> int:
    """The one HLA sample schema a bundle format may hold."""
    return 2 if version >= HLA_SELECTION_FORMAT_VERSION else 1


def _check_hla_ancestry(hla: Mapping[str, Any], ancestry: Mapping[str, Any] | None) -> None:
    """A saved classifier choice must rederive from the run's own saved placements."""
    choice = hla.get("selection")
    if choice is None:
        return
    from genetics.hla import selection
    from genetics.hla.models import HLAError

    try:
        derived = selection.source(ancestry)
    except HLAError as exc:
        raise BundleError("Saved HLA selection disagrees with the run's ancestry.") from exc
    if derived != choice.get("source"):
        raise BundleError("Saved HLA selection disagrees with the run's ancestry.")


def _check_polygenic_section_format(entries: Sequence[Any], version: int) -> None:
    """A format before 28 cannot hold a reproductive polygenic card (M11.7).

    Apart from :func:`_check_polygenic` because a read that skips the deep checks runs this.
    """
    if version < REPRODUCTIVE_POLYGENIC_FORMAT_VERSION and any(
        isinstance(entry, Mapping)
        and entry.get("kind") == "polygenic"
        and entry.get("section") == "reproductive"
        for entry in entries
    ):
        raise BundleError(
            "A reproductive polygenic card requires bundle format "
            f"{REPRODUCTIVE_POLYGENIC_FORMAT_VERSION}"
        )


def _check_carriers(entries: Sequence[Any], version: int) -> None:
    """Each carrier record must follow from its own card's saved call (format 24+)."""
    from genetics.engine.carrier import CarrierRecordError, validate_record
    from genetics.engine.carrier_scope import SOURCE as SCOPE_SOURCE
    from genetics.engine.carrier_scope import ScopeError, validate_saved

    for entry in entries:
        if not isinstance(entry, Mapping) or entry.get("carrier") is None:
            continue
        if version < CARRIER_FORMAT_VERSION:
            raise BundleError(f"Carrier records require bundle format {CARRIER_FORMAT_VERSION}")
        try:
            validate_record(entry)
        except CarrierRecordError as exc:
            raise BundleError(f"Saved carrier card is inconsistent: {exc}") from exc
    scopes = [
        entry
        for entry in entries
        if isinstance(entry, Mapping)
        and isinstance(entry.get("computation"), Mapping)
        and entry["computation"].get("source") == SCOPE_SOURCE
    ]
    if scopes and version < CARRIER_SCOPE_FORMAT_VERSION:
        raise BundleError(
            f"Carrier-screening scope requires bundle format {CARRIER_SCOPE_FORMAT_VERSION}"
        )
    if len(scopes) > 1:
        raise BundleError("A bundle may hold one carrier-screening scope card")
    for entry in scopes:
        try:
            validate_saved(entry, entries)
        except (ScopeError, KeyError, TypeError, AttributeError) as exc:
            raise BundleError(f"Saved carrier-screening scope is inconsistent: {exc}") from exc


def _check_hla_cards(
    entries: Sequence[Any],
    hla: Mapping[str, Any] | None,
    pgx: Mapping[str, Any] | None,
    ancestry: Mapping[str, Any] | None,
    version: int,
) -> None:
    """Each HLA card must rebuild exactly from this bundle's own frozen records."""
    from genetics.hla.cards import validate_stored
    from genetics.hla.models import HLAError

    for entry in entries:
        if isinstance(entry, Mapping) and entry.get("kind") == "hla":
            if version < HLA_CARD_FORMAT_VERSION:
                raise BundleError(
                    f"HLA-linked cards require bundle format {HLA_CARD_FORMAT_VERSION}"
                )
            try:
                validate_stored(entry, hla, pgx, ancestry)
            except (
                HLAError,
                CardError,
                ValueError,
                KeyError,
                TypeError,
                AttributeError,
                IndexError,
            ) as exc:
                raise BundleError("Saved HLA-linked card disagrees with its HLA evidence.") from exc


def _stored_card(raw: Any, where: str) -> StoredCard:
    data = _mapping(raw, where)
    _reject_unknown(data, CARD_KEYS, where)
    try:
        validate_imputation_snapshot(data)
    except ValueError as exc:
        raise BundleError(f"{where}: {exc}") from exc
    confidence = data.get("confidence")
    confidence_map = None if confidence is None else _mapping(confidence, f"{where}.confidence")
    evidence = data.get("evidence")
    tier = confidence_map.get("tier") if confidence_map is not None else None
    variant = data.get("variant")
    observation = data.get("observation")
    computation = data.get("computation")
    multi_marker = data.get("multi_marker")
    if multi_marker is not None:
        from genetics.engine.multimarker import validate_snapshot

        try:
            validate_snapshot(data)
        except ValueError as exc:
            raise BundleError(f"{where}: {exc}") from exc
    risk_context = data.get("risk_context")
    if risk_context is not None and (
        not isinstance(risk_context, str)
        or not risk_context.strip()
        or data.get("kind") not in {"interpretation", "hla"}
        or data.get("status") != "matched"
    ):
        raise BundleError(f"{where}: invalid absolute-risk context")
    computation_map = None if computation is None else _mapping(computation, f"{where}.computation")
    if computation_map is not None:
        _reject_unknown(
            computation_map,
            frozenset({"source", "status", "reason", "result", "reliability", "method_evidence"}),
            where,
        )
        if data.get("kind") == "guideline":
            if computation_map.get("source") != "pgx_guideline":
                raise BundleError(f"{where}: invalid guideline computation source")
        elif data.get("kind") == "hla" or computation_map.get("source") == "hla_card":
            if data.get("kind") != "hla" or computation_map.get("source") != "hla_card":
                raise BundleError(f"{where}: invalid HLA-linked card computation source")
            if (computation_map.get("reliability") or {}).get("tier") != tier:
                raise BundleError(f"{where}: HLA card reliability and confidence disagree")
        elif data.get("kind") == "polygenic" or computation_map.get("source") == "polygenic_score":
            _polygenic_shape(data, computation_map, where)
        elif (
            data.get("kind") != "computed"
            or not isinstance(computation_map.get("source"), str)
            or computation_map.get("source") not in COMPUTATION_SECTIONS
        ):
            raise BundleError(f"{where}: invalid computed-card source or kind")
        if computation_map.get("status") != data.get("status"):
            raise BundleError(f"{where}: computation and card statuses disagree")
    if computation_map is not None and data.get("kind") in {"polygenic", "guideline"}:
        tier = _mapping(computation_map["reliability"], where).get("tier")
    elif computation_map is not None and data.get("kind") == "hla":
        # Rebuilt in full by _check_hla_cards; the tier is the confidence block's.
        pass
    elif computation_map is not None:
        if (
            data.get("section") != COMPUTATION_SECTIONS[computation_map["source"]].value
            or any(
                data.get(k) is not None
                for k in (
                    "variant",
                    "observation",
                    "confidence",
                    "evidence",
                    "gene",
                    "impossibility_reason",
                )
            )
            or any(
                _mapping(_require(data, "match", where), where).get(k) is not None
                for k in (
                    "genotype",
                    "observed_genotype",
                    "observed_rsid",
                    "call_status",
                    "outcome_name",
                )
            )
        ):
            raise BundleError(f"{where}: inconsistent computed-card interpretation or match")
        try:
            parse_method_evidence(_require(computation_map, "method_evidence", where), where)
        except CardError as exc:
            raise BundleError(f"{where}: {exc}") from exc
        reliability = _mapping(_require(computation_map, "reliability", where), where)
        _mapping(_require(reliability, "inputs", where), where)
        if not isinstance(reliability.get("reason"), str) or not reliability["reason"].strip():
            raise BundleError(f"{where}: computation reliability needs a reason")
        tier = reliability.get("tier")
        for key in ("result", "reason", "method_evidence"):
            _require(computation_map, key, where)
        measured = computation_map["result"]
        if measured is not None and computation_map["reason"] is not None:
            raise BundleError(f"{where}: a measured computation cannot carry a not-run reason")
        if measured is None:
            if (
                data["status"] != "not_run"
                or tier is not None
                or not isinstance(computation_map["reason"], str)
                or not computation_map["reason"].strip()
            ):
                raise BundleError(f"{where}: not-run computation needs a reason and no tier")
        elif computation_map["source"] == "clinvar_coverage":
            from genetics.health.clinvar import ClinVarError
            from genetics.health.coverage import coverage_reliability, validate_coverage

            try:
                validate_coverage(_mapping(measured, where))
            except ClinVarError as exc:
                raise BundleError(f"{where}: {exc}") from exc
            expected_status = "not_run" if measured["status"] == "not_run" else "computed"
            if data["status"] != expected_status or reliability != coverage_reliability(measured):
                raise BundleError(f"{where}: inconsistent coverage status or reliability")
        elif computation_map["source"] == "carrier_screening_scope":
            from genetics.engine.carrier_scope import scope_reliability

            # The record itself is rebuilt by _check_carriers, which has every card.
            if (
                data["status"] != "computed"
                or computation_map["reason"] is not None
                or reliability != scope_reliability(_mapping(measured, where))
            ):
                raise BundleError(f"{where}: inconsistent carrier-scope status or reliability")
        elif computation_map["source"] == "sex_chromosome_profile":
            from genetics.structure.sex_chromosomes import SexChromosomeError
            from genetics.structure.sex_chromosomes import validate_result as validate_sex_result

            try:
                validate_sex_result(_mapping(measured, where), data["status"])
            except SexChromosomeError as exc:
                raise BundleError(f"{where}: {exc}") from exc
            if (
                (data["status"] == "computed") != (tier == "limited")
                or (data["status"] != "computed" and tier is not None)
                or computation_map["reason"] is not None
            ):
                raise BundleError(f"{where}: inconsistent sex-chromosome reliability or reason")
        elif computation_map["source"] != "long_roh":
            from genetics.structure.archaic import ArchaicError, validate_result

            try:
                validate_result(
                    _mapping(measured, where), computation_map["source"], data["status"]
                )
            except ArchaicError as exc:
                raise BundleError(f"{where}: {exc}") from exc
            if (
                (data["status"] == "computed") != (tier == "limited")
                or (data["status"] != "computed" and tier is not None)
                or computation_map["reason"] is not None
            ):
                raise BundleError(f"{where}: inconsistent archaic reliability tier or reason")
        else:
            measured_map = _mapping(measured, where)
            required = {
                "schema_version",
                "engine_version",
                "status",
                "total_roh_bp",
                "roh_count",
                "longest_roh_bp",
                "f_roh",
                "denominator_bp",
                "denominator_definition",
                "chromosomes_assayed",
                "n_array_positions",
                "n_filtered_reference_markers",
                "n_analyzed_markers",
                "n_missing_calls",
                "segments",
                "assayed_intervals",
                "window_support",
                "settings",
                "references",
                "tools",
                "warnings",
            }
            _reject_unknown(measured_map, frozenset(required), where)
            for key in required:
                _require(measured_map, key, where)
            for key in (
                "total_roh_bp",
                "roh_count",
                "longest_roh_bp",
                "denominator_bp",
                "n_array_positions",
                "n_filtered_reference_markers",
                "n_analyzed_markers",
                "n_missing_calls",
            ):
                if type(measured_map[key]) is not int or measured_map[key] < 0:
                    raise BundleError(f"{where}: ROH {key} must be a nonnegative integer")
            for key in (
                "segments",
                "assayed_intervals",
                "window_support",
                "references",
                "warnings",
                "chromosomes_assayed",
            ):
                if not isinstance(measured_map[key], list):
                    raise BundleError(f"{where}: ROH {key} must be a list")
            for key in ("settings", "tools"):
                _mapping(measured_map[key], where)
            if (
                measured_map.get("schema_version") != 2
                or measured_map.get("status") != data["status"]
            ):
                raise BundleError(f"{where}: unsupported ROH result schema or inconsistent status")
            if data["status"] not in {"computed", "insufficient_calls", "insufficient_coverage"}:
                raise BundleError(f"{where}: invalid ROH computation status")
            if (data["status"] == "computed") != (tier == "limited"):
                raise BundleError(f"{where}: inconsistent ROH interpretation tier")
            if data["status"] != "computed" and tier is not None:
                raise BundleError(f"{where}: unavailable ROH cannot carry a reliability tier")
            if data["status"] != "computed" and measured_map.get("f_roh") is not None:
                raise BundleError(f"{where}: unavailable ROH cannot carry a numeric fraction")
            if data["status"] == "computed":
                fraction = measured_map["f_roh"]
                denominator = measured_map["denominator_bp"]
                if (
                    type(fraction) not in (float, int)
                    or not math.isfinite(fraction)
                    or not 0 <= fraction <= 1
                    or denominator <= 0
                    or not math.isclose(fraction, measured_map["total_roh_bp"] / denominator)
                ):
                    raise BundleError(f"{where}: invalid or inconsistent observed ROH fraction")
            from genetics.structure.roh import RohError
            from genetics.structure.roh_validation import validate_result as validate_roh_result

            try:
                validate_roh_result(measured_map)
            except RohError as exc:
                raise BundleError(f"{where}: {exc}") from exc
    elif data.get("kind") in {"computed", "polygenic", "guideline", "hla"}:
        raise BundleError(f"{where}: {data.get('kind')} card has no computation record")
    frequency_source = data.get("confidence_frequency")
    return StoredCard(
        card_id=str(_require(data, "card_id", where)),
        section=str(_require(data, "section", where)),
        kind=str(_require(data, "kind", where)),
        title=str(_require(data, "title", where)),
        status=str(_require(data, "status", where)),
        summary=str(_require(data, "summary", where)),
        detail=str(_require(data, "detail", where)),
        gene=None if data.get("gene") is None else str(data["gene"]),
        impossibility_reason=None
        if data.get("impossibility_reason") is None
        else str(data["impossibility_reason"]),
        confidence_tier=None if tier is None else str(tier),
        variant=None if variant is None else _mapping(variant, f"{where}.variant"),
        match=_mapping(_require(data, "match", where), f"{where}.match"),
        confidence=confidence_map,
        # `.get`, so a version-1 bundle -- written before this key existed -- reads back
        # with `evidence` absent rather than failing on a required field. That is the
        # additive contract doing its job; see BUNDLE_FORMAT_VERSION.
        evidence=None if evidence is None else _mapping(evidence, f"{where}.evidence"),
        observation=None if observation is None else _mapping(observation, f"{where}.observation"),
        frequencies=tuple(
            _mapping(item, f"{where}.frequencies[{i}]")
            for i, item in enumerate(data.get("frequencies") or ())
        ),
        confidence_frequency=None
        if frequency_source is None
        else _mapping(frequency_source, f"{where}.confidence_frequency"),
        citations=tuple(
            _mapping(item, f"{where}.citations[{i}]")
            for i, item in enumerate(data.get("citations") or ())
        ),
        authored_caveats=tuple(str(c) for c in data.get("authored_caveats") or ()),
        computed_caveats=tuple(str(c) for c in data.get("computed_caveats") or ()),
        computation=computation_map,
        multi_marker=None if multi_marker is None else _mapping(multi_marker, where),
        risk_context=risk_context,
        imputation_mode=data.get("imputation_mode"),
        ancestry_comparison=data.get("ancestry_comparison"),
        carrier=None if data.get("carrier") is None else _mapping(data["carrier"], where),
    )
