from collections import Counter, defaultdict
from datetime import timedelta
from itertools import combinations, zip_longest
from random import Random

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.formats import date_format

from MainApp.models import AuditLog, Competition, Court, Division, Match, MatchParticipant, Notification, ScheduleVersion
from MainApp.services.access import require_manager
from MainApp.services.registration import entrants


def round_robin(players):
    ring = list(players)
    if len(ring) % 2:
        ring.append(None)
    for _ in range(len(ring) - 1):
        yield [(a, b) for a, b in zip(ring[:len(ring)//2], reversed(ring[len(ring)//2:])) if a is not None and b is not None]
        ring = [ring[0], ring[-1], *ring[1:-1]]


def choose_pairs(pairs, players, target):
    if target * len(players) % 2:
        raise ValidationError("The game target is impossible with an odd total number of player appearances. Change the target or roster.")
    if target * len(players) // 2 > 500:
        raise ValidationError("Split game targets into sessions with at most 500 games.")
    remaining = Counter({player: target for player in players})
    if any(sum(player in pair for pair in pairs) < target for player in players):
        raise ValidationError("The weekly target exceeds remaining matchups for at least one entrant.")
    used = set()
    budget = 10000

    def search():
        nonlocal budget
        budget -= 1
        if budget <= 0:
            raise ValidationError("Pairing search limit reached. Try adjusting the weekly targets.")
        active = [player for player in players if remaining[player]]
        if not active:
            return []
        player = max(active, key=lambda key: remaining[key])
        candidates = [index for index, pair in enumerate(pairs) if index not in used and player in pair and all(remaining[item] for item in pair)]
        for index in candidates:
            pair = pairs[index]
            used.add(index)
            remaining.subtract(pair)
            tail = search()
            if tail is not None:
                return [index, *tail]
            remaining.update(pair)
            used.remove(index)
        return None

    selected = search()
    if selected is None:
        raise ValidationError("The requested games cannot be arranged from the remaining pairings. Change the weekly targets or increase repeats.")
    return selected


def scramble_games(players, target, partners, opponents, balance, partner_limit=0, opponent_limit=0):
    if len(players) < 4 or len(players) * target % 4:
        raise ValidationError("Scramble requires at least four players and total player appearances divisible by four. Change the roster or game target.")
    if len(players) * target // 4 > 500:
        raise ValidationError("Split scramble targets into sessions with at most 500 games.")
    if partner_limit and any(sum(partners[frozenset((player, other))] for other in players if other != player) + target >
                             (len(players) - 1) * partner_limit for player in players):
        raise ValidationError("The requested scramble games exceed the available unique partner assignments.")
    if len(players) % 4 == 0 and not opponent_limit:
        rounds = list(round_robin(players))
        for rounds_done in range(target):
            pairs = min(rounds, key=lambda wave: sum(partners[frozenset(pair)] for pair in wave))
            if partner_limit and any(partners[frozenset(pair)] >= partner_limit for pair in pairs):
                break
            unpaired = list(pairs)
            while unpaired:
                first = unpaired.pop(0)
                second = min(unpaired, key=lambda side: sum(opponents[frozenset((a, b))] for a in first for b in side))
                unpaired.remove(second)
                partners.update((frozenset(first), frozenset(second)))
                opponents.update(frozenset((a, b)) for a in first for b in second)
                balance.update((*first, *second))
                yield first, second
        else:
            return
        target -= rounds_done
    remaining = Counter({player: target for player in players})
    budget = 20000

    def search():
        nonlocal budget
        active = sorted((player for player in players if remaining[player]), key=lambda player: (-remaining[player], balance[player]))
        if not active:
            return []
        if len(active) < 4 or max(remaining.values()) > sum(remaining.values()) // 4:
            return None
        pivot = active[0]
        candidates = []
        for trio in combinations(active[1:], 3):
            budget -= 1
            if budget <= 0:
                raise ValidationError("Scramble search limit reached. Try a different seed or game target.")
            a, b, c = trio
            for first, second in (((pivot, a), (b, c)), ((pivot, b), (a, c)), ((pivot, c), (a, b))):
                partner_keys = [frozenset(first), frozenset(second)]
                opponent_keys = [frozenset((left, right)) for left in first for right in second]
                if partner_limit and any(partners[key] >= partner_limit for key in partner_keys):
                    continue
                if opponent_limit and any(opponents[key] >= opponent_limit for key in opponent_keys):
                    continue
                cost = (sum(partners[key] for key in partner_keys), -sum(remaining[item] for item in trio),
                        sum(opponents[key] for key in opponent_keys))
                candidates.append((cost, first, second, partner_keys, opponent_keys))
        for _, first, second, partner_keys, opponent_keys in sorted(candidates, key=lambda item: item[0]):
            group = (*first, *second)
            remaining.subtract(group)
            partners.update(partner_keys)
            opponents.update(opponent_keys)
            balance.update(group)
            tail = search()
            if tail is not None:
                return [(first, second), *tail]
            remaining.update(group)
            partners.subtract(partner_keys)
            opponents.subtract(opponent_keys)
            balance.subtract(group)
        return None

    games = search()
    if games is None:
        raise ValidationError("The remaining scramble games cannot satisfy partner, opponent, and appearance limits. Change the targets or seed.")
    yield from games


def conflicts(start, end, court, players, busy):
    return any(start < other_end and end > other_start and (court == other_court or players & other_players)
               for other_start, other_end, other_court, other_players in busy)


def lock_courts(division):
    court_ids = division.sessions.values_list("courts", flat=True)
    list(Court.objects.select_for_update().filter(pk__in=court_ids).order_by("pk"))


def reservations(matches, expand=False):
    matches = list(matches.select_related("schedule__division").prefetch_related("participants", "slots", "pool_seeds").order_by("pk"))
    possible = {}
    for match in matches:
        players = {entry.actual_player_id for entry in match.participants.all()}
        if expand and not players and match.outcome == Match.Outcome.SCHEDULED:
            pool_teams = [team for seed in match.pool_seeds.all() for team in match.schedule.pool_assignments[seed.pool]]
            players.update(match.schedule.division.registrations.filter(team_id__in=pool_teams).values_list("player_id", flat=True))
            for slot in match.slots.all():
                players.update(possible.get(slot.source_id, set()))
        possible[match.pk] = players
    return [(match.starts_at, match.ends_at + timedelta(minutes=match.schedule.division.transition_minutes),
             match.court_id, possible[match.pk])
            for match in matches if match.starts_at and match.outcome != Match.Outcome.CANCELED]


def busy_matches(division, ignore_divisions=()):
    rows = Match.objects.filter(schedule__published_at__isnull=False, schedule__retired_at__isnull=True
                               ).exclude(schedule__division_id__in=[division.pk, *ignore_divisions])
    return reservations(rows, expand=True)


def candidate_slots(session):
    duration = timedelta(minutes=session.division.match_minutes)
    start = session.starts_at
    courts = list(session.courts.filter(active=True, facility=session.division.competition.facility).order_by("pk"))
    wave = 1
    while start + duration <= session.ends_at:
        for court in courts:
            yield start, start + duration, court.pk, wave
        start += duration + timedelta(minutes=session.division.transition_minutes)
        wave += 1


def add_participants(match, sides):
    MatchParticipant.objects.bulk_create([
        MatchParticipant(match=match, registration=registration, actual_player_id=registration.player_id, side=side)
        for side, registrations in enumerate(sides, 1) for registration in registrations
    ])


def find_slots(session, player_groups, busy, earliest=None, latest=None):
    slots = [slot for slot in candidate_slots(session) if (earliest is None or slot[0] >= earliest)
             and (latest is None or slot[1] + timedelta(minutes=session.division.transition_minutes) <= latest)]
    reserved = timedelta(minutes=session.division.transition_minutes)
    if len(player_groups) > len(slots):
        raise ValidationError(f"{session} has {len(slots)} court slots for {len(player_groups)} games. Add courts or extend the session.")
    if len(player_groups) > 500:
        raise ValidationError("Split large match sets into sessions with at most 500 matches each.")
    options = [
        [slot for slot in slots if not conflicts(slot[0], slot[1] + reserved, slot[2], players, busy)]
        for players in player_groups
    ]
    assigned = []
    budget = 20000

    def search(index):
        nonlocal budget
        if index == len(player_groups):
            return True
        for slot in options[index]:
            budget -= 1
            if budget < 0:
                raise ValidationError(f"Court search limit reached in {session}. Try extending the session or changing the scheduling seed.")
            start, end, court, _ = slot
            players = player_groups[index]
            if conflicts(start, end + reserved, court, players, busy):
                continue
            busy.append((start, end + reserved, court, players))
            assigned.append(slot)
            if search(index + 1):
                return True
            assigned.pop()
            busy.pop()
        return False

    if not search(0):
        raise ValidationError(f"No conflict-free layout exists for the selected matchups in {session}. Add courts or extend the session.")
    return assigned


def place_games(version, session, games, busy):
    player_groups = [{registration.player_id for side in sides for registration in side} for _, sides, _ in games]
    assigned = find_slots(session, player_groups, busy)
    for (teams, sides, stage), (start, end, court, wave) in zip(games, assigned):
        match = Match.objects.create(schedule=version, session=session, court_id=court, starts_at=start,
                                     ends_at=end, round_number=wave, stage=stage, team_a=teams[0], team_b=teams[1])
        add_participants(match, sides)


def fixed_game(pair, roster, stage="League"):
    a, b = pair
    return (a, b), (roster[a], roster[b]), stage


def pool_games(division, pools, roster, session_target=0):
    all_pools = []
    repeats = min(division.repeats, division.opponent_limit) if division.opponent_limit else division.repeats
    for name, teams in pools.items():
        pairs = [pair for wave in list(round_robin(teams)) * repeats for pair in wave]
        target = session_target or division.pool_game_target
        if target:
            chosen = set(choose_pairs(pairs, teams, target))
            pairs = [pair for index, pair in enumerate(pairs) if index in chosen]
        all_pools.append([fixed_game(pair, roster, name) for pair in pairs])
    return [game for wave in zip_longest(*all_pools) for game in wave if game is not None]


def league_games(division, sessions, players, roster):
    format = division.format
    formats = Division.Format
    if format == formats.SCRAMBLE:
        partners, opponents, balance = Counter(), Counter(), Counter()
        for session in sessions:
            yield session, [((None, None), (roster[a] + roster[b], roster[c] + roster[d]), "Scramble")
                            for (a, b), (c, d) in scramble_games(players, session.game_target or 1,
                                partners, opponents, balance, division.partner_limit, division.opponent_limit)]
        return
    repeats = round_robin_repeats(division)
    pairs = [pair for wave in list(round_robin(players)) * repeats for pair in wave]
    remaining = pairs.copy()
    for session in sessions:
        if not session.game_target:
            games = pairs
        else:
            # Prefer matchups not yet used across customized sessions in the same cycle.
            available = Counter(player for pair in remaining for player in pair)
            if any(available[player] < session.game_target for player in players):
                remaining = pairs.copy()
            selected = set(choose_pairs(remaining, players, session.game_target))
            games = [pair for index, pair in enumerate(remaining) if index in selected]
            remaining = [pair for index, pair in enumerate(remaining) if index not in selected]
        yield session, [fixed_game(pair, roster) for pair in games]


def round_robin_repeats(division):
    formats = Division.Format
    repeats = {formats.DOUBLE_ROUND_ROBIN: 2, formats.REPEATED: division.repeats,
               formats.PARTIAL: division.repeats}.get(division.format, 1)
    return min(repeats, division.opponent_limit) if division.opponent_limit else repeats


@transaction.atomic
def generate(division, actor, additional_busy=None, ignore_divisions=()):
    require_manager(actor, division.competition)
    Competition.objects.select_for_update().get(pk=division.competition_id)
    lock_courts(division)
    sessions = list(division.sessions.all())
    if not sessions:
        raise ValidationError("Configure at least one session with available courts.")
    roster = dict(entrants(division))
    players = list(roster)
    if len(players) < 2:
        raise ValidationError("At least two eligible entries are required. Both doubles partners must be registered and paid.")
    if division.schedule_seed and division.format not in {"pool_single", "pool_double"}:
        Random(division.schedule_seed).shuffle(players)
    version = ScheduleVersion.objects.create(division=division, created_by=actor)
    busy = busy_matches(division, ignore_divisions) + (additional_busy or [])
    format = division.format
    formats = Division.Format
    if format in (formats.SINGLE, formats.DOUBLE):
        from MainApp.services.elimination import build_bracket
        build_bracket(version, players, sessions, busy, double=format == formats.DOUBLE)
    elif format in (formats.POOLS_SINGLE, formats.POOLS_DOUBLE):
        from MainApp.services.elimination import build_bracket, make_pools, pool_qualifiers
        pools = make_pools(players, division.pool_count, division.pool_advance, division.pool_size,
                           division.pool_assignment, division.schedule_seed, division.manual_pools)
        version.pool_assignments = {name: [team.pk for team in teams] for name, teams in pools.items()}
        version.save(update_fields=["pool_assignments"])
        for index, session in enumerate(sessions):
            if index == 0 or session.game_target:
                place_games(version, session, pool_games(division, pools, roster, session.game_target), busy)
        pool_end = max(item.ends_at for item in version.matches.all()) + timedelta(minutes=division.transition_minutes)
        build_bracket(version, pool_qualifiers(pools, division.pool_advance), sessions, busy,
                      double=format == formats.POOLS_DOUBLE, after=pool_end)
    else:
        for session, games in league_games(division, sessions, players, roster):
            place_games(version, session, games, busy)
    if not version.matches.exists():
        raise ValidationError("The schedule has no games.")
    AuditLog.objects.create(actor=actor, competition=division.competition, action="schedule_generated", details={"version": version.pk})
    return version


@transaction.atomic
def publish(version, actor, ignore_divisions=()):
    division = version.division
    require_manager(actor, division.competition)
    competition = Competition.objects.select_for_update().get(pk=division.competition_id)
    lock_courts(division)
    version.refresh_from_db()
    if version.published_at:
        raise ValidationError("This schedule has already been published.")
    if competition.status in {Competition.Status.DRAFT, Competition.Status.CANCELED, Competition.Status.ARCHIVED, Competition.Status.COMPLETE}:
        raise ValidationError("Publish the competition before publishing a schedule.")
    previous = division.schedules.filter(published_at__isnull=False, retired_at__isnull=True)
    if previous.filter(matches__outcome__in=["complete", "forfeit", "double_forfeit"]).exists() or previous.filter(matches__locked=True).exists():
        raise ValidationError("A schedule with official results or locked assignments cannot be replaced. Use future rescheduling.")
    available = {registration.pk for _, side in entrants(division) for registration in side}
    busy = busy_matches(division, ignore_divisions)
    buffer = timedelta(minutes=division.transition_minutes)
    possible = {key: players for key, (_, _, _, players) in zip(
        version.matches.filter(starts_at__isnull=False).exclude(outcome="canceled").order_by("pk").values_list("pk", flat=True),
        version_reservations(version),
    )}
    for match in version.matches.filter(starts_at__isnull=False).exclude(outcome="canceled").prefetch_related("participants"):
        participants = list(match.participants.all())
        players = possible[match.pk]
        if any(item.registration_id not in available for item in participants):
            raise ValidationError("The roster has changed. Generate a fresh schedule.")
        if (match.starts_at, match.ends_at, match.court_id, match.round_number) not in candidate_slots(match.session):
            raise ValidationError("A match falls outside current court availability.")
        if conflicts(match.starts_at, match.ends_at + buffer, match.court_id, players, busy):
            raise ValidationError("Publication would conflict with a court reservation or a player’s other match.")
        busy.append((match.starts_at, match.ends_at + buffer, match.court_id, players))
    now = timezone.now()
    previous.update(retired_at=now)
    version.published_at = now
    version.save(update_fields=["published_at"])
    if competition.status != Competition.Status.ACTIVE:
        competition.status = Competition.Status.SCHEDULED
        competition.save()
    Notification.objects.bulk_create([
        Notification(user_id=player, text=f"Schedule published for {competition}.", url=competition.get_absolute_url())
        for player in division.registrations.filter(pk__in=available).values_list("player_id", flat=True)
    ])
    AuditLog.objects.create(actor=actor, competition=competition, action="schedule_published", details={"version": version.pk})
    return version


def version_reservations(version):
    return reservations(version.matches.all(), expand=True)


def lock_competition_courts(competition):
    court_ids = competition.divisions.values_list("sessions__courts", flat=True)
    list(Court.objects.select_for_update().filter(pk__in=court_ids).order_by("pk"))


@transaction.atomic
def generate_competition(competition, actor):
    require_manager(actor, competition)
    Competition.objects.select_for_update().get(pk=competition.pk)
    lock_competition_courts(competition)
    divisions = list(competition.divisions.all().order_by("pk"))
    if not divisions:
        raise ValidationError("Add a division before generating schedules.")
    division_ids = [division.pk for division in divisions]
    versions, busy = [], []
    for division in divisions:
        version = generate(division, actor, additional_busy=busy, ignore_divisions=division_ids)
        versions.append(version)
        busy.extend(version_reservations(version))
    return versions


@transaction.atomic
def publish_competition(competition, actor, version_ids):
    require_manager(actor, competition)
    Competition.objects.select_for_update().get(pk=competition.pk)
    lock_competition_courts(competition)
    versions = list(ScheduleVersion.objects.filter(pk__in=version_ids, division__competition=competition).order_by("division_id"))
    affected = {version.division_id for version in versions}
    if not versions or len(versions) != len(version_ids) or len(affected) != len(versions):
        raise ValidationError("Select one draft per affected division.")
    for index, version in enumerate(versions):
        publish(version, actor, ignore_divisions=[item.division_id for item in versions[index + 1:]])


def feasibility(division, hypothetical_count):
    rows = []
    individual = division.kind == Division.Kind.SCRAMBLE
    for session in division.sessions.all():
        courts = session.courts.filter(active=True).count()
        slots = list(candidate_slots(session))
        target = session.game_target
        if not target:
            if individual:
                target = 1
            elif division.format in {"rr", "rr2", "repeat", "partial"}:
                target = max(hypothetical_count - 1, 0) * round_robin_repeats(division)
        appearances = hypothetical_count * target
        sides = 4 if individual else 2
        rows.append({
            "name": session.name, "target": target, "courts": courts,
            "rounds_available": len(slots) // courts if courts else 0,
            "slots": len(slots), "matches_required": appearances // sides if target else None,
            "feasible_by_capacity": bool(courts and target and appearances % sides == 0 and appearances // sides <= len(slots)),
        })
    return rows


@transaction.atomic
def move_match(match, actor, session, court, wave, locked, confirmed):
    division = match.schedule.division
    require_manager(actor, division.competition)
    Competition.objects.select_for_update().get(pk=division.competition_id)
    lock_courts(division)
    match.refresh_from_db()
    if match.outcome != "scheduled" or match.schedule.retired_at or match.submissions.exists():
        raise ValidationError("Only an unplayed match with no score submissions can be moved.")
    if session.division_id != division.pk:
        raise ValidationError("Select a session in this division.")
    if (match.schedule.published_at or session.pk != match.session_id) and not confirmed:
        raise ValidationError("Confirm changes to a published schedule or a different session. Moving between sessions changes weekly targets.")
    selected = next((slot for slot in candidate_slots(session) if slot[2] == court.pk and slot[3] == wave), None)
    if not selected:
        raise ValidationError("That court and round are outside available session time.")
    if match.slots.exists() or match.destinations.exists() or match.pool_seeds.exists():
        raise ValidationError("Bracket matches use dependency-based court assignment.")
    start, end, _, _ = selected
    if match.stage.startswith("Pool "):
        first_playoff = match.schedule.matches.filter(pool_seeds__isnull=False).order_by("starts_at").first()
        if first_playoff and end + timedelta(minutes=division.transition_minutes) > first_playoff.starts_at:
            raise ValidationError("Pool matches must finish before the first playoff round.")
    players = set(match.participants.values_list("actual_player_id", flat=True))
    buffer = timedelta(minutes=division.transition_minutes)
    busy = busy_matches(division)
    busy.extend(reservations(match.schedule.matches.exclude(pk=match.pk), expand=True))
    if conflicts(start, end + buffer, court.pk, players, busy):
        raise ValidationError("The move conflicts with a court or participant reservation.")
    previous = {"session": match.session_id, "court": match.court_id, "round": match.round_number}
    match.session, match.court, match.round_number = session, court, wave
    match.starts_at, match.ends_at, match.locked = start, end, locked
    match.save()
    AuditLog.objects.create(actor=actor, competition=division.competition, action="match_moved",
                            details={"match": match.pk, "before": previous, "court": court.pk, "round": wave, "locked": locked})
    if match.schedule.published_at:
        Notification.objects.bulk_create([
            Notification(user_id=player, text="Your court or match time has changed.", url=match.get_absolute_url())
            for player in players
        ])


@transaction.atomic
def reschedule_future(version, actor):
    division = version.division
    require_manager(actor, division.competition)
    Competition.objects.select_for_update().get(pk=division.competition_id)
    lock_courts(division)
    version.refresh_from_db()
    if not version.published_at or version.retired_at:
        raise ValidationError("Select the current published schedule.")
    movable = version.matches.filter(
        locked=False, outcome="scheduled", starts_at__gt=timezone.now(),
        slots__isnull=True, destinations__isnull=True, pool_seeds__isnull=True, submissions__isnull=True,
    ).order_by("session_id", "pk")
    matches = list(movable.prefetch_related("participants"))
    if not matches:
        raise ValidationError("There are no future unlocked non-bracket matches to reschedule.")
    busy = busy_matches(division)
    busy.extend(reservations(version.matches.exclude(pk__in=[item.pk for item in matches]), expand=True))
    first_playoff = version.matches.filter(pool_seeds__isnull=False).order_by("starts_at").first()
    by_session = defaultdict(list)
    changes = []
    notifications = []
    for match in matches:
        by_session[match.session].append(match)
    for session, group in sorted(by_session.items(), key=lambda item: item[0].starts_at):
        players = [{entry.actual_player_id for entry in match.participants.all()} for match in group]
        slots = find_slots(session, players, busy, earliest=timezone.now(),
                           latest=first_playoff.starts_at if first_playoff else None)
        for match, (start, end, court, wave), users in zip(group, slots, players):
            if (match.starts_at, match.court_id) == (start, court):
                continue
            changes.append({"match": match.pk, "from_court": match.court_id,
                            "from_start": match.starts_at.isoformat(), "court": court, "start": start.isoformat()})
            match.starts_at, match.ends_at, match.court_id, match.round_number = start, end, court, wave
            match.save(update_fields=["starts_at", "ends_at", "court", "round_number"])
            notifications.extend(Notification(user_id=user, text="Your court or match time has changed.",
                                              url=match.get_absolute_url()) for user in users)
    Notification.objects.bulk_create(notifications)
    AuditLog.objects.create(actor=actor, competition=division.competition, action="future_matches_rescheduled",
                            details={"version": version.pk, "changes": changes})
    return len(changes)


def provisional(division, count):
    """Plan hypothetical entrants without saving registrations or court reservations."""
    from types import SimpleNamespace

    from MainApp.services.elimination import make_pools

    individual = division.kind == "scramble"
    multiplier = 1 if individual else 2
    if count < 2 or count > division.competition.entrant_capacity(division.kind):
        raise ValidationError("The hypothetical entrant count exceeds competition capacity.")
    sessions = list(division.sessions.all())
    if not sessions:
        raise ValidationError("Configure at least one session.")
    if division.format in {"single", "double"}:
        raise ValidationError("Elimination court assignments require seeded teams. Generate a bracket after registration.")
    players = list(range(1, count + 1))
    if division.schedule_seed:
        Random(division.schedule_seed).shuffle(players)
    roster = {
        number: [SimpleNamespace(player_id=-number * multiplier - side, name=f"Player {number}" if individual else f"Team {number}")
                 for side in range(multiplier)] for number in players
    }
    if division.format in {"pool_single", "pool_double"}:
        pools = make_pools(players, division.pool_count, division.pool_advance, division.pool_size,
                           "balanced" if division.pool_assignment == "manual" else division.pool_assignment, division.schedule_seed)
        plans = [(session, pool_games(division, pools, roster, session.game_target))
                 for index, session in enumerate(sessions) if index == 0 or session.game_target]
    else:
        plans = league_games(division, sessions, players, roster)
    busy = busy_matches(division)
    court_names = dict(Court.objects.values_list("pk", "name"))
    rows = []
    for session, games in plans:
        player_groups = [{item.player_id for side in sides for item in side} for _, sides, _ in games]
        slots = find_slots(session, player_groups, busy)
        for (_, sides, stage), (start, _, court, wave) in zip(games, slots):
            rows.append({"name": session.name, "stage": stage, "start": date_format(timezone.localtime(start), "M j, g:i A"), "court": court_names[court],
                         "round": wave, "a": " / ".join(dict.fromkeys(item.name for item in sides[0])),
                         "b": " / ".join(dict.fromkeys(item.name for item in sides[1]))})
    return rows


@transaction.atomic
def revise_partial_match(version, actor, session, court, wave, team_a, team_b, confirmed, match=None):
    division = version.division
    require_manager(actor, division.competition)
    Competition.objects.select_for_update().get(pk=division.competition_id)
    lock_courts(division)
    version.refresh_from_db()
    if division.format != Division.Format.PARTIAL or version.retired_at:
        raise ValidationError("Manual matchup changes are available for current partial round robins.")
    if not confirmed:
        raise ValidationError("Confirm that this changes the originally generated matchup distribution.")
    if match:
        match.refresh_from_db()
        if match.schedule_id != version.pk or match.outcome != "scheduled" or match.locked or match.submissions.exists():
            raise ValidationError("Only unlocked, unplayed matches without score submissions can be changed.")
    roster = dict(entrants(division))
    if team_a == team_b or team_a not in roster or team_b not in roster:
        raise ValidationError("Choose two different eligible doubles teams.")
    if version.matches.exclude(pk=match.pk if match else None).exclude(outcome="canceled").filter(
        team_a__in=[team_a, team_b], team_b__in=[team_a, team_b],
    ).count() >= (division.opponent_limit or division.repeats):
        raise ValidationError("These teams have reached the configured matchup limit.")
    if session.division_id != division.pk:
        raise ValidationError("Choose a session in the division.")
    selected = next((slot for slot in candidate_slots(session) if slot[2:] == (court.pk, wave)), None)
    if selected is None:
        raise ValidationError("Choose an available court and round.")
    start, end, _, _ = selected
    if version.published_at and start <= timezone.now():
        raise ValidationError("Choose a future time for a public schedule change.")
    sides = [roster[team_a], roster[team_b]]
    players = {player.player_id for side in sides for player in side}
    busy = busy_matches(division)
    busy.extend(reservations(version.matches.exclude(pk=match.pk if match else None)))
    if conflicts(start, end + timedelta(minutes=division.transition_minutes), court.pk, players, busy):
        raise ValidationError("The matchup conflicts with a court or participant reservation.")
    previous = list(match.participants.values_list("actual_player_id", flat=True)) if match else []
    item = match or Match(schedule=version)
    item.session, item.court, item.round_number = session, court, wave
    item.starts_at, item.ends_at, item.team_a, item.team_b = start, end, team_a, team_b
    item.save()
    item.participants.all().delete()
    add_participants(item, sides)
    AuditLog.objects.create(actor=actor, competition=division.competition, action="manual_matchup",
                            details={"match": item.pk, "updated": bool(match), "team_a": team_a.pk, "team_b": team_b.pk})
    if version.published_at:
        Notification.objects.bulk_create([
            Notification(user_id=player, text="A matchup in your division changed.", url=item.get_absolute_url())
            for player in set(previous) | players
        ])
    return item


def preview_summary(version):
    appearances = Counter()
    opponents = Counter()
    partners = Counter()
    by_session = defaultdict(list)
    games = 0
    for match in version.matches.prefetch_related("participants__registration"):
        by_session[match.session].append(match)
        if match.outcome in {"bye", "canceled"} or not match.starts_at:
            continue
        games += 1
        sides = defaultdict(list)
        for item in match.participants.all():
            sides[item.side].append(str(item.registration))
        if match.team_a_id and match.team_b_id:
            names = [str(match.team_a), str(match.team_b)]
            appearances.update(names)
            opponents[tuple(sorted(names))] += 1
        elif all(sides.values()) and len(sides) == 2:
            for side in sides.values():
                appearances.update(side)
                partners[tuple(sorted(side))] += 1
            opponents.update(tuple(sorted((a, b))) for a in sides[1] for b in sides[2])
    return {
        "games": games, "byes": version.matches.filter(outcome="bye").count(), "entrants": len(entrants(version.division)),
        "appearances": sorted(appearances.items()), "partners": sorted(partners.items()), "opponents": sorted(opponents.items()),
        "sessions": [{
            "name": str(session), "rounds": len({game.round_number for game in group if game.starts_at}),
            "used": sum(game.starts_at is not None and game.outcome != "canceled" for game in group),
            "slots": sum(1 for _ in candidate_slots(session)),
            "last": max((game.ends_at for game in group if game.ends_at), default=None),
         } for session, group in sorted(by_session.items(), key=lambda item: item[0].starts_at)],
    }
