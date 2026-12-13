"""Dashboard card grid arrangement: sorting, filtering, grouping, and cross-links.

Extracted from :mod:`genetics.web.views` (roadmap M4.7).  All filtering is opt-in and
server-side, never a default, and every hidden card is counted with a one-click reset.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, ClassVar
from urllib.parse import urlencode

from genetics.engine import sections
from genetics.engine.sections import Section
from genetics.privacy import NoGenotypeRepr
from genetics.run import guide
from genetics.web.card_views import (
    _TIER_BLURBS,
    _TIER_LABELS,
    NO_TIER,
    TIER_ORDER,
    CardView,
)

GROUP_BY_SECTION: str = "section"
GROUP_BY_TIER: str = "tier"
GROUPS: tuple[str, ...] = (GROUP_BY_SECTION, GROUP_BY_TIER)

SORT_BY_TIER: str = "tier"
SORT_BY_SECTION: str = "section"
SORT_BY_TITLE: str = "title"
SORTS: tuple[str, ...] = (SORT_BY_TIER, SORT_BY_SECTION, SORT_BY_TITLE)
"""M4.7 names tier and section, and title is the third because neither of the other two is
an ordering a person can scan for a name they half-remember.

Sorting by section is a no-op inside a section-grouped page and is the useful one on a
tier-grouped page, which is the arrangement AGENTS.md §0.1A actually recommends -- "sorting
and grouping by confidence is the right way to keep a section readable" -- so the two
controls are worth having independently.
"""


@dataclass(frozen=True)
class GridQuery:
    """How the reader has arranged the cards, parsed from the query string.

    **Server-side, in the URL, and never a default.** Three decisions in one sentence.

    *In the URL*, because an arrangement is state a person wants to keep, link and come back
    to -- the same argument M4.5 made for a run getting its own address rather than being
    swapped in client-side.

    *Server-side*, because M4.7's rule is a rule about what the page must show, and the only
    place a rule like that can be asserted is where it is computed. A filter implemented in
    Alpine would put "no default filter hides low-confidence results" inside a browser, where
    the Python suite cannot see it and where the CSP build makes it awkward besides.

    *Never a default*: :func:`parse_query` with nothing in it produces filters that match
    every card. AGENTS.md §0.1A is unambiguous that confidence labels and does not filter,
    and a page that arrives pre-filtered has made exactly the hiding decision the stance
    forbids -- silently, before the reader knew there was a decision.
    """

    group: str = GROUP_BY_SECTION
    sort: str = SORT_BY_TIER
    tiers: frozenset[str] = frozenset()
    sections: frozenset[str] = frozenset()
    interpreted_only: bool = False
    hide_limits: bool = False
    ignored: tuple[str, ...] = ()
    """Parameter values dropped as unrecognised, reported on the page rather than obeyed.

    The direction is the point. A mistyped ``?tier=strng`` treated as a filter matches
    nothing and shows an empty grid, which reads as *this run found nothing*; dropped, it
    shows everything, which is merely unfiltered. Under §0.1A the safe failure for a filter
    is always to show more, so an unrecognised value is discarded -- and then said out loud,
    because silently ignoring it is how somebody concludes the filter is broken.
    """

    @property
    def is_filtered(self) -> bool:
        return bool(self.tiers or self.sections or self.interpreted_only or self.hide_limits)

    def matches(self, card: CardView) -> bool:
        if self.tiers and card.tier_key not in self.tiers:
            return False
        if self.sections and card.section not in self.sections:
            return False
        if self.hide_limits and card.is_impossibility:
            return False
        return not (self.interpreted_only and not card.is_interpreted)

    def unfiltered(self) -> GridQuery:
        """The same arrangement with every filter cleared -- what "show all" links to."""
        return GridQuery(group=self.group, sort=self.sort)

    def with_group(self, group: str) -> GridQuery:
        return GridQuery(
            group=group,
            sort=self.sort,
            tiers=self.tiers,
            sections=self.sections,
            interpreted_only=self.interpreted_only,
            hide_limits=self.hide_limits,
        )

    @property
    def parameters(self) -> tuple[tuple[str, str], ...]:
        """This query as name/value pairs, for rebuilding a link.

        Only what differs from the default is emitted, so an unarranged page has a clean
        URL and "no parameters" and "the defaults" are the same state rather than two.
        """
        pairs: list[tuple[str, str]] = []
        if self.group != GROUP_BY_SECTION:
            pairs.append(("group", self.group))
        if self.sort != SORT_BY_TIER:
            pairs.append(("sort", self.sort))
        pairs.extend(("tier", value) for value in sorted(self.tiers))
        pairs.extend(("section", value) for value in sorted(self.sections))
        if self.interpreted_only:
            pairs.append(("interpreted", "1"))
        if self.hide_limits:
            pairs.append(("hide_limits", "1"))
        return tuple(pairs)

    @property
    def query_string(self) -> str:
        """``?group=tier&tier=strong``, or an empty string. Percent-encoded here rather
        than in a template, where Jinja's autoescaping handles HTML and not URLs."""
        pairs = self.parameters
        return f"?{urlencode(pairs)}" if pairs else ""


def filterable_tiers() -> tuple[str, ...]:
    """The tier values a filter may name. One definition, used by the parser and the controls.

    Written as a function so the two cannot drift, which they had already: the controls
    offered a checkbox for every tier *present in the run* -- including one this version does
    not define, arriving from a newer engine's bundle -- while the parser accepted only the
    five it knows. Ticking that box produced "ignored tier=..." and no filtering: a control
    that renders, looks live, and lies.

    So an unrecognised tier is not offered. Its cards are still shown, still grouped under
    their own heading, and -- like anything else a tier filter excludes -- counted in
    ``Grid.hidden`` with one click back. What a reader loses is the ability to filter *to*
    them by name, which is the right thing to lose: the alternative was accepting arbitrary
    strings as filters, and then a typed ``?tier=strng`` hides every card and reads as *this
    run found nothing*.
    """
    return (*TIER_ORDER, NO_TIER)


def filterable_sections() -> tuple[str, ...]:
    """The section values a filter may name, in AGENTS.md 3.1 order.

    From :data:`~genetics.engine.sections.SECTION_ORDER` rather than from ``Section``, so
    this is the same list in the same order that the nav and the section panels are built
    from. ``tests/engine/test_sections.py`` already pins the two against each other; taking
    them from one place here means a filter cannot come to offer a section the grid does not
    render, or vice versa.
    """
    return tuple(section.value for section in sections.SECTION_ORDER)


def parse_query(params: Mapping[str, Sequence[str]]) -> GridQuery:
    """Read an arrangement out of query parameters, dropping what it does not recognise.

    Takes a mapping of lists rather than a ``Request`` so it can be tested without HTTP,
    which is this module's whole reason for existing.
    """
    ignored: list[str] = []

    def single(name: str, allowed: tuple[str, ...], default: str) -> str:
        values = [value for value in params.get(name, ()) if value]
        if not values:
            return default
        # The *last* value wins when a parameter repeats, matching how a browser resubmits
        # a form; the earlier ones are not "ignored" in the sense the notice means, so they
        # are not reported.
        chosen = values[-1]
        if chosen in allowed:
            return chosen
        ignored.append(f"{name}={chosen}")
        return default

    def many(name: str, allowed: frozenset[str]) -> frozenset[str]:
        kept: set[str] = set()
        for value in params.get(name, ()):
            if not value:
                continue
            if value in allowed:
                kept.add(value)
            else:
                ignored.append(f"{name}={value}")
        return frozenset(kept)

    truthy = {"1", "true", "yes", "on"}
    interpreted_values = [value for value in params.get("interpreted", ()) if value]
    interpreted = bool(interpreted_values) and interpreted_values[-1].lower() in truthy
    hide_limit_values = [value for value in params.get("hide_limits", ()) if value]
    hide_limits = bool(hide_limit_values) and hide_limit_values[-1].lower() in truthy

    return GridQuery(
        group=single("group", GROUPS, GROUP_BY_SECTION),
        sort=single("sort", SORTS, SORT_BY_TIER),
        tiers=many("tier", frozenset(filterable_tiers())),
        sections=many("section", frozenset(filterable_sections())),
        interpreted_only=interpreted,
        hide_limits=hide_limits,
        ignored=tuple(ignored),
    )


@dataclass(frozen=True)
class RelatedLink:
    """A section's pointer to a card another section holds (M12.1), resolved for one run.

    ``url`` and ``section_title`` come from the run's own card, so the link opens what was
    saved and names the section it was saved in. A run without the card -- saved before it
    existed -- gets ``url=None`` and is told so, rather than shown a link that fails.
    """

    card_id: str
    title: str
    section_title: str | None
    url: str | None


def related_links(section: str, cards: Sequence[CardView]) -> tuple[RelatedLink, ...]:
    """The pointers :class:`sections.SectionInfo` declares for ``section``, for this run."""
    if section not in {s.value for s in Section}:
        return ()
    by_id = {card.card_id: card for card in cards}
    links: list[RelatedLink] = []
    for related in sections.SECTIONS[Section(section)].related:
        card = by_id.get(related.card_id)
        links.append(
            RelatedLink(
                card_id=related.card_id,
                title=related.label if card is None else card.title,
                section_title=None if card is None else card.section_title,
                url=None if card is None else card.url,
            )
        )
    return tuple(links)


@dataclass(frozen=True)
class LimitLink:
    """One assay limit a section names at its head (M14.6), from :func:`reads.assay_limits`.

    ``url`` opens the run's own card. ``None`` for a limit the current pack holds and the
    run does not: the limit is about the array, so it is true of the run anyway, and the
    reader is told it exists rather than shown a link that fails.
    """

    card_id: str
    title: str
    url: str | None


def limit_links(
    limits: Sequence[Mapping[str, Any]], cards: Sequence[CardView]
) -> tuple[LimitLink, ...]:
    """:func:`reads.assay_limits` for one section, as links to this run's cards."""
    by_id = {card.card_id: card for card in cards}
    links: list[LimitLink] = []
    for limit in limits:
        card = by_id.get(limit["card_id"]) if limit["in_run"] else None
        links.append(
            LimitLink(
                card_id=limit["card_id"],
                title=limit["title"],
                url=None if card is None else card.url,
            )
        )
    return tuple(links)


@dataclass(frozen=True)
class CardGroup(NoGenotypeRepr):
    """One panel of the grid: a section, or a confidence tier."""

    _repr_fields: ClassVar[tuple[str, ...]] = ("key", "total")

    key: str
    title: str
    blurb: str | None
    cards: tuple[CardView, ...]
    total: int
    """Cards in this group **before** filtering. What the reader is told is here."""

    interpreted: int
    milestone: str | None
    section_reason: str | None = None
    """The section's empty-state sentence from :func:`reads.empty_reason`, the one the nav
    and ``runs show --section`` print; ``None`` for a tier group and for a section with a
    finding."""

    related: tuple[RelatedLink, ...] = ()
    """Cards held by other sections that this one points to. Never counted in ``total``:
    they are this run's cards, rendered once, in their own section."""

    limits: tuple[LimitLink, ...] = ()
    """What this array cannot determine in this section (M14.6), named at the panel's head
    whatever the filter: a filter hides a card and counts it, but must not leave a section
    reading as complete. Empty for a tier group, which has no section. Not counted in
    ``total``; the cards themselves are counted where they render."""

    @property
    def findings(self) -> tuple[CardView, ...]:
        """The shown cards that are not assay limits, in the reader's sort order."""
        return tuple(card for card in self.cards if not card.is_impossibility)

    @property
    def limit_cards(self) -> tuple[CardView, ...]:
        """The shown assay-limit cards, in the reader's sort order (M14.6).

        Rendered as their own block below the findings, under a heading, rather than in
        the sort. Sorted by tier, a card with no tier goes last, so an assay limit sat
        beneath every marker-absent card of a section and read as one more card that did
        not match. Grouped by tier, the same block keeps them apart from the unmatched cards
        in the untiered panel, each face naming its section.
        """
        return tuple(card for card in self.cards if card.is_impossibility)

    @property
    def hidden(self) -> int:
        return self.total - len(self.cards)

    @property
    def is_empty(self) -> bool:
        return self.total == 0

    @property
    def empty_reason(self) -> str | None:
        """Why this panel shows nothing, or ``None``. Three distinct reasons, kept distinct.

        The definition of done (item 3) forbids a silent empty panel, and the reasons a
        panel can be empty are not interchangeable: **the run holds no card here** is a fact
        about the pack it was saved with; **cards are here and none produced an
        interpretation** is a fact about this genome and is not a defect; **the filter is
        hiding them** is a fact about the reader's own last click. Collapsing any two would
        tell somebody their array lacks a marker when the truth is one of the other two. The
        first two are :attr:`section_reason`, the sentence the nav and ``runs show
        --section`` print.
        """
        if self.total == 0 and self.milestone is None:
            return "No card in this run is at this level."
        if self.total > 0 and not self.cards:
            return f"All {self.total} card(s) here are hidden by the current filter."
        return self.section_reason


@dataclass(frozen=True)
class FilterOption:
    """One checkbox in the filter controls: a value, what it reads as, and how many cards
    it would show.

    ``count`` is over the **whole run**, never over what the current filter left standing.
    A count that shrank as you filtered would make the controls describe their own effect
    instead of the run, and the number a reader needs while deciding what to hide is how
    many are there.

    Every option is offered even at ``count`` zero, for the reason the thirteen sections
    always render: an option list built from the values present cannot distinguish *nothing
    scored here* from *this level does not exist*.
    """

    value: str
    label: str
    count: int
    selected: bool


@dataclass(frozen=True)
class Grid(NoGenotypeRepr):
    """Every card in the run, arranged. Holds genotypes; never prints itself."""

    _repr_fields: ClassVar[tuple[str, ...]] = ("total", "shown")

    query: GridQuery
    groups: tuple[CardGroup, ...]
    total: int
    shown: int
    tier_options: tuple[FilterOption, ...]
    section_options: tuple[FilterOption, ...]

    @property
    def hidden(self) -> int:
        """How many cards the filter is keeping off the page.

        Stated on the page whenever it is non-zero, and this is the mechanism behind M4.7's
        rule that filtering must never be the only way to see a card: a hidden card is
        always accounted for by a number and a one-click way back, so no arrangement of this
        page can make a finding *quietly* absent.
        """
        return self.total - self.shown

    @property
    def is_filtered(self) -> bool:
        return self.query.is_filtered


def _section_rank(card: CardView) -> int:
    """AGENTS.md §3.1 order, with a section this version does not define sorted after all
    thirteen rather than raising -- the same treatment an unrecognised tier gets."""
    known = [section.value for section in sections.SECTION_ORDER]
    return known.index(card.section) if card.section in known else len(known)


def _sorted(cards: Sequence[CardView], sort: str) -> tuple[CardView, ...]:
    """Deterministic in every mode: the last key is always the card id, so two cards that
    tie on everything visible still come back in the same order on every render."""
    keys = {
        SORT_BY_TITLE: lambda card: (card.title.casefold(), card.card_id),
        SORT_BY_SECTION: lambda card: (_section_rank(card), card.title.casefold(), card.card_id),
    }
    key = keys.get(sort, lambda card: (card.tier_rank, card.title.casefold(), card.card_id))
    return tuple(sorted(cards, key=key))


def _section_groups(
    cards: Sequence[CardView],
    query: GridQuery,
    reasons: Mapping[str, str | None],
    limits: Mapping[str, Sequence[Mapping[str, Any]]],
) -> tuple[CardGroup, ...]:
    """One panel per section, all thirteen, in AGENTS.md §3.1 order.

    Unknown sections are appended rather than dropped, for the reason
    :func:`~genetics.web.views.unknown_sections` exists: a newer engine's fourteenth section
    holds real cards, and losing them from the grid as well as from the nav is the same card
    disappearing twice.
    """
    by_section: dict[str, list[CardView]] = {}
    for card in cards:
        by_section.setdefault(card.section, []).append(card)

    known = [section.value for section in sections.SECTION_ORDER]
    extra = sorted(set(by_section) - set(known))

    groups: list[CardGroup] = []
    for name in [*known, *extra]:
        here = by_section.get(name, [])
        info = sections.SECTIONS.get(Section(name)) if name in known else None
        groups.append(
            CardGroup(
                key=name,
                title=info.title if info is not None else name.replace("_", " ").capitalize(),
                blurb=info.blurb if info is not None else None,
                cards=_sorted([card for card in here if query.matches(card)], query.sort),
                total=len(here),
                interpreted=sum(1 for card in here if card.is_interpreted),
                milestone=info.milestone if info is not None else None,
                section_reason=reasons.get(name),
                related=related_links(name, cards),
                limits=limit_links(limits.get(name, ()), cards),
            )
        )
    return tuple(groups)


def _tier_groups(cards: Sequence[CardView], query: GridQuery) -> tuple[CardGroup, ...]:
    """One panel per confidence tier, strongest first, then the untiered cards.

    Every tier is rendered even when empty, the same rule and for the same reason as the
    thirteen sections: a grid built by grouping the tiers that happen to be present cannot
    distinguish *nothing scored here* from *this level does not exist*, and the first of
    those is worth knowing.

    ``milestone`` is ``None`` throughout, which is what makes
    :attr:`CardGroup.empty_reason` say "no card is at this level" rather than naming a
    roadmap item -- a tier is never unbuilt, so there is nothing to promise.
    """
    by_tier: dict[str, list[CardView]] = {}
    for card in cards:
        by_tier.setdefault(card.tier_key, []).append(card)

    extra = sorted(set(by_tier) - {*TIER_ORDER, NO_TIER})
    order = [*TIER_ORDER, *extra, NO_TIER]

    groups: list[CardGroup] = []
    for key in order:
        here = by_tier.get(key, [])
        title: str
        blurb: str | None
        if key == NO_TIER:
            title = "No confidence tier"
            blurb = guide.NO_TIER_BLURB
        else:
            title = _TIER_LABELS.get(key, key.replace("-", " ").capitalize())
            blurb = _TIER_BLURBS.get(key)  # None for a tier this version does not define
        groups.append(
            CardGroup(
                key=key,
                title=title,
                blurb=blurb,
                cards=_sorted([card for card in here if query.matches(card)], query.sort),
                total=len(here),
                interpreted=sum(1 for card in here if card.is_interpreted),
                milestone=None,
            )
        )
    return tuple(groups)


def _counted(cards: Sequence[CardView], key: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for card in cards:
        value = card.tier_key if key == "tier" else card.section
        counts[value] = counts.get(value, 0) + 1
    return counts


def _tier_options(cards: Sequence[CardView], query: GridQuery) -> tuple[FilterOption, ...]:
    counts = _counted(cards, "tier")
    return tuple(
        FilterOption(
            value=value,
            label=guide.NO_TIER_LABEL if value == NO_TIER else _TIER_LABELS.get(value, value),
            count=counts.get(value, 0),
            selected=value in query.tiers,
        )
        for value in filterable_tiers()
    )


def _section_options(cards: Sequence[CardView], query: GridQuery) -> tuple[FilterOption, ...]:
    counts = _counted(cards, "section")
    return tuple(
        FilterOption(
            value=value,
            label=sections.SECTIONS[Section(value)].title,
            count=counts.get(value, 0),
            selected=value in query.sections,
        )
        for value in filterable_sections()
    )


def grid_for(
    cards: Sequence[CardView],
    query: GridQuery,
    reasons: Mapping[str, str | None] | None = None,
    limits: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
) -> Grid:
    """Arrange the cards. Counts are of the whole run, never of what survived the filter.

    ``reasons`` is each section's empty-state sentence, as :func:`reads.empty_reasons`
    gives it for the run's saved cards; :func:`~genetics.web.views.shell_for` passes it. Left
    out, a section group has no sentence of its own, only the filter's. ``limits`` is each
    section's assay limits, as :func:`reads.assay_limits_by_section` gives them; left out, a
    section names none at its head.
    """
    if query.group == GROUP_BY_TIER:
        groups = _tier_groups(cards, query)
    else:
        groups = _section_groups(cards, query, reasons or {}, limits or {})
    return Grid(
        query=query,
        groups=groups,
        total=len(cards),
        shown=sum(len(group.cards) for group in groups),
        tier_options=_tier_options(cards, query),
        section_options=_section_options(cards, query),
    )
