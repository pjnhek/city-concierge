"""The constraint relaxation ladder: what to try next when a slot comes up short.

A tool-loop agent could flail its way out of an over-constrained query by
loosening something and searching again. A deterministic pipeline gets no such
behavior for free, and real city queries over-constrain constantly ("vegan
omakase in Bayview under $30"). Without this, the pipeline returns a two-stop
itinerary and looks broken.

This module is deliberately pure: it decides *what to try*, in what order, and
what to tell the user about it. `retrieve.retrieve_candidates` executes the
rungs and stops at the first one that clears the threshold. Keeping the
decision separate from the SQL is what lets the ordering rules below be tested
without a database, including the ones that are safety properties rather than
quality ones.

Order (fixed, cumulative):

  1. radius       widen the ring: neighborhood -> ~1 km -> ~2.5 km -> city-wide
  2. specificity  soften query_text toward its parent concept, and re-embed
  3. price        price_max + 1, ONE level, never more
  4. slot_dropped give up on the slot and return a shorter itinerary

NEVER relaxed, at any rung: opening hours, business_status, and any explicit
dietary requirement. Those are not encoded as rungs at all — they live in the
base filters that every rung shares, so there is no code path that could relax
one. A closed restaurant is not a weaker match, it is a bad recommendation,
and a dietary requirement is a safety issue rather than a preference.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace

from app.pipeline.models import Relaxation, SlotSpec

# Rings tried between "the neighborhood you asked for" and "anywhere in the
# city". Two steps, because one is too coarse a jump and four spends round
# trips on distinctions a walker does not feel.
RADIUS_LADDER_M: tuple[int, ...] = (1000, 2500)

# How many progressively-vaguer query variants to prepare. Each one costs a
# few tokens in the (single, batched) embedding call whether or not the ladder
# needs it, so this is cheap to keep at 2 and pointless to raise much further:
# by the third softening a query is usually down to one generic word.
MAX_SOFTENED_VARIANTS = 2

# Google's price_level_rank scale.
MAX_PRICE_RANK = 4


@dataclass(frozen=True)
class GeoScope:
    """Where a rung is allowed to look.

    Exactly one of these is in force per rung: a named neighborhood, a radius
    around an anchor point, or nothing at all (the whole city).
    """

    neighborhood: str | None = None
    center: tuple[float, float] | None = None
    radius_m: int | None = None

    @property
    def is_city_wide(self) -> bool:
        return self.neighborhood is None and self.center is None

    def describe(self) -> str:
        if self.neighborhood:
            return f"in {self.neighborhood}"
        if self.center is not None and self.radius_m is not None:
            return f"within about {self.radius_m / 1000:.1f} km"
        return "across the city"


@dataclass(frozen=True)
class Rung:
    """One attempt at filling a slot, plus what it costs the user to accept it."""

    query_text: str
    scope: GeoScope
    price_max: int | None
    relaxations: tuple[Relaxation, ...] = ()


def normalise_terms(text: str) -> set[str]:
    """Lowercase alphanumeric words, with punctuation as a separator.

    "gluten-free" and "gluten free" have to compare equal here. They do not if
    you split on whitespace: `"gluten-free".split()` is one token that matches
    neither "gluten" nor "free", so a dietary requirement written with a hyphen
    protected nothing at all. See `soften`.
    """
    return {word for word in re.split(r"[^a-z0-9]+", text.lower()) if word}


def soften(query_text: str, dietary: list[str] | tuple[str, ...] = ()) -> list[str]:
    """Progressively less specific variants of a query, most specific first.

    "omakase sushi dinner" -> ["sushi dinner", "dinner"]. Words are dropped
    from the front because that is where the qualifiers sit in a natural
    request; the trailing noun is the thing being asked for.

    Words belonging to a dietary requirement are NEVER dropped, however many
    softening rounds run. Softening is supposed to return a vaguer match, not
    a wrong one, and "vegan ramen" softened to "ramen" is wrong rather than
    vague. This is the one place the ladder's never-relax rule needs enforcing
    in text rather than in structure, because query_text is free-form.

    Both sides are normalised through `normalise_terms` rather than compared as
    whitespace tokens. The earlier version compared literals, so
    `dietary=["gluten-free"]` against `query_text="gluten free bakery"`
    protected neither word and softened to "bakery" -- silently relaxing the
    one constraint the ladder is forbidden to touch. Found by a cross-AI
    review; the original tests only covered the spelling where both sides
    happened to tokenise the same way.
    """
    protected: set[str] = set()
    for term in dietary:
        protected |= normalise_terms(term)

    words = query_text.split()
    variants: list[str] = []
    while len(words) > 1 and len(variants) < MAX_SOFTENED_VARIANTS:
        droppable = next(
            (i for i, word in enumerate(words) if not (normalise_terms(word) & protected)),
            None,
        )
        if droppable is None:
            break  # everything left is protected; there is nothing safe to drop
        words = words[:droppable] + words[droppable + 1 :]
        variants.append(" ".join(words))
    return variants


def query_variants(slot: SlotSpec) -> list[str]:
    """Every query text this slot might need, base first.

    Computed up front so `retrieve_candidates` can put all of them into the
    single batched embedding call, and the ladder never pays for a second
    round-trip to OpenAI mid-retrieval.
    """
    return [slot.query_text, *soften(slot.query_text, slot.dietary)]


def geo_scopes(
    neighborhood: str | None, anchor: tuple[float, float] | None
) -> list[GeoScope]:
    """The geographic rings for a slot, tightest first, always ending city-wide.

    A slot with no neighborhood and no anchor has exactly one scope, so its
    radius rung is skipped rather than emitting a relaxation that relaxed
    nothing.
    """
    scopes: list[GeoScope] = []
    if neighborhood:
        scopes.append(GeoScope(neighborhood=neighborhood))
    if anchor is not None:
        scopes.extend(GeoScope(center=anchor, radius_m=r) for r in RADIUS_LADDER_M)
    scopes.append(GeoScope())
    return scopes


def build_rungs(
    slot: SlotSpec,
    *,
    neighborhood: str | None,
    anchor: tuple[float, float] | None,
) -> list[Rung]:
    """The ordered attempts for one slot. Relaxations accumulate down the list.

    Each rung carries every relaxation active in it, not just the newest one,
    because that is what the user has actually accepted by the time it wins.
    A rung that widened the radius AND softened the query has to say both.
    """
    scopes = geo_scopes(neighborhood, anchor)
    queries = query_variants(slot)
    base_scope = scopes[0]

    current = Rung(query_text=queries[0], scope=base_scope, price_max=slot.price_max)
    rungs = [current]

    # One entry per LADDER STEP, not per attempt: widening the ring twice is
    # still one thing the user gave up, described by where it ended. A dict
    # keyed by step both enforces that and preserves ladder order, since
    # radius / specificity / price are inserted in exactly that sequence.
    applied: dict[str, Relaxation] = {}

    def advance(**changes: object) -> None:
        nonlocal current
        current = replace(current, relaxations=tuple(applied.values()), **changes)  # type: ignore[arg-type]
        rungs.append(current)

    # --- step 1: radius ----------------------------------------------------
    for wider in scopes[1:]:
        applied["radius"] = Relaxation(
            slot=slot.index, step="radius", detail=_radius_detail(base_scope, wider)
        )
        advance(scope=wider)

    # --- step 2: specificity ----------------------------------------------
    for softened in queries[1:]:
        applied["specificity"] = Relaxation(
            slot=slot.index,
            step="specificity",
            detail=f"broadened the search from {slot.query_text!r} to {softened!r}",
        )
        advance(query_text=softened)

    # --- step 3: price -----------------------------------------------------
    # One level, never more. Two levels stops being "a bit pricier" and starts
    # being a different question than the one the user asked.
    if slot.price_max is not None and slot.price_max < MAX_PRICE_RANK:
        bumped = slot.price_max + 1
        applied["price"] = Relaxation(
            slot=slot.index,
            step="price",
            detail=(
                f"included places one price level above what you asked for "
                f"({_price_label(slot.price_max)} to {_price_label(bumped)})"
            ),
        )
        advance(price_max=bumped)

    return rungs


def slot_dropped(slot: SlotSpec) -> Relaxation:
    """The last rung. An honest short answer beats a fabricated stop."""
    return Relaxation(
        slot=slot.index,
        step="slot_dropped",
        detail=(
            f"could not find anything for {slot.query_text!r} that fits, so I left "
            f"that stop out rather than suggest somewhere unsuitable"
        ),
    )


_PRICE_LABELS: dict[int, str] = {
    0: "free",
    1: "$",
    2: "$$",
    3: "$$$",
    4: "$$$$",
}


def _price_label(rank: int) -> str:
    return _PRICE_LABELS.get(rank, str(rank))


def _radius_detail(base: GeoScope, widened: GeoScope) -> str:
    if base.neighborhood and widened.is_city_wide:
        return f"looked beyond {base.neighborhood}, across the city"
    if base.neighborhood:
        return f"looked a bit beyond {base.neighborhood}, {widened.describe()}"
    return f"widened the search area to {widened.describe()}"
