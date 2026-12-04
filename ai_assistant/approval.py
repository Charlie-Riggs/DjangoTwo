import hashlib
import json

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.utils import timezone

from ai_assistant.models import PendingAction
from MainApp.models import AuditLog, Competition, Division, Match, MatchParticipant, ParticipationRequest, Registration, ScheduleVersion, ScoreSubmission
from MainApp.services.access import require_manager
from MainApp.services.management import resolve_request, transition
from MainApp.services.scheduling import publish
from MainApp.services.scoring import director_result, require_playable, validate_score


def fingerprint(competition):
    event = Competition.objects.filter(pk=competition.pk)
    divisions = Division.objects.filter(competition=competition)
    versions = ScheduleVersion.objects.filter(division__competition=competition)
    rows = {
        "competition": list(event.values()),
        "divisions": list(divisions.order_by("pk").values()),
        "sessions": list(divisions.order_by("sessions__pk", "sessions__courts__pk").values(
            "sessions__pk", "sessions__name", "sessions__starts_at", "sessions__ends_at", "sessions__courts__pk",
            "sessions__courts__active", "sessions__game_target")),
        "versions": list(versions.order_by("pk").values()),
        "matches": list(Match.objects.filter(schedule__in=versions).order_by("pk").values()),
        "participants": list(MatchParticipant.objects.filter(match__schedule__in=versions).order_by("pk").values()),
        "submissions": list(ScoreSubmission.objects.filter(match__schedule__in=versions).order_by("pk").values()),
        "requests": list(ParticipationRequest.objects.filter(registration__competition=competition).order_by("pk").values()),
        "registrations": list(Registration.objects.filter(competition=competition).order_by("pk").values(
            "pk", "team_id", "paid_at", "withdrawn_at", "player__is_active")),
    }
    return hashlib.sha256(json.dumps(rows, cls=DjangoJSONEncoder, sort_keys=True).encode()).hexdigest()


@transaction.atomic
def propose(actor, competition, action, schedule=None, payload=None):
    require_manager(actor, competition)
    allowed = {"open", "closed", "canceled", "archived", "publish_schedule", "result", "substitution"}
    if action not in allowed or (action == "publish_schedule") != bool(schedule):
        raise ValidationError("Unsupported publication action.")
    if schedule and schedule.division.competition_id != competition.pk:
        raise ValidationError("The schedule belongs to another competition.")
    Competition.objects.select_for_update().get(pk=competition.pk)
    payload = payload or {}
    if action == "result":
        match = Match.objects.get(pk=payload["match"], schedule__division__competition=competition)
        require_playable(match)
        if payload["action"] == "score":
            validate_score(payload["a"], payload["b"])
        elif payload["action"] not in {"forfeit_a", "forfeit_b", "double_forfeit"}:
            raise ValidationError("Unsupported result proposal.")
        if not payload["reason"].strip():
            raise ValidationError("Enter the reason for the proposed result.")
    elif action == "substitution":
        ParticipationRequest.objects.get(pk=payload["request"], registration__competition=competition,
                                         match__isnull=False, substitute__isnull=False, state="pending")
    return PendingAction.objects.create(
        actor=actor, competition=competition, action=action, schedule=schedule, payload=payload,
        snapshot=fingerprint(competition), expires_at=timezone.now() + timezone.timedelta(minutes=30),
    )


@transaction.atomic
def confirm(item, actor, accepted):
    if actor.pk != item.actor_id:
        raise PermissionDenied
    competition = Competition.objects.select_for_update().get(pk=item.competition_id)
    require_manager(actor, competition)
    item = PendingAction.objects.select_for_update().get(pk=item.pk)
    if item.state != "pending" or item.expires_at <= timezone.now():
        raise ValidationError("This approval has already been resolved or expired.")
    if accepted:
        if item.snapshot != fingerprint(competition):
            raise ValidationError("The competition changed. Request a fresh approval.")
        if item.action == "publish_schedule":
            publish(item.schedule, actor)
        elif item.action == "result":
            arguments = item.payload.copy()
            match = Match.objects.get(pk=arguments.pop("match"), schedule__division__competition=competition)
            director_result(match, actor, **arguments)
        elif item.action == "substitution":
            request = ParticipationRequest.objects.get(pk=item.payload["request"], registration__competition=competition)
            resolve_request(request, actor, True)
        else:
            transition(competition, actor, item.action)
    item.state = "confirmed" if accepted else "canceled"
    item.save(update_fields=["state"])
    AuditLog.objects.create(actor=actor, competition=competition, action="ai_approval", details={"approval": item.pk, "state": item.state})
