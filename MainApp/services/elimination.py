from collections import defaultdict
from dataclasses import dataclass
from datetime import timedelta
from random import Random

from django.core.exceptions import ValidationError
from django.db import transaction

from MainApp.models import AuditLog, BracketSlot, Competition, Match, PoolSeed, Team
from MainApp.services.access import require_manager
from MainApp.services.registration import entrants
from MainApp.services.scheduling import add_participants, candidate_slots, conflicts


@dataclass(frozen=True)
class Qualifier:
    pool: str
    position: int


def pool_qualifiers(pools, count):
    return [Qualifier(pool, position) for position in range(1, count + 1) for pool in pools]


def make_pools(teams, count, advance, size=0, mode="balanced", seed=0, assignments=None):
    pools = {f"Pool {index + 1}": [] for index in range(count)}
    if len(teams) < count * max(2, advance):
        raise ValidationError("There are too few eligible teams for the requested pools and advancement count.")
    if size and len(teams) != count * size:
        raise ValidationError("Eligible team count does not match the configured number and size of pools.")
    if mode == "manual":
        mapping = {getattr(team, "pk", team): team for team in teams}
        if not isinstance(assignments, dict) or set(assignments) != set(pools) or any(
            not isinstance(items, list) or len(items) < max(2, advance) or (size and len(items) != size)
            or any(type(key) is not int for key in items) for items in assignments.values()
        ):
            raise ValidationError("Enter one team-ID list per pool with the configured pool size and qualification count.")
        keys = [key for items in assignments.values() for key in items]
        if sorted(keys) != sorted(mapping):
            raise ValidationError("Assign each eligible team to exactly one pool.")
        return {name: [mapping[key] for key in assignments[name]] for name in pools}
    if mode == "random":
        teams = list(teams)
        Random(seed).shuffle(teams)
    names = list(pools)
    for index, team in enumerate(teams):
        row, column = divmod(index, count)
        pools[names[column if row % 2 == 0 else count - column - 1]].append(team)
    return pools


def seed_order(size):
    order = [1, 2]
    while len(order) < size:
        order = [item for seed in order for item in (seed, 2 * len(order) + 1 - seed)]
    return order


def reserve(match, sessions, busy, after=None, players=None):
    for session in sessions:
        for start, end, court, wave in candidate_slots(session):
            if (after is None or start >= after) and not conflicts(start, end + timedelta(minutes=session.division.transition_minutes), court, players or set(), busy):
                match.session, match.starts_at, match.ends_at = session, start, end
                match.court_id, match.round_number = court, wave
                match.save()
                busy.append((start, end + timedelta(minutes=session.division.transition_minutes), court, players or set()))
                return
    raise ValidationError("The bracket exceeds available court time. Add courts or extend the playoff sessions.")


def build_bracket(version, teams, sessions, busy, double=False, after=None):
    size = 2 ** (len(teams) - 1).bit_length()
    roster = dict(entrants(version.division))

    def make(a, b, stage):
        match = Match.objects.create(schedule=version, session=sessions[0], stage=stage,
                                     team_a=a if isinstance(a, Team) else None, team_b=b if isinstance(b, Team) else None)
        for side, item in enumerate((a, b), 1):
            if isinstance(item, tuple):
                BracketSlot.objects.create(match=match, side=side, source=item[0], receives_loser=item[1])
            elif isinstance(item, Qualifier):
                PoolSeed.objects.create(match=match, side=side, pool=item.pool, position=item.position)
        return match

    seeded = [teams[seed - 1] if seed <= len(teams) else None for seed in seed_order(size)]
    winners = [make(a, b, "Winners bracket" if double else "Playoffs") for a, b in zip(seeded[::2], seeded[1::2])]
    losers = []
    if double and len(winners) > 1:
        losers = [make((a, True), (b, True), "Losers bracket") for a, b in zip(winners[::2], winners[1::2])]
    while len(winners) > 1:
        semifinals = winners if len(winners) == 2 and size >= 4 else []
        winners = [make((a, False), (b, False), "Winners bracket" if double else "Playoffs")
                   for a, b in zip(winners[::2], winners[1::2])]
        if double:
            losers = [make((a, False), (b, True), "Losers bracket") for a, b in zip(losers, reversed(winners))]
            if len(losers) > 1:
                losers = [make((a, False), (b, False), "Losers bracket") for a, b in zip(losers[::2], losers[1::2])]
    if not double and size >= 4 and version.division.third_place_match:
        first, second = semifinals
        make((first, True), (second, True), "Third-place match")
    if double:
        final = make((winners[0], False), (losers[0], False) if losers else (winners[0], True), "Grand final")
        make((final, True), (final, False), "If-needed final")
    refresh_bracket(version, roster)
    possible = {}
    finishes = {}
    for match in version.matches.filter(stage__in=BRACKET_STAGES).order_by("pk"):
        sources = list(match.slots.values_list("source_id", flat=True))
        sides = {p.player_id for team in [match.team_a, match.team_b] if team for p in roster.get(team, [])}
        for seed in match.pool_seeds.all():
            candidates = set(version.pool_assignments[seed.pool])
            sides.update(p.player_id for team, registrations in roster.items() if team.pk in candidates for p in registrations)
        for source in sources:
            sides |= possible[source]
        possible[match.pk] = sides
        start = max((finishes[source] for source in sources if finishes[source] is not None), default=after)
        if match.outcome != Match.Outcome.BYE:
            reserve(match, sessions, busy, start, sides)
            finishes[match.pk] = match.ends_at + timedelta(minutes=version.division.transition_minutes)
        else:
            finishes[match.pk] = start


def refresh_bracket(version, roster=None):
    if roster is None:
        roster = defaultdict(list)
        for registration in version.division.registrations.filter(team__isnull=False):
            roster[registration.team].append(registration)
    matches = version.matches.filter(stage__in=BRACKET_STAGES).order_by("pk")
    terminal = {"complete", "forfeit", "double_forfeit", "bye", "canceled"}
    for match in matches:
        if match.outcome in {"complete", "forfeit", "double_forfeit"}:
            continue
        slots = {slot.side: slot for slot in match.slots.select_related("source")}
        seeds = {seed.side: seed for seed in match.pool_seeds.select_related("team")}
        if any(seed.team_id is None for seed in seeds.values()):
            continue
        if any(slot.source.outcome not in terminal or
               (slot.source.outcome in {"double_forfeit", "canceled"} and not slot.source.advancement_side and slot.source.stage != "If-needed final")
               for slot in slots.values()):
            continue
        if match.stage == "If-needed final" and (slots[1].source.advancement_side or slots[1].source.winner) != 2:
            match.outcome = Match.Outcome.CANCELED
            match.team_a = match.team_b = None
            match.save()
            match.participants.all().delete()
            continue
        teams = [match.team_a, match.team_b]
        for side, seed in seeds.items():
            teams[side - 1] = seed.team
        for side, slot in slots.items():
            source = slot.source
            selected = source.advancement_side or source.winner
            if slot.receives_loser and source.outcome in {"double_forfeit", "canceled"}:
                selected = None
            if selected and slot.receives_loser:
                selected = 3 - selected
            teams[side - 1] = (source.team_a if selected == 1 else source.team_b) if selected else None
        if teams == [match.team_a, match.team_b] and match.participants.exists():
            continue
        match.team_a, match.team_b = teams
        populated = [index for index, team in enumerate(teams, 1) if team]
        match.outcome = Match.Outcome.SCHEDULED if len(populated) == 2 else Match.Outcome.BYE
        match.winner = populated[0] if len(populated) == 1 else None
        match.save()
        match.participants.all().delete()
        add_participants(match, [roster[team] if team else [] for team in teams])


@transaction.atomic
def advance_pools(version, actor, ordered_ids=None, reason=""):
    require_manager(actor, version.division.competition)
    Competition.objects.select_for_update().get(pk=version.division.competition_id)
    return apply_pool_qualifiers(version, actor, ordered_ids, reason)


def apply_pool_qualifiers(version, actor, ordered_ids=None, reason=""):
    from MainApp.services.standings import standings
    version.refresh_from_db()
    seeds = list(PoolSeed.objects.filter(match__schedule=version))
    if not version.published_at or version.retired_at or not seeds or any(seed.team_id for seed in seeds):
        raise ValidationError("This schedule cannot advance pools.")
    if version.matches.filter(stage__startswith="Pool ", outcome="scheduled").exists():
        raise ValidationError("Resolve all pool matches before advancing.")
    qualifiers = {}
    count = version.division.pool_advance
    order = {team: index for index, team in enumerate(ordered_ids or [])}
    for name, ids in version.pool_assignments.items():
        rows = standings(version, stage=name, keys=ids)
        tied_ids = {row["key"] for row in rows if sum(other["rank"] == row["rank"] for other in rows) > 1 and row["rank"] <= count}
        if tied_ids and (not reason.strip() or not tied_ids.issubset(order)):
            raise ValidationError(f"Resolve the tied teams in {name}. Enter their team IDs in seed order and record your reasoning.")
        rows.sort(key=lambda row: (row["rank"], order.get(row["key"], 0)))
        qualifiers[name] = [row["key"] for row in rows[:count]]
    for seed in seeds:
        seed.team_id = qualifiers[seed.pool][seed.position - 1]
    PoolSeed.objects.bulk_update(seeds, ["team"])
    refresh_bracket(version)
    AuditLog.objects.create(actor=actor, competition=version.division.competition, action="pools_advanced",
                            details={"order": ordered_ids or [], "reason": reason, "qualifiers": qualifiers})


BRACKET_STAGES = ("Playoffs", "Winners bracket", "Losers bracket", "Grand final", "If-needed final", "Third-place match")


def bracket_context(version):
    matches = list(version.matches.filter(stage__in=BRACKET_STAGES).order_by("pk").select_related(
        "team_a", "team_b", "court", "session", "schedule__division__competition").prefetch_related("slots", "pool_seeds", "participants", "submissions"))
    stages = defaultdict(list)
    depths = {}
    for match in matches:
        sources = {slot.side: slot for slot in match.slots.all()}
        depth = 1 + max((depths[slot.source_id] for slot in sources.values()), default=0)
        depths[match.pk] = depth
        stages[match.stage, depth].append((match, sources, {seed.side: seed for seed in match.pool_seeds.all()}))
    completed = {"complete", "forfeit"}
    placements = []
    if matches:
        primary = [match for match in matches if match.stage != "Third-place match"]
        final = primary[-1]
        if final.stage == "If-needed final" and final.outcome == "canceled":
            final = primary[-2]
        if final.outcome in completed and final.winner:
            sides = [final.team_a, final.team_b]
            placements = [(1, sides[final.winner - 1]), (2, sides[2 - final.winner])]
            if final.stage == "Playoffs":
                placed = {team.pk for _, team in placements if team}
                bronze = next((match for match in matches if match.stage == "Third-place match"), None)
                if bronze and bronze.outcome in completed and bronze.winner:
                    bronze_sides = [bronze.team_a, bronze.team_b]
                    for rank, team in ((3, bronze_sides[bronze.winner - 1]), (4, bronze_sides[2 - bronze.winner])):
                        if team:
                            placements.append((rank, team))
                            placed.add(team.pk)
                for match in reversed(primary[:-1]):
                    if match.outcome in completed and match.winner:
                        loser = match.team_b if match.winner == 1 else match.team_a
                        if loser and loser.pk not in placed:
                            placements.append((2 ** (depths[final.pk] - depths[match.pk]) + 1, loser))
                            placed.add(loser.pk)
            else:
                placed = {team.pk for _, team in placements if team}
                for match in reversed(matches):
                    if match.stage == "Losers bracket" and match.outcome in completed and match.winner:
                        loser = match.team_b if match.winner == 1 else match.team_a
                        if loser and loser.pk not in placed:
                            peers = [item for item in matches if item.stage == "Losers bracket" and depths[item.pk] == depths[match.pk]]
                            earlier_round_eliminations = sum(1 for item in matches
                                if item.stage == "Losers bracket" and depths[item.pk] > depths[match.pk] and item.outcome in completed)
                            placements.append((3 + earlier_round_eliminations if len(peers) > 1 else len(placements) + 1, loser))
                            placed.add(loser.pk)
    return {"columns": dict(sorted(stages.items(), key=lambda entry: (BRACKET_STAGES.index(entry[0][0]), entry[0][1]))),
            "placements": sorted(placements, key=lambda item: item[0])}
