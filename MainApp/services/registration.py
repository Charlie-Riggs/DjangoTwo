from collections import Counter

from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import check_password
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from MainApp.models import Competition, Division, Notification, PartnerInvitation, Registration, RegistrationAccess, Team

REFUND_POLICY = "Registration fees are charged per player and are nonrefundable by default."
RESERVATION_MINUTES = 45


def occupied(queryset, now):
    return queryset.filter(withdrawn_at__isnull=True).filter(
        Q(paid_at__isnull=False) | Q(fee=0) | Q(reservation_expires_at__gt=now)
    )


def capacity_used(competition, now, exclude=None, incoming=None):
    records = list(occupied(Registration.objects.filter(competition=competition).exclude(pk=exclude), now)
                   .values_list("division_id", "team_id"))
    if incoming is not None:
        records.append(incoming)
    if competition.entry_type != Competition.EntryType.TEAMS:
        return len(records)
    teams = {team for _, team in records if team is not None}
    unpaired = Counter(division for division, team in records if team is None)
    return len(teams) + sum((count + 1) // 2 for count in unpaired.values())


def verify_capacity(competition, division, now, exclude=None):
    team_id = Registration.objects.filter(pk=exclude).values_list("team_id", flat=True).first() if exclude else None
    if capacity_used(competition, now, exclude, (division.pk, team_id)) > competition.capacity:
        raise ValidationError(f"Registration capacity of {competition.capacity} {competition.capacity_label} has been reached.")


def gender(player):
    return getattr(getattr(player, "player_profile", None), "gender", "")


def eligible_player(player, division):
    required = {Division.Kind.MEN: "man", Division.Kind.WOMEN: "woman"}
    if division.kind in required and gender(player) != required[division.kind]:
        raise ValidationError("Your profile does not meet this division’s eligibility requirements.")
    if division.kind == Division.Kind.MIXED and gender(player) not in {"man", "woman"}:
        raise ValidationError("Update your profile with a gender selection to enter mixed doubles.")


@transaction.atomic
def register(player, division, acknowledged, code="", invitation=None):
    competition = Competition.objects.select_for_update().get(pk=division.competition_id)
    division = Division.objects.get(pk=division.pk, competition=competition)
    now = timezone.now()
    if not division.registration_is_open:
        raise ValidationError("Registration is closed.")
    has_access = RegistrationAccess.objects.filter(competition=competition, player=player).exists()
    has_invitation = invitation and PartnerInvitation.objects.filter(pk=invitation.pk, recipient=player,
        state="pending", registration__division=division, registration__withdrawn_at__isnull=True).exists()
    if competition.invite_code and not (has_access or has_invitation):
        key = f"waco-join-attempts:{competition.pk}:{player.pk}"
        cache.add(key, 0, 600)
        if cache.get(key, 0) >= 8:
            raise ValidationError("Too many incorrect codes. Wait ten minutes before trying again.")
        if not check_password(code, competition.invite_code):
            try:
                cache.incr(key)
            except ValueError:
                cache.set(key, 1, 600)
            raise ValidationError("Enter the private registration code.")
        cache.delete(key)
    if not acknowledged:
        raise ValidationError("Acknowledge the registration policy to continue.")
    eligible_player(player, division)
    if Registration.objects.filter(competition=competition, player=player).exists():
        raise ValidationError("You already have a registration in this competition.")
    verify_capacity(competition, division, now)
    return Registration.objects.create(
        player=player, division=division, competition=competition, fee=division.fee,
        acknowledged_at=now, reservation_expires_at=now + timezone.timedelta(minutes=RESERVATION_MINUTES),
    )


@transaction.atomic
def pair(first, second, allow_published=False):
    competition = Competition.objects.select_for_update().get(pk=first.competition_id)
    registrations = Registration.objects.in_bulk([first.pk, second.pk])
    first, second = registrations[first.pk], registrations[second.pk]
    if (
        first.pk == second.pk or first.division_id != second.division_id
        or first.division.kind == Division.Kind.SCRAMBLE
        or first.team_id or second.team_id or first.withdrawn_at or second.withdrawn_at
    ):
        raise ValidationError("Both players must be unpaired in the same doubles division.")
    if not (allow_published or first.division.registration_is_open) and first.division.schedules.filter(published_at__isnull=False, retired_at__isnull=True).exists():
        raise ValidationError("Team formation is closed for the published schedule.")
    for registration in (first, second):
        eligible_player(registration.player, first.division)
    if first.division.kind == Division.Kind.MIXED and gender(first.player) == gender(second.player):
        raise ValidationError("Mixed doubles requires one man and one woman.")
    team = Team.objects.create(division=first.division, name=f"{first} / {second}")
    Registration.objects.filter(pk__in=[first.pk, second.pk]).update(team=team)
    return team


def invite(registration, username):
    recipient = get_user_model().objects.filter(username__iexact=username, is_active=True).first()
    if not recipient or recipient.pk == registration.player_id or registration.team_id or registration.withdrawn_at or registration.division.kind == Division.Kind.SCRAMBLE:
        raise ValidationError("Choose an eligible doubles partner.")
    invitation, created = PartnerInvitation.objects.get_or_create(registration=registration, recipient=recipient)
    if created:
        Notification.objects.create(user=recipient, text=f"{registration} invited you to play doubles in {registration.competition}.", url="/dashboard/")
    return invitation


def eligible_registrations(division):
    return division.registrations.filter(withdrawn_at__isnull=True, player__is_active=True).filter(Q(fee=0) | Q(paid_at__isnull=False))


def entrants(division):
    confirmed = []
    for item in eligible_registrations(division).select_related("player__player_profile", "team"):
        try:
            eligible_player(item.player, division)
        except ValidationError:
            continue
        confirmed.append(item)
    if division.kind == Division.Kind.SCRAMBLE:
        return [(registration, [registration]) for registration in confirmed]
    members = {}
    for registration in confirmed:
        if registration.team_id:
            members.setdefault(registration.team, []).append(registration)
    return sorted(
        [(team, players) for team, players in members.items() if len(players) == 2
         and (division.kind != Division.Kind.MIXED or gender(players[0].player) != gender(players[1].player))],
        key=lambda item: (item[0].seed or 2**31, item[0].pk),
    )

@transaction.atomic
def add_roster_entries(division, actor, first, second=None):
    from MainApp.models import AuditLog
    from MainApp.services.access import require_manager

    competition = Competition.objects.select_for_update().get(pk=division.competition_id)
    require_manager(actor, competition)
    if competition.status == Competition.Status.CANCELED:
        raise ValidationError("This competition has been canceled.")
    if (division.kind == Division.Kind.SCRAMBLE) == bool(second):
        raise ValidationError("Choose one player for scramble or two distinct players for doubles.")
    now = timezone.now()
    entries = []
    for player in (first, second) if second else (first,):
        eligible_player(player, division)
        item = Registration.objects.filter(competition=competition, player=player).first()
        if item:
            if item.division_id != division.pk or item.withdrawn_at or (second and item.team_id):
                raise ValidationError("One player already has an incompatible registration or team.")
            verify_capacity(competition, division, now, exclude=item.pk)
            item.director_added = True
            item.reservation_expires_at = now + timezone.timedelta(minutes=RESERVATION_MINUTES)
            item.save(update_fields=["director_added", "reservation_expires_at"])
        else:
            verify_capacity(competition, division, now)
            item = Registration.objects.create(
                competition=competition, division=division, player=player, fee=division.fee,
                acknowledged_at=None, director_added=True,
                reservation_expires_at=now + timezone.timedelta(minutes=RESERVATION_MINUTES),
            )
        entries.append(item)
    if second:
        pair(*entries, allow_published=True)
    AuditLog.objects.create(actor=actor, competition=competition, action="manual_roster_entry",
                            details={"division": division.pk, "registrations": [item.pk for item in entries]})
    Notification.objects.bulk_create([
        Notification(user=item.player, text=f"A director added you to {competition}. Review your registration and any fee on your dashboard.",
                     url="/dashboard/") for item in entries
    ])
