from django import forms
from django.utils import timezone
from django.utils.formats import date_format
from django.contrib.auth import get_user_model

from MainApp.models import Competition, Division, Match, Session, Skill
from MainApp.services.registration import REFUND_POLICY

DATE = forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d")
class QuarterHourWidget(forms.MultiWidget):
    def __init__(self):
        slots = [(f"{hour:02d}:{minute:02d}", f"{hour % 12 or 12}:{minute:02d} {'AM' if hour < 12 else 'PM'}")
                 for hour in range(24) for minute in (0, 15, 30, 45)]
        super().__init__((forms.DateInput(attrs={"type": "date", "aria-label": "Date"}, format="%Y-%m-%d"),
                          forms.Select(attrs={"aria-label": "Time (Central)"}, choices=[("", "Select time"), *slots])))

    def decompress(self, value):
        from django.utils import timezone
        if not value:
            return [None, None]
        if isinstance(value, str):
            return value.replace("T", " ").split(" ", 1)
        if timezone.is_aware(value):
            value = timezone.localtime(value)
        return [value.date(), value.strftime("%H:%M")]

    def value_from_datadict(self, data, files, name):
        if name in data:
            return data.get(name)
        date, time = super().value_from_datadict(data, files, name)
        if date and time:
            return f"{date}T{time}"
        return "Incomplete date or time" if date or time else ""


class QuarterHourField(forms.DateTimeField):
    widget = QuarterHourWidget

    def clean(self, value):
        value = super().clean(value)
        if value and (value.minute % 15 or value.second or value.microsecond):
            raise forms.ValidationError("Choose a time on a 15-minute boundary.")
        return value


class CompetitionForm(forms.ModelForm):
    join_code = forms.CharField(max_length=80, min_length=8, required=False, widget=forms.PasswordInput,
                                help_text="Enter a new private registration code or leave it blank.")
    generate_code = forms.BooleanField(required=False, label="Generate a new private registration code")
    clear_code = forms.BooleanField(required=False, label="Clear the code and allow public registration")
    class Meta:
        model = Competition
        fields = ("name", "kind", "description", "facility", "start_date", "end_date", "entry_type", "capacity",
                  )
        widgets = {"start_date": DATE, "end_date": DATE}
        help_texts = {"capacity": "Enter the total number of teams or players for the selected entry type. All divisions share this limit."}

    def clean(self):
        values = super().clean()
        if sum(bool(values.get(field)) for field in ("join_code", "generate_code", "clear_code")) > 1:
            raise forms.ValidationError("Choose one registration code action at a time.")
        return values


class DivisionForm(forms.ModelForm):
    optional_settings = ("repeats", "transition_minutes", "schedule_seed", "pool_count", "pool_advance",
                         "pool_size", "pool_game_target", "pool_assignment", "manual_pools", "third_place_match")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.competition_id:
            self.fields["kind"].choices = [
                (value, label) for value, label in Division.Kind.choices
                if self.instance.competition.permits_division(value)
            ]

    def standard_fields(self):
        return [field for field in self if field.name not in self.optional_settings]

    def optional_fields(self):
        return [self[name] for name in self.optional_settings]

    class Meta:
        model = Division
        exclude = ("competition", "opponent_limit", "partner_limit")


class AddDivisionsForm(DivisionForm):
    skills = forms.MultipleChoiceField(
        label="Skill levels", choices=Skill.choices, widget=forms.CheckboxSelectMultiple,
        initial=Skill.values, help_text="Each selected level gets its own division. You can edit their settings separately.",
    )
    field_order = ["skills", "kind", "format", "fee"]

    class Meta(DivisionForm.Meta):
        exclude = (*DivisionForm.Meta.exclude, "skill")


class SessionForm(forms.ModelForm):
    starts_at = QuarterHourField()
    ends_at = QuarterHourField()
    name = forms.CharField(max_length=80, required=False, label="Session name",
        help_text="Use a label like Saturday Morning or Finals. Leave blank to name it from the start day and time.",
        widget=forms.TextInput(attrs={"placeholder": "e.g. Saturday Morning"}))
    game_target = forms.IntegerField(min_value=0, max_value=32767, required=False, label="Games per team or player",
        help_text="Leave blank for the format default. Single round robin schedules one game against each other eligible team.")
    class Meta:
        model = Session
        exclude = ("division",)
        widgets = {"courts": forms.CheckboxSelectMultiple}

    def __init__(self, *args, division, **kwargs):
        super().__init__(*args, **kwargs)
        self.division = division
        self.fields["courts"].queryset = division.competition.facility.courts.filter(active=True).order_by("name")
        self.fields["courts"].label_from_instance = lambda court: court.name
        self.fields["courts"].help_text = "Select the courts available during this session."

        if division.format in {Division.Format.SINGLE, Division.Format.DOUBLE}:
            self.fields["game_target"].disabled = True
            self.fields["game_target"].help_text = "The elimination bracket determines how many games each team plays."
        elif division.kind == Division.Kind.SCRAMBLE:
            self.fields["game_target"].label = "Games per player"
        else:
            self.fields["game_target"].label = "Games per team"

    def clean_game_target(self):
        if self.division.format in {Division.Format.SINGLE, Division.Format.DOUBLE}:
            return 0
        return self.cleaned_data["game_target"] or 0

    def clean(self):
        from django.utils import timezone
        values = super().clean()
        start = values.get("starts_at")
        previous_name = (date_format(timezone.localtime(self.instance.starts_at), "l, M j · g:i A")
                         if self.instance.pk else None)
        if start and (not values.get("name") or values["name"] == previous_name):
            values["name"] = date_format(timezone.localtime(start), "l, M j · g:i A")
        competition = self.division.competition
        for field in ("starts_at", "ends_at"):
            value = values.get(field)
            if value and not competition.start_date <= timezone.localtime(value).date() <= competition.end_date:
                self.add_error(field, "Session must fall within competition dates.")
        return values


class RegistrationForm(forms.Form):
    acknowledge = forms.BooleanField(label=f"I acknowledge that {REFUND_POLICY[0].lower() + REFUND_POLICY[1:]}")
    code = forms.CharField(max_length=80, required=False, label="Private registration code", widget=forms.PasswordInput)


class InviteForm(forms.Form):
    username = forms.CharField(max_length=150, label="Partner username")


class ScoreForm(forms.Form):
    a = forms.IntegerField(min_value=0, label="Side A")
    b = forms.IntegerField(min_value=0, label="Side B")


class DirectorScoreForm(ScoreForm):
    action = forms.ChoiceField(choices=[
        ("score", "Official score / correction"), ("forfeit_a", "Side A forfeits"),
        ("forfeit_b", "Side B forfeits"), ("double_forfeit", "Both sides forfeit"), ("cancel", "Cancel match"),
        ("resolve_a", "Resolve bracket dispute in favor of Side A"),
        ("resolve_b", "Resolve bracket dispute in favor of Side B"),
    ])
    reason = forms.CharField(max_length=500)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["a"].required = self.fields["b"].required = False
        self.order_fields(["action", "a", "b", "reason"])


class ParticipationForm(forms.Form):
    match = forms.ModelChoiceField(queryset=Match.objects.none(), required=False, label="Match for substitution")
    substitute = forms.CharField(max_length=150, required=False, label="Substitute username")
    reason = forms.CharField(max_length=500)

    def __init__(self, *args, registration, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["match"].queryset = Match.objects.filter(participants__registration=registration,
            schedule__published_at__isnull=False, schedule__retired_at__isnull=True, outcome="scheduled")
        self.fields["match"].label_from_instance = lambda match: f"{match.session} · Round {match.round_number} · {match.court}"

    def clean(self):
        data = super().clean()
        if data.get("substitute") and not data.get("match"):
            raise forms.ValidationError("Choose a match for the substitute. Leave both blank to request withdrawal.")
        if data.get("substitute"):
            player = get_user_model().objects.filter(username__iexact=data["substitute"], is_active=True).first()
            if not player:
                self.add_error("substitute", "This player account was not found.")
            data["substitute"] = player
        return data


class DuplicateForm(forms.Form):
    name = forms.CharField(max_length=140)
    start_date = forms.DateField(widget=DATE)
    end_date = forms.DateField(widget=DATE, required=False, help_text="Leave blank to preserve the original duration.")


class AdvanceForm(forms.Form):
    order = forms.CharField(required=False, label="Tied team IDs in seed order (comma-separated)")
    reason = forms.CharField(required=False, max_length=500)

    def clean_order(self):
        try:
            keys = [int(item.strip()) for item in self.cleaned_data["order"].split(",") if item.strip()]
        except ValueError as error:
            raise forms.ValidationError("Enter comma-separated numerical team IDs.") from error
        if len(keys) != len(set(keys)):
            raise forms.ValidationError("Enter each team ID once.")
        return keys


class MatchMoveForm(forms.Form):
    session = forms.ModelChoiceField(queryset=Session.objects.none())
    court = forms.ModelChoiceField(queryset=None)
    wave = forms.IntegerField(min_value=1, label="Round")
    locked = forms.BooleanField(required=False, label="Lock this assignment")
    confirmed = forms.BooleanField(required=False, label="Confirm a published change or a move that changes weekly game targets")

    def __init__(self, *args, match, **kwargs):
        initial = {"session": match.session_id, "court": match.court_id, "wave": match.round_number, "locked": match.locked}
        super().__init__(*args, initial=initial, **kwargs)
        division = match.schedule.division
        self.fields["session"].queryset = division.sessions.all()
        self.fields["court"].queryset = division.competition.facility.courts.filter(active=True)


class EstimateForm(forms.Form):
    count = forms.IntegerField(min_value=2, label="Hypothetical number of entrants")


class RankingForm(forms.Form):
    ranking = forms.ChoiceField(choices=[("wins", "Wins and losses"), ("points", "Total points")])


class SeedForm(forms.Form):
    order = forms.CharField(label="Eligible team IDs in seed order (comma-separated)")
    clean_order = AdvanceForm.clean_order


class ManualMatchForm(MatchMoveForm):
    team_a = forms.ModelChoiceField(queryset=None, label="Side A team")
    team_b = forms.ModelChoiceField(queryset=None, label="Side B team")

    def __init__(self, *args, match, version, **kwargs):
        from MainApp.services.registration import entrants
        item = match or Match(schedule=version, round_number=1)
        super().__init__(*args, match=item, **kwargs)
        self.fields.pop("locked")
        self.fields["confirmed"].label = "Confirm the change to game targets or opponent distribution"
        self.fields["confirmed"].required = True
        eligible = [team.pk for team, _ in entrants(version.division)]
        for side in ("team_a", "team_b"):
            self.fields[side].queryset = version.division.teams.filter(pk__in=eligible)
        if match:
            self.initial.update(team_a=match.team_a_id, team_b=match.team_b_id)


class CopySessionForm(forms.Form):
    confirm = forms.BooleanField(label="Copy duration, courts, and game targets to all later sessions")


class CompetitionPublicationForm(forms.Form):
    status = forms.ChoiceField(label="Registration after publication",
                               choices=[("open", "Open registration"), ("closed", "Keep registration closed")])
    confirm = forms.BooleanField(label="I have reviewed the competition and confirm publication")


class DirectorSubstitutionForm(forms.Form):
    original = forms.ModelChoiceField(queryset=None, label="Original registered player")
    username = forms.CharField(max_length=150, label="Substitute username")
    reason = forms.CharField(max_length=500)

    def __init__(self, *args, match, **kwargs):
        from MainApp.models import Registration
        super().__init__(*args, **kwargs)
        self.fields["original"].queryset = Registration.objects.filter(
            pk__in=match.participants.values_list("registration_id", flat=True)).select_related("player")

    def clean_username(self):
        user = get_user_model().objects.filter(username__iexact=self.cleaned_data["username"], is_active=True).first()
        if user is None:
            raise forms.ValidationError("This player account was not found.")
        return user


class RegistrationOverrideForm(forms.Form):
    cutoff = QuarterHourField(label="New registration cutoff (Central time)")
    reason = forms.CharField(max_length=500)

    def clean_cutoff(self):
        from django.utils import timezone
        value = self.cleaned_data["cutoff"]
        if value <= timezone.now():
            raise forms.ValidationError("Choose a cutoff in the future.")
        return value


class ManualRosterForm(forms.Form):
    first = forms.CharField(max_length=150, label="Player username")
    second = forms.CharField(max_length=150, label="Partner username")

    def __init__(self, *args, division, **kwargs):
        super().__init__(*args, **kwargs)
        if division.kind == Division.Kind.SCRAMBLE:
            self.fields.pop("second")

    def clean(self):
        data = super().clean()
        for field in self.fields:
            if data.get(field):
                user = get_user_model().objects.filter(username__iexact=data[field], is_active=True).first()
                if user:
                    data[field] = user
                else:
                    self.add_error(field, "No active account with this username.")
        if data.get("first") and data["first"] == data.get("second"):
            self.add_error("second", "Choose a different partner.")
        return data
