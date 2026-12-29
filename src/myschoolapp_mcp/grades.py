"""Grade math on a hydrategradebook response. Pure: no network, no env.

Two calculation methods have been verified against live posted grades:

- 3, weighted categories: each category's percent is points earned over points
  possible, and the category percents are averaged by the teacher's weights
  over the categories that have a graded item.
- 1, total points: all points earned over all points possible.

In both, every assignment first gets multiplied by its own `Factor` (a teacher
can count a 100-point quiz as 60 points).
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import date
from typing import Any

from .errors import UserError
from .formatting import (
    SENTINEL,
    clean_text,
    clip,
    drop_empty,
    fmt_pct,
    friendly_date,
    or_none,
    parse_assignment_date,
    strip_html,
    to_float,
)

TOTAL_POINTS = 1
WEIGHTED = 3
METHOD_NAMES = {TOTAL_POINTS: "total points", WEIGHTED: "weighted categories"}

# Posted grades are rounded to two decimals.
TOLERANCE = 0.05


@dataclass(frozen=True)
class Item:
    """One gradebook assignment with this student's result."""

    index_id: Any
    title: str
    category_id: Any
    category: str
    due: str | None
    max_points: float | None
    earned: float | None = None  # None until graded
    factor: float = 1.0
    extra_credit: bool = False
    exempt: bool = False
    dropped: bool = False
    counts: bool = True
    comment: str | None = None
    flags: tuple[str, ...] = ()

    @property
    def open(self) -> bool:
        """Still to be graded, and will count once it is."""
        return self.counts and not self.exempt and self.earned is None

    @property
    def percent(self) -> float | None:
        if self.earned is None or not self.max_points:
            return None
        return round(self.earned / self.max_points * 100, 2)


@dataclass(frozen=True)
class Category:
    id: Any
    name: str
    weight: float | None  # as the teacher set it; None in total-points classes
    drop: int = 0


@dataclass(frozen=True)
class Book:
    """A section's gradebook for one marking period."""

    items: list[Item]
    categories: dict[Any, Category]
    method: int | None
    posted: float | None
    posted_display: str | None


# ---------------------------------------------------------------------------
# Reading the API response
# ---------------------------------------------------------------------------


def roster_row(body: dict[str, Any], student_id: Any) -> dict[str, Any] | None:
    """This student's row; None when the gradebook doesn't include them."""
    roster = body.get("Roster")
    for row in roster if isinstance(roster, list) else []:
        if isinstance(row, dict) and str(row.get("StudentUserId")) == str(student_id):
            return row
    return None


def _drop_count(raw: Any) -> int:
    return raw if isinstance(raw, int) and raw > 0 and raw != SENTINEL else 0


# Setup rows are named 'Midterm Exam (MEx)', assignments just 'Midterm Exam'.
_ABBREVIATION = re.compile(r"\s*\([^()]*\)$")


def read_book(
    body: dict[str, Any],
    student_id: Any,
    setup: list[dict[str, Any]] | None = None,
    marking_period_id: Any = None,
) -> Book:
    """Parse hydrategradebook, plus SetupGet's category list when available.

    The setup rows are the only place that shows categories without any
    assignment yet, typically the exam everyone wants to plan for.
    """
    me = roster_row(body, student_id) or {}
    grades = {
        g.get("AssignmentId"): g
        for g in me.get("AssignmentGrades") or []
        if isinstance(g, dict)
    }
    items: list[Item] = []
    categories: dict[Any, Category] = {}
    method = (body.get("Summary") or {}).get("CalculationMethod")
    for a in body.get("Assignments") or []:
        if not isinstance(a, dict):
            continue
        type_id = a.get("AssignmentTypeId")
        name = clean_text(a.get("AssignmentType") or "")
        if a.get("IncCumGrade"):
            categories.setdefault(
                type_id,
                Category(
                    type_id,
                    name,
                    to_float(a.get("Weight")),
                    _drop_count(a.get("NumberToDrop")),
                ),
            )
        items.append(_read_item(a, grades.get(a.get("AssignmentId")) or {}, name))

    for row in setup or []:
        if row.get("MarkingPeriodId") != marking_period_id:
            continue
        type_id, weight = row.get("AssignmentTypeId"), to_float(row.get("Weight"))
        method = method or row.get("CalcMethod")
        if type_id in categories or weight:
            categories[type_id] = Category(
                type_id,
                _ABBREVIATION.sub("", clean_text(row.get("AssignmentType") or "")),
                weight,
                _drop_count(row.get("NumToDrop")),
            )

    posted = to_float(me.get("SectionGrade"))
    book = Book(
        items,
        categories,
        method,
        posted,
        or_none(me.get("SectionGradeDisplay")) if posted is not None else None,
    )
    return replace(book, method=_settle_method(book))


def _read_item(a: dict[str, Any], g: dict[str, Any], category: str) -> Item:
    # PointsEarned is absent (not null) until graded; or_none keeps a real 0.
    # A score the teacher has not published stays hidden here too.
    published = a.get("PublishGrade") is not False
    earned = to_float(or_none(g.get("PointsEarned"))) if published else None
    factor = to_float(a.get("Factor"))
    return Item(
        index_id=a.get("AssignmentIndexId"),
        title=clean_text(a.get("AbbrDescription") or a.get("AssignShort") or ""),
        category_id=a.get("AssignmentTypeId"),
        category=category,
        # DateDue is '01/11', without a year; SortDateDue is the full date.
        due=a.get("SortDateDue") or a.get("DateDue"),
        max_points=to_float(a.get("MaxPoints")),
        earned=earned,
        factor=1.0 if factor is None else factor,
        extra_credit=bool(a.get("ExtraCredit")),
        exempt=bool(g.get("Exempt")),
        dropped=bool(g.get("Dropped")),
        counts=bool(a.get("IncCumGrade")),
        comment=strip_html(g.get("Comment")) if published else None,
        flags=tuple(f for f in ("Missing", "Late", "Incomplete") if g.get(f)),
    )


def _settle_method(book: Book) -> int:
    """Use the method the school states; for one we don't know, the one that fits."""
    if book.method in METHOD_NAMES:
        return book.method
    weighted = any(c.weight for c in book.categories.values())
    order = [WEIGHTED, TOTAL_POINTS] if weighted else [TOTAL_POINTS]
    for method in order:
        if matches(compute(replace(book, method=method)).grade, book.posted):
            return method
    return order[0]


# ---------------------------------------------------------------------------
# Computing a grade
# ---------------------------------------------------------------------------


@dataclass
class CategoryResult:
    category: Category
    earned: float = 0.0
    possible: float = 0.0
    graded: int = 0
    dropped: list[Item] | None = None
    share: float = 0.0  # percent of the current grade this category makes up

    @property
    def percent(self) -> float | None:
        return self.earned / self.possible * 100 if self.possible else None

    @property
    def contribution(self) -> float:
        return self.share * (self.percent or 0.0) / 100


@dataclass
class Result:
    grade: float | None
    categories: dict[Any, CategoryResult]


def matches(computed: float | None, posted: float | None) -> bool:
    return (
        computed is not None
        and posted is not None
        and abs(computed - posted) < TOLERANCE
    )


def _split_dropped(
    scored: list[Item], drop: int, trust_flags: bool
) -> tuple[list[Item], list[Item]]:
    """Separate the lowest scores the teacher's drop rule removes."""
    flagged = [i for i in scored if i.dropped]
    if flagged and (trust_flags or not drop):
        return [i for i in scored if not i.dropped], flagged
    if not drop or len(scored) <= drop:
        return scored, []
    # Rank by ratio so a 5-point miss doesn't outrank a 100-point one.
    ranked = sorted(
        scored, key=lambda i: i.earned / i.max_points if i.max_points else 1.0
    )
    return ranked[drop:], ranked[:drop]


def compute(book: Book, *, trust_flags: bool = True) -> Result:
    """Recompute the grade from its parts.

    `trust_flags` uses the school's own record of which scores were dropped.
    Turn it off for hypothetical scores, which can change what gets dropped.
    """
    results = {cid: CategoryResult(cat) for cid, cat in book.categories.items()}
    for cid, result in results.items():
        scored = [
            i
            for i in book.items
            if i.category_id == cid
            and i.counts
            and not i.exempt
            and i.earned is not None
        ]
        kept, result.dropped = _split_dropped(scored, result.category.drop, trust_flags)
        result.graded = len(scored)
        for i in kept:
            result.earned += i.earned * i.factor
            if not i.extra_credit:
                result.possible += (i.max_points or 0.0) * i.factor

    if book.method == TOTAL_POINTS:
        possible = sum(r.possible for r in results.values())
        if not possible:
            return Result(None, results)
        for r in results.values():
            r.share = r.possible / possible * 100
        earned = sum(r.earned for r in results.values())
        return Result(earned / possible * 100, results)

    # A category without a graded item holds no weight yet, or an empty
    # "Final Exam" would drag the grade toward zero.
    active = [r for r in results.values() if r.possible]
    total = sum(r.category.weight or 0.0 for r in active)
    if not total:
        return Result(None, results)
    for r in active:
        r.share = (r.category.weight or 0.0) / total * 100
    return Result(sum(r.contribution for r in active), results)


# ---------------------------------------------------------------------------
# Tool output
# ---------------------------------------------------------------------------


def breakdown(book: Book, today: date, *, include_ungraded: bool = True) -> dict:
    """What a grade is made of, checked against the posted one."""
    result = compute(book)
    grade = result.grade
    row: dict[str, Any] = {
        "posted_grade": book.posted,
        "posted_grade_display": book.posted_display or fmt_pct(book.posted),
        "computed_grade": _r(grade),
        "verified": matches(grade, book.posted),
        "delta": None,
        "calculation": METHOD_NAMES[book.method],
        "categories": [],
    }
    if book.posted is None:
        # Nothing published yet — no claim to verify against, so this is not
        # a mismatch. Say so rather than implying the math is wrong.
        row["note"] = "no grade posted for this class yet"
    elif grade is not None:
        row["delta"] = _r(grade - book.posted)

    open_items = [i for i in book.items if i.open]
    for cid, r in sorted(
        result.categories.items(),
        key=lambda kv: (-(kv[1].category.weight or 0.0), kv[1].category.name),
    ):
        waiting = [i for i in open_items if i.category_id == cid]
        cat = {
            "category": r.category.name,
            "counts_now_pct": _r(r.share),
            "percent": _r(r.percent),
            "contribution": _r(r.contribution),
            "points_earned": _r(r.earned),
            "points_possible": _r(r.possible),
            "graded_count": r.graded,
            "ungraded_count": len(waiting),
            "ungraded_points": _r(
                sum(
                    (i.max_points or 0.0) * i.factor
                    for i in waiting
                    if not i.extra_credit
                )
            ),
        }
        if book.method == WEIGHTED:
            cat["weight"] = r.category.weight
        if r.category.drop:
            cat["drop_lowest"] = r.category.drop
        if r.dropped:
            cat["dropped"] = [
                drop_empty({"title": i.title, "score": _score(i)}) for i in r.dropped
            ]
        row["categories"].append(cat)

    if book.method == WEIGHTED:
        later = {
            r.category.name: r.category.weight
            for r in result.categories.values()
            if not r.possible and r.category.weight
        }
        if later:
            row["not_counted_yet"] = later
    if include_ungraded:
        row["ungraded"] = [_open_item(i, today) for i in open_items]
    return row


def _r(value: float | None) -> float | None:
    return None if value is None else round(value, 2)


def _num(value: float) -> str:
    return f"{value:g}"


def _label(i: Item) -> str:
    return clip(i.title, 60) or "(untitled)"


def _score(i: Item) -> str:
    return f"{_num(i.earned)}/{_num(i.max_points or 0)}"


def _open_item(i: Item, today: date) -> dict[str, Any]:
    due = parse_assignment_date(i.due)
    return drop_empty(
        {
            "title": i.title,
            "assignment_index_id": i.index_id,
            "due": friendly_date(i.due),
            "past_due": bool(due and due < today),
            "category": i.category,
            "max_points": i.max_points,
            "factor": i.factor if i.factor != 1 else None,
            "extra_credit": i.extra_credit,
        }
    )


def graded_rows(book: Book) -> list[tuple[date | None, dict[str, Any]]]:
    """Every graded item as (due date, row), for a recent-grades list."""
    return [
        (
            parse_assignment_date(i.due),
            drop_empty(
                {
                    "title": i.title,
                    "assignment_index_id": i.index_id,
                    "due": friendly_date(i.due, time=False),
                    "category": i.category,
                    "score": _score(i),
                    "percent": i.percent,
                    "comment": i.comment,
                    "flags": [f.lower() for f in i.flags],
                    "factor": i.factor if i.factor != 1 else None,
                    "extra_credit": i.extra_credit,
                    "exempt": i.exempt,
                    "dropped": i.dropped,
                    "not_in_grade": not i.counts,
                }
            ),
        )
        for i in book.items
        if i.earned is not None
    ]


# ---------------------------------------------------------------------------
# What-if
# ---------------------------------------------------------------------------

_PLACEHOLDER = "placeholder"
_OUTCOMES = (60, 70, 80, 90, 100)


def _placeholder(category: Category, points: float = 100.0) -> Item:
    return Item(
        index_id=(_PLACEHOLDER, category.id),
        title=category.name,
        category_id=category.id,
        category=category.name,
        due=None,
        max_points=points,
    )


def _pick(name: str, options: list[Any], label: Callable[[Any], str]) -> list[Any]:
    """Options whose label equals `name`, else those containing it."""
    wanted = name.casefold().strip()
    exact = [o for o in options if label(o).casefold() == wanted]
    return exact or [o for o in options if wanted in label(o).casefold()]


def _targets(name: str, score: Any, book: Book) -> list[Item]:
    """The items a caller means by `name`, each of which can move the grade."""
    found = _named(name, score, book)
    for i in found:
        if not i.max_points:
            raise UserError(f"{i.title!r} has no point value in the gradebook yet.")
        if i.exempt or not i.counts:
            raise UserError(f"{i.title!r} doesn't count toward the grade.")
    return found


def _named(name: str, score: Any, book: Book) -> list[Item]:
    """An assignment, by id or title, or a whole category.

    A category the teacher set up but hasn't used yet becomes a placeholder
    item, so an exam can be planned for before it is in the gradebook.
    """
    by_id = [i for i in book.items if str(i.index_id) == name.strip()]
    if by_id:
        return by_id
    waiting = [i for i in book.items if i.open]
    graded = [i for i in book.items if i.counts and i.earned is not None]
    cats = list(book.categories.values())
    for options, label in (
        (waiting, lambda i: i.title),
        (cats, lambda c: c.name),
        (graded, lambda i: i.title),
    ):
        found = _pick(name, options, label)
        if len(found) > 1:
            raise UserError(
                f"{name!r} matches several: {', '.join(repr(label(o)) for o in found)}."
                " Use the full title or an assignment_index_id."
            )
        if found and isinstance(found[0], Category):
            return _category_targets(found[0], score, book)
        if found:
            return found
    raise UserError(
        f"Nothing in this class matches {name!r}. "
        f"Ungraded: {[i.title for i in waiting]}. "
        f"Categories: {[c.name for c in cats]}."
    )


def _category_targets(category: Category, score: Any, book: Book) -> list[Item]:
    mine = [i for i in book.items if i.category_id == category.id and i.counts]
    waiting = [i for i in mine if i.open and not i.extra_credit]
    if waiting:
        return waiting
    points = _parse_score(score)[1] if score is not None else None
    if points:
        return [_placeholder(category, points)]
    if book.method == WEIGHTED and not any(i.earned is not None for i in mine):
        return [_placeholder(category)]  # The only item, so its size is moot.
    raise UserError(
        f"No {category.name!r} work is waiting for a grade, and how much a new one "
        "would move the grade depends on its size. Pass it in what_if as points, "
        "e.g. '45/50'."
    )


def _parse_score(score: float | str) -> tuple[float, float | None]:
    """90 or '90%' -> (90, None) percent; '45/50' -> (45, 50) points."""
    earned, slash, possible = str(score).strip().removesuffix("%").partition("/")
    try:
        value, points = float(earned), float(possible) if slash else None
    except ValueError:
        value, points = math.nan, None
    # isfinite, because float() also accepts "nan" and "inf".
    if not math.isfinite(value) or value < 0 or (slash and not 0 < points < math.inf):
        raise UserError(
            f"Can't read the score {score!r}. Use a percent or 'earned/max'."
        )
    return value, points


def _with_scores(book: Book, scores: dict[Any, tuple[Item, float]]) -> Book:
    """The book with hypothetical percents, as {index id: (item, percent)}."""
    items = [
        replace(i, earned=scores[i.index_id][1] / 100 * (i.max_points or 0.0))
        if i.index_id in scores
        else i
        for i in book.items
    ]
    known = {i.index_id for i in book.items}
    items += [
        replace(i, earned=pct / 100 * (i.max_points or 0.0))
        for key, (i, pct) in scores.items()
        if key not in known
    ]
    return replace(book, items=items)


def project(
    book: Book,
    *,
    what_if: dict[str, float | str] | None = None,
    solve_for: str | None = None,
    target: float | None = None,
) -> dict[str, Any]:
    """Grade with hypothetical scores, and the score needed for a target."""
    baseline = compute(book)
    if book.posted is not None and not matches(baseline.grade, book.posted):
        raise UserError(
            f"Not projecting: the posted grade is {fmt_pct(book.posted)} but its "
            f"parts add up to {fmt_pct(baseline.grade)}, so this teacher's scheme "
            "isn't fully visible and any projection would be wrong."
        )

    assumed: dict[Any, tuple[Item, float]] = {}
    shown: list[dict[str, Any]] = []
    for name, score in (what_if or {}).items():
        value, points = _parse_score(score)
        percent = value / points * 100 if points else value
        for i in _targets(name, score, book):
            assumed[i.index_id] = (i, percent)
            shown.append({"item": _label(i), "percent": _r(percent)})

    out: dict[str, Any] = {
        "current_grade": book.posted if book.posted is not None else _r(baseline.grade),
        "calculation": METHOD_NAMES[book.method],
    }
    if book.posted is None:
        out["unverified"] = "No grade is posted yet to check the calculation against."
    if shown:
        out["assumed"] = shown
        grade = compute(_with_scores(book, assumed), trust_flags=False).grade
        out["projected_grade"] = _r(grade)

    solving = solve_for is not None or target is not None
    unknown = _unknowns(book, solve_for, assumed) if solving or not shown else []
    if unknown:

        def at(percent: float) -> float:
            scores = assumed | {i.index_id: (i, percent) for i in unknown}
            result = compute(_with_scores(book, scores), trust_flags=False)
            return result.grade or 0.0

        out["solving_for"] = [_label(i) for i in unknown]
        if target is not None:
            out["target"] = target
            out |= _needed(at, target, unknown)
        out["if_you_score"] = {f"{p}%": _r(at(p)) for p in _OUTCOMES}
    elif not shown or solving:
        out["note"] = "Nothing is left to be graded in this class."

    left_out = _left_out(book, assumed.keys() | {i.index_id for i in unknown})
    if left_out:
        out["not_included"] = left_out
    return out


def _remaining(book: Book) -> list[Item]:
    """Everything that can still change the grade, unused categories included."""
    items = [i for i in book.items if i.open and not i.extra_credit and i.max_points]
    if book.method == WEIGHTED:
        used = {i.category_id for i in book.items if i.counts and not i.exempt}
        items += [
            _placeholder(c)
            for c in book.categories.values()
            if c.weight and c.id not in used
        ]
    return items


def _unknowns(book: Book, solve_for: str | None, assumed: dict[Any, Any]) -> list[Item]:
    if solve_for is None:
        return [i for i in _remaining(book) if i.index_id not in assumed]
    found = [i for i in _targets(solve_for, None, book) if i.index_id not in assumed]
    if not found:
        raise UserError(f"{solve_for!r} already has a score in what_if.")
    return found


def _left_out(book: Book, used: Iterable[Any]) -> list[str]:
    used = set(used)
    return [_label(i) for i in _remaining(book) if i.index_id not in used]


def _needed(
    at: Callable[[float], float], target: float, unknown: list[Item]
) -> dict[str, Any]:
    """Lowest percent on the unknown work that reaches the target."""
    low, high = 0.0, 1000.0
    if at(low) >= target:
        return {"needed_percent": 0.0, "reachable": True, "note": "Already secured."}
    if at(high) < target:
        return {"needed_percent": None, "reachable": False, "best_case": _r(at(100))}
    # The grade never falls as a score rises, drop rules included.
    for _ in range(60):
        middle = (low + high) / 2
        low, high = (low, middle) if at(middle) >= target else (middle, high)
    percent = math.ceil(round(high * 100, 4)) / 100
    out: dict[str, Any] = {
        "needed_percent": percent,
        "reachable": percent <= 100,
    }
    if percent > 100:
        out["best_case"] = _r(at(100))
    only = unknown[0] if len(unknown) == 1 else None
    if only and not isinstance(only.index_id, tuple) and only.max_points:
        points = math.ceil(round(percent * only.max_points / 10, 4)) / 10
        out["needed_points"] = f"{_num(points)}/{_num(only.max_points)}"
    return out
