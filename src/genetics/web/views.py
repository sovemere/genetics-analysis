"""What the dashboard renders, as data (roadmap M4.5).

Templates get plain frozen dataclasses, never a :class:`~genetics.run.bundle.RunBundle` or a
raw manifest mapping. Three reasons, in the order they bite:

* **A bundle read is a read of what another version wrote.** ``read_bundle`` returns strings
  and mappings rather than engine enums precisely so a months-old run fails with a *version*
  error or not at all ([M4.1](../../phase1_roadmap.md)). A template reaching into
  ``bundle.qc["call_rates"]["call_rate"]`` re-introduces exactly the fragility that decision
  removed, except now it surfaces as a Jinja ``UndefinedError`` mid-page instead of at the
  boundary.
* **Every rule about what the shell must show is testable here without HTTP.** "No silent
  empty sections" is a property of :func:`section_views`, not of markup, and asserting it
  against rendered HTML would mean asserting against a string that changes every time
  someone edits a heading.
* **The genotype-free half of the page is a *region*, not the page.** See
  :func:`~genetics.web.app.create_app`: M4.6 puts card faces on this same page and those
  state the reader's genotype by design. Splitting the model here is what lets the scan
  cover the banner and the selector and stop there, instead of being switched off wholesale
  the moment cards land ([M0.3](../../phase1_roadmap.md)).

Card detail models live in :mod:`genetics.web.card_views` and grid arrangement in
:mod:`genetics.web.grid`.  This module owns the shell, QC banner, section navigation, and
run selector, and re-exports the view API.

**Everything out of a bundle is read with ``.get``.** The manifest and QC payload are
described by whatever engine wrote them, and a dashboard that raised on a missing key would
fail to render the run *because* the run is the one worth looking at -- which is
``summarise_run``'s rule, and the same reason ``runs list`` reports damage as a row.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, ClassVar

from genetics.engine import sections
from genetics.engine.sections import Section
from genetics.privacy import NoGenotypeRepr
from genetics.run import reads
from genetics.run.bundle import RunBundle, StoredCard
from genetics.run.store import RunListing, RunStatus, RunSummary
from genetics.web.card_views import (
    _EVIDENCE_TIER_LABELS as _EVIDENCE_TIER_LABELS,
)
from genetics.web.card_views import (
    _MEASURE_LABELS as _MEASURE_LABELS,
)
from genetics.web.card_views import (
    _REPLICATION_LABELS as _REPLICATION_LABELS,
)
from genetics.web.card_views import (
    _STATUS_LABELS as _STATUS_LABELS,
)
from genetics.web.card_views import (
    _TIER_BLURBS as _TIER_BLURBS,
)
from genetics.web.card_views import (
    _TIER_LABELS as _TIER_LABELS,
)
from genetics.web.card_views import (
    ABSOLUTE_MEASURES as ABSOLUTE_MEASURES,
)
from genetics.web.card_views import (
    MATCHED as MATCHED,
)
from genetics.web.card_views import (
    NO_TIER as NO_TIER,
)
from genetics.web.card_views import (
    RELATIVE_MEASURES as RELATIVE_MEASURES,
)
from genetics.web.card_views import (
    TIER_ORDER as TIER_ORDER,
)
from genetics.web.card_views import (
    CardView as CardView,
)
from genetics.web.card_views import (
    CarrierView as CarrierView,
)
from genetics.web.card_views import (
    CitationLink as CitationLink,
)
from genetics.web.card_views import (
    ConfidenceView as ConfidenceView,
)
from genetics.web.card_views import (
    EffectView as EffectView,
)
from genetics.web.card_views import (
    EvidenceView as EvidenceView,
)
from genetics.web.card_views import (
    FrequencyView as FrequencyView,
)
from genetics.web.card_views import (
    ScoreRow as ScoreRow,
)
from genetics.web.card_views import (
    VariantView as VariantView,
)
from genetics.web.card_views import (
    _count,
    _get,
    _number,
    _text,
    _warnings,
)
from genetics.web.card_views import (
    card_path as card_path,
)
from genetics.web.card_views import (
    card_views as card_views,
)
from genetics.web.card_views import (
    codespans as codespans,
)
from genetics.web.card_views import (
    dig as dig,
)
from genetics.web.card_views import (
    domid as domid,
)
from genetics.web.card_views import (
    find_card as find_card,
)
from genetics.web.card_views import (
    run_path as run_path,
)
from genetics.web.grid import (
    GROUP_BY_SECTION as GROUP_BY_SECTION,
)
from genetics.web.grid import (
    GROUP_BY_TIER as GROUP_BY_TIER,
)
from genetics.web.grid import (
    GROUPS as GROUPS,
)
from genetics.web.grid import (
    SORT_BY_SECTION as SORT_BY_SECTION,
)
from genetics.web.grid import (
    SORT_BY_TIER as SORT_BY_TIER,
)
from genetics.web.grid import (
    SORT_BY_TITLE as SORT_BY_TITLE,
)
from genetics.web.grid import (
    SORTS as SORTS,
)
from genetics.web.grid import (
    CardGroup as CardGroup,
)
from genetics.web.grid import (
    FilterOption as FilterOption,
)
from genetics.web.grid import (
    Grid as Grid,
)
from genetics.web.grid import (
    GridQuery as GridQuery,
)
from genetics.web.grid import (
    LimitLink as LimitLink,
)
from genetics.web.grid import (
    RelatedLink as RelatedLink,
)
from genetics.web.grid import (
    filterable_sections as filterable_sections,
)
from genetics.web.grid import (
    filterable_tiers as filterable_tiers,
)
from genetics.web.grid import (
    grid_for as grid_for,
)
from genetics.web.grid import (
    limit_links as limit_links,
)
from genetics.web.grid import (
    parse_query as parse_query,
)
from genetics.web.grid import (
    related_links as related_links,
)

__all__ = [
    "ABSOLUTE_MEASURES",
    "GROUPS",
    "GROUP_BY_SECTION",
    "GROUP_BY_TIER",
    "MATCHED",
    "NO_TIER",
    "RELATIVE_MEASURES",
    "SORTS",
    "SORT_BY_SECTION",
    "SORT_BY_TIER",
    "SORT_BY_TITLE",
    "TIER_ORDER",
    "CardGroup",
    "CardView",
    "CitationLink",
    "ConfidenceView",
    "EffectView",
    "EvidenceView",
    "FilterOption",
    "FrequencyView",
    "Grid",
    "GridQuery",
    "QCBanner",
    "RunOption",
    "ScoreRow",
    "SectionView",
    "Shell",
    "StagingNotice",
    "VariantView",
    "banner_for",
    "card_path",
    "card_views",
    "codespans",
    "dig",
    "domid",
    "filterable_sections",
    "filterable_tiers",
    "find_card",
    "grid_for",
    "parse_query",
    "run_path",
    "section_views",
    "shell_for",
    "unknown_sections",
]

NO_RUN_REASON = "No run is open, so there is nothing to show here yet."
"""What every section says on a dashboard with no run open (M14.1). Not a reason about a
run, since there is none."""


@dataclass(frozen=True)
class QCBanner:
    """The QC line above the sections.

    Manifest- and QC-derived only, which is what makes it scannable. Every field is
    optional because every one of them comes out of a file another version may have written
    differently, and a banner that cannot render is a banner on the run somebody most needs
    to look at.

    ``warnings`` are carried verbatim and never truncated: they are ordered
    most-consequential-first by QC and AGENTS.md 0.1A is explicit that the job is to label,
    not to filter. A "show more" that hides the third warning is a filter.
    """

    vendor: str | None
    source_path: str | None
    total_markers: int | None
    call_rate: float | None
    inferred_sex: str | None
    het_haploid_calls: int | None
    duplicate_rsids: int | None
    duplicate_positions: int | None
    build_verdict: str | None
    warnings: tuple[str, ...]
    imputation_mode: str | None = None
    imputation_card_input: str | None = None
    imputation_status: str | None = None
    imputation_jobs: int | None = None
    imputation_records: int | None = None
    imputation_provenance_status: str | None = None
    imputation_panel_version: str | None = None
    imputation_beagle_version: str | None = None

    @property
    def call_rate_percent(self) -> str:
        return "-" if self.call_rate is None else f"{self.call_rate:.2%}"

    @property
    def markers_display(self) -> str:
        return "-" if self.total_markers is None else f"{self.total_markers:,}"


def banner_for(bundle: RunBundle) -> QCBanner:
    """Build the QC banner from a bundle's stored QC report."""
    qc = bundle.qc
    return QCBanner(
        vendor=_get(qc, "vendor"),
        source_path=_get(qc, "source_path"),
        total_markers=_count(_get(qc, "call_rates", "total_markers")),
        call_rate=_number(_get(qc, "call_rates", "call_rate")),
        inferred_sex=_get(qc, "sex", "inferred"),
        het_haploid_calls=_count(_get(qc, "het_haploid_calls")),
        # Two counts, not one. `DuplicateSummary` carries `duplicate_rsids` and
        # `duplicate_positions` and they mean different things -- an rsID repeats after a
        # dbSNP merge, two probes repeat a position -- so collapsing them would be inventing
        # a third quantity. The first cut read a `duplicate_rows` key that no QC payload has
        # ever contained, so the banner said "-" on every run ever saved while looking like
        # a measurement.
        duplicate_rsids=_count(_get(qc, "duplicates", "duplicate_rsids")),
        duplicate_positions=_count(_get(qc, "duplicates", "duplicate_positions")),
        build_verdict=_get(qc, "build", "verdict"),
        warnings=_warnings(qc.get("warnings")),
        imputation_mode=_text(_get(bundle.imputation or {}, "mode")),
        imputation_card_input=_text(_get(bundle.imputation or {}, "card_input")),
        imputation_status=_text(_get(bundle.imputation or {}, "status")),
        imputation_jobs=_count(_get(bundle.imputation or {}, "summary", "jobs")),
        imputation_records=_count(_get(bundle.imputation or {}, "summary", "records")),
        imputation_provenance_status=_text(_get(bundle.imputation_provenance or {}, "status")),
        imputation_panel_version=_text(
            _get(bundle.imputation_provenance or {}, "stage", "panel_source", "version")
        ),
        imputation_beagle_version=_text(
            _get(bundle.imputation_provenance or {}, "stage", "contract", "beagle", "version")
        ),
    )


@dataclass(frozen=True)
class SectionView:
    """One of the thirteen sections, as the nav shows it.

    ``card_count`` and ``interpreted`` come from the *bundle*, not the knowledge pack: what
    the nav must describe is this saved run, and a run written before a section was built
    genuinely has nothing in it no matter what the current pack holds.
    """

    section: str
    title: str
    blurb: str
    milestone: str
    card_count: int
    interpreted: int
    empty_reason: str | None
    """Why this section shows nothing, or ``None`` when it shows something.

    The definition of done (item 3) forbids a silent empty section, and the ways a section
    can be empty need different sentences: **the run holds no card here** is a fact about
    the pack it was saved with, while **cards exist and none produced an interpretation** is
    a fact about this genome and is not a defect at all. Collapsing them into "nothing
    here" would tell a reader their array lacks a marker when the truth is the run predates
    the card. Worded by :func:`reads.empty_reason` (M14.1), which :class:`CardGroup` and
    ``runs show --section`` share."""

    @property
    def is_empty(self) -> bool:
        return self.card_count == 0


def section_views(
    cards: Sequence[StoredCard], reasons: Mapping[str, str | None] | None = None
) -> tuple[SectionView, ...]:
    """All thirteen sections in AGENTS.md 3.1 order, always, counts filled in from ``cards``.

    **Every section is returned even when it holds nothing**, which is the whole point: a
    nav built by grouping the cards present would silently be a nav of however many sections
    happen to be populated, and a reader would have no way to tell a section that is empty
    from one that does not exist. That is the failure the no-silent-empty-sections rule
    names, arriving through the navigation rather than through the content.

    A card whose section this engine does not recognise is counted under no section and is
    **not** dropped silently -- see :func:`unknown_sections`.

    ``reasons`` is each section's empty-state sentence; by default
    :func:`reads.empty_reasons` of ``cards``. :func:`shell_for` passes :data:`NO_RUN_REASON`
    for every section when no run is open.
    """
    if reasons is None:
        reasons = reads.empty_reasons(cards)
    counted: dict[str, list[StoredCard]] = {section.value: [] for section in sections.SECTION_ORDER}
    for card in cards:
        if card.section in counted:
            counted[card.section].append(card)

    views: list[SectionView] = []
    for section in sections.SECTION_ORDER:
        info = sections.SECTIONS[section]
        here = counted[section.value]
        views.append(
            SectionView(
                section=section.value,
                title=info.title,
                blurb=info.blurb,
                milestone=info.milestone,
                card_count=len(here),
                # Matched *and* computed, as MatchStatus.has_interpretation and the run
                # manifest count them: a placed score or ROH result is a finding here.
                interpreted=sum(1 for card in here if card.status in {MATCHED, "computed"}),
                empty_reason=reasons.get(section.value),
            )
        )
    return tuple(views)


def unknown_sections(cards: Sequence[StoredCard]) -> tuple[str, ...]:
    """Section names in the bundle that this engine's :class:`Section` does not define.

    Reported rather than ignored. A bundle written by a newer engine may carry a fourteenth
    section, and its cards would otherwise vanish from a nav built on this version's thirteen
    -- indistinguishable from cards that did not match, which is the exact confusion
    ``UnknownSectionError`` exists to prevent at card-load time.
    """
    known = {section.value for section in Section}
    return tuple(sorted({card.section for card in cards} - known))


@dataclass(frozen=True)
class RunOption:
    """One row in the run selector."""

    run_id: str
    created_at: str | None
    status: str
    vendor: str | None
    card_count: int | None
    with_interpretation: int | None
    detail: str | None
    selectable: bool
    """Whether opening it can work. False for damaged and future-version runs.

    Listed anyway, and this is deliberate: hiding an unopenable run is how somebody
    concludes their run was deleted. It is shown with its status and its reason, which is
    what ``runs list`` does for the same rows.
    """

    @property
    def url(self) -> str:
        """This run's dashboard address, id encoded. See :func:`run_path`."""
        return run_path(self.run_id)

    @classmethod
    def of(cls, summary: RunSummary) -> RunOption:
        return cls(
            run_id=summary.run_id,
            created_at=summary.created_at,
            status=str(summary.status),
            vendor=summary.vendor,
            card_count=summary.card_count,
            with_interpretation=summary.with_interpretation,
            detail=summary.detail,
            selectable=summary.status is RunStatus.READABLE,
        )


@dataclass(frozen=True)
class StagingNotice:
    """An interrupted save, surfaced rather than skipped.

    ``list_runs`` counts and sizes these instead of stepping over them, because a stale
    multi-gigabyte intermediate reported as nothing at all is the M3.3-M3.6 finding about
    ``refs status``. The dashboard inherits the decision rather than re-making it.
    """

    run_id: str
    """The id the interrupted write was claiming, prefix stripped.

    Shown rather than the directory name, because that id is still free -- nothing was ever
    promoted to it -- so it is the thing that tells a reader the run they were saving is
    simply absent rather than half-present under some other name. ``name`` is carried too,
    since ``genetics runs prune`` is what removes it and the directory is what they will see.
    """

    name: str
    size_bytes: int

    @property
    def size_display(self) -> str:
        n = self.size_bytes
        if n >= 1_000_000_000:
            return f"{n / 1e9:.2f} GB"
        if n >= 1_000_000:
            return f"{n / 1e6:.1f} MB"
        return f"{n:,} B"


@dataclass(frozen=True)
class Shell(NoGenotypeRepr):
    """Everything the dashboard renders for one request.

    **Inherits** :class:`~genetics.privacy.NoGenotypeRepr` **as of M4.6**, which the M4.5
    version of this docstring predicted would be needed the moment a card list joined it.
    It has: :attr:`grid` holds :class:`CardView` objects and a matched card's summary states
    the reader's call. Without the mixin, one ``repr(shell)`` in a traceback, a log line or a
    debugger session prints somebody's genotype -- and this object is the one every route
    hands to a template, so it is the likeliest thing in the process to be printed.
    """

    _repr_fields: ClassVar[tuple[str, ...]] = ("runs_root", "selected_id", "card_count")

    runs_root: str
    run_url: str
    """Where the selected run lives, id encoded; ``"/"`` when none is selected.

    A field rather than a property over :attr:`selected_id`, so this and every
    :attr:`CardView.url` are built from one expression in :func:`shell_for` -- two
    derivations of one address is the shape of problem this app has already hit at M4.1 and
    M4.2. See :func:`run_path`.
    """

    runs: tuple[RunOption, ...]
    incomplete: tuple[StagingNotice, ...]
    selected_id: str | None
    banner: QCBanner | None
    sections: tuple[SectionView, ...]
    unknown_sections: tuple[str, ...]
    problem: str | None
    """Why no run is displayed, when none is. ``None`` when one is showing.

    Populated for an unreadable store, an empty store, a run id that names nothing, and a
    run that will not open. All four are states a person arrives in, and all four get a
    sentence rather than a stack trace or a blank page.
    """

    @property
    def has_selection(self) -> bool:
        return self.banner is not None

    card_count: int
    """Every card in the run, including any under a section this version cannot place.

    Carried rather than summed from :attr:`sections`, which counts only the thirteen known
    ones. With a newer engine's fourteenth section in the bundle, a sum would print a card
    total smaller than the ``card_count`` the run selector shows from the manifest on the
    same page -- two numbers disagreeing with nothing to explain the gap, while the
    unknown-section notice says only that those cards are missing from the *navigation*.
    """

    @property
    def placed_cards(self) -> int:
        """Cards the nav can actually show. Below :attr:`card_count` only for a newer
        engine's sections, which is exactly when the difference is worth seeing."""
        return sum(view.card_count for view in self.sections)

    @property
    def total_interpreted(self) -> int:
        return sum(view.interpreted for view in self.sections)

    cards: tuple[CardView, ...]
    """Every card in the run, unarranged and unfiltered.

    Carried beside :attr:`grid` because the card route resolves one card by id, and doing
    that by walking the grid would mean a card the reader's own filter is hiding could not
    be opened by its own URL -- a link that works or does not depending on a control setting
    somewhere else on the page. The grid is an arrangement; this is the run.
    """

    clinvar: Mapping[str, Any] | None
    grid: Grid
    """The cards, arranged (M4.6/M4.7). Empty rather than ``None`` when no run is open, so
    the page has one shape: a template that had to ask whether a grid exists before asking
    what is in it would answer "nothing here" two different ways."""

    hla: Mapping[str, Any] | None = None
    format_version: int | None = None
    """The open bundle's format, so a view can tell "not recorded" from "none saved"."""
    pgx: Mapping[str, Any] | None = None
    pgx_framing: Mapping[str, str] | None = None
    """Current section context, separate from frozen sample and card evidence."""
    pgx_limitation: Mapping[str, Any] | None = None
    """Frozen CYP2D6 limitation, shown independently of knowledge-card filters."""
    carrier_scope: Mapping[str, str] | None = None
    """The reproductive section's scope statement, shown whatever the filters hide (M11.6)."""
    ancestry: Mapping[str, Any] | None = None
    """The saved ancestry record, which the ancestry page draws (M14.2). ``None`` with no
    run open and for a run saved before the record existed."""


def shell_for(
    listing: RunListing,
    bundle: RunBundle | None,
    *,
    selected_id: str | None = None,
    problem: str | None = None,
    query: GridQuery | None = None,
) -> Shell:
    """Assemble the shell model.

    ``bundle`` is ``None`` whenever there is nothing to show, and ``problem`` says why. The
    two are separate arguments rather than one union because the caller knows which of the
    four cases it is in and the message it produces is different in each -- inferring it
    from a ``None`` here would collapse them back into "no run".
    """
    # The **directory name**, not the manifest's ``run_id`` -- see ``selected_id`` below.
    # Resolved once and used for the shell URL, for every card URL, and for the selector's
    # notion of which run is current, because those three disagreeing is exactly what a
    # renamed bundle directory used to cause.
    from genetics.engine.carrier_scope import section_notice
    from genetics.pgx.presentation import cyp2d6_limitation, section_framing

    selected = selected_id if bundle is None else bundle.path.name
    cards = card_views(bundle, run_id=selected)
    reasons: Mapping[str, str | None] = (
        {section.value: NO_RUN_REASON for section in sections.SECTION_ORDER}
        if bundle is None
        else reads.empty_reasons(bundle.cards)
    )
    return Shell(
        runs_root=str(listing.root),
        run_url=run_path(selected),
        runs=tuple(RunOption.of(summary) for summary in listing.runs),
        incomplete=tuple(
            StagingNotice(run_id=item.run_id, name=item.path.name, size_bytes=item.size_bytes)
            for item in listing.incomplete
        ),
        # ``summarise_run`` already settled which id wins: "the directory name wins, because
        # it is what `delete` and `load` resolve against". When someone renames a bundle
        # directory the two disagree, and taking the manifest's id meant the selector marked
        # no option as current and the page printed a `genetics runs show <id>` that `runs
        # show` cannot resolve -- advice that fails for the one run it was given about.
        selected_id=selected,
        banner=None if bundle is None else banner_for(bundle),
        # The thirteen sections render even with no run open, so the nav is the same shape
        # on an empty store as on a full one. A nav that appears only once a run is loaded
        # makes an empty dashboard look broken rather than empty.
        sections=section_views(() if bundle is None else bundle.cards, reasons),
        unknown_sections=() if bundle is None else unknown_sections(bundle.cards),
        card_count=len(cards),
        cards=cards,
        # Built even with no run open, and from the same function either way. A grid that
        # only existed once a bundle loaded would mean the empty-store page and the
        # populated one render through different branches, which is how the two drift.
        clinvar=None if bundle is None else bundle.clinvar,
        pgx=None if bundle is None else bundle.pgx,
        hla=None if bundle is None else bundle.hla,
        format_version=None if bundle is None else bundle.format_version,
        pgx_framing=None if bundle is None else section_framing(),
        pgx_limitation=None if bundle is None else cyp2d6_limitation(bundle.cards),
        carrier_scope=None if bundle is None else section_notice(bundle.cards),
        ancestry=None if bundle is None else bundle.ancestry,
        grid=grid_for(
            cards,
            query or GridQuery(),
            reasons,
            None if bundle is None else reads.assay_limits_by_section(bundle.cards),
        ),
        problem=problem,
    )
