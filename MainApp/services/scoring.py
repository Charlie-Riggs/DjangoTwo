from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction

from MainApp.models import AuditLog, BracketSlot, Competition, Match, Notification, PoolSeed, ScoreSubmission
from MainApp.services.access import require_manager
from MainApp.services.elimination import BRACKET_STAGES, apply_pool_qualifiers, refresh_bracket


def validate_score(a, b):
    high, low = max(a, b), min(a, b)
    if low < 0 or high < 11 or (high == 11 and high - low < 2) or (high > 11 and high - low != 2):
        raise ValidationError("Enter a final pickleball score of 11, win by 2.")


def lock_match(match):
    Competition.objects.select_for_update().get(pk=match.schedule.division.competition_id)
    return Match.objects.select_related("schedule__division__competition").get(pk=match.pk)


def require_playable(match, allow_canceled=False):
    if not match.schedule.published_at or match.schedule.retired_at or match.outcome == "bye" or (match.outcome == "canceled" and not allow_canceled) or match.participants.count() != 4:
        raise ValidationError("This match is unavailable for scoring.")
    if match.schedule.division.competition.status in {"canceled", "archived"}:
        raise ValidationError("This competition is unavailable for scoring.")


def participant(match, actor):
    entry = match.participants.filter(actual_player=actor).first()
    if not entry or not match.schedule.division.player_scoring:
        raise PermissionDenied
    return entry


def record(match, actor, outcome, winner, a=None, b=None, reason="", advancement=None):
    before = {"outcome": match.outcome, "winner": match.winner, "score_a": match.score_a, "score_b": match.score_b, "advancement_side": match.advancement_side}
    if match.stage.startswith("Pool ") and PoolSeed.objects.filter(match__schedule=match.schedule, team__isnull=False).exists():
        raise ValidationError("Pool results are locked after playoff qualifications are assigned.")
    if (before["winner"], before["advancement_side"]) != (winner, advancement):
        frontier = {match.pk}
        descendants = set()
        while frontier:
            frontier = set(BracketSlot.objects.filter(source_id__in=frontier).values_list("match_id", flat=True)) - descendants
            descendants.update(frontier)
        if Match.objects.filter(pk__in=descendants, outcome__in=["complete", "forfeit", "double_forfeit"]).exists():
            raise ValidationError("A downstream bracket result is already official. Resolve downstream results before changing the winner.")
        ScoreSubmission.objects.filter(match_id__in=descendants, state__in=["pending", "disputed"]).update(state="overridden", resolved_by=actor)
    match.outcome, match.winner, match.score_a, match.score_b = outcome, winner, a, b
    match.advancement_side = advancement
    match.save(update_fields=["outcome", "winner", "score_a", "score_b", "advancement_side"])
    if match.stage in BRACKET_STAGES:
        refresh_bracket(match.schedule)
    elif match.stage.startswith("Pool ") and not match.schedule.matches.filter(stage__startswith="Pool ", outcome="scheduled").exists():
        try:
            apply_pool_qualifiers(match.schedule, actor)
        except ValidationError:
            # An unresolved tie remains pending until a director records a ruling.
            pass
    AuditLog.objects.create(actor=actor, competition=match.schedule.division.competition, action="match_result",
                            details={"match": match.pk, "before": before, "outcome": outcome, "winner": winner, "score_a": a, "score_b": b, "advancement_side": advancement, "reason": reason})


@transaction.atomic
def submit(match, actor, a, b):
    match = lock_match(match)
    entry = participant(match, actor)
    require_playable(match)
    validate_score(a, b)
    if match.outcome != "scheduled" or match.submissions.filter(state__in=["pending", "disputed"]).exists():
        raise ValidationError("An official or unresolved score already exists.")
    submission = ScoreSubmission.objects.create(match=match, player=actor, side=entry.side, score_a=a, score_b=b)
    Notification.objects.bulk_create([
        Notification(user_id=player, text="A match score is awaiting your confirmation.", url=match.get_absolute_url())
        for player in match.participants.exclude(side=entry.side).values_list("actual_player_id", flat=True)
    ])
    return submission


@transaction.atomic
def respond(match, actor, confirm):
    match = lock_match(match)
    entry = participant(match, actor)
    require_playable(match)
    submission = match.submissions.filter(state="pending").first()
    if not submission:
        raise ValidationError("No score is awaiting confirmation.")
    if entry.side == submission.side:
        raise PermissionDenied
    submission.state = "confirmed" if confirm else "disputed"
    submission.resolved_by = actor
    submission.save()
    if confirm:
        a, b = submission.score_a, submission.score_b
        record(match, actor, Match.Outcome.COMPLETE, 1 if a > b else 2, a, b)
    Notification.objects.create(user=submission.player, text=f"Your score was {submission.state}.", url=match.get_absolute_url())


@transaction.atomic
def director_result(match, actor, action, a=None, b=None, reason=""):
    match = lock_match(match)
    require_manager(actor, match.schedule.division.competition)
    require_playable(match, allow_canceled=action in {"resolve_a", "resolve_b"})
    if not reason.strip():
        raise ValidationError("Record a reason for the official result.")
    if action == "score":
        if a is None or b is None:
            raise ValidationError("Enter both scores.")
        validate_score(a, b)
        record(match, actor, Match.Outcome.COMPLETE, 1 if a > b else 2, a, b, reason)
    elif action in {"resolve_a", "resolve_b"}:
        if match.stage not in BRACKET_STAGES or match.outcome not in {"double_forfeit", "canceled"}:
            raise ValidationError("Only a canceled or double-forfeited bracket match can be adjudicated.")
        record(match, actor, match.outcome, None, reason=reason, advancement=1 if action == "resolve_a" else 2)
    else:
        results = {"forfeit_a": ("forfeit", 2), "forfeit_b": ("forfeit", 1),
                   "double_forfeit": ("double_forfeit", None), "cancel": ("canceled", None)}
        outcome, winner = results[action]
        record(match, actor, outcome, winner, reason=reason)
    match.submissions.filter(state__in=["pending", "disputed"]).update(state="overridden", resolved_by=actor)
