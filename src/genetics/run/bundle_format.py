"""Run bundle format constants, types, serialization, provenance, and path checks.

Extracted from :mod:`genetics.run.bundle` so format metadata, immutable payload models,
deterministic JSON helpers, and provenance builders live apart from read-time validation
and the top-level bundle writer/reader.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING, Any, ClassVar, Final

from genetics.engine.cards import SCHEMA_VERSION as CARD_SCHEMA_VERSION
from genetics.engine.cards import Card, Evidence, KnowledgePack
from genetics.engine.citations import Citation
from genetics.engine.evidence import AssembledCard
from genetics.engine.serialization import confidence_payload as _confidence_payload
from genetics.engine.serialization import frequency_payload as _frequency_payload
from genetics.engine.serialization import observation_payload
from genetics.imputation import snapshot as imputation_snapshot
from genetics.paths import UnsafeDataDirError, is_inside_repo, runs_dir
from genetics.privacy import NoGenotypeRepr
from genetics.refs import lock as refs_lock
from genetics.refs import tools as refs_tools

if TYPE_CHECKING:
    from collections.abc import Iterator

    from genetics.imputation.dosages import DosageRecord

BUNDLE_FORMAT_VERSION: Final[int] = 29
"""Bumped whenever a reader of the previous version would misread the payload.

Version 29 (M14.2) records where the reference populations sit: the ancestry record's
placement gains ``scale`` and each fit a ``centroid``, so the ancestry page draws a saved
run against the reference it was placed in. Formats 3-28 hold neither and are read
unchanged; the page lists their fits without a scatter. One that claims either is refused.

Version 28 (M11.7) lets a polygenic card sit in the reproductive section. Its record and card
are otherwise unchanged. A previous reader refuses the format. Formats 1-27 hold no such card,
and one that claims to is refused.

Version 27 (M11.6) adds the ``carrier_screening_scope`` computed card: the section-level
statement of what carrier screening from this array leaves out. A previous reader refuses the
new source. The record holds its frozen declaration, the panel and a tally of this run's
carrier states, and is rebuilt from the bundle's own carrier records on write and on read.
Formats 1-26 hold no such card and are read unchanged.

Version 26 saves each PGx guideline card's ``computation.result`` as a reference: its display
schema, ``derived_from: pgx.run.json`` and the sha256 of the result. The result is a pure
projection of the run's PGx record and repeated every unresolved diplotype alternative with
the CPIC rows it joins, already saved there: 175 MB of a 402 MB ``cards.run.json`` on the
synthetic export. A reader rebuilds it from ``pgx.run.json``, as it always did to check it,
and requires the saved digest. Score records are also written ASCII-escaped, the exact text
their card digests, so a reader checks that digest on the stored bytes; format 25's
unescaped records are digested from their content. Formats 20-25 keep full results.

Version 25 saves each polygenic card's private score record as its own gzip file,
``pgs-<card id>.run.json.gz``, recorded in the manifest like any payload; ``pgs.run.json``
becomes schema 2, an index from card id to file. A genome-wide record is about 1.9 GB
parsed and 46 MB compressed, and checking is one record at a time. The records themselves
(score schema) are unchanged. Formats 17-24 keep every record inline in schema 1 and are
read unchanged.

Version 24 (M11.5) adds a ``carrier`` record to every card: ``None`` except on a carrier
card, where it holds the frozen schema-7 declaration and the state derived from the card's
own saved call. Formats 1-23 carry no carrier record and are read unchanged.

Version 23 (M11.4) adds HLA-linked cards: each is rebuilt on write and on read from its
frozen authored definition and this bundle's own HLA, PGx and ancestry records. Formats
1-22 carry no HLA card and are read unchanged; no current pack is substituted for them.

Version 22 (M11.3) writes HLA sample schema 2: the M5-driven classifier selection, bound to
the saved ancestry placements, and a per-locus observation ceiling. Format 21 bundles keep
schema 1 -- an explicit classifier with neither recorded -- and are never reinterpreted.

Version 21 (M11.2) adds frozen HLA sample schema 1 in ``hla.run.json``.
Formats 1-20 expose HLA as not recorded; no existing evidence is reinterpreted.

Version 20 (M10.4) adds conditional guideline cards reproduced from the saved PGx
sample evidence; source/catalog and sample schema 1 remain unchanged.

Version 19 (M10.2) adds reproducible PGx sample-call schema 1 in ``pgx.run.json``.
Formats 1-18 expose PGx as not recorded; card confidence remains unchanged.

Version 18 (M9.13) saves the run's shared 1000 Genomes placement and selected-evidence
variant ancestry comparisons. Variant membership uses weighted ancestry confidence without
PRS transfer ceilings. Formats 1-17 retain their saved confidence and unknown comparison;
new validation uses only frozen evidence and the run's recorded placement.

Version 17 (M9.6) adds polygenic cards and ``pgs.run.json``, holding each polygenic card's
full private score record. A stored card's display, reliability and face are re-derived
from that record on read. Formats 1-16 carry no polygenic cards.

Version 16 (M8.6) adds durable full dosages, byte-identical reference catalogs and
exact used tool/runtime/parameter provenance. Formats 1-15 retain their snapshots.

Version 15 (M8.5) adds native allele dosage/quality evidence, including explicit
unestimated phase-filled quality, and execution schema 2 for quality-aware card inputs.
Formats 1-14 retain their original observation basis and confidence snapshots.

Version 14 (M8.4) records imputation mode and execution summary in a private payload
and the requested mode on every card. Formats 1-13 mean mode not recorded.

Version 13 (M7.6) saves quantitative ClinVar coverage in lookup schema 5 and a
physical-health computed card. Formats 1-12 retain their original snapshots.

Version 12 (M7.5 review) permits explicit absent phenotype evidence in confidence
inputs and uses multi-marker schema 2. Formats 1-11 retain their saved estimates.

Version 11 (M7.5) adds outcome-specific absolute-risk context and multi-marker
observations, phase candidates and locus-specific calibration. Formats 1-10 retain
their recorded results. ClinVar schemas 1-4 are unchanged.

Version 10 (M7.4) adds a saved ACMG SF v3.3 roster, guidance and gene-list overlaps
in ClinVar schema 4. Versions 1-9 retain their original results without reannotation.

Version 9 (M7.3) records correctly scoped generic/BRCA study benchmarks in ClinVar
lookup schema 3. Formats 1-8 keep their original saved calibration and notices.

Version 8 (M7.2) adds allele-specific gnomAD population frequencies/counts and a
separate measurement-reliability screen to the ClinVar snapshot (lookup schema 2).
Versions 1-7 remain readable with their original saved calibration and notices.

Version 7 (M7.1) adds ``clinvar.run.json``: reference lookup, observed calls,
ambiguity/exclusion states and pinned source provenance. Versions 1-6 remain
readable with ``clinvar=None``; their saved interpretations are preserved.

Version 6 (M6.4) adds sex-chromosome call profiles, PAR exclusions and the recorded
QC thresholds to computed cards. Versions 1-5 remain readable; saved results are
not reinterpreted using the new PAR-aware QC measurements.

Version 5 (M6.3) adds signed archaic f4 ranges and their per-filter uncertainty,
parameters, assay coverage and reference provenance to computed cards. Versions
1-4 remain readable; no older computation field changes its meaning.

**Version 4 (M6.2) adds computed cards with a ``computation`` record** inside
``cards.run.json``: raw measurement, reference/tool provenance, method evidence and
computed reliability inputs. Older cards have ``computation=None``. ROH reliability is
not a single-variant rarity score, and its interpretation ceiling remains limited until
empirical chip/population calibration exists.

**Version 3 (M5.8) added ``ancestry.run.json``**: the ancestry stage's population placement,
haplogroups and ancient affinity, each with its status. A new *file* rather than a key in the
cards payload, because it describes the run rather than any card, and because it is the one
payload file whose absence is meaningful -- a version 1 or 2 bundle predates the stage, and
:attr:`RunBundle.ancestry` is ``None`` for it. That is "not recorded", which is a different
fact from a version 3 bundle recording that the stage did not run, and the two are kept apart
for the reason the stage keeps "declined" apart from "not run".

**Version 2 (M4.6) added ``evidence`` to each card**, and it is worth recording why a UI
milestone moved the format. M4.6 requires a card's detail view to state the effect size,
the base rate and the population the estimate came from -- AGENTS.md 0.1B's "precision is
the duty of care" as a display requirement. Version 1 stored none of that. It stored
``confidence.inputs.effect_measure`` and ``effect_value``, which are the *scoring* inputs:
``proportion 0.992`` with no units, no interval, and no ``context`` saying it is a
phenotype/genotype concordance in 126 people. Rendering that as "the effect size" would
have been the vaguer sensitive card 0.1B names as a defect, and the alternative -- reaching
back into ``knowledge/`` at display time to fetch the rest -- is the re-rendering this
format exists to refuse.

The one thing version 2 still does not carry is an **outcome base rate**: how common the
trait or condition is to begin with, without which an odds ratio has no absolute meaning.
That is absent from the *card schema*, not merely from the bundle, so recording it is a
knowledge-layer decision belonging to M7 and M9 where absolute risk becomes computable.
Adding a ``base_rate`` key here that every existing card leaves empty would be a second
name for something nobody has written. The dashboard says so on the card instead.

**The compatibility contract is additive: a payload key may be added, never removed and
never repurposed.** That single rule is what lets :func:`~genetics.run.bundle.read_bundle`
accept any bundle at or below this version, which matters more than it looks. Adding a key
bumps the version; M5, M8 and M9 all add payload; and a bundle is immutable, so there is no
in-place migration even in principle. A gate that demanded equality would therefore have
orphaned every run a user had already saved, permanently, at the first bump. Under the
additive rule an old bundle carries everything a newer reader requires, and carries nothing
a newer reader does not recognise -- so nothing has to be relaxed to read it. A key whose
meaning changes gets a *new name* rather than a new interpretation.

Two mechanisms enforce the bump, and it is worth being exact about which does what,
because the first claims less than it looks like it does.

:func:`~genetics.run.bundle.read_bundle` rejects unknown keys at the top level of the
manifest, of the cards file, and of each card -- not inside ``provenance``, ``match`` or
``confidence``. That is deliberate: a bundle from a *newer* engine is refused at the version
gate before any key is examined, so recursive strictness would buy almost nothing on read
while requiring the reader to carry a full nested schema -- the brittleness this format is
explicitly designed against (see the module docstring on why reading returns strings rather
than enums).

What actually forces the bump is ``test_bundle.py``, which pins the payload's whole nested
key structure. That is the right home for it: the job is to stop *this* project's next
commit from adding a field silently, and that is a developer-facing check, not a
data-facing one.
"""

EVIDENCE_FORMAT_VERSION: Final[int] = 2
"""The first format version whose cards carry ``evidence``.

Named rather than written as a bare ``2`` at the one place that checks it, because the
dashboard has to tell two different absences apart -- a card with no evidence, and a bundle
saved before evidence was recorded -- and a literal in the display layer is the second name
for a format fact that this project has already been bitten by three times.
"""

MANIFEST_NAME: Final[str] = "manifest.json"
"""Provenance and digests. The one file here with no genotype in it, and therefore the one
that may be pasted into a bug report -- which is why it is scanned before it is written."""

QC_NAME: Final[str] = "qc.run.json"
CARDS_NAME: Final[str] = "cards.run.json"
ANCESTRY_NAME: Final[str] = "ancestry.run.json"
CLINVAR_NAME: Final[str] = "clinvar.run.json"
IMPUTATION_NAME: Final[str] = "imputation.run.json"
IMPUTATION_PROVENANCE_NAME: Final[str] = imputation_snapshot.PROVENANCE_NAME
PGS_NAME: Final[str] = "pgs.run.json"
PGS_FORMAT_VERSION: Final[int] = 17
PGX_NAME: Final[str] = "pgx.run.json"
PGX_FORMAT_VERSION: Final[int] = 19
HLA_NAME: Final[str] = "hla.run.json"
HLA_FORMAT_VERSION: Final[int] = 21
"""The genotype-derived payload files, named to land on ``.gitignore``'s existing
``*.run.json`` rule. The ancestry file holds PCA coordinates and haplogroups, which AGENTS.md
1.1 names as genotype-derived in so many words.

A bundle is written outside the repository and an in-repo destination is refused outright,
so this is the third line of defence, not the first. It costs one suffix and it covers the
case those two miss: a bundle copied into the checkout by hand. ``test_bundle.py`` asserts
the suffix and the presence of the rule together, because a rename here would silently
drop the coverage and nothing else would notice.
"""

HLA_SELECTION_FORMAT_VERSION: Final[int] = 22
"""The first format whose HLA record is sample schema 2: classifier selection and per-locus
ceilings. :data:`HLA_FORMAT_VERSION` (21) holds schema 1 only."""

HLA_CARD_FORMAT_VERSION: Final[int] = 23
"""The first format that may hold HLA-linked cards (M11.4)."""

CARRIER_FORMAT_VERSION: Final[int] = 24
"""The first format that may hold a carrier record (M11.5)."""

SCORE_FILES_FORMAT_VERSION: Final[int] = 25
"""The first format whose score records are per-card gzip files indexed by schema-2
:data:`PGS_NAME`; formats 17-24 hold them inline in schema 1."""

GUIDELINE_REFERENCE_FORMAT_VERSION: Final[int] = 26
"""The first format saving guideline results by reference to :data:`PGX_NAME`."""

CARRIER_SCOPE_FORMAT_VERSION: Final[int] = 27
"""The first format that may hold the carrier-screening scope card (M11.6)."""

REPRODUCTIVE_POLYGENIC_FORMAT_VERSION: Final[int] = 28
"""The first format that may hold a polygenic card in the reproductive section (M11.7)."""

ANCESTRY_POSITIONS_FORMAT_VERSION: Final[int] = 29
"""The first format whose ancestry record holds reference positions (M14.2)."""

INCOMING_PREFIX: Final[str] = ".incoming-"
"""Marks a bundle still being written. Dot-prefixed so listing (M4.2) can skip it by
shape rather than by remembering to, and so a killed process leaves something visibly
unfinished rather than a run id with half a payload under it."""

PAYLOAD_FILES: Final[tuple[str, ...]] = (
    QC_NAME,
    CARDS_NAME,
    ANCESTRY_NAME,
    CLINVAR_NAME,
    IMPUTATION_NAME,
    IMPUTATION_PROVENANCE_NAME,
    PGS_NAME,
    PGX_NAME,
    HLA_NAME,
)
"""Every payload file this format version writes, and so every file a bundle may hold.

Which of them a bundle *must* record depends on the version it was written at -- see
:func:`required_payload_files`."""

ANCESTRY_FORMAT_VERSION: Final[int] = 3
"""The first format version whose bundles carry :data:`ANCESTRY_NAME`. Named for the reason
:data:`EVIDENCE_FORMAT_VERSION` is."""

_PAYLOAD_SINCE: Final[Mapping[str, int]] = {
    QC_NAME: 1,
    CARDS_NAME: 1,
    ANCESTRY_NAME: ANCESTRY_FORMAT_VERSION,
    CLINVAR_NAME: 7,
    IMPUTATION_NAME: 14,
    IMPUTATION_PROVENANCE_NAME: 16,
    PGS_NAME: PGS_FORMAT_VERSION,
    PGX_NAME: PGX_FORMAT_VERSION,
    HLA_NAME: HLA_FORMAT_VERSION,
}


def required_payload_files(format_version: int) -> tuple[str, ...]:
    """The payload files a bundle of ``format_version`` must record a digest for.

    Public because M4.2's listing has to require exactly the same set. When it did not, a
    manifest with no ``files`` key at all listed as ``readable`` while ``read_bundle`` refused
    it -- the listing/read divergence the store's own docstring sets out to prevent. Keyed by
    version since M5.8 added a file: requiring it of every bundle would have made every run
    saved before it unreadable, which the additive contract exists to prevent.
    """
    return tuple(name for name in PAYLOAD_FILES if _PAYLOAD_SINCE[name] <= format_version)


CARD_KEYS: Final[frozenset[str]] = frozenset(
    {
        "card_id",
        "section",
        "kind",
        "title",
        "gene",
        "status",
        "summary",
        "detail",
        "impossibility_reason",
        "variant",
        "match",
        "confidence",
        "evidence",
        "observation",
        "frequencies",
        "confidence_frequency",
        "citations",
        "authored_caveats",
        "computed_caveats",
        "computation",
        "multi_marker",
        "risk_context",
        "imputation_mode",
        "ancestry_comparison",
        "carrier",
    }
)

MANIFEST_KEYS: Final[frozenset[str]] = frozenset(
    {"format_version", "run_id", "created_at", "provenance", "files", "counts"}
)

ANCESTRY_KEYS: Final[frozenset[str]] = frozenset({"population", "mt", "y", "ancient"})


class BundleError(ValueError):
    """Raised for any structural problem writing or reading a bundle."""


class BundleVersionError(BundleError):
    """Raised for a bundle whose format version this code does not implement.

    Separate from :class:`BundleError` because it is the one failure with an obvious
    remedy -- use the version of the tool that wrote it -- and M4.2 requires it to be
    distinguishable from corruption.
    """


class BundleIntegrityError(BundleError):
    """Raised when a payload file's digest does not match the manifest."""


# ---------------------------------------------------------------------------
# Serialisation & low-level helpers
# ---------------------------------------------------------------------------


def _render(payload: Mapping[str, Any]) -> str:
    """Deterministic JSON: same inputs, same bytes, on every platform.

    Determinism is not cosmetic here -- the manifest records a digest of each payload
    file, so two runs that differ only in key ordering would produce different digests and
    the integrity check would have nothing stable to say.
    """
    return json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def _write_text(path: Path, text: str) -> None:
    # newline="" so the "\n" written above survives verbatim on Windows. Left to the
    # default, Python would translate them to CRLF, and the digest recorded by the writing
    # machine would then differ from the one a POSIX machine computes over the same
    # bundle copied across -- an integrity failure with no integrity problem behind it.
    with path.open("w", encoding="utf-8", newline="") as handle:
        handle.write(text)


def _digest(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def _require(raw: Mapping[str, Any], key: str, where: str) -> Any:
    if key not in raw:
        raise BundleError(f"{where}: missing required key {key!r}")
    return raw[key]


def _reject_unknown(raw: Mapping[str, Any], allowed: frozenset[str], where: str) -> None:
    unexpected = sorted(set(raw) - allowed)
    if unexpected:
        raise BundleError(
            f"{where}: unexpected key(s) {', '.join(unexpected)}. A bundle written by a "
            "newer engine must declare a higher format_version; silently ignoring a key "
            "here would read part of a record and call it whole. Note this check is "
            "top-level only -- see BUNDLE_FORMAT_VERSION for which mechanism covers "
            "nested keys, and why it is not this one."
        )


def _mapping(raw: Any, where: str) -> Mapping[str, Any]:
    if not isinstance(raw, Mapping):
        raise BundleError(f"{where}: expected an object, got {type(raw).__name__}")
    return raw


def _load_json(path: Path) -> Mapping[str, Any]:
    if not path.is_file():
        raise BundleError(f"{path.name} is missing from {path.parent}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeDecodeError) as exc:
        # Mapping only JSONDecodeError left the two most likely corruption routes escaping
        # as something other than a BundleError: mangled bytes raise UnicodeDecodeError from
        # read_text, an unreadable file raises OSError. The manifest is read *before* any
        # digest check, so this is on the common path, and M4.2's CLI will be catching
        # BundleError -- it would have crashed rather than reported damage.
        raise BundleError(f"{path}: could not be read as JSON -- {exc}") from None
    return _mapping(raw, path.name)


def payload_name(raw: Any, where: str) -> str:
    """A name recorded in ``manifest.files``, checked to be a plain filename.

    ``manifest["files"]`` maps a name to a digest, and the reader turns each into
    ``directory / name``. The writer only ever puts plain filenames there, but the reader is
    reading a file it did not write -- so an edited manifest naming ``../something`` would
    have sent it to stat, and then to *hash*, a file outside the bundle, and report the
    result as this bundle's integrity. Tampering is outside the threat model (see the module
    docstring) and this is not a hole in it; the point is narrower and duller. A manifest
    naming a file somewhere else is a damaged manifest, and saying so is more useful than a
    digest mismatch against a file the user never associated with this run.

    Same conclusion as :func:`check_run_id` and as M2.5's archive extractor, checked the same
    way: on the outcome, not by enumerating the forms a path can take.
    """
    text = str(raw)
    if not text or text in {".", ".."} or text != Path(text).name:
        raise BundleError(
            f"{where}: {text!r} is not a plain filename. A bundle records files that sit "
            "beside its manifest, so a name resolving anywhere else is a damaged manifest."
        )
    return text


def read_manifest(directory: Path) -> Mapping[str, Any]:
    """Load ``manifest.json`` alone, with damage reported as :class:`BundleError`.

    Split out for M4.2's listing, which must describe a whole directory of bundles without
    reading -- or digesting -- any payload. Sharing the loader rather than reimplementing
    it is what keeps "this bundle is damaged" meaning the same thing in a listing as it
    does in a read: the review that widened the caught exception set here would otherwise
    have had to be repeated, and would have been missed.
    """
    return _load_json(directory / MANIFEST_NAME)


def citation_payload(citation: Citation) -> dict[str, Any]:
    return {
        "type": citation.type.value,
        "id": citation.id,
        "title": citation.title,
        "database": citation.database,
        "note": citation.note,
    }


def _evidence_payload(card: Card) -> dict[str, Any] | None:
    """The published claim behind a card: what was measured, in whom, and how large.

    Separate from ``confidence`` even though the two overlap, and the overlap is the reason
    rather than an oversight. ``confidence.inputs`` records the *scored* form of these --
    ``effect_measure``, ``effect_value``, ``evidence_tier``, ``replication`` -- because that
    is what produced the tier, and a tier without its inputs is the unaccountable number
    AGENTS.md 6 forbids. What it deliberately drops is everything that does not affect a
    score: units, the confidence interval, the sample size, the study population, and the
    ``context`` sentence that says what the number is a proportion *of*.

    Those are exactly the fields AGENTS.md 0.1B requires a sensitive card to state, so a
    display built on ``confidence.inputs`` alone would have been precise about the arithmetic
    and vague about the finding. Recorded here in full, and recorded even for a card that did
    not match: ``confidence`` is ``None`` for every one of those, and a reader looking at
    "this marker is not on your array" is still owed the claim they are being told nothing
    about.

    ``None`` only when the card has no evidence at all, which is an impossibility card
    (AGENTS.md 3.2) -- whose claim is about the assay rather than about a population, and
    which the schema already forbids from carrying evidence or citations.
    """
    return evidence_payload(card.evidence)


def evidence_payload(evidence: Evidence | None) -> dict[str, Any] | None:
    """One evidence block in saved form; :meth:`Evidence.parse` reads it back unchanged."""
    if evidence is None:
        return None
    effect = evidence.effect
    return {
        "tier": evidence.tier.value,
        "replication": evidence.replication.value,
        "sample_size": evidence.sample_size,
        "ancestry": [population.value for population in evidence.ancestry],
        "within_family_attenuation": evidence.within_family_attenuation,
        "effect": {
            "measure": effect.measure.value,
            "value": effect.value,
            "units": effect.units,
            "ci_low": effect.ci_low,
            "ci_high": effect.ci_high,
            "context": effect.context,
        },
    }


def _card_payload(assembled: AssembledCard) -> dict[str, Any]:
    card = assembled.card
    match = assembled.match
    variant = (
        card.match.variant if card.match is not None and len(card.match.variants) == 1 else None
    )
    return {
        "card_id": assembled.card_id,
        "section": assembled.section.value,
        "kind": assembled.kind.value,
        "title": assembled.title,
        "gene": card.gene,
        "status": assembled.status.value,
        "summary": assembled.summary,
        "detail": assembled.detail,
        "impossibility_reason": card.impossibility_reason,
        "variant": None
        if variant is None
        else {
            "rsid": variant.rsid,
            "chrom": variant.key.chrom.value,
            "pos_grch37": variant.key.pos_grch37,
            "alleles": list(variant.key.alleles),
        },
        "match": {
            "reason": match.reason,
            "genotype": match.genotype,
            "observed_genotype": match.observed_genotype,
            "observed_rsid": match.observed_rsid,
            "call_status": None if match.call_status is None else match.call_status.value,
            "strand": match.strand.value,
            "outcome_name": match.outcome_name,
            "candidate_outcomes": list(match.candidate_outcomes),
        },
        "confidence": None
        if assembled.confidence is None
        else _confidence_payload(assembled.confidence),
        "evidence": _evidence_payload(card),
        # Recorded separately from `confidence` because `confidence` is None for every card
        # that did not match, and these three are facts about the *observation* rather than
        # about the finding. Without them a saved run cannot say whether an absent result
        # was a marker the array never carried or an imputation that was attempted and
        # failed -- a distinction that does not exist yet and becomes load-bearing at M8.
        # Added now because at format version 1, with no bundle yet saved anywhere, it is
        # free; after M5 it costs a version bump.
        "observation": None
        if assembled.observation is None
        else observation_payload(assembled.observation),
        "frequencies": [_frequency_payload(f) for f in assembled.frequencies],
        "confidence_frequency": None
        if assembled.confidence_frequency is None
        else _frequency_payload(assembled.confidence_frequency),
        "citations": [citation_payload(c) for c in assembled.citations],
        "authored_caveats": list(assembled.authored_caveats),
        "computed_caveats": list(assembled.computed_caveats),
        "computation": assembled.computation,
        "multi_marker": assembled.multi_marker,
        "risk_context": assembled.risk_context,
        "imputation_mode": assembled.imputation_mode,
        "ancestry_comparison": assembled.ancestry_comparison,
        "carrier": None if assembled.carrier is None else dict(assembled.carrier),
    }


# ---------------------------------------------------------------------------
# Provenance
# ---------------------------------------------------------------------------


def knowledge_provenance(pack: KnowledgePack) -> dict[str, Any]:
    """Identify the knowledge pack by content, not by a version somebody maintains.

    There is no ``knowledge/VERSION`` file and there should not be: a hand-written version
    is a second name for the corpus, and M0.4 recorded what happens to two names for one
    thing. A digest over the card files is derived, cannot drift, and answers the question
    a reader of an old bundle actually has -- was this the same pack I have now?
    """
    files = {
        path.relative_to(pack.source_dir).as_posix(): _digest(path)
        for path in sorted(pack.source_dir.rglob("*.yaml"))
    }
    if pack.cards and not files:
        # `rglob` on a missing directory returns nothing rather than raising, so this would
        # otherwise emit a *well-formed* digest of the empty set beside a truthful
        # card_count -- and two bundles from two different packs would then agree on the
        # one field whose whole job is answering "was this the same pack I have now?".
        # Reachable whenever the pack was loaded from a temp directory or a wheel path that
        # is gone by save time. A digest that can only mean one thing is not a digest.
        raise BundleError(
            f"knowledge pack at {pack.source_dir} holds {len(pack.cards)} card(s) in memory "
            "but no card files on disk, so its provenance digest would describe nothing. "
            "Save the run from a checkout where the pack is still readable."
        )
    rolled = hashlib.sha256()
    for name, digest in sorted(files.items()):
        rolled.update(name.encode("utf-8"))
        rolled.update(digest.encode("ascii"))
    return {
        "card_schema_version": CARD_SCHEMA_VERSION,
        "card_count": len(pack.cards),
        "digest": rolled.hexdigest(),
        "files": files,
    }


def _reference_provenance(lock_path: Path) -> dict[str, Any]:
    """Every reference release the run could have used, or an explicit statement of none.

    Absence is recorded rather than omitted. "No references were fetched" and "this
    bundle predates reference recording" are different facts about a saved run, and only
    one of them means the results are missing a frequency gate.
    """
    if not lock_path.is_file():
        return {
            "present": False,
            "reason": "no manifest.lock at save time; no references had been fetched",
            "sources": {},
        }
    try:
        lock = refs_lock.read(lock_path)
    except (refs_lock.LockError, OSError, UnicodeDecodeError) as exc:
        # Catching LockError alone made the graceful degradation this function is built for
        # conditional on the *kind* of unreadable: a corrupt or binary lock raises
        # UnicodeDecodeError from read_text and an unreadable one raises OSError, neither of
        # which is a LockError. Both would have propagated out of write_bundle and thrown
        # away a completed analysis over a file the run did not depend on.
        return {
            "present": False,
            "reason": f"manifest.lock could not be read: {exc}",
            "sources": {},
        }
    return {
        "present": True,
        "reason": None,
        "sources": {
            name: {"version": source.version, "license": source.license_id}
            for name, source in sorted(lock.sources.items())
        },
    }


def _tool_provenance(tools_root: Path) -> dict[str, Any]:
    """What the installer recorded, read rather than re-probed.

    Re-running each binary's ``--version`` at save time would report what is installed
    *now*, which is not necessarily what the run used, and would spend seconds of
    subprocess time to say something less true.
    """
    state = refs_tools.read_state(tools_root)
    return {
        tool_id: {
            "version": entry.get("version"),
            "reported_version": entry.get("reported_version"),
            "sha256": entry.get("sha256"),
        }
        for tool_id, entry in sorted(state.tools.items())
    }


# ---------------------------------------------------------------------------
# Reading types & run-id checks
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StoredCard(NoGenotypeRepr):
    """One card as a bundle recorded it. Holds a genotype, so it never prints itself.

    Enum-shaped fields are ``str``, deliberately -- see the module docstring. The nested
    ``match``, ``confidence`` and ``variant`` blocks stay as mappings rather than being
    re-typed into dataclasses that mirror the engine's: a bundle read is a read of what
    another version wrote, and every dataclass this reader insists on is another way for
    an old bundle to fail with a shape error instead of a version error.
    """

    _repr_fields: ClassVar[tuple[str, ...]] = ("card_id", "section", "status")

    card_id: str
    section: str
    kind: str
    title: str
    status: str
    summary: str
    detail: str
    gene: str | None
    impossibility_reason: str | None
    confidence_tier: str | None
    """Promoted out of the ``confidence`` block because M4.6 puts it on the card face and
    M4.7 sorts by it. A renderer digging three levels down for the one field it always
    needs is a renderer that will cache it wrong."""

    variant: Mapping[str, Any] | None
    match: Mapping[str, Any]
    confidence: Mapping[str, Any] | None
    evidence: Mapping[str, Any] | None
    """The published claim: effect, sample size, study population, replication.

    ``None`` for an impossibility card, and ``None`` for **every card in a format-version 1
    bundle**, which is not the same thing and is why the dashboard distinguishes them by
    ``format_version`` rather than by this field being empty. See :func:`_evidence_payload`.
    """

    observation: Mapping[str, Any] | None
    """How the call entered the engine. Present even when ``confidence`` is not, which is
    every card that did not match -- see ``_card_payload`` for why the two are separate."""

    frequencies: tuple[Mapping[str, Any], ...]
    confidence_frequency: Mapping[str, Any] | None
    citations: tuple[Mapping[str, Any], ...]
    authored_caveats: tuple[str, ...]
    computed_caveats: tuple[str, ...]
    computation: Mapping[str, Any] | None = None
    multi_marker: Mapping[str, Any] | None = None
    risk_context: str | None = None
    imputation_mode: str | None = None
    ancestry_comparison: Mapping[str, Any] | None = None
    carrier: Mapping[str, Any] | None = None
    """A carrier card's frozen declaration and derived state (format 24+); otherwise None."""


@dataclass(frozen=True)
class RunBundle(NoGenotypeRepr):
    """A bundle read back from disk."""

    _repr_fields: ClassVar[tuple[str, ...]] = ("run_id", "format_version", "card_count")

    path: Path
    run_id: str
    format_version: int
    created_at: str
    provenance: Mapping[str, Any]
    qc: Mapping[str, Any]
    cards: tuple[StoredCard, ...]
    ancestry: Mapping[str, Any] | None = None
    """The ancestry stage's record (M5.8), or ``None`` for a bundle older than
    :data:`ANCESTRY_FORMAT_VERSION` -- "not recorded", never "not run". A bundle that recorded
    the stage not running says so inside the mapping, with a reason."""
    clinvar: Mapping[str, Any] | None = None
    """Reference lookup snapshot; None means not recorded by a pre-v7 writer."""
    imputation: Mapping[str, Any] | None = None
    imputation_provenance: Mapping[str, Any] | None = None
    polygenic: Mapping[str, Mapping[str, Any]] | None = None
    """Private score records by polygenic card id (format 17+); None when not recorded.

    From format 25 a :class:`ScoreRecords`, which parses a fresh copy of a record on every
    access: read one at a time, never all at once."""
    hla: Mapping[str, Any] | None = None
    pgx: Mapping[str, Any] | None = None
    """Frozen PGx sample-call schema 1; None for pre-format-19 runs."""

    def iter_dosages(self) -> Iterator[DosageRecord]:
        """Stream validated native full dosages from this bundle, without a stage cache."""
        yield from imputation_snapshot.iter_saved(self.path, self.imputation_provenance)

    @property
    def card_count(self) -> int:
        return len(self.cards)


def new_run_id(now: datetime | None = None) -> str:
    """A sortable, unique, non-identifying run id.

    Timestamp plus random suffix rather than a digest of the input file. A digest would be
    stable across runs, which sounds useful until it is a persistent pseudonymous
    identifier for one person's genome sitting in every directory listing and log line --
    genotype-derived (AGENTS.md 1.1) in the one place a bundle's contents are not.
    """
    stamp = (now or datetime.now(UTC)).astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    return f"{stamp}-{secrets.token_hex(4)}"


def check_run_id(identifier: str) -> None:
    """Refuse any run id that is not a plain directory name.

    Public because M4.2's store reads and *deletes* by run id, and a deletion that
    validated its target by a second, similar-looking rule would be the two-names-for-one-
    thing failure this project has now hit three times. One check, one caller-visible name.

    Written as a *structural* check rather than a blacklist of separators, because the
    blacklist it replaces was wrong in a way only Windows shows. ``root / "D:elsewhere"``
    discards ``root`` entirely and yields a path on another drive -- and that string
    contains neither ``/`` nor ``\\``, so the character test waved it through. Nothing
    escaped in practice: the staging directory is built from ``INCOMING_PREFIX +
    identifier``, and the prefix neutralises the drive-relative form, so the write died on
    ``mkdir`` with a confusing OS error instead. But ``destination`` and ``staging`` were
    by then pointing at different places, and ``destination.exists()`` had already been
    asked about a path outside the runs root.

    So the check is on the *outcome*: a run id must be exactly its own basename, which is
    the same thing M2.5's archive extractor concluded about member names after enumerating
    zip-slip forms. ``.`` and ``..`` need naming explicitly -- ``Path("..").name`` is
    ``".."``, so they pass the basename test while denoting a directory that is not one.

    The basename is taken under *both* path flavours rather than the host's. ``Path`` is
    ``PosixPath`` on Linux, where ``a\\b`` and ``D:elsewhere`` are ordinary filenames that
    are already their own basename -- so the rule this function exists to state changed
    meaning depending on which OS asked, and the ids the docstring above calls refused were
    accepted on the Linux half of CI. A runs directory is meant to be movable between the
    two, so the answer has to be the same on both: refuse what either flavour reads as
    more than a name.
    """
    if not identifier or identifier != identifier.strip():
        raise BundleError(f"invalid run id {identifier!r}: must be a non-blank name")
    if identifier.startswith("."):
        # Any leading dot, not just INCOMING_PREFIX. The prefix is dot-led precisely so
        # M4.2 can skip staging directories *by shape*, which means a run legitimately
        # named ".draft" would be written successfully and then be invisible to listing --
        # no error at write time, and a bundle nobody can find. Refusing the whole shape
        # keeps the listing rule and the naming rule from disagreeing.
        raise BundleError(
            f"invalid run id {identifier!r}: a leading '.' marks a directory that listing "
            f"skips ({INCOMING_PREFIX!r} marks a bundle still being written), so a run "
            "named that way would be written and then never found"
        )
    is_plain_name = all(
        identifier == flavour(identifier).name for flavour in (PurePosixPath, PureWindowsPath)
    )
    if identifier in {".", ".."} or not is_plain_name:
        raise BundleError(
            f"invalid run id {identifier!r}: a run id is a single directory name, not a "
            "path. Separators, drive letters and '..' are refused rather than normalised."
        )


def resolve_runs_root(runs_root: Path | None) -> Path:
    """The runs directory, resolved and proved to be outside the checkout.

    Public for the same reason as :func:`check_run_id`: M4.2 lists, reads and deletes under
    this root, and every one of those must agree with the writer about where it is. A
    second resolver would be a second answer.
    """
    root = (runs_root or runs_dir()).resolve()
    if is_inside_repo(root):
        raise UnsafeDataDirError(
            f"refusing to write a run bundle inside the repository ({root}). A bundle "
            "contains per-card genotype evidence and is raw DNA (AGENTS.md 1.1); .gitignore "
            "covers the paths we declare, not an arbitrary in-repo directory. Write it "
            "under the user data directory, or set GENETICS_DATA_DIR to somewhere outside "
            "the checkout."
        )
    return root
