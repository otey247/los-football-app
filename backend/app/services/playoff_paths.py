"""Exact conditional regular-season qualification under Sleeper's auto-seeding.

Scores are integer hundredths, including negative scores. The solver models
final fantasy scores, not player projections or limits on what a lineup can
actually score. A live score is a reference for the remaining-point threshold,
never a lock, lower bound, or an additional completed result.
"""

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from itertools import product
from time import monotonic
from typing import Any

import z3  # type: ignore[import-untyped]

# Bound CPU and response size. On exhaustion return no partial path list or
# guessed verdict. A typical 12-team final week has only 3**6 outcome vectors.
MAX_PATH_VECTORS = 3**9
MAX_ANALYSIS_SECONDS = 12.0
MAX_CHECK_MS = 400
OUTCOMES = "LTW"


class AnalysisLimit(Exception):
    """The configured analysis budget was exceeded."""


def points(value: Any) -> int:
    """Convert the source's two-decimal fantasy score to integer hundredths."""
    try:
        cents = Decimal(str(value)) * 100
        if not cents.is_finite() or cents != cents.to_integral_value():
            raise ValueError("Fantasy score is not expressed in hundredths")
        return int(cents)
    except (InvalidOperation, TypeError, OverflowError) as exc:
        raise ValueError("Invalid fantasy score") from exc


@dataclass
class Standing:
    wins: int = 0
    losses: int = 0
    ties: int = 0
    pf: int = 0
    pa: int = 0

    @property
    def record(self) -> int:
        return 2 * self.wins + self.ties

    def add_result(self, result: int) -> None:
        if result == 2:
            self.wins += 1
        elif result == 1:
            self.ties += 1
        else:
            self.losses += 1


@dataclass(frozen=True)
class Game:
    week: int
    a: int
    b: int
    live_a: int | None = None
    live_b: int | None = None


@dataclass(frozen=True)
class Event:
    week: int
    a: int
    b: int | None  # None = game against weekly league median


@dataclass(frozen=True)
class Rule:
    """A complete outcome vector's qualification test (relative to one team)."""

    kind: str
    ahead: tuple[int, ...] = ()
    tied: tuple[int, ...] = ()


def qualifies(rid: int, ahead: set[int], slots: int, divisions: dict[int, int]) -> bool:
    """Apply Sleeper automatic seeding to a set of teams ranked ahead of rid."""
    if not divisions:
        return len(ahead) < slots
    represented = {divisions[o] for o in ahead}
    if divisions[rid] not in represented:
        return True  # automatic division berth
    wildcards = slots - len(set(divisions.values()))
    return len(ahead) - len(represented) < wildcards


def compress_paths(paths: dict[str, Rule]) -> list[dict[str, Any]]:
    """Merge all three sibling outcomes only when their qualification rule agrees.

    Starting with disjoint full vectors, every replacement covers exactly their
    union. '*' is therefore genuinely irrelevant, even for ties; it is not a
    display-only simplification or a probability estimate.
    """
    width = len(next(iter(paths), ""))
    for pos in range(width):
        groups: dict[tuple[str, Rule], list[str]] = {}
        for vector, rule in paths.items():
            if vector[pos] != "*":
                key = (vector[:pos] + "*" + vector[pos + 1 :], rule)
                groups.setdefault(key, []).append(vector)
        for (merged, rule), vectors in groups.items():
            if len(vectors) == 3:
                for vector in vectors:
                    del paths[vector]
                paths[merged] = rule
    return [
        {
            "outcomes": vector,
            "qualification": rule.kind,
            "record_ahead": list(rule.ahead),
            "record_tied": list(rule.tied),
        }
        for vector, rule in sorted(
            paths.items(),
            key=lambda item: (
                item[1].kind != "guaranteed",
                len(item[0]) - item[0].count("*"),
                item[0],
            ),
        )
    ]


class ScenarioSolver:
    """One request-local integer constraint model; no shared Z3 context."""

    def __init__(
        self,
        standings: dict[int, Standing],
        games: list[Game],
        slots: int,
        divisions: dict[int, int],
        median: bool,
    ) -> None:
        self.standings = standings
        self.ids = sorted(standings)
        self.games = games
        self.slots = slots
        self.divisions = divisions
        self.ctx = z3.Context()
        self.solver = z3.Solver(ctx=self.ctx)
        self.deadline = monotonic() + MAX_ANALYSIS_SECONDS
        self.events: list[Event] = []
        self.results: list[Any] = []
        weeks = sorted({g.week for g in games})
        self.scores = {
            (w, rid): z3.Int(f"score_{w}_{rid}", ctx=self.ctx)
            for w in weeks
            for rid in self.ids
        }
        record_terms: dict[int, list[Any]] = {rid: [] for rid in self.ids}
        win_terms: dict[int, list[Any]] = {rid: [] for rid in self.ids}
        pa_terms: dict[int, list[Any]] = {rid: [] for rid in self.ids}

        def add_event(event: Event, expr: Any) -> None:
            # Named finite-domain terms make the scenario assumptions explicit.
            result = z3.Int(f"result_{len(self.events)}", ctx=self.ctx)
            self.events.append(event)
            self.results.append(result)
            self.solver.add(result == expr)
            record_terms[event.a].append(result)
            win_terms[event.a].append(z3.If(result == 2, 1, 0))
            if event.b is not None:
                record_terms[event.b].append(2 - result)
                win_terms[event.b].append(z3.If(result == 0, 1, 0))

        for game in games:
            a, b = self.scores[game.week, game.a], self.scores[game.week, game.b]
            add_event(
                Event(game.week, game.a, game.b), z3.If(a > b, 2, z3.If(a == b, 1, 0))
            )
            pa_terms[game.a].append(b)
            pa_terms[game.b].append(a)

        if median:
            # For odd and even league sizes a team beats the median iff at
            # least ceil(n/2) teams score strictly less; equality earns a tie.
            half = (len(self.ids) + 1) // 2
            for week in weeks:
                for rid in self.ids:
                    score = self.scores[week, rid]
                    other = [self.scores[week, o] for o in self.ids if o != rid]
                    less = self._sum([z3.If(score > s, 1, 0) for s in other])
                    more = self._sum([z3.If(score < s, 1, 0) for s in other])
                    add_event(
                        Event(week, rid, None),
                        z3.If(less >= half, 2, z3.If(more >= half, 0, 1)),
                    )

        self.record = {
            rid: standings[rid].record + self._sum(record_terms[rid])
            for rid in self.ids
        }
        self.wins = {rid: self._sum(win_terms[rid]) for rid in self.ids}
        self.pf = {
            rid: standings[rid].pf + self._sum([self.scores[w, rid] for w in weeks])
            for rid in self.ids
        }
        self.pa = {
            rid: standings[rid].pa + self._sum(pa_terms[rid]) for rid in self.ids
        }
        self.games_left = {rid: len(record_terms[rid]) for rid in self.ids}

    def _sum(self, terms: list[Any]) -> Any:
        # z3.Sum([]) returns a Python int, which breaks isolated contexts.
        return z3.Sum(terms) if terms else z3.IntVal(0, ctx=self.ctx)

    def qualification(self, rid: int) -> Any:
        ahead = {}
        for o in self.ids:
            if o == rid:
                continue
            # For this team's rank, any subset of fully tied opponents can
            # finish ahead of it by coin toss/custom seeding. No ID fallback.
            coin = z3.Bool(f"coin_{rid}_{o}", ctx=self.ctx)
            ahead[o] = z3.Or(
                self.record[o] > self.record[rid],
                z3.And(
                    self.record[o] == self.record[rid],
                    z3.Or(
                        self.pf[o] > self.pf[rid],
                        z3.And(
                            self.pf[o] == self.pf[rid],
                            z3.Or(
                                self.pa[o] > self.pa[rid],
                                z3.And(self.pa[o] == self.pa[rid], coin),
                            ),
                        ),
                    ),
                ),
            )
        total = self._sum([z3.If(a, 1, 0) for a in ahead.values()])
        if not self.divisions:
            return total < self.slots
        groups = {
            div: [a for o, a in ahead.items() if self.divisions[o] == div]
            for div in sorted(set(self.divisions.values()))
        }
        represented = {
            div: z3.Or(*values) if values else z3.BoolVal(False, ctx=self.ctx)
            for div, values in groups.items()
        }
        # Each division represented among the teams ahead contributes exactly
        # one automatic seed. Everyone else ahead competes for a wildcard.
        wildcard_ahead = total - self._sum(
            [z3.If(a, 1, 0) for a in represented.values()]
        )
        return z3.Or(
            z3.Not(represented[self.divisions[rid]]),
            wildcard_ahead < self.slots - len(groups),
        )

    def check(self, *assumptions: Any) -> bool:
        remaining_ms = int((self.deadline - monotonic()) * 1000)
        if remaining_ms <= 0:
            raise AnalysisLimit("Scenario analysis reached its time limit.")
        self.solver.set(timeout=max(1, min(MAX_CHECK_MS, remaining_ms)))
        result = self.solver.check(*assumptions)
        if result == z3.unknown:
            raise AnalysisLimit(
                "The solver could not prove a result within its time limit."
            )
        return bool(result == z3.sat)

    def verdict(self, qualification: Any, *assumptions: Any) -> str:
        if not self.check(*assumptions, qualification):
            return "eliminated"
        if not self.check(*assumptions, z3.Not(qualification)):
            return "clinched"
        return "in_contention"

    def summary(self, rid: int) -> dict[str, Any]:
        q = self.qualification(rid)
        status = self.verdict(q)
        result: dict[str, Any] = {
            "status": status,
            "clinch_magic_number": None,
            "if_scores_hold": None,
        }
        # A magic number is a sufficient number of own additional wins, not
        # an independent bound on rivals. Check the actual shared schedule.
        if status == "in_contention":
            try:
                if not self.check(z3.Not(q), self.wins[rid] >= self.games_left[rid]):
                    low, high = 1, self.games_left[rid]
                    while low < high:
                        mid = (low + high) // 2
                        if self.check(z3.Not(q), self.wins[rid] >= mid):
                            low = mid + 1
                        else:
                            high = mid
                    result["clinch_magic_number"] = low
            except AnalysisLimit:
                pass  # the proven status remains valid; omit unproved magic
        if self.games and all(
            g.live_a is not None and g.live_b is not None for g in self.games
        ):
            fixed = []
            for game in self.games:
                fixed.extend(
                    [
                        self.scores[game.week, game.a] == game.live_a,
                        self.scores[game.week, game.b] == game.live_b,
                    ]
                )
            try:
                result["if_scores_hold"] = self.verdict(q, *fixed)
            except AnalysisLimit:
                pass
        return result

    def _records(self, vector: str) -> dict[int, int]:
        result = {rid: st.record for rid, st in self.standings.items()}
        for event, ch in zip(self.events, vector, strict=True):
            value = OUTCOMES.index(ch)
            result[event.a] += value
            if event.b is not None:
                result[event.b] += 2 - value
        return result

    def paths(self, rid: int, status: str) -> dict[str, Any]:
        if status == "clinched":
            return {
                "paths": [
                    {
                        "outcomes": "*" * len(self.events),
                        "qualification": "guaranteed",
                        "record_ahead": [],
                        "record_tied": [],
                    }
                ],
                "paths_complete": True,
            }
        if status == "eliminated":
            return {"paths": [], "paths_complete": True}
        q = self.qualification(rid)
        paths: dict[str, Rule] = {}
        has_median = any(e.b is None for e in self.events)

        def rule_for(vector: str) -> Rule:
            records = self._records(vector)
            return Rule(
                "tiebreaker",
                tuple(o for o in self.ids if records[o] > records[rid]),
                tuple(o for o in self.ids if o != rid and records[o] == records[rid]),
            )

        if 3 ** len(self.events) <= MAX_PATH_VECTORS:
            # For a small slate, simple enumeration with record-only pruning
            # is faster than repeated queries about partial assignments.
            for chars in product(OUTCOMES, repeat=len(self.events)):
                if monotonic() >= self.deadline:
                    raise AnalysisLimit("Scenario analysis reached its time limit.")
                vector = "".join(chars)
                rule = rule_for(vector)
                ahead, tied = set(rule.ahead), set(rule.tied)
                if not qualifies(rid, ahead, self.slots, self.divisions):
                    continue
                assumptions = [
                    expr == OUTCOMES.index(ch)
                    for expr, ch in zip(self.results, vector, strict=True)
                ]
                # Median outcomes must be consistent with the same score
                # variables as head-to-head results, including exact ties.
                if has_median and not self.check(*assumptions):
                    continue
                if qualifies(rid, ahead | tied, self.slots, self.divisions):
                    paths[vector] = Rule("guaranteed")
                    continue
                verdict = self.verdict(q, *assumptions)
                if verdict == "clinched":
                    paths[vector] = Rule("guaranteed")
                elif verdict == "in_contention":
                    paths[vector] = rule
        else:
            # On larger slates prove whole subtrees at once. Own games are
            # considered first to find short win-and-in or win-and-help rules.
            # Never publish the incomplete prefix of an exhausted search.
            order = sorted(
                range(len(self.events)),
                key=lambda i: (
                    rid not in (self.events[i].a, self.events[i].b),
                    i,
                ),
            )
            vector_chars = ["*"] * len(self.events)
            nodes = 0

            def visit(depth: int, assumptions: list[Any]) -> None:
                nonlocal nodes
                nodes += 1
                if nodes > MAX_PATH_VECTORS:
                    raise AnalysisLimit(
                        "Too many unresolved results to list every exact path. Check back closer to the playoffs."
                    )
                verdict = self.verdict(q, *assumptions)
                if verdict == "eliminated":
                    return
                vector = "".join(vector_chars)
                if verdict == "clinched":
                    paths[vector] = Rule("guaranteed")
                elif depth == len(order):
                    paths[vector] = rule_for(vector)
                else:
                    i = order[depth]
                    for value, char in enumerate(OUTCOMES):
                        vector_chars[i] = char
                        visit(depth + 1, [*assumptions, self.results[i] == value])
                    vector_chars[i] = "*"

            visit(0, [])

        return {"paths": compress_paths(paths), "paths_complete": True}
