from secrets import token_urlsafe

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from MainApp.models import AuditLog, Competition, Division, Match, Notification, ParticipationRequest, Registration, Session
from MainApp.services.access import can_create, require_manager
from MainApp.services.registration import eligible_player, gender
from MainApp.services.scheduling import conflicts


@transaction.atomic
def duplicate(source, actor, start_date, name, end_date=None, registration_opens=None, registration_closes=None):
    require_manager(actor, source)
    if not can_create(actor):
        from django.core.exceptions import PermissionDenied
        raise PermissionDenied
    offset = start_date - source.start_date
    new = Competition(
        name=name, kind=source.kind, owner=actor, description=source.description, facility=source.facility,
        start_date=start_date, end_date=end_date or source.end_date + offset, capacity=source.capacity, entry_type=source.entry_type,
        registration_opens=registration_opens, registration_closes=registration_closes,
    )
    if new.end_date < source.end_date + offset:
        raise ValidationError("The new dates must include all copied sessions.")
    if registration_opens and registration_closes and registration_opens >= registration_closes:
        raise ValidationError("Registration must close after it opens.")
    if source.invite_code:
        new.set_join_code(token_urlsafe(12))
    if not new.registration_opens and not new.registration_closes:
        new.registration_opens, new.registration_closes = new.default_registration_window()
    new.full_clean()
    new.save()
    for division in source.divisions.all():
        values = {field.name: getattr(division, field.name) for field in Division._meta.fields if field.name not in {"id", "competition", "registration_override_until"}}
        if values["pool_assignment"] == "manual":
            values["pool_assignment"] = "balanced"
            values["manual_pools"] = {}
        copy = Division.objects.create(competition=new, **values)
        for session in division.sessions.all():
            target = Session.objects.create(division=copy, name=session.name,
                starts_at=timezone.localtime(session.starts_at) + offset,
                ends_at=timezone.localtime(session.ends_at) + offset,
                game_target=session.game_target)
            target.courts.set(session.courts.all())
    AuditLog.objects.create(actor=actor, competition=new, action="duplicated", details={"source": source.pk})
    return new


@transaction.atomic
def transition(competition, actor, status):
    require_manager(actor, competition)
    competition = Competition.objects.select_for_update().get(pk=competition.pk)
    transitions = {
        "draft": {"open", "closed", "canceled"}, "open": {"closed", "canceled"},
        "closed": {"open", "canceled"}, "scheduled": {"active", "complete", "canceled"},
        "active": {"complete", "canceled"}, "complete": {"archived"}, "canceled": {"archived"},
    }
    if status not in transitions.get(competition.status, set()):
        raise ValidationError("That status change is unavailable.")
    if status in {"open", "closed"} and not competition.divisions.exists():
        raise ValidationError("Add at least one division before publishing.")
    if status == "complete" and Match.objects.filter(schedule__division__competition=competition,
            schedule__published_at__isnull=False, schedule__retired_at__isnull=True,
            destinations__isnull=False, outcome__in=["double_forfeit", "canceled"], advancement_side__isnull=True).exists():
        raise ValidationError("Resolve bracket adjudications before completing the competition.")
    if status == "complete" and Match.objects.filter(schedule__division__competition=competition,
            schedule__published_at__isnull=False, schedule__retired_at__isnull=True, outcome="scheduled").exists():
        raise ValidationError("Resolve remaining published matches before completing the competition.")
    before = competition.status
    competition.status = status
    if status in {"closed", "canceled"}:
        competition.registration_override_until = None
        competition.divisions.update(registration_override_until=None)
    if status in {"open", "closed"} and not competition.published_at:
        competition.published_at = timezone.now()
    competition.save()
    if status == "canceled":
        matches = Match.objects.filter(schedule__division__competition=competition, schedule__published_at__isnull=False,
                                       schedule__retired_at__isnull=True, outcome="scheduled")
        matches.update(outcome="canceled")
        Notification.objects.bulk_create([
            Notification(user_id=player, text=f"{competition} was canceled. Contact the director about your registration.",
                         url=competition.get_absolute_url())
            for player in Registration.objects.filter(competition=competition, withdrawn_at__isnull=True).values_list("player_id", flat=True)
        ])
    AuditLog.objects.create(actor=actor, competition=competition, action="competition_status",
                            details={"before": before, "after": status})


@transaction.atomic
def resolve_request(item, actor, approve):
    registration = item.registration
    competition = registration.competition
    require_manager(actor, competition)
    Competition.objects.select_for_update().get(pk=competition.pk)
    from MainApp.services.scheduling import lock_courts
    lock_courts(registration.division)
    item.refresh_from_db()
    if item.state != "pending":
        raise ValidationError("This request was already resolved.")
    details = {"request": item.pk, "approved": approve}
    if approve and item.match_id and not item.substitute_id:
        if item.match.schedule.retired_at or item.match.outcome != "scheduled":
            raise ValidationError("This absence no longer applies to an active scheduled match.")
    elif approve and item.match_id:
        match, player = item.match, item.substitute
        if not player or not player.is_active or not registration.division.allow_substitutes or match.outcome != "scheduled" or match.submissions.exists():
            raise ValidationError("This substitution cannot be applied.")
        if not match.schedule.published_at or match.schedule.retired_at or match.schedule.division_id != registration.division_id:
            raise ValidationError("Select a current published match in this division.")
        eligible_player(player, registration.division)
        if registration.division.kind == Division.Kind.MIXED and gender(player) != gender(registration.player):
            raise ValidationError("A mixed-doubles substitute must preserve division eligibility.")
        if Registration.objects.filter(competition=competition, player=player).exclude(division=registration.division).exists():
            raise ValidationError("This player is registered in another division.")
        actual = match.participants.filter(registration=registration).first()
        if not actual or match.participants.filter(actual_player=player).exists():
            raise ValidationError("The substitute or original participant is unavailable.")
        overlaps = Match.objects.filter(
            participants__actual_player=player, schedule__published_at__isnull=False, schedule__retired_at__isnull=True,
            starts_at__lt=match.ends_at, ends_at__gt=match.starts_at,
        ).exclude(pk=match.pk).exclude(outcome="canceled")
        if overlaps.exists():
            raise ValidationError("The substitute has an overlapping match.")
        partner = match.participants.filter(side=actual.side).exclude(pk=actual.pk).first()
        if partner and Match.objects.filter(schedule=match.schedule, participants__actual_player=player).exclude(pk=match.pk).filter(participants__actual_player=partner.actual_player).exists():
            details["warning"] = "Review actual partner history for a possible repeat physical partnership."
        details.update(original=registration.player_id, before=actual.actual_player_id, substitute=player.pk)
        actual.actual_player = player
        actual.save(update_fields=["actual_player"])
        Notification.objects.create(user=player, text="Your substitution was approved.", url=match.get_absolute_url())
    elif approve:
        registration.withdrawn_at = timezone.now()
        registration.save(update_fields=["withdrawn_at"])
    item.state = "approved" if approve else "declined"
    item.save(update_fields=["state"])
    AuditLog.objects.create(actor=actor, competition=competition, action="participation_request", details=details)
    Notification.objects.create(user=registration.player, text=f"Your participation request was {item.state}.", url=competition.get_absolute_url())
    return details.get("warning")
