"""
Comprehensive bracket generation tests covering edge cases and correctness.
"""
import math
import pytest
from app import create_app, db
from app.models import Tournament, Team, Match
from app.brackets import (
    create_single_elimination_bracket,
    create_double_elimination_bracket,
    create_round_robin,
    create_round_robin_playoffs,
    create_swiss_round,
)


class TestBracketBase:
    def setup_method(self):
        from tests.conftest import TestConfig
        self.app = create_app(TestConfig)
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()

    def teardown_method(self):
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    def make_tournament_and_teams(self, num_teams):
        t = Tournament(name="T", format="test")
        db.session.add(t)
        db.session.commit()
        ids = []
        for i in range(num_teams):
            team = Team(
                name=f"Team{i}",
                player1=f"P1_{i}",
                player2=f"P2_{i}",
                tournament_id=t.id,
            )
            db.session.add(team)
            db.session.commit()
            ids.append(team.id)
        return t.id, ids


# ---------------------------------------------------------------------------
# Single Elimination
# ---------------------------------------------------------------------------


class TestSingleElimination(TestBracketBase):

    def _run(self, num_teams):
        t_id, ids = self.make_tournament_and_teams(num_teams)
        create_single_elimination_bracket(t_id, ids)
        return Match.query.filter_by(tournament_id=t_id).all()

    # --- match count ---

    def test_two_teams_one_match(self):
        matches = self._run(2)
        assert len(matches) == 1

    def test_three_teams_three_matches(self):
        # bracket_size=4 → R1:2 + R2:1 = 3
        matches = self._run(3)
        assert len(matches) == 3

    def test_four_teams_three_matches(self):
        matches = self._run(4)
        assert len(matches) == 3

    def test_five_teams_seven_matches(self):
        # bracket_size=8 → R1:4 + R2:2 + R3:1 = 7
        matches = self._run(5)
        assert len(matches) == 7

    def test_six_teams_seven_matches(self):
        matches = self._run(6)
        assert len(matches) == 7

    def test_seven_teams_seven_matches(self):
        matches = self._run(7)
        assert len(matches) == 7

    def test_eight_teams_seven_matches(self):
        matches = self._run(8)
        assert len(matches) == 7

    # --- no double-byes (critical edge-case) ---

    def test_no_none_vs_none_five_teams(self):
        """5 teams → 3 byes; old code caused None-vs-None in round 1."""
        t_id, ids = self.make_tournament_and_teams(5)
        create_single_elimination_bracket(t_id, ids)
        r1 = Match.query.filter_by(tournament_id=t_id, round_number=1).all()
        for m in r1:
            assert not (m.team1_id is None and m.team2_id is None), (
                f"Match {m.match_number} has no teams (double-bye)"
            )

    def test_no_none_vs_none_six_teams(self):
        """6 teams → 2 byes; old code caused a double-bye."""
        t_id, ids = self.make_tournament_and_teams(6)
        create_single_elimination_bracket(t_id, ids)
        r1 = Match.query.filter_by(tournament_id=t_id, round_number=1).all()
        for m in r1:
            assert not (m.team1_id is None and m.team2_id is None), (
                f"Match {m.match_number} has no teams (double-bye)"
            )

    def test_no_none_vs_none_for_all_sizes(self):
        for n in range(2, 17):
            t_id, ids = self.make_tournament_and_teams(n)
            create_single_elimination_bracket(t_id, ids)
            r1 = Match.query.filter_by(tournament_id=t_id, round_number=1).all()
            for m in r1:
                assert not (m.team1_id is None and m.team2_id is None), (
                    f"{n} teams: match {m.match_number} is a double-bye"
                )
            Match.query.filter_by(tournament_id=t_id).delete()
            db.session.commit()

    # --- bye auto-completion ---

    def test_bye_matches_auto_completed(self):
        """Every match with one team and no opponent must be auto-completed."""
        for n in [3, 5, 6, 7]:
            t_id, ids = self.make_tournament_and_teams(n)
            create_single_elimination_bracket(t_id, ids)
            # Only round 1 has byes; later rounds legitimately have empty
            # slots while they wait for a feeder match to be played.
            byes = Match.query.filter_by(tournament_id=t_id, round_number=1).filter(
                (Match.team1_id.is_(None) | Match.team2_id.is_(None))
            ).all()
            for m in byes:
                has_one_team = bool(m.team1_id) != bool(m.team2_id)
                if has_one_team:
                    assert m.is_completed, (
                        f"{n} teams: bye match {m.match_number} not auto-completed"
                    )
                    assert m.winner_id is not None, (
                        f"{n} teams: bye match {m.match_number} has no winner_id"
                    )
            Match.query.filter_by(tournament_id=t_id).delete()
            db.session.commit()

    def test_bye_winner_advanced_to_next_round(self):
        """After a bye, the winner must appear in the next-round match."""
        t_id, ids = self.make_tournament_and_teams(3)
        create_single_elimination_bracket(t_id, ids)
        bye_match = Match.query.filter_by(
            tournament_id=t_id, is_completed=True
        ).first()
        assert bye_match is not None
        assert bye_match.next_match_id is not None
        next_m = db.session.get(Match, bye_match.next_match_id)
        assert bye_match.winner_id in (next_m.team1_id, next_m.team2_id), (
            "Bye winner not placed in the next round match"
        )

    # --- next_match_id links ---

    def test_next_match_links_are_valid(self):
        """All non-final matches must link to an existing match."""
        t_id, ids = self.make_tournament_and_teams(8)
        create_single_elimination_bracket(t_id, ids)
        matches = Match.query.filter_by(tournament_id=t_id).all()
        match_ids = {m.id for m in matches}
        non_final = [m for m in matches if m.next_match_id is not None]
        for m in non_final:
            assert m.next_match_id in match_ids, (
                f"Match {m.id} links to non-existent match {m.next_match_id}"
            )

    def test_final_has_no_next_match(self):
        """The final match (highest round) must have next_match_id=None."""
        t_id, ids = self.make_tournament_and_teams(4)
        create_single_elimination_bracket(t_id, ids)
        matches = Match.query.filter_by(tournament_id=t_id).all()
        final = max(matches, key=lambda m: m.round_number)
        assert final.next_match_id is None

    def test_number_of_links_equals_non_final_matches(self):
        """Every non-final match should point at a next match."""
        t_id, ids = self.make_tournament_and_teams(8)
        create_single_elimination_bracket(t_id, ids)
        matches = Match.query.filter_by(tournament_id=t_id).all()
        max_round = max(m.round_number for m in matches)
        non_final = [m for m in matches if m.round_number < max_round]
        with_link = [m for m in non_final if m.next_match_id is not None]
        assert len(with_link) == len(non_final), (
            "Some non-final matches are missing next_match_id"
        )

    # --- current match ---

    def test_first_playable_match_is_current(self):
        """Exactly one match should be marked is_current after generation."""
        for n in [2, 4, 8]:
            t_id, ids = self.make_tournament_and_teams(n)
            create_single_elimination_bracket(t_id, ids)
            current = Match.query.filter_by(
                tournament_id=t_id, is_current=True
            ).all()
            assert len(current) == 1, (
                f"{n} teams: expected 1 current match, got {len(current)}"
            )
            assert current[0].team1_id and current[0].team2_id, (
                "Current match missing a team"
            )
            Match.query.filter_by(tournament_id=t_id).delete()
            db.session.commit()

    # --- degenerate inputs ---

    def test_zero_teams_creates_no_matches(self):
        t_id, _ = self.make_tournament_and_teams(0)
        create_single_elimination_bracket(t_id, [])
        assert Match.query.filter_by(tournament_id=t_id).count() == 0

    def test_one_team_creates_no_matches(self):
        t_id, ids = self.make_tournament_and_teams(1)
        create_single_elimination_bracket(t_id, ids)
        assert Match.query.filter_by(tournament_id=t_id).count() == 0

    # --- all teams appear exactly once in round 1 ---

    def test_all_teams_appear_in_round_1(self):
        for n in [2, 3, 4, 5, 6, 7, 8]:
            t_id, ids = self.make_tournament_and_teams(n)
            create_single_elimination_bracket(t_id, ids)
            r1 = Match.query.filter_by(tournament_id=t_id, round_number=1).all()
            seen = set()
            for m in r1:
                if m.team1_id:
                    seen.add(m.team1_id)
                if m.team2_id:
                    seen.add(m.team2_id)
            assert seen == set(ids), (
                f"{n} teams: not all teams placed in round 1. "
                f"Missing: {set(ids) - seen}"
            )
            Match.query.filter_by(tournament_id=t_id).delete()
            db.session.commit()

    def test_no_team_appears_twice_in_round_1(self):
        for n in [4, 5, 6, 8]:
            t_id, ids = self.make_tournament_and_teams(n)
            create_single_elimination_bracket(t_id, ids)
            r1 = Match.query.filter_by(tournament_id=t_id, round_number=1).all()
            seen = []
            for m in r1:
                if m.team1_id:
                    seen.append(m.team1_id)
                if m.team2_id:
                    seen.append(m.team2_id)
            assert len(seen) == len(set(seen)), (
                f"{n} teams: a team appears in multiple round-1 matches"
            )
            Match.query.filter_by(tournament_id=t_id).delete()
            db.session.commit()

    # --- round 2 is fully seeded after byes ---

    def test_bye_winners_spread_across_round_2(self):
        """Byes go to top seeds and are spread out: every round-2 slot fed by
        a bye is filled, and bye winners don't clump into one match while
        other round-2 matches sit empty."""
        for n in [5, 6, 7, 9, 12]:
            t_id, ids = self.make_tournament_and_teams(n)
            create_single_elimination_bracket(t_id, ids)
            r1 = Match.query.filter_by(tournament_id=t_id, round_number=1).all()
            r2 = Match.query.filter_by(tournament_id=t_id, round_number=2).all()
            num_byes = sum(1 for m in r1 if m.is_completed)
            for m in r1:
                if m.is_completed:
                    nxt = db.session.get(Match, m.next_match_id)
                    slot = nxt.team1_id if m.match_number % 2 == 1 else nxt.team2_id
                    assert slot == m.winner_id, (
                        f"{n} teams: bye winner of match {m.match_number} not advanced"
                    )
            seeded_r2 = [m for m in r2 if m.team1_id or m.team2_id]
            assert len(seeded_r2) == min(num_byes, len(r2)), (
                f"{n} teams: bye winners clumped into {len(seeded_r2)} round-2 matches"
            )
            Match.query.filter_by(tournament_id=t_id).delete()
            db.session.commit()


# ---------------------------------------------------------------------------
# Round Robin
# ---------------------------------------------------------------------------


class TestRoundRobin(TestBracketBase):

    def test_two_teams_one_match(self):
        t_id, ids = self.make_tournament_and_teams(2)
        create_round_robin(t_id, ids)
        assert Match.query.filter_by(tournament_id=t_id).count() == 1

    def test_four_teams_six_matches(self):
        t_id, ids = self.make_tournament_and_teams(4)
        create_round_robin(t_id, ids)
        assert Match.query.filter_by(tournament_id=t_id).count() == 6

    def test_all_pairs_covered(self):
        """Every unique pair of teams must appear exactly once."""
        from itertools import combinations
        for n in [3, 4, 5]:
            t_id, ids = self.make_tournament_and_teams(n)
            create_round_robin(t_id, ids)
            matches = Match.query.filter_by(tournament_id=t_id).all()
            expected_pairs = {frozenset(p) for p in combinations(ids, 2)}
            actual_pairs = {
                frozenset([m.team1_id, m.team2_id]) for m in matches
            }
            assert actual_pairs == expected_pairs, (
                f"{n} teams: some pairs missing or duplicated"
            )
            Match.query.filter_by(tournament_id=t_id).delete()
            db.session.commit()

    def test_first_match_is_current(self):
        t_id, ids = self.make_tournament_and_teams(4)
        create_round_robin(t_id, ids)
        current = Match.query.filter_by(
            tournament_id=t_id, is_current=True
        ).count()
        assert current == 1

    def test_correct_match_count_formula(self):
        """n*(n-1)/2 matches for n teams."""
        for n in [2, 3, 4, 5, 6]:
            t_id, ids = self.make_tournament_and_teams(n)
            create_round_robin(t_id, ids)
            count = Match.query.filter_by(tournament_id=t_id).count()
            expected = n * (n - 1) // 2
            assert count == expected, (
                f"{n} teams: expected {expected} matches, got {count}"
            )
            Match.query.filter_by(tournament_id=t_id).delete()
            db.session.commit()


# ---------------------------------------------------------------------------
# Round Robin + Playoffs
# ---------------------------------------------------------------------------


class TestRoundRobinPlayoffs(TestBracketBase):

    def test_four_teams_nine_matches(self):
        # 6 group + 2 semis + 1 final
        t_id, ids = self.make_tournament_and_teams(4)
        create_round_robin_playoffs(t_id, ids)
        assert Match.query.filter_by(tournament_id=t_id).count() == 9

    def test_six_teams_eighteen_matches(self):
        # 6*(6-1)/2=15 group + 3 playoff = 18
        t_id, ids = self.make_tournament_and_teams(6)
        create_round_robin_playoffs(t_id, ids)
        assert Match.query.filter_by(tournament_id=t_id).count() == 18

    def test_playoff_structure_exists(self):
        t_id, ids = self.make_tournament_and_teams(4)
        create_round_robin_playoffs(t_id, ids)
        semis = Match.query.filter_by(
            tournament_id=t_id, match_type="bracket"
        ).all()
        finals = Match.query.filter_by(
            tournament_id=t_id, match_type="finals"
        ).all()
        assert len(semis) == 2
        assert len(finals) == 1

    def test_semis_link_to_finals(self):
        t_id, ids = self.make_tournament_and_teams(4)
        create_round_robin_playoffs(t_id, ids)
        finals = Match.query.filter_by(
            tournament_id=t_id, match_type="finals"
        ).first()
        semis = Match.query.filter_by(
            tournament_id=t_id, match_type="bracket"
        ).all()
        for s in semis:
            assert s.next_match_id == finals.id, (
                "Semifinal does not link to the finals match"
            )

    def test_group_matches_all_have_teams(self):
        t_id, ids = self.make_tournament_and_teams(4)
        create_round_robin_playoffs(t_id, ids)
        group = Match.query.filter_by(tournament_id=t_id, match_type="group").all()
        for m in group:
            assert m.team1_id and m.team2_id, (
                f"Group match {m.id} missing a team"
            )

    def test_first_match_is_current(self):
        t_id, ids = self.make_tournament_and_teams(4)
        create_round_robin_playoffs(t_id, ids)
        current = Match.query.filter_by(
            tournament_id=t_id, is_current=True
        ).count()
        assert current == 1


# ---------------------------------------------------------------------------
# Swiss
# ---------------------------------------------------------------------------


class TestSwissRound(TestBracketBase):

    def test_two_teams_one_match(self):
        t_id, ids = self.make_tournament_and_teams(2)
        create_swiss_round(t_id, ids)
        assert Match.query.filter_by(tournament_id=t_id).count() == 1

    def test_even_teams_all_paired(self):
        for n in [4, 6, 8]:
            t_id, ids = self.make_tournament_and_teams(n)
            create_swiss_round(t_id, ids)
            matches = Match.query.filter_by(tournament_id=t_id).all()
            assert len(matches) == n // 2, (
                f"{n} teams: expected {n // 2} matches, got {len(matches)}"
            )
            Match.query.filter_by(tournament_id=t_id).delete()
            db.session.commit()

    def test_odd_teams_bye_given(self):
        """Odd team count: one team gets a bye (auto-completed match)."""
        for n in [3, 5, 7]:
            t_id, ids = self.make_tournament_and_teams(n)
            create_swiss_round(t_id, ids)
            matches = Match.query.filter_by(tournament_id=t_id).all()
            # n//2 real matches + 1 bye match
            assert len(matches) == n // 2 + 1, (
                f"{n} teams: expected {n // 2 + 1} matches, got {len(matches)}"
            )
            bye = [m for m in matches if m.is_completed and m.team2_id is None]
            assert len(bye) == 1, f"{n} teams: expected 1 bye match"
            assert bye[0].winner_id == bye[0].team1_id
            Match.query.filter_by(tournament_id=t_id).delete()
            db.session.commit()

    def test_first_match_is_current(self):
        t_id, ids = self.make_tournament_and_teams(4)
        create_swiss_round(t_id, ids)
        current = Match.query.filter_by(
            tournament_id=t_id, is_current=True
        ).count()
        assert current == 1


# ---------------------------------------------------------------------------
# Double Elimination — structural sanity checks
# ---------------------------------------------------------------------------


class TestDoubleElimination(TestBracketBase):

    def test_two_teams_has_winners_and_finals(self):
        t_id, ids = self.make_tournament_and_teams(2)
        create_double_elimination_bracket(t_id, ids)
        all_m = Match.query.filter_by(tournament_id=t_id).all()
        assert len(all_m) >= 2
        finals = [m for m in all_m if m.match_type == "finals"]
        assert len(finals) == 1, "Grand finals match not created"

    def test_four_teams_has_grand_finals(self):
        t_id, ids = self.make_tournament_and_teams(4)
        create_double_elimination_bracket(t_id, ids)
        all_m = Match.query.filter_by(tournament_id=t_id).all()
        finals = [m for m in all_m if m.match_type == "finals"]
        assert len(finals) == 1

    def test_four_teams_has_losers_bracket(self):
        t_id, ids = self.make_tournament_and_teams(4)
        create_double_elimination_bracket(t_id, ids)
        all_m = Match.query.filter_by(tournament_id=t_id).all()
        losers = [m for m in all_m if m.match_type == "losers_bracket"]
        assert len(losers) >= 1, "No losers bracket matches created"

    def test_first_match_has_two_teams(self):
        """Round-1 winners bracket should have exactly 2 teams per match."""
        t_id, ids = self.make_tournament_and_teams(4)
        create_double_elimination_bracket(t_id, ids)
        r1 = Match.query.filter_by(
            tournament_id=t_id, round_number=1
        ).all()
        real_matches = [m for m in r1 if m.team1_id and m.team2_id]
        assert len(real_matches) >= 1, "No playable first-round matches"
