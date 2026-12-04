from django.core.exceptions import PermissionDenied, ValidationError
from django.forms.models import model_to_dict
from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format

from ai_assistant.approval import propose
from MainApp.forms import CompetitionForm, DivisionForm, DuplicateForm, SessionForm
from MainApp.models import AuditLog, Competition, Division, Facility, ScheduleVersion
from MainApp.services.access import can_create, managed_competitions, require_manager
from MainApp.services.management import duplicate
from MainApp.services.scheduling import feasibility, generate, provisional
from MainApp.services.standings import standings
from payments.models import Payment


def valid(form):
    if not form.is_valid():
        raise ValidationError(str(dict(form.errors)))
    return form.save(commit=False)


def competition(actor, key):
    item = managed_competitions(actor).filter(pk=key).first()
    if item is None:
        raise PermissionDenied
    return item


def draft(actor, key):
    item = competition(actor, key)
    item = Competition.objects.select_for_update().get(pk=item.pk)
    if item.status != "draft":
        raise ValidationError("This operation requires a draft competition.")
    return item


def list_resources(actor):
    return {"facilities": [{"id": facility.pk, "name": facility.name,
                             "courts": list(facility.courts.filter(active=True).values("id", "name"))}
                            for facility in Facility.objects.all()[:25]],
            "competitions": list(managed_competitions(actor).values("id", "name", "status")[:40]),
            "formats": dict(Division.Format.choices)}


@transaction.atomic
def create_draft(actor, name, kind, facility, start_date, end_date, capacity, entry_type="mixed"):
    if not can_create(actor):
        raise PermissionDenied
    item = valid(CompetitionForm(dict(name=name, kind=kind, facility=facility, start_date=start_date, end_date=end_date, capacity=capacity, entry_type=entry_type)))
    item.owner = actor
    item.registration_opens, item.registration_closes = item.default_registration_window()
    item.save()
    AuditLog.objects.create(actor=actor, competition=item, action="ai_draft_created")
    return {"id": item.pk, "url": reverse("manage_competition", args=[item.pk])}


@transaction.atomic
def add_division(actor, competition_id, skill, kind, format, fee, match_minutes, pool_count, pool_advance, repeats):
    event = draft(actor, competition_id)
    item = valid(DivisionForm(dict(skill=skill, kind=kind, format=format, fee=fee,
        match_minutes=match_minutes, repeats=repeats, pool_count=pool_count, pool_advance=pool_advance,
        ranking="wins", pool_size=0, pool_game_target=0, pool_assignment="balanced", transition_minutes=0, schedule_seed=0, player_scoring=True, allow_substitutes=True), instance=Division(competition=event)))
    item.full_clean()
    item.save()
    return {"id": item.pk, "url": reverse("manage_competition", args=[event.pk])}


@transaction.atomic
def add_session(actor, competition_id, division_id, name, starts_at, ends_at, court_ids, game_target):
    event = draft(actor, competition_id)
    division = event.divisions.get(pk=division_id)
    form = SessionForm(dict(name=name, starts_at=starts_at, ends_at=ends_at, courts=court_ids, game_target=game_target), division=division)
    item = valid(form)
    item.division = division
    item.full_clean()
    item.save()
    form.save_m2m()
    return {"id": item.pk}


@transaction.atomic
def update_session(actor, competition_id, division_id, session_id, name, starts_at, ends_at, court_ids, game_target):
    event = draft(actor, competition_id)
    division = event.divisions.get(pk=division_id)
    session = division.sessions.get(pk=session_id)
    form = SessionForm(dict(name=name, starts_at=starts_at, ends_at=ends_at, courts=court_ids,
                            game_target=game_target), division=division, instance=session)
    item = valid(form)
    item.save()
    form.save_m2m()
    AuditLog.objects.create(actor=actor, competition=event, action="ai_session_updated", details={"session": item.pk})
    return {"id": item.pk, "url": reverse("manage_competition", args=[event.pk])}


@transaction.atomic
def draft_schedule(actor, competition_id, division_id):
    event = competition(actor, competition_id)
    version = generate(event.divisions.get(pk=division_id), actor)
    return {"id": version.pk, "games": version.matches.count(), "url": reverse("preview_schedule", args=[version.pk])}


def duplicate_draft(actor, competition_id, name, start_date):
    form = DuplicateForm({"name": name, "start_date": start_date})
    if not form.is_valid():
        raise ValidationError("Enter a name and a valid ISO date.")
    item = duplicate(competition(actor, competition_id), actor, **form.cleaned_data)
    return {"id": item.pk, "url": reverse("manage_competition", args=[item.pk])}


def prepare_publication(actor, competition_id, action, schedule_id):
    event = competition(actor, competition_id)
    version = ScheduleVersion.objects.get(pk=schedule_id, division__competition=event) if schedule_id else None
    approval = propose(actor, event, action, version)
    return {"id": approval.pk, "url": reverse("ai_approval", args=[approval.pk]), "state": "Awaiting explicit approval"}


@transaction.atomic
def update_draft(actor, competition_id, capacity):
    event = draft(actor, competition_id)
    data = model_to_dict(event, fields=CompetitionForm.Meta.fields)
    data.update(capacity=capacity)
    event = valid(CompetitionForm(data, instance=event))
    event.save()
    AuditLog.objects.create(actor=actor, competition=event, action="ai_draft_updated")
    return {"id": event.pk, "url": reverse("manage_competition", args=[event.pk])}


@transaction.atomic
def update_draft_fee(actor, competition_id, division_id, fee):
    event = draft(actor, competition_id)
    division = event.divisions.get(pk=division_id)
    data = model_to_dict(division)
    data["fee"] = fee
    division = valid(DivisionForm(data, instance=division))
    division.save()
    AuditLog.objects.create(actor=actor, competition=event, action="ai_fee_updated", details={"division": division.pk})
    return {"id": division.pk, "fee": str(division.fee), "url": reverse("manage_competition", args=[event.pk])}


def propose_result(actor, competition_id, match_id, action, score_a, score_b, reason):
    event = competition(actor, competition_id)
    item = propose(actor, event, "result", payload={"match": match_id, "action": action,
                    "a": score_a, "b": score_b, "reason": reason[:500]})
    return {"id": item.pk, "url": reverse("ai_approval", args=[item.pk]), "state": "Awaiting explicit approval"}


def propose_substitution(actor, competition_id, request_id):
    event = competition(actor, competition_id)
    item = propose(actor, event, "substitution", payload={"request": request_id})
    return {"id": item.pk, "url": reverse("ai_approval", args=[item.pk]), "state": "Awaiting explicit approval"}


def summary(actor, competition_id):
    event = competition(actor, competition_id)
    result = {"name": event.name, "status": event.status, "divisions": [], "url": reverse("manage_competition", args=[event.pk])}
    for division in event.divisions.all()[:20]:
        version = division.schedules.filter(published_at__isnull=False, retired_at__isnull=True).first()
        row = {"id": division.pk, "name": str(division), "registrations": division.registrations.count(),
               "sessions": [
                   {"id": session.pk, "name": session.name, "game_target": session.game_target,
                    "starts_at": date_format(timezone.localtime(session.starts_at), "M j, Y, g:i A"),
                    "ends_at": date_format(timezone.localtime(session.ends_at), "M j, Y, g:i A")}
                   for session in division.sessions.all()
               ]}
        if version:
            row["standings"] = [{key: value for key, value in item.items() if key != "name"} for item in standings(version)[:15]]
            row["pending_scores"] = version.matches.filter(submissions__state="pending").count()
        result["divisions"].append(row)
    if actor.has_perm("payments.view_payment"):
        result["paid"] = Payment.objects.filter(registration__competition=event, state="paid").count()
    return result


def estimate(actor, competition_id, division_id, entrant_count):
    event = competition(actor, competition_id)
    division = event.divisions.get(pk=division_id)
    if not 2 <= entrant_count <= event.entrant_capacity(division.kind):
        raise ValidationError("The hypothetical entrant count must fall within competition capacity.")
    return {"provisional": True, "sessions": feasibility(division, entrant_count)}


def hypothetical_schedule(actor, competition_id, division_id, entrant_count):
    event = competition(actor, competition_id)
    rows = provisional(event.divisions.get(pk=division_id), entrant_count)
    return {"provisional": True, "match_count": len(rows), "sample_assignments": rows[:15],
            "url": reverse("estimate", args=[division_id]) + f"?count={entrant_count}&action=plan"}


STRING = {"type": "string"}
INT = {"type": "integer"}
IDS = {"type": "array", "items": INT}
OPERATIONS = {
    "list_resources": (list_resources, "List authorized competitions, formats, facilities and courts", {}),
    "create_draft": (create_draft, "Create an unpublished league or tournament. Use ISO dates and entry_type teams, individual, or mixed. Capacity counts teams in teams mode and players otherwise.",
                     dict(name=STRING, kind=STRING, facility=INT, start_date=STRING, end_date=STRING, capacity=INT, entry_type=STRING)),
    "add_division": (add_division, "Configure a draft division. Skill is beginner/intermediate/advanced. Kind is men/women/mixed/scramble. Fee is dollars as decimal text.",
                     dict(competition_id=INT, skill=STRING, kind=STRING, format=STRING, fee=STRING,
                          match_minutes=INT, pool_count=INT, pool_advance=INT, repeats=INT)),
    "add_session": (add_session, "Add a draft session. Use local ISO datetimes. Zero game target uses default.",
                    dict(competition_id=INT, division_id=INT, name=STRING, starts_at=STRING, ends_at=STRING, court_ids=IDS, game_target=INT)),
    "update_session": (update_session, "Update a previously configured draft session and its weekly game targets.",
                       dict(competition_id=INT, division_id=INT, session_id=INT, name=STRING, starts_at=STRING,
                            ends_at=STRING, court_ids=IDS, game_target=INT)),
    "draft_schedule": (draft_schedule, "Generate an unpublished schedule, pool assignments or bracket from eligible registrations",
                       dict(competition_id=INT, division_id=INT)),
    "duplicate_draft": (duplicate_draft, "Duplicate settings into a new draft",
                        dict(competition_id=INT, name=STRING, start_date=STRING)),
    "update_draft": (update_draft, "Edit draft capacity. Registration dates follow the event start date.",
                     dict(competition_id=INT, capacity=INT)),
    "update_draft_fee": (update_draft_fee, "Edit a draft division fee in dollars per player.",
                         dict(competition_id=INT, division_id=INT, fee=STRING)),
    "propose_result": (propose_result, "Propose an official score or forfeit for explicit approval. Action is score, forfeit_a, forfeit_b, or double_forfeit. Use 0 as unused score fields for forfeits.",
                       dict(competition_id=INT, match_id=INT, action=STRING, score_a=INT, score_b=INT, reason=STRING)),
    "propose_substitution": (propose_substitution, "Prepare explicit approval of an existing pending substitution request",
                             dict(competition_id=INT, request_id=INT)),
    "prepare_publication": (prepare_publication, "Prepare approval for open, closed, canceled, archived, or publish_schedule. Use schedule_id 0 for all actions except publish_schedule.",
                            dict(competition_id=INT, action=STRING, schedule_id=INT)),
    "hypothetical_schedule": (hypothetical_schedule, "Plan hypothetical league or pool matchups without saving or publishing them",
                              dict(competition_id=INT, division_id=INT, entrant_count=INT)),
    "estimate": (estimate, "Estimate provisional weekly capacity without creating matches", dict(competition_id=INT, division_id=INT, entrant_count=INT)),
    "summary": (summary, "Get registration totals, standings, and pending score counts", dict(competition_id=INT)),
}
TOOLS = [
    {"type": "function", "name": name, "description": description, "strict": True,
     "parameters": {"type": "object", "properties": fields, "required": list(fields), "additionalProperties": False}}
    for name, (_, description, fields) in OPERATIONS.items()
]
