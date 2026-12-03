"""Card-level dashboard view models and safe bundle-reading helpers.

Extracted from :mod:`genetics.web.views` so card detail rendering, formatting, and
URL-encoding primitives live apart from the grid arrangement and page shell.

Templates receive plain frozen dataclasses built with ``.get`` so a saved run from an
older or newer engine renders without raising on missing keys or unknown enum values.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, ClassVar
from urllib.parse import quote

from markupsafe import Markup, escape

from genetics.engine import sections
from genetics.engine.cards import EffectMeasure, EvidenceTier, Replication
from genetics.engine.citations import citation_url
from genetics.engine.confidence import ConfidenceTier
from genetics.engine.sections import Section
from genetics.privacy import NoGenotypeRepr
from genetics.run import guide, reads
from genetics.run.bundle import EVIDENCE_FORMAT_VERSION as _EVIDENCE_FORMAT_VERSION
from genetics.run.bundle import RunBundle, StoredCard
from genetics.run.explain import explain_confidence
from genetics.web.polygenic import PolygenicView

MATCHED = "matched"
"""The one match status this module compares against, as the *string* a bundle stores.

Not ``MatchStatus.MATCHED``: a stored card's ``status`` is a string by design, and coercing
it back into the enum here would make a bundle written by a newer engine -- with a status
this version has never heard of -- raise on a page whose job is to display it.
"""


def run_path(run_id: str | None) -> str:
    """The dashboard URL for a run, with the id encoded as a single path segment.

    **Every link this app builds goes through here**, rather than each template writing
    ``"/runs/" ~ id``. Concatenating was wrong in a way only a hostile id shows: a run id is
    a *directory name on disk*, and ``list_runs`` reports whatever it finds rather than only
    the names ``check_run_id`` would have written -- so ``/runs/evil%3Fgroup=tier`` produced
    nav links reading ``/runs/evil?group=tier#section-ancestry``, a query string injected
    into every link on the page from a value the reader never chose. The same string in a
    card id, with a ``#`` in it, silently truncates the URL and makes the card unopenable.

    Neither is an escape -- Jinja's autoescaping keeps it inside the attribute -- but both
    are a URL built from unvalidated content, which is the habit ``runselector`` in app.js
    was already written against ("the id here came out of a ``<select>`` in a document, not
    out of the store"). One function means it cannot be forgotten in the next template.

    ``safe=""`` because a run id is one segment: a ``/`` in it must not become a path
    separator that resolves somewhere else.
    """
    return "/" if not run_id else f"/runs/{quote(run_id, safe='')}"


def card_path(run_id: str | None, card_id: str) -> str:
    """The URL for one card. See :func:`run_path` for why this is not string concatenation."""
    base = run_path(run_id)
    return f"{base}/cards/{quote(card_id, safe='')}"


def _get(mapping: Mapping[str, Any] | None, *path: str) -> Any:
    """Walk nested keys, returning ``None`` the moment one is missing or not a mapping."""
    current: Any = mapping
    for key in path:
        if not isinstance(current, Mapping):
            return None
        current = current.get(key)
    return current


dig = _get
"""The same walk, for templates reading a saved record (the QC page, M14.5)."""


def domid(address: str) -> str:
    """An ``id`` attribute for the element showing ``address`` (M14.7).

    A card face names its own badge with ``aria-describedby``, so it needs an id, and a card
    id is authored text: it may hold a space or a quote, which an id may not (the card's URL
    encodes it for the same reason, see :func:`run_path`). A digest of the address is one
    token, the same on every render, and different for every card a page shows.
    """
    return "c" + hashlib.sha256(address.encode("utf-8")).hexdigest()[:16]


_CODE_SPAN = re.compile(r"`([^`]+)`")


def codespans(text: str) -> Markup:
    """``text`` escaped, with each `backticked` span shown as ``<code>`` (M14.7).

    For a sentence the engine wrote for a terminal, such as the search page's refusal: the
    backticks there mark an example to type, and on a page they were shown, and read aloud,
    as punctuation. The words are unchanged; only their markup is.
    """
    escaped = str(escape(text))
    return Markup(_CODE_SPAN.sub(r"<code>\1</code>", escaped))


def _number(value: Any) -> float | None:
    """A finite number, or ``None``.

    Three rejections, and the third is the one that was missing. Booleans, because ``True``
    is not a call rate. Non-numerics, because a bundle is a file another version wrote. And
    **non-finite floats**: ``json.loads`` accepts bare ``NaN`` and ``Infinity`` by default
    and ``_load_json`` does not restrict it, so a QC payload carrying ``NaN`` rendered as
    ``nan%`` in the banner -- the exact shape this function's docstring already claimed to
    catch.
    """
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _count(value: Any) -> int | None:
    """A whole-number count, or ``None``.

    ``call_rate`` went through :func:`_number` from the start and the counts did not, which
    is the asymmetry that mattered: ``markers_display`` formats with ``:,``, and that raises
    ``ValueError`` on a string. A ``qc.run.json`` written by another engine -- the case this
    module exists to render -- took the whole dashboard down with a 500 instead of showing
    a dash.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _warnings(raw: Any) -> tuple[str, ...]:
    """QC's warning list, or empty.

    ``str`` is excluded explicitly because it is a ``Sequence``: the obvious isinstance
    check turns a warnings field of ``"oops"`` into four warnings reading o, o, p, s. Items
    are coerced with ``str`` rather than trusted, since a mapping in that list would render
    as a Python repr on the page.
    """
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return ()
    return tuple(str(item) for item in raw)


# ---------------------------------------------------------------------------
# Cards (roadmap M4.6)
# ---------------------------------------------------------------------------


_TIER_LABELS: Mapping[str, str] = guide.TIER_LABELS
"""Display text per tier, keyed by the *stored string*. Defined in :mod:`genetics.run.guide`
since M14.3, so that ``genetics cards guide`` prints the words the badges show.

Keyed by string rather than by :class:`ConfidenceTier` for the reason :data:`MATCHED` gives:
a bundle written by a newer engine may carry a tier this version has never heard of, and
``ConfidenceTier(value)`` on the display path would raise on the page whose job is to show
it. An unrecognised tier is labelled from its own text and sorted after the known ones --
visible, marked, and not pretending to be one of ours.

``tests/web/test_views.py`` asserts this covers every member, so adding a tier forces a
decision about how it reads rather than defaulting to a raw slug on a card face.
"""

_TIER_BLURBS: Mapping[str, str] = guide.TIER_BLURBS

TIER_ORDER: tuple[str, ...] = tuple(tier.value for tier in ConfidenceTier)
"""Strongest first. :class:`ConfidenceTier` is declared in that order and its ``rank`` agrees."""

_UNKNOWN_TIER_RANK: int = len(TIER_ORDER)
_NO_TIER_RANK: int = len(TIER_ORDER) + 1

NO_TIER: str = guide.NO_TIER
"""The group key and URL value for a card with no tier, which is every card that did not match.

A real string rather than ``None`` because it is a group heading, a query parameter and a
CSS class at once, and threading ``None`` through those three ends with the word ``None``
printed on the page. Asserted not to collide with any :class:`ConfidenceTier` member.
"""

_STATUS_LABELS: Mapping[str, str] = reads.STATUS_LABELS
"""Short display text per match status. Same string-keyed rule as :data:`_TIER_LABELS`.

These are *labels*, not explanations. The explanation is already on the card: for every
status but ``matched`` the engine writes ``match.reason`` into the summary, and those
sentences separate absent from no-call from conflict far better than a badge can. Kept in
:mod:`genetics.run.reads` since M14.1, because an empty section's sentence counts statuses
by these labels and ``runs show --section`` prints that sentence too.
"""

_EVIDENCE_TIER_LABELS: Mapping[str, str] = {
    EvidenceTier.CLINICAL_GUIDELINE.value: "Clinical guideline",
    EvidenceTier.EXPERT_CURATED.value: "Expert curated",
    EvidenceTier.FUNCTIONAL.value: "Functional",
    EvidenceTier.COHORT.value: "Prospective cohort",
    EvidenceTier.GWAS.value: "GWAS",
    EvidenceTier.CANDIDATE_GENE.value: "Candidate gene",
    EvidenceTier.ANECDOTAL.value: "Anecdotal",
}
"""Evidence tiers as a reader should see them.

A table rather than ``value.capitalize()``, which is what this was first, and which printed
``Gwas`` -- a real acronym mangled into something that reads as a typo on a page whose whole
argument is that it states things precisely. The same reason applies to ``Meta analysis``
below, which needs a hyphen it will never get from a string method.
"""

_REPLICATION_LABELS: Mapping[str, str] = {
    Replication.META_ANALYSIS.value: "Meta-analysis",
    Replication.INDEPENDENT.value: "Independent replication",
    Replication.SAME_COHORT.value: "Same cohort only",
    Replication.NONE.value: "Not replicated",
    Replication.CONFLICTING.value: "Conflicting literature",
}

_MEASURE_LABELS: Mapping[str, str] = {
    EffectMeasure.ODDS_RATIO.value: "Odds ratio",
    EffectMeasure.HAZARD_RATIO.value: "Hazard ratio",
    EffectMeasure.RISK_RATIO.value: "Risk ratio",
    EffectMeasure.BETA.value: "Beta",
    EffectMeasure.MEAN_DIFFERENCE.value: "Mean difference",
    EffectMeasure.PERCENT_VARIANCE_EXPLAINED.value: "Variance explained",
    EffectMeasure.PENETRANCE.value: "Penetrance",
    EffectMeasure.PROPORTION.value: "Proportion",
}

RELATIVE_MEASURES: frozenset[str] = frozenset(
    {
        EffectMeasure.ODDS_RATIO.value,
        EffectMeasure.HAZARD_RATIO.value,
        EffectMeasure.RISK_RATIO.value,
    }
)
"""Measures that are a multiple of something else, and so mean nothing on their own.

AGENTS.md §0.1B requires the **absolute** risk and not only the relative one, and no ratio
becomes an absolute risk without the base rate of the outcome. Nothing records that base
rate -- it is missing from the card schema, not merely from the bundle, see
``BUNDLE_FORMAT_VERSION`` -- so the detail view says which of the two quantities it is
holding rather than letting ``1.4`` read as a probability.
"""

ABSOLUTE_MEASURES: frozenset[str] = frozenset(
    {EffectMeasure.PENETRANCE.value, EffectMeasure.PROPORTION.value}
)
"""Measures that already are a rate. These need no base rate; they are one."""


def _text(value: Any) -> str | None:
    """A non-blank string, or ``None``.

    Containers are rejected rather than stringified: a mapping where a title was expected
    would otherwise render as a Python repr on the page, which is :func:`_warnings`'
    finding one layer down.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Mapping) or (isinstance(value, Sequence) and not isinstance(value, str)):
        return None
    text = str(value).strip()
    return text or None


def _strings(raw: Any) -> tuple[str, ...]:
    """A list of non-blank strings, or empty. ``str`` excluded for :func:`_warnings`' reason."""
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return ()
    return tuple(text for item in raw if (text := _text(item)) is not None)


def _decimal(value: float) -> str:
    """A number as a reader should see it: four significant figures, no invented zeros."""
    return f"{value:.4g}"


def _percent(value: float) -> str:
    """A frequency as a percentage, with enough places that a rare allele does not round to
    zero -- the one frequency where the exact figure matters most, since rarity is what
    drives the confidence ceiling (AGENTS.md §4.1)."""
    if value >= 0.01 or value <= 0.0:
        return f"{value:.1%}"
    return f"{value:.4%}"


@dataclass(frozen=True)
class CitationLink:
    """One citation, with a resolvable address when this project can build one.

    ``url`` is ``None`` rather than a guess whenever the identifier does not validate or the
    accession names a database :func:`~genetics.engine.citations.citation_url` has no entry
    for. The citation still renders -- identifier, title and note -- because a reference
    nobody can click is still a reference somebody can look up, and dropping it would be the
    silent omission §0.1A rules out.

    **Following one leaves this machine**, which is the only thing on this page that does.
    It carries a published identifier and nothing else: no referrer (the app sends
    ``Referrer-Policy: no-referrer``), no genotype, no run id. That it is outbound at all is
    stated on the page rather than left for someone to notice in a network log -- the same
    label-do-not-hide rule the confidence tiers follow.
    """

    kind: str
    identifier: str
    title: str
    database: str | None
    note: str | None
    url: str | None

    @property
    def label(self) -> str:
        if self.database:
            return f"{self.database}:{self.identifier}"
        return f"{self.kind}:{self.identifier}"

    @classmethod
    def of(cls, raw: Mapping[str, Any]) -> CitationLink:
        kind = _text(raw.get("type")) or "unknown"
        identifier = _text(raw.get("id")) or ""
        database = _text(raw.get("database"))
        return cls(
            kind=kind,
            identifier=identifier,
            title=_text(raw.get("title")) or identifier or "Untitled reference",
            database=database,
            note=_text(raw.get("note")),
            # Re-validated inside `citation_url`, not trusted. A stored citation is whatever
            # some version of this engine wrote, read back without re-parsing -- and for a
            # `url` citation the stored id *is* the href.
            url=citation_url(kind, identifier, database),
        )


@dataclass(frozen=True)
class EffectView:
    """The published effect, as something a reader can check.

    Every field is optional and every one is read with ``.get``: this comes out of a saved
    bundle, and a detail page that raised on a missing key would fail on the run somebody
    most wants to look at.
    """

    measure: str
    value: float | None
    units: str | None
    ci_low: float | None
    ci_high: float | None
    context: str | None

    @property
    def measure_label(self) -> str:
        return _MEASURE_LABELS.get(self.measure, self.measure.replace("_", " ").capitalize())

    @property
    def is_relative(self) -> bool:
        return self.measure in RELATIVE_MEASURES

    @property
    def is_absolute(self) -> bool:
        return self.measure in ABSOLUTE_MEASURES

    @property
    def display(self) -> str:
        """``Odds ratio 1.4 (95% CI 1.25 to 1.57)``, or as much of it as was recorded."""
        if self.value is None:
            return f"{self.measure_label} (no value recorded)"
        text = f"{self.measure_label} {_decimal(self.value)}"
        if self.units:
            text += f" {self.units}"
        if self.ci_low is not None and self.ci_high is not None:
            text += f" (95% CI {_decimal(self.ci_low)} to {_decimal(self.ci_high)})"
        return text

    @classmethod
    def of(cls, raw: Mapping[str, Any]) -> EffectView:
        return cls(
            measure=_text(raw.get("measure")) or "unknown",
            value=_number(raw.get("value")),
            units=_text(raw.get("units")),
            ci_low=_number(raw.get("ci_low")),
            ci_high=_number(raw.get("ci_high")),
            context=_text(raw.get("context")),
        )


@dataclass(frozen=True)
class EvidenceView:
    """What was measured, in whom, and how well replicated."""

    tier: str | None
    replication: str | None
    sample_size: int | None
    populations: tuple[str, ...]
    within_family_attenuation: float | None
    effect: EffectView | None

    @property
    def tier_label(self) -> str | None:
        if self.tier is None:
            return None
        return _EVIDENCE_TIER_LABELS.get(self.tier, self.tier.replace("_", " ").capitalize())

    @property
    def replication_label(self) -> str | None:
        if self.replication is None:
            return None
        return _REPLICATION_LABELS.get(
            self.replication, self.replication.replace("_", " ").capitalize()
        )

    @property
    def sample_size_display(self) -> str | None:
        return None if self.sample_size is None else f"{self.sample_size:,}"

    @property
    def populations_display(self) -> str:
        """The population the estimate came from, spelled out.

        ``UNKNOWN`` is expanded rather than printed as a code: the schema records it because
        an unstated study population is a real and common property of the literature
        (AGENTS.md §4.4), and a reader seeing ``UNKNOWN`` beside ``EUR`` would reasonably
        read it as a population rather than as an absence.
        """
        if not self.populations:
            return "not recorded"
        return ", ".join(
            "not stated by the source" if name == "UNKNOWN" else name for name in self.populations
        )

    @classmethod
    def of(cls, raw: Mapping[str, Any]) -> EvidenceView:
        effect = raw.get("effect")
        return cls(
            tier=_text(raw.get("tier")),
            replication=_text(raw.get("replication")),
            sample_size=_count(raw.get("sample_size")),
            populations=_strings(raw.get("ancestry")),
            within_family_attenuation=_number(raw.get("within_family_attenuation")),
            effect=EffectView.of(effect) if isinstance(effect, Mapping) else None,
        )


@dataclass(frozen=True)
class FrequencyView:
    """One population allele frequency, labelled as what it is.

    Called an **allele** frequency everywhere it appears and never a base rate: how common
    an allele is and how common an outcome is are different quantities, and letting the
    first stand in for the second is exactly the vagueness §0.1B calls a defect rather than
    a kindness.
    """

    allele: str
    frequency: float | None
    population: str | None
    source: str | None

    @property
    def display(self) -> str:
        rate = "not recorded" if self.frequency is None else _percent(self.frequency)
        where = self.population or "unstated population"
        text = f"{self.allele}: {rate} in {where}"
        return f"{text} ({self.source})" if self.source else text

    @classmethod
    def of(cls, raw: Mapping[str, Any]) -> FrequencyView:
        return cls(
            allele=_text(raw.get("allele")) or "?",
            frequency=_number(raw.get("frequency")),
            population=_text(raw.get("population")),
            source=_text(raw.get("source")),
        )


@dataclass(frozen=True)
class VariantView:
    """Where on the genome the card looked.

    Not genotype-derived: a coordinate and the alleles the *card* declares are public facts
    about the variant, which is the distinction AGENTS.md §1.3 draws when it permits an
    agent to search ``rs17822931`` and forbids it to search the reader's call there.
    """

    rsid: str | None
    chrom: str | None
    position: int | None
    alleles: tuple[str, ...]

    @property
    def locus(self) -> str | None:
        if self.chrom is None or self.position is None:
            return None
        return f"chr{self.chrom}:{self.position:,}"

    @classmethod
    def of(cls, raw: Mapping[str, Any]) -> VariantView:
        return cls(
            rsid=_text(raw.get("rsid")),
            chrom=_text(raw.get("chrom")),
            position=_count(raw.get("pos_grch37")),
            alleles=_strings(raw.get("alleles")),
        )


@dataclass(frozen=True)
class CarrierView:
    """A carrier card's condition, what it types and the state its call implies (M11.5).

    The state label is the reader's result and so genotype-bearing, like a card summary;
    it is rendered only in the unscanned face and detail partials.
    """

    state: str | None
    condition: str
    variant: str
    pathogenic_allele: str
    clinvar: int | None
    typed_scope: str

    @property
    def state_label(self) -> str:
        from genetics.engine.carrier import STATE_LABELS

        return STATE_LABELS.get(self.state, "Not determined")

    @property
    def clinvar_url(self) -> str | None:
        if self.clinvar is None:
            return None
        return f"https://www.ncbi.nlm.nih.gov/clinvar/variation/{self.clinvar}/"

    @classmethod
    def of(cls, raw: Mapping[str, Any]) -> CarrierView:
        return cls(
            state=_text(raw.get("state")),
            condition=_text(raw.get("condition")) or "",
            variant=_text(raw.get("variant")) or "",
            pathogenic_allele=_text(raw.get("pathogenic_allele")) or "",
            clinvar=_count(raw.get("clinvar")),
            typed_scope=_text(raw.get("typed_scope")) or "",
        )


@dataclass(frozen=True)
class ScoreRow:
    """One line of the confidence breakdown: what went in, and what it scored.

    The breakdown is shown in full rather than summarised because AGENTS.md §6 forbids a
    card from authoring its confidence, and a computed number with its inputs hidden is the
    same unaccountable figure arriving by a different route. It is also M13.4's requirement
    -- "explain why this card is low confidence" -- answerable from the page.
    """

    label: str
    observed: str
    score: float | None

    @property
    def score_display(self) -> str:
        return "-" if self.score is None else f"{self.score:.2f}"


@dataclass(frozen=True)
class ConfidenceView:
    """The computed tier, its score, and every number behind it."""

    tier: str | None
    score: float | None
    rows: tuple[ScoreRow, ...]
    ppv_estimate: float | None
    ppv_ceiling: float | None
    ppv_applies_to: str | None
    decided: str | None = None
    """What decided the tier: the sentence ``genetics runs card`` prints, from the same
    function (M13.4). ``None`` for one marker of a multi-marker card, whose table is its
    own inputs and whose card states which marker's confidence it took."""

    @property
    def has_ppv(self) -> bool:
        return self.ppv_estimate is not None

    @property
    def ppv_display(self) -> str | None:
        if self.ppv_estimate is None:
            return None
        from genetics.engine.ppv import confirmation_text

        return confirmation_text(self.ppv_estimate, self.ppv_ceiling)

    @property
    def ppv_caution(self) -> str | None:
        """The benchmark sentence for the caution paragraph, unless ``decided`` gave it.

        A rare call's ``decided`` sentence states the rate. The caution below it then keeps
        the scope, the clinical notice and the link, and does not say the rate twice.
        """
        text = self.ppv_display
        return None if text is None or text in (self.decided or "") else text

    @property
    def clinical_notice(self) -> str:
        from genetics.engine.ppv import CLINICAL_NOTICE

        return CLINICAL_NOTICE

    @property
    def ppv_url(self) -> str | None:
        from genetics.engine.ppv import DOI

        return citation_url("doi", DOI) if self.has_ppv else None

    @classmethod
    def of(cls, raw: Mapping[str, Any], decided: str | None = None) -> ConfidenceView:
        inputs = raw.get("inputs")
        inputs = inputs if isinstance(inputs, Mapping) else {}
        ppv = raw.get("empirical_ppv")
        ppv = ppv if isinstance(ppv, Mapping) else {}

        def observed(*keys: str) -> str:
            parts = [text for key in keys if (text := _text(inputs.get(key))) is not None]
            return " ".join(parts) if parts else "not recorded"

        rows = (
            ScoreRow(
                "Evidence tier",
                observed("evidence_tier"),
                _number(inputs.get("evidence_score")),
            ),
            ScoreRow(
                "Effect size",
                observed("effect_measure", "effect_value"),
                _number(inputs.get("effect_score")),
            ),
            ScoreRow(
                "Replication",
                observed("replication"),
                _number(inputs.get("replication_score")),
            ),
            ScoreRow(
                "Population allele frequency",
                observed("population_allele_frequency"),
                _number(inputs.get("frequency_score")),
            ),
            ScoreRow(
                "How the call was made",
                observed("call_source", "imputation_quality"),
                _number(inputs.get("imputation_score")),
            ),
            ScoreRow(
                "Ancestry match to the study",
                observed("ancestry_match"),
                _number(inputs.get("ancestry_score")),
            ),
        )
        return cls(
            tier=_text(raw.get("tier")),
            score=_number(raw.get("score")),
            rows=rows,
            ppv_estimate=_number(ppv.get("estimate")),
            ppv_ceiling=_number(ppv.get("population_frequency_ceiling")),
            ppv_applies_to=_text(ppv.get("applies_to")),
            decided=decided,
        )


@dataclass(frozen=True)
class CardView(NoGenotypeRepr):
    """One card as the grid and the detail view show it.

    **Holds a genotype**, so it inherits :class:`NoGenotypeRepr`: the summary of a matched
    card states the reader's call by design, which is the whole reason the dashboard's
    ``assert_no_genotype`` scan covers the banner and the selector and stops there.
    """

    _repr_fields: ClassVar[tuple[str, ...]] = ("card_id", "section", "status")

    card_id: str
    section: str
    section_title: str
    kind: str
    title: str
    gene: str | None
    status: str
    summary: str
    detail: str
    impossibility_reason: str | None
    tier: str | None
    variant: VariantView | None
    evidence: EvidenceView | None
    confidence: ConfidenceView | None
    frequencies: tuple[FrequencyView, ...]
    confidence_frequency: FrequencyView | None
    citations: tuple[CitationLink, ...]
    authored_caveats: tuple[str, ...]
    computed_caveats: tuple[str, ...]
    observed_rsid: str | None
    call_source: str | None
    imputation_quality: float | None
    ancestry_match: float | None
    strand: str | None
    bundle_format_version: int
    url: str
    """This card's own address, id encoded. Built once here rather than in each template --
    see :func:`run_path` for the hostile id that made that a correctness question."""
    computation: Mapping[str, Any] | None = None
    multi_marker: Mapping[str, Any] | None = None
    risk_context: str | None = None
    imputation_mode: str | None = None
    imputation: Mapping[str, Any] | None = None
    carrier: CarrierView | None = None

    @property
    def imputation_mode_label(self) -> str:
        return (self.imputation_mode or "not recorded").replace("_", " ")

    @property
    def imputation_quality_note(self) -> str | None:
        observations = (
            [m.get("observation", {}) for m in self.multi_marker.get("markers", [])]
            if self.multi_marker is not None
            else [{"call_source": self.call_source, "imputation_quality": self.imputation_quality}]
        )
        qualities = [
            o.get("imputation_quality") for o in observations if o.get("call_source") == "imputed"
        ]
        if not qualities:
            return None
        known = [q for q in qualities if isinstance(q, int | float)]
        text = f"Imputed · lowest DR2 {min(known):g}" if known else "Imputed"
        if None in qualities:
            text += " · quality unknown; confidence capped"
        return text

    @property
    def is_interpreted(self) -> bool:
        return self.status in {MATCHED, "computed"}

    @property
    def is_computed(self) -> bool:
        return self.kind in {"computed", "guideline"}

    @property
    def is_polygenic(self) -> bool:
        return self.kind == "polygenic"

    @property
    def is_hla(self) -> bool:
        """An M11.4 card read from frozen HLA classifier calls, with its own detail block."""
        return self.kind == "hla" and self.computation is not None

    @property
    def polygenic(self) -> PolygenicView | None:
        """The distribution-first view of a polygenic card (M9.6), or ``None``."""
        if not self.is_polygenic or self.computation is None:
            return None
        return PolygenicView.of(self.computation)

    @property
    def roh(self) -> Mapping[str, Any] | None:
        if self.computation is None or self.computation.get("source") != "long_roh":
            return None
        result = self.computation.get("result")
        return result if isinstance(result, Mapping) else None

    @property
    def is_impossibility(self) -> bool:
        """An AGENTS.md 3.2 card: its claim is about the assay, not about this person.

        Read from ``kind`` rather than from ``status == "not_determinable"``, even though
        ``assemble_card`` refuses to let the two disagree. ``kind`` is what the card *is*;
        the status is the outcome of matching it. Deriving one from the other here would be
        a second definition, and this is the property that decides whether a block of the
        detail view renders at all.
        """
        return self.kind == "impossibility"

    @property
    def has_a_call(self) -> bool:
        """Whether anything was actually read at this card's position.

        **Deliberately not ``call_source is not None``.** ``call_source`` is recorded for
        every observation including the ones that produced nothing, and its value there is
        ``direct`` -- so a marker-absent card rendered a heading reading *How this was
        called* over the single line *Call source: direct*, which says a direct call was
        made about a position the array does not carry.

        An observed rsID means a probe answered. An imputation quality means one was
        attempted, which is the M8 case where this block still has something to say about a
        card that did not match. Neither is true of an impossibility card, which has no
        position at all.
        """
        return (
            self.observed_rsid is not None
            or self.imputation_quality is not None
            or self.imputation is not None
        )

    @property
    def scope_allele_classes(self) -> tuple[tuple[str, str], ...]:
        """The carrier scope's allele classes and their wording, from the engine."""
        from genetics.engine.carrier_scope import ALLELE_CLASSES

        return tuple(ALLELE_CLASSES.items())

    @property
    def scope_mechanisms(self) -> Mapping[str, str]:
        from genetics.engine.carrier_scope import MECHANISMS

        return MECHANISMS

    @property
    def frequency_absence(self) -> str | None:
        """Why no allele frequency is shown, or ``None`` when one is, or when saying so
        would be false.

        The first cut said "no population frequency was available, so the rarity check could
        not be applied and the confidence tier is capped" whenever the frequencies were
        empty -- and then said it on an impossibility card, which has no variant, and on a
        marker-absent card, which has no confidence tier to cap. Both are *false statements
        rendered as explanations*, which is worse than the blank they replaced: a reader has
        no way to tell them from the case where they are true.

        So the sentence is only produced where it is true: a card that matched, scored, and
        found nothing to price.
        """
        if self.frequencies or self.confidence_frequency is not None:
            return None
        if not self.is_interpreted or self.is_computed or self.is_polygenic or self.is_hla:
            # An HLA card states its own frequency gap beside its classifier evidence.
            return None
        if self.multi_marker is not None:
            return None
        return (
            "No population frequency was available for this variant, so the rarity check "
            "(AGENTS.md §4.1) could not be applied and the confidence tier is capped."
        )

    @property
    def status_label(self) -> str:
        return _STATUS_LABELS.get(self.status, self.status.replace("_", " ").capitalize())

    @property
    def tier_key(self) -> str:
        """The value this card groups and filters under. Never ``None`` -- see :data:`NO_TIER`."""
        return self.tier or NO_TIER

    @property
    def tier_label(self) -> str:
        if self.tier is None:
            return guide.NO_TIER_LABEL
        return _TIER_LABELS.get(self.tier, self.tier.replace("-", " ").capitalize())

    @property
    def tier_is_known(self) -> bool:
        return self.tier is not None and self.tier in _TIER_LABELS

    @property
    def tier_rank(self) -> int:
        """Sort key. Strongest first, an unrecognised tier after the known ones, and a card
        with no tier last -- because a card with no tier has no finding to rank, not a weak
        one."""
        if self.tier is None:
            return _NO_TIER_RANK
        if self.tier in TIER_ORDER:
            return TIER_ORDER.index(self.tier)
        return _UNKNOWN_TIER_RANK

    @property
    def has_distinct_detail(self) -> bool:
        """Whether ``detail`` says anything ``summary`` did not.

        For every status but ``matched`` the engine writes ``match.reason`` into both, so
        rendering them one after the other prints the same sentence twice -- which reads as
        a bug in the page rather than as the deliberate equality it is.
        """
        return self.detail.strip() != self.summary.strip()

    @property
    def effect(self) -> EffectView | None:
        return None if self.evidence is None else self.evidence.effect

    @property
    def base_rate_note(self) -> str | None:
        """What is missing before this effect becomes an absolute risk, or ``None``.

        AGENTS.md §0.1B asks for the base rate and the absolute risk beside the effect size.
        A ratio has neither without knowing how common the outcome is to begin with, and no
        card records that -- so the honest thing on screen is to name the gap rather than
        print a relative number where a probability belongs, or leave the reader to assume
        one is the other.
        """
        effect = self.effect
        if effect is None:
            return None
        if self.is_polygenic:
            view = self.polygenic
            if view is not None and view.deciles is not None:
                return (
                    "Absolute outcome rates by score decile, from the cited study, are shown "
                    "with the distribution; this per-unit effect is not a personal probability."
                )
            return (
                "This is the published effect per unit of score. No absolute outcome rates by "
                "score decile are recorded for this score, so it cannot be turned into a risk."
            )
        if effect.is_absolute:
            return None
        if effect.is_relative:
            if self.risk_context is not None:
                return (
                    "Published cohort rates and their applicability are shown above; "
                    "this ratio is not a personal probability."
                )
            return (
                "This is a relative measure. Turning it into an absolute risk needs the base "
                "rate of the outcome — how common it is without this variant — which no card "
                "records yet (roadmap M7 and M9). The allele frequency below is how common "
                "the allele is, not how common the outcome is."
            )
        return (
            "This is a per-allele shift on the study's own scale, not a probability and not "
            "a multiple of one."
        )

    @property
    def evidence_absence(self) -> str | None:
        """Why there is no evidence block, when there is not."""
        if self.evidence is not None:
            return None
        if self.kind == "guideline":
            return None
        if self.kind == "impossibility":
            # By construction, and the schema enforces it: an impossibility card's claim is
            # about the assay rather than about a population, so it carries an
            # `impossibility_reason` instead of evidence and cites nothing (AGENTS.md §7.6).
            return None
        if self.bundle_format_version < _EVIDENCE_FORMAT_VERSION:
            return (
                f"This run was saved in bundle format {self.bundle_format_version}, before "
                "the effect size, sample size and study population were recorded. Re-run "
                "the analysis to capture them."
            )
        if self.kind == "hla":
            return (
                "No applicable estimate is assigned to this outcome. The cited sources and "
                "the model calls remain available."
            )
        if self.bundle_format_version >= 12 and self.kind == "interpretation":
            return (
                "No applicable phenotype-association estimate is assigned to this outcome. "
                "The cited literature and marker observations remain available."
            )
        return "This card records no published evidence."

    @property
    def marker_confidences(self) -> tuple[ConfidenceView | None, ...]:
        if self.multi_marker is None:
            return ()
        return tuple(
            ConfidenceView.of(m["confidence"]) if m["confidence"] is not None else None
            for m in self.multi_marker["markers"]
        )

    @classmethod
    def of(cls, card: StoredCard, *, format_version: int, run_id: str | None = None) -> CardView:
        try:
            section_title = sections.SECTIONS[Section(card.section)].title
        except ValueError:
            # A section this version does not define, from a newer engine's bundle. Titled
            # from its own name rather than dropped -- `unknown_sections` already tells the
            # reader the nav cannot place these, and vanishing here as well would be the
            # same card disappearing twice.
            section_title = card.section.replace("_", " ").capitalize()
        return cls(
            card_id=card.card_id,
            section=card.section,
            section_title=section_title,
            kind=card.kind,
            title=card.title,
            gene=card.gene,
            status=card.status,
            summary=card.summary,
            detail=card.detail,
            impossibility_reason=card.impossibility_reason,
            tier=card.confidence_tier,
            variant=None if card.variant is None else VariantView.of(card.variant),
            evidence=None if card.evidence is None else EvidenceView.of(card.evidence),
            confidence=(
                None
                if card.confidence is None
                else ConfidenceView.of(card.confidence, explain_confidence(card)["reason"])
            ),
            frequencies=tuple(FrequencyView.of(item) for item in card.frequencies),
            confidence_frequency=(
                None
                if card.confidence_frequency is None
                else FrequencyView.of(card.confidence_frequency)
            ),
            citations=tuple(CitationLink.of(item) for item in card.citations),
            authored_caveats=card.authored_caveats,
            computed_caveats=card.computed_caveats,
            observed_rsid=_text(card.match.get("observed_rsid")),
            call_source=_text((card.observation or {}).get("call_source")),
            imputation_quality=_number((card.observation or {}).get("imputation_quality")),
            ancestry_match=_number((card.observation or {}).get("ancestry_match")),
            strand=_text(card.match.get("strand")),
            bundle_format_version=format_version,
            url=card_path(run_id, card.card_id),
            computation=card.computation,
            multi_marker=card.multi_marker,
            risk_context=card.risk_context,
            imputation_mode=card.imputation_mode,
            imputation=(card.observation or {}).get("imputation"),
            carrier=None if card.carrier is None else CarrierView.of(card.carrier),
        )


def card_views(bundle: RunBundle | None, *, run_id: str | None = None) -> tuple[CardView, ...]:
    """Every card in the bundle, in the order it was saved.

    ``run_id`` is the **directory name**, which is what addresses a run -- the same choice
    ``shell_for`` makes for ``selected_id``, and for the same reason: when a bundle
    directory is renamed, the manifest's ``run_id`` no longer resolves.
    """
    if bundle is None:
        return ()
    return tuple(
        CardView.of(card, format_version=bundle.format_version, run_id=run_id)
        for card in bundle.cards
    )


def find_card(cards: Sequence[CardView], card_id: str) -> CardView | None:
    """The card with this id, or ``None``. Matched by equality, never by path resolution:
    a card id addresses an entry inside an already-opened bundle, so nothing here touches
    the filesystem and ``check_run_id``'s containment rule has no analogue to enforce."""
    for card in cards:
        if card.card_id == card_id:
            return card
    return None
