"""Deterministic playoff engine tests, independent of PostgreSQL and Sleeper."""

from itertools import product
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routes.matchup import router
from app.services import sleeper as svc
from app.services.matchup import clinch_scenarios
from app.services.playoff_paths import (
    Game,
    ScenarioSolver,
    Standing,
    qualifies,
)


def test_shared_rivals_cannot_both_win_clinch_and_elimination() -> None:
    st = {1: Standing(5, 5), 2: Standing(4, 6), 3: Standing(4, 6), 4: Standing(0, 10)}
    gs = [Game(11, 1, 4), Game(11, 2, 3)]
    assert ScenarioSolver(st, gs, 2, {}, False).summary(1)["status"] == "clinched"

    # The two rivals start tied with the target's maximum. They play each
    # other, so at least one MUST finish ahead, even if the game is tied.
    st = {1: Standing(4, 6), 2: Standing(5, 5), 3: Standing(5, 5), 4: Standing(0, 10)}
    assert ScenarioSolver(st, gs, 1, {}, False).summary(1)["status"] == "eliminated"


def test_direct_matchup_tie_cannot_erase_pf_deficit() -> None:
    st = {1: Standing(5, 5, pf=20000), 2: Standing(5, 5, pf=20001)}
    model = ScenarioSolver(st, [Game(11, 1, 2)], 1, {}, False)
    assert model.summary(1)["clinch_magic_number"] == 1
    assert model.paths(1, "in_contention")["paths"] == [
        {
            "outcomes": "W",
            "qualification": "guaranteed",
            "record_ahead": [],
            "record_tied": [],
        }
    ]


def test_final_ranks_half_win_then_pf_pa_then_unresolved_coin() -> None:
    st = {
        1: Standing(5, 4, 1, 10000, 10001),
        2: Standing(5, 4, 1, 10000, 10000),
        3: Standing(5, 5, 0, 99999, 99999),
        4: Standing(5, 4, 1, 9999, 99999),
    }
    m = ScenarioSolver(st, [], 1, {}, False)
    assert [m.summary(i)["status"] for i in st] == [
        "clinched",
        "eliminated",
        "eliminated",
        "eliminated",
    ]
    st[2].pa = st[1].pa
    m = ScenarioSolver(st, [], 1, {}, False)
    assert m.summary(1)["status"] == m.summary(2)["status"] == "in_contention"
    assert m.paths(1, "in_contention")["paths"][0]["qualification"] == "tiebreaker"


def test_division_winner_qualifies_over_better_wildcard_record() -> None:
    st = {
        1: Standing(10, 0),
        2: Standing(9, 1),
        3: Standing(8, 2),
        4: Standing(1, 9),
        5: Standing(0, 10),
        6: Standing(0, 10),
    }
    div = {1: 1, 2: 1, 3: 1, 4: 2, 5: 2, 6: 2}
    m = ScenarioSolver(st, [], 3, div, False)
    assert m.summary(4)["status"] == "clinched"
    assert m.summary(2)["status"] == "clinched"
    assert m.summary(3)["status"] == "eliminated"


@pytest.mark.parametrize("median", [False, True])
@pytest.mark.parametrize("divisions", [{}, {1: 1, 2: 1, 3: 2, 4: 2}])
def test_paths_agree_with_independent_score_oracle(
    median: bool, divisions: dict[int, int]
) -> None:
    # Two possible winners per real matchup plus ties, median outcomes when
    # enabled, and many different final score orderings. For every concrete
    # score assignment, compare the compressed condition with independently
    # sorted standings (a fixed possible coin-toss order for exact ties).
    st = {
        1: Standing(2, 2, pf=100, pa=80),
        2: Standing(3, 1, pf=101, pa=79),
        3: Standing(2, 2, pf=99, pa=81),
        4: Standing(1, 3, pf=102, pa=82),
    }
    gs = [Game(5, 1, 2), Game(5, 3, 4)]
    slots = 2
    m = ScenarioSolver(st, gs, slots, divisions, median)
    paths = m.paths(1, m.summary(1)["status"])["paths"]
    assert paths
    opponent = {1: 2, 2: 1, 3: 4, 4: 3}
    for scores in product(range(-1, 4), repeat=4):
        score = dict(zip(st, scores, strict=True))
        sorted_scores = sorted(scores)
        median2 = sorted_scores[1] + sorted_scores[2]

        def outcome(a: int, b: int) -> int:
            return 2 if a > b else 1 if a == b else 0

        vector = "".join(
            "LTW"[
                outcome(score[e.a], score[e.b])
                if e.b is not None
                else outcome(2 * score[e.a], median2)
            ]
            for e in m.events
        )
        record = {
            rid: st[rid].record
            + outcome(score[rid], score[opponent[rid]])
            + (outcome(2 * score[rid], median2) if median else 0)
            for rid in st
        }
        order = sorted(
            st,
            key=lambda rid: (
                record[rid],
                st[rid].pf + score[rid],
                st[rid].pa + score[opponent[rid]],
                -rid,
            ),
            reverse=True,
        )
        if divisions:
            division_winners = [
                next(rid for rid in order if divisions[rid] == div)
                for div in sorted(set(divisions.values()))
            ]
            expected = (
                1
                in (
                    division_winners
                    + [rid for rid in order if rid not in division_winners]
                )[:slots]
            )
        else:
            expected = 1 in order[:slots]
        matches = [
            p
            for p in paths
            if all(
                a == "*" or a == b for a, b in zip(p["outcomes"], vector, strict=True)
            )
        ]
        assert len(matches) <= 1, (vector, matches)
        actual = False
        if matches:
            path = matches[0]
            if path["qualification"] == "guaranteed":
                actual = True
            else:
                ahead = set(order[: order.index(1)])
                assert set(path["record_ahead"]) <= ahead
                assert ahead <= set(path["record_ahead"]) | set(path["record_tied"])
                actual = qualifies(1, ahead, slots, divisions)
        assert actual == expected, (scores, vector, matches)


def test_mult_week_shared_score_constraints() -> None:
    # Same two teams play twice. If both games are draws their PF difference
    # cannot change; no score assignment can qualify team 1 on that path.
    st = {1: Standing(4, 4, pf=100), 2: Standing(4, 4, pf=101)}
    m = ScenarioSolver(st, [Game(9, 1, 2), Game(10, 1, 2)], 1, {}, False)
    paths = m.paths(1, "in_contention")["paths"]
    assert not any(
        all(a == "*" or a == b for a, b in zip(p["outcomes"], "TT", strict=True))
        for p in paths
    )
    assert any(
        p["outcomes"] == "WL" and p["qualification"] == "tiebreaker" for p in paths
    )


def test_median_result_cannot_conflict_with_head_to_head() -> None:
    st = {i: Standing(2, 2) for i in range(1, 5)}
    m = ScenarioSolver(st, [Game(3, 1, 2), Game(3, 3, 4)], 2, {}, True)
    paths = m.paths(1, "in_contention")["paths"]
    # Team 1 cannot lose the median while beating team 2 if team 2 beats median.
    impossible = "WLLWLT"
    assert not any(
        all(a == "*" or a == b for a, b in zip(p["outcomes"], impossible, strict=True))
        for p in paths
    )


@pytest.fixture
def league(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A regular season with the final week in progress and two playoff seats."""
    data: dict[str, Any] = {
        "league": {
            "season": "2026",
            "settings": {
                "playoff_week_start": 3,
                "playoff_teams": 2,
                "last_scored_leg": 2,
            },
        },
        "state": {"season": "2026", "season_type": "regular", "week": 2},
        "weeks": {
            1: [
                {
                    "roster_id": 1,
                    "matchup_id": 1,
                    "points": 90,
                    "custom_points": 100.01,
                },
                {"roster_id": 2, "matchup_id": 1, "points": 100},
                {"roster_id": 3, "matchup_id": 2, "points": 100.02},
                {"roster_id": 4, "matchup_id": 2, "points": 100},
            ],
            2: [
                {"roster_id": 1, "matchup_id": 2, "points": 80},
                {"roster_id": 3, "matchup_id": 2, "points": 90},
                {"roster_id": 2, "matchup_id": 1, "points": 120},
                {"roster_id": 4, "matchup_id": 1, "points": 100},
            ],
        },
    }
    monkeypatch.setattr(svc, "get_league", lambda _lid: data["league"])
    monkeypatch.setattr(svc, "get_nfl_state", lambda: data["state"])
    monkeypatch.setattr(
        svc,
        "get_rosters",
        lambda _lid: [{"roster_id": rid, "owner_id": str(rid)} for rid in range(1, 5)],
    )
    monkeypatch.setattr(
        svc,
        "get_users",
        lambda _lid: [
            {
                "user_id": str(rid),
                "display_name": f"Owner {rid}",
                "metadata": {"team_name": f"Team {rid}"},
            }
            for rid in range(1, 5)
        ],
    )
    monkeypatch.setattr(
        svc, "get_matchups", lambda _lid, week: data["weeks"].get(week, [])
    )
    return data


def test_existing_endpoint_live_score_correction_cutoff_and_threshold(
    league: dict[str, Any],
) -> None:
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    with TestClient(app) as client:
        resp = client.get(
            "/api/v1/matchup/clinch-scenarios?league_id=fixture&roster_id=1"
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["through_week"] == 1
        assert body["live_week"] == 2
        assert body["selected_roster_id"] == 1
        team = next(t for t in body["teams"] if t["roster_id"] == 1)
        assert team["display_name"] == "Team 1"
        assert team["wins"] == 1 and team["losses"] == 0
        assert team["points_for"] == 100.01
        assert team["reference_points_for"] == 180.01
        assert team["if_scores_hold"] == "eliminated"
        assert team["status"] == "in_contention"
        assert body["paths_complete"]
        gap = next(t for t in body["score_thresholds"] if t["roster_id"] == 2)
        assert gap["pf_delta_to_tie"] == 39.99
        assert (
            client.get(
                "/api/v1/matchup/clinch-scenarios?league_id=fixture&roster_id=99"
            ).status_code
            == 400
        )

    league["state"]["week"] = 3
    final = clinch_scenarios("fixture", roster_id=1)
    assert final["through_week"] == 2 and final["events"] == []
    assert (
        next(t for t in final["teams"] if t["roster_id"] == 1)["status"] == "eliminated"
    )
    historical = clinch_scenarios("fixture", current_week=1, roster_id=1)
    assert historical["through_week"] == 1 and historical["live_week"] is None
    assert historical["events"][0]["current_points"] is None


def test_missing_or_failed_schedule_never_claims_elimination(
    league: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    league["weeks"][2].pop()
    data = clinch_scenarios("fixture")
    assert not data["analysis_available"]
    assert not data["paths_complete"]
    assert all(t["status"] == "unknown" for t in data["teams"])

    def failed(_lid: str, week: int) -> list[dict[str, Any]]:
        raise httpx.ConnectError(f"week {week}")

    monkeypatch.setattr(svc, "get_matchups", failed)
    data = clinch_scenarios("fixture")
    assert not data["standings_complete"]
    assert not data["paths_complete"]


@pytest.mark.usefixtures("league")
def test_budget_does_not_return_partial_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.services.playoff_paths.MAX_PATH_VECTORS", 1)
    data = clinch_scenarios("fixture", roster_id=1)
    assert not data["paths_complete"] and data["paths"] == []
    assert data["path_reason"]
    assert (
        next(t for t in data["teams"] if t["roster_id"] == 1)["status"]
        == "in_contention"
    )


def test_large_slate_collapses_to_own_game_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Ten games have 59,049 raw vectors. A record bound should allow a proof
    # of a much shorter path without enumerating the irrelevant nine games.
    st = {rid: Standing(1, 9, pf=0) for rid in range(1, 21)}
    st[1] = Standing(5, 5, pf=100)
    st[2] = Standing(5, 5, pf=101)
    m = ScenarioSolver(
        st, [Game(11, rid, rid + 1) for rid in range(1, 21, 2)], 1, {}, False
    )
    monkeypatch.setattr("app.services.playoff_paths.MAX_PATH_VECTORS", 12)
    paths = m.paths(1, "in_contention")["paths"]
    assert paths == [
        {
            "outcomes": "W" + "*" * 9,
            "qualification": "guaranteed",
            "record_ahead": [],
            "record_tied": [],
        }
    ]
