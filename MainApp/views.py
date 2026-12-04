from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from MainApp import forms
from MainApp.models import (
    AuditLog, Competition, Division, Match, Notification, ParticipationRequest, PartnerInvitation,
    Registration, RegistrationAccess, ScheduleVersion, Session,
)
from MainApp.services import elimination, management, registration, scheduling, scoring
from MainApp.services.access import can_create, managed_competitions, require_manager
from MainApp.services.standings import standings


def public_competitions():
    return Competition.objects.filter(published_at__isnull=False).select_related("facility")


def home(request):
    events = public_competitions().exclude(status__in=["archived", "canceled"]).order_by("start_date")
    return render(request, "home.html", {"events": events[:3]})


def competitions(request, kind):
    label = dict(Competition.Kind.choices)[kind]
    return render(request, "competitions.html", {"title": f"{label}s", "events": public_competitions().filter(kind=kind).order_by("-start_date")})


def competition(request, pk):
    event = get_object_or_404(Competition, pk=pk)
    manager = managed_competitions(request.user).filter(pk=pk).exists()
    if not event.published_at and not manager:
        from django.http import Http404
        raise Http404
    return render(request, "competition.html", {"event": event, "manager": manager})


def active_schedules():
    return ScheduleVersion.objects.filter(published_at__isnull=False, retired_at__isnull=True).filter(division__competition__published_at__isnull=False)


def score_actions(user, matches, manager=False):
    if not user.is_authenticated:
        return
    for match in matches:
        if match.schedule.division.competition.status in {"canceled", "archived"}:
            continue
        participants = list(match.participants.all())
        if len(participants) != 4 or match.outcome == "bye":
            continue
        if manager:
            match.score_action = ("Record result", reverse("official_score", args=[match.pk]))
            continue
        if match.outcome != "scheduled" or not match.schedule.division.player_scoring:
            continue
        side = next((item.side for item in participants if item.actual_player_id == user.pk), None)
        if side is None:
            continue
        unresolved = next((item for item in match.submissions.all() if item.state in {"pending", "disputed"}), None)
        if unresolved is None:
            match.score_action = ("Enter score", reverse("submit_score", args=[match.pk]))
        elif unresolved.state == "pending" and unresolved.side != side:
            match.score_action = ("Confirm or dispute", match.get_absolute_url())


def division_page(request, pk):
    division = get_object_or_404(Division.objects.filter(competition__published_at__isnull=False), pk=pk)
    version = active_schedules().filter(division=division).first()
    stage = request.GET.get("stage")
    session_id = request.GET.get("session")
    selected_session = division.sessions.filter(pk=session_id).first() if session_id and session_id.isdigit() else None
    ranking = request.GET.get("ranking")
    if ranking not in ("wins", "points"):
        ranking = division.ranking
    rows = []
    matches = Match.objects.none()
    if version:
        matches = version.matches.select_related("court", "team_a", "team_b", "session", "schedule__division__competition").prefetch_related("participants__registration__player", "submissions")
        if stage in version.pool_assignments:
            matches = matches.filter(stage=stage)
        else:
            stage = None
        if selected_session:
            matches = matches.filter(session=selected_session)
        rows = standings(version, ranking, stage=stage, keys=version.pool_assignments.get(stage),
                         session_id=selected_session.pk if selected_session else None)
    if version:
        from django.db.models import Q
        for key, field in (("round", "round_number"), ("court", "court_id"), ("team", "team_a_id")):
            value = request.GET.get(key, "")
            if value.isascii() and value.isdigit() and len(value) <= 9:
                if key == "team":
                    matches = matches.filter(Q(team_a_id=value) | Q(team_b_id=value))
                else:
                    matches = matches.filter(**{field: value})
        if request.GET.get("status") in Match.Outcome.values:
            matches = matches.filter(outcome=request.GET["status"])
        if request.GET.get("mine") and request.user.is_authenticated:
            matches = matches.filter(participants__actual_player=request.user)
        elif request.GET.get("player", "").strip():
            term = request.GET["player"].strip()[:150]
            matches = matches.filter(Q(participants__actual_player__first_name__icontains=term)
                                     | Q(participants__actual_player__last_name__icontains=term)
                                     | Q(participants__actual_player__username__icontains=term)).distinct()
        score_actions(request.user, matches, managed_competitions(request.user).filter(pk=division.competition_id).exists())
    return render(request, "division.html", {"division": division, "version": version, "matches": matches, "rows": rows,
                                              "ranking": ranking, "stage": stage, "selected_session": selected_session,
                                              "court_options": division.competition.facility.courts.order_by("name"),
                                              "team_options": division.teams.filter(pk__in=Match.objects.filter(schedule=version).values("team_a_id"))
                                              | division.teams.filter(pk__in=Match.objects.filter(schedule=version).values("team_b_id")),
                                              "outcome_options": Match.Outcome.choices,
                                              "has_bracket": version and version.matches.filter(stage__in=elimination.BRACKET_STAGES).exists()})


@login_required
def dashboard(request):
    registrations = Registration.objects.filter(player=request.user).select_related("competition", "division", "team", "payment")
    matches = Match.objects.filter(schedule__in=active_schedules(), participants__actual_player=request.user).select_related("court", "team_a", "team_b", "session")
    invitations = PartnerInvitation.objects.filter(recipient=request.user, state="pending").select_related("registration__competition", "registration__division")
    scoreable = list(matches.filter(outcome="scheduled", starts_at__lte=timezone.now())
                     .select_related("schedule__division__competition").prefetch_related("submissions", "participants"))
    score_actions(request.user, scoreable)
    action_matches = [(game, game.score_action) for game in scoreable if hasattr(game, "score_action")]
    upcoming = matches.filter(outcome="scheduled", starts_at__gte=timezone.now()).exclude(schedule__division__competition__status="canceled")
    return render(request, "dashboard.html", {"registrations": registrations, "matches": upcoming,
            "action_matches": action_matches, "previous_matches": matches.exclude(pk__in=upcoming.values("pk")).exclude(outcome="bye"),
            "invitations": invitations, "can_create": can_create(request.user), "managed": managed_competitions(request.user)})


def bound(request):
    return request.POST if request.method == "POST" else None


def form_page(request, form, title, button, action, description="", wizard_step=None, back_url=None, wizard_event=None, wizard_division=None):
    if request.method == "POST" and form.is_valid():
        try:
            return action(form.cleaned_data)
        except ValidationError as error:
            form.add_error(None, error)
    return render(request, "form.html", {"form": form, "title": title, "button": button, "description": description, "wizard_step": wizard_step, "back_url": back_url or reverse("dashboard"),
                  "wizard_event": wizard_event, "wizard_division": wizard_division or (wizard_event.divisions.first() if wizard_event else None)})


@login_required
def register(request, pk):
    division = get_object_or_404(Division.objects.filter(competition__published_at__isnull=False), pk=pk)
    invitation = PartnerInvitation.objects.filter(pk=request.GET.get("invitation", "").strip() or None,
        recipient=request.user, state="pending", registration__division=division).first() if request.GET.get("invitation", "").isdigit() else None
    form = forms.RegistrationForm(bound(request))
    if not division.competition.invite_code:
        form.fields.pop("code")
    if division.kind != Division.Kind.SCRAMBLE and not invitation:
        form.fields["username"] = forms.InviteForm().fields["username"]
        form.fields["username"].required = False

    @transaction.atomic
    def save(data):
        item = registration.register(request.user, division, data["acknowledge"], data.get("code", ""), invitation=invitation)
        if invitation:
            accept_invitation(invitation, item)
        elif data.get("username"):
            registration.invite(item, data["username"])
        messages.success(request, "Registration recorded. Complete payment from your dashboard." if item.fee else "Registration confirmed.")
        return redirect("dashboard")

    return form_page(request, form, f"Register · {division}", "Register",
                     save,
                     f"{division.competition} · ${division.fee:.2f} per player. {registration.REFUND_POLICY}",
                     back_url=division.competition.get_absolute_url())


@login_required
def invite(request, pk):
    item = get_object_or_404(Registration, pk=pk, player=request.user)

    def save(data):
        registration.invite(item, data["username"])
        return redirect("dashboard")

    return form_page(request, forms.InviteForm(bound(request)), "Invite a doubles partner", "Send invitation", save)


@transaction.atomic
def accept_invitation(invitation, item):
    Competition.objects.select_for_update().get(pk=item.competition_id)
    invitation.refresh_from_db()
    if invitation.state != "pending" or invitation.recipient_id != item.player_id:
        raise ValidationError("This invitation is unavailable.")
    registration.pair(invitation.registration, item)
    invitation.state = "accepted"
    invitation.save(update_fields=["state"])


@login_required
@require_POST
def invitation_response(request, pk):
    invitation = get_object_or_404(PartnerInvitation, pk=pk, recipient=request.user, state="pending")
    if request.POST.get("action") not in {"accept", "decline"}:
        return redirect("dashboard")
    if request.POST.get("action") == "decline":
        PartnerInvitation.objects.filter(pk=pk, state="pending").update(state="declined")
    else:
        item = Registration.objects.filter(player=request.user, competition=invitation.registration.competition).first()
        if not item:
            return redirect(f"{reverse('register_division', args=[invitation.registration.division_id])}?invitation={pk}")
        try:
            accept_invitation(invitation, item)
        except ValidationError as error:
            messages.error(request, error.messages[0])
    return redirect("dashboard")


@login_required
def participation(request, pk):
    item = get_object_or_404(Registration, pk=pk, player=request.user, withdrawn_at__isnull=True)

    def save(data):
        ParticipationRequest.objects.create(registration=item, **data)
        messages.success(request, "Your request is awaiting director review.")
        return redirect("dashboard")

    return form_page(request, forms.ParticipationForm(bound(request), registration=item), "Request substitution or withdrawal",
                     "Send request", save,
                     f"Choose a match to report an absence. Include a substitute if available. Leave both fields blank to request withdrawal. {registration.REFUND_POLICY}")


@login_required
def notifications(request):
    items = Notification.objects.filter(user=request.user).order_by("-created_at")
    if request.method == "POST":
        items.filter(read_at__isnull=True).update(read_at=timezone.now())
        return redirect("notifications")
    return render(request, "notifications.html", {"items": items})


def match_detail(request, pk):
    match = get_object_or_404(Match.objects.filter(schedule__in=active_schedules()), pk=pk)
    division = match.schedule.division
    manager = managed_competitions(request.user).filter(pk=division.competition_id).exists()
    entry = match.participants.filter(actual_player=request.user).first() if request.user.is_authenticated else None
    pending = match.submissions.filter(state__in=["pending", "disputed"]).first()
    return render(request, "match.html", {"match": match, "division": division, "manager": manager, "entry": entry,
                "pending": pending if manager or entry else None,
                "can_score": entry and division.player_scoring and match.participants.count() == 4,
                "has_bracket": match.schedule.matches.filter(stage__in=elimination.BRACKET_STAGES).exists()})


@login_required
def match_score(request, pk, director=False):
    match = get_object_or_404(Match.objects.filter(schedule__in=active_schedules()), pk=pk)
    if director:
        require_manager(request.user, match.schedule.division.competition)
    else:
        scoring.participant(match, request.user)

    def save(data):
        if director:
            scoring.director_result(match, request.user, **data)
        else:
            scoring.submit(match, request.user, **data)
        return redirect(match)

    form = forms.DirectorScoreForm(bound(request)) if director else forms.ScoreForm(bound(request))
    for side, field in ((1, "a"), (2, "b")):
        label = " / ".join(str(player.registration) for player in match.participants.filter(side=side).select_related("registration__player"))
        if label:
            form.fields[field].label = f"Side {'A' if side == 1 else 'B'} score ({label})"
    return form_page(request, form, "Official result" if director else "Submit score", "Save result", save,
                     "Games are played to 11, win by 2. Forfeits award wins and losses without points.", back_url=match.get_absolute_url())


@login_required
@require_POST
def score_response(request, pk):
    match = get_object_or_404(Match.objects.filter(schedule__in=active_schedules()), pk=pk)
    if request.POST.get("action") not in {"confirm", "dispute"}:
        return redirect(match)
    try:
        scoring.respond(match, request.user, request.POST["action"] == "confirm")
    except ValidationError as error:
        messages.error(request, error.messages[0])
    return redirect(match)


@login_required
def director(request):
    events = managed_competitions(request.user)
    may_create = can_create(request.user)
    if not may_create and not events.exists():
        raise PermissionDenied
    return render(request, "director.html", {"events": events, "can_create": may_create})


@login_required
def edit_competition(request, pk=None):
    event = get_object_or_404(Competition, pk=pk) if pk else Competition(owner=request.user)
    if pk:
        require_manager(request.user, event)
    elif not can_create(request.user):
        raise PermissionDenied
    wizard = not pk or request.GET.get("wizard") == "1"
    form = forms.CompetitionForm(bound(request), instance=event, initial={"entry_type": "teams"} if not pk else None)

    @transaction.atomic
    def save(data):
        if pk:
            current = Competition.objects.select_for_update().get(pk=pk)
            if current.status not in {"draft", "open", "closed"}:
                raise ValidationError("Competition settings are locked after scheduling.")
            sessions = Session.objects.filter(division__competition=current)
            if sessions.exists() and current.facility_id != event.facility_id:
                raise ValidationError("The facility can only be changed before sessions are configured.")
            for session in sessions:
                if not event.start_date <= timezone.localtime(session.starts_at).date() <= timezone.localtime(session.ends_at).date() <= event.end_date:
                    raise ValidationError("Competition dates must include all configured sessions. Adjust those sessions first.")
            if any(not event.permits_division(kind) for kind in current.divisions.values_list("kind", flat=True)):
                raise ValidationError("The entry type must match existing divisions. Use the combined entry type for both doubles and scramble.")
            if event.capacity < registration.capacity_used(event, timezone.now()):
                raise ValidationError("Capacity cannot be lower than current registrations and active reservations.")
        item = form.save(commit=False)
        if not pk or "start_date" in form.changed_data or not (item.registration_opens and item.registration_closes):
            item.registration_opens, item.registration_closes = item.default_registration_window()
        generated = ""
        if data.get("generate_code"):
            from secrets import token_urlsafe
            generated = token_urlsafe(12)
        if generated or data.get("join_code") or data.get("clear_code"):
            item.set_join_code(generated or data.get("join_code"))
        item.save()
        if generated:
            messages.info(request, f"Copy this private registration code now: {generated}")
        AuditLog.objects.create(actor=request.user, competition=item, action="competition_updated" if pk else "draft_created")
        if wizard:
            first_division = item.divisions.first()
            if first_division:
                return redirect(f"{reverse('edit_division', args=[item.pk, first_division.pk])}?wizard=1")
            return redirect(f"{reverse('new_division', args=[item.pk])}?wizard=1")
        return redirect("manage_competition", pk=item.pk)

    return form_page(request, form, "Edit competition" if pk else "Create competition draft",
                     "Continue to divisions" if wizard else "Save changes", save,
                     wizard_step=1 if wizard else None, wizard_event=event if pk else None,
                     back_url=reverse("manage_competition", args=[pk]) if pk else reverse("director"))


@login_required
def manage(request, pk):
    event = get_object_or_404(Competition, pk=pk)
    require_manager(request.user, event)
    items = ParticipationRequest.objects.filter(registration__competition=event, state="pending").select_related("match", "substitute", "registration__player")
    from django.db.models import Sum

    paid = Registration.objects.filter(competition=event, payment__state__in=["paid", "partial_refund", "refund_pending", "payment_review"])
    financial = None
    if request.user.has_perm("payments.view_payment"):
        financial = {"count": paid.count(), "gross_cents": paid.aggregate(total=Sum("payment__amount_cents"))["total"] or 0}
        financial["gross"] = financial["gross_cents"] / 100
    from django.utils.dateparse import parse_datetime
    from django.utils.formats import date_format

    audit = list(AuditLog.objects.filter(competition=event).select_related("actor").order_by("-created_at")[:20])
    for item in audit:
        item.display_details = item.details.copy()
        for key in ("start", "from_start", "until"):
            value = item.details.get(key)
            if isinstance(value, str):
                timestamp = parse_datetime(value)
                if timestamp and timezone.is_aware(timestamp):
                    item.display_details[key] = date_format(timezone.localtime(timestamp), "M j, Y, g:i A")
    return render(request, "manage.html", {"event": event, "financial": financial, "facility_courts": event.facility.courts.filter(active=True).order_by("name").values_list("name", flat=True), "requests": items, "registrations": Registration.objects.filter(competition=event).select_related("player", "division", "team"),
        "audit": audit})


@login_required
def competition_status(request, pk, status):
    event = get_object_or_404(Competition, pk=pk)
    require_manager(request.user, event)

    def save(data):
        management.transition(event, request.user, status)
        return redirect("manage_competition", pk=pk)

    from django import forms as django_forms
    label = dict(Competition.Status.choices).get(status, status)
    return form_page(request, django_forms.Form(bound(request)), f"{label} · {event}", "Confirm status change", save,
        "Review the competition’s divisions, sessions and registration settings before confirming.", back_url=reverse("manage_competition", args=[pk]))


@login_required
def duplicate(request, pk):
    event = get_object_or_404(Competition, pk=pk)
    require_manager(request.user, event)
    if not can_create(request.user):
        raise PermissionDenied

    def save(data):
        item = management.duplicate(event, request.user, **data)
        return redirect("manage_competition", pk=item.pk)

    return form_page(request, forms.DuplicateForm(bound(request), initial={"name": f"{event.name} copy"}), "Duplicate as draft", "Duplicate", save,
                     "A private copy needs a new shareable code or individual authorizations.", back_url=reverse("manage_competition", args=[pk]))


@login_required
def edit_division(request, pk, division_id=None):
    event = get_object_or_404(Competition, pk=pk)
    require_manager(request.user, event)
    division = get_object_or_404(event.divisions, pk=division_id) if division_id else Division(competition=event)
    form_class = forms.DivisionForm if division_id else forms.AddDivisionsForm
    form = form_class(bound(request), instance=division)

    @transaction.atomic
    def save(data):
        current = Competition.objects.select_for_update().get(pk=pk)
        if current.status not in {"draft", "open", "closed"}:
            raise ValidationError("Division rules are locked after scheduling.")
        if division_id and division.registrations.exists():
            original = Division.objects.get(pk=division_id)
            if (original.kind, original.skill) != (division.kind, division.skill):
                raise ValidationError("Division eligibility is locked after registration.")
        if not current.permits_division(data["kind"]):
            raise ValidationError("This division type does not match the competition entry type.")
        if division_id:
            item = form.save()
        else:
            prototype = form.save(commit=False)
            skills = data["skills"]
            if current.divisions.filter(kind=prototype.kind, skill__in=skills).exists():
                raise ValidationError("A division of this type already exists for at least one selected skill level. Uncheck it or edit the existing division.")
            attributes = {field.attname: getattr(prototype, field.attname) for field in Division._meta.fields
                          if not field.primary_key and field.name != "skill"}
            items = [Division(skill=skill, **attributes) for skill in skills]
            for item in items:
                item.full_clean()
            Division.objects.bulk_create(items)
            item = items[0]
            if len(items) > 1:
                messages.success(request, "Divisions added. Configure sessions and courts for each level.")
                route = "wizard_review" if request.GET.get("wizard") == "1" else "manage_competition"
                return redirect(route, pk=pk)
        if request.GET.get("wizard") == "1":
            session = item.sessions.first()
            session_url = reverse("update_session", args=[item.pk, session.pk]) if session else reverse("edit_session", args=[item.pk])
            return redirect(f"{session_url}?wizard=1")
        return redirect("edit_session", pk=item.pk) if not division_id else redirect("manage_competition", pk=pk)

    return form_page(request, form, "Edit division" if division_id else "Add divisions by skill level",
                     "Save division" if division_id else "Add selected divisions", save,
                     f"Shared competition capacity: {event.capacity} {event.capacity_label}. {registration.REFUND_POLICY}",
                     wizard_step=2 if request.GET.get("wizard") == "1" else None, wizard_event=event,
                     wizard_division=division if division_id else None,
                     back_url=f"{reverse('edit_competition', args=[pk])}?wizard=1" if request.GET.get("wizard") == "1" else reverse("manage_competition", args=[pk]))


@login_required
def edit_session(request, pk, session_id=None):
    division = get_object_or_404(Division, pk=pk)
    require_manager(request.user, division.competition)
    session = get_object_or_404(division.sessions, pk=session_id) if session_id else Session(division=division)
    form = forms.SessionForm(bound(request), division=division, instance=session)

    @transaction.atomic
    def save(data):
        Competition.objects.select_for_update().get(pk=division.competition_id)
        if session_id and session.match_set.filter(schedule__published_at__isnull=False, schedule__retired_at__isnull=True).exists():
            raise ValidationError("This session already has a published schedule.")
        form.save()
        if request.GET.get("wizard") == "1":
            return redirect("wizard_review", pk=division.competition_id)
        return redirect("manage_competition", pk=division.competition_id)

    return form_page(request, form, f"Configure session · {division}", "Save session", save,
                     wizard_step=3 if request.GET.get("wizard") == "1" else None, wizard_event=division.competition,
                     wizard_division=division,
                     back_url=f"{reverse('edit_division', args=[division.competition_id, pk])}?wizard=1" if request.GET.get("wizard") == "1"
                     else reverse("manage_competition", args=[division.competition_id]))


@login_required
@require_POST
def generate(request, pk):
    division = get_object_or_404(Division, pk=pk)
    try:
        version = scheduling.generate(division, request.user)
    except ValidationError as error:
        messages.error(request, error.messages[0])
        return redirect("manage_competition", pk=division.competition_id)
    return redirect("preview_schedule", pk=version.pk)


@login_required
def preview(request, pk):
    version = get_object_or_404(ScheduleVersion, pk=pk)
    require_manager(request.user, version.division.competition)
    return render(request, "preview.html", {"version": version, "matches": version.matches.all(),
                  "summary": scheduling.preview_summary(version),
                  "can_advance": version.matches.filter(pool_seeds__team__isnull=True, pool_seeds__isnull=False).exists()})


@login_required
@require_POST
def publish(request, pk):
    version = get_object_or_404(ScheduleVersion, pk=pk)
    try:
        if request.POST.get("confirm") != "yes":
            raise ValidationError("Confirm publication to continue.")
        scheduling.publish(version, request.user)
    except ValidationError as error:
        messages.error(request, error.messages[0])
        return redirect("preview_schedule", pk=pk)
    return redirect("division", pk=version.division_id)


@login_required
def advance(request, pk):
    version = get_object_or_404(active_schedules(), pk=pk)
    require_manager(request.user, version.division.competition)

    def save(data):
        elimination.advance_pools(version, request.user, data["order"], data["reason"])
        return redirect("preview_schedule", pk=pk)

    return form_page(request, forms.AdvanceForm(bound(request)), "Advance pool play to playoffs", "Create playoff bracket", save,
                     "Review team IDs under the pool standings. An unresolved qualification or seeding tie requires a reason.", back_url=reverse("preview_schedule", args=[pk]))


@login_required
@require_POST
def resolve_participation(request, pk):
    item = get_object_or_404(ParticipationRequest, pk=pk)
    try:
        warning = management.resolve_request(item, request.user, request.POST.get("action") == "approve")
        if warning:
            messages.warning(request, warning)
    except ValidationError as error:
        messages.error(request, error.messages[0])
    return redirect("manage_competition", pk=item.registration.competition_id)


@login_required
@require_POST
def pair_players(request, pk):
    event = get_object_or_404(Competition, pk=pk)
    require_manager(request.user, event)
    ids = [request.POST.get("first", ""), request.POST.get("second", "")]
    if all(item.isdigit() for item in ids):
        first, second = [get_object_or_404(Registration, pk=item, competition=event) for item in ids]
        try:
            team = registration.pair(first, second)
            AuditLog.objects.create(actor=request.user, competition=event, action="partner_assigned", details={"team": team.pk})
        except ValidationError as error:
            messages.error(request, error.messages[0])
    else:
        messages.error(request, "Select two eligible players.")
    return redirect("manage_competition", pk=pk)


@login_required
@require_POST
def coordinate(request, pk):
    event = get_object_or_404(Competition, pk=pk)
    try:
        versions = scheduling.generate_competition(event, request.user)
    except ValidationError as error:
        messages.error(request, error.messages[0])
        return redirect("manage_competition", pk=pk)
    return redirect(f"{reverse('coordinated_preview', args=[pk])}?versions={','.join(str(item.pk) for item in versions)}")


@login_required
def coordinated_preview(request, pk):
    event = get_object_or_404(Competition, pk=pk)
    require_manager(request.user, event)
    ids = request.GET.get("versions", "").split(",")
    if not ids or not all(item.isdigit() for item in ids):
        from django.http import Http404
        raise Http404
    ids = list(map(int, ids))
    versions = ScheduleVersion.objects.filter(pk__in=ids, division__competition=event)
    if versions.count() != len(ids):
        from django.http import Http404
        raise Http404
    if request.method == "POST" and request.POST.get("confirm") == "yes":
        try:
            scheduling.publish_competition(event, request.user, ids)
        except ValidationError as error:
            messages.error(request, error.messages[0])
        else:
            return redirect("manage_competition", pk=pk)
    return render(request, "coordinated.html", {"event": event, "versions": versions})


@login_required
def move_match(request, pk):
    item = get_object_or_404(Match, pk=pk)
    require_manager(request.user, item.schedule.division.competition)

    def save(data):
        scheduling.move_match(item, request.user, **data)
        return redirect("preview_schedule", pk=item.schedule_id)

    return form_page(request, forms.MatchMoveForm(bound(request), match=item), "Move or lock match", "Save assignment", save, back_url=reverse("preview_schedule", args=[item.schedule_id]))


@login_required
def estimate(request, pk):
    division = get_object_or_404(Division, pk=pk)
    require_manager(request.user, division.competition)
    form = forms.EstimateForm(request.GET or None)
    rows, plan = None, None
    if form.is_valid():
        count = form.cleaned_data["count"]
        if count > division.competition.entrant_capacity(division.kind):
            form.add_error("count", "This exceeds the competition's shared capacity.")
        else:
            rows = scheduling.feasibility(division, count)
        if rows is not None and request.GET.get("action") == "plan":
            try:
                plan = scheduling.provisional(division, count)
            except ValidationError as error:
                form.add_error(None, error)
    return render(request, "estimate.html", {"division": division, "form": form, "rows": rows, "plan": plan})


@login_required
def ranking(request, pk):
    division = get_object_or_404(Division, pk=pk)
    require_manager(request.user, division.competition)

    @transaction.atomic
    def save(data):
        Competition.objects.select_for_update().get(pk=division.competition_id)
        if division.schedules.filter(matches__pool_seeds__team__isnull=False).exists():
            raise ValidationError("Ranking is locked once pool qualification has been applied.")
        division.ranking = data["ranking"]
        division.save(update_fields=["ranking"])
        AuditLog.objects.create(actor=request.user, competition=division.competition, action="ranking_changed", details={"division": pk, "ranking": division.ranking})
        return redirect("manage_competition", pk=division.competition_id)

    return form_page(request, forms.RankingForm(bound(request), initial={"ranking": division.ranking}), "Official leaderboard ranking", "Save ranking", save, back_url=reverse("manage_competition", args=[division.competition_id]))


@login_required
def seeds(request, pk):
    division = get_object_or_404(Division, pk=pk)
    require_manager(request.user, division.competition)

    @transaction.atomic
    def save(data):
        Competition.objects.select_for_update().get(pk=division.competition_id)
        eligible = {team.pk: team for team, _ in registration.entrants(division)}
        if set(data["order"]) != set(eligible) or not eligible:
            raise ValidationError("Enter every eligible team ID exactly once.")
        if division.schedules.filter(published_at__isnull=False, retired_at__isnull=True).exists():
            raise ValidationError("Seeding is locked after publication.")
        for index, key in enumerate(data["order"], 1):
            eligible[key].seed = index
            eligible[key].save(update_fields=["seed"])
        AuditLog.objects.create(actor=request.user, competition=division.competition, action="teams_seeded", details={"order": data["order"]})
        return redirect("manage_competition", pk=division.competition_id)

    listed = ", ".join(f"{team} (#{team.pk})" for team, _ in registration.entrants(division))
    return form_page(request, forms.SeedForm(bound(request)), "Seed teams", "Save seeds", save, listed or "No eligible fixed doubles teams.", back_url=reverse("manage_competition", args=[division.competition_id]))


def bracket(request, pk):
    version = get_object_or_404(active_schedules(), pk=pk)
    context = elimination.bracket_context(version)
    if not context["columns"]:
        return redirect("division", pk=version.division_id)
    games = [item[0] for group in context["columns"].values() for item in group]
    score_actions(request.user, games, managed_competitions(request.user).filter(pk=version.division.competition_id).exists())
    return render(request, "bracket.html", {"version": version, **context})


@login_required
@require_POST
def reschedule_future(request, pk):
    version = get_object_or_404(ScheduleVersion, pk=pk)
    require_manager(request.user, version.division.competition)
    if request.POST.get("confirm") == "yes":
        try:
            count = scheduling.reschedule_future(version, request.user)
            messages.success(request, f"Updated court or time for {count} matches.")
        except ValidationError as error:
            messages.error(request, error.messages[0])
    return redirect("preview_schedule", pk=pk)


@login_required
def manual_match(request, pk, match_id=None):
    version = get_object_or_404(ScheduleVersion, pk=pk, division__format="partial")
    require_manager(request.user, version.division.competition)
    item = get_object_or_404(version.matches, pk=match_id) if match_id else None

    def save(data):
        scheduling.revise_partial_match(version, request.user, match=item, **data)
        return redirect("preview_schedule", pk=pk)

    return form_page(request, forms.ManualMatchForm(bound(request), match=item, version=version),
                     "Change matchup" if item else "Add matchup", "Save matchup", save,
                     "Changing a matchup can change games per team or opponent distribution. Court availability and team eligibility are rechecked.", back_url=reverse("preview_schedule", args=[pk]))


@login_required
def copy_session(request, pk):
    source = get_object_or_404(Session, pk=pk)
    division = source.division
    require_manager(request.user, division.competition)

    @transaction.atomic
    def save(data):
        Competition.objects.select_for_update().get(pk=division.competition_id)
        if division.schedules.filter(published_at__isnull=False, retired_at__isnull=True).exists():
            raise ValidationError("Copy settings before schedule publication.")
        duration = source.ends_at - source.starts_at
        for target in division.sessions.filter(starts_at__gt=source.starts_at):
            target.ends_at = target.starts_at + duration
            target.game_target = source.game_target
            params = {"name": target.name, "starts_at": target.starts_at, "ends_at": target.ends_at,
                      "game_target": target.game_target,
                      "courts": list(source.courts.values_list("pk", flat=True))}
            form = forms.SessionForm(params, instance=target, division=division)
            if not form.is_valid():
                raise ValidationError("At least one later session would fall outside competition dates or court availability.")
            form.save()
        AuditLog.objects.create(actor=request.user, competition=division.competition, action="session_settings_copied",
                                details={"source": pk})
        return redirect("manage_competition", pk=division.competition_id)

    return form_page(request, forms.CopySessionForm(bound(request)), "Copy weekly settings", "Copy settings", save, back_url=reverse("manage_competition", args=[division.competition_id]))


@login_required
def authorize_player(request, pk):
    event = get_object_or_404(Competition, pk=pk)
    require_manager(request.user, event)

    @transaction.atomic
    def save(data):
        Competition.objects.select_for_update().get(pk=event.pk)
        player = get_user_model().objects.filter(username__iexact=data["username"], is_active=True).first()
        if not player:
            raise ValidationError("This player account was not found.")
        _, created = RegistrationAccess.objects.get_or_create(competition=event, player=player, defaults={"granted_by": request.user})
        if created:
            AuditLog.objects.create(actor=request.user, competition=event, action="private_registration_access",
                                    details={"player": player.pk})
            Notification.objects.create(user=player, text=f"You are invited to register for {event}.", url=event.get_absolute_url())
        return redirect("manage_competition", pk=pk)

    form = forms.InviteForm(bound(request))
    form.fields["username"].label = "Player username"
    return form_page(request, form, "Authorize private registration", "Authorize player", save, back_url=reverse("manage_competition", args=[pk]))


@login_required
def wizard_review(request, pk):
    event = get_object_or_404(Competition, pk=pk)
    require_manager(request.user, event)
    form = forms.CompetitionPublicationForm(bound(request))
    if request.method == "POST" and form.is_valid():
        try:
            management.transition(event, request.user, form.cleaned_data["status"])
        except ValidationError as error:
            form.add_error(None, error)
        else:
            return redirect("manage_competition", pk=pk)
    return render(request, "wizard_review.html", {"event": event, "form": form, "wizard_step": 4, "wizard_event": event, "wizard_division": event.divisions.first()})


@login_required
def director_substitute(request, pk):
    match = get_object_or_404(Match.objects.filter(schedule__in=active_schedules()), pk=pk)
    require_manager(request.user, match.schedule.division.competition)

    @transaction.atomic
    def save(data):
        item = ParticipationRequest.objects.create(registration=data["original"], match=match,
                                                   substitute=data["username"], reason=data["reason"])
        warning = management.resolve_request(item, request.user, True)
        if warning:
            messages.warning(request, warning)
        return redirect(match)

    return form_page(request, forms.DirectorSubstitutionForm(bound(request), match=match), "Assign a substitute", "Approve substitution", save,
                     "The original registration keeps its official standings credit. The substitute is recorded as the actual participant.", back_url=match.get_absolute_url())


@login_required
def reopen_registration(request, pk, division_id=None):
    event = get_object_or_404(Competition, pk=pk)
    require_manager(request.user, event)
    division = get_object_or_404(event.divisions, pk=division_id) if division_id else None

    @transaction.atomic
    def save(data):
        current = Competition.objects.select_for_update().get(pk=pk)
        require_manager(request.user, current)
        if current.status == Competition.Status.CANCELED:
            raise ValidationError("This competition has been canceled.")
        if not current.published_at:
            status = Competition.Status.CLOSED if division else Competition.Status.OPEN
            management.transition(current, request.user, status)
            current.refresh_from_db()
        if division:
            current.divisions.filter(pk=division.pk).update(registration_override_until=data["cutoff"])
        else:
            current.registration_override_until = data["cutoff"]
            current.save(update_fields=["registration_override_until", "updated_at"])
        AuditLog.objects.create(actor=request.user, competition=current, action="registration_reopened",
                                details={"until": data["cutoff"].isoformat(), "reason": data["reason"], "division": division_id})
        messages.success(request, "Registration reopened until the selected cutoff.")
        return redirect("manage_competition", pk=pk)

    return form_page(request, forms.RegistrationOverrideForm(bound(request)), f"Reopen registration · {division or event}", "Confirm reopening", save,
                     "Choose a new cutoff. Confirming will publish an unpublished competition and enable registration for the selected scope.",
                     back_url=reverse("manage_competition", args=[pk]))


@login_required
def manual_roster(request, pk):
    division = get_object_or_404(Division, pk=pk)
    event = division.competition
    require_manager(request.user, event)

    def save(data):
        registration.add_roster_entries(division, request.user, **data)
        messages.success(request, "Roster updated. Existing match assignments are unchanged.")
        return redirect("manage_competition", pk=event.pk)

    return form_page(request, forms.ManualRosterForm(bound(request), division=division),
                     "Add player manually" if division.kind == Division.Kind.SCRAMBLE else "Add team manually",
                     "Save roster entry", save,
                     "Enter existing account usernames. Capacity and eligibility apply. Players can pay any fee from their dashboards.",
                     back_url=reverse("manage_competition", args=[event.pk]))

@login_required
@require_POST
@transaction.atomic
def end_registration_override(request, pk, division_id=None):
    event = get_object_or_404(Competition.objects.select_for_update(), pk=pk)
    require_manager(request.user, event)
    if division_id:
        division = get_object_or_404(event.divisions, pk=division_id)
        division.registration_override_until = None
        division.save(update_fields=["registration_override_until"])
    else:
        event.registration_override_until = None
        event.save(update_fields=["registration_override_until", "updated_at"])
    AuditLog.objects.create(actor=request.user, competition=event, action="registration_override_ended",
                            details={"division": division_id})
    messages.success(request, "The exception ended. The standard registration window now applies.")
    return redirect("manage_competition", pk=pk)


@login_required
def schedule_csv(request, pk):
    from django.utils.formats import date_format
    from MainApp.exports import csv_download

    version = get_object_or_404(ScheduleVersion, pk=pk)
    require_manager(request.user, version.division.competition)
    matches = version.matches.select_related("court", "session").prefetch_related("participants__actual_player")

    def rows():
        for game in matches:
            sides = [" / ".join(entry.actual_player.get_full_name() or entry.actual_player.username
                                for entry in game.participants.all() if entry.side == side) for side in (1, 2)]
            start = date_format(timezone.localtime(game.starts_at), "M j, Y, g:i A") if game.starts_at else ""
            yield (str(version.division.competition), str(game.session), start, game.round_number, str(game.court or ""),
                   str(version.division), *sides, game.get_outcome_display(), game.score_a, game.score_b)
    return csv_download(f"schedule-{pk}.csv", ["Competition", "Session", "Start (Central)", "Round", "Court",
                        "Division", "Side A", "Side B", "Status", "Score A", "Score B"], rows())
