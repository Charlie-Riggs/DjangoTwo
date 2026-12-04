from datetime import datetime, time, timedelta

from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models import F, Q
from django.urls import reverse
from django.utils import timezone

USER = settings.AUTH_USER_MODEL


class Skill(models.TextChoices):
    BEGINNER = "beginner", "Beginner"
    INTERMEDIATE = "intermediate", "Intermediate"
    ADVANCED = "advanced", "Advanced"


class Facility(models.Model):
    name = models.CharField(max_length=120, unique=True)

    def __str__(self):
        return self.name


class Court(models.Model):
    facility = models.ForeignKey(Facility, on_delete=models.PROTECT, related_name="courts")
    name = models.CharField(max_length=80)
    active = models.BooleanField(default=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["facility", "name"], name="unique_court")]

    def __str__(self):
        return f"{self.facility} · {self.name}"


class Competition(models.Model):
    class Kind(models.TextChoices):
        LEAGUE = "league", "League"
        TOURNAMENT = "tournament", "Tournament"

    class EntryType(models.TextChoices):
        TEAMS = "teams", "Teams (doubles)"
        INDIVIDUAL = "individual", "Individuals (scramble)"
        MIXED = "mixed", "Individuals and teams (count total players)"

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        OPEN = "open", "Registration open"
        CLOSED = "closed", "Registration closed"
        SCHEDULED = "scheduled", "Scheduled"
        ACTIVE = "active", "In progress"
        COMPLETE = "complete", "Completed"
        CANCELED = "canceled", "Canceled"
        ARCHIVED = "archived", "Archived"

    name = models.CharField(max_length=140)
    kind = models.CharField(max_length=10, choices=Kind.choices)
    description = models.TextField(blank=True)
    facility = models.ForeignKey(Facility, on_delete=models.PROTECT)
    start_date = models.DateField()
    end_date = models.DateField()
    registration_opens = models.DateTimeField(null=True, blank=True)
    registration_closes = models.DateTimeField(null=True, blank=True)
    registration_override_until = models.DateTimeField(null=True, blank=True)
    capacity = models.PositiveIntegerField(validators=[MinValueValidator(1)])
    entry_type = models.CharField(max_length=10, choices=EntryType.choices, default=EntryType.MIXED)
    invite_code = models.CharField(max_length=128, blank=True, editable=False)
    published_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.DRAFT, db_index=True)
    owner = models.ForeignKey(USER, on_delete=models.PROTECT, related_name="owned_competitions")
    administrators = models.ManyToManyField(USER, through="CompetitionAdministrator", blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        permissions = [("manage_all_competitions", "Manage all competitions")]
        constraints = [models.CheckConstraint(condition=Q(end_date__gte=F("start_date")), name="competition_date_order")]

    def __str__(self):
        return self.name

    def default_registration_window(self, now=None):
        now = now or timezone.now()
        cutoff = timezone.make_aware(datetime.combine(self.start_date, time.min))
        opening = timezone.make_aware(datetime.combine(self.start_date - timedelta(days=7), time.min))
        return (max(opening, now) if now < cutoff else opening), cutoff

    @property
    def registration_is_open(self):
        now = timezone.now()
        if self.status == self.Status.CANCELED or not self.published_at:
            return False
        if self.registration_override_until and now < self.registration_override_until:
            return True
        opening, closing = self.default_registration_window(now)
        return self.status == self.Status.OPEN and (self.registration_opens or opening) <= now < (self.registration_closes or closing)

    @property
    def capacity_label(self):
        unit = "team" if self.entry_type == self.EntryType.TEAMS else "player"
        return unit if self.capacity == 1 else f"{unit}s"

    def entrant_capacity(self, kind):
        if kind == Division.Kind.SCRAMBLE or self.entry_type == self.EntryType.TEAMS:
            return self.capacity
        return self.capacity // 2

    def permits_division(self, kind):
        if self.entry_type == self.EntryType.MIXED:
            return True
        return (kind == Division.Kind.SCRAMBLE) == (self.entry_type == self.EntryType.INDIVIDUAL)

    def set_join_code(self, code):
        self.invite_code = make_password(code) if code else ""

    def get_absolute_url(self):
        return reverse("competition", args=[self.pk])


class CompetitionAdministrator(models.Model):
    competition = models.ForeignKey(Competition, on_delete=models.CASCADE)
    user = models.ForeignKey(USER, on_delete=models.CASCADE)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["competition", "user"], name="unique_competition_admin")]


class Division(models.Model):
    class Kind(models.TextChoices):
        MEN = "men", "Men’s Doubles"
        WOMEN = "women", "Women’s Doubles"
        MIXED = "mixed", "Mixed Doubles"
        SCRAMBLE = "scramble", "Scramble"

    class Format(models.TextChoices):
        ROUND_ROBIN = "rr", "Single round robin"
        DOUBLE_ROUND_ROBIN = "rr2", "Double round robin"
        REPEATED = "repeat", "Repeated round robin"
        PARTIAL = "partial", "Partial round robin"
        SCRAMBLE = "scramble", "Individual scramble"
        SINGLE = "single", "Single elimination"
        DOUBLE = "double", "Double elimination"
        POOLS_SINGLE = "pool_single", "Pool play + single elimination"
        POOLS_DOUBLE = "pool_double", "Pool play + double elimination"

    competition = models.ForeignKey(Competition, on_delete=models.CASCADE, related_name="divisions")
    skill = models.CharField(max_length=16, choices=Skill.choices)
    kind = models.CharField(max_length=10, choices=Kind.choices)
    format = models.CharField(max_length=16, choices=Format.choices)
    fee = models.DecimalField(max_digits=8, decimal_places=2, default=0, validators=[MinValueValidator(0)])
    transition_minutes = models.PositiveSmallIntegerField(default=0)
    opponent_limit = models.PositiveSmallIntegerField(default=0, help_text="Zero allows the format’s normal pairings.")
    partner_limit = models.PositiveSmallIntegerField(default=0, help_text="Scramble only. Zero minimizes repeats without a hard cap.")
    schedule_seed = models.PositiveIntegerField(default=0)
    match_minutes = models.PositiveSmallIntegerField(default=30, choices=[(30, "30 minutes"), (15, "15 minutes")])
    repeats = models.PositiveSmallIntegerField(default=1, validators=[MinValueValidator(1)])
    pool_count = models.PositiveSmallIntegerField(default=2, validators=[MinValueValidator(2)])
    pool_size = models.PositiveSmallIntegerField(default=0, help_text="Zero distributes teams evenly.")
    pool_game_target = models.PositiveSmallIntegerField(default=0, help_text="Zero plays all pool pairings for the configured repetitions.")
    pool_assignment = models.CharField(max_length=8, choices=[("balanced", "Balanced by seed"), ("random", "Random"), ("manual", "Manual")], default="balanced")
    manual_pools = models.JSONField(default=dict, blank=True, help_text='For manual pools, use a JSON object such as {"Pool 1": [1, 4], "Pool 2": [2, 3]} with team IDs.')
    third_place_match = models.BooleanField(default=False, help_text="Single-elimination brackets only.")
    pool_advance = models.PositiveSmallIntegerField(default=2, validators=[MinValueValidator(1)])
    ranking = models.CharField(max_length=6, choices=[("wins", "Wins and losses"), ("points", "Total points")], default="wins")
    player_scoring = models.BooleanField(default=True)
    allow_substitutes = models.BooleanField(default=True)
    registration_override_until = models.DateTimeField(null=True, blank=True, editable=False)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["competition", "skill", "kind"], name="unique_division")]

    @property
    def registration_is_open(self):
        competition = self.competition
        return competition.registration_is_open or (
            competition.published_at is not None and competition.status != Competition.Status.CANCELED
            and self.registration_override_until is not None and timezone.now() < self.registration_override_until
        )

    @property
    def capacity(self):
        return self.competition.capacity

    def clean(self):
        from django.core.exceptions import ValidationError
        if self.competition_id and not self.competition.permits_division(self.kind):
            raise ValidationError({"kind": "This division type does not match the competition entry type."})
        if (self.kind == self.Kind.SCRAMBLE) != (self.format == self.Format.SCRAMBLE):
            raise ValidationError({"format": "Scramble divisions require the individual scramble format."})

    def __str__(self):
        return f"{self.get_skill_display()} {self.get_kind_display()}"


class Team(models.Model):
    division = models.ForeignKey(Division, on_delete=models.CASCADE, related_name="teams")
    name = models.CharField(max_length=140)
    seed = models.PositiveIntegerField(null=True, blank=True)

    def __str__(self):
        return self.name


class Registration(models.Model):
    competition = models.ForeignKey(Competition, on_delete=models.CASCADE)
    division = models.ForeignKey(Division, on_delete=models.PROTECT, related_name="registrations")
    player = models.ForeignKey(USER, on_delete=models.PROTECT)
    team = models.ForeignKey(Team, on_delete=models.PROTECT, null=True, blank=True, related_name="members")
    fee = models.DecimalField(max_digits=8, decimal_places=2)
    acknowledged_at = models.DateTimeField(null=True)
    refund_policy_version = models.CharField(max_length=24, default="2026-11-v1")
    paid_at = models.DateTimeField(null=True, blank=True)
    withdrawn_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    director_added = models.BooleanField(default=False)
    reservation_expires_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["competition", "player"], name="one_division_per_competition")]

    def __str__(self):
        return self.player.get_full_name() or self.player.username


class PartnerInvitation(models.Model):
    registration = models.ForeignKey(Registration, on_delete=models.CASCADE)
    recipient = models.ForeignKey(USER, on_delete=models.CASCADE)
    state = models.CharField(max_length=8, choices=[("pending", "Pending"), ("accepted", "Accepted"), ("declined", "Declined")], default="pending")

    class Meta:
        constraints = [models.UniqueConstraint(fields=["registration", "recipient"], name="unique_partner_invitation")]


class Session(models.Model):
    division = models.ForeignKey(Division, on_delete=models.CASCADE, related_name="sessions")
    name = models.CharField(max_length=80)
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    courts = models.ManyToManyField(Court)
    game_target = models.PositiveSmallIntegerField(default=0, help_text="Leave at zero for the format default.")

    class Meta:
        ordering = ["starts_at", "pk"]
        constraints = [models.CheckConstraint(condition=Q(ends_at__gt=F("starts_at")), name="session_time_order")]

    def __str__(self):
        return self.name


class ScheduleVersion(models.Model):
    division = models.ForeignKey(Division, on_delete=models.CASCADE, related_name="schedules")
    created_by = models.ForeignKey(USER, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)
    published_at = models.DateTimeField(null=True, blank=True)
    retired_at = models.DateTimeField(null=True, blank=True)
    pool_assignments = models.JSONField(default=dict, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["division"], condition=Q(published_at__isnull=False, retired_at__isnull=True), name="one_active_schedule")]


class Match(models.Model):
    class Outcome(models.TextChoices):
        SCHEDULED = "scheduled", "Scheduled"
        COMPLETE = "complete", "Complete"
        FORFEIT = "forfeit", "Forfeit"
        DOUBLE_FORFEIT = "double_forfeit", "Double forfeit"
        CANCELED = "canceled", "Canceled"
        BYE = "bye", "Bye"

    schedule = models.ForeignKey(ScheduleVersion, on_delete=models.CASCADE, related_name="matches")
    session = models.ForeignKey(Session, on_delete=models.PROTECT)
    court = models.ForeignKey(Court, on_delete=models.PROTECT, null=True, blank=True)
    starts_at = models.DateTimeField(null=True, blank=True, db_index=True)
    ends_at = models.DateTimeField(null=True, blank=True)
    round_number = models.PositiveIntegerField(default=1)
    stage = models.CharField(max_length=24, default="League")
    team_a = models.ForeignKey(Team, on_delete=models.PROTECT, null=True, blank=True, related_name="+")
    team_b = models.ForeignKey(Team, on_delete=models.PROTECT, null=True, blank=True, related_name="+")
    outcome = models.CharField(max_length=16, choices=Outcome.choices, default=Outcome.SCHEDULED)
    locked = models.BooleanField(default=False)
    winner = models.PositiveSmallIntegerField(null=True, blank=True)
    advancement_side = models.PositiveSmallIntegerField(null=True, blank=True)
    score_a = models.PositiveIntegerField(null=True, blank=True)
    score_b = models.PositiveIntegerField(null=True, blank=True)

    class Meta:
        ordering = ["starts_at", "round_number", "pk"]

    def get_absolute_url(self):
        return reverse("match", args=[self.pk])


class MatchParticipant(models.Model):
    match = models.ForeignKey(Match, on_delete=models.CASCADE, related_name="participants")
    registration = models.ForeignKey(Registration, on_delete=models.PROTECT)
    actual_player = models.ForeignKey(USER, on_delete=models.PROTECT)
    side = models.PositiveSmallIntegerField(choices=[(1, "A"), (2, "B")])

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["match", "registration"], name="unique_official_match_participant"),
            models.UniqueConstraint(fields=["match", "actual_player"], name="unique_actual_match_participant"),
        ]


class ScoreSubmission(models.Model):
    match = models.ForeignKey(Match, on_delete=models.CASCADE, related_name="submissions")
    player = models.ForeignKey(USER, on_delete=models.PROTECT)
    side = models.PositiveSmallIntegerField()
    score_a = models.PositiveIntegerField()
    score_b = models.PositiveIntegerField()
    state = models.CharField(max_length=12, default="pending")
    resolved_by = models.ForeignKey(USER, on_delete=models.PROTECT, null=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["match"], condition=Q(state__in=["pending", "disputed"]), name="one_unresolved_score")]


class BracketSlot(models.Model):
    match = models.ForeignKey(Match, on_delete=models.CASCADE, related_name="slots")
    side = models.PositiveSmallIntegerField()
    source = models.ForeignKey(Match, on_delete=models.PROTECT, related_name="destinations")
    receives_loser = models.BooleanField(default=False)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["match", "side"], name="unique_bracket_slot")]


class ParticipationRequest(models.Model):
    registration = models.ForeignKey(Registration, on_delete=models.PROTECT)
    match = models.ForeignKey(Match, on_delete=models.PROTECT, null=True, blank=True)
    substitute = models.ForeignKey(USER, on_delete=models.PROTECT, null=True, blank=True, related_name="+")
    reason = models.TextField()
    state = models.CharField(max_length=12, default="pending")
    created_at = models.DateTimeField(auto_now_add=True)


class Notification(models.Model):
    user = models.ForeignKey(USER, on_delete=models.CASCADE, related_name="pickleball_notifications")
    text = models.CharField(max_length=255)
    url = models.CharField(max_length=255, blank=True)
    read_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)


class AuditLog(models.Model):
    actor = models.ForeignKey(USER, on_delete=models.PROTECT)
    competition = models.ForeignKey(Competition, on_delete=models.PROTECT, null=True)
    action = models.CharField(max_length=60)
    details = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)


class PoolSeed(models.Model):
    match = models.ForeignKey(Match, on_delete=models.CASCADE, related_name="pool_seeds")
    side = models.PositiveSmallIntegerField(choices=[(1, "A"), (2, "B")])
    pool = models.CharField(max_length=24)
    position = models.PositiveSmallIntegerField()
    team = models.ForeignKey(Team, on_delete=models.PROTECT, null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["match", "side"], name="unique_pool_seed_side")]


class RegistrationAccess(models.Model):
    competition = models.ForeignKey(Competition, on_delete=models.CASCADE)
    player = models.ForeignKey(USER, on_delete=models.CASCADE)
    granted_by = models.ForeignKey(USER, on_delete=models.PROTECT, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["competition", "player"], name="unique_private_registration_access")]
